# Implementation Plan: Study suggestions in the course tutor (FEAT-038, "lampadina")

**ID**: 20261202-120000-learn-study-suggestions
**Status**: active
**Branch**: feat/learn-proactive-tutor
**Created**: 2026-12-02T12:00:00Z
**Updated**: 2026-12-02T20:00:00Z
**Approved**: 2026-12-02 (user: "procedi")

## Traceability

**Source**: FEAT-038 (product owner idea after the F1 demo, 2026-11-20)
**Source Type**: backlog

## References

### Requirements
- REQ-104: Study suggestion from the student's own quiz results @.s2s/requirements.md
- REQ-105: Only what the student can already see @.s2s/requirements.md
- REQ-106: Nothing stored about the student @.s2s/requirements.md
- BR-017: A study suggestion never talks about the grade @.s2s/requirements.md
- NFR-024: Study suggestion time and load @.s2s/requirements.md
- EX-024, OQ-036 (production enabling waits for the DPO)

### Decisions
- ADR-0034 (this feature), ADR-0033 (no LMS name in vektra-learn), ADR-0025 (widget)

### Dependencies
- none on the Vektra side. The adapter part (block_vektra) is owned by the vektra-moodle session
  and is requested in Notes; F1 end-to-end needs both.

## Overview

The widget, on open, asks the adapter for a suggestion. The adapter reads the student's own quiz
results as the student, keeps the questions the student can see were wrong, and calls Vektra
server to server with the student's dashboard token. Vektra retrieves from the course namespace,
writes one short suggestion with citations, stores nothing about the student, and answers. The
widget shows a lightbulb; the student can open, hide or rate it.

## Tasks

### M1. Spec and design
- [x] REQ-104..REQ-106, BR-017, NFR-024, EX-024, OQ-036, EX-018 amended (`.s2s/requirements.md`)
- [x] ADR-0034
- [x] BACKLOG: FEAT-038 -> in_progress; FEAT-031/032/036/037 statuses aligned with what was merged (plugin #23)

### M2. Vektra service (vektra-learn)
- [x] Settings: `VEKTRA_LEARN_SUGGESTIONS_ENABLED` (default false), `VEKTRA_LEARN_SUGGESTIONS_SECRET` (rating_ref HMAC; required only when enabled, startup refusal otherwise), timeout; `.env.example` and `docs/reference/configuration.md`
- [x] Retrieval without persistence: reuse the pipeline's pre-LLM steps (`AdvancedQueryPipeline._run_pre_llm_steps`, same filters as `/learn/query`) through a public method that writes no QueryTrace and no conversation; a test proves 0 rows in `query_traces` / `conversation_turns` after a suggestion
- [x] `vektra_learn/suggestions.py`: request/response schemas (`extra="forbid"`, <= 10 items, bounded `quiz`/`text`, language), prompt template (BR-017 rules, ~80 words, cite only given chunks), LLM call through the registry provider, post-check (D6), citations mapped like `/learn/query`
- [x] Route `POST /api/v1/learn/suggestions` (dashboard token, namespace from token as `/learn/query`; flag off -> `{"suggestion": null}` with no LLM call; any failure -> `null`, counted)
- [x] Logging discipline: no item text, no suggestion text, no `sub` in logs; structlog test with canaries
- [x] Counters: migration `0010_learn_suggestion_counters` (course_id, day, produced, none, failed, up, down); no student column
- [x] Rating: `rating_ref` HMAC (course, issued_at, nonce), expiry 24 h; `POST /api/v1/learn/suggestions/rating` (dashboard token, course must match), replay refused (nonce set in memory until expiry; documented as best effort across workers)
- [x] Unit + API tests, including: extra field rejected, flag off makes 0 LLM calls, empty retrieval -> null, post-check refuses grade wording, canary scan of DB/logs (REQ-106)

### M3. Widget (vektra-learn/widget, served by Vektra)
- [x] `data-suggestion-url` attribute (adapter endpoint, same-origin, like `data-token-refresh-url`); absent -> feature invisible
- [x] On open: one background call; lightbulb only on a non-null suggestion; no error UI on failure
- [x] Suggestion panel: text with citations (existing markdown/citation rendering), "Nascondi" (localStorage per course, try/catch), thumbs up/down -> rating route
- [x] Strings it/en; keyboard and screen-reader operable (aria-live polite on arrival)
- [x] `node --test` tests; rebuild `static/vektra-chat.js`

### M4. Quality and docs
- [ ] Suggestion evaluation set (synthetic quiz questions from the F1 demo course): 0 BR-017 violations, citations only from retrieved chunks; report in `.local/` (no real data)
- [x] `docs/reference/api.md` (two routes), learn widget README (new attribute), CHANGELOG
- [x] `/code-review` on the diff (high: 8 findings, all fixed: hidden sources, prompt budget, show_sources, lightbulb after new chat, adapter key, wording regex, nested timeouts, archived names), full test suite green

### M5. End to end on F1 (after the adapter part)
- [ ] F1: flag on, block setting on in the demo course, a student with a graded quiz -> lightbulb with material citation
- [ ] A quiz whose "whether correct" is hidden yields no lightbulb (REQ-105)
- [ ] NFR-024 timing measured; demo restore still works

## State & Data Lifecycle

| Element | Created by | Updated by | Removed by |
|---|---|---|---|
| Suggestion request items | adapter, per request | never | end of request (never stored) |
| Suggestion text | Vektra, per request | never | end of request; adapter LMS session copy ends with the session |
| `learn_suggestion_counters` row | first event of a course/day | each event (increment) | not purged (content-free); dropped with the course namespace if one is deleted (task in M2 if needed) |
| rating nonce set | rating route | expiry sweep | process restart or 24 h expiry |

## Acceptance Criteria

- [ ] All acceptance criteria of REQ-104..REQ-106, BR-017, NFR-024 met or reported BLOCKED with the reason
- [ ] The LMS boundary guard stays green with no new baseline entry
- [ ] With the flag off, behaviour of the tutor is byte-identical to today

## Testing approach

Unit and API tests in `vektra-learn/tests` with a fake LLM and fake vector store (no network).
Canary scans for REQ-106 over the test DB and captured logs. Widget tests with `node --test`.
End to end on F1 only after the adapter part lands; an unrunnable F1 check is reported BLOCKED,
never passed.

## Integration

Adapter contract (ADR-0034 D2) for the vektra-moodle session: widget attribute
`data-suggestion-url`; adapter endpoint (session + sesskey); reads attempts as the student under
current review options; sends `{"language", "items": [{"quiz", "text"}]}` with the dashboard token
to `POST /api/v1/learn/suggestions` (amended after review: adapter API key as Bearer, student token in
`X-Vektra-Learn-Token`; adapter timeout 30 s); caches the response in the student's session; teacher block
setting "Suggerimenti di studio" (default off); privacy provider text updated.

## Notes

- Request to vektra-moodle (block_vektra) SENT 2026-12-02 with the Integration contract above and
  the REQ-105 canary tests on Moodle 4.3 and 5.2.
- Platform revision `0010` is not implied by the assess head (assess depends on `0009`): the
  assess integration tests now expect platform head `0010`; prod install adds `0010`.
- Implemented beyond the first draft: citations renumbered 1..k in order of first use (the widget
  maps `[k]` to `sources[k-1]`); namespace resolved as `/learn/query` (enrollment when required).
- Production: operator flag stays off until OQ-036 (DPO) is answered.
- F1 2026-12-02: every positive came back `null`. Cause: the 10 questions were joined into one
  retrieval query and the reranker scored that mixture below the threshold for every chunk (the
  same questions one by one found their slides; the embedder was NOT the cause: on the 27 F1 quiz
  questions the current multilingual MiniLM finds the right slide for 21/24 one by one). Fix:
  search the 3 most recent questions one at a time and merge round robin, within 40% of the time
  budget (one search costs ~10-14 s on the F1 CPU reranker). Verified on F1 with the block's own
  request body: suggestion produced in ~15 s (warm model).
