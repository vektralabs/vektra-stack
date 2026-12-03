// Study suggestion in the widget (FEAT-038, ADR-0034): the adapter call, the "hide" preference,
// and the rating call. Runs the real modules against a stubbed fetch and storage.
import { test } from "node:test";
import assert from "node:assert/strict";
import { canRate, fetchSuggestion, isHidden, markHidden, rateOnce } from "../src/suggestion.js";
import { ApiClient } from "../src/api-client.js";
import { buildStyles } from "../src/styles.js";

const json = (status, body) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });

test("a suggestion from the adapter is passed through", async () => {
  const calls = [];
  const fetchImpl = async (url, init) => {
    calls.push({ url, init });
    return json(200, {
      suggestion: "Ripassa Bandura [1].",
      sources: [{ n: 1, document_name: "slide.pdf" }],
      rating_ref: "ref",
    });
  };
  const s = await fetchSuggestion("/blocks/vektra/suggestion.php?x=1", { fetchImpl });
  assert.deepEqual(s, {
    text: "Ripassa Bandura [1].",
    sources: [{ n: 1, document_name: "slide.pdf" }],
    ratingRef: "ref",
    showSources: true,
  });
  assert.equal(calls[0].init.method, "POST");
  assert.equal(calls[0].init.credentials, "same-origin");
  assert.equal(calls[0].init.body, "{}"); // the browser sends no results at all
});

for (const [name, fetchImpl] of [
  ["a null suggestion", async () => json(200, { suggestion: null, sources: [] })],
  ["an empty suggestion", async () => json(200, { suggestion: "  " })],
  ["an HTTP error", async () => json(500, { suggestion: "x" })],
  ["a network error", async () => { throw new TypeError("offline"); }],
  ["a body that is not JSON", async () => new Response("<html>", { status: 200 })],
]) {
  test(`${name} means no lightbulb and no error`, async () => {
    assert.equal(await fetchSuggestion("/s", { fetchImpl }), null);
  });
}

test("the server's show_sources hint is passed through", async () => {
  const fetchImpl = async () =>
    json(200, { suggestion: "x [1]", sources: [{ n: 1 }], show_sources: false });
  const s = await fetchSuggestion("/s", { fetchImpl });
  assert.equal(s.showSources, false);
});

test("hide is remembered per course, and blocked storage breaks nothing", () => {
  const store = new Map();
  const storage = {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, v),
  };
  assert.equal(isHidden("C1", storage), false);
  markHidden("C1", storage);
  assert.equal(isHidden("C1", storage), true);
  assert.equal(isHidden("C2", storage), false);
  const blocked = {
    getItem: () => { throw new Error("denied"); },
    setItem: () => { throw new Error("denied"); },
  };
  assert.equal(isHidden("C1", blocked), false);
  assert.doesNotThrow(() => markHidden("C1", blocked));
});

test("a rating goes to Vektra with the dashboard token, once", async () => {
  const calls = [];
  globalThis.fetch = async (url, init = {}) => {
    calls.push({ url, init });
    return new Response(null, { status: 204 });
  };
  const client = new ApiClient("https://vektra.test/", "tok", "C1");
  assert.equal(await client.rateSuggestion("ref", "up"), true);
  assert.equal(calls[0].url, "https://vektra.test/api/v1/learn/suggestions/rating");
  assert.equal(calls[0].init.headers.Authorization, "Bearer tok");
  assert.deepEqual(JSON.parse(calls[0].init.body), { rating_ref: "ref", rating: "up" });
});

test("a refused rating reports false", async () => {
  globalThis.fetch = async () => json(400, { error: { code: "ERR-LEARN-009" } });
  const client = new ApiClient("https://vektra.test", "tok", "C1");
  assert.equal(await client.rateSuggestion("ref", "down"), false);
});

test("a localStorage getter that throws (storage denied) breaks nothing", () => {
  const desc = Object.getOwnPropertyDescriptor(globalThis, "localStorage");
  Object.defineProperty(globalThis, "localStorage", {
    configurable: true,
    get() {
      throw new Error("SecurityError");
    },
  });
  try {
    assert.equal(isHidden("C1"), false);
    assert.doesNotThrow(() => markHidden("C1"));
  } finally {
    if (desc) Object.defineProperty(globalThis, "localStorage", desc);
    else delete globalThis.localStorage;
  }
});

test("the text 'hide' button gets a real line height (the icon buttons use 0)", () => {
  for (const theme of ["light", "dark"]) {
    const css = buildStyles(theme);
    const rule = css.match(/\.vektra-chat-msg-action\.vektra-chat-suggestion-hide \{([^}]*)\}/);
    assert.ok(rule, theme);
    assert.match(rule[1], /line-height: 1\.3/);
    assert.match(rule[1], /white-space: nowrap/);
  }
});

test("the thumbs have a 24 px target (WCAG 2.5.8)", () => {
  const css = buildStyles("light");
  const rule = css.match(/\.vektra-chat-msg-action\.vektra-chat-suggestion-rate \{([^}]*)\}/);
  assert.ok(rule);
  assert.match(rule[1], /min-width: 24px/);
  assert.match(rule[1], /min-height: 24px/);
});

// a bubble's controls as rateOnce sees them: records what it was told to show
const view = () => {
  const v = { enabled: [], thanked: 0 };
  v.setEnabled = (on) => v.enabled.push(on);
  v.thank = () => {
    v.thanked += 1;
  };
  return v;
};

test("a bubble redrawn while a rating is pending starts disabled and gets the outcome", async () => {
  let resolve;
  const s = { onRate: () => new Promise((r) => (resolve = r)) };
  const first = view();
  s.view = first;
  const pending = rateOnce(s, "up");
  assert.deepEqual(first.enabled, [false]);
  // "New chat", then the lightbulb: the new bubble reads the state when it is drawn
  assert.equal(canRate(s), false);
  const second = view();
  s.view = second;
  assert.equal(await rateOnce(s, "down"), false, "no second request while one is pending");
  resolve(true);
  assert.equal(await pending, true);
  assert.equal(second.thanked, 1, "the thanks go to the bubble on screen");
  assert.equal(first.thanked, 0);
  assert.equal(canRate(s), false);
});

test("a failed rating re-enables the bubble on screen so the student can retry", async () => {
  let resolve;
  const s = { onRate: () => new Promise((r) => (resolve = r)) };
  s.view = view();
  const pending = rateOnce(s, "up");
  const second = view();
  s.view = second;
  resolve(false);
  assert.equal(await pending, false);
  assert.deepEqual(second.enabled, [true]);
  assert.equal(canRate(s), true);
});

test("a rating call that throws counts as a failure", async () => {
  const s = {
    onRate: async () => {
      throw new Error("offline");
    },
  };
  s.view = view();
  assert.equal(await rateOnce(s, "up"), false);
  assert.deepEqual(s.view.enabled, [false, true]);
  assert.equal(canRate(s), true);
});
