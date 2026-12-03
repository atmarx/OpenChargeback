"""Operator-written patterns can't freeze the app.

Python's ``re`` backtracks, and holds the GIL while it does.  A flag pattern of
``^(.+)+X$`` and one 45-character ResourceId froze a local instance -- every
page, /health included -- and the pattern was saved to config.yaml, so a
restart didn't clear it.  These patterns now run on RE2, in linear time.
"""

import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from openchargeback import patterns
from openchargeback.config import Config, JournalConfig, ReviewConfig, TagMappingConfig
from openchargeback.db.repository import Database
from openchargeback.ingest.focus import ingest_focus_file
from openchargeback.output.journal_template import parse_fund_org

CATASTROPHIC = r"^(.+)+X$"


def test_a_catastrophic_pattern_runs_in_linear_time():
    started = time.monotonic()

    assert not patterns.search(CATASTROPHIC, "hpc-node-" + "0" * 5000)
    assert time.monotonic() - started < 1.0


def test_an_import_with_a_catastrophic_flag_pattern_finishes(tmp_path: Path):
    # 28 characters: Python's re needs tens of seconds here, and each extra
    # character roughly doubles it.  RE2 doesn't notice.
    resource = "hpc-node-" + "0" * 19
    csv_file = tmp_path / "slow.csv"
    csv_file.write_text(
        "BillingPeriodStart,BilledCost,ResourceId,ServiceName,Tags\n"
        f'2025-01-01,10.00,{resource},HPC,"{{""pi_email"":""a@example.edu"",'
        '""project"":""p"",""fund_org"":""F-1""}"\n'
    )
    config = Config(
        tag_mapping=TagMappingConfig(pi_email="pi_email", project_id="project", fund_org="fund_org"),
        review=ReviewConfig(flag_patterns=[CATASTROPHIC]),
    )
    db = Database(tmp_path / "billing.db")
    db.initialize()
    try:
        started = time.monotonic()
        result = ingest_focus_file(
            file_path=csv_file, source_name="hpc", expected_period=None, config=config, db=db
        )
        elapsed = time.monotonic() - started
    finally:
        db.close()

    assert result.total_rows == 1
    assert elapsed < 5.0


@pytest.mark.parametrize("unsupported", [r"(?=gpu)", r"(?!cpu)gpu", r"(?<=a)b", r"(a)\1"])
def test_syntax_re2_cannot_run_is_refused_at_load_with_the_reason(unsupported):
    with pytest.raises(ValidationError, match="RE2"):
        ReviewConfig(flag_patterns=[unsupported])
    with pytest.raises(ValidationError, match="RE2"):
        ReviewConfig(fund_org_patterns=[unsupported])


def test_the_journal_regex_is_checked_at_load():
    with pytest.raises(ValidationError, match="journal.fund_org_regex"):
        JournalConfig(fund_org_regex=r"^(?P<fund>\d+)(?=-)")


def test_every_pattern_the_docs_ship_still_loads():
    # The examples in config.example.yaml and the journal guide.
    ReviewConfig(flag_patterns=[".*gpu.*", "^Foundry"], fund_org_patterns=[r"^\d{6}-\d{5}$"])
    JournalConfig(fund_org_regex=r"^(?P<fund>[0-9]{6})-(?P<orgn>[0-9]{5})$")
    JournalConfig(fund_org_regex=r"^(?P<orgn>[^-]+)-(?P<fund>.+)$")


def test_flag_patterns_are_case_insensitive():
    assert patterns.search("GPU", "nvidia-gpu-a100", ignore_case=True)
    assert not patterns.search("GPU", "nvidia-gpu-a100")


def test_match_is_anchored_at_the_start_like_re_match():
    assert patterns.match("abc", "abcdef")
    assert not patterns.match("bcd", "abcdef")


def test_named_groups_still_parse_a_fund_org():
    assert parse_fund_org("130050-10000", r"^(?P<fund>[0-9]{6})-(?P<orgn>[0-9]{5})$") == {
        "fund": "130050",
        "orgn": "10000",
    }


def test_a_bad_pattern_is_reported_not_written_to_stderr(capfd):
    assert patterns.pattern_problem("(unclosed") is not None
    assert capfd.readouterr().err == ""


class TestSettingsWriteToTheLoadedConfig:
    """The settings page saves patterns to the file the app loaded.

    It used to guess from the working directory (./instance/config.yaml, then
    ./config.yaml), so an app started with --config elsewhere saved the
    operator's patterns into some other file, or nowhere.
    """

    def test_the_app_remembers_which_file_it_loaded(self, tmp_path: Path):
        from openchargeback.web.app import create_app

        cfg = tmp_path / "elsewhere.yaml"
        cfg.write_text(
            "dev_mode: true\n"
            f"database:\n  path: {tmp_path / 'billing.db'}\n"
            f"imports:\n  temp_dir: {tmp_path / 'tmp'}\n"
            'web:\n  secret_key: "' + "x" * 48 + '"\n'
        )

        assert create_app(cfg).state.config_path == cfg

    def test_a_config_in_the_working_directory_is_not_the_one_written(
        self, tmp_path: Path, monkeypatch
    ):
        from openchargeback.web.routes.settings import get_config_path

        loaded = tmp_path / "real" / "config.yaml"
        loaded.parent.mkdir()
        loaded.write_text("dev_mode: true\n")
        decoy_dir = tmp_path / "cwd"
        (decoy_dir / "instance").mkdir(parents=True)
        (decoy_dir / "instance" / "config.yaml").write_text("decoy: true\n")
        monkeypatch.chdir(decoy_dir)

        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(config_path=loaded)))

        assert get_config_path(request) == loaded

    def test_a_read_only_config_applies_the_patterns_instead_of_a_500(
        self, tmp_path: Path, monkeypatch
    ):
        # The public demo mounts config.yaml read-only, and Save was a bare
        # 500 there: open(path, "w") raised, and the patterns never applied,
        # not even in memory.  chmod can't stand in for the mount -- CI runs
        # as root -- so the write itself is what fails here.
        import builtins
        import errno

        from openchargeback.web.app import create_app
        from openchargeback.web.routes import settings as settings_routes
        from tests.test_sessions import PASSWORD, _hash, _request

        cfg = tmp_path / "config.yaml"
        cfg.write_text(
            "dev_mode: true\n"
            f"database:\n  path: {tmp_path / 'billing.db'}\n"
            f"imports:\n  temp_dir: {tmp_path / 'tmp'}\n"
            'web:\n  secret_key: "' + "x" * 48 + '"\n'
        )
        app = create_app(cfg)
        db = Database(app.state.config.database.path)
        db.initialize()
        db.create_user(
            username="reva", email="reva@example.edu", password_hash=_hash(PASSWORD), role="admin"
        )
        db.close()

        def read_only_open(file, mode="r", *args, **kwargs):
            if any(flag in mode for flag in "wax+"):
                raise OSError(errno.EROFS, "Read-only file system", str(file))
            return builtins.open(file, mode, *args, **kwargs)

        monkeypatch.setattr(settings_routes, "open", read_only_open, raising=False)
        logged: list[dict] = []
        monkeypatch.setattr(
            "openchargeback.audit.log_settings_changed", lambda **kw: logged.append(kw)
        )

        _, cookie = _request(app, "POST", "/login", form={"username": "reva", "password": PASSWORD})
        status, _ = _request(
            app,
            "POST",
            "/settings/review-patterns",
            cookie=cookie,
            form={"flag_patterns": "gpu", "fund_org_patterns": "^[A-Z]+-[0-9]{4}$"},
        )

        assert status == 303
        assert app.state.config.review.flag_patterns == ["gpu"]
        assert app.state.config.review.fund_org_patterns == ["^[A-Z]+-[0-9]{4}$"]
        assert "review" not in cfg.read_text()
        assert [entry["detail"] for entry in logged] == [
            "1 flag pattern(s), 1 fund/org pattern(s); session only, config file is read-only"
        ]
