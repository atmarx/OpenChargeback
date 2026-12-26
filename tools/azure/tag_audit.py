#!/usr/bin/env python3
"""Audit the chargeback tags on a list of Azure subscriptions.

Give it the subscriptions that SHOULD be tagged.  For each one it checks what
decides whether January's rows can be billed to anyone:

- every resource group ends up with the required tags, on itself or from the
  subscription
- the values are usable (not blank, pi_email is an address, fund_org matches
  your pattern if you give one)
- no resource carries its own copy that quietly overrides its group
- Cost Management tag inheritance is on, without which a resource group's tags
  never reach the bill
- an active FOCUS export exists

It writes an HTML report to read and a CSV to work from.  It only reads: every
command it runs is an `az ... list`, or a GET through `az rest`.

    az login
    python3 tag_audit.py subscriptions.txt
    python3 tag_audit.py subscriptions.txt --fund-org-pattern '^\\d{6}-\\d{4}$'

subscriptions.txt has one subscription per line, by ID or exact name, with an
optional comma and a label.  Lines starting with # are ignored.

    00000000-0000-0000-0000-000000000000, College of Science
    research-prod, Research Computing

A check that couldn't run is reported as "could not check", never as a pass.
Exit code: 0 everything passed, 1 something failed, 2 nothing failed but
something could not be checked.

Needs Python 3.9+ and the Azure CLI, signed in with Reader and Cost Management
Reader on each subscription.
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

API = "2026-06-01"  # Cost Management exports + settings, as in tag-behavior-test.sh
REQUIRED = ("pi_email", "project_id", "fund_org")

FAIL = "FAIL"
UNKNOWN = "COULD NOT CHECK"
WARN = "WARNING"
PASS = "PASS"
_ORDER = {FAIL: 0, UNKNOWN: 1, WARN: 2, PASS: 3}

# Runs one az command and returns its parsed JSON.  Swapped out in tests.
AzRunner = Callable[[Sequence[str]], Any]


class AzError(Exception):
    """An az command failed, with the first useful line of what it said."""


@dataclass
class Finding:
    severity: str
    check: str
    detail: str
    fix: str = ""
    group: str = ""
    resource: str = ""
    tag: str = ""
    value: str = ""


@dataclass
class SubscriptionReport:
    asked_for: str
    label: str = ""
    sub_id: str = ""
    name: str = ""
    groups: int = 0
    groups_ok: int = 0
    resources: int = 0
    findings: list[Finding] = field(default_factory=list)

    @property
    def status(self) -> str:
        """The worst finding decides.  No findings at all is a pass."""
        return min((f.severity for f in self.findings), key=_ORDER.__getitem__, default=PASS)

    @property
    def title(self) -> str:
        return self.name or self.asked_for


def run_az(args: Sequence[str]) -> Any:
    """Run az and parse its JSON.  Finds az.cmd on Windows too."""
    exe = shutil.which("az")
    if exe is None:
        raise AzError("the Azure CLI (az) isn't installed or isn't on PATH")
    try:
        done = subprocess.run(
            [exe, *args, "--output", "json", "--only-show-errors"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300,
        )
    except subprocess.TimeoutExpired as e:
        raise AzError("az gave no answer in 5 minutes") from e
    if done.returncode != 0:
        lines = [ln.strip() for ln in done.stderr.splitlines() if ln.strip()]
        raise AzError(lines[0][:300] if lines else f"az exited with code {done.returncode}")
    try:
        return json.loads(done.stdout) if done.stdout.strip() else None
    except json.JSONDecodeError as e:
        raise AzError("az returned something that isn't JSON") from e


def read_subscription_list(text: str) -> list[tuple[str, str]]:
    """(id or name, label) for each line, skipping blanks, comments and repeats."""
    wanted: list[tuple[str, str]] = []
    seen: set[str] = set()
    for line in text.lstrip("\ufeff").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, _, label = line.partition(",")
        key = key.strip().strip('"')
        if key and key.lower() not in seen:
            seen.add(key.lower())
            wanted.append((key, label.strip().strip('"')))
    return wanted


def lookup(tags: dict[str, Any] | None, key: str) -> tuple[str, str]:
    """(value, problem) for one tag, the way OpenChargeback's importer reads it.

    An exact key wins.  Otherwise spellings that differ only by case count as
    the tag when they agree, and as missing when they don't.
    """
    tags = tags or {}
    if key in tags:
        return str(tags[key] or "").strip(), ""
    variants = {k: str(v or "").strip() for k, v in tags.items() if k.lower() == key.lower()}
    if not variants:
        return "", ""
    spelled = ", ".join(sorted(variants))
    if len(set(variants.values())) > 1:
        return "", f"spelled several ways with different values ({spelled})"
    return next(iter(variants.values())), f"spelled {spelled}, expected {key}"


def value_problem(key: str, value: str, fund_org_pattern: re.Pattern[str] | None) -> str:
    """Why a value that is present still wouldn't bill cleanly, or ''."""
    if key == "pi_email" and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", value):
        return "isn't an email address"
    if key == "fund_org" and fund_org_pattern and not fund_org_pattern.search(value):
        return "doesn't match the fund_org pattern"
    return ""


def audit_tags(
    report: SubscriptionReport,
    sub_tags: dict[str, Any],
    groups: list[dict[str, Any]],
    resources: list[dict[str, Any]] | None,
    required: Sequence[str],
    fund_org_pattern: re.Pattern[str] | None,
) -> None:
    """Resolve each required tag the way the bill will, and record what's wrong.

    The order is resource, then resource group, then subscription.  Microsoft
    says a resource's own tag wins by default, and that with
    preferContainerTags off "the lowest scope tags will be applied".
    """
    by_group: dict[str, list[dict[str, Any]]] = {}
    for res in resources or []:
        by_group.setdefault(str(res.get("resourceGroup") or "").lower(), []).append(res)

    report.groups = len(groups)
    report.resources = len(resources or [])
    for group in sorted(groups, key=lambda g: str(g.get("name", "")).lower()):
        name = str(group.get("name", ""))
        members = by_group.get(name.lower(), [])
        clean = True
        for key in required:
            value, spelling = lookup(group.get("tags"), key)
            where = "resource group"
            if not value:
                inherited, sub_spelling = lookup(sub_tags, key)
                if inherited:
                    value, spelling, where = inherited, sub_spelling, "subscription"

            if value:
                problem = value_problem(key, value, fund_org_pattern)
                if problem:
                    clean = False
                    report.findings.append(Finding(
                        FAIL, "unusable value", f"{key} on the {where} {problem}",
                        f"Correct {key} on the {where}", name, "", key, value))
                if spelling:
                    report.findings.append(Finding(
                        WARN, "tag spelling", f"{key} on the {where} is {spelling}",
                        f"Rename the tag to {key}", name, "", key, value))
            else:
                uncovered = [r for r in members if not lookup(r.get("tags"), key)[0]]
                note = f" ({spelling})" if spelling else ""
                fix = f"Set {key} on the resource group"
                if resources is None:
                    clean = False
                    report.findings.append(Finding(
                        FAIL, "missing tag", f"No {key} on the group or subscription{note}",
                        fix, name, "", key))
                elif uncovered:
                    clean = False
                    report.findings.append(Finding(
                        FAIL, "missing tag",
                        f"No {key}{note}: {len(uncovered)} of {len(members)} resource(s) "
                        "would bill without it", fix, name, "", key))
                elif members:
                    report.findings.append(Finding(
                        WARN, "tag only on resources",
                        f"{key} is on every resource but not the group, so the next "
                        "resource won't have it", fix, name, "", key))
                else:
                    report.findings.append(Finding(
                        WARN, "missing tag, empty group",
                        f"No {key}{note}.  Nothing is in the group yet", fix, name, "", key))

            for res in members:
                own, _ = lookup(res.get("tags"), key)
                if not own:
                    continue
                res_name = str(res.get("name", ""))
                problem = value_problem(key, own, fund_org_pattern)
                if problem:
                    clean = False
                    report.findings.append(Finding(
                        FAIL, "unusable value", f"{key} on the resource {problem}",
                        f"Correct or remove {key} on the resource", name, res_name, key, own))
                elif value and own != value:
                    report.findings.append(Finding(
                        WARN, "resource overrides its group",
                        f"The resource says {own!r}; its {where} says {value!r}.  "
                        "The resource wins",
                        "Remove the resource's copy unless it really is funded differently",
                        name, res_name, key, own))
        report.groups_ok += clean


def check_inheritance(settings: Any) -> Finding | None:
    """Judge the subscription's Cost Management tag inheritance setting."""
    items = settings.get("value", []) if isinstance(settings, dict) else []
    for item in items:
        if str(item.get("kind") or item.get("name") or "").lower() != "taginheritance":
            continue
        if (item.get("properties") or {}).get("preferContainerTags"):
            return Finding(
                WARN, "tag inheritance",
                "On, but set so the highest scope wins: a subscription tag overrides "
                "a resource group's", "Turn off the option to use the subscription or "
                "resource group tag, unless that's what you want")
        return None
    # Microsoft doesn't document what an unconfigured scope returns, and the
    # setting can also live on the billing account, which this can't see.
    return Finding(
        UNKNOWN, "tag inheritance",
        "Not set on this subscription.  It may be on at the billing account or profile.  "
        "If it isn't, resource group tags never reach the bill",
        "Cost Management > Settings > Tag inheritance, or ask whoever holds the billing account")


def check_exports(listing: Any) -> Finding | None:
    """Look for an active FOCUS export on the subscription."""
    focus = [
        e for e in (listing.get("value", []) if isinstance(listing, dict) else [])
        if str(((e.get("properties") or {}).get("definition") or {}).get("type", "")).lower()
        == "focuscost"
    ]
    if not focus:
        return Finding(
            WARN, "FOCUS export",
            "None on this subscription.  Fine only if a billing-account export covers it",
            "Create a FOCUS export (see docs/integrations/azure/README.md)")
    active = [
        e for e in focus
        if str(((e["properties"]).get("schedule") or {}).get("status", "")).lower() == "active"
    ]
    if not active:
        names = ", ".join(sorted(str(e.get("name", "?")) for e in focus))
        return Finding(WARN, "FOCUS export", f"Exists ({names}), but its schedule isn't active",
                       "Turn the export's schedule on")
    return None


def audit_subscription(
    asked_for: str,
    label: str,
    accounts: list[dict[str, Any]],
    az: AzRunner,
    required: Sequence[str] = REQUIRED,
    fund_org_pattern: re.Pattern[str] | None = None,
) -> SubscriptionReport:
    """Run every check on one subscription.  A failed call becomes a finding."""
    report = SubscriptionReport(asked_for, label)
    matches = [a for a in accounts if str(a.get("id", "")).lower() == asked_for.lower()] or [
        a for a in accounts if str(a.get("name", "")).lower() == asked_for.lower()
    ]
    if len(matches) != 1:
        why = ("This login can't see it" if not matches
               else f"{len(matches)} subscriptions have this name")
        report.findings.append(Finding(
            UNKNOWN, "access", why,
            "Check the spelling, or get Reader on it" if not matches else "List it by ID"))
        return report

    account = matches[0]
    report.sub_id, report.name = str(account["id"]), str(account.get("name", ""))
    if str(account.get("state", "Enabled")).lower() != "enabled":
        report.findings.append(Finding(
            WARN, "subscription state", f"The subscription is {account.get('state')}"))

    scope = f"/subscriptions/{report.sub_id}"
    cost = f"https://management.azure.com{scope}/providers/Microsoft.CostManagement"

    def fetch(check: str, args: Sequence[str]) -> tuple[bool, Any]:
        try:
            return True, az(args)
        except AzError as e:
            report.findings.append(Finding(UNKNOWN, check, str(e)))
            return False, None

    ok_sub, sub_raw = fetch("subscription tags", ["tag", "list", "--resource-id", scope])
    ok_groups, groups = fetch("resource groups", ["group", "list", "--subscription", report.sub_id])
    ok_res, resources = fetch("resources", ["resource", "list", "--subscription", report.sub_id])
    if ok_groups:
        sub_tags = ((sub_raw or {}).get("properties") or {}).get("tags") or {} if ok_sub else {}
        audit_tags(report, sub_tags, groups or [], (resources or []) if ok_res else None,
                   required, fund_org_pattern)

    ok, settings = fetch(
        "tag inheritance", ["rest", "--method", "get", "--url", f"{cost}/settings?api-version={API}"])
    if ok and (finding := check_inheritance(settings)):
        report.findings.append(finding)
    ok, listing = fetch(
        "FOCUS export", ["rest", "--method", "get", "--url", f"{cost}/exports?api-version={API}"])
    if ok and (finding := check_exports(listing)):
        report.findings.append(finding)

    report.findings.sort(key=lambda f: (_ORDER[f.severity], f.group.lower(), f.resource, f.tag))
    return report


def _csv_text(value: str) -> str:
    """Tag values are typed by people, so don't let one run as a formula in Excel."""
    return "'" + value if value[:1] in ("=", "+", "-", "@", "\t", "\r") else value


def write_csv(path: Path, reports: list[SubscriptionReport]) -> None:
    """One row per finding, and one PASS row for a subscription with none."""
    with path.open("w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.writer(fh)
        writer.writerow(["subscription", "subscription_id", "label", "result", "check",
                         "resource_group", "resource", "tag", "value", "detail", "fix"])
        for r in reports:
            for f in r.findings or [Finding(PASS, "all checks", "")]:
                writer.writerow([_csv_text(v) for v in (
                    r.title, r.sub_id, r.label, f.severity, f.check, f.group, f.resource,
                    f.tag, f.value, f.detail, f.fix)])


_STYLE = """
body{font:15px/1.5 system-ui,sans-serif;max-width:1100px;margin:2rem auto;padding:0 1rem;
color:#1c2430;background:#fff}
table{border-collapse:collapse;width:100%;margin:.75rem 0 2rem}
th,td{text-align:left;vertical-align:top;padding:.45rem .6rem;border-bottom:1px solid #d5dae1;
overflow-wrap:anywhere}
th{font-size:13px;color:#4d5866}
.s{font-weight:600;white-space:nowrap}
.FAIL{color:#a4161a}.WARNING{color:#7a4b00}.PASS{color:#1b6b3a}.COULD{color:#4a4a8a}
.muted{color:#4d5866}
"""


def render_html(
    reports: list[SubscriptionReport], unlisted: list[str], required: Sequence[str], today: date
) -> str:
    """A self-contained page: the summary first, then each subscription's findings."""
    e = html.escape

    def status(s: str) -> str:
        return f'<span class="s {s.split()[0]}">{s}</span>'

    passed = sum(r.status in (PASS, WARN) for r in reports)
    out = [
        '<!doctype html><html lang="en"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width,initial-scale=1">',
        f"<title>Tag audit {today}</title><style>{_STYLE}</style></head><body>",
        f"<h1>Chargeback tag audit, {today}</h1>",
        f"<p><strong>{passed} of {len(reports)} subscriptions passed.</strong>  "
        f"Required tags: {e(', '.join(required))}.  A subscription passes when nothing failed "
        "and every check could run; it may still have warnings.</p>",
        "<table><tr><th>Subscription</th><th>Label</th><th>Result</th>"
        "<th>Resource groups OK</th><th>Resources seen</th></tr>",
    ]
    for r in reports:
        out.append(
            f"<tr><td>{e(r.title)}</td><td>{e(r.label)}</td><td>{status(r.status)}</td>"
            f"<td>{r.groups_ok} of {r.groups}</td><td>{r.resources}</td></tr>")
    out.append("</table>")
    for r in reports:
        if not r.findings:
            continue
        out.append(f'<h2>{e(r.title)}</h2><p class="muted">{e(r.sub_id or "not found")}</p>')
        out.append("<table><tr><th>Result</th><th>Where</th><th>What</th><th>Fix</th></tr>")
        for f in r.findings:
            where = " / ".join(x for x in (f.group, f.resource) if x) or "subscription"
            value = f'<br><span class="muted">Value: {e(f.value)}</span>' if f.value else ""
            out.append(
                f"<tr><td>{status(f.severity)}</td><td>{e(where)}</td>"
                f"<td><strong>{e(f.check)}</strong><br>{e(f.detail)}{value}</td>"
                f"<td>{e(f.fix)}</td></tr>")
        out.append("</table>")
    if unlisted:
        out.append("<h2>Not on your list</h2><p>This login can also see these enabled "
                   "subscriptions.  They weren't audited.</p><ul>")
        out.extend(f"<li>{e(name)}</li>" for name in unlisted)
        out.append("</ul>")
    out.append("</body></html>\n")
    return "\n".join(out)


def exit_code(reports: list[SubscriptionReport]) -> int:
    severities = {f.severity for r in reports for f in r.findings}
    return 1 if FAIL in severities else 2 if UNKNOWN in severities else 0


def main(argv: Sequence[str] | None = None, az: AzRunner = run_az) -> int:
    parser = argparse.ArgumentParser(
        description="Audit chargeback tags on a list of Azure subscriptions.  Read-only.")
    parser.add_argument("subscriptions", type=Path, help="file with one subscription per line")
    parser.add_argument("--required", default=",".join(REQUIRED),
                        help="comma-separated tag keys (default: %(default)s)")
    parser.add_argument("--fund-org-pattern", help="regex every fund_org value must match")
    parser.add_argument("--out", type=Path, default=Path("."), help="folder for the reports")
    args = parser.parse_args(argv)

    required = [k.strip() for k in args.required.split(",") if k.strip()]
    if not required:
        parser.error("--required needs at least one tag key")
    try:
        pattern = re.compile(args.fund_org_pattern) if args.fund_org_pattern else None
    except re.error as e:
        parser.error(f"--fund-org-pattern isn't a valid regex: {e}")
    try:
        wanted = read_subscription_list(args.subscriptions.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as e:
        parser.error(f"can't read {args.subscriptions}: {e}")
    if not wanted:
        parser.error(f"{args.subscriptions} lists no subscriptions")

    try:
        accounts = az(["account", "list", "--all"]) or []
    except AzError as e:
        print(f"Can't list subscriptions: {e}\nIs `az login` done?", file=sys.stderr)
        return 2

    # A few at a time: quicker than one by one, gentle on Azure's rate limits.
    with ThreadPoolExecutor(max_workers=4) as pool:
        reports = list(pool.map(
            lambda w: audit_subscription(w[0], w[1], accounts, az, required, pattern), wanted))

    audited = {r.sub_id for r in reports}
    unlisted = sorted(
        str(a.get("name", a.get("id"))) for a in accounts
        if a.get("id") not in audited and str(a.get("state", "")).lower() == "enabled")

    today = date.today()
    args.out.mkdir(parents=True, exist_ok=True)
    html_path = args.out / f"tag-audit-{today}.html"
    csv_path = args.out / f"tag-audit-{today}.csv"
    html_path.write_text(render_html(reports, unlisted, required, today), encoding="utf-8")
    write_csv(csv_path, reports)

    for r in reports:
        count = f"{r.groups_ok} of {r.groups} groups OK" if r.sub_id else r.findings[0].detail
        print(f"{r.status:<16} {r.title}  ({count})")
    if unlisted:
        print(f"\nNot on your list, not audited: {', '.join(unlisted)}")
    print(f"\nReport: {html_path}\nWork list: {csv_path}")
    return exit_code(reports)


if __name__ == "__main__":
    sys.exit(main())
