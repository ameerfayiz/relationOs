"""Pins the four defects that fragmented the live graph. No network.

1. gray-zone confirms were unactionable ('/confirm <dup_id>' — a literal hole)
2. the note-taker became a person node ('speaker', 'I')
3. questions without '?' were ingested and grew junk open loops
4. synthesis sliced by NAME, so duplicate people resolved to the wrong fragment
"""
import json

import pytest
from fastapi.testclient import TestClient

from relation_os import db
from relation_os.config import Config
from relation_os.engine import Engine
from tests.conftest import make_engine, tenant_headers
from relation_os.extract import RuleExtractor
from relation_os.intent import (CHITCHAT, CORRECTION, NOTE, PHOTO, QUESTION,
                                Intent, LLMIntentClassifier, RuleIntentClassifier)
from relation_os.llm_extract import LLMExtractor
from relation_os.server import create_app


class FakeLLM:
    """LLMClient stand-in: returns a canned completion, records prompts."""

    def __init__(self, reply):
        self.reply, self.prompts = reply, []

    def complete(self, prompt, max_tokens=1000, temperature=0.2, json_mode=False):
        self.prompts.append(prompt)
        return self.reply


# ---- 1. the confirm chip carries a real dup_id ----
def test_pending_confirm_carries_dup_id():
    eng = make_engine()
    con = eng.con
    eng.ingest("person: Rashid; wrk: works at Zoho")
    pending = eng.ingest("person: Rashed; fam: has a sister", auto_confirm=False)
    assert pending, "near-duplicate name should land in the gray zone"
    p = pending[0]
    assert 0.55 <= p.p < 0.90                    # gray zone, per invariant 3
    # the duplicate that was just created, so the user can actually merge it
    assert p.dup_id != p.entity_id
    assert con.execute("SELECT canonical_name FROM entity WHERE id=?",
                       (p.dup_id,)).fetchone()[0] == "Rashed"
    eng.merge_entity(p.dup_id, p.entity_id)     # the chip's command must work
    assert con.execute("SELECT COUNT(*) FROM entity WHERE kind != 'self'").fetchone()[0] == 1


def test_server_ask_is_actionable_without_reading_the_db(tmp_path):
    """The original hole was '/confirm <dup_id>' — an id pair a human cannot
    answer. The server path now parks the note and hands back a slate of
    described entities, each answerable by its own id."""
    c = TestClient(create_app(Config(db_path=str(tmp_path / "t.db"))))
    h = tenant_headers()
    c.post("/v1/notes", json={"text": "person: Rashid; wrk: works at Zoho"}, headers=h)
    r = c.post("/v1/notes", json={"text": "person: Rashed; fam: has a sister"},
               headers=h).json()
    ref = r["pending_references"][0]
    assert ref["reference"] == "Rashed"
    assert ref["candidates"][0]["name"] == "Rashid"
    assert ref["candidates"][0]["hint"]           # recognisable, not a bare id
    assert c.post(f"/v1/references/{ref['id']}/select",
                  json={"candidate_id": ref["candidates"][0]["id"]},
                  headers=h).status_code == 200


# ---- 2. the note-taker is never a NEW node; self-edges land on SELF ----
def test_speaker_maps_to_reserved_self_node():
    """'Rashid is my flatmate': no 'speaker'/'I' person is ever created — the
    self-mention maps to the reserved SELF node (id 0), making the relationship
    traversable from the user without fragmenting into junk persons."""
    from relation_os.db import SELF_ID
    ex = LLMExtractor(provider="groq", api_key="x")
    ex._call = lambda p: json.dumps({
        "entities": [{"mention": "Rashid", "kind": "person", "aliases": []},
                     {"mention": "speaker", "kind": "person", "aliases": []}],
        "facts": [{"person": "Rashid", "text": "flatmate of the user",
                   "category": "fam", "event_date": None}],
        "open_loops": [],
        "edges": [{"a": "Rashid", "relation": "flatmate", "b": "speaker"}]})
    eng = make_engine(extractor=ex)
    con = eng.con
    eng.ingest("Rashid is my flatmate")

    names = [r[0] for r in con.execute(
        "SELECT canonical_name FROM entity WHERE kind != 'self'")]
    assert names == ["Rashid"]
    e = con.execute("SELECT * FROM edge").fetchall()
    assert len(e) == 1 and e[0]["entity_b"] == SELF_ID   # edge to SELF, not junk
    assert con.execute("SELECT COUNT(*) FROM fact").fetchone()[0] == 1


@pytest.mark.parametrize("mention", ["I", "me", "my", "we", "speaker",
                                     "the user", "Speaker"])
def test_self_mentions_rejected(mention):
    from relation_os.extract import is_self_mention
    assert is_self_mention(mention)
    assert not is_self_mention("Rashid")


# ---- 3. questions are classified, not ingested ----
@pytest.mark.parametrize("text,kind", [
    ("who is rashid", QUESTION),          # no '?' — the original bug
    ("Who is rashid?", QUESTION),
    ("when did I last meet Arjun", QUESTION),
    ("Whats voicestavk", QUESTION),       # informal whats, no '?'
    ("Whats a voicestack", QUESTION),
    ("What's voicestack", QUESTION),      # contraction with apostrophe
    ("Whos Rashid", QUESTION),
    ("What is a Voicestack ?", QUESTION),
    ("Rashid is my flatmate", NOTE),
    ("met Arjun at the gym", NOTE),
    ("My name is ameer", NOTE),           # self-fact, not a question
    # first-person state/health/events are notes, never chitchat: the LLM
    # classifier mislabelled "I am having a headache now" as chitchat (nothing
    # to store) and the note never reached ingest. The rule fallback must not.
    ("I am having a headache now", NOTE),
    ("I have a headache", NOTE),
    ("I had a fever last week", NOTE),
    ("I had a haircut today", NOTE),
    # Phase 0.4: a bare " not " is an ordinary note, not a correction. Only the
    # "X, not Y" contrast shape signals a correction.
    ("Arjun is not coming to the party", NOTE),
    ("Priya has not moved yet", NOTE),
    ("she works at Zoho, not Infosys", CORRECTION),
    ("actually his name is Ameer", CORRECTION),
    ("scratch that", CORRECTION),
    ("hi", CHITCHAT),
    ("thanks", CHITCHAT),
    ("show me a picture of Arjun", PHOTO),
])
def test_rule_classifier(text, kind):
    assert RuleIntentClassifier().classify(text).kind == kind


def test_intent_prompt_treats_self_states_as_notes():
    """The live bug: gemini classified 'I am having a headache now' as chitchat,
    so it never reached ingest ('👋 tell me about someone…' instead of saving).
    The prompt must say self-facts/states are notes and chitchat is only
    contentless filler. Pins the guidance so it can't silently regress. The
    JSON schema line is unchanged, so extract() parsing still applies."""
    from relation_os.intent import PROMPT
    assert "including themselves" in PROMPT.lower()
    assert "not chitchat" in PROMPT.lower()
    # the exact phrasing that used to fall through must now be an explicit note
    assert "headache" in PROMPT.lower()
    assert '{{"kind":"note|correction|question|photo|chitchat","person":null,"list":null}}' in PROMPT


def test_llm_classifier_falls_back_to_rules_for_whats():
    """When the model returns garbage, informal WH still must route to synthesis —
    otherwise it falls through to ingest and saves 0 facts (live bug)."""
    bad = LLMIntentClassifier(FakeLLM("I think that's a note!"))
    assert bad.classify("Whats voicestavk").kind == QUESTION
    assert bad.classify("What's a voicestack").kind == QUESTION


def test_llm_classifier_parses_and_falls_back():
    c = LLMIntentClassifier(FakeLLM('{"kind":"question","person":null}'))
    assert c.classify("who is rashid").kind == QUESTION

    # garbage from the model must not take the pipeline down: fall back to rules
    bad = LLMIntentClassifier(FakeLLM("I think that's a question!"))
    assert bad.classify("Rashid is my flatmate").kind == NOTE
    assert bad.classify("who is rashid").kind == QUESTION


def test_message_endpoint_routes_question_away_from_ingest(tmp_path):
    """The regression that grew 'ask about who Rashid is' facts: a question
    reaching /message must never create a person or a fact."""
    app = create_app(Config(db_path=str(tmp_path / "t.db")))   # provider=rule
    c = TestClient(app)
    h = tenant_headers()
    c.post("/v1/notes", json={"text": "person: Rashid; fam: flatmate of the user"},
           headers=h)
    before = c.get("/v1/entities", headers=h).json()["entities"]

    # classified as a question, so it is routed to synthesis (501 here: the rule
    # provider has no LLM) — crucially it is NOT ingested.
    assert c.post("/v1/message", json={"text": "who is rashid"},
                  headers=h).status_code == 501
    assert c.get("/v1/entities", headers=h).json()["entities"] == before   # nothing was saved
    assert not [f for p in c.get("/v1/entities", headers=h).json()["entities"]
                for f in [p] if p["open_loops"]], "no junk loop was invented"


def test_message_endpoint_routes_whats_without_qmark(tmp_path):
    """'Whats X' without '?' must not land on the note path."""
    c = TestClient(create_app(Config(db_path=str(tmp_path / "t.db"))))
    h = tenant_headers()
    # synthesis needs an LLM provider — under rule this is 501, not an ingest
    r = c.post("/v1/message", json={"text": "Whats voicestavk"}, headers=h)
    assert r.status_code == 501
    # If it had been misrouted to note, we'd get 200 + saved 0 facts
    assert c.get("/v1/entities", headers=h).json()["entities"] == []


def test_message_endpoint_ingests_a_statement(tmp_path):
    c = TestClient(create_app(Config(db_path=str(tmp_path / "t.db"))))
    h = tenant_headers()
    r = c.post("/v1/message", json={"text": "person: Rashid; fam: flatmate"},
               headers=h).json()
    assert r["intent"] == NOTE and len(r["facts"]) == 1


def test_message_endpoint_chitchat_stores_nothing(tmp_path):
    c = TestClient(create_app(Config(db_path=str(tmp_path / "t.db"))))
    h = tenant_headers()
    r = c.post("/v1/message", json={"text": "Hi"}, headers=h).json()
    assert r["intent"] == CHITCHAT
    assert c.get("/v1/entities", headers=h).json()["entities"] == []


# ---- relative dates: computed in Python, never by the model ----
def test_date_anchors_resolve_last_weekday():
    """The live bug: on Tuesday 2026-07-14 the model resolved 'last Monday' to
    2026-07-07 — itself a Tuesday. Anchors remove the arithmetic from the LLM."""
    import datetime
    from relation_os.extract import date_anchors
    ts = datetime.datetime(2026, 7, 14, 12, 0).timestamp()   # a Tuesday
    a = date_anchors(ts)
    assert "today=2026-07-14 (Tuesday)" in a
    assert "yesterday=2026-07-13, tomorrow=2026-07-15" in a
    assert "last Monday=2026-07-13" in a      # most recent Monday before today
    assert "last Tuesday=2026-07-07" in a     # today doesn't count as "last"
    assert "next Monday=2026-07-20" in a
    assert "last week=2026-07-07, next week=2026-07-21" in a


def test_extraction_prompt_carries_the_calendar():
    import datetime
    ex = LLMExtractor(provider="groq", api_key="x")
    seen = []
    ex._call = lambda p: seen.append(p) or '{"people":[],"facts":[],"open_loops":[],"edges":[]}'
    ex.extract("met Arjun", datetime.datetime(2026, 7, 14).timestamp())
    assert "last Monday=2026-07-13" in seen[0]
    assert "never compute a date yourself" in seen[0]


def test_extraction_prompt_allows_self_facts():
    """Invariant 10: own-name / own-job claims must be extractable onto SELF.
    The old prompt said 'user ... nowhere else' and starved self-facts."""
    from relation_os.llm_extract import PROMPT
    assert 'person="user"' in PROMPT or "person=user" in PROMPT
    assert "nowhere else" not in PROMPT
    assert "DO record these" in PROMPT or "Do record" in PROMPT
    assert "own phone/email/handle" in PROMPT


def test_llm_extract_my_name_is_attaches_to_self():
    """Free-form 'my name is Ameer' must produce a SELF fact + alias, no person row."""
    from relation_os.db import SELF_ID
    ex = LLMExtractor(provider="groq", api_key="x")
    ex._call = lambda p: json.dumps({
        "entities": [{"mention": "user", "kind": "person", "aliases": ["Ameer"]}],
        "facts": [{"person": "user", "text": "name is Ameer", "category": "pre",
                   "event_date": None, "event_time": None, "recurrence": None}],
        "open_loops": [], "edges": [], "contacts": [], "gifts": []})
    eng = make_engine(extractor=ex)
    con = eng.con
    eng.ingest("My name is ameer")

    facts = con.execute("SELECT entity_id, text FROM fact").fetchall()
    assert len(facts) == 1
    assert facts[0]["entity_id"] == SELF_ID
    assert "Ameer" in facts[0]["text"]
    aliases = {r[0] for r in con.execute(
        "SELECT name FROM alias WHERE entity_id=?", (SELF_ID,))}
    assert "Ameer" in aliases
    assert con.execute("SELECT COUNT(*) FROM entity WHERE kind='person'"
                       ).fetchone()[0] == 0


# ---- 4. synthesis slices by id, not by name ----
def test_slice_by_id_picks_the_right_duplicate():
    """Two people both named 'Rashid'. Slicing by name resolves to one
    arbitrary fragment; slicing by id must return exactly the one asked for."""
    from relation_os.cli import slice_entity_id
    eng = make_engine()
    con = eng.con
    eng.ingest("person: Rashid; evt: ask about who Rashid is")   # the junk one
    eng.ingest("person: Rashid; fam: Rashid is my flatmate", auto_confirm=False)

    ids = [r[0] for r in con.execute(
        "SELECT id FROM entity WHERE canonical_name='Rashid' ORDER BY id")]
    assert len(ids) == 2, "gray-zone duplicate expected"

    assert "flatmate" in slice_entity_id(eng, ids[1])
    assert "flatmate" not in slice_entity_id(eng, ids[0])


def test_detect_people_returns_every_duplicate_id():
    from relation_os.answer import Synthesizer
    eng = make_engine()
    con = eng.con
    eng.ingest("person: Rashid; evt: ask about who Rashid is")
    eng.ingest("person: Rashid; fam: Rashid is my flatmate", auto_confirm=False)

    s = Synthesizer(eng, FakeLLM("x"))
    people = s.detect_people("who is rashid")
    assert len(people) == 2, "both Rashid fragments must reach the context"
    ctx = s.context("who is rashid", people)
    assert "flatmate" in ctx        # the real fact is no longer dropped
