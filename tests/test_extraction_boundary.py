"""One extraction-normalization boundary (Phase 4 / ARCH-1).

`normalize_extraction` is the single hygiene funnel between an extractor's typed
output and the graph, reached by every extractor and every write path via
`Engine._extract` — the read-path twin of invariant 11's `date_anchors`: model
output never reaches append-only storage unfiltered.

Each case reconstructs the exact 2026-07-19 Telegram trace failure:
  B1  the model emitted "Arjun's daughter" as a TOP-LEVEL entity, so it was
      created with alias tokens and then rivalled every later "Arjun".
  B5  "surgery for his knee next." (a dangling "next") gained an invented
      @2026-07-20 — permanent in an append-only graph.
  B7  "everyone calls the photographer sahal 'shootu'" stored the nickname as
      fact text, so "shootu" resolved to nobody.
  B11 "met another Sahal" persisted its novelty marker verbatim.
"""
from __future__ import annotations

import copy
import datetime as _dt
import json

import pytest

from relation_os import er
from relation_os.answer import Synthesizer
from relation_os.extract import (EdgeOut, EntityOut, Extraction, FactOut,
                                 FactParticipantOut, normalize_extraction)
from relation_os.llm import LLMClient
from relation_os.llm_extract import LLMExtractor, PROMPT
from tests.conftest import make_engine


class QueueExtractor:
    """Deterministic LLM stand-in: pre-set extractions in order. Two-arg extract
    so Engine._extract calls it exactly as it calls the real LLMExtractor when
    the tenant timezone is server-local — normalize_extraction still runs."""

    def __init__(self, *extractions: Extraction):
        self._queue = iter(extractions)

    def extract(self, transcript, note_ts):
        return copy.deepcopy(next(self._queue))


class MapExtractor:
    """Transcript-keyed stand-in — robust to a note being re-extracted (the
    reference-select path re-extracts its parked transcript outside the lock)."""

    def __init__(self, mapping: dict[str, Extraction]):
        self.mapping = mapping

    def extract(self, transcript, note_ts):
        for key, ext in self.mapping.items():
            if key in transcript:
                return copy.deepcopy(ext)
        return Extraction()


def _one(con, sql, *params):
    row = con.execute(sql, params).fetchone()
    return row[0] if row else None


def _mock_llm(engine_extractor, payload: dict):
    engine_extractor._call = lambda _p: json.dumps(payload)


# --------------------------------------------------------------------------- #
# B1 — a role-phrase entity is a REFERENCE, never a node with alias tokens
# --------------------------------------------------------------------------- #

# The trace's note-3 shape: the model wrongly listed "Arjun's daughter" among
# top-level entities (not only in the fact/edge).
_B1_NOTE = Extraction(
    entities=[EntityOut("Arjun"), EntityOut("Arjun's daughter")],
    facts=[FactOut("Arjun's daughter", "got into med school", "hea")],
    edges=[EdgeOut("Arjun", "parent", "Arjun's daughter")],
)


def test_b1_role_phrase_entity_never_mints_a_blocking_node():
    eng = make_engine(extractor=QueueExtractor(_B1_NOTE))
    con, tid = eng.con, eng.tenant_id

    held = eng.defer_or_ingest("Met Arjun, his daughter got into med school")
    assert held["pending_reference"] is None       # nothing to ask; note ingests

    arjun = _one(con, "SELECT id FROM entity WHERE tenant_id=? AND canonical_name=?",
                 tid, "Arjun")
    assert arjun is not None
    # Exactly one child of Arjun, an anonymous node — the med-school fact lands
    # on her, not on Arjun.
    kids = [r["id"] for r in con.execute(
        "SELECT entity_b AS id FROM edge WHERE tenant_id=? AND entity_a=? "
        "AND relation='parent' AND status='active'", (tid, arjun))]
    assert len(kids) == 1 and kids[0] != arjun
    assert _one(con, "SELECT entity_id FROM fact WHERE tenant_id=? AND text=?",
                tid, "got into med school") == kids[0]

    # The crux: the descriptor never enters blocking. No alias row, no alias
    # token carries the base's name ('arjun') — that token is what made every
    # later "Arjun" ambiguous in the live bug.
    assert _one(con, "SELECT COUNT(*) FROM alias WHERE tenant_id=? "
                "AND lower(name)=lower(?)", tid, "Arjun's daughter") == 0
    assert _one(con, "SELECT COUNT(*) FROM alias_token WHERE tenant_id=? "
                "AND entity_id=? AND token IN ('arjun','daughter')", tid, kids[0]) == 0

    # Synthesis resolves "who is arjun" to the one real Arjun only.
    s = Synthesizer(eng, LLMClient(provider="groq", api_key="x"))
    assert [pid for pid, _ in s.detect_people("who is arjun")] == [arjun]


def test_b1_second_namesake_slate_holds_only_the_two_real_arjuns():
    """The daughter never joins a 'Which Arjun?' slate — she has no name token."""
    eng = make_engine(extractor=MapExtractor({
        "daughter": _B1_NOTE,
        "gym": Extraction(entities=[EntityOut("Arjun", is_new=True)],
                          facts=[FactOut("Arjun", "trains at the gym", "int")]),
        "called me": Extraction(entities=[EntityOut("Arjun")],
                                facts=[FactOut("Arjun", "called me", "evt")]),
    }))
    con, tid = eng.con, eng.tenant_id

    eng.defer_or_ingest("Met Arjun, his daughter got into med school")
    arjun1 = _one(con, "SELECT id FROM entity WHERE tenant_id=? AND canonical_name=?",
                  tid, "Arjun")

    # Introduce a genuinely different Arjun; "someone else" creates him.
    held = eng.defer_or_ingest("Met another Arjun at the gym")
    assert held["pending_reference"] is not None
    eng.select_reference(held["pending_reference"].id, candidate_id=None)
    arjuns = {r["id"] for r in con.execute(
        "SELECT id FROM entity WHERE tenant_id=? AND canonical_name='Arjun'", (tid,))}
    assert len(arjuns) == 2

    # A bare "Arjun" now collides — the slate is exactly the two real Arjuns.
    held = eng.defer_or_ingest("Arjun called me")
    pending = held["pending_reference"]
    assert pending is not None and pending.reference == "Arjun"
    assert set(pending.candidate_ids) == arjuns


# --------------------------------------------------------------------------- #
# B5 — a future event_date the transcript licenses no phrase for is dropped
# --------------------------------------------------------------------------- #

def _freeze(monkeypatch, y, m, d):
    epoch = _dt.datetime(y, m, d, 12, 0).timestamp()   # local noon => that date
    monkeypatch.setattr("relation_os.engine.now", lambda: epoch)
    return epoch


def test_b5_dangling_next_date_is_dropped_licensed_today_kept(monkeypatch):
    _freeze(monkeypatch, 2026, 7, 19)
    ex = LLMExtractor(provider="groq", api_key="x")
    _mock_llm(ex, {
        "entities": [{"mention": "Arjun", "kind": "person"}],
        "facts": [
            {"person": "Arjun", "text": "met at the gym", "category": "evt",
             "event_date": "2026-07-19", "event_time": None, "recurrence": None},
            {"person": "Arjun", "text": "has knee surgery", "category": "hea",
             "event_date": "2026-07-20", "event_time": None, "recurrence": None}],
        "open_loops": [], "edges": [], "contacts": [], "gifts": []})
    eng = make_engine(extractor=ex)
    eng.ingest("Met arjun today, surgery for his knee next.")

    con, tid = eng.con, eng.tenant_id
    assert _one(con, "SELECT event_date FROM fact WHERE tenant_id=? AND text=?",
                tid, "met at the gym") == "2026-07-19"          # "today" licenses it
    assert _one(con, "SELECT event_date FROM fact WHERE tenant_id=? AND text=?",
                tid, "has knee surgery") is None                # dangling "next" -> NULL


def test_b5_explicit_and_relative_forms_are_kept(monkeypatch):
    _freeze(monkeypatch, 2026, 7, 19)
    ex = LLMExtractor(provider="groq", api_key="x")
    _mock_llm(ex, {
        "entities": [{"mention": "Meera", "kind": "person"}],
        "facts": [
            {"person": "Meera", "text": "birthday", "category": "fam",
             "event_date": "2026-08-03", "event_time": None, "recurrence": "yearly"},
            {"person": "Meera", "text": "flight out", "category": "evt",
             "event_date": "2026-07-24", "event_time": None, "recurrence": None}],
        "open_loops": [], "edges": [], "contacts": [], "gifts": []})
    eng = make_engine(extractor=ex)
    eng.ingest("Meera's birthday is august 3, and she flies out next friday")

    con, tid = eng.con, eng.tenant_id
    assert _one(con, "SELECT event_date FROM fact WHERE tenant_id=? AND text=?",
                tid, "birthday") == "2026-08-03"                # month+day: explicit
    assert _one(con, "SELECT event_date FROM fact WHERE tenant_id=? AND text=?",
                tid, "flight out") == "2026-07-24"              # "next friday" resolves


def _b5(transcript, facts, y, m, d):
    """normalize_extraction on `facts` at local noon of y-m-d (pure: no DB)."""
    from relation_os.extract import normalize_extraction
    ts = _dt.datetime(y, m, d, 12, 0).timestamp()
    ext = Extraction(entities=[EntityOut("Priya", "person")],
                     facts=[FactOut(person="Priya", **f) for f in facts])
    return normalize_extraction(ext, transcript, ts, None).facts


@pytest.mark.parametrize("transcript", [
    "her bday is 3rd aug", "her birthday is the 3rd of August",
    "birthday on August 3rd", "bday aug. 3", "her birthday is 3 aug"])
def test_b5_every_day_month_spelling_licenses_its_date(transcript):
    """Live finding: Gemini computed 2027-08-03 for "3rd aug" — correctly — and
    the licensing, which knew "aug 3" and "3 aug" but no ordinal, threw it
    away. A calendar form is a calendar form however it is spelled."""
    out = _b5(transcript, [{"text": "birthday", "category": "fam",
                            "event_date": "2027-08-03", "recurrence": "yearly"}],
              2026, 12, 16)
    assert out[0].event_date == "2027-08-03" and out[0].recurrence == "yearly"


@pytest.mark.parametrize("transcript", [
    "she's moving to Pune in March", "moving to Pune mid-March",
    "moving by march", "she moves to pune early march",
    "uski shaadi March mein hai", "pune shift march il aanu",
    "march wedding at pune"])
def test_b5_a_month_with_no_day_licenses_a_date(transcript):
    """"in March" names a real span, the class of "next month": the day-15
    date the prompt rule asks for is the user's, not an invention. However
    the language places the month: live, "uski shaadi March mein hai" (a
    Hindi postposition) lost Gemini's correct 2027-03-15 to an English
    preposition list."""
    out = _b5(transcript, [{"text": "moving to Pune", "category": "evt",
                            "event_date": "2027-03-15"}], 2026, 12, 16)
    assert out[0].event_date == "2027-03-15"


@pytest.mark.parametrize("transcript,today,date", [
    # live: Gemini stored 2026-12-25 for this, correctly, and B5 dropped it
    ("Remind me to pay the electricity bill on the 25th", (2026, 12, 20),
     "2026-12-25"),
    ("pay rent by the 1st", (2026, 12, 20), "2027-01-01"),    # rolls the year
    ("dentist on 3rd", (2026, 7, 22), "2026-08-03"),          # day already gone
    ("renew insurance on the 31st", (2026, 4, 2), "2026-05-31"),  # no 31 April
    ("call the bank on the 22nd", (2026, 7, 22), None),       # today: not future
])
def test_b5_a_bare_day_of_month_licenses_its_next_occurrence(transcript,
                                                             today, date):
    """"on the 25th" names one day — the next 25th — as surely as "next
    Friday" does; without a rule for it the model's correct date was thrown
    away and the reminder never fired."""
    want = date or "2026-08-22"
    out = _b5(transcript, [{"text": "pay", "category": "evt", "is_loop": True,
                            "event_date": want}], *today)
    assert out[0].event_date == date


def test_b5_a_bare_day_of_month_repairs_a_misread_month_and_needs_a_suffix():
    """The next occurrence is computed here, so a model that put the 25th in
    the wrong month is repaired onto it; a plain count ("3 more months",
    "45000") is not a day and licenses nothing."""
    out = _b5("pay the electricity bill on the 25th", [
        {"text": "pay", "category": "evt", "is_loop": True,
         "event_date": "2027-01-25"}], 2026, 12, 20)
    assert out[0].event_date == "2026-12-25"
    out = _b5("laptop EMI 45000, 3 more months left", [
        {"text": "EMI", "category": "wrk", "event_date": "2027-01-03"}],
        2026, 12, 20)
    assert out[0].event_date is None


def test_b5_a_month_word_licenses_only_its_own_month():
    """A month word is evidence for THAT month: "may" and "march" are verbs
    too, so they cannot wave an invented January date through — and naming
    March licenses no date in April."""
    out = _b5("she may join us, they march on", [
        {"text": "joins", "category": "evt", "event_date": "2027-01-10"}],
        2026, 12, 16)
    assert out[0].event_date is None
    out = _b5("uski shaadi March mein hai", [
        {"text": "wedding", "category": "fam", "event_date": "2027-03-15"},
        {"text": "honeymoon", "category": "evt", "event_date": "2027-04-02"}],
        2026, 12, 16)
    assert [f.event_date for f in out] == ["2027-03-15", None]


def test_b5_repairs_a_misread_relative_day_instead_of_dropping_it():
    """Live finding: with "next Friday=…31" listed in the prompt, Gemini still
    answered this week's Friday — on the fact AND its loop. The guard dropped
    both dates and the 5pm with them: a reminder that never fires. The phrase
    names exactly one day nobody carries and the facts carry exactly one day
    nobody named, so the day is the transcript's, computed here."""
    out = _b5("remind me to call Sahal next Friday at 5pm", [
        {"text": "needs to call Sahal", "category": "evt",
         "event_date": "2026-07-24", "event_time": "17:00"},
        {"text": "call Sahal", "category": "evt", "is_loop": True,
         "event_date": "2026-07-24", "event_time": "17:00"}], 2026, 7, 22)
    assert [(f.event_date, f.event_time) for f in out] == [
        ("2026-07-31", "17:00"), ("2026-07-31", "17:00")]


@pytest.mark.parametrize("transcript,facts", [
    # two days named, none carried: which one the model meant is a guess
    ("call Sahal next friday or next saturday",
     [{"event_date": "2026-07-24"}]),
    # one day named, two different wrong days: two misreadings, not one
    ("call Sahal next friday",
     [{"event_date": "2026-07-24"}, {"event_date": "2026-07-25"}]),
    # the named day is already carried by another fact: nothing is missing
    ("dinner next friday",
     [{"event_date": "2026-07-31"}, {"event_date": "2026-07-25"}]),
])
def test_b5_repair_only_when_it_is_unambiguous(transcript, facts):
    out = _b5(transcript, [{"text": f"t{i}", "category": "evt", **f}
                           for i, f in enumerate(facts)], 2026, 7, 22)
    named = {"2026-07-31", "2026-08-01"}
    assert all(f.event_date in named for f in out if f.event_date)
    assert any(f.event_date is None for f in out)


def test_prompt_says_how_to_read_the_months_and_where_a_touch_goes():
    """Prompt rules are the contract for behavior a unit test cannot run (live
    findings: "in March" stored in the past; a call put on "moving to Pune")."""
    assert 'take its\n  year from "months"' in PROMPT
    assert "the past value for something that happened" in PROMPT
    assert "never on a fact about something said there" in PROMPT


def test_prompt_keeps_who_made_an_introduction_and_reads_any_languages_days():
    """Live findings: "Neha introduced me to Vikram" saved Vikram alone, so
    "how do I know Vikram?" had no chain to walk; "Kal Rohit se mila" and
    "Innale Anoop vilichu" were dated today. A `knows` edge from the
    introducer is what the BFS from me follows."""
    assert '{"a":"Neha","relation":"knows","b":"Vikram"}' in PROMPT.format(
        anchors="", text="", relations="")
    assert "a day word in any of them" in PROMPT
    assert "the verb's tense decides" in PROMPT


def test_date_anchors_list_both_readings_of_every_month():
    """Invariant 11 for years: "in March" said in December is next year's as a
    plan and this year's as a memory — both are listed, the model copies one.
    The current month is the same either way."""
    from relation_os.extract import date_anchors
    text = date_anchors(_dt.datetime(2026, 12, 16, 12, 0).timestamp(), None)
    assert "last month=2026-11, this month=2026-12, next month=2027-01" in text
    assert "March=2026-03|2027-03" in text
    assert "December=2026-12|2026-12" in text
    text = date_anchors(_dt.datetime(2027, 1, 5, 12, 0).timestamp(), None)
    assert "January=2027-01|2027-01" in text
    assert "December=2026-12|2027-12" in text
    assert "last month=2026-12" in text


# --------------------------------------------------------------------------- #
# B7 — a quoted nickname the model dropped is recovered into aliases
# --------------------------------------------------------------------------- #

def test_b7_quoted_nickname_backstop_resolves():
    ex = LLMExtractor(provider="groq", api_key="x")
    _mock_llm(ex, {
        "entities": [{"mention": "Sahal", "kind": "person", "aliases": []}],
        "facts": [{"person": "Sahal", "text": "is a photographer", "category": "wrk",
                   "event_date": None, "event_time": None, "recurrence": None}],
        "open_loops": [], "edges": [], "contacts": [], "gifts": []})
    eng = make_engine(extractor=ex)
    eng.ingest("everyone calls the photographer sahal 'shootu'")

    con, tid = eng.con, eng.tenant_id
    sahal = _one(con, "SELECT id FROM entity WHERE tenant_id=? AND canonical_name=?",
                 tid, "Sahal")
    r = er.resolve(con, "shootu", "shootu called me", "person", tid,
                   embedder=eng.embedder)
    assert r.decision in ("match", "confirm") and r.entity_id == sahal


# --------------------------------------------------------------------------- #
# B11 — the "another X" novelty marker never persists verbatim
# --------------------------------------------------------------------------- #

def test_b11_novelty_marker_stripped_from_name_and_text():
    ex = LLMExtractor(provider="groq", api_key="x")
    _mock_llm(ex, {
        "entities": [{"mention": "Sahal", "kind": "person", "new": True}],
        "facts": [{"person": "another Sahal",
                   "text": "another Sahal is a personal trainer now",
                   "category": "wrk", "event_date": None,
                   "event_time": None, "recurrence": None}],
        "open_loops": [], "edges": [], "contacts": [], "gifts": []})
    eng = make_engine(extractor=ex)
    eng.ingest("met another Sahal, a personal trainer now")

    con, tid = eng.con, eng.tenant_id
    # No node/alias literally carries the marker.
    assert _one(con, "SELECT COUNT(*) FROM entity WHERE tenant_id=? "
                "AND lower(canonical_name) LIKE 'another %'", tid) == 0
    # The fact attaches to the clean Sahal, and its text lost the marker.
    sahal = _one(con, "SELECT id FROM entity WHERE tenant_id=? AND canonical_name=?",
                 tid, "Sahal")
    row = con.execute("SELECT entity_id, text FROM fact WHERE tenant_id=?",
                      (tid,)).fetchone()
    assert row["entity_id"] == sahal
    assert row["text"] == "Sahal is a personal trainer now"


def test_b11_is_new_parking_behavior_is_unchanged():
    """Control: the marker cleanup does not touch is_new parking — a second
    same-named person still asks rather than silently binding."""
    ex = LLMExtractor(provider="groq", api_key="x")
    eng = make_engine(extractor=ex)
    _mock_llm(ex, {
        "entities": [{"mention": "Sahal", "kind": "person"}],
        "facts": [{"person": "Sahal", "text": "is a photographer", "category": "wrk",
                   "event_date": None, "event_time": None, "recurrence": None}],
        "open_loops": [], "edges": [], "contacts": [], "gifts": []})
    eng.ingest("Sahal is a photographer")

    _mock_llm(ex, {
        "entities": [{"mention": "Sahal", "kind": "person", "new": True}],
        "facts": [{"person": "another Sahal", "text": "another Sahal trains people",
                   "category": "wrk", "event_date": None,
                   "event_time": None, "recurrence": None}],
        "open_loops": [], "edges": [], "contacts": [], "gifts": []})
    held = eng.defer_or_ingest("met another Sahal who trains people")
    pending = held["pending_reference"]
    assert pending is not None and pending.suspected_new
    assert pending.reference == "Sahal"


# --------------------------------------------------------------------------- #
# Contract — normalize_extraction is pure and idempotent
# --------------------------------------------------------------------------- #

def test_normalize_extraction_is_pure_and_idempotent():
    ts = _dt.datetime(2026, 7, 19, 12, 0).timestamp()
    raw = Extraction(
        entities=[EntityOut("Arjun"), EntityOut("Sahal"),
                  EntityOut("Arjun's daughter")],
        aliases={"Arjun's daughter": ["Nisha"]},
        facts=[
            FactOut("another Sahal", "another Sahal has knee surgery", "hea",
                    event_date="2026-07-25",
                    participants=[FactParticipantOut("another Meera")]),
            FactOut("Arjun's daughter", "got into med school", "hea")],
        edges=[EdgeOut("Arjun", "parent", "Arjun's daughter")],
    )
    transcript = "met another Sahal, surgery next.  everyone calls sahal 'shootu'"

    once = normalize_extraction(copy.deepcopy(raw), transcript, ts)
    twice = normalize_extraction(copy.deepcopy(once), transcript, ts)
    assert once == twice                                   # idempotent

    # And it actually normalized: role phrase demoted, marker gone, unlicensed
    # future date dropped, quoted nickname recovered.
    assert [e.mention for e in once.entities] == ["Arjun", "Sahal"]
    assert once.facts[0].person == "Sahal"
    assert once.facts[0].text == "Sahal has knee surgery"
    assert once.facts[0].participants[0].person == "Meera"
    assert once.facts[0].event_date is None
    assert "shootu" in once.aliases.get("Sahal", [])


# --------------------------------------------------------------------------- #
# B8 (prompt half) — present-tense activity is savable, not small talk
# --------------------------------------------------------------------------- #

def test_b8_prompt_marks_present_tense_activity_as_savable():
    assert "heading into shopping now" in PROMPT


# ---- B14: a bare role word names the note-taker's own ------------------------

def _b14(entities, edges=()):
    ext = Extraction(entities=[EntityOut(*e) if isinstance(e, tuple)
                               else EntityOut(e) for e in entities],
                     edges=[EdgeOut(*e) for e in edges])
    return [(x.a, x.relation, x.b) for x in normalize_extraction(
        ext, "note", 1_800_000_000.0, None).edges]


def test_b14_a_bare_role_word_is_the_note_takers_own():
    """Live finding: "Dad has a cardiology appointment with Dr. Menon" stored a
    person "Dad" with no edge to the user — the one thing that name says. The
    edge's direction is the role's own walk, the note-taker as its base."""
    assert _b14(["Dad", "Amma", "Sis", "Wife", "Son", "Boss"]) == [
        ("Dad", "parent", "user"), ("Amma", "parent", "user"),
        ("Sis", "sibling", "user"), ("Wife", "spouse", "user"),
        ("Son", "child", "user"), ("user", "reports_to", "Boss")]


def test_b14_adds_nothing_the_extraction_already_says_or_cannot_mean():
    # already related to the note-taker (any relation, either way): kept as is
    assert _b14(["Dad"], [("user", "child", "Dad")]) == [("user", "child", "Dad")]
    # a name, a role phrase (B1's), an org, a role with an org at one end
    assert _b14(["Riya", "Riya's mom", ("Mom", "org"), "Employee", "Founder"]) == []
    # idempotent: the boundary's second pass finds its own edge
    ext = Extraction(entities=[EntityOut("Dad")])
    for _ in range(2):
        normalize_extraction(ext, "note", 1_800_000_000.0, None)
    assert len(ext.edges) == 1


def test_b14_dad_is_found_from_the_user():
    """Through the real engine: the edge lands on SELF, so a later "Dad"
    binds to the same person and the graph walks from me to him."""
    e = make_engine()
    e.ingest("person: Dad; hea: cardiology appointment on 12 Jan")
    rows = e.con.execute(
        "SELECT a.canonical_name, ed.relation, b.kind FROM edge ed "
        "JOIN entity a ON a.id=ed.entity_a JOIN entity b ON b.id=ed.entity_b "
        "WHERE ed.tenant_id=? AND ed.status='active'", (e.tenant_id,)).fetchall()
    assert [tuple(r) for r in rows] == [("Dad", "parent", "self")]
    e.ingest("person: Dad; hea: BP high this week")
    assert e.con.execute("SELECT count(*) FROM entity WHERE tenant_id=? AND "
                         "kind='person'", (e.tenant_id,)).fetchone()[0] == 1


# ---- B15/B16: one spelling per note; an org/place end is typed --------------
# Live (bot listing): "1 voicestack — 0 facts" beside "3 Voicestack [org]".
# Not a capitalization rule: the employer named only on an edge was created
# under ingest's default kind, `person`, and kinds never cross-match.

def _norm(entities, edges=(), facts=()):
    ext = Extraction(entities=[EntityOut(*e) for e in entities],
                     edges=[EdgeOut(*e) for e in edges], facts=list(facts))
    return normalize_extraction(ext, "note", 1_800_000_000.0, None)


def test_b16_an_employer_named_only_on_the_edge_is_an_org():
    ext = _norm([("Disha", "person")], [("Disha", "works_at", "voicestack"),
                                        ("user", "studied_at", "IIT Madras"),
                                        ("Disha", "located_in", "Kochi")])
    assert {(e.mention, e.kind) for e in ext.entities} == {
        ("Disha", "person"), ("voicestack", "org"), ("IIT Madras", "org"),
        ("Kochi", "place")}
    assert _norm([], [("user", "works for", "Zoho")]).entities[0].kind == "org"


def test_b16_infers_nothing_against_the_model_or_other_evidence():
    # a declared kind wins: "I work for Arjun" — the model knew Arjun is a person
    ext = _norm([("Arjun", "person")], [("user", "works_at", "Arjun")])
    assert [(e.mention, e.kind) for e in ext.entities] == [("Arjun", "person")]
    # used as a person elsewhere in the note, or typed two ways: no guess
    assert _norm([], [("user", "works_at", "Neha"),
                      ("Neha", "friend", "Arjun")]).entities == []
    assert _norm([], [("Arjun", "works_at", "Lulu"),
                      ("Meera", "located_in", "Lulu")]).entities == []
    # never a node for "me", a pronoun or a role phrase
    for name in ("me", "she", "Arjun's company"):
        assert _norm([], [("Disha", "works_at", name)]).entities == []
    # person-to-person and ambiguous relations type nothing
    assert _norm([], [("Disha", "spouse", "Ravi"),
                      ("Disha", "member_of", "Rotary")]).entities == []


def test_b15_every_slot_takes_the_declared_spelling():
    ext = Extraction(
        entities=[EntityOut("Voicestack", "org"), EntityOut("Disha", "person")],
        facts=[FactOut(" disha ", "engineer", "wrk", participants=[
            FactParticipantOut("DISHA")])],
        edges=[EdgeOut("disha", "works_at", "voicestack")],
        aliases={"disha": ["Dishu"], "Disha": ["Dishu", "D"]})
    normalize_extraction(ext, "note", 1_800_000_000.0, None)
    assert (ext.edges[0].a, ext.edges[0].b) == ("Disha", "Voicestack")
    assert ext.facts[0].person == "Disha"
    assert ext.facts[0].participants[0].person == "Disha"
    assert ext.aliases == {"Disha": ["Dishu", "D"]}
    assert [e.mention for e in ext.entities] == ["Voicestack", "Disha"]


def test_prompt_asks_for_where_things_are_as_a_place_chain():
    """Live: "Voicestack is situated in technopark phase 3 (trivandrum)" kept
    the location as fact text only — no place node to ask "who is in X?" of."""
    assert "Where someone or something IS" in PROMPT
    assert "each in\n  its most specific place, each place in the next larger one" in PROMPT


@pytest.mark.parametrize("said", ["situated in", "located at", "based out of",
                                  "headquartered_in", "resides_in", "based_in"])
def test_location_phrasings_are_one_relation(said):
    from relation_os.extract import normalize_relation
    assert normalize_relation(said) == "located_in"
