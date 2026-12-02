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
