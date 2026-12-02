# ADR-0034: Study suggestions: the LMS adapter collects as the student, Vektra answers statelessly

**Status**: accepted (2026-12-02, scope agreed with the user; production enabling waits for OQ-036)
**Date**: 2026-12-02
**Requirements**: REQ-104, REQ-105, REQ-106, BR-017, NFR-024, EX-024, OQ-036
**Backlog**: FEAT-038
**Respects**: [ADR-0033](ADR-0033-lms-provider-protocol.md) (no LMS name in vektra-learn), [ADR-0025](ADR-0025-learn-chatbot-widget.md) (widget served by Vektra)

## Context

The product owner asked for a "proactive" course tutor: when a student opens the tutor, it
suggests what to review, based on the quizzes the student already took. Three constraints shape
the design:

1. **Only what the student can see.** Quiz review options decide, per attempt and per moment,
   whether a student may see that an answer was wrong, the right answer, the feedback. The
   assessment vertical reads the LMS with a service account and therefore needs BR-011 and an
   allowlist extraction to undo teacher visibility. That is heavy machinery for a lightbulb.
2. **No student profile.** Grades are personal data (OQ-036). The less Vektra receives and keeps,
   the smaller the data-protection question.
3. **The LMS boundary.** vektra-learn is LMS-neutral (ADR-0033): an LMS calls in, Vektra never
   calls out to an LMS from vektra-learn.

## Decision

### D1. The adapter collects, as the student

The LMS plugin that embeds the tutor (block_vektra for Moodle) reads the quiz results **inside
the LMS, in the student's own request, with the student's own permissions and the review options
in force now**. It keeps only questions whose wrong or partly wrong outcome the student can see
now, and from each keeps only the quiz name and the question text as plain text (REQ-105). It
never reads with a service account.

Why: the LMS already computes what the student may see; asking it as the student is the only
reading that cannot leak more than the review page shows. No filtering logic has to be rebuilt in
Vektra.

### D2. The call goes server to server, with the student's dashboard token

The widget, on open, calls a new adapter endpoint (Moodle: `blocks/vektra/suggestion.php`,
session and sesskey checked, like the existing token refresh). The adapter collects the items and
calls Vektra **from the server**:

`POST /api/v1/learn/suggestions`, with the student's dashboard token (the same token the widget
uses for `/learn/query`; namespace and course come from it, as for `/learn/query`) and the
adapter's API key (see the amendment below).

Body: `{"language": "it", "items": [{"quiz": "...", "text": "..."}]}`, at most 10 items, bounded
lengths, `extra="forbid"`.

Response: `{"suggestion": "..." | null, "sources": [...], "rating_ref": "..."}`. `null` means no
lightbulb (nothing relevant, flag off, error); the adapter passes it to the widget unchanged.

**Amended 2026-12-02 (code review):** the dashboard token alone would let a student call the
route from the page (the widget holds that token) with arbitrary text, one LLM call per request,
and mint unlimited rating references. The route therefore requires TWO credentials:
`Authorization: Bearer <adapter API key>` (`query` scope, which the browser never holds) and
`X-Vektra-Learn-Token: <student dashboard token>` (course binding). The response also carries
`show_sources` (FEAT-014, resolved as for the tutor). Timeouts nest: Vektra <= 25 s, adapter
30 s, widget 35 s. Chunks hidden from students (FEAT-026) are dropped before the prompt.

Why server to server: the question texts never travel through the browser, and the adapter can
keep the answer in the student's LMS session (NFR-024) without Vektra storing anything. Why the
dashboard token and not the adapter's API key: it scopes the request to one course exactly as the
tutor query is scoped, with no new trust relationship.

### D3. Vektra is stateless for this feature

The suggestion service retrieves from the course namespace with the tutor's own pipeline
(visibility rules, `[no-ai]`, thresholds), builds the prompt from the retrieved chunks and the
question texts, calls the LLM, and returns. It writes no conversation, no QueryTrace text, no
content log line, no cache. It ignores the token's `sub`: the subject is neither logged nor used.
Only content-free per-course counters are kept: produced, none, failed (REQ-106).

### D4. Rating without identity

`rating_ref` is an HMAC over (course, issue time, random nonce) with a short expiry, signed with a
Vektra secret. `POST /api/v1/learn/suggestions/rating` (dashboard token, from the widget) with
`{"rating_ref": "...", "rating": "up"|"down"}` increments a per-course counter once per ref (the
used nonces are kept until expiry only, to refuse a replay). No student id and no text are stored.

### D5. Two switches, both OFF

`VEKTRA_LEARN_SUGGESTIONS_ENABLED` (operator, default false; off -> the route answers
`{"suggestion": null}` without calling the LLM) and a per-block setting chosen by the teacher in
the adapter (default off; off -> the adapter never calls). Production enabling waits for OQ-036.

### D6. Wording rules in the prompt and a post-check

The prompt carries BR-017 (no grade, score, outcome prediction, correct answer or judgement). A
deterministic post-check refuses a suggestion that contains a number followed by a grade word
(`/30`, `punti`, `voto`, `%`) or a grade word near "prenderai/passerai"; a refused suggestion
becomes `null`, counted as failed. The suggestion cites with the tutor's citation format
(REQ-055) and only chunks retrieved for that request.

## Consequences

- vektra-learn gains one service module and two routes, no table except the counters, no LMS
  import (the structural guard of ADR-0033 stays green without new baseline entries).
- The adapter owns the LMS-specific part (reading attempts under review options), where the LMS
  API does the hard work. Moodle 4.3 and 5.2 both expose it to plugin code.
- No suggestion history: a student cannot scroll back to yesterday's lightbulb. Accepted (EX-024).
- An adapter that sends wrong items (for example correct answers) breaks REQ-105 without Vektra
  noticing. Mitigation: the schema accepts only `quiz` and `text`, and the adapter's tests carry
  canaries (REQ-105 acceptance).

## Alternatives rejected

- **Vektra reads the LMS through LmsProvider.** Puts an LMS read into vektra-learn (ADR-0033),
  uses a service account with teacher visibility (needs BR-011-style filtering), needs a mapping
  from token subject to LMS user. Rejected.
- **The widget sends the items from the browser.** Puts the student's results into the page and
  into a browser request, and needs a client-side cache. Rejected for minimisation.
- **Precomputed suggestions after each quiz (event-driven).** Requires storing a suggestion per
  student: a profile, which the product owner excluded. Rejected.
