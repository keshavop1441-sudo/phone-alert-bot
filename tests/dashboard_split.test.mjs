import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

const html = readFileSync(new URL("../dashboard.html", import.meta.url), "utf8");
const start = html.indexOf("function splitHeadlineAndDetail");
const end = html.indexOf("function extractDomain");
const splitHeadlineAndDetail = new Function(`${html.slice(start, end)}; return splitHeadlineAndDetail;`)();

test("em dash detail is the second line", () => {
  const split = splitHeadlineAndDetail("Nvidia unveils Rubin GPU — The new architecture ships next quarter.");
  assert.equal(split.headline, "Nvidia unveils Rubin GPU");
  assert.equal(split.detail, "The new architecture ships next quarter.");
});

test("U.S. is not a sentence break", () => {
  const text = "Nvidia has asked the U.S. Commerce Department for an export license. The decision covers H100 shipments.";
  const split = splitHeadlineAndDetail(text);
  assert.equal(split.headline, "Nvidia has asked the U.S. Commerce Department for an export license.");
  assert.equal(split.detail, "The decision covers H100 shipments.");
});

test("abbreviations do not break headlines and single-letter sentence starters split cleanly", () => {
  const split = splitHeadlineAndDetail("Nvidia Corp. reports $40B revenue. A second fab opens in Oct. 2026.");
  assert.equal(split.headline, "Nvidia Corp. reports $40B revenue.");
  assert.equal(split.detail, "A second fab opens in Oct. 2026.");
});

test("a thin card links the source when there is no second sentence", () => {
  assert.match(html, /createElement\("a"\)/);
  assert.match(html, /Full report on \$\{domain\}/);
  assert.match(html, /a\.source-domain:hover/);
});

test("a stale alerts response cannot replace a newer one is guarded in the page", () => {
  assert.match(html, /alertsLoadGen/);
  assert.match(html, /if \(gen !== alertsLoadGen\) return;/);
  assert.match(html, /addEventListener\("status"[\s\S]*loadAlerts\(\)/);
});
