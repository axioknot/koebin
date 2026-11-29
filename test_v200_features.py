# -*- coding: utf-8 -*-
"""v2.0 第1段（今週の変化のまとめ）のテスト。

weekly_changes を、実ストアと同じ意味論を持つ簡易ストアで確かめる。
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from steam_review_analytics import ReviewStore, weekly_changes

DAY = 86400
NOW = 1_700_000_000


class FakeStore:
    def __init__(self, reviews=None, names=None, snapshots=None, events=None, charts=None):
        self.reviews = reviews or {}
        self.names = names or {}
        self.snapshots = snapshots or {}
        self.events = events or {}
        self.charts = charts or {}  # {taken_at: {appid: rank}}

    def reviews_between(self, appid, start_ts, end_ts):
        return [
            r
            for r in self.reviews.get(str(appid), [])
            if start_ts <= r["timestamp_created"] < end_ts
        ]

    def get_app_name(self, appid):
        return self.names.get(str(appid))

    def iter_snapshots(self, appid):
        return list(self.snapshots.get(str(appid), []))

    def list_events(self, appid):
        return sorted(
            self.events.get(str(appid), []), key=lambda e: -e["event_ts"]
        )

    def chart_generations(self):
        return sorted(self.charts.keys(), reverse=True)

    def chart_at(self, taken_at):
        return dict(self.charts.get(int(taken_at), {}))


def review(voted_up, ts):
    return {
        "review_text": "x",
        "voted_up": 1 if voted_up else 0,
        "timestamp_created": ts,
        "language": "japanese",
        "votes_up": 0,
    }


def snap(ts, total, positive, discount=0):
    return {
        "ts": ts,
        "total_reviews": total,
        "total_positive": positive,
        "total_negative": (total - positive) if total is not None else None,
        "discount_percent": discount,
    }


class WeeklyChangesTest(unittest.TestCase):
    def test_watched_title_full(self):
        store = FakeStore(
            names={"10": "Game A"},
            reviews={"10": [review(True, NOW - DAY), review(False, NOW - 2 * DAY), review(True, NOW - 20 * DAY)]},
            snapshots={"10": [snap(NOW - 10 * DAY, 100, 80), snap(NOW - DAY, 130, 110)]},
            events={"10": [
                {"event_ts": NOW - 3 * DAY, "title": "アップデート1.1", "source": "feed"},
                {"event_ts": NOW - 20 * DAY, "title": "古い発表", "source": "feed"},
            ]},
        )
        out = weekly_changes(store, ["10"], [], now=NOW)
        self.assertEqual(out["no_material"], [])
        t = out["titles"][0]
        self.assertEqual(len(t["events"]), 1)
        self.assertEqual(t["events"][0]["title"], "アップデート1.1")
        self.assertEqual(t["reviews_new"], 2)
        self.assertEqual(t["reviews_down"], 1)
        self.assertEqual(t["total_delta"], 30)
        self.assertAlmostEqual(t["rate_base"], 0.8)
        self.assertAlmostEqual(t["rate_now"], 110 / 130)

    def test_no_material(self):
        store = FakeStore(
            names={"10": "Game A"},
            snapshots={"10": [snap(NOW - 10 * DAY, 100, 80)]},
        )
        out = weekly_changes(store, ["10"], [], now=NOW)
        self.assertEqual(out["titles"], [])
        self.assertEqual(out["no_material"], ["Game A"])

    def test_discount_change(self):
        store = FakeStore(
            names={"10": "Game A"},
            snapshots={"10": [snap(NOW - 10 * DAY, 100, 80, discount=0), snap(NOW - DAY, 100, 80, discount=40)]},
        )
        out = weekly_changes(store, ["10"], [], now=NOW)
        t = out["titles"][0]
        self.assertEqual(t["discount_base"], 0)
        self.assertEqual(t["discount_now"], 40)
        self.assertEqual(t["total_delta"], 0)

    def test_pair_within_window_only(self):
        store = FakeStore(
            names={"10": "Game A"},
            snapshots={"10": [snap(NOW - 6 * DAY, 100, 80), snap(NOW - DAY, 120, 90)]},
        )
        out = weekly_changes(store, ["10"], [], now=NOW)
        self.assertEqual(out["titles"][0]["total_delta"], 20)

    def test_market_rank_and_total(self):
        store = FakeStore(
            names={"20": "Game B"},
            snapshots={"20": [snap(NOW - 10 * DAY, 500, 400), snap(NOW - DAY, 560, 450)]},
            charts={NOW - 10 * DAY: {"20": 8}, NOW - DAY: {"20": 5}},
        )
        out = weekly_changes(store, [], ["20"], now=NOW)
        m = out["market"][0]
        self.assertEqual(m["rank_now"], 5)
        self.assertEqual(m["rank_delta"], 3)
        self.assertEqual(m["total_delta"], 60)

    def test_market_single_generation_no_material(self):
        store = FakeStore(
            names={"20": "Game B"},
            charts={NOW - DAY: {"20": 5}},
        )
        out = weekly_changes(store, [], ["20"], now=NOW)
        self.assertEqual(out["market"], [])
        self.assertEqual(out["no_material"], ["Game B"])


if __name__ == "__main__":
    unittest.main()


class MarketNameResolutionTest(unittest.TestCase):
    """市場だけのタイトルでも、基本情報の名前で出ること（README 判定の指摘3の回帰）。"""

    def setUp(self):
        import tempfile

        self.tmp = tempfile.TemporaryDirectory()
        self.store = ReviewStore(os.path.join(self.tmp.name, "t.db"))

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_market_name_from_metadata(self):
        # apps 表には名前が無く、基本情報にだけ名前がある市場のタイトル
        self.store.record_app_metadata_if_changed(
            "730", {"name": "Counter-Strike 2"}, ts=NOW - 10 * DAY
        )
        self.store.record_chart(["730", "294100"], ts=NOW - 10 * DAY)
        self.store.record_chart(["294100", "730"], ts=NOW - DAY)
        self.store.record_snapshot("730", NOW - 10 * DAY, 1000, 800, None)
        self.store.record_snapshot("730", NOW - DAY, 1100, 880, None)
        out = weekly_changes(self.store, [], ["730"], now=NOW)
        self.assertEqual(len(out["market"]), 1)
        self.assertEqual(out["market"][0]["name"], "Counter-Strike 2")
        self.assertEqual(out["market"][0]["rank_delta"], -1)
