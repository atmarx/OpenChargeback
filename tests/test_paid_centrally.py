"""Rows OCB deliberately doesn't bill, and rows it refuses, both still add up.

Two failures motivated this file:

- An Azure subscription holding a centrally paid AI platform (Foundry, metered
  to PIs by LiteLLM instead) produces untagged rows every month.  Each was a
  "Missing pi_email tag" error: enough to push the real errors past the
  100-error cap, and their cost was totaled nowhere.
- Any row error made the CLI and the web treat the whole file as failed, so
  the input was never archived and the import never audited, even though
  every good row had already been written to the database.  The close package
  then held charges with no source file behind them.
"""

from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlalchemy import text
from typer.testing import CliRunner

from openchargeback import audit
from openchargeback.cli import app
from openchargeback.config import Config, PaidCentrallyRule
from openchargeback.db import Database
from openchargeback.ingest.focus import ingest_focus_file

HEADER = (
    "BillingPeriodStart,BillingPeriodEnd,ChargePeriodStart,ChargePeriodEnd,"
    "BilledCost,EffectiveCost,ResourceId,ResourceName,ServiceName,Tags"
)
TAGGED = '"{""pi_email"":""smith@example.edu"",""project_id"":""genomics-1"",""fund_org"":""12345""}"'


def row(cost: str, resource: str, service: str, tags: str = '"{}"', period: str = "2025-01") -> str:
    return (
        f"{period}-01,{period}-28,{period}-01,{period}-02,{cost},{cost},"
        f"{resource},{resource.rsplit('/', 1)[-1]},{service},{tags}"
    )


def write(path: Path, *rows: str) -> Path:
    path.write_text("\n".join([HEADER, *rows]) + "\n")
    return path


FOUNDRY = PaidCentrallyRule(name="Azure AI Foundry", column="ServiceName", pattern="^foundry")


def config_with(*rules: PaidCentrallyRule) -> Config:
    config = Config()
    config.imports.paid_centrally = list(rules)
    return config


def charges_in(db: Database) -> list[tuple]:
    with db.engine.connect() as conn:
        return conn.execute(
            text("SELECT resource_id, billed_cost FROM charges ORDER BY resource_id")
        ).fetchall()


@pytest.fixture
def db(temp_db):
    database = Database(temp_db)
    database.initialize()
    yield database
    database.close()


class TestPaidCentrally:
    def test_an_untagged_central_row_is_counted_not_refused(self, tmp_path, db):
        f = write(
            tmp_path / "azure.csv",
            row("10.50", "/vm/web-1", "Virtual Machines", TAGGED),
            row("500.00", "/ai/foundry-east", "Foundry Models"),
        )
        result = ingest_focus_file(f, "azure", None, config_with(FOUNDRY), db)

        assert result.errors == []
        assert (result.total_rows, result.total_cost) == (1, 10.50)
        assert (result.central_rows, result.central_cost) == (1, 500.00)
        assert result.central_by_rule == {"Azure AI Foundry": {"rows": 1, "cost": 500.00}}
        assert charges_in(db) == [("/vm/web-1", 10.50)]

    def test_a_tagged_central_row_is_still_not_billed(self, tmp_path, db):
        # Another system bills this spend to PIs; billing it here too would
        # charge it twice.
        f = write(tmp_path / "azure.csv", row("75.00", "/ai/foundry-east", "Foundry Models", TAGGED))
        result = ingest_focus_file(f, "azure", None, config_with(FOUNDRY), db)

        assert (result.total_rows, result.central_rows) == (0, 1)
        assert charges_in(db) == []

    def test_the_import_log_keeps_both_totals_and_they_add_up(self, tmp_path, db):
        f = write(
            tmp_path / "azure.csv",
            row("10.50", "/vm/web-1", "Virtual Machines", TAGGED),
            row("500.00", "/ai/foundry-east", "Foundry Models"),
            row("250.25", "/ai/foundry-west", "Foundry Agent Service"),
        )
        ingest_focus_file(f, "azure", None, config_with(FOUNDRY), db)

        period = db.get_period("2025-01")
        [record] = db.get_imports_for_period(period.id)
        assert (record.row_count, record.total_cost) == (1, 10.50)
        assert (record.central_rows, record.central_cost) == (2, 750.25)
        # Billed + paid centrally is the whole file: what the provider charged.
        assert record.total_cost + record.central_cost == pytest.approx(760.75)

    def test_a_file_of_only_central_rows_still_gets_its_import_record(self, tmp_path, db):
        f = write(tmp_path / "foundry-only.csv", row("500.00", "/ai/foundry-east", "Foundry Models"))
        result = ingest_focus_file(f, "azure", None, config_with(FOUNDRY), db)

        assert result.landed
        [record] = db.get_imports_for_period(db.get_period("2025-01").id)
        assert (record.row_count, record.central_rows, record.central_cost) == (0, 1, 500.00)

    def test_the_first_matching_rule_names_the_row(self, tmp_path, db):
        by_group = PaidCentrallyRule(name="AI gateway RG", column="ResourceId", pattern="/ai/")
        f = write(tmp_path / "azure.csv", row("40.00", "/ai/foundry-east", "Foundry Models"))
        result = ingest_focus_file(f, "azure", None, config_with(by_group, FOUNDRY), db)

        assert list(result.central_by_rule) == ["AI gateway RG"]

    def test_a_locked_period_takes_its_central_rows_back_out(self, tmp_path, db):
        db.get_or_create_period("2025-01")
        db.update_period_status("2025-01", "closed", performed_by="test")
        f = write(tmp_path / "azure.csv", row("500.00", "/ai/foundry-east", "Foundry Models"))
        result = ingest_focus_file(f, "azure", None, config_with(FOUNDRY), db)

        assert (result.central_rows, result.central_cost) == (0, 0.0)
        assert not result.landed
        assert any("is closed" in e for e in result.errors)

    def test_no_rules_means_the_old_behaviour(self, tmp_path, db):
        f = write(tmp_path / "azure.csv", row("500.00", "/ai/foundry-east", "Foundry Models"))
        result = ingest_focus_file(f, "azure", None, Config(), db)

        assert result.central_rows == 0
        assert result.errors == ["Line 2: Missing pi_email tag"]


class TestRuleValidation:
    def test_a_bad_regex_is_refused_at_load(self):
        with pytest.raises(ValidationError, match="not a valid pattern"):
            PaidCentrallyRule(name="x", column="ServiceName", pattern="(unclosed")

    def test_an_empty_pattern_is_refused(self):
        # It would match every row and quietly stop all billing.
        with pytest.raises(ValidationError, match="can't be empty"):
            PaidCentrallyRule(name="x", column="ServiceName", pattern="")

    def test_only_the_columns_it_can_read(self):
        with pytest.raises(ValidationError):
            PaidCentrallyRule(name="x", column="Tags", pattern="foundry")


class TestRefusedRowsAreCounted:
    def test_a_refused_rows_cost_is_tallied(self, tmp_path, db):
        f = write(
            tmp_path / "azure.csv",
            row("10.50", "/vm/web-1", "Virtual Machines", TAGGED),
            row("500.00", "/vm/orphan", "Virtual Machines"),
            row("not-a-number", "/vm/garbled", "Virtual Machines"),
        )
        result = ingest_focus_file(f, "azure", None, Config(), db)

        assert result.rejected_rows == 2
        # The unreadable cost counts as 0 rather than refusing the tally.
        assert result.rejected_cost == pytest.approx(500.00)
        assert result.landed


class TestPartialImportIsArchivedAndAudited:
    """The CLI repro: one good row, one untagged row."""

    @pytest.fixture
    def setup(self, tmp_path, monkeypatch):
        events: list[tuple[str, str, dict]] = []
        monkeypatch.setattr(
            audit, "_emit", lambda event_type, action, **kw: events.append((event_type, action, kw))
        )
        f = write(
            tmp_path / "azure_2025-01.csv",
            row("10.50", "/vm/web-1", "Virtual Machines", TAGGED),
            row("500.00", "/vm/orphan", "Virtual Machines"),
        )
        cfg = tmp_path / "config.yaml"
        cfg.write_text(
            "dev_mode: true\n"
            f"database: {{path: {tmp_path}/b.db}}\n"
            f"output: {{archive_dir: {tmp_path}/archive, pdf_dir: {tmp_path}/pdf, "
            f"journal_dir: {tmp_path}/j, email_dir: {tmp_path}/e}}\n"
        )
        result = CliRunner().invoke(app, ["ingest", str(f), "-s", "azure", "--config", str(cfg)])
        return tmp_path, result, events

    def test_the_cli_still_exits_nonzero(self, setup):
        _, result, _ = setup
        assert result.exit_code == 1
        assert "1 row(s) were imported" in result.output

    def test_the_input_is_archived_for_the_close_package(self, setup):
        tmp_path, _, _ = setup
        archived = [p.name for p in (tmp_path / "archive").rglob("*.csv")]
        assert archived == ["azure_2025-01.csv"]

    def test_the_import_is_audited_with_what_was_refused(self, setup):
        _, _, events = setup
        [event] = [kw for t, a, kw in events if (t, a) == ("import", "completed")]
        assert (event["row_count"], event["total_cost"]) == (1, 10.50)
        assert (event["rejected_rows"], event["rejected_cost"]) == (1, 500.00)
