"""Runtime configuration for agent-memory-mcp.

All settings are environment-driven so the package can be embedded in any
MCP client without a config file:

``AGENT_MEMORY_HOME``
    Data directory.  Default: ``~/.agent-memory-mcp``.  Holds ``memory.db``,
    ``events.jsonl``, ``episodes/`` and an optional ``synonyms.json``.

``AGENT_MEMORY_READ_AGENT``
    Read gate.  Only ``1`` / ``true`` / ``yes`` / ``on`` (case-insensitive)
    open reads to owners other than ``operator``.  Any other value keeps the
    gate closed.

``AGENT_MEMORY_QUIET``
    ``1`` / ``on`` / ``true`` / ``yes`` silences :mod:`agent_memory_mcp.quiet`.

Paths are resolved on every call (rather than cached at import time) so a
long-lived process or a test can move the data directory by changing the
environment.
"""

from __future__ import annotations

import os
import pathlib

DEFAULT_HOME_NAME = ".agent-memory-mcp"
DB_NAME = "memory.db"
EVENTS_NAME = "events.jsonl"
EPISODES_NAME = "episodes"
SYNONYMS_NAME = "synonyms.json"

#: Sorting-signal constants used by :func:`agent_memory_mcp.store.effective_weight`.
HALF_LIFE_DAYS = 180.0   # time decay half-life
DECAY_FLOOR = 0.8        # decay may never push the weight below 80% of importance
HIT_BOOST_COEF = 0.3     # coefficient of the log1p(hits) boost
HIT_BOOST_MAX = 0.15     # the hit boost is capped at +15%
IMPORTANCE_MIN = 0.05
IMPORTANCE_MAX = 1.0

TRUTHY = ("1", "true", "yes", "on")


def home() -> pathlib.Path:
    """Return the data directory (``AGENT_MEMORY_HOME`` or ``~/.agent-memory-mcp``)."""
    raw = (os.environ.get("AGENT_MEMORY_HOME") or "").strip()
    if raw:
        return pathlib.Path(raw).expanduser()
    return pathlib.Path.home() / DEFAULT_HOME_NAME


def db_path() -> pathlib.Path:
    return home() / DB_NAME


def events_path() -> pathlib.Path:
    return home() / EVENTS_NAME


def episodes_dir() -> pathlib.Path:
    return home() / EPISODES_NAME


def synonyms_path() -> pathlib.Path:
    return home() / SYNONYMS_NAME


def read_agent() -> bool:
    """True only when ``AGENT_MEMORY_READ_AGENT`` is set to a truthy value."""
    return (os.environ.get("AGENT_MEMORY_READ_AGENT") or "").strip().lower() in TRUTHY


#: Import-time snapshot for inspection / documentation.  Runtime checks call
#: :func:`read_agent` so that environment changes take effect immediately.
READ_AGENT = read_agent()
