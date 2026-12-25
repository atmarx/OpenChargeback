"""Read FOCUS exports and say what happened to tags on usage from before a change.

Companion to tools/azure/tag-behavior-test.sh and tools/aws/tag-behavior-test.sh.
Those scripts tag scratch resources, then change the tag values mid-month.  The
Azure test uses three keys:

  ocb_test_inherit  on the RG only        reaches usage only via tag inheritance
  ocb_test_direct   on the resource only  a plain resource tag
  ocb_test_both     on both (rg-*, res-*) shows which one wins

The AWS test uses only ocb_test_direct (pass --keys ocb_test_direct).

Point this at one or more downloaded export folders (oldest first) and the
flip time.  For each day *before* the flip it shows the tag values the export
carries.  If a day from before the flip shows the new value, the export
rewrote history.  With two folders (a snapshot taken just before the flip and
one taken days after) it also shows whether the same pre-flip rows changed
between snapshots.  That comparison is the strongest evidence.

It also reports on the raw Tags cells, which is what OCB's parser sees: how
many cells failed to parse as JSON (with one sample), and any key that carries
a test key with a prefix (e.g. ``user:ocb_test_direct``).  OCB reads a Tags
cell with json.loads and matches the keys in tag_mapping, so either finding
means OCB would refuse those rows until tag_mapping or delivery is adjusted.

    python3 focus_tag_report.py --rg rg-ocb-tagtest --flip 2027-01-09T15:00:00Z \\
        snapshots/pre-flip snapshots/day-3
    python3 focus_tag_report.py --resource-id vol-0abc --resource-id eipalloc-0def \\
        --keys ocb_test_direct --flip 2027-01-09T15:00:00Z snap1 snap2

Stdlib only.  Reads *.csv and *.csv.gz recursively.  Hourly rows are folded
into days: a day's cell shows every value seen in that day's rows.  Rows are
matched by --rg (x_ResourceGroupName, or /resourceGroups/<rg>/ in ResourceId)
or by --resource-id (a substring of ResourceId; repeatable).
"""

from __future__ import annotations

import argparse
import csv
import gzip
import io
import json
import sys
from collections import Counter, defaultdict
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

KEYS = ("ocb_test_inherit", "ocb_test_direct", "ocb_test_both")

# (day, resource) -> key -> set of values seen on that day's rows ("" = absent)
Snapshot = dict[tuple[str, str], dict[str, set[str]]]


@dataclass
class Diagnostics:
    """What the raw Tags cells look like, before any interpretation."""

    rows: int = 0
    empty_cells: int = 0
    unparsed_cells: int = 0
    unparsed_sample: str = ""
    prefixed_keys: Counter[str] = field(default_factory=Counter)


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


def _parse(raw: str) -> dict[str, str] | None:
    """A Tags cell as OCB would read it: a JSON object, keys case-folded.  None = unparseable."""
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    return {str(k).lower(): str(v) for k, v in parsed.items()}


def _tags(raw: str) -> dict[str, str]:
    """FOCUS Tags is a JSON object.  Tag keys are folded, since Azure's are case-insensitive."""
    if not raw or not raw.strip():
        return {}
    return _parse(raw) or {}


def _matches(row: dict[str, str], rg: str | None, resource_ids: Sequence[str]) -> bool:
    rid = (row.get("ResourceId") or "").lower()
    if resource_ids and any(r.lower() in rid for r in resource_ids):
        return True
    if rg:
        name = (row.get("x_ResourceGroupName") or "").lower()
        if name:
            return name == rg.lower()
        return f"/resourcegroups/{rg.lower()}/" in rid
    return False


def load_with_diagnostics(
    folder: Path,
    rg: str | None = None,
    resource_ids: Sequence[str] = (),
    keys: Sequence[str] = KEYS,
) -> tuple[Snapshot, Diagnostics]:
    snap: Snapshot = defaultdict(lambda: {k: set() for k in keys})
    diag = Diagnostics()
    for row in _rows(folder):
        if not _matches(row, rg, resource_ids):
            continue
        diag.rows += 1
        raw = row.get("Tags") or ""
        if not raw.strip():
            diag.empty_cells += 1
            tags: dict[str, str] = {}
        else:
            parsed = _parse(raw)
            if parsed is None:
                diag.unparsed_cells += 1
                diag.unparsed_sample = diag.unparsed_sample or raw[:300]
                tags = {}
            else:
                tags = parsed
        for tag_key in tags:
            if any(k in tag_key and k != tag_key for k in keys):
                diag.prefixed_keys[tag_key] += 1
        day = (row.get("ChargePeriodStart") or "")[:10]
        resource = row.get("ResourceName") or (row.get("ResourceId") or "?").rsplit("/", 1)[-1]
        for k in keys:
            snap[(day, resource)][k].add(tags.get(k, ""))
    return dict(snap), diag


def load(
    folder: Path,
    rg: str | None = None,
    resource_ids: Sequence[str] = (),
    keys: Sequence[str] = KEYS,
) -> Snapshot:
    return load_with_diagnostics(folder, rg, resource_ids, keys)[0]


def _show(values: set[str]) -> str:
    return "|".join(sorted(v or "(absent)" for v in values))


def verdict(key: str, values: set[str]) -> str:
    """What the pre-flip values of one key say about the provider's behavior."""
    vals = {v for v in values if v}
    if not vals:
        if key == "ocb_test_inherit":
            return "ABSENT: tag inheritance is off, or hasn't applied yet (allow 24h)"
        return "ABSENT: the tag never reached the export (activated?  prefixed?  see diagnostics)"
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


def _label(key: str) -> str:
    return key[len("ocb_test_") :] if key.startswith("ocb_test_") else key


def _print_diagnostics(folder: Path, diag: Diagnostics) -> None:
    print(f"   Tags cells: {diag.rows} matched rows, {diag.empty_cells} empty, "
          f"{diag.unparsed_cells} not JSON")
    if diag.unparsed_cells:
        print(f"   A cell that isn't JSON (OCB would refuse the row): {diag.unparsed_sample!r}")
        if diag.unparsed_cells == diag.rows - diag.empty_cells:
            print("   EVERY non-empty Tags cell failed to parse.  OCB would refuse every one "
                  f"of those rows in {folder}.  Do not go live until delivery converts this column to JSON.")
    for key, n in sorted(diag.prefixed_keys.items()):
        print(f"   Prefixed key {key!r} on {n} row(s).  OCB matches bare keys: set tag_mapping "
              "to the key exactly as it appears here.")


def report(
    folders: list[Path],
    rg: str | None,
    flip: datetime,
    keys: Sequence[str] = KEYS,
    resource_ids: Sequence[str] = (),
) -> int:
    flip_day = flip.date().isoformat()
    snaps = []
    for f in folders:
        snap, diag = load_with_diagnostics(f, rg, resource_ids, keys)
        snaps.append((f, snap, diag))

    for folder, snap, diag in snaps:
        print(f"\n== {folder}  ({len(snap)} resource-days matched)")
        _print_diagnostics(folder, diag)
        print(f"   {'day':<10}  {'resource':<24}  " + "  ".join(f"{_label(k):<22}" for k in keys))
        for (day, res), vals in sorted(snap.items()):
            when = "pre " if day < flip_day else ("flip" if day == flip_day else "post")
            cols = "  ".join(f"{_show(vals[k]):<22}" for k in keys)
            print(f"   {day:<10}  {res[:24]:<24}  {cols}  {when}")

    latest = snaps[-1][1]
    pre = {dr: v for dr, v in latest.items() if dr[0] < flip_day}
    if not pre:
        print(f"\nNo usage dated before {flip_day} in the latest export.  Nothing to judge yet.")
        return 1

    print(f"\n== Verdict from the latest export, {len(pre)} resource-days before {flip_day}")
    width = max(len(k) for k in keys) + 1
    for k in keys:
        seen: set[str] = set().union(*(v[k] for v in pre.values()))
        print(f"   {k:<{width}} {verdict(k, seen)}")

    if len(snaps) > 1:
        first = snaps[0][1]
        print(f"\n== Same pre-flip rows: {snaps[0][0]}  ->  {snaps[-1][0]}")
        changed = 0
        for dr in sorted(set(first) & set(pre)):
            for k in keys:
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
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--rg", help="the test resource group's name (Azure)")
    ap.add_argument("--resource-id", action="append", default=[], dest="resource_ids",
                    help="substring of ResourceId to match; repeatable (AWS: vol-..., eipalloc-...)")
    ap.add_argument("--keys", default=",".join(KEYS),
                    help=f"comma-separated tag keys to judge (default: {','.join(KEYS)})")
    ap.add_argument("--flip", required=True, help="when the tags were changed, ISO 8601 UTC")
    ap.add_argument("folders", nargs="+", type=Path, help="export snapshot folders, oldest first")
    args = ap.parse_args(argv)
    if not args.rg and not args.resource_ids:
        ap.error("give --rg or at least one --resource-id")
    keys = tuple(k.strip().lower() for k in args.keys.split(",") if k.strip())
    flip = datetime.fromisoformat(args.flip.replace("Z", "+00:00")).astimezone(UTC)
    return report(args.folders, args.rg, flip, keys=keys, resource_ids=args.resource_ids)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
