"""Study suggestions (FEAT-038, ADR-0034): schema, wording, citations, rating, routes, no traces."""

from __future__ import annotations

import asyncio
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from structlog.testing import capture_logs

from vektra_learn import api as learn_api
from vektra_learn.suggestions import (
    MAX_ANSWER_TOKENS,
    MAX_ITEMS,
    RATING_TTL_S,
    RETRIEVAL_ITEMS,
    TOP_K,
    ReplayGuard,
    SuggestionItem,
    SuggestionRequest,
    cited_numbers,
    issue_rating_ref,
    make_suggestion,
    merge_results,
    retrieval_questions,
    verify_rating_ref,
    wording_ok,
)
from vektra_shared.http_errors import register_error_handlers
from vektra_shared.types import CompletionResponse, SearchResult

SECRET = "s" * 40
CANARY_Q = "CANARY-QUESTION-7f3a qual e il ruolo del rinforzo vicario"
CANARY_A = "Ripassa il modello di Bandura CANARY-ANSWER-91bc nelle slide [1]."


def _chunk(text: str = "Bandura: apprendimento per osservazione") -> SearchResult:
    return SearchResult(
        chunk_id=str(uuid4()), score=0.9, text_snippet=text, document_id=uuid4()
    )


class _Retriever:
    def __init__(self, chunks: list[SearchResult]) -> None:
        self.chunks = chunks
        self.calls: list[Any] = []

    async def retrieve(self, query: Any) -> list[SearchResult]:
        self.calls.append(query)
        return self.chunks


def _llm(answer: str) -> MagicMock:
    llm = MagicMock()
    llm.complete = AsyncMock(
        return_value=CompletionResponse(
            content=answer,
            model="m",
            prompt_tokens=1,
            completion_tokens=1,
            total_tokens=2,
        )
    )
    return llm


async def _no_names(_chunks: Any) -> dict[str, str]:
    return {}


def _req(text: str = CANARY_Q, n: int = 1) -> SuggestionRequest:
    return SuggestionRequest(
        items=[SuggestionItem(quiz="Quiz 2", text=text) for _ in range(n)]
    )


# ---------------------------------------------------------------------------
# Schema: only quiz name and question text (REQ-104)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        {"items": [{"quiz": "q", "text": "t", "correct_answer": "x"}]},
        {"items": [{"quiz": "q", "text": "t", "grade": 3}]},
        {"items": [{"quiz": "q", "text": "t"}], "student": "x"},
        {"items": []},
        {"items": [{"quiz": "q", "text": "t"}] * (MAX_ITEMS + 1)},
        {"items": [{"quiz": "q", "text": 7}]},
        {"items": [{"quiz": "q", "text": "t"}], "language": "fr"},
    ],
)
def test_the_request_accepts_nothing_beyond_quiz_name_and_question_text(
    body: dict[str, Any],
) -> None:
    with pytest.raises(ValidationError):
        SuggestionRequest.model_validate(body)


def test_each_retrieval_question_is_bounded_and_only_the_most_recent_are_searched() -> (
    None
):
    qs = retrieval_questions(_req("parola " * 500, n=MAX_ITEMS).items)
    assert len(qs) == RETRIEVAL_ITEMS
    assert all(len(q) <= 1500 for q in qs)


def test_the_most_recent_questions_are_searched_one_by_one() -> None:
    req = SuggestionRequest(
        items=[SuggestionItem(quiz="Q", text=f"domanda  {n}") for n in range(5)]
    )
    assert retrieval_questions(req.items) == ["domanda 0", "domanda 1", "domanda 2"]


def test_the_merge_takes_turns_skips_duplicates_and_hidden_chunks() -> None:
    a1, a2, b1, shared = _chunk("a1"), _chunk("a2"), _chunk("b1"), _chunk("shared")
    hidden = SearchResult(
        chunk_id=str(uuid4()),
        score=0.99,
        text_snippet="riservato",
        document_id=uuid4(),
        metadata={"hidden_from_students": True},
    )
    merged = merge_results([[shared, a1, a2], [hidden, shared, b1], []], TOP_K)
    assert [c.text_snippet for c in merged] == ["shared", "a1", "a2", "b1"]
    assert merge_results([[a1, a2], [b1]], 2) == [a1, b1]
    assert merge_results([], TOP_K) == []


class _PerQuestion:
    """Each question finds its own chunk; a joined query would find nothing."""

    def __init__(self) -> None:
        self.calls: list[Any] = []

    async def retrieve(self, query: Any) -> list[SearchResult]:
        self.calls.append(query)
        if "\n" in query.question:
            return []
        return [_chunk(f"slide su {query.question}")]


async def test_several_topics_are_retrieved_one_question_at_a_time() -> None:
    req = SuggestionRequest(
        items=[
            SuggestionItem(quiz="Q", text=t)
            for t in ("Skinner box", "piccolo Albert", "Bandura", "Pavlov")
        ]
    )
    retriever, llm = _PerQuestion(), _llm("Ripassa [1] e [3].")
    out = await make_suggestion(
        req, namespace="ns", retriever=retriever, llm=llm, model="m", names=_no_names
    )
    assert [c.question for c in retriever.calls] == [
        "Skinner box",
        "piccolo Albert",
        "Bandura",
    ]
    assert all(
        c.namespace == "ns" and c.conversation_id is None for c in retriever.calls
    )
    assert out.outcome == "produced"
    assert [s["snippet"] for s in out.sources] == [
        "slide su Skinner box",
        "slide su Bandura",
    ]


# ---------------------------------------------------------------------------
# Wording (BR-017) and citations
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "Hai preso 18/30 [1].",
        "Hai fatto 3 punti su 5 [1].",
        "Hai 7 su 10 [1].",
        "La risposta corretta e' B [1].",
        "Il tuo voto [1].",
        "Con un ripasso passerai l'esame [1].",
        "La risposta corretta è B [1].",
        "Era facile [1].",
        "Your score was low [1].",
        "You scored 5 points. Review cell division [1].",
        "Hai totalizzato poco [1].",
        "The correct answer is B [1].",
    ],
)
def test_the_wording_check_refuses_grades_predictions_answers_and_judgements(
    text: str,
) -> None:
    assert not wording_ok(text)


@pytest.mark.parametrize(
    "text",
    [
        "Ripassa l'apprendimento per osservazione nelle slide su Bandura [1].",
        "Ripassa i 3 punti chiave della slide 4/12 [1].",
        "Il 60% dei casi descritti nel capitolo 2 [1] riguarda il rinforzo.",
    ],
)
def test_the_wording_check_accepts_plain_study_advice(text: str) -> None:
    assert wording_ok(text)


def test_citations_must_exist_and_be_in_range() -> None:
    assert cited_numbers("vedi [2] e [1] e [2]", 2) == [2, 1]
    assert cited_numbers("nessuna citazione", 2) is None
    assert cited_numbers("vedi [3]", 2) is None
    assert cited_numbers("vedi [1] e [100]", 1) is None


# ---------------------------------------------------------------------------
# make_suggestion
# ---------------------------------------------------------------------------


async def test_a_suggestion_cites_only_the_retrieved_chunks() -> None:
    chunks = [_chunk(), _chunk("altro")]
    retriever = _Retriever(chunks)
    out = await make_suggestion(
        _req(),
        namespace="ns",
        retriever=retriever,
        llm=_llm(CANARY_A),
        model="m",
        names=_no_names,
    )
    assert out.outcome == "produced" and out.text == CANARY_A
    assert [s["chunk_id"] for s in out.sources] == [chunks[0].chunk_id]
    assert retriever.calls[0].namespace == "ns"
    assert retriever.calls[0].conversation_id is None


@pytest.mark.parametrize(
    ("chunks", "answer", "outcome"),
    [
        ([], CANARY_A, "none"),
        ([_chunk()], "NESSUNO", "none"),
        ([_chunk()], "Ripassa Bandura.", "failed"),  # no citation
        ([_chunk()], "Ripassa Bandura [4].", "failed"),  # not retrieved
        ([_chunk()], "Hai preso 3 punti su 5, ripassa [1].", "failed"),
        ([_chunk()], "x [1] " + "y" * 2000, "failed"),
    ],
)
async def test_no_material_or_a_bad_answer_gives_no_suggestion(
    chunks: list[SearchResult], answer: str, outcome: str
) -> None:
    llm = _llm(answer)
    out = await make_suggestion(
        _req(),
        namespace="ns",
        retriever=_Retriever(chunks),
        llm=llm,
        model="m",
        names=_no_names,
    )
    assert out.outcome == outcome and out.text is None
    if not chunks:
        llm.complete.assert_not_awaited()


async def test_a_leading_label_is_removed() -> None:
    out = await make_suggestion(
        _req(),
        namespace="ns",
        retriever=_Retriever([_chunk()]),
        llm=_llm("Suggerimento: Ripassa Bandura nel materiale [1]."),
        model="m",
        names=_no_names,
    )
    assert out.text == "Ripassa Bandura nel materiale [1]."


async def test_citations_are_renumbered_in_order_of_first_use() -> None:
    chunks = [_chunk("a"), _chunk("b"), _chunk("c")]
    out = await make_suggestion(
        _req(),
        namespace="ns",
        retriever=_Retriever(chunks),
        llm=_llm("Ripassa [3], poi [1] e ancora [3]."),
        model="m",
        names=_no_names,
    )
    assert out.text == "Ripassa [1], poi [2] e ancora [1]."
    assert [(s["n"], s["chunk_id"]) for s in out.sources] == [
        (1, chunks[2].chunk_id),
        (2, chunks[0].chunk_id),
    ]


async def test_a_pipeline_without_retrieve_is_a_failure_not_an_answer() -> None:
    out = await make_suggestion(
        _req(),
        namespace="ns",
        retriever=object(),
        llm=_llm(CANARY_A),
        model="m",
        names=_no_names,
    )
    assert out.outcome == "failed"


# ---------------------------------------------------------------------------
# Rating reference (ADR-0034 D4)
# ---------------------------------------------------------------------------


def test_a_rating_ref_is_bound_to_course_secret_and_time() -> None:
    now = time.time()
    ref = issue_rating_ref(SECRET, "C1", now)
    assert verify_rating_ref(SECRET, ref, "C1", now) is not None
    assert verify_rating_ref(SECRET, ref, "C2", now) is None
    assert verify_rating_ref("t" * 40, ref, "C1", now) is None
    assert verify_rating_ref(SECRET, ref, "C1", now + RATING_TTL_S + 1) is None
    assert verify_rating_ref(SECRET, ref + "x", "C1", now) is None
    assert verify_rating_ref(SECRET, "garbage", "C1", now) is None


def test_the_replay_guard_accepts_a_nonce_once_until_it_expires() -> None:
    guard = ReplayGuard()
    assert guard.first_use("n", 100.0, now=0)
    assert not guard.first_use("n", 100.0, now=1)
    assert guard.first_use("n", 300.0, now=200)  # expired entry swept


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


class _KeyStore:
    """The adapter's key has ``query``; anything else (a student's JWT) is unknown."""

    keys = {"adapter-key": ["query"], "ingest-key": ["ingest"]}

    async def lookup_by_token(self, token: str) -> Any:
        from vektra_shared.auth import ApiKeyInfo

        scopes = self.keys.get(token)
        return None if scopes is None else ApiKeyInfo(key_id=uuid4(), scopes=scopes)


def _app(
    *,
    enabled: bool = True,
    retriever: Any = None,
    llm: Any = None,
    timeout_s: float = 5.0,
) -> tuple[FastAPI, dict[str, Any]]:
    app = FastAPI()
    register_error_handlers(app)
    app.include_router(learn_api.router)
    payload: dict[str, Any] = {
        "sub": "student-77",
        "course_id": "C1",
        "namespace": "ns1",
    }
    app.dependency_overrides[learn_api._validate_dashboard_token] = lambda: payload
    app.dependency_overrides[learn_api._student_token_header] = lambda: payload
    app.dependency_overrides[learn_api._get_service] = lambda: MagicMock()

    async def _session():  # type: ignore[no-untyped-def]
        yield AsyncMock()

    app.dependency_overrides[learn_api._get_session] = _session
    registry = MagicMock()
    slots = {
        "query_pipeline": retriever
        if retriever is not None
        else _Retriever([_chunk()]),
        "llm": llm if llm is not None else _llm(CANARY_A),
        "key_store": _KeyStore(),
    }
    registry.get = lambda cat, _name="default": slots[cat]
    st = app.state
    st.registry = registry
    st.learn_require_enrollment = False
    st.learn_suggestions_enabled = enabled
    st.learn_suggestions_secret = SECRET
    st.learn_suggestions_timeout_s = timeout_s
    st.learn_suggestions_model = "m"
    st.db_session_factory = None
    return app, payload


async def _post(
    app: FastAPI, path: str, body: dict[str, Any], bearer: str = "adapter-key"
) -> Any:
    headers = {
        "Authorization": f"Bearer {bearer}",
        "X-Vektra-Learn-Token": "student-jwt",
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        return await c.post(path, json=body, headers=headers)


BODY = {"language": "it", "items": [{"quiz": "Quiz 2", "text": CANARY_Q}]}


async def test_the_route_returns_a_suggestion_with_sources_and_a_rating_ref() -> None:
    retriever = _Retriever([_chunk()])
    app, _ = _app(retriever=retriever)
    r = await _post(app, "/api/v1/learn/suggestions", BODY)
    assert r.status_code == 200
    body = r.json()
    assert body["suggestion"] == CANARY_A
    assert [s["n"] for s in body["sources"]] == [1]
    assert body["rating_ref"]
    assert retriever.calls[0].namespace == "ns1"


async def test_with_the_flag_off_nothing_is_retrieved_or_asked() -> None:
    retriever, llm = _Retriever([_chunk()]), _llm(CANARY_A)
    app, _ = _app(enabled=False, retriever=retriever, llm=llm)
    r = await _post(app, "/api/v1/learn/suggestions", BODY)
    assert r.json()["suggestion"] is None and r.json()["sources"] == []
    assert retriever.calls == []
    llm.complete.assert_not_awaited()


async def test_an_extra_field_is_refused_by_the_route() -> None:
    app, _ = _app()
    bad = {"items": [{"quiz": "q", "text": "t", "correct_answer": "B"}]}
    r = await _post(app, "/api/v1/learn/suggestions", bad)
    assert r.status_code == 422


async def test_a_timeout_gives_no_suggestion_and_no_error() -> None:
    llm = MagicMock()

    async def _slow(*_a: Any, **_k: Any) -> CompletionResponse:
        await asyncio.sleep(5)
        raise AssertionError("not reached")

    llm.complete = _slow
    app, _ = _app(llm=llm, timeout_s=0.05)
    r = await _post(app, "/api/v1/learn/suggestions", BODY)
    assert r.status_code == 200 and r.json()["suggestion"] is None


async def test_an_llm_error_gives_no_suggestion_and_logs_no_content() -> None:
    llm = MagicMock()
    llm.complete = AsyncMock(side_effect=RuntimeError(f"echo {CANARY_Q}"))
    app, _ = _app(llm=llm)
    with capture_logs() as logs:
        r = await _post(app, "/api/v1/learn/suggestions", BODY)
    assert r.json()["suggestion"] is None
    assert CANARY_Q not in repr(logs)


async def test_no_question_text_suggestion_or_subject_reaches_the_logs() -> None:
    """REQ-106: what is logged is the outcome and a count, nothing of the content."""
    app, payload = _app()
    with capture_logs() as logs:
        r = await _post(app, "/api/v1/learn/suggestions", BODY)
    assert r.json()["suggestion"] == CANARY_A
    dumped = repr(logs)
    assert "CANARY-QUESTION" not in dumped
    assert "CANARY-ANSWER" not in dumped
    assert payload["sub"] not in dumped
    assert any(e.get("event") == "learn_suggestion" for e in logs)


async def test_a_rating_counts_once_and_a_bad_ref_is_refused() -> None:
    app, _ = _app()
    learn_api._RATING_GUARD._used.clear()
    ref = (await _post(app, "/api/v1/learn/suggestions", BODY)).json()["rating_ref"]
    ok = await _post(
        app, "/api/v1/learn/suggestions/rating", {"rating_ref": ref, "rating": "up"}
    )
    assert ok.status_code == 204
    again = await _post(
        app, "/api/v1/learn/suggestions/rating", {"rating_ref": ref, "rating": "down"}
    )
    assert again.status_code == 400
    assert again.json()["error"]["code"] == "ERR-LEARN-009"
    other = issue_rating_ref(SECRET, "OTHER-COURSE")
    r = await _post(
        app, "/api/v1/learn/suggestions/rating", {"rating_ref": other, "rating": "up"}
    )
    assert r.status_code == 400


async def test_a_rating_is_refused_when_the_feature_is_off() -> None:
    app, _ = _app(enabled=False)
    ref = issue_rating_ref(SECRET, "C1")
    r = await _post(
        app, "/api/v1/learn/suggestions/rating", {"rating_ref": ref, "rating": "up"}
    )
    assert r.status_code == 400


@pytest.mark.parametrize(
    ("bearer", "status"), [("student-jwt", 401), ("ingest-key", 403)]
)
async def test_only_the_adapter_key_may_ask_for_a_suggestion(
    bearer: str, status: int
) -> None:
    """ADR-0034 D2: the browser holds the student's token, never an API key, so a student
    cannot send arbitrary text from the page."""
    llm = _llm(CANARY_A)
    app, _ = _app(llm=llm)
    r = await _post(app, "/api/v1/learn/suggestions", BODY, bearer=bearer)
    assert r.status_code == status
    llm.complete.assert_not_awaited()


async def test_the_student_token_header_is_required() -> None:
    app, _ = _app()
    del app.dependency_overrides[learn_api._student_token_header]
    app.state.learn_service = MagicMock()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post(
            "/api/v1/learn/suggestions",
            json=BODY,
            headers={"Authorization": "Bearer adapter-key"},
        )
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "ERR-LEARN-003"


async def test_hidden_material_is_never_offered_or_cited() -> None:
    """FEAT-026: a chunk hidden from students is dropped before the prompt."""
    hidden = SearchResult(
        chunk_id="h",
        score=0.95,
        text_snippet="SOLUZIONI riservate",
        document_id=uuid4(),
        metadata={"hidden_from_students": True},
    )
    visible = _chunk()
    llm = _llm("Ripassa [1].")
    out = await make_suggestion(
        _req(),
        namespace="ns",
        retriever=_Retriever([hidden, visible]),
        llm=llm,
        model="m",
        names=_no_names,
    )
    assert [s["chunk_id"] for s in out.sources] == [visible.chunk_id]
    prompt = llm.complete.await_args.args[0][1].content
    assert "SOLUZIONI riservate" not in prompt
    only_hidden = await make_suggestion(
        _req(),
        namespace="ns",
        retriever=_Retriever([hidden]),
        llm=_llm("x [1]"),
        model="m",
        names=_no_names,
    )
    assert only_hidden.outcome == "none"


async def test_the_prompt_is_bounded_and_the_answer_has_a_token_budget() -> None:
    llm = _llm(CANARY_A)
    await make_suggestion(
        _req("q" * 4000, n=MAX_ITEMS),
        namespace="ns",
        retriever=_Retriever([_chunk("m" * 20000) for _ in range(8)]),
        llm=llm,
        model="m",
        names=_no_names,
    )
    messages = llm.complete.await_args.args[0]
    assert sum(len(m.content) for m in messages) < 15000
    assert llm.complete.await_args.kwargs["max_tokens"] == MAX_ANSWER_TOKENS


async def test_the_source_visibility_follows_the_tutor_default() -> None:
    """FEAT-014: with sources hidden for the tutor, the suggestion says so too."""
    app, _ = _app()
    app.state.learn_show_sources_default = False
    r = await _post(app, "/api/v1/learn/suggestions", BODY)
    assert r.json()["suggestion"] == CANARY_A
    assert r.json()["show_sources"] is False


class _SlowRetriever(_PerQuestion):
    async def retrieve(self, query: Any) -> list[SearchResult]:
        await asyncio.sleep(0.05)
        return await super().retrieve(query)


async def test_a_slow_host_searches_fewer_questions_but_always_the_first() -> None:
    req = SuggestionRequest(
        items=[
            SuggestionItem(quiz="Q", text=t) for t in ("Skinner", "Albert", "Bandura")
        ]
    )
    slow = _SlowRetriever()
    out = await make_suggestion(
        req,
        namespace="ns",
        retriever=slow,
        llm=_llm("Ripassa [1]."),
        model="m",
        names=_no_names,
        retrieval_budget_s=0.0,
    )
    assert [c.question for c in slow.calls] == ["Skinner"]
    assert out.outcome == "produced"
    roomy = _SlowRetriever()
    await make_suggestion(
        req,
        namespace="ns",
        retriever=roomy,
        llm=_llm("Ripassa [1]."),
        model="m",
        names=_no_names,
        retrieval_budget_s=10.0,
    )
    assert len(roomy.calls) == RETRIEVAL_ITEMS


class _SlowAfterFirst(_PerQuestion):
    async def retrieve(self, query: Any) -> list[SearchResult]:
        found = await super().retrieve(query)
        if len(self.calls) > 1:
            await asyncio.sleep(5)
        return found


async def test_a_later_search_is_cut_at_the_remaining_budget() -> None:
    req = SuggestionRequest(
        items=[SuggestionItem(quiz="Q", text=t) for t in ("Skinner", "Albert")]
    )
    retriever = _SlowAfterFirst()
    began = time.monotonic()
    out = await make_suggestion(
        req,
        namespace="ns",
        retriever=retriever,
        llm=_llm("Ripassa [1]."),
        model="m",
        names=_no_names,
        retrieval_budget_s=0.2,
    )
    # the second search started inside the budget and was stopped when it ran out: the first
    # search's chunks still make the suggestion
    assert time.monotonic() - began < 2
    assert [c.question for c in retriever.calls] == ["Skinner", "Albert"]
    assert out.outcome == "produced"


async def test_the_searches_log_only_durations_and_counts() -> None:
    with capture_logs() as logs:
        await make_suggestion(
            _req(),
            namespace="ns",
            retriever=_Retriever([_chunk()]),
            llm=_llm(CANARY_A),
            model="m",
            names=_no_names,
        )
    searched = [e for e in logs if e["event"] == "learn_suggestion_retrieved"]
    assert searched and set(searched[0]) == {
        "event",
        "log_level",
        "duration_ms",
        "chunks",
    }
    assert "CANARY" not in repr(logs)
