import csv
import json
import os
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
    RS_PERIOD_LABEL = "5 日"
    STRONG_RS_THRESHOLD = 3.0         # 1 週跑贏 SPY 達 +3.0% 加 💪
    SKIP_FORMING_BAR = True           # 盤中跳過未收完 K 線；收市後自動讀最後一支
    BUY_MAX_PCT_CHG: float | None = 4.0   # 單小時升幅上限 4%
else:
    INTERVAL = "1d"
    PERIOD = "1y"                     # 約 252 支日線
    HIGH_LOOKBACK_BARS = 252          # 52 週高位
    HIGH_LABEL = "52W高"
    RS_LOOKBACK_BARS = 20             # 過去 20 個交易日相對 SPY 強弱
    RS_PERIOD_LABEL = "20 日"
    STRONG_RS_THRESHOLD = 5.0         # 20 日跑贏 SPY 達 +5.0% 加 💪
    SKIP_FORMING_BAR = False          # 收市後直接檢查最新日線
    BUY_MAX_PCT_CHG: float | None = 8.0   # 單日升幅上限 8%

# ================= 預篩與板塊設定（純美股）=================
# 1. Yahoo 伺服器端預篩條件
MIN_PRICE = 10.0                  # 股價下限（美元）
MIN_AVG_VOL_3M = 1_000_000        # 3 個月日均成交量下限（股）
MIN_MARKET_CAP = 2_000_000_000    # 市值下限（20 億美元；不限市值可設 0）
US_EXCHANGES = ["NMS", "NYQ", "ASE", "NGM", "NCM"]
MAX_TICKERS = 600                 # 全局按日均成交量取最活躍嘅前 N 隻
MAX_PER_SECTOR = 250              # 每個板塊最多拉取隻數（250 = 每板塊只發 1 次請求）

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

# 3. 額外必掃 ETF（分組模式下自動統一歸入「ETF」分組）
EXTRA_TICKERS = {
    "SPY": "大盤 ETF",
    "QQQ": "納指 ETF",
    "IWM": "小盤 ETF",
    "SMH": "半導體 ETF",
}

# 4. RS 基準、板塊統計與手機排版設定
RS_BENCHMARK = "SPY"              # 相對強弱基準代號
SECTOR_RS_AGG = "median"          # "median" = 中位數（防單隻妖股拉偏）；"mean" = 簡單平均
SORT_SECTORS_BY = "bull_pct"      # "bull_pct" = 按多頭佔比排；"rs" = 按板塊 RS 由強至弱排
SECTOR_SHOW_COUNTS = False        # False = 單行一屏睇晒（手機防折行）；True = 雙行顯示精確家數

SEND_DAILY_BREADTH = True         # 每日推送一次市場＋板塊寬度總覽
GROUP_SIGNALS_BY_SECTOR = True    # True = 按板塊分組（合併 ETF ＋ 防斷頭）；False = 全局排序
SORT_SIGNALS_BY = "vol_ratio"     # 排序依據："vol_ratio" (量比優先) 或 "rs" (RS 強弱優先)

CHART_LINK_PROVIDER = "futunn"    # 圖表超連結："futunn" | "tradingview" | "yahoo" | "none"
MAX_INDUSTRY_CHARS = 24           # 英文細分行業上限字元，防止長行業名喺手機折行
HIGH_VOL_THRESHOLD = 1.5          # 成交量達 20 期均量 1.5x 或以上加 🔥 標記
NEAR_HIGH_PCT = -5.0              # 距離高位 5% 以內（>= -5.0%）加 🏔️ 標記

# 5. 其餘可選訊號過濾開關（設 None 代表關閉；填數字即啟用）
BUY_MIN_PCT_CHG: float | None = None        # 金叉：升幅下限 %（例：設 0.0 濾走跌市金叉）
BUY_MIN_DIST_HIGH_PCT: float | None = None  # 金叉：距高位下限 %（例：設 -15.0 只推近頂 15% 內）
BUY_MIN_VOL_RATIO: float | None = None      # 金叉：20 期均量倍數下限（1H 模式建議保持 None）
BUY_MIN_PREV_STREAK: int | None = None      # 金叉：前段空頭最少持續期數（例：設 5 濾走短線震盪）
BUY_MIN_RS_20D: float | None = None         # 金叉：相對 SPY 超額報酬下限 %（例：設 0.0 只推跑贏大市）

SELL_MIN_VOL_RATIO: float | None = None     # 死叉：預設不過濾，避免漏報離場訊號
SHOW_FILTERED_IN_SUMMARY = True             # True = 喺總覽卡片底部簡要列出被過濾嘅金叉代號

# 6. 細分行業按需補查保護參數
MAX_INDUSTRY_LOOKUPS = 40
INDUSTRY_LOOKUP_SLEEP_SEC = 0.35

# 7. 批量下載與容錯參數
BATCH_SIZE = 50
BATCH_SLEEP_SEC = 1.5
FETCH_RETRIES = 3
RETRY_BASE_DELAY = 2
MAX_FALLBACK_TICKERS = 25
MIN_REQUIRED_BARS = max(30, RS_LOOKBACK_BARS + 5)

# 8. 獨立狀態檔、回測日誌與 Webhook 設定（1d 與 1h 完全隔離）
STATE_FILE = Path(f"sent_state_{SCAN_MODE}.json")
LOG_FILE = Path(f"signals_log_{SCAN_MODE}.csv")
ERROR_MARKER = Path(f".error_alerted_{SCAN_MODE}")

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
]

if SCAN_MODE == "1h":
    DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL_1H") or os.getenv("DISCORD_WEBHOOK_URL", "")
else:
    DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL", "")

DISCORD_ERROR_WEBHOOK_URL = os.getenv("DISCORD_ERROR_WEBHOOK_URL") or DISCORD_WEBHOOK_URL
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


def post_discord(webhook_url: str, embeds: list[dict], username: str = "EMA Cross Bot") -> bool:
    """發送 Discord Webhook，同時受單次最多 10 張卡及 5,500 字元上限保護"""
    if not webhook_url:
        print(f"{MODE_TAG} 未設定 Discord Webhook，改為終端機預覽：")
        for e in embeds:
            print(f"- {e.get('title')}")
        return False

    batch: list[dict] = []
    batch_chars = 0

    def flush_batch() -> None:
        nonlocal batch, batch_chars
        if not batch:
            return
        resp = requests.post(
            webhook_url,
            json={"username": username, "embeds": batch},
            timeout=15,
        )
        resp.raise_for_status()
        batch = []
        batch_chars = 0

    for embed in embeds:
        e_chars = calc_embed_chars(embed)
        if batch and (len(batch) >= 10 or batch_chars + e_chars > 5500):
            flush_batch()
            time.sleep(0.5)
        batch.append(embed)
        batch_chars += e_chars

    flush_batch()
    return True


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
        post_discord(DISCORD_ERROR_WEBHOOK_URL, [embed], username=f"EMA Cross Bot {MODE_TAG} [Alert]")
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
        return post_discord(DISCORD_ERROR_WEBHOOK_URL, [embed], username=f"EMA Cross Bot {MODE_TAG} [Error]")
    except Exception as e:
        print(f"無法發送致命錯誤警報至 Discord：{e}", file=sys.stderr)
        return False


def screen_us_universe_with_sectors() -> tuple[list[str], dict[str, str], list[str]]:
    """分 11 個官方板塊用 yf.screen() 預篩，免逐隻查 info 即可取得板塊標籤"""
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

        try:
            while fetched_in_sector < MAX_PER_SECTOR:
                req_size = min(page_size, MAX_PER_SECTOR - fetched_in_sector)
                resp = yf.screen(
                    query,
                    offset=offset,
                    size=req_size,
                    sortField="avgdailyvol3m",
                    sortAsc=False,
                )
                quotes = resp.get("quotes") or []
                total = resp.get("total", 0)
                if not quotes:
                    break

                for q in quotes:
                    sym = q.get("symbol")
                    if not sym or "^" in sym or "=" in sym:
                        continue
                    avg_vol = float(q.get("averageDailyVolume3Month") or 0)
                    if sym not in candidates or avg_vol > candidates[sym][0]:
                        candidates[sym] = (avg_vol, sector_zh)
                    fetched_in_sector += 1

                offset += len(quotes)
                if offset >= total or len(quotes) < req_size:
                    break
                time.sleep(0.3)

            print(f"{MODE_TAG} 板塊 [{sector_zh}] 預篩完成：{fetched_in_sector} 隻")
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
        f"{MODE_TAG} 預篩完成：共 {len(candidates)} 隻符合條件，"
        f"按日均成交量取前 {len(top_equities)} 隻（連 ETF 共 {len(tickers)} 隻）。"
    )
    return tickers, sector_map, screen_errors


def normalize_ohlcv_df(df: pd.DataFrame | None) -> pd.DataFrame | None:
    """清理單隻股票 DataFrame，剔除批量對齊產生嘅 NaN 行"""
    if df is None or df.empty or "Close" not in df.columns:
        return None
    sub = df.copy()
    for col in ("Close", "High", "Volume"):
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
                period
