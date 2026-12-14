"""Small, non-fatal error reporter.

Background notes (index rebuild failures, unreadable event files, ...) must
never break the main operation.  They are counted and printed to stderr a few
times per call site, then suppressed to avoid flooding the terminal.

Set ``AGENT_MEMORY_QUIET=1`` (or ``on/true/yes``) to silence everything;
``AGENT_MEMORY_QUIET=all`` removes the per-site repeat limit.
"""

from __future__ import annotations

import os
import sys
from collections import Counter

_SEEN: Counter[str] = Counter()
_LIMIT = 3


def enabled() -> bool:
    mode = (os.environ.get("AGENT_MEMORY_QUIET") or "").strip().lower()
    return mode not in ("1", "on", "true", "yes")


def unlimited() -> bool:
    return (os.environ.get("AGENT_MEMORY_QUIET") or "").strip().lower() == "all"


def note(where: str, exc: BaseException | None = None, extra: str = "") -> None:
    """Record one swallowed error.  Never raises."""
    try:
        if not enabled():
            return
        _SEEN[where] += 1
        if not unlimited() and _SEEN[where] > _LIMIT:
            if _SEEN[where] == _LIMIT + 1:
                print(
                    f"[quiet] {where}: repeated {_LIMIT} times, further reports suppressed "
                    "(AGENT_MEMORY_QUIET=all shows all)",
                    file=sys.stderr,
                )
            return
        if exc is not None:
            detail = f"{type(exc).__name__}: {exc}"
        else:
            detail = "(no exception object)"
        detail = " ".join(str(detail).split())[:200]
        tail = f" | {extra}" if extra else ""
        print(f"[quiet] {where}: {detail}{tail}", file=sys.stderr)
    except Exception:  # noqa: BLE001 - the reporter itself must never become a failure
        return


def reset() -> None:
    """Test helper: clear the per-site counters."""
    _SEEN.clear()
