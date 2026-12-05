const origin = "https://api.github.com";
const workflow = "/repos/keshavop1441-sudo/phone-alert-bot/actions/workflows/alerts.yml";
const recentWindowMs = 20 * 60 * 1000;
const requestLimitMs = 8000;
const dispatchTitle = "Phone alerts (external timer)";

export async function dispatchPoll(env, now = Date.now(), send = fetch) {
  const token = env.GITHUB_ACTIONS_TOKEN;
  if (typeof token !== "string" || !token || /\s/.test(token)) {
    throw new Error("The GitHub Actions secret is missing or invalid.");
  }
  const headers = {
    Accept: "application/vnd.github+json",
    Authorization: `Bearer ${token}`,
    "X-GitHub-Api-Version": "2026-03-10",
    "User-Agent": "phone-alert-bot-scheduler",
  };
  const recent = await send(
    `${origin}${workflow}/runs?branch=main&per_page=5`,
    { headers, redirect: "manual", signal: AbortSignal.timeout(requestLimitMs) },
  );
  if (!recent.ok) {
    throw new Error(`GitHub workflow lookup failed (HTTP ${recent.status}).`);
  }
  const { workflow_runs: runs } = await recent.json();
  if (!Array.isArray(runs)) {
    throw new Error("GitHub did not return recent workflow runs.");
  }
  const timerRuns = runs.filter((run) => (
    run.event === "workflow_dispatch" && run.display_title === dispatchTitle
  ));
  const isRecent = (run) => {
    const created = Date.parse(run.created_at);
    return created >= now - recentWindowMs && created <= now;
  };
  const lastPoll = timerRuns.some((run) => (
    isRecent(run) && (run.status !== "completed" || run.conclusion === "success")
  ));
  if (lastPoll) {
    return { outcome: "skipped_recent_run" };
  }
  for (const run of timerRuns) {
    if (run.status === "completed" || isRecent(run) || !Number.isInteger(run.id)) {
      continue;
    }
    const cancel = await send(
      `${origin}/repos/keshavop1441-sudo/phone-alert-bot/actions/runs/${run.id}/cancel`,
      {
        method: "POST",
        headers,
        redirect: "manual",
        signal: AbortSignal.timeout(requestLimitMs),
      },
    );
    if (cancel.status !== 202 && cancel.status !== 204 && cancel.status !== 409) {
      throw new Error(`GitHub could not cancel a stuck workflow (HTTP ${cancel.status}).`);
    }
  }

  const dispatch = await send(`${origin}${workflow}/dispatches`, {
    method: "POST",
    headers: { ...headers, "Content-Type": "application/json" },
    body: JSON.stringify({ ref: "main", inputs: { dry_run: false, external_timer: true } }),
    redirect: "manual",
    signal: AbortSignal.timeout(requestLimitMs),
  });
  if (dispatch.status === 204) {
    return { outcome: "dispatched" };
  }
  if (dispatch.status === 200 || dispatch.status === 201) {
    const { workflow_run_id: runId } = await dispatch.json();
    return { outcome: "dispatched", runId };
  }
  throw new Error(`GitHub rejected the workflow dispatch (HTTP ${dispatch.status}).`);
}

export default {
  async scheduled(_event, env) {
    const result = await dispatchPoll(env);
    console.log(JSON.stringify(result));
  },
};
