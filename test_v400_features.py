#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
こえびん v4.0 のテスト（急増判定の裏づけ条件と蓄積が浅い期間の保留）。

フィクスチャのみ。実APIには接続しない。
実行: python3 -m unittest test_v400_features -v

形は v4.0 設計の測定（蓄積DB 16,000件の走査）で確認した4エピソードを
小さく再現したもの：誤発火型3件（低評価が論点に分散）と本物型1件
（低評価が「更新」に集中）。
"""

import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from steam_review_analytics import (
    ReviewStore,
    evaluate_surge,
    format_surge_text,
    surge_hold_reason,
)

DAY = 86400
NOW = int(time.time())


def make_review(rid, days_ago, voted_up=True, language="japanese",
                text="レビュー本文", hours_offset=0):
    ts = NOW - int(days_ago * DAY) - hours_offset * 3600
    return {
        "recommendationid": str(rid),
        "author": {"steamid": "76561198000000000", "playtime_forever": 600},
        "voted_up": voted_up,
        "language": language,
        "review": text,
        "votes_up": 0,
        "votes_funny": 0,
        "timestamp_created": ts,
    }


class SurgeCorroborationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = ReviewStore(Path(self.tmp.name) / "test.db")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _baseline(self, appid, total=100, negatives=5):
        reviews = []
        for i in range(total):
            reviews.append(make_review(
                "{}-b{}".format(appid, i), days_ago=2 + (i % 26),
                voted_up=(i >= negatives), text="ベースライン{}".format(i),
            ))
        self.store.upsert_reviews(appid, reviews, now=NOW)

    def _recent(self, appid, negatives_texts, positives=4):
        reviews = []
        for i, text in enumerate(negatives_texts):
            reviews.append(make_review(
                "{}-n{}".format(appid, i), days_ago=0, hours_offset=3,
                voted_up=False, text=text,
            ))
        for i in range(positives):
            reviews.append(make_review(
                "{}-p{}".format(appid, i), days_ago=0, hours_offset=3,
                voted_up=True, text="良い{}".format(i),
            ))
        self.store.upsert_reviews(appid, reviews, now=NOW)

    def test_genuine_surge_concentrated_on_update_fires(self):
        # 本物型：低評価8件のうち6件が「更新」に集中（集中度 0.75）
        self._baseline("genuine")
        self._recent("genuine", [
            "アップデートで壊れた", "更新後に起動しない", "パッチで悪化した",
            "アップデートがひどい", "更新のたびに壊れる", "アプデでデータが消えた",
            "なんとなく退屈", "グラフィックが古い",
        ])
        result = evaluate_surge(self.store, "genuine", now=NOW)
        self.assertIsNotNone(result)
        self.assertEqual(result["top_topic"], "更新")
        self.assertAlmostEqual(result["topic_concentration"], 0.75)
        text = format_surge_text("genuine", "本物ゲーム", result)
        self.assertIn("低評価の集中：論点「更新」が低評価8件中6件（75%）", text)

    def test_scattered_negatives_do_not_fire(self):
        # 誤発火型：低評価8件が論点に分散（最大の論点でも 2/8 = 0.25）
        self._baseline("scattered")
        self._recent("scattered", [
            "バグで落ちる", "クラッシュする", "難しすぎる", "価格が高い",
            "翻訳が変", "重くてカクつく", "操作しづらい", "なんとなく退屈",
        ])
        self.assertIsNone(evaluate_surge(self.store, "scattered", now=NOW))

    def test_concentration_zero_restores_legacy_behavior(self):
        # topic_concentration_min=0 では裏づけ条件が無効になり、分散でも鳴る
        # （v4.1.0 の M2 で、集中度は判定に使わない設定でも通知文の内訳用に
        # 測るようになったため、None でなく実測値が入る。鳴るかどうかという
        # 主張は従来どおり）
        self._baseline("legacy")
        self._recent("legacy", [
            "バグで落ちる", "クラッシュする", "難しすぎる", "価格が高い",
            "翻訳が変", "重くてカクつく", "操作しづらい", "なんとなく退屈",
        ])
        result = evaluate_surge(
            self.store, "legacy", cfg={"topic_concentration_min": 0}, now=NOW
        )
        self.assertIsNotNone(result)
        self.assertAlmostEqual(result["topic_concentration"], 0.25)

    def test_shallow_baseline_is_held(self):
        # 蓄積が浅い（ベースラインの記録が直近3日分だけ）間は判定を保留する
        recent_neg = ["アップデートで壊れた"] * 6 + ["更新後に起動しない"] * 2
        reviews = []
        for i in range(20):
            reviews.append(make_review(
                "shallow-b{}".format(i), days_ago=1 + (i % 3),
                voted_up=(i >= 2), text="浅いベースライン{}".format(i),
            ))
        self.store.upsert_reviews("shallow", reviews, now=NOW)
        self._recent("shallow", recent_neg)
        self.assertEqual(
            surge_hold_reason(self.store, "shallow", now=NOW), "accumulating"
        )
        self.assertIsNone(evaluate_surge(self.store, "shallow", now=NOW))

    def test_deep_baseline_is_not_held(self):
        self._baseline("deep")
        self.assertIsNone(surge_hold_reason(self.store, "deep", now=NOW))


if __name__ == "__main__":
    unittest.main()
