"""End-to-end tests for the command line entry point and bundled examples."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import unittest

from support import ROOT, TempDirCase, store
from agent_memory_mcp import episodes as episodes_mod

PREFIX = "已保存卷宗 "


class CliTestBase(TempDirCase):
    def env(self, **extra) -> dict:
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        env["AGENT_MEMORY_HOME"] = str(self.tmp)
        env.pop("AGENT_MEMORY_READ_AGENT", None)
        env.pop("AGENT_MEMORY_QUIET", None)
        env.update(extra)
        return env

    def run_cli(self, *args, env=None, stdin_text=None, script=None, timeout=60):
        cmd = [sys.executable, "-m", "agent_memory_mcp", *args] if script is None else [sys.executable, *script, *args]
        return subprocess.run(
            cmd,
            input=stdin_text,
            stdin=subprocess.DEVNULL if stdin_text is None else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(ROOT),
            env=self.env(**(env or {})),
            timeout=timeout,
        )

    def add(self, text, *extra, env=None):
        proc = self.run_cli("add", text, *extra, env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return proc

    def seed_two_owners(self):
        """Insert one operator row and one agent-owned row through the API."""
        conn = store.connect(self.db_path)
        try:
            self.remember(
                conn,
                "代理的私有记忆：暗号蓝鲸。",
                owner="agent",
                agent_id="other",
                keywords="暗号, 蓝鲸, 私有",
            )
            self.remember(
                conn,
                "公共约定：部署前先备份。",
                owner="operator",
                keywords="部署, 备份, 约定",
            )
            agent_id = int(
                conn.execute("SELECT id FROM impressions WHERE owner = 'agent' ORDER BY id DESC LIMIT 1").fetchone()[0]
            )
            operator_id = int(
                conn.execute("SELECT id FROM impressions WHERE owner = 'operator' ORDER BY id DESC LIMIT 1").fetchone()[0]
            )
        finally:
            conn.close()
        ep = episodes_mod.save(
            "agent-note",
            "Agent notes",
            "内部结论：暗号蓝鲸只应被授权方看到。",
            episodes_dir=self.episodes_dir,
            owner="agent",
            agent_id="other",
        )
        return agent_id, operator_id, ep["id"]


class CliBasicsTests(CliTestBase):
    def test_version_and_help(self):
        proc = self.run_cli("--version")
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), "agent-memory-mcp 0.2.0")

        proc = self.run_cli("--help")
        self.assertEqual(proc.returncode, 0)
        for needle in ("agent-memory-mcp", "AGENT_MEMORY_HOME", "AGENT_MEMORY_READ_AGENT", "stdio"):
            self.assertIn(needle, proc.stdout)
        self.assertNotIn("用法错误", proc.stderr)

        proc = self.run_cli("search", "--help")
        self.assertEqual(proc.returncode, 0)
        self.assertIn("--min-score", proc.stdout)
        self.assertIn("--limit", proc.stdout)

        proc = self.run_cli("episode", "--help")
        self.assertEqual(proc.returncode, 0)
        for needle in ("save", "read", "list", "search", "--body-file"):
            self.assertIn(needle, proc.stdout)

    def test_bad_usage_exits_2(self):
        for args in (("bogus",), ("add",), ("search",), ("add", "x", "--importance", "abc"), ("add", "x", "--importance", "9")):
            proc = self.run_cli(*args)
            self.assertEqual(proc.returncode, 2, f"{args}: {proc.stdout}\n{proc.stderr}")

    def test_add_search_duplicate_and_miss(self):
        proc = self.add("用户偏好喝乌龙茶，不加糖。", "--keywords", "乌龙茶, 饮品")
        self.assertIn("已记下 1 条（归属 operator）", proc.stdout)

        dup = self.run_cli("add", "用户偏好喝乌龙茶，不加糖。")
        self.assertEqual(dup.returncode, 1)
        self.assertIn("没有新增", dup.stdout)

        proc = self.run_cli("search", "乌龙茶")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("找到 1 条", proc.stdout)
        self.assertIn("#1", proc.stdout)
        self.assertIn("乌龙茶", proc.stdout)
        self.assertIn("operator", proc.stdout)

        proc = self.run_cli("search", "乌龙茶", "--limit", "5")
        self.assertEqual(proc.returncode, 0)
        self.assertIn("找到 1 条", proc.stdout)

        proc = self.run_cli("search", "完全无关的外星飞船")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("没有找到相关记忆", proc.stdout)
        self.assertIn("最高分", proc.stdout)

        proc = self.run_cli("search", "乌龙茶", "--min-score", "99")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("没有找到相关记忆", proc.stdout)

    def test_multi_word_query_and_importance_option(self):
        self.add("部署前 先备份数据库。", "--keywords", "部署, 备份", "--importance", "0.3")
        proc = self.run_cli("search", "部署前", "先备份")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("部署前 先备份", proc.stdout)
        conn = store.connect(self.db_path)
        try:
            row = store.get_impression(conn, 1)
        finally:
            conn.close()
        self.assertAlmostEqual(row["importance"], 0.3)

    def test_events_subcommand(self):
        self.add("用户喜欢喝乌龙茶。", "--keywords", "乌龙茶")
        proc = self.run_cli("events")
        self.assertEqual(proc.returncode, 0)
        self.assertIn("add", proc.stdout)
        self.assertIn("text=（已隐去）", proc.stdout)
        self.assertNotIn("用户喜欢喝乌龙茶", proc.stdout)

        proc = self.run_cli("events", "--kind", "add", "--limit", "5")
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(len([line for line in proc.stdout.splitlines() if line.strip()]), 1)

        empty = self.run_cli("events")
        self.assertEqual(empty.returncode, 0)

    def test_events_empty(self):
        proc = self.run_cli("events")
        self.assertEqual(proc.returncode, 0)
        self.assertIn("还没有事件记录", proc.stdout)


class CliEpisodeTests(CliTestBase):
    def save_episode(self, *args, env=None):
        proc = self.run_cli("episode", "save", *args, env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        match = re.search(PREFIX + r"([^\s（]+)", proc.stdout)
        self.assertIsNotNone(match, proc.stdout)
        return match.group(1), proc

    def test_save_read_list_search(self):
        ep_id, proc = self.save_episode(
            "release-flow",
            "--title",
            "发布流程",
            "--body",
            "迁移前先备份。\n再验证回滚脚本。",
            "--keywords",
            "发布, 备份",
            "--lesson",
            "先备份再发布",
        )
        self.assertEqual(ep_id, "release-flow")
        self.assertIn("发布流程", proc.stdout)
        self.assertTrue((self.episodes_dir / "release-flow.md").is_file())

        proc = self.run_cli("episode", "read", ep_id)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("# 发布流程", proc.stdout)
        self.assertIn("先备份再发布", proc.stdout)
        self.assertIn("迁移前先备份", proc.stdout)

        proc = self.run_cli("episode", "list")
        self.assertEqual(proc.returncode, 0)
        self.assertIn("release-flow", proc.stdout)
        self.assertIn("发布流程", proc.stdout)

        proc = self.run_cli("episode", "search", "备份")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("找到 1 份卷宗", proc.stdout)
        self.assertIn("发布流程", proc.stdout)

        proc = self.run_cli("episode", "search", "完全无关的外星飞船")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("没有找到相关卷宗", proc.stdout)

        proc = self.run_cli("episode", "read", "missing-id")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("没有找到卷宗", proc.stderr)

    def test_generated_id_default_title_and_listing(self):
        ep_id, proc = self.save_episode("--body", "# 自动标题行\n正文内容：这里记录一次复盘。")
        self.assertRegex(ep_id, r"^ep-\d{8}-\d{6}-")
        proc = self.run_cli("episode", "list")
        self.assertEqual(proc.returncode, 0)
        self.assertIn(ep_id, proc.stdout)

        ep2 = self.save_episode("--body", "只有正文没有标题。")[0]
        self.assertRegex(ep2, r"^ep-\d{8}-\d{6}-body-\d*$|^ep-\d{8}-\d{6}-episode")
        self.assertNotEqual(ep_id, ep2)

    def test_body_file_and_missing_body(self):
        body_file = self.tmp / "body.md"
        body_file.write_text("从文件来的正文：迁移后检查日志。\n", encoding="utf-8")
        ep_id, proc = self.save_episode("from-file", "--title", "来自文件", "--body-file", str(body_file))
        self.assertEqual(ep_id, "from-file")
        read = self.run_cli("episode", "read", "from-file")
        self.assertIn("迁移后检查日志", read.stdout)

        missing = self.run_cli("episode", "save", "nobody", "--title", "T")
        self.assertEqual(missing.returncode, 2)
        self.assertIn("保存卷宗需要 --body 或 --body-file", missing.stderr)

        blank = self.run_cli("episode", "save", "blank", "--body", "   \n ")
        self.assertEqual(blank.returncode, 2)

        no_id = self.run_cli("episode", "read")
        self.assertEqual(no_id.returncode, 2)
        self.assertIn("用法：episode read <id>", no_id.stderr)

        no_query = self.run_cli("episode", "search")
        self.assertEqual(no_query.returncode, 2)
        self.assertIn("用法：episode search <关键词>", no_query.stderr)

    def test_redaction_on_save(self):
        ep_id, proc = self.save_episode(
            "secret-note",
            "--title",
            "密钥轮换",
            "--body",
            "旧密钥是 sk-abcdefghijklmnop123456，已停用。",
        )
        self.assertIn("敏感信息已隐去：密钥×1", proc.stdout)
        self.assertNotIn("sk-abcdefghijklmnop", proc.stdout)
        disk = (self.episodes_dir / "secret-note.md").read_text(encoding="utf-8")
        self.assertNotIn("sk-abcdefghijklmnop", disk)
        self.assertIn("《已隐去：密钥》", disk)

    def test_empty_episode_library(self):
        proc = self.run_cli("episode", "list")
        self.assertEqual(proc.returncode, 0)
        self.assertIn("卷宗库是空的", proc.stdout)
        proc = self.run_cli("episode", "search", "任何词")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("没有找到相关卷宗", proc.stdout)


class CliGateTests(CliTestBase):
    def test_default_gate_hides_agent_rows_everywhere(self):
        agent_id, operator_id, ep_id = self.seed_two_owners()

        proc = self.run_cli("search", "暗号 蓝鲸")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("没有找到相关记忆", proc.stdout)
        self.assertNotIn("暗号蓝鲸", proc.stdout)

        proc = self.run_cli("search", "部署 备份")
        self.assertEqual(proc.returncode, 0)
        self.assertIn(f"#{operator_id}", proc.stdout)
        self.assertNotIn(f"#{agent_id}", proc.stdout)

        proc = self.run_cli("episode", "list")
        self.assertEqual(proc.returncode, 0)
        self.assertNotIn("agent-note", proc.stdout)

        proc = self.run_cli("episode", "read", ep_id)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("不在可读范围", proc.stderr)
        self.assertNotIn("暗号蓝鲸", proc.stdout)

        proc = self.run_cli("episode", "search", "暗号蓝鲸")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("没有找到相关卷宗", proc.stdout)

    def test_env_opens_reads_but_writes_stay_operator(self):
        agent_id, operator_id, ep_id = self.seed_two_owners()
        env = {"AGENT_MEMORY_READ_AGENT": "1"}

        proc = self.run_cli("search", "暗号 蓝鲸", env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(f"#{agent_id}", proc.stdout)
        self.assertNotIn(f"#{operator_id}", proc.stdout)

        proc = self.run_cli("episode", "list", env=env)
        self.assertEqual(proc.returncode, 0)
        self.assertIn("agent-note", proc.stdout)

        proc = self.run_cli("episode", "read", ep_id, env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("# Agent notes", proc.stdout)
        self.assertIn("暗号蓝鲸", proc.stdout)

        proc = self.run_cli("episode", "search", "暗号蓝鲸", env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("Agent notes", proc.stdout)

        proc = self.run_cli("add", "新约定：每周五发布。", "--keywords", "发布", env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        conn = store.connect(self.db_path)
        try:
            row = conn.execute("SELECT owner, agent_id FROM impressions WHERE text = ?", ("新约定：每周五发布。",)).fetchone()
        finally:
            conn.close()
        self.assertEqual(row["owner"], "operator")

    def test_false_values_keep_gate_closed(self):
        self.seed_two_owners()
        for value in ("0", "false", "no", "off", ""):
            proc = self.run_cli("search", "暗号 蓝鲸", env={"AGENT_MEMORY_READ_AGENT": value})
            self.assertEqual(proc.returncode, 1, f"value={value!r}: {proc.stdout}")


class CliServerTests(CliTestBase):
    def _rpc_lines(self):
        return "\n".join(
            [
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {"name": "memory_search", "arguments": {"query": "你好"}},
                    }
                ),
                json.dumps({"jsonrpc": "2.0", "id": 4, "method": "ping"}),
            ]
        ) + "\n"

    def _parse(self, stdout):
        responses = [json.loads(line) for line in stdout.splitlines() if line.strip()]
        return {r.get("id"): r for r in responses}

    def test_no_arguments_serves_mcp_over_stdio(self):
        proc = self.run_cli(stdin_text=self._rpc_lines())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        by_id = self._parse(proc.stdout)
        self.assertEqual(sorted(by_id), [1, 2, 3, 4])
        self.assertEqual(by_id[1]["result"]["serverInfo"]["name"], "agent-memory-mcp")
        self.assertEqual(by_id[1]["result"]["protocolVersion"], "2024-11-05")
        self.assertEqual(len(by_id[2]["result"]["tools"]), 12)
        search = by_id[3]["result"]
        self.assertFalse(search.get("isError"))
        self.assertIn("记忆库是空的", search["content"][0]["text"])
        self.assertEqual(by_id[4]["result"], {})

    def test_serve_subcommand_and_populated_flow(self):
        self.add("用户喜欢喝乌龙茶。", "--keywords", "乌龙茶, 饮品")
        lines = "\n".join(
            [
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {"name": "memory_search", "arguments": {"query": "乌龙茶"}},
                    }
                ),
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {"name": "episode_search", "arguments": {"query": "任何词"}},
                    }
                ),
            ]
        ) + "\n"
        proc = self.run_cli("serve", stdin_text=lines)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        by_id = self._parse(proc.stdout)
        text = by_id[2]["result"]["content"][0]["text"]
        self.assertIn("找到 1 条", text)
        self.assertIn("乌龙茶", text)
        self.assertIn("卷宗库是空的", by_id[3]["result"]["content"][0]["text"])

    def test_selftest_module_and_subcommand(self):
        for args in (("--selftest",), ("selftest",)):
            proc = self.run_cli(*args)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            lines = [line for line in proc.stdout.splitlines() if line.strip()]
            self.assertEqual(lines[0], "agent-memory-mcp 0.2.0 selftest")
            self.assertEqual(lines[-1], "selftest: PASS")
            ok_lines = [line for line in lines if "[ok]" in line]
            self.assertGreaterEqual(len(ok_lines), 15)
            self.assertNotIn("[FAIL]", proc.stdout)
        # selftest must work in its own temp dir and leave the configured home empty
        self.assertEqual(list(self.tmp.rglob("*")), [])

    def test_example_config_and_demo(self):
        config_path = ROOT / "examples" / "mcp.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        entry = config["mcpServers"]["agent-memory-mcp"]
        self.assertEqual(entry["command"], "agent-memory-mcp")
        self.assertEqual(entry["env"]["AGENT_MEMORY_HOME"], "~/.agent-memory-mcp")

        proc = self.run_cli(
            "--home",
            str(self.tmp / "demo"),
            script=[str(ROOT / "examples" / "client_demo.py")],
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("server: agent-memory-mcp 0.2.0 (protocol 2024-11-05)", proc.stdout)
        self.assertIn("memory_supersede", proc.stdout)
        self.assertIn("remember: 已记下 1 条", proc.stdout)
        self.assertIn("episode search: 找到 1 份卷宗", proc.stdout)

    def test_packaging_metadata_names(self):
        pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn('name = "agent-memory-mcp"', pyproject)
        self.assertIn('agent-memory-mcp = "agent_memory_mcp.mcp_server:main"', pyproject)
        self.assertIn("requires-python = \">=3.10\"", pyproject)
        self.assertNotIn("dependencies = [\"", pyproject)
        self.assertIn('license = "MIT"', pyproject)
        self.assertIn('license-files = ["LICENSE"]', pyproject)
        self.assertIn('requires = ["setuptools>=77"]', pyproject)
        self.assertNotIn("License :: OSI Approved", pyproject)
        self.assertNotIn("license = {text", pyproject)
        init = (ROOT / "agent_memory_mcp" / "__init__.py").read_text(encoding="utf-8")
        self.assertIn("__version__", init)


if __name__ == "__main__":
    unittest.main()
