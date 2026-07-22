"""A kinship role phrase for a not-yet-named person ("Arjun's daughter") must
become an anonymous person joined to the base by the right edge — never a
literal 'Arjun's daughter' entity.

The live bug (Telegram screenshot): "Met Arjun, his daughter is at med school"
minted an entity literally named "Arjun's daughter". Its alias carried the token
'arjun', so the next note's bare "Arjun" blocked into TWO candidates ("Which
Arjun did you mean?"), and synthesis read the descriptor as a proper name and
called a later "Arjun's daughter is Nisha" a *granddaughter*. The daughter must
instead be one anonymous node, reachable via the parent edge and renamed in
place when she is finally named.
"""
from __future__ import annotations

from relation_os.extract import EdgeOut, EntityOut, Extraction, FactOut
from tests.conftest import make_engine


class QueueExtractor:
    """Deterministic stand-in for the LLM: returns pre-set extractions in order,
    mirroring the exact shape the model emitted in the screenshot."""

    def __init__(self, *extractions: Extraction):
        self._queue = iter(extractions)

    def extract(self, transcript, note_ts):
        return next(self._queue)


# "Met Arjun, working in Zoho, his daughter is at med school" — the daughter has
# no name, so the model names the edge/fact subject after the role, exactly as it
# did live (per the prompt's "possessive family statements MUST emit an edge").
_NOTE1 = Extraction(
    entities=[EntityOut("Arjun"), EntityOut("Zoho", "org")],
    facts=[
        FactOut("Arjun", "works at Zoho", "wrk"),
        FactOut("Arjun's daughter", "is at med school", "hea"),
    ],
    edges=[
        EdgeOut("Arjun", "works_at", "Zoho"),
        EdgeOut("Arjun", "parent", "Arjun's daughter"),
    ],
)

# "Arjun's daughter is Nisha" — names the existing role holder.
_NOTE2 = Extraction(
    entities=[EntityOut("Arjun's daughter")],
    aliases={"Arjun's daughter": ["Nisha"]},
)


def _one(con, sql, *params):
    row = con.execute(sql, params).fetchone()
    return row[0] if row else None


def _ids(eng):
    con, tid = eng.con, eng.tenant_id
    arjun = _one(con, "SELECT id FROM entity WHERE tenant_id=? AND canonical_name=?",
                 tid, "Arjun")
    children = [r["id"] for r in con.execute(
        "SELECT entity_b AS id FROM edge WHERE tenant_id=? AND entity_a=? "
        "AND relation='parent' AND status='active'", (tid, arjun))]
    return arjun, children


def test_unnamed_role_phrase_creates_anonymous_person_not_literal_node():
    eng = make_engine(extractor=QueueExtractor(_NOTE1))
    con, tid = eng.con, eng.tenant_id

    held = eng.defer_or_ingest("Met Arjun, working in Zoho, "
                               "his daughter is at med school")
    assert held["pending_reference"] is None      # nothing to ask; note ingests

    arjun, children = _ids(eng)
    assert arjun is not None
    assert len(children) == 1                      # exactly one daughter node
    daughter = children[0]
    assert daughter != arjun

    # The med-school fact lands on the daughter, not on Arjun or a stray node.
    assert _one(con, "SELECT entity_id FROM fact WHERE tenant_id=? AND text=?",
                tid, "is at med school") == daughter

    # The crux: the descriptor is NEVER a blocking alias. A literal node would
    # have registered "Arjun's daughter", whose token 'arjun' then makes every
    # later "Arjun" ambiguous ("Which Arjun did you mean?").
    assert _one(con, "SELECT COUNT(*) FROM alias WHERE tenant_id=? "
                "AND lower(name)=lower(?)", tid, "Arjun's daughter") == 0
    assert _one(con, "SELECT COUNT(*) FROM alias_token WHERE tenant_id=? "
                "AND entity_id=? AND token=?", tid, daughter, "arjun") == 0


def test_naming_the_role_holder_renames_her_in_place():
    eng = make_engine(extractor=QueueExtractor(_NOTE1, _NOTE2))
    con, tid = eng.con, eng.tenant_id

    eng.defer_or_ingest("Met Arjun, working in Zoho, his daughter is at med school")
    arjun, children_before = _ids(eng)
    daughter = children_before[0]

    held = eng.defer_or_ingest("Arjun's daughter is Nisha")
    assert held["pending_reference"] is None      # resolves to her, no ask

    # Same node, now named Nisha — not a new granddaughter.
    arjun_after, children_after = _ids(eng)
    assert children_after == [daughter]           # still exactly one child, same id
    assert _one(con, "SELECT canonical_name FROM entity WHERE id=?", daughter) == "Nisha"
    assert _one(con, "SELECT COUNT(*) FROM alias WHERE tenant_id=? AND entity_id=? "
                "AND lower(name)=lower(?)", tid, daughter, "Nisha") == 1

    # The descriptor is gone from the graph, and no two-hop parent chain (the
    # "granddaughter" the live bug invented) exists.
    assert _one(con, "SELECT COUNT(*) FROM entity WHERE tenant_id=? "
                "AND lower(canonical_name)=lower(?)", tid, "Arjun's daughter") == 0
    assert _one(con, "SELECT COUNT(*) FROM edge WHERE tenant_id=? AND entity_a=? "
                "AND relation='parent' AND status='active'", tid, daughter) == 0
