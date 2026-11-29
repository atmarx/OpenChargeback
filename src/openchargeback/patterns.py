"""Operator-written regular expressions, run in linear time.

Review flag patterns, fund/org patterns, paid_centrally rules and the
journal's fund_org_regex are all written by whoever administers OCB, then run
against every row of every import.  Python's ``re`` backtracks: a pattern
like ``^(.+)+X$`` against a 45-character ResourceId does not finish.  Worse,
the matcher holds the GIL for the whole time, so running the import in a
worker thread doesn't help.  On a local instance one upload froze every page
(``/health`` included), ignored SIGTERM, and the pattern was saved to
config.yaml, so a restart didn't clear it either.

So these patterns run on RE2, which guarantees time linear in the input,
whatever the pattern.  The price is syntax: RE2 has no lookaround
(``(?=``, ``(?!``, ``(?<=``, ``(?<!``) and no backreferences (``\\1``).
Everything else people write here -- anchors, classes, alternation, named
groups like ``(?P<fund>...)`` -- works as before.  A pattern RE2 can't run is
refused when it's saved or when the config loads, never on the first import
that hits it.

One more difference worth knowing: ``\\d`` and ``\\w`` match ASCII only, which
is what a fund code means anyway.
"""

from functools import lru_cache
from typing import Any

import re2  # type: ignore[import-untyped, unused-ignore]  # no stubs; CI ignores missing imports

SYNTAX_NOTE = "OpenChargeback runs patterns with RE2: no lookarounds or backreferences"


class PatternError(ValueError):
    """A pattern RE2 can't compile.  The message says why, for a human."""


@lru_cache(maxsize=512)
def compile_pattern(pattern: str, ignore_case: bool = False) -> Any:
    """Compile ``pattern`` with RE2, caching the result.

    Raises PatternError with a readable reason if it doesn't compile.
    """
    options = re2.Options()
    options.case_sensitive = not ignore_case
    # A bad pattern is reported through PatternError; without this RE2 also
    # writes its own line straight to stderr.
    options.log_errors = False
    try:
        return re2.compile(pattern, options)
    except re2.error as e:
        reason = e.args[0] if e.args else e
        if isinstance(reason, bytes):
            reason = reason.decode("utf-8", "replace")
        raise PatternError(f"{pattern!r} is not a valid pattern ({SYNTAX_NOTE}): {reason}") from e


def pattern_problem(pattern: str) -> str | None:
    """Why ``pattern`` can't be used, or None if it can."""
    try:
        compile_pattern(pattern)
    except PatternError as e:
        return str(e)
    return None


def search(pattern: str, text: str, ignore_case: bool = False) -> bool:
    """True if ``pattern`` occurs anywhere in ``text``."""
    return compile_pattern(pattern, ignore_case).search(text) is not None


def match(pattern: str, text: str, ignore_case: bool = False) -> Any:
    """``pattern`` anchored at the start of ``text``: the match, or None."""
    return compile_pattern(pattern, ignore_case).match(text)
