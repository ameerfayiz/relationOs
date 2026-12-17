"""Third-person pronoun resolution — "she works at Voicestack".

A pronoun names no one; it points at a person recently talked about. So it is
a REFERENCE, resolved against a recency window, and — the hard guarantee — it
may NEVER mint an entity called "she"/"he"/"they" on any write path.

Salience is tightest-first: a person named in THIS note, else the people of the
most recent prior note. One antecedent binds silently; two or more ask (on the
/notes path); none drops the row (writes nothing). Gender is never inferred.
"""
import pytest

import relation_os.telegram_bot as tb
import relation_os.config as cfg_mod
from fastapi.testclient import TestClient

from relation_os.config import Config
from relation_os.extract import (Extraction, EntityOut, EdgeOut, FactOut,
                                  FactParticipantOut, ContactOut, GiftOut,
                                  RuleExtractor, is_pronoun_mention,
                                  is_self_mention)
from relation_os.server import create_app
from relation_os.telegram_bot import Bot, Reply
from tests.conftest import make_engine, tenant_headers


class MixedExtractor:
    """RuleExtractor for grammar setup notes; scripted Extractions for the
    free-text pronoun notes an LLM would produce (grammar can't emit 'she')."""
    def __init__(self):
        self.rule = RuleExtractor()
        self.script: dict[str, Extraction] = {}

    def extract(self, transcript, note_ts, tz=None):
        if transcript in self.script:
            return self.script[transcript]
        return self.rule.extract(transcript, note_ts, tz)


def _eng():
    return make_engine(extractor=MixedExtractor())


def _id(e, name):
    row = e.con.execute(
        "SELECT id FROM entity WHERE canonical_name=? AND tenant_id=?",
        (name, e.tenant_id)).fetchone()
    return row[0] if row else None


def _no_pronoun_entities(e):
    return e.con.execute(
        "SELECT COUNT(*) FROM entity WHERE tenant_id=? AND "
        "lower(canonical_name) IN ('she','he','they','him','her','them')",
        (e.tenant_id,)).fetchone()[0] == 0


def _texts(e, pid):
    return {r[0] for r in e.con.execute(
        "SELECT text FROM fact WHERE entity_id=? AND tenant_id=? "
        "AND status='active'", (pid, e.tenant_id))}


# ------------------------------------------------------------- vocabulary

def test_pronoun_vocabulary_and_self_boundary():
    for p in ("she", "he", "they", "him", "her", "them", "She", " HER "):
        assert is_pronoun_mention(p)
    # first person is SELF, never a third-person pronoun
    for s in ("we", "us", "our", "I", "me", "my"):
        assert not is_pronoun_mention(s)
        assert is_self_mention(s)
    # possessives head a role phrase ("her father"), not a bare person ref
    for x in ("his", "their", "theirs", "Priya", "hers"):
        assert not is_pronoun_mention(x)


# ------------------------------------------- the hard guarantee: never create

def test_pronoun_never_creates_an_entity_with_no_antecedent():
    e = _eng()
    e.extractor.script["she is a cardiologist"] = Extraction(
        facts=[FactOut("she", "is a cardiologist", "wrk")])
    e.ingest("she is a cardiologist")                 # empty graph, no referent
    assert _no_pronoun_entities(e)
    assert e.con.execute("SELECT COUNT(*) FROM fact WHERE tenant_id=?",
                         (e.tenant_id,)).fetchone()[0] == 0   # dropped, safe


def test_pronoun_edges_contacts_gifts_dropped_when_unresolved():
    e = _eng()
    e.extractor.script["mixed"] = Extraction(
        entities=[EntityOut("she")],                  # pronoun-as-entity: ignored
        edges=[EdgeOut("she", "works_at", "Zoho")],
        contacts=[ContactOut("she", "phone", "123")],
        gifts=[GiftOut("she", "a book")])
    e.ingest("mixed")
    assert _no_pronoun_entities(e)
    # The edge is dropped; Zoho, named in the note, is an org (B16 declares an
    # employer the model left undeclared, as the model usually declares it) —
    # never a person, and linked to nobody.
    assert e.con.execute("SELECT kind FROM entity WHERE tenant_id=? AND "
                         "canonical_name='Zoho'", (e.tenant_id,)).fetchone()[0] == "org"
    assert e.con.execute("SELECT COUNT(*) FROM edge WHERE tenant_id=?",
                         (e.tenant_id,)).fetchone()[0] == 0
    assert e.con.execute("SELECT COUNT(*) FROM contact WHERE tenant_id=?",
                         (e.tenant_id,)).fetchone()[0] == 0
    assert e.con.execute("SELECT COUNT(*) FROM gift WHERE tenant_id=?",
                         (e.tenant_id,)).fetchone()[0] == 0


def test_a_resolved_pronouns_employer_is_an_org_not_a_person():
    """"she works at Zoho" with the model naming Zoho only on the edge: the
    employer must be the org a later note declares, not a person beside it."""
    e = _eng()
    e.extractor.script["intro"] = Extraction(
        entities=[EntityOut("Meera", "person")],
        facts=[FactOut("Meera", "designer", "wrk")])
    e.extractor.script["job"] = Extraction(
        edges=[EdgeOut("she", "works_at", "zoho")])
    e.ingest("intro")
    e.ingest("job")
    rows = e.con.execute("SELECT canonical_name, kind FROM entity WHERE "
                         "tenant_id=? AND kind!='self' ORDER BY id",
                         (e.tenant_id,)).fetchall()
    assert [tuple(r) for r in rows] == [("Meera", "person"), ("zoho", "org")]
    assert [(r["relation"]) for r in e.con.execute(
        "SELECT relation FROM edge WHERE tenant_id=? AND entity_a=?",
        (e.tenant_id, _id(e, "Meera")))] == ["works_at"]


# -------------------------------------------- correction path (ingest, no ask)

def test_correction_pronoun_binds_to_the_recent_person():
    """The reported bug: 'actually she works at Voicestack' after a Priya note
    must attach to Priya, not the org, and never create 'she'."""
    e = _eng()
    e.ingest("person: Priya; wrk: works at Voicetech")
    e.extractor.script["she works at Voicestack"] = Extraction(
        facts=[FactOut("she", "works at Voicestack", "wrk")])
    e.ingest("she works at Voicestack")               # the correction's assertion
    assert _no_pronoun_entities(e)
    assert "works at Voicestack" in _texts(e, _id(e, "Priya"))


def test_pronoun_binds_to_most_recent_when_several_prior_notes():
    """Two people across two SEPARATE notes: 'she' means the last one — recency
    picks a single antecedent, it does not ask."""
    e = _eng()
    e.ingest("person: Priya; wrk: works at Infosys")
    e.ingest("person: Meera; wrk: works at TCS")      # more recent note
    e.extractor.script["she got promoted"] = Extraction(
        facts=[FactOut("she", "got promoted", "wrk")])
    e.ingest("she got promoted")
    assert "got promoted" in _texts(e, _id(e, "Meera"))
    assert "got promoted" not in _texts(e, _id(e, "Priya"))


# ------------------------------------------------ notes path (analysis, asks)

def test_within_note_pronoun_binds_to_the_just_named_person():
    e = _eng()
    e.extractor.script["intro"] = Extraction(
        entities=[EntityOut("Priya")],
        facts=[FactOut("Priya", "moved to Kochi", "evt"),
               FactOut("she", "is a doctor", "wrk")])
    r = e.defer_or_ingest("intro")
    assert r["pending_reference"] is None
    assert _texts(e, _id(e, "Priya")) == {"moved to Kochi", "is a doctor"}
    assert _no_pronoun_entities(e)


def test_cross_note_pronoun_binds_via_analysis():
    e = _eng()
    e.ingest("person: Priya; wrk: works at Infosys")
    e.extractor.script["she loves hiking"] = Extraction(
        facts=[FactOut("she", "loves hiking", "int")])
    r = e.defer_or_ingest("she loves hiking")
    assert r["pending_reference"] is None
    assert "loves hiking" in _texts(e, _id(e, "Priya"))


def test_ambiguous_pronoun_parks_with_both_and_never_offers_new():
    e = _eng()
    # one note names two people -> same recency level -> genuinely ambiguous
    e.ingest("person: Priya; wrk: at TechA; person: Meera; wrk: at TechB")
    e.extractor.script["she got a raise"] = Extraction(
        facts=[FactOut("she", "got a raise", "wrk")])
    r = e.defer_or_ingest("she got a raise")
    ref = r["pending_reference"]
    assert ref is not None and ref.pronoun is True
    assert ref.allow_new is False                     # "she" must never create
    assert set(ref.candidate_ids) == {_id(e, "Priya"), _id(e, "Meera")}
    assert not _texts(e, _id(e, "Priya")) & {"got a raise"}   # nothing written yet

    # answering binds the parked note to the chosen person
    out = e.select_reference(ref.id, _id(e, "Meera"))
    assert out["pending_reference"] is None
    assert "got a raise" in _texts(e, _id(e, "Meera"))
    assert "got a raise" not in _texts(e, _id(e, "Priya"))


def test_ambiguous_pronoun_someone_else_is_refused():
    e = _eng()
    e.ingest("person: Priya; wrk: at TechA; person: Meera; wrk: at TechB")
    e.extractor.script["she called"] = Extraction(
        facts=[FactOut("she", "called me", "evt")])
    ref = e.defer_or_ingest("she called")["pending_reference"]
    with pytest.raises(ValueError):
        e.select_reference(ref.id, None)              # cannot create "she"
    assert _no_pronoun_entities(e)


def test_participants_widen_the_antecedent_window():
    """'Abhijith married Archana' then 'she' -> two people at one recency level,
    so it asks rather than guessing the primary subject."""
    e = _eng()
    e.ingest("seed", extraction=Extraction(
        entities=[EntityOut("Abhijith"), EntityOut("Archana")],
        facts=[FactOut("Abhijith", "got married", "fam",
                       participants=[FactParticipantOut("Archana", "spouse")])]))
    e.extractor.script["she planned it"] = Extraction(
        facts=[FactOut("she", "planned the wedding", "evt")])
    ref = e.defer_or_ingest("she planned it")["pending_reference"]
    assert ref is not None and ref.pronoun
    assert set(ref.candidate_ids) == {_id(e, "Abhijith"), _id(e, "Archana")}


# ------------------------------------------------------------ isolation

def test_pronoun_window_is_tenant_scoped():
    from relation_os import db
    con = db.connect(":memory:")
    a = make_engine("tenantA", extractor=MixedExtractor(), con=con)
    b = make_engine("tenantB", extractor=MixedExtractor(), con=con)
    a.ingest("person: Priya; wrk: at Infosys")        # only A knows Priya
    b.extractor.script["she is my dentist"] = Extraction(
        facts=[FactOut("she", "is my dentist", "wrk")])
    b.ingest("she is my dentist")
    assert _no_pronoun_entities(b)
    # nothing written for B (no antecedent in B's graph) and A untouched
    assert b.con.execute("SELECT COUNT(*) FROM fact WHERE tenant_id=?",
                         (b.tenant_id,)).fetchone()[0] == 0
    assert "is my dentist" not in _texts(a, _id(a, "Priya"))


def test_self_pronoun_still_routes_to_self_not_a_pronoun_ref():
    e = _eng()
    e.extractor.script["we moved house"] = Extraction(
        facts=[FactOut("we", "moved house", "evt")])
    e.ingest("we moved house")
    assert _no_pronoun_entities(e)
    assert "moved house" in _texts(e, e.self_id)      # attached to SELF


# ------------------------------------------------------- extractor contract

def test_llm_prompt_teaches_literal_pronoun_emission():
    from relation_os.llm_extract import PROMPT
    assert "pronoun" in PROMPT.lower()
    assert "NEVER guess or substitute a name" in PROMPT


def test_llm_extractor_preserves_pronoun_person(monkeypatch):
    from relation_os.llm_extract import LLMExtractor
    monkeypatch.setattr(LLMExtractor, "_call", lambda self, p: (
        '{"entities":[{"mention":"Priya","kind":"person"}],'
        '"facts":[{"person":"she","text":"moved to Zoho","category":"wrk"}],'
        '"open_loops":[],"edges":[],"contacts":[],"gifts":[]}'))
    ext = LLMExtractor(provider="groq", api_key="k").extract("x", 0)
    assert [f.person for f in ext.facts] == ["she"]   # not resolved to a name
    assert not any(is_pronoun_mention(en.mention) for en in ext.entities)


# ------------------------------------------------------------- server + bot

def test_server_pronoun_park_carries_flag_and_binds(monkeypatch):
    ex = MixedExtractor()
    ex.script["she got a bonus"] = Extraction(
        facts=[FactOut("she", "got a bonus", "wrk")])
    monkeypatch.setattr(cfg_mod, "build_extractor", lambda cfg: ex)
    c = TestClient(create_app(Config(db_path=":memory:")))
    h = tenant_headers()
    c.post("/v1/notes", json={"text": "person: Priya; wrk: at A; person: Meera; "
                                   "wrk: at B"}, headers=h)
    r = c.post("/v1/notes", json={"text": "she got a bonus"}, headers=h).json()
    ref = r["pending_references"][0]
    assert ref["pronoun"] is True and ref["allow_new"] is False
    assert ref["suspected_new"] is False and ref["conflict"] is None
    # someone-else is refused server-side too
    bad = c.post(f"/v1/references/{ref['id']}/select", json={"candidate_id": None},
                 headers=h)
    assert bad.status_code == 422


def test_bot_phrases_pronoun_question(monkeypatch):
    monkeypatch.setattr(tb, "_http", lambda m, u, p=None, headers=None: {
        "intent": "note", "facts": [], "pending_confirms": [],
        "pending_references": [{
            "id": 3, "reference": "she", "kind": "person", "allow_new": False,
            "pronoun": True, "suspected_new": False, "conflict": None,
            "candidates": [
                {"id": 1, "name": "Priya", "kind": "person", "hint": "at TechA"},
                {"id": 2, "name": "Meera", "kind": "person", "hint": "at TechB"}],
        }]})
    reply = Bot(Config()).handle(1, "she got a raise", user_id=1)
    assert isinstance(reply, Reply)
    assert "Who do you mean by" in reply.text and "she" in reply.text
    assert "Which she" not in reply.text
    # candidate rows, and NO "someone else" row (allow_new False)
    assert reply.buttons == [
        [{"text": "• Priya (at TechA)", "callback_data": "r:3:1"}],
        [{"text": "• Meera (at TechB)", "callback_data": "r:3:2"}],
    ]
