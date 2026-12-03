"""
PTT e-coupon 資料清洗與歷史行情計算引擎（processor.py）

核心職責（皆為冪等設計，可隨時重跑重算）：
1. 庫存去重（superseded）：同賣家 7 天內針對同商品（且同效期或補效期）重發新文時，
   自動將舊文標為 superseded，確保庫存清單只保留最新報價與剩餘數量。
2. 原地重貼防洗（is_repost）：同賣家 7 天內同商品、同價格、同效期且舊文未售出，
   新文標為 is_repost=1（照常顯示在架上供買家聯繫，但排除於歷史行情曲線）。
3. 滾動 7 天中位數 / MAD 離群過濾 ＋ 每日行情統計（daily_price_stats）：
   計算每日 min / P25 / median / avg / P75 / max 與 n_raw / n_used / n_excluded。

CLI 用法：
    python backend/processor.py
    python backend/processor.py --self-test
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.db import DEFAULT_DB_PATH, EcouponDB, now_iso  # noqa: E402

RULE_VERSION = "v1.0"
REPOST_WINDOW_DAYS = 7


def percentile(sorted_vals: list[float], p: float) -> float:
    """線性插值百分位數（p 介於 0.0～1.0），需傳入已排序的非空陣列。"""
    n = len(sorted_vals)
    if n == 1:
        return sorted_vals[0]
    k = (n - 1) * p
    f = int(k)
    c = min(f + 1, n - 1)
    if f == c:
        return sorted_vals[f]
    return sorted_vals[f] + (sorted_vals[c] - sorted_vals[f]) * (k - f)


def parse_iso_date(s: Optional[str]) -> Optional[date]:
    if not s or len(s) < 10:
        return None
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        return None


def apply_superseded_and_repost(db: EcouponDB, window_days: int = REPOST_WINDOW_DAYS) -> dict[str, int]:
    """
    掃描所有 listings，依發文時間由舊到新處理同賣家跨日重發：
      - 同賣家 + 同商品 + 同效期（或其中一方無效期）於 window_days 內重發：
        舊紀錄若仍為 available/pending -> 標為 superseded。
      - 若價格與效期完全相同且舊紀錄未售出 -> 新紀錄標為 is_repost = 1。
    """
    rows = db.conn.execute(
        """
        SELECT id, post_id, author, standard_product_id, title,
               unit_price_single, expiry_date, status, posted_at, posted_date
        FROM listings
        ORDER BY posted_at ASC, id ASC
        """
    ).fetchall()

    # 按 (author, 商品鍵) 分群
    groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        d = dict(r)
        author = (d.get("author") or "").strip().lower()
        if not author:
            continue
        item_key = d["standard_product_id"] or f"raw:{d['title'].strip().lower()}"
        groups[(author, item_key)].append(d)

    superseded_ids: list[tuple[str, str, Optional[float], str]] = []
    repost_ids: set[str] = set()
    ts = now_iso()

    for _, items in groups.items():
        if len(items) < 2:
            continue
        for i in range(1, len(items)):
            cur = items[i]
            cur_d = parse_iso_date(cur.get("posted_date"))
            if not cur_d:
                continue

            # 往回找同一賣家最近 window_days 內的上一篇不同文章紀錄
            for j in range(i - 1, -1, -1):
                prev = items[j]
                if prev["post_id"] == cur["post_id"]:
                    continue
                prev_d = parse_iso_date(prev.get("posted_date"))
                if not prev_d:
                    continue
                day_gap = (cur_d - prev_d).days
                if day_gap > window_days:
                    break

                same_expiry = (
                    prev["expiry_date"] == cur["expiry_date"]
                    or prev["expiry_date"] is None
                    or cur["expiry_date"] is None
                )
                if not same_expiry:
                    continue

                # 1. 舊文若仍標示販售中／洽中，自動標為 superseded 取代
                if prev["status"] in ("available", "pending"):
                    superseded_ids.append(
                        (prev["id"], prev["post_id"], prev["unit_price_single"], prev["status"])
                    )
                    prev["status"] = "superseded"

                    # 2. 若價格與效期都沒變且舊文未售出 -> 視為原地重貼（is_repost）
                    if (
                        prev["expiry_date"] == cur["expiry_date"]
                        and prev["unit_price_single"] is not None
                        and prev["unit_price_single"] == cur["unit_price_single"]
                    ):
                        repost_ids.add(cur["id"])
                break

    with db.conn:
        db.conn.execute("UPDATE listings SET is_repost = 0")
        for lid in repost_ids:
            db.conn.execute(
                "UPDATE listings SET is_repost = 1, updated_at = ? WHERE id = ?",
                (ts, lid),
            )
        for lid, pid, old_price, old_status in superseded_ids:
            db.conn.execute(
                """
                UPDATE listings
                SET status = 'superseded', status_changed_at = ?, updated_at = ?
                WHERE id = ? AND status IN ('available', 'pending')
                """,
                (ts, ts, lid),
            )
            db.conn.execute(
                """
                INSERT INTO listing_price_changes (
                    listing_id, post_id, old_price, new_price, old_status, new_status, reason, changed_at
                ) VALUES (?, ?, ?, ?, ?, 'superseded', 'superseded_by_newer_post', ?)
                """,
                (lid, pid, old_price, old_price, old_status, ts),
            )

    return {
        "superseded_marked": len(superseded_ids),
        "repost_marked": len(repost_ids),
    }


def recompute_daily_price_stats(db: EcouponDB) -> dict[str, int]:
    """
    從逐筆 listings 重算 daily_price_stats：
      1. 僅採用 standard_product_id 非空、exclude_from_trend=0、is_repost=0 的有效常態報價。
      2. 同賣家、同標準商品、同一天最多計 1 票（取最新價格）。
      3. 以過去滾動 7 天（含當日）中位數＋MAD 搭配商品 deal_threshold 過濾極端離群值。
    """
    products = {p["id"]: p for p in db.list_standard_products()}

    rows = db.conn.execute(
        """
        SELECT id, post_id, author, standard_product_id, unit_price_single,
               posted_date, posted_at, exclude_from_trend, is_repost
        FROM listings
        WHERE standard_product_id IS NOT NULL
          AND unit_price_single IS NOT NULL
          AND posted_date IS NOT NULL
        ORDER BY posted_at ASC, id ASC
        """
    ).fetchall()

    # 統計每日原始筆數（含排除）與候選有效樣本（同賣家同日去重）
    raw_counts: dict[tuple[str, str], int] = defaultdict(int)
    daily_author_latest: dict[tuple[str, str, str], float] = {}

    for r in rows:
        std_id = r["standard_product_id"]
        p_date = r["posted_date"]
        raw_counts[(std_id, p_date)] += 1

        if r["exclude_from_trend"] or r["is_repost"]:
            continue
        author = (r["author"] or r["post_id"]).strip().lower()
        daily_author_latest[(std_id, p_date, author)] = float(r["unit_price_single"])

    # 按商品 -> 日期 -> 樣本價格清單整理
    by_prod_date: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    for (std_id, p_date, _), price in daily_author_latest.items():
        by_prod_date[std_id][p_date].append(price)

    ts = now_iso()
    rows_written = 0
    total_outliers = 0

    with db.conn:
        db.conn.execute("DELETE FROM daily_price_stats")

        for std_id, date_map in by_prod_date.items():
            prod = products.get(std_id)
            if not prod:
                continue
            decimals = int(prod.get("decimals", 1))
            deal_threshold = float(prod.get("deal_threshold", 1.0))

            all_dates = sorted(date_map.keys())
            for d_str in all_dates:
                d_obj = parse_iso_date(d_str)
                day_prices = date_map[d_str]
                if not day_prices or d_obj is None:
                    continue

                # 收集滾動 7 天（含當日）價格基準
                win_start = (d_obj - timedelta(days=6)).isoformat()
                rolling_prices: list[float] = []
                for other_d, p_list in date_map.items():
                    if win_start <= other_d <= d_str:
                        rolling_prices.extend(p_list)

                # 滾動樣本 >= 4 筆時啟用中位數 + MAD 離群過濾
                used_prices: list[float]
                if len(rolling_prices) >= 4:
                    roll_med = statistics.median(rolling_prices)
                    abs_devs = [abs(x - roll_med) for x in rolling_prices]
                    mad = statistics.median(abs_devs)
                    # 容忍帶：取 3 * 1.4826 * MAD 與 4 * deal_threshold 的較大值
                    tol = max(3.0 * 1.4826 * mad, deal_threshold * 4.0)
                    used_prices = [x for x in day_prices if abs(x - roll_med) <= tol]
                    if not used_prices:
                        used_prices = day_prices
                else:
                    used_prices = day_prices

                n_raw = raw_counts[(std_id, d_str)]
                n_used = len(used_prices)
                n_excluded = max(0, n_raw - n_used)
                total_outliers += max(0, len(day_prices) - n_used)

                s_vals = sorted(used_prices)
                min_p = round(s_vals[0], decimals)
                max_p = round(s_vals[-1], decimals)
                p25 = round(percentile(s_vals, 0.25), decimals)
                med = round(statistics.median(s_vals), decimals)
                p75 = round(percentile(s_vals, 0.75), decimals)
                avg_p = round(sum(s_vals) / n_used, decimals)

                db.conn.execute(
                    """
                    INSERT INTO daily_price_stats (
                        standard_product_id, stat_date,
                        min_price, p25, median, avg_price, p75, max_price,
                        n_raw, n_used, n_excluded, rule_version, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        std_id,
                        d_str,
                        min_p,
                        p25,
                        med,
                        avg_p,
                        p75,
                        max_p,
                        n_raw,
                        n_used,
                        n_excluded,
                        RULE_VERSION,
                        ts,
                    ),
                )
                rows_written += 1

    return {
        "daily_stats_rows": rows_written,
        "rolling_outliers_dropped": total_outliers,
    }


def run_all_processing(db: EcouponDB) -> dict[str, Any]:
    dedup = apply_superseded_and_repost(db)
    stats = recompute_daily_price_stats(db)
    return {**dedup, **stats}


def run_self_test() -> None:
    """用記憶體 SQLite 驗證 superseded、is_repost 與滾動 7 天離群過濾。"""
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        with EcouponDB(db_path) as db:
            db.sync_products_from_json()
            ts = now_iso()
            # 建立 3 篇模擬貼文（同賣家 Day 1 與 Day 3 原價重貼，加上一筆極端離群值）
            for pid, author, pdate, pat in [
                ("M.1.A.1", "alice", "2026-11-10", "2026-11-10T10:00:00+08:00"),
                ("M.2.A.2", "alice", "2026-11-12", "2026-11-12T10:00:00+08:00"),
                ("M.3.A.3", "bob", "2026-11-12", "2026-11-12T11:00:00+08:00"),
                ("M.4.A.4", "carol", "2026-11-12", "2026-11-12T12:00:00+08:00"),
                ("M.5.A.5", "dave", "2026-11-12", "2026-11-12T13:00:00+08:00"),
                ("M.6.A.6", "outlier", "2026-11-12", "2026-11-12T14:00:00+08:00"),
            ]:
                db.conn.execute(
                    """
                    INSERT INTO ptt_posts (post_id, url, title, author, posted_at, posted_date, last_checked_at, created_at, updated_at)
                    VALUES (?, '', 't', ?, ?, ?, ?, ?, ?)
                    """,
                    (pid, author, pat, pdate, ts, ts, ts),
                )

            samples = [
                ("L1", "M.1.A.1", "alice", 62.0, "2026-11-10", "2026-11-10T10:00:00+08:00"),
                ("L2", "M.2.A.2", "alice", 62.0, "2026-11-12", "2026-11-12T10:00:00+08:00"),  # 原價重貼 -> is_repost=1, L1 -> superseded
                ("L3", "M.3.A.3", "bob", 60.0, "2026-11-12", "2026-11-12T11:00:00+08:00"),
                ("L4", "M.4.A.4", "carol", 61.0, "2026-11-12", "2026-11-12T12:00:00+08:00"),
                ("L5", "M.5.A.5", "dave", 63.0, "2026-11-12", "2026-11-12T13:00:00+08:00"),
                ("L6", "M.6.A.6", "outlier", 89.0, "2026-11-12", "2026-11-12T14:00:00+08:00"),  # 離群高價應被滾動 MAD 剔除
            ]
            for lid, pid, author, price, pdate, pat in samples:
                db.conn.execute(
                    """
                    INSERT INTO listings (
                        id, post_id, author, standard_product_id, brand, title,
                        unit_price_single, expiry_date, status, posted_at, posted_date, created_at, updated_at
                    ) VALUES (?, ?, ?, 'fm-milk-936', '全家', '林鳳營鮮奶', ?, '2026-12-01', 'available', ?, ?, ?, ?)
                    """,
                    (lid, pid, author, price, pat, pdate, ts, ts),
                )
            db.conn.commit()

            res = run_all_processing(db)
            l1 = db.conn.execute("SELECT status FROM listings WHERE id='L1'").fetchone()["status"]
            l2 = db.conn.execute("SELECT is_repost FROM listings WHERE id='L2'").fetchone()["is_repost"]
            st = db.conn.execute(
                "SELECT * FROM daily_price_stats WHERE standard_product_id='fm-milk-936' AND stat_date='2026-11-12'"
            ).fetchone()

            assert l1 == "superseded", f"expected L1 superseded, got {l1}"
            assert l2 == 1, f"expected L2 is_repost=1, got {l2}"
            assert st["max_price"] == 63.0, f"expected outlier 89 dropped so max=63, got {st['max_price']}"
            assert st["median"] == 61.0, f"expected median=61, got {st['median']}"
            print("processor.py 自測全數通過：", json.dumps(res, ensure_ascii=False))


def main() -> int:
    parser = argparse.ArgumentParser(description="PTT e-coupon 去重與歷史行情計算")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    if args.self_test:
        run_self_test()
        return 0

    with EcouponDB(args.db) as db:
        db.sync_products_from_json()
        summary = run_all_processing(db)
        print("處理與行情計算完成：", json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
