"""Two of Vex's pre-launch findings (2026-11-29), pinned.

#2: a wrong password for a real user cost one bcrypt (~0.3 s) and one for a
made-up name cost nothing, so response time said which usernames exist.  And
the check ran on the event loop, so a flood of bad logins stalled every page,
with no login needed.

#4: the input archive took its directory names from the upload form, and
``Path("..").name == ".."``, so ``source=..&period=..`` wrote outside the
archive.
"""

import ast
from pathlib import Path

import pytest

from openchargeback.config import Config, WebUserConfig
from openchargeback.output import close_package
from openchargeback.output.close_package import archive_input_file, is_billing_period
from openchargeback.web import auth

REPO = Path(__file__).resolve().parents[1]


class TestEveryLoginCostsOneCheck:
    @pytest.fixture
    def counted(self, monkeypatch):
        calls: list[str] = []
        real = auth.verify_password

        def counting(plain: str, hashed: str) -> bool:
            calls.append(hashed)
            return real(plain, hashed)

        monkeypatch.setattr(auth, "verify_password", counting)
        return calls

    @pytest.fixture
    def config(self) -> Config:
        config = Config()
        config.web.users = {
            "admin": WebUserConfig(
                email="a@example.edu",
                display_name="Admin",
                password_hash=auth.hash_password("right"),
                role="admin",
            )
        }
        return config

    def test_an_unknown_username_still_runs_one_check(self, counted, config):
        assert auth.authenticate_user("nosuchuser", "guess", config) is None
        assert len(counted) == 1

    def test_a_wrong_password_runs_one_check(self, counted, config):
        assert auth.authenticate_user("admin", "guess", config) is None
        assert len(counted) == 1

    def test_the_right_password_still_works(self, config):
        user = auth.authenticate_user("admin", "right", config)
        assert user is not None and user.role == "admin"

    def test_the_equalizer_costs_what_a_real_hash_costs(self, config):
        # Same bcrypt cost factor, or the timing gap just gets smaller.
        real_cost = config.web.users["admin"].password_hash.split("$")[2]
        assert auth._timing_equalizer_hash().split("$")[2] == real_cost


class TestBcryptStaysOffTheEventLoop:
    """No async route calls bcrypt directly: it goes through run_in_threadpool."""

    BLOCKING = {"authenticate_user", "verify_password", "hash_password"}

    @pytest.mark.parametrize("route", ["auth_routes.py", "users.py"])
    def test_no_direct_bcrypt_call_in_an_async_route(self, route):
        tree = ast.parse((REPO / "src/openchargeback/web/routes" / route).read_text())
        offenders = [
            f"{fn.name}:{call.lineno}"
            for fn in ast.walk(tree)
            if isinstance(fn, ast.AsyncFunctionDef)
            for call in ast.walk(fn)
            if isinstance(call, ast.Call)
            and getattr(call.func, "id", None) in self.BLOCKING
        ]
        assert offenders == []


class TestArchiveStaysInTheArchive:
    @pytest.fixture
    def config(self, tmp_path) -> Config:
        config = Config()
        config.output.archive_dir = tmp_path / "instance" / "output" / "archive"
        return config

    def test_vexs_repro_lands_inside_the_archive(self, tmp_path, config):
        dest = archive_input_file(b"x", "2025-01", "..", "pwn.csv", config)
        root = config.output.archive_dir.resolve()
        assert dest.is_relative_to(root)
        assert dest == root / "2025-01" / "unnamed" / "pwn.csv"
        assert not (tmp_path / "instance" / "pwn.csv").exists()

    @pytest.mark.parametrize("period", ["..", ".", "", "2025-13", "2025-1", "../2025-01", "2025-01/.."])
    def test_a_period_that_isnt_yyyy_mm_is_refused(self, config, period):
        with pytest.raises(ValueError, match="YYYY-MM"):
            archive_input_file(b"x", period, "azure", "f.csv", config)

    @pytest.mark.parametrize("name", ["..", ".", "", "../../etc/passwd", "a/../.."])
    def test_dot_names_never_climb(self, config, name):
        dest = archive_input_file(b"x", "2025-01", name, name or "f.csv", config)
        assert dest.is_relative_to(config.output.archive_dir.resolve())

    def test_is_billing_period(self):
        assert is_billing_period("2025-01") and is_billing_period("2026-12")
        assert not any(map(is_billing_period, ["", None, "2025-00", "25-01", "2025-01-01"]))

    def test_the_safe_name_fallback(self):
        assert [close_package._safe_name(n) for n in ["..", ".", "", "a/b.csv"]] == [
            "unnamed", "unnamed", "unnamed", "b.csv",
        ]
