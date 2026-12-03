/**
 * CSS-in-JS styles for the Vektra chatbot widget.
 * Injected as a <style> tag to avoid external CSS dependencies.
 * Supports light and dark themes.
 */

const THEMES = {
  light: {
    bg: "#ffffff",
    bgSecondary: "#f7f7f8",
    text: "#1a1a1a",
    textSecondary: "#6b7280",
    border: "#e5e7eb",
    primary: "#2563eb",
    primaryHover: "#1d4ed8",
    userBubble: "#2563eb",
    userText: "#ffffff",
    assistantBubble: "#f3f4f6",
    assistantText: "#1a1a1a",
    inputBg: "#ffffff",
    danger: "#c0392b",
    shadow: "0 4px 24px rgba(0, 0, 0, 0.12)",
  },
  dark: {
    bg: "#1e1e2e",
    bgSecondary: "#2a2a3e",
    text: "#e4e4e7",
    textSecondary: "#a1a1aa",
    border: "#3f3f5e",
    primary: "#3b82f6",
    primaryHover: "#2563eb",
    userBubble: "#3b82f6",
    userText: "#ffffff",
    assistantBubble: "#2a2a3e",
    assistantText: "#e4e4e7",
    inputBg: "#2a2a3e",
    danger: "#f87171",
    shadow: "0 4px 24px rgba(0, 0, 0, 0.4)",
  },
};

export function getThemeVars(theme) {
  return THEMES[theme] || THEMES.light;
}

export function buildStyles(theme) {
  const t = getThemeVars(theme);

  return `
.vektra-chat-btn {
  position: fixed;
  bottom: 24px;
  right: 24px;
  width: 56px;
  height: 56px;
  border-radius: 50%;
  background: var(--vektra-primary, ${t.primary});
  color: #fff;
  border: none;
  cursor: pointer;
  box-shadow: ${t.shadow};
  display: flex;
  align-items: center;
  justify-content: center;
  z-index: 10000;
  transition: background 0.2s, transform 0.2s;
  font-size: 24px;
  line-height: 1;
}
.vektra-chat-btn:hover {
  background: var(--vektra-primary, ${t.primaryHover});
  filter: brightness(0.92);
  transform: scale(1.05);
}

.vektra-chat-panel {
  position: fixed;
  bottom: 96px;
  right: 24px;
  width: 400px;
  height: 500px;
  max-width: calc(100vw - 48px);
  max-height: calc(100vh - 120px);
  background: ${t.bg};
  border: 1px solid ${t.border};
  border-radius: 12px;
  box-shadow: ${t.shadow};
  display: none;
  flex-direction: column;
  z-index: 10001;
  overflow: hidden;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  font-size: 14px;
  color: ${t.text};
  transition: width 0.2s ease, height 0.2s ease;
}
.vektra-chat-panel.open {
  display: flex;
}
/* Enlarged panel (desktop): close to full viewport, keeping the same
   anchoring and the room left for the floating button. */
.vektra-chat-panel.panel-large {
  width: min(960px, calc(100vw - 48px));
  height: calc(100vh - 120px);
}

.vektra-chat-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 12px 16px;
  border-bottom: 1px solid ${t.border};
  background: ${t.bgSecondary};
  flex-shrink: 0;
}
.vektra-chat-header-title {
  font-weight: 600;
  font-size: 15px;
}
.vektra-chat-header-actions {
  display: flex;
  align-items: center;
  gap: 4px;
}
/* Study suggestion (FEAT-038): the lightbulb, its bubble, and a screen-reader-only region. */
.vektra-chat-suggestion {
  background: none;
  border: none;
  cursor: pointer;
  font-size: 16px;
  padding: 4px;
  line-height: 1;
}
.vektra-chat-suggestion:focus-visible {
  outline: 2px solid var(--vektra-primary, ${t.primary});
  outline-offset: 1px;
  border-radius: 4px;
}
.vektra-chat-msg.suggestion {
  border-left: 3px solid var(--vektra-primary, ${t.primary});
}
/* the action buttons are icon-only (line-height 0): this one carries text, which would wrap
   onto itself */
.vektra-chat-msg-action.vektra-chat-suggestion-hide {
  font-size: 12px;
  line-height: 1.3;
  white-space: nowrap;
}
/* the thumbs are emoji text: with line-height 0 the target was 8 px high (WCAG 2.5.8: 24 px) */
.vektra-chat-msg-action.vektra-chat-suggestion-rate {
  min-width: 24px;
  min-height: 24px;
  line-height: 1;
}
.vektra-chat-suggestion-title {
  font-weight: 600;
  margin-bottom: 4px;
}
.vektra-chat-sr-only {
  position: absolute;
  width: 1px;
  height: 1px;
  overflow: hidden;
  clip: rect(0 0 0 0);
  white-space: nowrap;
}
.vektra-chat-new,
.vektra-chat-delete,
.vektra-chat-enlarge,
.vektra-chat-close {
  background: none;
  border: none;
  cursor: pointer;
  font-size: 18px;
  color: ${t.textSecondary};
  padding: 4px;
  line-height: 1;
}
.vektra-chat-new,
.vektra-chat-delete {
  font-size: 16px;
}
.vektra-chat-new:hover,
.vektra-chat-delete:hover,
.vektra-chat-enlarge:hover,
.vektra-chat-close:hover {
  color: ${t.text};
}
.vektra-chat-enlarge {
  display: inline-flex;
  align-items: center;
  justify-content: center;
}
.vektra-chat-enlarge[aria-pressed="true"] {
  color: var(--vektra-primary, ${t.primary});
}
.vektra-chat-enlarge:focus-visible {
  outline: 2px solid var(--vektra-primary, ${t.primary});
  outline-offset: 1px;
  border-radius: 4px;
}
/* Armed state of the two-step delete: the icon says what the next click does. */
.vektra-chat-delete.armed {
  color: ${t.danger};
  transform: scale(1.15);
}

.vektra-chat-messages {
  flex: 1;
  overflow-y: auto;
  padding: 16px;
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.vektra-chat-msg {
  max-width: 85%;
  padding: 10px 14px;
  border-radius: 12px;
  line-height: 1.5;
  word-wrap: break-word;
}
.vektra-chat-msg.user {
  align-self: flex-end;
  background: var(--vektra-primary, ${t.userBubble});
  color: ${t.userText};
  border-bottom-right-radius: 4px;
}
.vektra-chat-msg.assistant {
  align-self: flex-start;
  background: ${t.assistantBubble};
  color: ${t.assistantText};
  border-bottom-left-radius: 4px;
}

/* Per-answer actions (copy, back to start). Hidden while a streamed answer
   has no text yet, so an empty bubble does not offer to copy nothing. */
.vektra-chat-msg-actions {
  display: flex;
  align-items: center;
  gap: 2px;
  margin-top: 6px;
  margin-left: -4px;
  opacity: 0.7;
  transition: opacity 0.15s;
}
.vektra-chat-msg-body:empty ~ .vektra-chat-msg-actions {
  display: none;
}
.vektra-chat-msg.assistant:hover .vektra-chat-msg-actions,
.vektra-chat-msg-actions:focus-within {
  opacity: 1;
}
.vektra-chat-msg-action {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  background: none;
  border: none;
  border-radius: 4px;
  padding: 4px;
  cursor: pointer;
  color: ${t.textSecondary};
  line-height: 0;
}
/* Back-to-start is hidden when the answer fits in the list (see chat-ui). */
.vektra-chat-msg-action[hidden] {
  display: none;
}
.vektra-chat-msg-action:hover {
  color: ${t.text};
  background: ${t.border};
}
.vektra-chat-msg-action:focus-visible {
  outline: 2px solid var(--vektra-primary, ${t.primary});
  outline-offset: 1px;
}
.vektra-chat-msg-status {
  margin-left: 4px;
  font-size: 12px;
  color: ${t.textSecondary};
}

.vektra-chat-msg.assistant p {
  margin: 0 0 8px 0;
}
.vektra-chat-msg.assistant p:last-child {
  margin-bottom: 0;
}
.vektra-chat-msg.assistant h3,
.vektra-chat-msg.assistant h4,
.vektra-chat-msg.assistant h5,
.vektra-chat-msg.assistant h6 {
  margin: 12px 0 4px 0;
  font-size: 14px;
  font-weight: 600;
}
.vektra-chat-msg.assistant ul,
.vektra-chat-msg.assistant ol {
  margin: 4px 0 8px 0;
  padding-left: 20px;
}
.vektra-chat-msg.assistant li {
  margin-bottom: 2px;
}
.vektra-chat-msg.assistant code {
  background: ${t.bgSecondary};
  padding: 1px 4px;
  border-radius: 3px;
  font-size: 13px;
  font-family: "SFMono-Regular", Consolas, "Liberation Mono", Menlo, monospace;
}
.vektra-chat-msg.assistant pre {
  background: ${t.bgSecondary};
  padding: 8px 12px;
  border-radius: 6px;
  overflow-x: auto;
  margin: 8px 0;
}
.vektra-chat-msg.assistant pre code {
  background: none;
  padding: 0;
  font-size: 12px;
}
.vektra-chat-msg.assistant a {
  color: var(--vektra-primary, ${t.primary});
  text-decoration: underline;
}
.vektra-chat-msg.assistant strong {
  font-weight: 600;
}

.vektra-chat-msg sup.vektra-cite {
  font-size: 0.75em;
  vertical-align: super;
  line-height: 1;
}
.vektra-chat-msg sup.vektra-cite.linked {
  color: var(--vektra-primary, ${t.primary});
  cursor: help;
  font-weight: 600;
}
.vektra-chat-sources {
  margin-top: 8px;
  padding-top: 8px;
  border-top: 1px solid ${t.border};
  font-size: 12px;
  color: ${t.textSecondary};
}
.vektra-chat-sources-toggle {
  background: none;
  border: none;
  cursor: pointer;
  color: var(--vektra-primary, ${t.primary});
  font-size: 12px;
  padding: 0;
  font-family: inherit;
}
.vektra-chat-sources-toggle:hover {
  text-decoration: underline;
}
.vektra-chat-sources-toggle:focus-visible {
  outline: 2px solid var(--vektra-primary, ${t.primary});
  outline-offset: 2px;
  border-radius: 4px;
}
.vektra-chat-sources-list {
  display: none;
  margin-top: 4px;
}
.vektra-chat-sources-list.open {
  display: block;
}
.vektra-chat-source-item {
  margin-top: 6px;
  padding: 6px 8px;
  border-left: 2px solid ${t.border};
  font-size: 12px;
  line-height: 1.4;
}
.vektra-chat-source-num {
  font-weight: 600;
  color: var(--vektra-primary, ${t.primary});
  margin-right: 4px;
}
.vektra-chat-source-text {
  color: ${t.text};
}
.vektra-chat-source-snippet {
  color: ${t.textSecondary};
  font-size: 11px;
  margin-top: 2px;
  font-style: italic;
}

.vektra-chat-status {
  padding: 8px 12px;
  background: ${t.bgSecondary};
  color: ${t.textSecondary};
  font-size: 13px;
  text-align: center;
  border-radius: 6px;
  border: 1px solid ${t.border};
  margin-bottom: 8px;
}

.vektra-chat-input-area {
  display: flex;
  align-items: center;
  padding: 12px 16px;
  border-top: 1px solid ${t.border};
  background: ${t.bgSecondary};
  gap: 8px;
  flex-shrink: 0;
}
.vektra-chat-input {
  flex: 1;
  padding: 8px 12px;
  border: 1px solid ${t.border};
  border-radius: 8px;
  background: ${t.inputBg};
  color: ${t.text};
  font-size: 14px;
  outline: none;
  font-family: inherit;
}
.vektra-chat-input:focus-visible {
  outline: 2px solid var(--vektra-primary, ${t.primary});
  outline-offset: -1px;
}
.vektra-chat-input::placeholder {
  color: ${t.textSecondary};
}
.vektra-chat-send {
  background: var(--vektra-primary, ${t.primary});
  color: #fff;
  border: none;
  border-radius: 8px;
  padding: 8px 16px;
  cursor: pointer;
  font-size: 14px;
  font-weight: 500;
  transition: background 0.2s;
}
.vektra-chat-send:hover {
  background: var(--vektra-primary, ${t.primaryHover});
  filter: brightness(0.92);
}
.vektra-chat-send:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.vektra-chat-btn-icon {
  width: 28px;
  height: 28px;
  display: block;
}

.vektra-chat-powered-by {
  padding: 6px 12px;
  text-align: center;
  font-size: 11px;
  color: ${t.textSecondary};
  background: ${t.bgSecondary};
  border-top: 1px solid ${t.border};
  flex-shrink: 0;
}
.vektra-chat-powered-by a {
  color: ${t.textSecondary};
  text-decoration: underline;
}

@media (prefers-reduced-motion: reduce) {
  .vektra-chat-btn,
  .vektra-chat-panel,
  .vektra-chat-msg-actions,
  .vektra-chat-send {
    transition: none;
  }
  .vektra-chat-btn:hover {
    transform: none;
  }
}

@media (max-width: 480px) {
  /* Full-width on small screens whether or not the panel is enlarged; the
     toggle has nothing to do here, so it is hidden. */
  .vektra-chat-panel,
  .vektra-chat-panel.panel-large {
    width: calc(100vw - 16px);
    height: calc(100vh - 80px);
    bottom: 8px;
    right: 8px;
    border-radius: 8px;
  }
  .vektra-chat-btn {
    bottom: 16px;
    right: 16px;
  }
  .vektra-chat-enlarge {
    display: none;
  }
}
`;
}
