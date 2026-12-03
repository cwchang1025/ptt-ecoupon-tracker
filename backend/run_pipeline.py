"""
PTT e-coupon 一鍵全流程排程主控腳本（run_pipeline.py）

適合本機測試與 GitHub Actions 定時排程執行：
  1. [可選] 抓取 PTT e-coupon 最新 N 頁列表，將新文與變動文入庫（同時批次同步按 T 改標題的售出狀態）
  2. [可選] 呼叫 AI 解析資料庫中 parse_status='pending' 的文章
  3. 執行 processor.py（superseded / is_repost / 滾動 7 天離群過濾 / 每日行情表）
  4. 執行 exporter.py（輸出 data/listings.json、data/trends.json 與 data/live-data.js）

用法範例：
    # 僅重算並匯出目前資料庫裡已解析好的資料（完全離線，0 API 呼叫）
    python backend/run_pipeline.py --skip-scrape --skip-parse

    # 完整定時排程跑一次（抓最新 4 頁 + 最多解析 30 篇新文 + 重算 + 匯出）
    python backend/run_pipeline.py --pages 4 --parse-limit 30
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.db import DEFAULT_DB_PATH, EcouponDB  # noqa: E402

TAIWAN_TZ = timezone(timedelta(hours=8))
from backend.exporter import DEFAULT_EXPORT_DIR, export_frontend_data  # noqa: E402
from backend.parser import (  # noqa: E402
    LLMParserClient,
    build_parse_prompt,
    save_parsed_listings,
)
from backend.processor import run_all_processing  # noqa: E402
from backend.scraper import PttScraper, filter_trade_entries  # noqa: E402


def step_scrape(db: EcouponDB, pages: int = 4, delay: float = 0.8) -> dict[str, int]:
    from collections import Counter

    counts: Counter[str] = Counter()
    with PttScraper(min_delay=delay) as scraper:
        entries = scraper.fetch_recent_entries(pages=pages)
        targets = filter_trade_entries(entries, include_sold=True)
        for entry in targets:
            assert entry.url is not None
            # 若列表標題已經標記售出且資料庫已有該篇，可直接結案免抓內頁
            if entry.title_status == "sold" and entry.post_id:
                row = db.conn.execute(
                    "SELECT post_id FROM ptt_posts WHERE post_id = ?", (entry.post_id,)
                ).fetchone()
                if row is not None:
                    with db.conn:
                        outcome = db.upsert_post(
                            {
                                "post_id": entry.post_id,
                                "url": entry.url,
                                "title": entry.title,
                                "author": entry.author,
                                "category": entry.category,
                                "title_status": "sold",
                                "effective_post_status": "sold",
                                "content_hash": f"sold:{entry.title}",
                            }
                        )
                    counts[outcome] += 1
                    continue

            article = scraper.fetch_article(entry.url, fallback_entry=entry)
            with db.conn:
                outcome = db.upsert_post(asdict(article))
            counts[outcome] += 1
    return dict(counts)


def step_parse(
    db: EcouponDB,
    limit: int = 25,
    provider: str | None = None,
    model: str | None = None,
    delay: float = 1.2,
) -> dict[str, int]:
    products = db.list_standard_products()
    products_by_id = {p["id"]: p for p in products}
    pending = db.get_posts_pending_parse(limit=limit)
    if not pending:
        return {"parsed_ok": 0, "parsed_fail": 0}

    ok_cnt = 0
    fail_cnt = 0
    with LLMParserClient(provider=provider, model=model) as llm:
        if not llm.api_key and "localhost" not in llm.base_url and "127.0.0.1" not in llm.base_url:
            raise RuntimeError("找不到 AI API Key，請先設定 backend/.env 或 backend/backend.env")
        for idx, post in enumerate(pending, start=1):
            sys_p, usr_p = build_parse_prompt(post, products)
            try:
                parsed = llm.call_json(sys_p, usr_p)
                save_parsed_listings(db, post, parsed, products_by_id)
                ok_cnt += 1
            except Exception as exc:
                with db.conn:
                    db.mark_post_failed(post["post_id"], str(exc))
                fail_cnt += 1
            if idx < len(pending) and delay > 0:
                time.sleep(delay)

    return {"parsed_ok": ok_cnt, "parsed_fail": fail_cnt}


def should_skip_idle_export(
    out_dir: Path,
    scrape_report: dict[str, int] | None,
    parse_report: dict[str, int] | None,
) -> tuple[bool, str]:
    """
    看板唯讀或暫無任何新文章／異動時，避免每 30 分鐘只因時間戳變動而重複寫檔與觸發部署。
    每日換日時仍會自動匯出一次，確保商品「剩餘效期天數」準確。
    """
    listings_path = out_dir / "listings.json"
    if not listings_path.exists():
        return False, "listings.json 不存在"

    site_root = out_dir.parent
    if out_dir.name == "data" and (
        not (site_root / "sitemap.xml").exists() or not (site_root / "p").exists()
    ):
        return False, "缺少靜態 SEO 頁或 sitemap.xml"

    scrape_changed = (
        sum(v for k, v in scrape_report.items() if k != "unchanged")
        if scrape_report
        else 0
    )
    parse_changed = int(parse_report.get("parsed_ok", 0)) if parse_report else 0
    if scrape_changed > 0 or parse_changed > 0:
        return False, f"有新資料異動（scrape={scrape_changed}, parsed={parse_changed}）"

    try:
        existing = json.loads(listings_path.read_text(encoding="utf-8"))
        gen_ts = existing.get("generatedAt")
        if not gen_ts:
            return False, "既有檔缺少 generatedAt"
        gen_date = datetime.fromisoformat(gen_ts).astimezone(TAIWAN_TZ).date()
        today_tw = datetime.now(TAIWAN_TZ).date()
        if gen_date < today_tw:
            return False, f"跨日更新效期天數（上次匯出 {gen_date}，今日 {today_tw}）"
    except Exception:
        return False, "無法讀取既有 listings.json 時間戳"

    return True, "看板無新文章或異動且今日已匯出"


def main() -> int:
    parser = argparse.ArgumentParser(description="PTT e-coupon 全流程管線（抓取 -> 解析 -> 計算 -> 匯出）")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_EXPORT_DIR)
    parser.add_argument("--pages", type=int, default=4, help="抓取最新列表頁數")
    parser.add_argument("--parse-limit", type=int, default=25, help="本輪最多 AI 解析篇數")
    parser.add_argument("--provider", default=None)
    parser.add_argument("--model", default=None)
    parser.add_argument("--skip-scrape", action="store_true", help="跳過抓取 PTT")
    parser.add_argument("--skip-parse", action="store_true", help="跳過 AI 解析")
    parser.add_argument(
        "--skip-export-if-idle",
        action="store_true",
        help="若抓取與解析皆無任何資料異動且今日已匯出，略過重複寫檔以避免空轉 commit",
    )
    args = parser.parse_args()

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    report: dict[str, object] = {}
    scrape_res: dict[str, int] | None = None
    parse_res: dict[str, int] | None = None

    with EcouponDB(args.db) as db:
        db.sync_products_from_json()

        if not args.skip_scrape:
            print(f"[1/4] 抓取 PTT e-coupon 最新 {args.pages} 頁...")
            scrape_res = step_scrape(db, pages=args.pages)
            report["scrape"] = scrape_res
        else:
            print("[1/4] 略過抓取步驟。")

        if not args.skip_parse:
            print(f"[2/4] AI 解析待處理文章（上限 {args.parse_limit} 篇）...")
            parse_res = step_parse(
                db, limit=args.parse_limit, provider=args.provider, model=args.model
            )
            report["parse"] = parse_res
        else:
            print("[2/4] 略過 AI 解析步驟。")

        if args.skip_export_if_idle and not args.skip_scrape:
            should_skip, reason = should_skip_idle_export(args.out_dir, scrape_res, parse_res)
            if should_skip:
                print(f"[3/4] {reason}，略過重算與靜態匯出（節省無意義部署）。")
                report["export_skipped"] = True
                report["export_skip_reason"] = reason
                print("\n管線執行摘要：")
                print(json.dumps(report, ensure_ascii=False, indent=2))
                return 0

        print("[3/4] 執行去重、is_repost 與滾動 7 天離群行情計算...")
        report["process"] = run_all_processing(db)

        print("[4/4] 匯出前端靜態資料...")
        report["export"] = export_frontend_data(db, export_dir=args.out_dir)

    print("\n管線執行摘要：")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
