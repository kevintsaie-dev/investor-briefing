# Investor Briefing — Project Context

> **用途**：新對話開場說「讀 PROJECT_CONTEXT.md 然後繼續執行下一個待辦任務」即可接手。

---

## 環境

| 項目 | 值 |
|---|---|
| 工作目錄 | `D:\code\gpt\investor briefing` |
| Python | `c:/Python314/python.exe` |
| 主程式 | `briefings_mini.py`（2512 行） |
| 個股模板 | `stock_template.html`（~1230 行） |
| 總覽模板 | `report_template.html`（1068 行） |
| 設定 | `settings.yaml` |
| 測試指令 | `c:/Python314/python.exe briefings_mini.py --stocks 3661` || **主程行數** | **~2550 行** |
---

## 架構概覽

```
MOPS PDF + RSS news
        ↓
  briefings_mini.py
    ├─ fetch_mops_pdfs()          # 抓法說 PDF
    ├─ gemini/claude/_compat_summarize()  # AI 摘要 → bullets + chart JSON
    ├─ _*_extract_chart()         # AI 提取財務+業務結構 JSON
    ├─ export_all_stocks()        # 每股 HTML → stocks/ 子目錄
    └─ export_html()              # 總覽 HTML
        ↓
  stock_template.html  ← @@ITEMS@@ / @@FINANCIALS@@ / @@CODE@@ 等 placeholder
  report_template.html ← @@DATA@@ placeholder
```

**AI 引擎（當前 settings.yaml）**：Groq `llama-3.3-70b-versatile`（`_compat_summarize` / `_compat_extract_chart`）

---

## 已完成的修改

### briefings_mini.py
- **export 順序**：`export_all_stocks` 先執行（取得 MOPS 財報），再 `export_html`（總覽可用財報資料）
- **detail_link**：`stock['detail_link'] = f"stocks/{p.name}"` 寫回 stock dict
- **名稱清洗**：`name.rstrip('* ')` 去尾端星號；檔名 regex 改用 `+` 避免雙底線
- **URI 修復**：`final_path.resolve().as_uri()`
- **3 個 extract_chart 函式擴充**（`_gemini_extract_chart` L606、`_claude_extract_chart` L901、`_compat_extract_chart` L1207）：
  - JSON schema 新增 `segments`、`end_markets`、`named_peers`、`customers`、`operating_margin`
  - max_tokens：Gemini/Claude 400→700，Groq 600→900
- **`fetch_mops_financials()`**：✅ 改用 `ajax_t163sb15`（簡明綜合損益表四季），每次抓一年度四季 YTD 累計帳目，差值得各季度個別數，只需 3 次請求（今年+前2年）可得 7~8 連續季度，無跳季問題。新增 `operating_margin` 輸出欄位。
- **繁體中文強制**：`gemini_summarize`、`claude_summarize`、`_compat_summarize` 三個函式 prompt 對首加入 `**所有輸出請使用繁體中文**，即使原始資料為英文亦然`。

### stock_template.html
- Sticky toolbar（position: sticky + backdrop-filter）
- `← 回總覽` 按鈕（`.tool-btn-back` 藍底）
- Finance chart：mixed bar（revenue）+ line（margins）
- **業務結構卡片**（`buildProfileCard()`）：✅ 已改為季度堆疊條形圖（`periodSegments` 字典，x=期間，stack=各業務線），端市場/同業/客戶 chip tags 保留於圖下方
- **`buildFinanceChart()`**：✅ per-dataset datalabels（chartjs-plugin-datalabels 2.2.0；營收標籤藍、毛利率標籤綠、EPS 標籤黃）
- **`buildMonthlyRevenueCard()`**：✅ per-dataset datalabels（月營收整數、YoY% 正綠負紅）
- **`render()`**：✅ 已改為跨 ITEMS 合併 + 指紋去重（`bulletFingerprint`）；所有來源顯示於同一標頭列，各分類 bullet 合併後只渲染一次

### stock_template.html（2026-06 優化）
- **AI Prompt 廢話防制**（`briefings_mini.py`，2 處）：`gemini_summarize_pdf()` + `_build_summarize_prompt()` 加入 ❌ 禁用句型範例（「顯示公司的布局和成長潛力」等循環論述），要求每條 bullet 包含數字/技術詞/比較基準/具體事件，否則輸出「（資訊不足，無可引用數據）」。
- **執行摘要帶**（`buildExecSummary()`）：頁頂 3 欄 — ✦本季亮點 / ⚠核心風險 / ◎下季觀察點，從 FINANCIALS、EARNINGS_SURPRISE、SCORECARD 及 bullets 分類中自動提取，顏色 `.up`（綠）/ `.down`（紅）/ `.neutral`（琥珀）。
- **分類合併 13 → 7**：`classify()` 整合為：財務數據 / 產品與客戶 / 競爭態勢 / 分析師觀點 / 風險·關注點 / 成長催化劑 / 護城河。`catMap`、`deepKeys`、`tagToCat` 全部對應新鍵名；fallback 關鍵字 `'finance'` 改為 `'data'`。
- **財務去重折疊**：當 MOPS 財報卡已存在（`hasMopsData`），原「財務數據」AI bullets 改包成 `<details>`（預設收起），標題「AI 財務分析補充」，避免與財報卡重複。
- **深度分析折疊**：Deep Research 整區（`deepKeys`）改為 `<details open=false>` 手風琴，預設收起；`<summary>` 元素套用 `.deep-analysis-separator` 樣式，toggle 提示「▼ 展開 / ▲ 收起」。CSS 新增 hover 效果並隱藏原生箭頭。

### report_template.html（2026-06 優化）
- KPI strip（`.kpi-strip` / `.kpi-card`）：最新季毛利率/營收/EPS，點擊跳轉個股頁
- `renderCompareChart()`：垂直 bar（營收）+ line（毛利率），≥2 支才顯示
- Card 截短：最高分 1 則 × 3 點子彈，右上角「📈 完整分析 →」連結
- **表格視圖**（2026-06）：右上角「🗒 表格」按鈕切換卡片 ↔ 表格視圖；表格欄位：代碼 / 公司 / 營收(B) / 毛利率 / EPS / YoY% / Beat-Miss / 外資20D / 評分；所有數字欄點擊標題可升降排序；搜尋框同步過濾兩種視圖。


---

## 待執行任務（Todo List）

> 下個要做的是 **P2-2**（外資持股）或 **P3-1**（KPI Scorecard）。P2-1 + P4月 + P3-2 已全部完成。
> **2026-06 版面優化（全部完成）**：(1) AI Prompt 廢話防制 ✅ (2) 執行摘要帶 ✅ (3) 分類合併 13→7 ✅ (4) 財務去重折疊 ✅ (5) 深度分析折疊 ✅ (6) 總覽表格視圖 ✅
> **5 Issues（2026-02）全部修復完成**：(1) 財報圖加 datalabels ✅ (2) 月營收標籤用 revenue_year/month + 過濾當月 ✅ (3) 業務結構改季度堆疊 bar ✅ (4) 多 PDF 分析合併去重 ✅ (5) 產業趨勢反幻覺 prompt ✅

### P1 — AI Prompt 強化（無新 API 依賴）

#### P1-1：Prompt 新增標籤分類 ✅
**完成**：`stock_template.html` `classify()` 改用 `【標籤】` prefix 解析（`tagToCat()` 函式 + tagMap 陣列），保留關鍵字 fallback；同行有內容自動萃取為 bullet item。

---

#### P1-2：Guidance Track Record ✅
**完成**：4 個 summarize 函式（`gemini_summarize` L508、`claude_summarize` L817、`_compat_summarize` L1151）的 Guidance 格式統一改為  
`「前期 guidance NT$X（或 %）→ 本期實際 NT$Y（或 %）→ ✅超越 / ⚠️未達 / ✔️符合」`；多項 Guidance 逐一分行。

---

#### P1-3：跨組合 Prompt 強化 ✅
**完成**：4 個 industry_trend 函式（`gemini_industry_trend` L702、`claude_industry_trend` L994）的【供應鏈交叉驗證】區塊新增 2 條：  
- 各股間供應鏈上下游關係（A 上游 / A 共同服務客戶）  
- 共同受益終端市場（AI 伺服器/CoWoS/車用/光通訊），列舉受益標的

---

### P2 — 新資料來源

#### P2-1：FinMind 月營收 API ✅
**完成**：新增 `fetch_monthly_revenue(stock_code, months=12, token="", logger=None)` 於 `briefings_mini.py`（`fetch_mops_financials` 之後）。  
- FinMind API `TaiwanStockMonthRevenue`，回傳格式 `{labels, revenue(百萬元), yoy(%)}`  
- API 回傳单位為 NT$，程式除以 1,000,000 换算為百萬元  
- `export_all_stocks()` 呼叫後寫回 `stock['monthly_revenue']`；`export_stock_html()` 以 `@@MONTHLY_REVENUE@@` 注入  
- `settings.yaml` 新增 `finmind: { token: "" }` 設定區塊

```python
# 新函式，加在 fetch_mops_financials 之後（約 L1978 前）
def fetch_monthly_revenue(stock_code: str, months: int = 12, token: str = "",
                           logger=None) -> dict:
    """
    回傳格式：
    {
      "labels": ["2025-03", "2025-04", ...],   # YYYY-MM
      "revenue": [2345.6, 2489.1, ...],         # 單位：百萬台幣
      "yoy": [12.3, 8.7, ...]                   # YoY %
    }
    """
    # API: https://api.finmindtrade.com/api/v4/data
    # dataset: TaiwanStockMonthRevenue
    # 免費 tier 無需 token（限速）
```

**settings.yaml 新增**：
```yaml
finmind:
  token: ""   # 填入可提升速率
```

---

#### P2-2：TWSE 外資持股 API ⬜
**目標**：外資持股比 % + 近 20 日買超/賣超

```python
def fetch_foreign_holding(stock_code: str, logger=None) -> dict:
    """
    回傳格式：
    {
      "holding_pct": 45.3,              # 最新外資持股比
      "labels": ["2026-02-01", ...],    # 近 20 個交易日
      "net_buy": [1234, -567, ...]      # 外資買超（張）
    }
    """
    # API: https://opendata.twse.com.tw/v1/exchangeReport/FMTQIK
    # 官方免費，無需 key
```

---

#### P2-3：MOPS 主要客戶 ⬜
**目標**：MOPS 年報揭露的前十大客戶名稱及佔比

```python
def fetch_mops_customers(stock_code: str, year: int = None,
                          verify: bool = True, logger=None) -> list:
    """
    回傳格式：
    [
      {"rank": 1, "name": "客戶A（具名）", "pct": 35.2},
      {"rank": 2, "name": "客戶B", "pct": 18.7},
      ...
    ]
    """
    # URL: https://mops.twse.com.tw/mops/web/t05st35
    # HTML 解析，注意頁面結構可能年度不同
```

---

### P3 — HTML 前端卡片

#### P3-2：月營收圖 ✅
**完成**：`stock_template.html` 新增 `buildMonthlyRevenueCard(container)` 函式（在 `buildProfileCard()` 之前呼叫）。  
- `const MONTHLY_REVENUE = @@MONTHLY_REVENUE@@;` 宣告於 script 頂部  
- Chart.js bar（月營收百萬元）+ line（YoY %）雙 Y 軸  
- 底部附近 3 個月快覽表格（月份 / 月營收 / YoY%）  
- 來源標籤顯示 `FinMind`

---

#### P3-3：外資持股圖 ⬜
**位置**：`stock_template.html`，月營收圖下方  
**依賴**：P2-2

```javascript
function buildForeignCard(container) {
    // FOREIGN = @@FOREIGN_HOLDING@@
    // 外資持股比 % 折線 + 近期買超 bar（正負雙色）
}
```

---

#### P3-4：客戶區塊 ⬜
**位置**：`stock_template.html`，業務結構卡片下方（或合併）  
**依賴**：P2-3

```javascript
function buildCustomerCard(container) {
    // CUSTOMERS = @@MOPS_CUSTOMERS@@
    // 橫條比例圖，類似 segments（已有 CSS）
    // 集中度：前三大客戶合計 %
}
```

---

#### P3-1：KPI Scorecard ⬜（最後做）
**位置**：`stock_template.html`，頁面最頂部 sticky bar 下方  
**依賴**：P2-1 + P2-2 + P2-3 全部完成

```javascript
function buildKpiScorecard(container) {
    // 單行卡片顯示：
    // 最新月營收 YoY% | 外資持股% | 毛利率 | EPS | 客戶集中度
    // 超過門檻 → 綠色徽章，低於 → 紅色
}
```

---

### P4 — Python Wiring（串接新資料到 export）✅（月營收已完成）

每完成一個 P2，對應修改以下兩處：

**1. `export_all_stocks()`（L2044）**：呼叫新函式並寫回 stock dict
```python
# 示例（月營收）：
monthly = fetch_monthly_revenue(code, logger=logger)
stock['monthly_revenue'] = monthly
```

**2. `export_stock_html()`（L1978）**：新增 placeholder 替換
```python
# 示例：
"@@MONTHLY_REVENUE@@": json.dumps(stock.get('monthly_revenue', {}), ensure_ascii=False),
"@@FOREIGN_HOLDING@@": json.dumps(stock.get('foreign_holding', {}), ensure_ascii=False),
"@@MOPS_CUSTOMERS@@":  json.dumps(stock.get('mops_customers', []),  ensure_ascii=False),
```

**3. `stock_template.html`**：在 `<script>` 區塊頂部新增
```javascript
const MONTHLY_REVENUE = @@MONTHLY_REVENUE@@;
const FOREIGN_HOLDING = @@FOREIGN_HOLDING@@;
const MOPS_CUSTOMERS  = @@MOPS_CUSTOMERS@@;
```

---

## 關鍵函式位置速查

| 函式 | 行號 | 說明 |
|---|---|---|
| `gemini_summarize` | L490 | Gemini 個股摘要 |
| `_gemini_extract_chart` | L606 | Gemini 財務+業務結構提取 |
| `gemini_industry_trend` | L663 | Gemini 跨股趨勢 |
| `claude_summarize` | L797 | Claude 個股摘要 |
| `_claude_extract_chart` | L901 | Claude 提取 |
| `_compat_summarize` | L1128 | Groq/Ollama 個股摘要 |
| `_compat_extract_chart` | L1207 | Groq/Ollama 提取 |
| `_compat_industry_trend` | ~L1269 | Groq/Ollama 跨股趨勢（✅ 反幻覺改寫）|
| `export_stock_html` | L1978 | 輸出個股 HTML |
| `fetch_mops_financials` | ~L1649 | MOPS 財報（✅ 改用 t163sb15，7~8 連續季，新增 operating_margin）|
| `fetch_monthly_revenue` | ~L1840 | FinMind 月營收（✅ 用 revenue_year/month，過濾當月）|
| `main` | ~L2175 | 主流程 |

---

## chart JSON schema（extract_chart 輸出）

```json
{
  "labels": ["2024Q1", "2024Q2", "2024Q3"],
  "revenue": [2.1, 2.3, 2.5],
  "gross_margin": [53.1, 54.2, 55.0],
  "operating_margin": [18.5, 19.2, 20.1],
  "eps": [3.45, 3.89, 4.12],
  "segments": [{"name": "探針卡", "pct": 65}, {"name": "光子自動化", "pct": 20}],
  "end_markets": ["半導體", "汽車電子", "光通訊"],
  "named_peers": ["Formfactor", "Teradyne"],
  "customers": "主要服務全球晶圓廠及IDM，未具名"
}
```

---

## stock_template.html Placeholder 對照

| Placeholder | 資料來源 | 說明 |
|---|---|---|
| `@@CODE@@` | stock dict | 股票代號 |
| `@@NAME@@` | stock dict | 公司名稱 |
| `@@DATE@@` | date_str | 報告日期 |
| `@@ITEMS@@` | JSON | bullets + chart（含業務結構） |
| `@@FINANCIALS@@` | JSON | MOPS 財報時序數據 |
| `@@INDEX_LINK@@` | 路徑 | 回總覽 href |
| `@@MONTHLY_REVENUE@@` | JSON | ✅ 已串接（P2-1 + P4月） |
| `@@FOREIGN_HOLDING@@` | JSON | ⬜ 待串接（P4-外資） |
| `@@MOPS_CUSTOMERS@@` | JSON | ⬜ 待串接（P4-客戶） |
