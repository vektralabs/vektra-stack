// The discussion UI controller (plan 9): wires the bridge, the state machine, the API calls,
// the event stream and the views. Tokens live in this closure only (no storage, no URL, no log).
import { Bridge, type InboundMessage } from "./bridge";
import type { PageConfig } from "./main";
import { M } from "./messages.it";
import { consume, type SseEvent } from "./sse";
import { INITIAL, reduce, type Action, type UiState } from "./state";
import { ChatView, type Turn } from "./views/chat";
import { ClosingView, saveBlob } from "./views/closing";
import { ConfirmDialog, ControlsView, copyText, minutesLeft } from "./views/controls";
import { h, LiveRegion } from "./views/dom";

/** The file name the server chose (BR-016: identifiers only), from its ASCII
 *  ``filename=`` parameter; anything unexpected falls back to a fixed name. */
export function transcriptFileName(disposition: string | null): string {
  const m = /filename="([A-Za-z0-9_.-]{1,120}\.html)"/.exec(disposition ?? "");
  return m ? m[1] : "trascrizione.html";
}

/** The closed reason a configuration refusal carries (outage, Start rollback). */
export const SERVICE_MISCONFIGURED = "service_misconfigured";

/** The events that report a state the snapshot may already show (filtered by their ``at``). */
const STATE_EVENTS: ReadonlySet<string> = new Set(["outage_start", "outage_end"]);

/** A database timestamp (ISO 8601, up to microseconds, with an offset) in microseconds since the
 *  epoch, compared exactly (``Date.parse`` keeps milliseconds only); null if it is not one. */
export function dbMicros(iso: unknown): number | null {
  if (typeof iso !== "string") return null;
  const m = /^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,6}))?(Z|[+-]\d{2}:\d{2})$/.exec(iso);
  if (!m) return null;
  const s = Date.parse(m[1] + m[3]);
  return Number.isNaN(s) ? null : s * 1000 + Number((m[2] ?? "").padEnd(6, "0"));
}

/** How long the closing screen waits for the parent's download token. */
export const DOWNLOAD_TIMEOUT_MS = 10_000;

/** BUG-032: a session token is renewed once this share of its lifetime has passed, so a
 *  discussion longer than the token TTL never loses it; a failed renewal is retried after
 *  ``RENEW_RETRY_MS`` while the token is still valid. */
export const RENEW_AT_SHARE = 2 / 3;
export const RENEW_RETRY_MS = 30_000;
/** Renewals are spaced at least this much while the token's lifetime allows it (a shorter
 *  token, as with a 60 s TTL, renews at ``RENEW_AT_SHARE`` of what it has left). Two rules
 *  keep it from looping near the deadline, where the server caps every token at deadline +
 *  grace: outside OUTAGE a token that reaches the session deadline is not renewed, and a
 *  renewal that does not move ``exp`` at all is the last; a later deadline re-arms it. */
export const RENEW_MIN_MS = 60_000;

/** The ``exp`` of a JWT in milliseconds (the server's clock), or null. Read only to schedule
 *  the renewal: the server verifies every token, the UI never trusts a claim. */
export function tokenExpiryMs(token: string | null): number | null {
  const part = token?.split(".")[1];
  if (!part) return null;
  try {
    const json = atob(part.replace(/-/g, "+").replace(/_/g, "/"));
    const exp = (JSON.parse(json) as { exp?: unknown }).exp;
    return typeof exp === "number" && Number.isFinite(exp) ? exp * 1000 : null;
  } catch {
    return null;
  }
}

/** What a snapshot says of the session's state: ``GET /sessions/{sid}`` or the stream's
 *  opening ``state`` (whose ``reason`` is ``outage_reason`` here). */
interface SnapshotState {
  state: string;
  close_reason: string | null;
  deadline_at: string | null;
  server_now: string;
  remaining_s?: number; // frozen at the outage start while in OUTAGE
  outage_reason?: string; // OUTAGE only: provider_unavailable | service_misconfigured
}

interface SessionView extends SnapshotState {
  session_id: string;
  reply_pending: boolean;
  turns: Turn[];
  token?: string;
}

/** The error code of an error envelope (``{"error": ...}`` or ``{"detail": {"error": ...}}``). */
async function errorCode(r: Response): Promise<string | null> {
  try {
    const body = (await r.json()) as { error?: { code?: string }; detail?: { error?: { code?: string } } };
    return (body.error ?? body.detail?.error)?.code ?? null;
  } catch {
    return null;
  }
}

type Details = { reason?: string; rating?: string };
type Envelope = { details?: Details };

/** The ``details`` of an error envelope, or an empty object. */
async function errorDetails(r: Response): Promise<Details> {
  try {
    const body = (await r.json()) as { error?: Envelope; detail?: { error?: Envelope } };
    return (body.error ?? body.detail?.error)?.details ?? {};
  } catch {
    return {};
  }
}

/** The rating a 409 ``already_rated`` reports (the one the reply has), or null if unknown. */
function ratingOf(d: Details): "up" | "down" | null {
  return d.rating === "up" || d.rating === "down" ? d.rating : null;
}

export class App {
  private state: UiState = INITIAL;
  private token: string | null = null; // the session (or pre-session) token, memory only
  private renewTimer: ReturnType<typeof setTimeout> | undefined; // BUG-032: next renewal
  private renewing = false; // a renewal request is in flight
  private renewDue: number | null = null; // when it should fire (local clock), see onVisible
  private sid: string | null = null;
  private closedAt: Date | null = null;
  private deadline: number | null = null;
  private clockOffset = 0; // server time - local time, ms
  private abort = new AbortController();
  private pendingDownload: string | null = null;
  private downloadTimer: ReturnType<typeof setTimeout> | undefined; // the pending request's
  private bannerTimer: ReturnType<typeof setTimeout> | undefined; // hides the recovery text
  private outages = 0; // times the screen entered OUTAGE (BUG-032: which outage a renewal saw)
  private stateEvents = 0; // outage_start / outage_end received: a read older than one loses
  private replyPending = false; // the server owes a reply to the last student turn
  private readsIssued = 0; // GET /sessions/{sid} reads started, in order
  private readApplied = 0; // the newest read applied to the screen
  private lastTurnNo = 0; // the highest turn number on screen from a snapshot
  // the newest applied snapshot's server_now (database clock, microseconds): the stream replays
  // its ring when it opens, and a state event read before it is already on screen
  private snapshotAt: number | null = null;
  private shownMinutes: number | null = null; // the time left on screen (showTime)
  /** Waits between the attempts to read the session once it is committed (tests shorten it). */
  snapshotRetryMs = [1000, 3000];
  /** How long a close without its reason waits for the stream's closed event (tests shorten it). */
  closeReasonWaitMs = 3000;
  private closedNoticed = false;
  private closeWait: ReturnType<typeof setTimeout> | undefined;
  readonly live = new LiveRegion(M.statusLive);
  readonly status = h("p", { class: "status", id: "status", tabindex: "-1" });
  readonly banner = h("div", { class: "banner", role: "region", "aria-label": M.outage, hidden: true });
  readonly chat: ChatView;
  readonly controls: ControlsView;
  // FEAT-034: a thumbs up is final, so it is asked once, as the REQ-103 flag was
  readonly rateDialog = new ConfirmDialog(
    "rate-confirm",
    M.rateUpConfirm,
    M.rateUpConfirmText,
    M.rateUpYes,
    M.confirmNo,
  );
  private readonly main: HTMLElement;

  constructor(
    private readonly cfg: PageConfig,
    private readonly bridge: Bridge,
    root: HTMLElement,
    private readonly fetchImpl: typeof fetch = (...a) => fetch(...a),
    private readonly maxChars: number = cfg.maxMessageChars ?? 2000,
  ) {
    this.chat = new ChatView(
      {
        copy: (turn, button) => {
          const target = button.closest("article") as HTMLElement;
          void copyText(turn.text, target).then((ok) => ok && this.live.say(M.copied));
        },
        rateUp: (turn, article) => void this.rateUp(turn, article),
        // a thumbs down is the next message: the reason box opens over the composer
        contest: (turn, article) => {
          if (this.state.name !== "active" && this.state.name !== "outage") return;
          this.chat.startContest(turn, article.querySelector("button.rate-down"));
        },
      },
      this.live,
      maxChars,
    );
    this.controls = new ControlsView(
      () => void this.retry(),
      () => void this.finish(),
    );
    this.chat.send.addEventListener("click", () => void this.sendTurn());
    this.main = root;
    root.replaceChildren(
      h("h1", { class: "title", text: M.title }),
      this.status,
      this.banner,
      this.live.el,
      this.rateDialog.dialog,
    );
    this.setStatus(M.waiting);
    setInterval(() => this.tick(), 15_000);
  }

  start(): void {
    this.bridge.listen((m) => void this.onMessage(m));
    // a frozen or throttled tab (phone in the background, laptop asleep) fires timers late:
    // back in view, a renewal that is due runs at once, a lapsed token says so
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible") this.onVisible();
    });
    this.bridge.watchHeight(this.main);
    this.bridge.send({ v: 1, type: "vektra-assess-ready" });
  }

  private dispatch(a: Action): void {
    const before = this.state;
    this.state = reduce(this.state, a);
    if (this.state.name === "outage" && before.name !== "outage") this.outages++;
    if (this.state !== before) this.render(before);
  }

  private setStatus(text: string): void {
    this.status.textContent = text;
  }

  private headers(): Record<string, string> {
    return { Authorization: `Bearer ${this.token ?? ""}` };
  }

  private async onMessage(m: InboundMessage): Promise<void> {
    if (m.type === "vektra-assess-unavailable") return this.dispatch({ type: "unavailable" });
    if (m.type === "vektra-assess-download-token") {
      if (m.tid === this.pendingDownload) await this.downloadWith(m.tid, m.token);
      return;
    }
    if (this.state.name !== "awaiting_handoff") return; // one hand-off per page
    this.token = m.token;
    this.dispatch({ type: "handoff", mode: m.mode });
    if (m.mode === "start") await this.startSession();
    else await this.resume(m.sid ?? (await this.openSessionId()));
  }

  private async startSession(): Promise<void> {
    let r: Response;
    try {
      r = await this.fetchImpl(`${this.cfg.apiBase}/sessions`, {
        method: "POST",
        headers: this.headers(),
      });
    } catch {
      return this.dispatch({ type: "unavailable" });
    }
    if (r.status !== 202) {
      this.token = null;
      return this.dispatch({ type: r.status === 503 ? await this.capacityOr(r) : "unavailable" });
    }
    this.noteServerDate(r);
    let body: { session_id: string; token: string };
    try {
      body = (await r.json()) as { session_id: string; token: string };
    } catch {
      // accepted, but its answer was lost: the server is preparing the session, so the
      // student resumes it by reloading (the plugin then mints for a resume)
      this.token = null;
      this.dispatch({ type: "unavailable" });
      return this.setStatus(M.reloadToResume);
    }
    this.sid = body.session_id;
    this.setSessionToken(body.token);
    this.dispatch({ type: "start_accepted" });
    this.openStream();
  }

  /** The session is committed: show it only once its snapshot (opening, deadline, turns) is
   *  loaded, retrying a failed read; if every attempt fails the discussion is unavailable
   *  (reloading resumes it), never an empty open conversation. */
  private async loadCommitted(): Promise<void> {
    for (let attempt = 0; ; attempt++) {
      if (await this.refresh()) return this.dispatch({ type: "committed" });
      if (this.state.name === "closed") return;
      if (attempt >= this.snapshotRetryMs.length) return this.dispatch({ type: "unavailable" });
      await new Promise((r) => setTimeout(r, this.snapshotRetryMs[attempt]));
    }
  }

  private async capacityOr(r: Response): Promise<"capacity_refused" | "unavailable"> {
    try {
      const body = (await r.json()) as { error?: { code?: string } };
      return body.error?.code === "ERR-ASSESS-013" ? "capacity_refused" : "unavailable";
    } catch {
      return "unavailable";
    }
  }

  /** The student's open session, looked up with the pre-session token (GET /state). */
  private async openSessionId(): Promise<string | null> {
    try {
      const r = await this.fetchImpl(`${this.cfg.apiBase}/state`, {
        headers: this.headers(),
        cache: "no-store",
      });
      if (!r.ok) return null;
      const body = (await r.json()) as { session_id?: string };
      return typeof body.session_id === "string" ? body.session_id : null;
    } catch {
      return null;
    }
  }

  private async resume(sid: string | null): Promise<void> {
    if (!sid) return this.dispatch({ type: "unavailable" });
    this.sid = sid;
    const view = await this.fetchSession();
    if (!view) return this.dispatch({ type: "unavailable" });
    if (view.token) this.setSessionToken(view.token); // resume re-mints the session token
    this.apply(view);
    if (this.state.name !== "closed") this.openStream();
  }

  /** Hold a session token and schedule its renewal (BUG-032): the token lives at most the
   *  session TTL (15 minutes by default), a discussion up to its cap (2 hours). */
  private setSessionToken(token: string, renew = true): void {
    this.token = token;
    if (renew) this.scheduleRenewal(null);
    else {
      clearTimeout(this.renewTimer);
      this.renewDue = null;
    }
  }

  /** The deadline moved (a snapshot, an outage_end): a token whose renewals stopped at the
   *  old deadline but that expires before the new one is renewed again. A renewal in flight
   *  is left alone: its answer is scheduled against the deadline current by then. */
  private rearmRenewal(): void {
    if (this.renewDue !== null || this.renewing || this.deadline === null) return;
    if (this.state.name !== "active" && this.state.name !== "outage") return;
    this.scheduleRenewal(null);
  }

  /** The server's clock from a response's ``Date`` header (whole seconds), so the renewal is
   *  scheduled on the server's time even before the first session read sets a finer offset. */
  private noteServerDate(r: Response): void {
    const date = Date.parse(r.headers.get("Date") ?? "");
    if (!Number.isNaN(date)) this.clockOffset = date - Date.now();
  }

  /** The time the current token has left, on the server's clock (ms); null without one. */
  private tokenLeftMs(): number | null {
    const exp = tokenExpiryMs(this.token);
    return exp === null ? null : exp - (Date.now() + this.clockOffset);
  }

  /** ``retryMs`` null: at ``RENEW_AT_SHARE`` of the time the token has left, never sooner than
   *  ``RENEW_MIN_MS``; otherwise a retry after a failed renewal. Either way only while the
   *  token is still valid when it fires: a lapsed one cannot renew itself. */
  private scheduleRenewal(retryMs: number | null): void {
    clearTimeout(this.renewTimer);
    this.renewDue = null;
    const left = this.tokenLeftMs();
    if (left === null) return;
    if (left <= 0) return;
    // a token that reaches the deadline needs no renewal (a later deadline re-arms it); not in
    // OUTAGE, where the stored deadline lacks the credit the server already grants the token
    const exp = tokenExpiryMs(this.token);
    if (this.state.name !== "outage" && this.deadline !== null && exp !== null && exp >= this.deadline)
      return;
    let delay = retryMs ?? Math.max(left * RENEW_AT_SHARE, RENEW_MIN_MS);
    // a short token, or a retry that would land after the expiry: renew while it is valid
    if (delay >= left) delay = left * RENEW_AT_SHARE;
    this.renewDue = Date.now() + delay;
    this.renewTimer = setTimeout(() => void this.renewToken(), delay);
  }

  /** The tab is in view again: a renewal it slept through runs now; a token that lapsed
   *  meanwhile cannot be renewed, so the student is told to reload (resume re-mints it). */
  private onVisible(): void {
    if (this.state.name !== "active" && this.state.name !== "outage") return;
    const left = this.tokenLeftMs();
    if (left === null) return;
    if (left <= 0) return this.tokenLapsed();
    if (this.renewDue !== null && Date.now() >= this.renewDue) void this.renewToken();
  }

  /** The token is gone for this page: say so once; the composer stays as it is (a send fails
   *  with its own message) and a reload resumes the session with a fresh token. */
  private tokenLapsed(): void {
    clearTimeout(this.renewTimer);
    this.renewDue = null;
    if (this.status.textContent === M.reloadToContinue) return;
    this.setStatus(M.reloadToContinue);
    this.live.say(M.reloadToContinue);
  }

  /** ``POST /sessions/{sid}/token`` with the token itself. A refusal stops the renewals: a
   *  closed, revoked or expired session is reported by the routes the discussion uses. */
  private async renewToken(): Promise<void> {
    if (this.renewing) return;
    this.renewing = true;
    try {
      await this.renewTokenOnce();
    } finally {
      this.renewing = false;
    }
  }

  private async renewTokenOnce(): Promise<void> {
    const token = this.token;
    const sentDuring = this.outages; // the outage (count) current when the request goes out
    if (!token || !this.sid || this.state.name === "closed" || this.state.name === "unavailable") return;
    let r: Response;
    try {
      r = await this.fetchImpl(`${this.cfg.apiBase}/sessions/${this.sid}/token`, {
        method: "POST",
        headers: this.headers(),
        cache: "no-store",
      });
    } catch {
      if (this.token === token) this.scheduleRenewal(RENEW_RETRY_MS);
      return;
    }
    if (this.token !== token) return; // closed or replaced meanwhile
    this.noteServerDate(r);
    if (r.ok) {
      try {
        const body = (await r.json()) as { token?: unknown };
        if (typeof body.token === "string" && body.token && this.token === token) {
          // a renewal that does not move exp at all was capped by the server: the last one,
          // unless the deadline known by now (it may have moved meanwhile) lies beyond it
          const was = tokenExpiryMs(token) ?? 0;
          const now = tokenExpiryMs(body.token) ?? 0;
          // an outage that began while it was in flight: the answer lacks its credit, the next
          // renewal gets it (one sent in this same outage already had it: no loop at the cap)
          const more =
            now > was ||
            (this.deadline !== null && now < this.deadline) ||
            (this.state.name === "outage" && this.outages !== sentDuring);
          return this.setSessionToken(body.token, more);
        }
      } catch {
        // an unreadable answer is retried like a lost one
      }
      return this.scheduleRenewal(RENEW_RETRY_MS);
    }
    if (r.status >= 500 || r.status === 429) return this.scheduleRenewal(RENEW_RETRY_MS);
    // 409: the session closed, a read shows it; 401/404: this token cannot be renewed (expired,
    // revoked): if the session is still open the student is told to reload
    if (r.status === 409) return void this.refresh();
    if (this.state.name === "active" || this.state.name === "outage") this.tokenLapsed();
  }

  private async fetchSession(): Promise<SessionView | null> {
    try {
      const r = await this.fetchImpl(`${this.cfg.apiBase}/sessions/${this.sid}`, {
        headers: this.headers(),
        cache: "no-store",
      });
      if (r.status === 409) {
        // only ERR-ASSESS-009 is the close; another conflict (material being re-sealed, a
        // state the read does not allow) leaves the session open
        if ((await errorCode(r)) === "ERR-ASSESS-009") this.dispatch({ type: "closed", reason: null });
        return null;
      }
      if (!r.ok) return null;
      const date = r.headers.get("Date");
      const view = (await r.json()) as SessionView;
      const serverNow = Date.parse(view.server_now || date || "");
      if (!Number.isNaN(serverNow)) this.clockOffset = serverNow - Date.now();
      return view;
    } catch {
      return null;
    }
  }

  /** Read the session and apply it, unless a newer read was applied meanwhile or the UI is
   *  closed: overlapping refreshes never put an older transcript back on screen. */
  private async refresh(): Promise<SessionView | null> {
    const seq = ++this.readsIssued;
    const events = this.stateEvents;
    const view = await this.fetchSession();
    if (!view || seq < this.readApplied || this.state.name === "closed") return null;
    this.readApplied = seq;
    // a state event (outage, recovery) that arrived while the read was in flight is newer
    // than the read: its state and deadline stand, the read's turns still apply
    this.apply(view, this.stateEvents !== events);
    return view;
  }

  private apply(view: SessionView, stateIsOlder = false): void {
    if (this.state.name === "closed") return; // a late snapshot never reopens the screen
    this.lastTurnNo = Math.max(0, ...view.turns.map((t) => t.turn_no));
    if (!stateIsOlder) this.applyState(view);
    if (view.state !== "STARTING") this.chat.render(view.turns, view.reply_pending);
    this.replyPending = view.reply_pending;
    this.syncComposer();
    this.tick();
  }

  /** The state part of a snapshot (``GET /sessions/{sid}``, or the stream's opening ``state``
   *  on every connect): the state, the deadline, in OUTAGE its text and the frozen time left,
   *  and the snapshot's time (``server_now``), before which the replayed state events are
   *  already on screen. A snapshot that takes the screen from active into OUTAGE says so, and
   *  one that takes it from OUTAGE back to active shows and announces the recovery. */
  private applyState(v: SnapshotState): void {
    const before: string = this.state.name;
    this.deadline = v.deadline_at ? Date.parse(v.deadline_at) : null;
    const at = dbMicros(v.server_now);
    if (at !== null) this.snapshotAt = Math.max(this.snapshotAt ?? at, at);
    this.dispatch({ type: "session_state", state: v.state, closeReason: v.close_reason });
    this.rearmRenewal();
    const after: string = this.state.name;
    if (v.state === "OUTAGE" && after === "outage")
      this.enterOutageView(v.outage_reason, v.remaining_s, before === "active");
    else if (before === "outage" && after === "active") this.showRecovery();
  }

  /** The screen in OUTAGE (an outage_start, or a snapshot): its text, the time left frozen by
   *  the server when it says it, and, only when the screen was active before, the announcement
   *  (why, and Riprova; a misconfiguration is not lifted by a retry: its own text). */
  private enterOutageView(reason: unknown, remaining: unknown, announce: boolean): void {
    this.showOutage(reason);
    if (typeof remaining === "number") this.showTime(minutesLeft(remaining * 1000, 0));
    if (announce) this.live.say(reason === SERVICE_MISCONFIGURED ? M.serviceMisconfigured : M.outageLive);
  }

  /** The recovery text (outage_end, or a snapshot back to ACTIVE): shown, announced, hidden
   *  after 8 s. */
  private showRecovery(): void {
    this.banner.replaceChildren(h("p", { text: M.outageEnd }));
    this.banner.hidden = false;
    this.live.say(M.outageEnd);
    clearTimeout(this.bannerTimer);
    this.bannerTimer = setTimeout(() => (this.banner.hidden = true), 8000);
  }

  /** The time left on screen, remembered (a warning is judged against it). */
  private showTime(minutes: number | null): void {
    this.shownMinutes = minutes;
    this.controls.setTime(minutes);
  }

  /** The paused-time banner. A configuration refusal says so (and that the staff know); any
   *  other reason, or none (an older server), is the provider outage text. */
  private showOutage(reason?: unknown): void {
    clearTimeout(this.bannerTimer); // a recovery's pending hide never hides a new outage
    const text = reason === SERVICE_MISCONFIGURED ? M.serviceMisconfigured : M.outage;
    this.banner.replaceChildren(h("p", { text }));
    this.banner.hidden = false;
  }

  /** The one rule for the composer: open only while ACTIVE and no reply is owed. */
  private syncComposer(): void {
    this.chat.setEnabled(
      this.state.name === "active" && !this.replyPending,
      this.replyPending ? M.replyPending : "",
    );
  }

  private openStream(): void {
    void consume({
      url: `${this.cfg.apiBase}/sessions/${this.sid}/events`,
      token: () => this.token,
      onEvent: (ev) => void this.onEvent(ev),
      onTerminal: (status) =>
        this.dispatch(status === 409 ? { type: "closed", reason: null } : { type: "unavailable" }),
      fetchImpl: this.fetchImpl,
      signal: this.abort.signal,
    });
  }

  /** A state event read (``at``) no later than the snapshot on screen: that snapshot already
   *  shows it (a replay after a reload). Without ``at`` (an older server) it counts. */
  private reflected(at: unknown): boolean {
    const t = dbMicros(at);
    return t !== null && this.snapshotAt !== null && t <= this.snapshotAt;
  }

  private async onEvent(ev: SseEvent): Promise<void> {
    let data: Record<string, unknown> = {};
    try {
      data = ev.data ? (JSON.parse(ev.data) as Record<string, unknown>) : {};
    } catch {
      return;
    }
    if (STATE_EVENTS.has(ev.event) && this.reflected(data.at)) return;
    switch (ev.event) {
      case "committed":
        // a replayed one (the screen already shows the session, or a snapshot not older than
        // it) loads nothing
        if (this.state.name === "active" || this.state.name === "outage" || this.reflected(data.at))
          return;
        return this.loadCommitted();
      case "state": {
        const live = data.state === "ACTIVE" || data.state === "OUTAGE";
        // the stream's first event is a state snapshot: a session that committed before the
        // stream opened sends ACTIVE (or OUTAGE) and no committed event
        if (this.state.name === "preparing" && live) return this.loadCommitted();
        // on every (re)connect it is the session's state now: applied unless a snapshot
        // already on screen is not older (it also brings back a change the stream missed,
        // across an API restart for one)
        if ((this.state.name !== "active" && this.state.name !== "outage") || !live) return;
        const t = dbMicros(data.server_now);
        if (t === null || (this.snapshotAt !== null && t <= this.snapshotAt)) return;
        this.stateEvents++;
        this.applyState({
          state: String(data.state),
          close_reason: null,
          deadline_at: typeof data.deadline_at === "string" ? data.deadline_at : null,
          server_now: String(data.server_now),
          remaining_s: typeof data.remaining_s === "number" ? data.remaining_s : undefined,
          outage_reason: typeof data.reason === "string" ? data.reason : undefined,
        });
        this.syncComposer();
        this.tick();
        return;
      }
      case "start_rolled_back":
        return this.dispatch({ type: "rolled_back", reason: String(data.reason ?? "") });
      case "turn_accepted":
        // a turn this screen does not show yet (sent from another tab, or this tab's own
        // before its 202 is read): a reply is owed from now; the event has no text, so the
        // turn comes from a session read. A replayed one (already in the snapshot) is ignored.
        if (typeof data.turn_no === "number" && data.turn_no > this.lastTurnNo) {
          this.replyPending = true;
          this.syncComposer();
          await this.refresh();
        }
        return;
      // reply events count only while a reply is owed: after a resume the stream may replay
      // the events of replies the snapshot already shows
      case "reply_delta":
        if (this.replyPending && typeof data.text === "string") this.chat.delta(data.text);
        return;
      case "reply_done":
      case "reply_interrupted": {
        if (!this.replyPending) return;
        // the end of a reply the snapshot already shows (the stream replays its ring when it
        // opens without a cursor): its replayed text goes, no read, no announcement; the
        // owed reply's events follow it in the ring
        if (typeof data.turn_no === "number" && data.turn_no <= this.lastTurnNo) {
          this.chat.discardStreaming();
          return;
        }
        // without a turn (nothing was appended) its time tells it: not after the snapshot on
        // screen. Its text goes and nothing is announced, but the session is read again, so
        // whether a reply is still owed comes from the server
        if (typeof data.turn_no !== "number" && this.reflected(data.at)) {
          this.chat.discardStreaming();
          await this.refresh();
          return;
        }
        // the persisted turn replaces the streamed text: the DOM shows exactly what was stored
        await this.refresh();
        this.chat.replyDone(ev.event === "reply_interrupted");
        return;
      }
      case "warning":
        // judged by the time left, not by when it was sent: a replayed past warning (after a
        // reload) is already more than a minute below what the screen shows; a new one is not
        if (typeof data.minutes !== "number") return;
        this.tick();
        if (this.shownMinutes !== null && this.shownMinutes < data.minutes - 1) return;
        this.live.say(M.warning(data.minutes));
        return;
      case "budget_warning":
        return;
      case "outage_start": {
        this.stateEvents++;
        const was = this.state.name;
        this.dispatch({ type: "outage_start" });
        this.rearmRenewal(); // the deadline no longer stops the renewal (see scheduleRenewal)
        // the time left is frozen by the server at this outage's start (after an outage_end of
        // a previous one the deadline alone would count the new outage as time spent); a
        // screen already in OUTAGE gets the text and time, no second announcement
        if (this.state.name === "outage")
          this.enterOutageView(data.reason, data.remaining_s, was === "active");
        return;
      }
      case "outage_end":
        this.stateEvents++;
        // the recovery text first, so the render of ACTIVE keeps it
        this.banner.replaceChildren(h("p", { text: M.outageEnd }));
        if (typeof data.deadline_at === "string") this.deadline = Date.parse(data.deadline_at);
        this.dispatch({ type: "outage_end" });
        this.rearmRenewal();
        this.showRecovery();
        return;
      case "closed":
        this.closedAt = new Date(Date.now() + this.clockOffset);
        return this.dispatch({ type: "closed", reason: data.close_reason as string | null });
      default:
        return;
    }
  }

  private tick(): void {
    // a token that expired with no renewal left (a visible tab never hears of it otherwise)
    if (this.state.name === "active" || this.state.name === "outage") {
      const left = this.tokenLeftMs();
      if (left !== null && left <= 0) this.tokenLapsed();
    }
    // the time left counts down while ACTIVE only; in OUTAGE the last value stays (frozen)
    if (this.state.name === "active" && this.deadline !== null)
      this.showTime(minutesLeft(this.deadline, Date.now() + this.clockOffset));
    else if (this.state.name !== "outage") this.showTime(null);
  }

  private async sendTurn(): Promise<void> {
    const text = this.chat.composer.value;
    const contest = this.chat.contesting?.turn ?? null;
    // a thumbs down needs its reason (the server refuses an empty one too)
    if (!text.trim() && contest && this.state.name === "active")
      return this.chat.setEnabled(true, M.reasonRequired);
    if (!text.trim() || this.state.name !== "active") return;
    // the server's count: code points; the student keeps the text to shorten it
    if ([...text].length > this.maxChars) return this.chat.setEnabled(true, M.tooLong(this.maxChars));
    this.chat.setEnabled(false, "");
    // owed from the moment it is sent: the reply's events may arrive before the 202 is read
    this.replyPending = true;
    let r: Response;
    try {
      r = await this.fetchImpl(`${this.cfg.apiBase}/sessions/${this.sid}/turns`, {
        method: "POST",
        headers: { ...this.headers(), "Content-Type": "application/json" },
        body: JSON.stringify(contest ? { text, contests_turn: contest.turn_no } : { text }),
      });
    } catch {
      return this.sendFailed(M.sendFailed);
    }
    if (r.status === 202) {
      this.chat.composer.value = "";
      if (contest) {
        this.chat.endContest();
        this.chat.markRated(contest.turn_no, "down", false);
      }
      const body = (await r.json()) as { turn_no: number };
      // a snapshot applied meanwhile may already hold this turn (and its reply): it is the
      // server's word (its reply_pending included), so nothing is added
      if (body.turn_no > this.lastTurnNo) {
        this.chat.add({
          turn_no: body.turn_no,
          role: "student",
          kind: "normal",
          text,
          contests_turn: contest?.turn_no ?? null,
        });
        this.lastTurnNo = body.turn_no;
      }
      return this.syncComposer();
    }
    const details = r.status === 409 && contest ? await errorDetails(r) : {};
    if (contest && details.reason === "already_rated") {
      // the reply was rated meanwhile (another tab): the text stays, the box closes and the
      // reply shows the rating it has, so its thumbs are not offered again
      this.chat.endContest();
      const rating = ratingOf(details);
      if (rating) this.chat.markRated(contest.turn_no, rating, false);
      return this.sendFailed(M.alreadyRated);
    }
    if (r.status === 409) return this.chat.setEnabled(false, M.replyPending);
    this.sendFailed(r.status === 429 ? M.waitAFewSeconds : M.sendFailed);
  }

  /** A turn that did not go through: the composer opens again only if the session is still
   *  ACTIVE with no reply owed (an outage or a close meanwhile keeps it closed). */
  private sendFailed(help: string): void {
    this.replyPending = false; // nothing was accepted, so nothing is owed
    if (this.state.name === "active" && !this.replyPending) this.chat.setEnabled(true, help);
    else this.syncComposer();
  }

  private async retry(): Promise<void> {
    try {
      await this.fetchImpl(`${this.cfg.apiBase}/sessions/${this.sid}/retry`, {
        method: "POST",
        headers: this.headers(),
      });
    } catch {
      // the server's own probe still runs; nothing changes here
    }
  }

  private async finish(): Promise<void> {
    try {
      const r = await this.fetchImpl(`${this.cfg.apiBase}/sessions/${this.sid}/finish`, {
        method: "POST",
        headers: this.headers(),
      });
      if (r.ok) {
        const body = (await r.json()) as { close_reason: string };
        this.closedAt = new Date(Date.now() + this.clockOffset);
        this.dispatch({ type: "closed", reason: body.close_reason });
        return;
      }
    } catch {
      // the network lost it: the server may or may not have closed, so ask it below
    }
    // not concluded (or unknown): re-read the session so the screen shows the server's state
    // (still active, or closed meanwhile), then say so
    await this.refresh();
    if (this.state.name !== "closed") {
      this.setStatus(M.finishFailed);
      this.live.say(M.finishFailed);
    }
  }

  /** FEAT-034 thumbs up: one confirmation, one POST; the marker replaces both thumbs. */
  private async rateUp(turn: Turn, article: HTMLElement): Promise<void> {
    if (this.state.name !== "active" && this.state.name !== "outage") return;
    const button = article.querySelector("button.rate-up") as HTMLButtonElement | null;
    if (!button || !(await this.rateDialog.ask(button))) return;
    if (this.state.name !== "active" && this.state.name !== "outage") return;
    article.querySelector(".flag-error")?.remove();
    let r: Response | null = null;
    try {
      r = await this.fetchImpl(
        `${this.cfg.apiBase}/sessions/${this.sid}/turns/${turn.turn_no}/flag`,
        {
          method: "POST",
          headers: { ...this.headers(), "Content-Type": "application/json" },
          body: JSON.stringify({ rating: "up" }),
        },
      );
    } catch {
      r = null;
    }
    if (!r || !r.ok) {
      const details = r?.status === 409 ? await errorDetails(r) : {};
      const rating = details.reason === "already_rated" ? ratingOf(details) : null;
      const actions = button.parentElement;
      // rated meanwhile (another tab): the reply shows the rating it has, no thumbs to retry;
      // otherwise the control stays and the student may try again. The text is announced once
      if (rating) {
        this.endContestOn(turn);
        this.chat.markRated(turn.turn_no, rating, false);
      }
      const text = details.reason === "already_rated" ? M.alreadyRated : M.rateFailed;
      actions?.append(h("p", { class: "flag-error", role: "status", text }));
      return;
    }
    this.endContestOn(turn);
    this.chat.markRated(turn.turn_no, "up");
  }

  /** A reply now rated drops a reason box open on it (its reason would contest a reply the
   *  student has just called useful). Only once the rating is confirmed: a failed POST keeps
   *  the box and its target, so the next send still contests that reply. */
  private endContestOn(turn: Turn): void {
    if (this.chat.contesting?.turn.turn_no === turn.turn_no) this.chat.endContest();
  }

  /** Tell the parent once, with the reason. A close learnt from a 409 has no reason yet: the
   *  closed event normally follows on the stream, so the notice waits for it, at most
   *  ``closeReasonWaitMs``, then goes out as "unknown". */
  private noticeClosed(reason: string): void {
    if (this.closedNoticed) return;
    if (reason === "unknown") {
      this.closeWait ??= setTimeout(() => this.sendClosed("unknown"), this.closeReasonWaitMs);
      return;
    }
    this.sendClosed(reason);
  }

  private sendClosed(reason: string): void {
    if (this.closedNoticed) return;
    this.closedNoticed = true;
    clearTimeout(this.closeWait);
    this.abort.abort(); // the stream has nothing more to say
    this.bridge.send({ v: 1, type: "vektra-assess-closed", reason });
  }

  /** Ask the parent for a download token; one request at a time, no automatic retry. If the
   *  parent does not answer within DOWNLOAD_TIMEOUT_MS (a plugin without the download part),
   *  a generic text is shown and the button works again. */
  private requestDownload(): void {
    if (!this.sid || this.pendingDownload) return;
    const tid = this.sid;
    this.pendingDownload = tid;
    const button = this.main.querySelector(".closing button") as HTMLButtonElement | null;
    if (button) button.disabled = true;
    this.bridge.send({ v: 1, type: "vektra-assess-download-token-request", tid });
    clearTimeout(this.downloadTimer);
    this.downloadTimer = setTimeout(() => {
      if (this.pendingDownload !== tid) return;
      this.pendingDownload = null;
      const status = this.main.querySelector(".download-status");
      if (status) status.textContent = M.downloadFailed;
      if (button) button.disabled = false;
    }, DOWNLOAD_TIMEOUT_MS);
  }

  private async downloadWith(tid: string, token: string): Promise<void> {
    clearTimeout(this.downloadTimer); // answered: this request's deadline is gone
    this.pendingDownload = null;
    const button = this.main.querySelector(".closing button") as HTMLButtonElement | null;
    if (button) button.disabled = false;
    const closing = this.main.querySelector(".download-status");
    try {
      const r = await this.fetchImpl(`${this.cfg.apiBase}/transcripts/${tid}`, {
        headers: { Authorization: `Bearer ${token}` },
        cache: "no-store",
      });
      if (!r.ok) throw new Error(String(r.status));
      saveBlob(await r.blob(), transcriptFileName(r.headers.get("content-disposition")));
    } catch {
      if (closing) closing.textContent = M.downloadFailed;
    }
  }

  private render(before: UiState): void {
    const s = this.state;
    const keep = [
      this.main.querySelector("h1"),
      this.status,
      this.banner,
      this.live.el,
      this.rateDialog.dialog,
    ];
    switch (s.name) {
      case "preparing":
        this.setStatus(M.preparing);
        if (s.announced && !(before.name === "preparing" && before.announced))
          this.live.say(M.preparing);
        return;
      case "resuming":
        return this.setStatus(M.resuming);
      case "active":
      case "outage":
        this.setStatus("");
        if (!this.main.contains(this.chat.root))
          this.main.replaceChildren(...(keep as Node[]), this.controls.root, this.chat.root);
        this.controls.setOutage(s.name === "outage");
        this.syncComposer(); // never opens over a reply the server still owes (review #5)
        if (s.name === "active" && this.banner.textContent !== M.outageEnd) {
          // ACTIVE with no recovery text to show: nothing of an outage stays on screen
          this.banner.replaceChildren();
          this.banner.hidden = true;
        } else if (s.name === "active") this.banner.hidden = false;
        this.tick();
        return;
      case "closed": {
        // the stream stays open while the reason is unknown: its closed event may still bring
        // it (see noticeClosed); nothing can be sent any more either way
        this.token = null;
        this.controls.disable();
        this.chat.setEnabled(false, "");
        const closing = new ClosingView(s.reason, this.closedAt, () => this.requestDownload());
        this.banner.hidden = true;
        // a question about a session that no longer takes ratings is withdrawn
        if (this.rateDialog.dialog.open) this.rateDialog.dialog.close("cancel");
        this.chat.endContest();
        if (this.controls.dialog.open) this.controls.dialog.close("cancel");
        this.main.replaceChildren(...(keep as Node[]), closing.root, this.chat.root);
        this.chat.list
          .querySelectorAll("button.rate-up, button.rate-down")
          .forEach((b) => b.remove());
        this.noticeClosed(s.reason);
        closing.focus();
        return;
      }
      case "capacity_refused":
        this.token = null;
        return this.setStatus(M.capacityRefused);
      case "start_rolled_back":
        this.token = null;
        return this.setStatus(
          s.reason === "technical_problem_persistent"
            ? M.persistent
            : s.reason === SERVICE_MISCONFIGURED
              ? M.serviceMisconfigured
              : M.rolledBack,
        );
      case "unavailable":
        this.abort.abort();
        this.token = null;
        // nothing can be sent any more: no composer, no Fine, no dialog left open over it
        this.controls.disable();
        if (this.controls.dialog.open) this.controls.dialog.close("cancel");
        if (this.rateDialog.dialog.open) this.rateDialog.dialog.close("cancel");
        this.chat.endContest();
        this.chat.setEnabled(false, "");
        this.live.say(M.unavailable);
        return this.setStatus(M.unavailable);
      default:
        return;
    }
  }
}
