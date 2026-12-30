function getZonedParts(date, timeZone) {
  const formatter = new Intl.DateTimeFormat("en-US", {
    timeZone,
    weekday: "short",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  });
  const parts = {};
  for (const part of formatter.formatToParts(date)) {
    if (part.type !== "literal") {
      parts[part.type] = part.value;
    }
  }
  return {
    weekday: parts.weekday,
    hour: Number(parts.hour),
    minute: Number(parts.minute),
  };
}

/**
 * 根據當前紐約時間與 UTC 時間判斷今輪 Cron 應觸發的 GitHub Actions Workflow。
 * 配合單一 Cron（0,30,35 2,13-21 * * mon-sat）運作，非目標時段回傳空陣列略過：
 * - 1H 掃描：美東週一至五 10:30–15:30（冬／夏令自動切換；移除開市 09:30 重複與 16:30 與 1D 重疊時段）
 * - 1D 掃描：美東週一至五 16:35（冬／夏令自動切換）
 * - 週末回測：UTC 週六 02:00（港澳時間週六 10:00 AM）
 */
export function resolveScheduledTargets(env, now = new Date()) {
  const targets = [];

  const ny = getZonedParts(now, "America/New_York");
  const isNyWeekday = ny.weekday !== "Sat" && ny.weekday !== "Sun";

  if (isNyWeekday) {
    // 1H 盤中狙擊掃描：美東 10:30–15:30（保留 25~34 分容錯窗口，確保掃描剛收完的真實盤中 1H K 線）
    if (ny.hour >= 10 && ny.hour <= 15 && ny.minute >= 25 && ny.minute <= 34) {
      targets.push({
        label: `1H 盤中狙擊掃描 (NY ${String(ny.hour).padStart(2, "0")}:30)`,
        workflow: env?.WORKFLOW_1H || "ema_alert_1h.yml",
        inputs: { force_send: "false" },
      });
    }

    // 1D 掃描：美東 16:35 收市後（保留 35~44 分容錯窗口，與 :30 明確區隔）
    if (ny.hour === 16 && ny.minute >= 35 && ny.minute <= 44) {
      targets.push({
        label: "1D 收市掃描 (NY 16:35)",
        workflow: env?.WORKFLOW_1D || "ema_alert_1d.yml",
        inputs: { force_send: "false" },
      });
    }
  }

  const utc = getZonedParts(now, "UTC");
  // 週末回測：UTC 週六 02:00（港澳時間週六 10:00 AM）
  if (utc.weekday === "Sat" && utc.hour === 2 && utc.minute >= 0 && utc.minute <= 9) {
    targets.push({
      label: "週末 1D 自動回測 (UTC Sat 02:00)",
      workflow: env?.WORKFLOW_BACKTEST || "weekly_backtest.yml",
      inputs: { lookback_days: String(env?.BACKTEST_LOOKBACK_DAYS || "90") },
    });
  }

  return targets;
}

async function notifyDiscordError(env, message) {
  const rawList = [
    env.DISCORD_WEBHOOK_URL || "",
    env.DISCORD_WEBHOOK_URL_2 || "",
    env.DISCORD_WEBHOOK_URLS || "",
  ];
  const urls = Array.from(
    new Set(
      rawList
        .flatMap((v) => String(v).trim().split(/[\s,;]+/))
        .filter(Boolean)
    )
  );
  if (urls.length === 0) {
    return;
  }

  await Promise.allSettled(
    urls.map(async (webhookUrl) => {
      try {
        await fetch(webhookUrl, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ content: message }),
        });
      } catch (err) {
        console.error("Failed to send Discord error alert:", err);
      }
    })
  );
}

async function dispatchGitHubWorkflow(env, target) {
  const owner = env.GITHUB_OWNER || "JamesssssW";
  const repo = env.GITHUB_REPO || "EMA-Cross-Scan";
  const ref = env.GITHUB_REF || "main";
  const token = (env.GITHUB_TOKEN || "").trim();

  if (!token) {
    throw new Error("Missing GITHUB_TOKEN secret in Cloudflare Worker.");
  }

  const url = `https://api.github.com/repos/${owner}/${repo}/actions/workflows/${target.workflow}/dispatches`;
  const resp = await fetch(url, {
    method: "POST",
    headers: {
      "Accept": "application/vnd.github+json",
      "Authorization": `Bearer ${token}`,
      "User-Agent": "EMA-Cross-Scan-Cloudflare-Scheduler",
      "X-GitHub-Api-Version": "2022-11-28",
      "Content-Type": "application/json",
    },
    body: JSON.stringify({
      ref,
      inputs: target.inputs,
    }),
  });

  if (!resp.ok) {
    const body = (await resp.text()).slice(0, 400);
    throw new Error(`GitHub API HTTP ${resp.status} (${target.workflow}): ${body}`);
  }
}

export default {
  async fetch(_request, env) {
    return new Response(
      JSON.stringify({
        ok: true,
        service: "ema-cross-scheduler",
        repo: `${env.GITHUB_OWNER || "JamesssssW"}/${env.GITHUB_REPO || "EMA-Cross-Scan"}`,
        ref: env.GITHUB_REF || "main",
      }),
      {
        status: 200,
        headers: { "Content-Type": "application/json; charset=utf-8" },
      }
    );
  },

  async scheduled(controller, env) {
    const now = new Date(controller.scheduledTime || Date.now());
    const targets = resolveScheduledTargets(env, now);

    if (targets.length === 0) {
      console.log(`Skipped cron="${controller.cron}" at ${now.toISOString()} (outside target slots).`);
      return;
    }

    const failures = [];
    for (const target of targets) {
      console.log(`Dispatching "${target.label}" -> ${target.workflow} (cron="${controller.cron}") at ${now.toISOString()}`);
      try {
        await dispatchGitHubWorkflow(env, target);
        console.log(`Successfully dispatched ${target.workflow}.`);
      } catch (err) {
        console.error(`Workflow dispatch failed for ${target.workflow}:`, err);
        failures.push({ target, err });
      }
    }

    if (failures.length > 0) {
      const details = failures
        .map(({ target, err }) => `• \`${target.label}\` (\`${target.workflow}\`): \`${err.message}\``)
        .join("\n");
      const alertText = [
        "🚨 **EMA-Cross-Scan Cloudflare 排程觸發失敗**",
        `Cron：\`${controller.cron}\``,
        details,
        "請檢查 Cloudflare Worker 的 `GITHUB_TOKEN` 權限或有效期。",
      ].join("\n");
      await notifyDiscordError(env, alertText);
      throw failures[0].err;
    }
  },
};
