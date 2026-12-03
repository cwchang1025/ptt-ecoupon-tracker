"""
PTT e-coupon AI 結構化解析器（支援 Google Gemini API 與 OpenAI 相容介面）

核心設計原則：
1. 零額外 SDK 相依：直接使用 httpx 呼叫 REST API（支援 Gemini / OpenAI / GitHub Models / Groq / Ollama）。
2. AI 只做語意抽取，不做心算：AI 輸出 raw_price / qty_in_price / price_basis / confidence，
   所有單價換算（合售除法、點數轉每千點、9.1折轉91.0折）、跨年與民國年效期正規化、
   即期入庫鎖定、P幣隔離與合理價格上下限防呆，一律由 Python 確定性程式計算。
3. 解析結果寫入 SQLite listings 表，並於價格或狀態變動時自動寫入 listing_price_changes。

CLI 用法：
    # 離線自測（不需 API Key，驗證換算規則與 Prompt 組裝）
    python backend/parser.py --self-test
    python backend/parser.py --dry-run --limit 2

    # 實際解析資料庫中待處理（pending）的文章
    python backend/parser.py --limit 10
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.db import DEFAULT_DB_PATH, EcouponDB, now_iso  # noqa: E402

PARSER_VERSION = "v1.0"
TAIWAN_TZ = timezone(timedelta(hours=8))

VALID_BRANDS = {
    "全家",
    "7-11",
    "麥當勞",
    "星巴克",
    "點數/即享券",
    "餐飲",
    "電影/娛樂",
    "其他",
}


# ---------- .env 輕量載入（免裝 python-dotenv） ----------


def load_dotenv(env_path: Optional[Path] = None) -> None:
    base_dir = Path(__file__).resolve().parent
    candidates = [env_path] if env_path else [base_dir / ".env", base_dir / "backend.env"]
    for target in candidates:
        if not target or not target.exists():
            continue
        for raw_line in target.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val
        break


# ---------- 確定性日期與價格正規化（不依賴 AI 心算） ----------


def normalize_expiry_date(raw_expiry: Optional[str], posted_date_str: Optional[str]) -> Optional[str]:
    """
    將各種台灣常見效期字串正規化為 YYYY-MM-DD 或 '無期限'（無法辨識回傳 None）。
    支援：
      - '無期限' / '無效期'
      - '2026-12-28' / '2026/12/28' / '2026.12.8'
      - 民國年 '115/11/19' / '115.12.8' -> '2026-11-19'
      - 省略年份 '12/18' / '1/22'（以發文日推算年份，跨年月份自動 +1 年）
    """
    if not raw_expiry:
        return None
    s = str(raw_expiry).strip()
    if not s or s.lower() in {"null", "none", "unknown", "未知"}:
        return None
    if any(kw in s for kw in ("無期限", "無效期", "無使用期限", "永久")):
        return "無期限"

    # 1. 完整西元年 YYYY[-/.]M[-/.]D
    m_full = re.search(r"(202\d)\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})", s)
    if m_full:
        y, mo, d = int(m_full.group(1)), int(m_full.group(2)), int(m_full.group(3))
        try:
            return date(y, mo, d).isoformat()
        except ValueError:
            return None

    # 2. 民國年 114~125/M/D
    m_roc = re.search(r"\b(11[4-9]|12\d)\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})", s)
    if m_roc:
        y = int(m_roc.group(1)) + 1911
        mo, d = int(m_roc.group(2)), int(m_roc.group(3))
        try:
            return date(y, mo, d).isoformat()
        except ValueError:
            return None

    # 3. 省略年份 MM/DD（以發文日推算，若早於發文日超過 15 天則視為隔年）
    m_md = re.search(r"(?<!\d)(\d{1,2})\s*[-/.月]\s*(\d{1,2})(?!\d)", s)
    if m_md:
        mo, d = int(m_md.group(1)), int(m_md.group(2))
        ref_date = date.today()
        if posted_date_str and len(posted_date_str) >= 10:
            try:
                ref_date = date.fromisoformat(posted_date_str[:10])
            except ValueError:
                pass
        y = ref_date.year
        try:
            candidate = date(y, mo, d)
        except ValueError:
            return None
        if (candidate - ref_date).days < -15:
            try:
                candidate = date(y + 1, mo, d)
            except ValueError:
                return None
        return candidate.isoformat()

    return None


def compute_expiry_metadata(
    expiry_iso: Optional[str],
    posted_date_str: Optional[str],
    near_expiry_days: int = 3,
) -> tuple[str, int]:
    """
    依「發文日當下剩餘天數」鎖定 expiry_bucket 與 is_near_expiry（0/1），
    確保歷史樣本不會隨時間推移而突然改判。
    """
    if not expiry_iso:
        return "unknown", 0
    if expiry_iso == "無期限":
        return "no_expiry", 0
    if not posted_date_str or len(posted_date_str) < 10:
        return expiry_iso[:7], 0

    try:
        exp_d = date.fromisoformat(expiry_iso)
        post_d = date.fromisoformat(posted_date_str[:10])
    except ValueError:
        return "unknown", 0

    days_left_at_post = (exp_d - post_d).days
    is_near = 1 if (near_expiry_days > 0 and days_left_at_post <= near_expiry_days) else 0
    if days_left_at_post <= 3:
        bucket = "le_3d"
    elif days_left_at_post <= 14:
        bucket = "4_14d"
    elif days_left_at_post <= 45:
        bucket = "15_45d"
    else:
        bucket = "gt_45d"
    return bucket, is_near


def compute_normalized_price(
    raw_price: Optional[float],
    qty_in_price: float,
    price_basis: str,
    price_type: str,
    decimals: int,
) -> Optional[float]:
    """
    由 Python 確定性計算標準單價（絕不交給 LLM 心算）：
      - cash:     unit -> raw_price；total -> raw_price / qty_in_price
      - discount: 若 raw_price <= 10（如 9.1 折），統一轉成 91.0 折；若 price_basis=='total' 且 qty_in_price>0（面額），算 (raw_price / qty_in_price) * 100
      - per1k:    若 price_basis=='rate'（如 1:250 的 250），算 1000 / 250 = 4.00；
                  若 price_basis=='total'（如 750000 點賣 3000 元），算 raw_price / (qty_in_price / 1000)；
                  若 price_basis=='unit'，直接用 raw_price（已是每千點價）。
    """
    if raw_price is None or raw_price <= 0:
        return None
    qty = qty_in_price if (qty_in_price and qty_in_price > 0) else 1.0

    val: Optional[float] = None
    if price_type == "discount":
        if price_basis == "total" and qty > 1:
            # 面額 qty、售價 raw_price -> 折數（如 25480 / 28000 * 100 = 91.0）
            val = (raw_price / qty) * 100.0
        elif raw_price <= 1.0:
            # 0.9 / 0.91 -> 90.0 / 91.0 折
            val = raw_price * 100.0
        else:
            val = raw_price * 10.0 if raw_price <= 10.0 else raw_price
    elif price_type == "per1k":
        if price_basis == "rate":
            # 1 元可換 raw_price 點（如 1:250）-> 每千點 1000 / 250 = 4.0 元
            val = 1000.0 / raw_price
        elif price_basis == "total" and qty >= 100:
            # 總點數 qty（例如 750000 或 10000）賣 raw_price 元 -> 每千點價
            val = raw_price / (qty / 1000.0)
        else:
            val = raw_price
    else:
        # 一般現金商品（cash）
        if price_basis == "total" and qty > 1:
            val = raw_price / qty
        else:
            val = raw_price

    if val is None or val <= 0:
        return None
    return round(val, max(0, decimals))


def make_listing_id(post_id: str, index: int, title: str, expiry_iso: Optional[str]) -> str:
    sig = f"{post_id}|{index}|{title.strip()}|{expiry_iso or ''}"
    short_hash = hashlib.sha1(sig.encode("utf-8")).hexdigest()[:8]
    return f"{post_id}__{index:02d}_{short_hash}"


def normalize_parsed_item(
    raw_item: dict[str, Any],
    post: dict[str, Any],
    products_by_id: dict[str, dict[str, Any]],
    item_index: int,
    post_tags: list[str],
) -> Optional[dict[str, Any]]:
    """將 AI 吐出的單一商品 JSON 經過確定性校驗、換算與防呆標記，轉為可入庫的 listings 紀錄。"""
    title = str(raw_item.get("title") or "").strip()
    if not title:
        return None

    std_id = raw_item.get("standard_product_id")
    if std_id not in products_by_id:
        std_id = None
    std_prod = products_by_id.get(std_id) if std_id else None

    # 二次檢查標準商品的 exclude_keywords，防止 AI 把「套餐 / 買一送一」誤歸進單點品項
    if std_prod is not None:
        combined_title = f"{title} {raw_item.get('spec_note') or ''}".lower()
        for ex_kw in std_prod.get("exclude_keywords", []):
            if ex_kw.lower() in combined_title:
                std_id = None
                std_prod = None
                break

    brand = str(raw_item.get("brand") or "").strip()
    if std_prod:
        brand = std_prod["brand"]
    elif brand not in VALID_BRANDS:
        brand = "其他"

    price_basis = str(raw_item.get("price_basis") or "unit").lower()
    if price_basis not in {"unit", "total", "rate", "discount"}:
        price_basis = "unit"

    price_type = (
        std_prod["price_type"]
        if std_prod
        else ("discount" if price_basis == "discount" else str(raw_item.get("price_type") or "cash"))
    )
    if price_type not in {"cash", "per1k", "discount"}:
        price_type = "cash"

    decimals = int(std_prod["decimals"]) if std_prod else (1 if price_type == "discount" else 1)

    raw_price_val = raw_item.get("raw_price")
    try:
        raw_price = float(raw_price_val) if raw_price_val is not None else None
    except (TypeError, ValueError):
        raw_price = None

    qty_in_price_val = raw_item.get("qty_in_price")
    try:
        qty_in_price = float(qty_in_price_val) if qty_in_price_val is not None else 1.0
    except (TypeError, ValueError):
        qty_in_price = 1.0

    unit_price_single = compute_normalized_price(
        raw_price, qty_in_price, price_basis, price_type, decimals
    )

    bulk_price_val = raw_item.get("unit_price_bulk")
    try:
        unit_price_bulk = float(bulk_price_val) if bulk_price_val is not None else None
    except (TypeError, ValueError):
        unit_price_bulk = None

    bulk_only = 1 if raw_item.get("bulk_only") else 0
    if bulk_only and unit_price_bulk is None and unit_price_single is not None:
        unit_price_bulk = unit_price_single

    currency = str(raw_item.get("currency") or "TWD").upper()
    if currency not in {"TWD", "P_COIN", "OP_POINT", "OTHER"}:
        currency = "TWD"

    status = str(raw_item.get("status") or "available").lower()
    if status not in {"available", "pending", "sold"}:
        status = "available"
    # 若整篇文章已被規則判為售出或洽中，覆蓋單品狀態
    eff_post_status = post.get("effective_post_status", "active")
    if eff_post_status == "sold":
        status = "sold"
    elif eff_post_status == "pending" and status == "available":
        status = "pending"

    qty_val = raw_item.get("quantity")
    try:
        quantity = int(qty_val) if qty_val is not None else None
    except (TypeError, ValueError):
        quantity = None
    quantity_text = str(raw_item.get("quantity_text") or "").strip()
    if not quantity_text:
        quantity_text = "已售完" if status == "sold" else (f"剩 {quantity} 件" if quantity else "未標明")

    posted_date = post.get("posted_date")
    expiry_iso = normalize_expiry_date(raw_item.get("expiry_date"), posted_date)
    near_days = int(std_prod["near_expiry_days"]) if std_prod else 3
    expiry_bucket, is_near_expiry = compute_expiry_metadata(expiry_iso, posted_date, near_days)

    conf_val = raw_item.get("confidence")
    try:
        confidence = max(0.0, min(1.0, float(conf_val))) if conf_val is not None else 0.8
    except (TypeError, ValueError):
        confidence = 0.8

    # 判斷是否排除於歷史行情曲線（仍會顯示在架上庫存列表！）
    exclude_reasons: list[str] = []
    if std_prod is None:
        exclude_reasons.append("no_standard_product")
    if currency != "TWD":
        exclude_reasons.append(f"non_twd_{currency.lower()}")
    if unit_price_single is None:
        exclude_reasons.append("missing_price")
    if confidence < 0.7:
        exclude_reasons.append("low_confidence")
    if bulk_only:
        exclude_reasons.append("bulk_only")
    if is_near_expiry:
        exclude_reasons.append("near_expiry")
    if std_prod is not None and unit_price_single is not None:
        vmin, vmax = std_prod.get("valid_min"), std_prod.get("valid_max")
        if (vmin is not None and unit_price_single < vmin) or (
            vmax is not None and unit_price_single > vmax
        ):
            exclude_reasons.append("out_of_sanity_bounds")

    exclude_from_trend = 1 if exclude_reasons else 0
    exclude_reason = ",".join(exclude_reasons) if exclude_reasons else None

    ts = now_iso()
    return {
        "id": make_listing_id(post["post_id"], item_index, title, expiry_iso),
        "post_id": post["post_id"],
        "author": post.get("author", ""),
        "standard_product_id": std_id,
        "brand": brand,
        "title": title,
        "spec_note": str(raw_item.get("spec_note") or "").strip(),
        "price_type": price_type,
        "currency": currency,
        "raw_price": raw_price,
        "qty_in_price": qty_in_price,
        "price_basis": price_basis,
        "unit_price_single": unit_price_single,
        "unit_price_bulk": unit_price_bulk,
        "bulk_only": bulk_only,
        "quantity": quantity,
        "quantity_text": quantity_text,
        "status": status,
        "expiry_date": expiry_iso,
        "expiry_bucket": expiry_bucket,
        "is_near_expiry": is_near_expiry,
        "is_repost": 0,
        "confidence": confidence,
        "exclude_from_trend": exclude_from_trend,
        "exclude_reason": exclude_reason,
        "tags_json": json.dumps(post_tags, ensure_ascii=False),
        "posted_at": post.get("posted_at"),
        "posted_date": posted_date,
        "status_changed_at": ts,
        "created_at": ts,
        "updated_at": ts,
    }


# ---------- Prompt 組裝 ----------


def build_parse_prompt(post: dict[str, Any], products: list[dict[str, Any]]) -> tuple[str, str]:
    catalog_lines = []
    for p in products:
        aliases = "、".join(p.get("aliases", [])[:4])
        excludes = "、".join(p.get("exclude_keywords", [])[:3])
        ex_part = f"（排除：{excludes}）" if excludes else ""
        catalog_lines.append(
            f"- {p['id']} | {p['short_name']} | 單位:{p['unit']} | 別名:{aliases}{ex_part}"
        )

    system_prompt = (
        "你是 PTT e-coupon 電子票券交易文的結構化資料抽取器。"
        "請將貼文拆解為 JSON，嚴格遵守以下規則：\n"
        "1. 一篇文若賣多種商品（或同商品但不同價格/效期），請拆成多個 items。\n"
        "2. 商品標題只保留客觀事實（品名/規格/即期），不要保留賣家行銷語（如特價、佛心價、賠售）。\n"
        "3. 不要自己做除法心算：\n"
        "   - 若寫單價（例如 $62/瓶、32.5元/杯），設 price_basis='unit', raw_price=單價, qty_in_price=1。\n"
        "   - 若寫合售總價（例如 4瓶合售 $230 不拆售），設 price_basis='total', raw_price=230, qty_in_price=4, bulk_only=true。\n"
        "   - 若同時有單買價與全收優惠價（例：單買$37、20杯全收$35），raw_price 請填單買價 37、unit_price_bulk 填 35、bulk_only=false。\n"
        "   - 若點數寫比例（如 全家點數 1:250），設 price_basis='rate', raw_price=250。\n"
        "   - 若點數寫總點數與總金額（如 75萬點 3000元 或 10000點 5000元），設 price_basis='total', raw_price=總金額, qty_in_price=總點數。\n"
        "   - 若寫折數（如 91折、9.1折），設 price_basis='discount', raw_price=91（或 9.1）；若只寫面額與售價（如面額28000售25480），設 price_basis='total', raw_price=25480, qty_in_price=28000。\n"
        "4. 幣別判斷：收新台幣設 currency='TWD'；收 PTT P幣設 'P_COIN'；收 OPENPOINT 點數當錢設 'OP_POINT'。\n"
        "5. 請務必參考「作者自推文」更新對應品項的剩餘數量或售出狀態（status: available/pending/sold）。\n"
        "6. standard_product_id 只能從下方清單選擇完全符合的 ID，不確定或不在清單中一律填 null。\n"
        "7. 絕對不要輸出任何個人電話、LINE ID 或銀行帳號。\n"
        "8. 僅回傳合法 JSON 物件，不要加 Markdown 說明文字。\n\n"
        "【標準商品主檔清單】\n" + "\n".join(catalog_lines)
    )

    author_pushes = post.get("author_pushes") or []
    push_block = (
        "\n".join(f"- {p.get('content', '')}" for p in author_pushes)
        if author_pushes
        else "（無）"
    )
    hints = ", ".join(post.get("currency_hints") or []) or "無"

    user_prompt = (
        f"發文日期：{post.get('posted_date') or '未知'}\n"
        f"標題：{post.get('title', '')}\n"
        f"幣別線索：{hints}\n"
        f"作者自推文：\n{push_block}\n\n"
        f"內文：\n{post.get('body_text', '')}\n\n"
        "請輸出 JSON，格式如下：\n"
        '{"payment_methods": ["銀行轉帳"], "delivery_methods": ["APP 轉贈"], "items": [{'
        '"title": "品名", "brand": "全家|7-11|麥當勞|星巴克|點數/即享券|餐飲|電影/娛樂|其他", '
        '"standard_product_id": "主檔ID或null", "spec_note": "簡短客觀備註", '
        '"currency": "TWD|P_COIN|OP_POINT|OTHER", '
        '"price_basis": "unit|total|rate|discount", "raw_price": 62, "qty_in_price": 1, '
        '"unit_price_bulk": null, "bulk_only": false, "quantity": 3, "quantity_text": "剩 3 瓶", '
        '"expiry_date": "2026-12-28或無期限或null", "status": "available|pending|sold", '
        '"confidence": 0.95}]}'
    )
    return system_prompt, user_prompt


# ---------- LLM 呼叫層（Gemini API / OpenAI 相容 API） ----------


def extract_json_object(text: str) -> dict[str, Any]:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end > start:
            parsed = json.loads(cleaned[start : end + 1])
        else:
            raise
    if isinstance(parsed, list):
        return {"items": parsed}
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected JSON object or list, got {type(parsed).__name__}")
    return parsed


class LLMParserClient:
    """免 SDK、支援 Gemini API 與 OpenAI 相容介面的輕量解析呼叫器。"""

    def __init__(
        self,
        provider: Optional[str] = None,
        model: Optional[str] = None,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        timeout: float = 45.0,
    ) -> None:
        load_dotenv()
        self.provider = (provider or os.getenv("AI_PROVIDER") or "gemini").strip().lower()
        if self.provider == "gemini":
            self.api_key = api_key or os.getenv("GEMINI_API_KEY", "")
            self.model = model or os.getenv("GEMINI_MODEL", "gemini-flash-lite-latest")
            self.base_url = (
                base_url
                or os.getenv("GEMINI_BASE_URL")
                or "https://generativelanguage.googleapis.com/v1beta"
            ).rstrip("/")
        else:
            self.api_key = api_key or os.getenv("OPENAI_API_KEY", "")
            self.model = model or os.getenv("OPENAI_MODEL", "gpt-4o-mini")
            self.base_url = (
                base_url or os.getenv("OPENAI_BASE_URL") or "https://api.openai.com/v1"
            ).rstrip("/")
        self.timeout = timeout
        self.client = httpx.Client(timeout=timeout)

    def __enter__(self) -> "LLMParserClient":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.client.close()

    def call_json(self, system_prompt: str, user_prompt: str) -> dict[str, Any]:
        if not self.api_key and "localhost" not in self.base_url and "127.0.0.1" not in self.base_url:
            key_name = "GEMINI_API_KEY" if self.provider == "gemini" else "OPENAI_API_KEY"
            raise RuntimeError(
                f"找不到 {key_name}。請複製 backend/.env.example 為 backend/.env 並填入 API Key。"
            )

        if self.provider == "gemini":
            return self._call_gemini(system_prompt, user_prompt)
        return self._call_openai_compat(system_prompt, user_prompt)

    def _call_gemini(self, system_prompt: str, user_prompt: str) -> dict[str, Any]:
        url = f"{self.base_url}/models/{self.model}:generateContent"
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": self.api_key,
        }
        payload = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {
                "temperature": 0.1,
                "responseMimeType": "application/json",
            },
        }
        last_err = ""
        for attempt in range(1, 4):
            resp = self.client.post(url, headers=headers, json=payload)
            if resp.status_code in (429, 500, 502, 503, 504):
                last_err = f"HTTP {resp.status_code} ({self.model}): {resp.text[:220]}"
                time.sleep(3.0 * attempt)
                continue
            if resp.status_code >= 400:
                raise RuntimeError(f"HTTP {resp.status_code} ({self.model}): {resp.text[:220]}")
            data = resp.json()
            text = data["candidates"][0]["content"]["parts"][0]["text"]
            return extract_json_object(text)
        raise RuntimeError(last_err or "Gemini API failed after retries")

    def _call_openai_compat(self, system_prompt: str, user_prompt: str) -> dict[str, Any]:
        url = f"{self.base_url}/chat/completions"
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        payload = {
            "model": self.model,
            "temperature": 0.1,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        resp = self.client.post(url, headers=headers, json=payload)
        resp.raise_for_status()
        data = resp.json()
        text = data["choices"][0]["message"]["content"]
        return extract_json_object(text)


# ---------- 寫回資料庫 ----------


def save_parsed_listings(
    db: EcouponDB,
    post: dict[str, Any],
    parsed_json: dict[str, Any],
    products_by_id: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    post_tags: list[str] = []
    for k in ("delivery_methods", "payment_methods"):
        vals = parsed_json.get(k) or []
        if isinstance(vals, list):
            for v in vals[:3]:
                s = str(v).strip()
                if s and s not in post_tags:
                    post_tags.append(s)

    raw_items = parsed_json.get("items") or []
    normalized: list[dict[str, Any]] = []
    for idx, raw_item in enumerate(raw_items, start=1):
        if not isinstance(raw_item, dict):
            continue
        item = normalize_parsed_item(raw_item, post, products_by_id, idx, post_tags)
        if item:
            normalized.append(item)

    with db.conn:
        # 舊紀錄價格與狀態快照，供紀錄降價歷程
        old_rows = db.conn.execute(
            "SELECT id, standard_product_id, title, unit_price_single, status FROM listings WHERE post_id = ?",
            (post["post_id"],),
        ).fetchall()
        old_by_key = {(r["standard_product_id"], r["title"]): dict(r) for r in old_rows}

        db.conn.execute("DELETE FROM listings WHERE post_id = ?", (post["post_id"],))

        for item in normalized:
            db.conn.execute(
                """
                INSERT INTO listings (
                    id, post_id, author, standard_product_id, brand, title, spec_note,
                    price_type, currency, raw_price, qty_in_price, price_basis,
                    unit_price_single, unit_price_bulk, bulk_only, quantity, quantity_text,
                    status, expiry_date, expiry_bucket, is_near_expiry, is_repost,
                    confidence, exclude_from_trend, exclude_reason, tags_json,
                    posted_at, posted_date, status_changed_at, created_at, updated_at
                ) VALUES (
                    :id, :post_id, :author, :standard_product_id, :brand, :title, :spec_note,
                    :price_type, :currency, :raw_price, :qty_in_price, :price_basis,
                    :unit_price_single, :unit_price_bulk, :bulk_only, :quantity, :quantity_text,
                    :status, :expiry_date, :expiry_bucket, :is_near_expiry, :is_repost,
                    :confidence, :exclude_from_trend, :exclude_reason, :tags_json,
                    :posted_at, :posted_date, :status_changed_at, :created_at, :updated_at
                )
                """,
                item,
            )

            prev = old_by_key.get((item["standard_product_id"], item["title"]))
            if prev and (
                prev["unit_price_single"] != item["unit_price_single"]
                or prev["status"] != item["status"]
            ):
                db.conn.execute(
                    """
                    INSERT INTO listing_price_changes (
                        listing_id, post_id, old_price, new_price, old_status, new_status, reason, changed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item["id"],
                        post["post_id"],
                        prev["unit_price_single"],
                        item["unit_price_single"],
                        prev["status"],
                        item["status"],
                        "post_edited_reparse",
                        item["updated_at"],
                    ),
                )

        db.mark_post_parsed(post["post_id"], PARSER_VERSION)

    return normalized


# ---------- 離線確定性單元自測（免 API Key） ----------


def run_self_test(products_by_id: dict[str, dict[str, Any]]) -> None:
    dummy_post = {
        "post_id": "M.1795071310.A.663",
        "author": "tester",
        "posted_at": "2026-11-19T14:55:08+08:00",
        "posted_date": "2026-11-19",
        "effective_post_status": "active",
    }

    # 1. 合售總價：林鳳營 4 瓶 $230 不拆售 -> Python 算 $57.5，並標 bulk_only 排除於常態曲線
    c1 = normalize_parsed_item(
        {
            "title": "全家 林鳳營鮮奶 936ml",
            "brand": "全家",
            "standard_product_id": "fm-milk-936",
            "currency": "TWD",
            "price_basis": "total",
            "raw_price": 230,
            "qty_in_price": 4,
            "bulk_only": True,
            "expiry_date": "12/08",
            "status": "available",
            "confidence": 0.95,
        },
        dummy_post,
        products_by_id,
        1,
        ["街口"],
    )
    assert c1 is not None and c1["unit_price_single"] == 57.5
    assert c1["expiry_date"] == "2026-12-08"
    assert c1["exclude_from_trend"] == 1 and "bulk_only" in (c1["exclude_reason"] or "")

    # 2. 全家點數 1:250 -> Python 算 $4.00/千點
    c2 = normalize_parsed_item(
        {
            "title": "全家 Fa點 75萬點",
            "brand": "點數/即享券",
            "standard_product_id": "fm-points",
            "currency": "TWD",
            "price_basis": "rate",
            "raw_price": 250,
            "qty_in_price": 1,
            "bulk_only": False,
            "expiry_date": "無期限",
            "status": "available",
            "confidence": 0.95,
        },
        dummy_post,
        products_by_id,
        2,
        ["銀行轉帳"],
    )
    assert c2 is not None and c2["unit_price_single"] == 4.0 and c2["exclude_from_trend"] == 0

    # 3. 家樂福面額 28000 售 25480 -> Python 算 91.0折
    c3 = normalize_parsed_item(
        {
            "title": "萬家福錢包",
            "brand": "點數/即享券",
            "standard_product_id": "carrefour-wallet",
            "currency": "TWD",
            "price_basis": "total",
            "raw_price": 25480,
            "qty_in_price": 28000,
            "bulk_only": False,
            "expiry_date": "無期限",
            "status": "available",
            "confidence": 0.96,
        },
        dummy_post,
        products_by_id,
        3,
        ["LINE Pay"],
    )
    assert c3 is not None and c3["unit_price_single"] == 91.0 and c3["exclude_from_trend"] == 0

    # 4. 民國年 & 跨年省略年份 & 即期鎖定
    assert normalize_expiry_date("115/11/22", "2026-11-19") == "2026-11-22"
    assert normalize_expiry_date("1/22", "2026-11-19") == "2027-01-22"
    bucket, is_near = compute_expiry_metadata("2026-11-21", "2026-11-19", near_expiry_days=3)
    assert bucket == "le_3d" and is_near == 1

    # 5. P幣隔離（絕不混進台幣行情）
    c5 = normalize_parsed_item(
        {
            "title": "博客來折價券",
            "brand": "其他",
            "standard_product_id": None,
            "currency": "P_COIN",
            "price_basis": "unit",
            "raw_price": 300,
            "qty_in_price": 1,
            "expiry_date": "12/2",
            "status": "available",
            "confidence": 0.9,
        },
        dummy_post,
        products_by_id,
        4,
        [],
    )
    assert c5 is not None and c5["exclude_from_trend"] == 1 and "non_twd_p_coin" in (c5["exclude_reason"] or "")

    print("確定性校驗自測全數通過（5/5）：合售除法、每千點換算、面額折數、民國/跨年效期與 P幣隔離均正確。")


def main() -> int:
    parser = argparse.ArgumentParser(description="PTT e-coupon AI 結構化解析器")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH, help="SQLite 路徑")
    parser.add_argument("--limit", type=int, default=10, help="本次最多解析幾篇 pending 文章")
    parser.add_argument("--provider", default=None, help="覆寫 AI_PROVIDER (gemini / openai)")
    parser.add_argument("--model", default=None, help="覆寫模型名稱")
    parser.add_argument("--delay", type=float, default=1.2, help="每次 API 呼叫間隔秒數（保護免費額度 RPM）")
    parser.add_argument("--self-test", action="store_true", help="執行離線確定性校驗自測（免 API Key）")
    parser.add_argument("--dry-run", action="store_true", help="僅印出組裝好的 Prompt，不呼叫 API")
    args = parser.parse_args()

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    with EcouponDB(args.db) as db:
        db.sync_products_from_json()
        products = db.list_standard_products()
        products_by_id = {p["id"]: p for p in products}

        if args.self_test:
            run_self_test(products_by_id)
            return 0

        pending_posts = db.get_posts_pending_parse(limit=args.limit)
        print(f"從資料庫撈出 {len(pending_posts)} 篇待解析（pending）文章。")
        if not pending_posts:
            return 0

        if args.dry_run:
            sys_p, usr_p = build_parse_prompt(pending_posts[0], products)
            print("=== SYSTEM PROMPT（前 400 字）===\n" + sys_p[:400] + "\n...")
            print("\n=== USER PROMPT（第 1 篇真實文章）===\n" + usr_p)
            return 0

        with LLMParserClient(provider=args.provider, model=args.model) as llm:
            if not llm.api_key and "localhost" not in llm.base_url and "127.0.0.1" not in llm.base_url:
                key_name = "GEMINI_API_KEY" if llm.provider == "gemini" else "OPENAI_API_KEY"
                print(f"錯誤：找不到 {key_name}，請確認 backend/.env 或 backend/backend.env 已填入並存檔。")
                return 1
            print(f"使用供應商：{llm.provider} | 模型：{llm.model}")
            ok_count = 0
            for idx, post in enumerate(pending_posts, start=1):
                sys_p, usr_p = build_parse_prompt(post, products)
                try:
                    parsed = llm.call_json(sys_p, usr_p)
                    items = save_parsed_listings(db, post, parsed, products_by_id)
                    ok_count += 1
                    print(
                        f"  ({idx:02d}/{len(pending_posts):02d}) OK {post['post_id']} -> "
                        f"拆出 {len(items)} 項 | {post['title']}"
                    )
                    for it in items:
                        std_tag = it["standard_product_id"] or "冷門/未歸類"
                        ex_tag = f" [排除曲線:{it['exclude_reason']}]" if it["exclude_from_trend"] else ""
                        print(
                            f"      · [{it['status']}] {it['title']} | 單價:{it['unit_price_single']} "
                            f"({it['currency']}) | 效期:{it['expiry_date']} | 標準品:{std_tag}{ex_tag}"
                        )
                except Exception as exc:
                    with db.conn:
                        db.mark_post_failed(post["post_id"], str(exc))
                    print(f"  ({idx:02d}/{len(pending_posts):02d}) FAIL {post['post_id']}: {exc}")

                if idx < len(pending_posts) and args.delay > 0:
                    time.sleep(args.delay)

        print(f"\n完成！成功解析 {ok_count}/{len(pending_posts)} 篇。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
