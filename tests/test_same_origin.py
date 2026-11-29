"""A state-changing request from another site is refused.

SameSite=lax only stops a cross-*site* POST from carrying the session, and
any page on any *.drexel.edu host is the same site.  With no CSRF tokens, an
XSS on any sibling could drive every form in OCB as whoever is logged in.
"""

import asyncio

import pytest
from pydantic import ValidationError

from openchargeback.config import WebConfig
from openchargeback.web.app import SameOriginWriteMiddleware


def _call(method: str, headers: dict[str, str], trusted: list[str] | None = None):
    """Run one request through the middleware.  Returns (status, reached_app)."""
    reached = False

    async def downstream(scope, receive, send):
        nonlocal reached
        reached = True
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "method": method,
        "path": "/settings/users",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        "client": ("203.0.113.9", 5555),
    }
    asyncio.run(SameOriginWriteMiddleware(downstream, trusted)(scope, receive, send))
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    return status, reached


HOST = "ocb.example.edu"


@pytest.fixture(autouse=True)
def quiet_audit(monkeypatch):
    refused: list[dict] = []
    monkeypatch.setattr(
        "openchargeback.audit.log_cross_origin_refused",
        lambda **kwargs: refused.append(kwargs),
    )
    return refused


def test_a_post_from_this_host_goes_through():
    assert _call("POST", {"Host": HOST, "Origin": f"https://{HOST}"}) == (200, True)


def test_a_post_from_a_sibling_on_the_same_site_is_refused(quiet_audit):
    # The case SameSite=lax lets through: same registrable domain, other host.
    status, reached = _call("POST", {"Host": HOST, "Origin": "https://wiki.example.edu"})

    assert (status, reached) == (403, False)
    assert quiet_audit[0]["origin"] == "https://wiki.example.edu"
    assert quiet_audit[0]["host"] == HOST
    assert quiet_audit[0]["source_ip"] == "203.0.113.9"


def test_referer_is_the_fallback_when_origin_is_absent():
    assert _call("POST", {"Host": HOST, "Referer": f"https://{HOST}/review"})[0] == 200
    assert _call("POST", {"Host": HOST, "Referer": "https://evil.example.edu/x"})[0] == 403


def test_an_opaque_origin_is_refused():
    # Sandboxed iframes and some cross-site redirects send "null".
    assert _call("POST", {"Host": HOST, "Origin": "null"})[0] == 403


def test_a_request_naming_no_origin_at_all_is_not_a_forgery():
    # Browsers always send Origin on a POST, so this is curl or a script.
    assert _call("POST", {"Host": HOST}) == (200, True)


@pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS"])
def test_safe_methods_are_not_checked(method):
    assert _call(method, {"Host": HOST, "Origin": "https://evil.example"}) == (200, True)


@pytest.mark.parametrize("method", ["PUT", "PATCH", "DELETE"])
def test_every_unsafe_method_is_checked(method):
    assert _call(method, {"Host": HOST, "Origin": "https://evil.example"})[0] == 403


def test_the_port_is_part_of_the_origin():
    assert _call("POST", {"Host": "127.0.0.1:8913", "Origin": "http://127.0.0.1:8913"})[0] == 200
    assert _call("POST", {"Host": "127.0.0.1:8913", "Origin": "http://127.0.0.1:9999"})[0] == 403


def test_a_trusted_origin_covers_a_proxy_that_rewrites_host():
    headers = {"Host": "openchargeback-app:3000", "Origin": f"https://{HOST}"}

    assert _call("POST", headers)[0] == 403
    assert _call("POST", headers, trusted=[f"https://{HOST}"])[0] == 200


@pytest.mark.parametrize(
    "bad", ["*", "https://*.example.edu", "https://ocb.example.edu/", "ocb.example.edu"]
)
def test_trusted_origins_must_be_exact(bad):
    with pytest.raises(ValidationError):
        WebConfig(trusted_origins=[bad])
