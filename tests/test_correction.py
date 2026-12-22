"""Pins correction/supersession: the graph can be told it was wrong.

The gap this closes: "I work at voicetech" then "sorry I meant voicestack" left
BOTH as active truth forever. Facts are still append-only (invariant 1) — a
correction is a status flip plus a link, never a rewrite or a DELETE.
"""
import json

import pytest
from fastapi.testclient import TestClient

from relation_os import db
from relation_os.config import Config
from relation_os.correct import (T_ASK, T_RETRACT, LLMCorrector, RuleCorrector)
from relation_os.db import SELF_ID
from relation_os.engine import Engine
from tests.conftest import make_engine, tenant_headers
from relation_os.extract import RuleExtractor
from relation_os.intent import CORRECTION, NOTE, RuleIntentClassifier
from relation_os.server import create_app


def eng():
    return make_engine()


def facts(e, status=None):
    q = "SELECT id, text, status, supersedes_fact_id FROM fact"
    if status:
        q += f" WHERE status='{status}'"
    return e.con.execute(q).fetchall()


# ---- intent: a correction is not a note ----
@pytest.mark.parametrize("text", [
    "sorry I meant voicestack, not voicetech",
    "actually his name is Ameer",
    "no I meant Zoho",
    "correction: she works at Infosys",
    "that's wrong, he is 32",
])
def test_corrections_classified_as_correction(text):
    assert RuleIntentClassifier().classify(text).kind == CORRECTION


@pytest.mark.parametrize("text", [
    "Rashid is my flatmate",
    "met Arjun at the gym",
])
def test_plain_statements_stay_notes(text):
    assert RuleIntentClassifier().classify(text).kind == NOTE


# ---- facts: supersede, never delete ----
def test_supersede_flips_status_and_links():
    e = eng()
    e.ingest("person: Arjun; wrk: works at Infosys")
    old = facts(e)[0]["id"]
    e.ingest("person: Arjun; wrk: works at Zoho")
    new = [f["id"] for f in facts(e) if f["id"] != old][0]

    e.supersede_fact(old, new)

    rows = {f["id"]: f for f in facts(e)}
    assert rows[old]["status"] == "stale"          # retracted, still present
    assert rows[new]["supersedes_fact_id"] == old  # the link back
    # append-only: the wrong fact is never deleted, its provenance survives
    assert e.con.execute("SELECT COUNT(*) FROM fact").fetchone()[0] == 2
    assert e.con.execute("SELECT source_note_id FROM fact WHERE id=?",
                         (old,)).fetchone()[0] is not None


def test_stale_facts_vanish_from_every_read_path():
    e = eng()
    e.ingest("person: Arjun; wrk: works at Infosys")
    old = facts(e)[0]["id"]
    e.supersede_fact(old)

    from relation_os.cli import slice_entity_id
    pid = e.con.execute("SELECT id FROM entity WHERE canonical_name='Arjun'"
                        ).fetchone()[0]
    assert e.briefing_by_id(pid) == []                     # briefing
    assert "Infosys" not in slice_entity_id(e, pid)        # slice
    assert e.ask("Infosys") == []                          # RRF retrieval


# ---- edges: retract, never delete ----
def test_functional_edge_retracted_on_conflict():
    """me works_at Voicetech, then me works_at Voicestack -> old edge dies."""
    e = eng()
    c = RuleCorrector(e)
    e.ingest("org: voicetech; edge: user works_at voicetech")
    c.apply("org: voicestack; edge: user works_at voicestack")

    live = e.con.execute(
        "SELECT p.canonical_name FROM edge e JOIN entity p ON p.id=e.entity_b "
        "WHERE e.status='active' AND e.entity_a=?", (SELF_ID,)).fetchall()
    assert [r[0] for r in live] == ["voicestack"]
    # the wrong edge is retracted, not deleted — still auditable
    dead = e.con.execute(
        "SELECT e.status, retracted_note_id FROM edge e JOIN entity p ON p.id=e.entity_b "
        "WHERE p.canonical_name='voicetech'").fetchone()
    assert dead["status"] == "stale" and dead["retracted_note_id"] is not None


def test_multivalued_edges_never_auto_retract():
    """Knowing two people is not a contradiction: friend/knows must survive."""
    e = eng()
    c = RuleCorrector(e)
    e.ingest("person: Arjun; edge: Arjun friend user")
    c.apply("person: Rashid; edge: Rashid friend user")
    n = e.con.execute("SELECT COUNT(*) FROM edge WHERE status='active'").fetchone()[0]
    assert n == 2


def test_retracted_edge_vanishes_from_traversal():
    e = eng()
    e.ingest("person: Aravind; org: BJP; edge: Aravind friend user; "
             "edge: Aravind member_of BJP")
    bjp = e.con.execute("SELECT id FROM entity WHERE kind='org'").fetchone()[0]
    ar = e.con.execute("SELECT id FROM entity WHERE canonical_name='Aravind'"
                       ).fetchone()[0]
    assert e.paths(SELF_ID, bjp), "reachable before retraction"

    e.retract_edge(ar, bjp, "member_of")
    assert e.paths(SELF_ID, bjp) == []              # BFS no longer sees it
    assert e.edges_within([bjp], depth=2) == []


def test_retract_edge_by_id():
    e = eng()
    e.ingest("person: Rashid; edge: Rashid flatmate user")
    eid = e.con.execute(
        "SELECT rowid FROM edge WHERE status='active'").fetchone()[0]
    assert e.retract_edge_by_id(eid) is not None
    assert e.con.execute(
        "SELECT status FROM edge WHERE rowid=?", (eid,)).fetchone()[0] == "stale"
    assert e.retract_edge_by_id(eid) is None


# ---- the corrector: gray zone, never silent ----
def test_corrector_supersedes_confident_match():
    e = eng()
    c = RuleCorrector(e)
    e.ingest("person: Amor; pre: name is Amor")
    r = c.apply("person: Amor; pre: name is Ameer")

    assert r.retracted_facts, "the restated claim must be superseded"
    old = e.con.execute("SELECT status FROM fact WHERE id=?",
                        (r.retracted_facts[0],)).fetchone()[0]
    assert old == "stale"


def test_corrector_leaves_unrelated_facts_alone():
    e = eng()
    c = RuleCorrector(e)
    e.ingest("person: Arjun; int: loves fountain pens; wrk: works at Infosys")
    r = c.apply("person: Arjun; wrk: works at Voicestack")
    # the interest fact is a different category and topic: untouched
    live = {f["text"] for f in facts(e, "active")}
    assert "loves fountain pens" in live
    assert all(fid not in r.retracted_facts
               for fid in [f["id"] for f in facts(e) if "pens" in f["text"]])


def test_thresholds_are_ordered():
    assert 0.0 < T_ASK < T_RETRACT < 1.0


def test_llm_corrector_grounds_targets_and_falls_back():
    """The model selects fact ids from the slice; invented ids are dropped."""
    class FakeSynth:
        def __init__(self, eng):
            self.eng = eng

        def detect_people(self, q):
            return [(1, "Arjun")]

        def context(self, q, people, window=None, nearest=None,
                    own_nearest=None):
            return "F1 P1 260714 wrk works at Infosys"

    e = eng()
    e.ingest("person: Arjun; wrk: works at Infosys")

    class FakeLLM:
        def __init__(self, reply):
            self.reply = reply

        def complete(self, prompt, max_tokens=1000, temperature=0.2, json_mode=False):
            assert json_mode, "target selection parses JSON: ask for it"
            return self.reply

    # id 1 exists -> retracted; id 999 never existed -> ignored, not invented
    c = LLMCorrector(e, FakeLLM('{"retract_fact_ids":[1,999]}'), FakeSynth(e))
    r = c.apply("actually he works at Zoho")
    assert r.retracted_facts == [1]
    assert e.con.execute("SELECT status FROM fact WHERE id=1").fetchone()[0] == "stale"

    # garbage from the model must not take the pipeline down
    e2 = eng()
    e2.ingest("person: Arjun; wrk: works at Infosys")
    bad = LLMCorrector(e2, FakeLLM("no json here"), FakeSynth(e2))
    assert bad.apply("actually he works at Zoho").note_id is not None


# ---- SELF is fact-bearing now ----
def test_self_facts_attach_to_reserved_node():
    """'my name is Ameer' is storable — and therefore correctable."""
    e = eng()
    e.ingest("person: user; pre: name is Amor")
    row = e.con.execute("SELECT entity_id, text FROM fact").fetchone()
    assert row["entity_id"] == SELF_ID
    # and no junk 'user'/'I' person was created
    assert e.con.execute("SELECT COUNT(*) FROM entity WHERE kind='self'"
                         ).fetchone()[0] == 1
    assert e.con.execute("SELECT COUNT(*) FROM entity WHERE kind='person'"
                         ).fetchone()[0] == 0


def test_correcting_your_own_name():
    e = eng()
    c = RuleCorrector(e)
    e.ingest("person: user; pre: name is Amor")
    c.apply("person: user; pre: name is Ameer")
    live = [f["text"] for f in facts(e, "active")]
    assert live == ["name is Ameer"]


# ---- end to end through the server ----
def test_message_endpoint_routes_correction(tmp_path):
    # provider=rule here, so the payload must satisfy the dictation grammar AND
    # read as a correction. Phase 0.4: only the "X, not Y" contrast shape (comma
    # before "not") signals a correction — a bare " not " is an ordinary note.
    # With an LLM provider this is plain speech: "actually he works at Voicestack".
    c = TestClient(create_app(Config(db_path=str(tmp_path / "t.db"))))
    h = tenant_headers()
    c.post("/v1/notes", json={"text": "person: Arjun; wrk: works at Infosys"},
           headers=h)
    r = c.post("/v1/message", json={
        "text": "person: Arjun; wrk: works at Voicestack, not Infosys"},
               headers=h).json()
    assert r["intent"] == CORRECTION
    assert r["retracted_facts"], "the wrong fact must be retracted"
    assert r["facts"], "the new truth must be asserted"


def test_forget_endpoint(tmp_path):
    c = TestClient(create_app(Config(db_path=str(tmp_path / "t.db"))))
    h = tenant_headers()
    c.post("/v1/notes", json={"text": "person: Arjun; wrk: works at Infosys"},
           headers=h)
    listed = c.get("/v1/facts", headers=h).json()["facts"]
    assert len(listed) == 1
    assert listed[0]["text"] == "works at Infosys"
    assert listed[0]["entity"] == "Arjun"
    fid = listed[0]["fact_id"]
    assert c.post(f"/v1/forget/{fid}", headers=h).json()["forgotten"] == fid
    # nothing active left: Arjun is still KNOWN — an empty briefing, not the
    # 404 that made the bot say "I don't know anyone called Arjun"
    assert c.get("/v1/brief/Arjun", headers=h).json()["briefing"] == []
    assert c.get("/v1/facts", headers=h).json()["facts"] == []         # stale hidden
    assert c.post("/v1/forget/9999", headers=h).status_code == 404


def test_a_correction_to_a_coarser_place_keeps_the_finer_one():
    """The corrector's retraction applies the engine's one contradiction
    predicate: "Voicestack is in Trivandrum" does not kill "in Technopark"
    when Technopark lies in Trivandrum; a place outside the chain does."""
    e = eng()
    c = RuleCorrector(e)
    e.ingest("org: Voicestack; place: Technopark; place: Trivandrum; "
             "edge: Voicestack located_in Technopark; "
             "edge: Technopark located_in Trivandrum")
    c.apply("org: Voicestack; place: Trivandrum; edge: Voicestack located_in Trivandrum")
    live = lambda: {r[0] for r in e.con.execute(
        "SELECT b.canonical_name FROM edge x JOIN entity a ON a.id=x.entity_a "
        "JOIN entity b ON b.id=x.entity_b WHERE x.status='active' "
        "AND a.canonical_name='Voicestack'")}
    assert live() == {"Technopark", "Trivandrum"}
    c.apply("org: Voicestack; place: Kochi; edge: Voicestack located_in Kochi")
    assert live() == {"Kochi"}


def test_the_correction_snapshot_is_a_marker_not_every_fact_id():
    """phase_a used to read the id of every active fact of the tenant — the
    set phase_c checks a target against ("held before this note"). Fact ids
    only grow and a retired fact never revives, so the highest id is the same
    snapshot in one read. A fact written after the correction was read (here
    by another request while the lock was released) is still never a target."""
    e = eng()
    e.ingest("person: Arjun; wrk: works at Infosys")
    c = RuleCorrector(e)
    text = "person: Arjun; wrk: works at Voicestack, not Infosys"
    sql: list[str] = []
    e.con.set_trace_callback(sql.append)
    ctx = c.phase_a(text)
    e.con.set_trace_callback(None)
    assert [s for s in sql if "FROM fact" in s] == [
        "SELECT COALESCE(MAX(id), 0) FROM fact"]
    e.ingest("person: Arjun; wrk: works at Infosys Mysore")    # lands meanwhile
    r = c.phase_c(text, c.phase_b(text, ctx))
    status = dict(e.con.execute("SELECT text, status FROM fact").fetchall())
    assert status["works at Infosys"] == "stale"
    assert status["works at Infosys Mysore"] == "active"
    assert r.retracted_facts and all(
        fid <= ctx[0] for fid in r.retracted_facts)
