#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
こえびん 分析層（最小版） by Axioknot

通知ツール（steam_review_notifier.py）が取得したレビューを SQLite に蓄積し、
蓄積した履歴から次の2つを生成する。

- 週次ダイジェスト：直近7日の件数・おすすめ比率・前週比、言語の内訳、
  論点キーワード集計、同時プレイヤー数の平均・最大、
  参考になった数上位のレビュー抜粋。集計と整形は通常のコードのみ（AI不使用）
- 低評価の急増検知：直近24時間の低評価の割合・件数が、過去28日の
  ベースラインをしきい値以上に上回ったらアラートを送る
- そのほか、公開APIで取れる情報は保存を優先する（時系列は後から取れないため）：
  レビューは全フィールド＋生JSON、チェック時点のスナップショット
  （公式の総数・評価ラベル・同時プレイヤー数・割引率）、割引の開始/終了の
  イベント自動登録、アプリ基本情報（変更時のみ）、実績の全体達成率（週1回）、
  レビュー件数の月次集計（ヒストグラム。初回に過去分を取り込み、
  ダイジェストの長期傾向に使う）

- 依存ライブラリなし（Python 3.9+ 標準ライブラリのみ、sqlite3 を含む）
- 通知ツールから import して使うほか、単体でも実行できる：
    python steam_review_analytics.py --config config.json digest        （生成して送信）
    python steam_review_analytics.py --config config.json digest --dry-run（表示のみ）
    python steam_review_analytics.py --config config.json check-surge   （急増検知のみ）
    python steam_review_analytics.py --config config.json backfill      （過去分をさかのぼって取り込む）
    python steam_review_analytics.py --config config.json import-history（月次集計を取り込む）
    python steam_review_analytics.py --config config.json sync-events   （公式発表からイベント候補を登録）
    python steam_review_analytics.py --config config.json events        （登録済みイベントの一覧）
    python steam_review_analytics.py --config config.json add-event --appid 123 --date 2026-11-15 --title "大型アップデート"
    python steam_review_analytics.py --config config.json remove-event --appid 123 --event-id feed-456
    python steam_review_analytics.py --config config.json export-csv    （蓄積したレビュー履歴をCSVに書き出す）
    python steam_review_analytics.py --config config.json export-csv --output reviews.csv --appid 123
    python steam_review_analytics.py --config config.json export-snapshots（記録したスナップショットの時系列をCSVに書き出す）
"""

import argparse
import copy
import csv
import hashlib
import io
import json
import os
import re
import sqlite3
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path


def _ensure_utf8_stdio():
    """標準出力・標準エラーを UTF-8 に統一する（Windows の文字化け対策）。

    steam_review_notifier.py と同じ対策。単体実行（digest 等）でも、
    出力経路（コンソール／ターミナル／リダイレクト）によらず日本語が
    同じように表示されるようにする。失敗しても動作は止めない。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    if os.name == "nt":
        try:
            import ctypes

            ctypes.windll.kernel32.SetConsoleOutputCP(65001)
            ctypes.windll.kernel32.SetConsoleCP(65001)
        except Exception:
            pass


_ensure_utf8_stdio()

DAY = 86400


def normalize_app_id(value):
    """App ID の表記を通常チェック側（validate_config）と同じ解釈で整数に直す。

    受理する形は、整数そのものと、前後の空白を除いて数字だけの文字列
    （先頭ゼロ付き・全角数字を含む。int() が読める数字ならよい）。
    それ以外（数値でない文字列、bool、小数など）は None を返し、
    呼び出し側は「正規化できない値」として扱う（通常チェック側では
    エラー、分析側では従来どおり元の値のまま照合する）。
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        s = value.strip()
        if s.isdigit():
            try:
                return int(s)
            except ValueError:
                return None
    return None


def canonical_app_id(value):
    """App ID を DB のキー形（整数の10進文字列）にそろえる。

    正規化できない値は従来どおり str(value) のまま返す（挙動を変えない）。
    """
    normalized = normalize_app_id(value)
    if normalized is not None:
        return str(normalized)
    return str(value)

# Steamの言語コード → 表示名（ダイジェスト用。未知のコードはそのまま表示する）
LANGUAGE_NAMES = {
    "japanese": "日本語",
    "english": "英語",
    "schinese": "中国語（簡体字）",
    "tchinese": "中国語（繁体字）",
    "koreana": "韓国語",
    "spanish": "スペイン語",
    "latam": "スペイン語（中南米）",
    "french": "フランス語",
    "german": "ドイツ語",
    "russian": "ロシア語",
    "portuguese": "ポルトガル語",
    "brazilian": "ポルトガル語（ブラジル）",
    "thai": "タイ語",
    "vietnamese": "ベトナム語",
    "indonesian": "インドネシア語",
    "italian": "イタリア語",
    "polish": "ポーランド語",
    "turkish": "トルコ語",
    "ukrainian": "ウクライナ語",
    "dutch": "オランダ語",
}

DEFAULT_SURGE = {
    "recent_hours": 24,         # 急増を見る直近の窓
    "baseline_days": 28,        # ベースラインの期間（直近の窓は含めない）
    "min_recent_reviews": 5,    # 直近の窓の総レビュー数の下限（少なすぎると判定しない）
    "min_recent_negatives": 3,  # 直近の窓の低評価数の下限
    "ratio_delta": 0.20,        # ベースラインの低評価率をどれだけ上回ったら急増とするか
    "ratio_floor": 0.30,        # 直近の低評価率の絶対的な下限（これ未満では鳴らさない）
    "cooldown_hours": 24,       # 同じタイトルへの再アラート抑制時間
    "topic_concentration_min": 0.4,  # 裏づけ条件：直近の低評価の中で最大の論点が占める割合の下限（0で無効）
    "baseline_min_coverage": 0.5,    # ベースライン期間のうち記録がある割合の下限（未満なら判定を保留）
}


def language_name(code):
    return LANGUAGE_NAMES.get(code or "", code or "不明")


# ===== キーワード辞書（致命語の即時通知・論点集計） =====
# どちらも「キーワード一致」ベースの単純な仕組みで、意味の分類ではない。
# 誤検知・見逃しがあり得ることを前提に、辞書は config で追加できるようにしている。

DEFAULT_FATAL = {
    # 致命語の即時通知は初期状態では無効（誤報の可能性があるため）。
    # 使う場合は config の analytics.fatal_alerts.enabled を true にする
    "enabled": False,
    # 致命語の初期辞書（日英中）。config の analytics.fatal_alerts.extra_keywords と
    # per_app_keywords（appid ごとの追加）で足せる
    "keywords": [
        # 日本語（部分一致で探す）
        "クラッシュ", "起動しない", "起動できない", "強制終了",
        "セーブデータが消", "セーブが消", "セーブデータ消失", "セーブ消失",
        "セーブデータ破損", "セーブデータが破損", "データが消えた",
        "画面が真っ黒", "ブラックスクリーン",
        # 英語（単語境界つき。単一語は語尾変化も拾う）
        "crash", "won't start", "wont start", "won't launch",
        "does not start", "doesn't start", "game won't run", "black screen",
        "save lost", "lost my save", "save deleted", "save corrupted",
        "corrupted save", "save file corrupted", "save data lost",
        # 中国語（簡体字）（部分一致で探す）
        "闪退", "打不开", "无法启动", "启动不了", "存档丢失", "存档损坏",
        "存档没了", "丢档", "黑屏", "崩溃", "无法进入游戏",
    ],
}

DEFAULT_TOPICS = {
    "enabled": True,
    # 論点の初期辞書（日英中）。config の analytics.topics.extra_keywords と
    # per_app_keywords（appid ごと）で、論点への語の追加や新しい論点の追加ができる
    # テーマの範囲は、2026-11-22 の実測（低評価1,229件の分類と照合）で確認した
    # 11テーマに合わせている。旧版の6テーマでは、低評価の73%がどのテーマにも
    # 当たらず、テーマ内でも見逃しが多かった（記録は社内の測定資料）。
    "topics": {
        "更新": [
            "アップデート", "アプデ", "更新", "パッチ", "バージョンアップ",
            "update", "patch", "dlc",
            "补丁", "新版本", "版本更新",
        ],
        "MOD": [
            "MOD", "mod", "mods", "modding", "nexus mods",
            "模组", "创意工坊",
        ],
        "AI素材": [
            "AI生成", "生成AI", "AIイラスト", "AIアート", "AI音楽", "AI素材",
            "ai-generated", "ai generated", "ai art", "ai slop",
            "generative", "genai", "ai usage",
            "ai music", "ai voice", "ai voices", "ai soundtrack", "ai song",
            "ai songs", "ai assets", "ai artwork", "ai sprites", "ai images",
            "人工智能生成",
        ],
        "オンライン": [
            "オンライン", "マルチプレイ", "協力プレイ", "サーバー", "ラグ",
            "切断", "同期ずれ",
            "online", "multiplayer", "server", "disconnect", "desync",
            "联机", "服务器", "掉线",
        ],
        "バグ": [
            "バグ", "不具合", "クラッシュ", "フリーズ", "強制終了",
            "ソフトロック", "進行不能", "黒画面", "セーブが消",
            "bug", "crash", "glitch", "buggy", "softlock", "soft lock",
            "soft locking", "soft-lock", "hitbox",
            "black screen", "corrupt", "deleted my save",
            "闪退", "卡死", "漏洞", "黑屏", "卡住",
        ],
        "難易度": [
            "難易度", "難しすぎ", "難しい", "簡単すぎ", "易しすぎ",
            "バランス調整", "理不尽",
            "difficulty", "too hard", "too easy", "too difficult", "unbalanced",
            "unfair",
            "no challenge", "not challenging", "not challenged",
            "not being challenged", "does not challenge",
            "难度", "太难", "太简单", "打不过", "过不去", "太難", "太簡單",
        ],
        "ローカライズ": [
            "翻訳", "誤訳", "日本語訳", "機械翻訳", "日本語化", "日本語対応",
            "未翻訳", "文字化け",
            "translation", "localization", "machine translation",
            "翻译", "机翻", "本地化", "汉化", "官中", "中文没了", "中文",
            "翻譯", "漢化",
            "英文", "语言",
        ],
        "操作性": [
            "操作性", "操作が", "操作", "キー配置", "コントローラー", "操作感",
            "手柄",
            "controls", "controller", "clunky", "key binds", "keybind",
            "key mapping", "hit reg", "lock on",
            "手感", "操作手感", "按键",
        ],
        "価格": [
            "価格", "高すぎ", "短すぎ", "コスパ", "値段",
            "割に合わない",
            "price", "overpriced", "too short",
            "价格", "太贵", "性价比", "内容量",
        ],
        "パフォーマンス": [
            "動作が重い", "重い", "カクカク", "フレームレート", "fps", "最適化",
            "performance", "laggy", "stutter", "optimization",
            "framerate", "frame rate", "low fps",
            "卡顿", "掉帧", "帧率", "帧数", "不流畅",
        ],
        "設計": [
            "つまらない", "退屈", "単調", "作業感", "作業ゲー", "繰り返し",
            "マンネリ", "運ゲー", "面白くない", "おもんない",
            "boring", "repetitive", "grind", "grindy", "tedious", "gameplay",
            "单调", "无聊", "重复", "枯燥", "玩法",
            "單調", "無聊", "重複", "光污染",
        ],
    },
}


def _keyword_negated(text, start, end, keyword):
    """一致箇所が否定文脈（「クラッシュしない」「no crashes」等）なら True。

    誤検知を減らすための簡易ガードで、完全ではない。
    """
    before = text[max(0, start - 24):start]
    if re.search(r"(?:\bno|\bnot|\bnever|\bwithout|n't)\s+(?:\S+\s+){0,2}$", before):
        return True
    if keyword in ("クラッシュ", "crash"):
        after = text[end:end + 6]
        if after.startswith(("しない", "しません", "せず", "しなかった")):
            return True
    return False


def find_keyword_hit(text, keywords):
    """テキストに最初に一致したキーワードを返す（無ければ None）。

    英語（ASCII）の語は単語境界で探し、単一語は語尾変化（crashes 等）も拾う。
    日本語・中国語は部分一致で探す。
    """
    if not text:
        return None
    low = text.lower()
    for kw in keywords or []:
        if not kw:
            continue
        k = str(kw).lower()
        if k.isascii():
            # 境界は ASCII の英数字とアンダースコアを基準にする。Python の \b は
            # 日本語・中国語の文字も単語文字とみなすため、「修bug」のように漢字に
            # 隣接した英語キーワードが一致しなくなる（2026-11-22 の実測で確認）。
            if " " in k or "'" in k or "-" in k:
                pattern = r"(?<![A-Za-z0-9_])" + re.escape(k) + r"(?![A-Za-z0-9_])"
            else:
                pattern = r"(?<![A-Za-z0-9_])" + re.escape(k) + r"\w*"
            for m in re.finditer(pattern, low):
                if not _keyword_negated(low, m.start(), m.end(), k):
                    return kw
        else:
            idx = low.find(k)
            while idx >= 0:
                if not _keyword_negated(low, idx, idx + len(k), k):
                    return kw
                idx = low.find(k, idx + 1)
    return None


def resolve_fatal_keywords(cfg=None, appid=None):
    """致命語の実効辞書（既定＋config の追加分）を返す。"""
    merged = dict(DEFAULT_FATAL)
    merged.update(cfg or {})
    words = list(DEFAULT_FATAL["keywords"])
    words.extend(merged.get("extra_keywords") or [])
    if appid is not None:
        per_app = merged.get("per_app_keywords") or {}
        words.extend(per_app.get(str(appid)) or [])
    return words


def match_fatal_keyword(text, cfg=None, appid=None):
    """レビュー本文に致命語が含まれれば、そのキーワードを返す。

    初期状態では無効（enabled の既定値は False）。config で明示的に
    有効化された場合だけ照合する。
    """
    merged = dict(DEFAULT_FATAL)
    merged.update(cfg or {})
    if not merged.get("enabled", False):
        return None
    return find_keyword_hit(text, resolve_fatal_keywords(cfg, appid))


def resolve_topic_dict(cfg=None, appid=None):
    """論点辞書の実効形（既定＋config の追加分）を返す。"""
    merged = dict(DEFAULT_TOPICS)
    merged.update(cfg or {})
    topics = {name: list(words) for name, words in DEFAULT_TOPICS["topics"].items()}
    for source in (merged.get("topics") or {}, merged.get("extra_keywords") or {}):
        for name, words in source.items():
            topics.setdefault(name, []).extend(words or [])
    if appid is not None:
        per_app = (merged.get("per_app_keywords") or {}).get(str(appid)) or {}
        for name, words in per_app.items():
            topics.setdefault(name, []).extend(words or [])
    return topics


def count_topics(reviews, topics):
    """レビュー（DB行の辞書）のリストを論点ごとに数える。

    1件のレビューは、論点のキーワードのどれかに一致すればその論点で1件と数える
    （同じ論点の語が複数一致しても1件）。{論点: {"total": n, "down": n}} を返す。
    """
    counts = {name: {"total": 0, "down": 0} for name in topics}
    for r in reviews:
        text = r.get("review_text") or ""
        if not text:
            continue
        for name, words in topics.items():
            if find_keyword_hit(text, words):
                counts[name]["total"] += 1
                if not r.get("voted_up"):
                    counts[name]["down"] += 1
    return counts


def build_topic_lines(reviews, cfg=None, appid=None):
    """ダイジェスト用の論点集計セクション（1行）。該当が無ければ空リスト。"""
    merged = dict(DEFAULT_TOPICS)
    merged.update(cfg or {})
    if not merged.get("enabled", True):
        return []
    counts = count_topics(reviews, resolve_topic_dict(cfg, appid))
    items = [(name, c) for name, c in counts.items() if c["total"] > 0]
    if not items:
        return []
    items.sort(key=lambda kv: (-kv[1]["total"], kv[0]))
    parts = [
        "{} {}件（低評価{}件）".format(name, c["total"], c["down"])
        for name, c in items
    ]
    return ["論点：{}".format("、".join(parts))]


def review_permalink(review):
    steamid = review.get("author_steamid") or ""
    appid = review.get("appid") or ""
    if steamid and appid:
        return "https://steamcommunity.com/profiles/{}/recommended/{}/".format(steamid, appid)
    return None


def raw_json_without_author_steamid(review):
    """生JSON保存用に、author.steamid を除いたコピーを JSON 文字列で返す。"""
    sanitized = copy.deepcopy(review)
    author = sanitized.get("author")
    if isinstance(author, dict):
        author.pop("steamid", None)
    return json.dumps(sanitized, ensure_ascii=False)


class ReviewStore:
    """レビュー履歴の SQLite ストア。"""

    def __init__(self, db_path):
        self.db_path = str(db_path)
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS reviews (
                appid TEXT NOT NULL,
                recommendationid TEXT NOT NULL,
                author_steamid TEXT,
                voted_up INTEGER NOT NULL,
                language TEXT,
                review_text TEXT,
                votes_up INTEGER NOT NULL DEFAULT 0,
                votes_funny INTEGER NOT NULL DEFAULT 0,
                playtime_forever INTEGER NOT NULL DEFAULT 0,
                timestamp_created INTEGER NOT NULL,
                first_seen_at INTEGER NOT NULL,
                PRIMARY KEY (appid, recommendationid)
            );
            CREATE INDEX IF NOT EXISTS idx_reviews_app_ts
                ON reviews (appid, timestamp_created);
            CREATE TABLE IF NOT EXISTS apps (
                appid TEXT PRIMARY KEY,
                name TEXT,
                updated_at INTEGER
            );
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT
            );
            CREATE TABLE IF NOT EXISTS events (
                appid TEXT NOT NULL,
                event_id TEXT NOT NULL,
                title TEXT,
                event_ts INTEGER NOT NULL,
                source TEXT NOT NULL DEFAULT 'feed',
                url TEXT,
                PRIMARY KEY (appid, event_id)
            );
            CREATE INDEX IF NOT EXISTS idx_events_app_ts
                ON events (appid, event_ts);
            CREATE TABLE IF NOT EXISTS player_counts (
                appid TEXT NOT NULL,
                ts INTEGER NOT NULL,
                players INTEGER NOT NULL,
                PRIMARY KEY (appid, ts)
            );
            CREATE TABLE IF NOT EXISTS snapshots (
                appid TEXT NOT NULL,
                ts INTEGER NOT NULL,
                total_reviews INTEGER,
                total_positive INTEGER,
                total_negative INTEGER,
                review_score_desc TEXT,
                player_count INTEGER,
                discount_percent INTEGER,
                PRIMARY KEY (appid, ts)
            );
            CREATE TABLE IF NOT EXISTS app_metadata (
                appid TEXT NOT NULL,
                ts INTEGER NOT NULL,
                info_json TEXT NOT NULL,
                PRIMARY KEY (appid, ts)
            );
            CREATE TABLE IF NOT EXISTS achievement_snapshots (
                appid TEXT NOT NULL,
                ts INTEGER NOT NULL,
                data_json TEXT NOT NULL,
                PRIMARY KEY (appid, ts)
            );
            CREATE TABLE IF NOT EXISTS chart_history (
                appid TEXT NOT NULL,
                taken_at INTEGER NOT NULL,
                rank INTEGER NOT NULL,
                PRIMARY KEY (taken_at, appid)
            );
            CREATE TABLE IF NOT EXISTS itchio_snapshots (
                game_id TEXT NOT NULL,
                ts INTEGER NOT NULL,
                title TEXT,
                views INTEGER,
                downloads INTEGER,
                purchases INTEGER,
                earnings_json TEXT,
                PRIMARY KEY (game_id, ts)
            );
            CREATE TABLE IF NOT EXISTS monthly_review_stats (
                appid TEXT NOT NULL,
                year_month TEXT NOT NULL,
                recommendations_up INTEGER NOT NULL DEFAULT 0,
                recommendations_down INTEGER NOT NULL DEFAULT 0,
                imported_at INTEGER,
                PRIMARY KEY (appid, year_month)
            );
            """
        )
        self._migrate_reviews_columns()
        self.conn.commit()

    # レビューオブジェクトの項目を落とさず保存するための追加列。
    # 既存DBには「無ければ足す」形で移行する（値は後から取得した分から埋まる）。
    _REVIEW_EXTRA_COLUMNS = {
        "weighted_vote_score": "REAL",
        "comment_count": "INTEGER NOT NULL DEFAULT 0",
        "timestamp_updated": "INTEGER NOT NULL DEFAULT 0",
        "playtime_at_review": "INTEGER NOT NULL DEFAULT 0",
        "playtime_last_two_weeks": "INTEGER NOT NULL DEFAULT 0",
        "steam_purchase": "INTEGER",
        "received_for_free": "INTEGER",
        "written_during_early_access": "INTEGER",
        "refunded": "INTEGER",
        "developer_response": "TEXT",
        "timestamp_dev_responded": "INTEGER NOT NULL DEFAULT 0",
        "author_num_games_owned": "INTEGER",
        "author_num_reviews": "INTEGER",
        "raw_json": "TEXT",
    }

    def _migrate_reviews_columns(self):
        existing = {
            row[1] for row in self.conn.execute("PRAGMA table_info(reviews)")
        }
        for col, decl in self._REVIEW_EXTRA_COLUMNS.items():
            if col not in existing:
                self.conn.execute(
                    "ALTER TABLE reviews ADD COLUMN {} {}".format(col, decl)
                )

    def close(self):
        self.conn.close()

    def upsert_reviews(self, appid, reviews, now=None):
        """レビューを保存する。新規に保存できた件数を返す（重複は内容の更新のみ）。

        GetAppReviews のレビューオブジェクトが返す項目は構造化フィールドに保存し、
        生JSONは author.steamid を除いたコピーを raw_json 列に残す
        （将来の仕様追加に備える）。フィールドが応答に無い場合は NULL / 0 で保存する。
        """
        now = int(now if now is not None else time.time())
        inserted = 0

        def bool_int(v):
            return None if v is None else (1 if v else 0)

        for r in reviews:
            rid = r.get("recommendationid")
            if not rid:
                continue
            exists = self.conn.execute(
                "SELECT 1 FROM reviews WHERE appid = ? AND recommendationid = ?",
                (str(appid), str(rid)),
            ).fetchone()
            if not exists:
                inserted += 1
            author = r.get("author", {}) or {}
            try:
                weighted = float(r.get("weighted_vote_score"))
            except (TypeError, ValueError):
                weighted = None
            self.conn.execute(
                """
                INSERT INTO reviews (
                    appid, recommendationid, author_steamid, voted_up, language,
                    review_text, votes_up, votes_funny, playtime_forever,
                    timestamp_created, first_seen_at,
                    weighted_vote_score, comment_count, timestamp_updated,
                    playtime_at_review, playtime_last_two_weeks,
                    steam_purchase, received_for_free,
                    written_during_early_access, refunded,
                    developer_response, timestamp_dev_responded,
                    author_num_games_owned, author_num_reviews, raw_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(appid, recommendationid) DO UPDATE SET
                    voted_up = excluded.voted_up,
                    votes_up = excluded.votes_up,
                    votes_funny = excluded.votes_funny,
                    review_text = excluded.review_text,
                    weighted_vote_score = excluded.weighted_vote_score,
                    comment_count = excluded.comment_count,
                    timestamp_updated = excluded.timestamp_updated,
                    playtime_forever = excluded.playtime_forever,
                    playtime_at_review = excluded.playtime_at_review,
                    playtime_last_two_weeks = excluded.playtime_last_two_weeks,
                    developer_response = excluded.developer_response,
                    timestamp_dev_responded = excluded.timestamp_dev_responded,
                    refunded = excluded.refunded,
                    raw_json = excluded.raw_json
                """,
                (
                    str(appid),
                    str(rid),
                    str(author.get("steamid", "") or ""),
                    1 if r.get("voted_up") else 0,
                    r.get("language", "") or "",
                    (r.get("review") or ""),
                    int(r.get("votes_up", 0) or 0),
                    int(r.get("votes_funny", 0) or 0),
                    int(author.get("playtime_forever", 0) or 0),
                    int(r.get("timestamp_created", 0) or 0),
                    now,
                    weighted,
                    int(r.get("comment_count", 0) or 0),
                    int(r.get("timestamp_updated", 0) or 0),
                    int(author.get("playtime_at_review", 0) or 0),
                    int(author.get("playtime_last_two_weeks", 0) or 0),
                    bool_int(r.get("steam_purchase")),
                    bool_int(r.get("received_for_free")),
                    bool_int(r.get("written_during_early_access")),
                    bool_int(r.get("refunded")),
                    r.get("developer_response"),
                    int(r.get("timestamp_dev_responded", 0) or 0),
                    author.get("num_games_owned"),
                    author.get("num_reviews"),
                    raw_json_without_author_steamid(r),
                ),
            )
        self.conn.commit()
        return inserted

    def record_snapshot(self, appid, ts=None, total_reviews=None, total_positive=None,
                        total_negative=None, review_score_desc=None,
                        player_count=None, discount_percent=None):
        """チェック時点のスナップショット（公式集計・同時プレイヤー数・割引率）を記録する。

        取れた項目だけ渡す。時系列データは後からさかのぼって取れないため、
        集計に使わなくても保存しておく。
        """
        ts = int(ts if ts is not None else time.time())
        self.conn.execute(
            """
            INSERT OR REPLACE INTO snapshots (
                appid, ts, total_reviews, total_positive, total_negative,
                review_score_desc, player_count, discount_percent
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(appid), ts, total_reviews, total_positive, total_negative,
                review_score_desc, player_count, discount_percent,
            ),
        )
        self.conn.commit()

    def latest_snapshot(self, appid):
        row = self.conn.execute(
            """
            SELECT * FROM snapshots WHERE appid = ?
            ORDER BY ts DESC LIMIT 1
            """,
            (str(appid),),
        ).fetchone()
        return dict(row) if row else None

    def record_chart(self, appids, ts=None):
        """公式チャートの順位（順序つき appid 配列）を1世代分として記録する。"""
        ts = int(ts if ts is not None else time.time())
        self.conn.executemany(
            "INSERT OR REPLACE INTO chart_history (appid, taken_at, rank)"
            " VALUES (?, ?, ?)",
            [(str(a), ts, i + 1) for i, a in enumerate(appids)],
        )
        self.conn.commit()

    def chart_generations(self):
        rows = self.conn.execute(
            "SELECT DISTINCT taken_at FROM chart_history ORDER BY taken_at DESC"
        ).fetchall()
        return [int(r[0]) for r in rows]

    def chart_at(self, taken_at):
        rows = self.conn.execute(
            "SELECT appid, rank FROM chart_history WHERE taken_at = ?"
            " ORDER BY rank",
            (int(taken_at),),
        ).fetchall()
        return {str(r[0]): int(r[1]) for r in rows}

    def record_itchio_snapshot(self, game_id, title, views, downloads, purchases, earnings_json=None, ts=None):
        """itch.io の自タイトルの累計カウンタを1回分として記録する。"""
        ts = int(ts if ts is not None else time.time())
        self.conn.execute(
            "INSERT OR REPLACE INTO itchio_snapshots"
            " (game_id, ts, title, views, downloads, purchases, earnings_json)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (str(game_id), ts, title, views, downloads, purchases, earnings_json),
        )
        self.conn.commit()

    def iter_itchio_snapshots(self, game_id):
        rows = self.conn.execute(
            "SELECT * FROM itchio_snapshots WHERE game_id = ? ORDER BY ts ASC",
            (str(game_id),),
        ).fetchall()
        return [dict(row) for row in rows]

    def itchio_game_ids(self):
        rows = self.conn.execute(
            "SELECT DISTINCT game_id FROM itchio_snapshots ORDER BY game_id"
        ).fetchall()
        return [row[0] for row in rows]

    def snapshot_appids(self):
        rows = self.conn.execute(
            "SELECT DISTINCT appid FROM snapshots ORDER BY appid"
        ).fetchall()
        return [row[0] for row in rows]

    def iter_snapshots(self, appid):
        rows = self.conn.execute(
            "SELECT * FROM snapshots WHERE appid = ? ORDER BY ts ASC",
            (str(appid),),
        ).fetchall()
        return [dict(row) for row in rows]

    def record_app_metadata_if_changed(self, appid, info, ts=None):
        """アプリ基本情報を、変更があったときだけ履歴に残す。残したら True。"""
        ts = int(ts if ts is not None else time.time())
        payload = json.dumps(info, ensure_ascii=False, sort_keys=True)
        row = self.conn.execute(
            """
            SELECT info_json FROM app_metadata WHERE appid = ?
            ORDER BY ts DESC LIMIT 1
            """,
            (str(appid),),
        ).fetchone()
        if row and row["info_json"] == payload:
            return False
        self.conn.execute(
            "INSERT INTO app_metadata (appid, ts, info_json) VALUES (?, ?, ?)",
            (str(appid), ts, payload),
        )
        self.conn.commit()
        return True

    def record_achievement_snapshot(self, appid, achievements, ts=None):
        """実績の全体達成率のスナップショットを保存する。"""
        ts = int(ts if ts is not None else time.time())
        self.conn.execute(
            """
            INSERT OR REPLACE INTO achievement_snapshots (appid, ts, data_json)
            VALUES (?, ?, ?)
            """,
            (str(appid), ts, json.dumps(achievements, ensure_ascii=False)),
        )
        self.conn.commit()

    def count_reviews(self, appid):
        row = self.conn.execute(
            "SELECT COUNT(*) AS c FROM reviews WHERE appid = ?", (str(appid),)
        ).fetchone()
        return row["c"]

    def upsert_monthly_stats(self, appid, monthly, now=None):
        """月次集計（{"YYYY-MM": {"up": n, "down": n}}）を保存する。

        主キーは appid × 年月のため、再取り込みしても重複しない（値は上書き）。
        保存した月数を返す。
        """
        now = int(now if now is not None else time.time())
        saved = 0
        for year_month, counts in (monthly or {}).items():
            self.conn.execute(
                """
                INSERT OR REPLACE INTO monthly_review_stats (
                    appid, year_month, recommendations_up, recommendations_down,
                    imported_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    str(appid), str(year_month),
                    int(counts.get("up", 0) or 0),
                    int(counts.get("down", 0) or 0),
                    now,
                ),
            )
            saved += 1
        self.conn.commit()
        return saved

    def monthly_stats(self, appid, limit=12):
        """直近 limit か月分の月次集計を、古い月から新しい月の順で返す。"""
        rows = self.conn.execute(
            """
            SELECT year_month, recommendations_up, recommendations_down
            FROM monthly_review_stats WHERE appid = ?
            ORDER BY year_month DESC LIMIT ?
            """,
            (str(appid), int(limit)),
        ).fetchall()
        return [
            {
                "year_month": r["year_month"],
                "up": r["recommendations_up"],
                "down": r["recommendations_down"],
            }
            for r in reversed(rows)
        ]

    def count_monthly_stats(self, appid):
        row = self.conn.execute(
            "SELECT COUNT(*) AS c FROM monthly_review_stats WHERE appid = ?",
            (str(appid),),
        ).fetchone()
        return row["c"]

    def set_app_name(self, appid, name):
        if not name:
            return
        self.conn.execute(
            """
            INSERT INTO apps (appid, name, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(appid) DO UPDATE SET name = excluded.name, updated_at = excluded.updated_at
            """,
            (str(appid), name, int(time.time())),
        )
        self.conn.commit()

    def get_app_name(self, appid):
        row = self.conn.execute(
            "SELECT name FROM apps WHERE appid = ?", (str(appid),)
        ).fetchone()
        return row["name"] if row else None

    def reviews_between(self, appid, start_ts, end_ts):
        """[start_ts, end_ts) のレビューを新しい順に返す。"""
        rows = self.conn.execute(
            """
            SELECT * FROM reviews
            WHERE appid = ? AND timestamp_created >= ? AND timestamp_created < ?
            ORDER BY timestamp_created DESC
            """,
            (str(appid), int(start_ts), int(end_ts)),
        ).fetchall()
        return [dict(r) for r in rows]

    def all_reviews(self, appid):
        """そのタイトルの全レビューを、投稿日時の古い順に返す（CSV書き出し用）。"""
        rows = self.conn.execute(
            """
            SELECT * FROM reviews
            WHERE appid = ?
            ORDER BY timestamp_created ASC, recommendationid ASC
            """,
            (str(appid),),
        ).fetchall()
        return [dict(r) for r in rows]

    def review_appids(self):
        """レビューが1件以上ある App ID の一覧を返す。"""
        rows = self.conn.execute(
            "SELECT DISTINCT appid FROM reviews ORDER BY appid"
        ).fetchall()
        return [r["appid"] for r in rows]

    def get_meta(self, key):
        row = self.conn.execute(
            "SELECT value FROM meta WHERE key = ?", (key,)
        ).fetchone()
        return row["value"] if row else None

    def set_meta(self, key, value):
        self.conn.execute(
            """
            INSERT INTO meta (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, str(value)),
        )
        self.conn.commit()

    def upsert_event(self, appid, event_id, title, event_ts, source="feed", url=None):
        """イベントを保存する（同じ appid × event_id は上書き）。"""
        self.conn.execute(
            """
            INSERT INTO events (appid, event_id, title, event_ts, source, url)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(appid, event_id) DO UPDATE SET
                title = excluded.title,
                event_ts = excluded.event_ts,
                source = excluded.source,
                url = excluded.url
            """,
            (str(appid), str(event_id), title or "", int(event_ts), source, url or ""),
        )
        self.conn.commit()

    def list_events(self, appid):
        """イベントを新しい順に返す。"""
        rows = self.conn.execute(
            """
            SELECT * FROM events WHERE appid = ?
            ORDER BY event_ts DESC
            """,
            (str(appid),),
        ).fetchall()
        return [dict(r) for r in rows]

    def latest_event(self, appid, at_or_before=None):
        """指定時刻以前で最も新しいイベントを返す。無ければ None。"""
        if at_or_before is None:
            rows = self.list_events(appid)
            return rows[0] if rows else None
        row = self.conn.execute(
            """
            SELECT * FROM events WHERE appid = ? AND event_ts <= ?
            ORDER BY event_ts DESC LIMIT 1
            """,
            (str(appid), int(at_or_before)),
        ).fetchone()
        return dict(row) if row else None

    def delete_event(self, appid, event_id):
        """イベントを削除する。削除できたら True。"""
        cur = self.conn.execute(
            "DELETE FROM events WHERE appid = ? AND event_id = ?",
            (str(appid), str(event_id)),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def record_player_count(self, appid, players, ts=None):
        """同時プレイヤー数の観測を1点記録する（取得した時点の点として貯める）。"""
        ts = int(ts if ts is not None else time.time())
        self.conn.execute(
            """
            INSERT OR REPLACE INTO player_counts (appid, ts, players)
            VALUES (?, ?, ?)
            """,
            (str(appid), ts, int(players)),
        )
        self.conn.commit()

    def player_count_stats(self, appid, start_ts, end_ts):
        """[start_ts, end_ts) の同時プレイヤー数の観測点の集計。無ければ None。"""
        row = self.conn.execute(
            """
            SELECT COUNT(*) AS c, AVG(players) AS a, MAX(players) AS m
            FROM player_counts
            WHERE appid = ? AND ts >= ? AND ts < ?
            """,
            (str(appid), int(start_ts), int(end_ts)),
        ).fetchone()
        if not row or not row["c"]:
            return None
        return {"count": row["c"], "avg": row["a"], "max": row["m"]}


def window_stats(reviews):
    """レビューのリストから集計値を返す。"""
    total = len(reviews)
    up = sum(1 for r in reviews if r["voted_up"])
    down = total - up
    languages = Counter(r["language"] or "" for r in reviews)
    top = sorted(
        reviews,
        key=lambda r: (int(r.get("votes_up", 0) or 0), int(r.get("timestamp_created", 0) or 0)),
        reverse=True,
    )
    return {
        "total": total,
        "up": up,
        "down": down,
        "up_ratio": (up / total) if total else None,
        "languages": languages,
        "neg_languages": Counter(
            r["language"] or "" for r in reviews if not r["voted_up"]
        ),
        "top_reviews": top,
    }


def _excerpt(text, limit=80):
    # 通知の抜粋は全角80字まで（DESIGN.md N-3）。省略記号を含めて limit 字に収める
    t = (text or "").strip().replace("\n", " ")
    if len(t) > limit:
        t = t[:limit - 1] + "…"
    return t


def _fmt_date(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone().strftime("%m/%d")


def _digest_conclusion(cur, prev):
    """集計から結論の1文を作る（ルールベース。AI不使用）。"""
    if cur["total"] == 0:
        return "今週は新しいレビューがありませんでした"
    ratio = cur["up_ratio"]
    prev_ratio = prev["up_ratio"]
    if ratio < 0.5:
        return "低評価が目立っています（おすすめ率 {:.0f}%）".format(ratio * 100)
    if prev_ratio is not None and ratio <= prev_ratio - 0.15:
        return "おすすめ率が前週より下がっています（{:.0f}% → {:.0f}%）".format(
            prev_ratio * 100, ratio * 100
        )
    if ratio >= 0.8:
        return "好調です（おすすめ率 {:.0f}%）".format(ratio * 100)
    return "概ね安定しています（おすすめ率 {:.0f}%）".format(ratio * 100)



def build_weekly_changes_lines(store, appid, now=None, days=7, config=None):
    """週次ダイジェスト用の「今週の変化」の行を返す（v3.0 第2段）。

    分析ページの 05 と同じ集計（weekly_changes）から作るため、画面と
    通知で数字が食い違わない。このタイトルの変化と、itch.io の自分の
    タイトルの変化を対象にする。出せる変化が無ければ空。
    設定 analytics.digest.weekly_changes が false のときだけ止まる
    （初期状態は有効）。1節の行数の上限は10行（設計値）。超えた分は
    「ほか N 件」として数だけ出す。
    """
    appid = canonical_app_id(appid)
    analytics_cfg = (config or {}).get("analytics", {}) or {}
    digest_cfg = analytics_cfg.get("digest", {}) or {}
    if digest_cfg.get("weekly_changes", True) is False:
        return []
    market_ids = [
        str(a) for a in ((config or {}).get("market") or {}).get("app_ids", [])
    ]
    changes = weekly_changes(store, [str(appid)], market_ids, now=now, days=days, config=config)
    items = []
    for t in changes["titles"]:
        for ev in t["events"]:
            when = _fmt_date(ev["ts"])
            kind = {"feed": "公式発表", "sale": "セール", "manual": "手動登録"}.get(
                ev["source"], "出来事"
            )
            items.append("{}：{}「{}」".format(when, kind, ev["title"]))
        if t["reviews_new"]:
            items.append(
                "新しいレビュー {} 件（うち低評価 {} 件）".format(
                    t["reviews_new"], t["reviews_down"]
                )
            )
        if t["total_delta"] is not None:
            rate_txt = ""
            if t["rate_base"] is not None and t["rate_now"] is not None:
                rate_txt = "、好評率 {:.0f}% → {:.0f}%".format(
                    t["rate_base"] * 100, t["rate_now"] * 100
                )
            items.append("レビュー総数 {:+} 件{}".format(t["total_delta"], rate_txt))
        if t["discount_now"] is not None:
            items.append(
                "割引率 {}% → {}%".format(t["discount_base"], t["discount_now"])
            )
    for m in changes["market"]:
        if str(m.get("appid")) != str(appid):
            continue
        bits = []
        if m["rank_delta"] is not None:
            if m["rank_delta"] > 0:
                bits.append("順位 ▲{}（現在 {} 位）".format(m["rank_delta"], m["rank_now"]))
            elif m["rank_delta"] < 0:
                bits.append("順位 ▼{}（現在 {} 位）".format(-m["rank_delta"], m["rank_now"]))
            else:
                bits.append("順位 →（現在 {} 位）".format(m["rank_now"]))
        if m["total_delta"] is not None:
            bits.append("レビュー総数 {:+} 件".format(m["total_delta"]))
        if bits:
            items.append("市場：{}".format("、".join(bits)))
    for g in changes["itchio"]:
        bits = []
        if g["views_delta"] is not None:
            bits.append("閲覧 {:+}".format(g["views_delta"]))
        if g["downloads_delta"] is not None:
            bits.append("ダウンロード {:+}".format(g["downloads_delta"]))
        if g["purchases_delta"] is not None:
            bits.append("購入 {:+}".format(g["purchases_delta"]))
        if bits:
            items.append("itch.io「{}」：{}".format(g["title"], "、".join(bits)))
    if not items:
        return []
    limit = 10
    lines = ["▼ 今週の変化"]
    for item in items[:limit]:
        lines.append("・{}".format(item))
    if len(items) > limit:
        lines.append("・ほか {} 件の変化があります".format(len(items) - limit))
    return lines


def build_digest_text(store, appid, app_name, now=None, days=7, config=None):
    """週次ダイジェストのテキストを生成する。"""
    appid = canonical_app_id(appid)
    now = int(now if now is not None else time.time())
    cur_start = now - days * DAY
    prev_start = now - 2 * days * DAY
    cur_reviews = store.reviews_between(appid, cur_start, now)
    cur = window_stats(cur_reviews)
    prev = window_stats(store.reviews_between(appid, prev_start, cur_start))
    name = app_name or store.get_app_name(appid) or "App {}".format(appid)
    analytics_cfg = (config or {}).get("analytics", {}) or {}

    lines = []
    lines.append(
        "📊【週次ダイジェスト】{}（{}〜{}）".format(name, _fmt_date(cur_start), _fmt_date(now - 1))
    )
    lines.append("結論：{}".format(_digest_conclusion(cur, prev)))
    if cur["total"] == 0:
        lines.extend(
            build_player_lines(
                store, appid, now=now, days=days, cfg=analytics_cfg.get("players")
            )
        )
        lines.extend(
            build_longterm_lines(store, appid, cfg=analytics_cfg.get("histogram"))
        )
        lines.extend(
            build_event_comparison_lines(
                store, appid, now=now, days=days, cfg=analytics_cfg.get("events")
            )
        )
        lines.extend(
            build_weekly_changes_lines(store, appid, now=now, days=days, config=config)
        )
        lines.append("https://store.steampowered.com/app/{}/".format(appid))
        return "\n".join(lines)

    prev_ratio_txt = (
        "{:.0f}%".format(prev["up_ratio"] * 100) if prev["up_ratio"] is not None else "—"
    )
    lines.append(
        "今週：{}件（前週 {}件）｜👍 {} / 👎 {}｜おすすめ率 {:.0f}%（前週 {}）".format(
            cur["total"], prev["total"], cur["up"], cur["down"], cur["up_ratio"] * 100, prev_ratio_txt
        )
    )
    lang_parts = [
        "{} {}件".format(language_name(code), n)
        for code, n in cur["languages"].most_common(3)
    ]
    rest = sum(n for _, n in cur["languages"].most_common()[3:])
    if rest:
        lang_parts.append("その他 {}件".format(rest))
    lines.append("言語：{}".format("、".join(lang_parts)))
    # 論点キーワード集計（軽い版：辞書一致ベース、AI不使用）
    lines.extend(
        build_topic_lines(cur_reviews, cfg=analytics_cfg.get("topics"), appid=appid)
    )
    # 同時プレイヤー数（記録がある期間だけ）
    lines.extend(
        build_player_lines(
            store, appid, now=now, days=days, cfg=analytics_cfg.get("players")
        )
    )
    # 長期の傾向（月次集計を取り込んだタイトルだけ）
    lines.extend(
        build_longterm_lines(store, appid, cfg=analytics_cfg.get("histogram"))
    )

    top = [r for r in cur["top_reviews"] if int(r.get("votes_up", 0) or 0) > 0][:3]
    if top:
        lines.append("▼ 参考になったレビュー")
        for i, r in enumerate(top, 1):
            verdict = "👍" if r["voted_up"] else "👎"
            playtime_h = int(r.get("playtime_forever", 0) or 0) / 60.0
            lines.append(
                "{}. {}｜{:.0f}時間｜参考になった {}件".format(
                    i, verdict, playtime_h, int(r.get("votes_up", 0) or 0)
                )
            )
            lines.append("「{}」".format(_excerpt(r["review_text"])))
            link = review_permalink(r)
            if link:
                lines.append(link)
    # イベント前後の比較（イベントがあるタイトルだけ）
    events_cfg = ((config or {}).get("analytics", {}) or {}).get("events")
    lines.extend(
        build_event_comparison_lines(store, appid, now=now, days=days, cfg=events_cfg)
    )
    lines.extend(
        build_weekly_changes_lines(store, appid, now=now, days=days, config=config)
    )
    lines.append("https://store.steampowered.com/app/{}/".format(appid))
    return "\n".join(lines)


def cross_title_summary(store, app_ids, now=None, days=30, config=None):
    """分析画面用：タイトル横断の集計を返す。

    期間（days=None で全期間）について、タイトルごとにレビュー件数・低評価
    件数・低評価率と、低評価の中で多い論点（上位3つ、前の同じ長さの期間より
    増えたかどうかの印つき）を返す。論点の数え方は週次ダイジェストと
    同じ部品（resolve_topic_dict／count_topics）を使う。
    """
    now = int(now if now is not None else time.time())
    analytics_cfg = (config or {}).get("analytics", {}) or {}
    topics_cfg = analytics_cfg.get("topics")
    app_ids = [canonical_app_id(a) for a in app_ids]
    rows = []
    for appid in app_ids:
        if days:
            cur_reviews = store.reviews_between(appid, now - days * DAY, now)
            prev_reviews = store.reviews_between(
                appid, now - 2 * days * DAY, now - days * DAY
            )
        else:
            cur_reviews = store.reviews_between(appid, 0, now)
            prev_reviews = []
        stats = window_stats(cur_reviews)
        topics = resolve_topic_dict(topics_cfg, appid=appid)
        counts = count_topics(cur_reviews, topics)
        prev_counts = count_topics(prev_reviews, topics) if prev_reviews else {}
        top = sorted(
            (
                {
                    "name": name,
                    "down": c["down"],
                    "rose": bool(days)
                    and c["down"] > (prev_counts.get(name) or {}).get("down", 0),
                }
                for name, c in counts.items()
                if c["down"] > 0
            ),
            key=lambda t: (-t["down"], t["name"]),
        )[:3]
        rows.append(
            {
                "appid": appid,
                "name": store.get_app_name(appid) or "App {}".format(appid),
                "total": stats["total"],
                "down": stats["down"],
                "down_ratio": (stats["down"] / stats["total"])
                if stats["total"]
                else None,
                "top_topics": top,
            }
        )
    return rows


def snapshot_series(store, appid):
    """分析画面の推移表示用：スナップショットを記録日時の古い順に返す。

    各要素は ts／total_reviews／up_ratio（好評率、総数が無いときは None）／
    player_count／discount_percent。記録が無い項目は None のまま返す。
    """
    appid = canonical_app_id(appid)
    out = []
    for snap in store.iter_snapshots(appid):
        total = snap.get("total_reviews")
        positive = snap.get("total_positive")
        out.append(
            {
                "ts": snap.get("ts"),
                "total_reviews": total,
                "up_ratio": (positive / total)
                if (total and positive is not None)
                else None,
                "player_count": snap.get("player_count"),
                "discount_percent": snap.get("discount_percent"),
            }
        )
    return out


def event_comparison(store, appid, event_id=None, now=None, days=7, config=None):
    """分析画面用：イベント前後の比較を返す。

    event_id が指定されればそのイベント、無ければ現在時刻以前で最も新しい
    イベントを境に、前 days 日と後 days 日（後は現在時刻まで）を比べる。
    返すのは、イベント情報、前後の件数・好評・低評価・好評率、低評価の
    論点の内訳（前後の件数）、後ろの期間がまだそろっていないかどうか。
    イベントが無ければ None。
    """
    appid = canonical_app_id(appid)
    now = int(now if now is not None else time.time())
    event = None
    if event_id is not None:
        for candidate in store.list_events(appid):
            if candidate.get("event_id") == event_id:
                event = candidate
                break
    if event is None:
        event = store.latest_event(appid, at_or_before=now)
    if event is None:
        return None
    ets = int(event["event_ts"])
    span = int(days) * DAY
    before_reviews = store.reviews_between(appid, ets - span, ets)
    after_end = min(ets + span, now)
    after_reviews = store.reviews_between(appid, ets, after_end)
    before = window_stats(before_reviews)
    after = window_stats(after_reviews)
    analytics_cfg = (config or {}).get("analytics", {}) or {}
    topics = resolve_topic_dict(analytics_cfg.get("topics"), appid=appid)
    before_counts = count_topics(before_reviews, topics)
    after_counts = count_topics(after_reviews, topics)
    topic_rows = sorted(
        (
            {
                "name": name,
                "before_down": before_counts[name]["down"],
                "after_down": after_counts[name]["down"],
            }
            for name in topics
            if before_counts[name]["down"] or after_counts[name]["down"]
        ),
        key=lambda t: (-(t["after_down"] - t["before_down"]), t["name"]),
    )

    def pack(stats):
        return {
            "total": stats["total"],
            "up": stats["up"],
            "down": stats["down"],
            "up_ratio": stats["up_ratio"],
        }

    return {
        "event": {
            "event_id": event.get("event_id"),
            "title": event.get("title") or "",
            "event_ts": ets,
        },
        "days": int(days),
        "partial": ets + span > now,
        "before": pack(before),
        "after": pack(after),
        "topics": topic_rows,
    }


def surge_hold_reason(store, appid, cfg=None, now=None):
    """急増判定を保留している理由を返す（保留でなければ None）。

    ベースライン期間（直近の窓を含まない過去 baseline_days 日）のうち、
    実際にレビュー記録がある期間の割合が baseline_min_coverage に満たない
    間は「accumulating」（蓄積中）として判定を保留する。記録がある期間は、
    ベースライン内の最古のレビューの投稿時刻から窓の終わりまでで測る。
    """
    cfg = {**DEFAULT_SURGE, **(cfg or {})}
    normalized = normalize_app_id(appid)
    if normalized is not None:
        appid = normalized
    now = int(now if now is not None else time.time())
    recent_start = now - int(cfg["recent_hours"]) * 3600
    baseline_start = recent_start - int(cfg["baseline_days"]) * DAY
    baseline = store.reviews_between(appid, baseline_start, recent_start)
    if not baseline:
        return "accumulating"
    oldest = min(int(r.get("timestamp_created", 0) or 0) for r in baseline)
    span = int(cfg["baseline_days"]) * DAY
    coverage = (recent_start - oldest) / span if span else 0.0
    if coverage < float(cfg["baseline_min_coverage"]):
        return "accumulating"
    return None


def evaluate_surge(store, appid, cfg=None, now=None, topics_cfg=None):
    """急増判定。アラートすべきなら根拠の辞書を、そうでなければ None を返す。

    判定式（すべて満たしたときだけアラート）:
      recent_total >= min_recent_reviews
      recent_neg   >= min_recent_negatives
      recent_neg_ratio >= baseline_neg_ratio + ratio_delta
      recent_neg_ratio >= ratio_floor
      topic_concentration >= topic_concentration_min（裏づけ条件。0で無効）
    ベースラインは直近の窓を含まない過去 baseline_days 日。
    ベースラインのレビューが0件なら「データ不足」として判定しない。
    ベースラインの記録が浅い間は判定を保留する（surge_hold_reason）。
    裏づけ条件の集中度は、直近の窓の低評価を論点辞書で数え、最大の論点の
    低評価件数が低評価全体に占める割合で測る（週次ダイジェストと同じ部品）。
    """
    cfg = {**DEFAULT_SURGE, **(cfg or {})}
    normalized = normalize_app_id(appid)
    if normalized is not None:
        appid = normalized
    now = int(now if now is not None else time.time())
    recent_start = now - int(cfg["recent_hours"]) * 3600
    baseline_start = recent_start - int(cfg["baseline_days"]) * DAY

    recent = store.reviews_between(appid, recent_start, now)
    baseline = store.reviews_between(appid, baseline_start, recent_start)
    if not baseline:
        return None
    if surge_hold_reason(store, appid, cfg, now=now) is not None:
        return None
    r = window_stats(recent)
    b = window_stats(baseline)
    if r["total"] == 0:
        return None
    recent_neg_ratio = r["down"] / r["total"]
    baseline_neg_ratio = b["down"] / b["total"]
    # 裏づけ条件：低評価の論点の集中度。判定条件として使っていない設定
    # （topic_concentration_min=0）でも、通知文へ根拠の内訳として併記する
    # ため常に測る。論点に1件も当たらなければ top_topic は None のままに
    # なり、通知文にも集中度の行は出ない（従来の安全な挙動を保つ）。
    concentration = None
    top_topic = None
    top_topic_down = 0
    min_concentration = float(cfg["topic_concentration_min"])
    topics = resolve_topic_dict(topics_cfg, appid)
    counts = count_topics(recent, topics)
    for name, c in counts.items():
        if c["down"] > top_topic_down:
            top_topic_down = c["down"]
            top_topic = name
    if top_topic is not None:
        concentration = (top_topic_down / r["down"]) if r["down"] else 0.0
    if (
        r["total"] >= int(cfg["min_recent_reviews"])
        and r["down"] >= int(cfg["min_recent_negatives"])
        and recent_neg_ratio >= baseline_neg_ratio + float(cfg["ratio_delta"])
        and recent_neg_ratio >= float(cfg["ratio_floor"])
        and (min_concentration <= 0 or (concentration or 0.0) >= min_concentration)
    ):
        return {
            "recent": r,
            "baseline": b,
            "recent_neg_ratio": recent_neg_ratio,
            "baseline_neg_ratio": baseline_neg_ratio,
            "recent_start": recent_start,
            "cfg": cfg,
            "topic_concentration": concentration,
            "top_topic": top_topic,
            "top_topic_down": top_topic_down,
        }
    return None


def format_surge_text(appid, app_name, result):
    r = result["recent"]
    cfg = result["cfg"]
    name = app_name or "App {}".format(appid)
    lines = []
    lines.append("🚨【低評価の急増】{}".format(name))
    lines.append(
        "結論：直近{}時間で低評価が増えています（👎 {}件／全{}件 = {:.0f}%）".format(
            cfg["recent_hours"], r["down"], r["total"], result["recent_neg_ratio"] * 100
        )
    )
    lines.append(
        "平常時：過去{}日の低評価率は {:.0f}%（{}件中 {}件）".format(
            cfg["baseline_days"],
            result["baseline_neg_ratio"] * 100,
            result["baseline"]["total"],
            result["baseline"]["down"],
        )
    )
    if result.get("topic_concentration") is not None and result.get("top_topic"):
        lines.append(
            "低評価の集中：論点「{}」が低評価{}件中{}件（{:.0f}%）".format(
                result["top_topic"],
                r["down"],
                result["top_topic_down"],
                result["topic_concentration"] * 100,
            )
        )
    # 言語別の増加内訳（低評価のみ。平常時の同言語の件数を窓の長さで割り付けた期待値との差）
    scale = (
        cfg["recent_hours"] / (cfg["baseline_days"] * 24.0)
        if cfg["baseline_days"] else 0.0
    )
    deltas = []
    lang_codes = set(result["recent"]["neg_languages"]) | set(
        result["baseline"]["neg_languages"]
    )
    for code in lang_codes:
        delta = result["recent"]["neg_languages"].get(code, 0) - (
            result["baseline"]["neg_languages"].get(code, 0) * scale
        )
        if delta >= 1:
            deltas.append((code, delta))
    deltas.sort(key=lambda kv: -kv[1])
    if deltas:
        parts = [
            "{} +{}".format(language_name(code), int(round(delta)))
            for code, delta in deltas[:3]
        ]
        lines.append("言語別の増加（低評価）：{}".format("、".join(parts)))
    negatives = [x for x in r["top_reviews"] if not x["voted_up"]]
    negatives.sort(key=lambda x: int(x.get("timestamp_created", 0) or 0), reverse=True)
    if negatives:
        lines.append("▼ 直近の低評価レビュー")
        for x in negatives[:3]:
            playtime_h = int(x.get("playtime_forever", 0) or 0) / 60.0
            lines.append(
                "・{:.0f}時間｜「{}」".format(playtime_h, _excerpt(x["review_text"], 80))
            )
            link = review_permalink(x)
            if link:
                lines.append("  {}".format(link))
    lines.append("https://store.steampowered.com/app/{}/".format(appid))
    return "\n".join(lines)


def evaluate_and_alert(store, config, appid, app_name, notify, now=None):
    """急増を判定し、アラートすべきなら notify する。送ったら True。

    クールダウン中は送らない（最終アラート時刻を meta に保存する）。
    通知ツール（steam_review_notifier.check_once）から呼ばれる。
    """
    now = int(now if now is not None else time.time())
    normalized = normalize_app_id(appid)
    if normalized is not None:
        appid = normalized
    analytics_cfg = config.get("analytics", {}) or {}
    cfg = {**DEFAULT_SURGE, **(analytics_cfg.get("surge", {}) or {})}
    key = "surge_last_alert:{}".format(appid)
    last = store.get_meta(key)
    if last is not None:
        try:
            if now - int(last) < int(cfg["cooldown_hours"]) * 3600:
                return False
        except ValueError:
            pass
    result = evaluate_surge(
        store, appid, cfg, now=now, topics_cfg=analytics_cfg.get("topics")
    )
    if result is None:
        return False
    name = app_name or store.get_app_name(appid) or "App {}".format(appid)
    notify(format_surge_text(appid, name, result))
    store.set_meta(key, now)
    return True


def open_store(config, config_dir):
    analytics_cfg = config.get("analytics", {}) or {}
    db_file = analytics_cfg.get("db_file", "reviews.db")
    return ReviewStore(Path(config_dir) / db_file)


# CSV書き出しの列（見出しは Excel でそのまま読める日本語にする）。
# 生JSON（raw_json）と投稿者の SteamID そのものは含めない（分析には不要で、
# レビューへのリンクはレビューURL列で足りる）。
CSV_COLUMNS = [
    "App ID", "タイトル", "レビューID", "投稿日時", "取得日時", "更新日時",
    "評価", "言語", "役に立った数", "おもしろい数", "重要度スコア",
    "コメント数", "プレイ時間（レビュー時点・分）", "プレイ時間（累計・分）",
    "プレイ時間（直近2週間・分）", "Steam購入", "無料受領",
    "早期アクセス中の投稿", "返金済み", "開発者返信日時",
    "投稿者の所有ゲーム数", "投稿者のレビュー数", "レビュー本文", "レビューURL",
]


def _fmt_ts_full(ts):
    """UNIX時刻を「YYYY-MM-DD HH:MM:SS」（ローカル時刻）にする。0/None は空欄。"""
    if not ts:
        return ""
    return datetime.fromtimestamp(
        int(ts), tz=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")


def _csv_cell(value):
    return "" if value is None else value


def export_reviews_csv(store, output_path, app_ids=None):
    """蓄積したレビュー履歴を CSV に書き出し、書き出した件数を返す。

    文字コードは UTF-8（BOM付き）で、Excel でそのまま開いても文字化けしない。
    app_ids が None の場合は、レビューが保存されている全タイトルが対象。
    並びはタイトルごと・投稿日時の古い順。
    """
    if app_ids is None:
        app_ids = store.review_appids()
    else:
        app_ids = [canonical_app_id(a) for a in app_ids]
    count = 0
    with open(output_path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(CSV_COLUMNS)
        for row in _csv_data_rows(store, app_ids):
            writer.writerow(row)
            count += 1
    return count


SNAPSHOT_CSV_COLUMNS = [
    "App ID", "記録日時", "レビュー総数", "好評数", "不評数",
    "評価ラベル", "同時プレイヤー数", "割引率（%）",
]


def export_snapshots_csv(store, output_path, app_ids=None):
    """記録したスナップショットの時系列を CSV に書き出し、書き出した件数を返す。

    文字コードは UTF-8（BOM付き）で、Excel でそのまま開いても文字化けしない。
    app_ids が None の場合は、スナップショットが記録されている全タイトルが対象。
    並びはタイトルごと・記録日時の古い順。記録されなかった項目は空欄にする。
    """
    if app_ids is None:
        app_ids = store.snapshot_appids()
    else:
        app_ids = [canonical_app_id(a) for a in app_ids]
    count = 0
    with open(output_path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(SNAPSHOT_CSV_COLUMNS)
        for appid in app_ids:
            for snap in store.iter_snapshots(appid):
                writer.writerow([
                    snap.get("appid"),
                    _fmt_ts_full(snap["ts"]),
                    snap.get("total_reviews"),
                    snap.get("total_positive"),
                    snap.get("total_negative"),
                    snap.get("review_score_desc"),
                    snap.get("player_count"),
                    snap.get("discount_percent"),
                ])
                count += 1
    return count


def _csv_data_rows(store, app_ids):
    """CSV のデータ行を順に返す（見出しは含まない）。書き出し先の違いを吸収する。"""
    for appid in app_ids:
        appid = canonical_app_id(appid)
        app_name = store.get_app_name(appid) or ""
        for r in store.all_reviews(appid):
            yield [
                appid,
                app_name,
                r.get("recommendationid") or "",
                _fmt_ts_full(r.get("timestamp_created")),
                _fmt_ts_full(r.get("first_seen_at")),
                _fmt_ts_full(r.get("timestamp_updated")),
                "おすすめ" if r.get("voted_up") else "おすすめしない",
                language_name(r.get("language") or ""),
                r.get("votes_up") or 0,
                r.get("votes_funny") or 0,
                _csv_cell(r.get("weighted_vote_score")),
                r.get("comment_count") or 0,
                r.get("playtime_at_review") or 0,
                r.get("playtime_forever") or 0,
                r.get("playtime_last_two_weeks") or 0,
                _csv_cell(r.get("steam_purchase")),
                _csv_cell(r.get("received_for_free")),
                _csv_cell(r.get("written_during_early_access")),
                _csv_cell(r.get("refunded")),
                _fmt_ts_full(r.get("timestamp_dev_responded")),
                _csv_cell(r.get("author_num_games_owned")),
                _csv_cell(r.get("author_num_reviews")),
                r.get("review_text") or "",
                review_permalink(r) or "",
            ]


def export_reviews_csv_text(store, app_ids=None):
    """CSV の内容を文字列で返す（操作画面からのダウンロード用）。(本文, 件数) を返す。

    文字コードの BOM は呼び出し側で付ける（ここでは付けない）。
    """
    if app_ids is None:
        app_ids = store.review_appids()
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(CSV_COLUMNS)
    count = 0
    for row in _csv_data_rows(store, app_ids):
        writer.writerow(row)
        count += 1
    return buf.getvalue(), count


DEFAULT_SALE_EVENTS = {
    "enabled": True,  # 割引の開始・終了をイベントとして自動登録するか
}


def detect_sale_event(store, appid, discount_percent, now=None):
    """割引率の変化を見て、セール開始／終了をイベントとして自動登録する。

    前回の割引率は meta の `sale_discount:<appid>` に保持する。
    登録したら {"event_id", "title", "event_ts"} を、変化が無ければ None を返す。
    初回観測で割引中だった場合は、その時点で「セール開始」として登録する
    （実際にいつ始まったかは分からないため、検知した時点の日付になる）。
    """
    now = int(now if now is not None else time.time())
    cur = int(discount_percent or 0)
    key = "sale_discount:{}".format(appid)
    raw = store.get_meta(key)
    prev = None
    if raw is not None:
        try:
            prev = int(raw)
        except (TypeError, ValueError):
            prev = None
    store.set_meta(key, cur)
    title = None
    if cur > 0 and (prev is None or prev <= 0):
        title = "セール開始（-{}%）".format(cur)
    elif cur <= 0 and prev is not None and prev > 0:
        title = "セール終了"
    if title is None:
        return None
    event_id = "sale-{}-{}".format(now, "start" if cur > 0 else "end")
    store.upsert_event(appid, event_id, title, now, source="sale", url="")
    return {"event_id": event_id, "title": title, "event_ts": now}


DEFAULT_PLAYERS = {
    "enabled": True,  # 同時プレイヤー数を記録し、ダイジェストに出すか
}


def build_player_lines(store, appid, now=None, days=7, cfg=None):
    """同時プレイヤー数のダイジェスト行。記録が無い期間は出さない。

    記録は「取得した時点の点」の集まりであり、欠けた時間帯の値は分からない。
    """
    appid = canonical_app_id(appid)
    merged = {**DEFAULT_PLAYERS, **(cfg or {})}
    if not merged.get("enabled", True):
        return []
    now = int(now if now is not None else time.time())
    cur = store.player_count_stats(appid, now - days * DAY, now)
    if cur is None:
        return []
    span = "今週" if days == 7 else "直近{}日".format(days)
    line = "同時プレイヤー：{}の平均 {:.0f}人・最大 {}人".format(
        span, cur["avg"], cur["max"]
    )
    prev = store.player_count_stats(appid, now - 2 * days * DAY, now - days * DAY)
    if prev is not None:
        line += "（先週の平均 {:.0f}人）".format(prev["avg"])
    return [line]


DEFAULT_BACKFILL = {
    "days": 90,            # さかのぼる日数（並びが recent のときだけ効く）
    "max_reviews": 2000,   # 取り込む件数の上限（タイトルごと）
    "page_sleep_sec": 1.0, # ページ取得の間隔（レート制限への配慮）
    "sort": "recent",      # 取得の並び（recent=新着順 / helpful=参考になった順）
}


def backfill_history(store, appid, fetch_page, cfg=None, now=None, sleep=None):
    """初回に過去分をさかのぼって履歴へ取り込む。

    fetch_page(appid, cursor) -> (reviews, next_cursor) をカーソルでたどり、
    直近 days 日分を最大 max_reviews 件まで保存する。
    途中で取得に失敗したら、そこまでの分を保存して status="partial" で戻る
    （例外は投げない）。実施結果は meta の `backfill:<appid>` に JSON で記録し、
    通知ツール側はこの記録がある限り自動では再実行しない。
    戻り値: {"status": "complete"|"capped"|"partial", "fetched": int, "reason": str}
    """
    cfg = {**DEFAULT_BACKFILL, **(cfg or {})}
    sleep = sleep if sleep is not None else time.sleep
    now = int(now if now is not None else time.time())
    # 参考になった順では投稿日時が前後するため、期間では区切らず件数で止める
    sort = str(cfg.get("sort") or "recent")
    cutoff = 0 if sort == "helpful" else now - int(cfg["days"]) * DAY
    max_reviews = int(cfg["max_reviews"])

    fetched = 0
    status = "complete"
    reason = ""
    cursor = "*"
    pages = 0
    while True:
        try:
            page_reviews, next_cursor = fetch_page(appid, cursor)
        except Exception as e:
            status = "partial"
            reason = "取得に失敗しました: {}".format(e)
            break
        pages += 1
        # 期間内の分だけ保存する（ページ末尾には期間外が混ざることがある）
        in_range = [
            r for r in page_reviews
            if int(r.get("timestamp_created", 0) or 0) >= cutoff
        ]
        if in_range:
            store.upsert_reviews(appid, in_range, now=now)
            fetched += len(in_range)
        oldest_ts = min(
            (int(r.get("timestamp_created", 0) or 0) for r in page_reviews),
            default=0,
        )
        if fetched >= max_reviews:
            status = "capped"
            reason = "上限 {} 件に達しました".format(max_reviews)
            break
        if not page_reviews:
            break  # これ以上ページが無い
        if sort != "helpful" and oldest_ts < cutoff:
            break  # 期間の末尾まで到達した
        if not next_cursor or next_cursor == cursor:
            break  # これ以上古いページが無い
        cursor = next_cursor
        if float(cfg["page_sleep_sec"]) > 0:
            sleep(float(cfg["page_sleep_sec"]))

    store.set_meta(
        "backfill:{}".format(appid),
        json.dumps(
            {"status": status, "fetched": fetched, "at": now, "reason": reason},
            ensure_ascii=False,
        ),
    )
    return {"status": status, "fetched": fetched, "reason": reason, "pages": pages}


DEFAULT_HISTOGRAM = {
    "enabled": True,  # 月次集計（ヒストグラム）の取り込みと長期傾向の表示を使うか
}


def aggregate_rollups_by_month(rollups):
    """ヒストグラムの rollups を {"YYYY-MM": {"up": n, "down": n}} に月単位で集計する。

    rollups の粒度はタイトルや期間で変わり得る（月次とは限らない）ため、
    date（UTC）の年月でまとめて合計する。
    """
    monthly = {}
    for item in rollups or []:
        try:
            ts = int(item.get("date", 0) or 0)
            up = int(item.get("recommendations_up", 0) or 0)
            down = int(item.get("recommendations_down", 0) or 0)
        except (AttributeError, TypeError, ValueError):
            continue
        if ts <= 0:
            continue
        key = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m")
        bucket = monthly.setdefault(key, {"up": 0, "down": 0})
        bucket["up"] += up
        bucket["down"] += down
    return monthly


def import_review_histogram(store, appid, rollups, now=None):
    """ヒストグラムの月次集計を取り込んで保存する。

    取り込むのは月ごとの件数集計だけで、レビュー個別のデータは含まない。
    実施結果は meta の `histogram:<appid>` に記録し、通知ツール側はこの記録が
    ある限り自動では再実行しない（手動の import-history --force でやり直せる）。
    rollups が None（取得失敗）の場合も失敗として記録し、例外は投げない。
    戻り値: {"status": "imported"|"empty"|"failed", "months": int}
    """
    now = int(now if now is not None else time.time())
    if rollups is None:
        status, months = "failed", 0
    else:
        monthly = aggregate_rollups_by_month(rollups)
        months = store.upsert_monthly_stats(appid, monthly, now=now) if monthly else 0
        status = "imported" if months else "empty"
    store.set_meta(
        "histogram:{}".format(appid),
        json.dumps({"status": status, "months": months, "at": now}, ensure_ascii=False),
    )
    return {"status": status, "months": months}


def build_longterm_lines(store, appid, cfg=None):
    """ダイジェスト用の「長期の傾向」行。月次集計が無いタイトルでは出さない。

    蓄積したレビュー履歴が浅い期間の補完として、取り込んだ月次集計から
    直近12か月の月平均件数とおすすめ率を出す。
    """
    merged = {**DEFAULT_HISTOGRAM, **(cfg or {})}
    if not merged.get("enabled", True):
        return []
    rows = store.monthly_stats(appid, limit=12)
    if not rows:
        return []
    total_up = sum(r["up"] for r in rows)
    total_down = sum(r["down"] for r in rows)
    total = total_up + total_down
    if total <= 0:
        return []
    months = len(rows)
    avg = total / months
    avg_txt = "{:.0f}".format(avg) if avg >= 10 else "{:.1f}".format(avg)
    return [
        "長期の傾向：直近{}か月の月平均 {}件｜おすすめ率 {:.0f}%".format(
            months, avg_txt, total_up / total * 100
        )
    ]


DEFAULT_EVENTS = {
    "enabled": True,  # 公式発表からのイベント候補の抽出・前後比較を使うか
    # タイトルに含まれていたらイベント候補にするキーワード（小文字で比較）
    "keywords": ["update", "patch", "hotfix", "アップデート", "更新", "修正"],
    "version_pattern": True,  # 「1.6.14」のようなバージョン番号らしい文字列も候補にする
    "feed_count": 20,          # 1回の同期で取得する公式発表の件数
}

# 「1.6.14」「v2.0」「Ver2.5」のようなバージョン番号らしい文字列
_VERSION_RE = re.compile(r"\b(?:ver\.?\s*)?v?\d+\.\d+(?:\.\d+)?\b", re.IGNORECASE)


def is_event_candidate(title, cfg=None):
    """公式発表のタイトルが「イベント候補」かどうかを判定する。

    あくまで候補であり、実際のアップデートかどうかは断定しない
    （告知があっても内容がアップデートとは限らないため）。
    """
    cfg = {**DEFAULT_EVENTS, **(cfg or {})}
    t = title or ""
    low = t.lower()
    for kw in cfg.get("keywords") or []:
        if kw and str(kw).lower() in low:
            return True
    if cfg.get("version_pattern", True) and _VERSION_RE.search(t):
        return True
    return False


def extract_event_candidates(news_items, cfg=None):
    """公式発表のリストからイベント候補だけを抽出して返す。"""
    cfg = {**DEFAULT_EVENTS, **(cfg or {})}
    if not cfg.get("enabled", True):
        return []
    candidates = []
    for item in news_items or []:
        title = item.get("title") or ""
        if not is_event_candidate(title, cfg):
            continue
        candidates.append(
            {
                "event_id": "feed-{}".format(item.get("gid") or ""),
                "title": title,
                "event_ts": int(item.get("date", 0) or 0),
                "url": item.get("url") or "",
            }
        )
    return candidates


def sync_feed_events(store, appid, news_items, cfg=None):
    """公式発表からイベント候補を抽出して保存する。保存した候補の件数を返す。"""
    candidates = extract_event_candidates(news_items, cfg)
    for c in candidates:
        if c["event_ts"] > 0:
            store.upsert_event(
                appid, c["event_id"], c["title"], c["event_ts"],
                source="feed", url=c["url"],
            )
    return len(candidates)


def add_manual_event(store, appid, title, event_ts):
    """手動イベントを追加する。event_id を返す。"""
    digest = hashlib.sha1(
        "{}:{}".format(title, int(event_ts)).encode("utf-8")
    ).hexdigest()[:12]
    event_id = "manual-{}".format(digest)
    store.upsert_event(appid, event_id, title, int(event_ts), source="manual", url="")
    return event_id


def _lang_summary(stats, limit=3):
    parts = [
        "{} {}件".format(language_name(code), n)
        for code, n in stats["languages"].most_common(limit)
    ]
    return "、".join(parts) if parts else "—"


def build_event_comparison_lines(store, appid, now=None, days=7, cfg=None):
    """直近のイベントを境にした「前（同日数）vs 後」の比較セクションを作る。

    イベントが無いタイトルでは空リストを返す（セクション自体を出さない）。
    """
    cfg = {**DEFAULT_EVENTS, **(cfg or {})}
    if not cfg.get("enabled", True):
        return []
    now = int(now if now is not None else time.time())
    event = store.latest_event(appid, at_or_before=now)
    if event is None:
        return []
    ets = int(event["event_ts"])
    span = int(days) * DAY
    before = window_stats(store.reviews_between(appid, ets - span, ets))
    after_end = min(ets + span, now)
    after = window_stats(store.reviews_between(appid, ets, after_end))

    def ratio_txt(stats):
        return (
            "{:.0f}%".format(stats["up_ratio"] * 100)
            if stats["up_ratio"] is not None else "—"
        )

    lines = []
    lines.append(
        "▼ イベント前後の比較：「{}」（{}）".format(event["title"], _fmt_date(ets))
    )
    if ets + span > now:
        lines.append("※イベント後はまだ{}日分そろっていません（集計途中）".format(days))
    lines.append(
        "前（{}日）：{}件｜👍 {} / 👎 {}｜おすすめ率 {}".format(
            days, before["total"], before["up"], before["down"], ratio_txt(before)
        )
    )
    lines.append(
        "後（{}日）：{}件｜👍 {} / 👎 {}｜おすすめ率 {}".format(
            days, after["total"], after["up"], after["down"], ratio_txt(after)
        )
    )
    lines.append("言語（前）：{}".format(_lang_summary(before)))
    lines.append("言語（後）：{}".format(_lang_summary(after)))
    return lines


def main():
    parser = argparse.ArgumentParser(description="こえびん 分析層（ダイジェスト／急増検知）")
    parser.add_argument("--config", default="config.json", help="設定ファイルのパス")
    parser.add_argument(
        "command",
        choices=["digest", "check-surge", "backfill", "import-history",
                 "sync-events", "events", "add-event", "remove-event",
                 "export-csv", "export-snapshots"],
        help="実行する処理",
    )
    parser.add_argument("--dry-run", action="store_true", help="送信せず標準出力に表示する")
    parser.add_argument("--force", action="store_true", help="backfill / import-history を実施済みでも再実行する")
    parser.add_argument("--sort", choices=["recent", "helpful"], default=None, help="backfill の取得の並び（recent=新着順 / helpful=参考になった順）")
    parser.add_argument("--max-reviews", type=int, default=None, help="backfill で取り込む件数の上限")
    parser.add_argument("--days", type=int, default=None, help="backfill でさかのぼる日数（並びが recent のときだけ効く）")
    parser.add_argument("--appid", help="add-event / remove-event / export-csv / export-snapshots の対象タイトル")
    parser.add_argument("--output", help="export-csv / export-snapshots の書き出し先（省略時は config と同じ場所の koebin-reviews.csv / koebin-snapshots.csv）")
    parser.add_argument("--date", help="add-event の日付（YYYY-MM-DD）")
    parser.add_argument("--title", help="add-event のイベント名")
    parser.add_argument("--event-id", help="remove-event で消すイベントのID")
    args = parser.parse_args()

    config_path = Path(args.config)
    if not config_path.exists():
        print("設定ファイルが見つかりません: {}".format(config_path), file=sys.stderr)
        return 1
    config = json.loads(config_path.read_text(encoding="utf-8-sig"))

    # 通知の組み立ては通知ツール側の実装を再利用する
    from steam_review_notifier import (
        build_notifier,
        fetch_announcements,
        fetch_app_name,
        fetch_review_histogram,
        fetch_reviews_page,
    )

    if args.command in ("sync-events", "events", "add-event", "remove-event"):
        store = open_store(config, config_path.parent)
        try:
            app_ids = [canonical_app_id(a) for a in config.get("app_ids", [])]
            if args.command == "sync-events":
                events_cfg = (config.get("analytics", {}) or {}).get("events")
                feed_count = int(
                    {**DEFAULT_EVENTS, **(events_cfg or {})}.get("feed_count", 20)
                )
                for appid in app_ids:
                    items = fetch_announcements(
                        appid, count=feed_count,
                        base_url=config.get("_news_base_url"),
                    )
                    n = sync_feed_events(store, appid, items, cfg=events_cfg)
                    print("appid={}: イベント候補 {} 件を登録しました".format(appid, n))
            elif args.command == "events":
                for appid in app_ids:
                    events = store.list_events(appid)
                    print("appid={}: {} 件".format(appid, len(events)))
                    for ev in events:
                        print(
                            "  {} | {} | {} | {}".format(
                                ev["event_id"],
                                datetime.fromtimestamp(
                                    ev["event_ts"], tz=timezone.utc
                                ).astimezone().strftime("%Y-%m-%d"),
                                ev["source"],
                                ev["title"],
                            )
                        )
            elif args.command == "add-event":
                if not args.appid or not args.date or not args.title:
                    print("add-event には --appid, --date, --title が必要です", file=sys.stderr)
                    return 1
                try:
                    ts = int(
                        datetime.strptime(args.date, "%Y-%m-%d")
                        .replace(tzinfo=timezone.utc).timestamp()
                    )
                except ValueError:
                    print("--date は YYYY-MM-DD で指定してください", file=sys.stderr)
                    return 1
                event_id = add_manual_event(store, canonical_app_id(args.appid), args.title, ts)
                print("登録しました: {}".format(event_id))
            else:  # remove-event
                if not args.appid or not args.event_id:
                    print("remove-event には --appid, --event-id が必要です", file=sys.stderr)
                    return 1
                ok = store.delete_event(canonical_app_id(args.appid), args.event_id)
                print("削除しました" if ok else "該当するイベントがありませんでした")
        finally:
            store.close()
        return 0

    if args.command == "export-csv":
        store = open_store(config, config_path.parent)
        try:
            if args.appid:
                app_ids = [canonical_app_id(args.appid)]
            else:
                app_ids = [canonical_app_id(a) for a in config.get("app_ids", [])] or None
            output = Path(args.output) if args.output else (
                config_path.parent / "koebin-reviews.csv")
            count = export_reviews_csv(store, output, app_ids=app_ids)
            print("CSVを書き出しました: {}（{}件）".format(output, count))
        finally:
            store.close()
        return 0

    if args.command == "export-snapshots":
        store = open_store(config, config_path.parent)
        try:
            if args.appid:
                app_ids = [canonical_app_id(args.appid)]
            else:
                app_ids = [canonical_app_id(a) for a in config.get("app_ids", [])] or None
            output = Path(args.output) if args.output else (
                config_path.parent / "koebin-snapshots.csv")
            count = export_snapshots_csv(store, output, app_ids=app_ids)
            print("スナップショットをCSVに書き出しました: {}（{}件）".format(output, count))
        finally:
            store.close()
        return 0

    if args.command == "backfill":
        store = open_store(config, config_path.parent)
        try:
            bf_cfg = dict((config.get("analytics", {}) or {}).get("backfill") or {})
            if args.sort:
                bf_cfg["sort"] = args.sort
            if args.max_reviews:
                bf_cfg["max_reviews"] = args.max_reviews
            if args.days:
                bf_cfg["days"] = args.days
            bf_sort = str(bf_cfg.get("sort") or "recent")

            def fetch_page(a, cursor):
                return fetch_reviews_page(
                    a, cursor=cursor, num=100,
                    base_url=config.get("_reviews_base_url"),
                    sort=bf_sort,
                )

            for appid in config.get("app_ids", []):
                appid = canonical_app_id(appid)
                key = "backfill:{}".format(appid)
                if not args.force and store.get_meta(key) is not None:
                    print("appid={}: 実施済みのためスキップしました（--force で再実行）".format(appid))
                    continue
                if args.force:
                    # meta を消してから取り込む（backfill_history が結果を記録し直す）
                    store.conn.execute("DELETE FROM meta WHERE key = ?", (key,))
                    store.conn.commit()
                result = backfill_history(store, appid, fetch_page, cfg=bf_cfg)
                print(
                    "appid={}: {}（{}件{}）".format(
                        appid, result["status"], result["fetched"],
                        "、理由: " + result["reason"] if result["reason"] else "",
                    )
                )
        finally:
            store.close()
        return 0

    if args.command == "import-history":
        store = open_store(config, config_path.parent)
        try:
            hist_cfg = (config.get("analytics", {}) or {}).get("histogram")
            merged = {**DEFAULT_HISTOGRAM, **(hist_cfg or {})}
            if not merged.get("enabled", True):
                print("月次集計の取り込みは無効化されています（analytics.histogram.enabled）")
                return 0
            for appid in config.get("app_ids", []):
                appid = canonical_app_id(appid)
                key = "histogram:{}".format(appid)
                if not args.force and store.get_meta(key) is not None:
                    print("appid={}: 実施済みのためスキップしました（--force で再実行）".format(appid))
                    continue
                if args.force:
                    store.conn.execute("DELETE FROM meta WHERE key = ?", (key,))
                    store.conn.commit()
                rollups = fetch_review_histogram(
                    appid, base_url=config.get("_histogram_base_url")
                )
                result = import_review_histogram(store, appid, rollups)
                print(
                    "appid={}: {}（{}か月分）".format(
                        appid, result["status"], result["months"]
                    )
                )
        finally:
            store.close()
        return 0

    if args.dry_run:
        def notify(msg):
            print(msg)
            print("---")
    else:
        notify = build_notifier(config)
        if notify is None:
            print("通知先が未設定です。config.json を確認してください。", file=sys.stderr)
            return 1

    store = open_store(config, config_path.parent)
    try:
        for appid in config.get("app_ids", []):
            appid = canonical_app_id(appid)
            name = store.get_app_name(appid)
            if not name:
                name = fetch_app_name(appid)
                store.set_app_name(appid, name)
            if args.command == "digest":
                notify(build_digest_text(store, appid, name, config=config))
            else:
                sent = evaluate_and_alert(store, config, appid, name, notify)
                if sent:
                    label = "アラート送信"
                elif surge_hold_reason(store, appid, (config.get("analytics", {}) or {}).get("surge")) == "accumulating":
                    label = "蓄積中（ベースラインの記録が不足）"
                else:
                    label = "急増なし"
                print("appid={}: {}".format(appid, label))
    finally:
        store.close()
    return 0




# ---------------------------------------------------------------- 市場観測

def decompose_title(name):
    """タイトルを客観的な指標に分解する（本題／副題・語数・文字数・数字）。

    「造語かどうか」のような主観分類はしない。区切りは " - " と ": " の
    最初の出現で、後ろを副題とする。
    """
    cleaned = (name or "").replace("™", "").replace("®", "").replace("©", "")
    cleaned = " ".join(cleaned.split())
    main, subtitle = cleaned, None
    for sep in (" - ", " – ", ": "):
        idx = cleaned.find(sep)
        if idx > 0:
            main = cleaned[:idx].strip()
            subtitle = cleaned[idx + len(sep):].strip() or None
            break
    return {
        "name": cleaned,
        "main": main,
        "subtitle": subtitle,
        "words": len(cleaned.split()) if cleaned else 0,
        "chars": len(cleaned.replace(" ", "")),
        "has_digit": any(c.isdigit() for c in cleaned),
    }


def _latest_metadata(store, appid):
    row = store.conn.execute(
        "SELECT info_json FROM app_metadata WHERE appid = ?"
        " ORDER BY ts DESC LIMIT 1",
        (str(appid),),
    ).fetchone()
    if not row:
        return None
    try:
        return json.loads(row[0])
    except (ValueError, TypeError):
        return None


def _first_snapshot(store, appid):
    row = store.conn.execute(
        "SELECT * FROM snapshots WHERE appid = ? AND total_reviews IS NOT NULL"
        " ORDER BY ts ASC LIMIT 1",
        (str(appid),),
    ).fetchone()
    return dict(row) if row else None


def market_overview(store):
    """最新の公式チャートと蓄積を重ねた、市場の横断ビューを返す。

    チャート未取り込みなら None。行には順位・前回取り込みとの差・
    メタデータ（価格・ジャンル・発売日・開発者）・最新スナップショット・
    レビュー数の伸び（初回→最新）を持たせる。集計には命名と価格帯の分布。
    """
    generations = store.chart_generations()
    if not generations:
        return None
    latest_ts = generations[0]
    ranks = store.chart_at(latest_ts)
    prev_ranks = store.chart_at(generations[1]) if len(generations) > 1 else {}
    rows = []
    for appid, rank in sorted(ranks.items(), key=lambda kv: kv[1]):
        meta = _latest_metadata(store, appid) or {}
        snap = store.latest_snapshot(appid) or {}
        first = _first_snapshot(store, appid) or {}
        name = meta.get("name")
        if not name:
            arow = store.conn.execute(
                "SELECT name FROM apps WHERE appid = ?", (appid,)
            ).fetchone()
            name = arow[0] if arow else None
        total = snap.get("total_reviews")
        positive = snap.get("total_positive")
        growth = None
        if first and snap and int(snap.get("ts") or 0) - int(first.get("ts") or 0) >= 86400:
            if first.get("total_reviews") is not None and total is not None:
                growth = int(total) - int(first["total_reviews"])
        rows.append({
            "appid": appid,
            "rank": rank,
            "prev_rank": prev_ranks.get(appid),
            "is_new": appid not in prev_ranks if prev_ranks else False,
            "name": name,
            "title": decompose_title(name) if name else None,
            "price": meta.get("price"),
            "is_free": bool(meta.get("is_free")),
            "genres": meta.get("genres") or [],
            "developers": meta.get("developers") or [],
            "release_date": meta.get("release_date"),
            "total_reviews": total,
            "positive_ratio": (
                positive / total if total and positive is not None else None
            ),
            "growth": growth,
        })
    titled = [r["title"] for r in rows if r["title"]]
    word_counts = sorted(t["words"] for t in titled)
    if word_counts:
        mid = len(word_counts) // 2
        median_words = (
            word_counts[mid]
            if len(word_counts) % 2 == 1
            else (word_counts[mid - 1] + word_counts[mid]) / 2
        )
        if median_words == int(median_words):
            median_words = int(median_words)
    else:
        median_words = None
    bands = {"free": 0, "u1000": 0, "u3000": 0, "u5000": 0, "over": 0, "unknown": 0}
    for r in rows:
        price = r.get("price")
        if r.get("is_free") and (not price or price.get("final") is None):
            bands["free"] += 1
            continue
        if not price or price.get("final") is None:
            bands["unknown"] += 1
            continue
        value = int(price["final"]) / 100.0
        if value <= 0:
            bands["free"] += 1
        elif value < 1000:
            bands["u1000"] += 1
        elif value < 3000:
            bands["u3000"] += 1
        elif value < 5000:
            bands["u5000"] += 1
        else:
            bands["over"] += 1
    aggregates = {
        "count": len(rows),
        "with_subtitle": sum(1 for t in titled if t["subtitle"]),
        "with_digit": sum(1 for t in titled if t["has_digit"]),
        "median_words": median_words,
        "price_bands": bands,
        "generations": len(generations),
        "taken_at": latest_ts,
    }
    return {"rows": rows, "aggregates": aggregates}


def _display_name(store, appid):
    """表示名を返す。基本情報（app_metadata）の名前を優先し、無ければ apps 表の名前。

    市場の取り込みは名前を基本情報にだけ保存するため、04 の市場表と同じ
    補い方にそろえる。どちらにも無ければ None。
    """
    name = None
    if hasattr(store, "conn"):
        meta = _latest_metadata(store, appid) or {}
        name = meta.get("name")
    if not name:
        getter = getattr(store, "get_app_name", None)
        if getter is not None:
            name = getter(appid)
    return name


def weekly_changes(store, app_ids, market_ids, now=None, days=7, config=None):
    """v2.0 第1段「今週の変化のまとめ」用：直近 days 日の変化を返す。

    監視タイトル（app_ids）については、窓内の出来事、保存されたレビュー
    件数と低評価件数、レビュー総数の増分と好評率の変化、割引率の変化を、
    市場のタイトル（market_ids）については、チャート順位の変化と総数の
    増分を返す。増分と変化は、窓の開始時点で最新のスナップショット（無け
    れば窓内の最古のもの）と最新のスナップショットの組で計算し、組が作れ
    ない場合は None にする。材料が無いタイトルは no_material に名前を返す。
    断定はせず、数字だけを返す。
    """
    now = int(now if now is not None else time.time())
    start = now - days * DAY
    app_ids = [canonical_app_id(a) for a in app_ids]
    market_ids = [canonical_app_id(a) for a in market_ids]

    def _pair(appid):
        """(基準, 最新) のスナップショットの組。作れなければ (None, None)。"""
        snaps = [
            s
            for s in store.iter_snapshots(appid)
            if s.get("ts") is not None and s["ts"] <= now
        ]
        if not snaps:
            return None, None
        latest = snaps[-1]
        if latest["ts"] <= start:
            return None, None
        base = None
        for s in snaps:
            if s["ts"] <= start:
                base = s
        if base is None:
            base = snaps[0]
        if base is latest:
            return None, None
        return base, latest

    def _total_delta(base, latest):
        if base is None or latest is None:
            return None
        if base.get("total_reviews") is None or latest.get("total_reviews") is None:
            return None
        return latest["total_reviews"] - base["total_reviews"]

    def _rate(snap):
        if snap is None:
            return None
        total = snap.get("total_reviews")
        positive = snap.get("total_positive")
        if not total or positive is None:
            return None
        return positive / total

    titles = []
    no_material = []
    for appid in app_ids:
        name = _display_name(store, appid) or "App {}".format(appid)
        events = [
            {"ts": e["event_ts"], "title": e.get("title") or "", "source": e.get("source") or ""}
            for e in store.list_events(appid)
            if start <= e["event_ts"] <= now
        ]
        events.sort(key=lambda e: e["ts"])
        stats = window_stats(store.reviews_between(appid, start, now))
        base, latest = _pair(appid)
        total_delta = _total_delta(base, latest)
        rate_base = _rate(base)
        rate_now = _rate(latest)
        discount_base = base.get("discount_percent") if base else None
        discount_now = latest.get("discount_percent") if latest else None
        discount_changed = (
            discount_base is not None
            and discount_now is not None
            and discount_base != discount_now
        )
        has_material = bool(
            events
            or stats["total"] > 0
            or total_delta is not None
            or discount_changed
        )
        if not has_material:
            no_material.append(name)
            continue
        titles.append(
            {
                "appid": str(appid),
                "name": name,
                "events": events,
                "reviews_new": stats["total"],
                "reviews_down": stats["down"],
                "total_delta": total_delta,
                "rate_base": rate_base,
                "rate_now": rate_now,
                "discount_base": discount_base if discount_changed else None,
                "discount_now": discount_now if discount_changed else None,
            }
        )

    gens = store.chart_generations()
    rank_now_by_id = store.chart_at(gens[0]) if gens else {}
    base_gen = None
    for g in gens:
        if g <= start:
            base_gen = g
            break
    if base_gen is None and len(gens) >= 2:
        base_gen = gens[-1]
    rank_base_by_id = store.chart_at(base_gen) if base_gen is not None else {}
    market = []
    for appid in market_ids:
        rank_now = rank_now_by_id.get(str(appid))
        if rank_now is None:
            continue
        name = _display_name(store, appid) or "App {}".format(appid)
        rank_base = rank_base_by_id.get(str(appid))
        rank_delta = (
            (rank_base - rank_now)
            if (rank_base is not None and base_gen != gens[0])
            else None
        )
        base, latest = _pair(appid)
        total_delta = _total_delta(base, latest)
        if rank_delta is None and total_delta is None:
            no_material.append(name)
            continue
        market.append(
            {
                "appid": str(appid),
                "name": name,
                "rank_now": rank_now,
                "rank_delta": rank_delta,
                "total_delta": total_delta,
            }
        )
    market.sort(key=lambda m: m["rank_now"])

    itchio = []
    game_ids_fn = getattr(store, "itchio_game_ids", None)
    if game_ids_fn is not None:
        for game_id in game_ids_fn():
            snaps = [
                s
                for s in store.iter_itchio_snapshots(game_id)
                if s.get("ts") is not None and s["ts"] <= now
            ]
            if len(snaps) < 2:
                continue
            latest_i = snaps[-1]
            if latest_i["ts"] <= start:
                continue
            base_i = None
            for s in snaps:
                if s["ts"] <= start:
                    base_i = s
            if base_i is None:
                base_i = snaps[0]
            if base_i is latest_i:
                continue

            def _d(key):
                if base_i.get(key) is None or latest_i.get(key) is None:
                    return None
                return latest_i[key] - base_i[key]

            itchio.append(
                {
                    "game_id": str(game_id),
                    "title": latest_i.get("title") or "Game {}".format(game_id),
                    "views_delta": _d("views"),
                    "downloads_delta": _d("downloads"),
                    "purchases_delta": _d("purchases"),
                }
            )
    return {
        "days": days,
        "titles": titles,
        "market": market,
        "itchio": itchio,
        "no_material": no_material,
    }


def _window_stats_from_snapshots(store, appid, start, end):
    """[start, end) の窓のスナップショット集計（v3.0 第1段用）。

    総数の増分は、窓の中の最初と最後のスナップショットの総数の差
    （総数が入った点が2つ以上ある場合だけ）。好評率は窓の最後の
    スナップショットの値。同時プレイヤー数は、スナップショットの
    player_count の平均（無ければ player_counts の観測の平均）。
    順位は、窓の中の最初と最後の世代での順位。材料が無ければ None。
    """
    snaps = [
        s
        for s in store.iter_snapshots(appid)
        if s.get("ts") is not None and start <= s["ts"] < end
    ]
    if not snaps:
        return None
    totals = [s for s in snaps if s.get("total_reviews") is not None]
    total_delta = None
    if len(totals) >= 2:
        total_delta = totals[-1]["total_reviews"] - totals[0]["total_reviews"]
    up_ratio = None
    last = totals[-1] if totals else None
    if last is not None and last.get("total_positive") is not None and last["total_reviews"]:
        up_ratio = last["total_positive"] / last["total_reviews"]
    players = [s["player_count"] for s in snaps if s.get("player_count") is not None]
    players_avg = None
    if players:
        players_avg = sum(players) / len(players)
    else:
        stats = store.player_count_stats(appid, start, end)
        if stats is not None:
            players_avg = stats["avg"]
    rank_first = None
    rank_last = None
    for gen in sorted(store.chart_generations()):
        if start <= gen < end:
            chart = store.chart_at(gen)
            if str(appid) in chart:
                if rank_first is None:
                    rank_first = chart[str(appid)]
                rank_last = chart[str(appid)]
    return {
        "total_delta": total_delta,
        "up_ratio": up_ratio,
        "players_avg": players_avg,
        "rank_first": rank_first,
        "rank_last": rank_last,
    }


def sale_correspondence(store, appid, now=None):
    """v3.0 第1段：記録されたセールの前・期間中・後の対応表の材料を返す。

    セールは出来事（source="sale"、event_id が sale-<時刻>-start / -end）
    の組で数える。終了が無い開始は進行中として、後の区間は作らない。
    前後の区間の長さはセールの実期間と同じ（最短1日・最長14日）。
    セールが無ければ sales は空。
    """
    appid = canonical_app_id(appid)
    now = int(now if now is not None else time.time())
    events = [
        e
        for e in store.list_events(appid)
        if e.get("source") == "sale" and e.get("event_ts")
    ]
    events.sort(key=lambda e: e["event_ts"])
    sales = []
    pending_start = None
    pairs = []
    for e in events:
        eid = str(e.get("event_id") or "")
        if eid.endswith("-start"):
            if pending_start is not None:
                pairs.append((pending_start, None))
            pending_start = e
        elif eid.endswith("-end"):
            if pending_start is not None:
                pairs.append((pending_start, e))
                pending_start = None
    if pending_start is not None:
        pairs.append((pending_start, None))
    for start_ev, end_ev in pairs:
        start_ts = int(start_ev["event_ts"])
        ongoing = end_ev is None
        end_ts = int(end_ev["event_ts"]) if end_ev is not None else now
        duration = max(end_ts - start_ts, 0)
        span = min(max(duration, DAY), 14 * DAY)
        discount = None
        m = re.search(r"-(\d+)%", start_ev.get("title") or "")
        if m:
            discount = int(m.group(1))
        sales.append(
            {
                "start_ts": start_ts,
                "end_ts": end_ts,
                "ongoing": ongoing,
                "discount": discount,
                "span_days": span // DAY,
                "before": _window_stats_from_snapshots(store, appid, start_ts - span, start_ts),
                "during": _window_stats_from_snapshots(store, appid, start_ts, end_ts if not ongoing else now),
                "after": None
                if ongoing
                else _window_stats_from_snapshots(store, appid, end_ts, end_ts + span),
            }
        )
    return {"sales": sales}


def update_rhythm(store, appid, now=None, config=None):
    """v3.0 第1段：アップデート間隔と、各更新の前後7日の好評率を返す。

    更新にあたる出来事の選別は is_event_candidate（製品の出来事候補と
    同じ条件）で、セールの出来事は除く。間隔が2回分に満たない場合は
    material=False（材料なし）。
    """
    appid = canonical_app_id(appid)
    now = int(now if now is not None else time.time())
    analytics_cfg = (config or {}).get("analytics", {}) or {}
    ev_cfg = analytics_cfg.get("events")
    events = [
        e
        for e in store.list_events(appid)
        if e.get("source") != "sale"
        and e.get("event_ts")
        and is_event_candidate(e.get("title") or "", ev_cfg)
    ]
    events.sort(key=lambda e: e["event_ts"])
    updates = []
    for e in events:
        ts = int(e["event_ts"])
        before = window_stats(store.reviews_between(appid, ts - 7 * DAY, ts))
        after = window_stats(store.reviews_between(appid, ts, min(ts + 7 * DAY, now)))
        updates.append(
            {
                "ts": ts,
                "title": e.get("title") or "",
                "rate_before": before["up_ratio"],
                "rate_after": after["up_ratio"],
            }
        )
    intervals = [
        round((updates[i + 1]["ts"] - updates[i]["ts"]) / DAY, 1)
        for i in range(len(updates) - 1)
    ]
    material = len(intervals) >= 2
    latest = intervals[-1] if intervals else None
    mean_prev = None
    deviation = None
    if material:
        prev = intervals[:-1]
        mean_prev = round(sum(prev) / len(prev), 1)
        deviation = round(latest - mean_prev, 1)
    return {
        "updates": updates,
        "intervals_days": intervals,
        "material": material,
        "latest_interval_days": latest,
        "mean_prev_interval_days": mean_prev,
        "deviation_days": deviation,
    }

if __name__ == "__main__":
    raise SystemExit(main())
