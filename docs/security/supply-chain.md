# Supply Chain Security

This document describes OpenChargeback's approach to software supply chain security, including dependency management, vulnerability scanning, and software bill of materials (SBOM).

## Overview

| Control | Implementation |
|---------|----------------|
| **Dependency Pinning** | `requirements.lock` with SHA256 hashes |
| **SBOM** | CycloneDX 1.6, generated inside each image and checked against the lock |
| **Vulnerability Scanning** | pip-audit, Dependabot/Renovate |
| **Vendored Dependencies** | htmx.min.js served locally |

## Software Bill of Materials (SBOM)

An SBOM is a machine-readable inventory of software components.  OpenChargeback's is in [CycloneDX 1.6](https://cyclonedx.org/) format, and it describes the image it ships in.  It isn't a file someone remembers to regenerate.

### Where it comes from

`docker/Dockerfile` builds it in the builder stage, after the locked
dependencies and the package are installed:

1. `cyclonedx-py` runs from its own venv (pinned with hashes in
   `docker/sbom-tools.lock`) and inventories the image's `/usr/local` Python,
   so the tool never lists itself.
2. `tools/sbom_check.py` **fails the build** unless the SBOM names
   `openchargeback` at the installed version and lists every pin in
   `requirements.lock`, at exactly that version, plus pip and the Python
   runtime, and nothing else.

An image whose SBOM is wrong doesn't get built.  There's no committed
`sbom.json` to drift.  One used to sit in the repo root, and by the time it was
removed it described 0.3.1 with a WeasyPrint the lock had already replaced.

### Where to get it

| From | How |
|------|-----|
| A running instance | `GET /static/sbom.json` (also linked from **Settings**) |
| An image | `docker run --rm --entrypoint python <image> -c 'import openchargeback, pathlib, sys; sys.stdout.buffer.write((pathlib.Path(openchargeback.__file__).parent / "web/static/sbom.json").read_bytes())'` |
| GitHub | the `sbom` artifact on each CI run, extracted from an image built the same way |

A source install (`pip install -e .`) has no SBOM, and Settings says so.

### What it covers, and what it doesn't

It covers every Python package in the image, plus the interpreter.  It does
**not** cover the Debian packages from the `python:3.12-slim` base (Pango,
HarfBuzz, and the other WeasyPrint system libraries).  To inventory those, scan
the image itself, for example `syft <image>` or `docker sbom <image>`.

### Using the SBOM

Security teams can use the SBOM to:
- Track all transitive dependencies
- Cross-reference against vulnerability databases (NVD, OSV)
- Meet compliance requirements (NIST, executive orders)
- Integrate with security scanning tools

## Dependency Pinning

All Python dependencies are pinned with cryptographic hashes to prevent:
- Dependency confusion attacks
- Compromised package versions
- Non-reproducible builds

### Files

| File | Purpose |
|------|---------|
| `pyproject.toml` | Dependency bounds (e.g., `pandas>=2.0,<3`) |
| `requirements.lock` | Exact versions + SHA256 hashes |

### Installation with Hash Verification

```bash
pip install -r requirements.lock --require-hashes
```

pip will refuse to install if hashes don't match, preventing tampered packages.

### Updating Dependencies

See [Dependency Upgrade Guide](../upgrades/dependencies.md) for detailed procedures.

```bash
# Check for updates
pip list --outdated

# Regenerate lock file
pip-compile --generate-hashes --upgrade --output-file=requirements.lock pyproject.toml

# Verify and test
pip install -r requirements.lock --require-hashes
python -m pytest tests/ -v
```

## Vulnerability Scanning

### Manual Scanning with pip-audit

```bash
pip install pip-audit
pip-audit
```

This checks installed packages against the Python Packaging Advisory Database and OSV.

### Automated Scanning

CI pipelines should include vulnerability scanning:

**GitHub Actions** (via Dependabot or workflow):
```yaml
- name: Security audit
  run: |
    pip install pip-audit
    pip-audit --require-hashes -r requirements.lock
```

**Azure DevOps**:
```yaml
- script: |
    pip install pip-audit
    pip-audit --require-hashes -r requirements.lock
  displayName: 'Security audit'
```

### Automated Dependency Updates

Configure [Renovate](https://docs.renovatebot.com/) or [Dependabot](https://docs.github.com/en/code-security/dependabot) to:
- Monitor for new versions
- Open PRs for updates
- Flag security vulnerabilities

See `renovate.json` in the repository root for configuration.

## Vendored JavaScript

htmx is served from a local copy rather than a CDN to:
- Avoid external runtime dependencies
- Ensure availability during network issues
- Prevent CDN compromise attacks

Location: `src/openchargeback/web/static/js/htmx.min.js`

Update procedure: See [Dependency Upgrade Guide](../upgrades/dependencies.md#upgrading-htmx-vendored-javascript).

## Security Checklist for Dependencies

### Before Adding a New Dependency

- [ ] Is the package actively maintained?
- [ ] Does it have known vulnerabilities? (`pip-audit`)
- [ ] Is it from a trusted source (PyPI, verified publisher)?
- [ ] What transitive dependencies does it bring?
- [ ] Is there a simpler alternative in the standard library?

### Regular Maintenance

- [ ] Run `pip-audit` weekly or on each release
- [ ] Review Renovate/Dependabot PRs promptly
- [ ] Regenerate SBOM on dependency changes
- [ ] Update `requirements.lock` monthly or on security advisories

## Incident Response

If a dependency vulnerability is discovered:

1. **Assess impact**: Does the vulnerable code path affect OpenChargeback?
2. **Check for patches**: Is an updated version available?
3. **Upgrade immediately**:
   ```bash
   pip-compile --generate-hashes --upgrade-package <package> -o requirements.lock pyproject.toml
   ```
4. **Test thoroughly**: Run full test suite
5. **Deploy**: Release patch version if in production
6. **Document**: Note the CVE and remediation in release notes

## Compliance

The SBOM and dependency controls support compliance with:

- **NIST SP 800-218** (Secure Software Development Framework)
- **Executive Order 14028** (Improving the Nation's Cybersecurity)
- **ISO 27001** (Information Security Management)
- **SOC 2** (Security controls)

For audit purposes, provide:
- `/static/sbom.json` from the instance under audit - its Python dependency inventory, checked against the lock at build time
- `requirements.lock` - Pinned versions with hashes
- CI logs showing vulnerability scans pass
