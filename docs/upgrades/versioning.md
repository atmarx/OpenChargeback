# Version Management

This project follows [Semantic Versioning](https://semver.org/) (SemVer):

- **MAJOR** (X.0.0): Breaking changes to CLI, config format, or database schema
- **MINOR** (0.X.0): New features, backward-compatible
- **PATCH** (0.0.X): Bug fixes, backward-compatible

While the major version is 0, a MINOR bump may also carry breaking changes.
The release notes say which ones.

## Version Location

The version lives in **one place**:

```
src/openchargeback/__init__.py    __version__ = "X.Y.Z"
```

Everything else reads it.  `pyproject.toml` declares the version `dynamic`, and
hatch takes it from `__init__.py` (`[tool.hatch.version]`).  The FastAPI app
imports `__version__`.  Don't add a second copy anywhere.

## Cutting a Release

### 1. Bump the version on main

```bash
sed -i 's/__version__ = ".*"/__version__ = "0.5.0"/' src/openchargeback/__init__.py
git add src/openchargeback/__init__.py
git commit -m "chore(release): 0.5.0"
git push origin main
```

Let that push go green first.  It's the same commit the tag will point at.

### 2. Tag it

```bash
git tag -a v0.5.0 -m "v0.5.0"
git push origin v0.5.0
git push github v0.5.0
```

The tag pipeline runs the same gates as a push.  Then **`release-guard`**
refuses the release unless all of these hold:

- the tag is exactly `vMAJOR.MINOR.PATCH`.  Pre-release tags like `v0.5.0rc1`
  don't publish; only `v*` tags start a pipeline at all
- the tag equals `v` + `__version__`
- the tagged commit is on `main`

Only then do `build-and-push` and `deploy-demo` run.

## Checking Current Version

```bash
python -c "from openchargeback import __version__; print(__version__)"
pip show openchargeback | grep Version
```

## Pre-release Versions

PEP 440 suffixes (`0.5.0a1`, `0.5.0b1`, `0.5.0rc1`) are fine for local builds.
`release-guard` won't publish them to the demo.
