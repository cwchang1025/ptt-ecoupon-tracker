"""
抓取 PTT e-coupon 指定時間窗（預設最近 14 天）的列表與交易文章，供格式分析與驗證集評估。

用法：
    # 最近兩週（訓練集）
    python backend/crawl_two_weeks.py --days 14

    # 驗證集：以訓練集起點為終點，再往前抓 14 天，並保留原始 HTML
    python backend/crawl_two_weeks.py --days 14 --prefix holdout \
        --anchor-index backend/samples/two_weeks_index.json --save-raw

特點：
1. 從 post_id (M.<unix_ts>.A.xxx) 取得精準發文時間，往回翻頁直到超出時間窗。
2. 禮貌控制併發與速率（預設最多 4 併發、約每 0.28 秒一次請求），遇 429/5xx 自動退避。
3. JSONL 斷點續傳；可選擇另存原始 HTML 以便事後檢查清洗是否誤刪內容。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
import time
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Optional

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.scraper import (  # noqa: E402
    BOARD_NAME,
    DEFAULT_HEADERS,
    POST_ID_TS_RE,
    TAIWAN_TZ,
    IndexEntry,
    PttScraper,
    filter_trade_entries,
)


def get_entry_ts(entry: IndexEntry) -> Optional[int]:
    if not entry.post_id:
        return None
    m = POST_ID_TS_RE.match(entry.post_id)
    return int(m.group(1)) if m else None


def fmt_ts(ts: Optional[int]) -> str:
    return datetime.fromtimestamp(ts, tz=TAIWAN_TZ).isoformat() if ts else "-"


def collect_index_window(
    scraper: PttScraper,
    days: int = 14,
    end_ts: Optional[int] = None,
    max_pages: int = 220,
) -> dict:
    """
    往回翻頁收集時間窗 [window_start, window_end) 內的列表條目。
    end_ts 未指定時，以第一頁最新文章時間為終點（含）。
    """
    all_entries: list[IndexEntry] = []
    seen_ids: set[str] = set()
    next_url: Optional[str] = scraper.index_url
    window_end: Optional[int] = end_ts
    window_start: Optional[int] = end_ts - days * 86400 if end_ts else None
    pages_scanned = 0

    while next_url and pages_scanned < max_pages:
        page_entries, prev_url = scraper.fetch_index_page(next_url)
        pages_scanned += 1

        page_ts = [ts for e in page_entries if (ts := get_entry_ts(e)) is not None]
        if window_end is None and page_ts:
            window_end = max(page_ts) + 1
            window_start = window_end - days * 86400
        if window_start is not None and pages_scanned == 1:
            print(f"時間窗：{fmt_ts(window_start)} ～ {fmt_ts(window_end)}")

        older_on_page = 0
        valid_on_page = 0
        for entry in page_entries:
            ts = get_entry_ts(entry)
            if ts is not None:
                valid_on_page += 1
                if window_start is not None and ts < window_start:
                    older_on_page += 1
                    continue
                if window_end is not None and ts >= window_end:
                    continue
            elif window_end is not None and end_ts is not None:
                # 已刪除文章沒有 post_id，無法判斷時間；指定終點時一律略過
                continue
            if entry.post_id:
                if entry.post_id in seen_ids:
                    continue
                seen_ids.add(entry.post_id)
            all_entries.append(entry)

        if pages_scanned % 20 == 0 or pages_scanned == 1:
            print(f"  已掃描 {pages_scanned} 頁，時間窗內累計 {len(all_entries)} 筆...")

        if window_start is not None and valid_on_page > 0 and older_on_page == valid_on_page:
            print(f"第 {pages_scanned} 頁已全數早於時間窗起點，停止翻頁。")
            break

        next_url = prev_url

    return {
        "pages_scanned": pages_scanned,
        "window_start_ts": window_start,
        "window_end_ts": window_end,
        "entries": all_entries,
    }


async def fetch_articles_batch(
    targets: list[IndexEntry],
    jsonl_path: Path,
    raw_path: Optional[Path] = None,
    concurrency: int = 4,
    min_interval: float = 0.28,
) -> int:
    existing_ids: set[str] = set()
    if jsonl_path.exists():
        with jsonl_path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                    if row.get("post_id"):
                        existing_ids.add(row["post_id"])
                except json.JSONDecodeError:
                    continue

    todo = [e for e in targets if e.post_id and e.post_id not in existing_ids and e.url]
    print(
        f"目標文章 {len(targets)} 篇，已存在快取 {len(existing_ids)} 篇，本次需抓取 {len(todo)} 篇。"
    )
    if not todo:
        return 0

    sem = asyncio.Semaphore(concurrency)
    rate_lock = asyncio.Lock()
    write_lock = asyncio.Lock()
    last_req_ts = 0.0
    completed = 0
    start_t = time.monotonic()

    helper = PttScraper()
    jsonl_path.parent.mkdir(parents=True, exist_ok=True)

    async with httpx.AsyncClient(
        headers=DEFAULT_HEADERS,
        cookies={"over18": "1"},
        timeout=20.0,
        follow_redirects=True,
    ) as client:
        with jsonl_path.open("a", encoding="utf-8") as out_f:
            raw_f = raw_path.open("a", encoding="utf-8") if raw_path else None
            try:

                async def worker(entry: IndexEntry) -> None:
                    nonlocal last_req_ts, completed
                    assert entry.url is not None
                    async with sem:
                        resp: Optional[httpx.Response] = None
                        for attempt in range(1, 4):
                            async with rate_lock:
                                now = time.monotonic()
                                wait = (last_req_ts + min_interval + random.uniform(0.0, 0.12)) - now
                                if wait > 0:
                                    await asyncio.sleep(wait)
                                last_req_ts = time.monotonic()
                            try:
                                resp = await client.get(entry.url)
                                if resp.status_code in (429, 500, 502, 503, 504):
                                    await asyncio.sleep((2 ** attempt) + random.uniform(0.5, 1.5))
                                    continue
                                break
                            except httpx.HTTPError:
                                await asyncio.sleep((2 ** attempt) + random.uniform(0.5, 1.2))

                        if resp is None:
                            return

                        html = resp.text if resp.status_code != 404 else ""
                        detail = helper.parse_article_response(
                            html, resp.status_code, entry.url, fallback_entry=entry
                        )
                        record = asdict(detail)
                        record["index_title"] = entry.title
                        record["index_push_count"] = entry.push_count

                        async with write_lock:
                            out_f.write(json.dumps(record, ensure_ascii=False) + "\n")
                            out_f.flush()
                            if raw_f is not None:
                                raw_f.write(
                                    json.dumps(
                                        {
                                            "post_id": detail.post_id,
                                            "http_status": resp.status_code,
                                            "html": html,
                                        },
                                        ensure_ascii=False,
                                    )
                                    + "\n"
                                )
                                raw_f.flush()
                            completed += 1
                            if completed % 100 == 0 or completed == len(todo):
                                elapsed = time.monotonic() - start_t
                                rate = completed / elapsed if elapsed > 0 else 0
                                print(
                                    f"  進度：{completed}/{len(todo)} 篇 ({elapsed:.1f}s, {rate:.1f} 篇/秒)"
                                )

                await asyncio.gather(*(worker(e) for e in todo))
            finally:
                if raw_f is not None:
                    raw_f.close()

    helper.close()
    return completed


def main() -> int:
    parser = argparse.ArgumentParser(description="抓取 PTT e-coupon 指定時間窗文章")
    parser.add_argument("--days", type=int, default=14, help="時間窗天數（預設 14 天）")
    parser.add_argument("--prefix", default="two_weeks", help="輸出檔名前綴（預設 two_weeks）")
    parser.add_argument(
        "--anchor-index",
        type=Path,
        default=None,
        help="以另一份列表快取的時間窗起點作為本次終點（用於抓取相鄰的前一段時間）",
    )
    parser.add_argument("--end-ts", type=int, default=None, help="直接指定時間窗終點（Unix 秒）")
    parser.add_argument("--max-pages", type=int, default=220, help="列表最大翻頁上限")
    parser.add_argument("--index-only", action="store_true", help="僅掃描列表頁，不抓內文")
    parser.add_argument("--refresh-index", action="store_true", help="強制重新掃描列表頁")
    parser.add_argument("--save-raw", action="store_true", help="另存原始 HTML")
    parser.add_argument("--concurrency", type=int, default=4, help="內文抓取最大併發數")
    args = parser.parse_args()

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    samples_dir = Path(__file__).resolve().parent / "samples"
    samples_dir.mkdir(parents=True, exist_ok=True)
    index_path = samples_dir / f"{args.prefix}_index.json"
    jsonl_path = samples_dir / f"{args.prefix}_articles.jsonl"
    raw_path = samples_dir / f"{args.prefix}_raw.jsonl" if args.save_raw else None

    end_ts = args.end_ts
    if end_ts is None and args.anchor_index is not None:
        anchor = json.loads(args.anchor_index.read_text(encoding="utf-8"))
        end_ts = anchor.get("window_start_ts") or anchor.get("cutoff_ts")
        if not end_ts:
            raise SystemExit("anchor index 中找不到 window_start_ts / cutoff_ts")
        print(f"以 {args.anchor_index.name} 的起點 {fmt_ts(end_ts)} 作為本次終點。")

    if index_path.exists() and not args.refresh_index:
        print(f"重用已存在的列表快取：{index_path}")
        cached = json.loads(index_path.read_text(encoding="utf-8"))
        entries = [IndexEntry(**e) for e in cached["entries"]]
    else:
        with PttScraper(min_delay=0.35, jitter=0.15) as scraper:
            print(f"開始掃描 PTT {BOARD_NAME} 列表頁（{args.days} 天時間窗）...")
            info = collect_index_window(
                scraper, days=args.days, end_ts=end_ts, max_pages=args.max_pages
            )
        entries = info["entries"]
        cat_counts: dict[str, int] = {}
        for e in entries:
            key = "(已刪除)" if e.is_deleted else (e.category or "(無分類)")
            cat_counts[key] = cat_counts.get(key, 0) + 1
        trade_targets_tmp = filter_trade_entries(entries)
        payload = {
            "board": BOARD_NAME,
            "days": args.days,
            "scraped_at": datetime.now(TAIWAN_TZ).isoformat(),
            "pages_scanned": info["pages_scanned"],
            "window_start_ts": info["window_start_ts"],
            "window_end_ts": info["window_end_ts"],
            "total_entries": len(entries),
            "trade_target_count": len(trade_targets_tmp),
            "category_distribution": cat_counts,
            "entries": [asdict(e) for e in entries],
        }
        index_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(
            f"列表掃描完成：翻 {info['pages_scanned']} 頁，時間窗內 {len(entries)} 筆，"
            f"交易目標文 {len(trade_targets_tmp)} 篇。"
        )
        print("分類統計：", json.dumps(cat_counts, ensure_ascii=False))

    if args.index_only:
        return 0

    trade_targets = filter_trade_entries(entries)
    asyncio.run(
        fetch_articles_batch(
            trade_targets,
            jsonl_path=jsonl_path,
            raw_path=raw_path,
            concurrency=args.concurrency,
        )
    )
    print(f"全部完成！內文：{jsonl_path}" + (f"；原始 HTML：{raw_path}" if raw_path else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
