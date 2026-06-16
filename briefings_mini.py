#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
briefings_mini.py (hardened)
- 強韌化啟動流程與錯誤回報
- 預設從腳本目錄讀取 settings.yaml / report_template.html
- 支援 --demo / --open
"""

import argparse, json, re, time, sys, os, hashlib, sqlite3, threading
from datetime import datetime, timedelta
from pathlib import Path
import logging
from logging.handlers import RotatingFileHandler

# ---------------------------
# 基礎：logger / 依賴檢查
# ---------------------------

def setup_logger(log_path: Path):
    """建立檔案 + console logger，避免重複 handler。"""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("briefings")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    fh = RotatingFileHandler(str(log_path), maxBytes=2*1024*1024,
                             backupCount=5, encoding="utf-8")
    fh.setFormatter(formatter)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(logging.Formatter("%(message)s"))

    logger.addHandler(fh)
    logger.addHandler(sh)
    return logger


def import_deps(logger):
    """集中檢查第三方依賴並回傳模組集合。"""
    try:
        import yaml
    except Exception:
        logger.error("缺少 PyYAML。請執行：pip install PyYAML")
        raise
    try:
        import pandas as pd
    except Exception:
        logger.error("缺少 pandas。請執行：pip install pandas openpyxl")
        raise
    try:
        import requests
    except Exception:
        logger.error("缺少 requests。請執行：pip install requests")
        raise

    # verify_ssl=false 時避免 urllib3 Warnings 灌爆 log
    try:
        import urllib3
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    except Exception:
        urllib3 = None  # noqa: F841（僅為抑制 linter）

    try:
        import feedparser
    except Exception:
        logger.error("缺少 feedparser。請執行：pip install feedparser")
        raise
    try:
        from lxml import html as lxml_html
    except Exception:
        logger.error("缺少 lxml。請執行：pip install lxml")
        raise
    try:
        from readability import Document
    except Exception:
        logger.error("缺少 readability-lxml。請執行：pip install readability-lxml")
        raise
    try:
        import fitz as _fitz  # noqa: F401 — 確認 PyMuPDF 已安裝，PDF 解析才能正常運作
    except ImportError:
        logger.error("缺少 PyMuPDF。請執行：pip install PyMuPDF")
        raise

    return dict(
        yaml=yaml,
        pd=pd,
        requests=requests,
        feedparser=feedparser,
        lxml_html=lxml_html,
        Document=Document,
    )


# ---------------------------
# 快取層（SQLite）
# ---------------------------

_CACHE_DB: sqlite3.Connection | None = None
_CACHE_ENABLED: bool = True

def _cache_init(base_dir: Path):
    """初始化快取資料庫（若尚未建立）。"""
    global _CACHE_DB
    if _CACHE_DB is not None:
        return
    cache_dir = base_dir / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    db_path = cache_dir / "briefings_cache.db"
    _CACHE_DB = sqlite3.connect(str(db_path), timeout=5)
    _CACHE_DB.execute("PRAGMA journal_mode=WAL")
    _CACHE_DB.execute("""
        CREATE TABLE IF NOT EXISTS cache (
            key       TEXT PRIMARY KEY,
            data      TEXT NOT NULL,
            data_type TEXT NOT NULL DEFAULT '',
            ts        REAL NOT NULL
        )
    """)
    _CACHE_DB.commit()


def _cache_key(*parts) -> str:
    """從多個片段組合出穩定的快取 key（SHA-256 前 16 hex）。"""
    raw = "|".join(str(p) for p in parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _cache_get(key: str, max_age_hours: float = 24) -> dict | list | None:
    """讀取快取。若不存在或已過期則回傳 None。"""
    if not _CACHE_ENABLED or _CACHE_DB is None:
        return None
    try:
        row = _CACHE_DB.execute(
            "SELECT data, ts FROM cache WHERE key = ?", (key,)
        ).fetchone()
        if row is None:
            return None
        data_json, ts = row
        age_hours = (time.time() - ts) / 3600
        if max_age_hours > 0 and age_hours > max_age_hours:
            return None
        return json.loads(data_json)
    except Exception:
        return None


def _cache_set(key: str, data, data_type: str = ""):
    """寫入快取（upsert）。"""
    if not _CACHE_ENABLED or _CACHE_DB is None:
        return
    try:
        data_json = json.dumps(data, ensure_ascii=False, default=str)
        _CACHE_DB.execute(
            "INSERT OR REPLACE INTO cache (key, data, data_type, ts) VALUES (?, ?, ?, ?)",
            (key, data_json, data_type, time.time())
        )
        _CACHE_DB.commit()
    except Exception:
        pass


def _cache_stats() -> dict:
    """回傳快取統計資訊。"""
    if _CACHE_DB is None:
        return {"total": 0}
    try:
        total = _CACHE_DB.execute("SELECT COUNT(*) FROM cache").fetchone()[0]
        types = _CACHE_DB.execute(
            "SELECT data_type, COUNT(*) FROM cache GROUP BY data_type"
        ).fetchall()
        return {"total": total, "by_type": {t: c for t, c in types}}
    except Exception:
        return {"total": 0}


# ---------------------------
# I/O & 設定
# ---------------------------

def safe_path(p: str | Path) -> Path:
    """修正 Windows 反斜線/跳脫問題；盡可能轉成存在的路徑。"""
    raw = str(p)
    cand = [Path(raw), Path(raw.replace("\\", "/"))]
    for c in cand:
        if c.exists():
            return c
    return Path(raw.replace("\\", "/"))


def _expand_env_vars(obj):
    """遞迴展開設定值中的 ${ENV_VAR} 語法；找不到環境變數則保留原字串。"""
    import os as _os
    if isinstance(obj, dict):
        return {k: _expand_env_vars(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_expand_env_vars(v) for v in obj]
    if isinstance(obj, str):
        return re.sub(r'\$\{(\w+)\}', lambda m: _os.environ.get(m.group(1), m.group(0)), obj)
    return obj


def load_settings(path: Path, yaml, logger):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            cfg = yaml.safe_load(fh)
            if not isinstance(cfg, dict):
                raise ValueError("settings.yaml 必須是 dict")
            cfg = _expand_env_vars(cfg)
            return cfg
    except FileNotFoundError:
        logger.error(f"找不到設定檔：{path}")
        raise
    except Exception as exc:
        logger.exception(f"讀取設定檔失敗：{exc}")
        raise


_KEY_ENGINE_MAP = [
    ("gsk_", "groq", "llama-3.3-70b-versatile", "Groq"),
    ("AIza", "gemini", "gemini-2.5-flash", "Gemini"),
    ("sk-ant", "claude", "claude-sonnet-4-5", "Claude"),
    ("sk-proj", "openai", "gpt-4o-mini", "OpenAI"),
]

_ENGINE_MODEL_HINTS = {
    "groq": ["llama", "mixtral", "gemma"],
    "gemini": ["gemini"],
    "claude": ["claude", "opus", "sonnet", "haiku"],
    "openai": ["gpt", "o1", "o3"],
}


def _model_matches_engine(model: str, engine: str) -> bool:
    model = (model or "").lower()
    engine = (engine or "").lower()
    if not model or not engine:
        return True
    hints = _ENGINE_MODEL_HINTS.get(engine, [engine])
    return any(h in model for h in hints)


def _autofix_engine_config(cfg: dict, logger):
    """若 API key 前綴與 engine 不符，主動調整 engine/model。"""
    import copy

    summarizer = (cfg or {}).get("summarizer") or {}
    api_key = (summarizer.get("api_key") or "").strip()
    engine = (summarizer.get("engine") or "").strip().lower()
    if not api_key:
        return cfg

    detected_engine = None
    detected_model = None
    detected_label = None
    for prefix, eng, default_model, label in _KEY_ENGINE_MAP:
        if api_key.startswith(prefix):
            detected_engine = eng
            detected_model = default_model
            detected_label = label
            break

    if not detected_engine or detected_engine == engine:
        return cfg

    cfg = copy.deepcopy(cfg)
    s = cfg.setdefault("summarizer", {})
    current_model = s.get("model", "")
    s["engine"] = detected_engine

    model_changed = False
    if current_model and not _model_matches_engine(current_model, detected_engine):
        s["model"] = detected_model
        model_changed = True
    elif not current_model:
        s["model"] = detected_model
        model_changed = True

    masked = api_key[:8] + "..." if len(api_key) > 8 else api_key
    msg = (
        f"\n"
        f"  \u25ba API key 自動偵測：收到 '{masked}' → 判斷為 {detected_label} key\n"
        f"  \u25ba engine 已自動切換: [{engine or '未指定'}] \u2192 [{detected_engine}]\n"
        + (
            f"  \u25ba model  已自動切換: [{current_model}] \u2192 [{s.get('model','')}]\n"
            if model_changed else
            f"  \u25ba model  保持不變: [{current_model}]\n"
        )
        + f"  (若停止自動切換，請在 settings.yaml 明確寫入 engine: {detected_engine})"
    )
    print(msg, flush=True)
    if logger:
        logger.info(msg.strip())
    return cfg


def _mask_key(api_key: str) -> str:
    """遮罩 API key，只露出前4後3碼，避免 log 洩漏完整金鑰。"""
    if not api_key:
        return "(none)"
    if len(api_key) <= 7:
        return api_key[0] + "***"
    return f"{api_key[:4]}…{api_key[-3:]}"


def _apply_profile_config(cfg: dict, cli_profile: str, logger):
    """
    從 settings.yaml 的 profiles 選擇一組設定並 merge 進 summarizer。
    優先序：命令列 --profile > settings.active_profile > 無 profile（沿用原 summarizer）。
    回傳 (cfg, profile_name)。
    """
    import copy

    profiles = cfg.get("profiles") or {}
    selected = (cli_profile or "").strip()
    if not profiles:
        # 無 profiles，沿用舊 config
        prof = selected or cfg.get("active_profile") or "default"
        cfg.setdefault("summarizer", {})["profile_name"] = prof
        return cfg, prof

    active = selected or cfg.get("active_profile")
    if not active:
        logger and logger.warning("profiles 已定義但未指定 active_profile，將沿用 summarizer 區塊。")
        cfg.setdefault("summarizer", {})["profile_name"] = "default"
        return cfg, None
    if active not in profiles:
        logger and logger.error(f"指定的 profile '{active}' 不存在，將沿用 summarizer 區塊。")
        cfg.setdefault("summarizer", {})["profile_name"] = "default"
        return cfg, None

    cfg = copy.deepcopy(cfg)
    base = cfg.get("summarizer", {})
    merged = copy.deepcopy(base)
    merged.update(profiles.get(active) or {})
    merged["profile_name"] = active
    cfg["summarizer"] = merged
    cfg["active_profile"] = active
    return cfg, active


def load_portfolio(xlsx_path: Path, code_col: str, name_col: str, pd, logger):
    xlsx_path = safe_path(xlsx_path)
    if not xlsx_path.exists():
        raise FileNotFoundError(
            f"找不到投資組合檔案：{xlsx_path}\n"
            "請在 settings.yaml 使用單引號包住 Windows 路徑，或改用正斜線。\n"
            "範例：\n  portfolio_path: 'C:\\Users\\you\\Desktop\\投資組合清單.xlsx'\n"
            "或：\n  portfolio_path: 'C:/Users/you/Desktop/投資組合清單.xlsx'"
        )
    try:
        df = pd.read_excel(xlsx_path)
    except Exception as e:
        logger.exception(f"讀取 Excel 失敗（{xlsx_path}）：{e}\n建議：pip install openpyxl")
        raise

    rows = []
    for _, r in df.iterrows():
        code = str(r.get(code_col, "")).strip()
        if not code or code.lower() == "nan":
            continue
        name = str(r.get(name_col, "")).strip()
        rows.append({"code": code, "name": name})
    return rows


def load_portfolio_from_db(db_path: str | Path, logger) -> list:
    """從 SQLite market.db 的 portfolio 表讀取 active 股票清單。"""
    import sqlite3
    db_path = safe_path(db_path)
    if not db_path.exists():
        logger.warning(f"資料庫不存在：{db_path}")
        return []
    try:
        conn = sqlite3.connect(str(db_path))
        cur = conn.cursor()
        cur.execute(
            "SELECT code, name FROM portfolio WHERE active = 1 ORDER BY code"
        )
        rows = []
        for code, name in cur.fetchall():
            code = str(code).strip()
            if not code or code == '1':  # 跳過無效代碼
                continue
            name = str(name or '').strip().rstrip('* ')  # 去除資料庫常見的尾端 * 標記
            rows.append({"code": code, "name": name})
        conn.close()
        logger.info(f"從資料庫讀取 {len(rows)} 檔 active 標的")
        return rows
    except Exception as e:
        logger.warning(f"資料庫讀取失敗：{e}")
        return []

from urllib.parse import urlparse

def _host(u: str) -> str:
    try:
        return urlparse(u).netloc.lower().replace("www.", "")
    except Exception:
        return ""

def _should_resolve(url: str) -> bool:
    """只對特定轉址/聚合網域做解轉址，以免被新聞站擋掉。"""
    h = _host(url)
    # 僅對這幾個「明顯跳轉器」解轉址；一般新聞站一律不解，避免 403/體驗頁
    return any(k in h for k in (
        "news.google.com",
        "r.search.yahoo.com",
        "feeds.feedburner.com",
        "feedproxy.google.com",
        "rss.feedsportal.com",
    ))

def _is_excluded(url: str, excluded: list[str]) -> bool:
    h = _host(url)
    return any(h.endswith(dom) or dom in h for dom in excluded)

def _source_name(url: str, fallback="Google News") -> str:
    h = _host(url)
    return h or fallback

# ---------------------------
# 擷取 / 摘要 / 匯出
# ---------------------------

_FIN_KEYS = ["營收","毛利","指引","展望","年增","季增","YoY","QoQ","資本支出","CAPEX","產能","接單","ASP","庫存","稼動","匯率","毛利率","營益率","出貨","客戶","AI","先進封裝","CoWoS"]

def build_query(code, name, mode=1):
    if mode == 1:
        keys = ["法說", "法人說明會", "業績說明會", "Conference call", "earnings call"]
    else:  # mode 2：財報/月營收/IR 簡報
        keys = ["財報", "季報", "法說簡報", "投資人簡報", "IR presentation", "Investor presentation", "月營收"]
    return f'("{name}" OR "{code}") AND ("' + '" OR "'.join(keys) + '")'

def google_news_rss_url(query, lang="zh"):
    from urllib.parse import quote
    q = quote(query, safe="")
    return f"https://news.google.com/rss/search?q={q}&hl=zh-TW&gl=TW&ceid=TW:zh-Hant"

def _parse_feed(url: str, requests, feedparser, verify: bool, timeout: int):
    r = requests.get(
        url,
        timeout=timeout,
        verify=verify,
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
    )
    r.raise_for_status()
    return feedparser.parse(r.content)

def fetch_rss_items(stock, cfg, feedparser, requests, logger):
    if not cfg.get("sources", {}).get("use_news_rss", True):
        return []
        # 第一輪：法說/earnings；若空，再跑第二輪：財報/月營收/IR 簡報
    def _round(mode):
        q = build_query(stock["code"], stock.get("name",""), mode=mode)
        return google_news_rss_url(q, cfg.get("lang","zh"))

    url = _round(1)
    logger.info(f'RSS: {stock["code"]} {stock.get("name","")} → {url}')
    try:
        fp = feedparser.parse(url)
    except Exception as e:
        logger.exception(f"feedparser 解析失敗: {e}")
        return []

    # 用本地時間，並加 12 小時緩衝，避免時區造成臨界邊界被排除
    items = []
    cutoff = datetime.now() - timedelta(days=cfg.get("date_window_days",14)) - timedelta(hours=12)
    excluded = cfg.get("sources", {}).get("excluded_domains", []) or []
    preferred = cfg.get("sources", {}).get("preferred_domains", []) or []
    use_resolve = bool(cfg.get("sources", {}).get("use_redirect_resolve", True))

    def _push_entries(entries):
        nonlocal items
        for e in entries:
            if getattr(e, "published_parsed", None):
                dt = datetime(*e.published_parsed[:6])
            elif getattr(e, "updated_parsed", None):
                dt = datetime(*e.updated_parsed[:6])
            else:
                dt = datetime.utcnow()
            if dt < cutoff:
                continue
                    # 取連結
            link = getattr(e, "link", "") or ""
            orig = getattr(e, "feedburner_origlink", None)
            if not orig:
                for l in getattr(e, "links", []):
                    href = l.get("href")
                    if href:
                        orig = href
                        break
            real_url = (orig or link).strip()

            # 只在特定網域才嘗試解轉址，避免惹到新聞站防爬
            if use_resolve and _should_resolve(real_url):
                try:
                    rr = requests.get(
                        real_url,
                        timeout=cfg.get("timeout_sec", 15),
                        allow_redirects=True,
                        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/127 Safari/537.36"},
                        verify=cfg.get("verify_ssl", True),  # ✅ 與正文抽取一致
                    )
                    if getattr(rr, "ok", False) and rr.url:
                        real_url = rr.url
                except Exception as ex:
                    logger.debug(f"redirect resolve failed: {real_url} -> {ex}")

            # 排除聚合/黑名單
            if _is_excluded(real_url, excluded):
                logger.debug(f"excluded: {real_url}")
                continue

            # 來源名與 snippet 清理
            source_name = None
            src = getattr(e, "source", None)
            if isinstance(src, dict):
                source_name = src.get("title")
            if not source_name:
                source_name = _source_name(real_url, "Google News")
            raw_snippet = getattr(e, "summary", "") or getattr(e, "description", "")
            clean_snippet = re.sub(r"<[^>]+>", " ", raw_snippet)
            clean_snippet = re.sub(r"\s+", " ", clean_snippet).strip()

            items.append({
                "date": dt.strftime("%Y-%m-%d"),
                "title": getattr(e, "title", ""),
                "url": real_url,
                "source_name": source_name,
                "snippet": clean_snippet,
            })

    _push_entries(getattr(fp, "entries", []))
    # 第一輪沒料 → 第二輪（財報/月營收/IR）
    if not items and cfg.get("summarizer",{}).get("expand_keywords", True):
        url2 = _round(2)
        logger.info(f'RSS(第二輪): {stock["code"]} {stock.get("name","")} → {url2}')
        try:
            fp2 = feedparser.parse(url2)
            _push_entries(getattr(fp2, "entries", []))
        except Exception as e:
            logger.debug(f"round2 parse failed: {e}")
    # 仍為空 → 回退：不用解轉址、不做黑名單過濾，再跑一次第一輪
    if not items:
        try:
            url_fb = _round(1)
            logger.info(f'RSS(回退): {stock["code"]} {stock.get("name","")} → {url_fb}')
            fp3 = feedparser.parse(url_fb)
            for e in getattr(fp3, "entries", []):
                if getattr(e, "published_parsed", None):
                    dt = datetime(*e.published_parsed[:6])
                elif getattr(e, "updated_parsed", None):
                    dt = datetime(*e.updated_parsed[:6])
                else:
                    dt = datetime.now()
                if dt < cutoff:
                    continue
                link = getattr(e, "link", "") or ""
                raw_snippet = getattr(e, "summary", "") or getattr(e, "description", "")
                clean_snippet = re.sub(r"<[^>]+>", " ", raw_snippet)
                clean_snippet = re.sub(r"\s+", " ", clean_snippet).strip()
                items.append({
                    "date": dt.strftime("%Y-%m-%d"),
                    "title": getattr(e, "title", ""),
                    "url": link,  # 不解轉址
                    "source_name": _source_name(link, "Google News"),
                    "snippet": clean_snippet,
                })
        except Exception as e:
            logger.debug(f"fallback round failed: {e}")
    # 權威來源優先排序
    if preferred and items:
        def pref_rank(u):
            h = _host(u)
            for i, dom in enumerate(preferred):
                if dom in h:
                    return i
            return 999
        def dt_key(s):
            try:
                return datetime.strptime(s, "%Y-%m-%d").timestamp()
            except Exception:
                return 0
        # 先比偏好（小→大），同一層再比日期（新→舊）
        items.sort(key=lambda it: (pref_rank(it["url"]), -dt_key(it["date"])))

    # ── 專業財經媒體過濾 ──────────────────────────────────────────────────────
    # 只保留財經白名單網域的新聞；若過濾後為空，退回完整清單避免斷糧
    fin_media_only = bool(cfg.get("sources", {}).get("financial_media_only", True))
    fin_whitelist  = cfg.get("sources", {}).get("financial_media_whitelist", [])
    if fin_media_only:
        _wl = fin_whitelist or preferred  # 未設白名單則以 preferred_domains 代替
        if _wl:
            _orig_count = len(items)
            filtered = [it for it in items if any(d in _host(it.get("url", "")) for d in _wl)]
            if filtered:
                items = filtered
                if logger:
                    logger.debug(f"財經媒體過濾：{len(items)} 筆（原 {_orig_count} 筆）")
            else:
                if logger:
                    logger.debug("財經媒體過濾後無結果，保留全部 RSS 項目")
    return items

def fetch_and_extract_text(url, requests, lxml_html, Document, timeout=15, verify=True, logger=None):
    """
    回傳 (text: str, pdf_bytes: bytes|None) 的 tuple。
    - HTML 連結：pdf_bytes = None
    - PDF 連結：pdf_bytes = 原始 bytes（供 Vision API 使用）
    """
    try:
        # 偵測是否為 PDF
        if url.lower().split('?')[0].endswith('.pdf'):
            if logger: logger.info(f"偵測到 PDF 連結，嘗試擷取內容: {url}")
            r = requests.get(url, timeout=timeout, verify=verify, headers=HEADERS)
            r.raise_for_status()
            return _pdf_to_text(r.content, logger=logger), r.content

        r = requests.get(url, timeout=timeout, verify=verify, headers=HEADERS)
        r.raise_for_status()

        # 簡單檢查內容類型是否為 PDF (有些連結不帶 .pdf 擴展名)
        ctype = r.headers.get("Content-Type", "").lower()
        if "application/pdf" in ctype:
            return _pdf_to_text(r.content, logger=logger), r.content

        doc = Document(r.text)
        content_html = doc.summary(html_partial=True)
        tree = lxml_html.fromstring(content_html)
        text = " ".join(tree.text_content().split())
        return text[:30000], None  # HTML：不需要 pdf_bytes
    except Exception as e:
        if logger:
            logger.warning(f"擷取內容失敗 ({url})：{e}")
        return "", None

def summarize_text(text, fallback_title="", max_bullets=6):
    if not text:
        return [fallback_title] if fallback_title else []
    sents = re.split(r'(?<=[。！？!?\.;])\s+', text)
    scored = []
    for i, s in enumerate(sents):
        s_clean = s.strip()
        if not s_clean or len(s_clean) < 8:
            continue
        score = 0.0
        score += sum(1.0 for k in _FIN_KEYS if k in s_clean)
        if re.search(r'(\d+(\.\d+)?%|\d{2,})', s_clean):
            score += 0.8
        if 15 <= len(s_clean) <= 80:
            score += 0.2
        scored.append((score, i, s_clean))
    scored.sort(key=lambda x: (-x[0], x[1]))

    cleaned: list[str] = []
    seen: set[str] = set()
    for _, _, sent in scored:
        b = re.sub(r'^\s*\[[^\]]{1,25}\]\s*', '', sent).strip()
        b = re.sub(r'\s+', ' ', b)
        if len(b) < 15:
            continue
        key = b[:30].lower()
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(b)
        if len(cleaned) >= max_bullets:
            break

    if not cleaned:
        fallback = [s.strip() for s in sents if s.strip()]
        cleaned = fallback[:max_bullets] if fallback else ([fallback_title] if fallback_title else [])
    return cleaned


def _clean_rss_bullets(bullets: list[str], max_bullets: int, fallback_title: str = "") -> list[str]:
    """Sanitize RSS summary bullets (dedupe, min length, fallback)."""
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in bullets or []:
        b = (raw or "").strip()
        if not b:
            continue
        b = re.sub(r'^\s*\[[^\]]{1,25}\]\s*', '', b).strip()
        b = re.sub(r'\s+', ' ', b)
        if len(b) < 12:
            continue
        key = b[:30].lower()
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(b)
        if len(cleaned) >= max_bullets:
            break
    if not cleaned and fallback_title:
        cleaned = [fallback_title]
    return cleaned


def _smart_text_window(text: str, total: int = 20_000) -> str:
    """
    PDF 財報數據常集中在後半段（圖表頁），直接 text[:N] 會截掉重要數字。
    改取頭部 4000 字 + 尾部 16000 字，確保財務圖表資料不被遺漏。
    """
    if not text or len(text) <= total:
        return text
    head = text[:4_000]
    tail = text[-(total - 4_000):]
    return head + "\n\n[... 中段內容省略 ...]\n\n" + tail


# ---------------------------
# Gemini 全域速率追蹤器
# ---------------------------
class _GeminiThrottle:
    """
    全域 Gemini API 節流 + 熔斷追蹤。

    429 冷卻：首次 429 → 30s，連續 → 60/120/180s（指數退避，上限 180s）
    5xx 熔斷：連續 N 次 5xx → 觸發熔斷，本次執行剩餘 Gemini 呼叫全部跳過，
              caller 改用 PyMuPDF 文字提取 + 主引擎（DeepSeek 等）。

    Free tier: ~10 RPM → 呼叫間隔至少 4 秒
    """
    _last_429_ts: float = 0.0
    _consec_429: int = 0
    _cooldown_until: float = 0.0
    _last_success_ts: float = 0.0

    _consec_5xx: int = 0
    _circuit_open: bool = False

    # 免費方案保守間隔（秒），付費可設 0
    MIN_INTERVAL: float = 4.0
    COOLDOWN_BASE: float = 30.0
    COOLDOWN_MAX: float = 180.0
    CIRCUIT_BREAK_THRESHOLD: int = 3

    @classmethod
    def should_skip(cls, logger=None) -> bool:
        """冷卻期內或熔斷 → True，caller 應直接跳過 Gemini。"""
        if cls._circuit_open:
            if logger:
                logger.info("🔌 Gemini 熔斷中（連續 5xx），跳過直接使用 fallback 引擎")
            return True
        now = time.time()
        if now < cls._cooldown_until:
            remaining = int(cls._cooldown_until - now)
            if logger:
                logger.info(f"⏳ Gemini 冷卻中（剩 {remaining}s），跳過直接使用 fallback 引擎")
            return True
        return False

    @classmethod
    def is_circuit_open(cls) -> bool:
        return cls._circuit_open

    @classmethod
    def pre_call_wait(cls):
        """呼叫前自動節流，確保與上次成功呼叫間隔 >= MIN_INTERVAL。"""
        if cls._last_success_ts > 0:
            elapsed = time.time() - cls._last_success_ts
            if elapsed < cls.MIN_INTERVAL:
                time.sleep(cls.MIN_INTERVAL - elapsed)

    @classmethod
    def record_429(cls):
        """記錄 429，設定冷卻期。"""
        cls._last_429_ts = time.time()
        cls._consec_429 += 1
        cd = min(cls.COOLDOWN_BASE * (2 ** (cls._consec_429 - 1)), cls.COOLDOWN_MAX)
        cls._cooldown_until = time.time() + cd

    @classmethod
    def record_5xx(cls, status_code: int = 503, logger=None):
        """記錄 5xx，連續達門檻時觸發熔斷。"""
        cls._consec_5xx += 1
        if cls._consec_5xx >= cls.CIRCUIT_BREAK_THRESHOLD and not cls._circuit_open:
            cls._circuit_open = True
            if logger:
                logger.warning(
                    f"🔌 Gemini 熔斷啟動：連續 {cls._consec_5xx} 次 {status_code}，"
                    f"本次執行剩餘 Gemini 呼叫將跳過，改用主引擎 fallback"
                )

    @classmethod
    def record_success(cls):
        """成功後重置冷卻與 5xx 計數。"""
        cls._last_success_ts = time.time()
        cls._consec_429 = 0
        cls._consec_5xx = 0
        cls._cooldown_until = 0.0

    @classmethod
    def reset(cls):
        """完全重置（測試用）。"""
        cls._last_429_ts = 0.0
        cls._consec_429 = 0
        cls._cooldown_until = 0.0
        cls._last_success_ts = 0.0
        cls._consec_5xx = 0
        cls._circuit_open = False


# ---------------------------
# Gemini AI 摘要
# ---------------------------

def _gemini_call(prompt: str, api_key: str, model: str,
                 fallback_models: list = None, logger=None,
                 temperature: float = 0.3, max_tokens: int = 8192,
                 use_grounding: bool = False) -> str:
    """
    呼叫 Gemini API，支援 model fallback。
    429 時先 retry 一次，仍失敗就換下一個 model。
    回傳原始文字，失敗回傳空字串。
    注意：Gemini 2.5 系列 maxOutputTokens 包含 thinking tokens，需設足夠大。
    use_grounding: 啟用 Google Search grounding（深度分析 + 網路搜尋時使用）。
    """
    import requests as _req

    # ── 全域冷卻檢查：429 冷卻期內直接跳過 ──────────────────────
    if _GeminiThrottle.should_skip(logger):
        return ""

    # ── API Key 格式驗證 ─────────────────────────────────────────
    # Gemini keys 以 AIza 開頭；Groq 以 gsk_、Anthropic 以 sk-ant-、OpenAI 以 sk- 開頭
    if not api_key or not api_key.startswith("AIza"):
        if logger and api_key:
            # 只顯示前 8 碼，避免洩露完整 key
            masked = api_key[:8] + "..." if len(api_key) > 8 else api_key
            logger.warning(
                f"⚠ Gemini API key 格式不符（收到 '{masked}'，應以 'AIza' 開頭）。"
                f"請在 settings.yaml 將 summarizer.api_key 設為 Gemini key，"
                f"或將 summarizer.engine 改為對應的引擎（groq/claude/ollama）。"
                f"本次 Gemini 呼叫已跳過。"
            )
        return ""

    # ── 呼叫前節流：確保與上次成功間隔 >= 4s ────────────────────
    _GeminiThrottle.pre_call_wait()

    models_to_try = [model] + (fallback_models or [])
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": temperature, "maxOutputTokens": max_tokens}
    }
    if use_grounding:
        payload["tools"] = [{"googleSearch": {}}]

    _gemini_headers = {"x-goog-api-key": api_key, "Content-Type": "application/json"}
    for m in models_to_try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent"
        # 每個模型嘗試 3 次（首次 + 2 次 retry）
        for attempt in range(3):
            try:
                resp = _req.post(url, json=payload, headers=_gemini_headers, timeout=120)
                if resp.status_code == 429:
                    _GeminiThrottle.record_429()
                    if attempt < 2:
                        _wait = 5 * (attempt + 1)
                        if logger:
                            logger.info(f"{m} 429 rate limit，等 {_wait}s 重試（{attempt+1}/2）...")
                        time.sleep(_wait)
                        continue
                    else:
                        if logger:
                            logger.info(f"{m} 仍然 429，切換下一個模型")
                        break  # try next model
                if resp.status_code in (500, 502, 503, 504):
                    _GeminiThrottle.record_5xx(resp.status_code, logger)
                    if attempt < 2:
                        _wait = 4 * (attempt + 1)
                        if logger:
                            logger.info(f"{m} {resp.status_code} 伺服器暫時不可用，等 {_wait}s 重試（{attempt+1}/2）...")
                        time.sleep(_wait)
                        continue
                    else:
                        if logger:
                            logger.info(f"{m} 仍然 {resp.status_code}，切換下一個模型")
                        break
                resp.raise_for_status()
                data = resp.json()
                candidate = data["candidates"][0]
                raw = candidate["content"]["parts"][0]["text"]
                if candidate.get("finishReason") == "MAX_TOKENS" and logger:
                    usage = data.get("usageMetadata", {})
                    logger.warning(
                        f"⚠ Gemini 輸出被截斷（MAX_TOKENS）"
                        f"— thinking={usage.get('thoughtsTokenCount', '?')}"
                        f", output={usage.get('candidatesTokenCount', '?')}"
                        f", limit={max_tokens}"
                    )
                _GeminiThrottle.record_success()
                if logger:
                    logger.info(f"Gemini 成功 (model={m})")
                return raw
            except Exception as e:
                _is_timeout = "timed out" in str(e).lower() or "timeout" in str(e).lower()
                if _is_timeout:
                    _GeminiThrottle.record_5xx(0, logger)
                if logger:
                    logger.warning(f"Gemini {m} 失敗：{e}")
                break  # try next model

    if logger:
        logger.warning("所有 Gemini 模型都無法使用，fallback 到 TextRank")
    return ""


def _gemini_call_pdf_native(prompt: str, pdf_bytes: bytes, api_key: str, model: str,
                            logger=None, temperature: float = 0.3, max_tokens: int = 16384) -> str:
    """
    Gemini 原生 PDF 理解：直接上傳整份 PDF，讓 Gemini 自行渲染全部頁面。
    - 小檔（< 15 MB raw）：用 inline_data，免上傳、最快。
    - 大檔（>= 15 MB）：先用 Files API 上傳取得 file_uri，再引用。
    回傳純文字摘要，失敗回傳空字串。
    注意：Gemini 2.5 系列的 maxOutputTokens 包含 thinking tokens，需設定足夠大。
    """
    import base64, requests as _req
    if not pdf_bytes or not api_key:
        return ""
    if not api_key.startswith("AIza"):
        if logger:
            masked = api_key[:8] + "..." if len(api_key) > 8 else api_key
            logger.warning(f"⚠ PDF Native key 格式不符（'{masked}'），已跳過。")
        return ""

    PDF_INLINE_LIMIT = 15 * 1024 * 1024  # 15 MB
    _pdf_headers = {"x-goog-api-key": api_key, "Content-Type": "application/json"}
    url_base = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

    def _build_payload(pdf_part: dict) -> dict:
        return {
            "contents": [{"parts": [{"text": prompt}, pdf_part]}],
            "generationConfig": {"temperature": temperature, "maxOutputTokens": max_tokens}
        }

    def _extract_text(resp_json: dict) -> str:
        try:
            candidate = resp_json["candidates"][0]
            text = candidate["content"]["parts"][0]["text"]
            if candidate.get("finishReason") == "MAX_TOKENS" and logger:
                usage = resp_json.get("usageMetadata", {})
                logger.warning(
                    f"⚠ Gemini PDF 輸出被截斷（MAX_TOKENS）"
                    f"— thinking={usage.get('thoughtsTokenCount', '?')}"
                    f", output={usage.get('candidatesTokenCount', '?')}"
                    f", limit={max_tokens}"
                )
            return text
        except (KeyError, IndexError):
            return ""

    try:
        import time as _time

        def _retry_post(url, payload, headers, timeout=180, max_attempts=3):
            for _att in range(max_attempts):
                _r = _req.post(url, json=payload, headers=headers, timeout=timeout)
                if _r.status_code == 429:
                    _time.sleep(5 * (_att + 1))
                    continue
                if _r.status_code in (500, 502, 503, 504):
                    _GeminiThrottle.record_5xx(_r.status_code, logger)
                    if _att < max_attempts - 1:
                        _w = 4 * (_att + 1)
                        if logger:
                            logger.info(f"Gemini PDF {model} {_r.status_code} 暫時不可用，等 {_w}s 重試…")
                        _time.sleep(_w)
                        continue
                return _r
            return _r

        if len(pdf_bytes) < PDF_INLINE_LIMIT:
            # ── 小檔：直接 inline_data ──────────────────────────────────────
            pdf_part = {
                "inline_data": {
                    "mime_type": "application/pdf",
                    "data": base64.b64encode(pdf_bytes).decode()
                }
            }
            resp = _retry_post(url_base, _build_payload(pdf_part), _pdf_headers, timeout=180)
            resp.raise_for_status()
            text = _extract_text(resp.json())
            if text:
                if logger:
                    logger.info(f"Gemini PDF Native（inline）成功：{len(pdf_bytes)//1024} KB, model={model}")
                return text
        else:
            # ── 大檔：Files API 上傳 ────────────────────────────────────────
            upload_url = "https://generativelanguage.googleapis.com/upload/v1beta/files?uploadType=media"
            up_resp = _req.post(
                upload_url,
                headers={
                    "x-goog-api-key": api_key,
                    "Content-Type": "application/pdf",
                    "X-Goog-Upload-Protocol": "raw",
                },
                data=pdf_bytes,
                timeout=300
            )
            up_resp.raise_for_status()
            file_uri = up_resp.json().get("file", {}).get("uri", "")
            if not file_uri:
                raise ValueError("Files API 未回傳 file_uri")
            if logger:
                logger.info(f"Gemini Files API 上傳完成：{len(pdf_bytes)//1024} KB → {file_uri}")
            pdf_part = {
                "file_data": {"mime_type": "application/pdf", "file_uri": file_uri}
            }
            resp = _retry_post(url_base, _build_payload(pdf_part), _pdf_headers, timeout=240)
            resp.raise_for_status()
            text = _extract_text(resp.json())
            if text:
                if logger:
                    logger.info(f"Gemini PDF Native（Files API）成功：model={model}")
                return text
    except Exception as e:
        _is_timeout = "timed out" in str(e).lower() or "timeout" in str(e).lower()
        if _is_timeout:
            _GeminiThrottle.record_5xx(0, logger)
        if logger:
            logger.warning(f"Gemini PDF Native 失敗（{model}）：{e}")
    return ""


def _gemini_call_with_docs(prompt: str, api_key: str, model: str,
                           pdf_bytes_list: list = None,
                           fallback_models: list = None,
                           logger=None,
                           temperature: float = 0.4,
                           max_tokens: int = 8192,
                           use_grounding: bool = False) -> str:
    """
    Gemini 多模態呼叫：文字 prompt + 多份 PDF 附件（NotebookLM 模式）。
    用於深度分析，讓 Gemini 直接讀取法說簡報 PDF（含圖表）做文件化研究。
    """
    # ── 全域冷卻檢查 ──────────────────────────────────────────────
    if _GeminiThrottle.should_skip(logger):
        return ""
    if not api_key or not api_key.startswith("AIza"):
        return ""
    import requests as _req
    import base64

    _GeminiThrottle.pre_call_wait()

    PDF_INLINE_LIMIT = 15 * 1024 * 1024

    # 建構 parts：prompt 文字 + PDF 附件
    parts = [{"text": prompt}]
    if pdf_bytes_list:
        for pdf_b in pdf_bytes_list:
            if pdf_b and len(pdf_b) < PDF_INLINE_LIMIT:
                parts.append({
                    "inline_data": {
                        "mime_type": "application/pdf",
                        "data": base64.b64encode(pdf_b).decode()
                    }
                })

    payload = {
        "contents": [{"parts": parts}],
        "generationConfig": {
            "temperature": temperature,
            "maxOutputTokens": max_tokens,
        }
    }
    if use_grounding:
        payload["tools"] = [{"googleSearch": {}}]

    headers = {"x-goog-api-key": api_key, "Content-Type": "application/json"}
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

    models_to_try = [model] + (fallback_models or [])
    n_pdfs = len([p for p in parts if "inline_data" in p])
    for m in models_to_try:
        _url = f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent"
        for attempt in range(3):
            try:
                resp = _req.post(_url, json=payload, headers=headers, timeout=240)
                if resp.status_code == 429:
                    _GeminiThrottle.record_429()
                    if attempt < 2:
                        _wait = 8 * (attempt + 1)
                        if logger:
                            logger.info(f"Gemini Docs {m} 429，等 {_wait}s 重試（{attempt+1}/2）...")
                        time.sleep(_wait)
                        continue
                    else:
                        if logger:
                            logger.info(f"Gemini Docs {m} 仍然 429，切換下一個模型")
                        break
                if resp.status_code in (500, 502, 503, 504):
                    _GeminiThrottle.record_5xx(resp.status_code, logger)
                    if attempt < 2:
                        _wait = 5 * (attempt + 1)
                        if logger:
                            logger.info(f"Gemini Docs {m} {resp.status_code} 伺服器暫時不可用，等 {_wait}s 重試（{attempt+1}/2）...")
                        time.sleep(_wait)
                        continue
                    else:
                        if logger:
                            logger.info(f"Gemini Docs {m} 仍然 {resp.status_code}，切換下一個模型")
                        break
                resp.raise_for_status()
                try:
                    text = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
                    if text:
                        _GeminiThrottle.record_success()
                        if logger:
                            logger.info(f"Gemini Docs 成功（{n_pdfs} PDF，model={m}）")
                        return text
                except (KeyError, IndexError):
                    pass
                break  # 非 429/5xx 錯誤，不重試
            except Exception as e:
                _is_timeout = "timed out" in str(e).lower() or "timeout" in str(e).lower()
                if _is_timeout:
                    _GeminiThrottle.record_5xx(0, logger)
                if logger:
                    logger.warning(f"Gemini Docs 失敗（{m}）：{e}")
                break
    return ""


def _gemini_call_vision(prompt: str, images: list, api_key: str, model: str,
                        logger=None, temperature: float = 0.3, max_tokens: int = 16384) -> str:
    """
    Gemini Vision API：傳入文字 prompt + JPEG 圖片列表，回傳純文字。
    如果 Gemini 安全過濾非影音类圖片，也會回傳內容。
    """
    import base64, requests as _req
    if not images or not api_key:
        return ""
    if not api_key.startswith("AIza"):
        if logger:
            masked = api_key[:8] + "..." if len(api_key) > 8 else api_key
            logger.warning(
                f"⚠ Gemini Vision key 格式不符（收到 '{masked}'，應以 'AIza' 開頭）。"
                f"Vision 呼叫已跳過。"
            )
        return ""
    # 建構 multipart parts：文字 + 圖片列
    parts = [{"text": prompt}]
    for img_bytes in images[:14]:  # Gemini Flash 支援3000 圖片，限制在合理數量
        parts.append({
            "inline_data": {
                "mime_type": "image/jpeg",
                "data": base64.b64encode(img_bytes).decode()
            }
        })
    payload = {
        "contents": [{"parts": parts}],
        "generationConfig": {"temperature": temperature, "maxOutputTokens": max_tokens}
    }
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    _vis_headers = {"x-goog-api-key": api_key, "Content-Type": "application/json"}
    try:
        import time as _time
        for _att in range(3):
            resp = _req.post(url, json=payload, headers=_vis_headers, timeout=120)
            if resp.status_code == 429:
                _time.sleep(5 * (_att + 1))
                continue
            if resp.status_code in (500, 502, 503, 504):
                _GeminiThrottle.record_5xx(resp.status_code, logger)
                if _att < 2:
                    _w = 4 * (_att + 1)
                    if logger:
                        logger.info(f"Gemini Vision {model} {resp.status_code} 暫時不可用，等 {_w}s 重試…")
                    _time.sleep(_w)
                    continue
            break
        resp.raise_for_status()
        data = resp.json()
        raw = data["candidates"][0]["content"]["parts"][0]["text"]
        if logger:
            logger.info(f"Gemini Vision 成功 (model={model}, pages={len(images)})")
        return raw
    except Exception as e:
        _is_timeout = "timed out" in str(e).lower() or "timeout" in str(e).lower()
        if _is_timeout:
            _GeminiThrottle.record_5xx(0, logger)
        if logger:
            logger.warning(f"Gemini Vision 失敗：{e}")
        return ""


def gemini_summarize_pdf(pdf_bytes: bytes, stock_name: str, api_key: str,
                         model: str = "gemini-2.5-flash", max_bullets: int = 7,
                         logger=None, fallback_models: list = None,
                         peers: list = None, text_fallback: str = "",
                         engine_fallback_cfg: dict = None) -> dict:
    """
    使用 Gemini 解析整份法說會 PDF（文字 + 圖表）。

    策略優先順序：
      1. Gemini 原生 PDF（inline_data 或 Files API）
         → 直接傳入整份 PDF，Gemini 自行渲染「所有頁面」，原汁原味讀圖表。
      2. 頁面截圖 Vision（舊路徑，最多 14 頁）
         → 原生失敗時的備援，例如 Gemini 版本不支援 PDF inline。
      3. 純文字摘要（text_fallback + Gemini）
         → Vision 也失敗時，退回 text 引擎（無法讀圖表）。
      4. 熔斷 fallback（PyMuPDF 文字提取 + 主引擎如 DeepSeek）
         → Gemini 完全不可用時，用 PyMuPDF 提取文字，交給主引擎摘要。

    engine_fallback_cfg: {"engine", "api_key", "model", "base_url"} 供熔斷時使用。
    """
    if not pdf_bytes:
        return {"bullets": [], "chart": {}}

    peers_str = ' / '.join(peers) if peers else ''
    prompt = (
        f"你是一位台灣券商的資深產業研究員（buy-side analyst），具備 15 年以上半導體、電子供應鏈研究經驗。\n"
        f"**所有輸出請使用繁體中文**，即使原始資料為英文亦然。\n"
        f"以下是「{stock_name}」法說會/財報簡報的完整 PDF，請仔細閱讀**所有頁面**，"
        f"同時解讀文字論述、圖表數字、長條圖、折線圖、圓餅圖，進行深度解讀。\n\n"
        f"要求：\n"
        f"1. 數據洞察：精確讀取圖表中的數字（如長條圖高度、折線圖數值），分析背後的營運意義。\n"
        f"2. 產品結構：量化各產品線/製程節點的營收佔比 %、YoY mix shift。\n"
        f"3. 營運指標：產能利用率、ASP 趨勢、庫存去化、CAPEX。\n"
        f"4. Guidance 達成追蹤：格式「前期 NT$X → 本期 NT$Y → ✅超越 / ⚠️未達 / ✔️符合」。\n"
        f"5. 同業比較：{ ('台股同類族群（優先對比）：' + peers_str + '。') if peers_str else '' }請從 PDF 中提取所有提及的同業/競爭對手。若文本未提及，可列出該產業 2-3 家台股上市櫃主要競爭者（標註『產業常見競爭者』），但不得虛構不存在的公司。\n"
        f"6. 主要客戶：直接讀取圖表中的地區/市場分佈數字（如圓餅圖佔比）。\n"
        f"7. 財務解析：提取財務趨勢圖表（最近三季/三年）的具體數值，以「【財務解析】」標籤開頭。\n"
        f"8. 催化劑時程：未來 1~2 季具體可觀察事件與預期影響方向。\n\n"
        f"輸出 {max_bullets + 8} 條分析要點（8 個標籤各至少 1 條），每條 50-120 字，以「•」開頭，每條佔獨立一行。\n"
        f"依序以標籤分類（標籤獨立一行，不加粗）：\n"
        f"【關鍵數據】、【產品結構】、【財務解析】、【主要客戶】、【同業比較】、【分析解讀】、【風險/關注點】、【催化劑時程】。\n"
        f"嚴禁輸出「好的」、「身為研究員」等開場白，直接從第一條分析開始。\n\n"
        f"❌ 絕對禁止輸出此類空泛句型（即使主題相關也屬無效，一律省略）：\n"
        f"  • 「XXX 業務持續增長，顯示公司的布局和成長潛力。」← 重述事實，零資訊量\n"
        f"  • 「AI 相關業務的成長動能顯示公司在人工智慧領域的布局。」← 典型無效句\n"
        f"  • 「公司的 XXX 能力持續提升，帶動整體競爭力提升。」← 循環論證\n"
        f"✅ 每條 bullet 必須包含：具體數字 / 技術名詞 / 比較基準 / 具體事件 四項中至少一項。\n"
        f"若圖表/文字中無法讀取具體數值，請輸出估算區間並標註『（估算）』，不得輸出空泛描述。\n"
    )

    models_to_try = [model] + (fallback_models or [])

    # ── 策略 1：原生 PDF（整份文件，無頁數上限）────────────────────────────
    for m in models_to_try:
        raw = _gemini_call_pdf_native(prompt, pdf_bytes, api_key, m, logger,
                                      temperature=0.3, max_tokens=16384)
        if raw:
            if logger:
                logger.debug(f"PDF Native 原始回傳長度：{len(raw)} 字元 (model={m})")
            bullets = _parse_summarize_response(raw, max_bullets)
            if logger:
                logger.info(f"Gemini PDF Native 摘要完成：{stock_name} ({len(bullets)} 條, model={m})")
            if bullets:
                # 圖表數據提取：優先用原始文字，若無文字則用 LLM 回應本身
                _chart_src = text_fallback if text_fallback and len(text_fallback.strip()) >= 200 else raw
                chart_data = _gemini_extract_chart(_chart_src, stock_name,
                                                   api_key, m, fallback_models, logger)
                return {"bullets": bullets, "chart": chart_data, "vision": True}
            else:
                if logger:
                    logger.warning(
                        f"PDF Native 回傳內容無法解析為 bullet（原始長度 {len(raw)} 字元），"
                        f"嘗試備援方案：{stock_name}"
                    )

    # ── 策略 2：頁面截圖 Vision（備援，最多 14 頁）──────────────────────────
    images = _pdf_to_images(pdf_bytes)
    if images:
        if logger:
            logger.info(f"PDF Native 失敗，改用截圖 Vision（{len(images)} 頁）：{stock_name}")
        for m in models_to_try:
            raw = _gemini_call_vision(prompt, images, api_key, m, logger,
                                      temperature=0.3, max_tokens=16384)
            if raw:
                if logger:
                    logger.debug(f"Vision 截圖原始回傳長度：{len(raw)} 字元 (model={m})")
                bullets = _parse_summarize_response(raw, max_bullets)
                if bullets:
                    _chart_src = text_fallback if text_fallback and len(text_fallback.strip()) >= 200 else raw
                    chart_data = _gemini_extract_chart(_chart_src, stock_name,
                                                       api_key, m, fallback_models, logger)
                    if logger:
                        logger.info(f"Gemini Vision 截圖摘要完成：{stock_name} ({len(bullets)} 條, model={m})")
                    return {"bullets": bullets, "chart": chart_data, "vision": True}

    # ── 策略 3：純文字摘要（text_fallback + Gemini）──────────────────────────
    if text_fallback and not _GeminiThrottle.is_circuit_open():
        if logger:
            logger.warning(f"PDF Vision 全部失敗，退回純文字摘要（Gemini）：{stock_name}")
        return gemini_summarize(text_fallback, stock_name, api_key, model,
                                max_bullets, logger, fallback_models, peers)

    # ── 策略 4：熔斷 fallback（PyMuPDF 文字 + 主引擎）───────────────────────
    _fb_text = text_fallback
    if not _fb_text and pdf_bytes:
        _fb_text = _pdf_to_text(pdf_bytes, logger)
    if _fb_text and engine_fallback_cfg:
        _fb_eng = engine_fallback_cfg.get("engine", "").lower()
        _fb_key = engine_fallback_cfg.get("api_key", "")
        _fb_model = engine_fallback_cfg.get("model", "")
        _fb_url = engine_fallback_cfg.get("base_url", "")
        if _fb_eng and _fb_key and _fb_model:
            if logger:
                logger.info(f"🔄 Gemini 不可用，改用 {_fb_eng} 純文字摘要：{stock_name}")
            return _compat_summarize(
                _fb_text, stock_name, _fb_key, _fb_model,
                max_bullets, logger, base_url=_fb_url, engine_name=_fb_eng,
                peers=peers)
    elif _fb_text:
        if logger:
            logger.warning(f"Gemini 不可用且無 fallback 引擎，退回 TextRank：{stock_name}")
        return {"bullets": summarize_text(_fb_text, max_bullets=max_bullets), "chart": {}}
    return {"bullets": [], "chart": {}}


# ── 統一趨勢分析解析器（所有 LLM 引擎共用）──────────────────────────────────

# 多股模式 header keywords
_TREND_HEADERS_MULTI = [
    ("產業共同訊號", "signals"),
    ("市場格局", "competition"), ("競爭態勢", "competition"), ("競爭格局", "competition"),
    ("供應鏈", "supply_chain"),
    ("風險矩陣", "risks"), ("潛在風險", "risks"),
    ("投資洞見", "highlights"), ("投資亮點", "highlights"), ("前瞻布局", "highlights"),
    ("催化劑", "catalysts"),
]

# 單股深度模式 header keywords
_TREND_HEADERS_SINGLE = [
    ("獲利品質", "signals"),
    ("管理層態度", "competition"), ("管理層", "competition"),
    ("業績表現", "supply_chain"),
    ("景氣位置", "risks"),
    ("投資論點", "highlights"), ("倉位", "highlights"),
    ("催化劑", "catalysts"),
]


def _parse_trend_sections(raw: str, mode: str = "multi") -> dict:
    """
    從 LLM 產出的原始文字解析出結構化趨勢區塊。

    支援兩種格式：
    1. 每行一個 bullet，header 為獨立行（標準格式）
    2. 每行都帶 【header】 前綴（LLM 常見行為）

    回傳 dict: {signals, competition, supply_chain, risks, highlights, catalysts, raw, mode?}
    """
    import re as _re

    headers = _TREND_HEADERS_SINGLE if mode == "single_stock" else _TREND_HEADERS_MULTI
    keys = ["signals", "competition", "supply_chain", "risks", "highlights", "catalysts"]
    result = {k: [] for k in keys}

    current_key = None
    for ln in raw.splitlines():
        ln = ln.strip()
        if not ln:
            continue

        matched_key = None

        # 優先精確匹配 【xxx】 bracket header（避免內文誤匹配）
        bracket = _re.search(r'【([^】]+)】', ln)
        if bracket:
            header_text = bracket.group(1)
            for kw, key in headers:
                if kw in header_text:
                    matched_key = key
                    break

        # 若無 bracket，退回模糊匹配（相容 header 不帶括號的格式）
        if not matched_key:
            for kw, key in headers:
                if kw in ln and (ln.startswith("•") or ln.startswith("-") or ln.startswith("*")
                                 or ln.startswith(kw) or ln[0].isdigit()):
                    matched_key = key
                    break

        if matched_key:
            current_key = matched_key
            # 同一行含 header + 內容 → 去掉 header 前綴，取冒號後文字
            content = _re.sub(r'^[•\-*\s]*\d*\.?\s*【[^】]*】[：:]?\s*', '', ln).strip()
            # 也去掉無 bracket 的 header 前綴，如 "1. 產業共同訊號："
            content = _re.sub(r'^\d+\.\s*\S+[：:]\s*', '', content).strip()
            if content and current_key:
                result[current_key].append(content)
        elif current_key and (ln.startswith("•") or ln.startswith("-") or ln.startswith("*")):
            result[current_key].append(ln.lstrip("•-*").strip())
        elif current_key and ln and not ln[0].isdigit():
            # 續行文字（非新 section header）
            result[current_key].append(ln)

    return result


# ── 統一 Prompt 建構器（所有 LLM 引擎共用）──────────────────────────────────

def _build_summarize_prompt(stock_name: str, text: str, peers: list = None,
                            max_bullets: int = 7, fin_context: str = "") -> str:
    peers_str = ' / '.join(peers) if peers else ''
    fin_block = f"\n\n{fin_context}\n" if fin_context else ""
    return (
        f"你是一位台灣券商的資深產業研究員（buy-side analyst），具備 15 年以上半導體、電子供應鏈研究經驗。\n"
        f"**所有輸出請使用繁體中文**，即使原始資料為英文亦然。\n"
        f"請以研究員的專業視角，針對以下「{stock_name}」的法說會/財報/新聞資料（可能包含從簡報 PDF 提取的文字）進行深度解讀。\n\n"
        f"要求：\n"
        f"1. **數據洞察**：不要只複述數據，要分析背後的營運意義（例如：毛利率提升是因為產品組合改善、漲價，還是規模經濟？）。\n"
        f"2. **產品結構**：明確量化各產品線/製程節點的營收佔比 %、YoY mix shift 變化；哪些高毛利產品（如 AI/先進製程）佔比提升，對毛利率的具體貢獻（pp）。\n"
        f"3. **營運指標**：精準捕捉產能利用率（稼動率）、ASP 趨勢、庫存去化進度、以及資本支出（CAPEX）背後代表的擴產決心。\n"
        f"4. **Guidance 達成追蹤**：若資料中提及上期 Guidance，請比對本期實際，每項嚴格使用格式：「前期 guidance NT$X（或 %）→ 本期實際 NT$Y（或 %）→ ✅超越 / ⚠️未達 / ✔️符合」；若有多項 Guidance（如營收/毛利率/EPS），請逐一分行列出。\n"
        f"   **全年度指引進度**（季度報告必填）：若資料揭露全年目標，請計算「全年目標 NT$X → 截至本季累計 NT$Y（完成率 Z%）→ 若要達標，剩餘季度需 NT$W → [達標可行 / 偏緊需加速 / 艱難需修正]」。若資料未揭露全年目標，略去此項。\n"
        f"5. **同業比較**：{ ('台股同類族群（優先對比）：' + peers_str + '。') if peers_str else '' }"
        f"請從文本中提取所有提及的同業/競爭對手公司名稱，即使只是簡短提及也要列出。"
        f"若文本完全未提及任何同業，可根據該公司所處產業鏈位置，列出 2-3 家台股上市櫃的主要競爭同業（須標註『（產業常見競爭者）』），"
        f"但不得虛構不存在的公司。\n"
        f"   量化毛利率差距、技術節點落差、ASP 差距，評估本公司在供應鏈中的議價地位。若文字無相關數據，簡述定性差異即可。\n"
        f"6. **主要客戶**：\n"
        f"   (a) 第一優先：直接提取文字中明確揭露的客戶名稱及佔比 %。\n"
        f"   (b) 若無具名客戶：改從文字所描述的產品線/終端市場分佈推估客戶結構，格式如「HPC/AI 應用約 XX%、消費性電子約 XX%、汽車電子約 XX%（依產品線比例推估）」。\n"
        f"   (c) 嚴禁虛構或猜測任何具體公司名稱；若連終端市場資訊也不足，輸出「（公司未揭露客戶資訊）」。\n"
        f"7. **財務解析**：提取「最近三年」或「最近三季」的關鍵財務趨勢（營收、EPS、毛利、營益率），並以「【財務解析】」標籤開頭輸出。這部分資料可能散落在 PDF 轉換後的碎片文字中，請細心彙整。\n"
        f"8. **催化劑時程**：列出未來 1~2 季具體可觀察事件（法說日期、新客戶量產時間點、重大技術里程碑、政策決議等）及預期影響方向。\n\n"
        f"輸出 {max_bullets + 8} 條分析要點（8 個標籤各至少 1 條），每條 50-120 字，以「•」開頭，**每條佔獨立一行**。\n"
        f"格式要求：依序以下列標籤分類，標籤獨立一行：【關鍵數據】、【產品結構】、【財務解析】、【主要客戶】、【同業比較】、【分析解讀】、【風險/關注點】、【催化劑時程】。\n"
        f"輸出範例格式（請嚴格照此格式）：\n"
        f"【關鍵數據】\n"
        f"• 第一條分析要點...\n"
        f"【產品結構】\n"
        f"• 各產品線佔比及 mix shift...\n"
        f"【財務解析】\n"
        f"• 財務趨勢分析...\n"
        f"【主要客戶】\n"
        f"• 前三大客戶或終端市場分佈...\n"
        f"【同業比較】\n"
        f"• 台股族群競爭對比...\n"
        f"【分析解讀】\n"
        f"• 深度解讀...\n"
        f"【風險/關注點】\n"
        f"• 風險說明...\n"
        f"【催化劑時程】\n"
        f"• 未來可觀察事件...\n"
        f"處理提示：\n"
        f"- **嚴禁贅字**：不要輸出「好的」、「身為研究員」、「我將進行解讀」等開場白，直接從第一條分析開始。\n"
        f"- **標籤格式**：分類標籤請嚴格遵守 `【標籤名稱】` 格式，**不要**加粗（如不要寫成 `**【標籤】**`）。\n"
        f"- **雜訊處理**：提供的文字若包含 PDF 提取片段，請忽略分頁符號或頁碼雜訊，專注於具體數據與論述。\n"
        f"- **資料不足**：若某標籤在文本中找不到直接數據，請仍嘗試根據已有資訊做合理推論或定性分析（標註『（推論）』）。僅在完全無法推論時才輸出「（資料不足）」，但不可省略標籤本身。\n"
        f"- **每個標籤至少一條**：確保每個標籤底下至少有一條 bullet，即使是簡短的定性描述也比空白有價值。\n\n"
        f"❌ 絕對禁止輸出此類空泛句型（主題相關但資訊量為零，一律視為無效輸出）：\n"
        f"  • 「XXX 業務持續增長，顯示公司在 YYY 的布局和成長潛力。」← 重述事實，零資訊量\n"
        f"  • 「公司的 XXX 能力持續提升，帶動整體競爭力。」← 循環論證，無量化\n"
        f"  • 「公司持續推進 XXX 戰略，未來前景看好。」← 空洞結語，無具體根據\n"
        f"  • 「AI 相關業務的成長動能顯示公司在人工智慧領域的布局和成長潛力。」← 典型無效句\n"
        f"✅ 每條 bullet 必須包含以下至少一項具體資訊，否則省略該條：\n"
        f"  → 數字（%、億元、季度數值、YoY/QoQ 增減幅）\n"
        f"  → 技術名詞（N3E、CoWoS、DDR5、HBM3E、先進封裝製程等）\n"
        f"  → 比較基準（vs 上季、vs 同業、vs 法說 Guidance、vs 市場預期）\n"
        f"  → 具體事件（法說日期、客戶名稱、量產時間點、政策名稱）\n"
        f"若原始資料資訊不足以達到此標準，請在該標籤下輸出「（資訊不足，無可引用數據）」，寧缺勿濫。\n\n"
        f"{fin_block}"
        f"資料內容：\n{_smart_text_window(text)}"
    )


def _extract_search_keywords(bullets: list, stock_name: str = "") -> dict:
    """從 Pass 1 bullets 中提取產品名、競品名、技術關鍵字，供 Pass 2 搜尋使用。

    回傳::

        {"products": ["探針卡", "ATE", ...],
         "competitors": ["中華精測", "穎崴", ...],
         "tech_terms": ["5nm", "CoWoS", ...]}
    """
    products = []
    competitors = []
    tech_terms = []

    # ── 區段偵測 ──────────────────────────────────────────
    section = ""
    for b in bullets:
        b_stripped = b.strip()
        # 偵測標籤行
        if b_stripped.startswith("【"):
            _m = re.match(r'【(.+?)】', b_stripped)
            if _m:
                section = _m.group(1)
            continue

        # ── 從【同業比較】提取競品公司名 ──────────────────
        if section == "同業比較":
            # 策略 1（高精度）：找股票代碼 "(XXXX)" 然後回推前方公司名
            _non_name_chars = set("包括和與及等的在為有含如者是又而但之到被讓從以其")
            for _cm in re.finditer(
                    r'[\(（](\d{4})(?:\s?(?:TW|TT))?[\)）]', b_stripped):
                _prefix = b_stripped[:_cm.start()].rstrip()
                # 只取緊鄰代碼前的連續中文字元（遇到非中文即截斷）
                _suffix_m = re.search(r'([一-鿿]+)\s*$', _prefix)
                if not _suffix_m:
                    continue
                _cn_run = _suffix_m.group(1)
                if len(_cn_run) < 2:
                    continue
                # 嘗試順序：恰好 4 字時先試 4（如「中華精測」），
                # 否則先試 3（最常見），再 2、4
                if len(_cn_run) == 4:
                    _try_order = [4, 3, 2]
                elif len(_cn_run) <= 3:
                    _try_order = [len(_cn_run), 2] if len(_cn_run) > 2 else [2]
                else:
                    _try_order = [3, 2, 4]
                _cname = None
                for _try_len in _try_order:
                    if len(_cn_run) >= _try_len:
                        _candidate = _cn_run[-_try_len:]
                        # 首字不該是連接詞/介詞
                        if _candidate[0] not in _non_name_chars:
                            _cname = _candidate
                            break
                if not _cname:
                    _cname = _cn_run[-min(3, len(_cn_run)):]
                if (_cname and _cname != stock_name
                        and _cname not in competitors):
                    competitors.append(_cname)

            # （策略 2 移至迴圈結束後，使用正向最大匹配掃描所有區段）

        # ── 從【產品結構】【關鍵數據】【成長動能】提取產品線名 ──
        if section in ("產品結構", "關鍵數據", "成長動能", "分析解讀"):
            # 英文縮寫產品名 (2-12 字母，含數字)
            _eng = re.findall(r'\b[A-Z][A-Za-z0-9]{1,11}\b', b_stripped)
            _eng_noise = {
                "YoY", "QoQ", "EPS", "ASP", "CAGR", "PDF", "AI", "OR",
                "AND", "NOT", "NA", "NT", "Rev", "Revenue", "CEO", "CFO",
                "COO", "IPO", "ETF", "GDP", "CPI", "USD", "TWD", "EUR",
                "RSI", "KPI", "ROE", "ROA", "ROIC", "BPS", "DPS", "FCF",
                "EBITDA", "GAAP", "IFRS", "OTC", "TSE", "MOPS", "SEC",
                "TDCC", "TWSE", "HTML", "API",
            }
            for t in _eng:
                if t not in _eng_noise and t not in products:
                    products.append(t)
            # 中文產品名（含常見產品後綴詞），限縮至 2-4 字 + 後綴避免抓到整句
            _cn_prod = re.findall(
                r'[一-鿿]{2,4}(?:卡|板|器|機|模組|晶片|元件|設備|系統|平台|介面|感測|封裝|製程|方案|解決)',
                b_stripped)
            # 過濾含有非產品名特徵的片段
            _prod_noise_pat = re.compile(
                r'反映|公司|顯示|認為|帶動|分析|報告|觀察|預期|'
                r'說明|目前|未來|可能|包含|評估|趨勢|相關')
            # 首字為介詞/代詞/連接詞的不是產品名
            _prod_bad_start = set("其在是之於為有的從以到被讓又而但此由則因如若含包具經與和及或用使需能將應會")
            for p in _cn_prod:
                if (p not in products and p != stock_name
                        and not _prod_noise_pat.search(p)
                        and p[0] not in _prod_bad_start):
                    products.append(p)

        # ── 從所有區段提取技術關鍵字 ──────────────────
        # 製程節點 (3nm, 5nm, N3, N5, CoWoS, ...)
        _tech = re.findall(r'\b(?:\d+nm|N\d+[A-Z]?|CoWoS|InFO|SoIC|HBM\d?|DDR\d|LPDDR\d|PCIe\d|Wi-?Fi\s?\d|5G|mmWave)\b',
                           b_stripped, re.IGNORECASE)
        for t in _tech:
            t_upper = t.upper().replace(" ", "")
            if t_upper not in [x.upper().replace(" ", "") for x in tech_terms]:
                tech_terms.append(t)

    # ── 策略 1.5（顯式提及）：從 LLM 輸出的「競爭者包括X、Y」模式提取 ──
    if not competitors:
        _comp_pats = [
            r'(?:競爭者|同業|競品|對手|競爭對手|主要競爭)(?:包括|如|有|為|含|：|:)\s*(.{4,80})',
            r'(?:常見競爭者|產業.*?競爭者?)(?:包括|如|有|為|含|：|:)\s*(.{4,80})',
        ]
        _CJK_NAME = re.compile(r'[一-鿿]{2,5}')
        _NOT_NAME = set(
            "包括如有為含等的和與及或是在到被讓從以其之這那些該此另"
            "已就都也還卻則因由使過著每將會能可要並而但所了不")
        _TRAILING_VERB = set(
            "在的了是有和與及為對如做跟比被將會能已就都也還"
            "卻則因從以到由讓使過著於其之各某等憑藉靠向")
        _BAD_NAME_PAT = re.compile(
            r'^(這些|那些|其他|以及|包括|目前|未來|可能|相關|主要|'
            r'上述|前述|上游|下游|國內|國外|全球|整體|產業|市場|'
            r'技術|產品|公司|企業|競爭|同業|具有|擁有|屬於)')
        for b in bullets:
            if len(competitors) >= 5:
                break
            b_s = b.strip()
            for pat in _comp_pats:
                m = re.search(pat, b_s)
                if not m:
                    continue
                frag = m.group(1)
                for seg in re.split(r'[、，,;；。\s]+', frag):
                    seg = re.sub(r'\(.+?\)', '', seg).strip()
                    seg = re.sub(r'（.+?）', '', seg).strip()
                    seg = seg.rstrip("等其他")
                    if not seg or len(seg) < 2:
                        continue
                    cn = _CJK_NAME.search(seg)
                    if not cn:
                        continue
                    cname = cn.group()
                    # 清除尾隨動詞/介詞（「聯發科在部」→「聯發科」）
                    while len(cname) > 2 and cname[-1] in _TRAILING_VERB:
                        cname = cname[:-1]
                    if (cname == stock_name or cname in competitors
                            or cname[0] in _NOT_NAME
                            or _BAD_NAME_PAT.match(cname)
                            or len(cname) < 2):
                        continue
                    competitors.append(cname)
                    if len(competitors) >= 5:
                        break

    # ── 策略 2（全文掃描）：正向最大匹配 — Forward Maximum Matching ──────
    # 在 TWSE 全市場公司名字典中搜尋競品，按長度降序匹配避免子字串碰撞
    # （如 "中華精測" 優先匹配，不會額外抓到 "中華"）
    if not competitors and _TWSE_NAME_TO_CODE:
        # 按名稱長度降序排列（最長優先匹配）
        _sorted_names = sorted(
            ((n, c) for n, c in _TWSE_NAME_TO_CODE.items()
             if n != stock_name and len(n) >= 2),
            key=lambda x: len(x[0]), reverse=True
        )
        # 重新掃描所有 bullets（不限同業比較段落）
        _fmm_section = ""
        for b in bullets:
            b_s = b.strip()
            if b_s.startswith("【"):
                _m = re.match(r'【(.+?)】', b_s)
                if _m:
                    _fmm_section = _m.group(1)
                continue
            b_clean = re.sub(r'【[^】]+】', '', b_s).strip()
            if not b_clean:
                continue
            _matched_spans = []  # 每條 bullet 獨立的已匹配區間
            for known_name, known_code in _sorted_names:
                if known_name in competitors:
                    continue
                # 2 字名僅在同業/競爭相關段落匹配（降低假陽性）
                if len(known_name) == 2 and _fmm_section not in (
                        "同業比較", "產業定位", "競爭優勢", "分析解讀"):
                    continue
                _pos = b_clean.find(known_name)
                if _pos == -1:
                    continue
                _end = _pos + len(known_name)
                # CJK 邊界檢查：短名（≤3字）嵌在更長中文詞彙中時跳過
                # 例："慧榮科技" 中的 "榮科" 不應被匹配
                if len(known_name) <= 3:
                    _CJK_BOUND = set(
                        "的了是有和與及為在對如含括等做跟比較被將會能已就"
                        "都也還卻則因從以到由讓使過著之其此該另各某每")
                    _b_before = b_clean[_pos - 1] if _pos > 0 else ""
                    _b_after = b_clean[_end] if _end < len(b_clean) else ""
                    _before_is_content_cjk = (
                        _b_before and '一' <= _b_before <= '鿿'
                        and _b_before not in _CJK_BOUND)
                    _after_is_content_cjk = (
                        _b_after and '一' <= _b_after <= '鿿'
                        and _b_after not in _CJK_BOUND)
                    if _before_is_content_cjk and _after_is_content_cjk:
                        continue
                # 正向最大匹配：檢查此位置是否已被更長名稱覆蓋
                _overlapped = any(
                    s <= _pos < e or s < _end <= e
                    for s, e in _matched_spans
                )
                if _overlapped:
                    continue
                # 有效匹配
                competitors.append(known_name)
                _matched_spans.append((_pos, _end))
                if len(competitors) >= 5:
                    break
            if len(competitors) >= 5:
                break

    return {
        "products": products[:5],
        "competitors": competitors[:5],
        "tech_terms": tech_terms[:5],
    }


def _fetch_web_context_for_deep_analysis(
    stock_name: str,
    stock_code: str,
    cfg: dict,
    requests_mod,
    feedparser_mod,
    lxml_html_mod,
    Document_cls,
    logger=None,
    max_total_chars: int = 8000,
    max_articles: int = 3,
    keywords: dict = None,
) -> str:
    """
    搜尋公司的產品技術/優劣勢/產業地位相關文章，回傳格式化的網路搜尋補充資訊。
    失敗時回傳空字串（不影響深度分析流程）。
    """
    try:
        # ── 3a. 查快取 ──────────────────────────────────────────────────
        date_str = datetime.now().strftime("%Y-%m-%d")
        _wc_ck = _cache_key("web_ctx_deep", stock_code, date_str)
        _wc_cached = _cache_get(_wc_ck, max_age_hours=6)
        if _wc_cached is not None:
            cached_ctx = _wc_cached.get("web_context", "")
            if cached_ctx:
                if logger:
                    logger.info(f"💾 深度分析網路搜尋（快取）：{stock_name}")
                return cached_ctx

        # ── 3b. 建構搜尋查詢（基礎 + 動態關鍵字）────────────────
        kw = keywords or {}
        base_queries = [
            f'"{stock_name}" OR "{stock_code}" 產品 技術 規格 競爭',
            f'{stock_code} 法說 分析 展望 目標價',
        ]
        dynamic_queries = []
        # 從 Pass 1 關鍵字生成針對性查詢
        if kw.get("products"):
            _prod_str = " ".join(kw["products"][:3])
            dynamic_queries.append(
                f'"{stock_name}" {_prod_str} 規格 市佔')
            # 產品應用前景 & 技術深度（主力產品剖析用）
            _main_prod = kw["products"][0]
            dynamic_queries.append(
                f'"{stock_name}" {_main_prod} 應用 技術 趨勢 前景 差異化')
        if kw.get("competitors"):
            _comp = kw["competitors"][0]
            dynamic_queries.append(
                f'"{stock_name}" "{_comp}" 比較 營收 毛利率 技術')
            # 產品規格對比（若同時有產品名和競品名）
            if kw.get("products"):
                dynamic_queries.append(
                    f'"{_comp}" {kw["products"][0]} 規格 性能 比較')
        if kw.get("tech_terms"):
            _tech_str = " ".join(kw["tech_terms"][:2])
            dynamic_queries.append(
                f'{stock_code} {_tech_str} 趨勢 展望')
        # 若無動態查詢，補回原有固定查詢
        if not dynamic_queries:
            dynamic_queries = [
                f'"{stock_name}" OR "{stock_code}" 競爭 優勢 劣勢 市佔',
                f'"{stock_name}" OR "{stock_code}" 產業地位 排名 產業鏈',
            ]
        queries = base_queries + dynamic_queries[:4]
        if logger and kw and any(kw.values()):
            logger.info(f"🔍 Smart Search 關鍵字：products={kw.get('products', [])[:3]}, "
                        f"competitors={kw.get('competitors', [])[:2]}, "
                        f"tech={kw.get('tech_terms', [])[:2]}")
        lang = cfg.get("lang", "zh")
        verify = cfg.get("verify_ssl", False)
        timeout = cfg.get("timeout_sec", 15)
        excluded = cfg.get("sources", {}).get("excluded_domains", []) or []
        preferred = cfg.get("sources", {}).get("preferred_domains", []) or []
        fin_whitelist = cfg.get("sources", {}).get("financial_media_whitelist", [])
        fin_media_only = bool(cfg.get("sources", {}).get("financial_media_only", True))

        # ── 3c. 收集 & 去重 RSS 條目 ──────────────────────────────────
        all_entries = []
        seen_urls = set()
        for q in queries:
            try:
                rss_url = google_news_rss_url(q, lang)
                fp = _parse_feed(rss_url, requests_mod, feedparser_mod, verify, timeout)
                for e in getattr(fp, "entries", []):
                    link = getattr(e, "link", "") or ""
                    orig = getattr(e, "feedburner_origlink", None)
                    if not orig:
                        for lnk in getattr(e, "links", []):
                            href = lnk.get("href")
                            if href:
                                orig = href
                                break
                    real_url = (orig or link).strip()
                    if not real_url or real_url in seen_urls:
                        continue
                    if _is_excluded(real_url, excluded):
                        continue
                    seen_urls.add(real_url)
                    # 來源名
                    source_name = None
                    src = getattr(e, "source", None)
                    if isinstance(src, dict):
                        source_name = src.get("title")
                    if not source_name:
                        source_name = _source_name(real_url, "Google News")
                    # 日期
                    if getattr(e, "published_parsed", None):
                        dt = datetime(*e.published_parsed[:6])
                    elif getattr(e, "updated_parsed", None):
                        dt = datetime(*e.updated_parsed[:6])
                    else:
                        dt = datetime.now()
                    # snippet
                    raw_snippet = getattr(e, "summary", "") or getattr(e, "description", "")
                    clean_snippet = re.sub(r"<[^>]+>", " ", raw_snippet)
                    clean_snippet = re.sub(r"\s+", " ", clean_snippet).strip()

                    all_entries.append({
                        "date": dt.strftime("%Y-%m-%d"),
                        "title": getattr(e, "title", ""),
                        "url": real_url,
                        "source_name": source_name,
                        "snippet": clean_snippet,
                    })
            except Exception as _qe:
                if logger:
                    logger.debug(f"深度分析網路查詢失敗（跳過）：{q[:30]}... {_qe}")
                continue

        if not all_entries:
            return ""

        # 財經媒體過濾
        if fin_media_only:
            _wl = fin_whitelist or preferred
            if _wl:
                filtered = [it for it in all_entries
                            if any(d in _host(it.get("url", "")) for d in _wl)]
                if filtered:
                    all_entries = filtered

        # 按 preferred_domains 排序
        if preferred:
            def _pref_rank(u):
                h = _host(u)
                for i, dom in enumerate(preferred):
                    if dom in h:
                        return i
                return 999
            all_entries.sort(key=lambda it: _pref_rank(it["url"]))

        # 截取前 max_articles * 3 條（增大候選池）
        all_entries = all_entries[: max_articles * 3]

        # ── 3d. 擷取文章全文（前 N 篇）──────────────────────────────
        per_article_chars = max_total_chars // max(max_articles, 1)
        parts = []
        for idx, entry in enumerate(all_entries):
            text_content = ""
            if idx < max_articles:
                try:
                    text_content, _ = fetch_and_extract_text(
                        entry["url"], requests_mod, lxml_html_mod, Document_cls,
                        timeout=timeout, verify=verify, logger=logger)
                    if text_content:
                        text_content = text_content[:per_article_chars]
                except Exception:
                    text_content = ""
            # 退回 snippet
            if not text_content:
                text_content = entry.get("snippet", "")[:500]
            if not text_content:
                continue

            parts.append(
                f"來源 {idx+1}: {entry['source_name']} ({entry['date']})\n"
                f"標題: {entry['title']}\n"
                f"內容摘要: {text_content}"
            )

        if not parts:
            return ""

        # ── 3e. 格式化輸出 ─────────────────────────────────────────
        result = (
            "[網路搜尋補充資訊]\n"
            + "\n---\n".join(parts)
            + "\n---\n（以上為近期網路搜尋資料，供分析參考）"
        )
        # 最終截斷保護
        if len(result) > max_total_chars + 200:
            result = result[:max_total_chars] + "\n...(已截斷)"

        # ── 3f. 寫入快取 ──────────────────────────────────────────
        _cache_set(_wc_ck, {"web_context": result}, "web_ctx_deep")
        return result

    except Exception as _ex:
        if logger:
            logger.warning(f"⚠ _fetch_web_context_for_deep_analysis 整體失敗：{_ex}")
        return ""


def _build_deep_analysis_prompt(stock_name: str, bullets_text: str,
                                fin_context: str = "", peers: list = None,
                                max_bullets: int = 5,
                                web_context: str = "",
                                has_source_docs: bool = False,
                                valuation_context: str = "") -> str:
    """Pass 2 prompt：基於 Pass 1 摘要 + 網路搜尋 + LLM 產業知識，產出深度競爭/產業研究。"""
    peers_str = ' / '.join(peers) if peers else ''
    fin_block = f"\n\n{fin_context}\n" if fin_context else ""
    val_block = ""
    if valuation_context:
        val_block = f"\n📊 當前估值數據：{valuation_context}\n"
    web_block = ""
    if web_context:
        web_block = (
            f"\n\n以下是來自近期網路搜尋的補充資訊（產品技術/競爭力/產業地位相關）：\n"
            f"---\n{web_context}\n---\n"
        )
    # 產品技術/優劣勢分析引導（有網路搜尋時啟用）
    web_guide = ""
    if web_context:
        web_guide = (
            f"\n📌 網路搜尋資料分析指引：\n"
            f"- 產品技術特點：從搜尋資料中提取具體的技術參數、製程節點、產品規格差異。\n"
            f"- 競爭優劣勢：引用搜尋資料中的競品比較、技術差距、客戶評價。\n"
            f"- 產業地位佐證：引用搜尋資料中的市佔數據、排名、產業鏈分析。\n"
            f"- 避免泛泛而談，盡量引用搜尋資料中的具體數據和事實。\n\n"
        )

    return (
        f"你是一位頂級買方投研機構的產業首席分析師（Chief Industry Analyst），"
        f"正在為「{stock_name}」撰寫一份產業深度研究報告的核心章節。\n\n"
        f"**所有輸出請使用繁體中文。**\n\n"
        f"以下是從法說會/財報/新聞中提取的事實摘要：\n"
        f"---\n{bullets_text}\n---\n"
        f"{fin_block}\n"
        f"{'台股同業：' + peers_str + '。' if peers_str else ''}\n"
        f"{web_block}\n"
        + (f"\n📎 本次分析附有公司法說會/投資人會議簡報 PDF 原始檔案，"
           f"請仔細閱讀 PDF 中的圖表、數據表格和管理層簡報內容，"
           f"從中提取具體的財務數據、產品規格、技術路線圖和策略方向。\n\n" if has_source_docs else "") +
        f"請基於上述事實摘要{'與網路搜尋補充資訊' if web_context else ''}"
        f"{'及附件 PDF 原始文件' if has_source_docs else ''}，"
        f"結合你的產業知識與公開資訊，產出以下 6 個深度研究區塊。\n\n"
        f"{val_block}"
        f"⚠️ 重要規則：\n"
        f"- 來自上方摘要的事實請直接引用，不需標註。\n"
        + (f"- 來自「網路搜尋補充資訊」的內容，請標註「（網路資訊）」並盡量引述來源媒體名。\n" if web_context else "") +
        f"- 你根據產業知識推論的內容，請標註「（產業知識）」。\n"
        f"- 市場規模/佔有率等數字若為推估，請標註「（推估）」並說明推估依據。\n"
        f"- 嚴禁捏造具體數字（如市佔率 XX%）卻不標註為推估。\n"
        f"- 若資訊不足以判斷，請明確寫出「無法判斷」而非憑空推測。\n\n"
        f"{web_guide}"
        f"輸出 {max_bullets * 7} 條分析要點（7 個標籤各 {max_bullets} 條），"
        f"每條 60-150 字，以「•」開頭，每條佔獨立一行。\n"
        f"格式要求：依序以下列標籤分類，標籤獨立一行：\n"
        f"【競爭優勢】、【產業定位】、【主力產品剖析】、【成長動能】、【策略評估】、【估值與風險】、【關鍵矛盾與待驗證】。\n\n"
        f"各標籤內容指引：\n"
        f"1. 【競爭優勢】：技術護城河（製程/IP/專利）、定價權分析、客戶轉換成本、"
        f"品牌/規模效應、供應鏈整合度。明確區分「暫時性優勢」與「結構性優勢」。\n"
        f"2. 【產業定位】：在產業價值鏈中的位置（上游/中游/下游）、"
        f"TAM/SAM 市場規模估計與公司滲透程度、產業成熟度判斷、"
        f"同業競爭排名與市佔分析。\n"
        f"3. 【主力產品剖析】：公司核心產品線（營收佔比前 2-3 大）的深度分析——"
        f"(a) 技術層次：產品所採用的核心技術/製程/架構，與同業主力產品的技術代差（領先/落後幾代）；"
        f"(b) 應用場景與前景：主力產品的終端應用市場及其成長性（TAM/CAGR），"
        f"例如 AI 訓練/推論、車用電子、5G 基建等；"
        f"(c) 競爭差異化：vs 主要對手的同類產品，在規格/性能/價格/良率/交期上的具體優劣勢；"
        f"(d) 生命週期與迭代：現有主力產品所處階段（成長期/成熟期/衰退期），"
        f"下一代產品時程與預期改善幅度；"
        f"(e) 設計贏單追蹤：已知的重要客戶導入（design-in）進度，"
        f"預估量產時程與潛在營收貢獻規模；"
        f"(f) 技術差異化 KPI：vs 最接近競品的關鍵量化指標"
        f"（如 PPA — 功耗×性能×面積、良率差距、認證等級、channel count 等），"
        f"明確標示「領先 / 持平 / 落後」及幅度估計。\n"
        f"4. 【成長動能】：長期結構性成長驅動力（非短期季度波動）、"
        f"新市場/新應用拓展機會、產能/技術 Roadmap、"
        f"可量化的成長邏輯（例如：AI 伺服器 CAGR → 對該公司的營收貢獻路徑）。\n"
        f"5. 【策略評估】：管理層策略方向評估、併購/結盟可能性、"
        f"研發投資方向是否對齊產業趨勢、地理多元化佈局、"
        f"與同業策略差異化程度。\n"
        f"6. 【估值與風險】：{'基於提供的估值數據（' + valuation_context + '），' if valuation_context else ''}"
        f"評估當前估值水位——Trailing PE vs 最近一季年化 PE 的差異原因分析、"
        f"{'與同業估值比較（高估/低估的合理性判斷）、' if '同業估值比較' in valuation_context else 'PE/PB 與歷史及同業比較、'}"
        f"主要下行風險量化（例如：若最大客戶訂單延遲一季，營收衝擊預估）、"
        f"Bull/Base/Bear 三情境對股價的影響邏輯。\n"
        f"7. 【關鍵矛盾與待驗證】：法說宣稱 vs 實際數據的矛盾點、"
        f"管理層 guidance 歷史達成率評估、市場共識可能的盲點、"
        f"未來 1-2 季需追蹤的關鍵驗證指標（KPI check-list）。\n\n"
        f"輸出範例格式（請嚴格照此格式）：\n"
        f"【競爭優勢】\n"
        f"• 具體分析要點...\n"
        f"【產業定位】\n"
        f"• 具體分析要點...\n"
        f"【主力產品剖析】\n"
        f"• 具體分析要點...\n"
        f"【成長動能】\n"
        f"• 具體分析要點...\n"
        f"【策略評估】\n"
        f"• 具體分析要點...\n"
        f"【估值與風險】\n"
        f"• 具體分析要點...\n"
        f"【關鍵矛盾與待驗證】\n"
        f"• 具體分析要點...\n\n"
        f"❌ 錯誤範例（禁止出現）：\n"
        f"• 公司的市佔率排名顯示公司在產業中的地位。← 空泛，缺少具體排名或數據\n"
        f"• 公司的成長動能來自於產業的成長和公司的競爭優勢。← 循環論證，無具體資訊\n"
        f"• 公司產品具有技術優勢。← 缺少具體技術名稱、規格比較或量化指標\n\n"
        f"✅ 正確範例：\n"
        f"• 公司在全球 ASIC 設計服務市場排名約第三（推估），落後創意電子與 Broadcom，"
        f"但在 AI 訓練晶片領域市佔快速攀升至約 15%（推估）。\n"
        f"• 受惠 AI 伺服器 CAGR 預估 25-30%（產業知識），公司 N3 AI 加速器已進入量產，"
        f"2025 年營收貢獻預估達 40%（推估），為主要成長引擎。\n"
        f"• 【主力產品剖析】主力產品 A 採用 XX 製程/架構，針腳數達 YY 針（vs 對手 ZZ 針），"
        f"在 AA 應用場景效能提升約 30%（網路資訊），但 ASP 高出同業約 15-20%（推估），"
        f"客戶採用取決於良率與交期優勢。\n\n"
        f"處理提示：\n"
        f"- **嚴禁贅字**：不要輸出「好的」、「身為分析師」等開場白，直接從【競爭優勢】開始。\n"
        f"- **標籤格式**：分類標籤請嚴格遵守 `【標籤名稱】` 格式，**不要**加粗。\n"
        f"- **每個標籤至少一條**：確保每個標籤底下至少有一條 bullet。\n"
        f"- **禁止複製指令**：輸出必須是具體分析內容，不可將上方指引文字當作輸出"
        f"（例如「TAM/SAM 規模」「推估需標註」等字眼不得出現在你的分析中）。\n"
        f"- **具體性門檻**：每條 bullet 至少包含一個具體資訊"
        f"（數字/技術名詞/客戶名/產品名/比較對象），空泛描述不合格。\n"
    )


def _build_thesis_synthesis_prompt(
    stock_name: str, stock_code: str,
    pass1_bullets: str, deep_bullets: str,
    trend_summary: str = "", valuation_context: str = "",
    scorecard: dict = None
) -> str:
    """Pass 3 prompt：基於 Pass 1 + Pass 2 + 產業趨勢，合成投資論點。"""
    sc_text = ""
    if scorecard and scorecard.get("dimensions"):
        dims = scorecard["dimensions"]
        sc_text = (
            f"KPI 綜合評分：{scorecard.get('total', 'N/A')}/100\n"
            + "\n".join(
                f"  {d['label']}: {d['score']}/100 ({d.get('detail', '')})"
                for d in dims.values()
            )
        )

    return (
        f"你是一位管理 $5B AUM 的資深基金經理人（Portfolio Manager），"
        f"正在審閱研究團隊提交的「{stock_name}」（{stock_code}）研究報告，"
        f"需要做出最終投資判斷。\n\n"
        f"**所有輸出請使用繁體中文。**\n\n"
        f"== 法說/財報摘要 ==\n{pass1_bullets}\n\n"
        f"== 深度產業研究 ==\n{deep_bullets}\n\n"
        + (f"== 產業趨勢分析 ==\n{trend_summary}\n\n" if trend_summary else "")
        + (f"== 估值數據（含同業比較）==\n{valuation_context}\n"
           f"📌 估值分析提示：請比較 Trailing PE vs 最近一季年化 PE 的差異，"
           f"分析差異原因（盈餘改善/惡化趨勢），"
           f"並與同業估值做相對比較判斷高估/低估合理性。\n\n" if valuation_context else "")
        + (f"== KPI 評分卡 ==\n{sc_text}\n\n" if sc_text else "")
        + f"請基於以上所有資訊，產出以下 5 個合成分析區塊：\n\n"
        f"【投資論點】\n"
        f"• 用 2-3 條 bullet 說明：為何此公司值得/不值得持有？核心邏輯是什麼？\n"
        f"• 必須明確表態（看多/中性/看空），不可模棱兩可。\n"
        f"• 必須引用估值數據（Trailing PE / 年化PE / 同業PE）支撐論點。\n\n"
        f"【情境分析】\n"
        f"• Bull Case（樂觀情境）：觸發條件 + 預估影響（1 條，含具體數字）\n"
        f"• Base Case（基本情境）：最可能走勢 + 預期表現（1 條）\n"
        f"• Bear Case（悲觀情境）：下行風險 + 風險量化（1 條，含具體數字）\n"
        f"• 每個情境須引用具體估值倍數或 EPS 數據。\n\n"
        f"【關鍵追蹤指標】\n"
        f"• 列出 3-5 個未來 1-2 季最值得追蹤的 KPI，每個含觸發條件與對應動作\n"
        f"  （格式：「指標名：若 [條件]，則 [動作建議]」）\n"
        f"  範例：「Q3 毛利率：若 < 45%，下修 Base Case 營收預估 5-8%」\n\n"
        f"【矛盾與風險訊號】\n"
        f"• 檢查上述各來源資料之間是否存在邏輯矛盾或不一致\n"
        f"  （例如：管理層宣稱成長但法人持續賣超、毛利率指引樂觀但產業 ASP 下行、"
        f"最近一季 EPS 下滑但管理層指引樂觀）\n"
        f"• 列出 2-3 個最值得注意的風險訊號或矛盾點\n\n"
        f"【倉位建議】\n"
        f"• 基於當前估值（Trailing PE / 年化PE / 同業比較）與風險收益比，"
        f"給出倉位方向建議（加碼/持有/減碼/觀望），附簡短理由（1-2 條）。\n\n"
        f"格式：每個標籤獨立一行，內容以「•」開頭。\n"
        f"嚴禁贅字開場白，直接從【投資論點】開始。\n"
        f"每條 bullet 60-150 字，必須包含具體數字或條件，空泛論述不合格。\n"
    )


def _parse_summarize_response(raw: str, max_bullets: int = 7) -> list:
    """統一解析 LLM 摘要回應，回傳 bullet list。所有引擎共用。"""
    if not raw:
        return []
    raw = re.sub(r'\*\*?\s*(【.*?】)\s*\*?\*?', r'\1', raw)
    raw_lines = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.count('•') > 1:
            parts = re.split(r'(?=•)', line)
            raw_lines.extend(parts)
        else:
            raw_lines.append(line)
    lines = [ln.strip().lstrip("•·-*").strip() for ln in raw_lines if ln.strip()]
    filter_prefixes = (
        "好的", "以下是", "根據", "身為", "作為", "我將", "我會",
        "以上", "備註", "注意", "附註", "免責", "Disclaimer",
        "這份", "此份", "整體而言", "以研究員", "以專業",
    )
    bullets = [
        ln for ln in lines
        if (ln.startswith("【") or len(ln) > 8)
        and not any(ln.startswith(p) for p in filter_prefixes)
    ]
    return bullets[: max_bullets + 20]


def _format_industry_trend_for_thesis(trend: dict) -> str:
    """將 industry_trend 結構化資料格式化為 Pass 3 可用的文字摘要。"""
    if not trend:
        return ""
    parts = []
    for key, label in [
        ("signals", "關鍵趨勢信號"),
        ("risks", "產業風險"),
        ("catalysts", "催化劑"),
        ("supply_chain", "供應鏈動態"),
        ("competition", "競爭態勢"),
        ("highlights", "重點摘要"),
    ]:
        items = trend.get(key, [])
        if items:
            texts = []
            for it in items[:5]:
                if isinstance(it, str):
                    texts.append(it)
                elif isinstance(it, dict):
                    texts.append(it.get("text", str(it)))
            if texts:
                parts.append(f"▸ {label}：{'; '.join(texts)}")
    return "\n".join(parts) if parts else ""


def _call_thesis_llm(prompt: str, cfg: dict, s_cfg: dict, logger) -> str:
    """呼叫 LLM 執行 Pass 3 投資論點合成。

    引擎選擇：deep_analysis_engine 覆蓋 → 主引擎退回。
    整合原 Pass 3 分散在 scraping loop 中的引擎切換邏輯。
    """
    _da_engine = s_cfg.get("deep_analysis_engine", "auto").lower().strip()
    _da_model = s_cfg.get("deep_analysis_model", "").strip()
    _da_grounding = s_cfg.get("deep_analysis_use_grounding", True)
    _engine = s_cfg.get("engine", "textrank").lower()
    _actual = _da_engine if (_da_engine and _da_engine != "auto") else _engine

    _raw = None

    # ── Deep analysis 覆蓋引擎 ──────────────────────────────
    if _actual == "gemini":
        _gvk = s_cfg.get("gemini_vision_key", "").strip()
        _key = ""
        if _gvk and _gvk.startswith("AIza"):
            _key = _gvk
        else:
            _gd = cfg.get("profiles", {}).get("gemini_deep", {})
            _key = _gd.get("api_key", "").strip()
            if not _da_model:
                _da_model = _gd.get("model", "gemini-2.5-flash")
        if not _da_model:
            _da_model = "gemini-2.5-flash"
        if _key:
            _raw = _gemini_call(prompt, _key, _da_model,
                                s_cfg.get("fallback_models", []), logger,
                                temperature=0.4, max_tokens=16384,
                                use_grounding=bool(_da_grounding))
    elif _actual == "claude":
        _cp = cfg.get("profiles", {}).get("claude_reason", {})
        _ck = _cp.get("api_key", "").strip()
        _cm = _da_model or _cp.get("model", "claude-sonnet-4-5")
        if _ck and "REPLACE" not in _ck.upper():
            _raw = _claude_call(prompt, _ck, _cm, logger,
                                temperature=0.4, max_tokens=8192)
    elif _actual == "deepseek":
        _dp = cfg.get("profiles", {}).get("deepseek", {})
        _dk = _dp.get("api_key", "").strip()
        _dm = _da_model or _dp.get("model", "deepseek-v4-flash")
        _ds_url = _dp.get("base_url", "https://api.deepseek.com/v1")
        if _dk and "REPLACE" not in _dk.upper():
            _raw = _openai_compat_call(prompt, _ds_url, _dk, _dm, logger,
                                        temperature=0.4, max_tokens=8192,
                                        engine_name="DeepSeek")
    elif _actual == "groq":
        _gp = cfg.get("profiles", {}).get("groq_fast", {})
        _gk = _gp.get("api_key", "").strip()
        _gm = _da_model or _gp.get("model", "llama-3.3-70b-versatile")
        if _gk:
            time.sleep(5)
            _raw = _openai_compat_call(prompt, "https://api.groq.com/openai/v1",
                                        _gk, _gm, logger,
                                        temperature=0.4, max_tokens=8192,
                                        engine_name="Groq")

    # ── 退回主引擎 ──────────────────────────────────────────
    if not _raw:
        _mk = s_cfg.get("api_key", "")
        if _engine == "claude" and _mk:
            _raw = _claude_call(prompt, _mk, s_cfg.get("model", "claude-sonnet-4-5"),
                                logger, temperature=0.4, max_tokens=8192)
        elif _engine == "gemini" and _mk:
            _raw = _gemini_call(prompt, _mk, s_cfg.get("model", "gemini-2.5-flash"),
                                s_cfg.get("fallback_models", []), logger,
                                temperature=0.4, max_tokens=16384, use_grounding=True)
        elif _engine == "deepseek" and _mk:
            _raw = _openai_compat_call(
                prompt, s_cfg.get("base_url", "https://api.deepseek.com/v1"),
                _mk, s_cfg.get("model", "deepseek-v4-flash"), logger,
                temperature=0.4, max_tokens=8192, engine_name="DeepSeek")
        elif _engine == "groq" and _mk:
            time.sleep(5)
            _raw = _openai_compat_call(
                prompt, "https://api.groq.com/openai/v1",
                _mk, s_cfg.get("model", "llama-3.3-70b-versatile"), logger,
                temperature=0.4, max_tokens=8192, engine_name="Groq")
        elif _engine == "ollama":
            _raw = _openai_compat_call(
                prompt, s_cfg.get("ollama_base_url", "http://localhost:11434/v1"),
                _mk or "ollama", s_cfg.get("model", "qwen2.5:14b"), logger,
                temperature=0.4, max_tokens=8192,
                engine_name="Ollama", http_timeout=600)

    return _raw or ""


def _filter_deep_analysis_bullets(bullets: list, stock_name: str = "") -> list:
    """移除深度分析中回抄指令或空泛內容的 bullet。"""
    if not bullets:
        return bullets
    # 回抄指令偵測 pattern
    _echo_pats = re.compile(
        r'推估需標註|產業生命週期階段判斷|'
        r'的戰略方向和實施能力|'
        r'顯示公司的戰略方向|'
        r'^公司的.{2,8}來自於.{2,8}的.{2,8}和公司的.{2,8}[。]?$'
    )
    result = []
    for b in bullets:
        if b.startswith("【"):
            result.append(b)
            continue
        if _echo_pats.search(b):
            continue   # 丟棄回抄
        result.append(b)
    return result


# ════════════════════════════════════════════════════════════════════════
# Deep Research：多步驟深度研究管線
# Step 1: 研究規劃（LLM 產生研究問題 + 搜尋查詢）
# Step 2: 多輪針對性網路搜尋
# Step 3: 綜合分析（LLM 整合所有證據產出研究報告）
# ════════════════════════════════════════════════════════════════════════

def _build_research_plan_prompt(stock_name: str, stock_code: str,
                                bullets_text: str, fin_context: str = "",
                                peers: list = None,
                                n_questions: int = 8,
                                has_source_docs: bool = False) -> str:
    """Step 1 prompt：讓 Gemini 基於現有法說資料規劃研究方向和搜尋查詢。"""
    peers_str = ' / '.join(peers) if peers else ''
    fin_block = f"\n{fin_context}\n" if fin_context else ""
    return (
        f"你是一位頂級買方投研機構的研究主管（Head of Research），正在為你的團隊規劃「{stock_name}」（{stock_code}）的深度研究方向。\n\n"
        f"**任務**：根據以下法說會/財報事實摘要，找出需要進一步深入研究的知識缺口，"
        f"產出 {n_questions} 個具體的研究問題，每個問題附帶 2 組精準的網路搜尋查詢。\n\n"
        f"**現有法說/財報事實摘要**：\n---\n{bullets_text}\n---\n"
        f"{fin_block}\n"
        f"{'**已知同業**：' + peers_str + chr(10) if peers_str else ''}"
        f"{'（注意：已附有法說簡報 PDF 原始文件，請特別針對 PDF 中可見但摘要未涵蓋的內容設計研究問題）' + chr(10) if has_source_docs else ''}\n"
        f"**研究方向必須涵蓋以下 5 個維度**（每個維度至少 1 題）：\n"
        f"1. 【產品技術】：核心產品規格、技術路線圖、製程節點、專利/IP 佈局\n"
        f"2. 【產業與市場】：TAM/SAM 規模、產業鏈位置、市佔率、產業趨勢\n"
        f"3. 【競爭對手】：主要競爭者的營收/毛利率/技術對比、競爭優劣勢\n"
        f"4. 【成長展望】：新市場/新應用拓展、產能規劃、成長驅動力、分析師目標價\n"
        f"5. 【策略風險】：管理層策略、併購動態、地緣政治風險、客戶集中度\n\n"
        f"**輸出格式**：嚴格 JSON 陣列，不可包含任何非 JSON 文字（不要 markdown 代碼區塊標記）：\n"
        f'[{{"topic":"產品技術","question":"具體問題...","queries":["搜尋查詢1","搜尋查詢2"]}},\n'
        f' {{"topic":"競爭對手","question":"具體問題...","queries":["搜尋查詢1","搜尋查詢2"]}}]\n\n'
        f"**搜尋查詢設計規則**：\n"
        f"- 查詢必須包含公司名稱「{stock_name}」或代碼「{stock_code}」\n"
        f"- 使用繁體中文搜尋查詢（台股資訊以中文為主）\n"
        f"- 查詢要具體，避免過度泛化（例如用「{stock_name} N3 ASIC 客戶 量產」而非「{stock_name} 產品」）\n"
        f"- 對競爭對手查詢，直接使用競爭者公司名稱（若已知）\n"
        f"- 可加入「法說」「分析」「研究」「目標價」等關鍵字以提高搜尋品質\n\n"
        f"直接輸出 JSON 陣列，不要任何前言或解釋。"
    )


def _parse_research_plan(raw: str, logger=None) -> list:
    """解析 Step 1 LLM 回應為研究計劃結構 [{topic, question, queries: [str]}]。"""
    if not raw:
        return []
    # 嘗試 JSON 解析
    try:
        # 移除可能的 markdown 代碼區塊標記
        clean = raw.strip()
        if clean.startswith("```"):
            clean = re.sub(r'^```(?:json)?\s*', '', clean)
            clean = re.sub(r'\s*```\s*$', '', clean)
        plan = json.loads(clean)
        if isinstance(plan, list):
            valid = []
            for item in plan:
                if isinstance(item, dict) and "question" in item and "queries" in item:
                    valid.append({
                        "topic": item.get("topic", "其他"),
                        "question": item["question"],
                        "queries": item["queries"] if isinstance(item["queries"], list) else [str(item["queries"])],
                    })
            if valid:
                return valid
    except (json.JSONDecodeError, ValueError):
        pass

    # Fallback：逐行提取 JSON objects
    results = []
    for m in re.finditer(r'\{[^{}]+\}', raw):
        try:
            obj = json.loads(m.group())
            if "question" in obj and "queries" in obj:
                results.append({
                    "topic": obj.get("topic", "其他"),
                    "question": obj["question"],
                    "queries": obj["queries"] if isinstance(obj["queries"], list) else [str(obj["queries"])],
                })
        except (json.JSONDecodeError, ValueError):
            continue
    if logger and not results:
        logger.warning(f"⚠ 研究計劃解析失敗，raw={raw[:300]}")
    return results


def _fetch_web_for_research_plan(
    research_plan: list,
    stock_name: str,
    stock_code: str,
    cfg: dict,
    requests_mod,
    feedparser_mod,
    lxml_html_mod,
    Document_cls,
    logger=None,
    max_total_chars: int = 25000,
    max_articles: int = 8,
) -> dict:
    """
    Step 2：根據研究計劃的每個問題執行針對性網路搜尋。
    回傳 {topic: [{question, evidence_text}]} 結構。
    """
    if not research_plan:
        return {}

    verify = cfg.get("verify_ssl", False)
    timeout = cfg.get("timeout_sec", 15)
    excluded = cfg.get("sources", {}).get("excluded_domains", []) or []
    preferred = cfg.get("sources", {}).get("preferred_domains", []) or []
    fin_whitelist = cfg.get("sources", {}).get("financial_media_whitelist", [])
    lang = cfg.get("lang", "zh")

    # 收集所有查詢的 RSS 結果
    all_entries = []
    seen_urls = set()
    query_to_topic = {}  # query_idx → (topic, question)

    for qi, item in enumerate(research_plan):
        topic = item.get("topic", "其他")
        question = item.get("question", "")
        for q in item.get("queries", []):
            query_to_topic[len(all_entries)] = (topic, question)  # 記錄起始位置
            try:
                rss_url = google_news_rss_url(q, lang)
                fp = _parse_feed(rss_url, requests_mod, feedparser_mod, verify, timeout)
                for e in getattr(fp, "entries", []):
                    link = getattr(e, "link", "") or ""
                    orig = getattr(e, "feedburner_origlink", None)
                    if not orig:
                        for lnk in getattr(e, "links", []):
                            href = lnk.get("href")
                            if href:
                                orig = href
                                break
                    real_url = (orig or link).strip()
                    if not real_url or real_url in seen_urls:
                        continue
                    if _is_excluded(real_url, excluded):
                        continue
                    seen_urls.add(real_url)
                    source_name = None
                    src = getattr(e, "source", None)
                    if isinstance(src, dict):
                        source_name = src.get("title")
                    elif hasattr(src, "title"):
                        source_name = getattr(src, "title", None)
                    if not source_name:
                        try:
                            from urllib.parse import urlparse
                            source_name = urlparse(real_url).netloc.replace("www.", "")
                        except Exception:
                            source_name = "未知來源"
                    pub = getattr(e, "published", "") or ""
                    title_text = getattr(e, "title", "") or ""
                    snippet = ""
                    if hasattr(e, "summary"):
                        from html import unescape
                        snippet = re.sub(r'<[^>]+>', '', unescape(getattr(e, "summary", "")))[:300]

                    # 判斷是否為優先來源
                    is_preferred = any(d in real_url for d in preferred)
                    all_entries.append({
                        "url": real_url, "title": title_text, "date": pub[:16],
                        "source_name": source_name, "snippet": snippet,
                        "is_preferred": is_preferred,
                        "topic": topic, "question": question,
                    })
            except Exception:
                continue
            time.sleep(0.3)  # RSS 節流

    if not all_entries:
        return {}

    # 排序：優先來源置前
    all_entries.sort(key=lambda x: (0 if x["is_preferred"] else 1))

    # 每個 topic 限制文章數量，確保 5 個維度都有覆蓋
    topic_counts = {}
    per_topic_limit = max(2, max_articles // max(len(set(e["topic"] for e in all_entries)), 1))
    selected = []
    for entry in all_entries:
        t = entry["topic"]
        topic_counts.setdefault(t, 0)
        if topic_counts[t] < per_topic_limit:
            selected.append(entry)
            topic_counts[t] += 1
        if len(selected) >= max_articles * 3:  # 候選池
            break

    # Fetch 文章內容
    per_article_chars = max(1500, max_total_chars // max(len(selected), 1))
    evidence_by_topic = {}  # topic → [{question, source, text}]
    total_chars = 0

    for idx, entry in enumerate(selected):
        if total_chars >= max_total_chars:
            break
        if idx >= max_articles:
            break
        text_content = ""
        try:
            text_content, _ = fetch_and_extract_text(
                entry["url"], requests_mod, lxml_html_mod, Document_cls,
                timeout=timeout, verify=verify, logger=logger)
            if text_content:
                text_content = text_content[:per_article_chars]
        except Exception:
            text_content = ""
        if not text_content:
            text_content = entry.get("snippet", "")[:500]
        if not text_content:
            continue

        topic = entry["topic"]
        evidence_by_topic.setdefault(topic, [])
        evidence_by_topic[topic].append({
            "question": entry["question"],
            "source": f"{entry['source_name']} ({entry['date']})",
            "title": entry["title"],
            "text": text_content,
        })
        total_chars += len(text_content)

    if logger:
        n_topics = len(evidence_by_topic)
        n_articles = sum(len(v) for v in evidence_by_topic.values())
        logger.info(f"📚 Deep Research 搜尋完成：{n_topics} 維度、{n_articles} 篇文章、{total_chars} 字")

    return evidence_by_topic


def _build_deep_research_prompt(stock_name: str, stock_code: str,
                                bullets_text: str,
                                evidence_by_topic: dict,
                                fin_context: str = "",
                                peers: list = None,
                                max_bullets: int = 8,
                                has_source_docs: bool = False) -> str:
    """Step 3 prompt：整合所有研究證據 + 法說資料，產出 5 區塊深度研究報告。"""
    peers_str = ' / '.join(peers) if peers else ''
    fin_block = f"\n{fin_context}\n" if fin_context else ""

    # 組織研究證據
    evidence_block = ""
    if evidence_by_topic:
        parts = []
        for topic, evidences in evidence_by_topic.items():
            section_parts = [f"\n═══ 研究維度：{topic} ═══"]
            for ev in evidences:
                section_parts.append(
                    f"來源: {ev['source']}\n"
                    f"標題: {ev['title']}\n"
                    f"內容: {ev['text']}"
                )
            parts.append("\n---\n".join(section_parts))
        evidence_block = (
            f"\n\n以下是針對性網路研究收集的證據資料（按研究維度分類）：\n"
            + "\n\n".join(parts)
            + "\n\n（以上為多輪針對性搜尋的研究資料）\n"
        )

    return (
        f"你是一位頂級買方投研機構的產業首席分析師（Chief Industry Analyst），"
        f"正在為「{stock_name}」（{stock_code}）撰寫一份**完整的產業深度研究報告**。\n\n"
        f"**所有輸出請使用繁體中文。**\n\n"
        f"══════ 資料來源 ══════\n\n"
        f"【一、法說會/財報事實摘要】\n---\n{bullets_text}\n---\n"
        f"{fin_block}\n"
        f"{'【已知同業】：' + peers_str + chr(10) if peers_str else ''}"
        + (f"\n📎 本次分析附有公司法說會/投資人會議簡報 PDF 原始檔案，"
           f"請仔細閱讀 PDF 中的圖表、數據表格和管理層簡報內容，"
           f"從中提取具體的財務數據、產品規格、技術路線圖和策略方向。\n" if has_source_docs else "") +
        f"\n【二、針對性研究資料】{evidence_block}\n\n"
        f"══════ 輸出要求 ══════\n\n"
        f"請整合以上所有資料來源，結合你的產業知識，產出以下 **5 個研究區塊**。\n"
        f"這是一份正式的研究報告，品質要求：\n"
        f"- 每條 bullet 必須包含**具體數據或事實**（數字/公司名/產品名/技術名詞/時間點）\n"
        f"- 避免空泛描述，每條至少 80-180 字\n"
        f"- 競爭對手分析必須點名具體公司並做量化對比\n\n"
        f"⚠️ 來源標註規則：\n"
        f"- 來自法說/財報事實摘要的內容 → 不需標註\n"
        f"- 來自研究資料的內容 → 標註「（網路資訊：來源名）」\n"
        f"- 你根據產業知識推論的內容 → 標註「（產業知識）」\n"
        f"- 市場規模/佔有率等推估數字 → 標註「（推估）」並說明依據\n"
        f"- 嚴禁捏造具體數字卻不標註\n\n"
        f"輸出 {max_bullets * 5} 條分析要點（5 個標籤各 {max_bullets} 條），"
        f"每條 80-180 字，以「•」開頭，每條佔獨立一行。\n\n"
        f"格式要求：依序以下列標籤分類，標籤獨立一行：\n"
        f"**【產品技術深度】、【產業定位與市場】、【競爭對手研究】、【成長動能與展望】、【策略評估與風險】**\n\n"
        f"各標籤內容指引：\n"
        f"1. 【產品技術深度】：核心產品線規格與技術參數、製程節點演進路線圖（已量產/開發中/規劃中）、"
        f"IP/專利護城河、產品差異化特點、技術代際領先或落後程度。\n"
        f"2. 【產業定位與市場】：在產業價值鏈中的精確位置、TAM/SAM 市場規模估計（附來源）、"
        f"公司市佔率與排名變化趨勢、產業進入障礙、上下游議價能力。\n"
        f"3. 【競爭對手研究】：逐一列出 2-4 家主要競爭者，"
        f"針對每家做營收/毛利率/技術節點/客戶結構的量化對比，"
        f"明確指出公司相對各競爭者的優勢與劣勢。\n"
        f"4. 【成長動能與展望】：長期結構性成長驅動力（非短期季度波動）、"
        f"新市場/新應用拓展進度與時程、產能擴張計劃、"
        f"分析師共識預估與目標價區間（若有）。\n"
        f"5. 【策略評估與風險】：管理層近期重大策略決策評價、併購/結盟動態、"
        f"研發投入方向與產業趨勢對齊度、地緣政治風險、客戶集中度風險、"
        f"技術替代風險。\n\n"
        f"輸出範例格式（請嚴格照此格式）：\n"
        f"【產品技術深度】\n"
        f"• 具體分析要點...\n"
        f"【產業定位與市場】\n"
        f"• 具體分析要點...\n"
        f"【競爭對手研究】\n"
        f"• 具體分析要點...\n"
        f"【成長動能與展望】\n"
        f"• 具體分析要點...\n"
        f"【策略評估與風險】\n"
        f"• 具體分析要點...\n\n"
        f"處理提示：\n"
        f"- **嚴禁贅字**：不要輸出「好的」「身為分析師」等開場白，直接從【產品技術深度】開始。\n"
        f"- **標籤格式**：分類標籤請嚴格遵守 `【標籤名稱】` 格式，不要加粗。\n"
        f"- **禁止複製指令**：不可將上方指引文字當作輸出。\n"
        f"- **具體性門檻**：每條 bullet 至少包含一個具體資訊（數字/技術名詞/客戶名/產品名/比較對象）。\n"
        f"- **每個標籤至少 3 條**：確保研究報告的完整性。\n"
    )


def gemini_summarize(text: str, stock_name: str, api_key: str, model: str = "gemini-2.5-flash",
                     max_bullets: int = 7, logger=None, fallback_models: list = None,
                     peers: list = None, fin_context: str = "") -> list:
    """
    呼叫 Gemini API 對法說/財報文字進行摘要，回傳 bullet list。
    失敗時自動 fallback 到 TextRank。
    """
    if not text or not api_key:
        return summarize_text(text, max_bullets=max_bullets)

    prompt = _build_summarize_prompt(stock_name, text, peers, max_bullets, fin_context=fin_context)

    raw = _gemini_call(prompt, api_key, model, fallback_models, logger,
                       temperature=0.3, max_tokens=12288)
    if raw:
        bullets = _parse_summarize_response(raw, max_bullets)
        if bullets:
            # 嘗試額外萃取財務圖表 JSON（獨立呼叫，失敗不影響主流程）
            chart_data = _gemini_extract_chart(text, stock_name, api_key, model, fallback_models, logger)
            return {"bullets": bullets, "chart": chart_data}

    # fallback
    return {"bullets": summarize_text(text, max_bullets=max_bullets), "chart": {}}


def _normalize_chart_segments(data: dict, logger=None) -> dict:
    """
    驗證並補齊 chart segments：若所有 segment 佔比合計 < 85%，自動補上「其他」。
    若合計 > 105%，按比例縮放至 100%。若只有 1-2 個 segment 且合計 < 60%，視為資料不完整。
    """
    segs = data.get("segments")
    if not segs or not isinstance(segs, list):
        return data
    # 清除無效項目
    valid = [s for s in segs if isinstance(s, dict) and s.get("name") and s.get("pct") is not None]
    if not valid:
        return data
    total = sum(s["pct"] for s in valid if isinstance(s["pct"], (int, float)))
    if total < 0.1:
        return data
    # 合計太高 → 按比例縮放
    if total > 105:
        factor = 100.0 / total
        for s in valid:
            s["pct"] = round(s["pct"] * factor, 1)
        total = 100.0
        if logger:
            logger.debug(f"📊 segments 合計 {total:.0f}% > 105%，已按比例縮放至 100%")
    # 合計不足 → 補「其他」
    if total < 85:
        gap = round(100 - total, 1)
        valid.append({"name": "其他", "pct": gap})
        if logger:
            logger.debug(f"📊 segments 合計 {total:.0f}%，自動補上「其他」{gap}%")
    data["segments"] = valid
    return data


def _gemini_extract_chart(text: str, stock_name: str, api_key: str,
                           model: str, fallback_models: list, logger=None) -> dict:
    """
    用獨立 Gemini call 從法說/財報文字中提取結構化財務圖表數據。
    回傳 dict 格式：{"labels": [...], "revenue": [...], "gross_margin": [...], "eps": [...]}
    失敗時回傳空 dict。
    """
    if not text or not api_key:
        return {}

    chart_prompt = (
        f"從以下「{stock_name}」的財報/法說資料中提取財務時間序列數據。\n"
        f"請輸出**純 JSON**，不要有任何說明文字或 markdown code block。\n"
        f"格式如下（每個陣列長度相同，至少 3~6 個時間點）：\n"
        f'{{"labels":["2023Q2","2023Q3",...],"revenue":[868.5,901.2,...],'
        f'"gross_margin":[54.3,56.1,...],"operating_margin":[30.2,31.5,...],"eps":[8.45,10.2,...],'
        f'"segments":[{{"name":"DRAM","pct":38}},{{"name":"PMIC","pct":18}},{{"name":"Discrete","pct":14}},{{"name":"HV","pct":10}},{{"name":"IMC","pct":7}},{{"name":"Flash","pct":6}},{{"name":"其他","pct":7}}],'
        f'"end_markets":["半導體","汽車"],"named_peers":["同業A","同業B"],'
        f'"customers":"前三大客戶為..."}}\n\n'
        f"欄位規則：\n"
        f"- labels 格式：YYYY年 或 YYYYQn（如 2024Q3）\n"
        f"- revenue：新台幣十億元（NT$B），若資料是美元請換算（匯率約 30-32 台幣/美元）\n"
        f"- gross_margin：毛利率 % 數值（如 62.3，不加 % 符號）\n"
        f"- operating_margin：營業利益率 % 數值，找不到填 null\n"
        f"- eps：新台幣元；若某項數據不存在填 null\n"
        f"- 優先使用季度數據（最近 4~6 季），若無則用年度數據\n"
        f"- segments：⚠️ 必須提取文字中所有可辨識的業務線/產品線及營收佔比 %，佔比合計應接近 100%。若僅部分業務有明確佔比，請將剩餘部分歸類為「其他」。找不到填 []\n"
        f"- end_markets：終端應用市場清單（如半導體/汽車/光通訊），找不到填 []\n"
        f"- named_peers：文字中提及的競爭同業名稱，或該產業常見台股上市櫃競爭者（標註推論），找不到填 []\n"
        f"- customers：文字中揭露的客戶或終端市場分佈描述，找不到填 \"\"\n"
        f"- 若完全無任何數據，輸出 {{}}\n\n"
        f"資料內容：\n{text[:15000]}"
    )
    try:
        raw = _gemini_call(chart_prompt, api_key, model, fallback_models, logger,
                           temperature=0.1, max_tokens=4096)
        if not raw:
            return {}
        # 嘗試提取 JSON（有時 Gemini 會包 markdown code block）
        raw = raw.strip()
        # 移除可能的 ```json ... ``` 包裹
        raw = re.sub(r'^```(?:json)?\s*', '', raw)
        raw = re.sub(r'\s*```$', '', raw)
        raw = raw.strip()
        if not raw or raw == '{}':
            return {}
        data = json.loads(raw)
        # 基本驗證
        if isinstance(data, dict) and data.get("labels"):
            return _normalize_chart_segments(data, logger)
        return {}
    except Exception as e:
        if logger:
            logger.debug(f"圖表 JSON 萃取失敗（{stock_name}）：{e}")
        return {}


def _extract_single_stock_context(all_pages: list) -> tuple:
    """從單股 page dict 提取 _fin_ctx 和 _val_ctx 供趨勢分析使用。"""
    if not all_pages:
        return "", ""
    pg = all_pages[0]
    fin_ctx = ""
    pre_fin = pg.get("_pre_fin")
    if pre_fin:
        fin_ctx = _format_fin_context(pre_fin)
    val_ctx = pg.get("_val_ctx", "")
    return fin_ctx, val_ctx


def gemini_industry_trend(all_pages: list, api_key: str, model: str = "gemini-2.5-flash",
                          logger=None, fallback_models: list = None) -> dict:
    """
    彙整所有個股法說摘要，由 Gemini 產出跨個股的產業趨勢分析。
    回傳 dict：{"signals": list, "supply_chain": list, "risks": list, "highlights": list, "raw": str}
    """
    if not all_pages or not api_key:
        return {}
    if not api_key.startswith("AIza"):
        if logger:
            masked = api_key[:8] + "..." if len(api_key) > 8 else api_key
            logger.error(
                f"❌ gemini_industry_trend 收到非 Gemini key（'{masked}'）。"
                f"請確認 settings.yaml 的 gemini_vision_key 或 api_key 填入 AIza... 格式的 Gemini key。"
            )
        return {}

    # 組成彙整文字（結構化：帶分類標籤與來源）
    lines = []
    for pg in all_pages:
        code = pg.get("code", "")
        name = pg.get("name", "")
        for it in (pg.get("items") or [])[:2]:
            src   = it.get("source_name", "")
            idate = it.get("date", "")
            src_tag = f"{src} {idate}".strip()
            cur_sec = ""
            for b in (it.get("bullets") or [])[:10]:
                if not b:
                    continue
                tag_m = re.match(r'^【([^】]+)】\s*(.*)', b.strip())
                if tag_m:
                    cur_sec = tag_m.group(1)
                    rest = tag_m.group(2).strip()
                    if rest and len(rest) > 10:
                        lines.append(f"[{code} {name} | {src_tag} | {cur_sec}] {rest}")
                    continue
                if len(b) > 10:
                    sec_ctx = f" | {cur_sec}" if cur_sec else ""
                    lines.append(f"[{code} {name} | {src_tag}{sec_ctx}] {b.strip()}")

    if not lines:
        return {}

    combined = "\n".join(lines[:120])  # 最多 120 條 bullet
    num_companies = len({pg.get('code','') for pg in all_pages if pg.get('code','')})
    cross_note = (
        "若投組只有一家公司，跨公司比較欄請寫「本期投組僅含一家公司，無法進行跨公司比較」，其餘分析仍需照常輸出。"
    )

    prompt = (
        "你是一位台灣頂級投研機構的首席產業策略分析師。\n\n"
        "⚠️ 嚴格規則（違反即視為無效輸出）：\n"
        "1. 所有數字、公司名稱、事件描述，必須直接出自以下摘要的原始資料，禁止自行補充或捏造。\n"
        "2. 摘要格式為 [股票代號 公司名稱 | 資料來源 | 分類] 要點；其中「資料來源」（如富聯網、CMoney、MOPS）"
        "是媒體/資料庫標籤，不是公司，分析時請完全忽略來源名稱本身。\n"
        "3. 若摘要中沒有某項資訊，請誠實寫「摘要無此資訊」，不得推斷或填充。\n"
        f"4. {cross_note}\n\n"
        "以下是投資組合中各公司最新的法說/財報分析要點：\n\n"
        f"{combined}\n\n"
        "請進行深度的跨公司產業趨勢分析，用**繁體中文**輸出以下五個區塊：\n\n"
        "1. 【產業共同訊號】\n"
        "   - 辨識跨多家公司出現的共同趨勢（如 AI 需求、先進封裝、庫存循環位置），每條須引用摘要中的具體數字\n"
        "   - 判斷目前處於景氣循環的哪個階段（復甦/擴張/高峰/收縮）\n"
        "   - 比較各公司對需求前景的看法是否一致，若有分歧請特別標註\n\n"
        "2. 【市場格局與競爭態勢】\n"
        "   - 各子產業的市佔率變化與競爭格局（誰在擴張、誰在萎縮）\n"
        "   - 僅點名摘要中有實際提及的競爭對手\n"
        "   - 終端市場需求輪動：AI/HPC、消費電子、車用、工控等各領域動向\n\n"
        "3. 【供應鏈交叉驗證】\n"
        "   - 明確列出各股間的供應鏈上下游關係（A 是 B 的上游供應商 / A 與 B 共同服務同一客戶等）\n"
        "   - 哪些終端市場需求（AI 伺服器/CoWoS/車用/光通訊）同時拉動多家投組公司，列舉受益標的\n"
        "   - 上游原材料/設備 → 中游製造 → 下游應用之間的訊號是否互相印證\n\n"
        "4. 【風險矩陣】\n"
        "   - 列出共同風險因子，並評估發生機率（高/中/低）和影響程度\n"
        "   - 特別關注：地緣政治、匯率、需求反轉、庫存堆積、客戶轉單等\n\n"
        "5. 【投資洞見與前瞻布局】\n"
        "   - 最值得加碼的 2~3 檔標的與具體理由（必須引用摘要資料佐證）\n"
        "   - 未來 1~2 季的關鍵觀察指標（催化劑或轉折點）\n\n"
        "6. 【催化劑月曆】\n"
        "   - 未來 60 天內整個投組的重要觀察時間點\n"
        "   - 哪些事件是多個標的的共同 Binary Event\n\n"
        "每個區塊的內容以 • 開頭列出，每條 40-100 字，要有具體數據或公司名稱佐證。\n"
        "嚴禁輸出開場白。直接從第一個標題開始。\n"
        "產業共同訊號：\n"
        "市場格局與競爭態勢：\n"
        "供應鏈交叉驗證：\n"
        "風險矩陣：\n"
        "投資洞見與前瞻布局：\n"
        "催化劑月曆：\n"
    )



    # ── 單股深度分析模式 (Gemini) ──────────────────────────────
    num_gemini_companies = len({pg.get('code','') for pg in all_pages if pg.get('code','')})
    if num_gemini_companies == 1:
        single_name = all_pages[0].get('name', '') or all_pages[0].get('code', '')
        _s_fin_ctx, _s_val_ctx = _extract_single_stock_context(all_pages)
        single_prompt = (
            f"你是一位台灣頂級投研機構的資深副總裁（buy-side SVP），"
            f"正在對 {single_name} 進行上板前內部快速評估。\n\n"
            f"⚠️ 嚴格規則：所有數字、事件描述必須直接出自以下摘要及財報數據，禁止捏造；"
            f"找不到的資訊請寫「摘要未揭露」。\n\n"
            f"摘要資料：\n{combined}\n\n"
            + (f"以下是該公司最近 8 季的 IFRS 財報數據（已預計算 QoQ/YoY 差異值）：\n{_s_fin_ctx}\n\n"
               if _s_fin_ctx else "")
            + (f"估值指標：{_s_val_ctx}\n\n" if _s_val_ctx else "")
            + f"請用**繁體中文**輸出以下 6 個區塊，每條以「•」開頭，引用具體數字：\n\n"
            f"1. 【獲利品質評估】：4~5 條。毛利率趨勢（連漲/連跌幾季、幅度）；"
            f"高毛利業務 vs 低毛利業務佔比變化；若 GM 下滑判斷根本原因。\n"
            f"2. 【管理層態度解讀】：3~4 條。法說會是否給具體 Guidance；"
            f"是保守刻意壓低還是能見度不足；對比上季承諾與本季達成率。\n"
            f"3. 【業績表現分析】：3~4 條。本季 YoY/QoQ 指標對比（須有具體%）；"
            f"哪個業務線超預期/低預期；月營收趨勢是加速還是減速。\n"
            f"4. 【景氣位置判斷】：3~4 條。從連續季度數據判斷目前處於復甦/擴張/高峰/收縮；"
            f"本輪 peak GM 在哪一季；估值是否偏貴（如有資料）。\n"
            f"5. 【投資論點與倉位建議】：4~5 條。多頭 vs 空頭論點；"
            f"加碼/減碼/觀望的核心理由；必須引用具體數字。\n"
            f"6. 【催化劑月曆】：4~5 條。未來60天具體事件及預期影響方向（正/負/待觀察）。\n\n"
            f"嚴禁開場白。直接從「1. 【獲利品質評估】」開始。"
        )
        raw_s = _gemini_call(single_prompt, api_key, model, fallback_models, logger,
                              temperature=0.3, max_tokens=12288)
        try:
            if not raw_s:
                return {}
            result = {"raw": raw_s, "mode": "single_stock",
                      "signals": [], "competition": [], "supply_chain": [],
                      "risks": [], "highlights": [], "catalysts": []}
            cur = None
            for ln in raw_s.splitlines():
                ln = ln.strip()
                if not ln: continue
                if "獲利品質" in ln: cur = "signals"
                elif "管理層" in ln: cur = "competition"
                elif "業績表現" in ln: cur = "supply_chain"
                elif "景氣位置" in ln: cur = "risks"
                elif "投資論點" in ln: cur = "highlights"
                elif "催化劑" in ln: cur = "catalysts"
                elif cur and (ln.startswith("•") or ln.startswith("-") or ln.startswith("*")):
                    result[cur].append(ln.lstrip("•-*").strip())
            return result
        except Exception as e:
            if logger: logger.warning(f"單股深度分析失敗：{e}")
            return {}

    raw = _gemini_call(prompt, api_key, model, fallback_models, logger,
                       temperature=0.4, max_tokens=12288)
    try:
        if not raw:
            return {}

        result = _parse_trend_sections(raw, mode="multi")
        result["raw"] = raw
        return result

    except Exception as e:
        if logger:
            logger.warning(f"產業趨勢分析失敗：{e}")
        return {}



# ---------------------------
# Claude AI 摘要
# ---------------------------

_claude_clients: dict = {}  # api_key → anthropic.Anthropic 單例，避免每次重建 TCP 連線


def _get_claude_client(api_key: str):
    """回傳（並快取）對應 api_key 的 Anthropic client 單例。"""
    if api_key not in _claude_clients:
        try:
            import anthropic
        except ImportError:
            return None
        _claude_clients[api_key] = anthropic.Anthropic(api_key=api_key)
    return _claude_clients[api_key]


def _claude_call(prompt: str, api_key: str, model: str = "claude-sonnet-4-5",
                 logger=None, temperature: float = 0.3, max_tokens: int = 1500) -> str:
    """
    呼叫 Claude API，回傳原始文字，失敗回傳空字串。
    """
    client = _get_claude_client(api_key)
    if client is None:
        if logger:
            logger.error("缺少 anthropic，請執行：pip install anthropic")
        return ""

    try:
        message = client.messages.create(
            model=model,
            max_tokens=max_tokens,
            temperature=temperature,
            messages=[{"role": "user", "content": prompt}]
        )
        raw = message.content[0].text
        if logger:
            logger.info(f"Claude 成功 (model={model}, tokens={message.usage.input_tokens}+{message.usage.output_tokens})")
        return raw
    except Exception as e:
        if logger:
            logger.warning(f"Claude 呼叫失敗：{e}")
        return ""


def claude_summarize(text: str, stock_name: str, api_key: str,
                     model: str = "claude-sonnet-4-5",
                     max_bullets: int = 7, logger=None, peers: list = None,
                     fin_context: str = "") -> dict:
    """
    呼叫 Claude API 對法說/財報文字進行摘要，回傳 {"bullets": list, "chart": dict}。
    失敗時 fallback 到 TextRank。
    """
    if not text or not api_key:
        return {"bullets": summarize_text(text, max_bullets=max_bullets), "chart": {}}

    prompt = _build_summarize_prompt(stock_name, text, peers, max_bullets, fin_context=fin_context)
    raw = _claude_call(prompt, api_key, model, logger, temperature=0.3, max_tokens=4096)
    if raw:
        bullets = _parse_summarize_response(raw, max_bullets)
        if bullets:
            chart_data = _claude_extract_chart(text, stock_name, api_key, model, logger)
            return {"bullets": bullets, "chart": chart_data}

    return {"bullets": summarize_text(text, max_bullets=max_bullets), "chart": {}}


def _claude_extract_chart(text: str, stock_name: str, api_key: str,
                           model: str = "claude-sonnet-4-5", logger=None) -> dict:
    """
    用獨立 Claude call 從法說/財報文字中提取結構化財務圖表數據。
    回傳 dict 格式：{"labels": [...], "revenue": [...], "gross_margin": [...], "eps": [...]}
    失敗時回傳空 dict。
    """
    if not text or not api_key:
        return {}

    chart_prompt = (
        f"從以下「{stock_name}」的財報/法說資料中提取財務時間序列數據。\n"
        f"請輸出**純 JSON**，不要有任何說明文字或 markdown code block。\n"
        f"格式如下（每個陣列長度相同，至少 3~6 個時間點）：\n"
        f'{{"labels":["2023Q2","2023Q3",...],"revenue":[868.5,901.2,...],'
        f'"gross_margin":[54.3,56.1,...],"operating_margin":[30.2,31.5,...],"eps":[8.45,10.2,...],'
        f'"segments":[{{"name":"DRAM","pct":38}},{{"name":"PMIC","pct":18}},{{"name":"Discrete","pct":14}},{{"name":"HV","pct":10}},{{"name":"IMC","pct":7}},{{"name":"Flash","pct":6}},{{"name":"其他","pct":7}}],'
        f'"end_markets":["半導體","汽車"],"named_peers":["同業A","同業B"],'
        f'"customers":"前三大客戶為..."}}\n\n'
        f"欄位規則：\n"
        f"- labels 格式：YYYY年 或 YYYYQn（如 2024Q3）\n"
        f"- revenue：新台幣十億元（NT$B），若資料是美元請換算（匯率約 30-32 台幣/美元）\n"
        f"- gross_margin：毛利率 % 數值（如 62.3，不加 % 符號）\n"
        f"- operating_margin：營業利益率 % 數值，找不到填 null\n"
        f"- eps：新台幣元；若某項數據不存在填 null\n"
        f"- 優先使用季度數據（最近 4~6 季），若無則用年度數據\n"
        f"- segments：⚠️ 必須提取文字中所有可辨識的業務線/產品線及營收佔比 %，佔比合計應接近 100%。若僅部分業務有明確佔比，請將剩餘部分歸類為「其他」。找不到填 []\n"
        f"- end_markets：終端應用市場清單（如半導體/汽車/光通訊），找不到填 []\n"
        f"- named_peers：文字中提及的競爭同業名稱，或該產業常見台股上市櫃競爭者（標註推論），找不到填 []\n"
        f"- customers：文字中揭露的客戶或終端市場分佈描述，找不到填 \"\"\n"
        f"- 若完全無任何數據，輸出 {{}}\n\n"
        f"資料內容：\n{text[:15000]}"
    )
    try:
        raw = _claude_call(chart_prompt, api_key, model, logger, temperature=0.1, max_tokens=700)
        if not raw:
            return {}
        raw = raw.strip()
        raw = re.sub(r'^```(?:json)?\s*', '', raw)
        raw = re.sub(r'\s*```$', '', raw)
        raw = raw.strip()
        if not raw or raw == '{}':
            return {}
        data = json.loads(raw)
        if isinstance(data, dict) and data.get("labels"):
            return _normalize_chart_segments(data, logger)
        return {}
    except Exception as e:
        if logger:
            logger.debug(f"Claude 圖表 JSON 萃取失敗（{stock_name}）：{e}")
        return {}


def claude_industry_trend(all_pages: list, api_key: str, model: str = "claude-sonnet-4-5",
                           logger=None) -> dict:
    """
    彙整所有個股法說摘要，由 Claude 產出跨個股的產業趨勢分析。
    回傳 dict：{"signals": list, "competition": list, "supply_chain": list, "risks": list, "highlights": list, "raw": str}
    """
    if not all_pages or not api_key:
        return {}

    lines = []
    for pg in all_pages:
        code = pg.get("code", "")
        name = pg.get("name", "")
        for it in (pg.get("items") or [])[:2]:
            for b in (it.get("bullets") or [])[:4]:
                lines.append(f"[{code} {name}] {b}")

    if not lines:
        return {}

    combined = "\n".join(lines[:150])  # Claude 窗口大，可多放一些

    # ── 單股深度分析模式 (Claude) ──────────────────────────────
    num_companies = len({pg.get('code', '') for pg in all_pages if pg.get('code', '')})
    if num_companies == 1:
        single_name = all_pages[0].get('name', '') or all_pages[0].get('code', '')
        _s_fin_ctx, _s_val_ctx = _extract_single_stock_context(all_pages)
        single_prompt = (
            f"你是一位台灣頂級投研機構的資深副總裁（buy-side SVP），"
            f"正在對 {single_name} 進行上板前內部快速評估。\n\n"
            f"⚠️ 嚴格規則：所有數字、事件描述必須直接出自以下摘要及財報數據，禁止捏造；"
            f"找不到的資訊請寫「摘要未揭露」。\n\n"
            f"摘要資料：\n{combined}\n\n"
            + (f"以下是該公司最近 8 季的 IFRS 財報數據（已預計算 QoQ/YoY 差異值）：\n{_s_fin_ctx}\n\n"
               if _s_fin_ctx else "")
            + (f"估值指標：{_s_val_ctx}\n\n" if _s_val_ctx else "")
            + f"請用**繁體中文**輸出以下 6 個區塊，每條以「•」開頭，引用具體數字：\n\n"
            f"1. 【獲利品質評估】：4~5 條。毛利率趨勢（連漲/連跌幾季、幅度）；"
            f"高毛利業務 vs 低毛利業務佔比變化；若 GM 下滑判斷根本原因。\n"
            f"2. 【管理層態度解讀】：3~4 條。法說會是否給具體 Guidance；"
            f"是保守刻意壓低還是能見度不足；對比上季承諾與本季達成率。\n"
            f"3. 【業績表現分析】：3~4 條。本季 YoY/QoQ 指標對比（須有具體%）；"
            f"哪個業務線超預期/低預期；月營收趨勢是加速還是減速。\n"
            f"4. 【景氣位置判斷】：3~4 條。從連續季度數據判斷目前處於復甦/擴張/高峰/收縮；"
            f"本輪 peak GM 在哪一季；估值是否偏貴（如有資料）。\n"
            f"5. 【投資論點與倉位建議】：4~5 條。多頭 vs 空頭論點；"
            f"加碼/減碼/觀望的核心理由；必須引用具體數字。\n"
            f"6. 【催化劑月曆】：4~5 條。未來60天具體事件及預期影響方向（正/負/待觀察）。\n\n"
            f"嚴禁開場白。直接從「1. 【獲利品質評估】」開始。"
        )
        raw = _claude_call(single_prompt, api_key, model, logger, temperature=0.3, max_tokens=4096)
        if not raw:
            return {}
        try:
            result = _parse_trend_sections(raw, mode="single_stock")
            result["raw"] = raw
            result["mode"] = "single_stock"
            return result
        except Exception as e:
            if logger:
                logger.warning(f"Claude 單股深度分析失敗：{e}")
            return {}

    prompt = (
        "你是一位台灣頂級投研機構（如凱基、元大、外資券商）的首席產業策略分析師，"
        "擅長從個別公司的法說會與財報中交叉比對，找出產業級的趨勢轉折與投資機會。\n\n"
        "以下是投資組合中各公司最新的法說/財報分析要點：\n\n"
        f"{combined}\n\n"
        "請進行深度的跨公司產業趨勢分析，用**繁體中文**輸出以下五個區塊：\n\n"
        "1. 【產業共同訊號】\n"
        "   - 辨識跨多家公司出現的共同趨勢（如 AI 需求、先進封裝、庫存循環位置）\n"
        "   - 判斷目前處於景氣循環的哪個階段（復甦/擴張/高峰/收縮）\n"
        "   - 比較各公司對需求前景的看法是否一致，若有分歧請特別標註\n\n"
        "2. 【市場格局與競爭態勢】\n"
        "   - 各子產業的市佔率變化與競爭格局（誰在擴張、誰在萎縮）\n"
        "   - 投組公司 vs 主要競爭對手的優劣勢比較（技術、成本、客戶關係）\n"
        "   - 客戶集中度風險：哪些公司過度依賴單一大客戶\n"
        "   - 終端市場需求輪動：AI/HPC、消費電子、車用、工控等各領域動向\n\n"
        "3. 【供應鏈交叉驗證】\n"
        "   - 明確列出各股間的供應鏈上下游關係（A 是 B 的上游供應商 / A 與 B 共同服務同一客戶等）\n"
        "   - 哪些終端市場需求（AI 伺服器/CoWoS/車用/光通訊）同時拉動多家投組公司，列舉受益標的\n"
        "   - 上游原材料/設備 → 中游製造 → 下游應用之間的訊號是否互相印證\n"
        "   - 哪些公司的展望可以佐證/反駁其他公司的說法\n"
        "   - 關鍵瓶頸或產能限制在哪裡\n\n"
        "4. 【風險矩陣】\n"
        "   - 列出共同風險因子，並評估發生機率（高/中/低）和影響程度\n"
        "   - 特別關注：地緣政治、匯率、需求反轉、庫存堆積、客戶轉單等\n\n"
        "5. 【投資洞見與前瞻布局】\n"
        "   - 最值得加碼的 2~3 檔標的與具體理由（不是泛泛而談）\n"
        "   - 建議減碼或觀望的標的（如果有的話）\n"
        "   - 未來 1~2 季的關鍵觀察指標（催化劑或轉折點）\n\n"
        "6. 【催化劑月曆】\n"
        "   - 未來 60 天內整個投組的重要觀察時間點（法說日期、月營收公布日、重大政策決議）\n"
        "   - 哪些事件是多個標的的共同 Binary Event（發生後直接影響多檔走向）\n"
        "   - 各事件的預期正面 / 負面影響方向，並點名受影響標的\n\n"
        "每個區塊的內容以 • 開頭列出，每條 40-100 字，要有具體數據或公司名稱佐證。\n"
        "產業共同訊號：\n"
        "市場格局與競爭態勢：\n"
        "供應鏈交叉驗證：\n"
        "風險矩陣：\n"
        "投資洞見與前瞻布局：\n"
        "催化劑月曆：\n"
    )

    raw = _claude_call(prompt, api_key, model, logger, temperature=0.4, max_tokens=2400)
    try:
        if not raw:
            return {}

        result = _parse_trend_sections(raw, mode="multi")
        result["raw"] = raw
        return result

    except Exception as e:
        if logger:
            logger.warning(f"Claude 產業趨勢分析失敗：{e}")
        return {}


# ---------------------------
# OpenAI-compatible API（Groq / Ollama）
# ---------------------------

def _openai_compat_call(prompt: str, base_url: str, api_key: str, model: str,
                        logger=None, temperature: float = 0.3, max_tokens: int = 800,
                        engine_name: str = "OpenAI-compat",
                        http_timeout: int = 120,
                        max_retry_secs: int = 90,
                        verify_ssl: bool = False) -> str:
    """
    呼叫任何 OpenAI-compatible /chat/completions 端點（Groq、Ollama...）。
    回傳原始文字，失敗回傳空字串。遇到 429 Rate Limit 時自動重試（backoff）。
    max_retry_secs: 429 重試總時間預算（秒），超過即放棄。預設 90s。
    http_timeout: Ollama CPU 推理較慢，預設 120s 足夠 Groq，Ollama 可設更長。
    verify_ssl: False 可繞過 Python 3.14+ 對弱憑證金鑰的拒絕（EE certificate key too weak）。
    """
    import requests as _req
    import urllib3
    if not verify_ssl:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key or 'ollama'}"
    }
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": temperature,
        "max_tokens": max_tokens
    }
    url = f"{base_url.rstrip('/')}/chat/completions"
    retry_waits = [15, 30, 60]  # 秒，429 逐次退避
    last_resp = None
    _retry_start = time.time()
    for attempt, wait in enumerate(retry_waits + [None]):
        try:
            resp = _req.post(url, headers=headers, json=payload, timeout=http_timeout,
                             verify=verify_ssl)
            last_resp = resp
            resp.raise_for_status()
            _rj = resp.json()
            _msg = _rj["choices"][0]["message"]
            raw = _msg.get("content") or ""
            if not raw:
                raw = _msg.get("reasoning_content") or ""
                if raw and logger:
                    logger.info(f"{engine_name} {model} content 為空，改用 reasoning_content")
            if not raw:
                if logger:
                    logger.warning(f"{engine_name} {model} 回傳空白 content（可能 reasoning model 耗盡 output tokens）")
                return ""
            if logger:
                logger.info(f"{engine_name} 成功 (model={model})")
            return raw
        except Exception as e:
            is_429 = "429" in str(e) or "Too Many Requests" in str(e)
            # Ollama 載入中會回傳 404，同樣重試
            is_404 = ("404" in str(e) or "Not Found" in str(e)) and "ollama" in engine_name.lower()
            if (is_429 or is_404) and wait is not None:
                reason = "429 速率限制" if is_429 else "404 模型載入中"
                if is_429 and last_resp is not None:
                    # 優先讀取伺服器回傳的建議等待時間
                    retry_after = last_resp.headers.get("retry-after") or last_resp.headers.get("x-ratelimit-reset-requests")
                    try:
                        retry_wait = min(int(float(retry_after)) + 1, 45)
                    except (TypeError, ValueError):
                        retry_wait = wait
                else:
                    retry_wait = min(wait, 15)
                # 總時間預算檢查
                _elapsed = time.time() - _retry_start
                if _elapsed + retry_wait > max_retry_secs:
                    if logger:
                        logger.warning(f"{engine_name} {reason}，已等 {int(_elapsed)}s"
                                       f"（預算 {max_retry_secs}s），放棄重試")
                    break
                if logger:
                    logger.warning(f"{engine_name} {reason}，{retry_wait}s 後重試…")
                time.sleep(retry_wait)
                continue
            if logger:
                logger.warning(f"{engine_name} 呼叫失敗：{e}")
            return ""
    return ""


def _clean_pdf_noise(text: str) -> str:
    """
    過濾 PDF 法說簡報中的常見雜訊：浮水印、頁碼、重複標題等。
    保留實質性的財務/業務內容行。
    """
    if not text:
        return text
    noise_patterns = [
        r'(?i)company\s+confidential',   # 浮水印
        r'(?i)internal\s+use\s+only',
        r'(?i)strictly\s+confidential',
        r'(?i)investor\s+relations',
        r'(?i)^\s*page\s+\d+\s*$',       # 純頁碼行 "Page 3"
        r'(?i)^\s*\d+\s*/\s*\d+\s*$',   # "3 / 12" 型頁碼
    ]
    cleaned_lines = []
    for line in text.splitlines():
        stripped = line.strip()
        # 跳過空行
        if not stripped:
            cleaned_lines.append('')
            continue
        # 跳過純數字行（頁碼）
        if re.fullmatch(r'\d+', stripped):
            continue
        # 跳過雜訊 pattern
        if any(re.search(p, stripped) for p in noise_patterns):
            continue
        # 跳過過短、無意義的行（< 3 個字元且不含中文）
        if len(stripped) < 3 and not re.search(r'[\u4e00-\u9fff]', stripped):
            continue
        cleaned_lines.append(line)
    return '\n'.join(cleaned_lines)


def _compat_summarize(text: str, stock_name: str, api_key: str, model: str,
                      max_bullets: int, logger, base_url: str, engine_name: str,
                      peers: list = None, fin_context: str = "") -> dict:
    """
    Groq / Ollama 通用個股摘要，與 gemini_summarize / claude_summarize 邏輯一致。
    """
    if not text:
        return {"bullets": summarize_text(text, max_bullets=max_bullets), "chart": {}}

    text = _clean_pdf_noise(text)

    prompt = _build_summarize_prompt(stock_name, text, peers, max_bullets, fin_context=fin_context)
    _http_to = 600 if engine_name.lower() == "ollama" else 120
    raw = _openai_compat_call(prompt, base_url, api_key, model, logger,
                               temperature=0.3, max_tokens=4096, engine_name=engine_name,
                               http_timeout=_http_to)
    if raw:
        bullets = _parse_summarize_response(raw, max_bullets)
        if bullets:
            if engine_name.lower() in ("groq",):
                time.sleep(5)
            chart_data = _compat_extract_chart(text, stock_name, api_key, model,
                                               logger, base_url, engine_name)
            return {"bullets": bullets, "chart": chart_data}
    return {"bullets": summarize_text(text, max_bullets=max_bullets), "chart": {}}


def _compat_extract_chart(text: str, stock_name: str, api_key: str, model: str,
                           logger, base_url: str, engine_name: str) -> dict:
    if not text:
        return {}
    # Financial data in PDFs is typically at the END (last slides). Use the last
    # portion of text to avoid cutoff. Also include a small head chunk for context.
    head = text[:3000]
    tail = text[-12000:] if len(text) > 15000 else text
    ctx = head + "\n...\n" + tail if len(text) > 15000 else text
    chart_prompt = (
        f"從以下「{stock_name}」的財報/法說資料中提取財務時間序列數據。\n"
        f"請輸出純 JSON，不要有任何說明文字或 markdown code block。\n"
        f"格式範例（使用實際年份/季度）：\n"
        f"{{\"labels\":[\"2021\",\"2022\",\"2023\",\"2024\",\"2025 1-3Q\"],"
        f"\"revenue\":[6.509,7.439,8.147,10.171,9.535],"
        f"\"gross_margin\":[42.1,45.8,47.8,54.7,56.3],"
        f"\"operating_margin\":[null,null,null,null,null],"
        f"\"eps\":[7.44,12.89,13.92,24.42,23.65],"
        f"\"segments\":[{{\"name\":\"DRAM\",\"pct\":38}},{{\"name\":\"PMIC\",\"pct\":18}},{{\"name\":\"Discrete\",\"pct\":14}},{{\"name\":\"HV\",\"pct\":10}},{{\"name\":\"IMC\",\"pct\":7}},{{\"name\":\"Flash\",\"pct\":6}},{{\"name\":\"其他\",\"pct\":7}}],"
        f"\"end_markets\":[\"半導體\",\"汽車電子\"],"
        f"\"named_peers\":[\"同業A\",\"同業B\"],"
        f"\"customers\":\"前三大客戶為...\"}}\n"
        f"欄位說明：\n"
        f"- revenue：單位新台幣十億元（NT$B），若原始資料是 NT$M 請除以 1000\n"
        f"- gross_margin：毛利率 % 數值（如 56.3）\n"
        f"- operating_margin：營業利益率 % 數值，找不到填 null\n"
        f"- eps：每股盈餘台幣元\n"
        f"- labels 盡量用「年度」格式（2021/2022）或「2025 3Q」\n"
        f"- segments：⚠️ 必須提取文字中所有可辨識的業務線/產品線及營收佔比 %，佔比合計應接近 100%。若僅部分業務有明確佔比，請將剩餘部分歸類為「其他」。找不到填 []\n"
        f"- end_markets：終端應用市場清單（如半導體/汽車/光通訊），找不到填 []\n"
        f"- named_peers：文字中提及的競爭同業名稱，或該產業常見台股上市櫃競爭者（標註推論），找不到填 []\n"
        f"- customers：文字中揭露的客戶或終端市場分佈描述，找不到填 \"\"\n"
        f"- 找不到的欄位填 null；完全無財務數據則輸出 {{}}\n\n"
        f"資料：\n{ctx[:15000]}"
    )
    try:
        _http_to = 360 if engine_name.lower() == "ollama" else 120
        raw = _openai_compat_call(chart_prompt, base_url, api_key, model, logger,
                                   temperature=0.1, max_tokens=2048, engine_name=engine_name,
                                   http_timeout=_http_to)
        if not raw:
            return {}
        raw = re.sub(r'^```(?:json)?\s*', '', raw.strip())
        raw = re.sub(r'\s*```$', '', raw).strip()
        if not raw or raw == '{}':
            return {}
        data = json.loads(raw)
        if not isinstance(data, dict) or not data.get("labels"):
            return {}
        # Normalize revenue to NT$B if values look like they're in NT$M (>1000)
        rev = data.get("revenue", [])
        if rev and any(v and v > 1000 for v in rev if v is not None):
            data["revenue"] = [round(v / 1000, 3) if v is not None else None for v in rev]
        return _normalize_chart_segments(data, logger)
    except Exception as e:
        if logger:
            logger.debug(f"圖表 JSON 萃取失敗（{stock_name}）：{e}")
        return {}


def _compat_industry_trend(all_pages: list, api_key: str, model: str,
                            logger, base_url: str, engine_name: str) -> dict:
    """Groq / Ollama 通用跨股產業趨勢分析。"""
    if not all_pages:
        return {}
    snippets = []
    for pg in all_pages[:12]:
        code, name = pg.get("code", ""), pg.get("name", "")
        for it in pg.get("items", [])[:3]:
            src   = it.get("source_name", "")
            idate = it.get("date", "")
            src_tag = f"{src} {idate}".strip()
            cur_section = ""
            for b in (it.get("bullets") or [])[:12]:
                if not b:
                    continue
                tag_m = re.match(r'^【([^】]+)】\s*(.*)', b.strip())
                if tag_m:
                    cur_section = tag_m.group(1)
                    rest = tag_m.group(2).strip()
                    if rest and len(rest) > 10:
                        snippets.append(f"[{code} {name} | {src_tag} | {cur_section}] {rest}")
                    continue
                if len(b) > 10:
                    sec_ctx = f" | {cur_section}" if cur_section else ""
                    snippets.append(f"[{code} {name} | {src_tag}{sec_ctx}] {b.strip()}")
    if not snippets:
        return {}
    num_companies = len({pg.get('code','') for pg in all_pages if pg.get('code','')})
    cross_note = (
        "• 若投組只有一家公司，跨公司比較欄請寫「本期投組僅含一家公司，無法進行跨公司比較」，"
        "其餘分析仍需照常輸出。"
    )
    body = "\n".join(snippets[:100])
    _http_to = 600 if engine_name.lower() == "ollama" else 120

    # ── 單股深度分析模式 ─────────────────────────────────────────
    if num_companies == 1:
        single_name = all_pages[0].get('name', '') or all_pages[0].get('code', '')
        _s_fin_ctx, _s_val_ctx = _extract_single_stock_context(all_pages)
        prompt = (
            f"你是一位台灣頂級投研機構的資深副總裁（buy-side SVP），"
            f"正在對 {single_name} 進行上板前內部快速評估。\n\n"
            f"⚠️ 嚴格規則：所有數字、事件描述必須直接出自以下摘要及財報數據，禁止捏造；"
            f"找不到的資訊請寫「摘要未揭露」。\n\n"
            f"摘要資料：\n{body}\n\n"
            + (f"以下是該公司最近 8 季的 IFRS 財報數據（已預計算 QoQ/YoY 差異值）：\n{_s_fin_ctx}\n\n"
               if _s_fin_ctx else "")
            + (f"估值指標：{_s_val_ctx}\n\n" if _s_val_ctx else "")
            + f"請用**繁體中文**輸出以下 6 個區塊，每條以「•」開頭，引用具體數字：\n\n"
            f"1. 【獲利品質評估】：4~5 條。分析毛利率趨勢（連漲/連跌幾季、幅度）；"
            f"高毛利業務（NRE/設計費）vs 低毛利業務（Turnkey/代工）佔比變化；"
            f"若 GM 下滑，判斷是 mix shift、pricing pressure 還是 cost 問題。\n"
            f"2. 【管理層態度解讀】：3~4 條。法說會是否給出具體數字 Guidance；"
            f"若未給，評估是保守（刻意壓低預期）還是能見度不足；"
            f"對比上一季的承諾與本季實際達成率。\n"
            f"3. 【業績表現分析】：3~4 條。本季 YoY/QoQ 各指標對比（須有具體%）；"
            f"哪個業務線超預期/低預期；月營收趨勢是加速還是減速。\n"
            f"4. 【景氣位置判斷】：3~4 條。從連續季度數據判斷目前處於復甦/擴張/高峰/收縮哪個階段；"
            f"參照歷史估值區間（如有）評估現在是否偏貴；本輪週期的 peak GM 在哪一季。\n"
            f"5. 【投資論點與倉位建議】：4~5 條。多頭論點 vs 空頭論點各列舉；"
            f"明確說明加碼/減碼/觀望的核心理由；必須引用具體數字支持。\n"
            f"6. 【催化劑月曆】：4~5 條。未來60天的具體觀察事件（月營收公告、法說、重要量產節點、"
            f"客戶法說等）及預期對股價的影響方向（正面/負面/觀望）。\n\n"
            f"嚴禁開場白。直接從「1. 【獲利品質評估】」開始。"
        )
        _is_reasoning = any(k in model.lower() for k in ("pro", "reasoner", "r1"))
        _trend_max_tokens = 16384 if _is_reasoning else 4096
        raw = _openai_compat_call(prompt, base_url, api_key, model, logger,
                                   temperature=0.3, max_tokens=_trend_max_tokens,
                                   engine_name=engine_name,
                                   http_timeout=_http_to)
        if not raw:
            return {}
        result = _parse_trend_sections(raw, mode="single_stock")
        result["raw"] = raw
        result["mode"] = "single_stock"
        return result

    # ── 多股跨產業趨勢分析模式 ──────────────────────────────────
    prompt = (
        f"你是一位資深台灣半導體產業分析師。\n\n"
        f"⚠️ 嚴格規則（違反即視為無效輸出）：\n"
        f"1. 所有數字、公司名稱、事件描述，必須直接出自以下摘要中的原始資料，禁止自行補充或捏造。\n"
        f"2. 摘要格式為 [股票代號 公司名稱 | 資料來源 | 分類] 要點；其中「資料來源」（如富聯網、CMoney、MOPS）"
        f"是媒體/資料庫標籤，不是公司，分析時請完全忽略來源名稱本身。\n"
        f"3. 若摘要中找不到某項資訊，請誠實寫「摘要無此資訊」，不得推論或填充。\n"
        f"4. {cross_note}\n\n"
        f"請輸出以下 6 個區塊，每個區塊以標題行開頭，每條要點以「•」開頭，每條須引用具體數字或公司名：\n\n"
        f"1. 【產業共同訊號】：3~5 條，聚焦 AI/HPC 需求動向、先進製程滲透率、庫存週期位置（引用具體百分比）。\n"
        f"2. 【市場格局與競爭態勢】：3~5 條，各公司市佔/定價能力，點名競爭對手（僅限摘要中出現者）。\n"
        f"3. 【供應鏈驗證與產業關聯】：4~5 條，各股供應鏈上下游關係；共同受益終端市場並具體列舉受益標的。\n"
        f"4. 【風險矩陣】：3~4 條，共同風險因子及各公司暴露程度（引用摘要原文佐證）。\n"
        f"5. 【投資洞見與前瞻布局】：3~5 條，具體標的 + 核心論點（不得泛泛而談）。\n"
        f"6. 【催化劑月曆】：3~5 條，未來60天具體事件及預期影響方向。\n\n"
        f"嚴禁輸出開場白。直接從「1. 【產業共同訊號】」開始。\n\n摘要資料：\n{body}"
    )
    raw = _openai_compat_call(prompt, base_url, api_key, model, logger,
                               temperature=0.4, max_tokens=3000, engine_name=engine_name,
                               http_timeout=_http_to)
    if not raw:
        return {}
    result = _parse_trend_sections(raw, mode="multi")
    result["raw"] = raw
    return result


def groq_summarize(text: str, stock_name: str, api_key: str,
                   model: str = "llama-3.3-70b-versatile",
                   max_bullets: int = 7, logger=None, peers: list = None,
                   fin_context: str = "") -> dict:
    """Groq 免費層：14,400 req/日，速度極快（~200 token/s）。"""
    return _compat_summarize(text, stock_name, api_key, model, max_bullets, logger,
                              base_url="https://api.groq.com/openai/v1", engine_name="Groq",
                              peers=peers, fin_context=fin_context)


def groq_industry_trend(all_pages: list, api_key: str,
                        model: str = "llama-3.3-70b-versatile", logger=None) -> dict:
    """Groq 跨股產業趨勢分析。"""
    return _compat_industry_trend(all_pages, api_key, model, logger,
                                   base_url="https://api.groq.com/openai/v1", engine_name="Groq")


def deepseek_summarize(text: str, stock_name: str, api_key: str,
                       model: str = "deepseek-v4-flash",
                       max_bullets: int = 7, logger=None,
                       base_url: str = "https://api.deepseek.com/v1",
                       peers: list = None, fin_context: str = "") -> dict:
    """DeepSeek V3/R1：中文能力極強，OpenAI-compatible API。"""
    return _compat_summarize(text, stock_name, api_key, model, max_bullets, logger,
                              base_url=base_url, engine_name="DeepSeek",
                              peers=peers, fin_context=fin_context)


def deepseek_industry_trend(all_pages: list, api_key: str,
                            model: str = "deepseek-v4-flash", logger=None,
                            base_url: str = "https://api.deepseek.com/v1") -> dict:
    """DeepSeek 跨股產業趨勢分析。"""
    return _compat_industry_trend(all_pages, api_key, model, logger,
                                   base_url=base_url, engine_name="DeepSeek")


def ollama_summarize(text: str, stock_name: str, api_key: str = "",
                     model: str = "qwen2.5:14b",
                     max_bullets: int = 7, logger=None,
                     base_url: str = "http://localhost:11434/v1",
                     peers: list = None, fin_context: str = "") -> dict:
    """Ollama 本機 LLM：完全離線，無 token 限制，需本機已啟動 ollama serve。"""
    return _compat_summarize(text, stock_name, api_key or "ollama", model, max_bullets, logger,
                              base_url=base_url, engine_name="Ollama", peers=peers,
                              fin_context=fin_context)


def ollama_industry_trend(all_pages: list, api_key: str = "",
                          model: str = "qwen2.5:14b", logger=None,
                          base_url: str = "http://localhost:11434/v1") -> dict:
    """Ollama 跨股產業趨勢分析。"""
    return _compat_industry_trend(all_pages, api_key or "ollama", model, logger,
                                   base_url=base_url, engine_name="Ollama")


MOPS_HOSTS = ["https://mops.twse.com.tw", "https://mopsov.twse.com.tw"]

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/127 Safari/537.36",
    "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
    
}

def fetch_mops_ic(code: str, months_back=18, timeout=20, verify: bool = True, logger=None):
    import requests, time  # noqa: PLC0415
    from urllib.parse import urljoin  # noqa: PLC0415
    try:
        from bs4 import BeautifulSoup  # noqa: PLC0415
    except ImportError:
        BeautifulSoup = None
    """回傳 list[dict]: {date, title, url, source_name='MOPS'}"""
    ck = _cache_key("mops_ic", code, datetime.now().strftime("%Y-%m-%d"))
    cached = _cache_get(ck, max_age_hours=12)
    if cached is not None:
        if logger:
            logger.info(f"💾 [{code}] MOPS IC 清單（快取）{len(cached)} 筆")
        return cached
    out = []
    date_to = datetime.now()
    date_from = date_to - timedelta(days=months_back*30)
    dfrom = date_from.strftime("%Y/%m/%d")
    dto   = date_to.strftime("%Y/%m/%d")

    if logger:
        logger.info(f"MOPS 查詢: {code}, 日期範圍: {dfrom} ~ {dto}")

    for host in MOPS_HOSTS:
        if logger:
            logger.info(f"嘗試 MOPS host: {host}")
        
        try:
            sess = requests.Session()
            sess.verify = verify  # ← 關鍵：統一 SSL 驗證策略
            # 1) 先 GET 入口以取得 cookie
            entry = urljoin(host, "/mops/web/t100sb07_1")
            base_headers = {
                **HEADERS,
                "Referer": entry,
                "Origin": host,
                "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            }
            
            try:
                init_resp = sess.get(entry, timeout=timeout, headers=base_headers)
                if logger:
                    logger.debug(f"初始請求狀態: {init_resp.status_code}")
            except Exception as e:
                if logger:
                    logger.warning(f"初始請求失敗: {e}")
                continue

            # 2) 三市場輪詢
            for typek in ("sii", "otc", "rotc"):
                if logger:
                    logger.info(f"  查詢市場類型: {typek}")
                
                url = urljoin(host, "/mops/web/ajax_t100sb07_1")
                form = {
                    "encodeURIComponent": "1",
                    "step": "1",
                    "firstin": "1",
                    "TYPEK": typek,
                    "co_id": code,
                    "keyword4": "",
                    "code": code,
                    "checkbtn": "",  # 改為空字串試試
                    "queryName": "co_id",
                    "inpuType": "co_id",
                    "isnew": "false",
                    "date1": dfrom,
                    "date2": dto,
                }
                
                ajax_headers = {
                    **base_headers,
                    "X-Requested-With": "XMLHttpRequest",
                    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                    "Accept": "application/json, text/javascript, */*; q=0.01",
                }
                
                try:
                    r = sess.post(url, data=form, timeout=timeout, headers=ajax_headers)
                    
                    if logger:
                        logger.debug(f"  POST 狀態碼: {r.status_code}")
                        logger.debug(f"  Content-Type: {r.headers.get('Content-Type', 'N/A')}")
                    
                    if not r.ok:
                        if logger:
                            logger.warning(f"  POST 請求失敗: {r.status_code}")
                        continue

                    # 先保存原始回應以便除錯
                    raw_response = r.text
                    
                    # 1) 嘗試 JSON 解析
                    html_text = ""
                    try:
                        js = r.json()
                        if logger:
                            logger.debug(f"  JSON keys: {list(js.keys())}")
                        
                        # 嘗試多種可能的欄位名稱
                        for key in ["html", "table", "msg", "result", "data"]:
                            if key in js and js[key]:
                                html_text = js[key]
                                if logger:
                                    logger.debug(f"  從 JSON['{key}'] 取得內容，長度: {len(html_text)}")
                                break
                    except ValueError:
                        # 不是 JSON，直接用文字
                        html_text = raw_response
                        if logger:
                            logger.debug(f"  非 JSON 回應，使用原始文字，長度: {len(html_text)}")

                    # 檢查是否有錯誤訊息
                    if "頁面無法執行" in html_text or "查無資料" in html_text or not html_text.strip():
                        if logger:
                            snippet = html_text[:200].replace("\n", " ")
                            logger.debug(f"  空回應或錯誤: {snippet}")
                        
                        # --- 備用方案：GET 請求 ---
                        try:
                            from urllib.parse import urlencode
                            params_str = urlencode(form)
                            url_with_params = f"{url}?{params_str}"
                            
                            if logger:
                                logger.debug(f"  嘗試 GET 備用方案")
                            
                            r2 = sess.get(url_with_params, timeout=timeout, headers=ajax_headers)
                            if r2.ok:
                                try:
                                    js2 = r2.json()
                                    for key in ["html", "table", "msg", "result", "data"]:
                                        if key in js2 and js2[key]:
                                            html_text = js2[key]
                                            if logger:
                                                logger.debug(f"  GET 成功，從 '{key}' 取得，長度: {len(html_text)}")
                                            break
                                except ValueError:
                                    html_text = r2.text
                        except Exception as e:
                            if logger:
                                logger.debug(f"  GET 備用方案失敗: {e}")
                    
                    # 如果還是沒內容，跳過
                    if not html_text.strip() or "查無資料" in html_text or "頁面無法執行" in html_text:
                        continue

                    # 解析 HTML 表格
                    soup = BeautifulSoup(html_text, "html.parser")
                    tables = soup.find_all("table")
                    
                    if logger:
                        logger.debug(f"  找到 {len(tables)} 個表格")
                    
                    rows = []
                    for table in tables:
                        rows.extend(table.find_all("tr"))
                    
                    if logger:
                        logger.debug(f"  總共 {len(rows)} 列")
                    
                    found_count = 0
                    for tr in rows:
                        tds = tr.find_all("td")
                        if len(tds) < 2:
                            continue
                        
                        date_txt = tds[0].get_text(strip=True)
                        title = tds[1].get_text(" ", strip=True) or "法人說明會"
                        
                        # 連結
                        link = None
                        for a in tr.find_all("a", href=True):
                            href = a["href"]
                            if any(k in href.lower() for k in ("pdf", "download", "present", "attchfile", "attch")):
                                link = href
                                break
                        
                        if not link:
                            # onclick 多種寫法
                            for a in tr.find_all("a"):
                                oc = a.get("onclick", "") or ""
                                m = re.search(r"(?:download|openwindow|OpenWindow)\('([^']+\.pdf)'\)", oc, flags=re.I)
                                if m:
                                    link = m.group(1)
                                    break
                        
                        if not link:
                            a = tr.find("a", href=True)
                            link = a["href"] if a else None
                        
                        if not link:
                            continue
                        
                        if not link.startswith("http"):
                            link = urljoin(host, link)

                        # 日期正規化
                        try:
                            if "/" in date_txt:
                                parts = [int(x) for x in date_txt.split("/")[:3]]
                                y, m, d = parts[0], parts[1], parts[2]
                                # 民國年(3位) → 西元
                                if y < 1911:
                                    y += 1911
                                date_norm = f"{y:04d}-{m:02d}-{d:02d}"
                            else:
                                date_norm = date_txt
                        except Exception:
                            date_norm = datetime.now().strftime("%Y-%m-%d")

                        out.append({
                            "date": date_norm,
                            "title": title,
                            "url": link,
                            "source_name": "MOPS",
                            "snippet": title,
                        })
                        found_count += 1
                    
                    if logger and found_count > 0:
                        logger.info(f"  ✓ 從 {typek} 找到 {found_count} 筆資料")
                    
                    time.sleep(0.3)  # 節流
                    
                except Exception as e:
                    if logger:
                        logger.exception(f"  處理 {typek} 時發生錯誤: {e}")
                    continue
            
            if out:
                if logger:
                    logger.info(f"✓ MOPS 共取得 {len(out)} 筆資料")
                break  # 這個 host 有資料就不換 host
                
        except Exception as e:
            if logger:
                logger.exception(f"處理 host {host} 時發生錯誤: {e}")
            continue
    
    if not out and logger:
        logger.warning(f"⚠ MOPS 未找到 {code} 的任何資料")

    if out:
        _cache_set(ck, out, "mops_ic")
    return out

def fetch_mops_financials(code: str, typek: str = None, timeout: int = 25,
                          verify: bool = True, logger=None) -> dict:
    """
    從 MOPS 抓取近 6~8 季的合併綜合損益表（IFRS），提取財務時間序列數據。
    使用 ajax_t163sb15（簡明綜合損益表四季），每次抓一個年度的 Q1~Q4 累計數據，
    差值計算出個別季度，不會有跳季問題。
    回傳格式：{"labels": ["2024Q1", ...], "revenue": [...], "gross_margin": [...],
              "operating_margin": [...], "eps": [...]}
    成功時 revenue 單位為十億 NT$，gross_margin/operating_margin 為 %，eps 為 NT$/股。
    失敗時回傳 {}。
    """
    ck = _cache_key("mops_fin", code, datetime.now().strftime("%Y-%m-%d"))
    cached = _cache_get(ck, max_age_hours=24)
    if cached is not None:
        if logger:
            logger.info(f"💾 [{code}] MOPS 財報（快取）{len(cached.get('labels', []))} 季")
        return cached
    try:
        import requests as req_mod
        from bs4 import BeautifulSoup
    except ImportError:
        return {}

    def _parse_num(s):
        """將 '123,456.78' 或 '(123.45)' 等字串轉為 float，括號為負。"""
        if not isinstance(s, str):
            return None
        s = s.strip().replace(",", "").replace("\xa0", "").replace(" ", "")
        if not s or s in ("-", "－", "--", ""):
            return None
        negative = s.startswith("(") and s.endswith(")")
        s = s.strip("()")
        try:
            return -float(s) if negative else float(s)
        except ValueError:
            return None

    def _diff(a, b):
        """個別季度 = 本期YTD - 上期YTD；若b為None（第一季）直接取a。"""
        if a is None:
            return None
        return a - b if b is not None else a

    def _fetch_year(sess, host, roc_yr):
        """抓取指定民國年度的簡明綜合損益表（四季）HTML。"""
        try:
            url = f"{host}/mops/web/ajax_t163sb15"
            form = {
                "step": "1", "firstin": "ture", "off": "1",
                "queryName": "co_id", "inpuType": "co_id",
                "TYPEK": "all", "isnew": "false",
                "co_id": code, "year": str(roc_yr),
            }
            hdrs = {
                **HEADERS,
                "X-Requested-With": "XMLHttpRequest",
                "Content-Type": "application/x-www-form-urlencoded",
                "Referer": f"{host}/mops/web/t163sb15",
            }
            r = sess.post(url, data=form, headers=hdrs, timeout=timeout)
            if not r.ok or len(r.text) < 500:
                return None
            if "查無" in r.text or "不存在" in r.text:
                return None
            return r.text
        except Exception as e:
            if logger:
                logger.debug(f"fetch_mops_financials year {roc_yr}: {e}")
            return None

    def _parse_t163sb15(html_text, west_yr):
        """
        解析 t163sb15（簡明綜合損益表四季）HTML。
        表格結構：
          row0: ['', '第一季', '前二季', '前三季', '前四季']
          資料行: ['項目名稱', val_ytd_q1, val_ytd_q2, val_ytd_q3, val_ytd_q4]
        各欄為 YTD 累計值（千元），差值計算出個別季度。
        """
        soup = BeautifulSoup(html_text, "lxml")
        tables = soup.find_all("table")
        if not tables:
            return {}
        main = max(tables, key=lambda t: len(t.find_all("tr")))
        rows = main.find_all("tr")
        if len(rows) < 3:
            return {}

        # 建立 row_name → cells
        row_data = {}
        for row in rows:
            cells = [td.get_text(" ", strip=True) for td in row.find_all(["th", "td"])]
            if cells and cells[0].strip() and cells[0].strip() != "":
                row_data[cells[0].strip()] = cells

        def _find_row(*kw_sets):
            for kws in kw_sets:
                for name, cells in row_data.items():
                    if all(kw in name for kw in kws):
                        return cells
            return None

        rev_row = _find_row(["營業收入"])
        gp_row  = _find_row(["營業毛利（毛損）淨額"], ["營業毛利（毛損）"], ["營業毛利"])
        opi_row = _find_row(["營業利益（損失）"], ["營業利益"])
        eps_row = _find_row(["基本每股盈餘"])

        def _col(cells, ci):
            if cells and ci < len(cells):
                return _parse_num(cells[ci])
            return None

        # 取 YTD 累計值（col 1~4 對應 Q1/Q1+Q2/Q1+Q2+Q3/Q1+Q2+Q3+Q4）
        ytd = [{} for _ in range(5)]  # index 1~4
        for i in range(1, 5):
            ytd[i] = {
                "rev": _col(rev_row, i),
                "gp":  _col(gp_row,  i),
                "opi": _col(opi_row, i),
                "eps": _col(eps_row, i),
            }

        # 差值取得個別季度，組裝結果
        result = {}
        for q in range(1, 5):
            cur  = ytd[q]
            prev = ytd[q - 1] if q > 1 else {k: None for k in cur}
            if cur["rev"] is None:
                continue  # 此季資料未公布

            rev_q = _diff(cur["rev"], prev.get("rev"))
            gp_q  = _diff(cur["gp"],  prev.get("gp"))
            opi_q = _diff(cur["opi"], prev.get("opi"))
            eps_q = _diff(cur["eps"], prev.get("eps"))

            rev_B   = round(rev_q / 1_000_000, 2) if rev_q else None
            gm_pct  = round(gp_q  / rev_q * 100, 1) if (gp_q  is not None and rev_q) else None
            opi_pct = round(opi_q / rev_q * 100, 1) if (opi_q is not None and rev_q) else None
            eps_r   = round(eps_q, 2) if eps_q is not None else None

            result[f"{west_yr}Q{q}"] = {
                "revenue":          rev_B,
                "gross_margin":     gm_pct,
                "operating_margin": opi_pct,
                "eps":              eps_r,
            }
        return result

    # ── 主流程：每次抓一年的四季資料，取近 3 年 ────────────────────────────
    aggregated = {}  # label → {revenue, gross_margin, operating_margin, eps}

    now = datetime.now()
    cur_roc = now.year - 1911

    for host in MOPS_HOSTS:
        try:
            sess = req_mod.Session()
            sess.verify = verify
            sess.headers.update(HEADERS)
            sess.get(f"{host}/mops/web/t163sb15", timeout=timeout)

            for roc_delta in range(3):  # 本年 + 前 2 年，最多涵蓋約 12 季
                roc_yr = cur_roc - roc_delta
                html = _fetch_year(sess, host, roc_yr)
                if html:
                    parsed = _parse_t163sb15(html, roc_yr + 1911)
                    aggregated.update(parsed)
                    if logger:
                        logger.debug(f"fetch_mops_financials year {roc_yr}: {list(parsed.keys())}")
                time.sleep(0.3)

            if aggregated:
                break  # 取得數據，不需嘗試其他 host
        except Exception as e:
            if logger:
                logger.debug(f"fetch_mops_financials host {host}: {e}")
            continue

    if not aggregated:
        if logger:
            logger.debug(f"fetch_mops_financials: {code} 無法取得任何損益資料")
        return {}

    # 排序並只保留最近 8 季
    def _label_sort_key(lbl):
        m = re.match(r'(\d{4})Q(\d)', lbl)
        return (int(m.group(1)), int(m.group(2))) if m else (0, 0)

    sorted_labels = sorted(aggregated.keys(), key=_label_sort_key)[-8:]

    revenue_out = [aggregated[l].get("revenue")          for l in sorted_labels]
    gm_out      = [aggregated[l].get("gross_margin")     for l in sorted_labels]
    opi_out     = [aggregated[l].get("operating_margin") for l in sorted_labels]
    eps_out     = [aggregated[l].get("eps")              for l in sorted_labels]

    if any(v is not None for v in revenue_out + gm_out + eps_out):
        if logger:
            logger.info(f"✅ fetch_mops_financials: {code} 取得 {len(sorted_labels)} 季財報（MOPS t163sb15）")
        result = {
            "labels":           sorted_labels,
            "revenue":          revenue_out,
            "gross_margin":     gm_out,
            "operating_margin": opi_out,
            "eps":              eps_out,
            "source":           "MOPS",
        }
        _cache_set(ck, result, "mops_fin")
        return result

    if logger:
        logger.warning(f"fetch_mops_financials parse 失敗 ({code}): 所有數值皆為 None")
    return {}


def _compute_fin_deltas(fin_data: dict) -> list:
    """從 MOPS 財報時間序列計算 QoQ% 與 YoY% 差異值。

    回傳 list[dict]，每筆為一季的完整數據::

        {
          "label": "2025Q4",
          "revenue": 10.2,           # 十億 NT$
          "revenue_qoq": 5.3,        # %
          "revenue_yoy": 12.1,       # %
          "gross_margin": 53.2,      # %
          "gm_change_qoq": 1.5,     # ppt
          "gm_change_yoy": 2.1,     # ppt
          "operating_margin": 42.1,  # %
          "om_change_qoq": 0.8,     # ppt
          "om_change_yoy": 1.2,     # ppt
          "eps": 13.2,
          "eps_qoq": 4.5,           # %
          "eps_yoy": 18.3,          # %
        }
    """
    if not fin_data or not fin_data.get("labels"):
        return []

    labels  = fin_data["labels"]
    rev     = fin_data.get("revenue", [])
    gm      = fin_data.get("gross_margin", [])
    om      = fin_data.get("operating_margin", [])
    eps     = fin_data.get("eps", [])
    n = len(labels)

    def _pct_chg(cur, prev):
        if cur is None or prev is None or prev == 0:
            return None
        return round((cur - prev) / abs(prev) * 100, 1)

    def _ppt_chg(cur, prev):
        if cur is None or prev is None:
            return None
        return round(cur - prev, 1)

    def _get(arr, i):
        return arr[i] if i < len(arr) else None

    # 建立 label → index 對映，方便找 YoY 對應季
    label_idx = {lbl: i for i, lbl in enumerate(labels)}

    def _yoy_label(lbl):
        m = re.match(r'(\d{4})Q(\d)', lbl)
        if m:
            return f"{int(m.group(1)) - 1}Q{m.group(2)}"
        return None

    result = []
    for i, lbl in enumerate(labels):
        row = {"label": lbl}
        cur_rev = _get(rev, i)
        cur_gm  = _get(gm, i)
        cur_om  = _get(om, i)
        cur_eps = _get(eps, i)

        row["revenue"]          = cur_rev
        row["gross_margin"]     = cur_gm
        row["operating_margin"] = cur_om
        row["eps"]              = cur_eps

        # QoQ (vs 前一季)
        if i > 0:
            row["revenue_qoq"]    = _pct_chg(cur_rev, _get(rev, i - 1))
            row["gm_change_qoq"]  = _ppt_chg(cur_gm,  _get(gm,  i - 1))
            row["om_change_qoq"]  = _ppt_chg(cur_om,  _get(om,  i - 1))
            row["eps_qoq"]        = _pct_chg(cur_eps, _get(eps, i - 1))

        # YoY (vs 去年同期)
        yoy_lbl = _yoy_label(lbl)
        if yoy_lbl and yoy_lbl in label_idx:
            yi = label_idx[yoy_lbl]
            row["revenue_yoy"]    = _pct_chg(cur_rev, _get(rev, yi))
            row["gm_change_yoy"]  = _ppt_chg(cur_gm,  _get(gm,  yi))
            row["om_change_yoy"]  = _ppt_chg(cur_om,  _get(om,  yi))
            row["eps_yoy"]        = _pct_chg(cur_eps, _get(eps, yi))

        result.append(row)
    return result


def _format_fin_context(fin_data: dict) -> str:
    """將 MOPS 財報 + 預計算差異值格式化為可注入 prompt 的結構化文字。"""
    deltas = _compute_fin_deltas(fin_data)
    if not deltas:
        return ""

    def _f(v, suffix=""):
        return f"{v}{suffix}" if v is not None else "—"
    def _fs(v, suffix="%"):
        if v is None:
            return "—"
        return f"{'+' if v > 0 else ''}{v}{suffix}"

    lines = ["[MOPS 季度財務數據（預計算，數值已驗證）]"]
    lines.append("季度 | 營收(億) | QoQ% | YoY% | 毛利率 | Δ QoQ | Δ YoY | 營益率 | Δ QoQ | Δ YoY | EPS | QoQ% | YoY%")
    lines.append("---|---|---|---|---|---|---|---|---|---|---|---|---")

    for d in deltas:
        rev_str = f"{d['revenue'] * 10:.0f}" if d.get('revenue') is not None else "—"
        lines.append(
            f"{d['label']} | "
            f"{rev_str} | "
            f"{_fs(d.get('revenue_qoq'))} | "
            f"{_fs(d.get('revenue_yoy'))} | "
            f"{_f(d.get('gross_margin'), '%')} | "
            f"{_fs(d.get('gm_change_qoq'), 'ppt')} | "
            f"{_fs(d.get('gm_change_yoy'), 'ppt')} | "
            f"{_f(d.get('operating_margin'), '%')} | "
            f"{_fs(d.get('om_change_qoq'), 'ppt')} | "
            f"{_fs(d.get('om_change_yoy'), 'ppt')} | "
            f"{_f(d.get('eps'))} | "
            f"{_fs(d.get('eps_qoq'))} | "
            f"{_fs(d.get('eps_yoy'))}"
        )

    lines.append("")
    lines.append("以上數值由 MOPS IFRS 財報直接計算，請直接引用這些已驗證的數據，不要自行重新計算。")
    return "\n".join(lines)


_FINMIND_LAST_CALL: float = 0.0
_FINMIND_MIN_INTERVAL: float = 2.0  # 秒

def _finmind_throttle():
    """全域速率控制：確保 FinMind API 呼叫間隔 ≥ 2 秒。"""
    global _FINMIND_LAST_CALL
    elapsed = time.time() - _FINMIND_LAST_CALL
    if elapsed < _FINMIND_MIN_INTERVAL:
        time.sleep(_FINMIND_MIN_INTERVAL - elapsed)
    _FINMIND_LAST_CALL = time.time()


def fetch_monthly_revenue(stock_code: str, months: int = 12, token: str = "",
                           logger=None) -> dict:
    """
    取得近 months 個月台股月營收（FinMind API，免費 tier 無需 token）。
    回傳格式：
      { "labels": ["2025-03", ...], "revenue": [2345.6, ...], "yoy": [12.3, ...] }
      revenue 單位：百萬台幣（million NTD）；yoy 為 YoY %，無前一年同期資料時為 null。
    失敗時回傳 {}。
    """
    ck = _cache_key("monthly_rev", stock_code, datetime.now().strftime("%Y-%m-%d"))
    cached = _cache_get(ck, max_age_hours=6)
    if cached is not None:
        if logger:
            logger.info(f"💾 [{stock_code}] 月營收（快取）{len(cached.get('labels', []))} 個月")
        return cached
    _finmind_throttle()
    try:
        import requests as req_mod
    except ImportError:
        return {}
    try:
        # 多抓 13 個月以便計算 YoY（需前一年同期資料）
        need_months = months + 13
        from datetime import timedelta as _td
        start_date = (datetime.now() - _td(days=need_months * 31)).strftime("%Y-%m-01")
        params = {
            "dataset": "TaiwanStockMonthRevenue",
            "data_id": stock_code,
            "start_date": start_date,
        }
        if token:
            params["token"] = token
        r = None
        for _attempt in range(3):
            r = req_mod.get(
                "https://api.finmindtrade.com/api/v4/data",
                params=params,
                timeout=15,
            )
            if r.status_code == 429:
                _wait = 2 ** _attempt * 5
                if logger:
                    logger.debug(f"fetch_monthly_revenue 429，{_wait}s 後重試 ({stock_code})")
                time.sleep(_wait)
                continue
            break
        if not r or not r.ok:
            if logger:
                logger.debug(f"fetch_monthly_revenue HTTP {r.status_code if r else 'N/A'} ({stock_code})")
            return {}
        payload = r.json()
        if payload.get("status") != 200 or not payload.get("data"):
            return {}
        rows = sorted(payload["data"], key=lambda x: x["date"])
        # Build lookup using revenue_year + revenue_month (not date field which is report date)
        # e.g. date='2026-02-01', revenue_year=2026, revenue_month=1 → label='2026-01'
        current_label = datetime.now().strftime("%Y-%m")
        rev_map: dict = {}
        for row in rows:
            ry = row.get("revenue_year")
            rm = row.get("revenue_month")
            if ry and rm:
                label = f"{int(ry):04d}-{int(rm):02d}"
            else:
                label = row["date"][:7]  # fallback
            if label == current_label:
                continue  # skip current month (incomplete data)
            rev_map[label] = float(row.get("revenue") or 0)
        # 取最近 months 個月
        all_labels = sorted(rev_map.keys())
        recent = all_labels[-months:] if len(all_labels) >= months else all_labels
        labels_out, revenue_out, yoy_out = [], [], []
        for label in recent:
            yr, mo = int(label[:4]), int(label[5:7])
            prev_label = f"{yr - 1}-{mo:02d}"
            rev_now  = rev_map[label]
            rev_prev = rev_map.get(prev_label)
            yoy = round((rev_now / rev_prev - 1) * 100, 1) if rev_prev and rev_prev != 0 else None
            labels_out.append(label)
            revenue_out.append(round(rev_now / 1_000_000, 1))  # 元 → 百萬元
            yoy_out.append(yoy)
        if not labels_out:
            return {}
        # 資料新鮮度警示：若最後一筆月份距今超過 45 天，表示資料可能已過時
        try:
            _last_lbl = labels_out[-1]
            _last_yr, _last_mo = int(_last_lbl[:4]), int(_last_lbl[5:7])
            _last_date = datetime(_last_yr, _last_mo, 1)
            _data_age = (datetime.now() - _last_date).days
            if _data_age > 45 and logger:
                logger.warning(
                    f"⚠ [{stock_code}] 月營收資料最後一筆為 {_last_lbl}，"
                    f"距今 {_data_age} 天，可能尚未公布最新月份。"
                )
        except Exception:
            _data_age = None
        result = {"labels": labels_out, "revenue": revenue_out, "yoy": yoy_out,
                  "data_age_days": _data_age}
        _cache_set(ck, result, "monthly_rev")
        return result
    except Exception as e:
        if logger:
            logger.debug(f"fetch_monthly_revenue 失敗 ({stock_code}): {e}")
        return {}


def fetch_finmind_industry_peers(code: str, token: str = "", logger=None,
                                  max_peers: int = 20) -> list:
    """
    從 FinMind TaiwanStockInfo 取得同產業股票列表。
    回傳 [{"code": "2330", "name": "台積電"}, ...] (不含自身，最多 max_peers 筆)。
    失敗時回傳 []。

    免費 tier 無需 token；有 token 時 rate limit 較寬。
    """
    try:
        import requests as req_mod
    except ImportError:
        return []
    try:
        params = {"dataset": "TaiwanStockInfo"}
        if token:
            params["token"] = token
        r = req_mod.get(
            "https://api.finmindtrade.com/api/v4/data",
            params=params,
            timeout=20,
        )
        if not r.ok:
            if logger:
                logger.debug(f"fetch_finmind_industry_peers HTTP {r.status_code}")
            return []
        data = r.json().get("data", [])
        if not data:
            return []
        # 找目標公司的產業別
        target = next((d for d in data if str(d.get("stock_id", "")) == str(code)), None)
        if not target:
            if logger:
                logger.debug(f"TaiwanStockInfo 找不到 {code}")
            return []
        industry = target.get("industry_category", "").strip()
        if not industry:
            return []
        peers = [
            {"code": str(d["stock_id"]), "name": d.get("stock_name", "")}
            for d in data
            if d.get("industry_category", "").strip() == industry
            and str(d.get("stock_id", "")) != str(code)
            and str(d.get("stock_id", "")).isdigit()   # 只取有編號的上市/上櫃股
        ]
        if logger:
            logger.info(f"TaiwanStockInfo: {code} 同產業「{industry}」共 {len(peers)} 支，取前 {max_peers}")
        return peers[:max_peers]
    except Exception as e:
        if logger:
            logger.debug(f"fetch_finmind_industry_peers 失敗: {e}")
        return []


# ── TWSE 估值指標（P/E、P/B、殖利率）──────────────────────────────────────────

_TWSE_VALUATION_CACHE: dict = {}  # 全市場每日快取（一次抓取所有股票）
_TWSE_NAME_TO_CODE: dict = {}    # 公司名→代碼映射（供競品估值查詢用）

def _fetch_twse_valuation_all(logger=None, verify=True) -> dict:
    """抓取 TWSE 全市場 P/E、P/B、殖利率（每日更新）。回傳 {code: {pe, pb, dy}}。"""
    global _TWSE_VALUATION_CACHE, _TWSE_NAME_TO_CODE
    if _TWSE_VALUATION_CACHE:
        return _TWSE_VALUATION_CACHE
    ck = _cache_key("twse_val_all", datetime.now().strftime("%Y-%m-%d"))
    cached = _cache_get(ck, max_age_hours=12)
    if cached:
        _TWSE_VALUATION_CACHE = cached
        # 從快取重建 name→code 映射
        for _c, _v in cached.items():
            _n = _v.get("name", "")
            if _n:
                _TWSE_NAME_TO_CODE[_n] = _c
        return cached
    try:
        import requests as req_mod
        url = "https://openapi.twse.com.tw/v1/exchangeReport/BWIBBU_ALL"
        r = req_mod.get(url, timeout=15, verify=verify)
        if not r.ok:
            if logger:
                logger.debug(f"TWSE 估值 API HTTP {r.status_code}")
            return {}
        data = r.json()
        result = {}
        for row in data:
            code = str(row.get("Code", "")).strip()
            if not code:
                continue
            def _pf(v):
                try:
                    return float(v) if v and str(v).strip() not in ("-", "", "–") else None
                except (ValueError, TypeError):
                    return None
            _name = str(row.get("Name", "")).strip()
            result[code] = {
                "pe": _pf(row.get("PEratio")),
                "pb": _pf(row.get("PBratio")),
                "dy": _pf(row.get("DividendYield")),
                "name": _name,
            }
            if _name:
                _TWSE_NAME_TO_CODE[_name] = code
        if result:
            _cache_set(ck, result, "twse_val")
            _TWSE_VALUATION_CACHE = result
            if logger:
                logger.info(f"✅ TWSE 估值資料取得 {len(result)} 檔")
        return result
    except Exception as e:
        if logger:
            logger.debug(f"TWSE 估值 API 失敗: {e}")
        return {}


def fetch_twse_valuation(code: str, logger=None, verify=True) -> dict:
    """
    取得單一股票的估值指標。
    回傳：{"pe": 25.3, "pb": 4.1, "dy": 2.5, "name": "..."} 或 {}。
    """
    all_val = _fetch_twse_valuation_all(logger, verify=verify)
    return all_val.get(str(code).strip(), {})


def _compute_forward_valuation(fin_data: dict, valuation: dict) -> dict:
    """用最近 1 季 EPS 年化推算前瞻估值，並保留 trailing 估值做對比。

    回傳 valuation dict 的擴充副本，新增欄位：
      - latest_q_eps / latest_q_label：最近一季 EPS 及季度名
      - annualized_eps：最近一季 EPS × 4
      - trailing_4q_eps：近四季 EPS 合計
      - pe_forward：以年化 EPS 推算的前瞻 PE
    """
    result = dict(valuation)  # 保留原始 PE/PB/DY
    eps_list = fin_data.get("eps", [])
    labels = fin_data.get("labels", [])
    if not eps_list or not labels:
        return result

    # 取得有效 EPS（排除 None）
    valid_eps = [(lbl, ep) for lbl, ep in zip(labels, eps_list) if ep is not None]
    if not valid_eps:
        return result

    # 最近一季
    latest_label, latest_eps = valid_eps[-1]
    result["latest_q_eps"] = latest_eps
    result["latest_q_label"] = latest_label
    result["annualized_eps"] = latest_eps * 4

    # 近四季合計（TTM）
    recent_4q = [ep for _, ep in valid_eps[-4:]]
    trailing_eps = sum(recent_4q)
    result["trailing_4q_eps"] = trailing_eps
    result["trailing_4q_count"] = len(recent_4q)

    # 前瞻 PE 推算：price ≈ trailing_PE × trailing_EPS → forward_PE = price / annualized_EPS
    pe_trailing = valuation.get("pe")
    if pe_trailing and trailing_eps and latest_eps and latest_eps > 0:
        implied_price = pe_trailing * trailing_eps
        result["pe_forward"] = implied_price / (latest_eps * 4)
    elif pe_trailing and latest_eps and latest_eps > 0 and len(recent_4q) < 4:
        # 不足四季時，直接用 trailing PE 做近似
        result["pe_forward"] = pe_trailing

    return result


def _fetch_peer_valuations(
    competitors: list, peers: list, stock_code: str,
    stock_name: str = "", logger=None
) -> list:
    """查找競品估值，回傳結構化列表。

    支援 settings.yaml peers 格式：
      - "公司名(4位代碼)"               → TWSE 查詢
      - "公司名(海外Ticker): PE=xx, PB=xx, DY=xx"  → 手動海外估值

    Returns:
        [{"name": "中華精測", "code": "6510", "pe": 30.2, "pb": 5.1, "dy": 1.5}, ...]
    """
    all_val = _TWSE_VALUATION_CACHE or {}
    name_map = dict(_TWSE_NAME_TO_CODE) if _TWSE_NAME_TO_CODE else {}
    peer_codes = {}  # {display_name: code}
    foreign_peers = []  # 手動指定的海外同業

    # 1. settings.yaml peers（支援擴展格式）
    for p in (peers or []):
        p_str = str(p).strip()
        # 擴展格式: "Name(Ticker): PE=xx, PB=xx, DY=xx"
        _m_ext = re.match(r'(.+?)\(([^)]+)\)\s*:\s*(.*)', p_str)
        if _m_ext:
            _p_name = _m_ext.group(1).strip()
            _p_code = _m_ext.group(2).strip()
            _p_metrics = _m_ext.group(3).strip()
            if _p_code == str(stock_code):
                continue
            if re.fullmatch(r'\d{4}', _p_code):
                peer_codes[_p_name] = _p_code
            else:
                entry = {"name": _p_name, "code": _p_code, "foreign": True}
                for kv in re.finditer(r'(PE|PB|DY)\s*=\s*([\d.]+)', _p_metrics, re.IGNORECASE):
                    entry[kv.group(1).lower()] = float(kv.group(2))
                foreign_peers.append(entry)
            continue
        # 基本格式: "公司名(4位代碼)"
        _m = re.match(r'(.+?)\((\d{4})\)', p_str)
        if _m and _m.group(2) != str(stock_code):
            peer_codes[_m.group(1)] = _m.group(2)

    # 2. AI 提取的 competitors → TWSE name→code 映射
    for comp in (competitors or []):
        if comp in peer_codes or comp == stock_name:
            continue
        if comp in name_map:
            _code = name_map[comp]
            if _code != str(stock_code):
                peer_codes[comp] = _code
            continue
        # 模糊匹配：優先選最長交集的 TWSE 名稱（避免「聯發」搶先匹配「聯發科」）
        _best_name, _best_code, _best_score = "", "", 0
        for twse_name, twse_code in name_map.items():
            if twse_code == str(stock_code):
                continue
            if len(comp) < 2:
                continue
            if comp in twse_name:
                _score = len(comp) * 10 + len(twse_name)
                if twse_name == comp:
                    _score += 1000
                if _score > _best_score:
                    _best_name, _best_code, _best_score = twse_name, twse_code, _score
            elif twse_name in comp:
                _score = len(twse_name) * 10
                if _score > _best_score:
                    _best_name, _best_code, _best_score = twse_name, twse_code, _score
        if _best_code:
            peer_codes[comp] = _best_code
            if logger:
                logger.debug(f"🔗 同業模糊匹配「{comp}」→「{_best_name}」({_best_code})")
        elif logger:
            logger.debug(f"⚠ 同業「{comp}」未找到 TWSE 代碼，跳過估值比較")

    # 3. 組裝 TWSE 同業估值
    result = []
    for disp_name, p_code in list(peer_codes.items())[:5]:
        v = all_val.get(p_code, {})
        if not v:
            if logger:
                logger.debug(f"⚠ 同業 {disp_name}({p_code}) 無 TWSE 估值資料")
            continue
        entry = {"name": v.get("name", disp_name), "code": p_code}
        if v.get("pe") is not None:
            entry["pe"] = v["pe"]
        if v.get("pb") is not None:
            entry["pb"] = v["pb"]
        if v.get("dy") is not None:
            entry["dy"] = v["dy"]
        if entry.get("pe") is not None or entry.get("pb") is not None:
            result.append(entry)

    # 4. 附加手動海外同業
    for fp in foreign_peers:
        if len(result) >= 5:
            break
        entry = {"name": fp["name"], "code": fp["code"], "foreign": True}
        for k in ("pe", "pb", "dy"):
            if fp.get(k) is not None:
                entry[k] = fp[k]
        if entry.get("pe") is not None or entry.get("pb") is not None:
            result.append(entry)

    return result


def _build_peer_valuation_context(
    competitors: list, peers: list, stock_code: str,
    stock_name: str = "", logger=None
) -> str:
    """格式化同業估值為 prompt 文字（內部使用 _fetch_peer_valuations）。"""
    peer_list = _fetch_peer_valuations(competitors, peers, stock_code, stock_name, logger=logger)
    if not peer_list:
        return ""
    lines = []
    for p in peer_list:
        parts = []
        if p.get("pe") is not None:
            parts.append(f"PE {p['pe']:.1f}x")
        if p.get("pb") is not None:
            parts.append(f"PB {p['pb']:.1f}x")
        if p.get("dy") is not None:
            parts.append(f"殖利率 {p['dy']:.1f}%")
        if parts:
            lines.append(f"  {p['name']}({p['code']}): {' | '.join(parts)}")
    if not lines:
        return ""
    if logger:
        logger.info(f"📊 同業估值比較：{len(lines)} 檔")
    return "同業估值比較：\n" + "\n".join(lines)


# ── 專家級競品研究 ─────────────────────────────────────────────────────


def _fetch_competitor_intel(
    peer_list: list, main_stock_code: str, main_stock_name: str,
    cfg: dict, logger=None, max_peers: int = 3,
) -> list:
    """為每個同業取得 MOPS 法說 PDF 摘要 + 財報數據 + 近期新聞 + 產品技術文章。"""
    import requests as _req
    try:
        import feedparser as _fp
    except ImportError:
        _fp = None
    try:
        from lxml import html as _lxh
        from readability import Document as _Doc
    except ImportError:
        _lxh, _Doc = None, None
    verify = cfg.get("verify_ssl", False)
    timeout = cfg.get("timeout_sec", 15)
    s_cfg = cfg.get("summarizer", {})
    gemini_key = s_cfg.get("gemini_vision_key", "") or s_cfg.get("api_key", "")
    gemini_model = s_cfg.get("gemini_model", "gemini-2.5-flash")
    fallback_models = s_cfg.get("gemini_fallback_models", [])

    results = []
    for peer in peer_list[:max_peers]:
        p_code = peer.get("code", "")
        p_name = peer.get("name", "")
        is_foreign = peer.get("foreign", False)
        if not p_code or p_code == str(main_stock_code):
            continue

        intel = {"name": p_name, "code": p_code, "foreign": is_foreign}
        if peer.get("pe") is not None:
            intel["pe"] = peer["pe"]
        if peer.get("pb") is not None:
            intel["pb"] = peer["pb"]
        if peer.get("dy") is not None:
            intel["dy"] = peer["dy"]

        # --- MOPS 法說 PDF（僅 TWSE 4 碼） ---
        mops_summary = []
        if not is_foreign and re.fullmatch(r'\d{4}', p_code):
            try:
                mops_items = fetch_mops_ic(p_code, months_back=6, timeout=timeout,
                                           verify=verify, logger=logger)
                pdf_item = None
                for mi in (mops_items or []):
                    url = mi.get("url", "")
                    if url.lower().split("?")[0].endswith(".pdf"):
                        pdf_item = mi
                        break
                if pdf_item:
                    text, pdf_bytes = fetch_and_extract_text(
                        pdf_item["url"], _req, _lxh, _Doc,
                        timeout=timeout, verify=verify, logger=logger)
                    _comp_sum_prompt = (
                        f"你是台灣法人投研分析師。請將以下 {p_name} 的法說簡報 PDF "
                        f"摘要為 12-15 條重點（繁體中文），每條以「•」開頭。\n"
                        f"請特別重視以下面向（各至少 1-2 條）：\n"
                        f"A. 各產品線營收佔比 % 與 YoY 變化\n"
                        f"B. 核心技術/製程節點/架構（如幾 nm、封裝方式、IP 特色）\n"
                        f"C. 主力產品的具體規格（頻率、功耗、面積、通道數、pin count 等可量化指標）\n"
                        f"D. 技術路線圖：下一代產品時程、預期性能改善幅度\n"
                        f"E. 客戶導入（design-in）或量產進度、重要 qualification 狀態\n"
                        f"F. 研發投入方向與資本支出重點\n"
                        f"G. 營收/毛利率/EPS 數據、前瞻指引\n"
                        f"直接輸出重點，不要開場白。"
                    )
                    _comp_raw = ""
                    if pdf_bytes and gemini_key and gemini_key.startswith("AIza"):
                        _comp_raw = _gemini_call_with_docs(
                            _comp_sum_prompt, gemini_key, gemini_model,
                            pdf_bytes_list=[pdf_bytes],
                            fallback_models=fallback_models,
                            logger=logger, temperature=0.2, max_tokens=4000)
                    if not _comp_raw and (pdf_bytes or text):
                        _comp_text = text if text else _pdf_to_text(pdf_bytes, logger)
                        if _comp_text and len(_comp_text) > 100:
                            _fb_eng = s_cfg.get("engine", "").lower()
                            _fb_key = s_cfg.get("api_key", "")
                            _fb_model = s_cfg.get("model", "")
                            _fb_url = s_cfg.get("base_url", "")
                            if _fb_eng and _fb_key and _fb_eng != "gemini":
                                _comp_raw = _openai_compat_call(
                                    _comp_sum_prompt + "\n\n" + _comp_text[:15000],
                                    _fb_url, _fb_key, _fb_model, logger,
                                    temperature=0.2, max_tokens=4000,
                                    engine_name=_fb_eng)
                                if _comp_raw and logger:
                                    logger.info(f"🔄 [{p_code}] 競品 PDF 改用 {_fb_eng} 文字摘要")
                    if _comp_raw:
                        for ln in _comp_raw.splitlines():
                            ln = ln.strip().lstrip("•-*").strip()
                            if ln and len(ln) > 10:
                                mops_summary.append(ln)
                                if len(mops_summary) >= 15:
                                    break
                        if logger and mops_summary:
                            logger.info(f"📄 [{p_code}] 競品 PDF 摘要 {len(mops_summary)} 條")
                    elif text and len(text) > 100:
                        for ln in text.splitlines()[:10]:
                            ln = ln.strip()
                            if ln and len(ln) > 15:
                                mops_summary.append(ln[:200])
            except Exception as e:
                if logger:
                    logger.debug(f"競品 MOPS 取得失敗 ({p_code}): {e}")
        intel["mops_summary"] = mops_summary

        # --- MOPS 季度財報 ---
        fin_context = ""
        if not is_foreign and re.fullmatch(r'\d{4}', p_code):
            try:
                fin_data = fetch_mops_financials(p_code, verify=verify, logger=logger)
                if fin_data:
                    fin_context = _format_fin_context(fin_data)
            except Exception as e:
                if logger:
                    logger.debug(f"競品財報取得失敗 ({p_code}): {e}")
        intel["fin_context"] = fin_context

        # --- Google News RSS ---
        news_bullets = []
        if _fp:
            try:
                q = f'("{p_name}" OR "{p_code}") AND ("法說" OR "財報" OR "營收")'
                rss_url = google_news_rss_url(q, cfg.get("lang", "zh"))
                feed = _parse_feed(rss_url, _req, _fp, verify, timeout)
                for entry in getattr(feed, "entries", [])[:3]:
                    title = getattr(entry, "title", "")
                    if title:
                        news_bullets.append(title.strip()[:150])
            except Exception as e:
                if logger:
                    logger.debug(f"競品新聞搜尋失敗 ({p_code}): {e}")
        intel["news_bullets"] = news_bullets

        # --- 產品技術專題 Web Search ---
        product_web = []
        excluded = cfg.get("sources", {}).get("excluded_domains", []) or []
        if _fp:
            _prod_queries = [
                f'"{p_name}" 產品 技術 規格 製程 架構 效能',
                f'"{main_stock_name}" "{p_name}" 比較 技術 產品 競爭',
            ]
            for pq in _prod_queries:
                try:
                    rss_url = google_news_rss_url(pq, cfg.get("lang", "zh"))
                    feed = _parse_feed(rss_url, _req, _fp, verify, timeout)
                    for entry in getattr(feed, "entries", [])[:2]:
                        title = getattr(entry, "title", "")
                        url = getattr(entry, "link", "") or ""
                        if not title or not url.strip():
                            continue
                        if _is_excluded(url.strip(), excluded):
                            continue
                        if title in [x.get("title") for x in product_web]:
                            continue
                        snippet = re.sub(r"<[^>]+>", " ",
                                         getattr(entry, "summary", "") or "")
                        snippet = re.sub(r"\s+", " ", snippet).strip()
                        full_text = ""
                        if _lxh and _Doc:
                            try:
                                full_text, _ = fetch_and_extract_text(
                                    url.strip(), _req, _lxh, _Doc,
                                    timeout=timeout, verify=verify, logger=logger)
                                full_text = (full_text or "")[:3000]
                            except Exception:
                                pass
                        product_web.append({
                            "title": title.strip()[:150],
                            "text": full_text if full_text else snippet[:500],
                        })
                        if len(product_web) >= 3:
                            break
                except Exception:
                    continue
                if len(product_web) >= 3:
                    break
        intel["product_web"] = product_web
        if logger and product_web:
            logger.info(f"🔍 [{p_code}] 競品產品技術文章 {len(product_web)} 篇")

        results.append(intel)
        time.sleep(0.5)

    return results


def _fetch_market_research_web(
    stock_name: str, stock_code: str, comp_names: list,
    cfg: dict, logger=None, max_chars: int = 12000, max_articles: int = 5,
) -> str:
    """搜尋產業規模/供應鏈/法規等市場研究資料。失敗回傳空字串。"""
    import requests as _req
    try:
        import feedparser as _fp
    except ImportError:
        return ""
    try:
        from lxml import html as _lxh
        from readability import Document as _Doc
    except ImportError:
        _lxh, _Doc = None, None

    verify = cfg.get("verify_ssl", False)
    timeout = cfg.get("timeout_sec", 15)
    lang = cfg.get("lang", "zh")
    excluded = cfg.get("sources", {}).get("excluded_domains", []) or []

    queries = [
        f'"{stock_name}" 產業規模 市場 TAM 趨勢 成長',
        f'"{stock_name}" 供應鏈 上下游 客戶 供應商',
    ]
    if comp_names:
        queries.append(
            f'"{stock_name}" "{comp_names[0]}" 市佔率 產業 競爭格局')
        # 產品技術深度搜尋
        queries.append(
            f'"{stock_name}" 產品 技術規格 架構 效能 比較 評測')
        queries.append(
            f'"{stock_name}" "{comp_names[0]}" 產品 規格 性能 對比')
    queries.append(f'{stock_code} 產業分析 法規 風險 政策')

    all_entries = []
    seen_urls = set()
    for q in queries:
        try:
            rss_url = google_news_rss_url(q, lang)
            fp = _parse_feed(rss_url, _req, _fp, verify, timeout)
            for e in getattr(fp, "entries", [])[:4]:
                link = getattr(e, "link", "") or ""
                real_url = link.strip()
                if not real_url or real_url in seen_urls:
                    continue
                if _is_excluded(real_url, excluded):
                    continue
                seen_urls.add(real_url)
                src = getattr(e, "source", None)
                source_name = (src.get("title") if isinstance(src, dict)
                               else None) or _source_name(real_url, "Web")
                raw_snippet = getattr(e, "summary", "") or ""
                clean_snippet = re.sub(r"<[^>]+>", " ", raw_snippet)
                clean_snippet = re.sub(r"\s+", " ", clean_snippet).strip()
                all_entries.append({
                    "title": getattr(e, "title", ""),
                    "url": real_url,
                    "source_name": source_name,
                    "snippet": clean_snippet,
                })
        except Exception:
            continue

    if not all_entries:
        return ""

    per_art = max_chars // max(max_articles, 1)
    parts = []
    for idx, entry in enumerate(all_entries[:max_articles]):
        text = ""
        if _lxh and _Doc:
            try:
                text, _ = fetch_and_extract_text(
                    entry["url"], _req, _lxh, _Doc,
                    timeout=timeout, verify=verify, logger=logger)
                if text:
                    text = text[:per_art]
            except Exception:
                text = ""
        if not text:
            text = entry.get("snippet", "")[:500]
        if not text:
            continue
        parts.append(
            f"[{entry['source_name']}] {entry['title']}\n{text}")

    if not parts:
        return ""
    result = "\n---\n".join(parts)
    if len(result) > max_chars:
        result = result[:max_chars] + "\n...(已截斷)"
    if logger:
        logger.info(f"🌐 市場研究網路搜尋取得 {len(parts)} 篇")
    return result


_PEER_RESEARCH_SECTION_MAP = [
    ("core_tech",         "核心技術與架構比較",     "🔬"),
    ("product_spec",      "產品規格對標",           "📐"),
    ("tech_roadmap",      "技術路線圖與研發投入",   "🛣️"),
    ("financial_compare", "財務體質對決",           "📊"),
    ("moat",              "護城河與競爭壁壘",       "🏰"),
    ("supply_chain",      "供應鏈生態系",           "🔗"),
    ("positioning",       "市場定位與佔有率",       "🗺️"),
    ("regulatory",        "總經與法規風險",         "⚖️"),
    ("threats",           "威脅與機會總評",         "⚡"),
]

_PEER_RESEARCH_SECTION_KEYWORDS = {
    "core_tech":         ("核心技術", "架構比較"),
    "product_spec":      ("產品規格", "規格對標"),
    "tech_roadmap":      ("技術路線", "路線圖", "研發投入"),
    "financial_compare": ("財務體質", "財務對決"),
    "moat":              ("護城河", "競爭壁壘"),
    "supply_chain":      ("供應鏈",),
    "positioning":       ("市場定位", "佔有率"),
    "regulatory":        ("總經", "法規風險", "法規"),
    "threats":           ("威脅與機會", "威脅", "總評"),
}


def _generate_peer_research(
    main_stock: dict, competitor_intel: list,
    cfg: dict, logger=None,
) -> dict:
    """產出專家級競品研究報告。"""
    if not competitor_intel:
        return {}

    s_cfg = cfg.get("summarizer", {})
    gemini_key = s_cfg.get("gemini_vision_key", "") or s_cfg.get("api_key", "")
    gemini_model = s_cfg.get("gemini_model", "gemini-2.5-flash")
    fallback_models = s_cfg.get("gemini_fallback_models", [])

    m_code = main_stock.get("code", "")
    m_name = main_stock.get("name", "")

    # 組裝主角公司區塊
    m_bullets = main_stock.get("bullets", [])
    m_text = "\n".join(f"• {b}" for b in m_bullets[:15])
    m_fin = main_stock.get("fin_context", "")
    m_val = main_stock.get("val_ctx", "")

    prompt_parts = [
        f"你是台灣頂級投研機構的產業研究主管（Research Director），"
        f"正在撰寫 {m_name}({m_code}) 的競品深度研究報告。\n\n"
        f"⚠️ 嚴格規則：數字必須出自以下資料，找不到請寫「資料不足」。\n\n"
        f"=== 主角公司：{m_name} ({m_code}) ===\n"
        f"法說摘要：\n{m_text}\n",
    ]
    if m_fin:
        prompt_parts.append(f"\n{m_fin}\n")
    if m_val:
        prompt_parts.append(f"估值指標：{m_val}\n")

    comp_names = []
    for ci in competitor_intel:
        c_name = ci.get("name", "")
        c_code = ci.get("code", "")
        comp_names.append(c_name)
        prompt_parts.append(f"\n=== 競品：{c_name} ({c_code}) ===\n")
        if ci.get("mops_summary"):
            prompt_parts.append("法說摘要：\n" +
                                "\n".join(f"• {b}" for b in ci["mops_summary"][:10]) + "\n")
        if ci.get("fin_context"):
            prompt_parts.append(ci["fin_context"] + "\n")
        val_parts = []
        if ci.get("pe") is not None:
            val_parts.append(f"PE {ci['pe']:.1f}x")
        if ci.get("pb") is not None:
            val_parts.append(f"PB {ci['pb']:.1f}x")
        if ci.get("dy") is not None:
            val_parts.append(f"殖利率 {ci['dy']:.1f}%")
        if val_parts:
            prompt_parts.append(f"估值：{' | '.join(val_parts)}\n")
        if ci.get("news_bullets"):
            prompt_parts.append("近期新聞：\n" +
                                "\n".join(f"• {n}" for n in ci["news_bullets"]) + "\n")

    # 網路搜尋補充市場研究資料
    market_web = ""
    try:
        market_web = _fetch_market_research_web(
            m_name, m_code, comp_names, cfg, logger=logger)
    except Exception:
        pass
    if market_web:
        prompt_parts.append(
            f"\n=== 網路搜尋：產業/市場補充資料 ===\n{market_web}\n")

    # 注入產品技術 Web Search 資料
    for ci in competitor_intel:
        if ci.get("product_web"):
            c_name = ci.get("name", "")
            prompt_parts.append(
                f"\n=== {c_name} 產品技術補充資料（Web Search）===\n")
            for pw in ci["product_web"]:
                prompt_parts.append(f"[{pw['title']}]\n{pw['text'][:1500]}\n")

    _comp_str = "、".join(comp_names)
    prompt_parts.append(
        f"\n請用**繁體中文**輸出以下 9 個區塊，每條以「•」開頭。\n"
        f"⚠ 核心要求：具體性 > 全面性。每條 bullet 必須包含至少一個可驗證的數據點"
        f"（數字/型號/製程節點/客戶名/產品 SKU），空泛描述不合格。\n\n"

        f"1. 【核心技術與架構比較】(5-6 條)：\n"
        f"   - 各公司核心技術平台的世代差異（製程節點 nm、電路架構、封裝技術）\n"
        f"   - 關鍵效能指標正面對比（如：功耗效率 mW/MHz、頻寬密度 GB/s/mm²、"
        f"TOPS/W、良率水準、channel count 等——視產業選擇最相關的 2-3 個 KPI）\n"
        f"   - 自有 IP 核心佈局（CPU/GPU/NPU/PHY/Analog 等）與授權 IP 依賴度\n"
        f"   - 設計方法論差異（chiplet vs monolithic、先進封裝使用程度、"
        f"EDA 工具鏈差異）\n\n"

        f"2. 【產品規格對標】(5-6 條)：\n"
        f"   - 各公司前 2-3 大產品線的 head-to-head 規格比較"
        f"（盡量以表格式列出型號/規格/性能/價格）\n"
        f"   - 具體產品 SKU 的性能/功耗/面積三角（PPA）比較\n"
        f"   - ASP 定價策略差異：誰走高值策略、誰走量大策略，ASP 差距 % 估計\n"
        f"   - 品質認證差異（AEC-Q100 車規、IEC 醫療、MIL 軍工等）對市場准入的影響\n"
        f"   - 產品生命週期位置比較（哪些在 ramp-up、哪些已 mature、哪些在 EOL）\n\n"

        f"3. 【技術路線圖與研發投入】(4-5 條)：\n"
        f"   - 下一代產品預計量產時程比較（具體到哪一季）\n"
        f"   - 研發費用佔營收比重比較（R&D intensity）與投入方向差異\n"
        f"   - 關鍵技術轉進（新製程/新架構/新應用領域）誰領先、誰追趕\n"
        f"   - 專利數量與布局領域比較（若有資料）\n"
        f"   - 重要 design-in 客戶導入進度追蹤\n\n"

        f"4. 【財務體質對決】(4-5 條)：營收規模與成長率比較；"
        f"毛利率比較（定價能力 vs 成本控制）；ROE/現金流品質；資本支出強度。\n\n"
        f"5. 【護城河與競爭壁壘】(3-4 條)：客戶轉換成本（Lock-in 效應）；"
        f"規模經濟/網路效應；品牌/認證壁壘；生態系整合度。\n\n"
        f"6. 【供應鏈生態系】(3-4 條)：上游供應商依賴度；"
        f"下游客戶集中度與議價力；供應鏈風險（地緣政治、單一來源）。\n\n"
        f"7. 【市場定位與佔有率】(3-4 條)：目標市場定位（利基 vs 主流）；"
        f"市佔率趨勢；TAM/SAM 規模估計；終端客戶重疊度。\n\n"
        f"8. 【總經與法規風險】(2-3 條)：匯率/利率對 {m_name} 及{_comp_str}的成本影響差異；"
        f"產業政策/補貼/關稅（CHIPS Act 等）；ESG/碳排法規衝擊。\n\n"
        f"9. 【威脅與機會總評】(4-5 條)：\n"
        f"   - 對 {m_name} 的「最大單一競爭威脅」：哪個競品的哪個產品在哪個市場"
        f"最可能侵蝕 {m_name} 的市佔或毛利？量化衝擊估計\n"
        f"   - {m_name} 相對所有競品的「不可替代優勢」（1-2 項最核心）\n"
        f"   - 未來 2-3 季競爭格局最可能的變化（具體事件驅動）\n"
        f"   - 潛在併購/策略聯盟機會\n\n"

        f"❌ 禁止出現的空泛寫法：\n"
        f"• 「A 公司在技術上具有優勢」← 缺少具體哪項技術、優勢多大\n"
        f"• 「B 公司的產品性能較佳」← 哪個產品、哪個指標、差距幅度？\n"
        f"• 「各公司都在積極佈局 AI」← 佈局什麼具體產品？進度如何？\n\n"
        f"✅ 正確寫法範例：\n"
        f"• A 公司 XX 系列採用 5nm FinFET 架構，功耗效率約 3.2 TOPS/W，"
        f"vs B 公司 YY 系列（7nm, 2.1 TOPS/W）領先約 52%，但 ASP 高出 35%（推估）\n"
        f"• A 的車規認證產品已取得 AEC-Q100 Grade 1，B 仍在 Grade 2，"
        f"使 A 在 Tier 1 車廠具備准入優勢\n\n"
        f"⚠ 嚴禁開場白。直接從「1. 【核心技術與架構比較】」開始。"
        f"若網路搜尋資料有相關數據，請引用以佐證分析。"
        f"找不到具體數據寫「資料不足」而非捏造。"
    )

    full_prompt = "".join(prompt_parts)

    # LLM 呼叫：優先 Gemini（可 grounding），fallback 主引擎
    raw = ""
    _pr_engine = s_cfg.get("peer_research_engine", "auto").lower().strip()
    _pr_model = s_cfg.get("peer_research_model", "").strip()

    if _pr_engine and _pr_engine not in ("auto", "gemini"):
        _pr_key = s_cfg.get("api_key", "")
        _pr_base = s_cfg.get("base_url", "")
        _profiles = cfg.get("profiles", {})
        for _pn, _pv in _profiles.items():
            if isinstance(_pv, dict) and _pv.get("engine", "").lower() == _pr_engine:
                _pr_key = _pv.get("api_key", _pr_key)
                _pr_base = _pv.get("base_url", _pr_base)
                if not _pr_model:
                    _pr_model = _pv.get("model", "")
                break
        if _pr_engine in ("groq", "deepseek", "ollama") and _pr_key:
            _pr_base = _pr_base or {
                "groq": "https://api.groq.com/openai/v1",
                "deepseek": "https://api.deepseek.com/v1",
                "ollama": "http://localhost:11434/v1",
            }.get(_pr_engine, "")
            raw = _openai_compat_call(full_prompt, _pr_base, _pr_key,
                                       _pr_model, logger,
                                       temperature=0.3, max_tokens=8192,
                                       engine_name=_pr_engine)
            if raw and logger:
                logger.info(f"🔬 競品研究引擎：{_pr_engine}/{_pr_model}")
        elif _pr_engine == "claude" and _pr_key:
            raw = _claude_call(full_prompt, _pr_key,
                               _pr_model or "claude-sonnet-4-5",
                               logger, temperature=0.3, max_tokens=8192)
            if raw and logger:
                logger.info(f"🔬 競品研究引擎：{_pr_engine}/{_pr_model}")

    if not raw and gemini_key and gemini_key.startswith("AIza"):
        raw = _gemini_call(full_prompt, gemini_key, gemini_model,
                           fallback_models, logger,
                           temperature=0.3, max_tokens=8192,
                           use_grounding=True)

    if not raw:
        engine = s_cfg.get("engine", "").lower()
        api_key = s_cfg.get("api_key", "")
        model = s_cfg.get("model", "")
        if engine in ("groq", "deepseek", "ollama") and api_key:
            base_url = {
                "groq": "https://api.groq.com/openai/v1",
                "deepseek": s_cfg.get("deepseek_base_url", "https://api.deepseek.com/v1"),
                "ollama": s_cfg.get("ollama_base_url", "http://localhost:11434/v1"),
            }.get(engine, "")
            raw = _openai_compat_call(full_prompt, base_url, api_key, model, logger,
                                       temperature=0.3, max_tokens=8192,
                                       engine_name=engine)
        elif engine == "claude" and api_key:
            raw = _claude_call(full_prompt, api_key, model or "claude-sonnet-4-5",
                               logger, temperature=0.3, max_tokens=8192)

    if not raw:
        return {}

    # 解析 LLM 輸出為結構化 sections
    sections = []
    cur_key = None
    cur_bullets = []

    for ln in raw.splitlines():
        ln = ln.strip()
        if not ln:
            continue
        matched_key = None
        for key, keywords in _PEER_RESEARCH_SECTION_KEYWORDS.items():
            if any(kw in ln for kw in keywords):
                matched_key = key
                break
        if matched_key:
            if cur_key and cur_bullets:
                for sk, st, si in _PEER_RESEARCH_SECTION_MAP:
                    if sk == cur_key:
                        sections.append({"key": sk, "title": st, "icon": si,
                                         "bullets": list(cur_bullets)})
                        break
            cur_key = matched_key
            cur_bullets = []
        elif cur_key and (ln.startswith("•") or ln.startswith("-") or ln.startswith("*")):
            bullet = ln.lstrip("•-*").strip()
            bullet = re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', bullet)
            if bullet and len(bullet) > 10:
                cur_bullets.append(bullet)

    if cur_key and cur_bullets:
        for sk, st, si in _PEER_RESEARCH_SECTION_MAP:
            if sk == cur_key:
                sections.append({"key": sk, "title": st, "icon": si,
                                 "bullets": list(cur_bullets)})
                break

    if not sections:
        return {}

    return {
        "sections": sections,
        "competitors_analyzed": comp_names,
        "raw": raw,
    }


# ── TWSE 三大法人買賣超（T86）──────────────────────────────────────────

_TWSE_INST_CACHE: dict = {}          # {date_str: {code: {...}}}
_TWSE_INST_LAST_CALL: float = 0      # 速率控制
_TWSE_INST_LOCK = threading.Lock()   # 執行緒安全

def _parse_twse_comma_int(s) -> int:
    """解析 TWSE 逗號格式數字 '246,118,869' → 246118869。"""
    try:
        return int(str(s).replace(",", ""))
    except (ValueError, TypeError):
        return 0


def _fetch_twse_institutional_day(date_str: str, logger=None, verify=True) -> dict:
    """抓取 TWSE 單日三大法人買賣超。date_str 格式 YYYYMMDD。
    回傳 {code: {foreign, trust, dealer, total}} 或 {}（非交易日）。
    全市場資料會被快取，同日不重複呼叫。執行緒安全。
    """
    global _TWSE_INST_CACHE, _TWSE_INST_LAST_CALL
    if date_str in _TWSE_INST_CACHE:
        return _TWSE_INST_CACHE[date_str]

    # SQLite 快取（歷史資料永不改變，TTL 設 30 天足夠）
    ck = _cache_key("twse_inst", date_str)
    cached = _cache_get(ck, max_age_hours=720)
    if cached is not None:
        _TWSE_INST_CACHE[date_str] = cached
        return cached

    # 速率控制（執行緒安全）
    with _TWSE_INST_LOCK:
        # Double-check after acquiring lock
        if date_str in _TWSE_INST_CACHE:
            return _TWSE_INST_CACHE[date_str]
        elapsed = time.time() - _TWSE_INST_LAST_CALL
        if elapsed < 0.5:
            time.sleep(0.5 - elapsed)
        _TWSE_INST_LAST_CALL = time.time()

    try:
        import requests as req_mod
        url = (f"https://www.twse.com.tw/rwd/zh/fund/T86"
               f"?response=json&date={date_str}&selectType=ALL")
        r = req_mod.get(url, timeout=15, verify=verify)
        if not r.ok:
            return {}
        data = r.json()
        if data.get("stat") != "OK" or not data.get("data"):
            return {}

        result = {}
        for row in data["data"]:
            if len(row) < 19:
                continue
            code = str(row[0]).strip()
            if not code:
                continue
            result[code] = {
                "foreign": _parse_twse_comma_int(row[4]),   # 外陸資買賣超股數
                "trust":   _parse_twse_comma_int(row[10]),  # 投信買賣超股數
                "dealer":  _parse_twse_comma_int(row[11]),  # 自營商買賣超股數
                "total":   _parse_twse_comma_int(row[18]),  # 三大法人合計
            }

        if result:
            _cache_set(ck, result, "twse_inst")
            _TWSE_INST_CACHE[date_str] = result
            if logger:
                logger.debug(f"TWSE 法人 ({date_str}) 取得 {len(result)} 檔")
        return result
    except Exception as e:
        if logger:
            logger.debug(f"TWSE 法人 API ({date_str}) 失敗: {e}")
        return {}


def fetch_twse_institutional(code: str, days: int = 20,
                             logger=None, verify=True) -> dict:
    """取得單一股票最近 N 個交易日的三大法人買賣超。

    回傳格式::

        {
          "dates":   ["05/05", "05/06", ...],
          "foreign": [12345, -6789, ...],     # 股數
          "trust":   [1234, -567, ...],
          "dealer":  [123, -56, ...],
          "total":   [13702, -7412, ...],
          "summary": {
            "foreign_5d": ..., "foreign_10d": ..., "foreign_20d": ...,
            "trust_5d": ...,   "trust_10d": ...,   "trust_20d": ...,
            "dealer_5d": ...,  "dealer_10d": ...,  "dealer_20d": ...,
            "total_5d": ...,   "total_10d": ...,   "total_20d": ...
          }
        }

    若無資料則回傳 {}。
    """
    code = str(code).strip()
    collected = []  # [(display_date, {foreign, trust, dealer, total})]

    today = datetime.now()
    max_cal_days = days * 2 + 10  # 預留假日空間

    for i in range(max_cal_days):
        d = today - timedelta(days=i)
        if d.weekday() >= 5:          # 跳過週末
            continue
        ds = d.strftime("%Y%m%d")
        day_data = _fetch_twse_institutional_day(ds, logger=logger, verify=verify)
        if day_data and code in day_data:
            collected.append((d.strftime("%m/%d"), day_data[code]))
        if len(collected) >= days:
            break

    if not collected:
        return {}

    # 反轉為時間正序（舊 → 新）
    collected.reverse()

    result = {
        "dates":   [c[0] for c in collected],
        "foreign": [c[1]["foreign"] for c in collected],
        "trust":   [c[1]["trust"]   for c in collected],
        "dealer":  [c[1]["dealer"]  for c in collected],
        "total":   [c[1]["total"]   for c in collected],
    }

    # 5/10/20 日累計摘要
    summary = {}
    for key in ("foreign", "trust", "dealer", "total"):
        arr = result[key]
        n = len(arr)
        summary[f"{key}_5d"]  = sum(arr[max(0, n - 5):])
        summary[f"{key}_10d"] = sum(arr[max(0, n - 10):])
        summary[f"{key}_20d"] = sum(arr)
    result["summary"] = summary

    if logger:
        logger.info(f"🏦 [{code}] 法人買賣超取得 {len(collected)} 日")
    return result


# ── TWSE 外資持股比例（MI_QFIIS）──────────────────────────────────────────

_TWSE_FOREIGN_CACHE: dict = {}        # {date_str: {code: {...}}}
_TWSE_FOREIGN_LAST_CALL: float = 0    # 速率控制
_TWSE_FOREIGN_LOCK = threading.Lock() # 執行緒安全

def _fetch_twse_foreign_day(date_str: str, logger=None, verify=True) -> dict:
    """抓取 TWSE 單日外資持股統計。date_str 格式 YYYYMMDD。
    回傳 {code: {holding_shares, holding_pct}} 或 {}（非交易日）。
    """
    global _TWSE_FOREIGN_CACHE, _TWSE_FOREIGN_LAST_CALL
    if date_str in _TWSE_FOREIGN_CACHE:
        return _TWSE_FOREIGN_CACHE[date_str]

    ck = _cache_key("twse_foreign", date_str)
    cached = _cache_get(ck, max_age_hours=720)
    if cached is not None:
        _TWSE_FOREIGN_CACHE[date_str] = cached
        return cached

    # 速率控制（執行緒安全）
    with _TWSE_FOREIGN_LOCK:
        if date_str in _TWSE_FOREIGN_CACHE:
            return _TWSE_FOREIGN_CACHE[date_str]
        elapsed = time.time() - _TWSE_FOREIGN_LAST_CALL
        if elapsed < 0.5:
            time.sleep(0.5 - elapsed)
        _TWSE_FOREIGN_LAST_CALL = time.time()

    try:
        import requests as req_mod
        url = (f"https://www.twse.com.tw/rwd/zh/fund/MI_QFIIS"
               f"?response=json&date={date_str}&selectType=ALLBUT0999")
        r = req_mod.get(url, timeout=15, verify=verify)
        if not r.ok:
            return {}
        data = r.json()
        if data.get("stat") != "OK" or not data.get("data"):
            return {}

        result = {}
        for row in data["data"]:
            if len(row) < 8:
                continue
            code = str(row[0]).strip()
            if not code:
                continue
            try:
                pct = float(str(row[7]).strip()) if row[7] else None
            except (ValueError, TypeError):
                pct = None
            result[code] = {
                "holding_shares": _parse_twse_comma_int(row[5]),
                "holding_pct": pct,
            }

        if result:
            _cache_set(ck, result, "twse_foreign")
            _TWSE_FOREIGN_CACHE[date_str] = result
            if logger:
                logger.debug(f"TWSE 外資持股 ({date_str}) 取得 {len(result)} 檔")
        return result
    except Exception as e:
        if logger:
            logger.debug(f"TWSE 外資持股 API ({date_str}) 失敗: {e}")
        return {}


def fetch_twse_foreign_holding(code: str, weeks: int = 4,
                               logger=None, verify=True) -> dict:
    """取得單一股票最近數週的外資持股比例快照。

    回傳格式::

        {
          "current_pct": 70.56,          # 最新持股比例 (%)
          "dates": ["04/14", ...],       # 快照日期
          "pcts": [70.8, 70.6, ...],     # 各日持股 %
          "trend": "下降",               # 4 週趨勢（上升/下降/持平）
          "change_4w": -0.35             # 4 週變化 (ppt)
        }

    若無資料則回傳 {}。
    """
    code = str(code).strip()
    collected = []  # [(display_date, holding_pct)]

    today = datetime.now()
    # 每週取一筆（週五優先），共取 weeks+1 筆以算差異
    target_days = weeks + 1
    max_cal_days = weeks * 10 + 14

    last_date_seen = None
    for i in range(max_cal_days):
        d = today - timedelta(days=i)
        if d.weekday() >= 5:
            continue
        # 每週只取一筆（不同週的資料）
        week_id = d.isocalendar()[1]
        if last_date_seen is not None and week_id == last_date_seen:
            continue

        ds = d.strftime("%Y%m%d")
        day_data = _fetch_twse_foreign_day(ds, logger=logger, verify=verify)
        if day_data and code in day_data:
            pct = day_data[code].get("holding_pct")
            if pct is not None:
                collected.append((d.strftime("%m/%d"), pct))
                last_date_seen = week_id
        if len(collected) >= target_days:
            break

    if not collected:
        return {}

    collected.reverse()  # 舊 → 新

    current_pct = collected[-1][1]
    oldest_pct = collected[0][1]
    change = round(current_pct - oldest_pct, 2)
    trend = "上升" if change > 0.1 else ("下降" if change < -0.1 else "持平")

    result = {
        "current_pct": current_pct,
        "dates": [c[0] for c in collected],
        "pcts": [c[1] for c in collected],
        "trend": trend,
        "change_4w": change,
    }
    if logger:
        logger.info(f"🌐 [{code}] 外資持股 {current_pct:.1f}% ({trend} {change:+.2f}ppt)")
    return result


# ── P2-3: TDCC 股權分散表 ─────────────────────────────────

_TDCC_CACHE: dict = {}          # {date_str: {code: {...}}}
_TDCC_LAST_CALL: float = 0.0
_TDCC_FETCH_FAILED: bool = False   # 負快取：避免下載失敗後逐股重試

# 持股分級對照表（TDCC 17 級距）
_TDCC_LEVEL_LABELS = {
    1: "1-999股",       2: "1-5張",         3: "5-10張",
    4: "10-15張",       5: "15-20張",       6: "20-30張",
    7: "30-40張",       8: "40-50張",       9: "50-100張",
    10: "100-200張",    11: "200-400張",    12: "400-600張",
    13: "600-800張",    14: "800-1000張",   15: "1000張以上",
    16: "差異數調整",   17: "合計",
}

# 分組定義：散戶 / 中實戶 / 大戶 / 千張大戶
_TDCC_GROUPS = {
    "散戶(≤10張)":   [1, 2, 3],
    "中實戶(10-100張)": [4, 5, 6, 7, 8, 9],
    "大戶(100-1000張)": [10, 11, 12, 13, 14],
    "千張大戶(>1000張)": [15],
}


def _fetch_tdcc_all(logger=None, verify: bool = True) -> dict:
    """
    從 TDCC OpenData 取得全市場股權分散表（CSV），回傳 {code: rows} 字典。
    rows 為 list of dict: {level, holders, shares, pct}
    資料每週更新，快取 168 小時（7 天）。
    含負快取：下載失敗後不再逐股重試。
    """
    global _TDCC_CACHE, _TDCC_LAST_CALL, _TDCC_FETCH_FAILED

    # 負快取：本次執行已失敗過，不再重試
    if _TDCC_FETCH_FAILED:
        return {}

    ck = _cache_key("tdcc_dist", "all")
    cached = _cache_get(ck, max_age_hours=168)
    if cached:
        if logger:
            logger.debug("TDCC 股權分散: 使用快取")
        _TDCC_CACHE = cached
        return cached

    # 記憶體快取
    if _TDCC_CACHE:
        return _TDCC_CACHE

    # 速率控制
    elapsed = time.time() - _TDCC_LAST_CALL
    if elapsed < 3.0:
        time.sleep(3.0 - elapsed)

    import csv as _csv
    import io as _io
    import requests  # noqa: PLC0415

    url = "https://smart.tdcc.com.tw/opendata/getOD.ashx?id=1-5"
    max_retries = 2
    last_err = None

    for attempt in range(max_retries):
        try:
            if attempt > 0 and logger:
                logger.info(f"TDCC 重試下載 ({attempt + 1}/{max_retries})...")
            headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
            r = requests.get(url, timeout=90, verify=verify, headers=headers)
            _TDCC_LAST_CALL = time.time()
            if not r.ok:
                last_err = f"HTTP {r.status_code}"
                if logger:
                    logger.warning(f"⚠ TDCC HTTP {r.status_code}")
                continue

            text = r.text.lstrip("﻿")  # BOM
            if len(text) < 100:
                last_err = f"回應過短 ({len(text)} bytes)"
                if logger:
                    logger.warning(f"⚠ TDCC 回應過短 ({len(text)} bytes)，可能端點異常")
                continue

            reader = _csv.DictReader(_io.StringIO(text))
            result: dict = {}
            data_date = ""

            for row in reader:
                code = (row.get("證券代號") or "").strip()
                if not code:
                    continue
                level = int(row.get("持股分級") or "0")
                if level < 1 or level > 17:
                    continue
                holders = int((row.get("人數") or "0").replace(",", ""))
                shares = int((row.get("股數") or "0").replace(",", ""))
                pct_str = (row.get("占集保庫存數比例%") or "0").replace(",", "")
                pct = float(pct_str) if pct_str else 0.0
                if not data_date:
                    data_date = (row.get("資料日期") or "").strip()

                if code not in result:
                    result[code] = []
                result[code].append({
                    "level": level,
                    "holders": holders,
                    "shares": shares,
                    "pct": pct,
                })

            if result:
                _TDCC_CACHE = result
                _cache_set(ck, result)
                if logger:
                    logger.info(f"📊 TDCC 股權分散: {len(result)} 檔（日期 {data_date}）")
                return result
            else:
                last_err = "CSV 解析後無資料"
                if logger:
                    logger.warning("⚠ TDCC CSV 下載成功但解析無資料")

        except Exception as e:
            last_err = str(e)
            if logger:
                logger.warning(f"⚠ TDCC 下載失敗 (attempt {attempt + 1}): {e}")

    # 所有重試都失敗，啟用負快取
    _TDCC_FETCH_FAILED = True
    if logger:
        logger.warning(f"⚠ TDCC 股權分散取得失敗（{max_retries} 次嘗試）: {last_err}")
    return {}


def fetch_tdcc_distribution(code: str, logger=None, verify: bool = True) -> dict:
    """
    取得單檔股票的 TDCC 股權分散資料。

    回傳格式::

        {
            "date": "20260508",
            "levels": [
                {"level": 1, "label": "1-999股", "holders": 2046777,
                 "shares": 245296112, "pct": 0.94},
                ...
            ],
            "groups": {
                "散戶(≤10張)": {"holders": ..., "shares": ..., "pct": ...},
                "中實戶(10-100張)": {...},
                "大戶(100-1000張)": {...},
                "千張大戶(>1000張)": {...},
            },
            "total_holders": ...,
            "total_shares": ...,
            "concentration": "集中" | "分散" | "普通",
        }
    """
    all_data = _fetch_tdcc_all(logger=logger, verify=verify)
    if not all_data:
        return {}

    stock_rows = all_data.get(code, [])
    if not stock_rows:
        return {}

    # 排序並分組
    stock_rows.sort(key=lambda x: x["level"])

    levels = []
    total_holders = 0
    total_shares = 0

    for row in stock_rows:
        lv = row["level"]
        if lv == 16:  # 差異數調整，跳過
            continue
        if lv == 17:  # 合計
            total_holders = row["holders"]
            total_shares = row["shares"]
            continue
        label = _TDCC_LEVEL_LABELS.get(lv, f"級距{lv}")
        levels.append({
            "level": lv,
            "label": label,
            "holders": row["holders"],
            "shares": row["shares"],
            "pct": row["pct"],
        })

    # 分組計算
    groups = {}
    for grp_name, grp_levels in _TDCC_GROUPS.items():
        grp_holders = sum(r["holders"] for r in levels if r["level"] in grp_levels)
        grp_shares = sum(r["shares"] for r in levels if r["level"] in grp_levels)
        grp_pct = round(sum(r["pct"] for r in levels if r["level"] in grp_levels), 2)
        groups[grp_name] = {
            "holders": grp_holders,
            "shares": grp_shares,
            "pct": grp_pct,
        }

    # 判斷集中度：千張大戶佔比 > 50% = 集中，< 20% = 分散
    mega_pct = groups.get("千張大戶(>1000張)", {}).get("pct", 0)
    if mega_pct >= 50:
        concentration = "集中"
    elif mega_pct < 20:
        concentration = "分散"
    else:
        concentration = "普通"

    result = {
        "date": "",
        "levels": levels,
        "groups": groups,
        "total_holders": total_holders,
        "total_shares": total_shares,
        "concentration": concentration,
    }

    # 嘗試取得日期
    ck = _cache_key("tdcc_dist", "all")
    cached_raw = _cache_get(ck, max_age_hours=999)
    # date comes from raw CSV, not stored separately — use current week
    result["date"] = datetime.now().strftime("%Y%m%d")

    if logger:
        retail_pct = groups.get("散戶(≤10張)", {}).get("pct", 0)
        logger.info(
            f"📊 [{code}] TDCC 股權: 散戶{retail_pct:.1f}% 千張{mega_pct:.1f}% "
            f"({concentration}) 總戶數{total_holders:,}"
        )
    return result


# ── P3-7: 技術動能指標（FinMind TaiwanStockPrice）─────────────────

def fetch_price_momentum(code: str, days: int = 270, logger=None,
                         verify: bool = True) -> dict:
    """
    從 FinMind 取得近 days 個日曆天的日 K 線，計算動能指標。

    回傳格式::

        {
            "close": 2220.0,
            "ma20": 2173.2,
            "ma60": 1977.4,
            "vs_ma20_pct": 2.2,
            "vs_ma60_pct": 12.3,
            "rsi14": 62.1,
            "high_52w": 2345.0,
            "low_52w": 911.0,
            "range_52w_pct": 91,    // 0=52週低 100=52週高
            "from_high_pct": -5.3,
            "signals": ["站上20MA(偏多)", ...]
        }
    """
    ck = _cache_key("price_momentum", code)
    cached = _cache_get(ck, max_age_hours=4)
    if cached:
        return cached

    _finmind_throttle()

    import requests  # noqa: PLC0415
    start = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    url = "https://api.finmindtrade.com/api/v4/data"
    params = {"dataset": "TaiwanStockPrice", "data_id": code, "start_date": start}

    try:
        r = requests.get(url, params=params, timeout=30, verify=verify)
        if r.status_code == 429:
            if logger:
                logger.warning(f"⚠ FinMind TaiwanStockPrice 429 限額 ({code})")
            return {}
        if not r.ok:
            if logger:
                logger.warning(f"⚠ FinMind TaiwanStockPrice HTTP {r.status_code} ({code})")
            return {}

        payload = r.json()
        if payload.get("status") != 200:
            if logger:
                logger.warning(f"⚠ FinMind 回應異常 ({code}): status={payload.get('status')}, msg={payload.get('msg','')}")
            return {}

        rows = payload.get("data") or []
        if len(rows) < 20:
            if logger:
                logger.warning(f"⚠ FinMind 資料不足 ({code}): 僅 {len(rows)} 筆，需 ≥20")
            return {}

        closes = [row["close"] for row in rows]
        highs = [row["max"] for row in rows]
        lows = [row["min"] for row in rows]
        latest = closes[-1]

        result = {"close": latest, "signals": []}

        # 20MA / 60MA
        if len(closes) >= 20:
            ma20 = sum(closes[-20:]) / 20
            result["ma20"] = round(ma20, 1)
            result["vs_ma20_pct"] = round((latest / ma20 - 1) * 100, 1)
            if latest > ma20:
                result["signals"].append("站上20MA(偏多)")
            else:
                result["signals"].append("跌破20MA(偏空)")

        if len(closes) >= 60:
            ma60 = sum(closes[-60:]) / 60
            result["ma60"] = round(ma60, 1)
            result["vs_ma60_pct"] = round((latest / ma60 - 1) * 100, 1)
            if latest > ma60:
                result["signals"].append("站上60MA(偏多)")
            else:
                pct_below = (latest / ma60 - 1) * 100
                if pct_below < -15:
                    result["signals"].append(f"跌破60MA {pct_below:.0f}%(超賣?)")
                else:
                    result["signals"].append("跌破60MA(偏空)")

        # RSI(14)
        if len(closes) >= 15:
            gains, losses = [], []
            for i in range(-14, 0):
                chg = closes[i] - closes[i - 1]
                if chg > 0:
                    gains.append(chg)
                    losses.append(0)
                else:
                    gains.append(0)
                    losses.append(abs(chg))
            avg_gain = sum(gains) / 14
            avg_loss = sum(losses) / 14
            if avg_loss == 0:
                rsi = 100.0
            else:
                rs = avg_gain / avg_loss
                rsi = 100 - (100 / (1 + rs))
            result["rsi14"] = round(rsi, 1)
            if rsi > 70:
                result["signals"].append(f"RSI {rsi:.0f}(過熱)")
            elif rsi < 30:
                result["signals"].append(f"RSI {rsi:.0f}(超賣)")

        # 52 週高低
        w52 = min(250, len(rows))
        h52 = max(highs[-w52:])
        l52 = min(lows[-w52:])
        result["high_52w"] = h52
        result["low_52w"] = l52
        if h52 > l52:
            range_pct = round((latest - l52) / (h52 - l52) * 100)
            result["range_52w_pct"] = range_pct
            if range_pct >= 95:
                result["signals"].append("接近52週高(強勢)")
            elif range_pct <= 10:
                result["signals"].append("接近52週低(價值機會?)")
        result["from_high_pct"] = round((latest / h52 - 1) * 100, 1)

        _cache_set(ck, result)
        if logger:
            sigs = " · ".join(result["signals"]) if result["signals"] else "中性"
            logger.info(f"📈 [{code}] 動能: {latest} (RSI {result.get('rsi14','?')}) {sigs}")
        return result

    except Exception as e:
        if logger:
            logger.warning(f"⚠ fetch_price_momentum 失敗 ({code}): {e}")
        return {}


# ── P3-2: 盈餘驚喜分析 ──────────────────────────────────────

def compute_earnings_surprise(fin_data: dict, monthly_rev: dict = None,
                              logger=None) -> dict:
    """
    從 MOPS 季度財報計算盈餘驚喜指標。

    回傳::

        {
            "verdict": "beat" | "miss" | "inline" | "insufficient",
            "surprise_pct": 12.3,      # 正=beat, 負=miss
            "details": [
                {"metric": "EPS", "prev": 5.2, "curr": 5.8, "chg_pct": 11.5, "verdict": "beat"},
                {"metric": "營收", ...},
                {"metric": "毛利率", ...},
            ],
            "streak": 3,               # 連續 beat/miss 季數（正=beat, 負=miss）
            "badge": "Beat +12%",
        }
    """
    if not fin_data or not fin_data.get("labels"):
        return {"verdict": "insufficient", "badge": ""}

    labels = fin_data["labels"]
    if len(labels) < 2:
        return {"verdict": "insufficient", "badge": ""}

    eps_vals = [v for v in (fin_data.get("eps") or []) if v is not None]
    rev_vals = [v for v in (fin_data.get("revenue") or []) if v is not None]
    gm_vals = [v for v in (fin_data.get("gross_margin") or []) if v is not None]

    details = []
    surprises = []  # 正面 = positive, 負面 = negative

    # EPS QoQ 驚喜
    if len(eps_vals) >= 2 and eps_vals[-2] != 0:
        eps_prev = eps_vals[-2]
        eps_curr = eps_vals[-1]
        eps_chg = (eps_curr - eps_prev) / abs(eps_prev) * 100
        v = "beat" if eps_chg > 5 else ("miss" if eps_chg < -5 else "inline")
        details.append({
            "metric": "EPS",
            "prev": round(eps_prev, 2),
            "curr": round(eps_curr, 2),
            "chg_pct": round(eps_chg, 1),
            "verdict": v,
        })
        surprises.append(eps_chg)

    # 營收 QoQ
    if len(rev_vals) >= 2 and rev_vals[-2] != 0:
        rev_prev = rev_vals[-2]
        rev_curr = rev_vals[-1]
        rev_chg = (rev_curr - rev_prev) / abs(rev_prev) * 100
        v = "beat" if rev_chg > 3 else ("miss" if rev_chg < -3 else "inline")
        details.append({
            "metric": "營收",
            "prev": round(rev_prev, 1),
            "curr": round(rev_curr, 1),
            "chg_pct": round(rev_chg, 1),
            "verdict": v,
        })
        surprises.append(rev_chg)

    # 毛利率趨勢（ppt 變動）
    if len(gm_vals) >= 2:
        gm_prev = gm_vals[-2]
        gm_curr = gm_vals[-1]
        gm_chg = gm_curr - gm_prev  # ppt
        v = "beat" if gm_chg > 1 else ("miss" if gm_chg < -1 else "inline")
        details.append({
            "metric": "毛利率",
            "prev": round(gm_prev, 1),
            "curr": round(gm_curr, 1),
            "chg_pct": round(gm_chg, 1),
            "unit": "ppt",
            "verdict": v,
        })
        # 毛利率變動用不同方式計入
        surprises.append(gm_chg * 5)  # 毛利率 1ppt ≈ 5% 的驚喜幅度

    if not details:
        return {"verdict": "insufficient", "badge": ""}

    # 綜合判定
    beat_count = sum(1 for d in details if d["verdict"] == "beat")
    miss_count = sum(1 for d in details if d["verdict"] == "miss")
    avg_surprise = sum(surprises) / len(surprises) if surprises else 0

    if beat_count > miss_count:
        verdict = "beat"
    elif miss_count > beat_count:
        verdict = "miss"
    else:
        verdict = "inline"

    # 計算連續 beat/miss 季數
    streak = 0
    if len(eps_vals) >= 3:
        # 往前看每季 EPS QoQ
        for i in range(len(eps_vals) - 1, 0, -1):
            if eps_vals[i - 1] == 0:
                break
            chg = (eps_vals[i] - eps_vals[i - 1]) / abs(eps_vals[i - 1]) * 100
            if chg > 5:
                if streak >= 0:
                    streak += 1
                else:
                    break
            elif chg < -5:
                if streak <= 0:
                    streak -= 1
                else:
                    break
            else:
                break

    # 生成 badge
    if verdict == "beat":
        badge = f"Beat {avg_surprise:+.0f}%"
    elif verdict == "miss":
        badge = f"Miss {avg_surprise:+.0f}%"
    else:
        badge = "In-line"

    if abs(streak) >= 2:
        badge += f" ({abs(streak)}季連{'beat' if streak > 0 else 'miss'})"

    result = {
        "verdict": verdict,
        "surprise_pct": round(avg_surprise, 1),
        "details": details,
        "streak": streak,
        "badge": badge,
    }

    if logger:
        logger.info(f"🎯 [{fin_data.get('labels',['?'])[-1]}] 盈餘驚喜: {badge}")

    return result


def _pdf_to_text(pdf_bytes: bytes, logger=None, max_chars=30000) -> str:
    """用 PyMuPDF 抽 PDF 純文字；失敗回空字串。"""
    try:
        with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
            chunks = []
            for page in doc:
                t = page.get_text("text") or ""
                if t:
                    chunks.append(t.strip())
                if sum(len(c) for c in chunks) > max_chars:
                    break
            return "\n".join(chunks)
    except Exception as e:
        if logger: logger.debug(f"pdf extract failed: {e}")
        return ""


def _pdf_to_images(pdf_bytes: bytes, max_pages: int = 15, zoom: float = 1.5) -> list:
    """
    用 PyMuPDF 將 PDF 每頁渲染為 JPEG bytes list，供視覺分析引擎使用。
    zoom=1.5 大約 1080p 畫質，足夠讀圖表。
    """
    images = []
    try:
        mat = fitz.Matrix(zoom, zoom)
        with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
            for i, page in enumerate(doc):
                if i >= max_pages:
                    break
                pix = page.get_pixmap(matrix=mat, colorspace=fitz.csRGB, alpha=False)
                images.append(pix.tobytes("jpeg"))
    except Exception:
        pass
    return images


def merge_and_score(items, max_items=5):
    uniq, seen = [], set()
    for it in items:
        key = it.get("url") or it.get("title")
        if key in seen:
            continue
        seen.add(key)
        txt = (it.get("text","") + " " + " ".join(it.get("bullets",[]))).strip()
        score = 0.0
        # 官方來源加權
        if it.get("source_name","").upper().startswith("MOPS"):
            score += 1.2
        score += sum(0.6 for k in _FIN_KEYS if k in txt)
        if re.search(r'(\d+(\.\d+)?%|\d{2,})', txt): score += 0.6
        score += min(len(txt)/800.0, 1.0) * 0.5
        it["score"] = round(min(score/6.0, 1.0), 2)
        uniq.append(it)
    uniq.sort(key=lambda x: x.get("score",0), reverse=True)
    return uniq[:max_items]

def export_html(pages, out_html: Path, template_path: Path, logger,
                industry_trend: dict = None, profile_name: str = "",
                kpi_thresholds: dict = None):
    script_dir = Path(__file__).resolve().parent
    tpl_path = template_path if template_path.is_absolute() else (script_dir / template_path)

    if not tpl_path.exists():
        logger.error(f"樣板不存在：{tpl_path}，將使用保底樣板。")
        tpl = "<!DOCTYPE html><meta charset='utf-8'><title>法說重點報告</title><h1>法說重點報告</h1><pre>@@DATA@@</pre>"
    else:
        tpl = tpl_path.read_text(encoding="utf-8")

    date_str = datetime.now().strftime("%Y/%m/%d %H:%M")
    trend_json = json.dumps(industry_trend or {}, ensure_ascii=False, indent=2)
    kpi_json = json.dumps(kpi_thresholds or {}, ensure_ascii=False)
    html = tpl
    # 處理可能帶有空格的佔位符（某些工具寫入時會補空格）
    profile_label = profile_name or "default"
    replacements = {
        "@@DATE@@": date_str,
        "@@DATE @@": date_str,
        "@@DATA@@": json.dumps(pages, ensure_ascii=False, indent=2),
        "@@DATA @@": json.dumps(pages, ensure_ascii=False, indent=2),
        "@@TREND@@": trend_json,
        "@@TREND @@": trend_json,
        "@@KPI_THRESHOLDS@@": kpi_json,
        "@@KPI_THRESHOLDS @@": kpi_json,
        "@@PROFILE@@": profile_label,
        "@@PROFILE @@": profile_label
    }
    for old, new in replacements.items():
        html = html.replace(old, new)
    
    # 優化總覽檔名：法說重點_代號_YYYYMMDD.html
    clean_date = datetime.now().strftime("%Y%m%d")
    # 提取所有股票代號，嵌入檔名（超過 5 檔用「等N檔」縮寫）
    codes = [p.get("code", "") for p in pages if p.get("code")]
    if len(codes) <= 5:
        code_tag = "_".join(codes) if codes else "全部"
    else:
        code_tag = "_".join(codes[:3]) + f"_等{len(codes)}檔"
    code_tag = re.sub(r'[\\/:*?"<>|]+', '_', code_tag)
    final_out = out_html.parent / f"法說重點_{code_tag}_{clean_date}.html"
    
    final_out.write_text(html, encoding="utf-8")
    logger.info(f"HTML 產出：{final_out}")
    return final_out


def _extract_guidance_hit_rate(bullets: list) -> float:
    """從 Pass 1 bullets 中統計 Guidance 達成率。

    掃描 ✅超越/✔️符合/⚠️未達 標記，回傳達成率 0.0-1.0。
    若無任何 Guidance 標記，回傳 -1（表示無資料）。
    """
    hits, total = 0, 0
    for b in bullets:
        if not isinstance(b, str):
            continue
        if "✅" in b or "超越" in b or "Beat" in b:
            # ✅ 超越
            hits += 1
            total += 1
        elif "✔" in b or "符合" in b or "Meet" in b or "inline" in b.lower():
            # ✔️ 符合
            hits += 1
            total += 1
        elif "⚠" in b or "未達" in b or "Miss" in b:
            # ⚠️ 未達
            total += 1
    return hits / total if total > 0 else -1


def _compute_kpi_scorecard(fin_data: dict, valuation: dict,
                           institutional: dict, foreign_holding: dict,
                           monthly_rev: dict, tdcc: dict = None,
                           earnings_surprise: dict = None,
                           guidance_hit_rate: float = -1) -> dict:
    """計算 0-100 分的 KPI 綜合評分卡，5 個維度各自評分。

    回傳格式::

        {
          "total": 72,
          "dimensions": {
            "earnings":   {"score": 85, "label": "盈餘品質", "detail": "..."},
            "flow":       {"score": 62, "label": "法人動向", "detail": "..."},
            "valuation":  {"score": 45, "label": "估值水位", "detail": "..."},
            "momentum":   {"score": 78, "label": "成長動能", "detail": "..."},
            "management": {"score": 60, "label": "管理層",   "detail": "..."},
          }
        }
    """
    dims = {}

    # ── 1. 盈餘品質 (25%) ──────────────────────────────────
    earn_score = 50  # 中性預設
    earn_detail = []
    if fin_data and fin_data.get("labels"):
        gm = [v for v in (fin_data.get("gross_margin") or []) if v is not None]
        rev = [v for v in (fin_data.get("revenue") or []) if v is not None]
        eps = [v for v in (fin_data.get("eps") or []) if v is not None]

        # 毛利率水準 (0-30 分)
        if gm:
            latest_gm = gm[-1]
            gm_score = min(30, max(0, int(latest_gm * 0.5)))  # 60%毛利→30分
            earn_score = gm_score
            earn_detail.append(f"毛利率 {latest_gm:.1f}%")

            # 毛利率趨勢 (0-20 分)
            if len(gm) >= 2:
                gm_trend = gm[-1] - gm[-2]
                trend_score = min(20, max(0, int(10 + gm_trend * 3)))
                earn_score += trend_score
                earn_detail.append(f"趨勢 {'+' if gm_trend > 0 else ''}{gm_trend:.1f}ppt")

        # 營收穩定成長 (0-25 分)
        if len(rev) >= 4:
            growth_quarters = sum(1 for i in range(1, len(rev)) if rev[i] > rev[i-1])
            stability = growth_quarters / (len(rev) - 1)
            earn_score += int(stability * 25)
            earn_detail.append(f"成長季佔 {stability*100:.0f}%")

        # EPS 成長 (0-25 分)
        if len(eps) >= 2:
            eps_chg = (eps[-1] - eps[-2]) / abs(eps[-2]) * 100 if eps[-2] != 0 else 0
            eps_s = min(25, max(0, int(12.5 + eps_chg * 0.5)))
            earn_score += eps_s
            earn_detail.append(f"EPS QoQ {eps_chg:+.1f}%")

        earn_score = min(100, max(0, earn_score))
    dims["earnings"] = {"score": earn_score, "label": "盈餘品質",
                        "detail": " · ".join(earn_detail) if earn_detail else "資料不足"}

    # ── 2. 法人動向 (20%) ──────────────────────────────────
    flow_score = 50
    flow_detail = []
    if institutional and institutional.get("summary"):
        sm = institutional["summary"]
        # 外資 20D 方向 (0-40 分)
        f20 = sm.get("foreign_20d", 0)
        if f20 > 0:
            flow_score = min(40, int(20 + (f20 / 1000) * 0.003))
        else:
            flow_score = max(0, int(20 + (f20 / 1000) * 0.003))
        flow_detail.append(f"外資20D {'買超' if f20 > 0 else '賣超'} {abs(f20)//1000:,}張")

        # 投信 20D (0-30 分)
        t20 = sm.get("trust_20d", 0)
        trust_s = min(30, max(0, int(15 + (t20 / 1000) * 0.01)))
        flow_score += trust_s
        flow_detail.append(f"投信20D {'買超' if t20 > 0 else '賣超'} {abs(t20)//1000:,}張")

    # 外資持股趨勢 (0-25 分)
    if foreign_holding and foreign_holding.get("change_4w") is not None:
        chg = foreign_holding["change_4w"]
        fh_s = min(25, max(0, int(12 + chg * 4)))
        flow_score += fh_s
        flow_detail.append(f"持股 {foreign_holding.get('current_pct', 0):.1f}% ({chg:+.2f}ppt)")

    # TDCC 籌碼集中度 (0-5 分加減)
    if tdcc and tdcc.get("groups"):
        mega_pct = tdcc["groups"].get("千張大戶(>1000張)", {}).get("pct", 0)
        conc = tdcc.get("concentration", "")
        if conc == "集中":
            flow_score += 5
        elif conc == "分散":
            flow_score -= 3
        flow_detail.append(f"千張{mega_pct:.0f}%({conc})")

    flow_score = min(100, max(0, flow_score))
    dims["flow"] = {"score": flow_score, "label": "法人動向",
                    "detail": " · ".join(flow_detail) if flow_detail else "資料不足"}

    # ── 3. 估值水位 (20%) ──────────────────────────────────
    val_score = 50
    val_detail = []
    pe_ref = None  # 評分基準 PE（供同業比較用）
    if valuation:
        pe = valuation.get("pe")
        pe_fwd = valuation.get("pe_forward")
        pb = valuation.get("pb")
        dy = valuation.get("dy")

        # P/E 評分 (0-40)：優先使用 Forward PE（更能反映未來獲利能力）
        pe_ref = pe_fwd if pe_fwd is not None else pe
        if pe_ref is not None:
            if pe_ref < 10:      pe_s = 40
            elif pe_ref < 15:    pe_s = 35
            elif pe_ref < 20:    pe_s = 28
            elif pe_ref < 25:    pe_s = 20
            elif pe_ref < 30:    pe_s = 12
            elif pe_ref < 40:    pe_s = 5
            else:                pe_s = 0
            val_score = pe_s
            # Detail 顯示哪個 PE 被用於評分
            if pe_fwd is not None and pe is not None:
                val_detail.append(f"年化PE {pe_fwd:.1f}x (Trailing {pe:.1f}x)")
            elif pe_fwd is not None:
                val_detail.append(f"年化PE {pe_fwd:.1f}x")
            else:
                val_detail.append(f"PE {pe:.1f}x")

        # P/B 評分 (0-30)
        if pb is not None:
            if pb < 1:       pb_s = 30
            elif pb < 2:     pb_s = 25
            elif pb < 3:     pb_s = 18
            elif pb < 5:     pb_s = 10
            elif pb < 8:     pb_s = 5
            else:            pb_s = 0
            val_score += pb_s
            val_detail.append(f"PB {pb:.1f}x")

        # 殖利率 (0-30)：越高越好
        if dy is not None:
            if dy > 6:       dy_s = 30
            elif dy > 4:     dy_s = 25
            elif dy > 3:     dy_s = 18
            elif dy > 2:     dy_s = 12
            elif dy > 1:     dy_s = 5
            else:            dy_s = 0
            val_score += dy_s
            val_detail.append(f"殖利率 {dy:.1f}%")

        # 同業相對估值調整（+10 / -5 分）
        _peers = valuation.get("peers", [])
        if _peers and pe_ref is not None:
            _peer_pes = [p["pe"] for p in _peers if p.get("pe") is not None]
            if _peer_pes:
                _peer_median = sorted(_peer_pes)[len(_peer_pes) // 2]
                if pe_ref < _peer_median * 0.7:
                    val_score += 10
                    val_detail.append(f"低於同業中位({_peer_median:.0f}x)")
                elif pe_ref > _peer_median * 1.3:
                    val_score -= 5
                    val_detail.append(f"高於同業中位({_peer_median:.0f}x)")
                else:
                    val_detail.append(f"同業PE中位 {_peer_median:.0f}x")

    val_score = min(100, max(0, val_score))
    dims["valuation"] = {"score": val_score, "label": "估值水位",
                         "detail": " · ".join(val_detail) if val_detail else "資料不足"}

    # ── 4. 成長動能 (20%) ──────────────────────────────────
    mom_score = 50
    mom_detail = []
    if monthly_rev and monthly_rev.get("yoy"):
        yoy_vals = [v for v in (monthly_rev.get("yoy") or []) if v is not None]
        if yoy_vals:
            latest_yoy = yoy_vals[-1]
            # 最新月 YoY (0-50)
            mom_score = min(50, max(0, int(25 + latest_yoy * 0.8)))
            mom_detail.append(f"最新月 YoY {latest_yoy:+.1f}%")

            # YoY 加速度 (0-30)
            if len(yoy_vals) >= 3:
                accel = yoy_vals[-1] - yoy_vals[-3]
                accel_s = min(30, max(0, int(15 + accel * 0.8)))
                mom_score += accel_s
                mom_detail.append(f"加速度 {accel:+.1f}ppt")

    # QoQ 軌跡 (0-20)
    if fin_data and fin_data.get("revenue"):
        rev = [v for v in fin_data["revenue"] if v is not None]
        if len(rev) >= 2:
            qoq = (rev[-1] - rev[-2]) / abs(rev[-2]) * 100 if rev[-2] != 0 else 0
            qoq_s = min(20, max(0, int(10 + qoq * 0.5)))
            mom_score += qoq_s
            mom_detail.append(f"季營收 QoQ {qoq:+.1f}%")

    mom_score = min(100, max(0, mom_score))
    dims["momentum"] = {"score": mom_score, "label": "成長動能",
                        "detail": " · ".join(mom_detail) if mom_detail else "資料不足"}

    # ── 5. 管理層信譽 (15%) ─────────────────────────────────
    mgmt_score = 50  # 中性起點
    mgmt_detail = []

    # Earnings Surprise 評估 (0-30 分)
    if earnings_surprise and isinstance(earnings_surprise, dict):
        _es_verdict = earnings_surprise.get("verdict", "")
        _es_pct = abs(earnings_surprise.get("surprise_pct", 0))
        if _es_verdict == "beat":
            mgmt_score += min(30, int(15 + _es_pct * 2))
            mgmt_detail.append(f"Beat {_es_pct:.0f}%")
        elif _es_verdict == "miss":
            mgmt_score -= min(20, int(_es_pct * 1.5))
            mgmt_detail.append(f"Miss {_es_pct:.0f}%")
        elif _es_verdict == "inline":
            mgmt_score += 10
            mgmt_detail.append("Meet")

    # Guidance 達成率 (0-30 分)
    if guidance_hit_rate >= 0:
        _ghit_s = int(guidance_hit_rate * 30)
        mgmt_score += _ghit_s
        mgmt_detail.append(f"Guidance 達成 {guidance_hit_rate*100:.0f}%")

    # 資料豐富度 (0-20 分)
    data_richness = 0
    if fin_data and fin_data.get("labels"):
        data_richness += min(10, len(fin_data["labels"]) * 2)
        mgmt_detail.append(f"財報 {len(fin_data['labels'])} 季")
    if institutional and institutional.get("dates"):
        data_richness += min(5, len(institutional["dates"]))
    if valuation:
        data_richness += 5
    mgmt_score += data_richness

    mgmt_score = min(100, max(0, mgmt_score))
    if not mgmt_detail:
        mgmt_detail.append("尚無 Guidance 追蹤")
    dims["management"] = {"score": mgmt_score, "label": "管理層",
                          "detail": " · ".join(mgmt_detail)}

    # ── 加權總分 ────────────────────────────────────────────
    weights = {"earnings": 0.25, "flow": 0.20, "valuation": 0.20,
               "momentum": 0.20, "management": 0.15}
    total = sum(dims[k]["score"] * weights[k] for k in weights)
    total = min(100, max(0, round(total)))

    return {"total": total, "dimensions": dims}


def export_stock_html(stock: dict, out_dir: Path, stock_tpl_path: Path,
                      date_str: str, index_filename: str = "法說重點_總覽.html",
                      logger=None, fin_data: dict = None,
                      kpi_thresholds: dict = None) -> Path:
    """
    為單一個股輸出獨立 HTML 摘要報告。
    - 直接把 Gemini bullet 嵌入頁面，無需點連結
    - 頂部有「回總覽」按鈕
    - fin_data: 來自 fetch_mops_financials() 的財報數據（可選）
    - kpi_thresholds: settings.yaml 中定義的 KPI 閾值（可覆蓋前端判斷）
    """
    code = stock.get("code", "")
    name = stock.get("name", "")
    items = stock.get("items", [])

    # 讀取個股模板
    if not stock_tpl_path.exists():
        # 保底 inline 模板
        tpl = (
            "<!DOCTYPE html><html lang='zh-Hant'><head><meta charset='utf-8'>"
            "<title>@@CODE@@ @@NAME@@</title>"
            "<style>body{font:16px system-ui;background:#0b1020;color:#e8ebf1;padding:24px}"
            "ul{line-height:2}.item{border:1px solid #1e293b;border-radius:8px;padding:16px;margin:12px 0}"
            ".back{color:#60a5fa}</style></head><body>"
            "<a class='back' href='@@INDEX_LINK@@'>← 回總覽</a>"
            "<h1>@@CODE@@ @@NAME@@</h1>"
            "<div id='c'></div>"
            "<script>const ITEMS=@@ITEMS@@;const FINANCIALS=@@FINANCIALS@@;"
            "document.getElementById('c').innerHTML=ITEMS.map(x=>"
            "`<div class='item'><b>${x.source_name} ${x.date}</b><ul>${(x.bullets||[]).map(b=>'<li>'+b+'</li>').join('')}</ul></div>`"
            ").join('')</script></body></html>"
        )
    else:
        tpl = stock_tpl_path.read_text(encoding="utf-8")

    items_json = json.dumps(items, ensure_ascii=False, indent=2)
    financials_json = json.dumps(fin_data or {}, ensure_ascii=False)
    monthly_rev_json = json.dumps(stock.get('monthly_revenue', {}), ensure_ascii=False)
    valuation_json = json.dumps(stock.get('valuation', {}), ensure_ascii=False)
    institutional_json = json.dumps(stock.get('institutional', {}), ensure_ascii=False)
    foreign_holding_json = json.dumps(stock.get('foreign_holding', {}), ensure_ascii=False)
    scorecard_json = json.dumps(stock.get('scorecard', {}), ensure_ascii=False)
    tdcc_json = json.dumps(stock.get('tdcc', {}), ensure_ascii=False)
    momentum_json = json.dumps(stock.get('momentum', {}), ensure_ascii=False)
    surprise_json = json.dumps(stock.get('earnings_surprise', {}), ensure_ascii=False)
    kpi_thresholds_json = json.dumps(kpi_thresholds or {}, ensure_ascii=False)
    peer_research_json = json.dumps(stock.get('peer_research', {}), ensure_ascii=False)

    # 優化檔名：[代號]名稱_YYYYMMDD_法說摘要.html
    clean_date = datetime.now().strftime("%Y%m%d")
    final_name = f"[{code}]{name}_{clean_date}_法說摘要.html"
    final_name = re.sub(r'[\\/:*?"<>|]+', '_', final_name)  # + 號避免連續替換產生多個底線
    out_path = out_dir / final_name

    replacements = {
        "@@CODE@@": code,
        "@@CODE @@": code,
        "@@NAME@@": name,
        "@@NAME @@": name,
        "@@DATE@@": date_str,
        "@@DATE @@": date_str,
        "@@ITEMS@@": items_json,
        "@@ITEMS @@": items_json,
        "@@FINANCIALS@@": financials_json,
        "@@FINANCIALS @@": financials_json,
        "@@MONTHLY_REVENUE@@": monthly_rev_json,
        "@@MONTHLY_REVENUE @@": monthly_rev_json,
        "@@VALUATION@@": valuation_json,
        "@@VALUATION @@": valuation_json,
        "@@INSTITUTIONAL@@": institutional_json,
        "@@INSTITUTIONAL @@": institutional_json,
        "@@FOREIGN_HOLDING@@": foreign_holding_json,
        "@@FOREIGN_HOLDING @@": foreign_holding_json,
        "@@SCORECARD@@": scorecard_json,
        "@@SCORECARD @@": scorecard_json,
        "@@TDCC@@": tdcc_json,
        "@@TDCC @@": tdcc_json,
        "@@MOMENTUM@@": momentum_json,
        "@@MOMENTUM @@": momentum_json,
        "@@EARNINGS_SURPRISE@@": surprise_json,
        "@@EARNINGS_SURPRISE @@": surprise_json,
        "@@KPI_THRESHOLDS@@": kpi_thresholds_json,
        "@@KPI_THRESHOLDS @@": kpi_thresholds_json,
        "@@INDEX_LINK@@": f"../{index_filename}",
        "@@INDEX_LINK @@": f"../{index_filename}",
        "@@PEER_RESEARCH@@": peer_research_json,
        "@@PEER_RESEARCH @@": peer_research_json,
    }
    html = tpl
    for old, new in replacements.items():
        html = html.replace(old, new)

    out_path.write_text(html, encoding="utf-8")
    if logger:
        logger.info(f"個股報告：{out_path}")
    return out_path


def _load_existing_stock_pages(stock_dir: Path, exclude_codes: set, logger=None) -> list:
    """
    從 stocks/ 目錄讀入已產生的個股 HTML 檔，提取 const ITEMS JSON。
    用於補充 --stocks 選股時的跨股趨勢分析資料。
    exclude_codes: 本次已處理過的股票代碼，副阵。
    """
    import json as _json, re as _re, os as _os
    pages = {}
    if not stock_dir.exists():
        return []
    for fp in sorted(stock_dir.glob("*.html"), key=_os.path.getmtime, reverse=True):
        fname = fp.name
        m = _re.match(r'^\[(\d+)\](.+?)_(\d{8})_', fname)
        if not m:
            continue
        code = m.group(1)
        name = m.group(2)
        if code in exclude_codes or code in pages:
            continue  # 跳過本次已處理 & 只取最新一筆
        try:
            txt = fp.read_text(encoding='utf-8')
            # 提取 const ITEMS = [...]
            mi = _re.search(r'const\s+ITEMS\s*=\s*(\[.*?\])\s*;', txt, _re.DOTALL)
            if not mi:
                continue
            items_raw = _json.loads(mi.group(1))
            # 只保留 bullets 字段即可
            items = []
            for it in items_raw:
                bullets = it.get('bullets') or []
                if bullets:
                    items.append({
                        'date': it.get('date', ''),
                        'source_name': it.get('source_name', ''),
                        'bullets': bullets,
                        'score': it.get('score', 0)
                    })
            if items:
                pages[code] = {'code': code, 'name': name, 'items': items, '_from_cache': True}
        except Exception as e:
            if logger:
                logger.debug(f'_load_existing_stock_pages skip {fname}: {e}')
    result = list(pages.values())
    if logger and result:
        logger.info(f'從先前 HTML 讀入 {len(result)} 檔跨股資料：{", ".join(p["code"]+p["name"] for p in result[:6])}')
    return result


def _check_kpi_alerts(stock_name: str, fin_data: dict, kpi: dict, logger) -> None:
    """
    檢查 MOPS 財報 KPI 是否觸發閾值警示，直接輸出 WARNING log。
    目前檢查：
      - 毛利率連跌 N 季（依 kpi_thresholds.gm_drop_danger_quarters）
      - 毛利率連跌 N 季（依 kpi_thresholds.gm_drop_warn_quarters）
      - 季營收 QoQ 急跌（依 kpi_thresholds.revenue_qoq_warn_pct）
    """
    if not fin_data or not logger:
        return
    kpi = kpi or {}
    gm = [v for v in (fin_data.get("gross_margin") or []) if v is not None]
    rev = [v for v in (fin_data.get("revenue") or []) if v is not None]
    labels = fin_data.get("labels", [])

    # 毛利率連跌
    if len(gm) >= 2:
        drop_danger = kpi.get("gm_drop_danger_quarters", 3)
        drop_warn   = kpi.get("gm_drop_warn_quarters", 2)
        consecutive = 1
        for i in range(len(gm) - 1, 0, -1):
            if gm[i] < gm[i - 1]:
                consecutive += 1
            else:
                break
        if consecutive >= drop_danger:
            logger.warning(
                f"🚨 KPI [{stock_name}] 毛利率連跌 {consecutive} 季"
                f"（最近：{gm[-3:]}），觸發危險閾值（≥{drop_danger} 季）"
            )
        elif consecutive >= drop_warn:
            logger.warning(
                f"⚠ KPI [{stock_name}] 毛利率連跌 {consecutive} 季"
                f"（最近：{gm[-3:]}），注意下行趨勢"
            )

    # 季營收 QoQ 急跌
    warn_pct = kpi.get("revenue_qoq_warn_pct", -20)
    if len(rev) >= 2 and rev[-2] and rev[-2] != 0:
        qoq_pct = (rev[-1] / rev[-2] - 1) * 100
        if qoq_pct <= warn_pct:
            lbl = labels[-1] if labels else ""
            logger.warning(
                f"⚠ KPI [{stock_name}] 季營收 QoQ {qoq_pct:.1f}%"
                f"（{lbl}：{rev[-1]:.2f}B vs {rev[-2]:.2f}B），觸發衰退閾值（≤{warn_pct}%）"
            )


def _prefetch_twse_data(inst_days: int = 20, fh_weeks: int = 4,
                        logger=None, verify: bool = True) -> None:
    """預先載入所有 TWSE 日期快取（T86 法人 + MI_QFIIS 外資持股）。

    使用 ThreadPoolExecutor 平行化多日期的 API 呼叫，大幅縮短首次執行時間。
    已快取的日期會自動跳過（from SQLite or memory）。
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    today = datetime.now()

    # 收集所需的交易日（跳過週末）
    def _weekdays(max_cal_days):
        out = []
        for i in range(max_cal_days):
            d = today - timedelta(days=i)
            if d.weekday() < 5:
                out.append(d.strftime("%Y%m%d"))
        return out

    # T86 需要 inst_days 個交易日，MI_QFIIS 需要 fh_weeks+1 個（每週一筆）
    all_dates = _weekdays(inst_days * 2 + 10)

    # 篩選出尚未快取的日期
    uncached_inst = [d for d in all_dates if d not in _TWSE_INST_CACHE
                     and _cache_get(_cache_key("twse_inst", d), max_age_hours=720) is None]
    uncached_fh = [d for d in all_dates[:fh_weeks * 10]
                   if d not in _TWSE_FOREIGN_CACHE
                   and _cache_get(_cache_key("twse_foreign", d), max_age_hours=720) is None]

    total_uncached = len(uncached_inst) + len(uncached_fh)
    if total_uncached == 0:
        if logger:
            logger.info("⚡ TWSE 資料全部命中快取，跳過預取")
        return

    if logger:
        logger.info(f"⚡ 預取 TWSE 資料：T86 {len(uncached_inst)} 日 + MI_QFIIS {len(uncached_fh)} 日（共 {total_uncached} 次 API）")

    # 以 2 workers 平行取得（TWSE 對高併發敏感，不宜太多）
    def _fetch_inst(ds):
        return ("inst", ds, _fetch_twse_institutional_day(ds, logger=logger, verify=verify))

    def _fetch_fh(ds):
        return ("fh", ds, _fetch_twse_foreign_day(ds, logger=logger, verify=verify))

    tasks = [("inst", d) for d in uncached_inst] + [("fh", d) for d in uncached_fh]

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = []
        for kind, ds in tasks:
            if kind == "inst":
                futures.append(pool.submit(_fetch_inst, ds))
            else:
                futures.append(pool.submit(_fetch_fh, ds))

        done = 0
        for f in as_completed(futures):
            try:
                f.result()
            except Exception as e:
                if logger:
                    logger.debug(f"TWSE prefetch error: {e}")
            done += 1

    if logger:
        logger.info(f"⚡ TWSE 預取完成（{done}/{total_uncached}）")


def export_all_stocks(all_pages: list, base_dir: Path, stock_tpl_path: Path,
                      date_str: str, index_filename: str, logger=None,
                      cfg: dict = None) -> list:
    """
    批次為每一個股輸出獨立 HTML 到 base_dir/stocks/ 子目錄。
    回傳生成的檔案路徑清單。
    會為每一個股呼叫 fetch_mops_financials() 補充財報數據。
    """
    out_dir = base_dir / "stocks"
    out_dir.mkdir(parents=True, exist_ok=True)
    verify_ssl = (cfg or {}).get("verify_ssl", True)
    finmind_token = (cfg or {}).get("finmind", {}).get("token", "")

    # P2-6：預先平行載入 TWSE 日期快取，後續各股查表即秒回
    _prefetch_twse_data(inst_days=20, fh_weeks=4, logger=logger, verify=verify_ssl)
    # 估值也預取一次（全市場單次 API）
    _fetch_twse_valuation_all(logger=logger, verify=verify_ssl)
    # TDCC 股權分散：全市場一次 CSV 下載，快取 7 天
    _fetch_tdcc_all(logger=logger, verify=verify_ssl)

    paths = []
    for stock in all_pages:
        try:
            code = stock.get("code", "")
            # 嘗試抓 MOPS 財報數據（優先使用主迴圈預取的資料）
            fin_data = stock.pop("_pre_fin", None) or {}
            if not fin_data and code:
                try:
                    fin_data = fetch_mops_financials(code, verify=verify_ssl, logger=logger)
                    if fin_data:
                        logger and logger.info(f"📊 [{code}] MOPS 財報取得 {len(fin_data.get('labels',[]))} 季")
                    else:
                        logger and logger.debug(f"📊 [{code}] MOPS 財報無數據，圖表依賴 Gemini")
                except Exception as fe:
                    logger and logger.debug(f"fetch_mops_financials 失敗 ({code}): {fe}")
            elif fin_data:
                logger and logger.info(f"📊 [{code}] MOPS 財報（主迴圈預取）{len(fin_data.get('labels',[]))} 季")

            # 嘗試抓 FinMind 月營收（不影響主流程）
            monthly_rev = {}
            if code:
                try:
                    monthly_rev = fetch_monthly_revenue(code, months=12,
                                                        token=finmind_token,
                                                        logger=logger)
                    if monthly_rev:
                        logger and logger.info(f"📅 [{code}] 月營收取得 {len(monthly_rev.get('labels',[]))} 個月")
                    else:
                        logger and logger.debug(f"📅 [{code}] 月營收無數據")
                except Exception as me:
                    logger and logger.debug(f"fetch_monthly_revenue 失敗 ({code}): {me}")
            stock['monthly_revenue'] = monthly_rev

            # 嘗試抓 TWSE 估值指標（P/E、P/B、殖利率）
            valuation = {}
            if code:
                try:
                    valuation = fetch_twse_valuation(code, logger=logger, verify=verify_ssl)
                except Exception as ve:
                    logger and logger.debug(f"fetch_twse_valuation 失敗 ({code}): {ve}")
            stock['valuation'] = valuation
            # 結合 MOPS EPS 計算前瞻估值（年化PE、最近季EPS），不需 --deep-analysis
            if valuation and fin_data:
                valuation = _compute_forward_valuation(fin_data, valuation)
                stock['valuation'] = valuation

            # 同業估值比較（如主 pipeline 有提取競品，或 settings 有 peers 配置）
            _search_kw_ex = stock.pop("_search_kw", {})
            _peers_cfg = (cfg or {}).get("sector_peers", {}).get(code, {}).get("peers", [])
            if not _peers_cfg:
                _peers_cfg = (cfg or {}).get("sector_peers", {}).get("default", {}).get("peers", [])
            _competitors_ex = _search_kw_ex.get("competitors", [])
            if _competitors_ex or _peers_cfg:
                _peer_list = _fetch_peer_valuations(
                    _competitors_ex, _peers_cfg, code, stock.get("name", ""),
                    logger=logger)
                if _peer_list:
                    valuation["peers"] = _peer_list
                    stock['valuation'] = valuation
                    if logger:
                        logger.info(f"📊 [{code}] 同業估值：{len(_peer_list)} 檔")

            # 專家級競品研究
            peer_research = {}
            _enable_peer_research = (cfg or {}).get("summarizer", {}).get(
                "enable_peer_research", False)
            _peer_list_for_research = list(valuation.get("peers", []))
            # 補入 TWSE 未匹配但 AI 識別的競品（如已下市公司）
            _existing_names = {p.get("name", "") for p in _peer_list_for_research}
            for _raw_comp in _competitors_ex:
                if (_raw_comp not in _existing_names
                        and _raw_comp != stock.get("name", "")):
                    _peer_list_for_research.append({
                        "name": _raw_comp, "code": _raw_comp,
                        "foreign": True})
                    _existing_names.add(_raw_comp)
            if _peer_list_for_research and _enable_peer_research:
                try:
                    _max_pr = (cfg or {}).get("summarizer", {}).get(
                        "peer_research_max_peers", 3)
                    _stock_name = stock.get("name", "")
                    _comp_intel = _fetch_competitor_intel(
                        _peer_list_for_research, code, _stock_name,
                        cfg or {}, logger=logger, max_peers=_max_pr)
                    if _comp_intel:
                        _main_bullets = []
                        for it in stock.get("items", [])[:2]:
                            _main_bullets.extend((it.get("bullets") or [])[:10])
                        _main_fin_ctx = _format_fin_context(fin_data) if fin_data else ""
                        _main_val_ctx = stock.get("_val_ctx", "")
                        peer_research = _generate_peer_research(
                            {"code": code, "name": _stock_name,
                             "bullets": _main_bullets,
                             "fin_context": _main_fin_ctx,
                             "val_ctx": _main_val_ctx},
                            _comp_intel, cfg or {}, logger=logger)
                        if peer_research and logger:
                            logger.info(f"🔬 [{code}] 競品研究完成："
                                        f"{peer_research.get('competitors_analyzed', [])}")
                except Exception as pre:
                    if logger:
                        logger.warning(f"⚠ [{code}] 競品研究失敗：{pre}")
            stock['peer_research'] = peer_research

            # 嘗試抓 TWSE 三大法人買賣超（不影響主流程）
            institutional = {}
            if code:
                try:
                    institutional = fetch_twse_institutional(
                        code, days=20, logger=logger, verify=verify_ssl)
                except Exception as ie:
                    logger and logger.debug(f"fetch_twse_institutional 失敗 ({code}): {ie}")
            stock['institutional'] = institutional

            # 嘗試抓 TWSE 外資持股比例（不影響主流程）
            foreign_holding = {}
            if code:
                try:
                    foreign_holding = fetch_twse_foreign_holding(
                        code, weeks=4, logger=logger, verify=verify_ssl)
                except Exception as fhe:
                    logger and logger.debug(f"fetch_twse_foreign_holding 失敗 ({code}): {fhe}")
            stock['foreign_holding'] = foreign_holding

            # TDCC 股權分散表
            tdcc = {}
            if code:
                try:
                    tdcc = fetch_tdcc_distribution(code, logger=logger, verify=verify_ssl)
                except Exception as tde:
                    logger and logger.warning(f"⚠ TDCC 失敗 ({code}): {tde}")
            if tdcc and logger:
                conc = tdcc.get('concentration', '?')
                mega = tdcc.get('groups', {}).get('千張大戶(>1000張)', {}).get('pct', 0)
                logger.info(f"📊 [{code}] TDCC 籌碼: {conc} (千張{mega:.1f}%, 總戶{tdcc.get('total_holders', 0):,})")
            elif not tdcc and logger:
                logger.warning(f"⚠ [{code}] TDCC 無資料（籌碼分析將跳過）")
            stock['tdcc'] = tdcc

            # 技術動能指標（FinMind 日K）
            momentum = {}
            if code:
                try:
                    momentum = fetch_price_momentum(code, days=270,
                                                     logger=logger, verify=verify_ssl)
                except Exception as moe:
                    logger and logger.warning(f"⚠ 動能指標失敗 ({code}): {moe}")
            if not momentum and code and logger:
                logger.warning(f"⚠ [{code}] 動能指標無資料（可能 FinMind 限額或網路問題）")
            stock['momentum'] = momentum

            # 盈餘驚喜分析（移至 scorecard 之前，供管理層評分使用）
            earnings_surprise = {}
            if fin_data:
                try:
                    earnings_surprise = compute_earnings_surprise(
                        fin_data, stock.get('monthly_revenue', {}), logger=logger)
                except Exception as ese:
                    logger and logger.warning(f"⚠ compute_earnings_surprise 失敗 ({code}): {ese}")
            stock['earnings_surprise'] = earnings_surprise

            # Guidance 達成率（從 bullets 萃取）
            _guidance_rate = -1.0
            _stock_bullets = []
            for _item in stock.get("items", []):
                _stock_bullets.extend(_item.get("bullets", []))
            if _stock_bullets:
                _guidance_rate = _extract_guidance_hit_rate(_stock_bullets)

            # KPI 複合評分卡
            scorecard = _compute_kpi_scorecard(
                fin_data, valuation, institutional, foreign_holding,
                stock.get('monthly_revenue', {}), tdcc=tdcc,
                earnings_surprise=earnings_surprise,
                guidance_hit_rate=_guidance_rate)
            stock['scorecard'] = scorecard
            if scorecard and logger:
                logger.info(
                    f"⭐ [{code}] 綜合評分 {scorecard['total']}/100  "
                    + " | ".join(f"{d['label']}={d['score']}" for d in scorecard['dimensions'].values())
                )

            # KPI 伺服端警示（在產生 HTML 前即輸出到 log，方便 console 監控）
            if fin_data:
                _check_kpi_alerts(
                    f"{code} {stock.get('name', '')}",
                    fin_data,
                    (cfg or {}).get("kpi_thresholds", {}),
                    logger
                )

            p = export_stock_html(
                stock, out_dir, stock_tpl_path, date_str,
                index_filename=index_filename, logger=logger,
                fin_data=fin_data,
                kpi_thresholds=(cfg or {}).get("kpi_thresholds")
            )
            # 把 MOPS 財報 + 個股頁連結寫回 stock dict（供總覽報告圖表 / 導航使用）
            stock['financials'] = fin_data if fin_data else {}
            stock['detail_link'] = f"stocks/{p.name}"
            paths.append(p)
        except Exception as e:
            if logger:
                logger.warning(f"個股報告輸出失敗 {stock.get('code')}: {e}")
    return paths



# ---------------------------
# 主流程
# ---------------------------

def main():
    script_dir = Path(__file__).resolve().parent
    default_cfg = script_dir / "settings.yaml"
    default_tpl = script_dir / "report_template.html"
    default_log = script_dir / "briefings.log"

    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(default_cfg), help="settings.yaml")
    ap.add_argument("--template", default=str(default_tpl), help="HTML 總覽樣板")
    ap.add_argument("--stock-tpl", default=str(script_dir / "stock_template.html"),
                    help="個股獨立 HTML 樣板")
    ap.add_argument("--open", action="store_true", help="產出後自動以瀏覽器開啟")
    ap.add_argument("--demo", action="store_true", help="使用內建範例不抓 RSS")
    ap.add_argument("--stocks", default="", help="只分析指定股票（逗號分隔），例如 --stocks 2330,3661")
    ap.add_argument("--single-stock", action="store_true",
                    help="強制啟用單股深度分析模式（需搭配 --stocks 指定單一代碼）")
    ap.add_argument("--list", action="store_true", dest="list_stocks", help="列出投組所有股票後結束")
    ap.add_argument("--engine", default="", help="引擎覆蓋，不修改 settings.yaml (gemini|claude|groq|deepseek|ollama|textrank)")
    ap.add_argument("--profile", default="", help="套用 settings.yaml 中定義的 profiles 名稱")
    ap.add_argument("--no-cache", action="store_true", help="忽略快取，強制重新抓取所有資料")
    ap.add_argument("--deep-analysis", action="store_true",
                    help="啟用 AI 產業深度研究（競爭優勢/產業定位/成長動能/策略評估）")
    ap.add_argument("--deep-web-search", action="store_true",
                    help="深度研究啟用網路搜尋補充（產品技術/優劣勢/產業地位，需同時啟用 --deep-analysis）")
    ap.add_argument("--deep-research", action="store_true",
                    help="啟用多步驟深度研究（研究規劃→多輪搜尋→綜合分析），隱含 --deep-analysis --deep-web-search")
    args = ap.parse_args()
    # --deep-research 隱含 --deep-analysis + --deep-web-search
    if args.deep_research:
        args.deep_analysis = True
        args.deep_web_search = True

    logger = setup_logger(default_log)
    logger.info("="*80)
    logger.info("🚀 啟動法說重點報告程式（hardened）")
    logger.info(f"工作目錄: {Path().resolve()}")
    logger.info(f"程式目錄: {script_dir}")
    logger.info(f"設定檔  : {Path(args.config).resolve()}")
    logger.info(f"樣板檔  : {Path(args.template).resolve()}")
    logger.info("="*80)

    # 依賴檢查
    deps = import_deps(logger)
    yaml = deps["yaml"]; pd = deps["pd"]; requests = deps["requests"]
    feedparser = deps["feedparser"]; lxml_html = deps["lxml_html"]; Document = deps["Document"]

    # 載入設定
    try:
        cfg = load_settings(Path(args.config), yaml, logger)
        logger.info(f"settings 讀到的 portfolio_path: {cfg.get('portfolio_path')}")
    except Exception:
        print("❌ 無法讀取設定檔，請查看 briefings.log")
        return 1

    cfg, selected_profile = _apply_profile_config(cfg, args.profile, logger)

    # 快取初始化
    global _CACHE_ENABLED
    if args.no_cache:
        _CACHE_ENABLED = False
        logger.info("🚫 快取已停用（--no-cache）")
    else:
        try:
            _cache_init(script_dir)
            stats = _cache_stats()
            logger.info(f"💾 快取已啟用（{stats.get('total', 0)} 筆記錄）")
        except Exception as e:
            _CACHE_ENABLED = False
            logger.warning(f"快取初始化失敗，本次不使用快取：{e}")

    # API Key 自動偵測引擎和模型（其後可被 --engine 命令列覆蓋）
    cfg = _autofix_engine_config(cfg, logger)

    # 命令列引擎覆蓋（優先於 settings.yaml）
    if args.engine:
        _eng_override = args.engine.lower()
        cfg.setdefault("summarizer", {})["engine"] = _eng_override
        _profiles = cfg.get("profiles", {})
        _matched_profile = None
        for _pn, _pv in _profiles.items():
            if isinstance(_pv, dict) and _pv.get("engine", "").lower() == _eng_override:
                _matched_profile = (_pn, _pv)
                break
        if _matched_profile:
            _pn, _pv = _matched_profile
            for _pk in ("api_key", "model", "base_url"):
                if _pk in _pv:
                    cfg["summarizer"][_pk] = _pv[_pk]
            cfg["summarizer"]["profile_name"] = _pn
            logger.info(f"🔧 引擎已由命令列覆蓋為: {_eng_override}（自動套用 profile '{_pn}'）")
        else:
            logger.info(f"🔧 引擎已由命令列覆蓋為: {_eng_override}")

    _s_cfg = cfg.get("summarizer", {})
    profile_label = _s_cfg.get("profile_name") or selected_profile or "default"
    _s_cfg["profile_name"] = profile_label
    logger.info(
        "🧩 Profile: %s | Engine: %s | Model: %s | Key: %s",
        profile_label,
        _s_cfg.get("engine", "(未設定)"),
        _s_cfg.get("model", "(未設定)"),
        _mask_key(_s_cfg.get("api_key", ""))
    )

    # Ollama warm-up：確認模型已載入，否則等候最多 60s
    _s_cfg_early = cfg.get("summarizer", {})
    if _s_cfg_early.get("engine", "").lower() == "ollama":
        _warmup_model = _s_cfg_early.get("model", "qwen2.5:14b")
        _warmup_url   = _s_cfg_early.get("ollama_base_url", "http://localhost:11434/v1")
        import requests as _wreq
        print(f"🔄 Ollama warm-up ({_warmup_model})，請稍候...", flush=True)
        for _wi in range(4):  # 最多等 4×15=60s
            try:
                _wr = _wreq.post(
                    f"{_warmup_url.rstrip('/')}/chat/completions",
                    headers={"Content-Type":"application/json","Authorization":"Bearer ollama"},
                    json={"model":_warmup_model,"messages":[{"role":"user","content":"準備就緒"}],"max_tokens":3},
                    timeout=30
                )
                if _wr.status_code == 200:
                    print(f"✅ Ollama {_warmup_model} 已就緒", flush=True)
                    break
                else:
                    raise Exception(f"HTTP {_wr.status_code}")
            except Exception as _we:
                if _wi < 3:
                    print(f"⏳ Ollama 模型載入中，15s 後重試... ({_we})", flush=True)
                    time.sleep(15)
                else:
                    print(f"⚠️  Ollama warm-up 失敗，將發生引擎回退勳頼：{_we}", flush=True)
                    logger.warning(f"Ollama warm-up 失敗: {_we}")

    # DEMO 模式：直接給資料
    all_pages = []
    if args.demo:
        all_pages = [
            {"code":"2330","name":"台積電","items":[
                {"date": datetime.now().strftime("%Y-%m-%d"), "source_name":"DEMO","url":"#","score":0.92,
                 "bullets":["Q3 營收優於指引，上修全年資本支出。","AI 需求延續至 2026，CoWoS 產能持續擴充。","下季營收季增 8%~10%。"],"snippet":""}
            ]},
            {"code":"3661","name":"世芯","items":[
                {"date": datetime.now().strftime("%Y-%m-%d"), "source_name":"DEMO","url":"#","score":0.87,
                 "bullets":["高階 AI 加速器 ASIC 進入量產。","明年動能來自多顆 3nm 設計贏單。"],"snippet":""}
            ]}
        ]
    else:
        # 讀取投組：優先從資料庫，fallback 到 Excel
        stocks = []
        db_path = cfg.get("portfolio_db")
        if db_path:
            stocks = load_portfolio_from_db(db_path, logger)

        if not stocks:
            # Fallback: Excel
            try:
                stocks = load_portfolio(
                    cfg["portfolio_path"],
                    cfg["portfolio_code_col"],
                    cfg.get("portfolio_name_col","公司名稱"),
                    pd, logger
                )
            except Exception:
                logger.exception("❌ 投資組合讀取失敗")
                print("❌ 投資組合讀取失敗，請查看 briefings.log")
                return 1

        if not stocks:
            logger.warning("⚠ 投資組合為空，仍會輸出一份『無資料』的 HTML。")
        else:
            logger.info(f"共 {len(stocks)} 檔投組標的")

        # --list：列出所有股票後結束
        if args.list_stocks:
            print(f"\n  投資組合共 {len(stocks)} 檔：")
            print(f"  {'代碼':<8} {'名稱'}")
            print(f"  {'-'*30}")
            for s in stocks:
                print(f"  {s['code']:<8} {s.get('name','')}")
            print()
            return 0

        # --stocks：過濾指定股票
        if args.stocks:
            selected = {c.strip() for c in args.stocks.split(',') if c.strip()}
            before = len(stocks)
            stocks = [s for s in stocks if str(s['code']).strip() in selected]
            logger.info(f"已篩選 {len(stocks)}/{before} 檔：{', '.join(selected)}")
            print(f"  已選擇 {len(stocks)} 檔：{', '.join(s['code']+' '+s.get('name','') for s in stocks)}")
            if not stocks:
                print("  找不到指定的股票代碼，請用 --list 查看可用代碼")
                return 1

        if args.single_stock:
            if not args.stocks:
                print("  --single-stock 需搭配 --stocks 指定單一股票代碼")
                logger.warning("--single-stock 啟用但未指定 --stocks，已中止")
                return 1
            if len(stocks) != 1:
                print("  單股模式僅能處理一檔，請確認 --stocks 只含單一代碼")
                logger.warning("--single-stock 啟用但篩選結果多於一檔：%s", ', '.join(s['code'] for s in stocks))
                return 1
            _target = stocks[0]
            logger.info(f"🔬 單股深度模式啟用：{_target.get('code')} {_target.get('name','')}")
            print(f"🔬 單股深度模式：{_target.get('code')} {_target.get('name','')}")

        # Step 2E: 預取估值全市場資料，供深度分析/論點合成使用
        verify_ssl = cfg.get("verify_ssl", True)
        try:
            _fetch_twse_valuation_all(logger=logger, verify=verify_ssl)
        except Exception as _ve:
            logger and logger.debug(f"估值預取失敗（不影響主流程）：{_ve}")

        for s in stocks:
            try:
                code = str(s.get("code") or s["code"]).strip()
                name = str(s.get("name", "")).strip()
                logger.info(f"—— 擷取 {code} {name} ——")
                _stock_pdf_bytes = []  # 收集本股 MOPS PDF bytes（NotebookLM 模式用）

                # 1) RSS：失敗不中斷，確保後面仍會跑 MOPS
                rss = []
                try:
                    rss = fetch_rss_items(s, cfg, feedparser, requests, logger)
                except Exception as e:
                    logger.exception(f"RSS 擷取失敗但不中斷：{code} {e}")
                    rss = []
                if not rss:
                    logger.warning(f"⚠ RSS 無資料：{code} {name}")

                # 摘要引擎選擇
                s_cfg = cfg.get("summarizer", {})
                _engine = s_cfg.get("engine", "textrank").lower()
                use_gemini   = (_engine == "gemini")
                use_claude   = (_engine == "claude")
                use_groq     = (_engine == "groq")
                use_deepseek = (_engine == "deepseek")
                use_ollama   = (_engine == "ollama")
                ai_key = s_cfg.get("api_key", "")
                gemini_key = ai_key  # backward compat
                gemini_model  = s_cfg.get("model", "gemini-2.5-flash")
                claude_model  = s_cfg.get("model", "claude-sonnet-4-5")
                groq_model    = s_cfg.get("model", "llama-3.3-70b-versatile")
                deepseek_model = s_cfg.get("model", "deepseek-v4-flash")
                deepseek_url  = s_cfg.get("base_url", "https://api.deepseek.com/v1")
                ollama_model  = s_cfg.get("model", "qwen2.5:14b")
                ollama_url    = s_cfg.get("ollama_base_url", "http://localhost:11434/v1")
                fallback_models = s_cfg.get("fallback_models", [])
                max_bul = s_cfg.get("max_bullets", 6)
                max_summarize = cfg.get("per_stock_max_summarize", 5)
                # Gemini Vision 可獨立于主引擎之外。若有独立的 gemini_vision_key，即使 engine=groq 也能用 Vision 讀圖 PDF
                vision_key   = s_cfg.get("gemini_vision_key", "").strip() or (ai_key if use_gemini else "")
                vision_model = s_cfg.get("gemini_vision_model", "gemini-2.5-flash")

                # Gemini 熔斷時的 fallback 引擎設定（PyMuPDF 文字 → 主引擎摘要）
                _engine_fb_cfg = None
                if not use_gemini and ai_key:
                    _engine_fb_cfg = {
                        "engine": _engine, "api_key": ai_key, "model": s_cfg.get("model", ""),
                        "base_url": s_cfg.get("base_url", ""),
                    }
                elif use_gemini:
                    _ds_prof = cfg.get("profiles", {}).get("deepseek", {})
                    if _ds_prof.get("api_key"):
                        _engine_fb_cfg = {
                            "engine": "deepseek",
                            "api_key": _ds_prof["api_key"],
                            "model": _ds_prof.get("model", "deepseek-v4-flash"),
                            "base_url": _ds_prof.get("base_url", "https://api.deepseek.com/v1"),
                        }

                # 同業族群查表（來自 settings.yaml sector_peers，由使用者人工維護）
                _sp = cfg.get("sector_peers", {})
                _peer_info = _sp.get(str(code)) or _sp.get("default") or {}
                _peers = _peer_info.get("peers", []) if isinstance(_peer_info, dict) else []
                # 若未設定，_peers 為空列表 → AI 從法說/新聞文本自行識別同業

                # P2-4：預先抓取 MOPS 財報並計算差異值，注入 LLM prompt
                _pre_fin = {}
                _fin_ctx = ""
                if code:
                    try:
                        _pre_fin = fetch_mops_financials(code, verify=verify_ssl, logger=logger)
                        if _pre_fin:
                            _fin_ctx = _format_fin_context(_pre_fin)
                            logger.info(f"📊 [{code}] 預計算財報差異值 {len(_pre_fin.get('labels',[]))} 季 → 注入 prompt")
                    except Exception as _pfe:
                        logger.debug(f"MOPS 預取失敗 ({code}): {_pfe}")

                # Step 2E: 取得估值指標，結合最近季度 EPS 推算前瞻估值
                _valuation_early = {}
                _val_ctx = ""
                if code:
                    try:
                        _valuation_early = fetch_twse_valuation(code, logger=logger, verify=verify_ssl)
                    except Exception:
                        pass
                # 結合 MOPS 財報 EPS 計算前瞻估值
                if _valuation_early and _pre_fin:
                    _valuation_enhanced = _compute_forward_valuation(_pre_fin, _valuation_early)
                else:
                    _valuation_enhanced = dict(_valuation_early) if _valuation_early else {}
                if _valuation_enhanced:
                    _vp = []
                    # Trailing PE（TWSE 公告）
                    if _valuation_enhanced.get("pe"):
                        _vp.append(f"Trailing PE {_valuation_enhanced['pe']:.1f}x")
                    # 最近一季年化 PE（前瞻推估）
                    if _valuation_enhanced.get("pe_forward"):
                        _q_lbl = _valuation_enhanced.get("latest_q_label", "")
                        _vp.append(f"最近1季({_q_lbl})年化PE {_valuation_enhanced['pe_forward']:.1f}x")
                    if _valuation_enhanced.get("pb"):
                        _vp.append(f"PB {_valuation_enhanced['pb']:.1f}x")
                    if _valuation_enhanced.get("dy"):
                        _vp.append(f"殖利率 {_valuation_enhanced['dy']:.1f}%")
                    # EPS 明細
                    if _valuation_enhanced.get("latest_q_eps") is not None:
                        _vp.append(f"最近1季EPS {_valuation_enhanced['latest_q_eps']:.2f}")
                    if _valuation_enhanced.get("trailing_4q_eps") is not None:
                        _cnt = _valuation_enhanced.get("trailing_4q_count", 4)
                        _vp.append(f"近{_cnt}季EPS合計 {_valuation_enhanced['trailing_4q_eps']:.2f}")
                    _val_ctx = " | ".join(_vp)

                def _summarize(text_in, title_in=""):
                    src = text_in or title_in
                    if use_claude and ai_key and src:
                        return claude_summarize(src, name, ai_key, claude_model, max_bul, logger,
                                                peers=_peers, fin_context=_fin_ctx)
                    if use_gemini and ai_key and src:
                        return gemini_summarize(
                            src, name, ai_key, gemini_model, max_bul, logger,
                            fallback_models=fallback_models, peers=_peers, fin_context=_fin_ctx
                        )
                    if use_groq and ai_key and src:
                        return groq_summarize(src, name, ai_key, groq_model, max_bul, logger,
                                              peers=_peers, fin_context=_fin_ctx)
                    if use_deepseek and ai_key and src:
                        return deepseek_summarize(src, name, ai_key, deepseek_model, max_bul, logger,
                                                  base_url=deepseek_url, peers=_peers, fin_context=_fin_ctx)
                    if use_ollama and src:
                        return ollama_summarize(src, name, ai_key, ollama_model, max_bul,
                                                 logger, base_url=ollama_url, peers=_peers,
                                                 fin_context=_fin_ctx)
                    return {"bullets": summarize_text(src, max_bullets=max_bul), "chart": {}}

                enriched = []
                gemini_calls = 0

                # ── RSS 整合摘要：所有財經新聞彙為一條，備註來源媒體 ──────────
                if rss:
                    _rss_sources: list[str] = []  # 去重後的媒體名稱
                    _rss_urls:    list[str] = []
                    _rss_entries: list[str] = []
                    _rss_titles:  list[str] = []  # fallback 用
                    _seen_fp:     set[str] = set()

                    def _strip_source_prefix(txt: str) -> str:
                        txt = (txt or "").replace('\xa0', ' ').strip()
                        return re.sub(r'^\s*\[[^\]]{1,25}\]\s*', '', txt).strip()

                    def _ngram_sim(a: str, b: str, n: int = 3) -> float:
                        """字元 n-gram 相似度（Jaccard），用於偵測改寫標題的重複新聞。"""
                        a = re.sub(r'\s+', '', a.lower())
                        b = re.sub(r'\s+', '', b.lower())
                        if len(a) < n or len(b) < n:
                            return 1.0 if a == b else 0.0
                        sa = {a[i:i+n] for i in range(len(a)-n+1)}
                        sb = {b[i:i+n] for i in range(len(b)-n+1)}
                        inter = len(sa & sb)
                        union = len(sa | sb)
                        return inter / union if union else 0.0

                    def _normalize_url(url: str) -> str:
                        """去除 URL 追蹤參數以利去重。"""
                        try:
                            from urllib.parse import urlparse, parse_qs, urlencode, urlunparse
                            p = urlparse(url)
                            qs = {k: v for k, v in parse_qs(p.query).items()
                                  if not k.lower().startswith(('utm_', 'fbclid', 'gclid', 'ref'))}
                            return urlunparse(p._replace(query=urlencode(qs, doseq=True)))
                        except Exception:
                            return url

                    _accepted_titles: list[str] = []
                    _seen_urls: set[str] = set()

                    for _it in rss:
                        _sn = _it.get("source_name") or _source_name(_it.get("url", ""), "未知來源")
                        if _sn not in _rss_sources:
                            _rss_sources.append(_sn)
                        _url = _it.get("url", "")
                        if _url:
                            _rss_urls.append(_url)
                        _title = _strip_source_prefix(_it.get("title", ""))
                        _snippet = _strip_source_prefix(_it.get("snippet", ""))
                        if not _title:
                            continue
                        # URL 正規化去重
                        _norm_url = _normalize_url(_url) if _url else ""
                        if _norm_url and _norm_url in _seen_urls:
                            continue
                        if _norm_url:
                            _seen_urls.add(_norm_url)
                        # 精確指紋去重
                        fingerprint = (_title[:60] + (_snippet or "")[:60]).lower()
                        if fingerprint in _seen_fp:
                            continue
                        _seen_fp.add(fingerprint)
                        # n-gram 相似度去重（偵測改寫標題）
                        _is_dup = False
                        for _prev in _accepted_titles:
                            if _ngram_sim(_title, _prev) > 0.7:
                                _is_dup = True
                                break
                        if _is_dup:
                            continue
                        _accepted_titles.append(_title)
                        _rss_titles.append(_title)
                        entry = f"[{_sn}] {_title}"
                        if _snippet:
                            entry += f"：{_snippet[:260]}"
                        _rss_entries.append(entry.strip())

                    _combined_text = "\n".join(_rss_entries[:40])
                    _latest_date   = max((it.get("date", "") for it in rss),
                                        default=datetime.now().strftime("%Y-%m-%d"))
                    _src_label     = "\u3001".join(_rss_sources[:6]) + ("…" if len(_rss_sources) > 6 else "")

                    # RSS 新聞交給 LLM 做深度分析（搭配快取避免重複呼叫）
                    _rss_ck = _cache_key("llm_rss", code, _latest_date, _engine)
                    _rss_cached = _cache_get(_rss_ck, max_age_hours=6)
                    _rss_bullets = None
                    _rss_chart = {}

                    if _rss_cached is not None:
                        _rss_bullets = _rss_cached.get("bullets", [])
                        _rss_chart = _rss_cached.get("chart", {})
                        if logger:
                            logger.info(f"💾 RSS 摘要（快取）：{name}")
                    else:
                        try:
                            _rss_result = _summarize(_combined_text, title_in=f"{name} 財經新聞")
                            if isinstance(_rss_result, dict):
                                _rss_bullets = _rss_result.get("bullets", [])
                                _rss_chart = _rss_result.get("chart", {})
                            elif isinstance(_rss_result, list):
                                _rss_bullets = _rss_result
                            if _rss_bullets:
                                _cache_set(_rss_ck, {"bullets": _rss_bullets, "chart": _rss_chart}, "llm_rss")
                        except Exception as _rss_err:
                            if logger:
                                logger.warning(f"⚠ RSS LLM 摘要失敗，回退 TextRank：{_rss_err}")

                    # LLM 失敗時回退 TextRank
                    if not _rss_bullets:
                        _rss_bullets = summarize_text(
                            _combined_text, fallback_title=f"{name} 財經新聞", max_bullets=max_bul
                        )
                    if not _rss_bullets:
                        _rss_bullets = _rss_entries[:max_bul] or _rss_titles[:max_bul]
                    # 清理 RSS bullets：去除 HTML 殘留、來源拼接碎片、URL 殘留
                    _rss_bullets = _clean_rss_bullets(_rss_bullets, max_bul)
                    if not _rss_bullets:
                        _rss_bullets = [
                            re.sub(r'^\s*\[[^\]]{1,25}\]\s*', '', _it.get("title", "")).strip()
                            for _it in rss[:max_bul]
                            if _it.get("title") and len(_it["title"]) > 10
                        ][:max_bul]

                    if _rss_bullets:
                        enriched.append({
                            "date":        _latest_date,
                            "title":       f"{name} 財經新聞摘要",
                            "url":         _rss_urls[0] if _rss_urls else "#",
                            "source_name": f"財經新聞（{_src_label}）",
                            "snippet":     _combined_text[:200],
                            "text":        _combined_text,
                            "bullets":     _rss_bullets,
                            "chart":       _rss_chart,
                        })

                # 2) MOPS：不依賴 RSS 成功與否；可由設定開關
                mops_enabled = bool(cfg.get("sources", {}).get("use_mops", True))
                mops_count = 0
                if mops_enabled:
                    months_back = max(1, int(cfg.get("mops_date_window_days", 540)) // 30)
                    try:
                        mops_items = fetch_mops_ic(
                            s["code"],
                            months_back=months_back,
                            timeout=cfg.get("timeout_sec", 20),
                            verify=cfg.get("verify_ssl", True),   # ← 串設定
                            logger=logger
                        
                        )
                        mops_count = len(mops_items or [])
                        if mops_items:
                            # ── 中文優先排序 ─────────────────────────────
                            # M00x = 中文版，E00x = 英文版；中文版排在前面優先 AI 摘要
                            _RE_MOPS_LANG = re.compile(r'[ME]00\d', re.IGNORECASE)
                            def _ic_sort_key(it):
                                url = it.get("url", "").upper()
                                # M00x 中文=0（優先），E00x 英文=1（次要），其他=2
                                m = _RE_MOPS_LANG.search(url)
                                lang = 2
                                if m:
                                    lang = 0 if m.group()[0] == "M" else 1
                                date_str = it.get("date", "")
                                return (date_str, -lang)
                            mops_items = sorted(mops_items, key=_ic_sort_key, reverse=True)
                            _RE_MOPS_DOCKEY = re.compile(r'/(\d{12})[A-Z]00\d\.PDF', re.IGNORECASE)
                            def _mops_doc_key(url: str) -> str:
                                if not url:
                                    return ""
                                m = _RE_MOPS_DOCKEY.search(url)
                                return m.group(1) if m else url.upper()

                            def _is_cn_pdf(url: str) -> bool:
                                return bool(re.search(r'M00\d\.PDF', url, re.IGNORECASE))

                            def _is_en_pdf(url: str) -> bool:
                                return bool(re.search(r'E00\d\.PDF', url, re.IGNORECASE))

                            _cn_available_keys = {
                                _mops_doc_key(it.get("url", ""))
                                for it in mops_items
                                if _is_cn_pdf(it.get("url", ""))
                                   and _mops_doc_key(it.get("url", ""))
                            }

                            _cn_summarized_dates: set = set()
                            for it in mops_items:
                                url = it.get("url", "")
                                is_english = _is_en_pdf(url)
                                is_chinese = _is_cn_pdf(url)
                                item_date = it.get("date", "")
                                doc_key = _mops_doc_key(url)

                                if is_english and doc_key and doc_key in _cn_available_keys:
                                    if logger:
                                        logger.info(f"⏭ 跳過英文版 PDF（已有中文版）：{url.split('/')[-1]}")
                                    continue

                                # 快取檢查：已摘要的 MOPS PDF 直接取用
                                _llm_ck = _cache_key("llm_mops", it.get("url", ""), _engine)
                                _llm_cached = _cache_get(_llm_ck, max_age_hours=0)  # 永不過期
                                if _llm_cached is not None:
                                    it["bullets"] = _llm_cached.get("bullets", [])
                                    it["chart"] = _llm_cached.get("chart", {})
                                    it["vision"] = _llm_cached.get("vision", False)
                                    if logger:
                                        logger.info(f"💾 MOPS 摘要（快取）：{it.get('title', '')[:40]}")
                                    enriched.append(it)
                                    continue

                                # 下載並擷取 PDF 文字（同時保留 pdf_bytes 供 Vision 使用）
                                text, pdf_bytes = fetch_and_extract_text(
                                    it["url"], requests, lxml_html, Document,
                                    timeout=cfg.get("timeout_sec", 20),
                                    verify=cfg.get("verify_ssl", True),
                                    logger=logger
                                )
                                it["text"] = text
                                it["pdf_bytes"] = pdf_bytes  # 供後續 Vision 路徑使用

                                # MOPS 項目補 AI 摘要
                                # ── 決策樹───────────────────────────────────────────────────
                                # 有 vision_key：优先 Gemini Vision（同時讀文字+圖表）
                                # 無 vision_key：文字足夠則用文字引擎，不足則用標題
                                if pdf_bytes and vision_key and gemini_calls < max_summarize:
                                    # Gemini Vision：同時讀圖表類型和文字內容
                                    if logger:
                                        txt_len = len(text.strip())
                                        logger.info(
                                            f"Gemini Vision 分析 MOPS PDF"
                                            f"（文字 {txt_len} 字 + 圖表）：{it.get('title', '')}"
                                        )
                                    result = gemini_summarize_pdf(
                                        pdf_bytes, name, vision_key,
                                        vision_model, max_bul, logger,
                                        fallback_models, _peers,
                                        text_fallback=text,
                                        engine_fallback_cfg=_engine_fb_cfg,
                                    )
                                    gemini_calls += 1
                                    it["bullets"] = result.get("bullets", []) if isinstance(result, dict) else result
                                    it["chart"] = result.get("chart", {}) if isinstance(result, dict) else {}
                                    it["vision"] = result.get("vision", False) if isinstance(result, dict) else False
                                elif it.get("text") and len(it["text"].strip()) >= 200:
                                    # 無 Vision key：文字够長，用文字引擎摘要
                                    if gemini_calls < max_summarize:
                                        result = _summarize(it["text"], it.get("title",""))
                                        gemini_calls += 1
                                        it["bullets"] = result.get("bullets", []) if isinstance(result, dict) else result
                                        it["chart"] = result.get("chart", {}) if isinstance(result, dict) else {}
                                        if is_chinese and it.get("bullets"):
                                            _cn_summarized_dates.add(item_date)
                                    else:
                                        it["bullets"] = [it.get("title", "")] if it.get("title") else []
                                        it["chart"] = {}
                                elif it.get("text") and len(it["text"].strip()) > 0:
                                    # 文字太短（ < MIN_TEXT_LEN ）但不是完全空白：
                                    # 若有可用 AI 引擎，用標題 + 短文字拼接招唔；否則用標題作為 bullet
                                    _short_text = it.get("text", "").strip()[:1500]
                                    _combined_src = (it.get("title", "") + "\n" + _short_text).strip()
                                    if gemini_calls < max_summarize and (use_groq or use_claude or use_deepseek or use_ollama):
                                        if logger:
                                            logger.info(
                                                f"MOPS PDF 文字片段 ({len(_short_text)} 字)，"
                                                f"嘗試用 {_engine.upper()} 括唔標題+文字: {it.get('title','')}"
                                            )
                                        result = _summarize(_combined_src, it.get("title", ""))
                                        gemini_calls += 1
                                        it["bullets"] = result.get("bullets", []) if isinstance(result, dict) else result
                                        it["chart"] = result.get("chart", {}) if isinstance(result, dict) else {}
                                        if is_chinese and it.get("bullets"):
                                            _cn_summarized_dates.add(item_date)
                                    else:
                                        it["bullets"] = [it.get("title", "")] if it.get("title") else []
                                        it["chart"] = {}
                                        if logger:
                                            logger.debug(f"MOPS PDF 文字過短 ({len(_short_text)} 字)，跳過 AI: {it.get('title','')}")
                                else:
                                    # 若抽取失敗或沒用 Gemini，至少保持 bullets 為空或使用標題
                                    it.setdefault("bullets", [])
                                    it.setdefault("chart", {})
                                # 快取 LLM 摘要結果（永久有效）
                                if it.get("bullets"):
                                    _cache_set(_llm_ck, {
                                        "bullets": it.get("bullets", []),
                                        "chart": it.get("chart", {}),
                                        "vision": it.get("vision", False),
                                    }, "llm_mops")
                                # 保留 PDF bytes 供深度分析（NotebookLM 模式）
                                _pb = it.get("pdf_bytes")
                                if _pb:
                                    _stock_pdf_bytes.append(_pb)
                                # 移除不可序列化的大型欄位，不需要進 JSON 輸出
                                it.pop("pdf_bytes", None)
                                it.pop("text", None)
                                enriched.append(it)
                            logger.info(f"MOPS {code} 取得並解析了 {mops_count} 筆分頁內容")
                        else:
                            logger.info(f"MOPS 無新資料：{code}")
                    except Exception as e:
                        logger.exception(f"MOPS 擷取失敗但不中斷：{code} {e}")
                else:
                    logger.info("MOPS 已在設定中關閉（sources.use_mops = false）")

                logger.info(f"彙整：RSS {len(rss)} + MOPS {mops_count} → enriched {len(enriched)}")

                merged = merge_and_score(enriched, max_items=cfg.get("per_stock_max_items",5))

                # ── Pass 2: AI 產業深度研究（opt-in）──────────────────────
                _thesis_input = None  # Pass 3 輸入資料（延後合成用）
                _search_kw = {}      # Smart Search 關鍵字（供 export_all_stocks 同業估值用）
                _deep_analysis = args.deep_analysis or s_cfg.get("deep_analysis", False)
                _deep_research_mode = args.deep_research or s_cfg.get("deep_research", False)
                if _deep_analysis and merged:
                    _all_bullets = []
                    for _item in merged:
                        for _b in (_item.get("bullets") or []):
                            _all_bullets.append(_b)
                    _bullets_text = "\n".join(_all_bullets)

                    if _bullets_text.strip():
                        # ── 共用引擎設定 ─────────────────────────────
                        _da_engine_cfg = s_cfg.get("deep_analysis_engine", "auto").lower().strip()
                        _da_model_cfg = s_cfg.get("deep_analysis_model", "").strip()
                        _da_grounding = s_cfg.get("deep_analysis_use_grounding", True)
                        _actual_engine = _da_engine_cfg if (_da_engine_cfg and _da_engine_cfg != "auto") else _engine
                        _doc_grounded = bool(s_cfg.get("deep_analysis_doc_grounded", False))
                        _has_pdfs = _doc_grounded and bool(_stock_pdf_bytes)

                        # ── 解析 Gemini key（共用） ──────────────────
                        _da_key = ""
                        if _da_engine_cfg == "gemini":
                            _gvk = s_cfg.get("gemini_vision_key", "").strip()
                            if _gvk and _gvk.startswith("AIza"):
                                _da_key = _gvk
                            else:
                                _gd = cfg.get("profiles", {}).get("gemini_deep", {})
                                _gdk = _gd.get("api_key", "").strip()
                                if _gdk and _gdk.startswith("AIza"):
                                    _da_key = _gdk
                                    if not _da_model_cfg:
                                        _da_model_cfg = _gd.get("model", "gemini-2.5-flash")
                            if not _da_model_cfg:
                                _da_model_cfg = "gemini-2.5-flash"

                        # ══════════════════════════════════════════════
                        # Deep Research 模式（多步驟）
                        # ══════════════════════════════════════════════
                        if _deep_research_mode:
                            _dr_max = int(s_cfg.get("deep_research_max_bullets", 8))
                            _dr_n_questions = int(s_cfg.get("deep_research_questions", 8))
                            _dr_max_chars = int(s_cfg.get("deep_research_max_chars", 25000))
                            _dr_max_articles = int(s_cfg.get("deep_research_max_articles", 8))

                            _dr_ck = _cache_key("deep_research", code,
                                                datetime.now().strftime("%Y-%m-%d"), _actual_engine,
                                                "doc" if _has_pdfs else "web")
                            _dr_cached = _cache_get(_dr_ck, max_age_hours=6)

                            if _dr_cached is not None and _dr_cached.get("bullets"):
                                _deep_bullets = _dr_cached["bullets"]
                                logger.info(f"💾 Deep Research（快取）：{name}（{len(_deep_bullets)} 條）")
                            else:
                                _deep_bullets = []
                                try:
                                    # ── Step 1: 研究規劃 ─────────────
                                    logger.info(f"📋 Deep Research Step 1/3：研究規劃 {name}...")
                                    _plan_prompt = _build_research_plan_prompt(
                                        name, code, _bullets_text,
                                        fin_context=_fin_ctx, peers=_peers,
                                        n_questions=_dr_n_questions,
                                        has_source_docs=_has_pdfs)

                                    # Step 1 引擎策略：規劃不需 Grounding，優先用主引擎
                                    # （節省 Gemini 額度給 Step 3 綜合分析 + Grounding）
                                    # 僅當有 PDF 時才用 Gemini（讀 PDF 圖表需多模態）
                                    _plan_raw = ""
                                    if _has_pdfs and _da_engine_cfg == "gemini" and _da_key:
                                        # 有 PDF → 必須用 Gemini 多模態讀取簡報圖表
                                        _plan_raw = _gemini_call_with_docs(
                                            _plan_prompt, _da_key, _da_model_cfg,
                                            pdf_bytes_list=_stock_pdf_bytes,
                                            fallback_models=s_cfg.get("fallback_models", []),
                                            logger=logger,
                                            temperature=0.3, max_tokens=16384,
                                            use_grounding=False)
                                    if not _plan_raw and use_groq and ai_key:
                                        # 主引擎 Groq（快速、不消耗 Gemini 額度）
                                        # 短預算：429 快速放棄，讓 Gemini fallback 接手
                                        _plan_raw = _openai_compat_call(
                                            _plan_prompt, "https://api.groq.com/openai/v1",
                                            ai_key, groq_model, logger,
                                            temperature=0.3, max_tokens=8192, engine_name="Groq",
                                            max_retry_secs=30)
                                    if not _plan_raw and use_deepseek and ai_key:
                                        _plan_raw = _openai_compat_call(
                                            _plan_prompt, deepseek_url,
                                            ai_key, deepseek_model, logger,
                                            temperature=0.3, max_tokens=8192, engine_name="DeepSeek",
                                            max_retry_secs=30)
                                    if not _plan_raw and use_gemini and ai_key:
                                        _plan_raw = _gemini_call(
                                            _plan_prompt, ai_key, gemini_model,
                                            fallback_models, logger,
                                            temperature=0.3, max_tokens=16384)
                                    if not _plan_raw and use_claude and ai_key:
                                        _plan_raw = _claude_call(
                                            _plan_prompt, ai_key, claude_model,
                                            logger, temperature=0.3, max_tokens=8192)

                                    _research_plan = _parse_research_plan(_plan_raw, logger)
                                    if _research_plan:
                                        logger.info(f"📋 研究規劃完成：{len(_research_plan)} 個研究問題")
                                        for _rp in _research_plan:
                                            logger.debug(f"  [{_rp['topic']}] {_rp['question']}")
                                    else:
                                        _plan_len = len(_plan_raw) if _plan_raw else 0
                                        logger.warning(f"⚠ 研究規劃失敗（LLM 回傳 {_plan_len} 字"
                                                       f"{'，解析無結果' if _plan_raw else '，引擎無回應'}"
                                                       f"），退回標準深度分析：{name}")

                                    # ── Step 2: 多輪針對性搜尋 ───────
                                    _evidence = {}
                                    if _research_plan:
                                        logger.info(f"🔍 Deep Research Step 2/3：多輪搜尋 {name}...")
                                        try:
                                            _evidence = _fetch_web_for_research_plan(
                                                _research_plan, name, code, cfg,
                                                requests, feedparser, lxml_html, Document,
                                                logger=logger,
                                                max_total_chars=_dr_max_chars,
                                                max_articles=_dr_max_articles)
                                        except Exception as _wfe:
                                            logger.warning(f"⚠ Deep Research 搜尋失敗：{_wfe}")
                                            _evidence = {}

                                    # ── Step 3: 綜合分析 ─────────────
                                    if _research_plan:
                                        logger.info(f"🧠 Deep Research Step 3/3：綜合分析 {name}...")
                                        _synth_prompt = _build_deep_research_prompt(
                                            name, code, _bullets_text,
                                            evidence_by_topic=_evidence,
                                            fin_context=_fin_ctx, peers=_peers,
                                            max_bullets=_dr_max,
                                            has_source_docs=_has_pdfs)

                                        # Step 3 引擎策略：優先 Gemini（Grounding 價值最高）
                                        # 若 Gemini 冷卻/失敗 → 內嵌 fallback 到主引擎
                                        _deep_raw = None
                                        if _da_engine_cfg == "gemini" and _da_key:
                                            if _has_pdfs:
                                                _deep_raw = _gemini_call_with_docs(
                                                    _synth_prompt, _da_key, _da_model_cfg,
                                                    pdf_bytes_list=_stock_pdf_bytes,
                                                    fallback_models=s_cfg.get("fallback_models", []),
                                                    logger=logger,
                                                    temperature=0.4, max_tokens=32000,
                                                    use_grounding=bool(_da_grounding))
                                            else:
                                                _deep_raw = _gemini_call(
                                                    _synth_prompt, _da_key, _da_model_cfg,
                                                    s_cfg.get("fallback_models", []), logger,
                                                    temperature=0.4, max_tokens=25000,
                                                    use_grounding=bool(_da_grounding))
                                            if _deep_raw:
                                                _mode = "📎 NotebookLM" if _has_pdfs else "Gemini"
                                                logger.info(f"🔬 Deep Research 引擎：{_mode}/{_da_model_cfg}"
                                                            f"{'（' + str(len(_stock_pdf_bytes)) + ' PDF + Grounding）' if _has_pdfs else '（含 Grounding）' if _da_grounding else ''}")
                                        if not _deep_raw and use_gemini and ai_key:
                                            _deep_raw = _gemini_call(
                                                _synth_prompt, ai_key, gemini_model,
                                                fallback_models, logger,
                                                temperature=0.4, max_tokens=25000,
                                                use_grounding=True)
                                        # 內嵌 fallback：Gemini 全失敗 → 主引擎接手
                                        if not _deep_raw and use_groq and ai_key:
                                            logger.info(f"🔄 Deep Research Step 3 Gemini 失敗，fallback 到 Groq")
                                            _deep_raw = _openai_compat_call(
                                                _synth_prompt, "https://api.groq.com/openai/v1",
                                                ai_key, groq_model, logger,
                                                temperature=0.4, max_tokens=8192, engine_name="Groq")
                                        if not _deep_raw and use_deepseek and ai_key:
                                            logger.info(f"🔄 Deep Research Step 3 fallback 到 DeepSeek")
                                            _deep_raw = _openai_compat_call(
                                                _synth_prompt, deepseek_url,
                                                ai_key, deepseek_model, logger,
                                                temperature=0.4, max_tokens=8192, engine_name="DeepSeek")
                                        if not _deep_raw and use_claude and ai_key:
                                            _deep_raw = _claude_call(
                                                _synth_prompt, ai_key, claude_model,
                                                logger, temperature=0.4, max_tokens=8192)

                                        if _deep_raw:
                                            # Deep Research 有 5 區塊，每區塊 _dr_max 條
                                            # _parse_summarize_response 限制 = max_bullets + 20
                                            # 所以傳入 5 * max → 確保不被截斷
                                            _deep_bullets = _parse_summarize_response(
                                                _deep_raw, max_bullets=_dr_max * 5)
                                            _deep_bullets = _filter_deep_analysis_bullets(
                                                _deep_bullets, stock_name=name)
                                            if not _deep_bullets:
                                                logger.warning(f"⚠ Deep Research Step 3 LLM 回應 {len(_deep_raw)} 字但解析無有效 bullets：{name}")
                                        else:
                                            logger.warning(f"⚠ Deep Research Step 3 所有引擎均無回應：{name}")

                                except Exception as _dr_ex:
                                    logger.exception(f"❌ Deep Research 管線失敗：{name} {_dr_ex}")
                                    _deep_bullets = []

                                if _deep_bullets:
                                    _cache_set(_dr_ck, {"bullets": _deep_bullets}, "deep_research")
                                    _n_topics = len(_evidence) if _evidence else 0
                                    logger.info(f"🔬 Deep Research 完成：{name}（{len(_deep_bullets)} 條"
                                                f"，{_n_topics} 維度研究資料）")
                                else:
                                    logger.warning(f"⚠ Deep Research 無結果，自動退回標準深度分析：{name}")
                                    _deep_research_mode = False  # 退回標準模式

                            if _deep_research_mode and _deep_bullets:
                                merged.append({
                                    "date": datetime.now().strftime("%Y-%m-%d"),
                                    "title": f"{name} AI 產業深度研究報告",
                                    "url": "#",
                                    "source_name": "AI Deep Research",
                                    "snippet": "",
                                    "bullets": _deep_bullets,
                                    "chart": {},
                                    "is_deep_analysis": True,
                                    "score": 0,
                                })
                                # Pass 3 準備（Deep Research 模式也要設定）
                                _enable_thesis = s_cfg.get("enable_thesis_synthesis", True)
                                if _enable_thesis:
                                    _thesis_input = {
                                        "pass1_text": _bullets_text,
                                        "deep_bullets": list(_deep_bullets),
                                        "val_ctx": _val_ctx,
                                    }
                            elif _deep_research_mode and not _deep_bullets:
                                # 快取命中但 bullets 為空 → 退回標準模式
                                logger.warning(f"⚠ Deep Research 快取無有效資料，退回標準深度分析：{name}")
                                _deep_research_mode = False

                        # ══════════════════════════════════════════════
                        # 標準 Deep Analysis 模式（單次呼叫）
                        # 也作為 Deep Research 失敗時的 fallback
                        # ══════════════════════════════════════════════
                        if not _deep_research_mode:
                            _da_max = s_cfg.get("deep_analysis_max_bullets", 6)

                            # ── 從 Pass 1 提取搜尋關鍵字 ────
                            _search_kw = _extract_search_keywords(_all_bullets, stock_name=name)

                            # ── 同業估值比較（用 Smart Search 提取的競品 + sector_peers）────
                            _peer_val = _build_peer_valuation_context(
                                _search_kw.get("competitors", []),
                                _peers, code, stock_name=name, logger=logger)
                            if _peer_val:
                                _val_ctx = (_val_ctx + "\n" + _peer_val) if _val_ctx else _peer_val

                            # ── 網路搜尋補充（產品技術/優劣勢/產業地位）────
                            _web_ctx = ""
                            _deep_web = args.deep_web_search or s_cfg.get("deep_analysis_web_search", False)
                            if _deep_web:
                                try:
                                    _web_ctx = _fetch_web_context_for_deep_analysis(
                                        name, code, cfg,
                                        requests, feedparser, lxml_html, Document,
                                        logger=logger,
                                        max_total_chars=int(s_cfg.get("deep_web_max_chars", 8000)),
                                        max_articles=int(s_cfg.get("deep_web_max_articles", 3)),
                                        keywords=_search_kw,
                                    )
                                    if _web_ctx:
                                        logger.info(f"🌐 深度分析網路補充：{name}（{len(_web_ctx)} 字）")
                                    else:
                                        logger.info(f"🌐 深度分析網路搜尋無結果：{name}")
                                except Exception as _wfe:
                                    logger.warning(f"⚠ 深度分析網路搜尋失敗（不影響分析）：{name} {_wfe}")
                                    _web_ctx = ""

                            _deep_prompt = _build_deep_analysis_prompt(
                                name, _bullets_text,
                                fin_context=_fin_ctx, peers=_peers,
                                max_bullets=_da_max,
                                web_context=_web_ctx,
                                has_source_docs=_has_pdfs,
                                valuation_context=_val_ctx)

                            _deep_ck = _cache_key("deep_analysis", code,
                                                  datetime.now().strftime("%Y-%m-%d"), _actual_engine,
                                                  "doc" if _has_pdfs else ("web" if _web_ctx else "noWeb"))
                            _deep_cached = _cache_get(_deep_ck, max_age_hours=6)

                            if _deep_cached is not None:
                                _deep_bullets = _deep_cached.get("bullets", [])
                                logger.info(f"💾 深度分析（快取）：{name}")
                            else:
                                _deep_raw = None
                                _used_override = False

                                # ── 嘗試覆蓋引擎 ──────────────────────
                                if _da_engine_cfg and _da_engine_cfg != "auto":
                                    if _da_engine_cfg == "gemini" and _da_key:
                                        if _has_pdfs:
                                            _deep_raw = _gemini_call_with_docs(
                                                _deep_prompt, _da_key, _da_model_cfg,
                                                pdf_bytes_list=_stock_pdf_bytes,
                                                fallback_models=s_cfg.get("fallback_models", []),
                                                logger=logger,
                                                temperature=0.4, max_tokens=8192,
                                                use_grounding=bool(_da_grounding))
                                        else:
                                            _deep_raw = _gemini_call(
                                                _deep_prompt, _da_key, _da_model_cfg,
                                                s_cfg.get("fallback_models", []), logger,
                                                temperature=0.4, max_tokens=6144,
                                                use_grounding=bool(_da_grounding))
                                        _mode = "📎 NotebookLM" if _has_pdfs else "Gemini"
                                        if _deep_raw:
                                            _used_override = True
                                            logger.info(f"🔬 深度分析覆蓋引擎：{_mode}/{_da_model_cfg}"
                                                        f"{'（' + str(len(_stock_pdf_bytes)) + ' PDF + Grounding）' if _has_pdfs else '（含 Grounding）' if _da_grounding else ''}")
                                        else:
                                            logger.warning(f"⚠ 深度分析覆蓋引擎 {_mode}/{_da_model_cfg} 無回應，將退回主引擎")

                                    elif _da_engine_cfg == "claude":
                                        _cp = cfg.get("profiles", {}).get("claude_reason", {})
                                        _ck = _cp.get("api_key", "").strip()
                                        if not _da_model_cfg:
                                            _da_model_cfg = _cp.get("model", "claude-sonnet-4-5")
                                        if _ck and "REPLACE" not in _ck.upper():
                                            _deep_raw = _claude_call(_deep_prompt, _ck, _da_model_cfg,
                                                                      logger, temperature=0.4, max_tokens=6144)
                                            if _deep_raw:
                                                _used_override = True
                                                logger.info(f"🔬 深度分析覆蓋引擎：{_da_engine_cfg}/{_da_model_cfg}")
                                            else:
                                                logger.warning(f"⚠ 深度分析覆蓋引擎 {_da_engine_cfg}/{_da_model_cfg} 無回應，將退回主引擎")

                                    elif _da_engine_cfg == "groq":
                                        _gp = cfg.get("profiles", {}).get("groq_fast", {})
                                        _gk = _gp.get("api_key", "").strip()
                                        if not _da_model_cfg:
                                            _da_model_cfg = _gp.get("model", "llama-3.3-70b-versatile")
                                        if _gk:
                                            time.sleep(5)
                                            _deep_raw = _openai_compat_call(
                                                _deep_prompt, "https://api.groq.com/openai/v1",
                                                _gk, _da_model_cfg, logger,
                                                temperature=0.4, max_tokens=6144, engine_name="Groq")
                                            if _deep_raw:
                                                _used_override = True
                                                logger.info(f"🔬 深度分析覆蓋引擎：{_da_engine_cfg}/{_da_model_cfg}")
                                            else:
                                                logger.warning(f"⚠ 深度分析覆蓋引擎 {_da_engine_cfg}/{_da_model_cfg} 無回應，將退回主引擎")

                                    elif _da_engine_cfg == "deepseek":
                                        _dp = cfg.get("profiles", {}).get("deepseek", {})
                                        _dk = _dp.get("api_key", "").strip()
                                        if not _da_model_cfg:
                                            _da_model_cfg = _dp.get("model", "deepseek-v4-flash")
                                        _ds_url = _dp.get("base_url", "https://api.deepseek.com/v1")
                                        if _dk and "REPLACE" not in _dk.upper():
                                            _deep_raw = _openai_compat_call(
                                                _deep_prompt, _ds_url,
                                                _dk, _da_model_cfg, logger,
                                                temperature=0.4, max_tokens=6144, engine_name="DeepSeek")
                                            if _deep_raw:
                                                _used_override = True
                                                logger.info(f"🔬 深度分析覆蓋引擎：{_da_engine_cfg}/{_da_model_cfg}")
                                            else:
                                                logger.warning(f"⚠ 深度分析覆蓋引擎 {_da_engine_cfg}/{_da_model_cfg} 無回應，將退回主引擎")

                                # ── 退回主引擎（override 失敗或 auto）──
                                if not _used_override:
                                    if use_claude and ai_key:
                                        _deep_raw = _claude_call(_deep_prompt, ai_key, claude_model,
                                                                 logger, temperature=0.4, max_tokens=6144)
                                    elif use_gemini and ai_key:
                                        _deep_raw = _gemini_call(_deep_prompt, ai_key, gemini_model,
                                                                 fallback_models, logger,
                                                                 temperature=0.4, max_tokens=6144,
                                                                 use_grounding=bool(_web_ctx))
                                    elif use_groq and ai_key:
                                        time.sleep(5)
                                        _deep_raw = _openai_compat_call(
                                            _deep_prompt, "https://api.groq.com/openai/v1",
                                            ai_key, groq_model, logger,
                                            temperature=0.4, max_tokens=6144,
                                            engine_name="Groq")
                                    elif use_deepseek and ai_key:
                                        _deep_raw = _openai_compat_call(
                                            _deep_prompt, deepseek_url,
                                            ai_key, deepseek_model, logger,
                                            temperature=0.4, max_tokens=6144,
                                            engine_name="DeepSeek")
                                    elif use_ollama:
                                        _deep_raw = _openai_compat_call(
                                            _deep_prompt, ollama_url,
                                            ai_key or "ollama", ollama_model, logger,
                                            temperature=0.4, max_tokens=6144,
                                            engine_name="Ollama", http_timeout=600)

                                _deep_bullets = []
                                if _deep_raw:
                                    _deep_bullets = _parse_summarize_response(
                                        _deep_raw, max_bullets=_da_max)
                                    _deep_bullets = _filter_deep_analysis_bullets(
                                        _deep_bullets, stock_name=name)
                                if _deep_bullets:
                                    _cache_set(_deep_ck, {"bullets": _deep_bullets}, "deep_analysis")
                                    logger.info(f"🔬 深度分析完成：{name}（{len(_deep_bullets)} 條"
                                                f"{'，含網路搜尋' if _web_ctx else ''}）")
                                else:
                                    logger.warning(f"⚠ 深度分析無結果：{name}")

                            if _deep_bullets:
                                merged.append({
                                    "date": datetime.now().strftime("%Y-%m-%d"),
                                    "title": f"{name} AI 產業深度研究",
                                    "url": "#",
                                    "source_name": "AI 產業深度研究",
                                    "snippet": "",
                                    "bullets": _deep_bullets,
                                    "chart": {},
                                    "is_deep_analysis": True,
                                    "score": 0,
                                })

                            # ══════════════════════════════════════════════
                            # Pass 3 準備：儲存中間資料
                            # （實際 LLM 呼叫延後至產業趨勢分析完成後）
                            # ══════════════════════════════════════════════
                            _enable_thesis = s_cfg.get("enable_thesis_synthesis", True)
                            if _deep_bullets and _enable_thesis:
                                _thesis_input = {
                                    "pass1_text": _bullets_text,
                                    "deep_bullets": list(_deep_bullets),
                                    "val_ctx": _val_ctx,
                                }

                # ── 無論是否 deep analysis，都提取搜尋關鍵字（純字典比對，不耗 API）
                # 供 export_all_stocks() 的同業估值比較使用
                if not _search_kw and merged and _TWSE_NAME_TO_CODE:
                    _all_bullets_for_kw = []
                    for _item in merged:
                        for _b in (_item.get("bullets") or []):
                            _all_bullets_for_kw.append(_b)
                    if _all_bullets_for_kw:
                        _search_kw = _extract_search_keywords(
                            _all_bullets_for_kw, stock_name=name)
                        if _search_kw and _search_kw.get("competitors"):
                            logger.info(f"🔍 Smart Search 競品："
                                        f"{_search_kw['competitors']}")

                if merged:
                    _page = {"code": code, "name": name, "items": merged}
                    if _pre_fin:
                        _page["_pre_fin"] = _pre_fin  # 避免 export_all_stocks 重複抓取
                    if _val_ctx:
                        _page["_val_ctx"] = _val_ctx
                    # 儲存 Pass 3 所需資料（若有），延後至趨勢分析後執行
                    if _thesis_input:
                        _page["_thesis_input"] = _thesis_input
                    if _search_kw:
                        _page["_search_kw"] = _search_kw
                    all_pages.append(_page)
                else:
                    logger.warning(f"⚠ 沒有可用摘要：{code} {name}")

                time.sleep(0.5)  # 簡易節流

            except Exception as e:
                logger.exception(f"❌ {s.get('code')} 擷取失敗：{e}")

    # 產業趨勢分析
    industry_trend = {}
    if all_pages and not args.demo:
        unique_codes = {pg.get("code") for pg in all_pages if pg.get("code")}
        _trend_ck = _cache_key("industry_trend", sorted(unique_codes), datetime.now().strftime("%Y-%m-%d"))
        _trend_cached = _cache_get(_trend_ck, max_age_hours=4)
        if _trend_cached:
            industry_trend = _trend_cached
            logger.info("💾 產業趨勢分析（快取）")
        single_trend_mode = bool(args.single_stock) or (len(unique_codes) == 1)
        if single_trend_mode and unique_codes and not args.single_stock:
            _only = next(iter(unique_codes))
            logger.info(f"🔬 自動偵測單股模式：{_only}")

        # 补充跨股資料：從 stocks/ 目錄讀入其他已分析的個股 HTML
        _trend_pages = list(all_pages)  # 進行中的股票
        if not single_trend_mode and args.stocks:  # 單股模式略過補檔
            _current_codes = {pg["code"] for pg in all_pages}
            _stock_dir = Path(args.config).parent / "stocks"
            _loaded = _load_existing_stock_pages(_stock_dir, _current_codes, logger)
            if _loaded:
                _trend_pages = _trend_pages + _loaded
                logger.info(f"📚從 stocks/ 補充 {len(_loaded)} 檔跟股資料用於跨股趨勢分析")
                print(f"  📚 跨股趨勢：將包含 {len(_trend_pages)} 檔跨股資料（包含先前分析結果）", flush=True)

        # 若總跨股資料仍少於 3 檔，嘗試從 FinMind TaiwanStockInfo 自動補充同產業緩存資料
        if not single_trend_mode and len(_trend_pages) < 3 and all_pages:
            _fm_token = cfg.get("finmind", {}).get("token", "")
            _ref_code = all_pages[0]["code"]  # 以投組第一支股票的產業為基準
            _fm_peers = fetch_finmind_industry_peers(_ref_code, _fm_token, logger)
            if _fm_peers:
                _peer_codes = {p["code"] for p in _fm_peers}
                _existing_codes = {pg["code"] for pg in _trend_pages}
                # 從 stocks/*.html 緩存讀出所有個股，再過濾出同產業且尚未加入的
                _all_cached = _load_existing_stock_pages(
                    Path(args.config).parent / "stocks", set(), logger
                )
                _peer_pages = [pg for pg in _all_cached
                               if pg["code"] in _peer_codes
                               and pg["code"] not in _existing_codes]
                if _peer_pages:
                    _trend_pages = _trend_pages + _peer_pages
                    _added_names = [f"[{p['code']}]{p.get('name','')}" for p in _peer_pages[:5]]
                    logger.info(
                        f"🏭 FinMind 同產業補充 {len(_peer_pages)} 檔：{', '.join(_added_names)}"
                    )
                    print(
                        f"  🏭 同產業趨勢補充：{', '.join(_added_names)}"
                        + (f" (共 {len(_trend_pages)} 檔)" if len(_trend_pages) > 5 else ""),
                        flush=True
                    )
                elif logger:
                    logger.info(
                        f"🏭 FinMind 找到 {len(_fm_peers)} 支同產業股（無緩存資料可補充）"
                    )
        s_cfg = cfg.get("summarizer", {})
        _it_engine = s_cfg.get("engine", "textrank").lower()
        _ai_engines = ("gemini", "claude", "groq", "deepseek", "ollama")
        if industry_trend:
            pass  # 已從快取取得，跳過 LLM 呼叫
        elif _it_engine in _ai_engines and s_cfg.get("industry_trend", True):
            _it_api_key = s_cfg.get("api_key", "")
            _default_models = {
                "gemini": "gemini-2.5-flash", "claude": "claude-sonnet-4-5",
                "groq": "llama-3.3-70b-versatile", "deepseek": "deepseek-v4-flash",
                "ollama": "qwen2.5:14b"
            }
            _it_model = s_cfg.get("model", _default_models.get(_it_engine, "gemini-2.5-flash"))
            _it_ollama_url = s_cfg.get("ollama_base_url", "http://localhost:11434/v1")

            # ── 產業趨勢引擎決策：以 key 格式為準，不依賴 engine 設定 ──────────────
            # 優先順序：gemini_vision_key（AIza）> 主 api_key（AIza）> 主引擎
            # 這樣無論 engine 設成什麼，只要有 Gemini key 就用 Gemini 做趨勢分析
            _it_vision_key = s_cfg.get("gemini_vision_key", "")
            _gemini_trend_key = ""
            if _it_vision_key and _it_vision_key.startswith("AIza"):
                _gemini_trend_key = _it_vision_key          # gemini_vision_key 優先
            elif _it_api_key and _it_api_key.startswith("AIza"):
                _gemini_trend_key = _it_api_key             # 主 key 也是 Gemini key

            engine_attempts: list[dict] = []
            seen_attempts: set = set()

            def _valid_api_key(engine_name: str, api_key_value: str) -> bool:
                if engine_name == "ollama":
                    return True
                if not api_key_value:
                    return False
                return "REPLACE" not in api_key_value.upper()

            def _add_engine_attempt(engine_name: str, api_key_value: str, model_name: str,
                                     label: str, fallback_models: list | None = None,
                                     ollama_url: str | None = None,
                                     base_url: str | None = None):
                engine_name = (engine_name or "").lower()
                if engine_name not in _ai_engines:
                    return
                if not _valid_api_key(engine_name, api_key_value or ""):
                    return
                _model = model_name or _default_models.get(engine_name, "")
                _ollama_url = ollama_url or _it_ollama_url
                _base_url = base_url or ""
                sig = (engine_name, api_key_value or "", _model, _ollama_url or _base_url)
                if sig in seen_attempts:
                    return
                engine_attempts.append({
                    "engine": engine_name,
                    "api_key": api_key_value or "",
                    "model": _model,
                    "label": label,
                    "fallback_models": fallback_models or [],
                    "ollama_url": _ollama_url,
                    "base_url": _base_url,
                })
                seen_attempts.add(sig)

            _ta_engine = s_cfg.get("trend_analysis_engine", "auto").lower().strip()
            _ta_model = s_cfg.get("trend_analysis_model", "").strip()
            _is_single = len({pg.get('code','') for pg in _trend_pages if pg.get('code','')}) == 1
            if _ta_engine and _ta_engine != "auto" and _is_single:
                _ta_key = ""
                _ta_base = ""
                for _pn, _pv in cfg.get("profiles", {}).items():
                    if isinstance(_pv, dict) and _pv.get("engine", "").lower() == _ta_engine:
                        _ta_key = _pv.get("api_key", "")
                        _ta_base = _pv.get("base_url", "")
                        if not _ta_model:
                            _ta_model = _pv.get("model", "")
                        break
                if _ta_key:
                    _add_engine_attempt(
                        _ta_engine, _ta_key, _ta_model,
                        f"趨勢分析覆蓋（{_ta_engine}/{_ta_model}）",
                        base_url=_ta_base
                    )

            if _gemini_trend_key:
                _it_api_key_trend = _gemini_trend_key
                _gemini_model = s_cfg.get("gemini_vision_model", "gemini-2.5-flash") \
                                if _it_vision_key.startswith("AIza") else _it_model
                _key_src = "Vision key" if _it_vision_key.startswith("AIza") else "主 key"
                _add_engine_attempt(
                    "gemini", _it_api_key_trend, _gemini_model,
                    f"Gemini {_key_src}，主引擎={_it_engine.upper()}",
                    fallback_models=s_cfg.get("fallback_models", [])
                )

            # 確保主引擎也在嘗試清單內（若尚未加入）
            _add_engine_attempt(
                _it_engine, _it_api_key, _it_model,
                f"{_it_engine.capitalize()}（主引擎）",
                fallback_models=s_cfg.get("fallback_models", []),
                base_url=s_cfg.get("base_url", "")
            )

            profiles_cfg = cfg.get("profiles", {})
            active_profile_name = cfg.get("active_profile", "")
            profile_order = s_cfg.get("industry_trend_fallback_profiles")
            if profile_order is None:
                profile_order = [name for name in profiles_cfg if name != active_profile_name]
            for pname in profile_order:
                prof = profiles_cfg.get(pname)
                if not prof:
                    continue
                _prof_engine = (prof.get("engine") or "").lower()
                _prof_api = prof.get("api_key", "")
                _prof_model = prof.get("model", _default_models.get(_prof_engine, ""))
                _prof_fallback_models = prof.get("fallback_models", [])
                _prof_ollama_url = prof.get("ollama_base_url", _it_ollama_url)
                _prof_base_url = prof.get("base_url", "")
                _add_engine_attempt(
                    _prof_engine, _prof_api, _prof_model,
                    f"Profile '{pname}' ({_prof_engine})",
                    fallback_models=_prof_fallback_models,
                    ollama_url=_prof_ollama_url,
                    base_url=_prof_base_url
                )

            if not engine_attempts:
                logger.warning("⚠ 無可用的產業趨勢引擎（請確認 API key 或 profiles 設定）")
            else:
                def _execute_industry_trend(attempt_cfg: dict) -> dict:
                    engine_name = attempt_cfg["engine"]
                    api_key_value = attempt_cfg["api_key"]
                    model_name = attempt_cfg["model"]
                    if engine_name == "gemini":
                        return gemini_industry_trend(
                            _trend_pages, api_key=api_key_value,
                            model=model_name, logger=logger,
                            fallback_models=attempt_cfg.get("fallback_models", [])
                        )
                    if engine_name == "claude":
                        return claude_industry_trend(
                            _trend_pages, api_key=api_key_value,
                            model=model_name, logger=logger
                        )
                    if engine_name == "groq":
                        logger.info("⏳ 等待 Groq 速率限制恢復 (25s)...")
                        time.sleep(25)
                        return groq_industry_trend(
                            _trend_pages, api_key=api_key_value,
                            model=model_name, logger=logger
                        )
                    if engine_name == "deepseek":
                        return deepseek_industry_trend(
                            _trend_pages, api_key=api_key_value,
                            model=model_name, logger=logger,
                            base_url=attempt_cfg.get("base_url", "https://api.deepseek.com/v1")
                        )
                    if engine_name == "ollama":
                        return ollama_industry_trend(
                            _trend_pages, api_key=api_key_value,
                            model=model_name, logger=logger,
                            base_url=attempt_cfg.get("ollama_url", _it_ollama_url)
                        )
                    logger.warning(
                        f"未知的 industry_trend 引擎「{engine_name}」，跳過產業趨勢分析。"
                        f"支援的引擎：gemini / claude / groq / deepseek / ollama"
                    )
                    return {}

                success = False
                for attempt_cfg in engine_attempts:
                    label = attempt_cfg.get("label") or attempt_cfg["engine"].capitalize()
                    logger.info(f"🔍 執行跨股產業趨勢分析（{label}）...")
                    try:
                        industry_trend = _execute_industry_trend(attempt_cfg)
                    except Exception as e:
                        logger.warning(f"產業趨勢分析失敗（{label}）：{e}")
                        continue
                    if industry_trend:
                        success = True
                        _cache_set(_trend_ck, industry_trend, "industry_trend")
                        logger.info("✅ 產業趨勢分析完成")
                        break
                    logger.warning(f"⚠ 產業趨勢分析無結果（{label}），嘗試下一個引擎")
                if not success:
                    logger.warning("⚠ 產業趨勢分析無結果")

    # ══════════════════════════════════════════════════════════════
    # Pass 3: 投資論點合成（延後至產業趨勢分析完成後執行）
    # 此時同時擁有：Pass 1 摘要 + Pass 2 深度分析 + 估值數據 + 產業趨勢
    # ══════════════════════════════════════════════════════════════
    _s_cfg_p3 = cfg.get("summarizer", {})
    if _s_cfg_p3.get("enable_thesis_synthesis", True):
        _trend_text = _format_industry_trend_for_thesis(industry_trend)
        _da_eng_p3 = _s_cfg_p3.get("deep_analysis_engine", "auto").lower().strip()
        _eng_p3 = _s_cfg_p3.get("engine", "textrank").lower()
        _actual_eng_p3 = _da_eng_p3 if (_da_eng_p3 and _da_eng_p3 != "auto") else _eng_p3
        _thesis_count = 0

        for _pg in all_pages:
            _ti = _pg.pop("_thesis_input", None)
            if not _ti:
                continue
            _t_code = _pg.get("code", "")
            _t_name = _pg.get("name", "")

            # 快取（含趨勢 hash 以區分有/無趨勢版本）
            _trend_tag = "trend" if _trend_text else "notrend"
            _thesis_ck = _cache_key("thesis_synthesis", _t_code,
                                     datetime.now().strftime("%Y-%m-%d"),
                                     _actual_eng_p3, _trend_tag)
            _thesis_cached = _cache_get(_thesis_ck, max_age_hours=6)
            _thesis_bullets = []

            if _thesis_cached is not None:
                _thesis_bullets = _thesis_cached.get("bullets", [])
                logger.info(f"💾 投資論點合成（快取）：{_t_name}")
            else:
                _thesis_prompt = _build_thesis_synthesis_prompt(
                    _t_name, _t_code,
                    pass1_bullets=_ti["pass1_text"],
                    deep_bullets="\n".join(_ti["deep_bullets"]),
                    trend_summary=_trend_text,
                    valuation_context=_ti.get("val_ctx", ""))

                _thesis_raw = _call_thesis_llm(_thesis_prompt, cfg, _s_cfg_p3, logger)

                if _thesis_raw:
                    _thesis_bullets = _parse_summarize_response(_thesis_raw, max_bullets=15)
                if _thesis_bullets:
                    _cache_set(_thesis_ck, {"bullets": _thesis_bullets}, "thesis_synthesis")
                    logger.info(f"💡 投資論點合成完成：{_t_name}（{len(_thesis_bullets)} 條"
                                f"{'，含產業趨勢' if _trend_text else ''}）")
                else:
                    logger.warning(f"⚠ 投資論點合成無結果：{_t_name}")

            if _thesis_bullets:
                _pg["items"].append({
                    "date": datetime.now().strftime("%Y-%m-%d"),
                    "title": f"{_t_name} 投資論點合成",
                    "url": "#",
                    "source_name": "AI 投資論點合成",
                    "snippet": "",
                    "bullets": _thesis_bullets,
                    "chart": {},
                    "is_deep_analysis": True,
                    "is_thesis_synthesis": True,
                    "score": 0,
                })
                _thesis_count += 1

        if _thesis_count:
            logger.info(f"📊 Pass 3 投資論點合成：{_thesis_count} 檔完成")

    # 空資料也輸出保底頁
    if not all_pages:
        all_pages = [{"code":"—","name":"（無資料）","items":[
            {"date": datetime.now().strftime("%Y-%m-%d"),
             "source_name":"系統","url":"#","score":0.0,
             "bullets":[
                 "未擷取到任何符合條件的法說新聞或 IR 內容。",
                 "請檢查：1) settings.yaml 的 portfolio_path 是否正確（建議單引號/正斜線）；",
                 "2) 依賴是否齊全：pandas/openpyxl、lxml、readability-lxml、feedparser；",
                 "3) 網路/RSS 是否可用；4) date_window_days 可適度加大。"
             ],
             "snippet":""}
        ]}]

    # 匯出
    try:
        out_html = Path(cfg["outputs"]["html"].format(date=datetime.now().strftime("%Y%m%d")))
    except Exception:
        # settings.outputs.html 缺失或格式錯
        out_html = Path(script_dir) / f"法說重點_{datetime.now().strftime('%Y%m%d')}.html"

    try:
        date_str = datetime.now().strftime("%Y/%m/%d %H:%M")
        # 預先計算總覽報告檔名（與 export_html 內部邏輯一致，避免路徑不符）
        clean_date = datetime.now().strftime("%Y%m%d")
        codes = [p.get("code", "") for p in all_pages if p.get("code")]
        if len(codes) <= 5:
            _ct = "_".join(codes) if codes else "全部"
        else:
            _ct = "_".join(codes[:3]) + f"_等{len(codes)}檔"
        _ct = re.sub(r'[\\/:*?"<>|]+', '_', _ct)
        index_filename = f"法說重點_{_ct}_{clean_date}.html"
        base_dir = out_html.parent
        stock_tpl = Path(args.stock_tpl)

        # ① 先產生個股 HTML（同時把 MOPS financials / detail_link 嵌入 all_pages 各 stock dict）
        if all_pages:
            logger.info("📄 開始批次產生個股獨立 HTML...")
            stock_paths = export_all_stocks(
                all_pages, base_dir, stock_tpl,
                date_str, index_filename, logger, cfg=cfg
            )
            print(f"📂 個股獨立 HTML：{len(stock_paths)} 份 → {base_dir / 'stocks'}")

        # ② 再產生總覽報告（此時 all_pages 各 stock 已含 financials + detail_link）
        final_path = export_html(
            all_pages, out_html, Path(args.template), logger,
            industry_trend=industry_trend,
            profile_name=profile_label,
            kpi_thresholds=cfg.get("kpi_thresholds")
        )
        print(f"\n✅ 總覽報告：{final_path}")

        if _CACHE_ENABLED:
            _cs = _cache_stats()
            logger.info(f"💾 快取統計：{_cs.get('total', 0)} 筆（{_cs.get('by_type', {})}）")

        if args.open:
            try:
                import webbrowser; webbrowser.open(final_path.resolve().as_uri())
            except Exception as e:
                logger.warning(f"無法自動開啟瀏覽器：{e}")
        print()
        return 0
    except Exception:
        logger.exception("❌ 匯出 HTML 失敗")
        print("❌ 匯出 HTML 失敗，請查看 briefings.log")
        return 1

if __name__ == "__main__":
    # 保底：把任何未捕捉例外寫進 log 並印到螢幕
    try:
        code = main()
        # 若使用者是雙擊（沒有參數），給個停頓避免視窗秒關
        if len(sys.argv) == 1 and os.name == "nt" and not sys.stdout.isatty():
            input("按 Enter 關閉視窗...")
        sys.exit(code)
    except Exception as e:
        try:
            # 嘗試緊急寫一份 log 到腳本目錄
            script_dir = Path(__file__).resolve().parent
            emergency_log = script_dir / "briefings_emergency.log"
            with open(emergency_log, "a", encoding="utf-8") as f:
                f.write(f"[{datetime.now()}] 未捕捉例外：{e}\n")
        except:
            pass
        print(f"❌ 未捕捉例外：{e}")
        if len(sys.argv) == 1 and os.name == "nt" and not sys.stdout.isatty():
            input("按 Enter 關閉視窗...")
        raise
