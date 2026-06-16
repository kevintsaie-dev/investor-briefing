# Investor Briefing · LLM Collaboration Brief

> 用途：快速讓下一位模型接手目前的 investor briefing 系統開發，了解現況、檔案配置、待辦與注意事項。

---

## 1. 專案目標與現況
- **使命**：自動整合 MOPS 法說 PDF、RSS 財經新聞與 FinMind 月營收，產出每日法說重點 HTML（總覽 + 個股頁）。
- **近期改動（2026-06）**：
  - **版面優化**：AI Prompt 廢話防制（`briefings_mini.py` 2 處 prompt）；個股頁新增執行摘要帶（3 欄）；分類合併 13→7；財務 AI 補充區折疊；深度分析折疊；總覽頁新增可排序表格視圖。
  - 引入 **profiles**（settings.yaml）以切換 Gemini / Groq / Claude / Ollama；報告 header 顯示 `ai-profile`。
  - MOPS 英文 PDF 若有相同 `doc_key` 的中文檔會被跳過（日期 + 12 碼 ID）。
  - 產業趨勢分析新增 fallback：Gemini→主引擎→其他 profiles；若仍無輸出，目前僅記錄 warning。
- **主要瓶頸**：
  1. RSS 匯總仍包含大量重複來源，未達預期「3~5 條乾淨 bullet」。
  2. 產業趨勢卡片常出現空欄（除 signals 外無內容）。
  3. 尚未提供同業數據比較、GM/NRE 警示、單股深度模式。

---

## 2. 資料流程一覽
```
RSS & 公司 IR
        ↓
fetch_mops_ic / fetch_and_extract_text (PDF+text)
        ↓
AI 摘要 (Gemini, Claude, Groq, Ollama)
        ↓
merge_and_score → export_all_stocks → stock_template.html
        ↓
collect TREND snippets → industry_trend (LLM) → report_template.html
```
- 月營收：`fetch_monthly_revenue()` (FinMind) → `stock['monthly_revenue']`。
- 財報：`fetch_mops_financials()` (t163sb15) → `stock['financials']`。
- 產業趨勢：每檔最多 2 個 item × 10 bullets，組成 prompt。

---

## 3. 關鍵檔案對照
| 檔案 | 用途 | 重要段落 |
| --- | --- | --- |
| `briefings_mini.py` | 主流程 + 資料擷取/LLM 呼叫 | RSS 處理 [L2850+] · MOPS/PDF [L2960+] · 產業趨勢 fallback [L3200+] |
| `settings.yaml` | profiles + summarizer + sources | `profiles`, `summarizer.sections`, `finmind` |
| `stock_template.html` | 個股頁模板 | `ITEMS`, `FINANCIALS`, `MONTHLY_REVENUE` JS 區塊 |
| `report_template.html` | 總覽模板 | KPI strip、Trend grid、Compare chart |
| `stocks/*.html` | 每檔輸出（可供補充跨股資料） | JSON snippet at top |
| `PROJECT_CONTEXT.md` | 歷史修改記錄、功能說明 | 整體架構說明 |

---

## 4. 引擎 / Profile 行為
- `settings.yaml` 中 `active_profile` 控制主引擎；`summarizer` 可覆寫共用欄位（max bullets、Vision key 等）。
- 產業趨勢引擎選擇：
  1. 若有 `gemini_vision_key` (AIza) → 強制使用 Gemini。
  2. 否則用主引擎 (`summarizer.engine`)。
  3. 若失敗或回傳空 dict，依序嘗試 `industry_trend_fallback_profiles`（預設為其餘 profiles）。
- Groq 呼叫前會 `time.sleep(25)` 以避開速率限制。

---

## 5. 進行中的待辦
| Todo | 說明 | 目前狀態 / 建議切入點 |
| --- | --- | --- |
| **Filter RSS junk bullets** | 現行 `_combined_text` + `summarize_text()` 無法濃縮，仍輸出整串來源 | 重新切成單篇 → 去除 `[...]` → 使用 TextRank/LLM 限制 5 條；備援：若仍失敗，至少保留來源標題（>15 字）。 |
| **Add GM/NRE warning badges** | stock_template 已有 `buildFinWarnings()` 雛形但僅用營收/GMoM | 擴充：判斷連跌季數、NRE/GM mix（需 chart JSON 有 `segments`）。在總覽 KPI strip 顯示相同徽章。 |
| **Single-stock deep analysis mode** | `summarizer.sections` 規劃 4 區塊尚未套用 | 條件：投組僅 1 檔或 `--single-stock`；呼叫 `gemini_industry_trend` / `_compat_industry_trend` 的 single-stock prompt；前端調整 Trend 卡片顯示 6 區塊。 |
| **Trend: peer monthly revenue** | 目前 compare chart 只顯示本檔 | 擴充 `fetch_monthly_revenue` 對 sector peers 取資料 → 存入 `report_template` compare chart + prompt。 |
| **Chart: merge CN/EN dedup** | 只跳過英文 PDF，但 chart JSON 仍可能被英文覆蓋 | 對 `item.chart` 做 merge：若同日期 doc_key 已有 chart，英文版僅追加 bullets，不覆蓋 chart。 |
| **P2-2 外資持股** | TWSE FMTQIK 外資持股 % + 近 20 日買超/賣超 | 見 PROJECT_CONTEXT.md P2-2 規格 |
| **P3-1 KPI Scorecard** | 頁面最頂部摘要列 | 依賴 P2-1 + P2-2 + P2-3 全部完成 |

**已完成（2026-06 優化）**：AI Prompt 廢話防制 ✅ ｜ 執行摘要帶 ✅ ｜ 分類合併 13→7 ✅ ｜ 財務去重折疊 ✅ ｜ 深度分析折疊 ✅ ｜ 總覽表格視圖 ✅

---

## 6. 深度分析所需資料（規劃中）
1. **Cross-stock KPI**：所有投組/同業近 8 季營收、毛利、EPS、月營收 YoY/MoM → 供 compare chart 與 LLM 引用。
2. **供應鏈 / 客戶 Mapping**：人工維護或由 LLM 曾輸出的 `named_peers`、`customers` 匯整成資料表，作為產業趨勢 prompt 的上下游關係。
3. **事件時間軸**：未來 60 天的法說、量產、客戶導入、政策更新。可從 RSS 中抓日期並正規化。
4. **法人/外資指標**（P2-2 規劃）：TWSE FMTQIK 外資持股、法人買賣超。

---

## 7. 工作流程 / 檢查點
- **語法檢查**：每次修改 Python 後執行 `python -c "import ast; ast.parse(open('briefings_mini.py').read()); print('OK')"`。
- **測試案例**：常用 `run_briefings.bat` 或 `python briefings_mini.py --stocks 2454,3443`。
- **輸出檢查**：
  - 總覽：`法說重點_YYYYMMDD.html`
  - 個股：`stocks/[code]公司_YYYYMMDD_法說摘要.html`
- **日誌**：logger 會顯示 MOPS 取得筆數、Gemini 429 fallback、trend engine 標籤等，必要時抓 log 佐證。

---

## 8. Handoff Checklist
1. 確認 `settings.yaml` profile / key 是否齊全（尤其 Gemini Vision key）。
2. 若修改模板，記得保持 ASCII、保留 placeholder（`@@ITEMS@@` 等）。
3. 產業趨勢空欄 → 先看 log 是否用 fallback；必要時人工加入 baseline。
4. 進行 RSS/趨勢任務時，優先對 2454、3443、3105 測試（已有豐富資料）。
5. 任何新增資料欄位需：
   - `export_all_stocks()` 填入 `stock[...]`
   - `export_stock_html()` 透過 `@@PLACEHOLDER@@`
   - 模板中宣告 JS 常數

如需更多背景，可先讀 `PROJECT_CONTEXT.md` 再依此文件安排工作。祝順利！
