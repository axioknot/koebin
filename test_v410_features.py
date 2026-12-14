#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
こえびん v4.1.0 のテスト（App ID 表記の正規化の統一と、急増アラートの
根拠内訳の残件）。

フィクスチャと実物の実行形（config.json を読み、CLI をサブプロセスで
実行する形）で検証する。実APIには接続しない。
実行: python3 -m unittest test_v410_features -v

背景：通常チェックは設定の App ID を整数に正規化して受理するのに、
分析側・check-surge・CLI は設定の表記のまま照合していたため、
空白・先頭ゼロ・全角数字で書いた設定では、保存済みの記録を拾えなかったり、
急増アラートのクールダウンのキーが入口ごとに分かれたりした（v4.1.0 M1）。
M2 は、集中度を判定条件として使っていない設定でも通知文に最大論点の
内訳が入ることの確認。
"""

import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from steam_review_analytics import (
    ReviewStore,
    cross_title_summary,
    evaluate_and_alert,
    normalize_app_id,
    weekly_changes,
)
from steam_review_notifier import validate_config

DAY = 86400
NOW = int(time.time())
APPID = 250900
VARIANTS = [" 250900 ", "0250900", "２５０９００"]


def make_review(rid, days_ago, voted_up=True, text="レビュー本文", hours_offset=0):
    ts = NOW - int(days_ago * DAY) - hours_offset * 3600
    return {
        "recommendationid": str(rid),
        "author": {"steamid": "76561198000000000", "playtime_forever": 600},
        "voted_up": voted_up,
        "language": "japanese",
        "review": text,
        "votes_up": 0,
        "votes_funny": 0,
        "timestamp_created": ts,
    }


class NormalizeAppIdTest(unittest.TestCase):
    def test_variants_normalize_to_same_int(self):
        for v in VARIANTS + [APPID, "250900"]:
            self.assertEqual(normalize_app_id(v), APPID, repr(v))

    def test_unnormalizable_values(self):
        for v in ["abc", "", "25-0900", None, True, 250900.5, [250900]]:
            self.assertIsNone(normalize_app_id(v), repr(v))

    def test_validate_config_accepts_variants(self):
        # 通常チェック側の受理形が分析側の正規化と一致すること
        for v in VARIANTS:
            config = validate_config({
                "app_ids": [v],
                "discord_webhook_url": "https://example.com/hook",
            })
            self.assertEqual(config["app_ids"], [APPID], repr(v))


class AnalysisMatchingTest(unittest.TestCase):
    """(1) 表記ゆれの設定でも分析側の集計が保存済み記録を拾えること。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = ReviewStore(Path(self.tmp.name) / "test.db")
        # 記録は通常チェックが保存する形（整数の10進文字列キー）で入っている
        reviews = [
            make_review("r{}".format(i), days_ago=1, voted_up=(i >= 2),
                        text="記録{}".format(i))
            for i in range(6)
        ]
        self.store.upsert_reviews(str(APPID), reviews, now=NOW)
        self.store.set_app_name(str(APPID), "テストゲーム")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_weekly_changes_picks_up_records_for_variants(self):
        for v in VARIANTS:
            changes = weekly_changes(self.store, [v], [], now=NOW)
            self.assertEqual(len(changes["titles"]), 1, repr(v))
            title = changes["titles"][0]
            self.assertEqual(title["appid"], str(APPID))
            self.assertEqual(title["reviews_new"], 6)
            self.assertEqual(title["reviews_down"], 2)

    def test_cross_title_summary_picks_up_records_for_variants(self):
        for v in VARIANTS:
            rows = cross_title_summary(self.store, [v], now=NOW)
            self.assertEqual(len(rows), 1, repr(v))
            self.assertEqual(rows[0]["appid"], str(APPID))
            self.assertEqual(rows[0]["total"], 6)

    def test_snapshot_series_picks_up_records_for_variants(self):
        # 分析ページの推移表示（06 DECISION 等が使う入口）も同じ解釈になる
        from steam_review_analytics import snapshot_series
        self.store.record_snapshot(
            str(APPID), ts=NOW - DAY, total_reviews=100, total_positive=80,
        )
        self.store.record_snapshot(
            str(APPID), ts=NOW, total_reviews=110, total_positive=88,
        )
        for v in VARIANTS:
            series = snapshot_series(self.store, v)
            self.assertEqual(len(series), 2, repr(v))
            self.assertEqual(series[-1]["total_reviews"], 110)


class SurgeKeyConsistencyTest(unittest.TestCase):
    """(2) 通常チェックと check-surge でクールダウンのキーが一致すること。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = ReviewStore(Path(self.tmp.name) / "test.db")
        baseline = [
            make_review("b{}".format(i), days_ago=2 + (i % 26),
                        voted_up=(i >= 5), text="ベースライン{}".format(i))
            for i in range(100)
        ]
        self.store.upsert_reviews(str(APPID), baseline, now=NOW)
        recent = [
            make_review("n{}".format(i), days_ago=0, hours_offset=3,
                        voted_up=False, text=text)
            for i, text in enumerate([
                "アップデートで壊れた", "更新後に起動しない", "パッチで悪化した",
                "アップデートがひどい", "更新のたびに壊れる", "アプデでデータが消えた",
                "なんとなく退屈", "グラフィックが古い",
            ])
        ] + [
            make_review("p{}".format(i), days_ago=0, hours_offset=3,
                        voted_up=True, text="良い{}".format(i))
            for i in range(4)
        ]
        self.store.upsert_reviews(str(APPID), recent, now=NOW)
        self.config = {"analytics": {"surge": {"cooldown_hours": 24}}}

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_alert_with_variant_sets_canonical_key_and_suppresses(self):
        sent = []
        # check-surge 側の入口（検証を通らない生の設定値）を再現する
        fired = evaluate_and_alert(
            self.store, self.config, "0250900", "テストゲーム",
            sent.append, now=NOW,
        )
        self.assertTrue(fired)
        self.assertEqual(len(sent), 1)
        # 履歴・クールダウンのキーは正規形で記録される
        self.assertIsNotNone(self.store.get_meta("surge_last_alert:250900"))
        self.assertIsNone(self.store.get_meta("surge_last_alert:0250900"))
        # 通常チェック側の入口（検証で整数化された値）ではクールダウンが効く
        fired2 = evaluate_and_alert(
            self.store, self.config, APPID, "テストゲーム",
            sent.append, now=NOW + 3600,
        )
        self.assertFalse(fired2)
        # 全角数字の入口でも同じキーで抑止される
        fired3 = evaluate_and_alert(
            self.store, self.config, "２５０９００", "テストゲーム",
            sent.append, now=NOW + 3600,
        )
        self.assertFalse(fired3)
        self.assertEqual(len(sent), 1)


class CliEntranceTest(unittest.TestCase):
    """実物の実行形：config.json を置き、CLI をサブプロセスで実行する。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        store = ReviewStore(self.dir / "reviews.db")
        reviews = [
            make_review("r{}".format(i), days_ago=1, voted_up=(i >= 2),
                        text="記録{}".format(i))
            for i in range(6)
        ]
        store.upsert_reviews(str(APPID), reviews, now=NOW)
        store.set_app_name(str(APPID), "テストゲーム")
        store.close()

    def tearDown(self):
        self.tmp.cleanup()

    def _run_cli(self, config, *args):
        (self.dir / "config.json").write_text(
            json.dumps(config, ensure_ascii=False), encoding="utf-8"
        )
        return subprocess.run(
            [sys.executable, "steam_review_analytics.py",
             "--config", str(self.dir / "config.json"), *args],
            cwd=str(Path(__file__).parent), capture_output=True, text=True,
            encoding="utf-8", errors="replace",
        )

    def test_export_csv_with_spaced_app_id(self):
        result = self._run_cli({"app_ids": [" 250900 "]}, "export-csv")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("6件", result.stdout)
        csv_text = (self.dir / "koebin-reviews.csv").read_text(encoding="utf-8-sig")
        self.assertEqual(len(csv_text.strip().splitlines()), 7)  # 見出し＋6件

    def test_check_surge_cooldown_key_matches_normal_check(self):
        # 通常チェックが正規形キーで記録した最終アラート時刻を用意する
        store = ReviewStore(self.dir / "reviews.db")
        baseline = [
            make_review("b{}".format(i), days_ago=2 + (i % 26),
                        voted_up=(i >= 5), text="ベースライン{}".format(i))
            for i in range(100)
        ]
        store.upsert_reviews(str(APPID), baseline, now=NOW)
        recent = [
            make_review("n{}".format(i), days_ago=0, hours_offset=3,
                        voted_up=False, text=text)
            for i, text in enumerate([
                "アップデートで壊れた", "更新後に起動しない", "パッチで悪化した",
                "アップデートがひどい", "更新のたびに壊れる", "アプデでデータが消えた",
                "なんとなく退屈", "グラフィックが古い",
            ])
        ]
        store.upsert_reviews(str(APPID), recent, now=NOW)
        store.set_meta("surge_last_alert:250900", NOW)
        store.close()
        # check-surge を先頭ゼロ表記の設定で実行しても、同じキーで抑止される
        result = self._run_cli(
            {"app_ids": ["0250900"]}, "check-surge", "--dry-run"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("appid=250900: 急増なし", result.stdout)
        self.assertNotIn("アラート送信", result.stdout)


class SurgeTextWhenConcentrationDisabledTest(unittest.TestCase):
    """(3) M2：集中度条件を無効にしても通知文に最大論点の内訳が入る。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = ReviewStore(Path(self.tmp.name) / "test.db")
        baseline = [
            make_review("b{}".format(i), days_ago=2 + (i % 26),
                        voted_up=(i >= 5), text="ベースライン{}".format(i))
            for i in range(100)
        ]
        self.store.upsert_reviews(str(APPID), baseline, now=NOW)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _recent(self, texts):
        reviews = [
            make_review("n{}".format(i), days_ago=0, hours_offset=3,
                        voted_up=False, text=t)
            for i, t in enumerate(texts)
        ] + [
            make_review("p{}".format(i), days_ago=0, hours_offset=3,
                        voted_up=True, text="良い{}".format(i))
            for i in range(4)
        ]
        self.store.upsert_reviews(str(APPID), reviews, now=NOW)

    def test_breakdown_shown_when_condition_disabled(self):
        from steam_review_analytics import evaluate_surge, format_surge_text
        self._recent([
            "アップデートで壊れた", "更新後に起動しない", "パッチで悪化した",
            "アップデートがひどい", "更新のたびに壊れる", "アプデでデータが消えた",
            "なんとなく退屈", "グラフィックが古い",
        ])
        result = evaluate_surge(
            self.store, APPID, cfg={"topic_concentration_min": 0}, now=NOW
        )
        self.assertIsNotNone(result)
        self.assertEqual(result["top_topic"], "更新")
        self.assertAlmostEqual(result["topic_concentration"], 0.75)
        text = format_surge_text(APPID, "テストゲーム", result)
        self.assertIn("低評価の集中：論点「更新」が低評価8件中6件（75%）", text)

    def test_no_line_when_no_topic_hits(self):
        # 論点に1件も当たらない場合は、測れないものとして行を出さない
        from steam_review_analytics import evaluate_surge, format_surge_text
        self._recent([
            "ああああ", "んーー", "まあ", "ふーん",
            "とくに", "なし", "うーん", "ぼー",
        ])
        result = evaluate_surge(
            self.store, APPID, cfg={"topic_concentration_min": 0}, now=NOW
        )
        self.assertIsNotNone(result)
        self.assertIsNone(result["topic_concentration"])
        self.assertIsNone(result["top_topic"])
        text = format_surge_text(APPID, "テストゲーム", result)
        self.assertNotIn("低評価の集中", text)


if __name__ == "__main__":
    unittest.main()
