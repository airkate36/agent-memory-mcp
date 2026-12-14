"""MCP stdio server: protocol, tools, read/write gate and selftest."""

from __future__ import annotations

import contextlib
import io
import json
import os
import unittest
from unittest import mock

from tests.support import TempDirCase

from agent_memory_mcp import api, config, episodes, events, mcp_server, store

EXPECTED_TOOLS = {
    "memory_search",
    "memory_read",
    "memory_remember",
    "memory_forget",
    "memory_supersede",
    "memory_list_events",
    "episode_save",
    "episode_read",
    "episode_search",
    "episode_list",
    "episode_forget",
    "episode_supersede",
}


class McpTestBase(TempDirCase):
    def make_server(self, **kwargs):
        srv = mcp_server.MemoryServer(**kwargs)
        self.addCleanup(srv.close)
        return srv

    def rpc(self, srv, method, params=None, req_id=1):
        message = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            message["params"] = params
        raw = srv.handle_line(json.dumps(message, ensure_ascii=False))
        return None if raw is None else json.loads(raw)

    def call(self, srv, name, **arguments):
        resp = self.rpc(srv, "tools/call", {"name": name, "arguments": arguments})
        self.assertIn("result", resp, f"expected a result envelope, got {resp}")
        self.assertNotIn("error", resp)
        result = resp["result"]
        self.assertFalse(result.get("isError"), f"unexpected tool error: {result}")
        text = "\n".join(c.get("text", "") for c in result.get("content", []))
        return result, text


class ProtocolTests(McpTestBase):
    def test_initialize(self):
        srv = self.make_server()
        resp = self.rpc(srv, "initialize", {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}})
        self.assertEqual(resp["jsonrpc"], "2.0")
        self.assertEqual(resp["id"], 1)
        result = resp["result"]
        self.assertEqual(result["protocolVersion"], mcp_server.PROTOCOL_VERSION)
        self.assertEqual(result["serverInfo"]["name"], "agent-memory-mcp")
        self.assertEqual(result["serverInfo"]["version"], "0.2.0")
        self.assertEqual(result["capabilities"], {"tools": {}})

    def test_tools_list(self):
        srv = self.make_server()
        tools = self.rpc(srv, "tools/list")["result"]["tools"]
        self.assertEqual({t["name"] for t in tools}, EXPECTED_TOOLS)
        self.assertEqual(len(tools), 12)
        for tool in tools:
            self.assertTrue(tool["description"])
            self.assertEqual(tool["inputSchema"]["type"], "object")
            self.assertIsInstance(tool["inputSchema"]["properties"], dict)
        by_name = {t["name"]: t for t in tools}
        self.assertEqual(by_name["memory_search"]["inputSchema"]["required"], ["query"])
        self.assertEqual(by_name["memory_read"]["inputSchema"]["required"], ["id"])
        self.assertEqual(by_name["memory_remember"]["inputSchema"]["required"], ["text"])
        self.assertEqual(by_name["memory_forget"]["inputSchema"]["required"], ["id"])
        self.assertEqual(by_name["memory_supersede"]["inputSchema"]["required"], ["old_id", "text"])
        self.assertEqual(by_name["episode_save"]["inputSchema"]["required"], ["title", "body"])
        self.assertEqual(by_name["episode_read"]["inputSchema"]["required"], ["id"])
        self.assertEqual(by_name["episode_search"]["inputSchema"]["required"], ["query"])
        self.assertEqual(by_name["episode_forget"]["inputSchema"]["required"], ["id"])
        self.assertEqual(by_name["episode_supersede"]["inputSchema"]["required"], ["old_id", "body"])
        self.assertNotIn("required", by_name["episode_list"]["inputSchema"])
        self.assertEqual(
            by_name["episode_list"]["inputSchema"]["properties"]["status"]["enum"],
            ["active", "archived", "superseded", "all"],
        )
        self.assertNotIn("memory_events", by_name)
        self.assertNotIn("required", by_name["memory_list_events"]["inputSchema"])
        events_schema = by_name["memory_list_events"]["inputSchema"]
        self.assertIn("id", events_schema["properties"])
        self.assertEqual(events_schema["properties"]["id"]["type"], "integer")
        self.assertIn("记忆编号", events_schema["properties"]["id"]["description"])

    def test_ping_and_notifications(self):
        srv = self.make_server()
        self.assertEqual(self.rpc(srv, "ping", req_id="abc")["result"], {})
        self.assertEqual(self.rpc(srv, "ping")["id"], 1)
        notif = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        self.assertIsNone(srv.handle_line(json.dumps(notif)))
        self.assertIsNone(srv.handle_line(""))
        self.assertIsNone(srv.handle_line("   \n"))
        self.assertEqual(self.rpc(srv, "notifications/initialized")["result"], {})
        self.assertEqual(self.rpc(srv, "initialized")["result"], {})

    def test_parse_and_request_errors(self):
        srv = self.make_server()
        bad = json.loads(srv.handle_line("{not json"))
        self.assertEqual(bad["error"]["code"], -32700)
        self.assertIsNone(bad["id"])
        for raw in ("[1, 2, 3]", "null", '"text"', "42"):
            resp = json.loads(srv.handle_line(raw))
            self.assertEqual(resp["error"]["code"], -32600, raw)
        resp = json.loads(srv.handle_line(json.dumps({"jsonrpc": "2.0", "id": 5})))
        self.assertEqual(resp["error"]["code"], -32600)
        resp = json.loads(srv.handle_line(json.dumps({"jsonrpc": "2.0", "id": 6, "method": 123})))
        self.assertEqual(resp["error"]["code"], -32600)
        resp = self.rpc(srv, "no/such/method")
        self.assertEqual(resp["error"]["code"], -32601)
        self.assertIn("no/such/method", resp["error"]["message"])
        resp = self.rpc(srv, "tools/call", {"name": "memory_search", "arguments": {}})
        self.assertIn("result", resp)
        self.assertEqual(resp["result"].get("isError"), True)
        resp = self.rpc(srv, "tools/call", "not-a-dict")
        self.assertEqual(resp["error"]["code"], -32602)
        resp = self.rpc(srv, "tools/call", {"name": "memory_search", "arguments": [1]})
        self.assertEqual(resp["error"]["code"], -32602)
        resp = self.rpc(srv, "tools/call", {"name": "nope", "arguments": {}})
        self.assertEqual(resp["error"]["code"], -32602)
        resp = self.rpc(srv, "tools/call", {"arguments": {}})
        self.assertEqual(resp["error"]["code"], -32602)

    def test_tools_call_arguments_default_to_empty(self):
        srv = self.make_server()
        resp = self.rpc(srv, "tools/call", {"name": "memory_list_events"})
        self.assertIn("result", resp)
        self.assertFalse(resp["result"].get("isError"))
        self.assertIn("还没有事件记录", resp["result"]["content"][0]["text"])

    def test_bad_arguments_are_tool_errors_and_server_survives(self):
        srv = self.make_server()
        cases = [
            ("memory_search", {}, "参数 query 必填"),
            ("memory_search", {"query": "   "}, "参数 query 必填"),
            ("memory_read", {}, "缺少参数 id"),
            ("memory_read", {"id": "abc"}, "参数 id 必须是整数"),
            ("memory_read", {"id": True}, "缺少参数 id"),
            ("memory_forget", {}, "缺少参数 id"),
            ("memory_remember", {"text": "x", "importance": 2}, "importance 取值范围是 0.05–1"),
            ("memory_remember", {"text": "   "}, "参数 text 必填"),
            ("memory_remember", {"text": "x", "importance": 0}, "importance 取值范围是 0.05–1"),
            ("memory_remember", {"text": "x", "importance": True}, "importance 必须是 0.05–1 之间的数字"),
            ("memory_remember", {"text": "x", "keywords": {"a": 1}}, "keywords 应为"),
            ("memory_supersede", {"old_id": 1}, "参数 text 必填"),
            ("memory_supersede", {"old_id": "x", "text": "y"}, "参数 old_id 必须是整数"),
            ("episode_save", {"title": "t", "body": "  "}, "参数 body 必填"),
            ("episode_save", {"title": 5, "body": "b"}, "参数 title 必须是字符串"),
            ("episode_save", {"title": "t", "body": "b", "lesson": 5}, "参数 lesson 必须是字符串"),
            ("episode_save", {"title": "t", "body": "b", "importance": -1}, "importance 取值范围是 0–1"),
            ("episode_save", {"title": "t", "body": "b", "id": "../x"}, "invalid episode id"),
            ("episode_save", {"title": "t", "body": "b", "created_at": 5}, "参数 created_at 必须是"),
            ("episode_read", {}, "参数 id 必填"),
            ("episode_search", {}, "参数 query 必填"),
        ]
        for name, arguments, needle in cases:
            resp = self.rpc(srv, "tools/call", {"name": name, "arguments": arguments})
            self.assertIn("result", resp, name)
            self.assertEqual(resp["result"].get("isError"), True, f"{name} {arguments}")
            text = resp["result"]["content"][0]["text"]
            self.assertIn("出错了：", text)
            self.assertIn(needle, text, f"{name} {arguments}: {text}")
        # the process still answers after all those errors
        self.assertEqual(self.rpc(srv, "ping")["result"], {})

    def test_call_tool_unknown_direct(self):
        srv = self.make_server()
        result = srv.call_tool("bogus", {})
        self.assertTrue(result["isError"])
        self.assertIn("没有这个工具", result["content"][0]["text"])
        self.assertTrue(srv.call_tool("memory_read", "oops")["isError"])

    def test_serve_filters_notifications_and_flushes(self):
        srv = self.make_server()
        lines = [
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
            "",
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
            "{broken",
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "ping"}),
        ]
        out = io.StringIO()
        rc = srv.serve(stdin=io.StringIO("\n".join(lines) + "\n"), stdout=out)
        self.assertEqual(rc, 0)
        replies = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual([r.get("id") for r in replies], [1, 2, None, 3])
        self.assertEqual(len(replies[1]["result"]["tools"]), 12)
        self.assertEqual(replies[2]["error"]["code"], -32700)
        self.assertIsNone(srv._conn)

    def test_serve_broken_pipe_returns_zero(self):
        srv = self.make_server()

        class Broken:
            def write(self, _text):
                raise BrokenPipeError

            def flush(self):
                pass

        rc = srv.serve(stdin=io.StringIO(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}) + "\n"), stdout=Broken())
        self.assertEqual(rc, 0)

    def test_close_idempotent_and_reconnects(self):
        srv = self.make_server()
        conn = srv.conn
        self.assertIs(srv.conn, conn)
        srv.close()
        srv.close()
        self.assertIsNone(srv._conn)
        new_conn = srv.conn
        self.assertIsNot(new_conn, conn)
        self.assertIs(srv.conn, new_conn)
        srv.close()
        self.assertIsNone(srv._conn)


class MemoryToolTests(McpTestBase):
    def test_empty_database_messages(self):
        srv = self.make_server()
        _, text = self.call(srv, "memory_search", query="anything")
        self.assertIn("记忆库是空的", text)
        _, text = self.call(srv, "memory_read", id=1)
        self.assertEqual(text, "没有找到编号为 #1 的记忆。")
        _, text = self.call(srv, "memory_forget", id=1)
        self.assertEqual(text, "没有找到编号为 #1 的记忆。")
        _, text = self.call(srv, "memory_supersede", old_id=1, text="x")
        self.assertEqual(text, "旧条目 #1 不存在。")
        _, text = self.call(srv, "memory_list_events")
        self.assertEqual(text, "还没有事件记录。")
        _, text = self.call(srv, "episode_search", query="anything")
        self.assertEqual(text, "卷宗库是空的。")
        _, text = self.call(srv, "episode_read", id="nope")
        self.assertEqual(text, "没有找到卷宗「nope」。")

    def test_remember_search_read(self):
        srv = self.make_server()
        _, text = self.call(srv, "memory_remember", text="用户偏好喝乌龙茶，不加糖。", keywords="乌龙茶, 饮品")
        self.assertTrue(text.startswith("已记下 1 条（归属 operator，重要度 0.80，来源 mcp）"), text)
        row = store.get_impression(srv.conn, 1)
        self.assertEqual(row["owner"], "operator")
        self.assertEqual(row["source"], "mcp")
        self.assertEqual(row["origin"], "mcp:external")
        self.assertEqual(row["said_by"], "agent")
        self.assertEqual(row["keywords"], "乌龙茶, 饮品")
        self.assertAlmostEqual(row["importance"], 0.8)
        _, text = self.call(srv, "memory_search", query="乌龙茶", limit=3)
        self.assertIn("找到 1 条", text)
        self.assertIn("#1", text)
        self.assertIn("乌龙茶", text)
        self.assertIn("相关度", text)
        _, text = self.call(srv, "memory_read", id=1)
        self.assertIn("正文：用户偏好喝乌龙茶，不加糖。", text)
        self.assertIn("归属：operator", text)
        self.assertIn("关键词：乌龙茶, 饮品", text)
        self.assertIn("命中：1", text)
        # read bumps hits again
        _, text = self.call(srv, "memory_read", id=1)
        self.assertIn("命中：1", text)  # read doesn't bump hits, only search does
        api.search_memory(srv.conn, "乌龙茶", top_k=1)
        self.assertEqual(store.get_impression(srv.conn, 1)["hits"], 2)

    def test_remember_options_and_duplicate(self):
        srv = self.make_server()
        _, text = self.call(srv, "memory_remember", text="部署前先备份数据库。", keywords=["部署", "备份"], importance=0.3)
        self.assertIn("重要度 0.30", text)
        row = store.get_impression(srv.conn, 1)
        self.assertEqual(row["keywords"], "部署, 备份")
        self.assertAlmostEqual(row["importance"], 0.3)
        _, text = self.call(srv, "memory_remember", text="部署前先备份数据库。", keywords="别的")
        self.assertIn("已经记过了", text)
        self.assertEqual(store.count_impressions(srv.conn), 1)

    def test_remember_splits_long_text(self):
        srv = self.make_server()
        sentences = "".join(f"这是第{i}条比较长的记忆内容用来测试拆分上限。" for i in range(1, 7))
        self.assertGreater(len(sentences), 3 * store.PIECE_SOFT_LIMIT)
        _, text = self.call(srv, "memory_remember", text=sentences)
        self.assertIn("已记下 3 条", text)
        self.assertIn("按句子拆成 3 条", text)
        self.assertIn("另有 3 段超出上限未写入", text)
        rows = [store.get_impression(srv.conn, i) for i in (1, 2, 3)]
        self.assertTrue(all(len(r["text"]) <= store.PIECE_SOFT_LIMIT for r in rows))
        self.assertEqual(store.count_impressions(srv.conn), 3)
        self.assertIn("这是第1条", rows[0]["text"])
        self.assertIn("这是第3条", rows[2]["text"])

    def test_remember_single_long_sentence_note(self):
        srv = self.make_server()
        _, text = self.call(srv, "memory_remember", text="".join(chr(0x4E00 + i) for i in range(95)))
        self.assertIn("已记下 3 条", text)
        self.assertIn("按句子拆成 3 条", text)
        self.assertIn("每条正文已截到上限以内", text)
        _, text = self.call(srv, "memory_remember", text="短句一。短句二。")
        self.assertTrue(text.startswith("已记下 1 条"))
        self.assertNotIn("拆成", text)

    def test_remember_redacts_sensitive(self):
        srv = self.make_server()
        _, text = self.call(srv, "memory_remember", text="接口密钥是 sk-abcdefghijklmnop123456，别外传。")
        self.assertIn("已记下 1 条", text)
        self.assertIn("敏感信息已隐去", text)
        self.assertIn("密钥×1", text)
        self.assertNotIn("abcdefghijklmnop", text)
        row = store.get_impression(srv.conn, 1)
        self.assertIn("《已隐去：密钥》", row["text"])
        self.assertNotIn("sk-abc", row["text"])
        _, text = self.call(srv, "memory_search", query="接口密钥", limit=3)
        self.assertNotIn("sk-abc", text)
        self.assertIn("《已隐去：密钥》", text)
        raw_db = self.db_path.read_bytes()
        self.assertNotIn(b"sk-abcdefghijklmnop123456", raw_db)

    def test_remember_redacts_keywords_in_reads_search_and_events(self):
        srv = self.make_server()
        secret = "sk-abcdefghijklmnop123456"
        _, text = self.call(srv, "memory_remember", text="普通", keywords=secret)
        self.assertIn("已记下 1 条", text)
        self.assertNotIn(secret, text)
        row = store.get_impression(srv.conn, 1)
        self.assertEqual(row["keywords"], "《已隐去：密钥》")
        self.assertNotIn(secret.encode("utf-8"), self.db_path.read_bytes())
        raw_events = self.events_path.read_text(encoding="utf-8")
        self.assertIn("《已隐去：密钥》", raw_events)
        self.assertNotIn(secret, raw_events)
        add_event = events.read(self.events_path)[-1]
        self.assertEqual(add_event["kind"], "add")
        self.assertEqual(add_event["detail"]["keywords"], "《已隐去：密钥》")
        _, read_text = self.call(srv, "memory_read", id=1)
        self.assertIn("《已隐去：密钥》", read_text)
        self.assertNotIn(secret, read_text)
        _, search_text = self.call(srv, "memory_search", query="普通")
        self.assertIn("《已隐去：密钥》", search_text)
        self.assertNotIn(secret, search_text)
        # Changing keywords writes sanitized from/to into the event ledger too.
        self.assertTrue(api.set_keywords(srv.conn, 1, ["普通标签", secret]))
        self.assertEqual(
            store.get_impression(srv.conn, 1)["keywords"], "普通标签, 《已隐去：密钥》"
        )
        raw_events = self.events_path.read_text(encoding="utf-8")
        self.assertNotIn(secret, raw_events)
        kw_event = [r for r in events.read(self.events_path) if r["kind"] == "keywords"][-1]
        self.assertEqual(
            kw_event["detail"],
            {"from": "《已隐去：密钥》", "to": "普通标签, 《已隐去：密钥》"},
        )
        _, events_text = self.call(srv, "memory_list_events", id=1)
        self.assertNotIn(secret, events_text)
        self.assertIn("keywords", events_text)
        _, read_text = self.call(srv, "memory_read", id=1)
        self.assertIn("普通标签, 《已隐去：密钥》", read_text)
        self.assertNotIn(secret, read_text)

    def test_search_no_hits_and_min_score(self):
        srv = self.make_server()
        self.call(srv, "memory_remember", text="每周五下午整理测试用例。", keywords="测试")
        _, text = self.call(srv, "memory_search", query="今天晚饭吃什么")
        self.assertIn("没有找到相关的记忆", text)
        self.assertIn("门槛 0.50", text)
        _, text = self.call(srv, "memory_search", query="整理测试", min_score=99)
        self.assertIn("没有找到相关的记忆", text)
        _, text = self.call(srv, "memory_search", query="整理测试", min_score="bad")
        self.assertIn("找到 1 条", text)
        _, text = self.call(srv, "memory_search", query="整理测试", limit=9999, min_score=-5)
        self.assertIn("找到 1 条", text)

    def test_search_limit_clamping(self):
        srv = self.make_server()
        for i in range(6):
            self.call(srv, "memory_remember", text=f"项目进度记录第{i}条：测试条目。", keywords="进度")
        _, text = self.call(srv, "memory_search", query="项目进度", limit=2)
        self.assertIn("找到 2 条", text)
        _, text = self.call(srv, "memory_search", query="项目进度", limit=0)
        self.assertIn("找到 1 条", text)
        _, text = self.call(srv, "memory_search", query="项目进度", limit="bad")
        self.assertIn("找到 3 条", text)

    def test_forget_and_audit_events(self):
        srv = self.make_server()
        self.call(srv, "memory_remember", text="用户喜欢喝乌龙茶。", keywords="乌龙茶, 饮品")
        _, text = self.call(srv, "memory_remember", text="用户改喝普洱茶。", keywords="普洱茶, 饮品")
        _, text = self.call(srv, "memory_search", query="乌龙茶", limit=3)
        self.assertIn("#1", text)
        _, text = self.call(srv, "memory_forget", id=1, reason="偏好已变化")
        self.assertIn("已归档 #1", text)
        self.assertIn("不再参与召回", text)
        self.assertEqual(store.get_impression(srv.conn, 1)["status"], "archived")
        _, text = self.call(srv, "memory_search", query="乌龙茶", limit=3)
        self.assertNotIn("#1", text)
        _, text = self.call(srv, "memory_read", id=1)
        self.assertIn("状态：archived", text)
        self.assertIn("用户喜欢喝乌龙茶", text)  # soft delete keeps the text traceable
        _, text = self.call(srv, "memory_forget", id=1)
        self.assertEqual(text, "#1 已经是归档状态。")
        _, text = self.call(srv, "memory_list_events", limit=50)
        self.assertIn("add", text)
        self.assertIn("status", text)
        self.assertIn("text=（已隐去）", text)
        self.assertIn("偏好已变化", text)
        steps = text.splitlines()
        self.assertEqual(len(steps), 3)
        _, status_only = self.call(srv, "memory_list_events", kind="status")
        self.assertEqual(len(status_only.splitlines()), 1)
        self.assertIn("from=（已隐去）", status_only)
        self.assertIn("to=（已隐去）", status_only)
        self.assertIn("偏好已变化", status_only)
        _, text = self.call(srv, "memory_list_events", kind="bogus")
        self.assertIn("没有「bogus」这一类", text)
        self.assertIn("add", text)
        _, one = self.call(srv, "memory_list_events", limit=1)
        self.assertEqual(len(one.splitlines()), 1)
        _, by_id = self.call(srv, "memory_list_events", id=1)
        self.assertEqual(len(by_id.splitlines()), 2)
        _, all_rows = self.call(srv, "memory_list_events", limit="bad")
        self.assertEqual(len(all_rows.splitlines()), 3)

    def test_supersede_flow(self):
        srv = self.make_server()
        self.call(srv, "memory_remember", text="旧方案：先发布再备份。", keywords="发布, 备份")
        _, text = self.call(srv, "memory_supersede", old_id=1, text="新方案：先备份再发布。", keywords="发布, 备份")
        self.assertIn("已用 #2 取代 #1", text)
        old = store.get_impression(srv.conn, 1)
        new = store.get_impression(srv.conn, 2)
        self.assertEqual(old["status"], "superseded")
        self.assertEqual(old["superseded_by"], 2)
        self.assertEqual(new["status"], "active")
        self.assertEqual(new["owner"], "operator")
        _, text = self.call(srv, "memory_search", query="发布 备份", limit=5)
        self.assertIn("#2", text)
        self.assertNotIn("#1", text)
        _, text = self.call(srv, "memory_read", id=1)
        self.assertIn("superseded", text)
        # superseding an already superseded / archived row is refused
        _, text = self.call(srv, "memory_supersede", old_id=1, text="再来一条完全不同的结论。")
        self.assertIn("只有 active/faded 的条目能被取代", text)
        self.assertEqual(store.count_impressions(srv.conn), 2)
        # duplicate new text doesn't touch the old row
        _, text = self.call(srv, "memory_supersede", old_id=2, text="新方案：先备份再发布。")
        self.assertIn("与已有记忆重复", text)
        self.assertEqual(store.get_impression(srv.conn, 2)["status"], "active")
        self.assertIsNone(store.get_impression(srv.conn, 2)["superseded_by"])

    def test_supersede_rollback_when_mark_fails(self):
        srv = self.make_server()
        self.call(srv, "memory_remember", text="旧结论一。", keywords="旧")
        with mock.patch.object(mcp_server.supersede_mod, "mark", return_value="boom"):
            _, text = self.call(srv, "memory_supersede", old_id=1, text="新结论二。", keywords="新")
        self.assertIn("取代失败：boom", text)
        self.assertIn("已归档回滚", text)
        self.assertEqual(store.get_impression(srv.conn, 1)["status"], "active")
        new = store.get_impression(srv.conn, 2)
        self.assertEqual(new["status"], "archived")
        self.assertIsNone(new["superseded_by"])

    def test_supersede_long_text_mentions_extra_ids(self):
        srv = self.make_server()
        self.call(srv, "memory_remember", text="旧结论：一句话。", keywords="结论")
        _, text = self.call(srv, "memory_supersede", old_id=1, text="".join(chr(0x4E00 + i) for i in range(95)))
        self.assertIn("已用 #2 取代 #1", text)
        self.assertIn("拆成多条", text)
        self.assertIn("#3", text)
        self.assertIn("#4", text)
        self.assertEqual(store.get_impression(srv.conn, 1)["superseded_by"], 2)

    def test_events_after_supersede(self):
        srv = self.make_server()
        self.call(srv, "memory_remember", text="旧方案甲。")
        self.call(srv, "memory_supersede", old_id=1, text="新方案乙。")
        rows = events.read(self.events_path)
        self.assertEqual([r["kind"] for r in rows], ["add", "add", "supersede"])
        _, text = self.call(srv, "memory_list_events", kind="supersede")
        self.assertIn("supersede", text)
        self.assertIn("#1,#2", text)
        self.assertNotIn("旧方案甲", text)
        self.assertNotIn("新方案乙", text)

    def test_events_filter_by_impression_id_and_kind(self):
        srv = self.make_server()
        self.call(srv, "memory_remember", text="第一条事件记录", keywords="测试")
        self.call(srv, "memory_remember", text="第二条事件记录", keywords="测试")
        self.call(srv, "memory_supersede", old_id=1, text="新版第一条记录")
        _, text = self.call(srv, "memory_list_events", id=1)
        self.assertIn("add", text)
        self.assertIn("supersede", text)
        self.assertIn("#1", text)
        self.assertNotIn("#2", text)
        _, text = self.call(srv, "memory_list_events", id=2, kind="add")
        self.assertIn("#2", text)
        self.assertNotIn("#1", text)
        _, text = self.call(srv, "memory_list_events", id=999)
        self.assertIn("还没有事件记录", text)
        bad = self.rpc(srv, "tools/call", {"name": "memory_list_events", "arguments": {"id": "not-a-number"}})
        self.assertTrue(bad["result"].get("isError"))
        self.assertEqual(self.rpc(srv, "ping")["result"], {})


class EpisodeToolTests(McpTestBase):
    def test_save_read_search(self):
        srv = self.make_server()
        _, text = self.call(
            srv,
            "episode_save",
            id="deploy-checklist",
            title="Deploy checklist",
            body="Verify backup before migration.\nThen deploy.",
            keywords="deploy, checklist",
            lesson="Backup first.",
        )
        self.assertIn("已保存卷宗 deploy-checklist（Deploy checklist", text)
        p = self.episodes_dir / "deploy-checklist.md"
        self.assertTrue(p.is_file())
        _, text = self.call(srv, "episode_read", id="deploy-checklist")
        self.assertIn("# Deploy checklist", text)
        self.assertIn("编号：deploy-checklist", text)
        self.assertIn("归属：operator", text)
        self.assertIn("结论：Backup first.", text)
        self.assertIn("Verify backup before migration.", text)
        _, text = self.call(srv, "episode_search", query="deploy checklist")
        self.assertIn("deploy-checklist", text)
        self.assertIn("相关度", text)
        self.assertIn("结论：Backup first.", text)
        _, text = self.call(srv, "episode_search", query="completely unrelated zebra")
        self.assertIn("没有找到相关的卷宗", text)
        _, text = self.call(srv, "episode_search", query="deploy", limit=1)
        self.assertIn("找到 1 份卷宗", text)

    def test_generated_id_and_default_title(self):
        srv = self.make_server()
        _, text = self.call(srv, "episode_save", body="First line becomes title\nmore body")
        self.assertRegex(text, r"已保存卷宗 ep-\d{8}-\d{6}-first-line-becomes-title（First line becomes title")
        rows = episodes.list(self.episodes_dir)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["title"], "First line becomes title")

    def test_overwrite_and_redaction(self):
        srv = self.make_server()
        _, text = self.call(
            srv,
            "episode_save",
            id="incident",
            title="Key sk-abcdefghijklmnop123456 leaked",
            body="Contact 13800138000; password: hunter2secret; card 4111 1111 1111 1111.",
            lesson="验证码：482913",
            keywords=["incident", "密钥"],
            importance=0.9,
        )
        self.assertIn("敏感信息已隐去", text)
        self.assertIn("密钥×1", text)
        for secret in ("sk-abcdefghijklmnop123456", "13800138000", "hunter2secret", "4111 1111 1111 1111", "482913"):
            self.assertNotIn(secret, text)
        _, text = self.call(srv, "episode_read", id="incident")
        self.assertIn("# Key 《已隐去：密钥》 leaked", text)
        self.assertIn("《已隐去：手机号》", text)
        self.assertNotIn("hunter2secret", text)
        raw = (self.episodes_dir / "incident.md").read_text(encoding="utf-8")
        for secret in ("sk-abcdefghijklmnop123456", "13800138000", "hunter2secret", "4111 1111 1111 1111", "482913"):
            self.assertNotIn(secret, raw)
        _, text = self.call(srv, "episode_save", id="incident", title="Clean version", body="Nothing secret now.")
        self.assertIn("已覆盖保存卷宗 incident", text)
        rows = episodes.list(self.episodes_dir)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["title"], "Clean version")
        # fields not supplied on overwrite fall back to defaults (importance 0.8)
        self.assertAlmostEqual(rows[0]["importance"], 0.8)

    def test_episode_events_recorded(self):
        srv = self.make_server()
        self.call(srv, "episode_save", id="ep1", title="Ep one", body="body")
        rows = events.read(self.events_path)
        self.assertEqual([r["kind"] for r in rows], ["slot"])
        self.assertEqual(rows[0]["source"], "episode")
        self.assertEqual(rows[0]["detail"]["episode"], "ep1")
        _, text = self.call(srv, "memory_list_events")
        self.assertIn("slot", text)
        self.assertIn("title=（已隐去）", text)
        self.assertNotIn("Ep one", text)

    def test_episode_keywords_redacted_on_save_and_read(self):
        srv = self.make_server()
        secret = "sk-abcdefghijklmnop123456"
        _, text = self.call(
            srv,
            "episode_save",
            id="kw-ep",
            title="标签测试",
            body="正文内容不含秘密。",
            keywords=[secret, "普通标签"],
        )
        self.assertIn("已保存卷宗 kw-ep", text)
        self.assertNotIn(secret, text)
        on_disk = (self.episodes_dir / "kw-ep.md").read_text(encoding="utf-8")
        self.assertNotIn(secret, on_disk)
        self.assertIn("《已隐去：密钥》", on_disk)
        _, read_text = self.call(srv, "episode_read", id="kw-ep")
        self.assertIn("《已隐去：密钥》, 普通标签", read_text)
        self.assertNotIn(secret, read_text)
        _, search_text = self.call(srv, "episode_search", query="标签测试")
        self.assertNotIn(secret, search_text)

    def test_manual_markdown_edit_masked_in_episode_tools(self):
        srv = self.make_server()
        self.call(
            srv,
            "episode_save",
            id="hand",
            title="Original title",
            body="Original body",
            keywords="original",
            lesson="original lesson",
        )
        secret = "sk-abcdefghijklmnop123456"
        manual = "\n".join(
            [
                "---",
                "id: hand",
                f"title: Incident {secret} leaked",
                "created_at: 2026-01-01T00:00:00+00:00",
                "agent_id: default",
                "owner: operator",
                "importance: 0.8",
                f"keywords: backup, {secret}, 验证码：482913",
                "sources:",
                "lesson: Rotate after 验证码：482913",
                "---",
                "",
                "Backup body with password: hunter2secret and 13800138000.",
                "",
            ]
        )
        (self.episodes_dir / "hand.md").write_text(manual, encoding="utf-8", newline="\n")
        secrets = (secret, "482913", "hunter2secret", "13800138000")
        _, read_text = self.call(srv, "episode_read", id="hand")
        for marker in ("《已隐去：密钥》", "《已隐去：验证码》", "《已隐去：密码》", "《已隐去：手机号》"):
            self.assertIn(marker, read_text)
        for leaked in secrets:
            self.assertNotIn(leaked, read_text)
        _, search_text = self.call(srv, "episode_search", query="Incident backup")
        self.assertIn("《已隐去：密钥》", search_text)
        self.assertIn("《已隐去：验证码》", search_text)
        self.assertIn("《已隐去：密码》", search_text)
        self.assertIn("《已隐去：手机号》", search_text)
        for leaked in secrets:
            self.assertNotIn(leaked, search_text)


class ReadWriteGateTests(McpTestBase):
    def _seed(self, srv):
        self.call(srv, "memory_remember", text="公共约定：部署前先备份。", keywords="部署, 备份, 约定")
        api.remember(
            srv.conn,
            "代理私有记忆：暗号蓝鲸。",
            owner="agent",
            agent_id="other",
            keywords="暗号, 蓝鲸, 私有",
            source="seed",
            events_path=self.events_path,
        )
        episodes.save("op-ep", "Operator runbook", "deploy backup steps", episodes_dir=self.episodes_dir, owner="operator")
        episodes.save("ag-ep", "Agent secret runbook", "agent only deploy backup steps", episodes_dir=self.episodes_dir, owner="agent")

    def test_gate_closed_by_default(self):
        os.environ.pop("AGENT_MEMORY_READ_AGENT", None)
        self.assertFalse(config.read_agent())
        srv = self.make_server()
        self.assertFalse(srv.gate_open)
        self.assertEqual(srv._visible_owners(), ("operator",))
        self._seed(srv)
        _, text = self.call(srv, "memory_search", query="部署 备份 约定", limit=10)
        self.assertIn("#1", text)
        self.assertNotIn("#2", text)
        _, text = self.call(srv, "memory_search", query="暗号 蓝鲸", limit=10)
        self.assertIn("没有找到相关的记忆", text)
        self.assertNotIn("蓝鲸", text)
        _, text = self.call(srv, "memory_read", id=2)
        self.assertIn("不在可读范围", text)
        self.assertNotIn("蓝鲸", text)
        _, text = self.call(srv, "memory_forget", id=2)
        self.assertIn("不在可读范围", text)
        self.assertEqual(store.get_impression(srv.conn, 2)["status"], "active")
        _, text = self.call(srv, "memory_supersede", old_id=2, text="试图覆盖代理记忆。")
        self.assertIn("不在可读范围", text)
        self.assertEqual(store.count_impressions(srv.conn), 2)
        _, text = self.call(srv, "episode_read", id="ag-ep")
        self.assertIn("不在可读范围", text)
        self.assertNotIn("Agent secret runbook", text)
        _, text = self.call(srv, "episode_search", query="runbook deploy backup", limit=10)
        self.assertIn("op-ep", text)
        self.assertNotIn("ag-ep", text)
        _, text = self.call(srv, "episode_list")
        self.assertIn("op-ep", text)
        self.assertNotIn("ag-ep", text)
        self.assertNotIn("Agent secret runbook", text)
        _, text = self.call(srv, "episode_forget", id="ag-ep", reason="x")
        self.assertIn("不在可读范围", text)
        self.assertEqual(episodes.read("ag-ep", episodes_dir=self.episodes_dir)["status"], "active")
        before = sorted(p.name for p in self.episodes_dir.glob("*.md"))
        _, text = self.call(srv, "episode_supersede", old_id="ag-ep", body="trying to replace hidden episode")
        self.assertIn("不在可读范围", text)
        self.assertEqual(sorted(p.name for p in self.episodes_dir.glob("*.md")), before)
        self.assertEqual(episodes.read("ag-ep", episodes_dir=self.episodes_dir)["status"], "active")
        _, text = self.call(srv, "memory_list_events", limit=100)
        self.assertNotIn("Agent secret runbook", text)
        self.assertNotIn("Public", text)
        # writes through MCP are still owned by operator and visible
        _, text = self.call(srv, "memory_remember", text="新约定：发布后也备份。", keywords="发布, 备份, 约定")
        self.assertIn("归属 operator", text)
        newest = store.list_all(srv.conn)[-1]
        self.assertEqual(newest["owner"], "operator")

    def test_gate_open_env_reads_agent_rows_but_writes_operator(self):
        os.environ["AGENT_MEMORY_READ_AGENT"] = "1"
        srv = self.make_server()
        self.assertTrue(srv.gate_open)
        self.assertIsNone(srv._visible_owners())
        self._seed(srv)
        _, text = self.call(srv, "memory_search", query="暗号 蓝鲸", limit=10)
        self.assertIn("#2", text)
        _, text = self.call(srv, "memory_read", id=2)
        self.assertIn("代理私有记忆：暗号蓝鲸。", text)
        self.assertIn("归属：agent", text)
        _, text = self.call(srv, "episode_read", id="ag-ep")
        self.assertIn("# Agent secret runbook", text)
        _, text = self.call(srv, "episode_search", query="runbook deploy backup", limit=10)
        self.assertIn("op-ep", text)
        self.assertIn("ag-ep", text)
        _, text = self.call(srv, "episode_list")
        self.assertIn("op-ep", text)
        self.assertIn("ag-ep", text)
        _, text = self.call(srv, "memory_remember", text="新写一条仍归 operator。", keywords="归属")
        self.assertIn("归属 operator", text)
        newest = store.list_all(srv.conn)[-1]
        self.assertEqual(newest["owner"], "operator")
        # with the gate open a visible agent row can be forgotten
        _, text = self.call(srv, "memory_forget", id=2, reason="清理")
        self.assertIn("已归档 #2", text)
        self.assertEqual(store.get_impression(srv.conn, 2)["status"], "archived")

    def test_only_hidden_rows_gives_clear_message(self):
        os.environ.pop("AGENT_MEMORY_READ_AGENT", None)
        srv = self.make_server()
        conn = srv.conn
        api.remember(conn, "代理独占记忆：只属于 agent。", owner="agent", keywords="独占", events_path=self.events_path)
        _, text = self.call(srv, "memory_search", query="独占记忆")
        self.assertIn("默认只允许读取归属 operator 的记忆", text)
        self.assertNotIn("#1", text)
        episodes.save("ag-only", "Agent only episode", "agent body deploy", episodes_dir=self.episodes_dir, owner="agent")
        _, text = self.call(srv, "episode_search", query="agent episode deploy")
        self.assertIn("默认只允许读取归属 operator 的卷宗", text)
        _, text = self.call(srv, "episode_list")
        self.assertIn("默认只允许读取归属 operator 的卷宗", text)

    def test_explicit_read_agent_overrides_env(self):
        os.environ["AGENT_MEMORY_READ_AGENT"] = "1"
        self.assertFalse(self.make_server(read_agent=False).gate_open)
        os.environ.pop("AGENT_MEMORY_READ_AGENT", None)
        self.assertTrue(self.make_server(read_agent=True).gate_open)

    def test_env_truthy_values(self):
        for value, expected in (("1", True), ("true", True), ("YES", True), ("on", True), (" On ", True), ("0", False), ("", False), ("no", False), ("2", False)):
            os.environ["AGENT_MEMORY_READ_AGENT"] = value
            self.assertEqual(config.read_agent(), expected, repr(value))
        os.environ.pop("AGENT_MEMORY_READ_AGENT", None)
        self.assertFalse(config.read_agent())


class EpisodeLifecycleToolTests(McpTestBase):
    def test_list_default_active_status_filter_and_columns(self):
        srv = self.make_server()
        _, text = self.call(srv, "episode_list")
        self.assertIn("卷宗库是空的", text)
        self.call(srv, "episode_save", id="e1", title="One", body="body one")
        self.call(srv, "episode_save", id="e2", title="Two", body="body two")
        self.call(srv, "episode_forget", id="e2", reason="old plan")
        _, text = self.call(srv, "episode_list")
        lines = text.splitlines()
        self.assertEqual(lines[0], "编号 | 标题 | 时间 | 归属 | 状态")
        self.assertIn("e1", text)
        self.assertIn("| active", text)
        self.assertNotIn("e2", text)
        _, text = self.call(srv, "episode_list", status="archived")
        self.assertIn("e2", text)
        self.assertIn("| archived", text)
        self.assertNotIn("e1", text)
        _, text = self.call(srv, "episode_list", status="superseded")
        self.assertIn("没有状态为 superseded 的卷宗", text)
        _, text = self.call(srv, "episode_list", status="all")
        self.assertIn("e1", text)
        self.assertIn("e2", text)
        _, text = self.call(srv, "episode_list", status="bogus")
        self.assertIn("active / archived / superseded / all", text)
        self.call(srv, "episode_save", id="e3", title="Three", body="body three")
        self.call(srv, "episode_supersede", old_id="e3", body="body three v2")
        _, text = self.call(srv, "episode_list", status="superseded")
        self.assertIn("e3", text)
        self.assertIn("| superseded", text)
        _, text = self.call(srv, "episode_list", limit=1)
        self.assertEqual(len(text.splitlines()), 2)

    def test_forget_archives_softly_and_records_event(self):
        srv = self.make_server()
        self.call(srv, "episode_save", id="old-plan", title="Old plan", body="Deploy on Friday with backup.")
        _, text = self.call(srv, "episode_forget", id="old-plan", reason="replaced by new plan")
        self.assertIn("已归档卷宗 old-plan", text)
        self.assertTrue((self.episodes_dir / "old-plan.md").is_file())
        stored = episodes.read("old-plan", episodes_dir=self.episodes_dir)
        self.assertEqual(stored["status"], "archived")
        self.assertEqual(stored["archive_reason"], "replaced by new plan")
        self.assertEqual(stored["superseded_by"], "")
        self.assertEqual(stored["superseded_at"], "")
        self.assertIn("Deploy on Friday with backup.", stored["body"])
        _, text = self.call(srv, "episode_read", id="old-plan")
        self.assertIn("状态：archived · 归档原因：replaced by new plan", text)
        self.assertIn("Deploy on Friday with backup.", text)
        _, text = self.call(srv, "episode_search", query="Friday deploy backup")
        self.assertNotIn("old-plan", text)
        _, text = self.call(srv, "episode_forget", id="old-plan")
        self.assertIn("已经是归档状态", text)
        _, text = self.call(srv, "episode_forget", id="missing")
        self.assertIn("没有找到卷宗", text)
        rows = events.read(self.events_path)
        self.assertEqual([r["kind"] for r in rows], ["slot", "status"])
        self.assertEqual(rows[1]["source"], "episode")
        self.assertEqual(rows[1]["detail"]["episode"], "old-plan")
        self.assertEqual(rows[1]["detail"]["status"], "archived")
        self.assertEqual(rows[1]["detail"]["reason"], "replaced by new plan")
        _, text = self.call(srv, "memory_list_events", limit=50)
        self.assertIn("status", text)

    def test_supersede_inherits_fields_and_records_events(self):
        srv = self.make_server()
        self.call(
            srv,
            "episode_save",
            id="old",
            title="Deploy policy",
            body="Deploy on Friday.",
            keywords=["deploy", "policy"],
            lesson="Backup first.",
            importance=0.7,
        )
        _, text = self.call(srv, "episode_supersede", old_id="old", body="Deploy on Monday with restore drill.")
        self.assertIn("取代 old", text)
        rows = episodes.list(self.episodes_dir, status="all")
        self.assertEqual(len(rows), 2)
        old = episodes.read("old", episodes_dir=self.episodes_dir)
        self.assertEqual(old["status"], "superseded")
        new_id = old["superseded_by"]
        self.assertTrue(new_id)
        self.assertTrue(old["superseded_at"])
        self.assertEqual(old["archive_reason"], "")
        self.assertEqual(old["body"].rstrip("\n"), "Deploy on Friday.")
        new = episodes.read(new_id, episodes_dir=self.episodes_dir)
        self.assertEqual(new["status"], "active")
        self.assertEqual(new["title"], "Deploy policy")
        self.assertEqual(new["keywords"], ["deploy", "policy"])
        self.assertEqual(new["lesson"], "Backup first.")
        self.assertAlmostEqual(new["importance"], 0.7)
        self.assertEqual(new["owner"], "operator")
        self.assertEqual(new["body"].rstrip("\n"), "Deploy on Monday with restore drill.")
        self.assertEqual(new["superseded_by"], "")
        self.assertEqual(new["superseded_at"], "")
        self.assertEqual(new["archive_reason"], "")
        _, text = self.call(srv, "episode_read", id="old")
        self.assertIn("状态：superseded · 被替代为 " + new_id, text)
        self.assertIn("Deploy on Friday.", text)
        _, text = self.call(srv, "episode_read", id=new_id)
        self.assertIn("状态：active", text)
        _, text = self.call(srv, "episode_search", query="Deploy policy", limit=10)
        self.assertIn(new_id, text)
        self.assertNotIn("编号：old\n", text)
        _, text = self.call(srv, "episode_list")
        self.assertIn(new_id, text)
        self.assertNotIn(" | old | ", text)
        kinds = [r["kind"] for r in events.read(self.events_path)]
        self.assertEqual(kinds, ["slot", "slot", "supersede"])
        sup = events.read(self.events_path)[2]
        self.assertEqual(sup["source"], "episode")
        self.assertEqual(sup["detail"]["old_id"], "old")
        self.assertEqual(sup["detail"]["new_id"], new_id)
        self.assertEqual(sup["detail"]["episode"], "old")
        _, text = self.call(srv, "episode_supersede", old_id="old", body="again")
        self.assertIn("只有 active 的卷宗能被取代", text)
        self.assertEqual(len(episodes.list(self.episodes_dir, status="all")), 2)
        _, text = self.call(srv, "episode_supersede", old_id="missing", body="x")
        self.assertIn("没有找到卷宗", text)

    def test_supersede_can_override_inherited_fields(self):
        srv = self.make_server()
        self.call(srv, "episode_save", id="o", title="Old title", body="Old body", keywords="a, b", lesson="Old lesson", importance=0.4)
        _, text = self.call(
            srv,
            "episode_supersede",
            old_id="o",
            title="New title",
            body="New body",
            keywords="x, y",
            lesson="New lesson",
            importance=0.95,
        )
        self.assertIn("已用卷宗", text)
        old = episodes.read("o", episodes_dir=self.episodes_dir)
        new = episodes.read(old["superseded_by"], episodes_dir=self.episodes_dir)
        self.assertEqual(new["title"], "New title")
        self.assertEqual(new["keywords"], ["x", "y"])
        self.assertEqual(new["lesson"], "New lesson")
        self.assertAlmostEqual(new["importance"], 0.95)
        self.assertEqual(old["title"], "Old title")
        self.assertEqual(old["lesson"], "Old lesson")

    def test_forget_refuses_superseded(self):
        srv = self.make_server()
        self.call(srv, "episode_save", id="o", title="T", body="B")
        self.call(srv, "episode_supersede", old_id="o", body="B2")
        old = episodes.read("o", episodes_dir=self.episodes_dir)
        _, text = self.call(srv, "episode_forget", id="o", reason="x")
        self.assertIn("已被取代", text)
        self.assertIn(old["superseded_by"], text)
        self.assertEqual(episodes.read("o", episodes_dir=self.episodes_dir)["status"], "superseded")

    def test_supersede_failure_leaves_no_partial_state(self):
        srv = self.make_server()
        self.call(srv, "episode_save", id="o", title="T", body="B")
        before = sorted(p.name for p in self.episodes_dir.glob("*.md"))
        events_before = events.read(self.events_path)
        with mock.patch.object(episodes, "mark_superseded", side_effect=RuntimeError("disk full")):
            raw = self.rpc(
                srv,
                "tools/call",
                {"name": "episode_supersede", "arguments": {"old_id": "o", "body": "new body"}},
            )
        result = raw["result"]
        text = "\n".join(c.get("text", "") for c in result.get("content", []))
        self.assertTrue(result.get("isError") or "取代失败" in text)
        self.assertIn("回滚", text)
        self.assertEqual(sorted(p.name for p in self.episodes_dir.glob("*.md")), before)
        old = episodes.read("o", episodes_dir=self.episodes_dir)
        self.assertEqual(old["status"], "active")
        self.assertEqual(old["body"].rstrip("\n"), "B")
        self.assertEqual(old["superseded_by"], "")
        self.assertEqual(events.read(self.events_path), events_before)
        self.assertEqual(list(self.episodes_dir.glob("*.tmp")), [])
        # a subsequent successful supersede still works
        _, text = self.call(srv, "episode_supersede", old_id="o", body="new body")
        self.assertIn("取代 o", text)
        self.assertEqual(len(episodes.list(self.episodes_dir, status="all")), 2)

    def test_supersede_save_failure_leaves_old_untouched(self):
        srv = self.make_server()
        self.call(srv, "episode_save", id="o", title="T", body="B")
        before = sorted(p.name for p in self.episodes_dir.glob("*.md"))
        with mock.patch.object(episodes, "save", side_effect=OSError("no space")):
            raw = self.rpc(
                srv,
                "tools/call",
                {"name": "episode_supersede", "arguments": {"old_id": "o", "body": "new body"}},
            )
        result = raw["result"]
        text = "\n".join(c.get("text", "") for c in result.get("content", []))
        self.assertTrue(result.get("isError") or "取代失败" in text)
        self.assertEqual(sorted(p.name for p in self.episodes_dir.glob("*.md")), before)
        self.assertEqual(episodes.read("o", episodes_dir=self.episodes_dir)["status"], "active")

    def test_legacy_episode_without_lifecycle_fields_defaults_active(self):
        srv = self.make_server()
        self.episodes_dir.mkdir(parents=True, exist_ok=True)
        legacy = "\n".join(
            [
                "---",
                "id: legacy",
                "title: Legacy episode",
                "created_at: 2026-01-01T00:00:00+00:00",
                "agent_id: default",
                "owner: operator",
                "importance: 0.8",
                "keywords: legacy, deploy",
                "sources:",
                "lesson: Keep backups.",
                "---",
                "",
                "Legacy body about deploy backup.",
                "",
            ]
        )
        (self.episodes_dir / "legacy.md").write_text(legacy, encoding="utf-8", newline="\n")
        _, text = self.call(srv, "episode_read", id="legacy")
        self.assertIn("状态：active", text)
        _, text = self.call(srv, "episode_list")
        self.assertIn("legacy", text)
        _, text = self.call(srv, "episode_search", query="legacy deploy backup")
        self.assertIn("legacy", text)
        _, text = self.call(srv, "episode_forget", id="legacy", reason="cleanup")
        self.assertIn("已归档卷宗 legacy", text)
        raw = (self.episodes_dir / "legacy.md").read_text(encoding="utf-8")
        self.assertIn("status: archived", raw)
        self.assertIn("archive_reason: cleanup", raw)
        self.assertIn("Legacy body about deploy backup.", raw)


class SelftestTests(McpTestBase):
    def test_selftest_passes(self):
        ok, lines = mcp_server.selftest()
        self.assertTrue(ok, "\n".join(lines))
        self.assertGreaterEqual(len(lines), 15)
        self.assertTrue(all("[ok]" in line for line in lines), "\n".join(lines))
        self.assertFalse(any("FAIL" in line for line in lines))


if __name__ == "__main__":
    unittest.main()
