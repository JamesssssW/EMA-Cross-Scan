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
    MAX_TICKERS = 1000                # 1H 每小時跑一次，設 1,000 隻平衡速度同額度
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

CHART_LINK_PROVIDER = "tradingview"  # "tradingview" (/symbols/ 喚醒 App) | "futunn" | "yahoo" | "none"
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
