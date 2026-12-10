"""The SBOM must describe exactly the image it ships in.  This is how the build makes sure.

Runs inside the Docker builder, under the image's own Python, stdlib only:

  stamp PYPROJECT OUT
      Write a copy of pyproject.toml with ``dynamic = ["version"]`` replaced by
      the installed version.  cyclonedx-py reads the root component from
      pyproject, and it can't evaluate hatch's dynamic version.  Without this
      the SBOM names openchargeback with no version at all.

  check SBOM LOCK
      Fail the build unless:
      - the root component is openchargeback at the installed version
      - every pin in the lock is in the SBOM, at exactly that version
      - nothing else is in the SBOM except what the base image brings
        (BASE_IMAGE_EXTRAS), so a stray tool can't leak into the inventory

Scope: this covers Python packages and the interpreter.  It doesn't cover the
Debian packages in the base image (Pango and friends).  docs/security/supply-chain.md
says so, and says how to inventory those.
"""

from __future__ import annotations

import importlib.metadata
import json
import re
import sys
from pathlib import Path

ROOT = "openchargeback"
DYNAMIC = 'dynamic = ["version"]'

# Shipped by python:3.12-slim itself, not by our lock.  Each one is named here on
# purpose: adding to this list is a claim about the base image.
BASE_IMAGE_EXTRAS = {
    "pip": "the base image's installer",
    "python": "the interpreter, added by --add-python-runtime",
}

_PIN = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s\\;]+)")


def canonical(name: str) -> str:
    """PEP 503 name normalization: Jinja2 == jinja2, ruamel.yaml == ruamel-yaml."""
    return re.sub(r"[-_.]+", "-", name).lower()


def lock_pins(text: str) -> dict[str, str]:
    """name -> version for every ``name==version`` line in a pip-compile lock."""
    pins: dict[str, str] = {}
    for line in text.splitlines():
        m = _PIN.match(line)
        if m:
            pins[canonical(m.group(1))] = m.group(2)
    return pins


def stamp_pyproject(text: str, version: str) -> str:
    """Replace the dynamic-version line with a literal one.  Refuses if it isn't there."""
    if DYNAMIC not in text:
        raise ValueError(f"pyproject.toml has no `{DYNAMIC}` line to stamp")
    return text.replace(DYNAMIC, f'version = "{version}"', 1)


def check(sbom: dict[str, object], pins: dict[str, str], version: str) -> list[str]:
    """Every way the SBOM disagrees with the lock and the installed version.  Empty = accurate."""
    problems: list[str] = []

    metadata = sbom.get("metadata")
    root = metadata.get("component", {}) if isinstance(metadata, dict) else {}
    if not isinstance(root, dict):
        root = {}
    if canonical(str(root.get("name", ""))) != ROOT or root.get("version") != version:
        problems.append(
            f"root component is {root.get('name')!r} {root.get('version')!r}, "
            f"expected {ROOT!r} {version!r}"
        )

    raw = sbom.get("components", [])
    found: dict[str, str] = {}
    for c in raw if isinstance(raw, list) else []:
        if isinstance(c, dict):
            found[canonical(str(c.get("name", "")))] = str(c.get("version"))

    for name, want in sorted(pins.items()):
        have = found.get(name)
        if have is None:
            problems.append(f"missing: {name}=={want} is in the lock, not in the SBOM")
        elif have != want:
            problems.append(f"version: {name} is {have} in the SBOM, {want} in the lock")

    for name in sorted(set(found) - set(pins) - set(BASE_IMAGE_EXTRAS)):
        problems.append(f"extra: {name}=={found[name]} is in the SBOM but not in the lock")

    return problems


def main(argv: list[str]) -> int:
    if len(argv) == 3 and argv[0] == "stamp":
        version = importlib.metadata.version(ROOT)
        Path(argv[2]).write_text(stamp_pyproject(Path(argv[1]).read_text(), version))
        print(f"sbom_check: stamped {argv[2]} with version {version}")
        return 0
    if len(argv) == 3 and argv[0] == "check":
        version = importlib.metadata.version(ROOT)
        sbom = json.loads(Path(argv[1]).read_text())
        pins = lock_pins(Path(argv[2]).read_text())
        problems = check(sbom, pins, version)
        if problems:
            print(f"SBOM REFUSED: {argv[1]} does not describe this image:", file=sys.stderr)
            for p in problems:
                print(f"  - {p}", file=sys.stderr)
            return 1
        n = len(sbom.get("components", []))
        print(f"sbom_check: {ROOT} {version}, {n} components, every lock pin accounted for")
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
