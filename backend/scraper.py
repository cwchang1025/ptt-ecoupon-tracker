"""
PTT e-coupon 看板爬蟲模組（經兩週 1,266 筆列表 / 921 篇真實交易文實測校準版）

核心機制：
1. 抓取 e-coupon 列表頁（自動於 .r-list-sep 停止以排除置頂公告）。
2. 優先採用列表頁最新標題（index_title），解決 PTT 按 T 改標題不會更新內頁表頭的問題（佔 36.9%）。
3. 精準辨識各種標題與作者推文的售出 / 洽中寫法（含無括號尾綴、漏右括號、錯字「以售出」，並排除「未售完 / 售完為止」與多品項局部售完誤判）。
4. 清洗手機簽名檔、ASCII 簽名檔、<發文提醒>、系統編輯列、全形空白與尾部分隔線。
5. 標註非新台幣計價線索（P幣 / OP點），供下游解析器防呆。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Optional
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup, Tag

PTT_BASE_URL = "https://www.ptt.cc"
BOARD_NAME = "e-coupon"
BOARD_INDEX_URL = f"{PTT_BASE_URL}/bbs/{BOARD_NAME}/index.html"

TAIWAN_TZ = timezone(timedelta(hours=8))

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
}

# 擷取文章 ID 與內含發文 Unix 時間戳
POST_ID_RE = re.compile(r"/bbs/[^/]+/(M\.(\d+)\.A\.[A-Z0-9]+)\.html")
POST_ID_TS_RE = re.compile(r"^M\.(\d+)\.A\.")

# 擷取標題分類：支援前置狀態如 "(已售出) [交易] ..." 以及全半形混搭括號 [交易］/【交易】
CATEGORY_RE = re.compile(
    r"^\s*(?:Re:\s*)?(?:[\(（【\[［][^\)）】\]］]{1,8}[\)）】\]］]\s*)?[\[\［【]\s*([^\]\］】]{1,10})\s*[\]\］】]"
)

# 明確聲明「尚有未售出商品」的護欄（只要標題出現這些詞，絕不整篇判為 sold）
STILL_AVAILABLE_GUARD_RE = re.compile(r"未售[出完]|尚未[賣售][出完]|還沒[賣售][出完]")
# 中性說明詞遮罩（避免把「售完為止 / 售出不退」誤當成售出狀態）
NEUTRAL_PHRASE_MASK_RE = re.compile(r"售完為止|售出不退")

# 核心售出詞彙（供括號、句首、句尾共用）
_SOLD_CORE = (
    r"(?:全部?|全數|皆|均)?(?:[已以]?售[出完]|完售|已完售|[已以]?賣[出完]|已全售|全售|"
    r"[已以]?換[出完]|已贈[出完]|停售|結標)"
)
_SOLD_SHORT_CORE = r"(?:已售|換出|贈出|結束)"

# 括號型售出（支援 () [] 【】 <> 〔〕 《》、漏右括號至句尾，以及括號內附帶「感謝 / 謝謝 / 勿來信」）
BRACKET_SOLD_RE = re.compile(
    rf"[\[\［\(（【<《〔]\s*(?:{_SOLD_CORE}|{_SOLD_SHORT_CORE})"
    r"(?:[\s，,。！!~～]*(?:感謝[^\]\］\)）】>》〕]*|謝謝[^\]\］\)）】>》〕]*|勿再?來信[^\]\］\)）】>》〕]*))?"
    r"\s*(?:[\]\］\)）】>》〕]|$)"
)

# 句首售出（去掉 [交易] 分類後緊接售出詞，不論後面有無空白或標點，例如「[交易] 已售出Garena...」、「[交易] 結束」）
EDGE_SOLD_PREFIX_RE = re.compile(
    r"^\s*(?:Re:\s*)?(?:[\[\［【][^\]\］】]+[\]\］】]\s*)?"
    rf"(?:{_SOLD_CORE}|結束\s*$)"
)

# 句尾售出（不論前面有無空白，允許句尾帶「謝謝 / 感謝 / 勿來信」，例如「...(1:250)已售出」、「...已售出 勿來信」）
EDGE_SOLD_SUFFIX_RE = re.compile(
    rf"(?:{_SOLD_CORE}|已售)"
    r"(?:[\s，,。！!~～/／|｜\-—]*(?:感謝.*|謝謝.*|勿再?來信.*|停售))?\s*$"
)

# 洽中 / 暫售 / 保留（含括號型、句首「[交易] 暫售 ...」與句尾「... 洽中/暫售」）
TITLE_PENDING_RE = re.compile(
    r"(?:[\[\［\(（【<《〔]\s*(?:洽中|暫售|暫停|暫滿|預訂|預定|保留)[^\]\］\)）】>》〕]*(?:[\]\］\)）】>》〕]|$))"
    r"|(?:\s*(?:Re:\s*)?(?:[\[\［【][^\]\］】]+[\]\］】]\s*)(?:洽中|暫售|暫停|暫滿)(?:[\s\-—:：|｜]|$))"
    r"|(?:(?:洽中|暫售|暫滿)\s*$)"
)

# 作者自推文整篇結案判斷（支援「已完售」、「售出囉，謝謝～～」、「已售出 感謝版主」等）
PUSH_ALL_SOLD_RE = re.compile(
    r"^(?:全部?|全數|皆|均)?(?:[已以]?售[出完]|完售|已完售|已售|[已以]?賣[出完]|換出|贈出)"
    r"(?:[囉了啦呀喔~～，,。！!\s]*(?:勿再?來信.*|不一一回信.*|謝謝.*|感謝.*))?$"
)
PUSH_PENDING_RE = re.compile(r"^(?:暫售[出]?|洽中|太多來信.*暫滿|暫滿.*)$")

# 擷取 PTT 編輯紀錄行
EDIT_LINE_RE = re.compile(
    r"※\s*編輯:\s*(\S+)\s*\([^)]*\),\s*(\d{2}/\d{2}/\d{4}\s+\d{2}:\d{2}:\d{2})"
)

# 清除忘刪的 PTT 發文提醒（含完整區塊與殘留單行標籤）、手機 App 簽名檔、系統列與尾部分隔線
POST_REMINDER_RE = re.compile(
    r"<發文提醒>[\s\S]*?<閱讀上方文字後可刪除提示>\s*|^\s*<(?:發文提醒|閱讀上方文字後可刪除提示)>\s*$",
    re.MULTILINE,
)
MOBILE_SIG_RE = re.compile(r"\n-{2,}\s*\nSent from [^\n]+[\s\S]*$", re.IGNORECASE)
SYSTEM_FOOTER_LINE_RE = re.compile(r"^\s*※\s*(?:發信站|文章網址|編輯|轉錄者):.*$", re.MULTILINE)
TRAILING_DIVIDER_RE = re.compile(r"(?:\n\s*[-=_~]{3,}\s*)+\Z")
ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff]")

# 常見欄位標頭（擴充支援實測高頻欄位與【...】寫法）
TEMPLATE_FIELD_RE = re.compile(
    r"^\s*【?(商品名稱(?:/價格)?|商品|交易地區|商品價格|價格|售價|單價|出售金額|商品數量|出售數量|庫存|"
    r"新舊狀況|期限|兌換期限|有效期限|使用期限|效期|交易方式|付款方式|聯絡方式|其他說明|備註)】?\s*[：:]\s*(.*)$"
)

# 若 "--" 分隔線後方仍出現正文核心欄位，代表是賣家自畫分隔線而非簽名檔
BODY_FIELD_IN_TAIL_RE = re.compile(r"商品價格|交易方式|付款方式|聯絡方式|站內信|新舊狀況|兌換期限")
MULTI_ITEM_SEP_RE = re.compile(r"[/／&＆、+]")

# 非新台幣計價偵測（P幣 / OP點數）
PCOIN_HINT_RE = re.compile(r"\d+\s*[pP]幣|稅後\s*\d+\s*[pP]?|\b\d+\s*[pP]\b")
OP_CURRENCY_HINT_RE = re.compile(r"\d+\s*(?:op|OP|Open\s*Point)(?:點)?(?![a-zA-Z])")

PTT_POST_TIME_FMT = "%a %b %d %H:%M:%S %Y"
PTT_EDIT_TIME_FMT = "%m/%d/%Y %H:%M:%S"


@dataclass
class IndexEntry:
    """列表頁上的單筆文章摘要。"""

    post_id: Optional[str]
    url: Optional[str]
    title: str
    category: Optional[str]
    author: str
    date_str: str
    push_count: str
    is_reply: bool
    is_deleted: bool
    title_status: str  # active | pending | sold | deleted


@dataclass
class PushComment:
    """單筆推文紀錄。"""

    tag: str
    user: str
    content: str
    ip_datetime: str


@dataclass
class ArticleDetail:
    """單篇文章抓取與初篩解析結果。"""

    post_id: str
    url: str
    http_status: int
    is_deleted: bool
    title: str = ""  # 優先使用列表頁最新標題（反映按 T 改標題）
    article_meta_title: str = ""  # 內頁原始表頭標題
    category: Optional[str] = None
    title_status: str = "active"
    author_push_status: Optional[str] = None  # 作者推文結案狀態：sold | pending | None
    effective_post_status: str = "active"  # 綜合列表標題 + 內頁標題 + 作者推文的最終文章級狀態
    author: str = ""
    author_raw: str = ""
    board: str = BOARD_NAME
    posted_at_raw: str = ""
    posted_at: Optional[str] = None  # ISO-8601 (+08:00)
    last_edited_at: Optional[str] = None  # ISO-8601 (+08:00)
    edit_count: int = 0
    edit_timestamps: list[str] = field(default_factory=list)
    body_text: str = ""
    template_fields: dict[str, str] = field(default_factory=dict)
    currency_hints: list[str] = field(default_factory=list)
    author_pushes: list[dict[str, str]] = field(default_factory=list)
    total_pushes: int = 0
    content_hash: str = ""
    fetched_at: str = ""


def parse_category(title: str) -> Optional[str]:
    match = CATEGORY_RE.search(title)
    if not match:
        return None
    cat = match.group(1).strip()
    return cat


def detect_title_status(title: str, is_deleted: bool) -> str:
    """精準判斷標題層級是否整篇已售出或洽中（避開「未售完」、「售完為止」與多品項局部括號）。"""
    if is_deleted:
        return "deleted"

    # 若標題明確寫出「未售出 / 未售完 / 還沒賣出」，代表仍有商品可買，絕不整篇判為 sold
    if STILL_AVAILABLE_GUARD_RE.search(title):
        return "active"

    # 遮罩中性說明詞（售完為止 / 售出不退）
    masked = NEUTRAL_PHRASE_MASK_RE.sub("", title)
    category = parse_category(masked) or ""
    if category in {"售出", "已售", "已售出", "售完", "完售", "結束"}:
        return "sold"
    if category in {"洽中", "暫售", "保留"}:
        return "pending"

    if EDGE_SOLD_PREFIX_RE.search(masked) or EDGE_SOLD_SUFFIX_RE.search(masked):
        return "sold"

    # 括號售出檢查：若標題有 / & 、 + 分隔多品項，須確認是否為首尾總括或「每個分段皆已標售出」
    b_matches = list(BRACKET_SOLD_RE.finditer(masked))
    if b_matches:
        body_after_cat = re.sub(
            r"^\s*(?:Re:\s*)?(?:[\[\［【][^\]\］】]+[\]\］】]\s*)?", "", masked
        ).strip()
        segments = [s.strip() for s in MULTI_ITEM_SEP_RE.split(body_after_cat) if s.strip()]
        has_multi_items = len(segments) >= 2
        first_m = b_matches[0]
        last_m = b_matches[-1]
        at_head = body_after_cat[: first_m.start() - (len(masked) - len(body_after_cat))].strip() == ""
        at_tail = masked[last_m.end() :].strip() == ""
        all_segments_sold = has_multi_items and all(BRACKET_SOLD_RE.search(seg) for seg in segments)

        if not has_multi_items or at_head or at_tail or all_segments_sold:
            return "sold"

    if TITLE_PENDING_RE.search(masked):
        return "pending"

    return "active"


def detect_author_push_status(author_pushes: list[dict[str, str]]) -> Optional[str]:
    """檢查賣家本人在推文最後留下的整篇結案狀態（如「已售出」、「售完」、「洽中」）。"""
    status: Optional[str] = None
    for p in author_pushes:
        txt = p.get("content", "").strip()
        if not txt:
            continue
        if PUSH_ALL_SOLD_RE.match(txt):
            status = "sold"
        elif PUSH_PENDING_RE.match(txt):
            status = "pending"
    return status


def combine_post_status(
    is_deleted: bool,
    index_title_status: str,
    meta_title_status: str,
    author_push_status: Optional[str],
) -> str:
    if is_deleted or index_title_status == "deleted":
        return "deleted"
    if "sold" in (index_title_status, meta_title_status, author_push_status):
        return "sold"
    if "pending" in (index_title_status, meta_title_status, author_push_status):
        return "pending"
    return "active"


def detect_currency_hints(title: str, body_text: str) -> list[str]:
    """偵測文章是否包含 P幣 或 OP點數 計價，提醒下游解析器注意幣別換算或排除。"""
    combined = f"{title}\n{body_text}"
    hints: list[str] = []
    if PCOIN_HINT_RE.search(combined):
        hints.append("P幣")
    if OP_CURRENCY_HINT_RE.search(combined):
        hints.append("OP點")
    return hints


def parse_ptt_datetime(raw: str) -> Optional[str]:
    cleaned = re.sub(r"\s+", " ", raw.strip())
    if not cleaned:
        return None
    try:
        dt = datetime.strptime(cleaned, PTT_POST_TIME_FMT).replace(tzinfo=TAIWAN_TZ)
        return dt.isoformat()
    except ValueError:
        return None


def parse_edit_datetime(raw: str) -> Optional[str]:
    try:
        dt = datetime.strptime(raw.strip(), PTT_EDIT_TIME_FMT).replace(tzinfo=TAIWAN_TZ)
        return dt.isoformat()
    except ValueError:
        return None


def parse_post_id_datetime(post_id: str) -> Optional[str]:
    m = POST_ID_TS_RE.match(post_id)
    if not m:
        return None
    try:
        ts = int(m.group(1))
        return datetime.fromtimestamp(ts, tz=TAIWAN_TZ).isoformat()
    except (ValueError, OSError):
        return None


def normalize_text(text: str) -> str:
    """統一清除零寬字元並將全形空白轉為半形空白。"""
    text = ZERO_WIDTH_RE.sub("", text)
    text = text.replace("\u3000", " ")
    return text


def extract_template_fields(body_text: str) -> dict[str, str]:
    fields: dict[str, list[str]] = {}
    current_key: Optional[str] = None

    for line in body_text.splitlines():
        match = TEMPLATE_FIELD_RE.match(line)
        if match:
            current_key = match.group(1)
            value = match.group(2).strip()
            fields.setdefault(current_key, [])
            if value:
                fields[current_key].append(value)
        elif current_key is not None:
            stripped = line.strip()
            if stripped:
                fields[current_key].append(stripped)

    return {k: "\n".join(v).strip() for k, v in fields.items() if v}


def compute_content_hash(title: str, body_text: str, author_pushes: list[dict[str, str]]) -> str:
    normalized_body = re.sub(r"[ \t]+", " ", body_text.strip())
    push_sig = "\n".join(f"{p['tag']}|{p['content']}" for p in author_pushes)
    payload = f"{title.strip()}\n---\n{normalized_body}\n---\n{push_sig}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class PttScraper:
    """PTT 網頁版爬蟲（含禮貌限速與重試機制）。"""

    def __init__(
        self,
        board: str = BOARD_NAME,
        min_delay: float = 0.9,
        jitter: float = 0.4,
        timeout: float = 15.0,
        max_retries: int = 3,
    ) -> None:
        self.board = board
        self.index_url = f"{PTT_BASE_URL}/bbs/{board}/index.html"
        self.min_delay = min_delay
        self.jitter = jitter
        self.max_retries = max_retries
        self._last_request_ts = 0.0
        self.client = httpx.Client(
            headers=DEFAULT_HEADERS,
            cookies={"over18": "1"},
            timeout=timeout,
            follow_redirects=True,
        )

    def __enter__(self) -> "PttScraper":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def close(self) -> None:
        self.client.close()

    def _polite_sleep(self) -> None:
        if self._last_request_ts <= 0:
            return
        target_gap = self.min_delay + random.uniform(0.0, self.jitter)
        elapsed = time.monotonic() - self._last_request_ts
        if elapsed < target_gap:
            time.sleep(target_gap - elapsed)

    def _get(self, url: str) -> httpx.Response:
        last_exc: Optional[Exception] = None
        for attempt in range(1, self.max_retries + 1):
            self._polite_sleep()
            try:
                self._last_request_ts = time.monotonic()
                resp = self.client.get(url)
                if resp.status_code in (429, 500, 502, 503, 504):
                    backoff = (2 ** attempt) + random.uniform(0.5, 1.5)
                    time.sleep(backoff)
                    continue
                return resp
            except httpx.HTTPError as exc:
                last_exc = exc
                backoff = (2 ** attempt) + random.uniform(0.3, 1.0)
                time.sleep(backoff)
        if last_exc:
            raise last_exc
        raise RuntimeError(f"Failed to fetch {url} after {self.max_retries} retries")

    def fetch_index_page(self, url: Optional[str] = None) -> tuple[list[IndexEntry], Optional[str]]:
        target_url = url or self.index_url
        resp = self._get(target_url)
        resp.raise_for_status()

        soup = BeautifulSoup(resp.text, "html.parser")
        prev_url = self._extract_prev_page_url(soup)

        container = soup.select_one("div.r-list-container")
        if not container:
            return [], prev_url

        entries: list[IndexEntry] = []
        for child in container.children:
            if not isinstance(child, Tag):
                continue
            classes = child.get("class") or []
            if "r-list-sep" in classes:
                break
            if "r-ent" not in classes:
                continue

            entry = self._parse_index_entry(child)
            if entry:
                entries.append(entry)

        entries.reverse()
        return entries, prev_url

    def _extract_prev_page_url(self, soup: BeautifulSoup) -> Optional[str]:
        for link in soup.select("div.btn-group-paging a.btn"):
            if "上頁" in link.get_text():
                href = link.get("href")
                if href:
                    return urljoin(PTT_BASE_URL, str(href))
        return None

    def _parse_index_entry(self, node: Tag) -> Optional[IndexEntry]:
        title_div = node.select_one("div.title")
        if not title_div:
            return None

        link = title_div.select_one("a")
        title_text = normalize_text(title_div.get_text(strip=True))
        nrec_div = node.select_one("div.nrec")
        author_div = node.select_one("div.meta div.author")
        date_div = node.select_one("div.meta div.date")

        author = author_div.get_text(strip=True) if author_div else ""
        date_str = date_div.get_text(strip=True) if date_div else ""
        push_count = nrec_div.get_text(strip=True) if nrec_div else ""

        if link and link.get("href"):
            href = str(link.get("href"))
            full_url = urljoin(PTT_BASE_URL, href)
            id_match = POST_ID_RE.search(href)
            post_id = id_match.group(1) if id_match else None
            is_deleted = False
        else:
            full_url = None
            post_id = None
            is_deleted = True

        is_reply = title_text.lstrip().startswith("Re:")
        category = parse_category(title_text)
        title_status = detect_title_status(title_text, is_deleted)

        return IndexEntry(
            post_id=post_id,
            url=full_url,
            title=title_text,
            category=category,
            author=author,
            date_str=date_str,
            push_count=push_count,
            is_reply=is_reply,
            is_deleted=is_deleted,
            title_status=title_status,
        )

    def fetch_recent_entries(self, pages: int = 2) -> list[IndexEntry]:
        all_entries: list[IndexEntry] = []
        seen_ids: set[str] = set()
        next_url: Optional[str] = self.index_url

        for _ in range(max(1, pages)):
            if not next_url:
                break
            page_entries, prev_url = self.fetch_index_page(next_url)
            for entry in page_entries:
                if entry.post_id:
                    if entry.post_id in seen_ids:
                        continue
                    seen_ids.add(entry.post_id)
                all_entries.append(entry)
            next_url = prev_url

        return all_entries

    def parse_article_response(
        self,
        html: str,
        status_code: int,
        url: str,
        fallback_entry: Optional[IndexEntry] = None,
    ) -> ArticleDetail:
        """將單篇文章 HTTP 回應解析為乾淨的結構化 ArticleDetail。"""
        id_match = POST_ID_RE.search(url)
        post_id = id_match.group(1) if id_match else url.rsplit("/", 1)[-1].replace(".html", "")
        fetched_at = datetime.now(TAIWAN_TZ).isoformat()

        if status_code == 404:
            return ArticleDetail(
                post_id=post_id,
                url=url,
                http_status=404,
                is_deleted=True,
                title=fallback_entry.title if fallback_entry else "",
                author=fallback_entry.author if fallback_entry else "",
                title_status="deleted",
                effective_post_status="deleted",
                fetched_at=fetched_at,
            )

        soup = BeautifulSoup(html, "html.parser")
        main = soup.select_one("div#main-content")
        if not main:
            return ArticleDetail(
                post_id=post_id,
                url=url,
                http_status=status_code,
                is_deleted=True,
                title=fallback_entry.title if fallback_entry else "",
                author=fallback_entry.author if fallback_entry else "",
                title_status="deleted",
                effective_post_status="deleted",
                fetched_at=fetched_at,
            )

        meta_map: dict[str, str] = {}
        for meta in main.select("div.article-metaline, div.article-metaline-right"):
            tag_el = meta.select_one("span.article-meta-tag")
            val_el = meta.select_one("span.article-meta-value")
            if tag_el and val_el:
                meta_map[tag_el.get_text(strip=True)] = normalize_text(val_el.get_text(strip=True))

        author_raw = meta_map.get("作者", "")
        author_id = author_raw.split(" ", 1)[0].strip() if author_raw else ""
        if not author_id and fallback_entry:
            author_id = fallback_entry.author
            author_raw = author_raw or fallback_entry.author

        article_meta_title = meta_map.get("標題", "")
        # 關鍵修正：優先採用列表頁標題（反映賣家按 T 修改後的最新標題與售出標記）
        effective_title = (
            fallback_entry.title
            if (fallback_entry and fallback_entry.title)
            else article_meta_title
        )
        category = parse_category(effective_title) or parse_category(article_meta_title)
        board = meta_map.get("看板", self.board)
        posted_at_raw = meta_map.get("時間", "")
        posted_at = parse_ptt_datetime(posted_at_raw) or parse_post_id_datetime(post_id)

        edit_timestamps: list[str] = []
        for f2 in main.select("span.f2"):
            text = f2.get_text()
            for m in EDIT_LINE_RE.finditer(text):
                iso = parse_edit_datetime(m.group(2))
                if iso:
                    edit_timestamps.append(iso)

        pushes: list[PushComment] = []
        for push_div in main.select("div.push"):
            tag_el = push_div.select_one("span.push-tag")
            user_el = push_div.select_one("span.push-userid")
            content_el = push_div.select_one("span.push-content")
            dt_el = push_div.select_one("span.push-ipdatetime")
            if not user_el:
                continue
            raw_content = normalize_text(content_el.get_text() if content_el else "")
            cleaned_content = re.sub(r"^\s*:\s*", "", raw_content).strip()
            pushes.append(
                PushComment(
                    tag=tag_el.get_text(strip=True) if tag_el else "",
                    user=user_el.get_text(strip=True),
                    content=cleaned_content,
                    ip_datetime=dt_el.get_text(strip=True) if dt_el else "",
                )
            )

        author_pushes = [
            {
                "tag": p.tag,
                "content": p.content,
                "ip_datetime": p.ip_datetime,
            }
            for p in pushes
            if author_id and p.user.lower() == author_id.lower()
        ]

        body_text = self._extract_clean_body(main)
        template_fields = extract_template_fields(body_text)

        index_title_status = detect_title_status(effective_title, False)
        meta_title_status = detect_title_status(article_meta_title, False)
        author_push_status = detect_author_push_status(author_pushes)
        effective_post_status = combine_post_status(
            False, index_title_status, meta_title_status, author_push_status
        )
        currency_hints = detect_currency_hints(effective_title, body_text)
        content_hash = compute_content_hash(effective_title, body_text, author_pushes)

        return ArticleDetail(
            post_id=post_id,
            url=url,
            http_status=status_code,
            is_deleted=False,
            title=effective_title,
            article_meta_title=article_meta_title,
            category=category,
            title_status=index_title_status,
            author_push_status=author_push_status,
            effective_post_status=effective_post_status,
            author=author_id,
            author_raw=author_raw,
            board=board,
            posted_at_raw=posted_at_raw,
            posted_at=posted_at,
            last_edited_at=edit_timestamps[-1] if edit_timestamps else None,
            edit_count=len(edit_timestamps),
            edit_timestamps=edit_timestamps,
            body_text=body_text,
            template_fields=template_fields,
            currency_hints=currency_hints,
            author_pushes=author_pushes,
            total_pushes=len(pushes),
            content_hash=content_hash,
            fetched_at=fetched_at,
        )

    def fetch_article(
        self, url: str, fallback_entry: Optional[IndexEntry] = None
    ) -> ArticleDetail:
        resp = self._get(url)
        if resp.status_code != 404:
            resp.raise_for_status()
        return self.parse_article_response(
            resp.text if resp.status_code != 404 else "",
            resp.status_code,
            url,
            fallback_entry=fallback_entry,
        )

    def _extract_clean_body(self, main: Tag) -> str:
        clone = BeautifulSoup(str(main), "html.parser").select_one("div#main-content")
        assert clone is not None

        for el in clone.select(
            "div.article-metaline, div.article-metaline-right, div.push, div.richcontent"
        ):
            el.decompose()

        raw_text = normalize_text(clone.get_text())

        # 1. 先切掉發信站系統尾段（※ 發信站: 之後全部屬於系統與編輯紀錄）
        origin_match = re.search(r"\n※\s*發信站:", raw_text)
        if origin_match:
            raw_text = raw_text[: origin_match.start()]

        # 2. 切掉標準 PTT 簽名檔（找最後一個獨立 "--"，且其後方不含交易/聯絡等正文欄位，避免誤切賣家自畫分隔線）
        sig_matches = list(re.finditer(r"\n--\s*(?:\n|$)", raw_text))
        if sig_matches:
            last_sig = sig_matches[-1]
            tail_after_sig = raw_text[last_sig.end() :]
            if not BODY_FIELD_IN_TAIL_RE.search(tail_after_sig):
                raw_text = raw_text[: last_sig.start()]

        # 3. 移除手機 App 簽名（----- \n Sent from JPTT/MoPTT...）
        raw_text = MOBILE_SIG_RE.sub("", raw_text)

        # 4. 移除殘留系統列（※ 編輯: / ※ 文章網址: / ※ 發信站:）
        raw_text = SYSTEM_FOOTER_LINE_RE.sub("", raw_text)

        # 5. 移除賣家忘記刪的 <發文提醒> 提示區塊與孤立標籤
        raw_text = POST_REMINDER_RE.sub("", raw_text)

        # 6. 移除文末純裝飾分隔線（----- / =====）
        raw_text = TRAILING_DIVIDER_RE.sub("", raw_text)

        lines = [line.rstrip() for line in raw_text.splitlines()]
        cleaned = "\n".join(lines).strip()
        return re.sub(r"\n{3,}", "\n\n", cleaned)


def filter_trade_entries(
    entries: Iterable[IndexEntry],
    include_sold: bool = True,
    include_all_categories: bool = False,
) -> list[IndexEntry]:
    """篩選需要追蹤的交易文（排除刪文、回文、徵求與公告）。"""
    result: list[IndexEntry] = []
    for entry in entries:
        if entry.is_deleted or not entry.url or entry.is_reply:
            continue
        if not include_all_categories:
            cat = entry.category or ""
            # 明確排除徵求、交換、公告、情報，避免 "[徵求] xxx (已徵滿/結束)" 混入
            if cat in {"徵求", "交換", "公告", "情報", "問題", "討論", "心得"}:
                continue
            is_trade = cat in {"交易", "出售", "讓售"}
            is_sold = entry.title_status == "sold"
            if not is_trade and not (include_sold and is_sold):
                continue
        result.append(entry)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="PTT e-coupon 實測爬蟲工具")
    parser.add_argument("--pages", type=int, default=2, help="要抓取的列表頁數（預設 2 頁）")
    parser.add_argument("--limit", type=int, default=12, help="最多抓取幾篇內文（預設 12 篇）")
    parser.add_argument(
        "--include-all",
        action="store_true",
        help="抓所有分類（預設僅抓 [交易] 與 [售出] 文）",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=0.9,
        help="每次請求最小間隔秒數（預設 0.9 秒）",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path(__file__).resolve().parent / "samples" / "latest_posts.json",
        help="輸出 JSON 路徑",
    )
    args = parser.parse_args()

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    with PttScraper(min_delay=args.delay) as scraper:
        print(f"正在抓取 PTT {BOARD_NAME} 最新 {args.pages} 頁列表...")
        entries = scraper.fetch_recent_entries(pages=args.pages)
        print(f"列表共取得 {len(entries)} 筆條目（已排除置頂區）。")

        cat_counts: dict[str, int] = {}
        for e in entries:
            key = "(已刪除)" if e.is_deleted else (e.category or "(無分類)")
            cat_counts[key] = cat_counts.get(key, 0) + 1
        print("分類分布：", json.dumps(cat_counts, ensure_ascii=False))

        targets = filter_trade_entries(
            entries, include_sold=True, include_all_categories=args.include_all
        )[: args.limit]
        print(f"篩選出 {len(targets)} 篇目標文章，開始禮貌抓取內文...")

        articles: list[dict] = []
        for idx, entry in enumerate(targets, start=1):
            assert entry.url is not None
            article = scraper.fetch_article(entry.url, fallback_entry=entry)
            articles.append(asdict(article))
            status_tag = f"[{article.effective_post_status}]"
            edit_note = f"編輯 {article.edit_count} 次" if article.edit_count else "未編輯"
            push_note = f"作者自推 {len(article.author_pushes)} 則" if article.author_pushes else ""
            print(
                f"  ({idx:02d}/{len(targets):02d}) {status_tag:9s} {article.post_id} | "
                f"{article.author:14s} | {edit_note:8s} {push_note} | {article.title}"
            )

    args.output.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "board": BOARD_NAME,
        "scraped_at": datetime.now(TAIWAN_TZ).isoformat(),
        "pages_scanned": args.pages,
        "index_entry_count": len(entries),
        "category_distribution": cat_counts,
        "articles_fetched": len(articles),
        "articles": articles,
    }
    args.output.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n完成！已將 {len(articles)} 篇真實文章存至：{args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
