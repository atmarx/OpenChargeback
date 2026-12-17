"""Read Azure FOCUS exports and say what happened to tags on usage from before a change.

Companion to tag-behavior-test.sh.  That script tags a scratch resource group
and one public IP with three keys, then changes all three mid-month:

  ocb_test_inherit  on the RG only        reaches usage only via tag inheritance
  ocb_test_direct   on the resource only  a plain resource tag
  ocb_test_both     on both (rg-*, res-*) shows which one wins

Point this at one or more downloaded export folders (oldest first) and the
flip time.  For each day *before* the flip it shows the tag values the export
carries.  If a day from before the flip shows the new value, the export
rewrote history.  With two folders (a snapshot taken just before the flip and
one taken days after) it also shows whether the same pre-flip rows changed
between snapshots.  That comparison is the strongest evidence.

    python3 focus_tag_report.py --rg rg-ocb-tagtest --flip 2027-01-09T15:00:00Z \\
        snapshots/pre-flip snapshots/day-3

Stdlib only.  Reads *.csv and *.csv.gz recursively.  Rows are matched to the RG by
x_ResourceGroupName, or failing that by /resourceGroups/<rg>/ in ResourceId.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import io
import json
import sys
from collections import defaultdict
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

KEYS = ("ocb_test_inherit", "ocb_test_direct", "ocb_test_both")

# (day, resource) -> key -> set of values seen on that day's rows ("" = absent)
Snapshot = dict[tuple[str, str], dict[str, set[str]]]


def _open_text(path: Path) -> io.TextIOBase:
    if path.suffix == ".gz":
        return io.TextIOWrapper(gzip.open(path, "rb"), encoding="utf-8-sig", newline="")
    return open(path, encoding="utf-8-sig", newline="")  # noqa: SIM115 - closed by caller


def _rows(folder: Path) -> Iterator[dict[str, str]]:
    files = sorted(p for p in folder.rglob("*") if p.name.endswith((".csv", ".csv.gz")))
    if not files:
        raise SystemExit(f"no .csv or .csv.gz files under {folder}")
    for f in files:
        with _open_text(f) as fh:
            yield from csv.DictReader(fh)


def _tags(raw: str) -> dict[str, str]:
    """FOCUS Tags is a JSON object.  Azure tag keys are case-insensitive, so fold them."""
    if not raw or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {str(k).lower(): str(v) for k, v in parsed.items()}


def _in_rg(row: dict[str, str], rg: str) -> bool:
    name = (row.get("x_ResourceGroupName") or "").lower()
    if name:
        return name == rg
    return f"/resourcegroups/{rg}/" in (row.get("ResourceId") or "").lower()


def load(folder: Path, rg: str) -> Snapshot:
    snap: Snapshot = defaultdict(lambda: {k: set() for k in KEYS})
    for row in _rows(folder):
        if not _in_rg(row, rg.lower()):
            continue
        day = (row.get("ChargePeriodStart") or "")[:10]
        resource = row.get("ResourceName") or (row.get("ResourceId") or "?").rsplit("/", 1)[-1]
        tags = _tags(row.get("Tags") or "")
        for k in KEYS:
            snap[(day, resource)][k].add(tags.get(k, ""))
    return dict(snap)


def _show(values: set[str]) -> str:
    return "|".join(sorted(v or "(absent)" for v in values))


def verdict(key: str, values: set[str]) -> str:
    """What the pre-flip values of one key say about Azure's behavior."""
    vals = {v for v in values if v}
    if not vals:
        if key == "ocb_test_inherit":
            return "ABSENT: tag inheritance is off, or hasn't applied yet (allow 24h)"
        return "ABSENT: the tag never reached the export"
    if key == "ocb_test_both":
        if vals <= {"res-before", "res-after"}:
            return "the resource tag wins (default precedence)"
        if vals <= {"rg-before", "rg-after"}:
            return "the inherited RG tag wins (preferContainerTags is on)"
        return f"MIXED: {sorted(vals)}"
    after = {v for v in vals if v.endswith("after")}
    if not after:
        return "POINT-IN-TIME: pre-flip usage kept the old value"
    if after == vals:
        return "REWRITTEN: pre-flip usage now carries the new value"
    return f"MIXED: {sorted(vals)}"


def report(folders: list[Path], rg: str, flip: datetime) -> int:
    flip_day = flip.date().isoformat()
    snaps = [(f, load(f, rg)) for f in folders]

    for folder, snap in snaps:
        print(f"\n== {folder}  ({len(snap)} resource-days in {rg})")
        print(f"   {'day':<10}  {'resource':<24}  " + "  ".join(f"{k[9:]:<22}" for k in KEYS))
        for (day, res), vals in sorted(snap.items()):
            when = "pre " if day < flip_day else ("flip" if day == flip_day else "post")
            cols = "  ".join(f"{_show(vals[k]):<22}" for k in KEYS)
            print(f"   {day:<10}  {res[:24]:<24}  {cols}  {when}")

    latest = snaps[-1][1]
    pre = {dr: v for dr, v in latest.items() if dr[0] < flip_day}
    if not pre:
        print(f"\nNo usage dated before {flip_day} in the latest export.  Nothing to judge yet.")
        return 1

    print(f"\n== Verdict from the latest export, {len(pre)} resource-days before {flip_day}")
    for k in KEYS:
        seen: set[str] = set().union(*(v[k] for v in pre.values()))
        print(f"   {k:<17} {verdict(k, seen)}")

    if len(snaps) > 1:
        first = snaps[0][1]
        print(f"\n== Same pre-flip rows: {snaps[0][0]}  ->  {snaps[-1][0]}")
        changed = 0
        for dr in sorted(set(first) & set(pre)):
            for k in KEYS:
                if first[dr][k] != pre[dr][k]:
                    changed += 1
                    print(f"   {dr[0]} {dr[1]} {k}: {_show(first[dr][k])} -> {_show(pre[dr][k])}")
        common = len(set(first) & set(pre))
        if not common:
            print("   The two snapshots share no pre-flip days.  Take the first one before the flip.")
        elif not changed:
            print(f"   {common} pre-flip resource-days, unchanged between snapshots: history held.")
    return 0


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--rg", required=True, help="the test resource group's name")
    ap.add_argument("--flip", required=True, help="when the tags were changed, ISO 8601 UTC")
    ap.add_argument("folders", nargs="+", type=Path, help="export snapshot folders, oldest first")
    args = ap.parse_args(argv)
    flip = datetime.fromisoformat(args.flip.replace("Z", "+00:00")).astimezone(UTC)
    return report(args.folders, args.rg, flip)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
