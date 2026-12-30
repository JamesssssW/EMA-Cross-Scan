import os
import re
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
    for m in os.getenv("BACKTEST_MODES", "1d").split(",")
    if m.strip().lower() in ("1d", "1h")
] or ["1d"]

# 回測窗口（日曆日）：預設統計最近 90 日紀錄；設 0 代表統計全部歷史
LOOKBACK_DAYS = int(os.getenv("BACKTEST_LOOKBACK_DAYS", "90") or "90")
HORIZONS = (5, 10, 20)            # 計算訊號後 5 / 10 / 20 個交易日表現
BENCHMARK_TICKER = "SPY"          # 超額報酬（Alpha）基準代號
ROUND_TRIP_COST_PCT = 0.10        # 美股來回摩擦成本（點差＋滑點估算 0.10%）
BATCH_SIZE = 50
BATCH_SLEEP_SEC = 1.2
ERROR_MARKER = Path(".error_alerted_backtest")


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


# 支援多組獨立回測頻道；如無設 DISCORD_WEBHOOK_URL_BACKTEST 則退回主頻道
DISCORD_WEBHOOK_URLS = (
    parse_webhook_urls("DISCORD_WEBHOOK_URL_BACKTEST", "DISCORD_WEBHOOK_URL_BACKTEST_2")
    or parse_webhook_urls(
        "DISCORD_WEBHOOK_URL",
        "DISCORD_WEBHOOK_URL_2",
        "DISCORD_WEBHOOK_URL_3",
        "DISCORD_WEBHOOK_URLS",
    )
)
DISCORD_ERROR_WEBHOOK_URLS = (
    parse_webhook_urls("DISCORD_ERROR_WEBHOOK_URL", "DISCORD_ERROR_WEBHOOK_URL_2")
    or DISCORD_WEBHOOK_URLS
)
# =================================================


def get_actions_run_url() -> str:
    server = os.getenv("GITHUB_SERVER_URL")
    repo = os.getenv("GITHUB_REPOSITORY")
    run_id = os.getenv("GITHUB_RUN_ID")
    if server and repo and run_id:
        return f"{server}/{repo}/actions/runs/{run_id}"
    return ""


def calc_embed_chars(embed: dict) -> int:
    """計算單張 Embed 實際佔用字元數，配合 5,500 字元分批保護"""
    total = len(embed.get("title", "")) + len(embed.get("description", ""))
    total += len(embed.get("footer", {}).get("text", ""))
    for field in embed.get("fields", []):
        total += len(field.get("name", "")) + len(field.get("value", ""))
    return total


def post_discord(
    webhook_urls: str | list[str],
    embeds: list[dict],
    username: str = "EMA Backtest Bot",
) -> bool:
    """發送 Discord Webhook（支援多組 URL），同時受單次最多 10 張卡及 5,500 字元上限保護"""
    targets = [webhook_urls] if isinstance(webhook_urls, str) else list(webhook_urls)
    targets = [u.strip() for u in targets if u and u.strip()]

    if not targets:
        print("未設定 Discord Webhook，改為終端機預覽：")
        for e in embeds:
            print(f"\n=== {e.get('title')} ===\n{e.get('description')}")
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
                f"[WARN] 第 {idx}/{len(targets)} 個 Discord Webhook 發送失敗：{type(exc).__name__}: {exc}",
                file=sys.stderr,
            )

    if success_count == 0 and last_exc is not None:
        raise last_exc
    return success_count > 0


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
        return post_discord(DISCORD_ERROR_WEBHOOK_URLS, [embed], username="EMA Backtest Bot [Error]")
    except Exception as e:
        print(f"發送錯誤警報失敗：{e}", file=sys.stderr)
        return False


def normalize_ohlc_df(df: pd.DataFrame | None) -> pd.DataFrame | None:
    """保留前復權 Open / High / Low / Close，並校正盤中高低價微誤差"""
    if df is None or df.empty or "Close" not in df.columns:
        return None

    cols = {}
    for col in ("Open", "High", "Low", "Close"):
        if col in df.columns:
            s = df[col]
            if isinstance(s, pd.DataFrame):
                s = s.iloc[:, 0]
            cols[col] = pd.to_numeric(s, errors="coerce")

    if "Close" not in cols:
        return None

    sub = pd.DataFrame(cols).dropna(subset=["Close"])
    if sub.empty:
        return None

    sub["Open"] = sub["Open"].fillna(sub["Close"]) if "Open" in sub else sub["Close"]
    sub["High"] = sub["High"].fillna(sub["Close"]) if "High" in sub else sub["Close"]
    sub["Low"] = sub["Low"].fillna(sub["Close"]) if "Low" in sub else sub["Close"]
    sub["High"] = sub[["Open", "High", "Close"]].max(axis=1)
    sub["Low"] = sub[["Open", "Low", "Close"]].min(axis=1)

    idx = pd.to_datetime(sub.index)
    if idx.tz is not None:
        idx = idx.tz_localize(None)
    sub.index = idx.normalize()
    sub = sub[~sub.index.duplicated(keep="last")].sort_index()
    return sub[["Open", "High", "Low", "Close"]]


def extract_ohlc_df(raw_df: pd.DataFrame | None, ticker: str, chunk_size: int) -> pd.DataFrame | None:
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
    return normalize_ohlc_df(sub)


def fetch_daily_ohlc(tickers: list[str], start_date: pd.Timestamp) -> dict[str, pd.DataFrame]:
    """批量拉取前復權日線 Open / High / Low / Close，用於實盤 T+1 開盤進場回測"""
    ohlc_map: dict[str, pd.DataFrame] = {}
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
                sub = extract_ohlc_df(raw_df, t, len(chunk))
                if sub is not None:
                    ohlc_map[t] = sub
        except Exception as e:
            print(f"[WARN] 第 {i // BATCH_SIZE + 1} 批下載失敗：{e}", file=sys.stderr)

        if i + BATCH_SIZE < len(unique_tickers):
            time.sleep(BATCH_SLEEP_SEC)

    return ohlc_map


def get_bench_ret(
    bench_ohlc: pd.DataFrame | None,
    entry_date: pd.Timestamp,
    exit_date: pd.Timestamp,
) -> float | None:
    """按個股實際進場日（T+1 開盤）與到期日（收盤）對齊計算同期基準（SPY）報酬"""
    if bench_ohlc is None or bench_ohlc.empty:
        return None

    p0 = int(bench_ohlc.index.searchsorted(entry_date))
    p1 = int(bench_ohlc.index.searchsorted(exit_date))
    if p0 >= len(bench_ohlc) or p1 >= len(bench_ohlc):
        return None
    if abs((bench_ohlc.index[p0] - entry_date).days) > 4:
        return None
    if abs((bench_ohlc.index[p1] - exit_date).days) > 4:
        return None

    c0 = float(bench_ohlc["Open"].iloc[p0])
    c1 = float(bench_ohlc["Close"].iloc[p1])
    if c0 <= 0:
        return None
    return (c1 / c0 - 1.0) * 100.0


def calc_stats(trades: list[tuple[float, float, float, float | None]]) -> dict | None:
    """統計淨勝率、均值/中位數報酬、Profit Factor、MAE/MFE、淨 Alpha 與統計顯著性 t-stat"""
    if not trades:
        return None

    rets = [t[0] for t in trades]
    maes = [t[1] for t in trades]
    mfes = [t[2] for t in trades]
    alphas = [t[3] for t in trades if t[3] is not None]

    n = len(rets)
    wins = [r for r in rets if r > 0]
    losses = [r for r in rets if r <= 0]
    win_maes = [mae for ret, mae, _, _ in trades if ret > 0]

    rr = None
    profit_factor = None
    if wins and losses:
        avg_loss = abs(float(np.mean(losses)))
        sum_loss = abs(float(np.sum(losses)))
        if avg_loss > 0:
            rr = float(np.mean(wins)) / avg_loss
        if sum_loss > 0:
            profit_factor = float(np.sum(wins)) / sum_loss

    win_mae_p80 = float(np.percentile(win_maes, 20)) if win_maes else None
    avg_alpha = float(np.mean(alphas)) if alphas else None
    beat_spy_rate = (sum(1 for a in alphas if a > 0) / len(alphas) * 100.0) if alphas else None

    alpha_tstat = None
    if len(alphas) >= 5:
        std_a = float(np.std(alphas, ddof=1))
        if std_a > 0:
            alpha_tstat = float(np.mean(alphas)) / (std_a / np.sqrt(len(alphas)))

    return {
        "n": n,
        "win_rate": len(wins) / n * 100.0,
        "avg_ret": float(np.mean(rets)),
        "med_ret": float(np.median(rets)),
        "rr": rr,
        "pf": profit_factor,
        "avg_mae": float(np.mean(maes)),
        "avg_mfe": float(np.mean(mfes)),
        "med_mfe": float(np.median(mfes)),
        "win_mae_p80": win_mae_p80,
        "avg_alpha": avg_alpha,
        "beat_spy_rate": beat_spy_rate,
        "alpha_tstat": alpha_tstat,
    }


def fmt_stats_lines(stats: dict) -> list[str]:
    """針對手機 Discord 寬度格式化為精簡多行"""
    pf_txt = f"{stats['pf']:.2f}" if stats["pf"] is not None else "∞"
    out = [
        f"勝率 **{stats['win_rate']:.1f}%** · 均淨 **{stats['avg_ret']:+.2f}%** · 中位 {stats['med_ret']:+.2f}% · PF {pf_txt}",
    ]
    if stats["avg_alpha"] is not None and stats["beat_spy_rate"] is not None:
        t_part = f" (t={stats['alpha_tstat']:+.1f})" if stats["alpha_tstat"] is not None else ""
        out.append(
            f"⚡ 均Alpha **{stats['avg_alpha']:+.2f}%**{t_part} · 跑贏{BENCHMARK_TICKER} **{stats['beat_spy_rate']:.0f}%**"
        )
    out.append(f"📉 均MAE **{stats['avg_mae']:.1f}%** · 📈 均MFE **+{stats['avg_mfe']:.1f}%**")
    if stats["win_mae_p80"] is not None:
        out.append(
            f"-# 止損參考：8成贏單回撤 ≤ {abs(stats['win_mae_p80']):.1f}% · 中位浮盈 +{stats['med_mfe']:.1f}%"
        )
    return out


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

    # 只評估黃金交叉（BUY），並針對 PASSED / FILTERED_SECTOR_ONLY / FILTERED_EXTENDED 做對照
    buys = df[df["signal"].astype(str).str.upper() == "BUY"].copy()
    if buys.empty:
        return None

    buys["sig_date"] = pd.to_datetime(buys["bar_time"].astype(str).str.slice(0, 10), errors="coerce")
    buys = buys.dropna(subset=["sig_date"])

    if LOOKBACK_DAYS > 0:
        cutoff = pd.Timestamp(datetime.now(timezone.utc).date() - timedelta(days=LOOKBACK_DAYS))
        buys = buys[buys["sig_date"] >= cutoff]

    tracked_statuses = ["PASSED", "FILTERED_SECTOR_ONLY", "FILTERED_EXTENDED"]
    buys = buys[buys["filter_status"].isin(tracked_statuses)]
    if buys.empty:
        return None

    passed_total = int((buys["filter_status"] == "PASSED").sum())
    filtered_sec_total = int((buys["filter_status"] == "FILTERED_SECTOR_ONLY").sum())
    filtered_ext_total = int((buys["filter_status"] == "FILTERED_EXTENDED").sum())

    tickers = buys["ticker"].dropna().astype(str).unique().tolist()
    min_date = buys["sig_date"].min()

    # 將基準 SPY 一併放入同一批下載，唔會額外增加請求次數
    ohlc_map = fetch_daily_ohlc(tickers + [BENCHMARK_TICKER], min_date)
    bench_ohlc = ohlc_map.get(BENCHMARK_TICKER)

    # 儲存結構：(扣費淨報酬%, 區間MAE%, 區間MFE%, 扣費淨Alpha%)
    group_trades: dict[str, dict[int, list[tuple[float, float, float, float | None]]]] = {
        st: {h: [] for h in HORIZONS} for st in tracked_statuses
    }
    sector_passed_10d: dict[str, list[tuple[float, float, float, float | None]]] = defaultdict(list)
    sector_passed_5d: dict[str, list[tuple[float, float, float, float | None]]] = defaultdict(list)
    bucket_10d: dict[str, list[tuple[float, float, float, float | None]]] = defaultdict(list)
    bucket_5d: dict[str, list[tuple[float, float, float, float | None]]] = defaultdict(list)

    for _, row in buys.iterrows():
        ticker = str(row["ticker"])
        status = str(row["filter_status"])
        sig_date = row["sig_date"]
        sector = str(row.get("sector", "其他") or "其他")

        ohlc = ohlc_map.get(ticker)
        if ohlc is None or ohlc.empty:
            continue

        pos = int(ohlc.index.searchsorted(sig_date))
        if pos >= len(ohlc):
            continue
        if (ohlc.index[pos] - sig_date).days > 5:
            continue

        # 修正前視偏差：1D 收市後出訊號，實盤最快於次日開盤 Open[pos + 1] 進場
        entry_pos = pos + 1
        if entry_pos >= len(ohlc):
            continue
        entry = float(ohlc["Open"].iloc[entry_pos])
        if entry <= 0:
            continue
        entry_date = ohlc.index[entry_pos]

        dist_hi_val = pd.to_numeric(row.get("dist_high_pct"), errors="coerce")
        setup_val = str(row.get("setup_type", "") or "").strip()

        for h in HORIZONS:
            exit_pos = pos + h
            if exit_pos < len(ohlc):
                window = ohlc.iloc[entry_pos : exit_pos + 1]
                exit_price = float(ohlc["Close"].iloc[exit_pos])
                exit_date = ohlc.index[exit_pos]
                min_low = float(window["Low"].min())
                max_high = float(window["High"].max())

                gross_ret = (exit_price / entry - 1.0) * 100.0
                net_ret = gross_ret - ROUND_TRIP_COST_PCT
                mae_pct = min(0.0, (min_low / entry - 1.0) * 100.0)
                mfe_pct = max(0.0, (max_high / entry - 1.0) * 100.0)

                bench_ret = get_bench_ret(bench_ohlc, entry_date, exit_date)
                alpha_pct = (net_ret - bench_ret) if bench_ret is not None else None
                trade_tuple = (net_ret, mae_pct, mfe_pct, alpha_pct)

                group_trades[status][h].append(trade_tuple)
                if status == "PASSED":
                    target_sec = sector_passed_10d if h == 10 else (sector_passed_5d if h == 5 else None)
                    target_bkt = bucket_10d if h == 10 else (bucket_5d if h == 5 else None)
                    if target_sec is not None:
                        target_sec[sector].append(trade_tuple)
                    if target_bkt is not None:
                        if pd.notna(dist_hi_val):
                            if -25.0 <= float(dist_hi_val) <= -5.0:
                                target_bkt["🎯52W甜區(-25%~-5%)"] .append(trade_tuple)
                            elif float(dist_hi_val) < -30.0:
                                target_bkt["🕳️深跌反彈(<-30%)"].append(trade_tuple)
                        if setup_val:
                            target_bkt[setup_val].append(trade_tuple)

    window_label = f"近 {LOOKBACK_DAYS} 日" if LOOKBACK_DAYS > 0 else "全歷史"
    date_span = f"{buys['sig_date'].min().strftime('%Y-%m-%d')} ～ {buys['sig_date'].max().strftime('%Y-%m-%d')}"

    ext_note = f" 🛑 防追高對照 **{filtered_ext_total}** 筆" if filtered_ext_total else ""
    lines = [
        f"統計範圍：**{window_label}**（{date_span}）",
        f"累積金叉：✅ 通過 **{passed_total}** 筆 🚫 弱板塊 **{filtered_sec_total}** 筆{ext_note}",
    ]

    any_matured = False
    verdict_delta: float | None = None

    for h in HORIZONS:
        p_stats = calc_stats(group_trades["PASSED"][h])
        f_stats = calc_stats(group_trades["FILTERED_SECTOR_ONLY"][h])
        e_stats = calc_stats(group_trades["FILTERED_EXTENDED"][h])
        if not p_stats and not f_stats and not e_stats:
            continue

        any_matured = True
        lines.append(f"\n### ⏱️ 訊號後 {h} 個交易日（T+1 開盤進場）")

        if p_stats:
            lines.append(f"✅ **通過過濾**（{p_stats['n']} 筆）")
            lines.extend(fmt_stats_lines(p_stats))
        else:
            lines.append("✅ **通過過濾**：暫未滿期")

        if f_stats:
            lines.append(f"🚫 **弱板塊對照**（{f_stats['n']} 筆）")
            lines.extend(fmt_stats_lines(f_stats))

        if e_stats:
            lines.append(f"🛑 **防追高攔截對照**（{e_stats['n']} 筆）")
            lines.extend(fmt_stats_lines(e_stats))

        if p_stats and f_stats:
            wr_diff = p_stats["win_rate"] - f_stats["win_rate"]
            ret_diff = p_stats["avg_ret"] - f_stats["avg_ret"]
            if p_stats["avg_alpha"] is not None and f_stats["avg_alpha"] is not None:
                alpha_diff = p_stats["avg_alpha"] - f_stats["avg_alpha"]
                alpha_part = f" · Alpha {alpha_diff:+.2f}%"
                primary_diff = alpha_diff
            else:
                alpha_part = ""
                primary_diff = ret_diff

            verdict_delta = primary_diff
            tag = (
                "👍 過濾有效"
                if (wr_diff >= 0 and primary_diff >= 0)
                else ("⚖️ 表現互有勝負" if (wr_diff >= 0 or primary_diff >= 0) else "⚠️ 逆勢反彈較強")
            )
            lines.append(f"-# {tag}（對比弱板塊）：勝率 {wr_diff:+.1f}% · 均淨 {ret_diff:+.2f}%{alpha_part}")

    if not any_matured:
        lines.append(
            "\n⏳ **目前所有累積金叉仍未滿 5 個交易日**，下週末將自動產出首次淨報酬、Alpha 與 MAE/MFE 對比。"
        )
    else:
        # 因子歸因分桶驗證（優先 10 日，未滿退回 5 日）
        use_10d_bkt = any(len(v) >= 3 for v in bucket_10d.values())
        bkt_map = bucket_10d if use_10d_bkt else bucket_5d
        bkt_h = 10 if use_10d_bkt else 5
        bkt_rows = []
        for label, trades in bkt_map.items():
            if len(trades) >= 3:
                st = calc_stats(trades)
                if st:
                    bkt_rows.append((label, st))
        if bkt_rows:
            bkt_rows.sort(key=lambda x: (x[1]["avg_alpha"] if x[1]["avg_alpha"] is not None else x[1]["avg_ret"]), reverse=True)
            lines.append(f"\n### 🔬 因子與型態歸因（{bkt_h} 日，樣本 ≥ 3 筆）")
            for label, st in bkt_rows[:6]:
                a_txt = f" · α {st['avg_alpha']:+.1f}%" if st["avg_alpha"] is not None else ""
                lines.append(
                    f"• **{label}**（{st['n']}）：勝率 {st['win_rate']:.0f}% · 均淨 **{st['avg_ret']:+.2f}%**{a_txt}"
                )

        # 板塊表現排行
        use_10d = any(len(v) >= 3 for v in sector_passed_10d.values())
        sec_map = sector_passed_10d if use_10d else sector_passed_5d
        sec_h = 10 if use_10d else 5
        sec_rows = []
        for sec, trades in sec_map.items():
            if len(trades) >= 3:
                st = calc_stats(trades)
                if st:
                    sec_rows.append((sec, st))

        if sec_rows:
            sec_rows.sort(key=lambda x: (x[1]["avg_ret"], x[1]["win_rate"]), reverse=True)
            lines.append(f"\n### 🏆 通過過濾板塊表現（{sec_h} 日，樣本 ≥ 3 筆）")
            for sec, st in sec_rows[:5]:
                a_txt = f" · α {st['avg_alpha']:+.1f}%" if st["avg_alpha"] is not None else ""
                lines.append(
                    f"• **{sec}**（{st['n']} 筆）：勝率 {st['win_rate']:.0f}% · 均淨 **{st['avg_ret']:+.2f}%**{a_txt}"
                )

    color = (
        0x2ECC71
        if (verdict_delta is not None and verdict_delta >= 0)
        else (0xF39C12 if verdict_delta is not None else 0x3498DB)
    )

    return {
        "title": f"📈 [{mode.upper()}] 週末回測對比｜防追高與板塊過濾驗證",
        "description": "\n".join(lines)[:4000],
        "color": color,
        "footer": {
            "text": f"T+1 開盤進場 · 已扣 {ROUND_TRIP_COST_PCT:.2f}% 成本 · 基準 {BENCHMARK_TICKER} ｜ 僅統計 BUY"
        },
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

    post_discord(DISCORD_WEBHOOK_URLS, embeds)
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
