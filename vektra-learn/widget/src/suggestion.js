/**
 * Study suggestion ("lampadina", FEAT-038, ADR-0034).
 *
 * The widget never sees the student's results: it asks the LMS adapter (same origin, the
 * student's own LMS session) through `data-suggestion-url`; the adapter reads the quizzes as the
 * student and calls Vektra server to server. The answer is passed through unchanged:
 * `{suggestion: string|null, sources: [...], rating_ref: string|null, show_sources: bool}`.
 *
 * Any failure means "no lightbulb": no error is shown to the student.
 */

const HIDE_PREFIX = "vektra-chat-suggestion-hidden:";

/**
 * Ask the adapter for a suggestion.
 * @param {string} url - the adapter endpoint (same origin, carries its own session check)
 * @param {object} [opts]
 * @param {typeof fetch} [opts.fetchImpl]
 * @param {number} [opts.timeoutMs]
 * @returns {Promise<{text: string, sources: Array, ratingRef: string|null, showSources: boolean}|null>}
 */
// Longer than the adapter's wait (30 s), itself longer than Vektra's budget (<= 25 s).
export async function fetchSuggestion(url, { fetchImpl = fetch, timeoutMs = 35000 } = {}) {
  try {
    const resp = await fetchImpl(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "same-origin",
      body: "{}",
      signal: AbortSignal.timeout(timeoutMs),
    });
    if (!resp.ok) return null;
    const data = await resp.json();
    if (!data || typeof data.suggestion !== "string" || !data.suggestion.trim()) {
      return null;
    }
    return {
      text: data.suggestion,
      sources: Array.isArray(data.sources) ? data.sources : [],
      ratingRef: typeof data.rating_ref === "string" ? data.rating_ref : null,
      showSources: typeof data.show_sources === "boolean" ? data.show_sources : true,
    };
  } catch {
    return null;
  }
}

/** Whether the student hid the lightbulb for this course in this browser. */
export function isHidden(courseId, storage = undefined) {
  try {
    // resolved inside the try: reading localStorage itself throws when storage is denied
    const store = storage ?? globalThis.localStorage;
    return store.getItem(HIDE_PREFIX + courseId) === "1";
  } catch {
    return false;
  }
}

/** Remember that the student hid the lightbulb for this course (best effort). */
export function markHidden(courseId, storage = undefined) {
  try {
    const store = storage ?? globalThis.localStorage;
    store.setItem(HIDE_PREFIX + courseId, "1");
  } catch {
    // storage blocked: the lightbulb comes back on the next load, nothing else breaks
  }
}

/** Whether the suggestion can still be rated: not rated yet and no rating on its way. */
export function canRate(s) {
  return !s.rated && !s.pending;
}

/**
 * Rate a suggestion once. `s.view` is the bubble on screen ({ setEnabled, thank }): "New chat"
 * redraws the bubble and replaces it, so the outcome goes to whichever bubble is shown when the
 * request ends, and a bubble drawn while the request is on its way starts disabled (canRate).
 */
export async function rateOnce(s, rating) {
  if (!canRate(s)) return false;
  s.pending = true;
  s.view?.setEnabled(false);
  let ok = false;
  try {
    ok = Boolean(await s.onRate(rating));
  } catch {
    ok = false;
  } finally {
    s.pending = false;
  }
  if (ok) {
    s.rated = true;
    s.view?.thank();
  } else {
    s.view?.setEnabled(true);
  }
  return ok;
}
