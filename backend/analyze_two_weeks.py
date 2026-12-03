"""
針對抓取下來的兩週 PTT e-coupon 列表與交易內文進行全面資料品質與格式分析，
找出爬蟲清洗漏洞、賣家格式變體、重複發文頻率與真實熱門品項。
"""

from __future__ import annotations

import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path


def load_data(samples_dir: Path) -> tuple[dict, list[dict]]:
    index_data = json.loads((samples_dir / "two_weeks_index.json").read_text(encoding="utf-8"))
    articles: list[dict] = []
    jsonl_path = samples_dir / "two_weeks_articles.jsonl"
    if jsonl_path.exists():
        with jsonl_path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    articles.append(json.loads(line))
    return index_data, articles


def analyze(samples_dir: Path) -> dict:
    index_data, articles = load_data(samples_dir)
    entries = index_data["entries"]

    # 1. 列表層分析：括號格式、可能漏抓的交易文、標題售出寫法
    non_standard_brackets = []
    untagged_entries = []
    sold_title_patterns = Counter()
    pending_title_patterns = Counter()

    bracket_re = re.compile(r"^\s*(?:Re:\s*)?([【\(（《<][^】\)）》>]{1,8}[】\)）》>])")
    status_token_re = re.compile(
        r"[\[\［\(（【]([^\]\］\)）】]*(?:售|洽|完|結|換|贈|滿|收|停)[^\]\］\)）】]*)[\]\］\)）】]"
    )

    for e in entries:
        if e["is_deleted"]:
            continue
        title = e["title"]
        if e["category"] is None:
            m = bracket_re.search(title)
            if m:
                non_standard_brackets.append({"bracket": m.group(1), "title": title})
            else:
                untagged_entries.append(title)

        for sm in status_token_re.finditer(title):
            tok = sm.group(1).strip()
            if "洽" in tok or "保留" in tok or "預訂" in tok:
                pending_title_patterns[tok] += 1
            else:
                sold_title_patterns[tok] += 1

    # 2. 內文清洗與爬蟲衛生檢查
    total_art = len(articles)
    deleted_404 = sum(1 for a in articles if a["is_deleted"])
    valid_articles = [a for a in articles if not a["is_deleted"]]

    missing_meta_header = sum(1 for a in valid_articles if not a.get("posted_at_raw"))
    edited_articles = [a for a in valid_articles if a.get("edit_count", 0) > 0]
    with_author_pushes = [a for a in valid_articles if a.get("author_pushes")]

    # 檢查是否有殘留簽名檔、特殊符號或疑似被 "\n--\n" 誤截斷的文章
    residual_sent_from = []
    suspicious_short_bodies = []
    missing_contact_field = []
    fullwidth_space_count = 0
    zero_width_count = 0

    # 個資出現比例統計（提醒絕不可公開原文）
    has_line_mention = 0
    has_phone_pattern = 0
    phone_re = re.compile(r"\b09\d{2}[-\s]?\d{3}[-\s]?\d{3}\b")
    line_re = re.compile(r"\bline\b|賴\s*id|加\s*賴", re.IGNORECASE)
    sent_from_re = re.compile(r"sent from\s+[^\n]+", re.IGNORECASE)

    # 自創欄位名稱統計
    colon_header_counter = Counter()
    colon_header_re = re.compile(r"^\s*([^\s:：0-9\(\)（）、.]{2,10})\s*[：:]", re.MULTILINE)

    # 價格與效期寫法統計
    price_patterns = Counter()
    expiry_patterns = Counter()
    inline_sold_counter = Counter()
    inline_sold_re = re.compile(
        r"[\(（\[\【<《\-~～]+([^\)）\]\】>》\n]{0,8}(?:售出|售完|已售|洽中|預訂|保留|無|完售)[^\)）\]\】>》\n]{0,6})[\)）\]\】>》\-~～]*"
    )

    author_push_samples = []

    for a in valid_articles:
        body = a["body_text"]
        if sent_from_re.search(body):
            residual_sent_from.append(
                {
                    "post_id": a["post_id"],
                    "match": sent_from_re.search(body).group(0),  # type: ignore[union-attr]
                }
            )
        if len(body) < 45:
            suspicious_short_bodies.append(
                {"post_id": a["post_id"], "title": a["title"], "body": body}
            )
        if "聯絡" not in body and "站內" not in body and "信" not in body:
            missing_contact_field.append(
                {"post_id": a["post_id"], "title": a["title"], "body_tail": body[-120:]}
            )
        if "\u3000" in body:
            fullwidth_space_count += 1
        if re.search(r"[\u200b\u200c\u200d\ufeff]", body):
            zero_width_count += 1

        if line_re.search(body):
            has_line_mention += 1
        if phone_re.search(body):
            has_phone_pattern += 1

        for hm in colon_header_re.finditer(body):
            colon_header_counter[hm.group(1)] += 1

        # 價格格式特徵
        if re.search(r"1\s*[:：]\s*\d+(?:\.\d+)?", body) or re.search(
            r"1\s*[:：]\s*\d+", a["title"]
        ):
            price_patterns["點數比值 (1:XXX)"] += 1
        if re.search(r"\d+(?:\.\d+)?\s*折", body) or re.search(r"\d+(?:\.\d+)?\s*折", a["title"]):
            price_patterns["折數 (XX折 / X.X折)"] += 1
        if re.search(r"\$\s*\d+\.\d+|\d+\.\d+\s*元", body):
            price_patterns["含小數點金額 ($32.5 / 32.5元)"] += 1
        if re.search(r"合售|不拆|全收|一起賣|一組", body):
            price_patterns["合售 / 不拆售 / 全收條件"] += 1
        if re.search(r"\$\s*\d+|\d+\s*元", body):
            price_patterns["一般現金標價 ($XX / XX元)"] += 1

        # 效期格式特徵
        if re.search(r"\b11[4-9][/.年]\d{1,2}", body):
            expiry_patterns["民國年 (115/MM/DD)"] += 1
        if re.search(r"202[5-9][/.年-]\d{1,2}[/.月-]\d{1,2}", body):
            expiry_patterns["完整西元年 (2026/MM/DD)"] += 1
        if re.search(r"(?<!\d)(?:0?[1-9]|1[0-2])[/.]\d{1,2}(?!\d)", body):
            expiry_patterns["省略年份月日 (MM/DD)"] += 1
        if re.search(r"無期限|無使用期限|無效期", body):
            expiry_patterns["無期限"] += 1
        if re.search(r"月底|年底|個月|天內", body):
            expiry_patterns["相對效期 (月底/兌換後N個月)"] += 1

        for im in inline_sold_re.finditer(body):
            inline_sold_counter[im.group(1).strip()] += 1

        if a["author_pushes"] and len(author_push_samples) < 20:
            author_push_samples.append(
                {
                    "post_id": a["post_id"],
                    "title": a["title"],
                    "pushes": [p["content"] for p in a["author_pushes"]],
                }
            )

    # 3. 多品項與賣家重複發文統計
    multi_item_re = re.compile(r"(?:^|\n)\s*(?:[1-9]\.|[\(（][1-9][\)）]|[①②③④⑤]|[A-D]\.)", re.M)
    multi_item_posts = sum(1 for a in valid_articles if len(multi_item_re.findall(a["body_text"])) >= 2)

    posts_by_author: dict[str, list[dict]] = defaultdict(list)
    for a in valid_articles:
        if a["author"] and a["author"] != "-":
            posts_by_author[a["author"]].append(a)

    repeat_authors = {u: lst for u, lst in posts_by_author.items() if len(lst) >= 2}

    # 4. 熱門品牌與關鍵字出現文章數統計
    keyword_defs = {
        "全家 (FamilyMart)": r"全家|fami|fa點",
        "7-11 / OPENPOINT": r"7-11|711|小七|city\s*cafe|open\s*point|op點|開心卡",
        "麥當勞": r"麥當勞|大麥克|滿福堡|麥香|冰[炫旋]風|麥克[雞鷄]塊|勁辣",
        "家樂福 / 萬家福": r"家樂福|萬家福",
        "星巴克": r"星巴克|starbucks|星享",
        "全家點數": r"全家點數|全家\s*fa點|fa點",
        "OPENPOINT 點數": r"op點|open\s*point|openpoint",
        "鮮奶 / 林鳳營 / 瑞穗": r"鮮奶|鮮乳|林鳳營|瑞穗|光泉",
        "拿鐵 / 美式咖啡": r"拿鐵|美式|特濃|精品咖啡",
        "王品 / 餐飲集團券": r"王品|夏慕尼|西堤|陶板屋|品田|石二鍋|享鴨|聚北海道",
        "momo / 紅利金": r"momo|紅利金|mo幣",
        "漢堡王 / 肯德基 / 摩斯": r"漢堡王|肯德基|kfc|摩斯|mos|蛋撻",
        "電影票 (威秀/國賓/秀泰)": r"威秀|秀泰|國賓|影城|電影票",
        "Uber / LINE GO / 乘車券": r"uber|line\s*go|yoxi|乘車|計程車",
        "蝦皮 / PChome / 電商券": r"蝦皮|pchome|博客來",
        "霜淇淋 / 冰淇淋": r"霜淇淋|蛋捲冰淇淋|酷聖石|哈根達斯",
        "衛生紙": r"衛生紙|串衛生紙",
    }
    keyword_hits = Counter()
    for a in valid_articles:
        text = f"{a['title']}\n{a['body_text']}"
        for label, pat in keyword_defs.items():
            if re.search(pat, text, re.IGNORECASE):
                keyword_hits[label] += 1

    report = {
        "overview": {
            "pages_scanned": index_data["pages_scanned"],
            "total_index_entries": index_data["total_entries"],
            "category_distribution": index_data["category_distribution"],
            "trade_articles_fetched": total_art,
            "deleted_404_count": deleted_404,
            "valid_trade_articles": len(valid_articles),
        },
        "index_edge_cases": {
            "non_standard_brackets_count": len(non_standard_brackets),
            "non_standard_brackets_samples": non_standard_brackets[:15],
            "untagged_titles_count": len(untagged_entries),
            "untagged_titles_samples": untagged_entries[:15],
            "top_sold_title_tokens": sold_title_patterns.most_common(20),
            "top_pending_title_tokens": pending_title_patterns.most_common(15),
        },
        "scraper_hygiene": {
            "missing_meta_header_count": missing_meta_header,
            "edited_articles_count": len(edited_articles),
            "edited_articles_pct": round(len(edited_articles) * 100 / max(1, len(valid_articles)), 1),
            "articles_with_author_pushes": len(with_author_pushes),
            "residual_sent_from_count": len(residual_sent_from),
            "residual_sent_from_samples": residual_sent_from[:15],
            "suspicious_short_bodies_count": len(suspicious_short_bodies),
            "suspicious_short_bodies": suspicious_short_bodies[:15],
            "missing_contact_field_count": len(missing_contact_field),
            "missing_contact_samples": missing_contact_field[:10],
            "fullwidth_space_articles": fullwidth_space_count,
            "zero_width_char_articles": zero_width_count,
            "privacy_line_mentions": has_line_mention,
            "privacy_phone_numbers": has_phone_pattern,
        },
        "format_patterns": {
            "multi_item_articles": multi_item_posts,
            "multi_item_pct": round(multi_item_posts * 100 / max(1, len(valid_articles)), 1),
            "top_field_headers": colon_header_counter.most_common(25),
            "price_patterns": dict(price_patterns),
            "expiry_patterns": dict(expiry_patterns),
            "top_inline_sold_markers": inline_sold_counter.most_common(20),
            "author_push_samples": author_push_samples,
        },
        "seller_behavior": {
            "unique_authors": len(posts_by_author),
            "repeat_authors_in_14d": len(repeat_authors),
            "repeat_author_pct": round(len(repeat_authors) * 100 / max(1, len(posts_by_author)), 1),
            "top_frequent_authors": [
                {"author": u, "post_count": len(lst), "titles": [x["title"] for x in lst[:5]]}
                for u, lst in sorted(posts_by_author.items(), key=lambda kv: len(kv[1]), reverse=True)[:10]
            ],
        },
        "popular_topics_top": keyword_hits.most_common(20),
    }
    return report


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    samples_dir = Path(__file__).resolve().parent / "samples"
    report = analyze(samples_dir)
    out_path = samples_dir / "two_weeks_analysis.json"
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
