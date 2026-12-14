"""Events ledger and supersede chains (including status transitions)."""

from __future__ import annotations

import json
import unittest

from tests.support import TempDirCase

from agent_memory_mcp import api, events, store, supersede


class EventLogTests(TempDirCase):
    def test_log_append_and_read(self):
        event = events.log("note", ids=[1, "2", "bad"], by="Agent", source="Unit", detail={"k": 1}, note="n" * 500, path=self.events_path)
        self.assertIsNotNone(event)
        self.assertEqual(event["ids"], [1, 2])
        self.assertEqual(event["by"], "agent")
        self.assertEqual(event["source"], "unit")
        self.assertEqual(len(event["note"]), events.NOTE_MAX)
        self.assertEqual(len(self.events_path.read_text(encoding="utf-8").splitlines()), 1)
        rows = events.read(self.events_path)
        self.assertEqual([r["kind"] for r in rows], ["note"])

    def test_unknown_kind_raises(self):
        with self.assertRaises(ValueError):
            events.log("bogus", path=self.events_path)
        self.assertFalse(self.events_path.exists())

    def test_all_documented_kinds_accepted(self):
        for kind in events.KINDS:
            self.assertIsNotNone(events.log(kind, ids=[1], path=self.events_path))
        self.assertEqual(len(events.read(self.events_path)), len(events.KINDS))

    def test_log_sanitizes_detail_strings_and_note(self):
        secret = "sk-abcdefghijklmnop123456"
        events.log(
            "keywords",
            ids=[7],
            detail={
                "from": secret,
                "to": [f"普通, {secret}"],
                "nested": {"token": f"password: hunter2secret", "count": 2},
                "enabled": True,
            },
            note=f"备注里有 {secret}",
            path=self.events_path,
        )
        raw = self.events_path.read_text(encoding="utf-8")
        self.assertNotIn(secret, raw)
        self.assertNotIn("hunter2secret", raw)
        row = events.read(self.events_path)[0]
        self.assertEqual(row["detail"]["from"], "《已隐去：密钥》")
        self.assertEqual(row["detail"]["to"], ["普通, 《已隐去：密钥》"])
        self.assertEqual(row["detail"]["nested"]["token"], "《已隐去：密码》")
        self.assertEqual(row["detail"]["nested"]["count"], 2)
        self.assertIs(row["detail"]["enabled"], True)
        self.assertIn("《已隐去：密钥》", row["note"])
        self.assertIn("《已隐去：密钥》", events.render([row]))
        self.assertNotIn(secret, events.render([row]))

    def test_episode_id_fields_survive_card_number_redaction(self):
        generated = "ep-20261215-065032-deploy-policy"
        event = events.log(
            "supersede",
            detail={"episode": generated, "old_id": generated, "new_id": "new-ep", "title": "Title"},
            path=self.events_path,
        )
        self.assertEqual(event["detail"]["episode"], generated)
        self.assertEqual(event["detail"]["old_id"], generated)
        self.assertEqual(event["detail"]["new_id"], "new-ep")
        rendered = events.render(events.read(self.events_path))
        self.assertIn(f"episode={generated}", rendered)
        self.assertIn(f"old_id={generated}", rendered)
        # Non-identifier fields still go through full redaction; a secret in an
        # id-shaped key is still masked because it does not match the id grammar.
        secret = "sk-abcdefghijklmnop123456"
        event2 = events.log("note", detail={"new_id": secret, "other": generated}, path=self.events_path)
        self.assertNotEqual(event2["detail"]["new_id"], secret)
        self.assertIn("已隐去", event2["detail"]["new_id"])
        self.assertNotIn(secret, self.events_path.read_text(encoding="utf-8"))

    def test_append_only_chronological_and_limits(self):
        for i in range(5):
            events.log("note", ids=[i], detail={"n": i}, path=self.events_path)
        rows = events.read(self.events_path)
        self.assertEqual([r["ids"][0] for r in rows], [0, 1, 2, 3, 4])
        self.assertEqual([r["ids"][0] for r in events.read(self.events_path, limit=2)], [3, 4])
        self.assertEqual(events.read(self.events_path, limit=0), [])
        self.assertEqual(events.read(self.events_path, limit="bad")[0]["ids"][0], 0)

    def test_bad_lines_skipped_and_missing_file(self):
        self.assertEqual(events.read(self.events_path), [])
        events.log("note", ids=[1], path=self.events_path)
        with self.events_path.open("a", encoding="utf-8") as fh:
            fh.write("{broken json\n\n[1,2]\n")
        events.log("note", ids=[2], path=self.events_path)
        rows = events.read(self.events_path)
        self.assertEqual([r["ids"][0] for r in rows], [1, 2])

    def test_tail_filters(self):
        events.log("add", ids=[1], path=self.events_path)
        events.log("status", ids=[2, 1], path=self.events_path)
        events.log("add", ids=[2], path=self.events_path)
        self.assertEqual(len(events.tail(limit=2, path=self.events_path)), 2)
        self.assertEqual([e["ids"] for e in events.tail(imp_id=1, path=self.events_path)], [[1], [2, 1]])
        self.assertEqual([e["ids"] for e in events.tail(kind="add", path=self.events_path)], [[1], [2]])
        both = events.tail(imp_id=1, kind="status", path=self.events_path)
        self.assertEqual(len(both), 1)
        self.assertEqual(len(events.tail(limit=0, path=self.events_path)), 3)

    def test_history_oldest_first(self):
        events.log("add", ids=[7], path=self.events_path)
        events.log("status", ids=[7], path=self.events_path)
        events.log("add", ids=[8], path=self.events_path)
        self.assertEqual([e["kind"] for e in events.history(7, path=self.events_path)], ["add", "status"])

    def test_rotate_when_over_max_bytes(self):
        old = events.MAX_BYTES
        self.addCleanup(setattr, events, "MAX_BYTES", old)
        events.MAX_BYTES = 1
        for i in range(4):
            self.assertIsNotNone(events.log("note", ids=[i], note="x" * 20, path=self.events_path))
        rotated = sorted(p.name for p in self.tmp.glob("events-*.jsonl"))
        self.assertTrue(rotated, "rotation should create a dated volume")
        rows = events.read(self.events_path)
        self.assertEqual(len(rows), 4)
        self.assertEqual([r["ids"][0] for r in rows], [0, 1, 2, 3])

    def test_render_masks_text_and_status_fields(self):
        rows = [
            {"ts": "2026-01-01T00:00:00+00:00", "kind": "add", "ids": [1], "by": "agent", "detail": {"text": "秘密正文", "owner": "operator"}},
            {"ts": "2026-01-01T00:00:01+00:00", "kind": "status", "ids": [1], "detail": {"from": "active", "to": "archived"}},
            {"ts": "2026-01-01T00:00:02+00:00", "kind": "slot", "ids": [], "detail": {"episode": "e1", "title": "秘密标题"}},
            {"kind": "supersede", "ids": [], "note": "n"},
        ]
        out = events.render(rows)
        self.assertNotIn("秘密正文", out)
        self.assertNotIn("archived", out)
        self.assertIn("text=（已隐去）", out)
        self.assertIn("from=（已隐去）", out)
        self.assertIn("to=（已隐去）", out)
        self.assertNotIn("秘密标题", out)
        self.assertIn("title=（已隐去）", out)
        self.assertIn("episode=e1", out)
        self.assertIn("supersede - note=n", out.splitlines()[3])
        self.assertIn("-", out.splitlines()[3])
        self.assertEqual(events.render([]), "")

    def test_write_failure_returns_none(self):
        # events.jsonl is a directory → append fails; log must not raise
        bad = self.tmp / "as-dir.jsonl"
        bad.mkdir()
        self.assertIsNone(events.log("note", path=bad))
        blocker = self.tmp / "blocker.txt"
        blocker.write_text("x", encoding="utf-8")
        self.assertIsNone(events.log("note", path=blocker / "child.jsonl"))


class StoreEmitsEventsTests(TempDirCase):
    def test_add_status_restore_emit_events(self):
        conn = self.open_db()
        self.remember(conn, "审计流水测试一")
        self.remember(conn, "审计流水测试二")
        api.forget(conn, 1, reason="不再需要", events_path=self.events_path)
        api.restore(conn, 1, events_path=self.events_path)
        rows = events.read(self.events_path)
        kinds = [r["kind"] for r in rows]
        self.assertEqual(kinds, ["add", "add", "status", "status"])
        self.assertEqual(rows[0]["ids"], [1])
        self.assertEqual(rows[0]["detail"]["text"], "审计流水测试一")
        self.assertEqual(rows[2]["detail"], {"from": "active", "to": "archived"})
        self.assertIn("不再需要", rows[2]["note"])
        self.assertEqual(rows[3]["detail"], {"from": "archived", "to": "active"})

    def test_forget_missing_and_already_archived(self):
        conn = self.open_db()
        self.assertFalse(api.forget(conn, 999, events_path=self.events_path))
        self.remember(conn, "只归档一次")
        self.assertTrue(api.forget(conn, 1, events_path=self.events_path))
        self.assertTrue(api.forget(conn, 1, events_path=self.events_path))  # idempotent, no extra event
        self.assertEqual(len([r for r in events.read(self.events_path) if r["kind"] == "status"]), 1)

    def test_set_keywords_and_owner(self):
        conn = self.open_db()
        self.remember(conn, "改标签改归属", keywords="旧标签")
        self.assertTrue(api.set_keywords(conn, 1, ["新标签", "补充"], by="agent"))
        self.assertEqual(store.get_impression(conn, 1)["keywords"], "新标签, 补充")
        self.assertTrue(api.set_keywords(conn, 1, "新标签，补充"))  # unchanged → True, no extra event
        self.assertTrue(api.set_owner(conn, 1, "Agent"))
        self.assertEqual(store.get_impression(conn, 1)["owner"], "agent")
        with self.assertRaises(store.StoreError):
            api.set_owner(conn, 1, "  ")
        self.assertFalse(api.set_keywords(conn, 404, "x"))
        self.assertFalse(api.set_owner(conn, 404, "x"))
        rows = events.read(self.events_path)
        kinds = [r["kind"] for r in rows]
        self.assertEqual(kinds, ["add", "keywords", "owner"])
        self.assertEqual(rows[1]["detail"], {"from": "旧标签", "to": "新标签, 补充"})
        self.assertEqual(rows[2]["detail"], {"from": "operator", "to": "agent"})

    def test_set_keywords_redacts_stored_and_event_values(self):
        conn = self.open_db()
        secret = "sk-abcdefghijklmnop123456"
        self.remember(conn, "改标签时带密钥", keywords="旧标签")
        self.assertTrue(api.set_keywords(conn, 1, ["新标签", secret, "普通"]))
        row = store.get_impression(conn, 1)
        self.assertEqual(row["keywords"], "新标签, 《已隐去：密钥》, 普通")
        raw = self.events_path.read_text(encoding="utf-8")
        self.assertNotIn(secret, raw)
        kw_event = [r for r in events.read(self.events_path) if r["kind"] == "keywords"][-1]
        self.assertEqual(
            kw_event["detail"], {"from": "旧标签", "to": "新标签, 《已隐去：密钥》, 普通"}
        )
        # Calling again with the raw secret normalizes to the same stored value:
        # no dirty row and no extra event with the raw string.
        count_before = len(events.read(self.events_path))
        self.assertTrue(api.set_keywords(conn, 1, ["新标签", secret, "普通"]))
        self.assertEqual(len(events.read(self.events_path)), count_before)
        self.assertNotIn(secret, self.events_path.read_text(encoding="utf-8"))


class SupersedeTests(TempDirCase):
    def _pair(self, conn, old="旧结论：先备份后部署。", new="新结论：先部署后备份。"):
        self.remember(conn, old, keywords="结论, 旧")
        self.remember(conn, new, keywords="结论, 新")
        return 1, 2

    def test_mark_and_chain(self):
        conn = self.open_db()
        old, new = self._pair(conn)
        self.assertEqual(supersede.mark(conn, old, new, events_path=self.events_path), supersede.OK)
        row = store.get_impression(conn, old)
        self.assertEqual(row["status"], "superseded")
        self.assertEqual(row["superseded_by"], new)
        self.assertEqual(store.get_impression(conn, new)["status"], "active")
        self.assertEqual([h[1]["id"] for h in api.search_memory(conn, "结论 备份 部署", top_k=5)], [new])
        self.assertEqual([r["id"] for r in supersede.chain(conn, old)], [old, new])
        self.assertEqual([r["id"] for r in supersede.chain(conn, new)], [old, new])
        self.assertEqual(supersede.chain(conn, 999), [])
        ev = [r for r in events.read(self.events_path) if r["kind"] == "supersede"]
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]["ids"], [old, new])
        self.assertEqual(ev[0]["detail"]["superseded_by"], new)

    def test_mark_idempotent_for_same_target(self):
        conn = self.open_db()
        old, new = self._pair(conn)
        self.assertEqual(supersede.mark(conn, old, new, events_path=self.events_path), supersede.OK)
        self.assertEqual(supersede.mark(conn, old, new, events_path=self.events_path), supersede.OK)
        self.assertEqual(len([r for r in events.read(self.events_path) if r["kind"] == "supersede"]), 1)

    def test_mark_conflicting_target_rejected(self):
        conn = self.open_db()
        old, new = self._pair(conn)
        self.remember(conn, "第三个结论")
        self.assertEqual(supersede.mark(conn, old, new, events_path=self.events_path), supersede.OK)
        msg = supersede.mark(conn, old, 3, events_path=self.events_path)
        self.assertIn(f"#{old} 已经被 #{new} 取代", msg)
        self.assertEqual(store.get_impression(conn, old)["superseded_by"], new)

    def test_mark_errors(self):
        conn = self.open_db()
        old, new = self._pair(conn)
        self.assertEqual(supersede.mark(conn, 404, new), supersede._ERR_OLD)
        self.assertEqual(supersede.mark(conn, old, 404), supersede._ERR_NEW)
        self.assertEqual(supersede.mark(conn, old, old), supersede._ERR_SELF)
        self.remember(conn, "另一个 agent 的结论", agent_id="other")
        self.assertEqual(supersede.mark(conn, old, 3), supersede._ERR_CROSS)
        api.forget(conn, old, events_path=self.events_path)
        msg = supersede.mark(conn, old, new)
        self.assertIn("只有 active/faded", msg)
        self.assertEqual(store.get_impression(conn, old)["status"], "archived")

    def test_three_step_chain_and_undo_restores(self):
        conn = self.open_db()
        old, new = self._pair(conn)
        self.remember(conn, "最终结论：备份与部署并行。")
        self.assertEqual(supersede.mark(conn, old, new, events_path=self.events_path), supersede.OK)
        self.assertEqual(supersede.mark(conn, new, 3, events_path=self.events_path), supersede.OK)
        self.assertEqual([r["id"] for r in supersede.chain(conn, 3)], [old, new, 3])
        text = supersede.render_chain(supersede.chain(conn, 3))
        self.assertIn("最新", text)
        self.assertIn("→", text)
        self.assertEqual(supersede.render_chain([]), "（没有取代链）")
        # undo the link new → 3: the older link old → new stays intact
        self.assertEqual(supersede.undo(conn, new), supersede.OK)
        self.assertEqual(store.get_impression(conn, new)["status"], "active")
        self.assertIsNone(store.get_impression(conn, new)["superseded_by"])
        self.assertEqual([r["id"] for r in supersede.chain(conn, 3)], [3])
        self.assertEqual([r["id"] for r in supersede.chain(conn, old)], [old, new])
        self.assertEqual(supersede.undo(conn, new), f"#{new} 没有被取代")
        self.assertEqual(supersede.undo(conn, 404), "条目不存在")
        restores = [r for r in events.read(self.events_path) if r["kind"] == "restore"]
        self.assertEqual(len(restores), 1)
        self.assertEqual(restores[0]["ids"], [new])

    def test_undo_chain_of_two_via_api_restore(self):
        conn = self.open_db()
        old, new = self._pair(conn)
        self.assertEqual(supersede.mark(conn, old, new, events_path=self.events_path), supersede.OK)
        self.assertTrue(api.restore(conn, old, events_path=self.events_path))
        self.assertEqual(store.get_impression(conn, old)["status"], "active")
        self.assertEqual([r["id"] for r in supersede.chain(conn, new)], [new])

    def test_old_new_text_not_leaked_in_render(self):
        conn = self.open_db()
        old, new = self._pair(conn, old="绝密旧正文内容", new="绝密新正文内容")
        supersede.mark(conn, old, new, events_path=self.events_path)
        out = events.render(events.read(self.events_path))
        self.assertNotIn("绝密旧正文内容", out)
        self.assertNotIn("绝密新正文内容", out)


if __name__ == "__main__":
    unittest.main()
