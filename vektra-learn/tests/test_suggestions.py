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
    MAX_ITEMS,
    RATING_TTL_S,
    ReplayGuard,
    SuggestionItem,
    SuggestionRequest,
    cited_numbers,
    issue_rating_ref,
    make_suggestion,
    retrieval_question,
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


def test_retrieval_question_is_bounded() -> None:
    q = retrieval_question(_req("parola " * 500, n=MAX_ITEMS).items)
    assert len(q) <= 1500


# ---------------------------------------------------------------------------
# Wording (BR-017) and citations
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "Hai preso 18/30 [1].",
        "Ti mancano 3 punti [1].",
        "Il tuo voto [1].",
        "Con un ripasso passerai l'esame [1].",
        "La risposta corretta è B [1].",
        "Era facile [1].",
        "Your score was 60% [1].",
        "The correct answer is B [1].",
    ],
)
def test_the_wording_check_refuses_grades_predictions_answers_and_judgements(
    text: str,
) -> None:
    assert not wording_ok(text)


def test_the_wording_check_accepts_a_plain_suggestion() -> None:
    assert wording_ok(
        "Ripassa l'apprendimento per osservazione nelle slide su Bandura [1]."
    )


def test_citations_must_exist_and_be_in_range() -> None:
    assert cited_numbers("vedi [2] e [1] e [2]", 2) == [2, 1]
    assert cited_numbers("nessuna citazione", 2) is None
    assert cited_numbers("vedi [3]", 2) is None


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
        ([_chunk()], "Hai preso 3 punti, ripassa [1].", "failed"),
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


async def _post(app: FastAPI, path: str, body: dict[str, Any]) -> Any:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        return await c.post(path, json=body)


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
    assert r.json() == {"suggestion": None, "sources": [], "rating_ref": None}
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
