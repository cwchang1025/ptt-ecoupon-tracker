# PTT e-coupon 票券庫存與價格行情追蹤站

針對 PTT `e-coupon`（電子票券板）交易流動快、一文多賣、賣家事後編輯難以即時確認庫存與比價的痛點，打造的一套 **零伺服器維護（Serverless Static JSON）** 票券庫存搜尋與歷史價格行情分析工具。

---

## 核心功能亮點

- **一文多賣自動拆解**：將單篇包含多項票券的 `[交易]` 文拆解為獨立商品列，支援關鍵字／別名搜尋、品牌快篩、只看販售中、只看低於均價、跨品項划算度排序，並可一鍵展開查看「同篇賣家的其他商品」。
- **歷史價格曲線（最高／行情／最低）**：以自製響應式互動 SVG 折線圖呈現近 7 / 14 / 30 天價格走勢與區間帶，自動標記「低於均價」與「即期提醒」。
- **計價單位統一與防呆**：全站統一「數值越低越划算」（點數自動換算為 **每千點價格**、折數統一為 `91.0折`），並隔離 `P幣`／`OP點` 非台幣計價與 `限全收` 整批報價，避免污染常態行情。
- **響應式體驗（桌面＋手機）**：支援淺色／深色模式（防載入閃爍 FOUC）、桌面緊湊表格、手機高密度列表／完整卡片切換，以及手機專屬下拉選單與 1:1 比例自適應圖表。
- **嚴格隱私與版權原則**：前端與公開資料僅呈現結構化商品摘要與統計，**絕不公開原始文章全文、推文或任何賣家聯絡個資（LINE / 電話）**，所有交易皆導回 PTT 原文站內信進行。

---

## 系統架構（靜態 JSON ＋ 混合解析管線）

```text
[GitHub Actions 排程（每 30 分鐘）]
    │
    ├─ 1. scraper.py    ► 抓 PTT e-coupon 最新列表與內文（禮貌限速、優先取列表標題、SHA-256 content_hash）
    ├─ 2. db.py         ► 寫入 SQLite（WAL 模式）：未變動跳過、整篇售出直接免 AI 結案
    ├─ 3. parser.py     ► 輕量 LLM 結構化抽取 + Python 確定性驗算（不交由 AI 心算、民國/跨年效期正規化）
    ├─ 4. processor.py  ► 庫存去重（superseded）、7 天原地重貼過濾（is_repost）、滾動 7 天中位數/MAD 離群過濾
    └─ 5. exporter.py   ► 匯出不含個資的靜態 JSON（data/listings.json、data/trends.json）
            │
            ▼
[Cloudflare Pages / GitHub Pages（免費全球 CDN）] ──► 純靜態前端（index.html / styles.css / app.js）
```

---

## 實測驗證與防 Overfitting 設計

為避免規則只貼合少數樣本而產生過度擬合（Overfitting），開發過程以完整一個月真實語料進行切分驗證：

- **訓練與規則設計集（2026-11-05 ～ 2026-11-19）**：掃描 65 頁列表（1,266 筆）、抓取 921 篇交易文。
  - 發現 **36.9%（340 篇）** 的文章因賣家於列表按 `T` 改標題（如加上 `(已售出)` 或調整匯率），導致內頁表頭與列表標題不同步，據此改為優先採用列表最新標題。
  - 發現 **24.5%** 交易文可直接以規則判定整篇售出（含作者自推文結案），免呼叫 AI 即可結案。
- **獨立盲測驗證集（2026-10-22 ～ 2026-11-05，規則凍結測試）**：掃描 147 頁列表（1,628 筆）、抓取 1,233 篇未見交易文與原始 HTML。
  - 核心欄位完整率 **100.0%**（成功自動救回 14 篇表頭遭編輯誤刪之文章）。
  - 交易文篩選精準率與召回率皆 **100.0%**（0 篇非交易文混入）。
  - 經盲測補強緊貼售出詞、未售出護欄與 `--` 簽名檔防誤切後：正文誤截斷 **0 / 1,233**、雜訊殘留 **0 / 1,233**，並於全部四週 **2,154 篇** 回歸測試全數通過。

---

## 專案結構

```text
ptt-ecoupon-tracker/
├── index.html                    # 前端主頁（純 HTML/CSS/JS，零建置步驟）
├── styles.css                    # 響應式樣式與淺／深色主題
├── app.js                        # 搜尋、篩選、排序、互動式 SVG 價格曲線與彈窗
├── mock-data.js                  # 離線展示用備援模擬資料
├── data/                         # 後端匯出的公開靜態資料（不含個資）
│   ├── listings.json
│   ├── trends.json
│   └── live-data.js
├── backend/
│   ├── scraper.py                # PTT e-coupon 爬蟲與清洗模組
│   ├── db.py                     # SQLite 5 張核心表管理與 Hash 增量去重
│   ├── products.json             # 26 項高頻標準商品主檔（別名、合理區間、即期門檻）
│   ├── parser.py                 # 多供應商 AI 結構化解析器（Gemini / OpenAI 相容）＋ Python 確定性驗算
│   ├── processor.py              # superseded / is_repost / 滾動 7 天離群過濾 / 每日行情計算
│   ├── exporter.py               # 靜態 JSON 與 live-data.js 匯出器
│   ├── run_pipeline.py           # 一鍵執行全流程主控腳本
│   ├── requirements.txt          # Python 相依套件（httpx、beautifulsoup4）
│   └── .env.example              # API Key 設定範本
└── .github/workflows/
    └── update-data.yml           # GitHub Actions 自動定時排程
```

---

## 本機快速執行

```bash
# 1. 建立虛擬環境並安裝套件
python -m venv backend/.venv
backend\.venv\Scripts\pip install -r backend/requirements.txt

# 2. 設定免費 Gemini API Key（或 OpenAI 相容 API）
copy backend\.env.example backend\.env
# 編輯 backend/.env 填入 GEMINI_API_KEY

# 3. 執行一鍵管線（抓取最新 3 頁 -> AI 解析 -> 去重算行情 -> 匯出前端資料）
backend\.venv\Scripts\python backend/run_pipeline.py --pages 3 --parse-limit 20

# 4. 直接用瀏覽器打開 index.html 即可檢視最新資料
```
