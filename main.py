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
    RS_PERIOD_LABEL = "5 日"
    STRONG_RS_THRESHOLD = 3.0         # 1 週跑贏 SPY 達 +3.0% 加 💪
    SKIP_FORMING_BAR = True           # 盤中跳過未收完 K 線；收市後自動讀最後一支
    BUY_MAX_PCT_CHG: float | None = 4.0   # 單小時升幅上限 4%
    MAX_TICKERS = 1000                # 1H 每小時跑一次，設 1,000 隻平衡速度同額度
    ENABLE_CSV_LOG = False            # 1H 模式只推播，唔寫入 signals_log_1h.csv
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
    MAX_TICKERS = 1500                # 1D 每日收市跑一次，擴大至 1,500 隻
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
SORT_SIGNALS_BY = "vol_ratio"     # 排序依據："vol_ratio" (量比優先) 或 "rs" (RS 強弱優先)

CHART_LINK_PROVIDER = "futunn"  # "tradingview" (/symbols/ 喚醒 App) | "futunn" | "yahoo" | "none"
MAX_INDUSTRY_CHARS = 24              # 英文細分行業上限字元，防止長行業名喺手機折行
HIGH_VOL_THRESHOLD = 1.5             # 成交量達 20 期均量 1.5x 或以上加 🔥 標記
NEAR_HIGH_PCT = -5.0                 # 距離高位 5% 以內（>= -5.0%）加 🏔️ 標記

# 5. 可選訊號過濾開關（設 None 代表關閉；填數字即啟用）
BUY_MIN_PCT_CHG: float | None = None        # 金叉：升幅下限 %（例：設 0.0 濾走跌市金叉）
BUY_MIN_DIST_HIGH_PCT: float | None = None  # 金叉：距高位下限 %（例：設 -15.0 只推近頂 15% 內）
BUY_MIN_VOL_RATIO: float | None = None      # 金叉：20 期均量倍數下限（1H 模式建議保持 None）
BUY_MIN_PREV_STREAK: int | None = None      # 金叉：前段空頭最少持續期數（例：設 5 濾走短線震盪）
BUY_MIN_RS_20D: float | None = None         # 金叉：相對 SPY 超額報酬下限 %（例：設 0.0 只推跑贏大市）

# 強勢板塊金叉過濾（只套用於個股金叉；16 隻 ETF 自動豁免，死叉亦不受影響）
BUY_REQUIRE_STRONG_SECTOR = True            # True = 啟用強勢板塊過濾；False = 關閉
BUY_SECTOR_MIN_BULL_PCT: float = 50.0       # 所屬板塊多頭佔比需高於 50%
BUY_SECTOR_MIN_RS: float = 0.0              # 所屬板塊中位數 RS 需高於 0%
BUY_SECTOR_LOGIC = "or"                     # "or" = 滿足其一即可；"and" = 兩項同時達標

SELL_MIN_VOL_RATIO: float | None = None     # 死叉：預設不過濾，避免漏報離場訊號
SHOW_FILTERED_IN_SUMMARY = True             # True = 喺總覽卡片底部簡要列出被過濾嘅金叉代號

# 6. 細分行業按需補查保護參數（已隨池子擴容調高）
MAX_INDUSTRY_LOOKUPS = 80
INDUSTRY_LOOKUP_SLEEP_SEC = 0.35

# 7. 批量下載與容錯參數
BATCH_SIZE = 50
BATCH_SLEEP_SEC = 1.5
FETCH_RETRIES = 3
RETRY_BASE_DELAY = 2
MAX_FALLBACK_TICKERS = 40
MIN_REQUIRED_BARS = max(30, RS_LOOKBACK_BARS + 5)

# 8. 獨立狀態檔、回測日誌與 Webhook 設定（1d 與 1h 完全隔離）
STATE_FILE = Path(f"sent_state_{SCAN_MODE}.json")
LOG_FILE = Path(f"signals_log_{SCAN_MODE}.csv")
ERROR_MARKER = Path(f".error_alerted_{SCAN_MODE}")

# CSV 留底被過濾訊號範圍："sector_only" (對照回測推薦) | "all" | "none"
CSV_LOG_FILTERED_SIGNALS = "sector_only"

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
                resp = yf.screen(
                    query,
                    offset=offset,
                    size=req_size,
                    sortField="intradaymarketcap",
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


def build_benchmark_returns(
    data_map: dict[str, pd.DataFrame],
    period: str,
    interval: str,
) -> tuple[dict[str, float], float | None]:
    """複用批量下載嘅 SPY 數據計 RS 報酬基準（零額外請求）；若缺失則自動單獨補抓"""
    bench_df = data_map.get(RS_BENCHMARK)
    if bench_df is None:
        try:
            bench_df = fetch_single_with_retry(RS_BENCHMARK, period=period, interval=interval)
        except Exception as e:
            print(f"[WARN] 無法取得基準 {RS_BENCHMARK} 數據，今輪略過 RS 計算：{e}", file=sys.stderr)
            return {}, None

    bench_close = pd.to_numeric(bench_df["Close"], errors="coerce")
    bench_ret = bench_close.pct_change(RS_LOOKBACK_BARS) * 100
    fmt = "%Y-%m-%d %H:%M" if interval != "1d" else "%Y-%m-%d"

    ret_map = {
        idx.strftime(fmt): float(val)
        for idx, val in bench_ret.items()
        if pd.notna(val)
    }

    target_idx = get_closed_bar_index(bench_df)
    latest_ret = (
        float(bench_ret.iloc[target_idx])
        if len(bench_ret) >= abs(target_idx) and pd.notna(bench_ret.iloc[target_idx])
        else None
    )
    return ret_map, latest_ret


def enrich_signals_with_industry(
    signals: list[dict],
    industry_cache: dict[str, str],
) -> None:
    """只針對達標新訊號按需補查細分行業，優先讀本地快取，失敗靜默略過"""
    if not signals:
        return

    api_lookups = 0
    for s in signals:
        ticker = s["ticker"]
        if ticker in EXTRA_TICKERS:
            s["industry"] = ""
            continue

        cached = industry_cache.get(ticker)
        if cached:
            s["industry"] = cached
            continue

        if api_lookups >= MAX_INDUSTRY_LOOKUPS:
            s["industry"] = ""
            continue

        try:
            info = yf.Ticker(ticker).info or {}
            ind = (info.get("industry") or info.get("industryDisp") or "").strip()
            s["industry"] = ind
            if ind:
                industry_cache[ticker] = ind
            api_lookups += 1
        except Exception as e:
            print(f"[{ticker}] 補查細分行業失敗（已略過）：{e}")
            s["industry"] = ""
            api_lookups += 1

        time.sleep(INDUSTRY_LOOKUP_SLEEP_SEC)

    if api_lookups:
        print(f"{MODE_TAG} 細分行業按需補查完成：今次新查詢 {api_lookups} 隻（其餘命中快取或為 ETF）。")


def load_state() -> dict:
    if not STATE_FILE.exists():
        return {"signals": {}, "last_summary_date": "", "industry_cache": {}}
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return {
            "signals": data.get("signals", {}),
            "last_summary_date": data.get("last_summary_date", ""),
            "industry_cache": data.get("industry_cache", {}),
        }
    except (json.JSONDecodeError, OSError):
        return {"signals": {}, "last_summary_date": "", "industry_cache": {}}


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
            is_sector_only = (
                res["signal"] == "BUY"
                and len(reasons) == 1
                and reasons[0].startswith("弱板塊(")
            )
            if CSV_LOG_FILTERED_SIGNALS == "sector_only" and not is_sector_only:
                continue

            status = "FILTERED_SECTOR_ONLY" if is_sector_only else "FILTERED_OTHER"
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

    # 5/8/13/21 複合 EMA -> EMA(2) 與 20 MA（與富途牛牛遞歸演算法對齊）
    var1 = c.ewm(span=5, adjust=False).mean()
    var2 = c.ewm(span=8, adjust=False).mean()
    var3 = c.ewm(span=13, adjust=False).mean()
    var4 = c.ewm(span=21, adjust=False).mean()
    var5 = (var1 + var2 + var3 + var4) / 4

    df["AVG_EMA"] = var5.ewm(span=2, adjust=False).mean()
    df["BOUND"] = c.rolling(window=20).mean()
    df["PCT_CHG"] = c.pct_change() * 100
    df["RET_RS"] = c.pct_change(RS_LOOKBACK_BARS) * 100

    # 距離 52W / 3M 高位百分比（與收市價取較大值消除前復權微誤差）
    if "High" in df.columns:
        raw_high = pd.to_numeric(df["High"], errors="coerce")
        effective_high = pd.concat([raw_high, c], axis=1).max(axis=1)
    else:
        effective_high = c

    rolling_high = effective_high.rolling(window=HIGH_LOOKBACK_BARS, min_periods=20).max()
    df["DIST_HIGH_PCT"] = np.where(rolling_high > 0, (c - rolling_high) / rolling_high * 100, np.nan)

    # 當期成交量相對於 20 期均量倍數
    if "Volume" in df.columns:
        vol = pd.to_numeric(df["Volume"], errors="coerce")
        vol_ma20 = vol.rolling(window=20).mean()
        df["VOL_RATIO"] = np.where(vol_ma20 > 0, vol / vol_ma20, np.nan)
    else:
        df["VOL_RATIO"] = np.nan

    # 多空方向與連續持續期數
    raw_trend = np.where(
        df["AVG_EMA"] > df["BOUND"], 1,
        np.where(df["AVG_EMA"] < df["BOUND"], -1, np.nan)
    )
    df["TREND"] = pd.Series(raw_trend, index=df.index).where(df["BOUND"].notna()).ffill()

    trend_group = (df["TREND"] != df["TREND"].shift()).cumsum()
    df["STREAK"] = df.groupby(trend_group).cumcount() + 1
    return df


def analyze_dataframe(
    ticker: str,
    sector: str,
    df: pd.DataFrame,
    bench_ret_map: dict[str, float],
    bench_latest_ret: float | None,
) -> tuple[dict | None, str | None]:
    df = calc_indicators(df)
    curr_idx = get_closed_bar_index(df)
    curr, prev = df.iloc[curr_idx], df.iloc[curr_idx - 1]

    if pd.isna(curr["BOUND"]) or pd.isna(prev["BOUND"]) or pd.isna(curr["TREND"]):
        return None, f"**{ticker}**：指標數值為空（NaN）"

    bar_time = curr.name.strftime("%Y-%m-%d %H:%M") if INTERVAL != "1d" else curr.name.strftime("%Y-%m-%d")

    stock_ret = float(curr["RET_RS"]) if pd.notna(curr["RET_RS"]) else None
    bench_ret = bench_ret_map.get(bar_time, bench_latest_ret)
    rs_val = (
        stock_ret - bench_ret
        if (stock_ret is not None and bench_ret is not None)
        else None
    )

    buy_sig = (prev["AVG_EMA"] <= prev["BOUND"]) and (curr["AVG_EMA"] > curr["BOUND"])
    sell_sig = (prev["AVG_EMA"] >= prev["BOUND"]) and (curr["AVG_EMA"] < curr["BOUND"])

    return {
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
        "vol_ratio": float(curr["VOL_RATIO"]) if pd.notna(curr["VOL_RATIO"]) else None,
        "ret_20d": stock_ret,
        "rs_20d": rs_val,
    }, None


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
        if BUY_MAX_PCT_CHG is not None:
            if res["pct_chg"] is None or res["pct_chg"] > BUY_MAX_PCT_CHG:
                chg_txt = "N/A" if res["pct_chg"] is None else f"{res['pct_chg']:+.1f}%"
                reasons.append(f"升幅 {chg_txt}")

        if BUY_MIN_PCT_CHG is not None:
            if res["pct_chg"] is None or res["pct_chg"] < BUY_MIN_PCT_CHG:
                chg_txt = "N/A" if res["pct_chg"] is None else f"{res['pct_chg']:+.1f}%"
                reasons.append(f"升幅不足 {chg_txt}")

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
    if BUY_MAX_PCT_CHG is not None:
        buy_rules.append(f"升幅 ≤ {BUY_MAX_PCT_CHG:g}%")
    if BUY_MIN_PCT_CHG is not None:
        buy_rules.append(f"升幅 ≥ {BUY_MIN_PCT_CHG:g}%")
    if BUY_MIN_DIST_HIGH_PCT is not None:
        buy_rules.append(f"距{HIGH_LABEL} ≥ {BUY_MIN_DIST_HIGH_PCT:g}%")
    if BUY_MIN_VOL_RATIO is not None and BUY_MIN_VOL_RATIO > 0:
        buy_rules.append(f"量比 ≥ {BUY_MIN_VOL_RATIO:g}x")
    if BUY_MIN_PREV_STREAK is not None and BUY_MIN_PREV_STREAK > 0:
        buy_rules.append(f"前段空頭 ≥ {BUY_MIN_PREV_STREAK}{unit}")
    if BUY_MIN_RS_20D is not None:
        buy_rules.append(f"RS ≥ {BUY_MIN_RS_20D:+g}%")
    if BUY_REQUIRE_STRONG_SECTOR:
        join_word = "且" if BUY_SECTOR_LOGIC == "and" else "或"
        buy_rules.append(
            f"板塊多頭 > {BUY_SECTOR_MIN_BULL_PCT:g}% {join_word} RS > {BUY_SECTOR_MIN_RS:+g}%"
        )

    parts = []
    if buy_rules:
        parts.append("金叉過濾：" + "、".join(buy_rules))
    if SELL_MIN_VOL_RATIO is not None and SELL_MIN_VOL_RATIO > 0:
        parts.append(f"死叉過濾：量比 ≥ {SELL_MIN_VOL_RATIO:g}x")
    return " ｜ ".join(parts) if parts else "無額外訊號過濾"


def sort_signals_inplace(items: list[dict], is_buy: bool) -> None:
    if SORT_SIGNALS_BY == "rs":
        if is_buy:
            items.sort(
                key=lambda x: (x["rs_20d"] if x["rs_20d"] is not None else -9999.0, x["vol_ratio"] or 0.0),
                reverse=True,
            )
        else:
            items.sort(
                key=lambda x: (x["rs_20d"] if x["rs_20d"] is not None else 9999.0, -(x["vol_ratio"] or 0.0)),
            )
    else:
        items.sort(
            key=lambda x: (x["vol_ratio"] or 0.0, x["rs_20d"] if x["rs_20d"] is not None else -9999.0),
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
    Line 1: [代號超連結]  股價  升跌幅
    Line 2: 細字副標題（細分行業 · 終結 N 期前段趨勢）
    Line 3: 高位回撤 · 20期量比 · RS
    """
    unit = "日" if INTERVAL == "1d" else "支"
    prev_label = "空頭" if is_buy else "多頭"

    line1 = f"{format_ticker_link(s['ticker'])} {format_price_chg(s['close'], s['pct_chg'])}"

    meta_parts = []
    if include_sector:
        sec_label = "ETF" if s["ticker"] in EXTRA_TICKERS else s["sector"]
        meta_parts.append(sec_label)

    sub_label = EXTRA_TICKERS[s["ticker"]] if s["ticker"] in EXTRA_TICKERS else s.get("industry", "")
    if sub_label:
        meta_parts.append(truncate_text(sub_label))

    meta_parts.append(f"終結 {s['prev_streak']} {unit}{prev_label}")
    line2 = f"-# {' · '.join(meta_parts)}"

    line3 = (
        f"{format_high_tag(s['dist_high_pct'])} · "
        f"{format_vol_tag(s['vol_ratio'])} · "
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


def build_signal_list_embeds(signals: list[dict], is_buy: bool) -> list[dict]:
    if not signals:
        return []

    sort_hint = (
        ("RS 強至弱" if is_buy else "RS 弱至強")
        if SORT_SIGNALS_BY == "rs"
        else "量比高至低"
    )
    legend = (
        f"🏔️ 距{HIGH_LABEL} {abs(NEAR_HIGH_PCT):.0f}% 內 · "
        f"🔥 ≥ {HIGH_VOL_THRESHOLD:.1f}x 量 · "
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
            key=lambda kv: (len(kv[1]), max((x["vol_ratio"] or 0.0) for x in kv[1])),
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


def send_discord_report(
    results: list[dict],
    new_signals: list[dict],
    filtered_out: list[tuple[dict, list[str]]],
    latest_bar: str,
    bench_latest_ret: float | None,
    include_summary: bool,
) -> bool:
    bull_cnt = sum(1 for r in results if r["is_bull"])
    bear_cnt = len(results) - bull_cnt
    bull_pct = bull_cnt / len(results) * 100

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
            f"-# 基準：{RS_BENCHMARK} 近 {RS_PERIOD_LABEL}報酬 {bench_latest_ret:+.2f}%\n"
            if bench_latest_ret is not None
            else ""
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
    if len(tickers) <= len(EXTRA_TICKERS):
        raise RuntimeError("11 大板塊預篩均未搵到符合條件嘅美股，請檢查篩選門檻或 Yahoo 連線狀態。")

    data_map, ticker_errors = fetch_batch_with_fallback(tickers, period=PERIOD, interval=INTERVAL)
    all_errors = [*screen_errors, *ticker_errors]

    # 計算 SPY 報酬基準（零額外請求）
    bench_ret_map, bench_latest_ret = build_benchmark_returns(data_map, period=PERIOD, interval=INTERVAL)

    # 第一階段：先掃晒全場個股，儲齊 11 大板塊數據
    results = []
    for ticker in tickers:
        df = data_map.get(ticker)
        if df is None:
            continue

        sector = sector_map.get(ticker, "其他")
        res, err = analyze_dataframe(ticker, sector, df, bench_ret_map, bench_latest_ret)
        if err:
            all_errors.append(err)
            continue

        results.append(res)

    if not results:
        raise RuntimeError("所有美股均無法獲取數據：\n" + "\n".join(all_errors[:10]))

    # 計算 11 大板塊多頭佔比與中位數 RS
    sector_metrics = compute_sector_metrics(results)

    # 第二階段：套用防重複同所有過濾開關（包含強勢板塊條件）
    new_signals = []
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

        new_signals.append(res)

    enrich_signals_with_industry(new_signals, state["industry_cache"])

    latest_bar = max(r["bar_time"] for r in results)
    latest_date = latest_bar[:10]
    need_summary = FORCE_SEND or (SEND_DAILY_BREADTH and (latest_date != state["last_summary_date"]))

    if new_signals or need_summary:
        sent_ok = send_discord_report(
            results,
            new_signals,
            filtered_out,
            latest_bar,
            bench_latest_ret,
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
            bench_latest_ret,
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
