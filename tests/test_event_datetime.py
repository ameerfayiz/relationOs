"""Pins event date/time handling: normalization, storage, scoring, slice format."""
import re
import sqlite3
import time

import pytest

from relation_os import db
from relation_os.cli import slice_entity
from relation_os.engine import Engine
from tests.conftest import make_engine
from relation_os.extract import RuleExtractor, normalize_event
from relation_os.llm_extract import PROMPT, LLMExtractor


def engine():
    return make_engine()


# ---- boundary guard: model output is untrusted ----
@pytest.mark.parametrize("raw,expect", [
    ("2026-07-06", ("2026-07-06", None)),
    ("2026-07-06 16:00", ("2026-07-06", "16:00")),      # time riding in date field
    ("2026-07-06T16:00:00", ("2026-07-06", "16:00")),
    ("last Monday", (None, None)),                       # unresolved relative date
    ("next month", (None, None)),
    ("2026-02-31", (None, None)),                        # not a real calendar day
    ("", (None, None)),
    (None, (None, None)),
    (123, (None, None)),                                 # wrong type entirely
])
def test_normalize_event_date(raw, expect):
    assert normalize_event(raw) == expect


@pytest.mark.parametrize("raw,expect", [
    ("16:00", "16:00"), ("4pm", "16:00"), ("4 PM", "16:00"),
    ("4:30 p.m.", "16:30"), ("09:05", "09:05"), ("12am", "00:00"),
    ("12pm", "12:00"), ("25:00", None), ("teatime", None), (None, None),
])
def test_normalize_event_time(raw, expect):
    assert normalize_event("2026-07-06", raw)[1] == expect


def test_time_without_date_is_dropped():
    """A bare time has nothing to anchor to; event_time is meaningless alone."""
    assert normalize_event(None, "16:00") == (None, None)


# ---- the bug that started this: a bad event_date must not brick briefings ----
def test_unparseable_event_date_does_not_break_briefing():
    eng = engine()
    eng.ingest("person: Rashid; evt: coffee catchup")
    eng.con.execute("UPDATE fact SET event_date='last Monday' WHERE id=1")
    assert len(eng.briefing("Rashid")) == 1        # scores, does not raise


def test_ingest_never_persists_unparseable_event_date(monkeypatch):
    """Even if the model emits junk, it is normalized to NULL before insert."""
    eng = make_engine(extractor=LLMExtractor(provider="groq", api_key="k"))
    monkeypatch.setattr(LLMExtractor, "_call", lambda self, p: (
        '{"people":[{"mention":"Rashid","aliases":[]}],'
        '"facts":[{"person":"Rashid","text":"met for coffee","category":"evt",'
        '"event_date":"last Monday at 4pm","event_time":"whenever"}],'
        '"open_loops":[],"edges":[]}'))
    eng.ingest("met rashid")
    row = eng.con.execute("SELECT event_date, event_time FROM fact").fetchone()
    assert (row["event_date"], row["event_time"]) == (None, None)
    assert eng.briefing("Rashid")                  # still glanceable


# ---- round trip: "last Monday at 4 pm" ----
def test_ingest_stores_date_and_time():
    eng = engine()
    eng.ingest("person: Rashid; evt: met for coffee @2026-07-06 16:00")
    row = eng.con.execute("SELECT event_date, event_time FROM fact").fetchone()
    assert (row["event_date"], row["event_time"]) == ("2026-07-06", "16:00")


def test_slice_renders_date_and_time():
    eng = engine()
    eng.ingest("person: Rashid; evt: met for coffee @2026-07-06 16:00")
    eng.ingest("person: Rashid; evt: dentist @2026-08-01")
    lines = slice_entity(eng, "Rashid")
    assert "@2026-07-06 16:00" in lines
    # date-only event carries no time suffix (the trailing (…ago) age may follow).
    assert re.search(r"@2026-08-01(?! \d\d:\d\d)", lines)


def test_prompt_carries_precomputed_calendar():
    """'last Monday' is unresolvable from a bare date, and models get day-of-week
    arithmetic wrong even when given the weekday. The prompt ships the calendar."""
    import datetime
    from relation_os.extract import RELATIONS, date_anchors
    p = PROMPT.format(anchors=date_anchors(
        datetime.datetime(2026, 7, 14).timestamp()), text="x",
        relations=", ".join(sorted(RELATIONS)))
    assert "today=2026-07-14 (Tuesday)" in p
    assert "last Monday=2026-07-13" in p


# ---- migration: existing DBs predate event_time ----
def test_migration_adds_event_time_to_legacy_db(tmp_path):
    path = str(tmp_path / "legacy.db")
    con = sqlite3.connect(path)
    con.executescript(db.SCHEMA.replace(
        "  event_time TEXT,              -- ISO HH:MM or NULL (only meaningful with event_date)\n", ""))
    con.commit()
    con.close()
    assert "event_time" not in {r[1] for r in
                                sqlite3.connect(path).execute("PRAGMA table_info(fact)")}

    con = db.connect(path, upgrade=True)            # migration 1 adopts the file
    assert "event_time" in {r["name"] for r in con.execute("PRAGMA table_info(fact)")}
    from tests.conftest import make_engine
    eng = make_engine(con=con)
    eng.ingest("person: Rashid; evt: coffee @2026-07-06 16:00")
    assert con.execute("SELECT event_time FROM fact").fetchone()["event_time"] == "16:00"


def test_pre_tenant_db_is_rejected(tmp_path):
    """Clean-start gate: an untenanted person table must not open silently."""
    path = str(tmp_path / "old.db")
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE person(id INTEGER PRIMARY KEY, canonical_name TEXT)")
    con.commit()
    con.close()
    import pytest
    with pytest.raises(RuntimeError, match="pre-multi-tenant"):
        db.connect(path)
