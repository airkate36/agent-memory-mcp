#!/usr/bin/env python3
"""Minimal stdlib-only MCP client demo for agent-memory-mcp.

It launches ``python -m agent_memory_mcp`` as a child process, talks JSON-RPC
2.0 over stdin/stdout (one JSON object per line), and runs a short tour:

    initialize -> notifications/initialized -> tools/list
    -> memory_remember -> memory_search -> episode_save -> episode_search
    -> episode_supersede -> episode_list -> episode_read -> episode_forget

By default the demo uses a throwaway temporary ``AGENT_MEMORY_HOME`` and
deletes it afterwards, so it never touches your real memory store.  Pass
``--home DIR`` to keep data in a directory of your choice.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
PROTOCOL_VERSION = "2024-11-05"


class Client:
    """Tiny line-delimited JSON-RPC client around a subprocess."""

    def __init__(self, env: dict | None = None) -> None:
        child_env = dict(os.environ)
        child_env.setdefault("PYTHONPATH", str(ROOT))
        child_env["PYTHONIOENCODING"] = "utf-8"
        if env:
            child_env.update(env)
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "agent_memory_mcp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            cwd=str(ROOT),
            env=child_env,
        )
        self._lines: queue.Queue = queue.Queue()
        self._next_id = 0
        threading.Thread(target=self._pump_stdout, daemon=True).start()
        threading.Thread(target=self._drain_stderr, daemon=True).start()

    def _pump_stdout(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            self._lines.put(line)
        self._lines.put(None)

    def _drain_stderr(self) -> None:
        assert self.proc.stderr is not None
        for _line in self.proc.stderr:
            pass

    def _send(self, message: dict) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def notify(self, method: str, params: dict | None = None) -> None:
        message = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        self._send(message)

    def request(self, method: str, params: dict | None = None, timeout: float = 15.0) -> dict:
        self._next_id += 1
        req_id = self._next_id
        message = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            message["params"] = params
        self._send(message)
        deadline = time.time() + timeout
        while True:
            remaining = max(0.0, deadline - time.time())
            try:
                line = self._lines.get(timeout=remaining)
            except queue.Empty:
                raise TimeoutError(f"no response to {method} within {timeout}s") from None
            if line is None:
                raise RuntimeError("server closed stdout before answering")
            if not line.strip():
                continue
            reply = json.loads(line)
            if reply.get("id") == req_id:
                return reply

    def call_tool(self, name: str, arguments: dict) -> str:
        reply = self.request("tools/call", {"name": name, "arguments": arguments})
        if "error" in reply:
            raise RuntimeError(f"{name}: {reply['error']}")
        blocks = reply.get("result", {}).get("content", [])
        text = "\n".join(str(block.get("text", "")) for block in blocks)
        if reply.get("result", {}).get("isError"):
            raise RuntimeError(f"{name} failed: {text}")
        return text

    def close(self) -> None:
        try:
            if self.proc.stdin is not None:
                self.proc.stdin.close()
        finally:
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--home", default=None, help="data directory (default: a temp dir removed afterwards)")
    args = parser.parse_args(argv)
    temp_dir = None
    if args.home:
        home = pathlib.Path(args.home).expanduser().resolve()
        home.mkdir(parents=True, exist_ok=True)
    else:
        temp_dir = pathlib.Path(tempfile.mkdtemp(prefix="agent-memory-demo-"))
        home = temp_dir

    client = Client({"AGENT_MEMORY_HOME": str(home)})
    try:
        init = client.request(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "agent-memory-demo", "version": "0.2.0"},
            },
        )
        info = init["result"]["serverInfo"]
        print(f"server: {info['name']} {info['version']} (protocol {init['result']['protocolVersion']})")
        client.notify("notifications/initialized")

        tools = client.request("tools/list")["result"]["tools"]
        print("tools:", ", ".join(tool["name"] for tool in tools))

        print("remember:", client.call_tool(
            "memory_remember",
            {"text": "用户偏好喝乌龙茶，不加糖。", "keywords": "乌龙茶, 偏好"},
        ).splitlines()[0])
        print("search:", client.call_tool("memory_search", {"query": "乌龙茶", "limit": 3}).splitlines()[0])
        print("episode:", client.call_tool(
            "episode_save",
            {
                "id": "demo-episode",
                "title": "Demo episode",
                "body": "Deploy checklist: verify the backup before migrating the database.",
                "lesson": "Backup first.",
            },
        ))
        print("episode search:", client.call_tool(
            "episode_search", {"query": "backup migration", "limit": 3}
        ).splitlines()[0])
        print("episode supersede:", client.call_tool(
            "episode_supersede",
            {
                "old_id": "demo-episode",
                "body": "Deploy checklist v2: verify and restore-test the backup before migrating.",
            },
        ))
        print("episode list (active):", client.call_tool(
            "episode_list", {"status": "active", "limit": 5}
        ).splitlines()[1:])
        print("episode read (superseded old, still traceable):", client.call_tool(
            "episode_read", {"id": "demo-episode"}
        ).splitlines()[:6])
        newest_id = None
        for line in client.call_tool("episode_list", {"status": "active"}).splitlines()[1:]:
            if " | Demo episode | " in line:
                newest_id = line.split(" | ", 1)[0]
                break
        if newest_id:
            print("episode forget:", client.call_tool(
                "episode_forget", {"id": newest_id, "reason": "demo finished"}
            ))
            print("episode list (archived):", client.call_tool(
                "episode_list", {"status": "archived", "limit": 5}
            ).splitlines()[1:])
        return 0
    finally:
        client.close()
        if temp_dir is not None:
            shutil.rmtree(temp_dir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
