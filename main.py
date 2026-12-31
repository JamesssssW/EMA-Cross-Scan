import csv
import json
import os
import re
import sys
import time
import traceback
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote
import numpy as np
import pandas as pd
import requests
import yfinance as yf
from yfinance import EquityQuery

# ================= 模式與強制測試開關（由 GitHub Actions 控制）=================
SCAN_MODE = os.getenv("SCAN_MODE", "1d").strip().lower()
if SCAN_MODE not in ("1d", "1h"):
    raise ValueError(f"不支援嘅 SCAN_MODE：{SCAN_MODE}（只接受 '1d' 或 '1h'）")

FORCE_SEND = os.getenv("FORCE_SEND", "false").strip().lower() in ("1", "true", "yes")
MODE_TAG = f"[{SCAN_MODE.upper()}]"

if SCAN_MODE == "1h":
    INTERVAL = "1h"
    PERIOD = "3mo"                    # 約 440 支小時線
    HIGH_LOOKBACK_BARS = 440          # 3 個月高位（約 63 日 × 7 支）
    HIGH_LABEL = "3M高"
    RS_LOOKBACK_BARS = 35             # 過去 5 個交易日（1 週）相對 SPY 強弱
    RS_LONG_LOOKBACK_BARS = 105       # 過去 15 個交易日（3 週）作 RS 早期加速對照
    RS_PERIOD_LABEL = "5 日"
    STRONG_RS_THRESHOLD = 3.0         # 1 週跑贏 SPY 達 +3.0% 加 💪
    SKIP_FORMING_BAR = True           # 盤中跳過未收完 K 線；收市後自動讀最後一支
    BUY_MAX_PCT_CHG: float | None = 4.0   # 單小時升幅安全上限 4%
    MAX_TICKERS = 500                 # 1H 狙擊模式縮至 Top 500 最活躍股，提速減低延遲
    MAX_BUY_SIGNALS_PER_RUN: int | None = 5   # 1H 每小時嚴格只推 Top 5 最高分盤中轉向
    MAX_1H_SELL_DETAIL = 5                    # 1H 死叉單行卡最多展開 5 隻（核心 ETF 優先），其餘折疊成一行
    TOP_PICKS_COUNT = 5
    HIGH_SWEET_LOW, HIGH_SWEET_HIGH = -15.0, -2.0   # 3M 高位甜區
    BUY_MIN_PREV_STREAK: int | None = 6             # 1H 需終結至少 6 支空頭（約 1 個交易日），防盤中拉鋸
    BUY_MIN_REL_VOL: float | None = 0.9             # 1H 允許平量啟動（由 Top 5 評分優先把放量股排前）
    BUY_MIN_CLOSE_POS: float | None = 0.45          # 1H 收於 K 線中上部，踢走長上影線誘多
    BUY_MIN_ANNUAL_VOL: float | None = None
    ENABLE_CSV_LOG = False            # 1H 模式只推播，唔寫入 signals_log_1h.csv
else:
    INTERVAL = "1d"
    PERIOD = "1y"                     # 約 252 支日線
    HIGH_LOOKBACK_BARS = 252          # 52 週高位
    HIGH_LABEL = "52W高"
    RS_LOOKBACK_BARS = 20             # 過去 20 個交易日相對 SPY 強弱
    RS_LONG_LOOKBACK_BARS = 60        # 過去 60 個交易日作 RS 早期加速對照
    RS_PERIOD_LABEL = "20 日"
    STRONG_RS_THRESHOLD = 5.0         # 20 日跑贏 SPY 達 +5.0% 加 💪
    SKIP_FORMING_BAR = False          # 收市後直接檢查最新日線
    BUY_MAX_PCT_CHG: float | None = 8.0   # 單日升幅安全上限 8%
    MAX_TICKERS = 1500                # 1D 每日收市跑一次，擴大至 1,500 隻
    MAX_BUY_SIGNALS_PER_RUN: int | None = None
    TOP_PICKS_COUNT = 6
    HIGH_SWEET_LOW, HIGH_SWEET_HIGH = -25.0, -5.0   # 52W 高位甜區（防死貓跳亦防過熱）
    BUY_MIN_PREV_STREAK: int | None = None
    BUY_MIN_REL_VOL: float | None = None
    BUY_MIN_CLOSE_POS: float | None = None
    BUY_MIN_ANNUAL_VOL: float | None = 5.0          # 濾走年化波動 < 5% 嘅併購鎖價股
    ENABLE_CSV_LOG = True             # 1D 模式持續寫入 signals_log_1d.csv 作週末回測

# ================= 預篩與板塊設定（純美股擴容版）=================
# 1. Yahoo 伺服器端預篩條件（按日均成交金額排序，避免漏走高價藍籌股）
MIN_PRICE = 5.0                   # 股價下限（美元）
MIN_AVG_VOL_3M = 100_000          # 股數門檻降至 10 萬股，防止漏走高價股
MIN_DOLLAR_VOL_3M = 15_000_000    # 日均成交金額下限：1,500 萬美元
MIN_MARKET_CAP = 500_000_000      # 市值下限：5 億美元（不限市值可設 0）
US_EXCHANGES = ["NMS", "NYQ", "ASE", "NGM", "NCM"]
MAX_PER_SECTOR = 500              # 每個板塊按市值最多拉取 500 隻

# 2. Yahoo 官方 11 大美股板塊對照表
SECTOR_LABELS = {
    "Technology": "科技",
    "Communication Services": "通訊服務",
    "Consumer Cyclical": "非必需消費",
    "Consumer Defensive": "必需消費",
    "Energy": "能源",
    "Financial Services": "金融",
    "Healthcare": "醫療保健",
    "Industrials": "工業",
    "Basic Materials": "基礎材料",
    "Real Estate": "房地產",
    "Utilities": "公用事業",
}

# 3. 額外必掃 ETF（涵蓋美股大盤＋11 大板塊代表 ETF，分組模式下統一歸入「ETF」）
EXTRA_TICKERS = {
    "SPY": "標普500 ETF",
    "QQQ": "納指100 ETF",
    "IWM": "羅素2000 ETF",
    "DIA": "道指 ETF",
    "SMH": "半導體 ETF",
    "XLK": "科技板塊 ETF",
    "XLC": "通訊板塊 ETF",
    "XLY": "非必需消費 ETF",
    "XLP": "必需消費 ETF",
    "XLE": "能源板塊 ETF",
    "XLF": "金融板塊 ETF",
    "XLV": "醫療保健 ETF",
    "XLI": "工業板塊 ETF",
    "XLB": "基礎材料 ETF",
    "XLRE": "房地產 ETF",
    "XLU": "公用事業 ETF",
}

# 4. RS 基準、板塊統計與手機排版設定
RS_BENCHMARK = "SPY"              # 相對強弱基準代號
SECTOR_RS_AGG = "median"          # "median" = 中位數（防單隻妖股拉偏）；"mean" = 簡單平均
SORT_SECTORS_BY = "bull_pct"      # "bull_pct" = 按多頭佔比排；"rs" = 按板塊 RS 由強至弱排
SECTOR_SHOW_COUNTS = False        # False = 單行一屏睇晒（手機防折行）；True = 雙行顯示精確家數

SEND_DAILY_BREADTH = True         # 每日推送一次市場＋板塊寬度總覽
GROUP_SIGNALS_BY_SECTOR = True    # True = 按板塊分組（合併 ETF ＋ 防斷頭）；False = 全局排序
SORT_SIGNALS_BY = "score"         # 排序依據："score" (防追高綜合評分) | "vol_ratio" | "rs"

CHART_LINK_PROVIDER = "futunn"  # "tradingview" (/symbols/ 喚醒 App) | "futunn" | "yahoo" | "none"
MAX_INDUSTRY_CHARS = 24              # 英文細分行業上限字元，防止長行業名喺手機折行
HIGH_VOL_THRESHOLD = 1.5             # 標準化量比達 1.5x 或以上加 🔥 標記
NEAR_HIGH_PCT = -5.0                 # 距離高位 5% 以內（>= -5.0%）加 🏔️ 標記

# 5. 防假金叉、防追高與可選訊號過濾開關（設 None 代表關閉；填數字即啟用）
BUY_REQUIRE_ABOVE_BOUND = True              # 金叉：收盤必須站上 20MA（消除 SMA20 扣抵假金叉）
BUY_MIN_PCT_CHG: float | None = 0.0         # 金叉：濾走當日收跌假金叉（設 None 關閉）
BUY_MAX_EXT_20_ATR: float | None = 2.0      # 短線防追高：距 20MA 上限 2.0 ATR
BUY_MAX_EXT_50_ATR: float | None = 3.0      # 中線防追高：距 50MA 上限 3.0 ATR（擋走多頭排列已久高位股）
BUY_MAX_BAR_ATR: float | None = 2.5         # 單期漲幅上限 2.5 ATR（波動率標準化防追高）
BUY_MIN_DIST_HIGH_PCT: float | None = None  # 金叉：距高位下限 %（改由綜合評分甜區處理）
BUY_MIN_VOL_RATIO: float | None = None      # 金叉：原始量比下限（建議改用 BUY_MIN_REL_VOL）
BUY_MIN_RS_20D: float | None = None         # 金叉：相對 SPY 超額報酬下限 %

# 強勢板塊金叉過濾（只套用於個股金叉；16 隻 ETF 自動豁免，死叉亦不受影響）
BUY_REQUIRE_STRONG_SECTOR = True            # True = 啟用強勢板塊過濾；False = 關閉
BUY_SECTOR_MIN_BULL_PCT: float = 50.0       # 所屬板塊多頭佔比需高於 50%
BUY_SECTOR_MIN_RS: float = 0.0              # 所屬板塊中位數 RS 需高於 0%
BUY_SECTOR_LOGIC = "or"                     # "or" = 滿足其一即可；"and" = 兩項同時達標

SELL_MIN_VOL_RATIO: float | None = None     # 死叉：預設不過濾，避免漏報離場訊號
SHOW_FILTERED_IN_SUMMARY = True             # True = 喺總覽卡片底部簡要列出被過濾嘅金叉代號

# 6. 細分行業與基本面按需補查保護參數（複用同一通 yf.Ticker.info，零額外 API 請求）
MAX_INDUSTRY_LOOKUPS = 80
INDUSTRY_LOOKUP_SLEEP_SEC = 0.35
FUNDAMENTAL_CACHE_TTL_DAYS = 7              # 基本面與財報日快取 7 日
EARNINGS_WARN_CALENDAR_DAYS = 7             # 未來 7 個日曆日（約 5 個交易日）內公佈財報標記 ⚠️

# 7. 批量下載與容錯參數
BATCH_SIZE = 50
BATCH_SLEEP_SEC = 1.5
FETCH_RETRIES = 3
RETRY_BASE_DELAY = 2
MAX_FALLBACK_TICKERS = 40
MIN_REQUIRED_BARS = max(55, RS_LOOKBACK_BARS + 5)

# 8. 獨立狀態檔、回測日誌與 Webhook 設定（1d 與 1h 完全隔離）
STATE_FILE = Path(f"sent_state_{SCAN_MODE}.json")
STATE_1D_FILE = Path("sent_state_1d.json")  # 1H 模式唯讀複用 1D 嘅基本面/財報快取
LOG_FILE = Path(f"signals_log_{SCAN_MODE}.csv")
ERROR_MARKER = Path(f".error_alerted_{SCAN_MODE}")

# CSV 留底被過濾訊號範圍："sector_and_extended" (對照回測推薦) | "sector_only" | "all" | "none"
CSV_LOG_FILTERED_SIGNALS = "sector_and_extended"

CSV_HEADERS = [
    "logged_at_utc",
    "bar_time",
    "interval",
    "ticker",
    "signal",
    "sector",
    "industry",
    "close",
    "pct_chg",
    "avg_ema",
    "bound",
    "vol_ratio",
    "dist_high_pct",
    "ret_rs_window",
    "rs_vs_spy",
    "bench_ret_window",
    "prev_streak",
    "filter_status",
    "filter_reasons",
    "sector_bull_pct",
    "sector_rs",
    "score",
    "setup_type",
    "ext_20_atr",
    "ext_50_atr",
    "vcp_ratio",
    "rel_vol",
    "rs_accel",
    "earnings_soon",
    "fund_tags",
]

def parse_webhook_urls(*env_names: str) -> list[str]:
    """讀取並去重指定環境變數中的 Discord Webhook URL（支援空白、逗號、分號或換行分隔）"""
    urls: list[str] = []
    seen: set[str] = set()
    for name in env_names:
        raw = os.getenv(name, "")
        for token in re.split(r"[\s,;]+", raw.strip()):
            if token and token not in seen:
                seen.add(token)
                urls.append(token)
    return urls


if SCAN_MODE == "1h":
    DISCORD_WEBHOOK_URLS = (
        parse_webhook_urls(
            "DISCORD_WEBHOOK_URL_1H",
            "DISCORD_WEBHOOK_URL_1H_2",
            "DISCORD_WEBHOOK_URL_1H_3",
            "DISCORD_WEBHOOK_URLS_1H",
        )
        or parse_webhook_urls("DISCORD_WEBHOOK_URL")
    )
else:
    DISCORD_WEBHOOK_URLS = parse_webhook_urls(
        "DISCORD_WEBHOOK_URL",
        "DISCORD_WEBHOOK_URL_2",
        "DISCORD_WEBHOOK_URL_3",
        "DISCORD_WEBHOOK_URLS",
        "DISCORD_WEBHOOK_URL_1D",
        "DISCORD_WEBHOOK_URL_1D_2",
        "DISCORD_WEBHOOK_URLS_1D",
    )

DISCORD_WEBHOOK_URL = DISCORD_WEBHOOK_URLS[0] if DISCORD_WEBHOOK_URLS else ""
DISCORD_ERROR_WEBHOOK_URLS = (
    parse_webhook_urls("DISCORD_ERROR_WEBHOOK_URL", "DISCORD_ERROR_WEBHOOK_URL_2")
    or DISCORD_WEBHOOK_URLS
)
DISCORD_ERROR_WEBHOOK_URL = DISCORD_ERROR_WEBHOOK_URLS[0] if DISCORD_ERROR_WEBHOOK_URLS else ""
# ===========================================================


def get_actions_run_url() -> str:
    server = os.getenv("GITHUB_SERVER_URL")
    repo = os.getenv("GITHUB_REPOSITORY")
    run_id = os.getenv("GITHUB_RUN_ID")
    if server and repo and run_id:
        return f"{server}/{repo}/actions/runs/{run_id}"
    return ""


def calc_embed_chars(embed: dict) -> int:
    """計算單張 Embed 實際佔用字元數（包含 Markdown 超連結底層 URL）"""
    total = len(embed.get("title", "")) + len(embed.get("description", ""))
    total += len(embed.get("footer", {}).get("text", ""))
    for field in embed.get("fields", []):
        total += len(field.get("name", "")) + len(field.get("value", ""))
    return total


def post_discord(
    webhook_urls: str | list[str],
    embeds: list[dict],
    username: str = "EMA Cross Bot",
) -> bool:
    """發送 Discord Webhook（支援多組 URL），同時受單次最多 10 張卡及 5,500 字元上限保護"""
    targets = [webhook_urls] if isinstance(webhook_urls, str) else list(webhook_urls)
    targets = [u.strip() for u in targets if u and u.strip()]

    if not targets:
        print(f"{MODE_TAG} 未設定 Discord Webhook，改為終端機預覽：")
        for e in embeds:
            print(f"- {e.get('title')}")
        return False

    batches: list[list[dict]] = []
    batch: list[dict] = []
    batch_chars = 0

    for embed in embeds:
        e_chars = calc_embed_chars(embed)
        if batch and (len(batch) >= 10 or batch_chars + e_chars > 5500):
            batches.append(batch)
            batch = []
            batch_chars = 0
        batch.append(embed)
        batch_chars += e_chars

    if batch:
        batches.append(batch)

    success_count = 0
    last_exc: Exception | None = None

    for idx, webhook_url in enumerate(targets, start=1):
        try:
            for b_idx, payload_embeds in enumerate(batches):
                if b_idx > 0:
                    time.sleep(0.5)
                resp = requests.post(
                    webhook_url,
                    json={"username": username, "embeds": payload_embeds},
                    timeout=15,
                )
                resp.raise_for_status()
            success_count += 1
        except Exception as exc:
            last_exc = exc
            print(
                f"{MODE_TAG} [WARN] 第 {idx}/{len(targets)} 個 Discord Webhook 發送失敗：{type(exc).__name__}: {exc}",
                file=sys.stderr,
            )

    if success_count == 0 and last_exc is not None:
        raise last_exc
    return success_count > 0


def send_partial_error_alert(errors: list[str]) -> None:
    if not errors:
        return
    run_url = get_actions_run_url()
    shown = errors[:20]
    desc = "\n".join(f"• {err}" for err in shown)
    if len(errors) > 20:
        desc += f"\n• ...以及其餘 {len(errors) - 20} 項"
    if run_url:
        desc += f"\n\n🔗 [查看 GitHub Actions 執行日誌]({run_url})"

    embed = {
        "title": f"{MODE_TAG} ⚠️ 部分美股或板塊抓取失敗（共 {len(errors)} 項）",
        "description": desc[:4000],
        "color": 0xF39C12,
        "footer": {"text": "其餘成功抓取嘅美股已照常完成掃描"},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    try:
        post_discord(DISCORD_ERROR_WEBHOOK_URLS, [embed], username=f"EMA Cross Bot {MODE_TAG} [Alert]")
    except Exception as e:
        print(f"發送局部錯誤警報失敗：{e}", file=sys.stderr)


def send_fatal_error_alert(exc: Exception, tb_str: str) -> bool:
    run_url = get_actions_run_url()
    tb_tail = tb_str.strip()[-1500:]
    desc = f"**錯誤類型：** `{type(exc).__name__}: {exc}`\n"
    if run_url:
        desc += f"🔗 [點此查看完整 Actions 日誌]({run_url})\n"
    desc += f"\n```python\n{tb_tail}\n```"

    embed = {
        "title": f"{MODE_TAG} 🚨 美股掃描腳本執行異常中止",
        "description": desc[:4000],
        "color": 0xE74C3C,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    try:
        return post_discord(DISCORD_ERROR_WEBHOOK_URLS, [embed], username=f"EMA Cross Bot {MODE_TAG} [Error]")
    except Exception as e:
        print(f"無法發送致命錯誤警報至 Discord：{e}", file=sys.stderr)
        return False


def screen_us_universe_with_sectors() -> tuple[list[str], dict[str, str], list[str]]:
    """分 11 個官方板塊用 yf.screen() 預篩，並按日均成交金額（Dollar Volume）全局排序"""
    candidates: dict[str, tuple[float, str]] = {}
    screen_errors: list[str] = []
    page_size = 250

    for sector_en, sector_zh in SECTOR_LABELS.items():
        conditions = [
            EquityQuery("eq", ["region", "us"]),
            EquityQuery("is-in", ["exchange", *US_EXCHANGES]),
            EquityQuery("eq", ["sector", sector_en]),
            EquityQuery("gte", ["intradayprice", MIN_PRICE]),
            EquityQuery("gte", ["avgdailyvol3m", MIN_AVG_VOL_3M]),
        ]
        if MIN_MARKET_CAP > 0:
            conditions.append(EquityQuery("gte", ["intradaymarketcap", MIN_MARKET_CAP]))

        query = EquityQuery("and", conditions)
        offset = 0
        fetched_in_sector = 0
        kept_in_sector = 0

        try:
            while fetched_in_sector < MAX_PER_SECTOR:
                req_size = min(page_size, MAX_PER_SECTOR - fetched_in_sector)
                resp = None
                for attempt in range(1, 3):
                    try:
                        resp = yf.screen(
                            query,
                            offset=offset,
                            size=req_size,
                            sortField="intradaymarketcap",
                            sortAsc=False,
                        )
                        break
                    except Exception:
                        if attempt >= 2:
                            raise
                        time.sleep(2.5)
                resp = resp or {}
                quotes = resp.get("quotes") or []
                total = resp.get("total", 0)
                if not quotes:
                    break

                for q in quotes:
                    sym = q.get("symbol")
                    if not sym or "^" in sym or "=" in sym:
                        continue
                    avg_vol = float(q.get("averageDailyVolume3Month") or 0)
                    price = float(
                        q.get("regularMarketPrice")
                        or q.get("postMarketPrice")
                        or q.get("preMarketPrice")
                        or 0
                    )
                    dollar_vol = price * avg_vol
                    if dollar_vol < MIN_DOLLAR_VOL_3M:
                        continue

                    if sym not in candidates or dollar_vol > candidates[sym][0]:
                        candidates[sym] = (dollar_vol, sector_zh)
                    kept_in_sector += 1

                fetched_in_sector += len(quotes)
                offset += len(quotes)
                if offset >= total or len(quotes) < req_size:
                    break
                time.sleep(0.3)

            print(f"{MODE_TAG} 板塊 [{sector_zh}] 預篩完成：拉取 {fetched_in_sector} 隻，達標 {kept_in_sector} 隻")
        except Exception as e:
            err_msg = f"**板塊預篩 [{sector_zh}]**：{type(e).__name__}: {e}"
            print(f"[ERROR] {err_msg}", file=sys.stderr)
            screen_errors.append(err_msg)

        time.sleep(0.4)

    ranked_equities = sorted(candidates.items(), key=lambda item: item[1][0], reverse=True)
    top_equities = ranked_equities[:MAX_TICKERS]

    sector_map: dict[str, str] = dict(EXTRA_TICKERS)
    tickers: list[str] = list(EXTRA_TICKERS.keys())

    for sym, (_, sector_zh) in top_equities:
        sector_map[sym] = sector_zh
        if sym not in EXTRA_TICKERS:
            tickers.append(sym)

    print(
        f"{MODE_TAG} 預篩完成：共 {len(candidates)} 隻達成交額門檻，"
        f"按日均成交金額取前 {len(top_equities)} 隻（連 ETF 共 {len(tickers)} 隻）。"
    )
    return tickers, sector_map, screen_errors


def normalize_ohlcv_df(df: pd.DataFrame | None) -> pd.DataFrame | None:
    """清理單隻股票 DataFrame，剔除批量對齊產生嘅 NaN 行"""
    if df is None or df.empty or "Close" not in df.columns:
        return None
    sub = df.copy()
    for col in ("Open", "High", "Low", "Close", "Volume"):
        if col in sub.columns and isinstance(sub[col], pd.DataFrame):
            sub[col] = sub[col].iloc[:, 0]
    sub = sub.dropna(subset=["Close"])
    return sub if not sub.empty else None


def extract_ticker_df(raw_df: pd.DataFrame | None, ticker: str, chunk_size: int) -> pd.DataFrame | None:
    if raw_df is None or raw_df.empty:
        return None

    if isinstance(raw_df.columns, pd.MultiIndex):
        level0 = raw_df.columns.get_level_values(0)
        level1 = raw_df.columns.get_level_values(1)
        if ticker in level0:
            sub = raw_df[ticker]
        elif ticker in level1:
            sub = raw_df.xs(ticker, axis=1, level=1)
        else:
            return None
    elif chunk_size == 1:
        sub = raw_df
    else:
        return None

    return normalize_ohlcv_df(sub)


def fetch_single_with_retry(ticker: str, period: str, interval: str) -> pd.DataFrame:
    last_error = "回傳空數據"
    for attempt in range(1, FETCH_RETRIES + 1):
        try:
            df = yf.Ticker(ticker).history(period=period, interval=interval, auto_adjust=True)
            clean_df = normalize_ohlcv_df(df)
            if clean_df is not None:
                return clean_df
        except Exception as e:
            last_error = f"{type(e).__name__}: {e}"

        if attempt < FETCH_RETRIES:
            time.sleep(RETRY_BASE_DELAY * attempt)

    raise RuntimeError(f"重試 {FETCH_RETRIES} 次失敗：{last_error}")


def fetch_batch_with_fallback(
    tickers: list[str],
    period: str,
    interval: str,
) -> tuple[dict[str, pd.DataFrame], list[str]]:
    """兩段式下載：先分批 yf.download()；新股 K 線不足直接靜默略過，只對真正失敗個股補漏重試"""
    data_map: dict[str, pd.DataFrame] = {}
    fallback_queue: list[str] = []
    errors: list[str] = []

    total_batches = (len(tickers) + BATCH_SIZE - 1) // BATCH_SIZE
    for i in range(0, len(tickers), BATCH_SIZE):
        chunk = tickers[i:i + BATCH_SIZE]
        batch_no = i // BATCH_SIZE + 1
        print(f"{MODE_TAG} 批量下載第 {batch_no}/{total_batches} 批（{len(chunk)} 隻）...")
        try:
            raw_df = yf.download(
                tickers=chunk,
                period=period,
                interval=interval,
                group_by="ticker",
                auto_adjust=True,
                threads=True,
                progress=False,
            )
            for ticker in chunk:
                sub = extract_ticker_df(raw_df, ticker, len(chunk))
                if sub is None:
                    fallback_queue.append(ticker)
                elif len(sub) < MIN_REQUIRED_BARS:
                    print(f"[INFO] 靜默略過新股／數據不足：{ticker}（僅 {len(sub)} 支 K 線）")
                else:
                    data_map[ticker] = sub
        except Exception as e:
            print(f"第 {batch_no} 批下載異常（{e}），列入補漏。")
            fallback_queue.extend(chunk)

        if i + BATCH_SIZE < len(tickers):
            time.sleep(BATCH_SLEEP_SEC)

    if fallback_queue:
        to_retry = fallback_queue[:MAX_FALLBACK_TICKERS]
        skipped = fallback_queue[MAX_FALLBACK_TICKERS:]
        print(f"{MODE_TAG} 單隻補漏重試 {len(to_retry)} 隻（總待補 {len(fallback_queue)} 隻）...")

        for ticker in to_retry:
            try:
                sub = fetch_single_with_retry(ticker, period=period, interval=interval)
                if len(sub) < MIN_REQUIRED_BARS:
                    print(f"[INFO] 靜默略過新股／數據不足：{ticker}（僅 {len(sub)} 支 K 線）")
                else:
                    data_map[ticker] = sub
            except Exception as e:
                errors.append(f"**{ticker}**：{e}")

        for ticker in skipped:
            errors.append(f"**{ticker}**：批量下載失敗（超出補漏上限，略過重試）")

    return data_map, errors


def get_closed_bar_index(df: pd.DataFrame) -> int:
    """
    1 小時線模式下，自動判斷最後一支 K 線是否已經收完：
    盤中跳過未收線 (-2)；收市後自動讀取 15:30 最後一支 (-1)。
    """
    if INTERVAL != "1h" or not SKIP_FORMING_BAR:
        return -1

    last_ts = df.index[-1]
    if last_ts.tzinfo is not None:
        bar_len = timedelta(minutes=30) if (last_ts.hour == 15 and last_ts.minute == 30) else timedelta(minutes=60)
        bar_end_utc = (last_ts + bar_len).tz_convert(timezone.utc)
        if datetime.now(timezone.utc) >= bar_end_utc:
            return -1

    return -2


def calc_vol_ratio_series(df: pd.DataFrame, interval: str) -> pd.Series:
    """
    計算穩健相對量比：
    - 1D：成交量 / 20 日中位數成交量（避免單日財報或調倉爆量拉偏均值）
    - 1H：按同鐘點（HH:MM）計算近 20 次中位數（消除開盤爆量、午盤縮量及 15:30 半小時 K 線失真）
    """
    if "Volume" not in df.columns:
        return pd.Series(np.nan, index=df.index)

    vol = pd.to_numeric(df["Volume"], errors="coerce")
    if interval == "1h" and isinstance(df.index, pd.DatetimeIndex):
        slot_key = df.index.strftime("%H:%M")
        slot_med = vol.groupby(slot_key).transform(
            lambda s: s.rolling(window=20, min_periods=5).median()
        )
        fallback_med = vol.rolling(window=20, min_periods=10).median()
        base_vol = slot_med.where(slot_med > 0, fallback_med)
    else:
        base_vol = vol.rolling(window=20, min_periods=10).median()

    return pd.Series(np.where(base_vol > 0, vol / base_vol, np.nan), index=df.index)


def build_benchmark_context(
    data_map: dict[str, pd.DataFrame],
    period: str,
    interval: str,
) -> dict:
    """複用批量下載嘅 SPY 數據計短/長週期 RS、大盤量比與 SMA50 環境狀態（零額外請求）"""
    empty_ctx = {
        "ret_map": {},
        "latest_ret": None,
        "ret_long_map": {},
        "latest_ret_long": None,
        "vol_ratio_map": {},
        "latest_vol_ratio": None,
        "above_sma50": None,
    }
    bench_df = data_map.get(RS_BENCHMARK)
    if bench_df is None:
        try:
            bench_df = fetch_single_with_retry(RS_BENCHMARK, period=period, interval=interval)
        except Exception as e:
            print(f"[WARN] 無法取得基準 {RS_BENCHMARK} 數據，今輪略過 RS 計算：{e}", file=sys.stderr)
            return empty_ctx

    bench_close = pd.to_numeric(bench_df["Close"], errors="coerce")
    bench_ret = bench_close.pct_change(RS_LOOKBACK_BARS) * 100
    bench_ret_long = bench_close.pct_change(RS_LONG_LOOKBACK_BARS) * 100
    bench_vol_ratio = calc_vol_ratio_series(bench_df, interval)
    bench_sma50 = bench_close.rolling(window=50, min_periods=30).mean()

    fmt = "%Y-%m-%d %H:%M" if interval != "1d" else "%Y-%m-%d"
    ret_map = {idx.strftime(fmt): float(val) for idx, val in bench_ret.items() if pd.notna(val)}
    ret_long_map = {idx.strftime(fmt): float(val) for idx, val in bench_ret_long.items() if pd.notna(val)}
    vol_ratio_map = {
        idx.strftime(fmt): float(val)
        for idx, val in bench_vol_ratio.items()
        if pd.notna(val) and val > 0
    }

    target_idx = get_closed_bar_index(bench_df)
    has_idx = len(bench_df) >= abs(target_idx)
    latest_ret = float(bench_ret.iloc[target_idx]) if has_idx and pd.notna(bench_ret.iloc[target_idx]) else None
    latest_ret_long = (
        float(bench_ret_long.iloc[target_idx])
        if has_idx and pd.notna(bench_ret_long.iloc[target_idx])
        else None
    )
    latest_vol_ratio = (
        float(bench_vol_ratio.iloc[target_idx])
        if has_idx and pd.notna(bench_vol_ratio.iloc[target_idx]) and bench_vol_ratio.iloc[target_idx] > 0
        else None
    )
    above_sma50 = (
        bool(bench_close.iloc[target_idx] >= bench_sma50.iloc[target_idx])
        if has_idx and pd.notna(bench_sma50.iloc[target_idx])
        else None
    )

    return {
        "ret_map": ret_map,
        "latest_ret": latest_ret,
        "ret_long_map": ret_long_map,
        "latest_ret_long": latest_ret_long,
        "vol_ratio_map": vol_ratio_map,
        "latest_vol_ratio": latest_vol_ratio,
        "above_sma50": above_sma50,
    }


def _extract_fundamental_snapshot(info: dict) -> dict:
    """從 yf.Ticker.info 提取財報時間與風格標籤（零額外 API 請求）"""
    tags: list[str] = []
    rev_g = info.get("revenueGrowth")
    earn_g = info.get("earningsGrowth")
    roe = info.get("returnOnEquity")
    gross_m = info.get("grossMargins")
    fwd_pe = info.get("forwardPE")
    fcf = info.get("freeCashflow")
    mcap = info.get("marketCap")
    short_pct = info.get("shortPercentOfFloat")

    if isinstance(rev_g, (int, float)) and isinstance(earn_g, (int, float)):
        if rev_g >= 0.15 and earn_g >= 0.20:
            tags.append("🚀成長")
    if isinstance(roe, (int, float)) and isinstance(gross_m, (int, float)):
        if roe >= 0.15 and gross_m >= 0.30:
            tags.append("💎質素")
    fcf_yield = (fcf / mcap) if (isinstance(fcf, (int, float)) and isinstance(mcap, (int, float)) and mcap > 0) else None
    if (isinstance(fwd_pe, (int, float)) and 0 < fwd_pe <= 15.0) or (fcf_yield is not None and fcf_yield >= 0.05):
        tags.append("💰價值")
    if isinstance(short_pct, (int, float)) and short_pct >= 0.10:
        tags.append("🧨高空單")

    earnings_ts = info.get("earningsTimestampStart") or info.get("earningsTimestamp")
    if isinstance(earnings_ts, (int, float)) and earnings_ts > 0:
        earnings_ts = int(earnings_ts)
    else:
        earnings_ts = None

    return {
        "earnings_ts": earnings_ts,
        "tags": tags[:2],
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
    }


def _apply_fundamental_snapshot(sig: dict, snap: dict | None) -> None:
    """將快取或剛抓取的基本面快照寫入訊號 dict，並即時判斷財報是否臨近"""
    if not snap:
        sig["earnings_soon"] = False
        sig["fund_tags"] = []
        return

    sig["fund_tags"] = list(snap.get("tags") or [])
    ts = snap.get("earnings_ts")
    earnings_soon = False
    if isinstance(ts, (int, float)) and ts > 0:
        now_ts = datetime.now(timezone.utc).timestamp()
        delta_days = (ts - now_ts) / 86400.0
        if -0.5 <= delta_days <= EARNINGS_WARN_CALENDAR_DAYS:
            earnings_soon = True
    sig["earnings_soon"] = earnings_soon


def _is_fund_cache_fresh(snap: dict | None) -> bool:
    if not snap or not snap.get("updated_at"):
        return False
    try:
        dt = datetime.strptime(str(snap["updated_at"])[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - dt).days < FUNDAMENTAL_CACHE_TTL_DAYS
    except ValueError:
        return False


def load_1d_fundamental_cache_readonly() -> dict[str, dict]:
    """1H 模式唯讀複用 sent_state_1d.json 嘅基本面/財報快取，零額外 API 請求"""
    if not STATE_1D_FILE.exists():
        return {}
    try:
        data = json.loads(STATE_1D_FILE.read_text(encoding="utf-8"))
        return data.get("fundamental_cache", {}) or {}
    except (json.JSONDecodeError, OSError):
        return {}


def enrich_signals_with_fundamentals(
    signals: list[dict],
    industry_cache: dict[str, str],
    fundamental_cache: dict[str, dict],
) -> None:
    """
    按需補查細分行業與基本面/財報標籤（複用同一通 yf.Ticker.info）：
    - 1D：寫入 7 日 TTL 快取
    - 1H：唯讀複用 1D 嘅 fundamental_cache，唔為基本面額外發送請求
    """
    if not signals:
        return

    ro_fund_cache = load_1d_fundamental_cache_readonly() if SCAN_MODE == "1h" else {}
    api_lookups = 0

    for s in signals:
        ticker = s["ticker"]
        if ticker in EXTRA_TICKERS:
            s["industry"] = ""
            _apply_fundamental_snapshot(s, None)
            continue

        cached_ind = industry_cache.get(ticker)
        cached_fund = fundamental_cache.get(ticker) if SCAN_MODE == "1d" else ro_fund_cache.get(ticker)

        need_ind = not cached_ind
        need_fund = (SCAN_MODE == "1d") and (not _is_fund_cache_fresh(cached_fund))

        if not need_ind and not need_fund:
            s["industry"] = cached_ind or ""
            _apply_fundamental_snapshot(s, cached_fund)
            continue

        if api_lookups >= MAX_INDUSTRY_LOOKUPS:
            s["industry"] = cached_ind or ""
            _apply_fundamental_snapshot(s, cached_fund)
            continue

        try:
            info = yf.Ticker(ticker).info or {}
            ind = (info.get("industry") or info.get("industryDisp") or "").strip()
            if ind:
                industry_cache[ticker] = ind
                s["industry"] = ind
            else:
                s["industry"] = cached_ind or ""

            if SCAN_MODE == "1d":
                snap = _extract_fundamental_snapshot(info)
                fundamental_cache[ticker] = snap
                _apply_fundamental_snapshot(s, snap)
            else:
                _apply_fundamental_snapshot(s, cached_fund)
            api_lookups += 1
        except Exception as e:
            print(f"[{ticker}] 補查細分行業／基本面失敗（已略過）：{e}")
            s["industry"] = cached_ind or ""
            _apply_fundamental_snapshot(s, cached_fund)
            api_lookups += 1

        time.sleep(INDUSTRY_LOOKUP_SLEEP_SEC)

    if api_lookups:
        print(f"{MODE_TAG} 細分行業與基本面按需補查完成：今次新查詢 {api_lookups} 隻（其餘命中快取或為 ETF）。")


def load_1d_universe_cache_readonly() -> dict:
    """1H 模式在 Yahoo 預篩 401 時，亦可唯讀複用 sent_state_1d.json 嘅股票池快取"""
    if not STATE_1D_FILE.exists():
        return {}
    try:
        data = json.loads(STATE_1D_FILE.read_text(encoding="utf-8"))
        return data.get("universe_cache", {}) or {}
    except (json.JSONDecodeError, OSError):
        return {}


def load_state() -> dict:
    if not STATE_FILE.exists():
        return {"signals": {}, "last_summary_date": "", "industry_cache": {}, "fundamental_cache": {}, "universe_cache": {}}
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return {
            "signals": data.get("signals", {}),
            "last_summary_date": data.get("last_summary_date", ""),
            "industry_cache": data.get("industry_cache", {}),
            "fundamental_cache": data.get("fundamental_cache", {}),
            "universe_cache": data.get("universe_cache", {}),
        }
    except (json.JSONDecodeError, OSError):
        return {"signals": {}, "last_summary_date": "", "industry_cache": {}, "fundamental_cache": {}, "universe_cache": {}}


def save_state(state: dict) -> None:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=14)).strftime("%Y-%m-%d")
    state["signals"] = {
        k: v for k, v in state["signals"].items()
        if str(v).split("|")[0][:10] >= cutoff
    }
    STATE_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8",
    )


def fmt_csv_num(val: float | None, digits: int = 2) -> str:
    return "" if val is None else f"{val:.{digits}f}"


def ensure_csv_headers(csv_path: Path) -> None:
    """若舊版 CSV 缺少新欄位，自動無損升級表頭（舊紀錄預設標記為 PASSED）"""
    if not csv_path.exists() or csv_path.stat().st_size == 0:
        return

    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        old_fields = reader.fieldnames or []
        if old_fields == CSV_HEADERS:
            return
        rows = list(reader)

    with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_HEADERS, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            row.setdefault("filter_status", "PASSED")
            for col in CSV_HEADERS:
                row.setdefault(col, "")
            writer.writerow(row)

    print(f"{MODE_TAG} 已自動升級 {csv_path.name} 欄位結構（無損保留舊紀錄 {len(rows)} 筆）。")


def load_existing_csv_keys(csv_path: Path) -> set[tuple[str, str, str]]:
    """讀取已有嘅 (K線時間, 代號, 訊號方向)，防止重複寫入相同回測紀錄"""
    if not csv_path.exists() or csv_path.stat().st_size == 0:
        return set()
    keys: set[tuple[str, str, str]] = set()
    try:
        with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                keys.add((
                    row.get("bar_time", ""),
                    row.get("ticker", ""),
                    row.get("signal", ""),
                ))
    except OSError as e:
        print(f"讀取舊 CSV 紀錄失敗（將直接追加寫入）：{e}", file=sys.stderr)
    return keys


def _classify_filter_status(res: dict, reasons: list[str]) -> str:
    """細分被過濾原因：弱板塊對照 vs 防追高延伸對照 vs 其他"""
    if res["signal"] == "BUY":
        if len(reasons) == 1 and reasons[0].startswith("弱板塊("):
            return "FILTERED_SECTOR_ONLY"
        if any(r.startswith(("距20MA過遠", "距50MA過遠", "單期過熱", "升幅 ")) for r in reasons):
            return "FILTERED_EXTENDED"
    return "FILTERED_OTHER"


def append_signals_to_csv(
    signals: list[dict],
    filtered_out: list[tuple[dict, list[str]]],
    bench_latest_ret: float | None,
    sector_metrics: dict[str, dict],
    industry_cache: dict[str, str],
) -> int:
    """同時將達標訊號與指定嘅被過濾訊號追加寫入 CSV，回傳實際新增筆數"""
    records_to_log: list[tuple[dict, str, str]] = [(s, "PASSED", "") for s in signals]

    if CSV_LOG_FILTERED_SIGNALS != "none":
        for res, reasons in filtered_out:
            status = _classify_filter_status(res, reasons)
            if CSV_LOG_FILTERED_SIGNALS == "sector_only" and status != "FILTERED_SECTOR_ONLY":
                continue
            if CSV_LOG_FILTERED_SIGNALS == "sector_and_extended" and status not in (
                "FILTERED_SECTOR_ONLY",
                "FILTERED_EXTENDED",
            ):
                continue
            records_to_log.append((res, status, " / ".join(reasons)))

    if not records_to_log:
        return 0

    ensure_csv_headers(LOG_FILE)
    existing_keys = load_existing_csv_keys(LOG_FILE)
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    rows_to_write = []

    for s, status, reason_str in records_to_log:
        key = (s["bar_time"], s["ticker"], s["signal"])
        if key in existing_keys:
            continue

        sec_val = "ETF" if s["ticker"] in EXTRA_TICKERS else s["sector"]
        if s["ticker"] in EXTRA_TICKERS:
            ind_val = EXTRA_TICKERS[s["ticker"]]
        else:
            ind_val = s.get("industry") or industry_cache.get(s["ticker"], "")

        sec_info = sector_metrics.get(s["sector"])
        sec_bull_pct = sec_info["bull_pct"] if sec_info else None
        sec_rs = sec_info["rs"] if sec_info else None

        rows_to_write.append({
            "logged_at_utc": now_utc,
            "bar_time": s["bar_time"],
            "interval": INTERVAL,
            "ticker": s["ticker"],
            "signal": s["signal"],
            "sector": sec_val,
            "industry": ind_val,
            "close": fmt_csv_num(s["close"], 2),
            "pct_chg": fmt_csv_num(s["pct_chg"], 2),
            "avg_ema": fmt_csv_num(s["avg_ema"], 2),
            "bound": fmt_csv_num(s["bound"], 2),
            "vol_ratio": fmt_csv_num(s["vol_ratio"], 2),
            "dist_high_pct": fmt_csv_num(s["dist_high_pct"], 2),
            "ret_rs_window": fmt_csv_num(s["ret_20d"], 2),
            "rs_vs_spy": fmt_csv_num(s["rs_20d"], 2),
            "bench_ret_window": fmt_csv_num(bench_latest_ret, 2),
            "prev_streak": str(s["prev_streak"]),
            "filter_status": status,
            "filter_reasons": reason_str,
            "sector_bull_pct": fmt_csv_num(sec_bull_pct, 1),
            "sector_rs": fmt_csv_num(sec_rs, 2),
            "score": fmt_csv_num(s.get("score"), 1),
            "setup_type": s.get("setup_type", ""),
            "ext_20_atr": fmt_csv_num(s.get("ext_20_atr"), 2),
            "ext_50_atr": fmt_csv_num(s.get("ext_50_atr"), 2),
            "vcp_ratio": fmt_csv_num(s.get("vcp_ratio"), 2),
            "rel_vol": fmt_csv_num(s.get("rel_vol"), 2),
            "rs_accel": fmt_csv_num(s.get("rs_accel"), 2),
            "earnings_soon": "1" if s.get("earnings_soon") else "0",
            "fund_tags": " ".join(s.get("fund_tags") or []),
        })
        existing_keys.add(key)

    if not rows_to_write:
        return 0

    # 新檔用 utf-8-sig（Excel 打開中文不亂碼）；追加寫入用純 utf-8 避免中間夾雜 BOM
    need_header = not LOG_FILE.exists() or LOG_FILE.stat().st_size == 0
    mode = "w" if need_header else "a"
    encoding = "utf-8-sig" if need_header else "utf-8"

    with LOG_FILE.open(mode, encoding=encoding, newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_HEADERS)
        if need_header:
            writer.writeheader()
        writer.writerows(rows_to_write)

    return len(rows_to_write)


def calc_indicators(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    c = pd.to_numeric(df["Close"], errors="coerce")
    prev_c = c.shift(1)

    # 5/8/13/21 複合 EMA -> EMA(2) 與 20 MA（與富途牛牛遞歸演算法對齊）
    var1 = c.ewm(span=5, adjust=False).mean()
    var2 = c.ewm(span=8, adjust=False).mean()
    var3 = c.ewm(span=13, adjust=False).mean()
    var4 = c.ewm(span=21, adjust=False).mean()
    var5 = (var1 + var2 + var3 + var4) / 4

    df["AVG_EMA"] = var5.ewm(span=2, adjust=False).mean()
    df["BOUND"] = c.rolling(window=20).mean()
    df["SMA50"] = c.rolling(window=50, min_periods=30).mean()
    df["SMA50_SLOPE"] = df["SMA50"].pct_change(5) * 100
    if INTERVAL == "1h":
        df["SMA140"] = c.rolling(window=140, min_periods=70).mean()
    else:
        df["SMA140"] = np.nan

    df["PCT_CHG"] = c.pct_change() * 100
    df["RET_RS"] = c.pct_change(RS_LOOKBACK_BARS) * 100
    df["RET_RS_LONG"] = c.pct_change(RS_LONG_LOOKBACK_BARS) * 100

    # High / Low 與 True Range / ATR / VCP 波動率收縮
    if "High" in df.columns:
        raw_high = pd.to_numeric(df["High"], errors="coerce")
        effective_high = pd.concat([raw_high, c], axis=1).max(axis=1)
    else:
        effective_high = c

    if "Low" in df.columns:
        raw_low = pd.to_numeric(df["Low"], errors="coerce")
        effective_low = pd.concat([raw_low, c], axis=1).min(axis=1)
    else:
        effective_low = c

    tr = pd.concat(
        [
            effective_high - effective_low,
            (effective_high - prev_c).abs(),
            (effective_low - prev_c).abs(),
        ],
        axis=1,
    ).max(axis=1)
    atr14 = tr.rolling(window=14, min_periods=7).mean()
    atr10 = tr.rolling(window=10, min_periods=5).mean()
    atr50 = tr.rolling(window=50, min_periods=20).mean()

    df["ATR14"] = atr14
    df["VCP_RATIO"] = np.where(atr50 > 0, atr10 / atr50, np.nan)
    df["EXT_20_ATR"] = np.where(atr14 > 0, (c - df["BOUND"]) / atr14, np.nan)
    df["EXT_50_ATR"] = np.where(atr14 > 0, (c - df["SMA50"]) / atr14, np.nan)
    df["EXT_140_ATR"] = np.where(atr14 > 0, (c - df["SMA140"]) / atr14, np.nan)
    df["BAR_ATR"] = np.where(atr14 > 0, (c - prev_c) / atr14, np.nan)

    bar_range = effective_high - effective_low
    df["CLOSE_POS"] = np.where(bar_range > 0, (c - effective_low) / bar_range, 0.5)

    # 20 期年化實現波動率（1D 用於過濾併購鎖價股）
    df["ANNUAL_VOL_20"] = c.pct_change().rolling(window=20, min_periods=15).std() * np.sqrt(252) * 100

    # 距離 52W / 3M 高位百分比（與收市價取較大值消除前復權微誤差）
    rolling_high = effective_high.rolling(window=HIGH_LOOKBACK_BARS, min_periods=20).max()
    df["DIST_HIGH_PCT"] = np.where(rolling_high > 0, (c - rolling_high) / rolling_high * 100, np.nan)

    # 穩健相對量比（1D：20日均中位數；1H：同鐘點中位數）
    df["VOL_RATIO"] = calc_vol_ratio_series(df, INTERVAL)

    # 多空方向與連續持續期數
    raw_trend = np.where(
        df["AVG_EMA"] > df["BOUND"], 1,
        np.where(df["AVG_EMA"] < df["BOUND"], -1, np.nan)
    )
    df["TREND"] = pd.Series(raw_trend, index=df.index).where(df["BOUND"].notna()).ffill()

    trend_group = (df["TREND"] != df["TREND"].shift()).cumsum()
    df["STREAK"] = df.groupby(trend_group).cumcount() + 1
    return df


def classify_and_score_signal(res: dict) -> tuple[str, float]:
    """
    針對 BUY 訊號進行低位型態分類與「防追高甜區」綜合評分（0–100）：
    - 型態分類：🌱 築底啟動（剛站回或貼近 50MA） vs 🔄 回調再啟（50MA 向上＋回調低點再金叉）
    - 評分數學上獎勵貼近 50MA 起步、波動率收縮（VCP）、高位甜區、RS 早期加速與溫和放量，懲罰追高延伸
    """
    ext50 = res.get("ext_50_atr")
    sma50_slope = res.get("sma50_slope")
    vcp = res.get("vcp_ratio")
    dist_hi = res.get("dist_high_pct")
    rs_short = res.get("rs_20d")
    rs_accel = res.get("rs_accel")
    rel_vol = res.get("rel_vol") if res.get("rel_vol") is not None else res.get("vol_ratio")
    ext140 = res.get("ext_140_atr")

    # 1. 低位型態分類（同時捕捉築底啟動與回調再啟）
    if ext50 is not None:
        if -1.0 <= ext50 <= 1.5 and (sma50_slope is None or sma50_slope < 0.30 or ext50 <= 0.35):
            setup_type = "🌱築底啟動"
        elif ext50 > 0.0 and ext50 <= 3.0 and (sma50_slope is None or sma50_slope >= -0.05):
            setup_type = "🔄回調再啟"
        elif ext50 < -1.0:
            setup_type = "🌱低位反轉"
        else:
            setup_type = "⚡低位金叉"
    else:
        setup_type = "⚡低位金叉"

    # 2. 防追高綜合評分（滿分 100）
    score = 0.0

    # (A) 貼近 50MA 起漲度（25 分）：0.0 ~ 1.2 ATR 滿分，愈遠離愈扣分
    if ext50 is None:
        score += 12.5
    elif 0.0 <= ext50 <= 1.2:
        score += 25.0
    elif -1.0 <= ext50 < 0.0:
        score += 20.0 + 5.0 * (ext50 + 1.0)
    elif 1.2 < ext50 <= 3.0:
        score += 25.0 - 17.0 * ((ext50 - 1.2) / 1.8)
    elif ext50 < -1.0:
        score += max(4.0, 20.0 + 5.0 * (ext50 + 1.0))
    else:
        score += 0.0

    # (B) 波動率收縮 VCP（20 分）：ATR10/ATR50 <= 0.80 滿分
    if vcp is None:
        score += 10.0
    elif vcp <= 0.80:
        score += 20.0
    elif vcp <= 1.25:
        score += 20.0 - 16.0 * ((vcp - 0.80) / 0.45)
    else:
        score += 2.0

    # (C) 高位甜區（20 分）：避開深跌死貓跳，亦不無腦追創新高
    if dist_hi is None:
        score += 10.0
    elif HIGH_SWEET_LOW <= dist_hi <= HIGH_SWEET_HIGH:
        score += 20.0
    elif dist_hi > HIGH_SWEET_HIGH:
        score += 16.0
    else:
        floor_pct = HIGH_SWEET_LOW - 25.0
        if dist_hi <= floor_pct:
            score += 0.0
        else:
            score += 20.0 * ((dist_hi - floor_pct) / (HIGH_SWEET_LOW - floor_pct))

    # (D) RS 早期轉強（20 分）：當期 RS 表現（12 分）＋ 早期加速 rs_accel > 0（8 分）
    if rs_short is None:
        score += 8.0
    elif rs_short >= 8.0:
        score += 12.0
    elif rs_short >= 0.0:
        score += 4.0 + 8.0 * (rs_short / 8.0)
    else:
        score += max(0.0, 4.0 + 4.0 * (rs_short / 8.0))

    if rs_accel is None:
        score += 4.0
    elif rs_accel >= 3.0:
        score += 8.0
    elif rs_accel > 0.0:
        score += 4.0 + 4.0 * (rs_accel / 3.0)
    else:
        score += max(0.0, 4.0 + 4.0 * (rs_accel / 5.0))

    # (E) 大盤標準化量比 rel_vol（15 分）：1.2x ~ 2.5x 溫和放量滿分，天量派發微扣分
    if rel_vol is None:
        score += 7.5
    elif 1.2 <= rel_vol <= 2.5:
        score += 15.0
    elif 0.8 <= rel_vol < 1.2:
        score += 7.0 + 8.0 * ((rel_vol - 0.8) / 0.4)
    elif 2.5 < rel_vol <= 4.0:
        score += 15.0 - 7.0 * ((rel_vol - 2.5) / 1.5)
    elif rel_vol > 4.0:
        score += 6.0
    else:
        score += 3.0

    # 1H 跨週期防追高保護：若日線級別（SMA140）已嚴重延伸，扣分防高位接貨
    if INTERVAL == "1h" and ext140 is not None and ext140 > 3.5:
        score = max(0.0, score - 15.0)

    return setup_type, round(min(100.0, max(0.0, score)), 1)


def analyze_dataframe(
    ticker: str,
    sector: str,
    df: pd.DataFrame,
    bench_ctx: dict,
) -> tuple[dict | None, str | None]:
    df = calc_indicators(df)
    curr_idx = get_closed_bar_index(df)
    curr, prev = df.iloc[curr_idx], df.iloc[curr_idx - 1]

    if pd.isna(curr["BOUND"]) or pd.isna(prev["BOUND"]) or pd.isna(curr["TREND"]):
        return None, f"**{ticker}**：指標數值為空（NaN）"

    bar_time = curr.name.strftime("%Y-%m-%d %H:%M") if INTERVAL != "1d" else curr.name.strftime("%Y-%m-%d")

    stock_ret = float(curr["RET_RS"]) if pd.notna(curr["RET_RS"]) else None
    bench_ret = bench_ctx["ret_map"].get(bar_time, bench_ctx["latest_ret"])
    rs_val = (stock_ret - bench_ret) if (stock_ret is not None and bench_ret is not None) else None

    stock_ret_long = float(curr["RET_RS_LONG"]) if pd.notna(curr["RET_RS_LONG"]) else None
    bench_ret_long = bench_ctx["ret_long_map"].get(bar_time, bench_ctx["latest_ret_long"])
    rs_long = (
        stock_ret_long - bench_ret_long
        if (stock_ret_long is not None and bench_ret_long is not None)
        else None
    )
    rs_accel = (rs_val - rs_long / 3.0) if (rs_val is not None and rs_long is not None) else None

    vol_ratio = float(curr["VOL_RATIO"]) if pd.notna(curr["VOL_RATIO"]) else None
    rel_vol = vol_ratio  # 待全場掃描完成後，改用全市場橫截面中位數量比正規化（避免單一 ETF 數據毛刺扭曲）

    buy_sig = (prev["AVG_EMA"] <= prev["BOUND"]) and (curr["AVG_EMA"] > curr["BOUND"])
    sell_sig = (prev["AVG_EMA"] >= prev["BOUND"]) and (curr["AVG_EMA"] < curr["BOUND"])

    res = {
        "ticker": ticker,
        "sector": sector,
        "industry": "",
        "signal": "BUY" if buy_sig else ("SELL" if sell_sig else None),
        "is_bull": curr["TREND"] == 1,
        "streak": int(curr["STREAK"]),
        "prev_streak": int(prev["STREAK"]),
        "bar_time": bar_time,
        "close": float(curr["Close"]),
        "pct_chg": float(curr["PCT_CHG"]) if pd.notna(curr["PCT_CHG"]) else None,
        "dist_high_pct": float(curr["DIST_HIGH_PCT"]) if pd.notna(curr["DIST_HIGH_PCT"]) else None,
        "avg_ema": float(curr["AVG_EMA"]),
        "bound": float(curr["BOUND"]),
        "vol_ratio": vol_ratio,
        "rel_vol": rel_vol,
        "ret_20d": stock_ret,
        "rs_20d": rs_val,
        "rs_accel": rs_accel,
        "ext_20_atr": float(curr["EXT_20_ATR"]) if pd.notna(curr["EXT_20_ATR"]) else None,
        "ext_50_atr": float(curr["EXT_50_ATR"]) if pd.notna(curr["EXT_50_ATR"]) else None,
        "ext_140_atr": float(curr["EXT_140_ATR"]) if pd.notna(curr["EXT_140_ATR"]) else None,
        "bar_atr": float(curr["BAR_ATR"]) if pd.notna(curr["BAR_ATR"]) else None,
        "vcp_ratio": float(curr["VCP_RATIO"]) if pd.notna(curr["VCP_RATIO"]) else None,
        "sma50_slope": float(curr["SMA50_SLOPE"]) if pd.notna(curr["SMA50_SLOPE"]) else None,
        "close_pos": float(curr["CLOSE_POS"]) if pd.notna(curr["CLOSE_POS"]) else None,
        "annual_vol_20": float(curr["ANNUAL_VOL_20"]) if pd.notna(curr["ANNUAL_VOL_20"]) else None,
        "setup_type": "",
        "score": None,
        "earnings_soon": False,
        "fund_tags": [],
    }
    if res["signal"] == "BUY":
        setup_type, score = classify_and_score_signal(res)
        res["setup_type"] = setup_type
        res["score"] = score
    return res, None


def compute_sector_metrics(results: list[dict]) -> dict[str, dict]:
    """預先彙總 11 大板塊嘅多頭佔比同板塊 RS（跟隨 SECTOR_RS_AGG 設定）"""
    raw = defaultdict(lambda: {"bull": 0, "total": 0, "rs_list": []})
    valid_sectors = set(SECTOR_LABELS.values())

    for r in results:
        sec = r["sector"]
        if sec not in valid_sectors:
            continue
        raw[sec]["total"] += 1
        if r["is_bull"]:
            raw[sec]["bull"] += 1
        if r.get("rs_20d") is not None:
            raw[sec]["rs_list"].append(r["rs_20d"])

    metrics: dict[str, dict] = {}
    for sec, d in raw.items():
        bull_pct = (d["bull"] / d["total"] * 100) if d["total"] > 0 else 0.0
        if d["rs_list"]:
            sec_rs = (
                float(np.median(d["rs_list"]))
                if SECTOR_RS_AGG == "median"
                else float(np.mean(d["rs_list"]))
            )
        else:
            sec_rs = None
        metrics[sec] = {"bull_pct": bull_pct, "rs": sec_rs}
    return metrics


def check_signal_filters(
    res: dict,
    sector_metrics: dict[str, dict] | None = None,
) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    sig = res["signal"]
    unit = "日" if INTERVAL == "1d" else "支"

    if sig == "BUY":
        # 1. 防跌市 SMA20 扣抵假金叉
        if BUY_REQUIRE_ABOVE_BOUND and res["close"] < res["bound"]:
            reasons.append("收盤未站上20MA")

        if BUY_MIN_PCT_CHG is not None:
            if res["pct_chg"] is None or res["pct_chg"] < BUY_MIN_PCT_CHG:
                chg_txt = "N/A" if res["pct_chg"] is None else f"{res['pct_chg']:+.1f}%"
                reasons.append(f"跌市金叉 {chg_txt}")

        # 2. 防追高硬護欄（短線 20MA、中線 50MA 及單期 ATR 延伸上限）
        if BUY_MAX_EXT_20_ATR is not None and res.get("ext_20_atr") is not None:
            if res["ext_20_atr"] > BUY_MAX_EXT_20_ATR:
                reasons.append(f"距20MA過遠({res['ext_20_atr']:.1f}ATR)")

        if BUY_MAX_EXT_50_ATR is not None and res.get("ext_50_atr") is not None:
            if res["ext_50_atr"] > BUY_MAX_EXT_50_ATR:
                reasons.append(f"距50MA過遠({res['ext_50_atr']:.1f}ATR)")

        if BUY_MAX_BAR_ATR is not None and res.get("bar_atr") is not None:
            if res["bar_atr"] > BUY_MAX_BAR_ATR:
                reasons.append(f"單期過熱({res['bar_atr']:.1f}ATR)")

        if BUY_MAX_PCT_CHG is not None:
            if res["pct_chg"] is None or res["pct_chg"] > BUY_MAX_PCT_CHG:
                chg_txt = "N/A" if res["pct_chg"] is None else f"{res['pct_chg']:+.1f}%"
                reasons.append(f"升幅 {chg_txt}")

        # 3. 濾走併購鎖價股（極低波動）
        if BUY_MIN_ANNUAL_VOL is not None and res.get("annual_vol_20") is not None:
            if res["annual_vol_20"] < BUY_MIN_ANNUAL_VOL:
                reasons.append(f"極低波動({res['annual_vol_20']:.1f}%)")

        # 4. 1H 盤中狙擊專屬門檻（陽線收高、同鐘點放量、防拉鋸）
        if BUY_MIN_CLOSE_POS is not None and res.get("close_pos") is not None:
            if res["close_pos"] < BUY_MIN_CLOSE_POS:
                reasons.append(f"收線偏弱({res['close_pos']:.2f})")

        if BUY_MIN_REL_VOL is not None and BUY_MIN_REL_VOL > 0:
            eff_vol = res.get("rel_vol") if res.get("rel_vol") is not None else res.get("vol_ratio")
            if eff_vol is None or eff_vol < BUY_MIN_REL_VOL:
                vol_txt = "N/A" if eff_vol is None else f"{eff_vol:.2f}x"
                reasons.append(f"相對量比 {vol_txt}")

        if BUY_MIN_DIST_HIGH_PCT is not None:
            if res["dist_high_pct"] is None or res["dist_high_pct"] < BUY_MIN_DIST_HIGH_PCT:
                hi_txt = "N/A" if res["dist_high_pct"] is None else f"{res['dist_high_pct']:.1f}%"
                reasons.append(f"距{HIGH_LABEL} {hi_txt}")

        if BUY_MIN_VOL_RATIO is not None and BUY_MIN_VOL_RATIO > 0:
            if res["vol_ratio"] is None or res["vol_ratio"] < BUY_MIN_VOL_RATIO:
                vol_txt = "N/A" if res["vol_ratio"] is None else f"{res['vol_ratio']:.2f}x"
                reasons.append(f"量比 {vol_txt}")

        if BUY_MIN_PREV_STREAK is not None and BUY_MIN_PREV_STREAK > 0:
            if res["prev_streak"] < BUY_MIN_PREV_STREAK:
                reasons.append(f"前段空頭僅 {res['prev_streak']}{unit}")

        if BUY_MIN_RS_20D is not None:
            if res["rs_20d"] is None or res["rs_20d"] < BUY_MIN_RS_20D:
                rs_txt = "N/A" if res["rs_20d"] is None else f"{res['rs_20d']:+.1f}%"
                reasons.append(f"RS {rs_txt}")

        # 5. 強勢板塊過濾（維持 "or"，ETF 自動豁免）
        if BUY_REQUIRE_STRONG_SECTOR and sector_metrics is not None:
            if res["ticker"] not in EXTRA_TICKERS:
                sec_info = sector_metrics.get(res["sector"])
                if sec_info:
                    bull_pct = sec_info["bull_pct"]
                    sec_rs = sec_info["rs"]
                    bull_ok = bull_pct > BUY_SECTOR_MIN_BULL_PCT
                    rs_ok = (sec_rs is not None) and (sec_rs > BUY_SECTOR_MIN_RS)

                    passed_sector = (
                        (bull_ok and rs_ok)
                        if BUY_SECTOR_LOGIC == "and"
                        else (bull_ok or rs_ok)
                    )
                    if not passed_sector:
                        rs_txt = "N/A" if sec_rs is None else f"{sec_rs:+.1f}%"
                        reasons.append(f"弱板塊({bull_pct:.0f}%/RS {rs_txt})")

    elif sig == "SELL":
        if SELL_MIN_VOL_RATIO is not None and SELL_MIN_VOL_RATIO > 0:
            if res["vol_ratio"] is None or res["vol_ratio"] < SELL_MIN_VOL_RATIO:
                vol_txt = "N/A" if res["vol_ratio"] is None else f"{res['vol_ratio']:.2f}x"
                reasons.append(f"量比 {vol_txt}")

    return len(reasons) == 0, reasons


def format_active_filter_text() -> str:
    unit = "日" if INTERVAL == "1d" else "支"
    buy_rules = []
    if BUY_REQUIRE_ABOVE_BOUND:
        buy_rules.append("站上20MA")
    if BUY_MIN_PCT_CHG is not None:
        buy_rules.append(f"升幅 ≥ {BUY_MIN_PCT_CHG:g}%")
    if BUY_MAX_EXT_20_ATR is not None:
        buy_rules.append(f"距20MA ≤ {BUY_MAX_EXT_20_ATR:g}ATR")
    if BUY_MAX_EXT_50_ATR is not None:
        buy_rules.append(f"距50MA ≤ {BUY_MAX_EXT_50_ATR:g}ATR")
    if BUY_MAX_BAR_ATR is not None:
        buy_rules.append(f"單期 ≤ {BUY_MAX_BAR_ATR:g}ATR")
    if BUY_MAX_PCT_CHG is not None:
        buy_rules.append(f"升幅 ≤ {BUY_MAX_PCT_CHG:g}%")
    if BUY_MIN_REL_VOL is not None and BUY_MIN_REL_VOL > 0:
        buy_rules.append(f"相對量比 ≥ {BUY_MIN_REL_VOL:g}x")
    if BUY_MIN_CLOSE_POS is not None:
        buy_rules.append(f"收高 ≥ {BUY_MIN_CLOSE_POS:g}")
    if BUY_MIN_PREV_STREAK is not None and BUY_MIN_PREV_STREAK > 0:
        buy_rules.append(f"前段空頭 ≥ {BUY_MIN_PREV_STREAK}{unit}")
    if BUY_REQUIRE_STRONG_SECTOR:
        join_word = "且" if BUY_SECTOR_LOGIC == "and" else "或"
        buy_rules.append(
            f"板塊多頭 > {BUY_SECTOR_MIN_BULL_PCT:g}% {join_word} RS > {BUY_SECTOR_MIN_RS:+g}%"
        )
    if MAX_BUY_SIGNALS_PER_RUN is not None:
        buy_rules.append(f"每輪限推 Top {MAX_BUY_SIGNALS_PER_RUN}")

    parts = []
    if buy_rules:
        parts.append("金叉過濾：" + "、".join(buy_rules))
    if SELL_MIN_VOL_RATIO is not None and SELL_MIN_VOL_RATIO > 0:
        parts.append(f"死叉過濾：量比 ≥ {SELL_MIN_VOL_RATIO:g}x")
    return " ｜ ".join(parts) if parts else "無額外訊號過濾"


def sort_signals_inplace(items: list[dict], is_buy: bool) -> None:
    if SORT_SIGNALS_BY == "score" and is_buy:
        items.sort(
            key=lambda x: (
                x.get("score") if x.get("score") is not None else -1.0,
                x.get("rel_vol") or x.get("vol_ratio") or 0.0,
            ),
            reverse=True,
        )
    elif SORT_SIGNALS_BY == "rs":
        if is_buy:
            items.sort(
                key=lambda x: (x["rs_20d"] if x["rs_20d"] is not None else -9999.0, x.get("rel_vol") or 0.0),
                reverse=True,
            )
        else:
            items.sort(
                key=lambda x: (x["rs_20d"] if x["rs_20d"] is not None else 9999.0, -(x.get("rel_vol") or 0.0)),
            )
    else:
        items.sort(
            key=lambda x: (x.get("rel_vol") or x.get("vol_ratio") or 0.0, x["rs_20d"] if x["rs_20d"] is not None else -9999.0),
            reverse=True,
        )


def build_chart_url(ticker: str) -> str:
    """根據設定生成對應平台 K 線圖網址，自動處理 BRK-B 類特殊代號"""
    provider = CHART_LINK_PROVIDER.lower()
    if provider == "tradingview":
        tv_sym = quote(ticker.replace("-", "."), safe="")
        return f"https://www.tradingview.com/symbols/{tv_sym}/"
    if provider == "futunn":
        ft_sym = quote(ticker.replace("-", "."), safe="")
        return f"https://www.futunn.com/hk/stock/{ft_sym}-US"
    if provider == "yahoo":
        yf_sym = quote(ticker, safe="")
        return f"https://finance.yahoo.com/chart/{yf_sym}"
    return ""


def format_ticker_link(ticker: str) -> str:
    url = build_chart_url(ticker)
    if not url:
        return f"**{ticker}**"
    return f"**[{ticker}]({url})**"


def truncate_text(text: str, max_len: int = MAX_INDUSTRY_CHARS) -> str:
    text = text.strip()
    if len(text) <= max_len:
        return text
    return text[: max_len - 1].rstrip() + "…"


def format_price_chg(close: float, pct_chg: float | None) -> str:
    if pct_chg is None:
        return f"${close:.2f}"
    bold_threshold = 2.0 if INTERVAL == "1h" else 3.0
    chg_str = f"**{pct_chg:+.2f}%**" if abs(pct_chg) >= bold_threshold else f"{pct_chg:+.2f}%"
    return f"${close:.2f} {chg_str}"


def format_high_tag(dist_high_pct: float | None) -> str:
    if dist_high_pct is None:
        return "高 N/A"
    val = 0.0 if abs(dist_high_pct) < 0.05 else dist_high_pct
    if val == 0.0:
        return f"🏔️ **創{HIGH_LABEL}**"
    if val >= NEAR_HIGH_PCT:
        return f"🏔️ 高 **{val:.1f}%**"
    return f"高 {val:.1f}%"


def format_vol_tag(vol_ratio: float | None) -> str:
    if vol_ratio is None:
        return "量 N/A"
    if vol_ratio >= HIGH_VOL_THRESHOLD:
        return f"🔥 量 **{vol_ratio:.2f}x**"
    return f"量 {vol_ratio:.2f}x"


def format_rs_tag(rs_20d: float | None) -> str:
    if rs_20d is None:
        return "RS N/A"
    val = 0.0 if abs(rs_20d) < 0.05 else rs_20d
    if val >= STRONG_RS_THRESHOLD:
        return f"💪 RS **{val:+.1f}%**"
    return f"RS {val:+.1f}%"


def format_stock_card(s: dict, is_buy: bool, include_sector: bool = False) -> str:
    """
    手機 3 行微卡片（每行控制在 34 字元內防折行）：
    Line 1: [代號超連結]  股價  升跌幅  (評分/財報警示)
    Line 2: 細字副標題（型態 · 細分行業 · 基本面標籤 · 終結 N 期前段趨勢）
    Line 3: 高位回撤 · 標準化量比 · RS
    """
    unit = "日" if INTERVAL == "1d" else "支"
    prev_label = "空頭" if is_buy else "多頭"

    badges = []
    if is_buy and s.get("score") is not None:
        badges.append(f"`{s['score']:.0f}分`")
    if s.get("earnings_soon"):
        badges.append("⚠️財報")
    badge_str = f" {' '.join(badges)}" if badges else ""
    line1 = f"{format_ticker_link(s['ticker'])} {format_price_chg(s['close'], s['pct_chg'])}{badge_str}"

    meta_parts = []
    if is_buy and s.get("setup_type"):
        meta_parts.append(s["setup_type"])
    if include_sector:
        sec_label = "ETF" if s["ticker"] in EXTRA_TICKERS else s["sector"]
        meta_parts.append(sec_label)

    sub_label = EXTRA_TICKERS[s["ticker"]] if s["ticker"] in EXTRA_TICKERS else s.get("industry", "")
    if sub_label:
        meta_parts.append(truncate_text(sub_label, 18))

    fund_tags = s.get("fund_tags") or []
    if fund_tags:
        meta_parts.append(" ".join(fund_tags[:2]))

    if is_buy and s.get("ext_50_atr") is not None:
        meta_parts.append(f"50MA {s['ext_50_atr']:+.1f}ATR")
    else:
        meta_parts.append(f"終結 {s['prev_streak']} {unit}{prev_label}")
    line2 = f"-# {' · '.join(meta_parts)}"

    eff_vol = s.get("rel_vol") if s.get("rel_vol") is not None else s.get("vol_ratio")
    line3 = (
        f"{format_high_tag(s['dist_high_pct'])} · "
        f"{format_vol_tag(eff_vol)} · "
        f"{format_rs_tag(s['rs_20d'])}"
    )
    return f"{line1}\n{line2}\n{line3}"


def build_sector_breadth_block(results: list[dict], new_signals: list[dict]) -> str:
    """統計 11 大板塊多頭佔比＋成份股板塊 RS（針對手機闊度防折行排版）"""
    stats = defaultdict(lambda: {"bull": 0, "total": 0, "buy": 0, "sell": 0, "rs_list": []})
    valid_sectors = set(SECTOR_LABELS.values())

    for r in results:
        if r["sector"] not in valid_sectors:
            continue
        sec_stat = stats[r["sector"]]
        sec_stat["total"] += 1
        if r["is_bull"]:
            sec_stat["bull"] += 1
        if r.get("rs_20d") is not None:
            sec_stat["rs_list"].append(r["rs_20d"])

    for s in new_signals:
        if s["sector"] not in valid_sectors:
            continue
        if s["signal"] == "BUY":
            stats[s["sector"]]["buy"] += 1
        elif s["signal"] == "SELL":
            stats[s["sector"]]["sell"] += 1

    rows = []
    for sec, d in stats.items():
        pct = d["bull"] / d["total"] * 100
        if d["rs_list"]:
            sec_rs = float(np.median(d["rs_list"])) if SECTOR_RS_AGG == "median" else float(np.mean(d["rs_list"]))
        else:
            sec_rs = None
        rows.append((sec, d, pct, sec_rs))

    if SORT_SECTORS_BY == "rs":
        rows.sort(
            key=lambda x: (x[3] if x[3] is not None else -9999.0, x[2]),
            reverse=True,
        )
    else:
        rows.sort(
            key=lambda x: (x[2], x[3] if x[3] is not None else -9999.0),
            reverse=True,
        )

    rs_bold_cut = 1.0 if INTERVAL == "1h" else 2.0
    lines = []
    for sec, d, pct, sec_rs in rows:
        dot = "🟢" if pct >= 60 else ("🟡" if pct >= 40 else "🔴")

        if sec_rs is None:
            rs_str = "RS N/A"
        else:
            val = 0.0 if abs(sec_rs) < 0.05 else sec_rs
            rs_str = f"RS **{val:+.1f}%**" if val >= rs_bold_cut else f"RS {val:+.1f}%"

        cross_parts = []
        if d["buy"]:
            cross_parts.append(f"▲{d['buy']}")
        if d["sell"]:
            cross_parts.append(f"▼{d['sell']}")

        if SECTOR_SHOW_COUNTS:
            cross_suffix = f" · {' '.join(cross_parts)}" if cross_parts else ""
            lines.append(f"{dot} **{sec}** {pct:.0f}% · {rs_str}")
            lines.append(f"-# {d['bull']}/{d['total']} 隻多頭{cross_suffix}")
        else:
            cross_suffix = f" {''.join(cross_parts)}" if cross_parts else ""
            lines.append(f"{dot} **{sec}** {pct:.0f}% · {rs_str}{cross_suffix}")

    return "\n".join(lines)


def format_compact_buy_card_1h(s: dict) -> str:
    """1H 專屬 2 行緊湊金叉卡（一屏睇晒 Top 5，無需捲動）"""
    badges = []
    if s.get("score") is not None:
        badges.append(f"`{s['score']:.0f}分`")
    if s.get("setup_type"):
        badges.append(s["setup_type"])
    if s.get("earnings_soon"):
        badges.append("⚠️財報")
    badge_str = f" {' '.join(badges)}" if badges else ""
    line1 = f"{format_ticker_link(s['ticker'])} {format_price_chg(s['close'], s['pct_chg'])}{badge_str}"

    sec_label = "ETF" if s["ticker"] in EXTRA_TICKERS else s["sector"]
    eff_vol = s.get("rel_vol") if s.get("rel_vol") is not None else s.get("vol_ratio")
    parts = [sec_label]
    if s.get("ext_50_atr") is not None:
        parts.append(f"50MA {s['ext_50_atr']:+.1f}ATR")
    parts.append(format_high_tag(s["dist_high_pct"]))
    parts.append(format_vol_tag(eff_vol))
    parts.append(format_rs_tag(s["rs_20d"]))
    fund_tags = s.get("fund_tags") or []
    if fund_tags:
        parts.append(" ".join(fund_tags[:2]))
    line2 = f"-# {' · '.join(parts)}"
    return f"{line1}\n{line2}"


def build_compact_sell_embed_1h(sells: list[dict], latest_bar: str) -> dict | None:
    """1H 專屬單行死叉卡：核心 ETF 優先，再按相對量比與跌幅取 Top 5 單行顯示，其餘折疊成一行"""
    if not sells:
        return None

    ranked = sorted(
        sells,
        key=lambda x: (
            1 if x["ticker"] in EXTRA_TICKERS else 0,
            x.get("rel_vol") if x.get("rel_vol") is not None else (x.get("vol_ratio") or 0.0),
            -(x["pct_chg"] if x.get("pct_chg") is not None else 0.0),
        ),
        reverse=True,
    )
    top_sells = ranked[:MAX_1H_SELL_DETAIL]
    rest_sells = ranked[MAX_1H_SELL_DETAIL:]

    lines = []
    for s in top_sells:
        eff_vol = s.get("rel_vol") if s.get("rel_vol") is not None else s.get("vol_ratio")
        etf_tag = " `[ETF]`" if s["ticker"] in EXTRA_TICKERS else ""
        lines.append(
            f"🔻 {format_ticker_link(s['ticker'])}{etf_tag} {format_price_chg(s['close'], s['pct_chg'])} · "
            f"{format_vol_tag(eff_vol)} · {format_rs_tag(s['rs_20d'])}"
        )

    if rest_sells:
        shown_rest = [r["ticker"] for r in rest_sells[:15]]
        more_txt = f" 等 {len(rest_sells)} 隻" if len(rest_sells) > 15 else ""
        lines.append(f"\n-# 其餘死叉（{len(rest_sells)} 隻）：{'、'.join(shown_rest)}{more_txt}")

    return {
        "title": f"{MODE_TAG} ▼ 盤中死叉摘要（共 {len(sells)} 隻 · 精選 Top {len(top_sells)}）｜{latest_bar}",
        "description": "\n".join(lines)[:4000],
        "color": 0xE836F5,
        "footer": {"text": f"核心 ETF 優先 · 按相對量比與跌幅排序 ｜ 其餘已折疊防洗版 ｜ {INTERVAL}"},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


def build_top_picks_embed(buys: list[dict], latest_bar: str) -> dict | None:
    """於金叉清單頂部生成「防追高 Top 精選」卡片，優先聚焦低位啟動高分股"""
    if not buys:
        return None
    ranked = list(buys)
    sort_signals_inplace(ranked, is_buy=True)
    picks = ranked[:TOP_PICKS_COUNT]
    if SCAN_MODE == "1h":
        cards = [format_compact_buy_card_1h(s) for s in picks]
    else:
        cards = [format_stock_card(s, is_buy=True, include_sector=True) for s in picks]

    title = (
        f"{MODE_TAG} 🎯 盤中狙擊 Top {len(picks)}｜{latest_bar}"
        if SCAN_MODE == "1h"
        else f"{MODE_TAG} 🏆 今日 Top {len(picks)} 低位啟動精選（共 {len(buys)} 隻金叉）"
    )
    return {
        "title": title,
        "description": "\n\n".join(cards)[:4000],
        "color": 0xF1C40F,
        "footer": {
            "text": f"🌱築底啟動 / 🔄回調再啟 ｜ 防追高評分（距50MA·VCP·甜區·RS加速·標準化量比）｜ {INTERVAL}"
        },
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


def build_signal_list_embeds(signals: list[dict], is_buy: bool) -> list[dict]:
    if not signals:
        return []

    if SORT_SIGNALS_BY == "score" and is_buy:
        sort_hint = "防追高評分高至低"
    elif SORT_SIGNALS_BY == "rs":
        sort_hint = "RS 強至弱" if is_buy else "RS 弱至強"
    else:
        sort_hint = "相對量比高至低"

    legend = (
        f"🏔️ 距{HIGH_LABEL} {abs(NEAR_HIGH_PCT):.0f}% 內 · "
        f"🔥 ≥ {HIGH_VOL_THRESHOLD:.1f}x 相對量 · "
        f"💪 RS ≥ +{STRONG_RS_THRESHOLD:g}%"
    )

    pages: list[str] = []
    blocks: list[str] = []
    length = 0
    max_chars = 3400

    if GROUP_SIGNALS_BY_SECTOR:
        grouped = defaultdict(list)
        for s in signals:
            group_key = "ETF" if s["ticker"] in EXTRA_TICKERS else s["sector"]
            grouped[group_key].append(s)

        sorted_groups = sorted(
            grouped.items(),
            key=lambda kv: (len(kv[1]), max((x.get("score") or 0.0) for x in kv[1])),
            reverse=True,
        )

        for sec, items in sorted_groups:
            sort_signals_inplace(items, is_buy=is_buy)
            header = f"### ▸ {sec}（{len(items)}）"
            cont_header = f"### ▸ {sec}（續）"
            cards = [format_stock_card(s, is_buy=is_buy, include_sector=False) for s in items]

            first_pair = f"{header}\n{cards[0]}"
            sep_len = 2 if blocks else 0
            if blocks and length + sep_len + len(first_pair) > max_chars:
                pages.append("\n\n".join(blocks))
                blocks, length = [], 0

            blocks.append(first_pair)
            length += (2 if len(blocks) > 1 else 0) + len(first_pair)

            for card in cards[1:]:
                if length + 2 + len(card) > max_chars:
                    pages.append("\n\n".join(blocks))
                    cont_block = f"{cont_header}\n{card}"
                    blocks = [cont_block]
                    length = len(cont_block)
                else:
                    blocks.append(card)
                    length += 2 + len(card)

        if blocks:
            pages.append("\n\n".join(blocks))
        footer_hint = f"按板塊分組（{sort_hint}）｜ {legend}"
    else:
        sorted_sigs = list(signals)
        sort_signals_inplace(sorted_sigs, is_buy=is_buy)
        for s in sorted_sigs:
            card = format_stock_card(s, is_buy=is_buy, include_sector=True)
            sep_len = 2 if blocks else 0
            if blocks and length + sep_len + len(card) > max_chars:
                pages.append("\n\n".join(blocks))
                blocks, length = [card], len(card)
            else:
                blocks.append(card)
                length += sep_len + len(card)

        if blocks:
            pages.append("\n\n".join(blocks))
        footer_hint = f"全局按{sort_hint} ｜ {legend}"

    embeds = []
    for idx, desc in enumerate(pages, start=1):
        suffix = f"（{idx}/{len(pages)}）" if len(pages) > 1 else ""
        embeds.append({
            "title": f"{MODE_TAG} {'▲ 今日黃金交叉' if is_buy else '▼ 今日死亡交叉'}（共 {len(signals)} 隻）{suffix}",
            "description": desc.strip(),
            "color": 0x36F5EC if is_buy else 0xE836F5,
            "footer": {"text": f"{footer_hint} ｜ {INTERVAL}"},
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })
    return embeds


def classify_market_regime(bull_pct: float, bench_above_sma50: bool | None) -> str:
    if bull_pct >= 55.0 and bench_above_sma50 is not False:
        return "🟢 Risk-On（偏多）"
    if bull_pct < 35.0 or (bull_pct < 45.0 and bench_above_sma50 is False):
        return "🔴 Risk-Off（防禦）"
    return "🟡 Neutral（震盪）"


def send_discord_report(
    results: list[dict],
    new_signals: list[dict],
    filtered_out: list[tuple[dict, list[str]]],
    latest_bar: str,
    bench_ctx: dict,
    include_summary: bool,
) -> bool:
    bull_cnt = sum(1 for r in results if r["is_bull"])
    bear_cnt = len(results) - bull_cnt
    bull_pct = bull_cnt / len(results) * 100
    bench_latest_ret = bench_ctx.get("latest_ret")
    regime_label = classify_market_regime(bull_pct, bench_ctx.get("above_sma50"))

    buys = [s for s in new_signals if s["signal"] == "BUY"]
    sells = [s for s in new_signals if s["signal"] == "SELL"]
    filtered_buys = [(r, rs) for r, rs in filtered_out if r["signal"] == "BUY"]
    filtered_sells = [(r, rs) for r, rs in filtered_out if r["signal"] == "SELL"]

    embeds: list[dict] = []

    if include_summary:
        sector_block = build_sector_breadth_block(results, new_signals)
        agg_label = "中位數" if SECTOR_RS_AGG == "median" else "平均"
        sector_title = f"### 各板塊多頭與 {RS_PERIOD_LABEL}{agg_label} RS"

        if MIN_MARKET_CAP >= 1e9:
            cap_label = f"市值 ≥ ${MIN_MARKET_CAP / 1e9:g}B"
        elif MIN_MARKET_CAP > 0:
            cap_label = f"市值 ≥ ${MIN_MARKET_CAP / 1e6:g}M"
        else:
            cap_label = "不限市值"

        universe_desc = (
            f"價 ≥ ${MIN_PRICE:g} · 日均額 ≥ ${MIN_DOLLAR_VOL_3M / 1e6:g}M · {cap_label}"
        )
        signal_filter_desc = format_active_filter_text()
        bench_line = (
            f"-# 環境：{regime_label} ｜ {RS_BENCHMARK} 近 {RS_PERIOD_LABEL}報酬 {bench_latest_ret:+.2f}%\n"
            if bench_latest_ret is not None
            else f"-# 環境：{regime_label}\n"
        )

        buy_note = f"（濾走 {len(filtered_buys)}）" if filtered_buys else ""
        sell_note = f"（濾走 {len(filtered_sells)}）" if filtered_sells else ""

        filtered_preview = ""
        if SHOW_FILTERED_IN_SUMMARY and filtered_buys:
            preview_items = [f"{r['ticker']}({'/'.join(rs)})" for r, rs in filtered_buys[:6]]
            more_txt = f" 等 {len(filtered_buys)} 隻" if len(filtered_buys) > 6 else ""
            filtered_preview = f"\n-# 已過濾金叉：{'、'.join(preview_items)}{more_txt}"

        embeds.append({
            "title": f"{MODE_TAG} 📊 美股 EMA 交叉與板塊寬度｜{latest_bar}",
            "description": (
                f"🟢 多頭 **{bull_cnt}** 隻 ({bull_pct:.1f}%) 🔴 空頭 **{bear_cnt}** 隻 ({100 - bull_pct:.1f}%)\n"
                f"⚡ 金叉 **{len(buys)}** 隻{buy_note} 死叉 **{len(sells)}** 隻{sell_note}\n"
                f"{bench_line}\n"
                f"{sector_title}\n"
                f"{sector_block}\n\n"
                f"-# 池子：{universe_desc}\n"
                f"-# 過濾：{signal_filter_desc}"
                f"{filtered_preview}"
            ),
            "color": 0x1393AD if bull_cnt >= bear_cnt else 0x72219E,
            "footer": {"text": f"已掃描 {len(results)} 隻美股（含 ETF）｜ 週期：{INTERVAL}"},
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })

    top_embed = build_top_picks_embed(buys, latest_bar)
    if top_embed:
        embeds.append(top_embed)

    # 1H 狙擊模式：BUY 2 行緊湊 Top 5 ＋ SELL 單行 Top 5（其餘折疊）；1D 模式保留完整板塊列表
    if SCAN_MODE == "1h":
        sell_compact = build_compact_sell_embed_1h(sells, latest_bar)
        if sell_compact:
            embeds.append(sell_compact)
    else:
        embeds.extend(build_signal_list_embeds(buys, is_buy=True))
        embeds.extend(build_signal_list_embeds(sells, is_buy=False))

    if not embeds:
        return False
    return post_discord(DISCORD_WEBHOOK_URLS, embeds, username=f"EMA Cross Bot {MODE_TAG}")


def main() -> None:
    if ERROR_MARKER.exists():
        ERROR_MARKER.unlink()

    print(
        f"啟動美股 EMA 交叉掃描：SCAN_MODE={SCAN_MODE} "
        f"(INTERVAL={INTERVAL}, PERIOD={PERIOD}, MAX_TICKERS={MAX_TICKERS}, "
        f"ENABLE_CSV_LOG={ENABLE_CSV_LOG}, FORCE_SEND={FORCE_SEND})"
    )
    state = load_state()
    tickers, sector_map, screen_errors = screen_us_universe_with_sectors()
    if len(tickers) > len(EXTRA_TICKERS):
        state["universe_cache"] = {
            "tickers": tickers,
            "sector_map": sector_map,
            "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        }
    else:
        cached_u = state.get("universe_cache") or {}
        if len(cached_u.get("tickers") or []) <= len(EXTRA_TICKERS) and SCAN_MODE == "1h":
            cached_u = load_1d_universe_cache_readonly()
        cached_tickers = cached_u.get("tickers") or []
        if len(cached_tickers) > len(EXTRA_TICKERS):
            # 若 1H 複用 1D 快取（1500隻），截取 ETF + 前 MAX_TICKERS 隻保持盤中速度
            extra_keys = [t for t in cached_tickers if t in EXTRA_TICKERS]
            eq_keys = [t for t in cached_tickers if t not in EXTRA_TICKERS][:MAX_TICKERS]
            tickers = extra_keys + eq_keys
            sector_map = dict(cached_u.get("sector_map") or {})
            updated_at = cached_u.get("updated_at", "未知日期")
            msg = f"Yahoo 板塊預篩暫時異常，已自動啟用快取股票池（{updated_at}，共 {len(tickers)} 隻）照常掃描"
            print(f"{MODE_TAG} [WARN] {msg}", file=sys.stderr)
            screen_errors = [f"**股票池備援**：{msg}"]
        else:
            raise RuntimeError("11 大板塊預篩均未搵到符合條件嘅美股，且無可用快取股票池，請檢查 Yahoo 連線狀態。")

    data_map, ticker_errors = fetch_batch_with_fallback(tickers, period=PERIOD, interval=INTERVAL)
    all_errors = [*screen_errors, *ticker_errors]

    # 計算 SPY 短/長週期報酬、大盤量比與 SMA50 環境（零額外請求）
    bench_ctx = build_benchmark_context(data_map, period=PERIOD, interval=INTERVAL)

    # 第一階段：先掃晒全場個股，儲齊 11 大板塊數據
    results = []
    for ticker in tickers:
        df = data_map.get(ticker)
        if df is None:
            continue

        sector = sector_map.get(ticker, "其他")
        res, err = analyze_dataframe(ticker, sector, df, bench_ctx)
        if err:
            all_errors.append(err)
            continue

        results.append(res)

    if not results:
        raise RuntimeError("所有美股均無法獲取數據：\n" + "\n".join(all_errors[:10]))

    # 用全市場橫截面中位數 vol_ratio 正規化相對量比（免疫 SPY 單日異常爆量或 Yahoo 數據毛刺）
    mkt_vrs = [
        float(r["vol_ratio"])
        for r in results
        if r.get("vol_ratio") is not None and r["vol_ratio"] > 0 and r["ticker"] not in EXTRA_TICKERS
    ]
    if len(mkt_vrs) >= 20:
        mkt_med_vr = float(np.clip(np.median(mkt_vrs), 0.4, 2.5))
        print(f"{MODE_TAG} 全市場中位數原始量比：{float(np.median(mkt_vrs)):.2f}x（正規化基準 {mkt_med_vr:.2f}x）")
        for r in results:
            if r.get("vol_ratio") is not None and r["vol_ratio"] > 0:
                r["rel_vol"] = r["vol_ratio"] / mkt_med_vr
            if r["signal"] == "BUY":
                r["setup_type"], r["score"] = classify_and_score_signal(r)

    # 計算 11 大板塊多頭佔比與中位數 RS
    sector_metrics = compute_sector_metrics(results)

    # 第二階段：套用防重複、防假金叉、防追高與強勢板塊過濾
    passed_buys = []
    passed_sells = []
    filtered_out: list[tuple[dict, list[str]]] = []

    for res in results:
        if not res["signal"]:
            continue

        ticker = res["ticker"]
        sig_token = f"{res['bar_time']}|{res['signal']}"
        if (not FORCE_SEND) and state["signals"].get(ticker) == sig_token:
            continue

        passed, reasons = check_signal_filters(res, sector_metrics)
        if not passed:
            filtered_out.append((res, reasons))
            print(f"[{ticker}] {res['signal']} 已被過濾：{'、'.join(reasons)}")
            continue

        if res["signal"] == "BUY":
            passed_buys.append(res)
        else:
            passed_sells.append(res)

    # 1H 狙擊模式：按防追高評分嚴格截取 Top N，避免盤中雜訊過載
    sort_signals_inplace(passed_buys, is_buy=True)
    if MAX_BUY_SIGNALS_PER_RUN is not None and len(passed_buys) > MAX_BUY_SIGNALS_PER_RUN:
        overflow_buys = passed_buys[MAX_BUY_SIGNALS_PER_RUN:]
        passed_buys = passed_buys[:MAX_BUY_SIGNALS_PER_RUN]
        for ov in overflow_buys:
            filtered_out.append((ov, [f"超出Top{MAX_BUY_SIGNALS_PER_RUN}({ov.get('score', 0):.0f}分)"]))

    new_signals = passed_buys + passed_sells

    enrich_signals_with_fundamentals(new_signals, state["industry_cache"], state["fundamental_cache"])

    latest_bar = max(r["bar_time"] for r in results)
    latest_date = latest_bar[:10]
    need_summary = FORCE_SEND or (SEND_DAILY_BREADTH and (latest_date != state["last_summary_date"]))

    if new_signals or need_summary:
        sent_ok = send_discord_report(
            results,
            new_signals,
            filtered_out,
            latest_bar,
            bench_ctx,
            include_summary=need_summary,
        )
        if sent_ok:
            for s in new_signals:
                state["signals"][s["ticker"]] = f"{s['bar_time']}|{s['signal']}"
            if need_summary:
                state["last_summary_date"] = latest_date
            save_state(state)
    else:
        print(f"{MODE_TAG} 最新 K 線 {latest_bar} 未有新訊號，且今日總覽已推送，無需重複通知。")

    # 僅於啟用 CSV 留底嘅模式（1D）下寫入回測與對照組紀錄
    if ENABLE_CSV_LOG and DISCORD_WEBHOOK_URL and (new_signals or filtered_out):
        logged_cnt = append_signals_to_csv(
            new_signals,
            filtered_out,
            bench_ctx.get("latest_ret"),
            sector_metrics,
            state["industry_cache"],
        )
        print(
            f"{MODE_TAG} 留底完成（掃描 {len(results)} 隻，達標訊號 {len(new_signals)} 隻，"
            f"寫入 CSV {logged_cnt} 筆，過濾 {len(filtered_out)} 隻，警告 {len(all_errors)} 項）。"
        )
    elif (not ENABLE_CSV_LOG) and (new_signals or need_summary):
        print(
            f"{MODE_TAG} 推播完成（掃描 {len(results)} 隻，達標訊號 {len(new_signals)} 隻，"
            f"已停用 CSV 留底，過濾 {len(filtered_out)} 隻，警告 {len(all_errors)} 項）。"
        )

    if all_errors:
        send_partial_error_alert(all_errors)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        tb_text = traceback.format_exc()
        print(tb_text, file=sys.stderr)
        if send_fatal_error_alert(exc, tb_text):
            ERROR_MARKER.write_text("1", encoding="utf-8")
        sys.exit(1)
