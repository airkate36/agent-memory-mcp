"""Episodes (卷宗): Markdown files with front matter, redaction and search."""

from __future__ import annotations

import json
import unittest
from datetime import datetime
from unittest import mock

from tests.support import TempDirCase

from agent_memory_mcp import episodes, events


class EpisodeParseTests(unittest.TestCase):
    def test_slugify(self):
        self.assertEqual(episodes.slugify("Deploy Plan!! 2026"), "deploy-plan-2026")
        self.assertEqual(episodes.slugify("部署复盘"), "")
        self.assertEqual(episodes.slugify(""), "")

    def test_parse_front_matter(self):
        meta, body = episodes.parse("---\nid: a\ntitle: 'T: one'\nkeywords: x, y\n---\n\nbody\nline2\n")
        self.assertEqual(meta["id"], "a")
        self.assertEqual(meta["title"], "T: one")
        self.assertEqual(body, "body\nline2\n")

    def test_parse_without_front_matter_and_non_string(self):
        self.assertEqual(episodes.parse("plain text"), ({}, "plain text"))
        self.assertEqual(episodes.parse(None), ({}, ""))
        self.assertEqual(episodes.parse("---\nunterminated"), ({}, "---\nunterminated"))
        self.assertEqual(episodes.parse("---\r\nid: x\r\n---\r\nbody"), ({"id": "x"}, "body"))

    def test_quote_roundtrip(self):
        meta = {
            "id": "q",
            "title": "Step: deploy",
            "created_at": "2026-01-02T03:04:05+00:00",
            "agent_id": "default",
            "owner": "operator",
            "importance": 0.7,
            "keywords": ["a", "b"],
            "sources": [1, 2],
            "lesson": "line one\nline two",
        }
        text = episodes.render(meta, "  body text  ")
        self.assertTrue(text.endswith("body text\n"))
        parsed, body = episodes.parse(text)
        self.assertEqual(parsed["title"], "Step: deploy")
        self.assertEqual(parsed["keywords"], "a, b")
        self.assertEqual(parsed["sources"], "1, 2")
        self.assertEqual(body.strip(), "body text")
        self.assertIn("importance: 0.7", text)


class EpisodeStoreTests(TempDirCase):
    def test_save_read_roundtrip(self):
        saved = episodes.save(
            "deploy-notes",
            "Deploy notes",
            "# Steps\n\n1. backup\n2. migrate\n",
            episodes_dir=self.episodes_dir,
            keywords="deploy, backup，migrate",
            sources=[1, "#2", "bad", 3],
            lesson="Backup before you migrate.",
            importance=0.9,
            created_at="2026-03-01T10:00:00+00:00",
        )
        self.assertEqual(saved["id"], "deploy-notes")
        self.assertEqual(saved["keywords"], ["deploy", "backup", "migrate"])
        self.assertEqual(saved["sources"], [1, 2, 3])
        self.assertEqual(saved["lesson"], "Backup before you migrate.")
        self.assertTrue(saved["created_at"].startswith("2026-03-01T10:00:00"))
        self.assertEqual(saved["owner"], "operator")
        self.assertEqual(saved["importance"], 0.9)
        self.assertNotIn("redacted", saved)
        self.assertEqual(saved["body"].strip(), "# Steps\n\n1. backup\n2. migrate")
        on_disk = (self.episodes_dir / "deploy-notes.md").read_text(encoding="utf-8")
        self.assertTrue(on_disk.startswith("---\nid: deploy-notes\ntitle: Deploy notes\n"))
        self.assertNotIn("\r\n", on_disk)
        ep = episodes.read("deploy-notes", episodes_dir=self.episodes_dir)
        self.assertEqual(ep["title"], "Deploy notes")
        self.assertEqual(ep["body"].strip(), "# Steps\n\n1. backup\n2. migrate")
        self.assertGreater(ep["epoch"], 0)
        self.assertEqual(ep["path"], str(self.episodes_dir / "deploy-notes.md"))

    def test_generated_id_and_default_title(self):
        saved = episodes.save(
            None,
            "",
            "\n\nFirst line is the title\nsecond line",
            episodes_dir=self.episodes_dir,
            created_at="2026-03-02T00:00:00+00:00",
        )
        self.assertRegex(saved["id"], r"^ep-\d{8}-\d{6}-first-line-is-the-title$")
        self.assertEqual(saved["title"], "First line is the title")
        self.assertTrue((self.episodes_dir / f"{saved['id']}.md").is_file())

    def test_generated_id_for_non_ascii_title_and_collision(self):
        fixed = "2026-12-15T04:00:00+00:00"
        frozen = datetime(2026, 12, 15, 4, 0, 0, tzinfo=episodes.timezone.utc)

        class _FrozenDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return frozen.astimezone(tz) if tz is not None else frozen.replace(tzinfo=None)

        with mock.patch.object(episodes, "datetime", _FrozenDatetime):
            first = episodes.save(None, "部署复盘", "body", episodes_dir=self.episodes_dir, created_at=fixed)
            self.assertRegex(first["id"], r"^ep-\d{8}-\d{6}-episode$")
            second = episodes.save(None, "部署复盘", "body", episodes_dir=self.episodes_dir, created_at=fixed)
        self.assertEqual(second["id"], first["id"] + "-2")
        self.assertNotEqual(episodes.read(first["id"], episodes_dir=self.episodes_dir)["body"], "")
        self.assertTrue((self.episodes_dir / f"{second['id']}.md").is_file())

    def test_empty_body_rejected(self):
        for body in ("", "   \n\t "):
            with self.assertRaises(ValueError):
                episodes.save("x", "title", body, episodes_dir=self.episodes_dir)
        with self.assertRaises(ValueError):
            episodes.save("x", "title", None, episodes_dir=self.episodes_dir)
        self.assertFalse(self.episodes_dir.exists())

    def test_invalid_ids_rejected(self):
        for bad in ("../escape", "a/b", "..", ".", "has space", "x\\y"):
            with self.assertRaises(ValueError):
                episodes.save(bad, "t", "body", episodes_dir=self.episodes_dir)
        self.assertFalse(self.episodes_dir.exists())
        self.assertIsNone(episodes.read("../etc/passwd", episodes_dir=self.episodes_dir))
        self.assertIsNone(episodes.read("a/b", episodes_dir=self.episodes_dir))
        self.assertIsNone(episodes.read("nothing", episodes_dir=self.episodes_dir))
        self.assertIsNone(episodes.read("", episodes_dir=self.episodes_dir))
        # dots are allowed inside an id (the ".md" suffix is appended on disk)
        dotted = episodes.save("release.2026", "Dotted", "body", episodes_dir=self.episodes_dir)
        self.assertEqual(dotted["id"], "release.2026")
        self.assertTrue((self.episodes_dir / "release.2026.md").is_file())

    def test_windows_reserved_ids_rejected(self):
        reserved = ["CON", "con", "Prn", "AUX", "NUL", "COM1", "com9", "LPT1", "lpt9"]
        reserved += [f"COM{i}" for i in range(1, 10)] + [f"LPT{i}" for i in range(1, 10)]
        reserved += ["CON.txt", "aux.log", "NUL.", "com1.md", "Lpt9.backup"]
        for bad in reserved:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    episodes.save(bad, "t", "body", episodes_dir=self.episodes_dir)
                self.assertIsNone(episodes.read(bad, episodes_dir=self.episodes_dir))
        self.assertFalse(self.episodes_dir.exists())
        for good in ("CONSOLE", "com10", "lpt0", "com0", "console.md", "com10x"):
            with self.subTest(good=good):
                saved = episodes.save(good, "Allowed", "body", episodes_dir=self.episodes_dir)
                self.assertEqual(saved["id"], good)
                self.assertEqual(episodes.read(good, episodes_dir=self.episodes_dir)["id"], good)

    def test_redaction_on_save(self):
        saved = episodes.save(
            "secret-ep",
            "Incident: key sk-abcdefghijklmnop123456 leaked",
            "The password: hunter2secret was posted with card 4111 1111 1111 1111 and 13800138000.",
            episodes_dir=self.episodes_dir,
            lesson="Rotate credentials 验证码：482913 now",
        )
        self.assertIn("redacted", saved)
        self.assertIn("密钥×1", saved["redacted"])
        self.assertIn("密码×1", saved["redacted"])
        self.assertIn("卡号×1", saved["redacted"])
        self.assertIn("手机号×1", saved["redacted"])
        self.assertIn("验证码×1", saved["redacted"])
        on_disk = (self.episodes_dir / "secret-ep.md").read_text(encoding="utf-8")
        for secret in ("sk-abcdefghijklmnop123456", "hunter2secret", "4111 1111 1111 1111", "13800138000", "482913"):
            self.assertNotIn(secret, on_disk)
            self.assertNotIn(secret, json.dumps(saved, ensure_ascii=False))
        self.assertIn("《已隐去：密钥》", saved["title"])
        self.assertIn("《已隐去：卡号》", saved["body"])
        self.assertIn("《已隐去：验证码》", saved["lesson"])
        ep = episodes.read("secret-ep", episodes_dir=self.episodes_dir)
        self.assertNotIn("hunter2secret", ep["body"])
        self.assertEqual(ep["lesson"], "Rotate credentials 《已隐去：验证码》 now")

    def test_keywords_redacted_on_save_and_search(self):
        secret = "sk-abcdefghijklmnop123456"
        saved = episodes.save(
            "kw-secret",
            "部署复盘记录",
            "备份流程正常。",
            episodes_dir=self.episodes_dir,
            keywords=["deploy", secret, "13800138000", "deploy", "安全标签"],
        )
        self.assertIn("密钥×1", saved["redacted"])
        self.assertIn("手机号×1", saved["redacted"])
        expected = ["deploy", "《已隐去：密钥》", "《已隐去：手机号》", "安全标签"]
        self.assertEqual(saved["keywords"], expected)
        on_disk = (self.episodes_dir / "kw-secret.md").read_text(encoding="utf-8")
        self.assertNotIn(secret, on_disk)
        self.assertNotIn("13800138000", on_disk)
        self.assertIn("《已隐去：密钥》", on_disk)
        ep = episodes.read("kw-secret", episodes_dir=self.episodes_dir)
        self.assertEqual(ep["keywords"], expected)
        self.assertNotIn(secret, json.dumps(ep, ensure_ascii=False))
        hits = episodes.search("部署复盘记录", episodes_dir=self.episodes_dir)
        self.assertEqual(hits[0][1]["id"], "kw-secret")
        self.assertEqual(hits[0][1]["keywords"], expected)
        self.assertNotIn(secret, json.dumps(hits, ensure_ascii=False))

    def test_manual_markdown_edit_masked_on_read_list_search(self):
        episodes.save(
            "hand",
            "Original title",
            "Original body",
            episodes_dir=self.episodes_dir,
            keywords=["original"],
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
        ep = episodes.read("hand", episodes_dir=self.episodes_dir)
        self.assertIsNotNone(ep)
        self.assertIn("《已隐去：密钥》", ep["title"])
        self.assertEqual(ep["keywords"], ["backup", "《已隐去：密钥》", "《已隐去：验证码》"])
        self.assertIn("《已隐去：验证码》", ep["lesson"])
        self.assertIn("《已隐去：密码》", ep["body"])
        self.assertIn("《已隐去：手机号》", ep["body"])
        for leaked in secrets:
            self.assertNotIn(leaked, json.dumps(ep, ensure_ascii=False))
        listed = episodes.list(self.episodes_dir)
        self.assertEqual(len(listed), 1)
        for leaked in secrets:
            self.assertNotIn(leaked, json.dumps(listed[0], ensure_ascii=False))
        self.assertIn("《已隐去：密钥》", listed[0]["title"])
        hits = episodes.search("Incident Backup Rotate", episodes_dir=self.episodes_dir)
        self.assertTrue(hits)
        returned = hits[0][1]
        self.assertIn("《已隐去：密钥》", returned["title"])
        self.assertIn("《已隐去：验证码》", returned["lesson"])
        self.assertIn("《已隐去：密码》", returned["body"])
        for leaked in secrets:
            self.assertNotIn(leaked, json.dumps(hits, ensure_ascii=False))

    def test_overwrite_keeps_created_at_unless_given(self):
        first = episodes.save("same", "Old", "old body", episodes_dir=self.episodes_dir, created_at="2026-01-01T00:00:00+00:00")
        second = episodes.save("same", "New", "new body", episodes_dir=self.episodes_dir)
        self.assertEqual(second["created_at"], first["created_at"])
        self.assertEqual(second["title"], "New")
        self.assertEqual(episodes.read("same", episodes_dir=self.episodes_dir)["body"].strip(), "new body")
        third = episodes.save("same", "Newer", "newer body", episodes_dir=self.episodes_dir, created_at="2026-02-02T00:00:00+00:00")
        self.assertEqual(third["created_at"], "2026-02-02T00:00:00+00:00")
        self.assertEqual(len(episodes.list(self.episodes_dir)), 1)

    def test_owner_normalized(self):
        saved = episodes.save("own", "t", "b", episodes_dir=self.episodes_dir, owner="  Agent ")
        self.assertEqual(saved["owner"], "agent")
        saved = episodes.save("own2", "t", "b", episodes_dir=self.episodes_dir, owner="")
        self.assertEqual(saved["owner"], "operator")

    def test_list_newest_first_and_skips_unreadable(self):
        episodes.save("a", "Alpha", "body a", episodes_dir=self.episodes_dir, created_at="2026-01-01T00:00:00+00:00")
        episodes.save("b", "Beta", "body b", episodes_dir=self.episodes_dir, created_at="2026-03-01T00:00:00+00:00")
        episodes.save("c", "Gamma", "body c", episodes_dir=self.episodes_dir, created_at="2026-02-01T00:00:00+00:00")
        (self.episodes_dir / "broken.md").write_bytes(b"\xff\xfe\x00bad")
        (self.episodes_dir / "notes.txt").write_text("ignored", encoding="utf-8")
        import contextlib
        import io

        with contextlib.redirect_stderr(io.StringIO()):
            listed = episodes.list(self.episodes_dir)
        ids = [e["id"] for e in listed]
        self.assertEqual(ids, ["b", "c", "a"])
        self.assertEqual(episodes.list(self.tmp / "missing-dir"), [])

    def test_search_by_title_body_lesson_and_keywords(self):
        episodes.save("one", "Database backup checklist", "Run pg_dump before every migration.", episodes_dir=self.episodes_dir, keywords=["postgres", "dump"], lesson="Never skip backup.", created_at="2026-01-03T00:00:00+00:00")
        episodes.save("two", "Frontend release", "Build the bundle and deploy to CDN.", episodes_dir=self.episodes_dir, keywords=["frontend"], created_at="2026-01-02T00:00:00+00:00")
        episodes.save("three", "Odd notes", "Unrelated words entirely", episodes_dir=self.episodes_dir, keywords=["unicorn-keyword"], created_at="2026-01-01T00:00:00+00:00")
        hits = episodes.search("backup migration", episodes_dir=self.episodes_dir)
        self.assertEqual(hits[0][1]["id"], "one")
        self.assertGreater(hits[0][0], 0)
        hits = episodes.search("unicorn-keyword", episodes_dir=self.episodes_dir)
        self.assertEqual([e["id"] for _, e in hits], ["three"])
        hits = episodes.search("deploy bundle", episodes_dir=self.episodes_dir, limit=2)
        self.assertEqual(hits[0][1]["id"], "two")
        self.assertLessEqual(len(hits), 2)
        self.assertEqual(episodes.search("backup migration", episodes_dir=self.episodes_dir, min_score=99.0), [])
        self.assertEqual(episodes.search("", episodes_dir=self.episodes_dir), [])
        self.assertEqual(episodes.search("backup", episodes_dir=self.tmp / "none"), [])
        self.assertEqual(episodes.search("backup", episodes_dir=self.episodes_dir, limit="bad")[0][1]["id"], "one")

    def test_search_owner_and_agent_filters(self):
        episodes.save("op", "Deployment guide", "deploy steps", episodes_dir=self.episodes_dir, owner="operator")
        episodes.save("ag", "Deployment guide", "deploy steps", episodes_dir=self.episodes_dir, owner="agent", agent_id="other")
        self.assertEqual([e["id"] for _, e in episodes.search("deployment guide", episodes_dir=self.episodes_dir, owner="operator")], ["op"])
        self.assertEqual([e["id"] for _, e in episodes.search("deployment guide", episodes_dir=self.episodes_dir, owner="agent")], ["ag"])
        self.assertEqual([e["id"] for _, e in episodes.search("deployment guide", episodes_dir=self.episodes_dir, agent_id="other")], ["ag"])
        self.assertEqual(len(episodes.search("deployment guide", episodes_dir=self.episodes_dir)), 2)

    def test_render_episode_text(self):
        ep = {"title": "T", "lesson": "L", "body": " body "}
        out = episodes.render_episode_text(ep)
        self.assertIn("# T", out)
        self.assertIn("**结论：** L", out)
        self.assertTrue(out.endswith("body"))
        self.assertNotIn("结论", episodes.render_episode_text({"title": "T", "body": "b"}))

    def test_save_records_slot_event(self):
        episodes.save("ev", "Event episode", "body", episodes_dir=self.episodes_dir, sources=[3, 4], created_at="2026-01-01T00:00:00+00:00")
        episodes.save("ev", "Event episode v2", "body2", episodes_dir=self.episodes_dir)
        rows = [r for r in events.read(self.tmp / "events.jsonl") if r["kind"] == "slot"]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["ids"], [3, 4])
        self.assertEqual(rows[0]["detail"]["episode"], "ev")
        self.assertEqual(rows[0]["detail"]["title"], "Event episode")
        self.assertFalse(rows[0]["detail"]["overwrite"])
        self.assertTrue(rows[1]["detail"]["overwrite"])
        self.assertEqual(rows[1]["source"], "episode")

    def test_save_without_directory_uses_env_home(self):
        home = self.tmp / "home"
        import os

        os.environ["AGENT_MEMORY_HOME"] = str(home)
        saved = episodes.save("via-env", "Env home", "body")
        self.assertEqual(saved["path"], str(home / "episodes" / "via-env.md"))
        self.assertTrue((home / "events.jsonl").is_file())
        self.assertEqual([e["id"] for e in episodes.list()], ["via-env"])

    def test_compat_aliases(self):
        self.assertIs(episodes.create, episodes.save)
        self.assertIs(episodes.get, episodes.read)
        self.assertIs(episodes.list_episodes, episodes.list)
        self.assertIs(episodes.search_episodes, episodes.search)

    def test_save_defaults_active_and_writes_lifecycle_front_matter(self):
        saved = episodes.save("life", "Life episode", "body", episodes_dir=self.episodes_dir)
        self.assertEqual(saved["status"], "active")
        self.assertEqual(saved["superseded_by"], "")
        self.assertEqual(saved["superseded_at"], "")
        self.assertEqual(saved["archive_reason"], "")
        raw = (self.episodes_dir / "life.md").read_text(encoding="utf-8")
        for line in ("status: active", "superseded_by:", "superseded_at:", "archive_reason:"):
            self.assertIn(line, raw)

    def test_legacy_parse_defaults_status_active(self):
        raw, body = episodes.parse("---\nid: x\ntitle: Old\n---\nbody\n")
        self.assertNotIn("status", raw)
        meta = episodes._meta_from(raw, "x", self.episodes_dir / "x.md")
        self.assertEqual(meta["status"], "active")
        self.assertEqual(meta["superseded_by"], "")
        self.assertEqual(meta["superseded_at"], "")
        self.assertEqual(meta["archive_reason"], "")
        rendered = episodes.render(meta, body)
        self.assertIn("status: active", rendered)
        self.assertIn("superseded_by:", rendered)
        self.assertIn("superseded_at:", rendered)
        self.assertIn("archive_reason:", rendered)

    def test_list_default_active_status_filter_and_all(self):
        episodes.save("a", "Active episode", "active body", episodes_dir=self.episodes_dir)
        episodes.save("b", "Archived episode", "archived body", episodes_dir=self.episodes_dir)
        episodes.save("c", "Old episode", "old body", episodes_dir=self.episodes_dir)
        episodes.archive("b", "done", episodes_dir=self.episodes_dir)
        episodes.mark_superseded("c", "a", episodes_dir=self.episodes_dir)
        self.assertEqual([e["id"] for e in episodes.list(self.episodes_dir)], ["a"])
        self.assertEqual([e["id"] for e in episodes.list(self.episodes_dir, status="archived")], ["b"])
        self.assertEqual([e["id"] for e in episodes.list(self.episodes_dir, status="superseded")], ["c"])
        self.assertEqual(sorted(e["id"] for e in episodes.list(self.episodes_dir, status="all")), ["a", "b", "c"])
        self.assertEqual(sorted(e["id"] for e in episodes.list(self.episodes_dir, status=None)), ["a", "b", "c"])
        self.assertEqual(sorted(e["id"] for e in episodes.list(self.episodes_dir, status=["archived", "superseded"])), ["b", "c"])
        with self.assertRaises(ValueError):
            episodes.list(self.episodes_dir, status="bogus")

    def test_search_only_returns_active(self):
        episodes.save("a1", "Migration plan", "migrate database carefully", episodes_dir=self.episodes_dir)
        episodes.save("a2", "Migration plan", "migrate database carefully", episodes_dir=self.episodes_dir)
        episodes.save("a3", "Migration plan", "migrate database carefully", episodes_dir=self.episodes_dir)
        episodes.archive("a2", "obsolete", episodes_dir=self.episodes_dir)
        episodes.mark_superseded("a3", "a1", episodes_dir=self.episodes_dir)
        ids = [e["id"] for _, e in episodes.search("migration plan database", episodes_dir=self.episodes_dir, limit=10)]
        self.assertEqual(ids, ["a1"])

    def test_archive_sets_fields_keeps_body_and_logs_event(self):
        episodes.save("arc", "Archive me", "body to keep", episodes_dir=self.episodes_dir, lesson="lesson kept")
        updated = episodes.archive("arc", " outdated ", episodes_dir=self.episodes_dir)
        self.assertEqual(updated["status"], "archived")
        self.assertEqual(updated["archive_reason"], "outdated")
        self.assertEqual(updated["superseded_by"], "")
        self.assertEqual(updated["superseded_at"], "")
        self.assertEqual(updated["body"].rstrip("\n"), "body to keep")
        self.assertEqual(updated["lesson"], "lesson kept")
        raw = (self.episodes_dir / "arc.md").read_text(encoding="utf-8")
        self.assertIn("status: archived", raw)
        self.assertIn("archive_reason: outdated", raw)
        self.assertIn("body to keep", raw)
        with self.assertRaises(ValueError):
            episodes.archive("arc", "again", episodes_dir=self.episodes_dir)
        self.assertIsNone(episodes.archive("nope", episodes_dir=self.episodes_dir))
        rows = events.read(self.events_path)
        self.assertEqual(rows[-1]["kind"], "status")
        self.assertEqual(rows[-1]["source"], "episode")
        self.assertEqual(rows[-1]["detail"], {"episode": "arc", "status": "archived", "reason": "outdated"})

    def test_archive_redacts_reason(self):
        episodes.save("arc2", "Archive secret", "body", episodes_dir=self.episodes_dir)
        updated = episodes.archive("arc2", "token sk-abcdefghijklmnop123456 leaked", episodes_dir=self.episodes_dir)
        self.assertNotIn("sk-abcdefghijklmnop123456", updated["archive_reason"])
        self.assertIn("《已隐去：密钥》", updated["archive_reason"])
        raw = (self.episodes_dir / "arc2.md").read_text(encoding="utf-8")
        self.assertNotIn("sk-abcdefghijklmnop123456", raw)
        self.assertNotIn("sk-abcdefghijklmnop123456", self.events_path.read_text(encoding="utf-8"))

    def test_mark_superseded_fields_validation_and_event(self):
        episodes.save("old", "Old", "old body", episodes_dir=self.episodes_dir, lesson="old lesson")
        episodes.save("new", "New", "new body", episodes_dir=self.episodes_dir)
        updated = episodes.mark_superseded("old", "new", at="2026-12-15T00:00:00+00:00", episodes_dir=self.episodes_dir)
        self.assertEqual(updated["status"], "superseded")
        self.assertEqual(updated["superseded_by"], "new")
        self.assertEqual(updated["superseded_at"], "2026-12-15T00:00:00+00:00")
        self.assertEqual(updated["archive_reason"], "")
        self.assertEqual(updated["body"].rstrip("\n"), "old body")
        self.assertEqual(updated["lesson"], "old lesson")
        with self.assertRaises(ValueError):
            episodes.mark_superseded("old", "new", episodes_dir=self.episodes_dir)
        with self.assertRaises(ValueError):
            episodes.mark_superseded("new", "new", episodes_dir=self.episodes_dir)
        with self.assertRaises(ValueError):
            episodes.mark_superseded("new", "missing", episodes_dir=self.episodes_dir)
        with self.assertRaises(ValueError):
            episodes.mark_superseded("new", "../evil", episodes_dir=self.episodes_dir)
        self.assertIsNone(episodes.mark_superseded("missing", "new", episodes_dir=self.episodes_dir))
        self.assertEqual(episodes.read("new", episodes_dir=self.episodes_dir)["status"], "active")
        rows = events.read(self.events_path)
        self.assertEqual(rows[-1]["kind"], "supersede")
        self.assertEqual(rows[-1]["detail"], {"episode": "old", "old_id": "old", "new_id": "new"})

    def test_overwrite_resets_lifecycle_fields(self):
        episodes.save("ow", "First", "first body", episodes_dir=self.episodes_dir)
        episodes.save("rep", "Replacement", "rep body", episodes_dir=self.episodes_dir)
        episodes.mark_superseded("ow", "rep", episodes_dir=self.episodes_dir)
        episodes.save("arc", "Arch", "arc body", episodes_dir=self.episodes_dir)
        episodes.archive("arc", "old reason", episodes_dir=self.episodes_dir)
        overwritten = episodes.save("ow", "Second life", "second body", episodes_dir=self.episodes_dir)
        self.assertEqual(overwritten["status"], "active")
        self.assertEqual(overwritten["superseded_by"], "")
        self.assertEqual(overwritten["superseded_at"], "")
        self.assertEqual(overwritten["archive_reason"], "")
        self.assertEqual(sorted(e["id"] for e in episodes.list(self.episodes_dir)), ["ow", "rep"])
        self.assertEqual([e["id"] for e in episodes.list(self.episodes_dir, status="superseded")], [])
        reoverwritten = episodes.save("arc", "Arch v2", "new arc body", episodes_dir=self.episodes_dir)
        self.assertEqual(reoverwritten["status"], "active")
        self.assertEqual(reoverwritten["archive_reason"], "")
        rearchived = episodes.archive("arc", "second reason", episodes_dir=self.episodes_dir)
        self.assertEqual(rearchived["status"], "archived")
        self.assertEqual(rearchived["archive_reason"], "second reason")

    def test_lifecycle_fields_redacted_on_read(self):
        episodes.save("sec", "Secret title", "body", episodes_dir=self.episodes_dir)
        episodes.save("sec2", "Other", "other body", episodes_dir=self.episodes_dir)
        episodes.mark_superseded("sec", "sec2", episodes_dir=self.episodes_dir)
        manual = (self.episodes_dir / "sec.md").read_text(encoding="utf-8").replace(
            "archive_reason: ", "archive_reason: sk-abcdefghijklmnop123456"
        )
        (self.episodes_dir / "sec.md").write_text(manual, encoding="utf-8", newline="\n")
        loaded = episodes.read("sec", episodes_dir=self.episodes_dir)
        self.assertNotIn("sk-abcdefghijklmnop123456", loaded["archive_reason"])
        self.assertIn("《已隐去：密钥》", loaded["archive_reason"])
        rows = episodes.list(self.episodes_dir, status="all")
        self.assertNotIn("sk-abcdefghijklmnop123456", str(rows))


if __name__ == "__main__":
    unittest.main()
