"""Same-name identity: the four-layer fix, pinned.

The problem: "Sahal is a trainer now" against a graph holding photographer-
Sahal is undecidable from text — the distinguishing information often is not
in the note. So correctness is layered, and each layer has a pinning test:

  L1  explicit novelty ("another Sahal") never silently binds        (is_new)
  L2  a one-value-relation contradiction asks: update or namesake?  (conflict)
  L3  a wrong bind is repairable and never repeats                 (split_fact)
  L4  declared nicknames resolve without asking                        (alias)

Asks are spent ONLY where precision is high — a bare re-mention of a single
known name still binds silently (the anti-noise invariant this design keeps).
"""
import relation_os.telegram_bot as tb
from fastapi.testclient import TestClient

from relation_os.config import Config
from relation_os.extract import FUNCTIONAL_RELATIONS, RuleExtractor
from relation_os.server import create_app
from relation_os.telegram_bot import Bot, Reply
from tests.conftest import make_engine, tenant_headers


def _id(e, name):
    return e.con.execute(
        "SELECT id FROM entity WHERE canonical_name=? AND tenant_id=?",
        (name, e.tenant_id)).fetchone()[0]


def _ids(e, name):
    return [r[0] for r in e.con.execute(
        "SELECT id FROM entity WHERE canonical_name=? AND tenant_id=? ORDER BY id",
        (name, e.tenant_id))]


def _active_edges(e, rel=None):
    q = ("SELECT pa.canonical_name a, e.relation, pb.canonical_name b "
         "FROM edge e JOIN entity pa ON pa.id=e.entity_a "
         "JOIN entity pb ON pb.id=e.entity_b "
         "WHERE e.tenant_id=? AND e.status='active'")
    args = [e.tenant_id]
    if rel:
        q += " AND e.relation=?"
        args.append(rel)
    return [(r["a"], r["relation"], r["b"]) for r in e.con.execute(q, args)]


# ---------------------------------------------------------------- L1: is_new

def test_grammar_strips_novelty_prefix_and_flags_it():
    ext = RuleExtractor().extract("person: another Sahal; wrk: trainer", 0)
    assert ext.entities[0].mention == "Sahal"        # never part of the name
    assert ext.entities[0].is_new is True
    assert ext.facts[0].person == "Sahal"

    ext = RuleExtractor().extract("person: a different Sahal; wrk: x", 0)
    assert ext.entities[0].mention == "Sahal" and ext.entities[0].is_new

    ext = RuleExtractor().extract("person: Sahal; wrk: x", 0)
    assert ext.entities[0].is_new is False           # bare name: not new


def test_explicit_new_against_existing_namesake_parks_and_writes_nothing():
    e = make_engine()
    e.ingest("person: Sahal; int: photographer from Kochi")
    r = e.defer_or_ingest("person: another Sahal; wrk: my trainer at the gym")

    ref = r["pending_reference"]
    assert ref is not None and ref.suspected_new is True
    assert _id(e, "Sahal") in ref.candidate_ids      # the namesake is offered
    assert ref.allow_new is True
    n_facts = e.con.execute("SELECT COUNT(*) FROM fact WHERE tenant_id=?",
                            (e.tenant_id,)).fetchone()[0]
    assert n_facts == 1                              # photographer only — parked


def test_explicit_new_someone_else_creates_second_namesake_then_self_heals():
    e = make_engine()
    e.ingest("person: Sahal; int: photographer from Kochi")
    r = e.defer_or_ingest("person: another Sahal; wrk: my trainer at the gym")
    r = e.select_reference(r["pending_reference"].id, None)   # "someone else"

    assert r["pending_reference"] is None
    both = _ids(e, "Sahal")
    assert len(both) == 2                            # two distinct Sahals now
    texts = {row[0] for row in e.con.execute(
        "SELECT text FROM fact WHERE entity_id=? AND tenant_id=?",
        (both[1], e.tenant_id))}
    assert "my trainer at the gym" in texts
    # self-heal: a bare mention is now genuinely ambiguous — it must ask
    r = e.defer_or_ingest("person: Sahal; evt: called me")
    assert r["pending_reference"] is not None
    assert set(both) <= set(r["pending_reference"].candidate_ids)


def test_explicit_new_wrong_flag_recovers_with_one_tap():
    """Extractor over-fired `new`: tapping the existing candidate binds — no
    duplicate is created."""
    e = make_engine()
    e.ingest("person: Sahal; int: photographer")
    r = e.defer_or_ingest("person: another Sahal; evt: called me")
    r = e.select_reference(r["pending_reference"].id, _id(e, "Sahal"))
    assert r["pending_reference"] is None
    assert len(_ids(e, "Sahal")) == 1                # still one person


def test_explicit_new_with_no_namesake_creates_silently():
    """Nobody shares the name: asking would be pure noise."""
    e = make_engine()
    r = e.defer_or_ingest("person: another Ravi; wrk: new client")
    assert r["pending_reference"] is None
    assert len(_ids(e, "Ravi")) == 1


# ------------------------------------------------------- L2: conflict guard

def test_functional_conflict_parks_instead_of_dual_active_edges():
    """The demonstrated bug: a second works_at silently coexisted with the
    first. Now the identity question is asked BEFORE anything is written."""
    e = make_engine()
    e.ingest("person: Sahal; org: StudioKochi; wrk: photographer; "
             "edge: Sahal works_at StudioKochi")
    r = e.defer_or_ingest("person: Sahal; org: CultGym; "
                          "edge: Sahal works_at CultGym")
    ref = r["pending_reference"]
    assert ref is not None and ref.reference == "Sahal"
    assert ref.conflict is not None
    assert ref.conflict["relation"] == "works_at"
    assert ref.conflict["existing_id"] == _id(e, "StudioKochi")
    assert _active_edges(e, "works_at") == [("Sahal", "works_at", "StudioKochi")]


def test_conflict_same_person_answer_supersedes_the_old_edge():
    e = make_engine()
    e.ingest("person: Sahal; org: StudioKochi; edge: Sahal works_at StudioKochi")
    r = e.defer_or_ingest("person: Sahal; org: CultGym; "
                          "edge: Sahal works_at CultGym")
    r = e.select_reference(r["pending_reference"].id, _id(e, "Sahal"))
    assert r["pending_reference"] is None
    assert _active_edges(e, "works_at") == [("Sahal", "works_at", "CultGym")]
    stale = e.con.execute(
        "SELECT COUNT(*) FROM edge WHERE tenant_id=? AND status='stale' "
        "AND relation='works_at'", (e.tenant_id,)).fetchone()[0]
    assert stale == 1                # retracted, never DELETEd (invariant 1)


def test_conflict_different_person_answer_forks_and_keeps_old_job():
    e = make_engine()
    e.ingest("person: Sahal; org: StudioKochi; edge: Sahal works_at StudioKochi")
    r = e.defer_or_ingest("person: Sahal; org: CultGym; "
                          "edge: Sahal works_at CultGym")
    r = e.select_reference(r["pending_reference"].id, None)   # different Sahal
    assert r["pending_reference"] is None
    assert len(_ids(e, "Sahal")) == 2
    assert set(_active_edges(e, "works_at")) == {
        ("Sahal", "works_at", "StudioKochi"),      # photographer keeps his job
        ("Sahal", "works_at", "CultGym")}          # the namesake has his own


def test_self_spouse_conflict_offers_recorded_spouse_as_candidate():
    """'my wife is Disha' when the recorded spouse is Meghana: SELF is never
    questioned, so the ask lands on the mention — with the recorded spouse in
    the slate, because the mention may be her nickname. Choosing her binds AND
    teaches the alias in one tap.

    (Names are deliberately dissimilar: a near-name like Disha/Dishana gets
    auto-merged by ER long before the conflict guard could matter.)"""
    e = make_engine()
    e.ingest("person: Meghana; edge: user spouse Meghana")
    e.ingest("person: Disha; wrk: works at Zoho")     # an unrelated Disha
    r = e.defer_or_ingest("person: Disha; edge: user spouse Disha")
    ref = r["pending_reference"]
    assert ref is not None
    assert ref.conflict is not None and ref.conflict["relation"] == "spouse"
    assert _id(e, "Meghana") in ref.candidate_ids
    assert _id(e, "Disha") in ref.candidate_ids
    # choose the recorded spouse: mention binds to her and becomes her alias
    e.select_reference(ref.id, _id(e, "Meghana"))
    aliases = {r[0] for r in e.con.execute(
        "SELECT name FROM alias WHERE entity_id=? AND tenant_id=?",
        (_id(e, "Meghana"), e.tenant_id))}
    assert "Disha" in aliases
    # and the marriage stayed intact — no supersession fired
    assert len(_active_edges(e, "spouse")) == 1


def test_restating_the_same_employer_asks_nothing():
    e = make_engine()
    e.ingest("person: Sahal; org: StudioKochi; edge: Sahal works_at StudioKochi")
    r = e.defer_or_ingest("person: Sahal; org: StudioKochi; "
                          "edge: Sahal works_at StudioKochi")
    assert r["pending_reference"] is None            # no news, no question


def test_non_functional_relations_never_conflict():
    """A person has many friends: multi-valued relations must not ask."""
    assert "friend" not in FUNCTIONAL_RELATIONS
    e = make_engine()
    e.ingest("person: Sahal; person: Ravi; edge: Sahal friend Ravi")
    r = e.defer_or_ingest("person: Sahal; person: Meera; "
                          "edge: Sahal friend Meera")
    assert r["pending_reference"] is None
    assert len(_active_edges(e, "friend")) == 2


def test_user_confirmed_binding_is_not_reasked_on_reanalysis():
    """The select flow re-analyzes; a conflict on a binding the user just
    settled must not loop the same question."""
    e = make_engine()
    e.ingest("person: Sahal; org: StudioKochi; edge: Sahal works_at StudioKochi")
    r = e.defer_or_ingest("person: Sahal; org: CultGym; "
                          "edge: Sahal works_at CultGym")
    r = e.select_reference(r["pending_reference"].id, _id(e, "Sahal"))
    assert r["pending_reference"] is None            # ingested, not re-parked


def test_direct_ingest_supersedes_functional_edge_from_earlier_note():
    """The CLI path has no ask phase: a one-value re-assertion updates the
    slot structurally, exactly as correct.py treats corrections."""
    e = make_engine()
    e.ingest("person: Sahal; org: StudioKochi; edge: Sahal works_at StudioKochi")
    e.ingest("person: Sahal; org: CultGym; edge: Sahal works_at CultGym")
    assert _active_edges(e, "works_at") == [("Sahal", "works_at", "CultGym")]


def test_reasserting_a_retracted_edge_revives_it():
    """'Moved back to StudioKochi': UNIQUE(entity_a,entity_b,relation) holds
    the stale row, so re-assertion flips it active instead of vanishing."""
    e = make_engine()
    e.ingest("person: Sahal; org: StudioKochi; edge: Sahal works_at StudioKochi")
    e.ingest("person: Sahal; org: CultGym; edge: Sahal works_at CultGym")
    e.ingest("person: Sahal; edge: Sahal works_at StudioKochi")
    assert _active_edges(e, "works_at") == [("Sahal", "works_at", "StudioKochi")]


def test_one_note_asserting_two_targets_keeps_both():
    """One utterance cannot both assert and retract: contradictory input in a
    single note is stored verbatim (and the ambiguity ask handles it later)."""
    from relation_os.extract import EdgeOut, EntityOut, Extraction
    e = make_engine()
    e.ingest("seed", extraction=Extraction(
        entities=[EntityOut("A"), EntityOut("X"), EntityOut("Y")],
        edges=[EdgeOut("A", "works_at", "X"), EdgeOut("A", "works_at", "Y")]))
    assert len(_active_edges(e, "works_at")) == 2


# ------------------------------------------------------------ L3: split_fact

def test_split_fact_forks_the_misfiled_note_and_self_heals():
    e = make_engine()
    e.ingest("person: Sahal; int: photographer from Kochi")
    # the wrong bind: this note was about a DIFFERENT Sahal
    e.ingest("person: Sahal; wrk: trainer at the gym; loop: ask about diet plan")
    wrong_fact = e.con.execute(
        "SELECT id FROM fact WHERE text='trainer at the gym'").fetchone()[0]

    r = e.split_fact(wrong_fact)
    assert r["moved_facts"] == 2                     # fact + loop, same note
    both = _ids(e, "Sahal")
    assert len(both) == 2 and r["new_entity_id"] == both[1]

    # the photographer keeps only his own fact
    old_texts = {x[0] for x in e.con.execute(
        "SELECT text FROM fact WHERE entity_id=? AND tenant_id=? "
        "AND status='active'", (both[0], e.tenant_id))}
    assert old_texts == {"photographer from Kochi"}
    # the namesake carries the note's facts, live
    new_texts = {x[0] for x in e.con.execute(
        "SELECT text FROM fact WHERE entity_id=? AND tenant_id=? "
        "AND status='active'", (both[1], e.tenant_id))}
    assert new_texts == {"trainer at the gym", "ask about diet plan"}
    # history is auditable, not rewritten: originals are stale + linked
    stale = e.con.execute(
        "SELECT COUNT(*) FROM fact WHERE entity_id=? AND status='stale'",
        (both[0],)).fetchone()[0]
    assert stale == 2
    linked = e.con.execute(
        "SELECT COUNT(*) FROM fact WHERE entity_id=? AND "
        "supersedes_fact_id IS NOT NULL", (both[1],)).fetchone()[0]
    assert linked == 2
    # vectors transferred: the new facts are retrievable
    assert any("trainer" in row["text"] for row in e.ask("trainer gym"))
    # self-heal: bare mention now parks
    assert e.defer_or_ingest(
        "person: Sahal; evt: called")["pending_reference"] is not None


def test_split_fact_moves_edges_and_leaves_other_people_alone():
    e = make_engine()
    e.ingest("person: Sahal; int: photographer")
    # org: before person: — the grammar's subject is the LAST entity clause,
    # so 'trainer' must follow 'person: Sahal' to attach to him.
    e.ingest("org: CultGym; person: Sahal; wrk: trainer; "
             "edge: Sahal works_at CultGym")
    fid = e.con.execute("SELECT id FROM fact WHERE text='trainer'").fetchone()[0]
    e.split_fact(fid)
    # the works_at edge followed the fork; photographer has no employer
    assert _active_edges(e, "works_at") == [("Sahal", "works_at", "CultGym")]
    a_id = e.con.execute(
        "SELECT entity_a FROM edge WHERE relation='works_at' AND status='active'"
    ).fetchone()[0]
    assert a_id == _ids(e, "Sahal")[1]               # the new namesake


def test_split_fact_refuses_self_and_unknown():
    import pytest
    e = make_engine()
    e.ingest("fam: my name is TestUser")              # a SELF fact
    self_fact = e.con.execute(
        "SELECT id FROM fact WHERE entity_id=?", (e.self_id,)).fetchone()
    if self_fact:                                     # grammar may skip; guard
        with pytest.raises(ValueError):
            e.split_fact(self_fact[0])
    with pytest.raises(ValueError):
        e.split_fact(999999)


# ----------------------------------------------------------------- L4: alias

def test_declared_alias_in_note_resolves_both_names_silently():
    """'my wife is Dishana, I call her Disha' — the grammar's alias token is
    the deterministic mirror of the LLM's aliases field."""
    e = make_engine()
    e.ingest("person: Dishana; alias: Disha; edge: user spouse Dishana")
    e.ingest("person: Disha; fam: booked the caterer")   # nickname, silently
    assert len(_ids(e, "Dishana")) == 1
    assert not _ids(e, "Disha")                       # no second person minted
    texts = {x[0] for x in e.con.execute(
        "SELECT text FROM fact WHERE entity_id=?", (_id(e, "Dishana"),))}
    assert "booked the caterer" in texts


def test_explicit_alias_command_and_ambiguity():
    import pytest
    e = make_engine()
    e.ingest("person: Dishana; wrk: doctor")
    r = e.add_alias_explicit("Dishana", "Dishu")
    assert r["added"] is True
    r2 = e.defer_or_ingest("person: Dishu; fam: called")
    assert r2["pending_reference"] is None
    assert not _ids(e, "Dishu")                       # bound, not created

    # ambiguous base: never guess — hand back the slate
    e.ingest("person: Meenu; wrk: nurse")
    e2 = e.defer_or_ingest("person: another Meenu; wrk: teacher")
    e.select_reference(e2["pending_reference"].id, None)
    r3 = e.add_alias_explicit("Meenu", "Meems")
    assert r3["added"] is False and len(r3["candidates"]) == 2
    # by-id targeting resolves it
    r4 = e.add_alias_explicit(f"#{r3['candidates'][0]['id']}", "Meems")
    assert r4["added"] is True

    with pytest.raises(ValueError):
        e.add_alias_explicit("Nobody", "Nick")
    with pytest.raises(ValueError):
        e.add_alias_explicit("Dishana", "me")          # reserved for SELF


# -------------------------------------------------- LLM extractor contract

def test_llm_extractor_parses_new_and_nickname_aliases(monkeypatch):
    """The production extractor's side of L1/L4: `new` -> is_new, `aliases`
    -> Extraction.aliases. A missing `new` key (older outputs, other models)
    must default to False — never a behavior change."""
    from relation_os.llm_extract import LLMExtractor
    monkeypatch.setattr(LLMExtractor, "_call", lambda self, p: (
        '{"entities":[{"mention":"Sahal","kind":"person","aliases":[],"new":true},'
        '{"mention":"Dishana","kind":"person","aliases":["Disha"]}],'
        '"facts":[],"open_loops":[],"edges":[],"contacts":[],"gifts":[]}'))
    ext = LLMExtractor(provider="groq", api_key="k").extract("x", 0)
    by_name = {e.mention: e for e in ext.entities}
    assert by_name["Sahal"].is_new is True
    assert by_name["Dishana"].is_new is False          # absent key -> False
    assert ext.aliases["Dishana"] == ["Disha"]


def test_llm_prompt_teaches_new_and_alias_rules():
    """Changing PROMPT requires keeping parsing in lockstep (CLAUDE.md); these
    anchors keep the instructions from silently disappearing in an edit."""
    from relation_os.llm_extract import PROMPT
    assert '"new":false' in PROMPT
    assert "another" in PROMPT.lower()
    assert "I call her Disha" in PROMPT


# ------------------------------------------------------------- server + bot

def test_server_carries_ask_context_and_split_and_alias(tmp_path):
    c = TestClient(create_app(Config(db_path=str(tmp_path / "t.db"))))
    h = tenant_headers()
    c.post("/v1/notes", json={"text": "person: Sahal; wrk: photographer; "
                                   "org: StudioKochi; "
                                   "edge: Sahal works_at StudioKochi"}, headers=h)
    r = c.post("/v1/notes", json={"text": "person: Sahal; org: CultGym; "
                                       "edge: Sahal works_at CultGym"},
               headers=h).json()
    ref = r["pending_references"][0]
    assert ref["conflict"]["relation"] == "works_at"
    assert ref["conflict"]["existing"]["name"] == "StudioKochi"
    assert ref["conflict"]["claimed"] == "CultGym"
    assert ref["suspected_new"] is False

    r = c.post("/v1/notes", json={"text": "person: another Sahal; wrk: barber"},
               headers=h).json()
    ref = r["pending_references"][0]
    assert ref["suspected_new"] is True and ref["conflict"] is None

    # alias round-trip
    r = c.post("/v1/alias", json={"name": "Sahal", "alias": "Sahalu"}, headers=h)
    assert r.status_code == 200 and r.json()["added"] is True
    r = c.post("/v1/alias", json={"name": "Nobody", "alias": "X"}, headers=h)
    assert r.status_code == 422

    # split round-trip: 404 on junk, 200 on a real fact
    assert c.post("/v1/split/999999", headers=h).status_code == 404
    fid = c.get("/v1/facts", headers=h).json()["facts"][0]["fact_id"]
    r = c.post(f"/v1/split/{fid}", headers=h)
    assert r.status_code == 200 and r.json()["new_entity_id"]


def test_bot_phrases_conflict_and_suspected_new(monkeypatch):
    monkeypatch.setattr(tb, "_http", lambda m, u, p=None, headers=None: {
        "intent": "note", "facts": [], "pending_confirms": [],
        "pending_references": [{
            "id": 5, "reference": "Sahal", "kind": "person", "allow_new": True,
            "suspected_new": False,
            "conflict": {"relation": "works_at",
                         "existing": {"id": 2, "name": "StudioKochi",
                                      "kind": "org", "hint": None},
                         "claimed": "CultGym"},
            "candidates": [{"id": 1, "name": "Sahal", "kind": "person",
                            "hint": "photographer"}],
        }]})
    reply = Bot(Config()).handle(1, "Sahal works at CultGym now", user_id=1)
    assert isinstance(reply, Reply)
    assert "works at on record is StudioKochi" in reply.text
    assert "this note says CultGym" in reply.text
    assert reply.buttons[0][0]["callback_data"] == "r:5:1"

    monkeypatch.setattr(tb, "_http", lambda m, u, p=None, headers=None: {
        "intent": "note", "facts": [], "pending_confirms": [],
        "pending_references": [{
            "id": 6, "reference": "Sahal", "kind": "person", "allow_new": True,
            "suspected_new": True, "conflict": None,
            "candidates": [{"id": 1, "name": "Sahal", "kind": "person",
                            "hint": "photographer"}],
        }]})
    reply = Bot(Config()).handle(1, "met another Sahal", user_id=1)
    assert "Sounds like a different Sahal" in reply.text


def test_bot_split_and_alias_commands(monkeypatch):
    calls = []

    def fake_http(method, url, payload=None, headers=None):
        calls.append((url, payload))
        if url.endswith("/split/7"):
            return {"new_entity_id": 9, "name": "Sahal",
                    "moved_facts": 2, "moved_edges": 1}
        if url.endswith("/alias"):
            return {"added": True, "alias": "Disha",
                    "entity": {"id": 3, "name": "Dishana", "kind": "person",
                               "hint": "your spouse"}}
        return {}

    monkeypatch.setattr(tb, "_http", fake_http)
    bot = Bot(Config())
    out = bot.handle(1, "/split 7", user_id=1)
    assert "moved 2 fact(s)" in out and "new 'Sahal'" in out
    out = bot.handle(1, "/alias Dishana = Disha", user_id=1)
    assert "'Disha' now also means" in out
    assert ("http://127.0.0.1:8321/v1/alias",
            {"name": "Dishana", "alias": "Disha"}) in calls
    # malformed: usage help, no HTTP call
    n = len(calls)
    out = bot.handle(1, "/alias Dishana Disha", user_id=1)
    assert "usage" in out and len(calls) == n


# -------------------------------- L2: nested values are not a contradiction

def _place_chain(e):
    e.ingest("person: Arjun; place: Kakkanad; place: Kochi; "
             "edge: Arjun located_in Kakkanad; edge: Kakkanad located_in Kochi")


def test_a_coarser_place_restates_never_asks_or_retracts():
    """"Arjun lives in Kakkanad, Kochi" then "Arjun is in Kochi": the same
    answer at another grain — no "moved, or a different Arjun?" ask."""
    e = make_engine()
    _place_chain(e)
    r = e.defer_or_ingest("person: Arjun; place: Kochi; edge: Arjun located_in Kochi")
    assert r["pending_reference"] is None
    assert ("Arjun", "located_in", "Kakkanad") in _active_edges(e, "located_in")


def test_a_finer_place_refines_never_asks():
    e = make_engine()
    e.ingest("person: Arjun; place: Kochi; edge: Arjun located_in Kochi")
    e.ingest("place: Kakkanad; place: Kochi; edge: Kakkanad located_in Kochi")
    r = e.defer_or_ingest("person: Arjun; place: Kakkanad; "
                          "edge: Arjun located_in Kakkanad")
    assert r["pending_reference"] is None
    assert {("Arjun", "located_in", "Kochi"), ("Arjun", "located_in", "Kakkanad")
            } <= set(_active_edges(e, "located_in"))


def test_a_place_outside_the_chain_is_still_a_move():
    e = make_engine()
    _place_chain(e)
    r = e.defer_or_ingest("person: Arjun; place: Bangalore; "
                          "edge: Arjun located_in Bangalore")
    ref = r["pending_reference"]
    assert ref is not None and ref.conflict["relation"] == "located_in"
    e.select_reference(ref.id, _id(e, "Arjun"))
    assert [x for x in _active_edges(e, "located_in") if x[0] == "Arjun"] == [
        ("Arjun", "located_in", "Bangalore")]


def test_only_nested_relations_nest():
    """works_at does not nest: an employer's parent org is still a job change
    (and nothing in the graph says otherwise)."""
    from relation_os.extract import NESTED_RELATIONS
    assert NESTED_RELATIONS == {"located_in", "hometown"} <= FUNCTIONAL_RELATIONS
    e = make_engine()
    e.ingest("person: Sahal; org: StudioKochi; org: Lens; "
             "edge: Sahal works_at StudioKochi; edge: StudioKochi located_in Lens")
    r = e.defer_or_ingest("person: Sahal; org: Lens; edge: Sahal works_at Lens")
    assert r["pending_reference"] is not None


def test_containment_read_is_an_index_seek():
    """The chain walk must not scan the tenant's edges (edge_tenant)."""
    e = make_engine()
    _place_chain(e)
    plan = " ".join(r[-1] for r in e.con.execute(
        "EXPLAIN QUERY PLAN SELECT entity_b FROM edge WHERE +tenant_id=? "
        "AND entity_a IN (?) AND relation='located_in' AND +status='active'",
        (e.tenant_id, 1)))
    assert "edge_tenant" not in plan and "USING" in plan
    assert e._within(_id(e, "Kakkanad")) == {_id(e, "Kochi")}
    assert e._within(_id(e, "Arjun")) == {_id(e, "Kakkanad"), _id(e, "Kochi")}
