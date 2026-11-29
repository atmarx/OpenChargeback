"""A session can be taken back.

Sessions are signed cookies with nothing kept on the server.  Before these
were bound to a login, a cookie copied before logout still worked afterwards
(replayed on a local instance: 200), and a password change left every other
session on the account alive for the rest of its 8 hours.
"""

import asyncio
import re
from pathlib import Path
from urllib.parse import urlencode

import bcrypt
import pytest

from openchargeback.config import load_config
from openchargeback.db import Database
from openchargeback.web.app import create_app
from openchargeback.web.auth import (
    authenticate_user,
    end_session,
    start_session,
    user_from_session,
)

PASSWORD = "correct horse battery"


def _hash(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt(rounds=4)).decode()


@pytest.fixture
def instance(tmp_path: Path):
    """A config, plus a DB holding one database user, 'reva'."""
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "dev_mode: true\n"
        f"database:\n  path: {tmp_path / 'billing.db'}\n"
        f"imports:\n  temp_dir: {tmp_path / 'tmp'}\n"
        'web:\n  secret_key: "' + "x" * 48 + '"\n'
    )
    config = load_config(cfg)
    db = Database(config.database.path)
    db.initialize()
    db.create_user(
        username="reva", email="reva@example.edu", password_hash=_hash(PASSWORD), role="admin"
    )
    yield cfg, config, db
    db.close()


def _logged_in(config, db) -> dict:
    user = authenticate_user("reva", PASSWORD, config, db)
    assert user is not None
    session: dict = {}
    start_session(session, user, config, db)
    return session


class TestSessionBinding:
    def test_a_fresh_session_resolves_to_its_user(self, instance):
        _, config, db = instance
        session = _logged_in(config, db)

        user = user_from_session(session, config, db)

        assert user is not None and user.username == "reva"

    def test_a_copy_of_the_cookie_dies_at_logout(self, instance):
        _, config, db = instance
        session = _logged_in(config, db)
        stolen = dict(session)

        end_session(session, config, db)

        assert session == {}
        assert user_from_session(stolen, config, db) is None

    def test_logout_ends_only_that_login(self, instance):
        # One person logging out of a shared demo account must not log out
        # everyone else on it.
        _, config, db = instance
        mine = _logged_in(config, db)
        theirs = _logged_in(config, db)

        end_session(mine, config, db)

        assert user_from_session(theirs, config, db) is not None

    def test_a_password_change_ends_every_session_on_the_account(self, instance):
        _, config, db = instance
        one = _logged_in(config, db)
        two = _logged_in(config, db)

        reva = db.get_user_by_username("reva")
        db.update_user_password(reva.id, _hash("a different password"))

        assert user_from_session(one, config, db) is None
        assert user_from_session(two, config, db) is None

    def test_a_session_from_before_binding_is_not_honoured(self, instance):
        _, config, db = instance

        assert user_from_session({"user_id": "reva"}, config, db) is None

    def test_a_forged_fingerprint_is_refused(self, instance):
        _, config, db = instance
        session = _logged_in(config, db)
        session["pw"] = "0" * 16

        assert user_from_session(session, config, db) is None


# --- End to end, over ASGI ------------------------------------------------


def _request(app, method: str, path: str, cookie: str | None = None, form: dict | None = None):
    """One request through the whole app.  Returns (status, set-cookie value)."""
    body = urlencode(form).encode() if form else b""
    headers = [(b"host", b"testserver")]
    if form is not None:
        headers.append((b"content-type", b"application/x-www-form-urlencoded"))
        headers.append((b"content-length", str(len(body)).encode()))
    if cookie is not None:
        headers.append((b"cookie", f"openchargeback_session={cookie}".encode()))

    delivered = False

    async def receive():
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": headers,
        "client": ("127.0.0.1", 1),
        "server": ("testserver", 80),
        "app": app,
    }
    asyncio.run(app(scope, receive, send))

    start = next(m for m in sent if m["type"] == "http.response.start")
    set_cookie = None
    for name, value in start["headers"]:
        if name == b"set-cookie":
            match = re.match(rb"openchargeback_session=([^;]*)", value)
            if match:
                set_cookie = match.group(1).decode()
    return start["status"], set_cookie


def test_a_cookie_copied_before_logout_is_refused_after_it(instance):
    # The exact replay from the review: log in, copy the cookie, log out,
    # present the copy.  It used to get a 200.
    cfg, _, _ = instance
    app = create_app(cfg)

    status, cookie = _request(
        app, "POST", "/login", form={"username": "reva", "password": PASSWORD}
    )
    assert status == 302 and cookie
    assert _request(app, "GET", "/", cookie=cookie)[0] == 200

    stolen = cookie
    _request(app, "POST", "/logout", cookie=cookie)

    status, reissued = _request(app, "GET", "/", cookie=stolen)
    assert status == 302  # to /login
    # And the dead session is cleared, not re-signed: re-signing would keep
    # refreshing its timestamp past the point its revocation expires.
    assert reissued in (None, "", "null")


def test_a_replayed_cookie_is_logged_with_its_reason(instance, monkeypatch):
    # The replay is exactly what belongs in syslog.  It is logged once, from
    # whichever route it hits, and then the session is gone.
    cfg, _, _ = instance
    app = create_app(cfg)
    logged: list[dict] = []
    monkeypatch.setattr(
        "openchargeback.audit.log_session_invalidated",
        lambda **kwargs: logged.append(kwargs),
    )

    _, cookie = _request(app, "POST", "/login", form={"username": "reva", "password": PASSWORD})
    stolen = cookie
    _request(app, "POST", "/logout", cookie=cookie)
    _request(app, "GET", "/charges", cookie=stolen)

    assert [entry["reason"] for entry in logged] == ["logged_out"]
    assert logged[0]["user_id"] == "reva"
