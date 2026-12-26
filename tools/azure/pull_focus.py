#!/usr/bin/env python3
"""Pull the last few months of FOCUS cost data for one Azure subscription.

    az login
    python3 pull_focus.py --subscription research-prod --months 3

You get one CSV per month, joined from however many parts Azure split it into,
ready for `openchargeback ingest`.

Azure has no "just give me the FOCUS file" call.  It writes cost exports to a
storage account, so this script:

1. makes a small private storage account (or uses yours: --storage-account)
2. creates one export, ocb-focus-pull, with no schedule
3. runs it once per month asked for, and waits
4. downloads each month, checks the row counts against Azure's manifest, and
   joins the parts
5. deletes the export.  The storage account stays, with the raw files in it

It asks before creating anything.  Contributor on the subscription should be
enough; Owner also works.  The storage costs pennies.  Pay-as-you-go
subscriptions can't export FOCUS at all.

Needs Python 3.9+ and the Azure CLI.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any

API = "2026-06-01"  # as in tag-behavior-test.sh; FocusCost needs 2025-03-01 or later
EXPORT = "ocb-focus-pull"
GROUP = "rg-ocb-focus-export"
CONTAINER = "ocb-focus"
FOLDER = "pull"
NO_DATA = ("DataNotAvailable", "NewDataNotAvailable")
BROKEN = ("Failed", "Timeout")
NO_FOCUS_OFFERS = ("payasyougo", "freetrial", "azureforstudents", "sponsored")

AzRunner = Callable[[Sequence[str]], Any]


class AzError(Exception):
    """An az command failed, with the first useful line of what it said."""


class PullError(Exception):
    """The pull can't continue, or what came back can't be trusted."""


def run_az(args: Sequence[str]) -> Any:
    """Run az and parse its JSON.  Finds az.cmd on Windows too."""
    exe = shutil.which("az")
    if exe is None:
        raise AzError("the Azure CLI (az) isn't installed or isn't on PATH")
    try:
        done = subprocess.run(
            [exe, *args, "--output", "json", "--only-show-errors"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900,
        )
    except subprocess.TimeoutExpired as e:
        raise AzError("az gave no answer in 15 minutes") from e
    if done.returncode != 0:
        lines = [ln.strip() for ln in done.stderr.splitlines() if ln.strip()]
        raise AzError(lines[0][:400] if lines else f"az exited with code {done.returncode}")
    try:
        return json.loads(done.stdout) if done.stdout.strip() else None
    except json.JSONDecodeError as e:
        raise AzError("az returned something that isn't JSON") from e


def months_back(count: int, today: date, include_current: bool = False) -> list[tuple[date, date]]:
    """(first day, last day) of the last `count` full months, oldest first.

    One calendar month at a time, because that's the most one export run takes.
    """
    spans = []
    end = today.replace(day=1) - timedelta(days=1)
    for _ in range(count):
        spans.append((end.replace(day=1), end))
        end = end.replace(day=1) - timedelta(days=1)
    spans.reverse()
    if include_current:
        spans.append((today.replace(day=1), today))
    return spans


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "subscription"


@dataclass
class MonthResult:
    month: str
    path: Path | None = None
    rows: int = 0
    billed: float = 0.0
    untagged_rows: int = 0
    untagged_billed: float = 0.0
    note: str = ""


class Puller:
    """One subscription, one storage account, one temporary export."""

    def __init__(
        self, az: AzRunner, sub: dict[str, Any], account: str, group: str, auth_mode: str,
        focus_version: str, say: Callable[[str], None] = print,
        sleep: Callable[[float], None] = time.sleep, wait_minutes: int = 240,
    ) -> None:
        self.az, self.say, self.sleep = az, say, sleep
        self.sub_id, self.sub_name = str(sub["id"]), str(sub.get("name", sub["id"]))
        self.account, self.group, self.auth_mode = account, group, auth_mode
        self.focus_version = focus_version
        self.polls = wait_minutes * 2
        self.url = (f"https://management.azure.com/subscriptions/{self.sub_id}"
                    f"/providers/Microsoft.CostManagement/exports/{EXPORT}")

    # -- Azure calls ------------------------------------------------------

    def _rest(self, method: str, path: str = "", body: dict[str, Any] | None = None) -> Any:
        args = ["rest", "--method", method, "--url", f"{self.url}{path}?api-version={API}"]
        if body is None:
            return self.az(args)
        # From a file: Windows' az.cmd mangles JSON passed on the command line.
        with tempfile.TemporaryDirectory() as d:
            file = Path(d) / "body.json"
            file.write_text(json.dumps(body), encoding="utf-8")
            return self.az([*args, "--body", f"@{file}"])

    def _blob(self, *args: str) -> Any:
        return self.az(["storage", "blob", *args, "--account-name", self.account,
                        "--container-name", CONTAINER, "--auth-mode", self.auth_mode])

    def create_storage(self, location: str) -> None:
        self.say(f"Creating storage account {self.account} in {self.group}")
        self.az(["group", "create", "--subscription", self.sub_id, "--name", self.group,
                 "--location", location, "--tags", "purpose=ocb-focus-pull"])
        self.az(["storage", "account", "create", "--subscription", self.sub_id,
                 "--resource-group", self.group, "--name", self.account, "--location", location,
                 "--sku", "Standard_LRS", "--kind", "StorageV2", "--min-tls-version", "TLS1_2",
                 "--allow-blob-public-access", "false"])

    def create_export(self, first_month: tuple[date, date]) -> None:
        """Create the export, writing as itself if we may grant that, else without.

        Only someone who can assign roles (an Owner) can let the export's own
        identity write to the storage account.  A Contributor can't, so the
        export is then created without an identity, which the API allows.
        """
        self.az(["provider", "register", "--subscription", self.sub_id,
                 "--namespace", "Microsoft.CostManagementExports", "--wait"])
        storage_id = str(self.az(["storage", "account", "show", "--subscription", self.sub_id,
                                  "--resource-group", self.group, "--name", self.account])["id"])
        self.az(["storage", "container", "create", "--name", CONTAINER,
                 "--account-name", self.account, "--auth-mode", self.auth_mode])
        self.delete_export()
        body: dict[str, Any] = {"properties": {
            "exportDescription": "One-off FOCUS pull by OpenChargeback's pull_focus.py",
            "definition": {
                "type": "FocusCost", "timeframe": "Custom", "timePeriod": _period(first_month),
                "dataSet": {"granularity": "Daily",
                            "configuration": {"dataVersion": self.focus_version}},
            },
            "deliveryInfo": {"destination": {
                "type": "AzureBlob", "resourceId": storage_id,
                "container": CONTAINER, "rootFolderPath": FOLDER}},
            "format": "Csv", "compressionMode": "none", "partitionData": True,
            "dataOverwriteBehavior": "CreateNewReport",
            "schedule": {"status": "Inactive"},
        }}
        try:
            made = self._rest("put", body={
                "identity": {"type": "SystemAssigned"}, "location": "global", **body})
            principal = str(((made or {}).get("identity") or {}).get("principalId") or "")
            if not principal:
                raise AzError("the export came back without an identity")
            self.az(["role", "assignment", "create", "--assignee-object-id", principal,
                     "--assignee-principal-type", "ServicePrincipal",
                     "--role", "Storage Blob Data Contributor",
                     "--scope", f"{storage_id}/blobServices/default/containers/{CONTAINER}"])
        except AzError as e:
            self.say(f"The export can't have its own identity here ({e}).\n"
                     "That's normal without Owner.  Creating it without one.")
            self.delete_export()
            self._rest("put", body=body)

    def delete_export(self) -> None:
        """Remove the export definition.  Files it already wrote stay put."""
        try:
            self._rest("delete")
        except AzError as e:
            if "notfound" not in str(e).lower().replace(" ", ""):
                raise

    def _history(self) -> dict[str, dict[str, Any]]:
        listing = self._rest("get", "/runHistory") or {}
        return {str(r.get("id") or r.get("name")): r.get("properties") or {}
                for r in listing.get("value", [])}

    def start(self, span: tuple[date, date]) -> str:
        """Start one month's run and return the ID Azure gives it."""
        before = set(self._history())
        self._rest("post", "/run", {"timePeriod": _period(span)})
        for _ in range(20):
            new = set(self._history()) - before
            if new:
                return new.pop()
            self.sleep(15)
        raise PullError(f"Azure accepted the run for {span[0]:%Y-%m} but never listed it")

    def wait(self, run_id: str, span: tuple[date, date], retries: int = 3) -> dict[str, Any] | None:
        """The finished run's details, or None when Azure has no data for it."""
        for _ in range(self.polls):
            run = self._history().get(run_id, {})
            status = str(run.get("status", ""))
            if status == "Completed":
                return run
            if status in NO_DATA:
                return None
            if status in BROKEN:
                error = run.get("error") or {}
                why = error.get("message") or error.get("code") or status
                if not retries:
                    raise PullError(f"The {span[0]:%Y-%m} export failed: {why}")
                # A role granted a minute ago may not have reached storage yet.
                self.say(f"  {span[0]:%Y-%m} failed ({why}).  Trying again in 2 minutes")
                self.sleep(120)
                return self.wait(self.start(span), span, retries - 1)
            self.sleep(30)
        raise PullError(f"The {span[0]:%Y-%m} export is still running after "
                        f"{self.polls // 2} minutes.  Try again later")

    # -- Files ------------------------------------------------------------

    def download(self, run: dict[str, Any], span: tuple[date, date], out: Path) -> MonthResult:
        """Fetch exactly the files in the run's manifest and join them."""
        month = f"{span[0]:%Y-%m}"
        wanted = str(run.get("manifestFile") or run.get("fileName") or "").strip("/")
        if not wanted:
            raise PullError(f"Azure didn't say where it put {month}")
        names = [str(b["name"]) for b in self._blob("list", "--prefix", f"{FOLDER}/") or []]
        # The path may or may not start with the container name.
        run_dirs = {n.rsplit("/", 1)[0] for n in names if wanted == n or wanted.endswith("/" + n)}
        manifests = [n for n in names if n.rsplit("/", 1)[0] in run_dirs
                     and n.endswith("manifest.json")]
        if len(manifests) != 1:
            raise PullError(f"Found {len(manifests)} manifests for {month}, expected 1 ({wanted})")

        with tempfile.TemporaryDirectory() as d:
            local = Path(d) / "manifest.json"
            self._blob("download", "--name", manifests[0], "--file", str(local))
            blobs = json.loads(local.read_text(encoding="utf-8-sig")).get("blobs") or []
            parts = []
            for i, blob in enumerate(blobs):
                part = Path(d) / f"{i}.csv"
                self._blob("download", "--name", str(blob["blobName"]), "--file", str(part))
                parts.append((part, blob.get("dataRowCount")))
            return join_parts(parts, month, out / f"azure-{slug(self.sub_name)}-{month}.csv")

    def pull(self, spans: list[tuple[date, date]], out: Path) -> list[MonthResult]:
        out.mkdir(parents=True, exist_ok=True)
        self.create_export(spans[0])
        runs = []
        for span in spans:
            runs.append((span, self.start(span)))
            self.say(f"Asked Azure for {span[0]:%Y-%m}")
        self.say("Waiting.  This can take minutes or a few hours")
        results = []
        for span, run_id in runs:
            run = self.wait(run_id, span)
            if run is None:
                results.append(MonthResult(f"{span[0]:%Y-%m}", note="Azure has no data"))
            else:
                results.append(self.download(run, span, out))
            self.say(f"Got {results[-1].month}")
        self.delete_export()
        return results


def _period(span: tuple[date, date]) -> dict[str, str]:
    return {"from": f"{span[0]}T00:00:00Z", "to": f"{span[1]}T23:59:59Z"}


def _number(text: str | None) -> float:
    try:
        return float(text or 0)
    except ValueError:
        return 0.0


def _has_pi(cell: str | None) -> bool:
    try:
        tags = json.loads(cell or "{}")
    except json.JSONDecodeError:
        return False
    return isinstance(tags, dict) and any(
        k.lower() == "pi_email" and str(v or "").strip() for k, v in tags.items())


def join_parts(parts: list[tuple[Path, Any]], month: str, dest: Path) -> MonthResult:
    """Join a month's parts into one CSV with one header, and count what's in it.

    OpenChargeback keeps look-alike rows apart only within one file, so parts
    imported separately can overwrite each other.  A count that disagrees with
    Azure's manifest stops here, before anyone bills from a short file.
    """
    result = MonthResult(month)
    header: list[str] | None = None
    joined = io.StringIO()
    writer = csv.writer(joined, lineterminator="\n")
    for part, expected in parts:
        rows = 0
        with part.open(newline="", encoding="utf-8-sig") as fh:
            reader = csv.reader(fh)
            columns = next(reader, None)
            if columns is None:
                if expected:
                    raise PullError(f"{month}: a part is empty, but should have {expected} rows")
                continue
            if header is None:
                header = columns
                writer.writerow(header)
            elif columns != header:
                raise PullError(f"{month}: the parts don't have the same columns")
            for values in reader:
                rows += 1
                writer.writerow(values)
                row = dict(zip(columns, values))  # noqa: B905  # strict= needs 3.10
                cost = _number(row.get("BilledCost"))
                result.billed += cost
                if not _has_pi(row.get("Tags")):
                    result.untagged_rows += 1
                    result.untagged_billed += cost
        if expected is not None and rows != int(expected):
            raise PullError(f"{month}: a part has {rows} rows, but Azure says {expected}")
        result.rows += rows
    if not result.rows:
        result.note = "Azure sent no rows"
        return result
    dest.write_bytes(joined.getvalue().encode("utf-8"))
    result.path = dest
    return result


def find_subscription(accounts: list[dict[str, Any]], wanted: str) -> dict[str, Any]:
    by_id = [a for a in accounts if str(a.get("id", "")).lower() == wanted.lower()]
    found = by_id or [a for a in accounts if str(a.get("name", "")).lower() == wanted.lower()]
    if len(found) != 1:
        raise PullError(f"This login can't see a subscription called {wanted!r}" if not found
                        else f"{len(found)} subscriptions are called {wanted!r}.  Use the ID")
    return found[0]


def main(
    argv: Sequence[str] | None = None, az: AzRunner = run_az,
    sleep: Callable[[float], None] = time.sleep, ask: Callable[[str], str] = input,
    today: date | None = None,
) -> int:
    parser = argparse.ArgumentParser(
        description="Pull the last few months of FOCUS cost data for one Azure subscription.")
    parser.add_argument("--subscription", required=True, help="subscription ID or exact name")
    parser.add_argument("--months", type=int, default=3, help="full months back (default: 3)")
    parser.add_argument("--include-current", action="store_true",
                        help="also pull this month so far")
    parser.add_argument("--out", type=Path, default=Path("focus-data"), help="folder for the CSVs")
    parser.add_argument("--storage-account", help="use this storage account instead of making one")
    parser.add_argument("--storage-group", help="resource group of --storage-account")
    parser.add_argument("--location", default="eastus", help="region for a new storage account")
    parser.add_argument("--auth-mode", choices=("key", "login"), default="key",
                        help="how to read storage: key suits Contributor; login needs a "
                             "Storage Blob Data role (default: key)")
    parser.add_argument("--focus-version", default="1.0r2", help="FOCUS dataset version")
    parser.add_argument("--yes", action="store_true", help="don't ask before creating things")
    args = parser.parse_args(argv)
    if not 1 <= args.months <= 84:
        parser.error("--months must be 1 to 84 (Azure keeps up to 7 years)")
    if bool(args.storage_account) != bool(args.storage_group):
        parser.error("--storage-account and --storage-group go together")

    try:
        sub = find_subscription(az(["account", "list"]) or [], args.subscription)
        details = az(["rest", "--method", "get", "--url",
                      f"https://management.azure.com/subscriptions/{sub['id']}"
                      "?api-version=2022-12-01"]) or {}
        offer = str((details.get("subscriptionPolicies") or {}).get("quotaId", ""))
        if offer.lower().startswith(NO_FOCUS_OFFERS):
            print(f"Warning: this looks like a {offer.split('_')[0]} subscription.  Azure "
                  "doesn't offer FOCUS exports on those, so this will probably be refused.")

        # The same subscription always gets the same name, so a rerun reuses it.
        digest = hashlib.sha256(str(sub["id"]).lower().encode()).hexdigest()[:12]
        account = args.storage_account or f"ocbfocus{digest}"
        puller = Puller(az, sub, account, args.storage_group or GROUP, args.auth_mode,
                        args.focus_version, sleep=sleep)
        spans = months_back(args.months, today or date.today(), args.include_current)
        print(f"Subscription: {puller.sub_name} ({puller.sub_id})")
        print(f"Months:       {spans[0][0]:%Y-%m} to {spans[-1][0]:%Y-%m}")
        where = "existing" if args.storage_account else "new, or reused from an earlier run"
        print(f"Will use:     storage account {account} in {puller.group} ({where}),")
        print(f"              and a temporary export named {EXPORT}")
        if not args.yes and ask("Go ahead? [y/N] ").strip().lower() not in ("y", "yes"):
            print("Nothing was created.")
            return 1

        if not args.storage_account:
            puller.create_storage(args.location)
        results = puller.pull(spans, args.out)
    except (AzError, PullError) as e:
        print(f"\nStopped: {e}", file=sys.stderr)
        return 1

    print(f"\n{'Month':<9}{'Rows':>9}{'Billed':>14}{'No pi_email':>14}  File")
    for r in results:
        print(f"{r.month:<9}{r.rows:>9,}{r.billed:>14,.2f}{r.untagged_billed:>14,.2f}  "
              f"{r.path or r.note}")
    print("\n'No pi_email' is the cost OpenChargeback would refuse because nobody is tagged.")
    if not args.storage_account:
        print(f"The raw files are still in storage.  Done with them?  "
              f"az group delete --subscription {puller.sub_id} --name {GROUP}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
