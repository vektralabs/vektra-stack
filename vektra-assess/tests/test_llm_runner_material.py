"""The runner with course material (FEAT-028, ARCH-072 amendment, REQ-096 (b), NFR-015).

A recording eligibility reader and the real retriever over a filtering store: the eligible
modules of THIS turn are the search filter, their chunks reach the request as one delimited block
with the live titles, ``[Materiale: <titolo>]`` resolves only for those, the trace carries the
chunk ids and cmids, and every way of ending without material makes no search call and is audited.
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest
from fakes import RecordingAuditSink, RecordingSafeguard, RecordingTraceWriter
from test_context_bundle import _frozen
from test_context_snapshot import make
from test_llm_retrieval import SITE_KEY, FakeEmbedder, FilteringStore

from vektra_assess.config import VektraAssessSettings
from vektra_assess.context.assemble import assemble_context
from vektra_assess.context.materials import EligibleModule
from vektra_assess.llm import DiscussionTurnRunner, StudentTurn, TurnResult
from vektra_assess.llm.retrieval import CourseMaterialRetriever
from vektra_assess.llm.types import EligibilityRead
from vektra_testkit.recorders import RecordingLLMProvider

SID, SITE = uuid4(), uuid4()


def _bundle(course_material: bool = True):  # type: ignore[no-untyped-def]
    s = make()
    s = s.model_copy(
        update={
            "header": s.header.model_copy(
                update={
                    "flags": s.header.flags.model_copy(
                        update={"course_material": course_material}
                    )
                }
            )
        }
    )
    return assemble_context(s, _frozen(s))


class Reader:
    def __init__(self, read: EligibilityRead | Exception) -> None:
        self.read = read
        self.calls: list[tuple[Any, Any]] = []
        self.stops: list[Any] = []

    async def __call__(
        self, session_id: Any, site_id: Any, stop: Any = None
    ) -> EligibilityRead:
        self.calls.append((session_id, site_id))
        self.stops.append(stop)
        if isinstance(self.read, Exception):
            raise self.read
        return self.read


def _runner(reader: Reader, store: FilteringStore, reply: str, **kw: Any):  # type: ignore[no-untyped-def]
    llm = RecordingLLMProvider([reply])
    audit, traces = RecordingAuditSink(), RecordingTraceWriter()
    r = DiscussionTurnRunner(
        llm=llm,
        safeguard=RecordingSafeguard(),
        trace_writer=traces,
        settings=VektraAssessSettings.model_validate(
            {
                "VEKTRA_ASSESS_LLM_MODEL": "t/m",
                "VEKTRA_ASSESS_RAG_ENABLED": True,
                **kw,
            }
        ),
        audit=audit,
        retriever=CourseMaterialRetriever(store, FakeEmbedder(), top_k=3),  # type: ignore[arg-type]
        eligibility=reader,
    )
    return r, llm, audit, traces


def _turn(text: str = "Come funziona la fotosintesi?") -> StudentTurn:
    return StudentTurn(text, 1, session_id=SID, site_id=SITE)


READABLE = EligibilityRead(
    True,
    namespace="psico-prova",
    modules=(EligibleModule(1, "Lezione 1"), EligibleModule(2, "Dispensa")),
    lms_site=SITE_KEY,
)
CHUNKS = [(1, "La fotosintesi usa la luce."), (3, "CANARY-HIDDEN"), (2, "Clorofilla.")]


async def test_material_of_eligible_modules_reaches_the_request_and_the_trace() -> None:
    reader, store = Reader(READABLE), FilteringStore(CHUNKS)
    reply = "Lo spiega [Materiale: Lezione 1]. Vedi anche [Materiale: Lezione 9]."
    r, llm, audit, traces = _runner(reader, store, reply)
    result = await r.run(_bundle(), _turn())
    assert reader.calls == [(SID, SITE)]
    assert store.calls[0]["filters"] == {"cmid": [1, 2], "lms_site": SITE_KEY}
    assert store.calls[0]["namespace"] == "psico-prova"
    (sent,) = llm.all_request_bytes
    text = sent.decode("utf-8")
    assert "MATERIALE DEL CORSO" in text and 'titolo=\\"Lezione 1\\"' in text
    assert "La fotosintesi usa la luce." in text and "Clorofilla." in text
    assert "CANARY-HIDDEN" not in text
    # the tag of a module retrieved in this turn stays; any other one is removed and marked
    assert "[Materiale: Lezione 1]" in result.text
    assert "Lezione 9" not in result.text and "citations" in result.marks
    (trace, _ns) = traces.rows[0]
    assert [c.chunk_id for c in trace.chunks_retrieved] == ["c0", "c2"]
    (step,) = [s for s in trace.steps if s.name == "retrieval"]
    assert step.metadata["cmids"] == [1, 2] and step.metadata["searched"] is True
    assert step.metadata["eligible"] == 2
    assert "CANARY" not in str(trace) and "fotosintesi" not in str(step.metadata)
    assert [e for e, _ in audit.rows if e == "assess_material_unavailable"] == []


@pytest.mark.parametrize(
    ("read", "reason"),
    [
        (EligibilityRead(False, reason="modules_unreadable"), "modules_unreadable"),
        (EligibilityRead(False, reason="timeout"), "timeout"),
        # the teacher turned RAG OFF mid-session (review 2): the next turn has no material
        (EligibilityRead(False, reason="rag_withdrawn"), "rag_withdrawn"),
        (EligibilityRead(False, reason="enqueue_failed"), "enqueue_failed"),
        (RuntimeError("boom"), "error"),
        (EligibilityRead(True, namespace=None, modules=()), "unreadable"),
        # no site key: nothing could be filtered on it (FEAT-028 review 1)
        (EligibilityRead(True, namespace="ns", modules=READABLE.modules), "unreadable"),
    ],
)
async def test_an_unreadable_eligibility_means_no_search_call_audited(
    read: Any, reason: str
) -> None:
    reader, store = Reader(read), FilteringStore(CHUNKS)
    r, llm, audit, traces = _runner(reader, store, "Ecco. Vedi [Materiale: Lezione 1].")
    result = await r.run(_bundle(), _turn())
    assert store.calls == []  # NFR-015 amendment: 0 retrieval calls in that turn
    assert (
        "assess_material_unavailable",
        {"turn_index": 1, "reason_code": reason},
    ) in (audit.rows)
    assert "<<<MATERIALE" not in llm.all_request_bytes[0].decode()
    assert "[Materiale" not in result.text  # nothing retrieved: nothing citable
    assert isinstance(result, TurnResult) and result.text  # the turn went on
    assert traces.rows[0][0].chunks_retrieved == []


async def test_no_eligible_module_means_no_search_call_audited() -> None:
    reader = Reader(
        EligibilityRead(True, namespace="ns", modules=(), lms_site=SITE_KEY)
    )
    store = FilteringStore(CHUNKS)
    r, _llm, audit, _ = _runner(reader, store, "Ecco.")
    await r.run(_bundle(), _turn())
    assert store.calls == []
    assert (
        "assess_material_unavailable",
        {"turn_index": 1, "reason_code": "no_eligible_module"},
    ) in audit.rows


async def test_a_failing_store_gives_no_material_and_the_turn_goes_on() -> None:
    class Broken(FilteringStore):
        async def search(self, *a: Any, **k: Any) -> Any:
            raise ConnectionError("down")

    r, _llm, audit, _ = _runner(Reader(READABLE), Broken([]), "Ecco.")
    result = await r.run(_bundle(), _turn())
    assert result.text == "Ecco."
    assert (
        "assess_material_unavailable",
        {"turn_index": 1, "reason_code": "retrieval_error"},
    ) in audit.rows


async def test_a_bundle_without_course_material_reads_nothing() -> None:
    """NFR-015: RAG OFF for the session -> no eligibility read and no retrieval call, even on a
    runner wired for RAG."""
    reader, store = Reader(READABLE), FilteringStore(CHUNKS)
    r, _llm, _audit, traces = _runner(reader, store, "Ecco.")
    await r.run(_bundle(course_material=False), _turn())
    assert reader.calls == [] and store.calls == []
    assert all(s.name != "retrieval" for s in traces.rows[0][0].steps)


async def test_each_turn_reads_the_eligibility_again() -> None:
    """TTL 0: a module that becomes restricted between turns is out of the next search."""
    reader, store = Reader(READABLE), FilteringStore(CHUNKS)
    r, _llm, _a, _t = _runner(reader, store, "Uno.")
    await r.run(_bundle(), _turn())
    reader.read = EligibilityRead(
        True,
        namespace="psico-prova",
        modules=(EligibleModule(2, "Dispensa"),),
        lms_site=SITE_KEY,
    )
    r._llm = RecordingLLMProvider(["Due."])  # type: ignore[assignment]
    await r.run(_bundle(), _turn())
    assert len(reader.calls) == 2
    assert [c["filters"]["cmid"] for c in store.calls] == [[1, 2], [2]]
    assert "La fotosintesi" not in r._llm.all_request_bytes[0].decode()  # type: ignore[attr-defined]


async def test_part_b_retrieves_nothing() -> None:
    reader, store = Reader(READABLE), FilteringStore(CHUNKS)
    r, _llm, _a, _t = _runner(reader, store, "Orientamento breve.")
    await r.run_part_b(
        _bundle()
    )  # must complete: a failure would hide the no-call check
    assert reader.calls == [] and store.calls == []


def test_the_material_rule_is_in_the_system_prompt_of_a_material_session_only() -> None:
    from vektra_assess.llm.postcheck.lexicon import LEXICON_VERSION
    from vektra_assess.llm.prompts import PromptRenderer

    r = PromptRenderer(LEXICON_VERSION)
    on = " ".join(r.turn_messages(_bundle(), (), "ciao", "it")[0].content.split())
    off = r.turn_messages(_bundle(course_material=False), (), "ciao", "it")[0].content
    assert "MATERIALE DEL CORSO." in on and "[Materiale: <titolo>]" in on
    assert "non cambia la valutazione" in on and "risposta giusta" in on
    assert "MATERIALE DEL CORSO" not in off and "Materiale" not in off


class _Metrics:
    def __init__(self) -> None:
        self.material: list[str] = []

    def replacement(self, stage: str, count: int) -> None: ...
    def behaviour_class(self, code: str) -> None: ...
    def call_outcome(self, outcome: str) -> None: ...
    def part_b_rejected(self, code: str) -> None: ...

    def material_outcome(self, outcome: str) -> None:
        self.material.append(outcome)


async def test_a_search_that_finds_nothing_is_audited_and_counted() -> None:
    """Review 3: "searched, 0 chunks" is not a silent success: content-free audit + counter."""
    store = FilteringStore([(3, "other module only")])
    r, _llm, audit, _ = _runner(Reader(READABLE), store, "Ecco.")
    metrics = _Metrics()
    r._metrics = metrics  # type: ignore[assignment]
    await r.run(_bundle(), _turn())
    assert store.calls  # it did search
    assert ("assess_material_empty", {"turn_index": 1, "reason_code": "no_chunks"}) in (
        audit.rows
    )
    assert metrics.material == ["no_chunks"]
    r2, _l, _a, _t = _runner(Reader(READABLE), FilteringStore(CHUNKS), "Ecco.")
    m2 = _Metrics()
    r2._metrics = m2  # type: ignore[assignment]
    await r2.run(_bundle(), _turn())
    assert m2.material == ["retrieved"]


async def test_material_that_does_not_fit_is_trimmed_lowest_rank_first() -> None:
    """Review 4: the material is part of the fixed head; one that does not fit is cut chunk by
    chunk from the lowest rank, down to none, audited, never a ContextOverflowError."""
    big = " ".join(["fotosintesi"] * 200)
    store = FilteringStore([(1, "A " + big), (2, "B " + big), (1, "C " + big)])
    r, llm, audit, traces = _runner(
        Reader(READABLE), store, "Ecco.", VEKTRA_ASSESS_LLM_CONTEXT_WINDOW=2048
    )
    result = await r.run(_bundle(), _turn())
    assert result.text == "Ecco."
    (sent,) = llm.all_request_bytes
    assert b"A fotosintesi" in sent and b"C fotosintesi" not in sent
    (event,) = [d for e, d in audit.rows if e == "assess_material_trimmed"]
    assert event["reason_code"] == "material_trimmed" and event["dropped"] >= 1
    kept = [c.chunk_id for c in traces.rows[0][0].chunks_retrieved]
    assert kept and kept[0] == "c0" and "c2" not in kept


async def test_material_that_never_fits_is_dropped_whole_and_the_turn_goes_on() -> None:
    huge = " ".join(["x"] * 5000)
    store = FilteringStore([(1, huge)])
    r, llm, audit, traces = _runner(
        Reader(READABLE), store, "Ecco [Materiale: Lezione 1].",
        VEKTRA_ASSESS_LLM_CONTEXT_WINDOW=2048,
    )  # fmt: skip
    result = await r.run(_bundle(), _turn())
    assert b"<<<MATERIALE" not in llm.all_request_bytes[0]
    assert "[Materiale" not in result.text  # nothing left to cite
    assert traces.rows[0][0].chunks_retrieved == []
    assert [d["dropped"] for e, d in audit.rows if e == "assess_material_trimmed"] == [
        1
    ]


async def test_a_title_with_quotes_and_brackets_is_citable_as_shown() -> None:
    """Review 5: the prompt shows a sanitised title; the post-check resolves against the SAME
    one, so the tag the model copies from the block survives."""
    title = 'Lezione "uno" [base]  <<<x>>>'
    read = EligibilityRead(
        True, namespace="ns", modules=(EligibleModule(1, title),), lms_site=SITE_KEY
    )
    shown = "Lezione 'uno' (base) < < <x> > >"
    r, llm, _audit, _ = _runner(
        Reader(read), FilteringStore([(1, "testo")]), f"Vedi [Materiale: {shown}]."
    )
    result = await r.run(_bundle(), _turn())
    sent = llm.all_request_bytes[0].decode()
    assert f'titolo=\\"{shown}\\"' in sent
    assert f"[Materiale: {shown}]" in result.text and "citations" not in result.marks


@pytest.mark.parametrize("what", ["flag_off", "no_retriever"])
async def test_a_live_material_session_on_an_api_without_rag_goes_on_without_it(
    what: str,
) -> None:
    """Review 6: the API restarted with the flag OFF (or without the parts) while a
    course-material session is live: its turns go on without material, audited rag_off_api,
    never an internal error on every turn."""
    llm, audit = RecordingLLMProvider(["Ecco."]), RecordingAuditSink()
    flag = {"VEKTRA_ASSESS_RAG_ENABLED": True} if what == "no_retriever" else {}
    r = DiscussionTurnRunner(
        llm=llm,
        safeguard=RecordingSafeguard(),
        trace_writer=RecordingTraceWriter(),
        settings=VektraAssessSettings.model_validate(
            {"VEKTRA_ASSESS_LLM_MODEL": "t/m", **flag}
        ),
        audit=audit,
    )
    result = await r.run(_bundle(), _turn())
    assert result.text == "Ecco."
    assert (
        "assess_material_unavailable",
        {"turn_index": 1, "reason_code": "rag_off_api"},
    ) in audit.rows


async def test_the_turn_stop_reaches_the_eligibility_wait() -> None:
    """Review 8: the reader gets the turn's stop event, so a stopped turn ends its wait."""
    import asyncio

    reader = Reader(READABLE)
    r, _llm, _a, _t = _runner(reader, FilteringStore(CHUNKS), "Ecco.")
    stop = asyncio.Event()
    async for _ in r.run_stream(_bundle(), _turn(), stop):
        pass
    assert reader.stops == [stop]


async def test_the_turn_stop_cancels_a_search_that_hangs() -> None:
    """PR #231 review: the deadline firing during the search ends the turn at once, the
    pending search is cancelled and the turn is audited without material."""
    import asyncio

    started, cancelled = asyncio.Event(), asyncio.Event()

    class Hanging(FilteringStore):
        async def search(self, *a: Any, **k: Any) -> Any:
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

    r, _llm, audit, _t = _runner(Reader(READABLE), Hanging([]), "Ecco.")
    stop = asyncio.Event()

    async def drain() -> None:
        async for _ in r.run_stream(_bundle(), _turn(), stop):
            pass

    task = asyncio.ensure_future(drain())
    await asyncio.wait_for(started.wait(), 2)
    stop.set()
    await asyncio.wait_for(task, 2)  # before the fix: hangs until the search returns
    assert cancelled.is_set()
    assert (
        "assess_material_unavailable",
        {"turn_index": 1, "reason_code": "stopped"},
    ) in audit.rows


async def test_a_ratio_in_a_module_title_is_not_read_as_a_grade() -> None:
    """PR #231 review: in a sentence with grade context, the value check used to replace the
    ratio inside a valid ``[Materiale: …]`` title, and the citation then failed its lookup."""
    read = EligibilityRead(
        True,
        namespace="psico-prova",
        modules=(EligibleModule(1, "Scala 30/30"),),
        lms_site=SITE_KEY,
    )
    reply = "Il punteggio ottenuto si interpreta come in [Materiale: Scala 30/30]."
    r, _llm, _audit, _t = _runner(Reader(read), FilteringStore(CHUNKS), reply)
    result = await r.run(_bundle(), _turn())
    assert "[Materiale: Scala 30/30]" in result.text


async def test_until_stop_keeps_a_cancellation_that_lands_while_the_search_unwinds() -> (
    None
):
    """PR #231 review: stop wins, the search is slow to unwind, and the caller is cancelled
    meanwhile. The cancellation must reach the caller, not pass for a stop (None)."""
    import asyncio

    from vektra_assess.llm.runner import _until_stop

    unwinding = asyncio.Event()

    async def slow_to_unwind() -> str:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            unwinding.set()
            await asyncio.sleep(0.2)  # cleanup that takes a while
            raise
        return "never"

    stop = asyncio.Event()
    outcome: list[str] = []

    async def caller() -> None:
        got = await _until_stop(slow_to_unwind(), stop)
        outcome.append(f"returned {got!r}")

    task = asyncio.ensure_future(caller())
    await asyncio.sleep(0)
    stop.set()
    await asyncio.wait_for(unwinding.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert outcome == []
