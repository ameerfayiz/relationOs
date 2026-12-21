"""Pins the CRM entity layer: edge provenance/attrs, yearly recurrence,
event nodes, contacts, groups, and the gift log. No network.
"""
import json
import time

from relation_os import db
from relation_os.cli import slice_entity_id
from relation_os.db import SELF_ID
from relation_os.engine import DATE_TAU_DAYS, W_DATE, Engine, _event_epoch
from relation_os.extract import RuleExtractor, clean_edge_attrs
from relation_os.llm_extract import LLMExtractor
from tests.conftest import make_engine


def eng():
    return make_engine()


def pid_by_name(e, name):
    return e.con.execute("SELECT id FROM entity WHERE canonical_name=?",
                         (name,)).fetchone()[0]


# ---- edges: provenance + attrs ----
def test_edge_carries_provenance():
    """Invariant 2 now covers edges: every edge can answer 'why?'."""
    e = eng()
    e.ingest("person: Suresh; org: Zoho; edge: Suresh works_at Zoho")
    edge = e.con.execute("SELECT * FROM edge").fetchone()
    assert edge["source_note_id"] is not None
    note = e.con.execute("SELECT raw_transcript FROM note WHERE id=?",
                         (edge["source_note_id"],)).fetchone()
    assert "works_at" in note["raw_transcript"]
    assert edge["created_at"] > 0


def test_edge_attrs_whitelist():
    """Model attrs are boundary-guarded: whitelisted keys only, strings only."""
    assert clean_edge_attrs({"role": "engineer", "since": 2024,
                             "evil": "x", "date": None}) == {
        "role": "engineer", "since": "2024"}
    assert clean_edge_attrs("not a dict") == {}
    assert clean_edge_attrs(None) == {}


def test_llm_edge_attrs_persisted():
    ex = LLMExtractor(provider="groq", api_key="x")
    ex._call = lambda p: json.dumps({
        "entities": [{"mention": "Suresh", "kind": "person"},
                     {"mention": "Zoho", "kind": "org"}],
        "facts": [], "open_loops": [], "contacts": [], "gifts": [],
        "edges": [{"a": "Suresh", "relation": "works for", "b": "Zoho",
                   "attrs": {"role": "engineer", "since": "2024"}}]})
    e = make_engine(extractor=ex)
    e.ingest("Suresh works for Zoho as an engineer since 2024")
    edge = e.con.execute("SELECT * FROM edge").fetchone()
    assert edge["relation"] == "works_at"          # synonym normalized
    assert json.loads(edge["attrs"]) == {"role": "engineer", "since": "2024"}
    # attrs appear in the slice so synthesis can answer "since when"
    zoho = pid_by_name(e, "Zoho")
    assert "{role=engineer since=2024}" in slice_entity_id(e, zoho)


# ---- #5 recurrence ----
def test_yearly_event_scores_by_nearest_occurrence():
    """The defect this exists for: a birthday stored 11 months ago must score
    like 'one month away', not like ancient history."""
    today = time.mktime(time.strptime("2026-07-14", "%Y-%m-%d"))
    ed = _event_epoch("1990-08-13", "yearly", today)     # b'day in ~30 days
    days = abs(ed - today) / 86400.0
    assert 29 <= days <= 31
    # one-shot date is untouched (pinned scoring constants unaffected)
    one_shot = _event_epoch("1990-08-13", None, today)
    assert abs(one_shot - today) / 86400.0 > 10000


def test_birthday_never_ages_out_of_briefing():
    e = eng()
    e.ingest("person: Arjun; fam: birthday @1990-08-13 !yearly; "
             "int: fountain pens")
    today = time.mktime(time.strptime("2026-07-30", "%Y-%m-%d"))  # 2 weeks out
    scores = {f["text"]: s for s, f in
              e.briefing_by_id(pid_by_name(e, "Arjun"), today=today)}
    # decades-old date, yet date_prox contributes ~ W_DATE * e^(-14/14)
    assert scores["birthday"] - scores["fountain pens"] > W_DATE * 0.2
    assert "(yearly on 13 Aug, next " in slice_entity_id(e, pid_by_name(e, "Arjun"))


def test_feb29_birthday_survives_non_leap_years():
    today = time.mktime(time.strptime("2026-02-15", "%Y-%m-%d"))
    ed = _event_epoch("2024-02-29", "yearly", today)     # 2026 is not leap
    assert ed is not None        # falls back to an adjacent leap year, no crash


# ---- #3 events ----
def test_event_node_with_attendees():
    """'who else was at the park meetup' is an edge query, not an inference."""
    e = eng()
    e.ingest("event: park meetup; evt: sunday picnic @2026-07-12; "
             "person: Disha; person: Aravind; "
             "edge: Disha attended park meetup; "
             "edge: Aravind attended park meetup; "
             "edge: user attended park meetup")
    ev = pid_by_name(e, "park meetup")
    assert e.con.execute("SELECT kind FROM entity WHERE id=?",
                         (ev,)).fetchone()[0] == "event"
    who = {r["entity_a"] for r in e.con.execute(
        "SELECT entity_a FROM edge WHERE entity_b=? AND relation='attended'",
        (ev,))}
    assert who == {pid_by_name(e, "Disha"), pid_by_name(e, "Aravind"), SELF_ID}
    assert "k:event" in slice_entity_id(e, ev)


def test_event_dedup_within_kind():
    """The same gathering mentioned in two notes resolves to one event node."""
    e = eng()
    e.ingest("event: park meetup; person: Disha; edge: Disha attended park meetup")
    e.ingest("event: park meetup; person: Aravind; edge: Aravind attended park meetup")
    n = e.con.execute("SELECT COUNT(*) FROM entity WHERE kind='event'").fetchone()[0]
    assert n == 1


# ---- #7 contacts ----
def test_contact_roundtrip_to_slice():
    e = eng()
    e.ingest("person: Aravind; contact: phone 9847012345; "
             "contact: email aravind@mace.edu")
    s = slice_entity_id(e, pid_by_name(e, "Aravind"))
    assert "C P1 phone 9847012345" in s
    assert "C P1 email aravind@mace.edu" in s
    # duplicate shares are idempotent
    e.ingest("person: Aravind; contact: phone 9847012345")
    assert e.con.execute("SELECT COUNT(*) FROM contact").fetchone()[0] == 2


def test_contact_unknown_channel_coerced_to_other():
    e = eng()
    e.ingest("person: Aravind; contact: pigeon coop 7")
    assert e.con.execute("SELECT channel FROM contact").fetchone()[0] == "other"


# ---- #4 groups ----
def test_named_group_membership():
    e = eng()
    e.ingest("group: gym crew; person: Rashid; person: Aravind; "
             "edge: Rashid member_of gym crew; edge: Aravind member_of gym crew")
    g = pid_by_name(e, "gym crew")
    assert e.con.execute("SELECT kind FROM entity WHERE id=?",
                         (g,)).fetchone()[0] == "group"
    members = e.con.execute(
        "SELECT COUNT(*) FROM edge WHERE entity_b=? AND relation='member_of'",
        (g,)).fetchone()[0]
    assert members == 2


# ---- #6 gifts ----
def test_gift_log_roundtrip_and_merge():
    e = eng()
    e.ingest("person: Arjun; gift: fountain pen @2025-12-25")
    s = slice_entity_id(e, pid_by_name(e, "Arjun"))
    assert "G P1 given fountain pen @2025-12-25" in s

    # gifts (and contacts) follow the person through a gray-zone merge
    e.ingest("person: Arjoon; contact: phone 111", auto_confirm=False)
    dup = pid_by_name(e, "Arjoon")
    e.merge_entity(dup, pid_by_name(e, "Arjun"))
    assert e.con.execute("SELECT entity_id FROM gift").fetchone()[0] == 1
    assert e.con.execute("SELECT entity_id FROM contact").fetchone()[0] == 1


def test_llm_gift_direction_guarded():
    ex = LLMExtractor(provider="groq", api_key="x")
    ex._call = lambda p: json.dumps({
        "entities": [{"mention": "Arjun", "kind": "person"}],
        "facts": [], "open_loops": [], "edges": [], "contacts": [],
        "gifts": [{"person": "Arjun", "item": "watch", "direction": "stolen",
                   "occasion": "birthday", "event_date": "2026-01-05"}]})
    e = make_engine(extractor=ex)
    e.ingest("gave Arjun a watch for his birthday")
    g = e.con.execute("SELECT * FROM gift").fetchone()
    assert g["direction"] == "given"       # junk direction coerced, not stored
    assert g["occasion"] == "birthday" and g["event_date"] == "2026-01-05"
