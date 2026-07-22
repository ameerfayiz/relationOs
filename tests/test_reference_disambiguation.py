"""Contextual references must be selected before they reach append-only storage."""
from __future__ import annotations

import json

import pytest

from relation_os import db, er
from relation_os.engine import Engine
from tests.conftest import make_engine
from relation_os.extract import (EdgeOut, EntityOut, Extraction, FactOut,
                                 ROLE_RELATION, RELATIONS, role_relation,
                                 role_walk)
from relation_os.llm_extract import LLMExtractor


class FamilyExtractor:
    """The deterministic stand-in for the LLM output in this regression."""

    def __init__(self, role_endpoint="Disha's father"):
        self.role_endpoint = role_endpoint

    def extract(self, transcript, note_ts):
        return Extraction(
            entities=[EntityOut("Disha"), EntityOut("Sameer")],
            facts=[FactOut("Sameer", "is a pharmacist", "wrk")],
            edges=[EdgeOut("Sameer", "sibling", self.role_endpoint)],
        )


def _seed(eng):
    """Two Dishas, each with a distinct father; only one is selected."""
    con, tid = eng.con, eng.tenant_id
    d1 = er.create_entity(con, "Disha", tenant_id=tid)
    d2 = er.create_entity(con, "Disha", tenant_id=tid)
    abdul = er.create_entity(con, "Abdul Gafoor", tenant_id=tid)
    other = er.create_entity(con, "Raman", tenant_id=tid)
    note = con.execute(
        "INSERT INTO note(tenant_id, raw_transcript, created_at) VALUES(?,?,?)",
        (tid, "seed", 0)).lastrowid
    con.execute(
        "INSERT INTO edge(tenant_id,entity_a,entity_b,relation,source_note_id,created_at) "
        "VALUES(?,?,?,?,?,?)", (tid, abdul, d1, "parent", note, 0))
    con.execute(
        "INSERT INTO edge(tenant_id,entity_a,entity_b,relation,source_note_id,created_at) "
        "VALUES(?,?,?,?,?,?)", (tid, other, d2, "parent", note, 0))
    con.commit()
    return d1, d2, abdul


def test_role_relation_covers_every_relations_synonym():
    """Role refs must stay exhaustive of RELATIONS — no orphan synonym, no drift."""
    for canon, syns in RELATIONS.items():
        assert role_relation(canon) == canon
        for syn in syns:
            assert role_relation(syn) == canon, syn
            assert ROLE_RELATION[syn] == canon
    assert role_relation("dad") == "parent"
    assert role_relation("business man") is None
    assert role_walk("dad", "parent") == "parent_of_base"
    assert role_walk("employee", "works_at") == "subject"
    assert role_walk("workplace", "works_at") == "object"


def test_ambiguous_named_reference_is_held_then_resolved_one_choice_at_a_time():
    eng = make_engine(extractor=FamilyExtractor())
    con = eng.con
    d1, d2, abdul = _seed(eng)

    held = eng.defer_or_ingest(
        "Disha's father has a younger brother Sameer who is a pharmacist")
    pending = held["pending_reference"]
    assert pending and pending.reference == "Disha"
    # The slate is ER-ranked (best guess first), not id-ordered — both Dishas are
    # on it, which is the invariant; which one leads is a ranking, not an answer.
    assert sorted(pending.candidate_ids) == sorted([d1, d2])
    assert con.execute("SELECT COUNT(*) FROM fact").fetchone()[0] == 0

    saved = eng.select_reference(pending.id, d1)
    assert saved["pending_reference"] is None
    assert con.execute("SELECT COUNT(*) FROM entity WHERE canonical_name=?",
                       ("Disha's father",)).fetchone()[0] == 0
    sameer = con.execute(
        "SELECT id FROM entity WHERE canonical_name='Sameer'").fetchone()[0]
    edge = con.execute(
        "SELECT entity_a, entity_b, relation FROM edge "
        "WHERE entity_a=? AND relation='sibling'", (sameer,)).fetchone()
    assert edge["entity_b"] == abdul


@pytest.mark.parametrize("role_phrase", [
    "Disha's dad", "Disha's daddy", "Disha's father", "Disha's parent",
])
def test_informal_parent_role_phrases_resolve(role_phrase):
    """The live bug: 'Disha's dad' was not in ROLE_RELATION and became a person."""
    eng = make_engine(extractor=FamilyExtractor(role_endpoint=role_phrase))
    con = eng.con
    d1, _, abdul = _seed(eng)
    held = eng.defer_or_ingest(f"{role_phrase} has a younger brother Sameer")
    pending = held["pending_reference"]
    assert pending.reference == "Disha"
    saved = eng.select_reference(pending.id, d1)
    assert saved["pending_reference"] is None
    assert con.execute(
        "SELECT COUNT(*) FROM entity WHERE lower(canonical_name)=lower(?)",
        (role_phrase,)).fetchone()[0] == 0
    sameer = con.execute(
        "SELECT id FROM entity WHERE canonical_name='Sameer'").fetchone()[0]
    assert con.execute(
        "SELECT entity_b FROM edge WHERE entity_a=? AND relation='sibling'",
        (sameer,)).fetchone()[0] == abdul


def test_reference_choice_rejects_a_candidate_not_presented():
    eng = make_engine(extractor=FamilyExtractor())
    con = eng.con
    _, _, abdul = _seed(eng)
    held = eng.defer_or_ingest("Disha's father has a younger brother Sameer")

    with pytest.raises(ValueError, match="not offered"):
        eng.select_reference(held["pending_reference"].id, abdul)


def test_possessive_fact_recovers_parent_edge_for_later_resolution():
    """A common LLM omission must not turn a relationship into dead text."""
    ex = LLMExtractor(provider="groq", api_key="x")
    responses = iter([
        {
            # Model mistake: it omitted the required parent edge.
            "entities": [{"mention": "Disha", "kind": "person"},
                         {"mention": "Abdul Gafoor", "kind": "person"}],
            "facts": [{"person": "Disha", "text": "father is Abdul Gafoor",
                       "category": "fam", "event_date": None,
                       "event_time": None, "recurrence": None}],
            "open_loops": [], "edges": [], "contacts": [], "gifts": [],
        },
        {
            "entities": [],
            "facts": [{"person": "Disha's father", "text": "is a rubber farmer",
                       "category": "wrk", "event_date": None,
                       "event_time": None, "recurrence": None}],
            "open_loops": [], "edges": [], "contacts": [], "gifts": [],
        },
    ])
    ex._call = lambda _: json.dumps(next(responses))
    eng = make_engine(extractor=ex)

    eng.defer_or_ingest("Disha's father is Abdul Gafoor")
    eng.defer_or_ingest("Disha's father is a rubber farmer")

    con = eng.con
    abdul = con.execute(
        "SELECT id FROM entity WHERE tenant_id=? AND canonical_name='Abdul Gafoor'",
        (eng.tenant_id,)).fetchone()["id"]
    disha = con.execute(
        "SELECT id FROM entity WHERE tenant_id=? AND canonical_name='Disha'",
        (eng.tenant_id,)).fetchone()["id"]
    assert con.execute(
        "SELECT 1 FROM edge WHERE tenant_id=? AND entity_a=? AND entity_b=? "
        "AND relation='parent' AND status='active'",
        (eng.tenant_id, abdul, disha)).fetchone()
    assert con.execute(
        "SELECT 1 FROM fact WHERE tenant_id=? AND entity_id=? "
        "AND text='is a rubber farmer'",
        (eng.tenant_id, abdul)).fetchone()
