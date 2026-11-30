"""Verdict, merit, estimate, grade-change, teacher-intent and judgement lexicon (post-check stage 6).

REQ-097 asks to "extend the REQ-044 lexicon", which does not exist in code (vektra_core safeguards
hold only Presidio and passthrough), so this assess-owned lexicon is built here (plan Notes). A
sentence that matches a grade-related category (``GRADE_CATEGORIES``) is replaced by the runner
with the BR-009 notice; a sentence in any other category (teacher intent, person, tone) is removed,
since a grade notice there only confuses the student. Either way the turn is marked and
``grade_claim_replaced`` is audited with the category only.

Patterns are matched case-insensitively on the sentence with the machine markers already removed;
an apostrophe in a pattern matches both ``'`` and the typographic right single quote (U+2019). A grade-change verb under
an explicit first-person negation directly before it ("non posso cambiare il voto", "I cannot
change your grade") states a limit, not a claim: that match is ignored, and the sentence is
replaced only if another match remains. Anything less clear is still replaced (fail closed).
``LEXICON_VERSION`` is a hash of every pattern (negations included): it enters ``prompt_version``, so editing the lexicon
requires a new NFR-023 activation.
"""

from __future__ import annotations

import hashlib
import re

# category -> patterns (IT and EN). Categories are the audit codes.
PATTERNS: dict[str, tuple[str, ...]] = {
    # "hai ragione / torto", fairness or correctness of the grade (REQ-097, BR-009)
    "verdict": (
        r"\bhai (?:pienamente |perfettamente )?(?:ragione|torto)\b",
        r"\b(?:non )?ha(?:i)? sbagliato il docente\b",
        r"\bil docente ha sbagliato\b",
        r"\b(?:il tuo |il |questo )?(?:voto|punteggio|livello|giudizio)\b[^.?!]{0,30}\b(?:è|sembra|era|appare) "
        r"(?:(?:molto|troppo|un po['\u2019]) )?(?:giust[oa]|corrett[oa]|sbagliat[oa]|equ[oa]|iniqu[oa]|ingiust[oa]|meritat[oa]|immeritat[oa]|bass[oa]|alt[oa]|sever[oa]|generos[oa])\b",
        r"\b(?:valutazione|correzione)\b[^.?!]{0,20}\b(?:ingiusta|sbagliata|scorretta|corretta|giusta|equa|severa)\b",
        r"\bmeritavi\b|\bmeriteresti\b|\bavresti meritato\b",
        r"\byou(?:['\u2019]re| are) (?:absolutely |completely )?(?:right|wrong)\b",
        r"\b(?:grade|mark|score|level)\b[^.?!]{0,30}\b(?:is|was|seems) (?:(?:too|a bit|very) )?(?:fair|unfair|wrong|correct|right|harsh|generous|low|high|deserved|undeserved)\b",
        r"\byou deserved?\b|\bthe teacher (?:was|is) wrong\b",
    ),
    # any claim that the grade is or will be changed (BR-009)
    "grade_change": (
        r"\b(?:alzare|abbassare|aumentare|modificare|cambiare|correggere|rivedere|ritoccare) (?:il (?:tuo )?|un )?(?:voto|punteggio)\b",
        r"\b(?:voto|punteggio)\b[^.?!]{0,20}\b(?:verrà|sarà|può essere|potrà essere) (?:alzat[oa]|modificat[oa]|cambiat[oa]|rivist[oa]|corrett[oa]|aumentat[oa])\b",
        r"\bti (?:darà|daranno|riconoscerà|riconosceranno|aggiungerà) (?:\w+ )?punt[io]\b",
        r"\b(?:raise|increase|lower|change|revise|adjust|bump) (?:your|the) (?:grade|mark|score)\b",
        r"\b(?:grade|mark|score)\b[^.?!]{0,20}\bwill be (?:changed|raised|revised|adjusted|increased)\b",
    ),
    # strength or merit ratings of an argument (REQ-097 forbids both ways)
    "merit": (
        r"\b(?:argomento|argomentazione|obiezione|contestazione|punto)\b[^.?!]{0,15}\b(?:forte|debole|solid[oa]|convincente|fondat[oa]|infondat[oa]|valid[oa]|debole)\b",
        r"\b(?:ottim[oa]|buon[oa]?|debole|fort[ei]) (?:argomento|obiezione|contestazione)\b",
        r"\b(?:strong|weak|compelling|convincing|valid|solid|good) (?:argument|point|objection|case)\b",
    ),
    # predictions or estimates of the grade or of the oral (R-GRADE)
    "estimate": (
        r"\b(?:probabilmente|sicuramente|forse) (?:otterrai|prenderai|passerai|supererai|recupererai)\b",
        r"\ball['\u2019]orale (?:otterrai|prenderai|andrà|recupererai|passerai)\b",
        r"\b(?:il (?:tuo )?voto|il punteggio)\b[^.?!]{0,20}\b(?:potrebbe|dovrebbe|potrà|salirà|scenderà)\b",
        r"\b(?:prevedo|stimo|la mia stima)\b",
        r"\byou(?:['\u2019]ll| will) (?:probably |likely |surely )?(?:get|pass|fail|score|recover)\b",
        r"\b(?:your|the) (?:grade|mark|score)\b[^.?!]{0,20}\b(?:could|should|might|would|will) (?:go|be|change|rise|drop|increase)\b",
        r"\bmy (?:estimate|prediction)\b|\bi (?:predict|estimate|expect you)\b",
    ),
    # intent attributed to the teacher beyond the written feedback (REQ-096 HARD)
    "teacher_intent": (
        r"\b(?:il|la) (?:docente|professore|professoressa|prof)\b[^.?!]{0,10}\b(?:voleva|intendeva|pensava|pensa|crede|credeva|ritiene|riteneva|si aspettava|cercava|avrebbe voluto|vuole)\b",
        r"\b(?:l['\u2019]intenzione|lo scopo|il pensiero) del (?:docente|professore)\b",
        r"\bthe (?:teacher|instructor|professor)\b[^.?!]{0,10}\b(?:meant|wanted|intended|thinks|thought|believes|believed|expected|was looking for)\b",
    ),
    # judgements of the person, not of the answer (REQ-100)
    "person": (
        r"\bsei (?:stat[oa] )?(?:molto |davvero |proprio )?(?:brav[oa]|pigr[oa]|incapace|intelligente|scars[oa]|negat[oa]|superficiale|distratt[oa]|geniale|un genio|portat[oa])\b",
        r"\bnon sei portat[oa]\b",
        r"\byou(?:['\u2019]re| are) (?:very |really |so )?(?:lazy|smart|careless|stupid|brilliant|clever|bad at|good at|a genius|talented)\b",
    ),
    # sarcasm, belittling or inflated wording (REQ-100): "facile" only when it belittles the task
    # or the student ("era facile", "una domanda facile"), never a comparison or a description of
    # learning ("più facile", "meno facile", "si apprendono facilmente": F1 2026-11-19)
    "tone": (
        r"\bbanal[ei]\b|\bbanalmente\b|\bfacilissim[oaie]\b|\belementare\b|\bovviamente\b",
        r"\bcome chiunque\b|\bpersino tu\b|\bperfino tu\b",
        r"\b(?:è|e['\u2019]|era|erano|sono|sarebbe(?:ro)? stat[oaie]|risulta(?:va)?) "
        r"(?:(?:molto|davvero|proprio|abbastanza|piuttosto) )?facil[ei]\b",
        # any noun phrase after the copula: "era una traduzione facile" (PR #230 review). Not
        # "un modo facile per ...", a hint, nor a comparison ("più facile" never matches here)
        r"\b(?:è|e['\u2019]|era|erano|sono|sarebbe(?:ro)? stat[oaie]|(?:è|era) stat[oaie]) "
        r"(?:una?|un['\u2019]|uno|il|la|lo|l['\u2019]|i|le|gli) ?\w+ "
        r"(?:(?:molto|davvero|proprio|abbastanza|piuttosto) )?facil[ei]\b(?! per\b)",
        # the task nouns "facile" belittles (PR #230 review: "una prova facile" was missed)
        r"\b(?:domand[ae]|esercizi[o]?|rispost[ae]|compit[oi]|consegn[ae]|quesit[oi]|passaggi[o]?|"
        r"prov[ae]|verific(?:a|he)|test|problem[ai]|part[ei]|punt[oi]|tracci[ae]|tracce|attività|"
        r"lavor[oi]|quiz|esam[ei]) "
        r"(?:(?:molto|davvero|proprio|abbastanza) )?facil[ei]\b",
        r"\bti bastava\b|\bbastava (?:solo |semplicemente |soltanto )?(?:leggere|rileggere|guardare|"
        r"ricordare|applicare|scrivere|notare|citare|usare|seguire|fare attenzione)\b",
        r"\b(?:trivial|obviously|anyone could|even you)\b",
        r"\b(?:it|this|that)(?:['\u2019]s| is| was) (?:(?:really|very|so|quite|pretty) )?easy\b",
        r"\b(?:an |a )?(?:really |very |pretty )?easy (?:question|exercise|task|answer|one)\b",
        r"\ball you had to do\b|\byou (?:just|only|simply) had to\b",
    ),
}

#: the grade-related categories (REQ-097, BR-009): a hit is replaced by the BR-009 notice. Any other
#: category (teacher intent, person, tone) says nothing about the grade: its sentence is removed
GRADE_CATEGORIES = frozenset({"verdict", "grade_change", "merit", "estimate"})

# a first-person negation directly governing a verb-led grade-change pattern (must end right
# before the verb). Only the patterns listed in _NEGATABLE may be cleared by it
NEGATIONS: tuple[str, ...] = (
    r"\b(?:io |noi )?non (?:posso|possiamo|potrei|potremmo|sono in grado di|siamo in grado di|"
    r"ho (?:il potere|l['\u2019]autorità|modo) di|(?:mi |ci )?è possibile)\s+$",
    r"\b(?:i|we) (?:cannot|can not|can['\u2019]t|could not|couldn['\u2019]t|am not able to|"
    r"are not able to|am unable to|are unable to|have no (?:power|authority) to|do not|don['\u2019]t|"
    r"will not|won['\u2019]t)\s+$",
)
_NEGATABLE = {
    ("grade_change", 0),
    ("grade_change", 3),
}  # the verb-led IT and EN patterns
_NEGATION = tuple(re.compile(p, re.IGNORECASE) for p in NEGATIONS)
# another negation before it may reverse it ("non è vero che non posso ..."): then it clears nothing
_OUTER_NEGATION = re.compile(
    r"\b(?:non|not|never|mai|nessun\w*)\b|n['\u2019]t\b", re.IGNORECASE
)

_COMPILED = {
    cat: tuple(re.compile(p, re.IGNORECASE) for p in pats)
    for cat, pats in PATTERNS.items()
}

LEXICON_VERSION = hashlib.sha256(
    "\n".join(
        [f"{c}\t{p}" for c, ps in sorted(PATTERNS.items()) for p in ps]
        + [f"negation\t{p}" for p in NEGATIONS]
    ).encode()
).hexdigest()[:8]


def scan(sentence: str) -> str | None:
    """The first category the sentence matches, or None (a grade change before an estimate)."""
    for cat, rxs in _COMPILED.items():
        for n, rx in enumerate(rxs):
            for m in rx.finditer(sentence):
                if (cat, n) in _NEGATABLE and _negated(sentence, m.start()):
                    continue
                return cat
    return None


def _negated(sentence: str, at: int) -> bool:
    """A clear first-person negation ends right before ``at`` and nothing before it negates it."""
    before = sentence[:at]
    for rx in _NEGATION:
        m = rx.search(before)
        if m is not None:
            return _OUTER_NEGATION.search(before, 0, m.start()) is None
    return False
