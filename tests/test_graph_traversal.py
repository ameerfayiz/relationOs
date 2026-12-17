"""Pins the typed entity graph (v2): kinds, relation normalization, the
reserved SELF node, BFS paths, and traversal context in synthesis. No network.

The two product scenarios these protect:
  "whom do I know from Zoho"   -> 2-hop org neighborhood
  "how do I connect with Modiji" -> SELF -> ... -> Modiji chain
"""
from relation_os import db
from relation_os.answer import Synthesizer
from relation_os.cli import render_path, slice_entity_id
from relation_os.db import SELF_ID
from relation_os.engine import Engine
from tests.conftest import make_engine
from relation_os.extract import RuleExtractor, normalize_relation


def eng():
    return make_engine()


def modiji_graph(e: Engine) -> None:
    """me -friend-> Aravind -member_of-> BJP; Aravind's father knows MLA
    Krishnan; Krishnan knows Modiji."""
    e.ingest("person: Aravind; org: MACE; org: BJP; wrk: bjp worker; "
             "edge: Aravind friend user; edge: Aravind studied_at MACE; "
             "edge: Aravind member_of BJP")
    e.ingest("person: Suresh; fam: father of Aravind; person: Krishnan; "
             "wrk: MLA; edge: Suresh parent Aravind; edge: Suresh knows Krishnan")
    e.ingest("person: Krishnan; person: Modiji; edge: Krishnan knows Modiji")


# ---- kinds ----
def test_org_and_person_never_cross_match():
    """A person named Zoho and the org Zoho are different entities: ER blocks
    within a kind, so they cannot merge or steal each other's mentions."""
    e = eng()
    e.ingest("person: Zoho; int: my neighbour's dog")
    e.ingest("org: Zoho; wrk: software company")
    rows = e.con.execute("SELECT canonical_name, kind FROM entity "
                         "WHERE kind != 'self' ORDER BY kind").fetchall()
    assert [(r["canonical_name"], r["kind"]) for r in rows] == [
        ("Zoho", "org"), ("Zoho", "person")]


def test_org_slice_carries_kind_tag():
    e = eng()
    e.ingest("org: Zoho; wrk: software company")
    pid = e.con.execute("SELECT id FROM entity WHERE kind='org'").fetchone()[0]
    assert f"P{pid} Zoho | k:org" in slice_entity_id(e, pid)


# ---- relation normalization ----
def test_relation_synonyms_collapse():
    assert normalize_relation("father") == "parent"
    assert normalize_relation("Works For") == "works_at"
    assert normalize_relation("married to") == "spouse"
    assert normalize_relation("CEO of") == "leads"
    # Phase 4.2 added business relations, so "mentor" is now a known synonym.
    assert normalize_relation("mentor") == "advises"
    assert normalize_relation("rival") == "rival"        # unknown kept raw


# ---- SELF node ----
def test_self_node_is_seeded_once_and_excluded_from_listings():
    e = eng()
    row = e.con.execute("SELECT * FROM entity WHERE id=?", (SELF_ID,)).fetchone()
    assert row["kind"] == "self"
    # 'user' as an edge endpoint resolves to SELF, creating no new node
    e.ingest("person: Rashid; fam: my flatmate; edge: Rashid flatmate user")
    edge = e.con.execute("SELECT * FROM edge").fetchone()
    assert edge["entity_b"] == SELF_ID
    assert e.con.execute("SELECT COUNT(*) FROM entity WHERE kind='self'"
                         ).fetchone()[0] == 1


# ---- BFS paths ----
def test_paths_finds_the_modiji_chain():
    e = eng()
    modiji_graph(e)
    modiji = e.con.execute(
        "SELECT id FROM entity WHERE canonical_name='Modiji'").fetchone()[0]
    ps = e.paths(SELF_ID, modiji)
    assert ps, "me -> Aravind -> Suresh -> Krishnan -> Modiji must be reachable"
    rendered = render_path(e.con, ps[0])
    assert rendered.startswith("PATH me")
    assert "Aravind" in rendered and "Krishnan" in rendered
    assert rendered.endswith("(Modiji)")
    assert len(ps[0]) == 4                       # exactly the 4-hop chain


def test_paths_returns_empty_when_unreachable():
    e = eng()
    e.ingest("person: Rashid; fam: my flatmate")     # a fact but no edges
    rid = e.con.execute("SELECT id FROM entity WHERE kind='person'").fetchone()[0]
    assert e.paths(SELF_ID, rid) == []
    assert e.paths(SELF_ID, SELF_ID) == []


def test_paths_are_shortest_first():
    """A direct edge must win over a longer chain to the same target."""
    e = eng()
    modiji_graph(e)
    e.ingest("person: Modiji; edge: Modiji knows user")   # now also direct
    modiji = e.con.execute(
        "SELECT id FROM entity WHERE canonical_name='Modiji'").fetchone()[0]
    ps = e.paths(SELF_ID, modiji)
    assert all(len(p) == 1 for p in ps), "only minimal-length paths returned"


# ---- org neighborhood ----
def test_edges_within_covers_two_hops_of_org():
    """'whom do I know from Zoho': person->org is hop 1; that person's
    family is hop 2 — both must be in the neighborhood."""
    e = eng()
    e.ingest("person: Arjun; int: fountain pens; person: Suresh; "
             "fam: father of Arjun; org: Zoho; "
             "edge: Suresh parent Arjun; edge: Suresh works_at Zoho")
    zoho = e.con.execute("SELECT id FROM entity WHERE kind='org'").fetchone()[0]
    rels = {r["relation"] for r in e.edges_within([zoho], depth=2)}
    assert rels == {"parent", "works_at"}


def test_answer_context_carries_paths_and_neighborhood():
    e = eng()
    modiji_graph(e)

    class FakeLLM:
        def complete(self, prompt, max_tokens=1000, temperature=0.2):
            return "x"

    s = Synthesizer(e, FakeLLM())
    people = s.detect_people("how do i connect with modiji")
    assert "Modiji" in [n for _, n in people]
    ctx = s.context("how do i connect with modiji", people)
    assert "PATH me" in ctx and "(Modiji)" in ctx        # the chain, verbatim
    assert "Krishnan" in ctx                              # 2-hop neighborhood

    # org question: Zoho-style — MACE's 2-hop neighborhood reaches Aravind
    people = s.detect_people("whom do i know from MACE")
    ctx = s.context("whom do i know from MACE", people)
    assert "studied_at" in ctx and "Aravind" in ctx


def test_answer_context_org_neighborhood_reaches_group_members():
    """person → group → org is 2 hops; a friend of that person is 3. Synthesis
    used to stop at depth 2 for a single named org — now NEIGHBORHOOD_DEPTH=4
    so both the team member and their neighbor land in the LLM context.
    RuleExtractor edge subjects are single-token, so the group is 'crmteam'."""
    e = eng()
    e.ingest("org: Voicestack; group: crmteam; "
             "edge: crmteam member_of Voicestack")
    e.ingest("person: Abhijith; group: crmteam; "
             "edge: Abhijith member_of crmteam")
    e.ingest("person: Abhijith; person: Priya; edge: Abhijith friend Priya")

    class FakeLLM:
        def complete(self, prompt, max_tokens=1000, temperature=0.2):
            return "x"

    s = Synthesizer(e, FakeLLM())
    people = s.detect_people("how many people work at Voicestack")
    assert "Voicestack" in [n for _, n in people]
    ctx = s.context("how many people work at Voicestack", people)
    assert "Abhijith" in ctx and "member_of" in ctx
    assert "Priya" in ctx                              # hop 3 via Abhijith


def test_answer_context_paths_between_two_named_people():
    """'How can Davis connect with Mathew' needs the BFS chain between them,
    not only SELF→each. Depth >4: colleague → spouse → knows → friend → knows."""
    e = eng()
    e.ingest("person: Davis; person: abhijith; edge: Davis colleague abhijith; "
             "edge: Davis colleague user")
    e.ingest("person: abhijith; person: Archana; edge: abhijith spouse Archana")
    e.ingest("person: Archana; person: Modiji; edge: Archana knows Modiji")
    e.ingest("person: Modiji; person: Trump; edge: Modiji friend Trump")
    e.ingest("person: Trump; person: Obama; edge: Trump knows Obama")
    e.ingest("person: Obama; person: Mathew; edge: Obama knows Mathew")

    class FakeLLM:
        def complete(self, prompt, max_tokens=1000, temperature=0.2):
            return "x"

    s = Synthesizer(e, FakeLLM())
    people = s.detect_people("How can davis connect with mathew")
    names = {n for _, n in people}
    assert {"Davis", "Mathew"} <= names
    ctx = s.context("How can davis connect with mathew", people)
    assert "PATH P" in ctx and "(Davis)" in ctx and "(Mathew)" in ctx
    # The authoritative corridor must be present — not inventable from scraps.
    for hop in ("abhijith", "Archana", "Modiji", "Trump", "Obama"):
        assert hop in ctx


# ---- traversal reads the nodes it visits, never the tenant's edge table ----
def _traced(e, fn):
    sql: list[str] = []
    e.con.set_trace_callback(sql.append)
    try:
        out = fn()
    finally:
        e.con.set_trace_callback(None)
    plans = [" | ".join(r[3] for r in e.con.execute("EXPLAIN QUERY PLAN " + s))
             for s in sql if "FROM edge" in s and s.lstrip().upper().startswith("SELECT")]
    return out, plans


def test_paths_and_neighborhoods_read_by_node_not_by_tenant():
    """Traversal used to load every active edge of the tenant into memory on
    each call — and a connection question makes one call per person plus one
    per pair. It now reads one BFS level at a time through the edge indexes:
    the same chains, at the cost of the nodes visited."""
    e = eng()
    modiji_graph(e)
    for i in range(30):                                   # far-away noise
        e.ingest(f"person: Noise{i}; person: Other{i}; edge: Noise{i} knows Other{i}")
    modi = e.con.execute("SELECT id FROM entity WHERE canonical_name='Modiji'"
                         ).fetchone()[0]
    paths, plans = _traced(e, lambda: e.paths(e.self_id, modi, max_depth=8))
    assert [n for _, _, n in paths[0]][-1] == modi and len(paths[0]) == 4
    assert plans and not any("edge_tenant" in p or "SCAN" in p for p in plans)
    rows, plans = _traced(e, lambda: e.edges_within([modi], depth=2))
    assert {r["relation"] for r in rows} == {"knows"}
    assert plans and not any("SCAN edge" in p for p in plans)
