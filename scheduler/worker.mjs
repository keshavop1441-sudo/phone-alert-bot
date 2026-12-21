const origin = "https://api.github.com";
const workflow = "/repos/keshavop1441-sudo/phone-alert-bot/actions/workflows/alerts.yml";
const recentWindowMs = 20 * 60 * 1000;
const requestLimitMs = 8000;
const dispatchTitle = "Phone alerts (external timer)";
const stuckStatuses = ["in_progress", "queued", "pending", "waiting"];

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

  const workflowRuns = async (query) => {
    const response = await send(`${origin}${workflow}/runs?${query}`, {
      headers,
      redirect: "manual",
      signal: AbortSignal.timeout(requestLimitMs),
    });
    if (!response.ok) {
      throw new Error(`GitHub workflow lookup failed (HTTP ${response.status}).`);
    }
    const body = await response.json();
    if (!Array.isArray(body.workflow_runs)) {
      throw new Error("GitHub did not return recent workflow runs.");
    }
    return body.workflow_runs;
  };

  const clockSkewMs = 60 * 1000;
  const isRecent = (run) => {
    const created = Date.parse(run.created_at);
    return Number.isFinite(created) && created >= now - recentWindowMs && created <= now + clockSkewMs;
  };
  // A run is only stuck once it has been waiting, or running, longer than the window. An in-progress
  // run that queued behind the lock is judged by when it started, so a live poll is never cancelled
  // mid-send; a missing or future timestamp is never treated as stuck.
  const isStale = (run) => {
    const since = Date.parse(run.status === "in_progress" && run.run_started_at ? run.run_started_at : run.created_at);
    return Number.isFinite(since) && since < now - recentWindowMs;
  };
  const blocksDispatch = (run) => (
    run.event === "workflow_dispatch"
    && run.display_title === dispatchTitle
    && isRecent(run)
    && (run.status !== "completed" || run.conclusion === "success")
  );

  const recent = await workflowRuns("branch=main&per_page=10");
  if (recent.some(blocksDispatch)) {
    return { outcome: "skipped_recent_run" };
  }

  // A run waiting on the self-hosted runner can sit outside the latest page and
  // still hold the shared concurrency group. Cancel that lock before dispatching.
  const stuckPages = await Promise.all(stuckStatuses.map((status) => (
    workflowRuns(`branch=main&status=${status}&per_page=20`)
  )));
  const unfinished = [...recent, ...stuckPages.flat()];
  const seen = new Set();
  const cancels = [];
  for (const run of unfinished) {
    if (run.status === "completed" || !isStale(run) || !Number.isInteger(run.id) || seen.has(run.id)) {
      continue;
    }
    seen.add(run.id);
    cancels.push((async () => {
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
    })());
  }
  await Promise.all(cancels);
  if (unfinished.some(blocksDispatch)) {
    return { outcome: "skipped_recent_run" };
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
