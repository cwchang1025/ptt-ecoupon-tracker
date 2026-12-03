"""
獨立驗證集（Holdout）評估腳本：
針對未曾用於調規則的前兩週 PTT e-coupon 文章，全面檢測 scraper.py 的：
1. 抓取與欄位完整率（title / author / posted_at / 內頁表頭缺失救回率）
2. 列表分類覆蓋率與漏判清單
3. 售出 / 洽中辨識的漏判候選（False Negatives）與誤殺候選（False Positives）
4. 作者推文結案辨識狀況
5. 內文清洗衛生度，以及對照原始 HTML 檢查是否因 "--" 誤截斷正文
"""

from __future__ import annotations

import json
import re
import sys
from collections import Counter
from pathlib import Path

from bs4 import BeautifulSoup


BROAD_STATUS_RE = re.compile(
    r"售出|售完|完售|全售|皆售|均售|已售|賣出|賣完|暫售|停售|洽中|結標|結束|換出|贈出|額滿|暫滿|預訂|保留|取消"
)
SUSPECT_FP_RE = re.compile(r"未售|尚未|售完為止|不退|可拆|未滿|滿額")
SENT_FROM_RE = re.compile(r"sent from\s+[^\n]+", re.IGNORECASE)
SYS_LINE_RE = re.compile(r"※\s*(?:發信站|文章網址|編輯):")
REMINDER_RE = re.compile(r"<發文提醒>|<閱讀上方文字後可刪除提示>")


def extract_raw_before_origin(html: str) -> str:
    """獨立於 scraper.py：僅切掉表頭、推文與「※ 發信站:」，用來比對是否誤截斷正文。"""
    if not html:
        return ""
    soup = BeautifulSoup(html, "html.parser")
    main = soup.select_one("div#main-content")
    if not main:
        return ""
    for el in main.select("div.article-metaline, div.article-metaline-right, div.push, div.richcontent"):
        el.decompose()
    text = main.get_text()
    m = re.search(r"\n※\s*發信站:", text)
    if m:
        text = text[: m.start()]
    return text.strip()


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    samples_dir = Path(__file__).resolve().parent / "samples"
    idx_data = json.loads((samples_dir / "holdout_index.json").read_text(encoding="utf-8"))
    entries = idx_data["entries"]

    articles: list[dict] = []
    with (samples_dir / "holdout_articles.jsonl").open("r", encoding="utf-8") as f:
        for line in f:
            if line.strip():
                articles.append(json.loads(line))

    raw_map: dict[str, str] = {}
    raw_path = samples_dir / "holdout_raw.jsonl"
    if raw_path.exists():
        with raw_path.open("r", encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    row = json.loads(line)
                    raw_map[row["post_id"]] = row.get("html", "")

    # 1. 列表分類檢查
    non_deleted_entries = [e for e in entries if not e["is_deleted"]]
    untagged_entries = [e["title"] for e in non_deleted_entries if e["category"] is None]
    non_trade_in_articles = [
        {"post_id": a["post_id"], "category": a["category"], "title": a["title"]}
        for a in articles
        if a["category"] not in ("交易", "出售", "讓售", "售出", "已售", "已售出")
    ]

    # 2. 抓取與欄位完整率
    valid_articles = [a for a in articles if not a["is_deleted"]]
    deleted_404 = sum(1 for a in articles if a["is_deleted"])
    missing_title = [a["post_id"] for a in valid_articles if not a.get("title")]
    missing_author = [a["post_id"] for a in valid_articles if not a.get("author")]
    missing_posted_at = [a["post_id"] for a in valid_articles if not a.get("posted_at")]
    rescued_meta_header = sum(1 for a in valid_articles if not a.get("posted_at_raw"))
    title_mismatch_count = sum(
        1
        for a in valid_articles
        if a.get("article_meta_title") and a["title"].strip() != a["article_meta_title"].strip()
    )

    # 3. 售出 / 洽中狀態分布 & 漏判 / 誤殺候選
    status_dist = Counter(a["effective_post_status"] for a in valid_articles)

    fn_candidates = []
    fp_candidates = []
    for a in valid_articles:
        t_idx = a.get("index_title") or a["title"]
        t_meta = a.get("article_meta_title") or ""
        st = a["effective_post_status"]
        if st == "active" and (BROAD_STATUS_RE.search(t_idx) or BROAD_STATUS_RE.search(t_meta)):
            fn_candidates.append(
                {
                    "post_id": a["post_id"],
                    "index_title": t_idx,
                    "meta_title": t_meta,
                }
            )
        elif st in ("sold", "pending"):
            # 抽查可能誤殺：含反例詞、或斜線多品項卻沒有明顯句尾售出
            if SUSPECT_FP_RE.search(t_idx) or ("/" in t_idx and not re.search(r"(?:售出|售完|完售|已售|暫售|洽中)\s*[\)）】\]]*$", t_idx)):
                fp_candidates.append(
                    {
                        "post_id": a["post_id"],
                        "status": st,
                        "title_status": a["title_status"],
                        "push_status": a.get("author_push_status"),
                        "index_title": t_idx,
                    }
                )

    # 4. 作者推文全數列出供人工檢視
    author_push_cases = [
        {
            "post_id": a["post_id"],
            "index_title": a.get("index_title", a["title"]),
            "title_status": a["title_status"],
            "author_push_status": a.get("author_push_status"),
            "effective_post_status": a["effective_post_status"],
            "pushes": [p["content"] for p in a["author_pushes"]],
        }
        for a in valid_articles
        if a.get("author_pushes")
    ]

    # 5. 內文清洗衛生度 + 誤截斷檢查（對照 raw HTML）
    residual_sent_from = []
    residual_sys_line = []
    residual_reminder = []
    residual_fullwidth_space = 0
    residual_trailing_dash = 0
    truncation_suspects = []

    for a in valid_articles:
        body = a["body_text"]
        if SENT_FROM_RE.search(body):
            residual_sent_from.append({"post_id": a["post_id"], "match": SENT_FROM_RE.search(body).group(0)})  # type: ignore[union-attr]
        if SYS_LINE_RE.search(body):
            residual_sys_line.append(a["post_id"])
        if REMINDER_RE.search(body):
            residual_reminder.append(a["post_id"])
        if "\u3000" in body:
            residual_fullwidth_space += 1
        if re.search(r"[-=_~]{3,}\s*$", body):
            residual_trailing_dash += 1

        raw_html = raw_map.get(a["post_id"])
        if raw_html:
            raw_before = extract_raw_before_origin(raw_html)
            # 若原文有「交易方式 / 聯絡方式 / 商品價格」但清洗後 body_text 卻不見，代表很可能被 "\n--\n" 誤截斷！
            lost_keywords = [
                kw
                for kw in ("商品價格", "交易方式", "聯絡方式", "站內信", "期限")
                if kw in raw_before and kw not in body
            ]
            if lost_keywords:
                truncation_suspects.append(
                    {
                        "post_id": a["post_id"],
                        "title": a["title"],
                        "lost_keywords": lost_keywords,
                        "clean_len": len(body),
                        "raw_len": len(raw_before),
                        "body_tail": body[-100:],
                    }
                )

    report = {
        "overview": {
            "pages_scanned": idx_data["pages_scanned"],
            "window_start_ts": idx_data.get("window_start_ts"),
            "window_end_ts": idx_data.get("window_end_ts"),
            "total_index_entries": len(entries),
            "non_deleted_index_entries": len(non_deleted_entries),
            "category_distribution": idx_data["category_distribution"],
            "trade_articles_fetched": len(articles),
            "deleted_404_count": deleted_404,
            "valid_trade_articles": len(valid_articles),
        },
        "completeness": {
            "missing_title": missing_title,
            "missing_author": missing_author,
            "missing_posted_at": missing_posted_at,
            "rescued_missing_meta_header_count": rescued_meta_header,
            "index_vs_meta_title_mismatch_count": title_mismatch_count,
            "index_vs_meta_title_mismatch_pct": round(
                title_mismatch_count * 100 / max(1, len(valid_articles)), 1
            ),
        },
        "category_check": {
            "untagged_count": len(untagged_entries),
            "untagged_samples": untagged_entries[:20],
            "non_trade_in_articles_count": len(non_trade_in_articles),
            "non_trade_in_articles": non_trade_in_articles[:20],
        },
        "status_evaluation": {
            "effective_status_distribution": dict(status_dist),
            "fn_candidates_count": len(fn_candidates),
            "fn_candidates": fn_candidates,
            "fp_candidates_count": len(fp_candidates),
            "fp_candidates": fp_candidates,
        },
        "author_pushes_evaluation": {
            "total_with_author_pushes": len(author_push_cases),
            "cases": author_push_cases,
        },
        "cleaning_hygiene": {
            "residual_sent_from_count": len(residual_sent_from),
            "residual_sent_from": residual_sent_from[:10],
            "residual_sys_line_count": len(residual_sys_line),
            "residual_reminder_count": len(residual_reminder),
            "residual_fullwidth_space": residual_fullwidth_space,
            "residual_trailing_dash": residual_trailing_dash,
            "truncation_suspects_count": len(truncation_suspects),
            "truncation_suspects": truncation_suspects[:25],
        },
    }

    out_path = samples_dir / "holdout_evaluation.json"
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"評估報告已儲存至：{out_path}")
    print(
        json.dumps(
            {
                "overview": report["overview"],
                "completeness": report["completeness"],
                "category_untagged": report["category_check"]["untagged_count"],
                "status_distribution": report["status_evaluation"]["effective_status_distribution"],
                "fn_candidates_count": report["status_evaluation"]["fn_candidates_count"],
                "fp_candidates_count": report["status_evaluation"]["fp_candidates_count"],
                "author_pushes_count": report["author_pushes_evaluation"]["total_with_author_pushes"],
                "cleaning_hygiene_summary": {
                    k: v
                    for k, v in report["cleaning_hygiene"].items()
                    if not isinstance(v, list)
                },
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
