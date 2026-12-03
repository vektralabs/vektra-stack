// @vitest-environment jsdom
// BUG-032: the session token is renewed during a discussion, so a session longer than the
// token TTL (15 minutes) never loses it mid-way.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { App, RENEW_RETRY_MS, tokenExpiryMs } from "../src/app";
import { Bridge } from "../src/bridge";

const b64url = (o: unknown) =>
  btoa(JSON.stringify(o)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
/** An unsigned token with only the claims the UI reads (the server verifies the real ones). */
const jwt = (expInS: number, tag: string) =>
  `${b64url({ alg: "HS256" })}.${b64url({ exp: Math.floor(Date.now() / 1000) + expInS, tag })}.sig`;

type Reply = Response | Error;

function rig(renewals: Reply[]) {
  const calls: string[] = [];
  const root = document.createElement("main");
  document.body.replaceChildren(root);
  const a = new App(
    { site: "s", parentOrigin: "https://m.example", apiBase: "/api" },
    new Bridge({ parent: { postMessage: () => {} }, addEventListener: () => {} }, "https://m.example"),
    root,
    (async (url: string, init: RequestInit) => {
      const auth = (init.headers as Record<string, string>).Authorization;
      calls.push(`${init.method ?? "GET"} ${url} ${auth}`);
      if (url.endsWith("/token")) {
        const next = renewals.shift();
        if (next instanceof Error) throw next;
        return next ?? new Response("{}", { status: 500 });
      }
      if (url.endsWith("/turns")) return Response.json({ turn_no: 3 }, { status: 202 });
      return new Promise<Response>(() => {});
    }) as unknown as typeof fetch,
  );
  const internals = a as unknown as {
    state: { name: string };
    sid: string;
    token: string | null;
    setSessionToken: (t: string) => void;
  };
  internals.state = { name: "active" };
  internals.sid = "S1";
  return { a, calls, internals };
}

const renewCalls = (calls: string[]) => calls.filter((c) => c.includes("/token"));

beforeEach(() => vi.useFakeTimers());
afterEach(() => vi.useRealTimers());

describe("BUG-032 session token renewal", () => {
  it("reads the expiry of a token, and nothing from a malformed one", () => {
    expect(tokenExpiryMs(jwt(900, "a"))).toBeGreaterThan(Date.now());
    expect(tokenExpiryMs("not-a-token")).toBeNull();
    expect(tokenExpiryMs(null)).toBeNull();
  });

  it("renews before the 15-minute token expires and sends the next turn with the new one", async () => {
    const fresh = jwt(900 + 600, "B");
    const { calls, internals } = rig([Response.json({ token: fresh, expires_at: "x" })]);
    const first = jwt(900, "A");
    internals.setSessionToken(first);
    await vi.advanceTimersByTimeAsync(599_000);
    expect(renewCalls(calls)).toEqual([]);
    await vi.advanceTimersByTimeAsync(2_000); // two thirds of 900 s
    expect(renewCalls(calls)).toEqual([`POST /api/sessions/S1/token Bearer ${first}`]);
    expect(internals.token).toBe(fresh);
    // minute 16 of a 20-minute discussion: the turn goes out with the renewed token
    await vi.advanceTimersByTimeAsync(360_000);
    const a = (internals as unknown as { sendTurn: () => Promise<void>; chat: { composer: HTMLTextAreaElement } });
    a.chat.composer.value = "una domanda";
    await a.sendTurn();
    const turn = calls.find((c) => c.includes("/turns"));
    expect(turn).toBe(`POST /api/sessions/S1/turns Bearer ${fresh}`);
  });

  it("retries a renewal the network lost, while the token is still valid", async () => {
    const fresh = jwt(1800, "B");
    const { calls, internals } = rig([new TypeError("offline"), Response.json({ token: fresh })]);
    internals.setSessionToken(jwt(900, "A"));
    await vi.advanceTimersByTimeAsync(601_000);
    expect(renewCalls(calls)).toHaveLength(1);
    await vi.advanceTimersByTimeAsync(RENEW_RETRY_MS);
    expect(renewCalls(calls)).toHaveLength(2);
    expect(internals.token).toBe(fresh);
  });

  it("stops after a refusal: a revoked or closed session is not renewed in a loop", async () => {
    const { calls, internals } = rig([new Response("{}", { status: 401 })]);
    internals.setSessionToken(jwt(900, "A"));
    await vi.advanceTimersByTimeAsync(900_000);
    expect(renewCalls(calls)).toHaveLength(1);
  });

  it("renews nothing once the session is closed", async () => {
    const { calls, internals } = rig([]);
    internals.setSessionToken(jwt(900, "A"));
    internals.state = { name: "closed" };
    internals.token = null;
    await vi.advanceTimersByTimeAsync(900_000);
    expect(renewCalls(calls)).toEqual([]);
  });

  it("a token close to the deadline renews again before it ends", async () => {
    // a short session: the token ends at deadline + grace (here 3 minutes), renewed at 2 min
    const { calls, internals } = rig([Response.json({ token: jwt(60, "B") })]);
    internals.setSessionToken(jwt(180, "A"));
    await vi.advanceTimersByTimeAsync(121_000);
    expect(renewCalls(calls)).toHaveLength(1);
  });
});
