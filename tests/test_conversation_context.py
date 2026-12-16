"""Regression: conversational follow-ups + saved-time grounding.

Recreates the exact 2026-07-19 Telegram trace:

    user: im having headache now       -> [me] hea fact
    user: i reached  mall              -> [me] evt fact + E me located_in mall
    user: im going for shopping now    -> [me] int fact
    user: where am i now?              -> "You are at the mall."
    user: how do you know?             -> WRONG: answered about Arjun

The synthesizer was stateless: "how do you know?" names nobody and not the
user, so it fell to whole-graph RRF where its only content verb ("know")
matched the `Arjun knows me` edge — the model was handed an Arjun-shaped
context and answered a question nobody asked. Separately, every fact line
rendered bare of its saved clock time, so same-day facts ("reached mall"
10:29, "going for shopping" 10:31) were unorderable and "when did I tell
you" unanswerable, despite created_at holding the answer all along.

The contract pinned here:
- every Q/A exchange is recorded (`conversation_turn`, tenant-scoped, TTL'd);
- an unanchored follow-up inherits its anchors from the previous exchange
  deterministically (detect_people over the last turn — no rewrite LLM call);
- the synthesis prompt carries the recent exchange so the model can see what
  the follow-up refers to; the Question itself is never rewritten;
- a question that names its own subject is never hijacked by history;
- fact lines carry a `yymmdd HH:MM` saved stamp in the tenant's timezone.
"""
import re

from relation_os import db
from relation_os.answer import Synthesizer
from relation_os.cli import slice_entity_id
from relation_os.engine import Engine
from relation_os.extract import RuleExtractor
from relation_os.llm import LLMClient
from tests.conftest import make_engine, tenant_headers


def trace_engine():
    """The graph state of the real trace, rebuilt with the grammar extractor."""
    e = make_engine()
    e.ingest("person: Arjun; wrk: is a QA in our company Voicestack; "
             "org: Voicestack; edge: Arjun works_at Voicestack; "
             "edge: Arjun knows user")
    e.ingest("person: user; hea: I'm having fever @2026-07-19")
    e.ingest("person: user; hea: having headache now @2026-07-19")
    e.ingest("person: user; int: going for shopping")
    e.ingest("place: mall; person: user; evt: reached mall @2026-07-19; "
             "edge: user located_in mall")
    e.ingest("person: user; int: going for shopping now @2026-07-19")
    return e


def scripted_synth(e, answers):
    """Synthesizer with an offline client that replays canned answers and
    captures every prompt it was sent."""
    c = LLMClient(provider="groq", api_key="x")
    prompts = []
    replies = iter(answers)

    def fake_complete(prompt, max_tokens=1000, temperature=0.2):
        prompts.append(prompt)
        return next(replies)

    c.complete = fake_complete
    return Synthesizer(e, c), prompts


def test_how_do_you_know_is_answered_from_the_previous_exchange():
    e = trace_engine()
    s, prompts = scripted_synth(
        e, ["You are at the mall.",
            "Because you told me you reached the mall."])

    r1 = s.answer("where am i now?")
    assert "reached mall" in r1["context"]            # self-scoped grounding

    r2 = s.answer("how do you know?")
    # Anchored to the antecedent's subject (the mall) — not whoever a stray
    # verb ("know") happened to match in whole-graph retrieval.
    assert r2["people"] == ["mall"]
    assert "reached mall" in r2["context"]
    # The model sees the exchange the follow-up refers to...
    assert "user: where am i now?" in prompts[1]
    assert "you: You are at the mall." in prompts[1]
    # ...and the question itself is never rewritten.
    assert "Question: how do you know?" in prompts[1]


def test_named_question_is_never_hijacked_by_history():
    e = trace_engine()
    s, _ = scripted_synth(
        e, ["You are at the mall.", "He is a QA at Voicestack."])
    s.answer("where am i now?")

    r = s.answer("what does Arjun do?")
    assert r["people"] == ["Arjun"]                    # the question wins
    assert "Voicestack" in r["context"]


def test_stale_turns_do_not_anchor_followups():
    """A follow-up window, not a transcript archive: "how do you know?" an
    hour after the exchange is a new conversation."""
    e = trace_engine()
    s, prompts = scripted_synth(e, ["You are at the mall.", "I don't know."])
    s.answer("where am i now?")
    e.con.execute("UPDATE conversation_turn SET created_at = created_at - 3600")

    r = s.answer("how do you know?")
    assert r["people"] == []                           # nothing inherited
    assert "user: where am i now?" not in prompts[1]   # no history block


def test_turns_are_recorded_windowed_and_wiped():
    e = make_engine()
    for i in range(5):
        e.record_turn(f"q{i}?", f"a{i}")
    turns = e.recent_turns(limit=3)
    assert [t["question"] for t in turns] == ["q2?", "q3?", "q4?"]  # oldest first
    e.clear()                                          # _WIPE_ORDER covers it
    assert e.recent_turns() == []


def test_fact_lines_carry_saved_clock_stamp():
    """created_at was always stored sub-second but never serialized — the
    model could not order same-day facts or answer "when did I tell you"."""
    e = trace_engine()
    s, _ = scripted_synth(e, [])
    ctx = s.context("where am i now?", [])             # self-scoped fallback
    assert re.search(r"F\d+ \[me\] \d{6} \d{2}:\d{2} evt reached mall", ctx)

    arjun = e.con.execute(
        "SELECT id FROM entity WHERE canonical_name='Arjun'").fetchone()["id"]
    assert re.search(r"F\d+ P\d+ \d{6} \d{2}:\d{2} wrk is a QA",
                     slice_entity_id(e, arjun))


def test_saved_stamp_uses_tenant_timezone():
    con = db.connect(":memory:")
    tid = db.ensure_tenant(con, db.CLI_IDENTITY)
    db.set_tenant_tz(con, tid, "Asia/Kolkata")
    e = Engine(con, RuleExtractor(), tid)
    assert e.local_stamp(0.0) == "700101 05:30"        # UTC epoch on an IST clock


def test_synthesis_prompt_carries_precomputed_clock_and_age():
    """B2 (ARCH-2): asked "how long ago was the mall thing?" the model answered
    "about four hours ago, since it is now 5:30 PM" — real time 1:29 PM. The
    prompt header carried only Today's date, no current time, so invariant 11
    ("never let the model do date arithmetic") had no read-path equivalent and
    the model fabricated a NOW. The fix ships a precomputed tenant-tz Now: clock
    in the header and a copyable (…ago) age on every fact line."""
    e = trace_engine()
    db.set_tenant_tz(e.con, e.tenant_id, "Asia/Kolkata")
    e = Engine(e.con, RuleExtractor(), e.tenant_id)     # re-read tenant tz
    # Backdate the mall fact so its age is a stable, non-"just now" bucket.
    mall = e.con.execute(
        "SELECT id FROM fact WHERE text LIKE '%reached mall%'").fetchone()
    e.con.execute("UPDATE fact SET created_at = created_at - 4*3600 WHERE id=?",
                  (mall["id"],))
    e.con.commit()

    s, prompts = scripted_synth(e, ["About four hours ago."])
    s.answer("how long ago was the mall thing?")
    prompt = prompts[0]

    # A precomputed Now: line — tenant-tz date, HH:MM clock, and weekday.
    assert re.search(r"Now: \d{4}-\d{2}-\d{2} \d{2}:\d{2} \(\w+day\)", prompt)
    assert "Today's date:" not in prompt                # the date-only header is gone
    # The mall fact line carries a copyable age token the model need not compute.
    assert re.search(r"reached mall.*\(4h ago\)", prompt)


def test_now_header_uses_tenant_tz_and_rolls_over_at_boundary():
    """The Now header renders in the tenant's calendar, date/time/weekday read
    off one instant so they never disagree: 2026-07-19 20:00 UTC is already
    Monday the 20th at 01:30 in Kolkata (invariant 17)."""
    import datetime as _dt
    con = db.connect(":memory:")
    tid = db.ensure_tenant(con, db.CLI_IDENTITY)
    db.set_tenant_tz(con, tid, "Asia/Kolkata")
    e = Engine(con, RuleExtractor(), tid)
    ts = _dt.datetime(2026, 7, 19, 20, 0, tzinfo=_dt.timezone.utc).timestamp()
    assert e.local_now(ts).strftime("%Y-%m-%d %H:%M (%A)") == "2026-07-20 01:30 (Monday)"


def test_age_phrase_buckets():
    """Coarse elapsed-time buckets the model copies verbatim (invariant 11 on
    the read path). Pinned at every boundary plus the day rollover."""
    e = make_engine()
    now = 1_700_000_000.0
    assert e.age_phrase(now, now) == "just now"
    assert e.age_phrase(now - 59, now) == "just now"
    assert e.age_phrase(now - 60, now) == "1m ago"
    assert e.age_phrase(now - 59 * 60, now) == "59m ago"
    assert e.age_phrase(now - 3600, now) == "1h ago"
    assert e.age_phrase(now - 23 * 3600, now) == "23h ago"
    assert e.age_phrase(now - 24 * 3600, now) == "1d ago"     # day rollover
    assert e.age_phrase(now - 25 * 3600, now) == "1d ago"
    assert e.age_phrase(now - 10 * 86400, now) == "10d ago"
    assert e.age_phrase(now + 5, now) == "just now"           # clock skew clamps


def test_age_phrase_rounds_to_nearest_not_floor():
    """Live bug: a fact saved at 13:28 read "(2h ago)" at 16:09 — really 2h41m,
    which floor-division under-reports. The age rounds to the nearest unit (so
    "3h ago"), and a round that spills a unit promotes rather than printing an
    out-of-range count ("60m ago")."""
    e = make_engine()
    now = 1_700_000_000.0
    assert e.age_phrase(now - (2 * 3600 + 41 * 60), now) == "3h ago"   # the report
    assert e.age_phrase(now - (2 * 3600 + 20 * 60), now) == "2h ago"   # rounds down
    assert e.age_phrase(now - (59 * 60 + 40), now) == "1h ago"         # m→h promote
    assert e.age_phrase(now - (23 * 3600 + 40 * 60), now) == "1d ago"  # h→d promote
    assert e.age_phrase(now - round(2.6 * 86400), now) == "3d ago"     # day rounds up


def test_age_phrase_is_timezone_independent():
    """A duration is absolute: the tenant tz shapes the Now header and the saved
    stamp, never the elapsed-time age. Two tenants in different zones age the
    same pair of timestamps identically."""
    con = db.connect(":memory:")
    tid = db.ensure_tenant(con, db.CLI_IDENTITY)
    db.set_tenant_tz(con, tid, "Asia/Kolkata")
    kol = Engine(con, RuleExtractor(), tid)
    utc = make_engine()                                 # default tz = server-local
    now = 1_700_000_000.0
    assert (kol.age_phrase(now - 5 * 3600, now)
            == utc.age_phrase(now - 5 * 3600, now) == "5h ago")


def test_server_answer_path_records_and_uses_turns(tmp_path, monkeypatch):
    """The two-phase server flow: prepare under the lock, LLM call outside
    it, record the turn under the lock again — so the bot's /message
    question path gets conversational memory with zero client changes."""
    from fastapi.testclient import TestClient
    import relation_os.config as cfg_mod
    import relation_os.llm as llm_mod
    from relation_os.config import Config, LLMConfig
    from relation_os.server import create_app

    prompts = []
    replies = iter(["You are at the mall.",
                    "You told me you reached the mall."])
    monkeypatch.setattr(
        llm_mod.LLMClient, "complete",
        lambda self, p, max_tokens=1000, temperature=0.2:
        prompts.append(p) or next(replies))
    monkeypatch.setattr(cfg_mod, "build_extractor", lambda c: RuleExtractor())
    cfg = Config(db_path=str(tmp_path / "t.db"),
                 llm=LLMConfig(provider="groq", groq_api_key="x"))
    c = TestClient(create_app(cfg))
    h = tenant_headers()
    c.post("/v1/notes", json={"text": "place: mall; person: user; "
                                   "evt: reached mall @2026-07-19; "
                                   "edge: user located_in mall"}, headers=h)

    r1 = c.get("/v1/answer", params={"q": "where am i now?"}, headers=h)
    assert r1.json()["answer"] == "You are at the mall."

    r2 = c.get("/v1/answer", params={"q": "how do you know?"}, headers=h)
    assert r2.json()["people"] == ["mall"]
    assert "you: You are at the mall." in prompts[1]
