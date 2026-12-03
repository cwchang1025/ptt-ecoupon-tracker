"""
PTT e-coupon SQLite 資料庫層（5 張核心表，支援 WAL 模式與 Hash 去重）

資料表架構：
1. standard_products     - 熱門標準商品主檔（從 products.json 同步）
2. ptt_posts             - 爬蟲原始文章層（記錄 content_hash、parse_status、編輯時間）
3. listings              - 解析後的逐筆商品庫存（含單買價/全收價、superseded、is_repost、is_near_expiry）
4. listing_price_changes - 降價與狀態變更歷程（供未來做「開價 vs 成交」分析）
5. daily_price_stats     - 每日行情統計快取（min / p25 / median / avg / p75 / max / 樣本數）

CLI 測試用法：
    python backend/db.py --import-samples
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

TAIWAN_TZ = timezone(timedelta(hours=8))

DEFAULT_DB_PATH = Path(__file__).resolve().parent / "data" / "ecoupon.db"
DEFAULT_PRODUCTS_PATH = Path(__file__).resolve().parent / "products.json"

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;
PRAGMA synchronous = NORMAL;

CREATE TABLE IF NOT EXISTS standard_products (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    short_name TEXT NOT NULL,
    brand TEXT NOT NULL,
    price_type TEXT NOT NULL CHECK (price_type IN ('cash', 'per1k', 'discount')),
    unit TEXT NOT NULL,
    price_prefix TEXT NOT NULL DEFAULT '',
    price_suffix TEXT NOT NULL DEFAULT '',
    decimals INTEGER NOT NULL DEFAULT 0,
    retail_price REAL,
    valid_min REAL,
    valid_max REAL,
    deal_threshold REAL NOT NULL DEFAULT 1.0,
    near_expiry_days INTEGER NOT NULL DEFAULT 3,
    aliases_json TEXT NOT NULL DEFAULT '[]',
    exclude_keywords_json TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ptt_posts (
    post_id TEXT PRIMARY KEY,
    url TEXT NOT NULL,
    title TEXT NOT NULL,
    article_meta_title TEXT NOT NULL DEFAULT '',
    category TEXT,
    author TEXT NOT NULL,
    posted_at TEXT,
    posted_date TEXT,
    last_edited_at TEXT,
    edit_count INTEGER NOT NULL DEFAULT 0,
    body_text TEXT NOT NULL DEFAULT '',
    template_fields_json TEXT NOT NULL DEFAULT '{}',
    currency_hints_json TEXT NOT NULL DEFAULT '[]',
    author_pushes_json TEXT NOT NULL DEFAULT '[]',
    total_pushes INTEGER NOT NULL DEFAULT 0,
    title_status TEXT NOT NULL DEFAULT 'active',
    author_push_status TEXT,
    effective_post_status TEXT NOT NULL DEFAULT 'active',
    content_hash TEXT NOT NULL DEFAULT '',
    parse_status TEXT NOT NULL DEFAULT 'pending'
        CHECK (parse_status IN ('pending', 'done', 'skipped_sold', 'failed')),
    parser_version TEXT,
    parse_error TEXT,
    parsed_at TEXT,
    last_checked_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ptt_posts_parse_status
    ON ptt_posts (parse_status, posted_at DESC);
CREATE INDEX IF NOT EXISTS idx_ptt_posts_effective_status
    ON ptt_posts (effective_post_status, posted_at DESC);
CREATE INDEX IF NOT EXISTS idx_ptt_posts_author_date
    ON ptt_posts (author, posted_date DESC);

CREATE TABLE IF NOT EXISTS listings (
    id TEXT PRIMARY KEY,
    post_id TEXT NOT NULL REFERENCES ptt_posts(post_id) ON DELETE CASCADE,
    author TEXT NOT NULL,
    standard_product_id TEXT REFERENCES standard_products(id),
    brand TEXT NOT NULL DEFAULT '其他',
    title TEXT NOT NULL,
    spec_note TEXT NOT NULL DEFAULT '',
    price_type TEXT NOT NULL DEFAULT 'cash'
        CHECK (price_type IN ('cash', 'per1k', 'discount')),
    currency TEXT NOT NULL DEFAULT 'TWD',
    raw_price REAL,
    qty_in_price REAL NOT NULL DEFAULT 1,
    price_basis TEXT NOT NULL DEFAULT 'unit'
        CHECK (price_basis IN ('unit', 'total', 'rate', 'discount')),
    unit_price_single REAL,
    unit_price_bulk REAL,
    bulk_only INTEGER NOT NULL DEFAULT 0,
    quantity INTEGER,
    quantity_text TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'available'
        CHECK (status IN ('available', 'pending', 'sold', 'superseded', 'deleted')),
    expiry_date TEXT,
    expiry_bucket TEXT NOT NULL DEFAULT 'unknown',
    is_near_expiry INTEGER NOT NULL DEFAULT 0,
    is_repost INTEGER NOT NULL DEFAULT 0,
    confidence REAL NOT NULL DEFAULT 1.0,
    exclude_from_trend INTEGER NOT NULL DEFAULT 0,
    exclude_reason TEXT,
    tags_json TEXT NOT NULL DEFAULT '[]',
    posted_at TEXT,
    posted_date TEXT,
    status_changed_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_listings_status_posted
    ON listings (status, posted_at DESC);
CREATE INDEX IF NOT EXISTS idx_listings_std_date
    ON listings (standard_product_id, posted_date DESC);
CREATE INDEX IF NOT EXISTS idx_listings_post_id
    ON listings (post_id);
CREATE INDEX IF NOT EXISTS idx_listings_author_std
    ON listings (author, standard_product_id, posted_date DESC);

CREATE TABLE IF NOT EXISTS listing_price_changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    listing_id TEXT NOT NULL REFERENCES listings(id) ON DELETE CASCADE,
    post_id TEXT NOT NULL,
    old_price REAL,
    new_price REAL,
    old_status TEXT,
    new_status TEXT,
    reason TEXT NOT NULL DEFAULT '',
    changed_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_price_changes_listing
    ON listing_price_changes (listing_id, changed_at DESC);

CREATE TABLE IF NOT EXISTS daily_price_stats (
    standard_product_id TEXT NOT NULL REFERENCES standard_products(id) ON DELETE CASCADE,
    stat_date TEXT NOT NULL,
    min_price REAL,
    p25 REAL,
    median REAL,
    avg_price REAL,
    p75 REAL,
    max_price REAL,
    n_raw INTEGER NOT NULL DEFAULT 0,
    n_used INTEGER NOT NULL DEFAULT 0,
    n_excluded INTEGER NOT NULL DEFAULT 0,
    rule_version TEXT NOT NULL DEFAULT 'v1',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (standard_product_id, stat_date)
);
"""


def now_iso() -> str:
    return datetime.now(TAIWAN_TZ).isoformat()


def extract_date_str(iso_ts: Optional[str]) -> Optional[str]:
    if not iso_ts or len(iso_ts) < 10:
        return None
    return iso_ts[:10]


class EcouponDB:
    """SQLite 資料庫管理類別。"""

    def __init__(self, db_path: Path = DEFAULT_DB_PATH) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA_SQL)
        self.conn.commit()

    def __enter__(self) -> "EcouponDB":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def close(self) -> None:
        self.conn.close()

    # ---------- 1. 標準商品主檔同步 ----------

    def sync_products_from_json(self, products_path: Path = DEFAULT_PRODUCTS_PATH) -> int:
        data = json.loads(Path(products_path).read_text(encoding="utf-8"))
        products = data.get("products", [])
        ts = now_iso()
        with self.conn:
            for p in products:
                vrange = p.get("valid_range") or [None, None]
                self.conn.execute(
                    """
                    INSERT INTO standard_products (
                        id, name, short_name, brand, price_type, unit,
                        price_prefix, price_suffix, decimals, retail_price,
                        valid_min, valid_max, deal_threshold, near_expiry_days,
                        aliases_json, exclude_keywords_json, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        name = excluded.name,
                        short_name = excluded.short_name,
                        brand = excluded.brand,
                        price_type = excluded.price_type,
                        unit = excluded.unit,
                        price_prefix = excluded.price_prefix,
                        price_suffix = excluded.price_suffix,
                        decimals = excluded.decimals,
                        retail_price = excluded.retail_price,
                        valid_min = excluded.valid_min,
                        valid_max = excluded.valid_max,
                        deal_threshold = excluded.deal_threshold,
                        near_expiry_days = excluded.near_expiry_days,
                        aliases_json = excluded.aliases_json,
                        exclude_keywords_json = excluded.exclude_keywords_json,
                        updated_at = excluded.updated_at
                    """,
                    (
                        p["id"],
                        p["name"],
                        p["short_name"],
                        p["brand"],
                        p["price_type"],
                        p["unit"],
                        p.get("price_prefix", ""),
                        p.get("price_suffix", ""),
                        int(p.get("decimals", 0)),
                        p.get("retail_price"),
                        vrange[0],
                        vrange[1],
                        float(p.get("deal_threshold", 1.0)),
                        int(p.get("near_expiry_days", 3)),
                        json.dumps(p.get("aliases", []), ensure_ascii=False),
                        json.dumps(p.get("exclude_keywords", []), ensure_ascii=False),
                        ts,
                    ),
                )
        return len(products)

    def list_standard_products(self) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT * FROM standard_products ORDER BY brand, id").fetchall()
        result: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["aliases"] = json.loads(d.pop("aliases_json"))
            d["exclude_keywords"] = json.loads(d.pop("exclude_keywords_json"))
            result.append(d)
        return result

    # ---------- 2. 爬蟲文章入庫與 Hash 增量去重 ----------

    def upsert_post(self, article: dict[str, Any]) -> str:
        """
        寫入或更新單篇 PTT 文章，並自動決定是否需要送 AI 解析。
        回傳狀態：'inserted_pending' | 'inserted_skipped_sold' | 'updated_pending'
                | 'closed_without_ai' | 'unchanged'
        """
        post_id = article["post_id"]
        ts = now_iso()
        effective_status = article.get("effective_post_status") or article.get("title_status") or "active"
        content_hash = article.get("content_hash", "")
        posted_at = article.get("posted_at")
        posted_date = extract_date_str(posted_at)
        is_closed = effective_status in ("sold", "deleted")

        existing = self.conn.execute(
            """
            SELECT content_hash, effective_post_status, parse_status
            FROM ptt_posts
            WHERE post_id = ?
            """,
            (post_id,),
        ).fetchone()

        if existing is not None:
            same_hash = existing["content_hash"] == content_hash
            same_status = existing["effective_post_status"] == effective_status
            if same_hash and same_status:
                self.conn.execute(
                    "UPDATE ptt_posts SET last_checked_at = ? WHERE post_id = ?",
                    (ts, post_id),
                )
                return "unchanged"

            # 若文章已整篇售出或刪文，直接批次結案該篇 listings，無須呼叫 AI
            if is_closed:
                target_listing_status = "deleted" if effective_status == "deleted" else "sold"
                new_parse_status = (
                    existing["parse_status"]
                    if existing["parse_status"] == "done"
                    else "skipped_sold"
                )
                self._close_post_listings(post_id, target_listing_status, ts, reason="post_closed_rule")
                self._update_post_row(article, posted_date, effective_status, new_parse_status, ts)
                return "closed_without_ai"

            # 內文或推文有實質變動，重新標為 pending 等待 AI 重解
            self._update_post_row(article, posted_date, effective_status, "pending", ts)
            return "updated_pending"

        # 全新文章
        initial_parse_status = "skipped_sold" if is_closed else "pending"
        self.conn.execute(
            """
            INSERT INTO ptt_posts (
                post_id, url, title, article_meta_title, category, author,
                posted_at, posted_date, last_edited_at, edit_count,
                body_text, template_fields_json, currency_hints_json,
                author_pushes_json, total_pushes,
                title_status, author_push_status, effective_post_status,
                content_hash, parse_status, last_checked_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                post_id,
                article.get("url", ""),
                article.get("title", ""),
                article.get("article_meta_title", ""),
                article.get("category"),
                article.get("author", ""),
                posted_at,
                posted_date,
                article.get("last_edited_at"),
                int(article.get("edit_count", 0)),
                article.get("body_text", ""),
                json.dumps(article.get("template_fields", {}), ensure_ascii=False),
                json.dumps(article.get("currency_hints", []), ensure_ascii=False),
                json.dumps(article.get("author_pushes", []), ensure_ascii=False),
                int(article.get("total_pushes", 0)),
                article.get("title_status", "active"),
                article.get("author_push_status"),
                effective_status,
                content_hash,
                initial_parse_status,
                ts,
                ts,
                ts,
            ),
        )
        return "inserted_skipped_sold" if is_closed else "inserted_pending"

    def _update_post_row(
        self,
        article: dict[str, Any],
        posted_date: Optional[str],
        effective_status: str,
        parse_status: str,
        ts: str,
    ) -> None:
        self.conn.execute(
            """
            UPDATE ptt_posts SET
                title = ?,
                article_meta_title = ?,
                category = ?,
                author = ?,
                posted_at = ?,
                posted_date = ?,
                last_edited_at = ?,
                edit_count = ?,
                body_text = ?,
                template_fields_json = ?,
                currency_hints_json = ?,
                author_pushes_json = ?,
                total_pushes = ?,
                title_status = ?,
                author_push_status = ?,
                effective_post_status = ?,
                content_hash = ?,
                parse_status = ?,
                parse_error = CASE WHEN ? = 'pending' THEN NULL ELSE parse_error END,
                last_checked_at = ?,
                updated_at = ?
            WHERE post_id = ?
            """,
            (
                article.get("title", ""),
                article.get("article_meta_title", ""),
                article.get("category"),
                article.get("author", ""),
                article.get("posted_at"),
                posted_date,
                article.get("last_edited_at"),
                int(article.get("edit_count", 0)),
                article.get("body_text", ""),
                json.dumps(article.get("template_fields", {}), ensure_ascii=False),
                json.dumps(article.get("currency_hints", []), ensure_ascii=False),
                json.dumps(article.get("author_pushes", []), ensure_ascii=False),
                int(article.get("total_pushes", 0)),
                article.get("title_status", "active"),
                article.get("author_push_status"),
                effective_status,
                article.get("content_hash", ""),
                parse_status,
                parse_status,
                ts,
                ts,
                article["post_id"],
            ),
        )

    def _close_post_listings(
        self, post_id: str, new_status: str, ts: str, reason: str = ""
    ) -> int:
        rows = self.conn.execute(
            """
            SELECT id, unit_price_single, status
            FROM listings
            WHERE post_id = ? AND status IN ('available', 'pending')
            """,
            (post_id,),
        ).fetchall()
        for r in rows:
            self.conn.execute(
                """
                INSERT INTO listing_price_changes (
                    listing_id, post_id, old_price, new_price, old_status, new_status, reason, changed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    r["id"],
                    post_id,
                    r["unit_price_single"],
                    r["unit_price_single"],
                    r["status"],
                    new_status,
                    reason,
                    ts,
                ),
            )
            self.conn.execute(
                """
                UPDATE listings
                SET status = ?, status_changed_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_status, ts, ts, r["id"]),
            )
        return len(rows)

    def get_posts_pending_parse(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT * FROM ptt_posts
            WHERE parse_status = 'pending'
            ORDER BY posted_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        result: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["template_fields"] = json.loads(d.pop("template_fields_json"))
            d["currency_hints"] = json.loads(d.pop("currency_hints_json"))
            d["author_pushes"] = json.loads(d.pop("author_pushes_json"))
            result.append(d)
        return result

    def mark_post_parsed(self, post_id: str, parser_version: str) -> None:
        ts = now_iso()
        self.conn.execute(
            """
            UPDATE ptt_posts
            SET parse_status = 'done', parser_version = ?, parse_error = NULL, parsed_at = ?, updated_at = ?
            WHERE post_id = ?
            """,
            (parser_version, ts, ts, post_id),
        )

    def mark_post_failed(self, post_id: str, error_msg: str) -> None:
        ts = now_iso()
        self.conn.execute(
            """
            UPDATE ptt_posts
            SET parse_status = 'failed', parse_error = ?, updated_at = ?
            WHERE post_id = ?
            """,
            (error_msg[:500], ts, post_id),
        )

    def get_summary(self) -> dict[str, Any]:
        products_cnt = self.conn.execute("SELECT COUNT(*) FROM standard_products").fetchone()[0]
        posts_cnt = self.conn.execute("SELECT COUNT(*) FROM ptt_posts").fetchone()[0]
        listings_cnt = self.conn.execute("SELECT COUNT(*) FROM listings").fetchone()[0]

        parse_dist = {
            r["parse_status"]: r["cnt"]
            for r in self.conn.execute(
                "SELECT parse_status, COUNT(*) AS cnt FROM ptt_posts GROUP BY parse_status"
            ).fetchall()
        }
        status_dist = {
            r["effective_post_status"]: r["cnt"]
            for r in self.conn.execute(
                "SELECT effective_post_status, COUNT(*) AS cnt FROM ptt_posts GROUP BY effective_post_status"
            ).fetchall()
        }
        date_range = self.conn.execute(
            "SELECT MIN(posted_date) AS min_d, MAX(posted_date) AS max_d FROM ptt_posts"
        ).fetchone()

        return {
            "db_path": str(self.db_path),
            "standard_products": products_cnt,
            "ptt_posts_total": posts_cnt,
            "listings_total": listings_cnt,
            "date_range": [date_range["min_d"], date_range["max_d"]],
            "parse_status_distribution": parse_dist,
            "effective_post_status_distribution": status_dist,
        }


def import_sample_jsonl_files(db: EcouponDB, samples_dir: Path) -> dict[str, int]:
    """將 samples 目錄下的真實抓取 JSONL 匯入 SQLite 並回傳統計結果。"""
    from collections import Counter

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from backend.scraper import (  # noqa: E402
        combine_post_status,
        detect_author_push_status,
        detect_currency_hints,
        detect_title_status,
        parse_category,
    )

    counts: Counter[str] = Counter()
    files = [
        samples_dir / "two_weeks_articles.jsonl",
        samples_dir / "holdout_articles.jsonl",
    ]
    with db.conn:
        for path in files:
            if not path.exists():
                continue
            with path.open("r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    row = json.loads(line)
                    # 若是舊版抓取格式（two_weeks），用最新規則補齊狀態與標題欄位
                    idx_title = row.get("index_title") or row.get("title", "")
                    meta_title = row.get("article_meta_title") or row.get("title", "")
                    it_st = detect_title_status(idx_title, bool(row.get("is_deleted")))
                    mt_st = detect_title_status(meta_title, bool(row.get("is_deleted")))
                    ps_st = detect_author_push_status(row.get("author_pushes", []))
                    eff_st = combine_post_status(bool(row.get("is_deleted")), it_st, mt_st, ps_st)

                    row["title"] = idx_title
                    row["article_meta_title"] = meta_title
                    row["category"] = parse_category(idx_title) or row.get("category")
                    row["title_status"] = it_st
                    row["author_push_status"] = ps_st
                    row["effective_post_status"] = eff_st
                    row["currency_hints"] = row.get("currency_hints") or detect_currency_hints(
                        idx_title, row.get("body_text", "")
                    )

                    outcome = db.upsert_post(row)
                    counts[outcome] += 1
    return dict(counts)


def main() -> int:
    parser = argparse.ArgumentParser(description="PTT e-coupon SQLite 資料庫初始化與測試工具")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH, help="SQLite 檔案路徑")
    parser.add_argument("--import-samples", action="store_true", help="匯入四週真實樣本文章測試去重與入庫")
    args = parser.parse_args()

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    with EcouponDB(args.db) as db:
        n_prod = db.sync_products_from_json()
        print(f"已同步標準商品主檔：{n_prod} 項。")

        if args.import_samples:
            samples_dir = Path(__file__).resolve().parent / "samples"
            first_run = import_sample_jsonl_files(db, samples_dir)
            print("第 1 次匯入結果：", json.dumps(first_run, ensure_ascii=False))
            second_run = import_sample_jsonl_files(db, samples_dir)
            print("第 2 次重跑去重驗證：", json.dumps(second_run, ensure_ascii=False))

        print("資料庫摘要：", json.dumps(db.get_summary(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
