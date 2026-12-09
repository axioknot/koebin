#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
こえびん 分析層のテスト（フィクスチャのみ。実APIには接続しない）

実行: python3 -m unittest test_analytics -v
"""

import csv
import json
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from steam_review_analytics import (
    CSV_COLUMNS,
    SNAPSHOT_CSV_COLUMNS,
    ReviewStore,
    build_digest_text,
    evaluate_and_alert,
    evaluate_surge,
    export_reviews_csv,
    export_snapshots_csv,
)
import steam_review_notifier as notifier

DAY = 86400
NOW = int(time.time())
APPID = "1234560"


def make_review(rid, days_ago, voted_up=True, language="japanese", votes_up=0,
                text="レビュー本文", playtime_min=600, hours_offset=0):
    ts = NOW - int(days_ago * DAY) - hours_offset * 3600
    return {
        "recommendationid": str(rid),
        "author": {"steamid": "76561198000000000", "playtime_forever": playtime_min},
        "voted_up": voted_up,
        "language": language,
        "review": text,
        "votes_up": votes_up,
        "votes_funny": 0,
        "timestamp_created": ts,
    }


class StoreAndDigestTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = ReviewStore(Path(self.tmp.name) / "test.db")
        self.store.set_app_name(APPID, "フィクスチャゲーム")
        reviews = []
        # 今週（7日以内）：10件、👍8 / 👎2、日本語5・英語3・韓国語2
        langs = ["japanese"] * 5 + ["english"] * 3 + ["koreana"] * 2
        for i in range(10):
            reviews.append(make_review(
                1000 + i, days_ago=1 + (i % 5), voted_up=(i < 8),
                language=langs[i],
                votes_up=45 if i == 0 else i,
                text="今週のレビュー{}".format(i),
                playtime_min=7200 if i == 0 else 600,
            ))
        # 前週（7〜14日前）：5件、👍3 / 👎2（おすすめ率60%）
        for i in range(5):
            reviews.append(make_review(
                2000 + i, days_ago=8 + i, voted_up=(i < 3),
                language="japanese", text="前週のレビュー{}".format(i),
            ))
        self.reviews = reviews
        self.inserted = self.store.upsert_reviews(APPID, reviews, now=NOW)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_upsert_counts_and_dedup(self):
        self.assertEqual(self.inserted, 15)
        self.assertEqual(self.store.count_reviews(APPID), 15)
        again = self.store.upsert_reviews(APPID, self.reviews, now=NOW)
        self.assertEqual(again, 0)
        self.assertEqual(self.store.count_reviews(APPID), 15)

    def test_digest_text(self):
        text = build_digest_text(self.store, APPID, "フィクスチャゲーム", now=NOW)
        print("\n----- ダイジェスト サンプル -----\n{}\n--------------------------------".format(text))
        self.assertIn("【週次ダイジェスト】フィクスチャゲーム", text)
        self.assertIn("今週：10件（前週 5件）", text)
        self.assertIn("👍 8 / 👎 2", text)
        self.assertIn("おすすめ率 80%（前週 60%）", text)
        self.assertIn("日本語 5件", text)
        self.assertIn("英語 3件", text)
        self.assertIn("韓国語 2件", text)
        self.assertIn("参考になった 45件", text)
        self.assertIn("今週のレビュー0", text)
        self.assertIn("結論：好調です", text)


class SurgeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = ReviewStore(Path(self.tmp.name) / "test.db")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _baseline(self, appid, total=50, negatives=5):
        reviews = []
        for i in range(total):
            reviews.append(make_review(
                "{}-b{}".format(appid, i), days_ago=2 + (i % 26),
                voted_up=(i >= negatives), text="ベースライン{}".format(i),
            ))
        self.store.upsert_reviews(appid, reviews, now=NOW)

    def test_surge_fires(self):
        self._baseline("spike")
        recent = [
            make_review("spike-r{}".format(i), days_ago=0, hours_offset=3,
                        voted_up=(i >= 7),
                        text=("バグで遊べない{}".format(i) if i < 7 else "急増レビュー{}".format(i)))
            for i in range(10)
        ]
        self.store.upsert_reviews("spike", recent, now=NOW)
        result = evaluate_surge(self.store, "spike", now=NOW)
        self.assertIsNotNone(result)
        self.assertAlmostEqual(result["recent_neg_ratio"], 0.7)
        self.assertAlmostEqual(result["baseline_neg_ratio"], 0.1)

    def test_no_surge_when_normal(self):
        self._baseline("calm")
        recent = [
            make_review("calm-r{}".format(i), days_ago=0, hours_offset=2,
                        voted_up=(i >= 1), text="通常レビュー{}".format(i))
            for i in range(10)
        ]
        self.store.upsert_reviews("calm", recent, now=NOW)
        self.assertIsNone(evaluate_surge(self.store, "calm", now=NOW))

    def test_no_surge_without_baseline(self):
        recent = [
            make_review("new-r{}".format(i), days_ago=0, hours_offset=1,
                        voted_up=False, text="低評価{}".format(i))
            for i in range(10)
        ]
        self.store.upsert_reviews("new", recent, now=NOW)
        self.assertIsNone(evaluate_surge(self.store, "new", now=NOW))

    def test_cooldown(self):
        self._baseline("cool")
        recent = [
            make_review("cool-r{}".format(i), days_ago=0, hours_offset=3,
                        voted_up=(i >= 7),
                        text=("バグで遊べない{}".format(i) if i < 7 else "急増{}".format(i)))
            for i in range(10)
        ]
        self.store.upsert_reviews("cool", recent, now=NOW)
        sent = []
        config = {"analytics": {"surge": {}}}
        first = evaluate_and_alert(self.store, config, "cool", "クールゲーム", sent.append, now=NOW)
        second = evaluate_and_alert(self.store, config, "cool", "クールゲーム", sent.append, now=NOW)
        self.assertTrue(first)
        self.assertFalse(second)
        self.assertEqual(len(sent), 1)
        self.assertIn("【低評価の急増】クールゲーム", sent[0])
        print("\n----- 急増アラート サンプル -----\n{}\n--------------------------------".format(sent[0]))


class ExportCsvTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = ReviewStore(Path(self.tmp.name) / "test.db")
        self.store.set_app_name(APPID, "フィクスチャゲーム")
        self.store.set_app_name("999", "別ゲーム")
        rich = make_review(3001, days_ago=2, voted_up=True, language="koreana",
                           votes_up=45, text="面白い, 本当に\nおすすめです")
        rich["votes_funny"] = 3
        rich["weighted_vote_score"] = 0.87
        rich["comment_count"] = 2
        rich["steam_purchase"] = True
        rich["author"]["playtime_at_review"] = 720
        self.store.upsert_reviews(APPID, [rich], now=NOW)
        older = make_review(3002, days_ago=5, voted_up=False, language="english",
                            text="not for me")
        self.store.upsert_reviews(APPID, [older], now=NOW)
        self.store.upsert_reviews(
            "999", [make_review(4001, days_ago=1, text="別ゲームのレビュー")], now=NOW)
        self.out = Path(self.tmp.name) / "out.csv"

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _read(self, path):
        with open(path, newline="", encoding="utf-8-sig") as f:
            return list(csv.reader(f))

    def test_bom_and_header(self):
        export_reviews_csv(self.store, self.out, app_ids=[APPID])
        raw = self.out.read_bytes()
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))  # UTF-8 BOM（Excel対策）
        rows = self._read(self.out)
        self.assertEqual(rows[0], CSV_COLUMNS)
        self.assertIn("レビュー本文", rows[0])
        self.assertNotIn("raw_json", rows[0])

    def test_rows_content_and_order(self):
        count = export_reviews_csv(self.store, self.out, app_ids=[APPID])
        self.assertEqual(count, 2)
        rows = self._read(self.out)
        header = {name: i for i, name in enumerate(rows[0])}
        first, second = rows[1], rows[2]
        # 投稿日時の古い順（3002 が 5日前、3001 が 2日前）
        self.assertEqual(first[header["レビューID"]], "3002")
        self.assertEqual(first[header["評価"]], "おすすめしない")
        self.assertEqual(first[header["言語"]], "英語")
        self.assertEqual(second[header["評価"]], "おすすめ")
        self.assertEqual(second[header["言語"]], "韓国語")
        self.assertEqual(second[header["タイトル"]], "フィクスチャゲーム")
        self.assertEqual(second[header["役に立った数"]], "45")
        self.assertEqual(second[header["おもしろい数"]], "3")
        self.assertEqual(second[header["重要度スコア"]], "0.87")
        self.assertEqual(second[header["Steam購入"]], "1")
        self.assertEqual(second[header["プレイ時間（レビュー時点・分）"]], "720")
        # カンマと改行を含む本文が CSV として往復すること
        self.assertEqual(second[header["レビュー本文"]], "面白い, 本当に\nおすすめです")
        self.assertIn("steamcommunity.com/profiles/76561198000000000/recommended/",
                      second[header["レビューURL"]])
        # 日時は YYYY-MM-DD HH:MM:SS 形式
        self.assertRegex(second[header["投稿日時"]],
                         r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
        self.assertRegex(second[header["取得日時"]],
                         r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")

    def test_all_apps_when_no_filter_and_empty(self):
        count = export_reviews_csv(self.store, self.out)
        self.assertEqual(count, 3)
        empty_out = Path(self.tmp.name) / "empty.csv"
        count0 = export_reviews_csv(self.store, empty_out, app_ids=["000"])
        self.assertEqual(count0, 0)
        rows = self._read(empty_out)
        self.assertEqual(rows, [CSV_COLUMNS])  # 見出しだけのCSVになる


class _FixtureHandler(BaseHTTPRequestHandler):
    reviews = []

    def do_GET(self):
        if "appdetails" in self.path:
            body = {"123": {"success": True, "data": {"name": "Fixture Game"}}}
        else:
            body = {"response": {"reviews": list(self.reviews)}}
        data = json.dumps(body).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class ExportSnapshotsCsvTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = ReviewStore(Path(self.tmp.name) / "test.db")
        self.store.record_snapshot(
            APPID, ts=NOW - DAY, total_reviews=100, total_positive=80,
            total_negative=20, review_score_desc="好評", player_count=50,
            discount_percent=None)
        self.store.record_snapshot(
            APPID, ts=NOW, total_reviews=120, total_positive=90,
            total_negative=30, review_score_desc="やや好評", player_count=70,
            discount_percent=25)
        self.store.record_snapshot(
            "999", ts=NOW, total_reviews=5, total_positive=5,
            total_negative=0, review_score_desc="好評", player_count=None,
            discount_percent=None)
        self.out = Path(self.tmp.name) / "snapshots.csv"

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _read(self, path):
        with open(path, newline="", encoding="utf-8-sig") as f:
            return list(csv.reader(f))

    def test_bom_header_and_rows(self):
        count = export_snapshots_csv(self.store, self.out, app_ids=[APPID])
        self.assertEqual(count, 2)
        raw = self.out.read_bytes()
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
        rows = self._read(self.out)
        self.assertEqual(rows[0], SNAPSHOT_CSV_COLUMNS)
        self.assertEqual(rows[1][2], "100")
        self.assertEqual(rows[2][2], "120")
        header = {name: i for i, name in enumerate(rows[0])}
        self.assertEqual(rows[2][header["好評数"]], "90")
        self.assertEqual(rows[2][header["評価ラベル"]], "やや好評")
        self.assertEqual(rows[2][header["同時プレイヤー数"]], "70")
        self.assertEqual(rows[2][header["割引率（%）"]], "25")
        self.assertEqual(rows[1][header["割引率（%）"]], "")
        self.assertRegex(rows[1][header["記録日時"]],
                         r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")

    def test_all_apps_and_empty(self):
        count = export_snapshots_csv(self.store, self.out)
        self.assertEqual(count, 3)
        empty_out = Path(self.tmp.name) / "empty.csv"
        count0 = export_snapshots_csv(self.store, empty_out, app_ids=["000"])
        self.assertEqual(count0, 0)
        self.assertEqual(self._read(empty_out), [SNAPSHOT_CSV_COLUMNS])


class NotifierIntegrationTest(unittest.TestCase):
    """既存の通知ツールの回帰テスト（初回0件／新着1件／重複なし）＋履歴保存。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        initial = [
            make_review(1, days_ago=0, hours_offset=5, text="既存レビューA"),
            make_review(2, days_ago=0, hours_offset=4, text="既存レビューB"),
        ]
        _FixtureHandler.reviews = list(initial)
        self.server = HTTPServer(("127.0.0.1", 0), _FixtureHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        port = self.server.server_address[1]
        self.config = {
            "app_ids": [123],
            "fetch_count": 20,
            "_reviews_base_url": "http://127.0.0.1:{}/reviews".format(port),
            "_appdetails_base_url": "http://127.0.0.1:{}/appdetails".format(port),
            "analytics": {"enabled": True, "db_file": "reviews.db", "surge": {}},
        }
        self.state_path = base / "state.json"
        self.store = ReviewStore(base / "reviews.db")
        self.sent = []

    def tearDown(self):
        self.server.shutdown()
        self.store.close()
        self.tmp.cleanup()

    def test_baseline_then_new_then_no_dup(self):
        n1 = notifier.check_once(self.config, self.state_path, self.sent.append, store=self.store)
        self.assertEqual(n1, 0)
        self.assertEqual(len(self.sent), 0)
        self.assertEqual(self.store.count_reviews("123"), 2)
        self.assertEqual(self.store.get_app_name("123"), "Fixture Game")

        _FixtureHandler.reviews.insert(
            0, make_review(3, days_ago=0, hours_offset=0, text="新しいレビューC")
        )
        n2 = notifier.check_once(self.config, self.state_path, self.sent.append, store=self.store)
        self.assertEqual(n2, 1)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("新しいレビューC", self.sent[0])
        self.assertEqual(self.store.count_reviews("123"), 3)

        n3 = notifier.check_once(self.config, self.state_path, self.sent.append, store=self.store)
        self.assertEqual(n3, 0)
        self.assertEqual(len(self.sent), 1)


if __name__ == "__main__":
    unittest.main()
