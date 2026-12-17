# US Stock EMA Cross Scanner & Auto-Backtest

自動化美股 EMA 交叉掃描與週末回測系統，透過 GitHub Actions 定期運行，將**大市板塊寬度**、**強勢板塊過濾後嘅金叉／死叉訊號**及 **1D 週末勝率對比報告**以手機友善排版推送至 Discord。

---

## 核心功能

* **雙模式獨立掃描（1D / 1H）：** 日線收市後與盤中每小時分開排程、狀態檔（`sent_state_*.json`）與 Discord 頻道完全隔離。
* **日均成交額動態選股池：** 橫跨美股 5 大交易所及 Yahoo 官方 11 大板塊，按**日均成交金額（股價 × 3 個月均量）**排序，徹底避免漏走高價藍籌股；另固定納入 **16 隻**大盤及板塊代表 ETF。
* **複合 EMA 策略：** 計算 5/8/13/21 複合 EMA 再取 EMA(2)（`AVG_EMA`），偵測上穿／下穿 20 期移動平均線（`BOUND`），演算法與富途牛牛對齊；並自動靜默略過 K 線不足 30 支嘅新股。
* **強勢板塊金叉過濾：** 個股金叉預設須滿足「所屬板塊多頭佔比高於 50% **或** 板塊中位數 RS 為正」先推播（16 隻 ETF 與死叉離場訊號自動豁免）。
* **手機端 Discord 優化：** 3 行防折行微卡片、富途牛牛個股超連結、按板塊分組及 5,500 字元自動分批保護。
* **1D 週末 A/B 自動回測：** `signals_log_1d.csv` 同步留底「通過過濾（`PASSED`）」與「純被弱板塊攔截（`FILTERED_SECTOR_ONLY`）」金叉，週末自動統計訊號後 **5 / 10 / 20 個交易日**嘅勝率、均報、盈虧比、相對 SPY 超額報酬（Alpha）、MAE／MFE 及 8 成贏單回撤止損參考。

---

## 專案結構

```text
.
├── main.py                              # 1D / 1H 雙模式掃描主程式
├── backtest_log.py                      # 1D 週末自動回測與 Alpha / MAE / MFE 統計腳本
├── requirements.txt                     # Python 依賴套件（yfinance, pandas, numpy, requests）
├── sent_state_1d.json                   # [自動更新] 1D 防重複推播狀態與細分行業快取
├── sent_state_1h.json                   # [自動更新] 1H 防重複推播狀態與細分行業快取
├── signals_log_1d.csv                   # [自動更新] 1D 金叉／死叉與板塊對照組回測紀錄
├── cloudflare-worker/                   # Cloudflare Workers 原生綁定 GitHub 排程觸發器
│   ├── src/index.js                     # 單一 Cron 智慧判斷美東冬/夏令並觸發對應 Action
│   ├── wrangler.toml                    # Worker 名稱、變數與單一 Cron Trigger 設定
│   └── README.md                        # Cloudflare 原生綁定 GitHub Repo 設定指南
└── .github/
    └── workflows/
        ├── ema_alert_1d.yml             # 1D 日線收市掃描排程
        ├── ema_alert_1h.yml             # 1H 盤中每小時掃描排程
        ├── weekly_backtest.yml          # 週末 1D 自動回測報告排程
        └── syntax_check.yml             # Push 即時語法與縮排檢查（5 秒回饋）
```

---

## GitHub Actions 自動化排程

| Workflow 檔案 | 觸發時間（UTC） | 澳門／香港時間 | 主要用途 |
| :--- | :--- | :--- | :--- |
| `ema_alert_1d.yml` | 週一至五 `21:35` | 週二至六 `05:35` | 掃描 1,500 股＋16 ETF，推播 1D 報告並更新 `sent_state_1d.json` 及 `signals_log_1d.csv` |
| `ema_alert_1h.yml` | 週一至五 `14:30–21:30` 每小時 | 週一至六 `22:30–05:30` | 掃描 1,000 股＋16 ETF，只推播 1H 報告並更新 `sent_state_1h.json`（不寫入 CSV） |
| `weekly_backtest.yml` | 週六 `02:00` | 週六 `10:00` | 讀取 `signals_log_1d.csv`，計算 5/10/20 日勝率、Alpha 與 MAE/MFE 並推送 Discord |
| `syntax_check.yml` | 每次 Push 修改 `.py` | 即時 | 編譯檢查 `main.py` 與 `backtest_log.py`，有縮排或語法錯誤即時發 Discord 紅卡 |

> **手動測試：** `ema_alert_1d.yml` 與 `ema_alert_1h.yml` 均內置 `force_send` 剔選框（手動 Run workflow 預設勾選），可忽略防重複紀錄強制重推 Discord，且不會重複污染 CSV；`weekly_backtest.yml` 亦支援手動指定 `lookback_days`（填 `0` 統計全歷史）。

---

## Discord Secrets 頻道分流設定

前往 GitHub 儲存庫 **Settings → Secrets and variables → Actions → New repository secret** 設定：

| Secret 名稱 | 是否必填 | 接收內容 | 未設定時嘅退回行為 |
| :--- | :---: | :--- | :--- |
| `DISCORD_WEBHOOK_URL` | **必填** | 1D 日線掃描主報告（支援多個以逗號／換行分隔） | 改為終端機輸出預覽 |
| `DISCORD_WEBHOOK_URL_2` / `_3` / `DISCORD_WEBHOOK_URLS` / `DISCORD_WEBHOOK_URL_1D_2` | 選填 | 1D 日線掃描額外同步推送頻道（不會影響 1H） | 只推播至已設定嘅 1D Webhook |
| `DISCORD_WEBHOOK_URL_1H` | 選填 | 1H 小時線盤中掃描報告（支援多個以逗號／換行分隔） | 自動退回發送至 `DISCORD_WEBHOOK_URL` |
| `DISCORD_WEBHOOK_URL_1H_2` / `_3` / `DISCORD_WEBHOOK_URLS_1H` | 選填 | 1H 小時線掃描額外同步推送頻道（不會影響 1D） | 只推播至已設定嘅 1H Webhook |
| `DISCORD_WEBHOOK_URL_BACKTEST` | 選填 | 週末 1D 回測勝率對比報告 | 自動退回發送至 `DISCORD_WEBHOOK_URL` |
| `DISCORD_ERROR_WEBHOOK_URL` | 選填 | 語法失敗、局部抓取失敗與腳本異常警報 | 自動跟隨該任務嘅主頻道 Webhook |

---

## 主要開關參數表

### `main.py`

| 參數名稱 | 預設值 | 說明 |
| :--- | :--- | :--- |
| `MAX_TICKERS` | `1500` (1D) / `1000` (1H) | 全局按日均成交額保留嘅個股上限（另加 16 隻 ETF） |
| `MIN_PRICE` / `MIN_MARKET_CAP` | `$5.0` / `$500M` | 最低股價與市值門檻 |
| `MIN_DOLLAR_VOL_3M` | `$15,000,000` | 3 個月日均成交金額下限（防漏高價股） |
| `BUY_MAX_PCT_CHG` | `8.0%` (1D) / `4.0%` (1H) | 金叉當期升幅上限，避免追高急拉股 |
| `BUY_REQUIRE_STRONG_SECTOR` | `True` | 是否啟用強勢板塊金叉過濾（ETF 與死叉自動豁免） |
| `BUY_SECTOR_MIN_BULL_PCT` | `50.0` | 強勢板塊多頭佔比門檻（%） |
| `BUY_SECTOR_MIN_RS` | `0.0` | 強勢板塊中位數 RS 門檻（%） |
| `BUY_SECTOR_LOGIC` | `"or"` | `"or"` 滿足其一即可；改 `"and"` 需兩項同時達標 |
| `BUY_MIN_RS_20D` / `BUY_MIN_VOL_RATIO` | `None` | 進階個股金叉過濾（設數字即啟用，例：`0.0` / `1.5`） |
| `CHART_LINK_PROVIDER` | `"futunn"` | 代號超連結平台：`"tradingview"` / `"futunn"` / `"yahoo"` / `"none"` |
| `ENABLE_CSV_LOG` | `True` (1D) / `False` (1H) | 是否寫入回測紀錄 CSV |
| `CSV_LOG_FILTERED_SIGNALS` | `"sector_only"` | CSV 留底對照組：`"sector_only"` / `"all"` / `"none"` |

### `backtest_log.py`

| 參數 / 環境變數 | 預設值 | 說明 |
| :--- | :--- | :--- |
| `BACKTEST_MODES` | `"1d"` | 預設僅回測 `signals_log_1d.csv` |
| `BACKTEST_LOOKBACK_DAYS` | `90` | 統計最近 N 個日曆日嘅訊號（設 `0` 代表全部歷史） |
| `HORIZONS` | `(5, 10, 20)` | 統計訊號後 5、10、20 個交易日表現 |
| `BENCHMARK_TICKER` | `"SPY"` | 計算超額報酬（Alpha）與跑贏比率嘅大市基準 |

---

## 本機執行與語法檢查

```bash
# 安裝依賴
pip install -U -r requirements.txt

# 語法與縮排快速檢查
python -m py_compile main.py backtest_log.py

# 本機預覽執行（未設 Webhook 時會直接印出終端機預覽）
SCAN_MODE=1d FORCE_SEND=true python main.py
python backtest_log.py
```

> **備註：** 首次運行已升級欄位嘅 `main.py` 時，程式會自動為既有嘅 `signals_log_1d.csv` 無損補齊 `filter_status`、`filter_reasons`、`sector_bull_pct` 及 `sector_rs` 四個欄位，舊紀錄自動標記為 `PASSED`。
