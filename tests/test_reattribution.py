"""Conversational wrong-person corrections — "that was another Sahal".

The L3 recovery layer made conversational: a correction that says the recent
statement was about a DIFFERENT person routes to split_fact, never to fact
supersession (facts MOVE, they don't die). Detection is tentative by design —
the safety is resolution-based fallthrough: a phrase like "she got another
award" captures a "name" that resolves to no person, so the normal correction
path runs untouched.
"""
import pytest

import relation_os.telegram_bot as tb
from fastapi.testclient import TestClient

from relation_os.config import Config
from relation_os.correct import RuleCorrector, LLMCorrector, detect_reattribution
from relation_os.intent import RuleIntentClassifier
from relation_os.server import create_app
from relation_os.telegram_bot import Bot
from tests.conftest import make_engine, tenant_headers


def _id(e, name):
    return e.con.execute(
        "SELECT id FROM entity WHERE canonical_name=? AND tenant_id=?",
        (name, e.tenant_id)).fetchone()[0]


def _ids(e, name):
    return [r[0] for r in e.con.execute(
        "SELECT id FROM entity WHERE canonical_name=? AND tenant_id=? ORDER BY id",
        (name, e.tenant_id))]


def _active_texts(e, pid):
    return {r[0] for r in e.con.execute(
        "SELECT text FROM fact WHERE entity_id=? AND tenant_id=? "
        "AND status='active'", (pid, e.tenant_id))}


# ------------------------------------------------------------ intent routing

def test_wrong_person_phrasings_classify_as_correction():
    c = RuleIntentClassifier()
    for s in ("that was another Sahal",
              "it was a different Sahal",
              "no, it was the other Sahal",
              "he is actually another Sahal",
              "that wasn't Sahal, it was Shahal",
              "it was Shahal, not Sahal",
              "I meant Shahal, not Sahal"):
        assert c.classify(s).kind == "correction", s
    # guards: mentions of "the other X" inside a plain statement stay notes
    assert c.classify("the other Sahal called me").kind == "note"
    assert c.classify("Arjun is not coming").kind == "note"
    assert c.classify("he wasn't at the party").kind == "note"


# --------------------------------------------------------------- detection

def test_detect_reattribution_shapes():
    d = detect_reattribution
    assert d("That was another Sahal") == {
        "wrong_name": "Sahal", "target_name": None, "other": False}
    assert d("it was a different Sahal Kumar")["wrong_name"] == "Sahal Kumar"
    assert d("no — the other Meenu")["other"] is True
    assert d("it was Shahal, not Sahal") == {
        "wrong_name": "Sahal", "target_name": "Shahal", "other": False}
    assert d("that wasn't Sahal, it was Shahal") == {
        "wrong_name": "Sahal", "target_name": "Shahal", "other": False}
    assert d("I meant Shahal, not Sahal")["target_name"] == "Shahal"
    # order pin: "another" wins over the wasn't/it-was shape
    assert d("it wasn't Sahal, it was another Sahal")["target_name"] is None
    # lowercase chat typing still detects; continuation stays out of the name
    assert d("that was another sahal")["wrong_name"] == "sahal"
    assert d("it was another sahal from the gym")["wrong_name"] == "sahal"
    assert d("she works at Zoho now") is None


# --------------------------------------------- end-to-end via RuleCorrector

def _sahal_with_two_notes():
    """photographer note first, trainer note second (most recent)."""
    e = make_engine()
    e.ingest("person: Sahal; int: photographer from Kochi")
    e.ingest("person: Sahal; wrk: trainer at the gym; loop: ask about diet")
    return e


def test_that_was_another_forks_a_namesake():
    e = _sahal_with_two_notes()
    r = RuleCorrector(e).apply("that was another Sahal")
    assert r.reattributed is not None and r.reattributed["namesake"] is True
    assert r.reattributed["moved_facts"] == 2         # fact + loop, same note
    assert not r.retracted_facts and not r.new_facts  # moved, not superseded
    old, new = _ids(e, "Sahal")
    assert _active_texts(e, old) == {"photographer from Kochi"}
    assert _active_texts(e, new) == {"trainer at the gym", "ask about diet"}
    # append-only: originals stale and linked, correction note kept (provenance)
    assert e.con.execute(
        "SELECT COUNT(*) FROM fact WHERE entity_id=? AND status='stale'",
        (old,)).fetchone()[0] == 2
    assert e.con.execute(
        "SELECT COUNT(*) FROM note WHERE raw_transcript=?",
        ("that was another Sahal",)).fetchone()[0] == 1
    # self-heal: the name is now ambiguous on purpose
    assert e.defer_or_ingest(
        "person: Sahal; evt: pinged me")["pending_reference"] is not None


def test_it_was_x_not_y_moves_to_the_existing_person():
    e = _sahal_with_two_notes()
    e.ingest("person: Shahal; wrk: works in IT")
    # make the misfiled note the most recent one about Sahal again
    e.ingest("person: Sahal; evt: met at the mall yesterday")
    r = RuleCorrector(e).apply("that wasn't Sahal, it was Shahal")
    m = r.reattributed
    assert m is not None and m["target_existed"] is True
    assert m["new_entity_id"] == _id(e, "Shahal") and m["namesake"] is False
    assert "met at the mall yesterday" in _active_texts(e, _id(e, "Shahal"))
    assert len(_ids(e, "Sahal")) == 1                 # no third person minted
    assert "met at the mall yesterday" not in _active_texts(e, _id(e, "Sahal"))


def test_it_was_x_not_y_creates_x_when_unknown():
    e = _sahal_with_two_notes()
    r = RuleCorrector(e).apply("it was Shahal, not Sahal")
    m = r.reattributed
    assert m is not None and m["target_existed"] is False
    assert m["name"] == "Shahal" and _ids(e, "Shahal")
    assert "trainer at the gym" in _active_texts(e, _id(e, "Shahal"))


def test_the_other_x_moves_to_the_existing_namesake():
    e = make_engine()
    e.ingest("person: Sahal; int: photographer from Kochi")
    r = e.defer_or_ingest("person: another Sahal; wrk: trainer at Cult")
    e.select_reference(r["pending_reference"].id, None)     # two Sahals now
    first, second = _ids(e, "Sahal")
    # latest facts sit on the trainer; "the other" = the photographer
    r = RuleCorrector(e).apply("no, it was the other Sahal")
    m = r.reattributed
    assert m is not None and m["new_entity_id"] == first
    assert "trainer at Cult" in _active_texts(e, first)
    assert _active_texts(e, second) == set()                # emptied, not deleted
    assert len(_ids(e, "Sahal")) == 2                       # nobody minted


def test_the_other_x_with_one_namesake_forks():
    """Live finding: models read "another X, not the photographer" as
    other=true. With one holder, "the other X" means a person the graph does
    not hold yet — hinting here loses the correction; forking honors it."""
    e = _sahal_with_two_notes()
    r = RuleCorrector(e).apply("it was the other Sahal")
    assert r.reattributed is not None
    assert r.reattributed["namesake"] is True
    assert len(_ids(e, "Sahal")) == 2


def test_the_other_x_with_three_namesakes_hints():
    e = _sahal_with_two_notes()
    for _ in range(2):                          # mint two more Sahals
        r = e.defer_or_ingest("person: another Sahal; evt: waved at me")
        e.select_reference(r["pending_reference"].id, None)
    r = RuleCorrector(e).apply("it was the other Sahal")
    assert r.reattributed is None and r.hint is not None
    assert "3 people" in r.hint
    assert len(_ids(e, "Sahal")) == 3                       # nothing happened


def test_ambiguous_named_target_hints_instead_of_guessing():
    e = _sahal_with_two_notes()
    # two people literally called Shahal
    e.ingest("person: Shahal; wrk: works in IT")
    r = e.defer_or_ingest("person: another Shahal; int: plays cricket")
    e.select_reference(r["pending_reference"].id, None)
    e.ingest("person: Sahal; evt: met at the mall")         # recent misfile
    r = RuleCorrector(e).apply("it was Shahal, not Sahal")
    assert r.reattributed is None and r.hint is not None
    assert "more than one" in r.hint


def test_unresolvable_name_falls_through_to_normal_correction():
    """'she got another award' must NEVER hijack anyone's facts — the captured
    'award' resolves to no person, so the ordinary supersession path runs."""
    e = make_engine()
    e.ingest("person: Meera; int: won the state award")
    r = RuleCorrector(e).apply(
        "actually, person: Meera; int: she got another award this year")
    assert r.reattributed is None and r.hint is None
    assert r.note_id is not None                            # normal path ran
    assert len(_ids(e, "Meera")) == 1


def test_same_name_not_same_name_reads_as_namesake():
    e = _sahal_with_two_notes()
    r = RuleCorrector(e).apply("it was Sahal, not Sahal")   # nonsense input
    assert r.reattributed is not None and r.reattributed["namesake"] is True


def test_it_was_me_never_moves_facts_onto_self():
    e = _sahal_with_two_notes()
    r = RuleCorrector(e).apply("it was me, not Sahal")
    assert r.reattributed is None                           # fell through
    self_facts = e.con.execute(
        "SELECT COUNT(*) FROM fact WHERE entity_id=? AND status='active'",
        (e.self_id,)).fetchone()[0]
    assert self_facts == 0


# ------------------------------------------------------ split_fact guards

def test_split_fact_target_validations():
    e = make_engine()
    e.ingest("person: Sahal; wrk: trainer; org: CultGym; "
             "edge: Sahal works_at CultGym")
    fid = e.con.execute("SELECT id FROM fact WHERE text='trainer'").fetchone()[0]
    with pytest.raises(ValueError):                # kind mismatch person->org
        e.split_fact(fid, target_id=_id(e, "CultGym"))
    with pytest.raises(ValueError):                # target == wrong
        e.split_fact(fid, target_id=_id(e, "Sahal"))
    with pytest.raises(ValueError):                # SELF is never a target
        e.split_fact(fid, target_id=e.self_id)
    with pytest.raises(ValueError):                # unknown target
        e.split_fact(fid, target_id=424242)


# ------------------------------------------------------------- LLM corrector

class _FakeLLM:
    def __init__(self, reply):
        self.reply = reply

    def complete(self, prompt, temperature=0.0, max_tokens=None, json_mode=False):
        return self.reply


def _llm_corrector(e, reply):
    from relation_os.answer import Synthesizer
    return LLMCorrector(e, _FakeLLM(reply), Synthesizer(e, _FakeLLM(reply)))


def test_llm_wrong_person_output_routes_to_split():
    e = _sahal_with_two_notes()
    c = _llm_corrector(
        e, '{"retract_fact_ids":[],"wrong_person":'
           '{"name":"Sahal","moved_to":null,"other":false}}')
    r = c.apply("hmm no, different guy entirely, also named Sahal")
    assert r.reattributed is not None and r.reattributed["namesake"] is True
    assert len(_ids(e, "Sahal")) == 2


def test_llm_garbage_still_caught_by_rule_patterns():
    """Model returns junk; the deterministic net must still move the facts."""
    e = _sahal_with_two_notes()
    c = _llm_corrector(e, "I am a teapot {not json")
    r = c.apply("that was another Sahal")
    assert r.reattributed is not None
    assert len(_ids(e, "Sahal")) == 2


def test_llm_value_correction_untouched_by_wrong_person_net():
    """wrong_person null + retract ids: the classic supersession still works."""
    e = make_engine()
    e.ingest("person: Meera; wrk: works at Voicetech")
    old = e.con.execute("SELECT id FROM fact WHERE text like '%Voicetech%'"
                        ).fetchone()[0]
    c = _llm_corrector(
        e, '{"retract_fact_ids":[%d],"wrong_person":null}' % old)
    r = c.apply("person: Meera; wrk: works at Voicestack")
    assert old in r.retracted_facts
    assert r.reattributed is None


# ------------------------------------------------------------- server + bot

def test_server_message_routes_wrong_person_correction(tmp_path):
    c = TestClient(create_app(Config(db_path=str(tmp_path / "t.db"))))
    h = tenant_headers()
    c.post("/v1/notes", json={"text": "person: Sahal; int: photographer"}, headers=h)
    c.post("/v1/notes", json={"text": "person: Sahal; wrk: trainer at Cult"},
           headers=h)
    r = c.post("/v1/message", json={"text": "that was another Sahal"},
               headers=h).json()
    assert r["intent"] == "correction"
    assert r["reattributed"]["moved_facts"] == 1
    assert r["reattributed"]["namesake"] is True
    assert r["retracted_facts"] == [] and r["facts"] == []
    # hint surface: "the other X" with one namesake... now there are two, so
    # exercise the ambiguous-target hint instead
    r = c.post("/v1/message", json={"text": "it was Sahal, not Sahal"},
               headers=h).json()
    assert r["reattributed"] is not None or r["hint"] is not None


def test_bot_renders_reattribution(monkeypatch):
    monkeypatch.setattr(tb, "_http", lambda m, u, p=None, headers=None: {
        "intent": "correction", "facts": [], "retracted_facts": [],
        "retracted_edges": [], "pending_retractions": [],
        "reattributed": {"new_entity_id": 9, "name": "Sahal",
                         "moved_facts": 2, "moved_edges": 1,
                         "target_existed": False, "namesake": True},
        "hint": None})
    out = Bot(Config()).handle(1, "that was another Sahal", user_id=1)
    assert "moved 2 fact(s)" in out and "a new 'Sahal'" in out
    assert "I'll ask which Sahal" in out

    monkeypatch.setattr(tb, "_http", lambda m, u, p=None, headers=None: {
        "intent": "correction", "facts": [], "retracted_facts": [],
        "retracted_edges": [], "pending_retractions": [],
        "reattributed": None,
        "hint": "I know 3 people called 'Sahal' — use /split."})
    out = Bot(Config()).handle(1, "it was the other Sahal", user_id=1)
    assert "3 people called" in out
