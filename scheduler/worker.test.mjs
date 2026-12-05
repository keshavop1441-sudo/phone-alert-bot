import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { dispatchPoll } from "./worker.mjs";

const now = Date.parse("2026-11-27T16:17:00Z");
const fakeSecret = { GITHUB_ACTIONS_TOKEN: "fixture-token" };
const success = {
  status: "completed",
  conclusion: "success",
  event: "workflow_dispatch",
  display_title: "Phone alerts (external timer)",
};
const run = (offsetMinutes) => ({
  ...success,
  created_at: new Date(now + offsetMinutes * 60000).toISOString(),
});

function mockGitHub(runs, result = new Response(null, { status: 204 })) {
  const requests = [];
  const send = async (url, options) => {
    requests.push({ url: new URL(url), options });
    return requests.length === 1 ? Response.json({ workflow_runs: runs }) : result;
  };
  return { requests, send };
}

test("an empty or stale run list starts the live workflow on main", async () => {
  const github = mockGitHub([run(-61), { ...run(-2), event: "schedule", display_title: "Phone alerts" }]);
  const outcome = await dispatchPoll(fakeSecret, now, github.send);
  assert.deepEqual(outcome, { outcome: "dispatched" });
  assert.equal(github.requests.length, 2);
  assert.equal(github.requests[0].url.searchParams.get("branch"), "main");
  const send = github.requests[1];
  assert.equal(send.url.hostname, "api.github.com");
  assert.equal(send.options.method, "POST");
  assert.equal(github.requests[0].options.redirect, "manual");
  assert.equal(send.options.redirect, "manual");
  assert.deepEqual(JSON.parse(send.options.body), {
    ref: "main", inputs: { dry_run: false, external_timer: true },
  });
});

test("a recent success or an active dispatch prevents an overlapping run", async () => {
  for (const entry of [run(-5), { ...run(-10), status: "queued" }]) {
    const github = mockGitHub([entry]);
    assert.deepEqual(await dispatchPoll(fakeSecret, now, github.send), { outcome: "skipped_recent_run" });
    assert.equal(github.requests.length, 1);
  }
});

test("a stuck dispatch is cancelled before the next poll starts", async () => {
  const github = mockGitHub([{ ...run(-45), status: "queued", id: 77 }]);
  assert.deepEqual(await dispatchPoll(fakeSecret, now, github.send), { outcome: "dispatched" });
  assert.equal(github.requests.length, 3);
  assert.equal(github.requests[1].options.method, "POST");
  assert.equal(
    github.requests[1].url.pathname,
    "/repos/keshavop1441-sudo/phone-alert-bot/actions/runs/77/cancel",
  );
  assert.equal(github.requests[2].url.pathname, "/repos/keshavop1441-sudo/phone-alert-bot/actions/workflows/alerts.yml/dispatches");
});

test("a failed poll stays eligible for the next tick", async () => {
  const github = mockGitHub(
    [{ ...run(-7), conclusion: "failure" }],
    Response.json({ workflow_run_id: 12345 }),
  );
  assert.deepEqual(await dispatchPoll(fakeSecret, now, github.send), { outcome: "dispatched", runId: 12345 });
});

test("missing permissions and rejected dispatch fail without a blind retry", async () => {
  const unauthorized = async () => new Response("sensitive fixture response", { status: 403 });
  await assert.rejects(dispatchPoll(fakeSecret, now, unauthorized), {
    message: "GitHub workflow lookup failed (HTTP 403).",
  });
  const github = mockGitHub([], new Response("sensitive fixture response", { status: 422 }));
  await assert.rejects(dispatchPoll(fakeSecret, now, github.send), {
    message: "GitHub rejected the workflow dispatch (HTTP 422).",
  });
  assert.equal(github.requests.length, 2);
  await assert.rejects(dispatchPoll({}, now, unauthorized), {
    message: "The GitHub Actions secret is missing or invalid.",
  });
});

test("redirects from either GitHub endpoint stop at the original response", async () => {
  const redirect = () => new Response(null, {
    status: 302,
    headers: { Location: "https://example.invalid" },
  });
  const lookups = [];
  await assert.rejects(dispatchPoll(fakeSecret, now, async (url, options) => {
    lookups.push({ url, options });
    return redirect();
  }), { message: "GitHub workflow lookup failed (HTTP 302)." });
  assert.equal(lookups.length, 1);
  assert.equal(lookups[0].options.redirect, "manual");
  assert.equal(new URL(lookups[0].url).hostname, "api.github.com");

  const github = mockGitHub([], redirect());
  await assert.rejects(dispatchPoll(fakeSecret, now, github.send), {
    message: "GitHub rejected the workflow dispatch (HTTP 302).",
  });
  assert.equal(github.requests.length, 2);
  assert.equal(github.requests[1].options.redirect, "manual");
  assert.equal(github.requests[1].url.hostname, "api.github.com");
});

test("the timer is private and reserves two minutes per slot under the free ceiling", () => {
  const config = JSON.parse(readFileSync(new URL("./wrangler.jsonc", import.meta.url), "utf8"));
  assert.equal(config.workers_dev, false);
  assert.equal(config.preview_urls, false);
  assert.deepEqual(config.triggers.crons, ["11 * * * *", "41 14-19 * * MON-FRI"]);
  assert.equal(2 * (31 * 24 + 23 * 6), 1764);
});
