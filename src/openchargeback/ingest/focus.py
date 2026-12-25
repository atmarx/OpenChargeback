"""FOCUS CSV file parser and ingester."""

import json
import math
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

import pandas as pd

from .. import patterns as patterns_engine
from ..config import Config
from ..db.repository import (
    Charge,
    Database,
    Import,
    PeriodLockedError,
    period_locked_remedy,
)
from ..patterns import PatternError
from .base import BaseIngester, IngestResult

# FOCUS specification column names
FOCUS_COLUMNS = {
    "BillingPeriodStart": "billing_period_start",
    "BillingPeriodEnd": "billing_period_end",
    "ChargePeriodStart": "charge_period_start",
    "ChargePeriodEnd": "charge_period_end",
    "ChargeCategory": "charge_category",
    "SkuId": "sku_id",
    "ListCost": "list_cost",
    "ContractedCost": "contracted_cost",
    "BilledCost": "billed_cost",
    "EffectiveCost": "effective_cost",
    "ResourceId": "resource_id",
    "ResourceName": "resource_name",
    "ServiceName": "service_name",
    "Tags": "tags",
}


@lru_cache(maxsize=4096)
def extract_period_from_date(date_str: str) -> str:
    """Extract YYYY-MM period from a date string.

    Cached because this is a pure function of the string and a billing file
    asks it the same question over and over -- a month's export has at most a
    handful of distinct BillingPeriodStart values across tens of thousands of
    rows.  Uncached, ``pd.to_datetime`` re-guesses the date format for every
    single row, which was two thirds of the wall time of a 15 MB import.

    Args:
        date_str: Date in various formats (YYYY-MM-DD, ISO 8601, etc.)

    Returns:
        Period string in YYYY-MM format.
    """
    # Handle various date formats
    if not date_str:
        return ""

    period = ""
    # Try to parse as pandas datetime
    try:
        dt = pd.to_datetime(date_str)
        period = f"{dt.year:04d}-{dt.month:02d}"
    except Exception:
        # Fallback: try to extract YYYY-MM from string
        if len(date_str) >= 7:
            period = date_str[:7]

    # Only accept a well-formed YYYY-MM in a sane range.  Without this, a
    # value like "notadate" slid through the fallback as period "notadat" and
    # got minted as a real billing month with real dollars under it.
    if re.fullmatch(r"(19|20)\d{2}-(0[1-9]|1[0-2])", period):
        return period
    return ""


def _tags_cell_problem(text: str) -> str | None:
    """Why a Tags cell can't be read as tags, or None when it can.

    JSON of the wrong shape (a list of key/value pairs, a doubly encoded
    string) gets its own message.  Reported as a missing tag, it sends someone
    to fix tagging that was never broken.
    """
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        return "Tags is not valid JSON"
    if value is not None and not isinstance(value, dict):
        return 'Tags is JSON but not an object like {"key": "value"}'
    return None


def _missing_pi_email(tags: dict[str, Any], tag_key: str) -> str:
    """The missing-pi_email error, naming a prefixed key if that's the cause.

    Some exports prefix user tags (``user:pi_email``).  The tag is there and
    ``tag_mapping`` just doesn't name it, so say which key to put in it.
    """
    message = "Missing pi_email tag"
    suffix = f":{tag_key}".lower()
    for key in tags.get("raw", {}):
        if str(key).lower().endswith(suffix):
            return f"{message} (found {key!r}: set tag_mapping.pi_email to that key)"
    return message


def parse_tags(tags_value: str | dict[str, Any] | None, tag_mapping: dict[str, str]) -> dict[str, Any]:
    """Parse tags from FOCUS file.

    Args:
        tags_value: Raw tags value (JSON string or dict).
        tag_mapping: Mapping of internal field names to tag keys.

    Returns:
        Dict with extracted tag values.
    """
    if tags_value is None:
        return {}

    # Parse JSON if string
    if isinstance(tags_value, str):
        try:
            tags = json.loads(tags_value)
        except json.JSONDecodeError:
            return {}
    else:
        tags = tags_value

    if not isinstance(tags, dict):
        return {}

    # Extract mapped fields.  Azure tag keys are case-insensitive, and its tag
    # inheritance matches them case-sensitively, so one export can carry
    # `Fund_Org` from a resource and `fund_org` from its RG.  An exact key wins.
    # Failing that, case variants that agree are the same tag.  Variants that
    # disagree are left unset, so review flags the row instead of OCB picking
    # a fund.
    result = {"raw": tags}
    folded: dict[str, list[Any]] = {}
    for key, value in tags.items():
        folded.setdefault(str(key).lower(), []).append(value)
    for internal_name, tag_key in tag_mapping.items():
        if tag_key in tags:
            result[internal_name] = tags[tag_key]
            continue
        variants = folded.get(tag_key.lower(), [])
        if variants and all(v == variants[0] for v in variants):
            result[internal_name] = variants[0]

    return result


@lru_cache(maxsize=1024)
def canonical_fund_org(fund_org: str, patterns: tuple[str, ...]) -> str:
    """Let the configured fund/org pattern decide a code's case.

    The validation in ``_check_fund_org_patterns`` matches case-insensitively,
    so ``bio-2024-001`` passes review — and then lands in the ledger as its own
    fund, with its own journal row, next to ``BIO-2024-001``.  Case is not
    OpenChargeback's to invent, but the institution already declared what a
    valid code looks like: if a pattern is written with a definite case, the
    code is conformed to it.  Where no pattern settles the question the value
    is left exactly as tagged, because the string in this column is what gets
    posted to the general ledger.
    """
    if not fund_org or not patterns:
        return fund_org
    # As-tagged first: a value that already satisfies a pattern is never touched.
    for candidate in (fund_org, fund_org.upper(), fund_org.lower()):
        for pattern in patterns:
            try:
                if patterns_engine.match(pattern, candidate):
                    return candidate
            except PatternError:
                continue
    return fund_org


def normalize_tag_values(
    tags: dict[str, Any], fund_org_patterns: tuple[str, ...] = ()
) -> dict[str, Any]:
    """Fold the identity tags so one project stays one project.

    Tags are typed by humans into a cloud console, and the same project
    arrives as ``genomics-sequencing``, ``Genomics-Sequencing`` and
    ``GENOMICS-SEQUENCING`` in the same export.  Read literally those are
    three projects with three statements for one PI, which is worse than
    useless — it is wrong in a way that looks plausible.

    ``pi_email`` and ``project_id`` are identifiers whose case carries no
    meaning, so they fold to lowercase.  ``fund_org`` is deferred to the
    configured pattern (see :func:`canonical_fund_org`) because that string
    is posted to the general ledger.  Every value is stripped: a tag of
    ``"  "`` is an absent tag, and collapsing it to empty is what makes the
    missing-project and missing-fund_org review flags fire on it.

    Mutates and returns ``tags``.  The ``raw`` entry is left untouched — it
    is the vendor's record of what was actually tagged, and it is what the
    charge row keeps in ``raw_tags``.
    """
    for field in ("pi_email", "project_id", "fund_org", "cost_center",
                  "reference_1", "reference_2"):
        value = tags.get(field)
        if not isinstance(value, str):
            continue
        value = value.strip()
        if field in ("pi_email", "project_id"):
            value = value.lower()
        elif field == "fund_org":
            value = canonical_fund_org(value, fund_org_patterns)
        if value:
            tags[field] = value
        else:
            tags.pop(field, None)
    return tags


def _cell(row: Any, name: str) -> str:
    """Read a CSV cell as a string, with NaN/missing collapsing to ''."""
    value = row.get(name, "")
    return "" if pd.isna(value) else str(value)


def _opt_cost(row: Any, field: str) -> float | None:
    """Read an optional cost cell as a float; missing/NaN -> None.

    Raises ValueError/TypeError on an unparseable value (e.g. an Excel-exported
    "1,234.56" with a thousands separator), which the caller turns into a row
    error instead of a crash.
    """
    raw = row.get(field)
    return None if raw is None or pd.isna(raw) else float(raw)


def _readable_cost(row: Any) -> float:
    """BilledCost if it reads as a finite number, else 0.

    For tallying rows OCB doesn't bill.  A refused row's cost is reported
    best-effort: an unreadable one counts as 0 rather than refusing the tally.
    """
    try:
        value = _opt_cost(row, "billed_cost")
    except (ValueError, TypeError):
        return 0.0
    return value if value is not None and math.isfinite(value) else 0.0


def _disambiguate_key_collisions(charges: list[Charge]) -> None:
    """Make natural keys unique within one file's rows for a period.

    FOCUS files legitimately contain rows that collide on (resource_id,
    charge_period_start, charge_category, sku_id) — e.g. resource-less
    service fees, or exports without SkuId. The old behavior let the last
    row silently overwrite the rest. Instead, suffix colliding rows'
    sku_id with '#2', '#3', ... in CONTENT-SORTED order: every row (and
    every dollar) survives, and because the order is derived from content
    rather than file position, re-importing the same data — in any row
    order — maps each row back to the same database identity.
    """
    groups: dict[tuple[str, str, str, str], list[Charge]] = {}
    for charge in charges:
        key = (
            charge.resource_id or "",
            charge.charge_period_start or "",
            charge.charge_category or "",
            charge.sku_id or "",
        )
        groups.setdefault(key, []).append(charge)

    for group in groups.values():
        if len(group) < 2:
            continue
        group.sort(key=lambda c: repr((
            c.billed_cost, c.list_cost, c.contracted_cost, c.effective_cost,
            c.charge_period_end, c.resource_name, c.service_name,
            c.pi_email, c.project_id, c.fund_org,
            c.reference_1, c.reference_2, c.raw_tags,
        )))
        for i, charge in enumerate(group[1:], start=2):
            charge.sku_id = f"{charge.sku_id}#{i}"


class FocusIngester(BaseIngester):
    """Ingester for FOCUS-format CSV files."""

    def _check_flag_patterns(self, fields: list[str]) -> str | None:
        """Check if any field matches the configured flag patterns.

        Args:
            fields: List of field values to check.

        Returns:
            The matching pattern if found, None otherwise.
        """
        if not hasattr(self.config, "review") or not self.config.review.flag_patterns:
            return None

        for pattern in self.config.review.flag_patterns:
            try:
                regex = patterns_engine.compile_pattern(pattern, ignore_case=True)
            except PatternError:
                continue
            for field in fields:
                if field and regex.search(str(field)):
                    return pattern
        return None

    def _check_fund_org_patterns(self, fund_org: str | None) -> bool:
        """Check if fund_org matches the required validation patterns.

        Args:
            fund_org: The fund/org code to validate.

        Returns:
            True if validation passes (matches at least one pattern or no patterns configured),
            False if validation fails.
        """
        if not hasattr(self.config, "review") or not self.config.review.fund_org_patterns:
            return True  # No patterns configured, always passes

        if not fund_org:
            return True  # Missing fund_org is handled separately

        for pattern in self.config.review.fund_org_patterns:
            try:
                if patterns_engine.match(pattern, fund_org, ignore_case=True):
                    return True
            except PatternError:
                continue

        return False  # No patterns matched

    def ingest(
        self,
        file_path: Path,
        source_name: str,
        expected_period: str | None = None,
        original_filename: str | None = None,
    ) -> IngestResult:
        """Ingest FOCUS CSV file.

        Args:
            file_path: Path to FOCUS CSV file.
            source_name: Name of the data source.
            expected_period: Expected billing period for validation.
            original_filename: Original filename (for display, if file_path is a temp file).

        Returns:
            IngestResult with statistics and errors.
        """
        # Use original filename for display, fallback to file_path name
        display_filename = original_filename or file_path.name
        result = IngestResult(error_limit=self.config.imports.max_errors_reported)

        # Read CSV file
        try:
            df = pd.read_csv(file_path)
        except Exception as e:
            result.add_error(f"Failed to read CSV: {e}")
            return result

        # Refuse an oversized file before the per-row work starts.  Everything
        # below this point costs time proportional to the row count, so a file
        # past the ceiling should be rejected with a number the operator can
        # act on rather than left to run into a gateway timeout.
        max_rows = self.config.imports.max_rows_per_file
        if max_rows and len(df) > max_rows:
            result.add_error(
                f"File has {len(df):,} rows, over the {max_rows:,}-row import "
                "limit. No rows imported. Split the export, or raise "
                "imports.max_rows_per_file."
            )
            return result

        # Normalize column names (handle case variations)
        df.columns = df.columns.str.strip()
        column_map = {}
        for focus_col, internal_col in FOCUS_COLUMNS.items():
            # Case-insensitive column matching
            matches = [c for c in df.columns if c.lower() == focus_col.lower()]
            if matches:
                column_map[matches[0]] = internal_col

        df = df.rename(columns=column_map)

        # A file missing the cost or period column would otherwise import every
        # row at $0 (or fail row-by-row) with no headline error — the "mail
        # every PI a $0 statement" trap.  Require the load-bearing columns up
        # front and reject the whole file loudly if any is absent.  Without Tags
        # every row would otherwise fail one at a time as "Missing pi_email tag",
        # which hides the one thing actually wrong with the file.
        required_columns = {
            "billed_cost": "BilledCost",
            "billing_period_start": "BillingPeriodStart",
            "tags": "Tags",
        }
        missing_columns = [
            focus_col
            for internal_col, focus_col in required_columns.items()
            if internal_col not in df.columns
        ]
        if missing_columns:
            result.add_error(
                f"Missing required column(s): {', '.join(missing_columns)}. "
                "No rows imported."
            )
            return result

        # Tag mapping from config
        tag_mapping = {
            "pi_email": self.config.tag_mapping.pi_email,
            "project_id": self.config.tag_mapping.project_id,
            "fund_org": self.config.tag_mapping.fund_org,
            "cost_center": self.config.tag_mapping.cost_center,
        }
        # Add custom reference fields if configured
        if self.config.tag_mapping.reference_1:
            tag_mapping["reference_1"] = self.config.tag_mapping.reference_1
        if self.config.tag_mapping.reference_2:
            tag_mapping["reference_2"] = self.config.tag_mapping.reference_2

        # Hashable for the canonical_fund_org cache, and read once rather than
        # per row.
        review_config = getattr(self.config, "review", None)
        fund_org_patterns = tuple(getattr(review_config, "fund_org_patterns", ()) or ())

        # Get or create source
        source = None
        if self.db and not self.dry_run:
            source = self.db.get_or_create_source(source_name, "file")

        # Track periods and charges
        periods_seen: set[str] = set()
        period_charges: dict[str, list[Charge]] = {}

        # Rows the institution pays for directly (imports.paid_centrally):
        # (rule name, internal column, compiled pattern), tried in order.
        central_rules = [
            (
                rule.name,
                FOCUS_COLUMNS[rule.column],
                patterns_engine.compile_pattern(rule.pattern, ignore_case=True),
            )
            for rule in self.config.imports.paid_centrally
        ]
        # Per period: [rows, cost].  Kept per period because the import log is.
        period_central: dict[str, list[float]] = {}

        # Process each row
        for idx, row in df.iterrows():
            line_num = int(str(idx)) + 2  # Account for header and 0-indexing

            # Extract billing period from BillingPeriodStart
            billing_period_start = row.get("billing_period_start", "")
            if pd.isna(billing_period_start) or not billing_period_start:
                result.reject_row(f"Line {line_num}: Missing BillingPeriodStart", _readable_cost(row))
                continue

            period = extract_period_from_date(str(billing_period_start))
            if not period:
                result.reject_row(f"Line {line_num}: Invalid BillingPeriodStart format", _readable_cost(row))
                continue

            periods_seen.add(period)

            # Paid centrally: matched before tags are even read, so an untagged
            # row is never an error and a tagged one is never billed twice.
            central_rule = next(
                (
                    name
                    for name, column, pattern in central_rules
                    if pattern.search(_cell(row, column))
                ),
                None,
            )
            if central_rule is not None:
                try:
                    central_cost = _opt_cost(row, "billed_cost") or 0.0
                except (ValueError, TypeError):
                    central_cost = float("nan")
                if not math.isfinite(central_cost):
                    result.reject_row(
                        f"Line {line_num}: paid centrally ({central_rule}), but its "
                        "BilledCost is not a number"
                    )
                    continue
                result.add_central(central_rule, central_cost)
                tally = period_central.setdefault(period, [0, 0.0])
                tally[0] += 1
                tally[1] += central_cost
                continue

            # Parse tags
            tags_raw = row.get("tags")
            if pd.isna(tags_raw):
                tags_raw = None
            tags_problem = _tags_cell_problem(tags_raw) if isinstance(tags_raw, str) else None
            if tags_problem:
                result.reject_row(f"Line {line_num}: {tags_problem}", _readable_cost(row))
                continue
            tags = parse_tags(tags_raw, tag_mapping)
            normalize_tag_values(tags, fund_org_patterns)

            # Extract PI email (required)
            pi_email = tags.get("pi_email", "")
            if not pi_email:
                problem = _missing_pi_email(tags, tag_mapping["pi_email"])
                result.reject_row(f"Line {line_num}: {problem}", _readable_cost(row))
                continue

            # Parse cost fields.  An unparseable cost (e.g. an Excel-exported
            # "1,234.56" with a thousands separator) or a non-finite value
            # rejects the row loudly instead of crashing the import or poisoning
            # the money atoms; a *missing* BilledCost value flags the row for
            # review rather than being silently treated as $0.
            cost_missing = False
            try:
                raw_billed = row.get("billed_cost")
                if raw_billed is None or pd.isna(raw_billed):
                    billed_cost = 0.0
                    cost_missing = True
                else:
                    billed_cost = float(raw_billed)

                list_cost = _opt_cost(row, "list_cost")
                contracted_cost = _opt_cost(row, "contracted_cost")
                effective_cost = _opt_cost(row, "effective_cost")
            except (ValueError, TypeError):
                result.reject_row(
                    f"Line {line_num}: a cost column is not a number — remove "
                    "thousands separators like '1,234.56' if this is an Excel re-export",
                    _readable_cost(row),
                )
                continue

            if not all(
                math.isfinite(c)
                for c in (
                    billed_cost,
                    list_cost or 0.0,
                    contracted_cost or 0.0,
                    effective_cost or 0.0,
                )
            ):
                result.reject_row(
                    f"Line {line_num}: cost is not a finite number",
                    _readable_cost(row),
                )
                continue

            # Determine if this row needs review
            needs_review = False
            review_reason = None

            # A blank cost is retained but flagged, never billed as $0 silently.
            if cost_missing:
                needs_review = True
                review_reason = "missing_cost"

            # A pi_email that isn't an address can't be emailed or invoiced.  The
            # OpenAI flat-mode converter writes the literal "unassigned" for an
            # unmapped user; hold such rows for a person instead of billing them.
            if "@" not in pi_email:
                needs_review = True
                review_reason = review_reason or "invalid_pi_email"

            # Check period mismatch
            if expected_period and period != expected_period:
                needs_review = True
                review_reason = review_reason or "period_mismatch"

            # Check for missing required tags
            if not tags.get("project_id"):
                needs_review = True
                review_reason = review_reason or "missing_project"

            if not tags.get("fund_org"):
                needs_review = True
                review_reason = review_reason or "missing_fund_org"

            # Check fund/org validation patterns
            if tags.get("fund_org") and not self._check_fund_org_patterns(tags.get("fund_org")):
                needs_review = True
                review_reason = review_reason or "invalid_fund_org"

            # Check flag patterns against charge fields
            fields_to_check = [
                str(row.get("service_name", "")) if not pd.isna(row.get("service_name")) else "",
                str(row.get("resource_id", "")) if not pd.isna(row.get("resource_id")) else "",
                str(row.get("resource_name", "")) if not pd.isna(row.get("resource_name")) else "",
            ]
            matched_pattern = self._check_flag_patterns(fields_to_check)
            if matched_pattern:
                needs_review = True
                review_reason = review_reason or f"pattern_match:{matched_pattern}"

            # Natural-key components are '' (never None) so SQL UNIQUE
            # semantics and dedup agree on row identity.
            resource_id = _cell(row, "resource_id")
            charge_period_start = _cell(row, "charge_period_start")
            charge_category = _cell(row, "charge_category")
            sku_id = _cell(row, "sku_id")

            # Create charge object
            charge = Charge(
                id=None,
                billing_period_id=0,  # Will be set when inserting
                source_id=source.id if source else 0,
                charge_period_start=charge_period_start,
                charge_period_end=_cell(row, "charge_period_end") or None,
                charge_category=charge_category,
                sku_id=sku_id,
                list_cost=list_cost,
                contracted_cost=contracted_cost,
                billed_cost=billed_cost,
                effective_cost=effective_cost,
                resource_id=resource_id,
                resource_name=_cell(row, "resource_name") or None,
                service_name=_cell(row, "service_name") or None,
                pi_email=pi_email,
                project_id=tags.get("project_id"),
                fund_org=tags.get("fund_org"),
                reference_1=tags.get("reference_1"),
                reference_2=tags.get("reference_2"),
                raw_tags=tags.get("raw"),
                needs_review=needs_review,
                review_reason=review_reason,
            )

            # Group by period
            if period not in period_charges:
                period_charges[period] = []
            period_charges[period].append(charge)

            # Update totals
            result.total_rows += 1
            result.total_cost += billed_cost
            if needs_review:
                result.flagged_rows += 1
                result.flagged_cost += billed_cost

        result.periods = sorted(periods_seen)

        # Rows that collide on the natural key within one file (common for
        # resource-less service fees) are deterministically disambiguated so
        # every row survives and re-imports stay idempotent.
        for charges in period_charges.values():
            _disambiguate_key_collisions(charges)

        # Insert charges to database (grouped by period)
        if self.db and not self.dry_run:

            def unrecord(charges: list[Charge], central: list[float]) -> None:
                """Back a period that didn't land out of the result's totals."""
                result.total_rows -= len(charges)
                result.total_cost -= sum(c.billed_cost for c in charges)
                blocked_flagged = [c for c in charges if c.needs_review]
                result.flagged_rows -= len(blocked_flagged)
                result.flagged_cost -= sum(c.billed_cost for c in blocked_flagged)
                result.central_rows -= int(central[0])
                result.central_cost -= central[1]

            # A period can hold only central rows (a file of nothing but the
            # centrally paid platform), and it still gets its import record.
            for period in sorted(set(period_charges) | set(period_central)):
                charges = period_charges.get(period, [])
                central = period_central.get(period, [0, 0.0])

                # Get or create billing period
                billing_period = self.db.get_or_create_period(period)

                # Lifecycle guard: rows are grouped by the period parsed from
                # the row itself, so this check cannot be sidestepped by
                # uploading "against" a different period. insert_charges
                # raises the same error as a backstop.
                if billing_period.status != "open":
                    result.add_error(
                        f"Period {period} is {billing_period.status}: "
                        f"{len(charges) + int(central[0])} row(s) not imported. "
                        + period_locked_remedy(billing_period.status)
                    )
                    unrecord(charges, central)
                    continue

                # Set billing_period_id on all charges
                for charge in charges:
                    charge.billing_period_id = billing_period.id

                # Insert charges and track counts
                if charges:
                    try:
                        counts = self.db.insert_charges(charges)
                    except PeriodLockedError as e:
                        result.add_error(str(e))
                        unrecord(charges, central)
                        continue
                    result.inserted_rows += counts["inserted"]
                    result.updated_rows += counts["updated"]
                    result.skipped_rows += counts["skipped"]

                # Log import
                period_total = sum(c.billed_cost for c in charges)
                period_flagged = sum(1 for c in charges if c.needs_review)
                period_flagged_cost = sum(c.billed_cost for c in charges if c.needs_review)

                import_record = Import(
                    id=None,
                    filename=display_filename,
                    source_id=source.id if source else 0,
                    billing_period_id=billing_period.id,
                    row_count=len(charges),
                    total_cost=period_total,
                    flagged_rows=period_flagged,
                    flagged_cost=period_flagged_cost,
                    central_rows=int(central[0]),
                    central_cost=central[1],
                )
                self.db.log_import(import_record)

            # Update source sync status
            if result.errors:
                self.db.update_source_sync(
                    source_name, "error", f"{result.total_errors} errors"
                )
            else:
                self.db.update_source_sync(source_name, "success")

        return result


def ingest_focus_file(
    file_path: Path,
    source_name: str,
    expected_period: str | None,
    config: Config,
    db: Database | None,
    dry_run: bool = False,
    original_filename: str | None = None,
) -> IngestResult:
    """Convenience function to ingest a FOCUS file.

    Args:
        file_path: Path to FOCUS CSV file.
        source_name: Name of the data source.
        expected_period: Expected billing period for validation.
        config: Application configuration.
        db: Database connection.
        dry_run: If True, don't commit to database.
        original_filename: Original filename (for display, if file_path is a temp file).

    Returns:
        IngestResult with statistics and errors.
    """
    ingester = FocusIngester(config, db, dry_run)
    return ingester.ingest(file_path, source_name, expected_period, original_filename)
