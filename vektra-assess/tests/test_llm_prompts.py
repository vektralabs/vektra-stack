"""PromptRenderer and prompt_version (plan assess-llm-runner, task A)."""

from __future__ import annotations

import shutil
from pathlib import Path

import jinja2
import pytest
from test_context_bundle import _frozen
from test_context_snapshot import make

from vektra_assess.context.assemble import assemble_context
from vektra_assess.context.payload import bundle_to_model_payload
from vektra_assess.llm.prompts import (
    STRINGS_DIR,
    TEMPLATE_NAMES,
    TEMPLATES_DIR,
    PromptRenderer,
    compute_prompt_version,
)
from vektra_assess.llm.types import PriorTurn


def _bundle():  # type: ignore[no-untyped-def]
    s = make()
    return assemble_context(s, _frozen(s))


def _copy(tmp_path: Path) -> tuple[Path, Path]:
    t, s = tmp_path / "templates", tmp_path / "strings"
    shutil.copytree(TEMPLATES_DIR, t)
    s.mkdir()
    (s / "it.yaml").write_text("a: b\n", encoding="utf-8")
    return t, s


def test_version_is_eight_hex_and_stable() -> None:
    v = PromptRenderer("lex1").prompt_version
    assert len(v) == 8 and int(v, 16) >= 0
    assert PromptRenderer("lex1").prompt_version == v


@pytest.mark.parametrize("name", TEMPLATE_NAMES)
def test_changing_any_template_changes_the_version(tmp_path: Path, name: str) -> None:
    t, s = _copy(tmp_path)
    before = compute_prompt_version(t, s, "lex1")
    path = t / f"{name}.j2"
    path.write_text(path.read_text(encoding="utf-8") + " ", encoding="utf-8")
    assert compute_prompt_version(t, s, "lex1") != before


def test_changing_a_string_file_or_the_lexicon_changes_the_version(
    tmp_path: Path,
) -> None:
    t, s = _copy(tmp_path)
    before = compute_prompt_version(t, s, "lex1")
    assert compute_prompt_version(t, s, "lex2") != before
    (s / "it.yaml").write_text("a: c\n", encoding="utf-8")
    edited = compute_prompt_version(t, s, "lex1")
    assert edited != before
    (s / "en.yaml").write_text("a: c\n", encoding="utf-8")  # a new file counts too
    assert compute_prompt_version(t, s, "lex1") != edited


def test_a_comment_or_layout_change_of_a_string_file_keeps_the_version(
    tmp_path: Path,
) -> None:
    """Review of #206: the version covers what the strings SAY (their parsed values, in a
    canonical serialisation), not their bytes: a comment, a quoting style or key order changes
    nothing the model or the student reads, and needs no new NFR-023 activation."""
    t, s = _copy(tmp_path)
    (s / "it.yaml").write_text("a: b\nc: [1, 2]\n", encoding="utf-8")
    before = compute_prompt_version(t, s, "lex1")
    (s / "it.yaml").write_text(
        "# a header comment, edited\nc:\n  - 1\n  - 2  # inline\na: 'b'\n",
        encoding="utf-8",
    )
    assert compute_prompt_version(t, s, "lex1") == before
    (s / "it.yaml").write_text("a: b\nc: [1, 3]\n", encoding="utf-8")
    assert compute_prompt_version(t, s, "lex1") != before  # a value still counts


def test_the_shipped_string_files_hash_by_value() -> None:
    """The shipped files: their header comments do not enter the version."""
    import yaml

    for path in sorted(STRINGS_DIR.glob("*.yaml")):
        text = path.read_text(encoding="utf-8")
        assert yaml.safe_load(text) == yaml.safe_load("# x\n" + text)
    assert PromptRenderer("x").prompt_version == compute_prompt_version(
        TEMPLATES_DIR, STRINGS_DIR, "x"
    )


def test_the_payload_version_changes_the_prompt_version(tmp_path: Path) -> None:
    """The model reads the payload's vocabulary too (ADR-0033 D2 changed an item type's
    spelling): a bump of ``PAYLOAD_VERSION`` needs a new NFR-023 activation."""
    from vektra_assess.context.payload import PAYLOAD_VERSION

    t, s = _copy(tmp_path)
    assert PAYLOAD_VERSION == 3  # 3: FEAT-031, "Criteri di valutazione" label
    current = compute_prompt_version(t, s, "lex1")
    assert compute_prompt_version(t, s, "lex1", PAYLOAD_VERSION) == current
    assert compute_prompt_version(t, s, "lex1", PAYLOAD_VERSION - 1) != current


def test_the_builtin_version_covers_the_shipped_strings_dir() -> None:
    assert PromptRenderer("x").prompt_version == compute_prompt_version(
        TEMPLATES_DIR, STRINGS_DIR, "x"
    )


def test_a_missing_template_is_an_error(tmp_path: Path) -> None:
    t, s = _copy(tmp_path)
    (t / "part_b.j2").unlink()
    with pytest.raises(FileNotFoundError):
        compute_prompt_version(t, s, "lex1")


def test_turn_messages_wrap_the_single_serializer() -> None:
    b = _bundle()
    msgs = PromptRenderer("x").turn_messages(
        b,
        (PriorTurn("student", "prima"), PriorTurn("assistant", "risposta")),
        "e la domanda 2?",
        "it",
    )
    assert [m.role for m in msgs] == ["system", "user", "user", "assistant", "user"]
    assert bundle_to_model_payload(b)[0].content in msgs[1].content
    assert "[Domanda 1]" in msgs[0].content and "italiano" in msgs[0].content
    assert msgs[2].content.endswith("prima") and msgs[3].content == "risposta"
    assert msgs[4].content.endswith("e la domanda 2?")


def test_english_reply_language_is_named() -> None:
    msgs = PromptRenderer("x").part_b_messages(_bundle(), "en")
    assert "inglese" in msgs[0].content and "inglese" in msgs[2].content
    assert "120 parole" in msgs[2].content and "3 elementi" in msgs[2].content


def test_student_text_is_not_template_code() -> None:
    """The sandbox renders values; a student's Jinja syntax stays literal text."""
    msgs = PromptRenderer("x").turn_messages(
        _bundle(), (), "{{ ''.__class__ }} {% raw %}", "it"
    )
    assert "{{ ''.__class__ }} {% raw %}" in msgs[-1].content


def test_undefined_variables_fail_loudly(tmp_path: Path) -> None:
    t, s = _copy(tmp_path)
    (t / "turn.j2").write_text("{{ nope }}", encoding="utf-8")
    with pytest.raises(jinja2.UndefinedError):
        PromptRenderer("x", t, s).turn_messages(_bundle(), (), "x", "it")


def test_part_b_names_the_activity_kind() -> None:
    """A quiz opening spoke of 'i passaggi del compito' (end-to-end test 2026-11-15)."""
    from test_context_rendering_variants import _assign

    quiz = PromptRenderer("x").part_b_messages(_bundle(), "it")[2].content
    assert "la prova è un QUIZ" in quiz and "COMPITO" not in quiz
    s = _assign()
    assign = PromptRenderer("x").part_b_messages(assemble_context(s, _frozen(s)), "it")
    assert "la prova è un COMPITO" in assign[2].content


def test_the_system_prompt_gives_no_advice_about_the_oral() -> None:
    """FEAT-035: the oral may not take place. The prompt names it only in the sentence that
    forbids it and in the R-GRADE class, which recognises a student's question about it; the
    interpretation prefix refers to the teacher, and no spoken script is offered."""
    system = PromptRenderer("x").turn_messages(_bundle(), (), "ciao", "it")[0].content
    ban = system[system.index("Non nominare mai l'esame orale") :]
    ban = ban[: ban.index("Per chi decide sul")]
    r_grade = next(
        line for line in system.splitlines() if line.startswith("- R-GRADE:")
    )
    rest = system.replace(ban, "").replace(r_grade, "")
    assert "orale" not in rest
    assert "Non preparare\nrisposte o discorsi da ripetere a voce al docente" in system
    assert "La mia lettura (da verificare con il docente)" in system
    assert "Cosa manca:" in system


def test_the_model_reads_criteri_di_valutazione_never_rubrica() -> None:
    """FEAT-031: the Italian word is "criteri di valutazione", in the system prompt too, so the
    model itself says it. Text the teacher pasted is data and stays as written."""
    system = PromptRenderer("x").turn_messages(_bundle(), (), "ciao", "it")[0].content
    assert "rubrica" not in system.casefold()
    assert "criteri di valutazione" in system
