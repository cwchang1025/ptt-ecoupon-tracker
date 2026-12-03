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
import html
import json
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.db import DEFAULT_DB_PATH, EcouponDB  # noqa: E402

TAIWAN_TZ = timezone(timedelta(hours=8))
PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_EXPORT_DIR = PROJECT_ROOT / "data"
SITE_ORIGIN = "https://ecoupon.twdataradar.com"

# 資料庫底層維持每千點單價（per1k）以利離群過濾，對外匯出時轉為 PTT 習慣的「1:XXX」匯率（越高越划算）
RATE_DISPLAY_PRODUCT_IDS = {"fm-points"}


def per1k_to_rate(per1k_val: Optional[float]) -> Optional[float]:
    if per1k_val is None or per1k_val <= 0:
        return None
    return round(1000.0 / float(per1k_val), 1)


def format_rate_number(rate_val: float) -> str:
    rounded = round(float(rate_val), 1)
    if rounded.is_integer():
        return str(int(rounded))
    return f"{rounded:.1f}"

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
    if price_type == "rate":
        return f"1:{format_rate_number(float(price))}"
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


def _fmt_std_value(product: dict[str, Any], value: Optional[float]) -> str:
    if value is None:
        return "—"
    if product.get("id") in RATE_DISPLAY_PRODUCT_IDS or product.get("priceType") == "rate" or product.get("price_type") == "rate":
        return f"1:{format_rate_number(float(value))}"
    decimals = int(product.get("decimals", 1))
    num_str = f"{float(value):.{decimals}f}" if decimals > 0 else str(round(float(value)))
    prefix = product.get("price_prefix") or product.get("pricePrefix") or ""
    suffix = product.get("price_suffix") or product.get("priceSuffix") or ""
    return f"{prefix}{num_str}{suffix}"


def _summarize_history_window(
    history: list[dict[str, Any]],
    days: int,
    decimals: int,
) -> Optional[dict[str, Any]]:
    if not history:
        return None
    sliced = history[-days:]
    if not sliced:
        return None
    min_val = min(d["min"] for d in sliced if d.get("min") is not None)
    max_val = max(d["max"] for d in sliced if d.get("max") is not None)
    total_samples = sum(int(d.get("count") or 0) for d in sliced)
    weighted_sum = sum(float(d.get("avg") or 0) * int(d.get("count") or 0) for d in sliced)
    avg_raw = (weighted_sum / total_samples) if total_samples > 0 else 0.0
    avg_val = round(avg_raw, decimals) if decimals > 0 else round(avg_raw)
    return {
        "days": days,
        "actual_days": len(sliced),
        "min": min_val,
        "avg": avg_val,
        "max": max_val,
        "samples": total_samples,
    }


def _render_product_seo_html(
    product: dict[str, Any],
    history: list[dict[str, Any]],
    active_offers: list[dict[str, Any]],
    posts_map: dict[str, dict[str, Any]],
    related_products: list[dict[str, Any]],
    sync_label: str,
    now_iso: str,
) -> str:
    pid = product["id"]
    name = product["name"]
    short_name = product["short_name"]
    brand = product["brand"]
    is_rate = pid in RATE_DISPLAY_PRODUCT_IDS
    decimals = 1 if is_rate else int(product.get("decimals", 1))
    aliases = product.get("aliases") or []
    retail_price = product.get("retail_price")
    price_type = "rate" if is_rate else product.get("price_type", "cash")

    canonical_url = f"{SITE_ORIGIN}/p/{pid}.html"
    og_image_url = f"{SITE_ORIGIN}/og-cover.png"

    s7 = _summarize_history_window(history, 7, decimals)
    s14 = _summarize_history_window(history, 14, decimals)
    s30 = _summarize_history_window(history, 30, decimals)

    available_offers = sorted(
        [o for o in active_offers if o.get("status") == "available"],
        key=lambda o: (
            -(o.get("unitPriceValue", 0)) if is_rate else o.get("unitPriceValue", 999999),
            o.get("postedMinutesAgo", 999999),
        ),
    )
    best_offer = available_offers[0] if available_offers else None

    page_title = f"{name} PTT e-coupon 價格行情與即時庫存｜TW Data Radar"
    if s7:
        if is_rate:
            meta_desc = (
                f"查詢 PTT e-coupon「{name}」最新即時庫存與歷史匯率走勢：近 7 天平均匯率 "
                f"{_fmt_std_value(product, s7['avg'])}（最低 {_fmt_std_value(product, s7['min'])}～"
                f"最高 {_fmt_std_value(product, s7['max'])}），目前 {len(available_offers)} 筆販售中，自動過濾離群報價。"
            )
        else:
            meta_desc = (
                f"查詢 PTT e-coupon「{name}」最新即時庫存與歷史價格走勢：近 7 天行情均價 "
                f"{_fmt_std_value(product, s7['avg'])}（最低 {_fmt_std_value(product, s7['min'])}～"
                f"最高 {_fmt_std_value(product, s7['max'])}），目前 {len(available_offers)} 筆販售中，自動過濾離群報價。"
            )
    else:
        meta_desc = (
            f"查詢 PTT e-coupon「{name}」最新即時庫存與 7/14/30 天歷史價格走勢，"
            f"自動拆解一文多賣並過濾即期品與異常報價。"
        )

    primary_query = aliases[0] if aliases else short_name
    interactive_url = f"/?product={quote(pid)}&q={quote(primary_query)}"

    # JSON-LD: BreadcrumbList + Dataset（避免電商 Merchant 退貨/運費欄位警告）
    json_ld = {
        "@context": "https://schema.org",
        "@graph": [
            {
                "@type": "BreadcrumbList",
                "itemListElement": [
                    {
                        "@type": "ListItem",
                        "position": 1,
                        "name": "首頁",
                        "item": f"{SITE_ORIGIN}/",
                    },
                    {
                        "@type": "ListItem",
                        "position": 2,
                        "name": brand,
                        "item": f"{SITE_ORIGIN}/?brand={quote(brand)}",
                    },
                    {
                        "@type": "ListItem",
                        "position": 3,
                        "name": short_name,
                        "item": canonical_url,
                    },
                ],
            },
            {
                "@type": "Dataset",
                "name": f"{name} PTT e-coupon 歷史價格行情統計",
                "description": meta_desc,
                "url": canonical_url,
                "inLanguage": "zh-Hant",
                "dateModified": now_iso,
                "creator": {
                    "@type": "Organization",
                    "name": "TW Data Radar",
                    "url": f"{SITE_ORIGIN}/",
                },
                "variableMeasured": [
                    "每日最低價",
                    "每日中位數行情價",
                    "每日最高價",
                    "有效報價樣本數",
                ],
                "keywords": [name, short_name, brand, "PTT e-coupon", "電子票券行情"] + aliases[:6],
            },
        ],
    }
    json_ld_str = json.dumps(json_ld, ensure_ascii=False, indent=2).replace("</", "<\\/")

    # KPI 4 格
    kpi_avg = _fmt_std_value(product, s7["avg"]) if s7 else "累積中"
    kpi_best_range = _fmt_std_value(product, s7["max"] if is_rate else s7["min"]) if s7 else "—"
    kpi_worst_range = _fmt_std_value(product, s7["min"] if is_rate else s7["max"]) if s7 else "—"
    kpi_best = best_offer["priceDisplay"] if best_offer else "暫無現貨"
    kpi_avg_label = "近 7 天平均匯率" if is_rate else "近 7 天行情均價"
    kpi_best_range_label = "近 7 天最高匯率" if is_rate else "近 7 天最低價"
    kpi_worst_range_label = "近 7 天最低匯率" if is_rate else "近 7 天最高價"
    kpi_live_label = "目前架上最高匯率" if is_rate else "目前架上最低報價"
    kpi_avg_sub = f"近 7 天有效樣本 {s7['samples']} 筆" if s7 else "等待新交易文同步"
    kpi_best_sub = f"目前架上 {len(available_offers)} 筆販售中"

    # 7/14/30 天區間彙整表
    window_rows_html = []
    for label, summary in [("近 7 天", s7), ("近 14 天", s14), ("近 30 天", s30)]:
        if summary:
            best_v = summary["max"] if is_rate else summary["min"]
            worst_v = summary["min"] if is_rate else summary["max"]
            window_rows_html.append(
                f"<tr>"
                f"<td><strong>{label}</strong>（涵蓋 {summary['actual_days']} 日）</td>"
                f"<td class=\"num\" style=\"color:var(--min-color);font-weight:700;\">{html.escape(_fmt_std_value(product, best_v))}</td>"
                f"<td class=\"num\" style=\"color:var(--avg-color);font-weight:800;\">{html.escape(_fmt_std_value(product, summary['avg']))}</td>"
                f"<td class=\"num\" style=\"color:var(--max-color);font-weight:700;\">{html.escape(_fmt_std_value(product, worst_v))}</td>"
                f"<td class=\"num\">{summary['samples']} 筆</td>"
                f"</tr>"
            )
    if window_rows_html:
        col_best_h = "最高匯率（最划算）" if is_rate else "最低價"
        col_avg_h = "平均匯率" if is_rate else "行情均價"
        col_worst_h = "最低匯率" if is_rate else "最高價"
        window_section_html = (
            "<div class=\"pdp-table-wrap\">"
            "<table class=\"pdp-table\">"
            f"<thead><tr><th>統計區間</th><th class=\"num\">{col_best_h}</th><th class=\"num\">{col_avg_h}</th><th class=\"num\">{col_worst_h}</th><th class=\"num\">有效樣本</th></tr></thead>"
            f"<tbody>{''.join(window_rows_html)}</tbody>"
            "</table></div>"
        )
    else:
        window_section_html = (
            "<div class=\"pdp-empty\">近期尚未累積足夠的常態交易樣本，系統每 30 分鐘持續追蹤更新。</div>"
        )

    # 每日歷史價格明細表（最新 14 筆，倒序）
    recent_daily = list(reversed(history[-14:]))
    if recent_daily:
        daily_rows = []
        for d in recent_daily:
            best_d = d.get("max") if is_rate else d.get("min")
            worst_d = d.get("min") if is_rate else d.get("max")
            daily_rows.append(
                f"<tr>"
                f"<td class=\"num\">{html.escape(d.get('fullDate') or d.get('date', ''))}</td>"
                f"<td class=\"num\" style=\"color:var(--min-color);font-weight:700;\">{html.escape(_fmt_std_value(product, best_d))}</td>"
                f"<td class=\"num\" style=\"color:var(--avg-color);font-weight:800;\">{html.escape(_fmt_std_value(product, d.get('avg')))}</td>"
                f"<td class=\"num\" style=\"color:var(--max-color);font-weight:700;\">{html.escape(_fmt_std_value(product, worst_d))}</td>"
                f"<td class=\"num\">{int(d.get('count') or 0)} 筆</td>"
                f"</tr>"
            )
        d_best_h = "當日最高匯率" if is_rate else "當日最低"
        d_avg_h = "匯率中位數" if is_rate else "行情中位數"
        d_worst_h = "當日最低匯率" if is_rate else "當日最高"
        daily_section_html = (
            "<div class=\"pdp-table-wrap\">"
            "<table class=\"pdp-table\">"
            f"<thead><tr><th>日期</th><th class=\"num\">{d_best_h}</th><th class=\"num\">{d_avg_h}</th><th class=\"num\">{d_worst_h}</th><th class=\"num\">有效樣本</th></tr></thead>"
            f"<tbody>{''.join(daily_rows)}</tbody>"
            "</table></div>"
        )
    else:
        daily_section_html = (
            "<div class=\"pdp-empty\">尚無每日價格紀錄，請點上方按鈕前往首頁查看即時上架清單。</div>"
        )

    # 目前架上 PTT 報價表（最多 15 筆，絕不包含原文內文與個資）
    if available_offers:
        offer_rows = []
        for item in available_offers[:15]:
            post = posts_map.get(item["postId"]) or {}
            ptt_url = post.get("pttUrl") or "https://www.ptt.cc/bbs/e-coupon/index.html"
            author = post.get("author") or "—"
            exp_display = (
                "無期限"
                if item.get("expiryDate") == "無期限"
                else str(item.get("expiryDate") or "未標明").replace("-", "/")
            )
            bulk_badge = ' <span class="bulk-tag">限全收</span>' if item.get("bulkOnly") else ""
            offer_rows.append(
                f"<tr>"
                f"<td class=\"pdp-title-cell\"><strong>{html.escape(item['title'])}</strong>{bulk_badge}</td>"
                f"<td class=\"num\" style=\"font-weight:800;\">{html.escape(item['priceDisplay'])}</td>"
                f"<td>{html.escape(str(item.get('quantityText') or '未標明'))}</td>"
                f"<td>{html.escape(exp_display)}</td>"
                f"<td>{html.escape(author)}</td>"
                f"<td><a class=\"btn-ptt\" href=\"{html.escape(ptt_url)}\" target=\"_blank\" rel=\"noopener noreferrer\">PTT 原文 ↗</a></td>"
                f"</tr>"
            )
        offers_section_html = (
            "<div class=\"pdp-table-wrap\">"
            "<table class=\"pdp-table\">"
            "<thead><tr><th>商品規格</th><th class=\"num\">報價</th><th>數量</th><th>兌換期限</th><th>賣家 ID</th><th>連結</th></tr></thead>"
            f"<tbody>{''.join(offer_rows)}</tbody>"
            "</table></div>"
        )
    else:
        offers_section_html = (
            "<div class=\"pdp-empty\">目前 PTT e-coupon 架上暫無販售中的同款商品，可前往首頁查看最新文章或搜尋近似關鍵字。</div>"
        )

    # 相關商品內部連結
    related_pills = "".join(
        f'<a class="seo-pill" href="/p/{html.escape(rp["id"])}.html">{html.escape(rp["short_name"])}</a>'
        for rp in related_products
    )

    if retail_price:
        rp_str = str(int(retail_price)) if float(retail_price).is_integer() else f"{float(retail_price):g}"
        retail_meta = f"<span>官方原價參考：${rp_str}</span><span>·</span>"
    else:
        retail_meta = ""
    unit_note = ""
    if price_type == "rate":
        unit_note = "<span>計價單位：點數匯率 1:XXX（數值越高越划算）</span><span>·</span>"
    elif price_type == "per1k":
        unit_note = "<span>計價單位：元／千點（數值越低越划算）</span><span>·</span>"
    elif price_type == "discount":
        unit_note = "<span>計價單位：面額折數（折數越低越划算）</span><span>·</span>"

    alias_text = "、".join(aliases[:8]) if aliases else short_name

    return f"""<!DOCTYPE html>
<html lang="zh-Hant" data-theme="light">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{html.escape(page_title)}</title>
  <meta name="description" content="{html.escape(meta_desc)}" />
  <meta name="theme-color" content="#0f766e" />
  <link rel="icon" type="image/svg+xml" href="/favicon.svg" />
  <link rel="canonical" href="{html.escape(canonical_url)}" />
  <meta property="og:type" content="website" />
  <meta property="og:locale" content="zh_TW" />
  <meta property="og:site_name" content="TW Data Radar" />
  <meta property="og:title" content="{html.escape(page_title)}" />
  <meta property="og:description" content="{html.escape(meta_desc)}" />
  <meta property="og:url" content="{html.escape(canonical_url)}" />
  <meta property="og:image" content="{html.escape(og_image_url)}" />
  <meta property="og:image:width" content="1200" />
  <meta property="og:image:height" content="630" />
  <meta name="twitter:card" content="summary_large_image" />
  <meta name="twitter:title" content="{html.escape(page_title)}" />
  <meta name="twitter:description" content="{html.escape(meta_desc)}" />
  <meta name="twitter:image" content="{html.escape(og_image_url)}" />
  <script type="application/ld+json">
{json_ld_str}
  </script>
  <script>
    (function () {{
      try {{
        var saved = localStorage.getItem("ecoupon_theme");
        var theme = saved === "dark" ? "dark" : "light";
        document.documentElement.setAttribute("data-theme", theme);
      }} catch (_) {{}}
    }})();
  </script>
  <link rel="preconnect" href="https://fonts.googleapis.com" />
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@500;600;700;800&family=Noto+Sans+TC:wght@400;500;700;800&display=swap" rel="stylesheet" />
  <link rel="stylesheet" href="../styles.css" />
</head>
<body>
  <header class="site-header">
    <div class="container header-inner">
      <div class="brand-block">
        <a href="/" class="brand-link">
          <span class="brand-mark" aria-hidden="true">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
              <path d="M3 7a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2v3a2 2 0 0 0 0 4v3a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-3a2 2 0 0 0 0-4V7z"></path>
              <polyline points="8 13 10.8 10.2 13 12.4 16 9.4"></polyline>
            </svg>
          </span>
          <span class="brand-name">
            <span class="brand-main">PTT e-coupon</span>
            <span class="brand-divider" aria-hidden="true">/</span>
            <span class="brand-sub">票券庫存行情</span>
          </span>
        </a>
        <div class="status-pill">
          <span class="live-dot" aria-hidden="true"></span>
          <span>{html.escape(sync_label)}</span>
        </div>
      </div>
      <div class="header-actions">
        <a class="btn-chart" href="{html.escape(interactive_url)}">📈 回首頁看互動曲線</a>
        <button type="button" id="theme-toggle" class="theme-btn" title="切換淺色 / 深色模式" aria-label="切換淺色或深色模式">
          <svg id="theme-icon-moon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"></path>
          </svg>
          <svg id="theme-icon-sun" class="hidden" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <circle cx="12" cy="12" r="4"></circle>
            <line x1="12" y1="2" x2="12" y2="5"></line>
            <line x1="12" y1="19" x2="12" y2="22"></line>
            <line x1="4.93" y1="4.93" x2="7.05" y2="7.05"></line>
            <line x1="16.95" y1="16.95" x2="19.07" y2="19.07"></line>
            <line x1="2" y1="12" x2="5" y2="12"></line>
            <line x1="19" y1="12" x2="22" y2="12"></line>
            <line x1="4.93" y1="19.07" x2="7.05" y2="16.95"></line>
            <line x1="16.95" y1="7.05" x2="19.07" y2="4.93"></line>
          </svg>
        </button>
      </div>
    </div>
  </header>

  <main class="container page-content">
    <nav class="breadcrumb" aria-label="頁面導覽路徑">
      <a href="/">首頁</a>
      <span aria-hidden="true">/</span>
      <a href="/?brand={quote(brand)}">{html.escape(brand)}</a>
      <span aria-hidden="true">/</span>
      <span>{html.escape(short_name)}</span>
    </nav>

    <section class="panel pdp-hero">
      <div class="pdp-hero-top">
        <div>
          <div class="section-eyebrow">PTT E-COUPON PRICE TRACKER・{html.escape(brand)}</div>
          <h1 class="pdp-title">{html.escape(name)}</h1>
          <div class="pdp-meta-row">
            {retail_meta}{unit_note}<span>常見關鍵字：{html.escape(alias_text)}</span>
          </div>
        </div>
        <div class="pdp-cta-group">
          <a class="btn-ptt" href="{html.escape(interactive_url)}">查看互動走勢圖與篩選 →</a>
        </div>
      </div>

      <div class="pdp-kpi-grid">
        <div class="kpi-card">
          <span class="kpi-label">{kpi_avg_label}</span>
          <strong class="kpi-value num" style="color:var(--avg-color);">{html.escape(kpi_avg)}</strong>
          <span class="kpi-sub">{html.escape(kpi_avg_sub)}</span>
        </div>
        <div class="kpi-card">
          <span class="kpi-label">{kpi_best_range_label}</span>
          <strong class="kpi-value num" style="color:var(--min-color);">{html.escape(kpi_best_range)}</strong>
          <span class="kpi-sub">已排除即期與異常值</span>
        </div>
        <div class="kpi-card">
          <span class="kpi-label">{kpi_worst_range_label}</span>
          <strong class="kpi-value num" style="color:var(--max-color);">{html.escape(kpi_worst_range)}</strong>
          <span class="kpi-sub">{"常態市場區間下緣" if is_rate else "常態市場區間上緣"}</span>
        </div>
        <div class="kpi-card">
          <span class="kpi-label">{kpi_live_label}</span>
          <strong class="kpi-value num" style="color:var(--accent);">{html.escape(kpi_best)}</strong>
          <span class="kpi-sub">{html.escape(kpi_best_sub)}</span>
        </div>
      </div>
    </section>

    <section class="panel pdp-section">
      <h2>📊 近 7 / 14 / 30 天歷史行情區間彙整</h2>
      {window_section_html}
    </section>

    <section class="panel pdp-section">
      <h2>🏷️ 目前 PTT e-coupon 架上販售中報價（{len(available_offers)} 筆）</h2>
      {offers_section_html}
    </section>

    <section class="panel pdp-section">
      <h2>📅 近期每日價格走勢紀錄</h2>
      {daily_section_html}
    </section>

    <section class="panel pdp-section">
      <h2>🔗 其他熱門 PTT e-coupon 商品行情</h2>
      <div class="seo-pill-list">
        {related_pills}
        <a class="seo-pill" href="/">返回全部商品庫存總覽 →</a>
      </div>
    </section>
  </main>

  <footer class="site-footer">
    <div class="container footer-inner">
      <p>
        <strong>PTT e-coupon 庫存行情 · TW Data Radar</strong> — 僅呈現結構化商品摘要與歷史行情統計，不搬運全文或個人聯絡資訊；所有交易請返回 PTT 原文站內信進行。
      </p>
      <p class="muted-small">
        本頁由自動化排程於 {html.escape(sync_label)} 產出，實際庫存與價格請以 PTT 原文為準。
      </p>
      <nav class="footer-links" aria-label="頁尾導覽">
        <a href="/">即時行情首頁</a>
        <span aria-hidden="true">·</span>
        <a href="/about.html">關於本站與聯絡方式</a>
        <span aria-hidden="true">·</span>
        <a href="/privacy.html">隱私權政策</a>
        <span aria-hidden="true">·</span>
        <a href="mailto:twdataradar@gmail.com">twdataradar@gmail.com</a>
      </nav>
    </div>
  </footer>

  <script>
    (function () {{
      var btn = document.getElementById("theme-toggle");
      var moon = document.getElementById("theme-icon-moon");
      var sun = document.getElementById("theme-icon-sun");
      function sync(t) {{
        if (moon && sun) {{
          moon.classList.toggle("hidden", t === "dark");
          sun.classList.toggle("hidden", t !== "dark");
        }}
      }}
      sync(document.documentElement.getAttribute("data-theme") || "light");
      if (btn) {{
        btn.addEventListener("click", function () {{
          var next = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
          document.documentElement.setAttribute("data-theme", next);
          sync(next);
          try {{ localStorage.setItem("ecoupon_theme", next); }} catch (_) {{}}
        }});
      }}
    }})();
  </script>
</body>
</html>
"""


def export_seo_pages_and_sitemap(
    site_root: Path,
    products: list[dict[str, Any]],
    exported_products: dict[str, dict[str, Any]],
    exported_listings: list[dict[str, Any]],
    posts_map: dict[str, dict[str, Any]],
    sync_label: str,
    now_dt: datetime,
) -> dict[str, Any]:
    pages_dir = site_root / "p"
    pages_dir.mkdir(parents=True, exist_ok=True)

    listings_by_product: dict[str, list[dict[str, Any]]] = {}
    for item in exported_listings:
        spid = item.get("standardProductId")
        if spid:
            listings_by_product.setdefault(spid, []).append(item)

    now_iso = now_dt.isoformat()
    lastmod_date = now_dt.strftime("%Y-%m-%d")

    valid_filenames: set[str] = set()
    sitemap_entries: list[str] = [
        f"  <url>\n"
        f"    <loc>{SITE_ORIGIN}/</loc>\n"
        f"    <lastmod>{lastmod_date}</lastmod>\n"
        f"    <changefreq>hourly</changefreq>\n"
        f"    <priority>1.0</priority>\n"
        f"  </url>",
        f"  <url>\n"
        f"    <loc>{SITE_ORIGIN}/about.html</loc>\n"
        f"    <lastmod>{lastmod_date}</lastmod>\n"
        f"    <changefreq>monthly</changefreq>\n"
        f"    <priority>0.5</priority>\n"
        f"  </url>",
        f"  <url>\n"
        f"    <loc>{SITE_ORIGIN}/privacy.html</loc>\n"
        f"    <lastmod>{lastmod_date}</lastmod>\n"
        f"    <changefreq>monthly</changefreq>\n"
        f"    <priority>0.5</priority>\n"
        f"  </url>",
    ]

    for idx, prod in enumerate(products):
        pid = prod["id"]
        filename = f"{pid}.html"
        valid_filenames.add(filename)

        exp_prod = exported_products.get(pid)
        history = exp_prod["history"] if exp_prod else []
        active_offers = listings_by_product.get(pid, [])

        # 同品牌優先，再補其他熱門商品，最多 12 個相關連結
        same_brand = [p for p in products if p["id"] != pid and p["brand"] == prod["brand"]]
        other_brand = [p for p in products if p["id"] != pid and p["brand"] != prod["brand"]]
        related = (same_brand + other_brand)[:12]

        page_html = _render_product_seo_html(
            product=prod,
            history=history,
            active_offers=active_offers,
            posts_map=posts_map,
            related_products=related,
            sync_label=sync_label,
            now_iso=now_iso,
        )
        (pages_dir / filename).write_text(page_html, encoding="utf-8")

        priority = "0.8" if history else "0.6"
        sitemap_entries.append(
            f"  <url>\n"
            f"    <loc>{SITE_ORIGIN}/p/{pid}.html</loc>\n"
            f"    <lastmod>{lastmod_date}</lastmod>\n"
            f"    <changefreq>daily</changefreq>\n"
            f"    <priority>{priority}</priority>\n"
            f"  </url>"
        )

    # 清除已下架標準商品的舊靜態檔
    for existing in pages_dir.glob("*.html"):
        if existing.name not in valid_filenames:
            existing.unlink()

    sitemap_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + "\n".join(sitemap_entries)
        + "\n</urlset>\n"
    )
    (site_root / "sitemap.xml").write_text(sitemap_xml, encoding="utf-8")

    return {
        "seo_pages_dir": str(pages_dir),
        "seo_pages_count": len(valid_filenames),
        "sitemap_urls": len(sitemap_entries),
    }


def export_frontend_data(
    db: EcouponDB,
    export_dir: Path = DEFAULT_EXPORT_DIR,
    max_listings: int = 400,
    history_days: int = 30,
    generate_seo_pages: bool = True,
) -> dict[str, Any]:
    export_dir = Path(export_dir)
    export_dir.mkdir(parents=True, exist_ok=True)

    now_dt = datetime.now(TAIWAN_TZ)
    products = db.list_standard_products()
    products_by_id = {p["id"]: p for p in products}

    # 取得資料庫最新文章時間（一律以真實當下時間計算相對時間，避免看板唯讀超過 2 天誤判成「5 分鐘前」）
    latest_post_row = db.conn.execute(
        "SELECT MAX(posted_at) AS max_ts FROM ptt_posts WHERE parse_status = 'done'"
    ).fetchone()
    latest_post_at = latest_post_row["max_ts"] if latest_post_row and latest_post_row["max_ts"] else None
    ref_dt = now_dt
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
        is_rate_item = (
            r["standard_product_id"] in RATE_DISPLAY_PRODUCT_IDS
            and r["currency"] == "TWD"
            and r["unit_price_single"] is not None
            and r["unit_price_single"] > 0
        )
        if is_rate_item:
            price_val = per1k_to_rate(r["unit_price_single"])
            price_type = "rate"
            decimals = 1
            price_prefix = "1:"
            price_suffix = ""
        else:
            price_val = r["unit_price_single"]
            price_type = r["price_type"] or (std["price_type"] if std else "cash")
            decimals = int(std["decimals"]) if std else (1 if price_type == "discount" else 1)
            price_prefix = std["price_prefix"] if std else "$"
            price_suffix = std["price_suffix"] if std else ""

        price_display = format_price_display(
            price_val,
            price_type=price_type,
            currency=r["currency"],
            price_prefix=price_prefix,
            price_suffix=price_suffix,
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
                "postedAt": r["posted_at"],
                "postedMinutesAgo": posted_mins,
                "updatedMinutesAgo": edited_mins,
            }
        )

        if r["post_id"] not in posts_map:
            posts_map[r["post_id"]] = {
                "postId": r["post_id"],
                "title": r["post_title"],
                "author": r["author"],
                "postedAt": r["posted_at"],
                "lastEditedAt": r["post_edited_at"] or r["posted_at"],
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

        is_rate_prod = p["id"] in RATE_DISPLAY_PRODUCT_IDS
        if is_rate_prod:
            history = []
            for sr in stat_rows:
                # 倒數換算：per1k 越小（越便宜）-> 匯率 1:XXX 越高（越划算）
                r_max = per1k_to_rate(sr["min_price"])
                r_min = per1k_to_rate(sr["max_price"])
                r_avg = per1k_to_rate(sr["median"] if sr["median"] is not None else sr["avg_price"])
                if r_max is None or r_min is None or r_avg is None:
                    continue
                history.append(
                    {
                        "date": sr["stat_date"][5:].replace("-", "/"),
                        "fullDate": sr["stat_date"],
                        "min": r_min,
                        "p25": per1k_to_rate(sr["p75"]),
                        "median": r_avg,
                        "avg": r_avg,
                        "p75": per1k_to_rate(sr["p25"]),
                        "max": r_max,
                        "count": sr["n_used"],
                        "excluded": sr["n_excluded"],
                    }
                )
            if not history:
                continue
        else:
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
            "priceType": "rate" if is_rate_prod else p["price_type"],
            "higherIsBetter": is_rate_prod,
            "unit": "點/元" if is_rate_prod else p["unit"],
            "pricePrefix": "1:" if is_rate_prod else p["price_prefix"],
            "priceSuffix": "" if is_rate_prod else p["price_suffix"],
            "decimals": 1 if is_rate_prod else p["decimals"],
            "dealThreshold": 2.0 if is_rate_prod else p["deal_threshold"],
            "retailPrice": p["retail_price"],
            "affiliateFallback": BRAND_AFFILIATE_FALLBACKS.get(p["brand"]),
            "history": history,
        }

    sync_label = now_dt.strftime("%m/%d %H:%M 同步")

    listings_payload = {
        "generatedAt": now_dt.isoformat(),
        "latestPostAt": latest_post_at,
        "lastSyncText": sync_label,
        "dataSource": "live",
        "posts": posts_map,
        "listings": exported_listings,
        "affiliateDeals": DEFAULT_SIDEBAR_AFFILIATES,
    }
    trends_payload = {
        "generatedAt": now_dt.isoformat(),
        "latestPostAt": latest_post_at,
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
        "LATEST_POST_AT": latest_post_at,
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

    seo_summary: dict[str, Any] = {}
    if generate_seo_pages and export_dir.name == "data":
        seo_summary = export_seo_pages_and_sitemap(
            site_root=export_dir.parent,
            products=products,
            exported_products=exported_products,
            exported_listings=exported_listings,
            posts_map=posts_map,
            sync_label=sync_label,
            now_dt=now_dt,
        )

    return {
        "export_dir": str(export_dir),
        "exported_listings": len(exported_listings),
        "exported_posts": len(posts_map),
        "exported_trend_products": len(exported_products),
        **seo_summary,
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
