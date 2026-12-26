"""tools/azure/tag_audit.py: which subscriptions are ready to be billed.

az is faked throughout.  The rule that matters most: a check that couldn't run
must never read as a pass.
"""

import csv
import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPO = Path(__file__).resolve().parent.parent


def _load() -> ModuleType:
    path = REPO / "tools" / "azure" / "tag_audit.py"
    spec = importlib.util.spec_from_file_location("tag_audit", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


ta = _load()
SUB = "11111111-1111-1111-1111-111111111111"
GOOD = {"pi_email": "smith@example.edu", "project_id": "genomics", "fund_org": "123456-1234"}
INHERIT_ON = {"value": [{"kind": "taginheritance", "properties": {"preferContainerTags": False}}]}
EXPORT_ON = {"value": [{"name": "focus", "properties": {
    "definition": {"type": "FocusCost"}, "schedule": {"status": "Active"}}}]}


class FakeAz:
    """Answers like az would.  An AzError as an answer is raised."""

    def __init__(self, **answers: Any) -> None:
        self.answers: dict[str, Any] = {
            "accounts": [{"id": SUB, "name": "research", "state": "Enabled"}],
            "sub_tags": {"properties": {"tags": {}}},
            "groups": [{"name": "rg-a", "tags": dict(GOOD)}],
            "resources": [{"name": "vm1", "resourceGroup": "RG-A", "tags": None}],
            "settings": INHERIT_ON,
            "exports": EXPORT_ON,
            **answers,
        }
        self.calls: list[list[str]] = []

    def __call__(self, args: Any) -> Any:
        self.calls.append(list(args))
        url = args[-1]
        key = {"account": "accounts", "tag": "sub_tags", "group": "groups",
               "resource": "resources"}.get(args[0]) or (
                   "settings" if "/settings?" in url else "exports")
        answer = self.answers[key]
        if isinstance(answer, Exception):
            raise answer
        return answer


def audit(az: FakeAz, **kwargs: Any) -> Any:
    return ta.audit_subscription(SUB, "", az.answers["accounts"], az, **kwargs)


def found(report: Any) -> list[tuple[str, str, str]]:
    return [(f.severity, f.check, f.tag) for f in report.findings]


def test_a_fully_tagged_subscription_passes():
    report = audit(FakeAz())
    assert (report.status, report.findings) == ("PASS", [])
    assert (report.groups_ok, report.groups) == (1, 1)


@pytest.mark.parametrize("value", [None, "", "   "])
def test_a_missing_or_blank_tag_fails(value):
    report = audit(FakeAz(groups=[{"name": "rg-a", "tags": {**GOOD, "pi_email": value}}]))
    assert found(report) == [("FAIL", "missing tag", "pi_email")]
    assert report.groups_ok == 0


def test_the_subscription_fills_in_what_the_group_lacks():
    tags = {k: v for k, v in GOOD.items() if k != "fund_org"}
    report = audit(FakeAz(groups=[{"name": "rg-a", "tags": tags}],
                          sub_tags={"properties": {"tags": {"fund_org": "999999-0001"}}}))
    assert report.status == "PASS"


def test_a_group_whose_resources_are_all_tagged_only_warns():
    report = audit(FakeAz(groups=[{"name": "rg-a", "tags": None}], resources=[
        {"name": "vm1", "resourceGroup": "rg-a", "tags": dict(GOOD)}]))
    assert {(s, c) for s, c, _ in found(report)} == {("WARNING", "tag only on resources")}


def test_one_untagged_resource_in_an_untagged_group_fails():
    report = audit(FakeAz(groups=[{"name": "rg-a", "tags": None}], resources=[
        {"name": "vm1", "resourceGroup": "rg-a", "tags": dict(GOOD)},
        {"name": "vm2", "resourceGroup": "rg-a", "tags": {}}]))
    assert report.status == "FAIL"
    assert "1 of 2 resource(s)" in report.findings[0].detail


def test_an_untagged_empty_group_warns():
    report = audit(FakeAz(groups=[{"name": "rg-a", "tags": {}}], resources=[]))
    assert report.status == "WARNING"


def test_a_resource_that_overrides_its_group_is_named():
    report = audit(FakeAz(resources=[
        {"name": "vm1", "resourceGroup": "rg-a", "tags": {"fund_org": "000000-0000"}}]))
    assert found(report) == [("WARNING", "resource overrides its group", "fund_org")]
    assert report.findings[0].resource == "vm1"


def test_unusable_values_fail():
    report = audit(
        FakeAz(groups=[{"name": "rg-a", "tags": {**GOOD, "pi_email": "smith", "fund_org": "TBD"}}]),
        fund_org_pattern=ta.re.compile(r"^\d{6}-\d{4}$"))
    assert found(report) == [("FAIL", "unusable value", "fund_org"),
                             ("FAIL", "unusable value", "pi_email")]


def test_tag_case_follows_the_importer():
    agree = {"PI_Email": GOOD["pi_email"], "project_id": "p", "fund_org": "f"}
    assert found(audit(FakeAz(groups=[{"name": "rg-a", "tags": agree}]))) == [
        ("WARNING", "tag spelling", "pi_email")]
    disagree = {**agree, "Pi_email": "other@example.edu"}
    assert found(audit(FakeAz(groups=[{"name": "rg-a", "tags": disagree}]))) == [
        ("FAIL", "missing tag", "pi_email")]


def test_inheritance_not_set_here_is_unknown_not_a_pass():
    report = audit(FakeAz(settings={"value": []}))
    assert found(report) == [("COULD NOT CHECK", "tag inheritance", "")]


def test_highest_scope_wins_is_a_warning():
    prefer = {"value": [{"kind": "taginheritance", "properties": {"preferContainerTags": True}}]}
    assert audit(FakeAz(settings=prefer)).status == "WARNING"


@pytest.mark.parametrize("listing", [
    {"value": []},
    {"value": [{"name": "x", "properties": {"definition": {"type": "ActualCost"}}}]},
    {"value": [{"name": "x", "properties": {"definition": {"type": "FocusCost"},
                                            "schedule": {"status": "Inactive"}}}]},
])
def test_no_active_focus_export_is_a_warning(listing):
    assert found(audit(FakeAz(exports=listing))) == [("WARNING", "FOCUS export", "")]


@pytest.mark.parametrize("call", ["sub_tags", "groups", "resources", "settings", "exports"])
def test_a_call_that_fails_is_never_a_pass(call):
    report = audit(FakeAz(**{call: ta.AzError("AuthorizationFailed")}))
    assert report.status == "COULD NOT CHECK"
    assert ta.exit_code([report]) == 2


def test_missing_tags_still_fail_when_resources_cannot_be_listed():
    report = audit(FakeAz(groups=[{"name": "rg-a", "tags": {}}], resources=ta.AzError("denied")))
    assert report.status == "FAIL"


def test_subscription_list_takes_comments_labels_and_repeats():
    text = "\ufeff# ours\nresearch, Research Computing\n\nRESEARCH\nabc\n"
    assert ta.read_subscription_list(text) == [("research", "Research Computing"), ("abc", "")]


def test_end_to_end_writes_both_reports_and_only_reads(tmp_path, capsys):
    az = FakeAz(
        accounts=[{"id": SUB, "name": "research", "state": "Enabled"},
                  {"id": "2", "name": "forgotten <b>", "state": "Enabled"}],
        groups=[{"name": "rg-a", "tags": {**GOOD, "pi_email": "=HYPERLINK(1)"}}])
    subs = tmp_path / "subs.txt"
    subs.write_text("research, College\nnowhere\n")
    assert ta.main([str(subs), "--out", str(tmp_path / "out")], az=az) == 1

    page = next((tmp_path / "out").glob("*.html")).read_text(encoding="utf-8")
    assert "0 of 2 subscriptions passed" in page
    assert "forgotten &lt;b&gt;" in page and "forgotten <b>" not in page
    with next((tmp_path / "out").glob("*.csv")).open(encoding="utf-8-sig") as fh:
        rows = list(csv.DictReader(fh))
    assert {r["subscription"]: r["result"] for r in rows} == {
        "research": "FAIL", "nowhere": "COULD NOT CHECK"}
    assert rows[0]["value"] == "'=HYPERLINK(1)"
    assert "nowhere" in capsys.readouterr().out

    for call in az.calls:
        assert call[1] == "list" or call[:3] == ["rest", "--method", "get"], call


def test_not_signed_in_says_so(tmp_path, capsys):
    subs = tmp_path / "subs.txt"
    subs.write_text("research\n")
    assert ta.main([str(subs)], az=FakeAz(accounts=ta.AzError("Please run az login"))) == 2
    assert "az login" in capsys.readouterr().err
