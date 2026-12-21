"""Regression: the read path's WHEN axis + scope-based follow-up anchoring.

Recreates the 2026-07-21 Telegram trace:

    user: who was at the dinner        -> answer lists 9 attendees + Voicestack
    user: Anything coming up next month?
        -> WRONG: inherited all 10 prose anchors from the previous answer
           (the three-negative follow-up gate saw "no people, no self" and
           never saw the window), sliced every attendee, emitted 45 pairwise
           PATH chains — and the actual answer (Monu's nikah @2026-08-12)
           surfaced only because BM25 matched the WORDS "next month" in the
           fact text.

The contract pinned here:
- a question is resolved to a typed QueryScope; resolving ANY axis (person,
  date window, self) makes it self-anchored — only a scope empty on every
  axis inherits from history;
- "next month"/"this week"/... resolve through date_spans, the read-path twin
  of _relative_date_map (same _relative_day_map arithmetic, invariant 11);
- Engine.facts_in_window selects by the DATE COLUMNS, not by phrasing:
  one-shot event_date in window, yearly recurrence by OCCURRENCE
  (invariant 13), created_at ("told") for non-future windows;
- a follow-up inherits the previous turn's STORED scope ids, never a
  re-detection over the answer's prose;
- pairwise PATH chains render only for connection questions;
- dated window lines carry a precomputed (in 3w)-style distance the model
  copies (invariant 11 on the read path, day_delta_phrase).
"""
import datetime as dt
import json

from relation_os.answer import QueryScope, Synthesizer
from relation_os.extract import DateWindow, _month_window, date_spans, find_window
from tests.conftest import make_engine


TODAY = dt.date(2026, 7, 21)


def synth(e):
    return Synthesizer(e, client=None)


# ---------------- find_window / date_spans ----------------

def test_next_month_resolves_to_the_full_calendar_month():
    assert (find_window("Anything coming up next month?", TODAY)
            == DateWindow("2026-08-01", "2026-08-31"))
    # year wrap, both directions
    assert (find_window("anything next month?", dt.date(2026, 12, 5))
            == DateWindow("2027-01-01", "2027-01-31"))
    assert (find_window("what happened last month?", dt.date(2027, 1, 10))
            == DateWindow("2026-12-01", "2026-12-31"))


def test_week_spans_are_calendar_weeks_and_days_are_one_day_spans():
    # 2026-07-21 is a Tuesday; its week is Mon 07-20 .. Sun 07-26.
    s = date_spans(TODAY)
    assert s["this week"] == DateWindow("2026-07-20", "2026-07-26")
    assert s["next week"] == DateWindow("2026-07-27", "2026-08-02")
    assert s["last week"] == DateWindow("2026-07-13", "2026-07-19")
    assert s["yesterday"] == DateWindow("2026-07-20", "2026-07-20")
    assert s["tomorrow"] == DateWindow("2026-07-22", "2026-07-22")
    # the single-day licensing map is untouched: "next week" there stays +7
    # (a representative day for an event date, not a window).


def test_no_temporal_phrase_means_no_window_never_a_guess():
    assert find_window("where am i now?", TODAY) is None
    assert find_window("how do you know?", TODAY) is None
    # mid-word must not fire ("nextweek" is not a phrase)
    assert find_window("nextweek?", TODAY) is None


def test_multiple_phrases_union_into_one_span():
    assert (find_window("yesterday and today?", TODAY)
            == DateWindow("2026-07-20", "2026-07-21"))


# ---------------- Engine.facts_in_window ----------------

def next_month_ingest(e, name, text_prefix):
    """Ingest a fact dated inside next month WITHOUT the words 'next month'
    in its text — proving selection is by column, not phrasing."""
    win = _month_window(e.today_date(), 1)
    d = (dt.date.fromisoformat(win.start) + dt.timedelta(days=11)).isoformat()
    e.ingest(f"person: {name}; fam: {text_prefix} @{d}")
    return win, d


def test_window_selects_by_event_date_not_by_phrasing():
    e = make_engine()
    win, d = next_month_ingest(e, "Monu", "nikah is on the 12th")
    e.ingest("person: Rahul; evt: housewarming was great @2020-01-05")

    rows = e.facts_in_window(win.start, win.end)
    assert [(r["text"], wd) for r, wd in rows] == [
        ("nikah is on the 12th", d)]


def test_yearly_recurrence_surfaces_by_occurrence_not_stored_year():
    """Invariant 13 read-side: a birthday stored 1990-08-12 IS in next
    month's window — a plain BETWEEN would drop every birthday."""
    e = make_engine()
    win = _month_window(e.today_date(), 1)
    mid = dt.date.fromisoformat(win.start) + dt.timedelta(days=11)
    stored = mid.replace(year=1990).isoformat()
    e.ingest(f"person: Asha; fam: birthday @{stored} !yearly")

    rows = e.facts_in_window(win.start, win.end)
    assert len(rows) == 1
    r, wd = rows[0]
    assert r["text"] == "birthday"
    assert wd == mid.isoformat()          # the occurrence, not 1990


def test_told_arm_catches_undated_facts_and_future_windows_skip_it():
    e = make_engine()
    e.ingest("person: Arjun; wrk: got promoted")     # no event_date
    today = e.today_date().isoformat()

    got = e.facts_in_window(today, today)
    assert [(r["text"], wd) for r, wd in got] == [("got promoted", None)]

    # nothing can have been TOLD in the future
    t = e.today_date()
    fut = e.facts_in_window((t + dt.timedelta(days=1)).isoformat(),
                            (t + dt.timedelta(days=7)).isoformat())
    assert fut == []


def test_entity_filter_scopes_the_window():
    e = make_engine()
    win, _ = next_month_ingest(e, "Monu", "nikah is on the 12th")
    next_month_ingest(e, "Priya", "housewarming ceremony")
    monu = e.con.execute(
        "SELECT id FROM entity WHERE canonical_name='Monu'").fetchone()[0]

    rows = e.facts_in_window(win.start, win.end, entity_ids=[monu])
    assert [r["text"] for r, _ in rows] == ["nikah is on the 12th"]


# ---------------- the trace regression ----------------

def roster_engine():
    e = make_engine()
    for n in ("om prakash", "davis", "littisha", "Shruthi", "prabanj",
              "riswan", "akhil", "abhijith", "ben"):
        e.ingest(f"person: {n}; evt: attended team dinner")
    return e


ROSTER_ANSWER = ("You had dinner at Tamara with om prakash, davis, littisha, "
                 "Shruthi, prabanj, riswan, akhil, abhijith and ben.")


def test_window_question_is_self_anchored_never_inherits_the_roster():
    e = roster_engine()
    win, _ = next_month_ingest(e, "Monu", "nikah is on the 12th")
    e.record_turn("who was at the dinner", ROSTER_ANSWER)

    prep = synth(e).prepare("Anything coming up next month?")
    assert prep.scope.window == win
    assert prep.people == []                     # the window anchored it
    assert not prep.scope.inherited
    # context is the window block, not ten slices + a PATH avalanche
    assert prep.context.startswith("# dated within")
    assert "nikah is on the 12th" in prep.context
    assert "PATH" not in prep.context
    assert "# graph neighborhood" not in prep.context


def test_followup_inherits_stored_scope_ids_not_answer_prose():
    e = roster_engine()
    ev = e.con.execute(
        "SELECT id FROM entity WHERE canonical_name='om prakash'").fetchone()[0]
    e.record_turn("who was at the dinner", ROSTER_ANSWER,
                  QueryScope(((ev, "om prakash"),)).to_json())

    prep = synth(e).prepare("and the venue?")
    assert prep.people == [(ev, "om prakash")]   # the ids reasoned about,
    assert prep.scope.inherited                  # not nine prose anchors


def test_followup_inherits_a_stored_window():
    e = make_engine()
    win, _ = next_month_ingest(e, "Monu", "nikah is on the 12th")
    e.record_turn("anything coming up next month?", "Monu's nikah.",
                  QueryScope((), win).to_json())

    prep = synth(e).prepare("and the venue?")
    assert prep.scope.window == win
    assert prep.scope.inherited


def test_corrupt_stored_scope_degrades_to_prose_fallback():
    assert QueryScope.parse("not json") is None
    e = roster_engine()
    e.record_turn("who was at the dinner", "dinner with om prakash.",
                  "{broken")
    prep = synth(e).prepare("and the venue?")     # must not raise
    assert [n for _, n in prep.people] == ["om prakash"]  # prose fallback


def test_pairwise_paths_only_for_connection_questions():
    e = make_engine()
    e.ingest("person: Davis; person: Mathew; org: Zoho; "
             "edge: Davis works_at Zoho; edge: Mathew works_at Zoho")
    s = synth(e)
    ids = {n: p for p, n in s.detect_people("davis and mathew")}
    people = [(ids["Davis"], "Davis"), (ids["Mathew"], "Mathew")]

    linked = s.context("How can davis connect with mathew?", people)
    assert "PATH P" in linked                    # traversal question: chains
    plain = s.context("are davis and mathew coming?", people)
    assert "PATH P" not in plain                 # non-traversal: no pairwise


def test_scope_round_trips_through_record_turn():
    e = make_engine()
    win, _ = next_month_ingest(e, "Monu", "nikah is on the 12th")
    s = synth(e)
    prep = s.prepare("anything coming up next month?")
    e.record_turn("anything coming up next month?", "the nikah",
                  prep.scope.to_json())
    stored = json.loads(e.recent_turns()[-1]["scope"])
    assert stored["window"] == [win.start, win.end]
    assert stored["entities"] == []


# ---------------- day_delta_phrase (invariant 11, future twin) ----------------

def test_day_delta_phrase_buckets_both_directions():
    e = make_engine()
    t = dt.date(2026, 7, 21)
    say = lambda d: e.day_delta_phrase(d, today=t)  # noqa: E731
    assert say("2026-07-21") == "today"
    assert say("2026-07-22") == "tomorrow"
    assert say("2026-07-20") == "yesterday"
    assert say("2026-07-26") == "in 5d"
    assert say("2026-08-12") == "in 3w"           # 22d -> rounds to 3w
    assert say("2026-09-25") == "in 2mo"          # 66d
    assert say("2026-05-21") == "2mo ago"         # 61d back


def test_window_lines_carry_the_precomputed_distance():
    e = make_engine()
    win, d = next_month_ingest(e, "Monu", "nikah is on the 12th")
    ctx = synth(e).context("anything coming up next month?", [], win)
    line = next(l for l in ctx.splitlines() if "nikah" in l)
    assert f"({e.day_delta_phrase(d)})" in line


# ---------------- the 2026-07-21 dental trace: three fixes ----------------
# The bot said "dental appointment coming up this Thursday, July 24th" —
# 2026-07-24 is a FRIDAY. Three independent defects, three pins:
# (1) no rendered date carried its weekday, so the model derived one (badly);
# (2) "next Friday (not this week, next week)" had no anchor for the
#     following week's Friday — this/next collapsed onto one date;
# (3) the window context flattened the two clocks (happens-then vs told-then)
#     into one unlabeled list, so a prospective question drowned in told rows.

def test_this_and_next_weekday_are_distinct_calendar_weeks():
    """Said on Tuesday 2026-07-21: 'this friday' is 07-24 (current Mon-Sun
    week), 'next friday' is 07-31 (the following week). Both listed, so the
    user's own disambiguation selects."""
    from relation_os.extract import _relative_day_map, date_anchors
    m = _relative_day_map(TODAY)
    assert m["this friday"] == dt.date(2026, 7, 24)
    assert m["next friday"] == dt.date(2026, 7, 31)
    assert m["last friday"] == dt.date(2026, 7, 17)   # strictly-before kept
    # the extraction prompt offers all three anchors
    a = date_anchors(dt.datetime(2026, 7, 21, 14, 5).timestamp())
    assert "this Friday=2026-07-24, next Friday=2026-07-31" in a
    # ...and the read path inherits the split through the shared calendar
    assert find_window("next friday?", TODAY) == DateWindow(
        "2026-07-31", "2026-07-31")
    assert find_window("this friday?", TODAY) == DateWindow(
        "2026-07-24", "2026-07-24")


def test_event_suffix_carries_precomputed_weekday_label():
    """Every rendered @date names its own weekday — the model copies 'Fri',
    it never derives Thursday from 2026-07-24 (invariant 11)."""
    e = make_engine()
    e.ingest("person: user; hea: has a dental appointment @2026-07-24")
    r = e.con.execute("SELECT * FROM fact WHERE text like '%dental%'").fetchone()
    from relation_os.cli import event_suffix
    assert event_suffix(r) == " @2026-07-24 (Fri 24 Jul)"


def test_yearly_fact_never_shows_the_stored_years_weekday():
    """1990-08-12 was a Sunday; the 2026 occurrence is a Wednesday. A yearly
    line labels month+day only — a stored-year weekday would be confidently
    wrong every year."""
    e = make_engine()
    e.ingest("person: Asha; fam: birthday @1990-08-12 !yearly")
    r = e.con.execute("SELECT * FROM fact WHERE text='birthday'").fetchone()
    from relation_os.cli import event_suffix
    assert event_suffix(r) == " @1990-08-12 (yearly on 12 Aug)"
    # ...the occurrence's own weekday appears on window lines instead
    win = DateWindow("2026-08-01", "2026-08-31")
    ctx = synth(e)._window_lines(win, [], "")
    line = next(l for l in ctx.splitlines() if "birthday" in l)
    # The weekday is the claim; "in …"/"… ago" depends on the real clock (this
    # once asserted "in " and started failing the day Aug 2026 passed).
    assert "(Wed 12 Aug, " in line


def test_window_context_labels_the_two_clocks_separately():
    """happens-then vs told-then stay distinguishable blocks: which clock a
    question means is its intent, and the model can only select if the arms
    are labeled — never phrase-sniffed into a clipped window."""
    e = make_engine()
    e.ingest("person: user; wrk: item was gone from voicestack")  # told today
    tomorrow = (e.today_date() + dt.timedelta(days=1)).isoformat()
    e.ingest(f"person: user; hea: has a dental appointment @{tomorrow}")
    t = e.today_date()
    win = DateWindow(t.isoformat(), (t + dt.timedelta(days=6)).isoformat())

    ctx = synth(e)._window_lines(win, [], "")
    dated, _, saved = ctx.partition("# saved within")
    assert "# dated within" in dated
    assert "dental appointment" in dated and "(tomorrow)" in dated
    assert "item was gone" in saved and "item was gone" not in dated
    assert "recorded then; NOT events happening then" in saved


def test_told_arm_is_capped_below_the_dated_arm():
    """An active journal saves more than it schedules: told rows must never
    crowd dated rows out of the window budget."""
    from relation_os.answer import WINDOW_TOLD_K, WINDOW_TOP_K
    assert WINDOW_TOLD_K < WINDOW_TOP_K
    e = make_engine()
    for i in range(WINDOW_TOLD_K + 4):
        e.ingest(f"person: user; int: random thought number {i}")
    today = e.today_date().isoformat()
    rows = e.facts_in_window(today, today, told_cap=WINDOW_TOLD_K)
    assert len([1 for _, wd in rows if wd is None]) == WINDOW_TOLD_K


def test_prompt_pins_weekday_copy_and_two_clock_rules():
    from relation_os.answer import PROMPT
    assert "Never derive a weekday from a yyyy-mm-dd date" in PROMPT
    assert "copy the (Ddd D Mon) label" in PROMPT
    assert "Never present a saved-line" in PROMPT
    assert "events HAPPENING in that period" in PROMPT
