import os
import sys
import time
import traceback
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
import numpy as np
import pandas as pd
import requests
import yfinance as yf

# ================= 回測與推播設定 =================
BACKTEST_MODES = [
    m.strip().lower()
    for m in os.getenv("BACKTEST_MODES", "1d,1h").split(",")
    if m.strip().lower() in ("1d", "1h")
] or ["1d"]

# 回測窗口（日曆日）：預設統計最近 90 日紀錄；設 0 代表統計全部歷史
LOOKBACK_DAYS = int(os.getenv("BACKTEST_LOOKBACK_DAYS", "90") or "90")
HORIZONS = (5, 10, 20)            # 計算訊號後 5 / 10 / 20 個交易日表現
BATCH_SIZE = 50
BATCH_SLEEP_SEC = 1.2
ERROR_MARKER = Path(".error_alerted_backtest")

# 支援獨立回測頻道；如無設 DISCORD_WEBHOOK_URL_BACKTEST 則退回主頻道
DISCORD_WEBHOOK_URL = (
    os.getenv("DISCORD_WEBHOOK_URL_BACKTEST")
    or os.getenv("DISCORD_WEBHOOK_URL", "")
)
DISCORD_ERROR_WEBHOOK_URL = (
    os.getenv("DISCORD_ERROR_WEBHOOK_URL")
    or DISCORD_WEBHOOK_URL
)
# =================================================


def get_actions_run_url() -> str:
    server = os.getenv("GITHUB_SERVER_URL")
    repo = os.getenv("GITHUB_REPOSITORY")
    run_id = os.getenv("GITHUB_RUN_ID")
    if server and repo and run_id:
        return f"{server}/{repo}/actions/runs/{run_id}"
    return ""


def post_discord(webhook_url: str, embeds: list[dict], username: str = "EMA Backtest Bot") -> bool:
    if not webhook_url:
        print("未設定 Discord Webhook，改為終端機預覽：")
        for e in embeds:
            print(f"\n=== {e.get('title')} ===\n{e.get('description')}")
        return False

    for i in range(0, len(embeds), 10):
        resp = requests.post(
            webhook_url,
            json={"username": username, "embeds": embeds[i:i + 10]},
            timeout=15,
        )
        resp.raise_for_status()
        if i + 10 < len(embeds):
            time.sleep(0.5)
    return True


def send_fatal_error_alert(exc: Exception, tb_str: str) -> bool:
    run_url = get_actions_run_url()
    desc = f"**錯誤類型：** `{type(exc).__name__}: {exc}`\n"
    if run_url:
        desc += f"🔗 [打開 Actions 日誌]({run_url})\n"
    desc += f"\n```python\n{tb_str.strip()[-1500:]}\n```"

    embed = {
        "title": "🚨 週末回測腳本（backtest_log.py）異常中止",
        "description": desc[:4000],
        "color": 0xE74C3C,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    try:
        return post_discord(DISCORD_ERROR_WEBHOOK_URL, [embed], username="EMA Backtest Bot [Error]")
    except Exception as e:
        print(f"發送錯誤警報失敗：{e}", file=sys.stderr)
        return False


def normalize_close_series(df: pd.DataFrame | None) -> pd.Series | None:
    if df is None or df.empty or "Close" not in df.columns:
        return None
    s = df["Close"]
    if isinstance(s, pd.DataFrame):
        s = s.iloc[:, 0]
    s = pd.to_numeric(s, errors="coerce").dropna()
    if s.empty:
        return None

    idx = pd.to_datetime(s.index)
    if idx.tz is not None:
        idx = idx.tz_localize(None)
    s.index = idx.normalize()
    s = s[~s.index.duplicated(keep="last")].sort_index()
    return s


def extract_close_series(raw_df: pd.DataFrame | None, ticker: str, chunk_size: int) -> pd.Series | None:
    if raw_df is None or raw_df.empty:
        return None
    if isinstance(raw_df.columns, pd.MultiIndex):
        lvl0 = raw_df.columns.get_level_values(0)
        lvl1 = raw_df.columns.get_level_values(1)
        if ticker in lvl0:
            sub = raw_df[ticker]
        elif ticker in lvl1:
            sub = raw_df.xs(ticker, axis=1, level=1)
        else:
            return None
    elif chunk_size == 1:
        sub = raw_df
    else:
        return None
    return normalize_close_series(sub)


def fetch_daily_closes(tickers: list[str], start_date: pd.Timestamp) -> dict[str, pd.Series]:
    """批量拉取前復權日線收市價，確保拆股／派息唔會扭曲報酬計算"""
    close_map: dict[str, pd.Series] = {}
    start_str = (start_date - timedelta(days=5)).strftime("%Y-%m-%d")
    unique_tickers = sorted(set(tickers))

    for i in range(0, len(unique_tickers), BATCH_SIZE):
        chunk = unique_tickers[i:i + BATCH_SIZE]
        try:
            raw_df = yf.download(
                tickers=chunk,
                start=start_str,
                interval="1d",
                group_by="ticker",
                auto_adjust=True,
                threads=True,
                progress=False,
            )
            for t in chunk:
                s = extract_close_series(raw_df, t, len(chunk))
                if s is not None:
                    close_map[t] = s
        except Exception as e:
            print(f"[WARN] 第 {i // BATCH_SIZE + 1} 批下載失敗：{e}", file=sys.stderr)

        if i + BATCH_SIZE < len(unique_tickers):
            time.sleep(BATCH_SLEEP_SEC)

    return close_map


def calc_stats(rets: list[float]) -> dict | None:
    if not rets:
        return None
    n = len(rets)
    wins = [r for r in rets if r > 0]
    losses = [r for r in rets if r <= 0]
    win_rate = len(wins) / n * 100.0
    avg_ret = float(np.mean(rets))
    med_ret = float(np.median(rets))

    rr = None
    if wins and losses:
        avg_loss = abs(float(np.mean(losses)))
        if avg_loss > 0:
            rr = float(np.mean(wins)) / avg_loss

    return {
        "n": n,
        "win_rate": win_rate,
        "avg_ret": avg_ret,
        "med_ret": med_ret,
        "rr": rr,
    }


def fmt_stats_line(stats: dict) -> str:
    rr_txt = f"{stats['rr']:.2f}" if stats["rr"] is not None else "∞"
    return (
        f"勝率 **{stats['win_rate']:.1f}%** · "
        f"均報 **{stats['avg_ret']:+.2f}%** · "
        f"中位 {stats['med_ret']:+.2f}% · "
        f"盈虧比 {rr_txt}"
    )


def evaluate_mode(mode: str) -> dict | None:
    csv_path = Path(f"signals_log_{mode}.csv")
    if not csv_path.exists() or csv_path.stat().st_size == 0:
        print(f"[{mode.upper()}] 搵唔到 {csv_path.name} 或檔案為空，略過。")
        return None

    df = pd.read_csv(csv_path, encoding="utf-8-sig")
    if df.empty:
        return None

    # 兼容未含 filter_status 嘅舊紀錄
    if "filter_status" not in df.columns:
        df["filter_status"] = "PASSED"
    df["filter_status"] = df["filter_status"].fillna("PASSED").astype(str).str.strip()

    # 只評估黃金交叉（BUY），並針對 PASSED 與 FILTERED_SECTOR_ONLY 做 A/B 對比
    buys = df[df["signal"].astype(str).str.upper() == "BUY"].copy()
    if buys.empty:
        return None

    buys["sig_date"] = pd.to_datetime(buys["bar_time"].astype(str).str.slice(0, 10), errors="coerce")
    buys = buys.dropna(subset=["sig_date"])

    if LOOKBACK_DAYS > 0:
        cutoff = pd.Timestamp(datetime.now(timezone.utc).date() - timedelta(days=LOOKBACK_DAYS))
        buys = buys[buys["sig_date"] >= cutoff]

    buys = buys[buys["filter_status"].isin(["PASSED", "FILTERED_SECTOR_ONLY"])]
    if buys.empty:
        return None

    passed_total = int((buys["filter_status"] == "PASSED").sum())
    filtered_total = int((buys["filter_status"] == "FILTERED_SECTOR_ONLY").sum())

    tickers = buys["ticker"].dropna().astype(str).unique().tolist()
    min_date = buys["sig_date"].min()
    close_map = fetch_daily_closes(tickers, min_date)

    # 收集各持有期報酬
    group_rets: dict[str, dict[int, list[float]]] = {
        "PASSED": {h: [] for h in HORIZONS},
        "FILTERED_SECTOR_ONLY": {h: [] for h in HORIZONS},
    }
    sector_passed_10d: dict[str, list[float]] = defaultdict(list)
    sector_passed_5d: dict[str, list[float]] = defaultdict(list)

    for _, row in buys.iterrows():
        ticker = str(row["ticker"])
        status = str(row["filter_status"])
        sig_date = row["sig_date"]
        sector = str(row.get("sector", "其他") or "其他")

        series = close_map.get(ticker)
        if series is None or series.empty:
            continue

        pos = int(series.index.searchsorted(sig_date))
        if pos >= len(series):
            continue
        if (series.index[pos] - sig_date).days > 5:
            continue

        entry = float(series.iloc[pos])
        if entry <= 0:
            continue

        for h in HORIZONS:
            if pos + h < len(series):
                exit_price = float(series.iloc[pos + h])
                ret_pct = (exit_price / entry - 1.0) * 100.0
                group_rets[status][h].append(ret_pct)
                if status == "PASSED":
                    if h == 10:
                        sector_passed_10d[sector].append(ret_pct)
                    elif h == 5:
                        sector_passed_5d[sector].append(ret_pct)

    window_label = f"近 {LOOKBACK_DAYS} 日" if LOOKBACK_DAYS > 0 else "全歷史"
    date_span = f"{buys['sig_date'].min().strftime('%Y-%m-%d')} ～ {buys['sig_date'].max().strftime('%Y-%m-%d')}"

    lines = [
        f"統計範圍：**{window_label}**（{date_span}）",
        f"累積金叉：✅ 通過過濾 **{passed_total}** 筆 🚫 弱板塊對照 **{filtered_total}** 筆",
    ]

    any_matured = False
    verdict_delta: float | None = None

    for h in HORIZONS:
        p_stats = calc_stats(group_rets["PASSED"][h])
        f_stats = calc_stats(group_rets["FILTERED_SECTOR_ONLY"][h])
        if not p_stats and not f_stats:
            continue

        any_matured = True
        lines.append(f"\n### ⏱️ 訊號後 {h} 個交易日")

        if p_stats:
            lines.append(f"✅ **通過過濾**（{p_stats['n']} 筆）")
            lines.append(fmt_stats_line(p_stats))
        else:
            lines.append("✅ **通過過濾**：暫未滿期")

        if f_stats:
            lines.append(f"🚫 **弱板塊對照**（{f_stats['n']} 筆）")
            lines.append(fmt_stats_line(f_stats))
        else:
            lines.append("🚫 **弱板塊對照**：暫無滿期樣本")

        if p_stats and f_stats:
            wr_diff = p_stats["win_rate"] - f_stats["win_rate"]
            ret_diff = p_stats["avg_ret"] - f_stats["avg_ret"]
            tag = "👍 過濾有效" if (wr_diff >= 0 and ret_diff >= 0) else ("⚖️ 表現互有勝負" if (wr_diff >= 0 or ret_diff >= 0) else "⚠️ 逆勢反彈較強")
            lines.append(f"-# {tag}：勝率 {wr_diff:+.1f}% · 均報 {ret_diff:+.2f}%")
            verdict_delta = ret_diff

    if not any_matured:
        lines.append("\n⏳ **目前所有累積金叉仍未滿 5 個交易日**，下週末將自動產出首次勝率對比。")
    else:
        # 附加通過過濾訊號嘅板塊表現排行（優先用 10 日，未滿 10 日則退回 5 日）
        use_10d = any(len(v) >= 3 for v in sector_passed_10d.values())
        sec_map = sector_passed_10d if use_10d else sector_passed_5d
        sec_h = 10 if use_10d else 5
        sec_rows = []
        for sec, rets in sec_map.items():
            if len(rets) >= 3:
                st = calc_stats(rets)
                if st:
                    sec_rows.append((sec, st))

        if sec_rows:
            sec_rows.sort(key=lambda x: (x[1]["avg_ret"], x[1]["win_rate"]), reverse=True)
            lines.append(f"\n### 🏆 通過過濾板塊表現（{sec_h} 日，樣本 ≥ 3 筆）")
            for sec, st in sec_rows[:5]:
                lines.append(
                    f"• **{sec}**（{st['n']} 筆）：勝率 {st['win_rate']:.0f}% · 均報 **{st['avg_ret']:+.2f}%**"
                )

    color = 0x2ECC71 if (verdict_delta is not None and verdict_delta >= 0) else (0xF39C12 if verdict_delta is not None else 0x3498DB)

    return {
        "title": f"📈 [{mode.upper()}] 週末回測對比｜強勢板塊過濾驗證",
        "description": "\n".join(lines)[:4000],
        "color": color,
        "footer": {"text": "報酬按訊號日收市價計（前復權）｜ 僅統計 BUY 黃金交叉"},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


def main() -> None:
    if ERROR_MARKER.exists():
        ERROR_MARKER.unlink()

    print(f"啟動週末回測：MODES={BACKTEST_MODES}, LOOKBACK_DAYS={LOOKBACK_DAYS}")
    embeds: list[dict] = []

    for mode in BACKTEST_MODES:
        embed = evaluate_mode(mode)
        if embed:
            embeds.append(embed)

    if not embeds:
        print("目前未有任何可用於回測嘅 BUY 訊號紀錄，略過推播。")
        return

    post_discord(DISCORD_WEBHOOK_URL, embeds)
    print(f"完成週末回測推播（共 {len(embeds)} 張報告卡）。")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        tb_text = traceback.format_exc()
        print(tb_text, file=sys.stderr)
        if send_fatal_error_alert(exc, tb_text):
            ERROR_MARKER.write_text("1", encoding="utf-8")
        sys.exit(1)
