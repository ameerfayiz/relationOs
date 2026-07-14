"""Contextual references must be selected before they reach append-only storage."""
from __future__ import annotations

import pytest

from secondbrain import db, er
from secondbrain.engine import Engine
from secondbrain.extract import (EdgeOut, EntityOut, Extraction, FactOut,
                                 ROLE_RELATION, RELATIONS, role_relation,
                                 role_walk)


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


def _seed(con):
    """Two Dishas, each with a distinct father; only one is selected."""
    d1 = er.create_person(con, "Disha")
    d2 = er.create_person(con, "Disha")
    abdul = er.create_person(con, "Abdul Gafoor")
    other = er.create_person(con, "Raman")
    note = con.execute(
        "INSERT INTO note(raw_transcript, created_at) VALUES(?,?)", ("seed", 0)).lastrowid
    con.execute(
        "INSERT INTO edge(person_a,person_b,relation,source_note_id,created_at) "
        "VALUES(?,?,?,?,?)", (abdul, d1, "parent", note, 0))
    con.execute(
        "INSERT INTO edge(person_a,person_b,relation,source_note_id,created_at) "
        "VALUES(?,?,?,?,?)", (other, d2, "parent", note, 0))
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
    con = db.connect(":memory:")
    d1, d2, abdul = _seed(con)
    eng = Engine(con, FamilyExtractor())

    held = eng.defer_or_ingest(
        "Disha's father has a younger brother Sameer who is a pharmacist")
    pending = held["pending_reference"]
    assert pending and pending.reference == "Disha"
    assert pending.candidate_ids == [d1, d2]
    assert con.execute("SELECT COUNT(*) FROM fact").fetchone()[0] == 0

    saved = eng.select_reference(pending.id, d1)
    assert saved["pending_reference"] is None
    assert con.execute("SELECT COUNT(*) FROM person WHERE canonical_name=?",
                       ("Disha's father",)).fetchone()[0] == 0
    sameer = con.execute(
        "SELECT id FROM person WHERE canonical_name='Sameer'").fetchone()[0]
    edge = con.execute(
        "SELECT person_a, person_b, relation FROM edge "
        "WHERE person_a=? AND relation='sibling'", (sameer,)).fetchone()
    assert edge["person_b"] == abdul


@pytest.mark.parametrize("role_phrase", [
    "Disha's dad", "Disha's daddy", "Disha's father", "Disha's parent",
])
def test_informal_parent_role_phrases_resolve(role_phrase):
    """The live bug: 'Disha's dad' was not in ROLE_RELATION and became a person."""
    con = db.connect(":memory:")
    d1, _, abdul = _seed(con)
    eng = Engine(con, FamilyExtractor(role_endpoint=role_phrase))
    held = eng.defer_or_ingest(f"{role_phrase} has a younger brother Sameer")
    pending = held["pending_reference"]
    assert pending.reference == "Disha"
    saved = eng.select_reference(pending.id, d1)
    assert saved["pending_reference"] is None
    assert con.execute(
        "SELECT COUNT(*) FROM person WHERE lower(canonical_name)=lower(?)",
        (role_phrase,)).fetchone()[0] == 0
    sameer = con.execute(
        "SELECT id FROM person WHERE canonical_name='Sameer'").fetchone()[0]
    assert con.execute(
        "SELECT person_b FROM edge WHERE person_a=? AND relation='sibling'",
        (sameer,)).fetchone()[0] == abdul


def test_reference_choice_rejects_a_candidate_not_presented():
    con = db.connect(":memory:")
    _, _, abdul = _seed(con)
    eng = Engine(con, FamilyExtractor())
    held = eng.defer_or_ingest("Disha's father has a younger brother Sameer")

    with pytest.raises(ValueError, match="not offered"):
        eng.select_reference(held["pending_reference"].id, abdul)
