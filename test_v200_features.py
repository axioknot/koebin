# -*- coding: utf-8 -*-
"""v2.0 第1段（今週の変化のまとめ）のテスト。

weekly_changes を、実ストアと同じ意味論を持つ簡易ストアで確かめる。
"""
import os
import sys
import json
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


class ItchioTest(unittest.TestCase):
    """第2段：itch.io のカウンタ記録と増分（実ストア＋モック応答）。"""

    def setUp(self):
        import tempfile

        self.tmp = tempfile.TemporaryDirectory()
        self.store = ReviewStore(os.path.join(self.tmp.name, "t.db"))

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_record_and_weekly_delta(self):
        self.store.record_itchio_snapshot(42, "My Game", 1000, 100, 10, ts=NOW - 10 * DAY)
        self.store.record_itchio_snapshot(42, "My Game", 1250, 130, 12, ts=NOW - DAY)
        out = weekly_changes(self.store, [], [], now=NOW)
        self.assertEqual(len(out["itchio"]), 1)
        g = out["itchio"][0]
        self.assertEqual(g["title"], "My Game")
        self.assertEqual(g["views_delta"], 250)
        self.assertEqual(g["downloads_delta"], 30)
        self.assertEqual(g["purchases_delta"], 2)

    def test_single_snapshot_no_delta(self):
        self.store.record_itchio_snapshot(42, "My Game", 1000, 100, 10, ts=NOW - DAY)
        out = weekly_changes(self.store, [], [], now=NOW)
        self.assertEqual(out["itchio"], [])

    def test_fetch_and_sync_with_mock(self):
        import io
        import urllib.request
        from unittest import mock

        import steam_review_notifier as notifier

        payload = {
            "games": [
                {
                    "id": 42,
                    "title": "My Game",
                    "views_count": 1000,
                    "downloads_count": 100,
                    "purchases_count": 10,
                    "earnings": [],
                }
            ]
        }
        body = json.dumps(payload).encode("utf-8")

        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return body

        captured = {}

        def fake_urlopen(req, timeout=None):
            captured["auth"] = req.headers.get("Authorization")
            return Resp()

        config = {"itchio": {"api_key": "KEY123"}}
        with mock.patch.object(urllib.request, "urlopen", side_effect=fake_urlopen):
            notifier._maybe_sync_itchio(config, self.store)
        self.assertEqual(captured["auth"], "Bearer KEY123")
        self.assertEqual(self.store.itchio_game_ids(), ["42"])
        # 24時間の間隔内では再取得しない
        with mock.patch.object(urllib.request, "urlopen", side_effect=AssertionError("再取得した")):
            notifier._maybe_sync_itchio(config, self.store)

    def test_sync_skipped_without_key(self):
        import steam_review_notifier as notifier

        notifier._maybe_sync_itchio({}, self.store)
        notifier._maybe_sync_itchio({"itchio": {"api_key": ""}}, self.store)
        self.assertEqual(self.store.itchio_game_ids(), [])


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
