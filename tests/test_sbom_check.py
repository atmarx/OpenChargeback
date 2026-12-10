"""tools/sbom_check.py: the gate that keeps the shipped SBOM honest.

The Docker build runs it for real against the image; these pin its judgment.
"""

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

REPO = Path(__file__).resolve().parent.parent


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("sbom_check", REPO / "tools" / "sbom_check.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


sc = _load()

LOCK = """\
#    pip-compile --generate-hashes
Jinja2==3.1.6 \\
    --hash=sha256:aaaa \\
    --hash=sha256:bbbb
    # via fastapi
google_re2==1.1.20251105 \\
    --hash=sha256:cccc
ruamel.yaml==0.18.6 \\
    --hash=sha256:dddd
"""


def _sbom(components: list[tuple[str, str]], root: tuple[str, str | None] = ("openchargeback", "9.9.9")) -> dict:
    return {
        "metadata": {"component": {"name": root[0], "version": root[1], "type": "application"}},
        "components": [{"name": n, "version": v} for n, v in components],
    }


ACCURATE = [("jinja2", "3.1.6"), ("google-re2", "1.1.20251105"), ("ruamel-yaml", "0.18.6"),
            ("pip", "25.0.1"), ("python", "3.12.15")]


def test_lock_pins_normalizes_names_and_skips_hash_and_comment_lines():
    assert sc.lock_pins(LOCK) == {"jinja2": "3.1.6", "google-re2": "1.1.20251105", "ruamel-yaml": "0.18.6"}


def test_accurate_sbom_passes():
    assert sc.check(_sbom(ACCURATE), sc.lock_pins(LOCK), "9.9.9") == []


@pytest.mark.parametrize(
    ("components", "root", "needle"),
    [
        # a pin the SBOM forgot
        ([c for c in ACCURATE if c[0] != "google-re2"], ("openchargeback", "9.9.9"), "missing: google-re2"),
        # a pin at the wrong version: the weasyprint-67-in-a-70-image failure
        ([("jinja2", "3.1.5")] + ACCURATE[1:], ("openchargeback", "9.9.9"), "version: jinja2"),
        # a tool that leaked into the inventoried environment
        (ACCURATE + [("cyclonedx-bom", "9.0.2")], ("openchargeback", "9.9.9"), "extra: cyclonedx-bom"),
        # the dynamic-version trap: root with no version
        (ACCURATE, ("openchargeback", None), "root component"),
        # the stale-file trap: an SBOM from another release
        (ACCURATE, ("openchargeback", "0.3.1"), "root component"),
    ],
)
def test_each_inaccuracy_is_refused(components, root, needle):
    problems = sc.check(_sbom(components, root), sc.lock_pins(LOCK), "9.9.9")
    assert any(needle in p for p in problems), problems


def test_stamp_replaces_dynamic_version_and_refuses_without_it():
    out = sc.stamp_pyproject('[project]\nname = "x"\ndynamic = ["version"]\n', "1.2.3")
    assert 'version = "1.2.3"' in out and "dynamic" not in out
    with pytest.raises(ValueError):
        sc.stamp_pyproject('[project]\nversion = "1.2.3"\n', "1.2.3")


def test_real_repo_files_fit_the_gate():
    """The Dockerfile stamps the real pyproject and checks against the real lock."""
    sc.stamp_pyproject((REPO / "pyproject.toml").read_text(), "0.0.0")
    pins = sc.lock_pins((REPO / "requirements.lock").read_text())
    assert pins["google-re2"] and pins["weasyprint"] and pins["fastapi"]
    assert not set(pins) & set(sc.BASE_IMAGE_EXTRAS), "a base-image extra is now locked; drop it"
