# -*- coding: utf-8 -*-
"""v1.4.0（市場観測）のテスト。

チャート解析は実ページの保存コピー（フィクスチャ）で確かめる。
収集と集計はインメモリのストアとモックで確かめる。
"""
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import steam_review_notifier as notifier
import steam_review_analytics as analytics
from steam_review_analytics import ReviewStore, decompose_title, market_overview

FIXTURE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "..", "..", "..", "hidden_files", "koebin-v140", "topselling-sample.html",
)


class ChartParseTest(unittest.TestCase):
    def test_parse_real_fixture(self):
        if not os.path.exists(FIXTURE):
            self.skipTest("フィクスチャが無い環境では読み飛ばす")
        with open(FIXTURE, "rb") as f:
            body = f.read()

        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return body

        with mock.patch.object(
            urllib.request, "urlopen", return_value=Resp()
        ):
            chart = notifier.fetch_topselling_chart()
        self.assertIsNotNone(chart)
        self.assertEqual(len(chart), 100)
        # 実ページの先頭（Cyberpunk 2077）と既知のタイトルを含む
        self.assertEqual(chart[0], 1091500)
        self.assertIn(294100, chart)  # RimWorld

    def test_parse_failure_returns_none(self):
        with mock.patch.object(
            urllib.request, "urlopen", side_effect=OSError("down")
        ):
            self.assertIsNone(notifier.fetch_topselling_chart())


class DecomposeTitleTest(unittest.TestCase):
    def test_subtitle_dash(self):
        t = decompose_title("WorldBox - God Simulator")
        self.assertEqual(t["main"], "WorldBox")
        self.assertEqual(t["subtitle"], "God Simulator")
        self.assertEqual(t["words"], 4)

    def test_subtitle_colon(self):
        t = decompose_title("Cities: Skylines")
        self.assertEqual(t["main"], "Cities")
        self.assertEqual(t["subtitle"], "Skylines")

    def test_plain_and_digit(self):
        t = decompose_title("Dungeons 3")
        self.assertIsNone(t["subtitle"])
        self.assertTrue(t["has_digit"])
        self.assertEqual(t["words"], 2)

    def test_trademark_stripped(self):
        t = decompose_title("HELLDIVERS™ 2")
        self.assertNotIn("™", t["name"])


class MarketOverviewTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = ReviewStore(os.path.join(self.tmp.name, "t.db"))

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_none_without_chart(self):
        self.assertIsNone(market_overview(self.store))

    def test_rows_and_aggregates(self):
        self.store.record_chart([111, 222], ts=1000)
        self.store.record_chart([222, 111, 333], ts=2000)
        self.store.record_app_metadata_if_changed(
            111,
            {
                "name": "Alpha - Beta",
                "developers": ["Dev A"],
                "publishers": [],
                "genres": ["Simulation"],
                "categories": [],
                "release_date": "2024-01-01",
                "price": {"currency": "JPY", "initial": 200000, "final": 100000, "discount_percent": 50},
            },
            ts=1500,
        )
        self.store.record_snapshot(111, ts=1500, total_reviews=100, total_positive=80)
        self.store.record_snapshot(111, ts=1500 + 90000, total_reviews=160, total_positive=120)
        ov = market_overview(self.store)
        self.assertEqual(ov["aggregates"]["count"], 3)
        self.assertEqual(ov["aggregates"]["generations"], 2)
        row111 = [r for r in ov["rows"] if r["appid"] == "111"][0]
        self.assertEqual(row111["rank"], 2)
        self.assertEqual(row111["prev_rank"], 1)
        self.assertEqual(row111["growth"], 60)
        self.assertEqual(row111["title"]["subtitle"], "Beta")
        self.assertAlmostEqual(row111["positive_ratio"], 0.75)
        row333 = [r for r in ov["rows"] if r["appid"] == "333"][0]
        self.assertTrue(row333["is_new"])
        self.assertEqual(ov["aggregates"]["price_bands"]["u3000"], 1)

    def test_median_words_even_count(self):
        self.store.record_chart([11, 22], ts=1000)
        for appid, name in ((11, "One"), (22, "One Two Three")):
            self.store.record_app_metadata_if_changed(
                appid,
                {"name": name, "developers": [], "publishers": [],
                 "genres": [], "categories": [], "release_date": None,
                 "price": None},
                ts=1000,
            )
        ov = market_overview(self.store)
        self.assertEqual(ov["aggregates"]["median_words"], 2)

    def test_free_title_counts_as_free(self):
        self.store.record_chart([444], ts=1000)
        self.store.record_app_metadata_if_changed(
            444,
            {
                "name": "Free Game",
                "is_free": True,
                "developers": [],
                "publishers": [],
                "genres": [],
                "categories": [],
                "release_date": "2020-01-01",
                "price": None,
            },
            ts=1000,
        )
        ov = market_overview(self.store)
        self.assertEqual(ov["aggregates"]["price_bands"]["free"], 1)
        self.assertEqual(ov["aggregates"]["price_bands"]["unknown"], 0)
        self.assertTrue(ov["rows"][0]["is_free"])


if __name__ == "__main__":
    unittest.main()
