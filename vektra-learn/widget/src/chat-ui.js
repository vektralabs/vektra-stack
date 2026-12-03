/**
 * Chat UI: floating button, expandable panel, message list, input.
 * Vanilla DOM manipulation, no framework dependencies.
 */

import { renderMarkdown } from "./markdown.js";
import { canRate, rateOnce } from "./suggestion.js";
import { buildStyles } from "./styles.js";

const I18N = {
  en: {
    title: "Course Assistant",
    placeholder: "Ask a question...",
    send: "Send",
    sources: "Sources:",
    sourceFallback: "Source",
    noRelevantContext:
      "I couldn't find relevant information in the course materials for this question.",
    error: "An error occurred. Please try again.",
    unavailable: "The assistant is currently unavailable. Please try again later.",
    reconnecting: "Reconnecting...",
    sessionExpired: "Your session has expired. Please reload the page.",
    close: "Close",
    newChat: "New chat",
    deleteHistory: "Delete this conversation",
    confirmDelete: "Delete? Click again",
    historyDeleted: "This conversation has been deleted.",
    poweredBy: "Powered by",
    copy: "Copy message",
    copied: "Copied \u2713",
    copyFailed: "Copy failed",
    scrollTop: "Back to the start of this answer",
    enlarge: "Enlarge panel",
    shrink: "Restore panel size",
    suggestion: "Study suggestion",
    suggestionReady: "A study suggestion is available",
    suggestionHide: "Hide suggestions",
    suggestionUp: "Useful",
    suggestionDown: "Not useful",
    suggestionThanks: "Thank you",
  },
  it: {
    title: "Assistente del corso",
    placeholder: "Fai una domanda...",
    send: "Invia",
    sources: "Fonti:",
    sourceFallback: "Fonte",
    noRelevantContext:
      "Non ho trovato informazioni rilevanti nei materiali del corso per questa domanda.",
    error: "Si è verificato un errore. Riprova.",
    unavailable: "L'assistente non è al momento disponibile. Riprova più tardi.",
    reconnecting: "Riconnessione...",
    sessionExpired: "La sessione è scaduta. Ricarica la pagina.",
    close: "Chiudi",
    newChat: "Nuova chat",
    deleteHistory: "Elimina questa conversazione",
    confirmDelete: "Eliminare? Clicca ancora",
    historyDeleted: "Questa conversazione è stata eliminata.",
    poweredBy: "Offerto da",
    copy: "Copia messaggio",
    copied: "Copiato \u2713",
    copyFailed: "Copia non riuscita",
    scrollTop: "Torna all'inizio della risposta",
    enlarge: "Ingrandisci pannello",
    shrink: "Ripristina dimensione pannello",
    suggestion: "Suggerimento di studio",
    suggestionReady: "È disponibile un suggerimento di studio",
    suggestionHide: "Nascondi i suggerimenti",
    suggestionUp: "Utile",
    suggestionDown: "Non utile",
    suggestionThanks: "Grazie",
  },
};

// Accept CSS colors that are hex (#rgb, #rgba, #rrggbb, #rrggbbaa),
// rgb[a](), hsl[a](), or named (alphanumeric). Rejects anything with
// quotes, semicolons, or whitespace that could break out into a style rule.
// Matches the conservative set proposed by the plan's XSS mitigation.
const _VALID_COLOR_RE =
  /^(#[0-9a-fA-F]{3,8}|rgba?\([0-9.,\s%]+\)|hsla?\([0-9.,\s%]+\)|[a-zA-Z]+)$/;

function _isSafeColor(value) {
  return typeof value === "string" && _VALID_COLOR_RE.test(value.trim());
}

// An icon value that looks like a URL becomes an <img>; otherwise it is
// rendered as plain text (emoji or short string) via textContent to avoid
// HTML injection via data-icon.
function _iconIsUrl(value) {
  if (typeof value !== "string") return false;
  const v = value.trim();
  return (
    v.startsWith("http://") ||
    v.startsWith("https://") ||
    v.startsWith("/") ||
    v.startsWith("data:image/")
  );
}

// Only http(s) and same-origin paths are allowed as link targets. Rejects
// javascript:, data:, and other schemes that could enable XSS when the
// operator-controlled attribute is combined with custom text.
function _isSafeLinkUrl(value) {
  if (typeof value !== "string") return false;
  const v = value.trim();
  return (
    v.startsWith("http://") || v.startsWith("https://") || v.startsWith("/")
  );
}

// Static icon markup (no interpolated input). Stroked with currentColor so
// the icons follow the theme colour of the button that holds them.
const _SVG_OPEN =
  '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">';
const ICONS = {
  copy: `${_SVG_OPEN}<rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>`,
  scrollTop: `${_SVG_OPEN}<path d="M5 3h14"/><path d="m18 13-6-6-6 6"/><path d="M12 7v14"/></svg>`,
  enlarge: `${_SVG_OPEN}<path d="M15 3h6v6"/><path d="M9 21H3v-6"/><path d="M21 3l-7 7"/><path d="M3 21l7-7"/></svg>`,
  shrink: `${_SVG_OPEN}<path d="M4 14h6v6"/><path d="M20 10h-6V4"/><path d="M14 10l7-7"/><path d="M3 21l7-7"/></svg>`,
};

// The enlarged-panel preference outlives the page: it is a per-browser
// convenience, so localStorage is enough, and any storage failure (private
// mode, blocked site data) just falls back to the default size.
const _LARGE_KEY = "vektra-chat-panel-large";

function _readLargePref() {
  try {
    return window.localStorage.getItem(_LARGE_KEY) === "1";
  } catch {
    return false;
  }
}

function _writeLargePref(large) {
  try {
    window.localStorage.setItem(_LARGE_KEY, large ? "1" : "0");
  } catch {
    // storage unavailable: the choice lasts for this page only
  }
}

function _prefersReducedMotion() {
  return (
    typeof window.matchMedia === "function" &&
    window.matchMedia("(prefers-reduced-motion: reduce)").matches
  );
}

// Last-resort copy for contexts where the async Clipboard API is missing or
// refused (plain http, older browsers, permissions policy). Selecting the
// temporary textarea moves focus and replaces any selection on the host
// page, so both are put back afterwards: a keyboard user stays on the copy
// button.
function _legacyCopy(text) {
  const previousFocus = document.activeElement;
  const selection = document.getSelection();
  const previousRanges = [];
  if (selection) {
    for (let i = 0; i < selection.rangeCount; i++) {
      previousRanges.push(selection.getRangeAt(i));
    }
  }

  const area = document.createElement("textarea");
  area.value = text;
  area.setAttribute("readonly", "");
  area.style.position = "fixed";
  area.style.top = "-1000px";
  area.style.opacity = "0";
  document.body.appendChild(area);
  area.select();
  let ok = false;
  try {
    ok = document.execCommand("copy");
  } catch {
    ok = false;
  }
  area.remove();

  if (selection) {
    selection.removeAllRanges();
    for (const range of previousRanges) selection.addRange(range);
  }
  if (previousFocus && typeof previousFocus.focus === "function") {
    previousFocus.focus({ preventScroll: true });
  }
  return ok;
}

async function _copyText(text) {
  if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      // fall through to the legacy path
    }
  }
  return _legacyCopy(text);
}

export class ChatUI {
  /**
   * @param {object} opts
   * @param {string} opts.theme - "light" or "dark"
   * @param {string} opts.language - "en" or "it"
   * @param {string|null} [opts.customTitle] - overrides the localized title
   * @param {string|null} [opts.customPrimaryColor] - CSS color for accents
   * @param {string|null} [opts.customIcon] - emoji or image URL for the button
   * @param {string|null} [opts.welcomeMessage] - first assistant message on open
   * @param {boolean} [opts.showPoweredBy=true] - show attribution footer
   * @param {string|null} [opts.poweredByText] - custom footer text (plain text)
   * @param {string|null} [opts.poweredByUrl] - custom footer link target
   * @param {function} opts.onSend - callback(question: string)
   * @param {function} [opts.onNewChat] - callback invoked when "New chat" is clicked
   * @param {function} [opts.onOpen] - callback invoked every time the panel opens
   * @param {function} [opts.onDeleteHistory] - async callback invoked when the
   *   student confirms deletion of their stored history; resolves to true on
   *   success. Omit it and the button is not rendered at all.
   */
  constructor({
    theme = "light",
    language = "en",
    customTitle = null,
    customPrimaryColor = null,
    customIcon = null,
    welcomeMessage = null,
    showPoweredBy = true,
    poweredByText = null,
    poweredByUrl = null,
    onSend,
    onNewChat = null,
    onDeleteHistory = null,
    onOpen = null,
  }) {
    this._theme = theme;
    this._lang = I18N[language] || I18N.en;
    this._onSend = onSend;
    this._onNewChat = onNewChat;
    this._onDeleteHistory = onDeleteHistory;
    this._onOpen = onOpen;
    this._suggestion = null; // {text, sources, onRate, onHide} once one has arrived
    this._suggestionEl = null; // the rendered suggestion bubble
    this._deleteArmed = false;
    this._isOpen = false;
    this._sending = false;
    this._restoring = false; // true while a conversation history is being fetched
    this._status = null; // "unavailable" | "reconnecting" | "sessionExpired" | null

    this._title = customTitle || this._lang.title;
    this._icon = customIcon;
    this._welcomeMessage = welcomeMessage;
    this._showPoweredBy = showPoweredBy;
    this._poweredByText = poweredByText;
    this._poweredByUrl = poweredByUrl;
    this._welcomeShown = false;
    // Accept color only if it matches the conservative whitelist; anything
    // else is silently ignored (falls back to theme default) to prevent CSS
    // injection via data-primary-color.
    this._primaryColor = _isSafeColor(customPrimaryColor)
      ? customPrimaryColor.trim()
      : null;

    this._injectStyles();
    this._createElements();
    this._bindEvents();
  }

  _injectStyles() {
    const style = document.createElement("style");
    style.textContent = buildStyles(this._theme);
    document.head.appendChild(style);

    if (this._primaryColor) {
      // Reuse a single override node — only the primary-color override is
      // deduped, not the main style block above (DEBT-018 scope: avoid the
      // override leaking to host page :root and clobbering unrelated
      // --vektra-primary uses; main-style accumulation across hot reloads is
      // not tackled here, see DEBT-022 for multi-instance support).
      let override = document.getElementById("vektra-primary-override");
      if (!override) {
        override = document.createElement("style");
        override.id = "vektra-primary-override";
        document.head.appendChild(override);
      }
      override.textContent = `.vektra-chat-btn, .vektra-chat-panel { --vektra-primary: ${this._primaryColor}; }`;
    }
  }

  _createElements() {
    // Floating button (aria-label + icon set via safe APIs — no innerHTML of user input)
    this._btn = document.createElement("button");
    this._btn.className = "vektra-chat-btn";
    this._btn.setAttribute("aria-label", this._title);
    if (this._icon && _iconIsUrl(this._icon)) {
      const img = document.createElement("img");
      img.src = this._icon;
      img.alt = "";
      img.className = "vektra-chat-btn-icon";
      this._btn.appendChild(img);
    } else if (this._icon) {
      this._btn.textContent = this._icon;
    } else {
      this._btn.innerHTML = "&#128172;"; // speech bubble emoji
    }
    document.body.appendChild(this._btn);

    // Chat panel — scaffold built with safe APIs; title uses textContent below.
    this._panel = document.createElement("div");
    this._panel.className = "vektra-chat-panel";
    this._panel.innerHTML = `
      <div class="vektra-chat-header">
        <span class="vektra-chat-header-title"></span>
        <div class="vektra-chat-header-actions">
          <button class="vektra-chat-new" aria-label="${this._lang.newChat}" title="${this._lang.newChat}">&#10227;</button>
          ${
            this._onDeleteHistory
              ? `<button class="vektra-chat-delete" aria-label="${this._lang.deleteHistory}" aria-pressed="false" title="${this._lang.deleteHistory}">&#128465;</button>`
              : ""
          }
          <button class="vektra-chat-enlarge" type="button" aria-label="${this._lang.enlarge}" aria-pressed="false" title="${this._lang.enlarge}"></button>
          <button class="vektra-chat-close" aria-label="${this._lang.close}">&times;</button>
        </div>
      </div>
      <div class="vektra-chat-messages"></div>
      <div class="vektra-chat-input-area">
        <input class="vektra-chat-input" type="text"
               placeholder="${this._lang.placeholder}"
               aria-label="${this._lang.placeholder}" />
        <button class="vektra-chat-send">${this._lang.send}</button>
      </div>
    `;
    // Title: set via textContent so data-title cannot inject HTML
    const titleEl = this._panel.querySelector(".vektra-chat-header-title");
    titleEl.textContent = this._title;

    if (this._showPoweredBy) {
      const footer = document.createElement("div");
      footer.className = "vektra-chat-powered-by";
      // If poweredByText is set, the whole footer is a single link with that
      // text. Otherwise the footer is "<i18n: Powered by> <link>VektraLabs</link>".
      // A blank or invalid poweredByUrl falls back to the VektraLabs default URL.
      const url = _isSafeLinkUrl(this._poweredByUrl)
        ? this._poweredByUrl.trim()
        : "https://vektralabs.github.io";
      const link = document.createElement("a");
      link.href = url;
      link.target = "_blank";
      link.rel = "noopener noreferrer";

      if (this._poweredByText) {
        link.textContent = this._poweredByText;
        footer.appendChild(link);
      } else {
        link.textContent = "VektraLabs";
        footer.textContent = `${this._lang.poweredBy} `;
        footer.appendChild(link);
      }
      this._panel.appendChild(footer);
    }

    document.body.appendChild(this._panel);

    // Cache references
    this._messagesEl = this._panel.querySelector(".vektra-chat-messages");
    this._inputEl = this._panel.querySelector(".vektra-chat-input");
    this._sendBtn = this._panel.querySelector(".vektra-chat-send");
    this._closeBtn = this._panel.querySelector(".vektra-chat-close");
    this._newChatBtn = this._panel.querySelector(".vektra-chat-new");
    this._deleteBtn = this._panel.querySelector(".vektra-chat-delete");
    this._enlargeBtn = this._panel.querySelector(".vektra-chat-enlarge");
    this._setLarge(_readLargePref(), { persist: false });
    this._watchListSize();
  }

  /**
   * Re-measure every answer's back-to-start button whenever the visible
   * height of the message list changes: window resize, enlarge toggle, and
   * the panel opening (the list measures 0 while it is closed).
   */
  _watchListSize() {
    const update = () => this._updateScrollTopButtons();
    if (typeof ResizeObserver === "function") {
      new ResizeObserver(update).observe(this._messagesEl);
    } else {
      window.addEventListener("resize", update);
    }
  }

  _updateScrollTopButtons() {
    for (const msg of this._messagesEl.querySelectorAll(".vektra-chat-msg.assistant")) {
      this._updateScrollTopButton(msg);
    }
  }

  /**
   * Back-to-start only does something when the answer does not fit in the
   * list's visible area; otherwise it is a dead control, so it is hidden
   * (and leaves the tab order). Copy is always shown.
   */
  _updateScrollTopButton(msg) {
    const btn = msg.querySelector(":scope > .vektra-chat-msg-actions > .vektra-chat-scroll-top");
    if (!btn) return;
    btn.hidden = msg.scrollHeight <= this._messagesEl.clientHeight;
  }

  _bindEvents() {
    this._btn.addEventListener("click", () => this.toggle());
    this._closeBtn.addEventListener("click", () => this.close());
    this._sendBtn.addEventListener("click", () => this._handleSend());
    this._inputEl.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        this._handleSend();
      }
    });
    if (this._newChatBtn) {
      this._newChatBtn.addEventListener("click", () => this._handleNewChat());
    }
    if (this._deleteBtn) {
      this._deleteBtn.addEventListener("click", () => this._handleDeleteHistory());
    }
    this._enlargeBtn.addEventListener("click", () => this._setLarge(!this._large));
  }

  /**
   * Switch the panel between its default and enlarged size. The accessible
   * name stays the same and the state travels on aria-pressed, as for the
   * delete control; the tooltip and icon say what the next click does. On
   * narrow viewports the stylesheet keeps the panel full-width either way.
   */
  _setLarge(large, { persist = true } = {}) {
    this._large = large;
    this._panel.classList.toggle("panel-large", large);
    this._enlargeBtn.setAttribute("aria-pressed", large ? "true" : "false");
    this._enlargeBtn.title = large ? this._lang.shrink : this._lang.enlarge;
    this._enlargeBtn.innerHTML = large ? ICONS.shrink : ICONS.enlarge;
    if (persist) _writeLargePref(large);
  }

  /**
   * Two-step delete: the first click arms the button and relabels it, the
   * second one within 5s performs the deletion. A native confirm() would
   * block the host page's event loop, and an irreversible action behind a
   * single click of a small icon is how a student loses their history by
   * missing the close button.
   */
  async _handleDeleteHistory() {
    if (this._sending || this._restoring || !this._onDeleteHistory) return;

    if (!this._deleteArmed) {
      this._deleteArmed = true;
      this._deleteBtn.classList.add("armed");
      // The accessible name stays put: a screen reader that re-announces the
      // control should still say what it is. The armed state is state, so it
      // travels on aria-pressed, with the pending action in the tooltip.
      this._deleteBtn.setAttribute("aria-pressed", "true");
      this._deleteBtn.title = this._lang.confirmDelete;
      this._disarmTimer = setTimeout(() => this._disarmDelete(), 5000);
      return;
    }

    this._disarmDelete();
    const ok = await this._onDeleteHistory();
    if (ok) {
      this.reset();
      this.addMessage("assistant", this._lang.historyDeleted);
    } else {
      this.showError(this._lang.error);
    }
  }

  _disarmDelete() {
    if (this._disarmTimer) {
      clearTimeout(this._disarmTimer);
      this._disarmTimer = null;
    }
    this._deleteArmed = false;
    if (this._deleteBtn) {
      this._deleteBtn.classList.remove("armed");
      this._deleteBtn.setAttribute("aria-pressed", "false");
      this._deleteBtn.title = this._lang.deleteHistory;
    }
  }

  _handleNewChat() {
    if (this._sending || this._restoring) return;
    this.reset();
    if (this._onNewChat) this._onNewChat();
  }

  /**
   * Reset the chat panel: clear messages, re-arm welcome message, allow input.
   * Does NOT call the onNewChat callback; use _handleNewChat for that.
   */
  reset() {
    this._messagesEl.textContent = "";
    this._welcomeShown = false;
    if (this._isOpen && this._welcomeMessage) {
      // Re-inject welcome message so the cleared panel isn't blank
      this._welcomeShown = true;
      const msg = document.createElement("div");
      msg.className = "vektra-chat-msg assistant";
      msg.textContent = this._welcomeMessage;
      this._messagesEl.appendChild(msg);
    }
  }

  /**
   * Replay a list of stored turns as user/assistant message bubbles (WI-5).
   * Call after restoring a conversation from sessionStorage but before
   * enabling user input. Each turn is a plain object with
   * { question, answer, sources }. Sources may be empty for now.
   */
  replayTurns(turns) {
    if (!Array.isArray(turns)) return;
    // Replaying takes ownership of the message list — clear any welcome msg
    // so the history is the first thing the student sees.
    this._messagesEl.textContent = "";
    this._welcomeShown = true; // don't re-emit welcome on first open
    for (const turn of turns) {
      if (turn.question) this.addMessage("user", turn.question);
      if (turn.answer) {
        const msgEl = this.addMessage("assistant", turn.answer);
        if (Array.isArray(turn.sources) && turn.sources.length > 0) {
          this.addSources(msgEl, turn.sources);
        }
      }
    }
  }

  toggle() {
    this._isOpen ? this.close() : this.open();
  }

  open() {
    this._isOpen = true;
    this._panel.classList.add("open");
    // Emit welcome message on first open (WI-4). Rendered as an assistant
    // bubble so it flows naturally with subsequent conversation turns.
    if (this._welcomeMessage && !this._welcomeShown) {
      this._welcomeShown = true;
      const msg = document.createElement("div");
      msg.className = "vektra-chat-msg assistant";
      msg.textContent = this._welcomeMessage;
      this._messagesEl.appendChild(msg);
      this._scrollToBottom();
    }
    this._inputEl.focus();
    if (this._onOpen) this._onOpen();
  }

  /**
   * Offer a study suggestion (FEAT-038): a lightbulb in the header that, when pressed, shows the
   * suggestion as an assistant bubble with its sources, thumbs up/down and "hide". The arrival is
   * announced politely to screen readers; nothing moves the focus.
   * @param {{text: string, sources: Array}} suggestion
   * @param {{onRate?: function("up"|"down"): Promise<boolean>, onHide?: function}} [handlers]
   */
  showSuggestion(suggestion, { onRate = null, onHide = null } = {}) {
    if (this._suggestionBtn || !suggestion || !suggestion.text) return;
    this._suggestion = { ...suggestion, onRate, onHide };
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "vektra-chat-suggestion";
    btn.setAttribute("aria-label", this._lang.suggestion);
    btn.title = this._lang.suggestion;
    btn.textContent = "\u{1F4A1}";
    btn.addEventListener("click", () => this._openSuggestion());
    const actions = this._panel.querySelector(".vektra-chat-header-actions");
    actions.insertBefore(btn, actions.firstChild);
    this._suggestionBtn = btn;

    const live = document.createElement("span");
    live.className = "vektra-chat-sr-only";
    live.setAttribute("aria-live", "polite");
    this._panel.appendChild(live);
    // set after insertion so the region announces the change
    setTimeout(() => {
      live.textContent = this._lang.suggestionReady;
    }, 50);
  }

  _openSuggestion() {
    // "New chat", a deleted history or a restored conversation empties the list: the old
    // bubble is gone, so draw it again rather than scroll to a detached element
    if (this._suggestionEl && !this._suggestionEl.isConnected) {
      this._suggestionEl = null;
    }
    if (this._suggestionEl) {
      this._scrollToMessageTop(this._suggestionEl);
      return;
    }
    const s = this._suggestion;
    const { el, body } = this._createAssistantMessage(() => s.text);
    el.classList.add("suggestion");
    const head = document.createElement("div");
    head.className = "vektra-chat-suggestion-title";
    head.textContent = `\u{1F4A1} ${this._lang.suggestion}`;
    el.insertBefore(head, body);
    body.innerHTML = renderMarkdown(s.text);
    this.addSources(el, s.sources);

    const row = el.querySelector(":scope > .vektra-chat-msg-actions");
    const status = row.querySelector(".vektra-chat-msg-status");
    const rateBtns = [];
    if (s.onRate) {
      for (const [rating, label, icon] of [
        ["up", this._lang.suggestionUp, "\u{1F44D}"],
        ["down", this._lang.suggestionDown, "\u{1F44E}"],
      ]) {
        const b = document.createElement("button");
        b.type = "button";
        b.className = "vektra-chat-msg-action vektra-chat-suggestion-rate";
        b.setAttribute("aria-label", label);
        b.title = label;
        b.textContent = icon;
        // a suggestion is rated once: a bubble redrawn after "New chat" stays disabled once
        // rated or while a rating is on its way
        b.disabled = !canRate(s);
        b.addEventListener("click", () => rateOnce(s, rating));
        rateBtns.push(b);
        row.insertBefore(b, status);
      }
      // this bubble is now the one on screen: a pending rating reports its outcome here
      s.view = {
        setEnabled: (on) => {
          for (const x of rateBtns) x.disabled = !on;
        },
        thank: () => {
          status.textContent = this._lang.suggestionThanks;
        },
      };
    }
    const hide = document.createElement("button");
    hide.type = "button";
    hide.className = "vektra-chat-msg-action vektra-chat-suggestion-hide";
    hide.textContent = this._lang.suggestionHide;
    hide.addEventListener("click", () => {
      el.remove();
      this._suggestionBtn?.remove();
      this._suggestionBtn = null;
      this._suggestionEl = null;
      if (s.onHide) s.onHide();
      this._inputEl.focus();
    });
    row.insertBefore(hide, status);

    this._suggestionEl = el;
    this._updateScrollTopButton(el);
    this._scrollToMessageTop(el);
  }

  close() {
    this._isOpen = false;
    this._panel.classList.remove("open");
  }

  _handleSend() {
    if (this._sending || this._restoring) return;
    const question = this._inputEl.value.trim();
    if (!question) return;

    this._inputEl.value = "";
    this.addMessage("user", question);
    this._setSending(true);

    if (this._onSend) {
      this._onSend(question);
    }
  }

  _setSending(sending) {
    this._sending = sending;
    this._updateControlsDisabled();
  }

  /**
   * Toggle the "restoring history" state (WI-5). While active, the input
   * and send button are disabled so a fast user cannot preempt a pending
   * replay — otherwise `replayTurns` would wipe a user message that was
   * already rendered, and a new_chat click would race the restore.
   */
  setRestoring(restoring) {
    this._restoring = restoring;
    this._updateControlsDisabled();
  }

  _updateControlsDisabled() {
    const blocked =
      this._sending ||
      this._restoring ||
      this._status === "unavailable" ||
      this._status === "sessionExpired";
    this._sendBtn.disabled = blocked;
    this._inputEl.disabled = blocked;
  }

  /**
   * Add a message bubble to the chat.
   * @param {"user"|"assistant"} role
   * @param {string} text
   * @returns {HTMLElement} the message element
   */
  addMessage(role, text) {
    if (role === "assistant") {
      const { el, body } = this._createAssistantMessage(() => text);
      body.innerHTML = renderMarkdown(text);
      this._updateScrollTopButton(el);
      this._scrollToBottom();
      return el;
    }
    const msg = document.createElement("div");
    msg.className = `vektra-chat-msg ${role}`;
    msg.textContent = text;
    this._messagesEl.appendChild(msg);
    this._scrollToBottom();
    return msg;
  }

  /**
   * Create an empty assistant message for streaming tokens.
   * @returns {{ el: HTMLElement, body: HTMLElement, rawText: string }}
   */
  createStreamMessage() {
    const stream = { el: null, body: null, rawText: "" };
    // The copy action reads rawText at click time, so it always gets the
    // markdown source as streamed so far, never the rendered HTML.
    const { el, body } = this._createAssistantMessage(() => stream.rawText);
    stream.el = el;
    stream.body = body;
    this._scrollToBottom();
    return stream;
  }

  /**
   * Build an assistant bubble: a body that holds the rendered markdown, and
   * an action row (copy, back to start). Streaming re-renders only the body,
   * so the actions and the sources survive every token.
   * @param {function(): string} getRawText - returns the message's markdown source
   * @returns {{ el: HTMLElement, body: HTMLElement }}
   */
  _createAssistantMessage(getRawText) {
    const msg = document.createElement("div");
    msg.className = "vektra-chat-msg assistant";

    const body = document.createElement("div");
    body.className = "vektra-chat-msg-body";
    msg.appendChild(body);

    const actions = document.createElement("div");
    actions.className = "vektra-chat-msg-actions";

    const copyBtn = document.createElement("button");
    copyBtn.type = "button";
    copyBtn.className = "vektra-chat-msg-action vektra-chat-copy";
    copyBtn.setAttribute("aria-label", this._lang.copy);
    copyBtn.title = this._lang.copy;
    copyBtn.innerHTML = ICONS.copy;
    actions.appendChild(copyBtn);

    const topBtn = document.createElement("button");
    topBtn.type = "button";
    topBtn.className = "vektra-chat-msg-action vektra-chat-scroll-top";
    topBtn.setAttribute("aria-label", this._lang.scrollTop);
    topBtn.title = this._lang.scrollTop;
    topBtn.innerHTML = ICONS.scrollTop;
    topBtn.hidden = true; // shown once the answer is measured taller than the list
    actions.appendChild(topBtn);

    const status = document.createElement("span");
    status.className = "vektra-chat-msg-status";
    status.setAttribute("role", "status");
    actions.appendChild(status);

    let statusTimer = null;
    copyBtn.addEventListener("click", async () => {
      const ok = await _copyText(getRawText());
      status.textContent = ok ? this._lang.copied : this._lang.copyFailed;
      clearTimeout(statusTimer);
      statusTimer = setTimeout(() => {
        status.textContent = "";
      }, 1500);
    });
    topBtn.addEventListener("click", () => this._scrollToMessageTop(msg));

    msg.appendChild(actions);
    this._messagesEl.appendChild(msg);
    return { el: msg, body };
  }

  /**
   * Append a token to a streaming message and re-render markdown.
   * @param {{ el: HTMLElement, body: HTMLElement, rawText: string }} stream
   * @param {string} token
   */
  appendToken(stream, token) {
    stream.rawText += token;
    stream.body.innerHTML = renderMarkdown(stream.rawText);
    this._updateScrollTopButton(stream.el);
    this._scrollToBottom();
  }

  /**
   * Add source citations below the last assistant message.
   * @param {HTMLElement|{el: HTMLElement}} msgOrStream - message element or stream object
   * @param {Array} sources
   */
  addSources(msgOrStream, sources) {
    const msgEl = msgOrStream.el || msgOrStream;
    if (!sources || sources.length === 0) return;

    // FEAT-021: link [n] citation markers in the answer to their source.
    // Marker order matches the sources order because the prompt numbers only
    // the sources the response carries: a withheld chunk (FEAT-026) is handed
    // to the model without an id, so it consumes no number. Hence [n] ->
    // sources[n-1]. A marker outside the list is left unlinked rather than
    // guessed at.
    for (const cite of msgEl.querySelectorAll("sup.vektra-cite")) {
      const idx = parseInt(cite.getAttribute("data-cite"), 10) - 1;
      const src = sources[idx];
      const label = src && (src.title || src.document_name);
      if (label) {
        cite.title = label;
        cite.classList.add("linked");
      }
    }

    const container = document.createElement("div");
    container.className = "vektra-chat-sources";

    const toggle = document.createElement("button");
    toggle.type = "button";
    toggle.className = "vektra-chat-sources-toggle";
    toggle.textContent = `${this._lang.sources} (${sources.length})`;
    toggle.setAttribute("aria-expanded", "false");
    container.appendChild(toggle);

    const list = document.createElement("div");
    list.className = "vektra-chat-sources-list";
    ChatUI._sourcesSeq = (ChatUI._sourcesSeq || 0) + 1;
    const listId = `vektra-sources-${ChatUI._sourcesSeq}`;
    list.id = listId;
    toggle.setAttribute("aria-controls", listId);

    for (const [i, src] of sources.entries()) {
      const item = document.createElement("div");
      item.className = "vektra-chat-source-item";
      // a study suggestion's sources carry no score (FEAT-038): show the label alone
      const score = typeof src.score === "number" ? src.score.toFixed(2) : null;
      const label = src.document_name || src.chunk_id || this._lang.sourceFallback;
      const rawSnippet = typeof src.snippet === "string" ? src.snippet.trim() : "";
      const maxLen = 120;
      const snippet = rawSnippet.slice(0, maxLen);
      const truncated = rawSnippet.length > maxLen;

      const num = document.createElement("span");
      num.className = "vektra-chat-source-num";
      num.textContent = `[${i + 1}]`;
      item.appendChild(num);

      const text = document.createElement("span");
      text.className = "vektra-chat-source-text";
      text.textContent = score === null ? label : `${label} (${score})`;
      item.appendChild(text);

      if (snippet) {
        const snip = document.createElement("div");
        snip.className = "vektra-chat-source-snippet";
        snip.textContent = truncated ? snippet + "\u2026" : snippet;
        item.appendChild(snip);
      }

      list.appendChild(item);
    }

    container.appendChild(list);
    toggle.addEventListener("click", () => {
      const expanded = list.classList.toggle("open");
      toggle.setAttribute("aria-expanded", expanded ? "true" : "false");
    });

    // Sources go between the answer and its action row.
    const actions = msgEl.querySelector(":scope > .vektra-chat-msg-actions");
    msgEl.insertBefore(container, actions);
    this._updateScrollTopButton(msgEl);
    this._scrollToBottom();
  }

  /**
   * Show an error message.
   * @param {string} [message]
   */
  showError(message) {
    const msg = document.createElement("div");
    msg.className = "vektra-chat-msg assistant";
    msg.style.color = "#ef4444";
    msg.textContent = message || this._lang.error;
    this._messagesEl.appendChild(msg);
    this._scrollToBottom();
  }

  /**
   * Show or hide a connection status banner at the top of the messages area.
   * @param {"unavailable"|"reconnecting"|"sessionExpired"|null} status - null to clear
   */
  setConnectionStatus(status) {
    // Remove existing banner if any
    const existing = this._panel.querySelector(".vektra-chat-status");
    if (existing) existing.remove();

    this._status = status;

    if (!status) {
      this._updateControlsDisabled();
      return;
    }

    const banner = document.createElement("div");
    banner.className = "vektra-chat-status";
    banner.textContent = this._lang[status] || status;
    this._messagesEl.insertBefore(banner, this._messagesEl.firstChild);

    this._updateControlsDisabled();
  }

  /**
   * Return the localized "no relevant context" message.
   * @returns {string}
   */
  noRelevantContextMessage() {
    return this._lang.noRelevantContext;
  }

  /**
   * Mark sending complete (re-enable input).
   */
  doneSending() {
    this._setSending(false);
    this._updateScrollTopButtons();
    this._inputEl.focus();
  }

  _scrollToBottom() {
    this._messagesEl.scrollTop = this._messagesEl.scrollHeight;
  }

  /**
   * Scroll the message list (not the host page) so the top of one message
   * lines up with the top of the list.
   */
  _scrollToMessageTop(msg) {
    const list = this._messagesEl;
    const offset =
      msg.getBoundingClientRect().top - list.getBoundingClientRect().top;
    // Keep the list's own top padding (16px) above the bubble.
    const top = Math.max(0, list.scrollTop + offset - 16);
    list.scrollTo({ top, behavior: _prefersReducedMotion() ? "auto" : "smooth" });
  }
}
