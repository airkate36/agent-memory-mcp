"""Retrieval: tokenization, ranking, keyword bonus, FTS fallback, owners."""

from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.support import ROOT, TMP, TempDirCase

from agent_memory_mcp import api, config, fts, quiet, recall, store, synonyms


def _row(imp_id: int, text: str, keywords: str = "", weight: float = 1.0) -> dict:
    return {"id": imp_id, "text": text, "keywords": keywords, "weight": weight, "created_at": 0}


class TokenizeTests(unittest.TestCase):
    def test_cjk_bigrams_and_ascii_words(self):
        self.assertEqual(recall.tokenize("部署用Docker!"), ["部署", "署用", "docker"])
        self.assertEqual(recall.tokenize("茶"), ["茶"])
        self.assertEqual(recall.tokenize(""), [])

    def test_content_terms_drop_stop_bigrams(self):
        terms = recall.content_terms("你还记得我的部署方案吗")
        self.assertIn("部署", terms)
        self.assertIn("方案", terms)
        self.assertNotIn("我的", terms)
        self.assertNotIn("记得", terms)


class RecallRankingTests(unittest.TestCase):
    def test_empty_inputs(self):
        self.assertEqual(recall.recall([], "query"), [])
        self.assertEqual(recall.recall([_row(1, "部署方案")], "   "), [])

    def test_more_relevant_ranks_first(self):
        rows = [
            _row(1, "今天天气不错，适合散步。"),
            _row(2, "部署方案：上线前先跑全量测试。"),
            _row(3, "部署前要备份数据库，部署后再验证。"),
        ]
        hits = recall.recall(rows, "部署方案", top_k=3, min_score=0.0)
        self.assertEqual(hits[0][1]["id"], 2)
        self.assertEqual([h[1]["id"] for h in hits], [2, 3, 1] if len(hits) == 3 else [2, 3])
        self.assertTrue(all(h[0] >= 0 for h in hits))

    def test_min_score_filters_everything_irrelevant(self):
        rows = [_row(1, "今天天气不错，适合散步。")]
        self.assertEqual(recall.recall(rows, "部署方案", min_score=0.5), [])
        stats: dict = {}
        recall.recall(rows, "部署方案", min_score=0.5, stats=stats)
        self.assertEqual(stats["scanned"], 1)
        self.assertEqual(stats["best"], 0.0)

    def test_ties_broken_by_ascending_id(self):
        rows = [_row(2, "同一句话"), _row(1, "同一句话")]
        hits = recall.recall(rows, "同一句话", min_score=0.0)
        self.assertEqual([h[1]["id"] for h in hits], [1, 2])

    def test_top_k_limits_results(self):
        rows = [_row(i, f"部署方案 第{i}版") for i in range(1, 8)]
        self.assertEqual(len(recall.recall(rows, "部署方案", top_k=3, min_score=0.0)), 3)

    def test_keyword_bonus_can_make_a_difference(self):
        rows = [
            _row(1, "完全无关的句子", keywords="部署方案"),
            _row(2, "今天天气不错", keywords=""),
        ]
        hits = recall.recall(rows, "部署方案", min_score=0.5)
        self.assertEqual([h[1]["id"] for h in hits], [1])
        self.assertGreaterEqual(hits[0][0], 0.5)

    def test_keyword_bonus_capped_and_distinct(self):
        rows = [_row(1, "无关文本", keywords="alpha, beta, gamma, delta, alpha, epsilon")]
        score = recall.recall(rows, "alpha beta gamma delta epsilon", min_score=0.0)[0][0]
        # 4 distinct keywords (list capped at 4) * 0.55 = 2.2 → cap at 1.1
        self.assertEqual(score, 1.1)

    def test_keyword_requires_one_hit(self):
        rows = [_row(1, "无关文本", keywords="部署")]
        self.assertEqual(recall.recall(rows, "今天晚饭吃什么", min_score=0.0), [])
        self.assertEqual(len(recall.recall(rows, "部署", min_score=0.0)), 1)

    def test_keyword_latin_word_boundary(self):
        rows = [_row(1, "无关文本", keywords="docker")]
        self.assertEqual(recall.recall(rows, "dock", min_score=0.0), [])
        self.assertEqual(len(recall.recall(rows, "docker", min_score=0.0)), 1)

    def test_weight_scales_score(self):
        low = recall.recall([_row(1, "部署方案", weight=0.5)], "部署方案", min_score=0.0)[0][0]
        high = recall.recall([_row(1, "部署方案", weight=1.0)], "部署方案", min_score=0.0)[0][0]
        self.assertAlmostEqual(high, 2 * low, delta=0.01)

    def test_extra_synonyms_add_score(self):
        rows = [_row(1, "deploy checklist"), _row(2, "release checklist")]
        base = recall.recall(rows, "deploy", min_score=0.0, extra=["release"])
        self.assertEqual(base[0][1]["id"], 1)
        self.assertEqual(len(base), 2)

    def test_fts_boost_only_strengthens_overlapping_rows(self):
        rows = [_row(1, "部署方案"), _row(2, "完全无关")]
        base = recall.recall(rows, "部署方案", min_score=0.0)[0][0]
        boosted = recall.recall(rows, "部署方案", min_score=0.0, fts={1: 1.0, 2: 1.0})
        self.assertEqual([h[1]["id"] for h in boosted], [1])
        self.assertAlmostEqual(boosted[0][0], round(base + fts.FTS_BOOST, 3), delta=0.002)

    def test_window_filter(self):
        rows = [dict(_row(1, "部署方案早"), created_at=100), dict(_row(2, "部署方案晚"), created_at=200)]
        hits = recall.recall(rows, "部署方案", min_score=0.0, window=(150, 250))
        self.assertEqual([h[1]["id"] for h in hits], [2])
        # rows with no timestamp stay
        rows = [dict(_row(1, "部署方案"), created_at=0)]
        self.assertEqual(len(recall.recall(rows, "部署方案", min_score=0.0, window=(150, 250))), 1)

    def test_fts_module_lexical_scores(self):
        conn = store.connect(":memory:")
        self.addCleanup(conn.close)
        store.init(conn)
        if not fts.available(conn):
            self.skipTest("sqlite build has no FTS5")
        store.add_impression(conn, "deploy the docker image", record_events=False)
        store.add_impression(conn, "brew tea", record_events=False)
        sc = fts.scores(conn, "docker")
        self.assertIn(1, sc)
        self.assertGreater(sc[1], 0.0)
        self.assertNotIn(2, sc)


class FtsFallbackTests(TempDirCase):
    def test_unavailable_fts_returns_empty_scores(self):
        conn = store.connect(":memory:")
        self.addCleanup(conn.close)
        store.init(conn)
        with mock.patch.object(fts, "available", return_value=False):
            self.assertEqual(fts.scores(conn, "docker"), {})

    def test_broken_fts_does_not_break_search(self):
        conn = self.open_db()
        self.remember(conn, "部署前要跑全量测试", keywords="部署")
        with mock.patch.object(fts, "scores", side_effect=RuntimeError("fts down")):
            hits = api.search_memory(conn, "部署", use_fts=True)
        self.assertEqual([h[1]["id"] for h in hits], [1])

    def test_fts_rebuilds_after_writes_when_available(self):
        conn = self.open_db()
        if not fts.available(conn):
            self.skipTest("sqlite build has no FTS5")
        self.remember(conn, "alpha deployment checklist", keywords="alpha")
        sc = fts.scores(conn, "deployment")
        self.assertIn(1, sc)
        self.remember(conn, "beta release checklist", keywords="beta")
        sc = fts.scores(conn, "release")
        self.assertIn(2, sc)

    def test_fts_corrupt_table_degrades(self):
        conn = self.open_db()
        self.remember(conn, "gamma deployment", keywords="gamma")
        if not fts.available(conn):
            self.skipTest("sqlite build has no FTS5")
        conn.execute("DROP TABLE IF EXISTS impressions_fts")
        conn.execute("CREATE TABLE impressions_fts (bad TEXT)")
        conn.commit()
        err = io.StringIO()
        try:
            with contextlib.redirect_stderr(err):
                sc = fts.scores(conn, "deployment")
        except Exception as exc:  # pragma: no cover - must never raise
            self.fail(f"fts.scores raised on corrupt table: {exc!r}")
        self.assertIsInstance(sc, dict)


class SynonymTests(TempDirCase):
    def test_no_builtin_groups_and_no_file_means_no_expansion(self):
        self.assertEqual(synonyms.load(), [])
        self.assertEqual(synonyms.expand("部署"), [])
        self.assertEqual(synonyms.expand("zzzz_not_a_word"), [])

    def test_custom_file_groups(self):
        self.assertEqual(synonyms.DEFAULT_GROUPS, [])
        (self.tmp / "synonyms.json").write_text(
            '{"groups": [["部署", "发布", "上线"], ["coffee", "咖啡"], ["solo"], "bad"]}',
            encoding="utf-8",
        )
        self.assertEqual(synonyms.load(), [["部署", "发布", "上线"], ["coffee", "咖啡"]])
        self.assertEqual(synonyms.expand("部署"), ["发布", "上线"])
        self.assertEqual(synonyms.expand("咖啡"), ["coffee"])
        self.assertEqual(synonyms.expand("zzzz_not_a_word"), [])

    def test_bad_file_returns_empty(self):
        p = self.tmp / "synonyms.json"
        p.write_text("{not json", encoding="utf-8")
        self.assertEqual(synonyms.load(p), [])
        p.write_text("[[\"foo\", \"bar\"]]", encoding="utf-8")
        self.assertEqual(synonyms.load(p), [["foo", "bar"]])

    def test_expand_accepts_explicit_groups(self):
        self.assertEqual(synonyms.expand("foo", [["foo", "bar"]]), ["bar"])
        self.assertEqual(synonyms.expand("bar", [["foo", "bar"]]), ["foo"])


class ApiSearchTests(TempDirCase):
    def test_search_returns_relevant_and_bumps_hits(self):
        conn = self.open_db()
        self.remember(conn, "部署方案：上线前先跑全量测试。", keywords="部署, 测试")
        self.remember(conn, "周末去爬山。", keywords="休息")
        hits = api.search_memory(conn, "部署方案")
        self.assertEqual([h[1]["id"] for h in hits], [1])
        self.assertEqual(store.get_impression(conn, 1)["hits"], 1)
        hits = api.search_memory(conn, "部署方案")
        self.assertEqual(store.get_impression(conn, 1)["hits"], 2)

    def test_search_empty_query(self):
        conn = self.open_db()
        self.remember(conn, "部署方案")
        self.assertEqual(api.search_memory(conn, "   "), [])

    def test_search_respects_owner_filter(self):
        conn = self.open_db()
        self.remember(conn, "部署方案一", owner="operator", keywords="部署")
        self.remember(conn, "部署方案二", owner="agent", keywords="部署")
        op = api.search_memory(conn, "部署", owners=("operator",))
        self.assertEqual([h[1]["id"] for h in op], [1])
        ag = api.search_memory(conn, "部署", owners=("agent",))
        self.assertEqual([h[1]["id"] for h in ag], [2])
        all_ = api.search_memory(conn, "部署", owners=None)
        self.assertEqual(sorted(h[1]["id"] for h in all_), [1, 2])
        self.assertEqual(api.search_memory(conn, "部署", owners=[]), [])

    def test_search_excludes_non_active(self):
        conn = self.open_db()
        self.remember(conn, "部署方案已过期", keywords="部署")
        store.set_impression_status(conn, 1, "archived", events_path=self.events_path)
        self.assertEqual(api.search_memory(conn, "部署方案"), [])
        store.set_impression_status(conn, 1, "active", events_path=self.events_path)
        self.assertEqual(len(api.search_memory(conn, "部署方案")), 1)

    def test_top_k_clamped(self):
        self.assertEqual(api.clamp_top_k(0), 1)
        self.assertEqual(api.clamp_top_k(999), 20)
        self.assertEqual(api.clamp_top_k("abc"), 3)
        self.assertEqual(api.clamp_top_k(None), 3)
        self.assertEqual(api.clamp_top_k(5, default=7), 5)

    def test_formatting_helpers(self):
        conn = self.open_db()
        self.remember(conn, "格式化测试记忆", keywords="格式", importance=0.9)
        row = store.get_impression(conn, 1)
        text = api.format_memory(row)
        self.assertIn("#1", text)
        self.assertIn("格式化测试记忆", text)
        self.assertIn("格式", text)
        hits = api.search_memory(conn, "格式化测试")
        out = api.format_search(hits)
        self.assertIn("#1", out)
        self.assertRegex(out, r"\d+\.\d{2}")
        self.assertIn("operator", out)
        self.assertIn("关键词：格式", out)
        card = api.format_memory(row)
        self.assertIn("归属：operator", card)
        self.assertIn("命中：0", card)

    def test_quiet_modes(self):
        conn = self.open_db()
        self.remember(conn, "安静模式测试")
        self.assertTrue(quiet.enabled())
        self.assertFalse(quiet.unlimited())
        import os

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            quiet.note("unit-test-location", RuntimeError("boom"))
            os.environ["AGENT_MEMORY_QUIET"] = "1"
            self.assertFalse(quiet.enabled())
            quiet.note("unit-test-silent", RuntimeError("never shown"))
        self.assertIn("RuntimeError: boom", err.getvalue())
        self.assertNotIn("never shown", err.getvalue())
        os.environ["AGENT_MEMORY_QUIET"] = "all"
        self.assertTrue(quiet.enabled())
        self.assertTrue(quiet.unlimited())
        self.assertEqual(len(conn.execute("SELECT id FROM impressions").fetchall()), 1)

    def test_default_paths_follow_env(self):
        self.assertEqual(config.db_path(), self.tmp / "memory.db")
        self.assertEqual(config.events_path(), self.tmp / "events.jsonl")
        self.assertEqual(config.episodes_dir(), self.tmp / "episodes")
        self.assertIn(str(self.tmp), str(Path(config.home())))
        self.assertFalse(config.read_agent())


if __name__ == "__main__":
    unittest.main()
