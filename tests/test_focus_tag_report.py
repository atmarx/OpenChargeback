"""tools/azure/focus_tag_report.py: the reader that judges the Azure tag-behavior test."""

import csv
import gzip
import importlib.util
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType

import pytest

REPO = Path(__file__).resolve().parent.parent


def _load() -> ModuleType:
    path = REPO / "tools" / "azure" / "focus_tag_report.py"
    spec = importlib.util.spec_from_file_location("focus_tag_report", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # dataclasses resolve annotations through sys.modules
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


# --- AWS shape: hourly rows, matched by resource id, one key ------------------

VOL = "arn:aws:ec2:us-east-1:111122223333:volume/vol-0abc"


def _write_aws(folder: Path, hours: dict[str, str]) -> None:
    """Hourly rows for one volume.  `hours` maps ISO hour -> raw Tags cell."""
    folder.mkdir(parents=True)
    with gzip.open(folder / "ocb-tagtest-00001.csv.gz", "wt", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["ChargePeriodStart", "ResourceId", "Tags"])
        w.writeheader()
        for hour, tags in hours.items():
            w.writerow({"ChargePeriodStart": hour, "ResourceId": VOL, "Tags": tags})
        w.writerow({"ChargePeriodStart": "2027-01-05T01:00:00Z", "ResourceId": "vol-other",
                    "Tags": json.dumps({"ocb_test_direct": "after"})})


def test_resource_id_and_keys_fold_hourly_rows_into_days(tmp_path, capsys):
    a = json.dumps({"ocb_test_direct": "before"})
    b = json.dumps({"ocb_test_direct": "after"})
    _write_aws(tmp_path / "s", {"2027-01-05T00:00:00Z": a, "2027-01-05T13:00:00Z": a,
                                "2027-01-08T02:00:00Z": b})
    snap = ftr.load(tmp_path / "s", None, resource_ids=["VOL-0ABC"], keys=("ocb_test_direct",))
    assert snap == {("2027-01-05", "vol-0abc"): {"ocb_test_direct": {"before"}},
                    ("2027-01-08", "vol-0abc"): {"ocb_test_direct": {"after"}}}
    flip = datetime(2027, 1, 7, tzinfo=UTC)
    assert ftr.report([tmp_path / "s"], None, flip, keys=("ocb_test_direct",),
                      resource_ids=["vol-0abc"]) == 0
    out = capsys.readouterr().out
    assert "ocb_test_direct  POINT-IN-TIME" in out
    assert "3 matched rows, 0 empty, 0 not JSON" in out


def test_diagnostics_catch_a_tags_cell_ocb_cannot_read(tmp_path, capsys):
    _write_aws(tmp_path / "s", {"2027-01-05T00:00:00Z": "{ocb_test_direct=before}",
                                "2027-01-05T01:00:00Z": ""})
    snap, diag = ftr.load_with_diagnostics(tmp_path / "s", None, ["vol-0abc"], ("ocb_test_direct",))
    assert (diag.rows, diag.empty_cells, diag.unparsed_cells) == (2, 1, 1)
    assert diag.unparsed_sample == "{ocb_test_direct=before}"
    ftr.report([tmp_path / "s"], None, datetime(2027, 1, 7, tzinfo=UTC),
               keys=("ocb_test_direct",), resource_ids=["vol-0abc"])
    out = capsys.readouterr().out
    assert "EVERY non-empty Tags cell failed to parse" in out
    assert "ABSENT" in out


def test_diagnostics_name_a_prefixed_key(tmp_path, capsys):
    _write_aws(tmp_path / "s", {"2027-01-05T00:00:00Z": json.dumps({"user:ocb_test_direct": "before"})})
    _, diag = ftr.load_with_diagnostics(tmp_path / "s", None, ["vol-0abc"], ("ocb_test_direct",))
    assert diag.prefixed_keys == {"user:ocb_test_direct": 1}
    ftr.report([tmp_path / "s"], None, datetime(2027, 1, 7, tzinfo=UTC),
               keys=("ocb_test_direct",), resource_ids=["vol-0abc"])
    assert "Prefixed key 'user:ocb_test_direct' on 1 row(s)" in capsys.readouterr().out


def test_main_needs_a_filter(tmp_path):
    with pytest.raises(SystemExit):
        ftr.main(["--flip", "2027-01-07T00:00:00Z", str(tmp_path)])
