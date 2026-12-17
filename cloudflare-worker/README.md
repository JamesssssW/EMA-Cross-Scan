# Cloudflare Worker 準時排程與 GitHub 原生綁定指南

此目錄讓 Cloudflare Workers **原生綁定** `JamesssssW/EMA-Cross-Scan` GitHub Repo：
1. **自動部署（零手動複製貼上）**：以後只要在 Antigravity 修改 `cloudflare-worker/` 並 `git push` 到 `main`，Cloudflare 就會自動建置並部署最新 Worker，無需再手動複製 `worker.js` 到 Cloudflare 網頁。
2. **準時排程＋自動切換冬／夏令**：僅使用 **1 個 Cron Trigger**（配合免費版帳號 5 個 Cron 上限），精準觸發本專案的三個 GitHub Actions 工作流程。

---

## 排程涵蓋範圍（單一 Cron：`0,30,35 2,13-21 * * mon-sat`）

| 任務 | 目標時間 | 觸發 Workflow | 傳入參數 |
| :--- | :--- | :--- | :--- |
| **1H 盤中每小時掃描** | 週一至五 美東 `09:30–16:30`（冬／夏令自動切換） | `ema_alert_1h.yml` | `force_send: "false"` |
| **1D 日線收市掃描** | 週一至五 美東 `16:35`（冬令 `21:35` / 夏令 `20:35` UTC） | `ema_alert_1d.yml` | `force_send: "false"` |
| **週末 1D 自動回測** | 週六 `02:00 UTC`（港澳時間週六 `10:00 AM`） | `weekly_backtest.yml` | `lookback_days: "90"` |

其餘非目標時段的 Cron 觸發會於 1ms 內自動略過，不消耗額外請求。

---

## 一次性綁定步驟（約 2 分鐘）

### 第一步：設定 GitHub Fine-grained Token
1. 前往 GitHub：**Settings → Developer settings → Personal access tokens → Fine-grained tokens**。
2. 可共用你現有的排程 Token（於 **Repository access** 勾選加入 `JamesssssW/EMA-Cross-Scan`），或新建 Token：
   - **Only select repositories**：`JamesssssW/EMA-Cross-Scan`
   - **Repository permissions**：**Actions** 設為 **Read and write**
3. 複製 Token（`github_pat_...`）。

### 第二步：在 Cloudflare Dashboard 原生綁定 GitHub Repo
1. 登入 [Cloudflare Dashboard](https://dash.cloudflare.com/) → **Workers & Pages**。
   - 若尚未建立 Worker：按 **Create → Continue with GitHub**。
   - 若已有 Worker：點入該 Worker → **Settings → Build → Connect** → 選擇 **GitHub**。
2. 授權 Cloudflare GitHub App 存取 `JamesssssW/EMA-Cross-Scan`，並按以下設定填寫：
   - **Production branch**：`main`
   - **Root directory**：`cloudflare-worker`
   - **Build command**：*(留空)*
   - **Deploy command**：`npx wrangler deploy`
   - **Build watch paths（Include paths）**：將預設 `*` 改為 `cloudflare-worker/**`（避免每日自動 commit `sent_state_*.json` / `signals_log_1d.csv` 時觸發多餘重建）
   - **Preview builds**：建議關閉
3. 前往該 Worker 的 **Settings → Variables and Secrets**，新增 Secret：
   - `GITHUB_TOKEN` = 剛才複製的 `github_pat_...`
   - （選填）`DISCORD_WEBHOOK_URL` = 排程 API 失敗時的 Discord 告警 Webhook
4. 按 **Save and Deploy** 完成綁定。

> **注意：** `wrangler.toml` 已設定 `keep_vars = true`，以後 GitHub 自動部署時不會覆蓋你在 Cloudflare Dashboard 設定的 `GITHUB_TOKEN` 與 `DISCORD_WEBHOOK_URL`。

---

## 之後的日常使用方式

只要在 Antigravity 直接下指令（例如「幫我改一下 Worker 排程時間，push 到 GitHub 並執行一次」）：
1. Antigravity 修改 `cloudflare-worker/` 後執行 `git push` → Cloudflare 自動在背景部署新版 Worker。
2. 需要即時測試執行掃描時，Antigravity 直接透過 `gh workflow run` 觸發對應的 GitHub Action。
