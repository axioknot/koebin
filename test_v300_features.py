# -*- coding: utf-8 -*-
"""v3.0 第1段（06 判断の材料）のテスト。"""
import os
import tempfile
import unittest

from steam_review_analytics import (
    DAY,
    ReviewStore,
    sale_correspondence,
    update_rhythm,
)

T0 = 1_700_000_000


class SaleCorrespondenceTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.store = ReviewStore(os.path.join(self.dir, "r.db"))
        self.app = "100"

    def tearDown(self):
        self.store.close()

    def snap(self, ts, total, positive, players=None, discount=None):
        self.store.record_snapshot(
            self.app, ts=ts, total_reviews=total, total_positive=positive,
            player_count=players, discount_percent=discount,
        )

    def test_sale_windows(self):
        s = self.store
        start = T0 + 10 * DAY
        end = start + 4 * DAY
        s.upsert_event(self.app, "sale-{}-start".format(start), "セール開始（-50%）", start, source="sale")
        s.upsert_event(self.app, "sale-{}-end".format(end), "セール終了", end, source="sale")
        # before window is [start-4d, start)
        self.snap(start - 4 * DAY, 1000, 800, players=100)
        self.snap(start - 1 * DAY, 1010, 810, players=120)
        # during
        self.snap(start, 1010, 810, players=200, discount=50)
        self.snap(end - 1 * DAY, 1060, 850, players=300, discount=50)
        # after window is [end, end+4d)
        self.snap(end, 1060, 850, players=150)
        self.snap(end + 3 * DAY, 1080, 870, players=130)
        result = sale_correspondence(s, self.app, now=end + 10 * DAY)
        self.assertEqual(len(result["sales"]), 1)
        sale = result["sales"][0]
        self.assertFalse(sale["ongoing"])
        self.assertEqual(sale["discount"], 50)
        self.assertEqual(sale["span_days"], 4)
        self.assertEqual(sale["before"]["total_delta"], 10)
        self.assertEqual(sale["during"]["total_delta"], 50)
        self.assertEqual(sale["after"]["total_delta"], 20)
        self.assertAlmostEqual(sale["during"]["players_avg"], 250.0)

    def test_ongoing_sale_has_no_after(self):
        s = self.store
        start = T0 + 10 * DAY
        s.upsert_event(self.app, "sale-{}-start".format(start), "セール開始（-20%）", start, source="sale")
        self.snap(start, 500, 400)
        self.snap(start + DAY, 520, 410)
        result = sale_correspondence(s, self.app, now=start + 2 * DAY)
        self.assertEqual(len(result["sales"]), 1)
        self.assertTrue(result["sales"][0]["ongoing"])
        self.assertIsNone(result["sales"][0]["after"])

    def test_no_sales(self):
        result = sale_correspondence(self.store, self.app, now=T0)
        self.assertEqual(result["sales"], [])


class UpdateRhythmTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.store = ReviewStore(os.path.join(self.dir, "r.db"))
        self.app = "200"

    def tearDown(self):
        self.store.close()

    def review(self, ts, up):
        self.store.upsert_reviews(
            self.app,
            [{
                "recommendationid": "r{}{}".format(ts, up),
                "timestamp_created": ts,
                "voted_up": up,
                "review": "x",
                "language": "english",
            }],
            now=ts,
        )

    def test_intervals_and_rates(self):
        s = self.store
        u1 = T0 + 30 * DAY
        u2 = u1 + 10 * DAY
        u3 = u2 + 20 * DAY
        for i, ts in enumerate((u1, u2, u3)):
            s.upsert_event(self.app, "feed-{}".format(i), "Update {}.0".format(i + 1), ts, source="feed")
        # reviews around u2: before 4 up / 0 down, after 1 up / 3 down
        for k in range(4):
            self.review(u2 - DAY - k, True)
        self.review(u2 + DAY, True)
        for k in range(3):
            self.review(u2 + 2 * DAY + k, False)
        result = update_rhythm(s, self.app, now=u3 + 30 * DAY)
        self.assertTrue(result["material"])
        self.assertEqual(result["intervals_days"], [10.0, 20.0])
        self.assertEqual(result["latest_interval_days"], 20.0)
        self.assertEqual(result["mean_prev_interval_days"], 10.0)
        self.assertEqual(result["deviation_days"], 10.0)
        mid = result["updates"][1]
        self.assertAlmostEqual(mid["rate_before"], 1.0)
        self.assertAlmostEqual(mid["rate_after"], 0.25)

    def test_not_enough_intervals(self):
        s = self.store
        s.upsert_event(self.app, "feed-1", "アップデートのお知らせ", T0 + DAY, source="feed")
        result = update_rhythm(s, self.app, now=T0 + 30 * DAY)
        self.assertFalse(result["material"])

    def test_sale_events_excluded(self):
        s = self.store
        s.upsert_event(self.app, "sale-1-start", "セール開始（-10%）", T0 + DAY, source="sale")
        s.upsert_event(self.app, "feed-1", "ただのお知らせ", T0 + 2 * DAY, source="feed")
        result = update_rhythm(s, self.app, now=T0 + 30 * DAY)
        self.assertEqual(result["updates"], [])


if __name__ == "__main__":
    unittest.main()


class DigestWeeklyChangesTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.store = ReviewStore(os.path.join(self.dir, "r.db"))
        self.app = "300"
        self.now = T0 + 90 * DAY

    def tearDown(self):
        self.store.close()

    def _setup_changes(self):
        s = self.store
        s.set_app_name(self.app, "星屑ドリフト")
        ev_ts = self.now - 2 * DAY
        s.upsert_event(self.app, "sale-{}-start".format(ev_ts), "セール開始（-50%）", ev_ts, source="sale")
        s.record_snapshot(self.app, ts=self.now - 8 * DAY, total_reviews=100, total_positive=80, discount_percent=0)
        s.record_snapshot(self.app, ts=self.now - DAY, total_reviews=150, total_positive=121, discount_percent=50)

    def test_section_appears_in_digest(self):
        from steam_review_analytics import build_digest_text
        self._setup_changes()
        text = build_digest_text(self.store, self.app, "星屑ドリフト", now=self.now, config={"app_ids": [300]})
        self.assertIn("▼ 今週の変化", text)
        self.assertIn("レビュー総数 +50 件", text)
        self.assertIn("割引率 0% → 50%", text)
        self.assertIn("セール開始（-50%）", text)

    def test_no_section_without_changes(self):
        from steam_review_analytics import build_digest_text
        self.store.set_app_name(self.app, "星屑ドリフト")
        self.store.record_snapshot(self.app, ts=self.now - 30 * DAY, total_reviews=100, total_positive=80)
        text = build_digest_text(self.store, self.app, "星屑ドリフト", now=self.now, config={"app_ids": [300]})
        self.assertNotIn("▼ 今週の変化", text)

    def test_section_disabled_by_config(self):
        from steam_review_analytics import build_digest_text
        self._setup_changes()
        cfg = {"app_ids": [300], "analytics": {"digest": {"weekly_changes": False}}}
        text = build_digest_text(self.store, self.app, "星屑ドリフト", now=self.now, config=cfg)
        self.assertNotIn("▼ 今週の変化", text)

    def test_itchio_included(self):
        from steam_review_analytics import build_digest_text
        self._setup_changes()
        s = self.store
        s.record_itchio_snapshot("g1", "自作ゲーム", 100, 10, 1, ts=self.now - 8 * DAY)
        s.record_itchio_snapshot("g1", "自作ゲーム", 250, 30, 4, ts=self.now - DAY)
        text = build_digest_text(self.store, self.app, "星屑ドリフト", now=self.now, config={"app_ids": [300]})
        self.assertIn("itch.io「自作ゲーム」：閲覧 +150、ダウンロード +20、購入 +3", text)


class SaleRankDirectionTest(unittest.TestCase):
    def test_rank_first_last_are_chronological(self):
        import tempfile, os
        d = tempfile.mkdtemp()
        store = ReviewStore(os.path.join(d, "r.db"))
        app = "100"
        start = T0 + 10 * DAY
        end = start + 4 * DAY
        store.upsert_event(app, "sale-{}-start".format(start), "セール開始（-50%）", start, source="sale")
        store.upsert_event(app, "sale-{}-end".format(end), "セール終了", end, source="sale")
        store.record_snapshot(app, ts=start, total_reviews=100, total_positive=80)
        store.record_snapshot(app, ts=end - DAY, total_reviews=120, total_positive=90)
        # chronological: rank 1 at start+1d, then rank 2 at start+2d
        store.record_chart([100, 200], ts=start + DAY)
        store.record_chart([200, 100], ts=start + 2 * DAY)
        result = sale_correspondence(store, app, now=end + DAY)
        during = result["sales"][0]["during"]
        self.assertEqual(during["rank_first"], 1)
        self.assertEqual(during["rank_last"], 2)
        store.close()


class DigestCliDirectRunTest(unittest.TestCase):
    def test_digest_cli_runs_as_script(self):
        import subprocess, sys, tempfile, os, json
        d = tempfile.mkdtemp()
        store = ReviewStore(os.path.join(d, "r.db"))
        store.record_snapshot("100", ts=T0, total_reviews=10, total_positive=9)
        store.record_snapshot("100", ts=T0 + 8 * DAY, total_reviews=12, total_positive=10)
        store.close()
        cfg = {"app_ids": [100], "analytics": {"db_file": os.path.join(d, "r.db")}}
        cfg_path = os.path.join(d, "config.json")
        with open(cfg_path, "w", encoding="utf-8") as f:
            json.dump(cfg, f)
        script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "steam_review_analytics.py")
        proc = subprocess.run([sys.executable, script, "--config", cfg_path, "digest", "--dry-run"],
                              capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr[-500:])
        self.assertNotIn("NameError", proc.stderr)


class AnalysisPageRenderTest(unittest.TestCase):
    def test_analysis_page_renders_decision_section(self):
        import tempfile, os, json
        d = tempfile.mkdtemp()
        db = os.path.join(d, "reviews.db")
        store = ReviewStore(db)
        app = "100"
        start = T0 + 10 * DAY
        end = start + 4 * DAY
        store.upsert_event(app, "sale-{}-start".format(start), "セール開始（-50%）", start, source="sale")
        store.upsert_event(app, "sale-{}-end".format(end), "セール終了", end, source="sale")
        store.record_snapshot(app, ts=start - 2 * DAY, total_reviews=100, total_positive=80, player_count=50)
        store.record_snapshot(app, ts=start + DAY, total_reviews=150, total_positive=110, player_count=90)
        store.record_snapshot(app, ts=end + DAY, total_reviews=170, total_positive=120, player_count=60)
        store.record_chart([100, 200], ts=start + DAY)
        store.record_chart([200, 100], ts=start + 2 * DAY)
        base = T0 + 40 * DAY
        for i, title in enumerate(["Update 1.0", "Update 2.0", "Update 3.0"]):
            ts = base + (0 if i == 0 else (10 if i == 1 else 30)) * DAY
            store.upsert_event(app, "ev-{}".format(i), title, ts, source="feed")
        store.close()
        cfg = {"app_ids": [100], "analytics": {"enabled": True, "db_file": "reviews.db"},
               "market": {"app_ids": [100]}}
        cfg_path = os.path.join(d, "config.json")
        with open(cfg_path, "w", encoding="utf-8") as f:
            json.dump(cfg, f)
        from koebin_ui import App
        page = App(cfg_path, "tok").page_analysis()
        self.assertIn("判断の材料", page)
        self.assertIn("アップデート間隔", page)
        self.assertIn("差は+10日", page)
