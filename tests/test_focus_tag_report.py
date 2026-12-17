"""tools/azure/focus_tag_report.py: the reader that judges the Azure tag-behavior test."""

import csv
import gzip
import importlib.util
import json
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType

REPO = Path(__file__).resolve().parent.parent


def _load() -> ModuleType:
    path = REPO / "tools" / "azure" / "focus_tag_report.py"
    spec = importlib.util.spec_from_file_location("focus_tag_report", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ftr = _load()
RG = "rg-ocb-tagtest"
PIP = f"/subscriptions/0000/resourceGroups/{RG}/providers/Microsoft.Network/publicIPAddresses/pip-ocb-tagtest"


def _write(folder: Path, days: dict[str, dict[str, str]], gz: bool = False) -> None:
    """One FOCUS-shaped row per day for the test IP, plus a row from another RG."""
    folder.mkdir(parents=True)
    fields = ["ChargePeriodStart", "ResourceId", "ResourceName", "x_ResourceGroupName", "Tags"]
    rows = [
        {"ChargePeriodStart": f"{d}T00:00:00Z", "ResourceId": PIP, "ResourceName": "pip-ocb-tagtest",
         "x_ResourceGroupName": RG.upper(), "Tags": json.dumps(t)}
        for d, t in days.items()
    ]
    rows.append({"ChargePeriodStart": "2027-01-05T00:00:00Z", "ResourceId": "/x/other",
                 "ResourceName": "other", "x_ResourceGroupName": "rg-other",
                 "Tags": json.dumps({"ocb_test_inherit": "after"})})
    path = folder / ("part0.csv.gz" if gz else "part0.csv")
    with (gzip.open(path, "wt", newline="") if gz else open(path, "w", newline="")) as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)


BEFORE = {"ocb_test_inherit": "before", "ocb_test_direct": "before", "ocb_test_both": "res-before"}
AFTER = {"ocb_test_inherit": "after", "ocb_test_direct": "after", "ocb_test_both": "res-after"}
# Inheritance rewrote the pre-flip day; the resource tag held.  Keys arrive in mixed case.
REWRITTEN_PRE = {"OCB_Test_Inherit": "after", "ocb_test_direct": "before", "ocb_test_both": "res-before"}


def test_verdicts_name_each_behavior():
    assert ftr.verdict("ocb_test_inherit", {"before"}).startswith("POINT-IN-TIME")
    assert ftr.verdict("ocb_test_inherit", {"after"}).startswith("REWRITTEN")
    assert ftr.verdict("ocb_test_inherit", {""}).startswith("ABSENT: tag inheritance is off")
    assert ftr.verdict("ocb_test_direct", {"before", "after"}).startswith("MIXED")
    assert "resource tag wins" in ftr.verdict("ocb_test_both", {"res-before"})
    assert "inherited RG tag wins" in ftr.verdict("ocb_test_both", {"rg-after"})


def test_load_matches_the_rg_case_insensitively_and_ignores_other_rgs(tmp_path):
    _write(tmp_path / "s", {"2027-01-05": BEFORE}, gz=True)
    snap = ftr.load(tmp_path / "s", RG)
    assert list(snap) == [("2027-01-05", "pip-ocb-tagtest")]
    assert snap[("2027-01-05", "pip-ocb-tagtest")]["ocb_test_inherit"] == {"before"}


def test_two_snapshots_show_the_rewrite(tmp_path, capsys):
    _write(tmp_path / "pre-flip", {"2027-01-05": BEFORE, "2027-01-06": BEFORE})
    _write(tmp_path / "day-3", {"2027-01-05": REWRITTEN_PRE, "2027-01-06": REWRITTEN_PRE,
                                "2027-01-08": AFTER})
    flip = datetime(2027, 1, 7, 15, tzinfo=UTC)
    assert ftr.report([tmp_path / "pre-flip", tmp_path / "day-3"], RG, flip) == 0
    out = capsys.readouterr().out
    assert "ocb_test_inherit  REWRITTEN" in out
    assert "ocb_test_direct   POINT-IN-TIME" in out
    assert "2027-01-05 pip-ocb-tagtest ocb_test_inherit: before -> after" in out


def test_no_pre_flip_usage_is_not_a_verdict(tmp_path, capsys):
    _write(tmp_path / "s", {"2027-01-08": AFTER})
    assert ftr.report([tmp_path / "s"], RG, datetime(2027, 1, 7, tzinfo=UTC)) == 1
    assert "Nothing to judge yet" in capsys.readouterr().out
