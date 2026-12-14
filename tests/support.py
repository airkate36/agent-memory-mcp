"""Shared helpers: isolated temp directories under tests/.tmp."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

TMP = Path(__file__).resolve().parent / ".tmp"

from agent_memory_mcp import api, store  # noqa: E402


class TempDirCase(unittest.TestCase):
    """Each test gets a fresh directory under tests/.tmp, removed in teardown.

    Environment variables are pointed at that directory too, so no code path
    can accidentally touch the user's real data directory.
    """

    def setUp(self) -> None:
        TMP.mkdir(parents=True, exist_ok=True)
        self.tmp = Path(tempfile.mkdtemp(prefix="case-", dir=str(TMP)))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self._old_env = {
            key: os.environ.get(key)
            for key in (
                "AGENT_MEMORY_HOME",
                "AGENT_MEMORY_READ_AGENT",
                "AGENT_MEMORY_QUIET",
            )
        }
        os.environ["AGENT_MEMORY_HOME"] = str(self.tmp)
        os.environ.pop("AGENT_MEMORY_READ_AGENT", None)
        os.environ.pop("AGENT_MEMORY_QUIET", None)

        def restore() -> None:
            for key, value in self._old_env.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

        self.addCleanup(restore)
        self.db_path = self.tmp / "memory.db"
        self.events_path = self.tmp / "events.jsonl"
        self.episodes_dir = self.tmp / "episodes"

    def open_db(self):
        conn = store.connect(self.db_path)
        self.addCleanup(conn.close)
        return conn

    def remember(self, conn, text: str, **kwargs) -> int:
        kwargs.setdefault("events_path", self.events_path)
        return api.remember(conn, text, **kwargs)
