"""
PTT e-coupon 靜態資料匯出器（exporter.py）

嚴格隱私與版權原則：
- 絕不匯出 ptt_posts.body_text 原始內文、推文個資、LINE ID 或電話號碼。
- 僅匯出結構化商品摘要、歷史行情統計與導回 PTT 原文的連結。

輸出檔案（預設寫入專案根目錄 data/）：
1. data/listings.json   - 供 Cloudflare Pages / HTTP 站點 fetch() 讀取
2. data/trends.json     - 標準商品歷史行情曲線（供前端圖表與比價）
3. data/live-data.js    - 封裝為 window.LIVE_DATA，讓本機雙擊 index.html（file://）也能免伺服器載入真實資料
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.db import DEFAULT_DB_PATH, EcouponDB  # noqa: E402

TAIWAN_TZ = timezone(timedelta(hours=8))
DEFAULT_EXPORT_DIR = Path(__file__).resolve().parent.parent / "data"

# 依品牌／分類對應的聯盟行銷備案池（免逐一綁單品，好維護且涵蓋冷門商品）
BRAND_AFFILIATE_FALLBACKS: dict[str, dict[str, Any]] = {
    "全家": {
        "platform": "蝦皮電子票券（聯盟預留）",
        "title": "全家官方即享券與咖啡・商品專區",
        "price": None,
        "badge": "相關官方即享券・免等站內信",
        "url": "#affiliate-shopee-fm",
    },
    "7-11": {
        "platform": "momo 電子票券（聯盟預留）",
        "title": "7-11 CITY CAFE 與超商即享券專區",
        "price": None,
        "badge": "相關官方電子券・即買即兌",
        "url": "#affiliate-momo-711",
    },
    "麥當勞": {
        "platform": "蝦皮 / Klook 即享券（聯盟預留）",
        "title": "麥當勞熱門單點與套餐即享券專區",
        "price": None,
        "badge": "相關官方票券備案・立即發條碼",
        "url": "#affiliate-mcd",
    },
    "星巴克": {
        "platform": "momo 電子票券（聯盟預留）",
        "title": "星巴克各面額飲料電子券專區",
        "price": None,
        "badge": "相關官方即享券・即買即用",
        "url": "#affiliate-sbux",
    },
    "點數/即享券": {
        "platform": "金融聯盟合作（預留）",
        "title": "超商・量販・行動支付高回饋信用卡整理",
        "price": None,
        "badge": "省錢族群日常消費回饋方案",
        "url": "#affiliate-cards",
    },
    "餐飲": {
        "platform": "Klook / KKday（聯盟預留）",
        "title": "品牌連鎖餐廳與 Buffet 電子餐券專區",
        "price": None,
        "badge": "相關餐飲票券備案",
        "url": "#affiliate-dining",
    },
    "電影/娛樂": {
        "platform": "KKday 電子票（聯盟預留）",
        "title": "全台影城團體電影優惠券專區",
        "price": None,
        "badge": "免運電子序號・現買現劃位",
        "url": "#affiliate-movie",
    },
}

DEFAULT_SIDEBAR_AFFILIATES = [
    {
        "id": "aff-1",
        "partner": "蝦皮電子票券（預留位）",
        "title": "超商咖啡・餐飲官方即享券備案",
        "subtitle": "PTT 缺貨或不想等站內信時，導向官方現貨比價",
        "cta": "前往比價範例",
        "badge": "官方即享券",
        "url": "#affiliate-shopee",
    },
    {
        "id": "aff-2",
        "partner": "Klook / KKday（預留位）",
        "title": "電影票・品牌餐券電子序號專區",
        "subtitle": "可串接旅遊與餐飲票券平台分潤連結",
        "cta": "查看專區範例",
        "badge": "餐飲娛樂",
        "url": "#affiliate-klook",
    },
    {
        "id": "aff-3",
        "partner": "金融聯盟合作（預留位）",
        "title": "省錢族常用：超商與行動支付回饋卡整理",
        "subtitle": "與 e-coupon 受眾高度重疊的金融分潤版位",
        "cta": "查看整理範例",
        "badge": "信用卡推薦",
        "url": "#affiliate-cards",
    },
]


def format_price_display(
    price: Optional[float],
    price_type: str,
    currency: str,
    price_prefix: str = "$",
    price_suffix: str = "",
    decimals: int = 1,
) -> str:
    if price is None:
        return "面議/詳見原文"
    num_str = (
        f"{price:.{decimals}f}".rstrip("0").rstrip(".")
        if decimals > 0 and price_type == "cash"
        else (f"{price:.{decimals}f}" if decimals > 0 else str(round(price)))
    )
    if currency == "P_COIN":
        return f"{num_str} P幣"
    if currency == "OP_POINT":
        return f"{num_str} OP"
    if price_type == "discount":
        return f"{float(price):.1f}折"
    if price_type == "per1k":
        return f"${float(price):.{decimals}f}/千點"
    return f"{price_prefix}{num_str}{price_suffix}"


def minutes_since(iso_ts: Optional[str], ref_dt: datetime) -> int:
    if not iso_ts:
        return 0
    try:
        dt = datetime.fromisoformat(iso_ts)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=TAIWAN_TZ)
        diff = int((ref_dt - dt).total_seconds() // 60)
        return max(1, diff)
    except ValueError:
        return 0


def days_until_expiry(expiry_date: Optional[str], ref_date: date) -> int:
    if not expiry_date:
        return 999
    if expiry_date == "無期限":
        return 999
    try:
        exp_d = date.fromisoformat(expiry_date[:10])
        return (exp_d - ref_date).days
    except ValueError:
        return 999


def export_frontend_data(
    db: EcouponDB,
    export_dir: Path = DEFAULT_EXPORT_DIR,
    max_listings: int = 400,
    history_days: int = 30,
) -> dict[str, Any]:
    export_dir = Path(export_dir)
    export_dir.mkdir(parents=True, exist_ok=True)

    now_dt = datetime.now(TAIWAN_TZ)
    products = db.list_standard_products()
    products_by_id = {p["id"]: p for p in products}

    # 以資料庫最新文章時間作為相對時間基準（若為即時排程則接近 now_dt）
    latest_post_row = db.conn.execute(
        "SELECT MAX(posted_at) AS max_ts FROM ptt_posts WHERE parse_status = 'done'"
    ).fetchone()
    ref_dt = now_dt
    if latest_post_row and latest_post_row["max_ts"]:
        try:
            parsed_max = datetime.fromisoformat(latest_post_row["max_ts"])
            if (now_dt - parsed_max).total_seconds() > 86400 * 2:
                # 若是離線測試歷史樣本，以最新文章時間當作當下參考點，畫面時間才合理
                ref_dt = parsed_max + timedelta(minutes=5)
        except ValueError:
            pass
    ref_date = ref_dt.date()

    # 1. 撈出有效呈現的商品清單（排除 superseded 與 deleted）
    listing_rows = db.conn.execute(
        """
        SELECT l.*, p.url AS post_url, p.title AS post_title, p.last_edited_at AS post_edited_at
        FROM listings l
        JOIN ptt_posts p ON l.post_id = p.post_id
        WHERE l.status IN ('available', 'pending', 'sold')
        ORDER BY l.posted_at DESC, l.id ASC
        LIMIT ?
        """,
        (max_listings,),
    ).fetchall()

    exported_listings: list[dict[str, Any]] = []
    posts_map: dict[str, dict[str, Any]] = {}

    for r in listing_rows:
        std = products_by_id.get(r["standard_product_id"]) if r["standard_product_id"] else None
        tags = json.loads(r["tags_json"]) if r["tags_json"] else []
        price_val = r["unit_price_single"]
        price_type = r["price_type"] or (std["price_type"] if std else "cash")
        decimals = int(std["decimals"]) if std else (1 if price_type == "discount" else 1)

        price_display = format_price_display(
            price_val,
            price_type=price_type,
            currency=r["currency"],
            price_prefix=std["price_prefix"] if std else "$",
            price_suffix=std["price_suffix"] if std else "",
            decimals=decimals,
        )

        posted_mins = minutes_since(r["posted_at"], ref_dt)
        edited_mins = minutes_since(r["post_edited_at"] or r["posted_at"], ref_dt)
        exp_str = r["expiry_date"] or "未標明"
        exp_days = days_until_expiry(r["expiry_date"], ref_date)

        exported_listings.append(
            {
                "id": r["id"],
                "postId": r["post_id"],
                "standardProductId": r["standard_product_id"],
                "brand": r["brand"],
                "priceType": price_type,
                "currency": r["currency"],
                "title": r["title"],
                "specNote": r["spec_note"] or "",
                "price": price_val if price_val is not None else 0,
                "priceDisplay": price_display,
                "unitPriceValue": price_val if price_val is not None else 0,
                "bulkOnly": bool(r["bulk_only"]),
                "isNearExpiry": bool(r["is_near_expiry"]),
                "quantity": r["quantity"] if r["quantity"] is not None else 1,
                "quantityText": r["quantity_text"] or "未標明",
                "status": r["status"],
                "expiryDate": exp_str,
                "expiryDaysLeft": exp_days,
                "tags": tags,
                "postedMinutesAgo": posted_mins,
                "updatedMinutesAgo": edited_mins,
            }
        )

        if r["post_id"] not in posts_map:
            posts_map[r["post_id"]] = {
                "postId": r["post_id"],
                "title": r["post_title"],
                "author": r["author"],
                "postedMinutesAgo": posted_mins,
                "lastEditedMinutesAgo": edited_mins,
                "pttUrl": r["post_url"],
                "paymentMethods": tags[:2] or ["詳見 PTT 原文"],
                "deliveryMethods": tags[2:4] or ["站內信約定"],
                "note": "本頁僅提供結構化商品摘要，交易與聯繫請返回 PTT 原文站內信。",
            }

    # 2. 撈出標準商品的歷史行情統計（僅輸出有實際歷史資料的商品，供圖表呈現）
    exported_products: dict[str, dict[str, Any]] = {}
    for p in products:
        stat_rows = db.conn.execute(
            """
            SELECT stat_date, min_price, p25, median, avg_price, p75, max_price, n_used, n_excluded
            FROM daily_price_stats
            WHERE standard_product_id = ?
            ORDER BY stat_date DESC
            LIMIT ?
            """,
            (p["id"], history_days),
        ).fetchall()
        if not stat_rows:
            continue
        stat_rows = list(reversed(stat_rows))

        history = [
            {
                "date": sr["stat_date"][5:].replace("-", "/"),
                "fullDate": sr["stat_date"],
                "min": sr["min_price"],
                "p25": sr["p25"],
                "median": sr["median"],
                "avg": sr["median"] if sr["median"] is not None else sr["avg_price"],
                "p75": sr["p75"],
                "max": sr["max_price"],
                "count": sr["n_used"],
                "excluded": sr["n_excluded"],
            }
            for sr in stat_rows
        ]

        exported_products[p["id"]] = {
            "id": p["id"],
            "name": p["name"],
            "shortName": p["short_name"],
            "aliases": p["aliases"],
            "brand": p["brand"],
            "priceType": p["price_type"],
            "unit": p["unit"],
            "pricePrefix": p["price_prefix"],
            "priceSuffix": p["price_suffix"],
            "decimals": p["decimals"],
            "dealThreshold": p["deal_threshold"],
            "retailPrice": p["retail_price"],
            "affiliateFallback": BRAND_AFFILIATE_FALLBACKS.get(p["brand"]),
            "history": history,
        }

    sync_label = now_dt.strftime("%m/%d %H:%M 同步")

    listings_payload = {
        "generatedAt": now_dt.isoformat(),
        "lastSyncText": sync_label,
        "dataSource": "live",
        "posts": posts_map,
        "listings": exported_listings,
        "affiliateDeals": DEFAULT_SIDEBAR_AFFILIATES,
    }
    trends_payload = {
        "generatedAt": now_dt.isoformat(),
        "standardProducts": exported_products,
    }

    (export_dir / "listings.json").write_text(
        json.dumps(listings_payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (export_dir / "trends.json").write_text(
        json.dumps(trends_payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    combined_js_payload = {
        "DATA_SOURCE": "live",
        "GENERATED_AT": now_dt.isoformat(),
        "LAST_SYNC_TEXT": sync_label,
        "STANDARD_PRODUCTS": exported_products,
        "POSTS": posts_map,
        "LISTINGS": exported_listings,
        "AFFILIATE_DEALS": DEFAULT_SIDEBAR_AFFILIATES,
    }
    (export_dir / "live-data.js").write_text(
        "window.LIVE_DATA = " + json.dumps(combined_js_payload, ensure_ascii=False) + ";\n",
        encoding="utf-8",
    )

    return {
        "export_dir": str(export_dir),
        "exported_listings": len(exported_listings),
        "exported_posts": len(posts_map),
        "exported_trend_products": len(exported_products),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="匯出前端用靜態 JSON 與 live-data.js")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_EXPORT_DIR)
    parser.add_argument("--max-listings", type=int, default=400)
    args = parser.parse_args()

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    with EcouponDB(args.db) as db:
        result = export_frontend_data(db, export_dir=args.out_dir, max_listings=args.max_listings)
        print("匯出完成：", json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
