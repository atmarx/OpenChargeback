"""The public demo's banner and sample downloads (config: demo)."""

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.routing import NoMatchFound

from openchargeback.config import DemoConfig
from openchargeback.web import demo
from openchargeback.web.app import create_app


def _write_config(tmp_path, demo_block=""):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "dev_mode: true\n"
        f"database:\n  path: {tmp_path / 'billing.db'}\n"
        "web:\n  secret_key: \"" + "x" * 48 + "\"\n"
        + demo_block
    )
    return cfg


def _samples(tmp_path):
    d = tmp_path / "samples"
    d.mkdir()
    (d / "aws_2025-12.csv").write_text("BillingPeriodStart\n")
    (d / "hpc_2025-12.csv").write_text("BillingPeriodStart\n")
    (d / "notes.txt").write_text("not a sample")
    (d / "sub").mkdir()
    (d / "sub" / "deep.csv").write_text("nested, not listed")
    (tmp_path / "secret.csv").write_text("outside samples_dir")
    return d


def _render_login(app):
    return app.state.templates.get_template("pages/login.html").render(
        request=None, flash_messages=[], username="", error=None
    )


@pytest.mark.parametrize(
    "hh,mm,ss,expected",
    [
        (14, 0, 0, 60),    # just reset
        (14, 0, 1, 60),    # rounds up
        (14, 59, 0, 1),
        (14, 59, 59, 1),   # never "0 minutes"
        (14, 30, 0, 30),
    ],
)
def test_minutes_until_reset_counts_to_the_top_of_the_hour(hh, mm, ss, expected):
    now = datetime(2026, 11, 29, hh, mm, ss, tzinfo=timezone.utc)
    assert demo.minutes_until_reset(60, now) == expected


def test_minutes_until_reset_other_periods_count_from_midnight_utc():
    now = datetime(2026, 11, 29, 0, 20, 0, tzinfo=timezone.utc)
    assert demo.minutes_until_reset(15, now) == 10
    assert demo.minutes_until_reset(1440, now) == 1440 - 20


def test_list_samples_is_only_csv_directly_inside(tmp_path):
    cfg = DemoConfig(enabled=True, samples_dir=_samples(tmp_path))
    assert demo.list_samples(cfg) == ["aws_2025-12.csv", "hpc_2025-12.csv"]


def test_list_samples_empty_when_off_or_missing(tmp_path):
    d = _samples(tmp_path)
    assert demo.list_samples(DemoConfig(enabled=False, samples_dir=d)) == []
    assert demo.list_samples(DemoConfig(enabled=True)) == []
    assert demo.list_samples(DemoConfig(enabled=True, samples_dir=tmp_path / "nope")) == []


def test_sample_route_serves_listed_files_only(tmp_path):
    cfg = DemoConfig(enabled=True, samples_dir=_samples(tmp_path))
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(config=SimpleNamespace(demo=cfg))))

    resp = asyncio.run(demo.sample_file("aws_2025-12.csv", request))
    assert resp.path == cfg.samples_dir / "aws_2025-12.csv"
    assert "attachment" in resp.headers["content-disposition"]

    for name in ["notes.txt", "../secret.csv", "sub/deep.csv", "deep.csv", "secret.csv"]:
        with pytest.raises(HTTPException) as exc:
            asyncio.run(demo.sample_file(name, request))
        assert exc.value.status_code == 404


def test_no_banner_and_no_route_by_default(tmp_path):
    app = create_app(_write_config(tmp_path))
    assert "Public demo" not in _render_login(app)
    # Ask the router, not app.routes: since FastAPI 0.165 an included
    # router's routes aren't listed there, so a walk finds nothing either way.
    with pytest.raises(NoMatchFound):
        app.url_path_for("sample_file", name="aws_2025-12.csv")


def test_banner_on_login_page_with_signin_and_samples(tmp_path):
    d = _samples(tmp_path)
    app = create_app(_write_config(
        tmp_path,
        "demo:\n"
        "  enabled: true\n"
        "  username: demo\n"
        "  password: demo\n"
        f"  samples_dir: {d}\n",
    ))
    html = _render_login(app)
    assert "Public demo" in html
    assert "<code>demo</code> / <code>demo</code>" in html
    assert 'href="/demo/samples/aws_2025-12.csv" download hx-boost="false"' in html
    assert "notes.txt" not in html
    assert app.url_path_for("sample_file", name="aws_2025-12.csv") == "/demo/samples/aws_2025-12.csv"


def test_banner_escapes_its_config(tmp_path):
    app = create_app(_write_config(
        tmp_path,
        "demo:\n  enabled: true\n  username: \"<b>x</b>\"\n  password: p\n",
    ))
    html = _render_login(app)
    assert "<b>x</b>" not in html
    assert "&lt;b&gt;x&lt;/b&gt;" in html


def test_reset_minutes_must_divide_a_day():
    with pytest.raises(ValueError, match="1440"):
        DemoConfig(reset_minutes=7)
    assert DemoConfig(reset_minutes=90).reset_minutes == 90


def _csp(app):
    from openchargeback.web.app import SecurityHeadersMiddleware

    for m in app.user_middleware:
        if m.cls is SecurityHeadersMiddleware:
            mw = SecurityHeadersMiddleware(app=None, **m.kwargs)
            return mw._script_src
    raise AssertionError("no SecurityHeadersMiddleware")


def test_script_src_is_widened_only_by_an_enabled_demo(tmp_path):
    on = create_app(_write_config(
        tmp_path,
        "demo:\n  enabled: true\n  script_src: [\"https://xram.net\"]\n",
    ))
    assert _csp(on) == "'self' 'unsafe-inline' https://xram.net"

    off = tmp_path / "off"
    off.mkdir()
    disabled = create_app(_write_config(
        off,
        "demo:\n  enabled: false\n  script_src: [\"https://xram.net\"]\n",
    ))
    assert _csp(disabled) == "'self' 'unsafe-inline'"


@pytest.mark.parametrize(
    "bad", ["*", "'unsafe-eval'", "http://xram.net", "https://*.xram.net", "https://xram.net/bar.js", "https://x.net; img-src *"]
)
def test_script_src_refuses_anything_but_https_origins(bad):
    with pytest.raises(ValueError, match="https origins"):
        DemoConfig(script_src=[bad])
