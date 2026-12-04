// @vitest-environment jsdom
// BUG-032: the session token is renewed during a discussion, so a session longer than the
// token TTL (15 minutes) never loses it mid-way.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { App, RENEW_RETRY_MS, tokenExpiryMs } from "../src/app";
import { M } from "../src/messages.it";
import { Bridge } from "../src/bridge";

const b64url = (o: unknown) =>
  btoa(JSON.stringify(o)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
/** An unsigned token with only the claims the UI reads (the server verifies the real ones). */
let serverSkewMs = 0; // the server's clock minus the (fake) client clock
const serverNow = () => Date.now() + serverSkewMs;
const jwt = (expInS: number, tag: string) =>
  `${b64url({ alg: "HS256" })}.${b64url({ exp: Math.floor(serverNow() / 1000) + expInS, tag })}.sig`;
const dated = (body: unknown, status = 200) =>
  Response.json(body, { status, headers: { Date: new Date(serverNow()).toUTCString() } });

type Reply = Response | Error | (() => Response);

function rig(renewals: Reply[], start?: () => Response) {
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
        if (typeof next === "function") return next(); // minted when asked, as the server does
        return next ?? new Response("{}", { status: 500 });
      }
      if (url.endsWith("/turns")) return Response.json({ turn_no: 3 }, { status: 202 });
      if (url === "/api/sessions" && start) return start();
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

beforeEach(() => {
  vi.useFakeTimers();
  serverSkewMs = 0;
  (globalThis as unknown as { ResizeObserver: unknown }).ResizeObserver = class {
    observe() {}
  };
});
afterEach(() => vi.useRealTimers());

const visible = () => document.dispatchEvent(new Event("visibilitychange"));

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

  it("schedules on the server's clock: a client clock 20 minutes ahead still renews", async () => {
    serverSkewMs = -20 * 60_000;
    const first = jwt(900, "A");
    const { calls, internals } = rig([Response.json({ token: jwt(1800, "B") })], () =>
      dated({ session_id: "S1", token: first }, 202),
    );
    internals.state = { name: "starting" };
    await (internals as unknown as { startSession: () => Promise<void> }).startSession();
    expect(internals.token).toBe(first);
    await vi.advanceTimersByTimeAsync(601_000);
    expect(renewCalls(calls)).toHaveLength(1);
  });

  it("a tab back in view runs the renewal it slept through", async () => {
    const fresh = jwt(1800, "B");
    const { a, calls, internals } = rig([Response.json({ token: fresh })]);
    a.start();
    internals.setSessionToken(jwt(900, "A"));
    vi.setSystemTime(Date.now() + 700_000); // the tab was frozen: its timer has not fired
    visible();
    await vi.advanceTimersByTimeAsync(0);
    expect(renewCalls(calls)).toHaveLength(1);
    expect(internals.token).toBe(fresh);
  });

  it("a token that lapsed while the tab slept asks for a reload, once", async () => {
    const { a, calls, internals } = rig([]);
    a.start();
    internals.setSessionToken(jwt(900, "A"));
    vi.setSystemTime(Date.now() + 1_000_000);
    visible();
    visible();
    await vi.advanceTimersByTimeAsync(0);
    expect(renewCalls(calls)).toEqual([]);
    expect(a.status.textContent).toBe(M.reloadToContinue);
    expect(a.live.announcements).toBe(1);
  });

  it("a refused renewal of an open session asks for a reload", async () => {
    const { a, internals } = rig([new Response("{}", { status: 401 })]);
    internals.setSessionToken(jwt(900, "A"));
    await vi.advanceTimersByTimeAsync(601_000);
    expect(a.status.textContent).toBe(M.reloadToContinue);
  });

  it("near the deadline a renewal that cannot extend the token does not loop", async () => {
    // the server caps every token at deadline + grace: the same exp comes back each time
    const exp = Math.floor(Date.now() / 1000) + 300;
    const capped = () => `${b64url({ alg: "HS256" })}.${b64url({ exp })}.sig`;
    const { calls, internals } = rig(Array.from({ length: 20 }, () => Response.json({ token: capped() })));
    internals.setSessionToken(capped());
    await vi.advanceTimersByTimeAsync(300_000);
    expect(renewCalls(calls).length).toBeLessThanOrEqual(3);
  });

  it("60-second tokens keep renewing until the deadline", async () => {
    // review: a TTL below RENEW_MIN_MS renews at two thirds of its lifetime, every time
    const { calls, internals } = rig(Array.from({ length: 20 }, () => () => Response.json({ token: jwt(60, "B") })));
    (internals as unknown as { deadline: number }).deadline = Date.now() + 600_000;
    internals.setSessionToken(jwt(60, "A"));
    await vi.advanceTimersByTimeAsync(200_000);
    expect(renewCalls(calls).length).toBeGreaterThanOrEqual(4);
    expect((tokenExpiryMs(internals.token) ?? 0) - Date.now()).toBeGreaterThan(0);
  });

  it("with the deadline known, a token capped at it is the last renewal", async () => {
    const deadline = Date.now() + 240_000;
    const capped = () => `${b64url({ alg: "HS256" })}.${b64url({ exp: Math.floor(deadline / 1000) + 60 })}.sig`;
    const { calls, internals } = rig(Array.from({ length: 20 }, () => Response.json({ token: capped() })));
    (internals as unknown as { deadline: number }).deadline = deadline;
    internals.setSessionToken(jwt(200, "A"));
    await vi.advanceTimersByTimeAsync(300_000);
    expect(renewCalls(calls)).toHaveLength(1);
  });

  it("a deadline moved while a renewal is in flight is followed once it answers", async () => {
    // review: the capped answer to a renewal sent before the extension is renewed again
    const old = Date.now() + 400_000; // the 330 s token ends before it: renewed at 220 s
    const capped = `${b64url({ alg: "HS256" })}.${b64url({ exp: Math.floor(old / 1000) + 60 })}.sig`;
    let answer: (r: Response) => void = () => {};
    const pending = new Promise<Response>((res) => (answer = res));
    const fresh = jwt(900, "C");
    const { calls, internals } = rig([pending as unknown as Response, Response.json({ token: fresh })]);
    const i = internals as unknown as { deadline: number; applyState: (v: unknown) => void };
    i.deadline = old;
    internals.setSessionToken(jwt(330, "A"));
    await vi.advanceTimersByTimeAsync(221_000); // the renewal is sent, not answered
    expect(renewCalls(calls)).toHaveLength(1);
    i.applyState({ state: "ACTIVE", deadline_at: new Date(Date.now() + 900_000).toISOString(), server_now: null, close_reason: null });
    answer(Response.json({ token: capped }));
    await vi.advanceTimersByTimeAsync(170_000); // capped at 460 s: renewed at two thirds of it
    expect(renewCalls(calls)).toHaveLength(2);
    expect(internals.token).toBe(fresh);
  });

  it("a later deadline renews a token whose renewals had stopped", async () => {
    // review: capped at the old deadline, the renewals stop; extra time moves the deadline
    const exp = Math.floor(Date.now() / 1000) + 300;
    const capped = () => `${b64url({ alg: "HS256" })}.${b64url({ exp })}.sig`;
    const fresh = jwt(900, "C");
    const { calls, internals } = rig([Response.json({ token: capped() }), Response.json({ token: fresh })]);
    internals.setSessionToken(capped());
    await vi.advanceTimersByTimeAsync(200_000);
    expect(renewCalls(calls)).toHaveLength(1); // the capped answer: no further renewal armed
    (internals as unknown as { applyState: (v: unknown) => void }).applyState({
      state: "ACTIVE",
      deadline_at: new Date(Date.now() + 900_000).toISOString(),
      server_now: null,
      close_reason: null,
    });
    await vi.advanceTimersByTimeAsync(80_000);
    expect(renewCalls(calls)).toHaveLength(2);
    expect(internals.token).toBe(fresh);
  });

  it("a visible tab whose token runs out with no renewal left asks for a reload", async () => {
    // review: a failed renewal with no time for a retry; the page stays in view
    const { a, calls, internals } = rig([new Response("{}", { status: 503 })]);
    a.start();
    internals.setSessionToken(jwt(60, "A"));
    await vi.advanceTimersByTimeAsync(41_000);
    expect(renewCalls(calls)).toHaveLength(1);
    expect(a.status.textContent).not.toBe(M.reloadToContinue);
    await vi.advanceTimersByTimeAsync(40_000); // past the expiry, next tick
    expect(a.status.textContent).toBe(M.reloadToContinue);
  });

  it("60-second tokens keep renewing before the deadline is known", async () => {
    // review: during preparation (up to VEKTRA_ASSESS_START_T_S) the UI has no deadline yet
    const { calls, internals } = rig(Array.from({ length: 20 }, () => () => Response.json({ token: jwt(60, "B") })));
    internals.setSessionToken(jwt(60, "A"));
    await vi.advanceTimersByTimeAsync(200_000);
    expect(renewCalls(calls).length).toBeGreaterThanOrEqual(4);
    expect((tokenExpiryMs(internals.token) ?? 0) - Date.now()).toBeGreaterThan(0);
  });

  it("in OUTAGE a token past the stored deadline still renews, up to the server's cap", async () => {
    // review: the stored deadline lacks the outage credit the server grants the token
    const cap = Math.floor(Date.now() / 1000) + 400; // deadline + what is left of C, + grace
    const capped = () => `${b64url({ alg: "HS256" })}.${b64url({ exp: cap })}.sig`;
    const { calls, internals } = rig(Array.from({ length: 20 }, () => () => Response.json({ token: capped() })));
    internals.state = { name: "outage" };
    (internals as unknown as { deadline: number }).deadline = Date.now() + 60_000;
    internals.setSessionToken(jwt(120, "A")); // already past the stored deadline
    await vi.advanceTimersByTimeAsync(81_000);
    expect(renewCalls(calls)).toHaveLength(1);
    expect(tokenExpiryMs(internals.token)).toBe(cap * 1000);
    await vi.advanceTimersByTimeAsync(400_000); // the cap does not move: no loop
    expect(renewCalls(calls).length).toBeLessThanOrEqual(2);
  });

  it("a capped answer that did not move exp still renews when the deadline moved in flight", async () => {
    // review: no deadline known when sent, the answer's exp equals the old one
    const exp = Math.floor(Date.now() / 1000) + 300;
    const same = `${b64url({ alg: "HS256" })}.${b64url({ exp })}.sig`;
    let answer: (r: Response) => void = () => {};
    const pending = new Promise<Response>((res) => (answer = res));
    const fresh = jwt(900, "C");
    const { calls, internals } = rig([pending as unknown as Response, Response.json({ token: fresh })]);
    internals.setSessionToken(same);
    await vi.advanceTimersByTimeAsync(201_000);
    expect(renewCalls(calls)).toHaveLength(1);
    (internals as unknown as { applyState: (v: unknown) => void }).applyState({
      state: "ACTIVE", deadline_at: new Date(Date.now() + 900_000).toISOString(), server_now: null, close_reason: null,
    });
    answer(Response.json({ token: same }));
    await vi.advanceTimersByTimeAsync(80_000);
    expect(renewCalls(calls)).toHaveLength(2);
    expect(internals.token).toBe(fresh);
  });

  it("an outage that starts while a renewal is in flight keeps the renewal going", async () => {
    // review: the answer is capped at the pre-outage deadline; the next one gets the credit
    const exp = Math.floor(Date.now() / 1000) + 300;
    const same = `${b64url({ alg: "HS256" })}.${b64url({ exp })}.sig`;
    let answer: (r: Response) => void = () => {};
    const pending = new Promise<Response>((res) => (answer = res));
    const credited = jwt(900, "C");
    const { calls, internals } = rig([pending as unknown as Response, Response.json({ token: credited })]);
    // no deadline read yet: a token capped at deadline + grace answers with the same exp
    internals.setSessionToken(same);
    await vi.advanceTimersByTimeAsync(201_000);
    expect(renewCalls(calls)).toHaveLength(1);
    (internals as unknown as { dispatch: (a: unknown) => void }).dispatch({ type: "outage_start" });
    expect(internals.state.name).toBe("outage"); // outage_start while the request is out
    answer(Response.json({ token: same }));
    await vi.advanceTimersByTimeAsync(80_000);
    expect(renewCalls(calls)).toHaveLength(2);
    expect(internals.token).toBe(credited);
  });

  it("a renewal sent in one outage and answered in the next keeps going", async () => {
    // review: compare the outage the request saw with the current one, not "was it in OUTAGE"
    const exp = Math.floor(Date.now() / 1000) + 300;
    const same = `${b64url({ alg: "HS256" })}.${b64url({ exp })}.sig`;
    let answer: (r: Response) => void = () => {};
    const pending = new Promise<Response>((res) => (answer = res));
    const credited = jwt(900, "C");
    const { calls, internals } = rig([pending as unknown as Response, Response.json({ token: credited })]);
    const d = (internals as unknown as { dispatch: (a: unknown) => void }).dispatch.bind(internals);
    d({ type: "outage_start" });
    internals.setSessionToken(same);
    await vi.advanceTimersByTimeAsync(201_000); // sent during the first outage
    expect(renewCalls(calls)).toHaveLength(1);
    d({ type: "outage_end" });
    d({ type: "outage_start" }); // a second outage before the answer
    answer(Response.json({ token: same }));
    await vi.advanceTimersByTimeAsync(80_000);
    expect(renewCalls(calls)).toHaveLength(2);
    expect(internals.token).toBe(credited);
  });
});
