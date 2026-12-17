"""The note-taker's own card: the computed profile (Engine.profile, always on)
and the opt-in grounded summary (answer.ProfileWriter, `profile.summary`).

What is pinned:
  * "me" on a read path is the reserved SELF node, never scored (invariant 10);
  * the profile is computed from the graph alone — self facts that are not
    loops, touches or retired; SELF's live edges; a 90-day contact pattern;
    who is slipping — each part bounded and read through an index;
  * a summary sentence survives only if it cites a source the prompt listed,
    is phrased outside the lock, saved only if the profile did not move
    meanwhile, re-phrased at most weekly, and a provider failure costs the
    card nothing;
  * the summary is a tenant-scoped cache: wiped with the graph, not exported.
"""
from __future__ import annotations

import datetime as dt
import json
import time

import pytest
from fastapi.testclient import TestClient

from relation_os import config as cfg_mod
from relation_os import db
from relation_os.answer import (PROFILE_MAX_SENTENCES, PROFILE_REFRESH_DAYS,
                                ProfileWriter)
from relation_os.config import BriefingConfig, Config, ServerConfig
from relation_os.engine import (PROFILE_ABOUT_CAP, PROFILE_DAYS,
                                PROFILE_EDGES_CAP, PROFILE_TOP)
from relation_os.server import create_app
from tests.conftest import make_engine, v1_database

H = {"X-User-Id": "telegram:7"}


def _day(delta: int = 0) -> str:
    return (dt.date.today() + dt.timedelta(days=delta)).isoformat()


def _ids(e, name):
    return e.con.execute("SELECT id FROM entity WHERE tenant_id=? AND "
                         "canonical_name=?", (e.tenant_id, name)).fetchone()[0]


# ------------------------------------------------------------- "me" lookups

@pytest.mark.parametrize("mention", ["me", "Me", "myself"])
def test_a_self_mention_on_a_read_path_is_the_reserved_node(mention):
    e = make_engine()
    e.ingest("person: Meena; int: chess")      # nobody else can be "me"
    assert e.resolve_lookup(mention) == (e.BIND, e.self_id, [e.self_id])


def test_only_your_own_card_carries_a_profile():
    e = make_engine()
    e.ingest("person: Arjun; int: chess")
    assert "profile" in e.card(e.self_id)
    assert "profile" not in e.card(_ids(e, "Arjun"))


# ------------------------------------------------------------- the profile

def test_about_is_what_you_said_about_yourself_newest_first_per_category():
    e = make_engine()
    e.ingest("person: me; wrk: product manager at Zoho; int: chess")
    for hobby in ("trail running", "baking", "cricket", "jazz"):
        e.ingest(f"person: me; int: {hobby}")
    e.ingest("person: me; loop: renew passport")          # a to-do, not you
    e.ingest(f"person: me; met: book club @{_day(-1)}")   # a touch, not you
    e.ingest("person: Arjun; int: stamps")                # not you at all
    about = e.profile()["about"]
    ints = [a["text"] for a in about if a["category"] == "int"]
    assert ints == ["jazz", "cricket", "baking"][:PROFILE_ABOUT_CAP]
    assert [a["category"] for a in about][0] == "wrk"   # vocabulary order
    texts = {a["text"] for a in about}
    assert not texts & {"renew passport", "book club", "stamps"}


def test_a_corrected_self_fact_leaves_the_profile():
    e = make_engine()
    e.ingest("person: me; wrk: works at Voicetech")
    fid = e.profile()["about"][0]["fact_id"]
    e.con.execute("UPDATE fact SET status='stale' WHERE id=?", (fid,))
    assert e.profile()["about"] == []


def test_relationships_read_both_ends_named_before_knows_and_capped():
    e = make_engine()
    e.ingest("person: Arjun; edge: user friend Arjun")
    e.ingest("person: Dad; edge: Dad parent user")
    e.ingest("person: Neha; edge: user knows Neha")
    e.ingest("person: Ravi; edge: Ravi friend Meera")      # not yours
    rels = [(r["relation"], r["name"], r["direction"])
            for r in e.profile()["relationships"]]
    assert rels == [("friend", "Arjun", "out"), ("parent", "Dad", "in"),
                    ("knows", "Neha", "out")]
    for i in range(PROFILE_EDGES_CAP + 3):
        e.ingest(f"person: Friend{i}; edge: user knows Friend{i}")
    assert len(e.profile()["relationships"]) == PROFILE_EDGES_CAP


def test_the_pattern_counts_days_and_channels_inside_the_window_only():
    e = make_engine()
    e.ingest(f"person: Arjun; call: @{_day(-1)}")
    e.ingest(f"person: Arjun; call: @{_day(-1)}")        # same day: one day
    e.ingest(f"person: Arjun; met: coffee @{_day(-5)}")
    e.ingest(f"person: Meera; msg: @{_day(-2)}")
    e.ingest(f"person: Meera; met: dinner @{_day(-3)} | with: Arjun")  # one fact, two people
    e.ingest(f"person: Old Friend; call: @{_day(-PROFILE_DAYS - 5)}")  # outside
    pat = e.profile()["pattern"]
    assert pat["days"] == PROFILE_DAYS and pat["people"] == 2
    assert pat["channels"] == {"call": 2, "met": 2, "message": 1}
    assert pat["touches"] == 5
    assert [(t["name"], t["days"]) for t in pat["top"]] == [("Arjun", 3),
                                                             ("Meera", 2)]


def test_the_top_list_is_capped_and_breaks_ties_by_recency():
    e = make_engine()
    for i in range(PROFILE_TOP + 2):
        e.ingest(f"person: P{i}; call: @{_day(-10 + i)}")
    top = [t["name"] for t in e.profile()["pattern"]["top"]]
    assert len(top) == PROFILE_TOP and top[0] == f"P{PROFILE_TOP + 1}"


def test_slipping_is_the_overdue_computation_furthest_past_first():
    e = make_engine()
    for name, days, every in (("Arjun", 40, 30), ("Meera", 100, 30),
                              ("Ravi", 10, 30), ("Sam", 70, 60), ("Joy", 90, 30)):
        e.ingest(f"person: {name}; call: @{_day(-days)}")
        e.set_cadence(_ids(e, name), every)
    slip = e.profile()["slipping"]
    assert [s["name"] for s in slip] == ["Meera", "Joy", "Arjun"]
    assert slip[0] | {} == {**slip[0], "days": 100, "every_days": 30,
                            "phrase": "monthly"}


def test_the_profile_reads_are_index_searches():
    """Your card must not cost the graph: SELF's facts on fact_tenant_entity,
    its edges on both edge ends, the touch window on fact_dated."""
    e = make_engine()
    e.ingest(f"person: me; int: chess; edge: user friend Arjun")
    e.ingest(f"person: Arjun; call: @{_day(-1)}")
    sql = []
    e.con.set_trace_callback(sql.append)
    e.profile()
    e.con.set_trace_callback(None)
    selects = [s for s in sql if s.lstrip().upper().startswith(("SELECT", "WITH"))]
    plans = {s: " | ".join(str(r[3]) for r in e.con.execute(
        "EXPLAIN QUERY PLAN " + s)) for s in selects}
    for s, plan in plans.items():
        assert "SCAN f " not in plan + " " and "SCAN e " not in plan + " ", (s, plan)
    joined = " ".join(plans.values())
    assert "fact_tenant_entity" in joined and "fact_dated" in joined
    assert "edge_target" in joined and "sqlite_autoindex_edge_1" in joined
    assert "edge_tenant" not in joined            # never every edge of the tenant


# ------------------------------------------------------------- the writer

class _LLM:
    def __init__(self, answer=None, error=None):
        self.answer, self.error, self.calls = answer, error, []

    def complete(self, prompt, max_tokens=1000, temperature=0.2, json_mode=False):
        self.calls.append((prompt, json_mode))
        if self.error:
            raise self.error
        return self.answer if isinstance(self.answer, str) else json.dumps(self.answer)


def _profile():
    e = make_engine()
    e.ingest("person: me; wrk: product manager at Zoho; int: trail running")
    e.ingest("person: Arjun; edge: user friend Arjun")
    e.ingest(f"person: Arjun; call: @{_day(-1)}")
    return e, e.profile()


def test_sources_are_the_profile_and_keyed_for_citation():
    _, p = _profile()
    src = ProfileWriter.sources(p)
    keys = [k for k, _ in src]
    assert keys[:2] == [f"fact:{p['about'][0]['fact_id']}",
                        f"fact:{p['about'][1]['fact_id']}"]
    assert any(k.startswith("edge:") and k.endswith(":friend") for k in keys)
    assert keys[-1] == "touches" and "Arjun (1 days)" in src[-1][1]
    assert ProfileWriter.digest(src) == ProfileWriter.digest(list(src))


def test_a_sentence_survives_only_with_a_listed_source():
    _, p = _profile()
    src = ProfileWriter.sources(p)
    llm = _LLM({"sentences": [
        {"text": "You lead products at Zoho.", "sources": ["S1"]},
        {"text": "You are an introvert.", "sources": ["S9"]},       # not listed
        {"text": "You are kind.", "sources": []},                    # no source
        {"text": "You run trails.", "sources": ["S2", "S2", "x"]},
        "garbage", {"text": 7, "sources": ["S1"]}]})
    out = ProfileWriter(llm)(src)
    assert out == [
        {"text": "You lead products at Zoho.", "sources": [src[0][0]]},
        {"text": "You run trails.", "sources": [src[1][0]]}]
    prompt, json_mode = llm.calls[0]
    assert json_mode and "S1 work: product manager at Zoho" in prompt
    assert "Arjun" in prompt and "slipping" not in prompt.lower()


def test_the_writer_caps_and_fails_soft():
    _, p = _profile()
    src = ProfileWriter.sources(p)
    many = {"sentences": [{"text": f"You {i}.", "sources": ["S1"]}
                          for i in range(9)]}
    assert len(ProfileWriter(_LLM(many))(src)) == PROFILE_MAX_SENTENCES
    assert ProfileWriter(_LLM("not json"))(src) is None
    assert ProfileWriter(_LLM({"sentences": "x"}))(src) is None
    assert ProfileWriter(_LLM(error=RuntimeError("503")))(src) is None
    idle = _LLM({"sentences": []})
    assert ProfileWriter(idle)(src[:2]) is None and idle.calls == []  # too thin


def test_a_summary_is_rephrased_only_when_the_profile_moved_weekly_at_most():
    due, now = ProfileWriter.due, time.time()
    assert due(None, "a", now)
    fresh = {"input_hash": "a", "created_at": now - 30 * 86400}
    assert not due(fresh, "a", now)                       # nothing moved
    moved = {"input_hash": "a", "created_at": now - 86400}
    assert not due(moved, "b", now)                       # moved, but this week
    old = {"input_hash": "a", "created_at": now - PROFILE_REFRESH_DAYS * 86400}
    assert due(old, "b", now)


def test_the_builder_is_off_by_default_and_under_rule():
    assert cfg_mod.build_profile_writer(Config()) is None
    on = Config(profile=cfg_mod.ProfileConfig(summary=True))
    assert cfg_mod.build_profile_writer(on) is None       # provider: rule
    on.llm = cfg_mod.LLMConfig(provider="groq", groq_api_key="k")
    assert isinstance(cfg_mod.build_profile_writer(on), ProfileWriter)


# ------------------------------------------------------------- the server

def _client(tmp_path, monkeypatch, llm=None, holder=None):
    if llm is not None:
        writer = ProfileWriter(llm)
        if holder is not None:
            inner = writer.__call__

            class _Checked(ProfileWriter):
                def __call__(self, sources):
                    assert not holder["lock"].locked(), "phrased under the DB lock"
                    if holder.get("meanwhile"):
                        holder.pop("meanwhile")()
                    return inner(sources)
            writer = _Checked(llm)
        monkeypatch.setattr(cfg_mod, "build_profile_writer", lambda c: writer)
    app = create_app(Config(db_path=str(tmp_path / "t.db"), server=ServerConfig(),
                            briefing=BriefingConfig(hour=0, quiet_start=0,
                                                    quiet_end=0)))
    if holder is not None:
        holder["lock"] = app.state.lock
    return TestClient(app, raise_server_exceptions=False)


def _seed(c):
    for text in ("person: me; wrk: product manager at Zoho; int: trail running",
                 "person: Arjun; edge: user friend Arjun"):
        assert c.post("/v1/notes", json={"text": text}, headers=H).status_code == 200


def test_facts_me_is_your_card_with_its_profile_and_no_summary_by_default(tmp_path,
                                                                          monkeypatch):
    c = _client(tmp_path, monkeypatch)
    _seed(c)
    card = c.get("/v1/facts?person=me", headers=H).json()
    assert card["kind"] == "self" and "summary" not in card
    assert [a["text"] for a in card["profile"]["about"]] == [
        "product manager at Zoho", "trail running"]
    assert card["profile"]["relationships"][0]["name"] == "Arjun"
    c.post("/v1/notes", json={"text": "person: Ravi; int: kites"}, headers=H)
    graph = c.get("/v1/graph?person=me", headers=H)     # your neighborhood
    assert graph.status_code == 200 and "ambiguous" not in graph.json()
    assert {n["name"] for n in graph.json()["nodes"]} == {"me", "Arjun"}


SUMMARY = {"sentences": [{"text": "You are a product manager at Zoho.",
                          "sources": ["S1"]}]}


def test_the_summary_is_phrased_outside_the_lock_once_and_cited(tmp_path,
                                                                monkeypatch):
    llm, holder = _LLM(SUMMARY), {}
    c = _client(tmp_path, monkeypatch, llm, holder)
    _seed(c)
    card = c.get("/v1/facts?person=me", headers=H).json()
    fid = card["profile"]["about"][0]["fact_id"]
    assert card["summary"]["sentences"] == [
        {"text": "You are a product manager at Zoho.", "sources": [f"fact:{fid}"]}]
    again = c.get("/v1/facts?person=me", headers=H).json()
    assert again["summary"] == card["summary"] and len(llm.calls) == 1
    arjun = c.get("/v1/facts?person=Arjun", headers=H).json()
    assert "summary" not in arjun and len(llm.calls) == 1


def test_a_failing_model_keeps_the_last_summary_and_the_card(tmp_path, monkeypatch):
    llm = _LLM(SUMMARY)
    c = _client(tmp_path, monkeypatch, llm)
    _seed(c)
    first = c.get("/v1/facts?person=me", headers=H).json()["summary"]
    c.post("/v1/notes", json={"text": "person: me; int: chess"}, headers=H)
    con = db.connect(str(tmp_path / "t.db"))
    con.execute("UPDATE profile_summary SET created_at=created_at-?",
                (PROFILE_REFRESH_DAYS * 86400,))
    con.commit()
    llm.error = RuntimeError("model down")
    r = c.get("/v1/facts?person=me", headers=H)
    assert r.status_code == 200 and len(llm.calls) == 2
    assert r.json()["summary"]["sentences"] == first["sentences"]


def test_a_profile_that_moved_while_phrasing_is_not_saved(tmp_path, monkeypatch):
    llm, holder = _LLM(SUMMARY), {}
    c = _client(tmp_path, monkeypatch, llm, holder)
    _seed(c)
    holder["meanwhile"] = lambda: c.post(
        "/v1/notes", json={"text": "person: me; int: chess"}, headers=H)
    card = c.get("/v1/facts?person=me", headers=H).json()
    assert card["summary"] is None                   # phrased from an old profile
    assert c.get("/v1/facts?person=me", headers=H).json()["summary"] is not None
    assert len(llm.calls) == 2


# ------------------------------------------------------------- storage

def test_the_summary_is_wiped_with_the_graph_and_never_exported():
    e = make_engine()
    e.save_profile_summary("h", [{"text": "You.", "sources": ["touches"]}])
    assert e.profile_summary()["sentences"] == [{"text": "You.",
                                                 "sources": ["touches"]}]
    assert "profile_summary" not in json.dumps(e.export())
    e.clear()
    assert e.profile_summary() is None
    e.save_profile_summary("h", [])
    e.delete_account()                     # FK: a missed table fails the commit
    assert e.con.execute("SELECT COUNT(*) FROM profile_summary").fetchone()[0] == 0


def test_the_v9_migration_adds_the_summary_cache_to_an_old_file(tmp_path):
    path = str(tmp_path / "old.db")
    con, tids = v1_database(path)
    con.close()
    up = db.upgrade_file(path)
    assert up.to_version == db.SCHEMA_VERSION >= 9
    con = db.connect(path)
    con.execute("INSERT INTO profile_summary VALUES(?,?,?,?)",
                (tids["cli"], "[]", "h", 1.0))
    with pytest.raises(Exception):         # one row per tenant
        con.execute("INSERT INTO profile_summary VALUES(?,?,?,?)",
                    (tids["cli"], "[]", "h", 1.0))
