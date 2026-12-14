"""Storage layer: schema, atomic split, dedupe, redaction, weight, statuses."""

from __future__ import annotations

import contextlib
import io
import math
import unittest

from tests.support import TempDirCase

from agent_memory_mcp import api, events, store


class SchemaTests(TempDirCase):
    def test_connect_creates_schema_and_meta(self):
        conn = self.open_db()
        tables = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        self.assertTrue({"impressions", "messages", "meta"} <= tables)
        self.assertIsNone(store.init(conn))  # idempotent
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        self.assertEqual(row[0], str(store.SCHEMA_VERSION))
        self.assertEqual(store.count_impressions(conn), 0)

    def test_connect_memory_path(self):
        conn = store.connect(":memory:")
        self.addCleanup(conn.close)
        store.init(conn)
        self.assertEqual(store.count_impressions(conn), 0)


class SplitTests(unittest.TestCase):
    def test_short_text_unchanged(self):
        text = "用户偏好喝乌龙茶，不加糖。"
        pieces, dropped = store.split_memory(text)
        self.assertEqual(pieces, [text])
        self.assertEqual(dropped, 0)

    def test_whitespace_collapsed(self):
        pieces, _ = store.split_memory("  hello \n\t world  ")
        self.assertEqual(pieces, ["hello world"])

    def test_empty(self):
        self.assertEqual(store.split_memory(""), ([], 0))
        self.assertEqual(store.split_memory("   \n "), ([], 0))

    def test_sentence_split_and_drop_beyond_three(self):
        sents = [prefix + "甲" * 29 + "。" for prefix in "一二三四五"]
        self.assertTrue(all(len(s) <= store.SENTENCE_SOFT_LIMIT for s in sents))
        self.assertGreater(len("".join(sents)), store.PIECE_SOFT_LIMIT)
        pieces, dropped = store.split_memory("".join(sents))
        self.assertEqual(len(pieces), store.MAX_PIECES)
        self.assertEqual(dropped, 2)
        self.assertEqual(pieces, sents[:3])

    def test_long_sentence_soft_cut_at_comma(self):
        text = "这是一个比较长的句子说明背景情况和上下文，后面还有更多补充细节需要拆开处理并且分别记录。"
        pieces, dropped = store.split_memory(text)
        self.assertEqual(dropped, 0)
        self.assertEqual(len(pieces), 2)
        self.assertTrue(all(len(p) <= 40 for p in pieces))
        self.assertEqual(pieces[0], "这是一个比较长的句子说明背景情况和上下文")
        self.assertTrue(pieces[1].startswith("后面还有"))

    def test_hard_cut_without_punctuation(self):
        text = "一" * 95
        pieces, dropped = store.split_memory(text)
        self.assertEqual([len(p) for p in pieces], [40, 40, 15])
        self.assertEqual(dropped, 0)


class RememberTests(TempDirCase):
    def test_remember_defaults_and_fields(self):
        conn = self.open_db()
        self.assertEqual(
            self.remember(
                conn,
                "用户偏好\n喝乌龙茶",
                owner="Operator",
                said_by="Agent",
                source="test",
                origin="unit",
            ),
            1,
        )
        row = conn.execute("SELECT * FROM impressions").fetchone()
        self.assertEqual(row["text"], "用户偏好 喝乌龙茶")
        self.assertEqual(row["status"], "active")
        self.assertEqual(row["owner"], "operator")
        self.assertEqual(row["said_by"], "agent")
        self.assertEqual(row["agent_id"], "default")
        self.assertEqual(row["fingerprint"], store.fingerprint("用户偏好 喝乌龙茶"))
        self.assertAlmostEqual(row["importance"], api.DEFAULT_IMPORTANCE)
        # ``weight`` column stores the caller-supplied weight; the D value is
        # recomputed on load: importance × decay × hit boost.
        self.assertAlmostEqual(row["weight"], 1.0)
        loaded = store.load_impressions(conn)
        self.assertEqual(loaded[0]["id"], 1)
        self.assertAlmostEqual(loaded[0]["weight"], 0.8)
        # no explicit keywords → auto-derived, stored comma separated
        self.assertTrue(row["keywords"])
        self.assertLessEqual(len(row["keywords"].split(", ")), 4)

    def test_empty_and_blank_text_not_stored(self):
        conn = self.open_db()
        self.assertEqual(self.remember(conn, ""), 0)
        self.assertEqual(self.remember(conn, "  \n\t "), 0)
        self.assertEqual(store.count_impressions(conn), 0)
        self.assertFalse(self.events_path.exists())

    def test_exact_duplicate_skipped(self):
        conn = self.open_db()
        self.assertEqual(self.remember(conn, "用户偏好喝乌龙茶"), 1)
        self.assertEqual(self.remember(conn, "用户偏好喝乌龙茶"), 0)
        self.assertEqual(store.count_impressions(conn), 1)

    def test_fingerprint_normalizes_space_punct_case(self):
        conn = self.open_db()
        self.assertEqual(self.remember(conn, "Deploy uses Docker!"), 1)
        self.assertEqual(self.remember(conn, "deploy uses docker"), 0)
        self.assertEqual(self.remember(conn, "  部署  用 Docker，先备份。 "), 1)
        self.assertEqual(self.remember(conn, "部署用Docker先备份"), 0)
        self.assertEqual(store.count_impressions(conn), 2)

    def test_dedupe_scoped_to_agent(self):
        conn = self.open_db()
        self.assertEqual(self.remember(conn, "同一句话"), 1)
        self.assertEqual(self.remember(conn, "同一句话", agent_id="other"), 1)
        self.assertEqual(store.count_impressions(conn), 2)

    def test_same_content_allowed_after_archive(self):
        conn = self.open_db()
        self.assertEqual(self.remember(conn, "可以重新记起的事"), 1)
        self.assertTrue(store.set_impression_status(conn, 1, "archived", events_path=self.events_path))
        self.assertEqual(self.remember(conn, "可以重新记起的事"), 1)
        self.assertEqual(store.count_impressions(conn), 2)
        self.assertEqual(store.get_impression(conn, 1)["status"], "archived")
        self.assertEqual(store.get_impression(conn, 2)["status"], "active")

    def test_long_text_writes_three_rows(self):
        conn = self.open_db()
        sents = [prefix + "乙" * 29 + "。" for prefix in "一二三四五"]
        self.assertEqual(self.remember(conn, "".join(sents)), 3)
        rows = store.list_all(conn)
        self.assertEqual(len(rows), 3)
        self.assertEqual([r["text"] for r in rows], sents[:3])
        self.assertTrue(all(len(r["text"]) <= 40 for r in rows))
        self.assertTrue(all(r["status"] == "active" for r in rows))

    def test_importance_is_clamped(self):
        conn = self.open_db()
        self.remember(conn, "极重要", importance=5)
        self.remember(conn, "极不重要", importance=0)
        self.remember(conn, "NaN", importance="not-a-number")
        self.assertAlmostEqual(store.get_impression(conn, 1)["importance"], 1.0)
        self.assertAlmostEqual(store.get_impression(conn, 2)["importance"], 0.05)
        self.assertAlmostEqual(store.get_impression(conn, 3)["importance"], 0.5)
        self.assertAlmostEqual(store.load_impressions(conn)[0]["weight"], 1.0)

    def test_explicit_keywords_normalized(self):
        conn = self.open_db()
        self.remember(conn, "关键词测试甲乙", keywords="alpha, beta，alpha, , gamma")
        self.assertEqual(store.get_impression(conn, 1)["keywords"], "alpha, beta, gamma")

    def test_keyword_max_eight(self):
        kw = store.normalize_keywords([f"k{i}" for i in range(12)])
        self.assertEqual(len(kw.split(", ")), 8)
        self.assertEqual(store.normalize_keywords(None), "")

    def test_keywords_redacted_in_storage_and_events(self):
        self.assertEqual(
            store.normalize_keywords(
                "sk-abcdefghijklmnop123456, 安全标签，13800138000, sk-abcdefghijklmnop123456"
            ),
            "《已隐去：密钥》, 安全标签, 《已隐去：手机号》",
        )
        conn = self.open_db()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.remember(conn, "普通", keywords=["普通标签", "sk-abcdefghijklmnop123456"])
        row = store.get_impression(conn, 1)
        self.assertEqual(row["keywords"], "普通标签, 《已隐去：密钥》")
        self.assertNotIn("sk-abcdefghijklmnop123456", "\n".join(conn.iterdump()))
        self.assertNotIn("sk-abcdefghijklmnop123456", err.getvalue())
        rows = events.read(self.events_path)
        self.assertEqual(rows[0]["detail"]["keywords"], "普通标签, 《已隐去：密钥》")
        self.assertNotIn("sk-abcdefghijklmnop123456", self.events_path.read_text(encoding="utf-8"))
        card = api.format_memory(row)
        self.assertIn("《已隐去：密钥》", card)
        self.assertNotIn("sk-abcdefghijklmnop123456", card)
        hits = api.search_memory(conn, "普通标签 密钥", top_k=3)
        listing = api.format_search(hits)
        self.assertIn("《已隐去：密钥》", listing)
        self.assertNotIn("sk-abcdefghijklmnop123456", listing)


class RedactionOnWriteTests(TempDirCase):
    def test_sensitive_not_stored_raw(self):
        conn = self.open_db()
        raw = "备用密钥是 sk-abcdefghijklmnop123456，卡号 4111 1111 1111 1111。"
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(self.remember(conn, raw, keywords="secret"), 1)
        self.assertIn("已隐去", err.getvalue())
        self.assertNotIn("abcdefghijklmnop", err.getvalue())
        text = store.get_impression(conn, 1)["text"]
        self.assertNotIn("sk-abcdefghijklmnop123456", text)
        self.assertNotIn("4111 1111 1111 1111", text)
        self.assertIn("《已隐去：密钥》", text)
        self.assertIn("《已隐去：卡号》", text)
        dump = "\n".join(conn.iterdump())
        self.assertNotIn("abcdefghijklmnop", dump)

    def test_search_does_not_leak_redacted(self):
        conn = self.open_db()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.remember(conn, "手机 13800138000 联系", keywords="电话")
        hits = api.search_memory(conn, "手机 13800138000 电话")
        self.assertTrue(hits)
        self.assertNotIn("13800138000", hits[0][1]["text"])
        self.assertIn("《已隐去：手机号》", hits[0][1]["text"])


class EffectiveWeightTests(unittest.TestCase):
    def test_no_decay_without_timestamp(self):
        self.assertEqual(store.effective_weight(0.8, 0, 0), 0.8)

    def test_half_life_decay(self):
        now = 1_800_000_000
        w = store.effective_weight(1.0, now - 180 * 86400, 0, now=now)
        self.assertEqual(w, 0.8)  # raw 0.5 ** 1 = 0.5 → clamped to the 0.8 floor
        w = store.effective_weight(1.0, now - 10 * 86400, 0, now=now)
        self.assertAlmostEqual(w, round(0.5 ** (10 / 180), 4), places=4)

    def test_decay_floor_eighty_percent(self):
        now = 1_800_000_000
        w = store.effective_weight(1.0, now - 10_000 * 86400, 0, now=now)
        self.assertEqual(w, 0.8)

    def test_hit_boost_applied_and_capped(self):
        now = 1_800_000_000
        w1 = store.effective_weight(1.0, now, 1, now=now)
        self.assertAlmostEqual(w1, 1.15, places=4)  # 1 + min(0.15, 0.3*ln 2)
        w_big = store.effective_weight(1.0, now, 10_000, now=now)
        self.assertEqual(w_big, 1.15)

    def test_future_timestamp_no_negative_decay(self):
        now = 1_800_000_000
        self.assertEqual(store.effective_weight(1.0, now + 86400 * 10, 0, now=now), 1.0)


class StatusTests(TempDirCase):
    def test_archive_and_restore(self):
        conn = self.open_db()
        self.remember(conn, "可以归档的记忆")
        self.assertTrue(
            store.set_impression_status(conn, 1, "archived", by="agent", note="test", events_path=self.events_path)
        )
        self.assertEqual(store.get_impression(conn, 1)["status"], "archived")
        self.assertEqual(store.load_impressions(conn), [])
        self.assertEqual(len(store.list_all(conn)), 1)
        self.assertTrue(store.set_impression_status(conn, 1, "active", events_path=self.events_path))
        self.assertEqual(len(store.load_impressions(conn)), 1)
        self.assertFalse(store.set_impression_status(conn, 999, "archived", events_path=self.events_path))

    def test_unknown_status_raises(self):
        conn = self.open_db()
        self.remember(conn, "状态校验")
        with self.assertRaises(store.StoreError):
            store.set_impression_status(conn, 1, "deleted", events_path=self.events_path)

    def test_merged_and_faded(self):
        conn = self.open_db()
        self.remember(conn, "合并源记忆")
        self.remember(conn, "合并目标记忆")
        self.assertTrue(
            store.set_impression_status(conn, 1, "merged", merged_into=2, events_path=self.events_path)
        )
        row = store.get_impression(conn, 1)
        self.assertEqual(row["status"], "merged")
        self.assertEqual(row["merged_into"], 2)
        self.assertEqual([r["id"] for r in store.load_impressions(conn)], [2])

        self.remember(conn, "淡出记忆")
        self.assertTrue(store.set_impression_status(conn, 3, "faded", events_path=self.events_path))
        self.assertEqual(store.get_impression(conn, 3)["status"], "faded")
        self.assertEqual(store.get_impression(conn, 3)["merged_into"], None)
        self.assertNotIn(3, [r["id"] for r in store.load_impressions(conn)])
        self.assertEqual(
            [r["id"] for r in store.load_impressions(conn, statuses=store.VISIBLE_STATUSES)], [2, 3]
        )

        self.assertTrue(store.set_impression_status(conn, 1, "active", events_path=self.events_path))
        self.assertIsNone(store.get_impression(conn, 1)["merged_into"])

    def test_list_all_includes_archived_and_status_filter(self):
        conn = self.open_db()
        self.remember(conn, "第一条")
        self.remember(conn, "第二条")
        store.set_impression_status(conn, 1, "archived", events_path=self.events_path)
        self.assertEqual([r["id"] for r in store.list_all(conn)], [1, 2])
        self.assertEqual([r["id"] for r in store.load_impressions(conn, statuses=("archived",))], [1])


class MessageTests(TempDirCase):
    def test_add_and_recent_messages(self):
        conn = self.open_db()
        first = store.add_message(conn, "s1", "User", "你好\n世界")
        second = store.add_message(conn, "s1", "assistant", "你好！", created_at=10)
        store.add_message(conn, "s2", "user", "另一个会话")
        self.assertEqual((first, second), (1, 2))
        stored = conn.execute("SELECT content, role FROM messages WHERE id=1").fetchone()
        self.assertEqual(stored["content"], "你好\n世界")  # verbatim, newline kept
        self.assertEqual(stored["role"], "user")
        recent = store.recent_messages(conn, "s1", limit=10)
        self.assertEqual([m["id"] for m in recent], [2, 1])
        self.assertEqual(store.count_messages(conn, "s1"), 2)
        self.assertEqual(store.count_messages(conn), 3)

    def test_empty_parts_rejected(self):
        conn = self.open_db()
        for args in (("", "user", "x"), ("s", "", "x"), ("s", "user", "")):
            with self.assertRaises(ValueError):
                store.add_message(conn, *args)


if __name__ == "__main__":
    unittest.main()
