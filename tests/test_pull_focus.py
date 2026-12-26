"""tools/azure/pull_focus.py: months of FOCUS data, through a fake Azure.

What matters: a short or mismatched download must stop, not become a bill.
"""

import csv
import importlib.util
import json
import sys
from datetime import date
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPO = Path(__file__).resolve().parent.parent


def _load() -> ModuleType:
    path = REPO / "tools" / "azure" / "pull_focus.py"
    spec = importlib.util.spec_from_file_location("pull_focus", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


pf = _load()
SUB = {"id": "1111-aaaa", "name": "Research Prod"}
HEADER = "BilledCost,ResourceId,Tags\n"
TAGGED = '10.5,vm1,"{""PI_Email"": ""smith@example.edu""}"\n'
UNTAGGED = '4.5,vm2,"{}"\n'


class FakeAzure:
    """Enough of az to create an export, run it, and hand back its files."""

    def __init__(self, parts: list[str] | None = None, statuses: list[str] | None = None,
                 can_grant: bool = True, off_by: int = 0, offer: str = "EnterpriseAgreement_x"):
        self.parts = [HEADER + TAGGED, HEADER + UNTAGGED] if parts is None else parts
        self.statuses = statuses or ["Completed"]  # one per run, the last repeats
        self.can_grant, self.off_by, self.offer = can_grant, off_by, offer
        self.runs: list[dict[str, Any]] = []
        self.files: dict[str, str] = {}
        self.puts: list[dict[str, Any]] = []
        self.exists = False
        self.calls: list[list[str]] = []

    def __call__(self, args: Any) -> Any:
        a = list(args)
        self.calls.append(a)
        if a[0] == "account":
            return [SUB]
        if a[:3] == ["storage", "account", "show"]:
            return {"id": "/storage"}
        if a[:3] == ["role", "assignment", "create"] and not self.can_grant:
            raise pf.AzError("(AuthorizationFailed) no roleAssignments/write")
        if a[:3] == ["storage", "blob", "list"]:
            return [{"name": n} for n in self.files]
        if a[:3] == ["storage", "blob", "download"]:
            Path(a[a.index("--file") + 1]).write_text(self.files[a[a.index("--name") + 1]])
            return None
        return self._rest(a) if a[0] == "rest" else None

    def _rest(self, a: list[str]) -> Any:
        method, url = a[2], a[4]
        body = json.loads(Path(a[-1][1:]).read_text()) if "--body" in a else None
        if "/exports/" not in url:
            return {"subscriptionPolicies": {"quotaId": self.offer}}
        if method == "put":
            assert not self.exists, "an update would need the export's eTag"
            self.exists = True
            self.puts.append(body)
            return {"identity": {"principalId": "p"}} if "identity" in body else {}
        if method == "delete":
            if not self.exists:
                raise pf.AzError("Not Found")
            self.exists = False
            return None
        if method == "post":
            self._run(body["timePeriod"])
            return None
        return {"value": self.runs}

    def _run(self, period: dict[str, str]) -> None:
        n = len(self.runs)
        folder = f"pull/ocb-focus-pull/{period['from'][:7]}/run{n}"
        blobs = []
        for i, text in enumerate(self.parts):
            self.files[f"{folder}/part{i}.csv"] = text
            blobs.append({"blobName": f"{folder}/part{i}.csv",
                          "dataRowCount": max(text.count("\n") - 1, 0) + self.off_by})
        self.files[f"{folder}/manifest.json"] = json.dumps({"blobs": blobs})
        status = self.statuses[min(n, len(self.statuses) - 1)]
        self.runs.append({"id": f"run{n}", "period": period, "properties": {
            "status": status, "manifestFile": f"ocb-focus/{folder}/manifest.json"}})


def pull(az: FakeAzure, tmp_path: Path, *extra: str, answer: str = "y") -> int:
    return pf.main(["--subscription", "research prod", "--out", str(tmp_path), *extra], az=az,
                   sleep=lambda _: None, ask=lambda _: answer, today=date(2026, 12, 25))


def test_months_are_whole_and_cross_the_year():
    spans = pf.months_back(3, date(2027, 1, 31))
    assert spans == [(date(2026, 10, 1), date(2026, 10, 31)), (date(2026, 11, 1), date(2026, 11, 30)),
                     (date(2026, 12, 1), date(2026, 12, 31))]
    assert pf.months_back(1, date(2027, 1, 5), include_current=True)[-1] == (
        date(2027, 1, 1), date(2027, 1, 5))


def test_each_month_becomes_one_joined_file(tmp_path, capsys):
    az = FakeAzure()
    assert pull(az, tmp_path, "--months", "2") == 0
    files = sorted(p.name for p in tmp_path.iterdir())
    assert files == ["azure-research-prod-2026-10.csv", "azure-research-prod-2026-11.csv"]
    with (tmp_path / files[0]).open(newline="") as fh:
        assert [r["ResourceId"] for r in csv.DictReader(fh)] == ["vm1", "vm2"]
    assert [r["period"]["from"][:10] for r in az.runs] == ["2026-10-01", "2026-11-01"]
    assert az.runs[1]["period"]["to"] == "2026-11-30T23:59:59Z"
    assert not az.exists  # the export is gone, the storage stays
    out = capsys.readouterr().out
    assert "15.00" in out and "4.50" in out


def test_the_file_ingests(tmp_path):
    from openchargeback.config import Config
    from openchargeback.ingest.focus import ingest_focus_file

    part = ('BillingPeriodStart,BilledCost,Tags\n2026-11-01T00:00:00Z,10,'
            '"{""pi_email"": ""a@x.edu""}"\n')
    assert pull(FakeAzure(parts=[part, part]), tmp_path, "--months", "1") == 0
    result = ingest_focus_file(next(tmp_path.glob("*.csv")), "azure-research", None, Config(), None,
                               dry_run=True)
    assert (result.total_rows, result.total_cost, result.errors) == (2, 20.0, [])


def test_a_contributor_gets_an_export_without_an_identity(tmp_path):
    az = FakeAzure(can_grant=False)
    assert pull(az, tmp_path, "--months", "1") == 0
    assert ["identity" in p for p in az.puts] == [True, False]


def test_a_failed_run_is_retried(tmp_path):
    az = FakeAzure(statuses=["Failed", "Completed"])
    assert pull(az, tmp_path, "--months", "1") == 0
    assert len(az.runs) == 2


def test_a_run_that_keeps_failing_stops(tmp_path, capsys):
    assert pull(FakeAzure(statuses=["Failed"]), tmp_path, "--months", "1") == 1
    assert "2026-11 export failed" in capsys.readouterr().err


@pytest.mark.parametrize(("az", "why"), [
    (FakeAzure(off_by=1), "but Azure says"),
    (FakeAzure(parts=[HEADER + TAGGED, "BilledCost,Tags\n1,{}\n"]), "same columns"),
])
def test_a_download_that_does_not_add_up_writes_nothing(tmp_path, capsys, az, why):
    assert pull(az, tmp_path, "--months", "1") == 1
    assert why in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []


def test_a_month_without_data_is_said_out_loud(tmp_path, capsys):
    assert pull(FakeAzure(statuses=["DataNotAvailable"]), tmp_path, "--months", "1") == 0
    assert "Azure has no data" in capsys.readouterr().out


def test_nothing_is_created_without_a_yes(tmp_path):
    az = FakeAzure()
    assert pull(az, tmp_path, answer="") == 1
    assert all(c[0] == "account" or c[:3] == ["rest", "--method", "get"] for c in az.calls)


def test_your_own_storage_account_is_not_recreated(tmp_path):
    az = FakeAzure()
    assert pull(az, tmp_path, "--months", "1", "--storage-account", "mine",
                "--storage-group", "rg") == 0
    assert not [c for c in az.calls if c[0] == "group" or c[:3] == ["storage", "account", "create"]]


def test_pay_as_you_go_is_warned_about(tmp_path, capsys):
    pull(FakeAzure(offer="PayAsYouGo_2014-09-01"), tmp_path, answer="n")
    assert "doesn't offer FOCUS" in capsys.readouterr().out
