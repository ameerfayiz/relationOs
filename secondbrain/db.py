"""Storage layer. Single SQLite file: graph tables + FTS5 + vector blobs.

Design invariants:
- Append-only: facts are never rewritten, only status-flipped.
- Every fact carries provenance (source note id).
- Embeddings stored as 256-dim float32 blobs; swap EMBED_DIM freely.
"""
from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass

EMBED_DIM = 256

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

-- The entity table (named `person` for historical reasons; holds every node
-- kind). kind='self' is the one reserved row: the note-taker, id 0, seeded
-- below — extraction and ER must never create or match it (invariant 10).
CREATE TABLE IF NOT EXISTS person(
  id INTEGER PRIMARY KEY,
  canonical_name TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'person'
       CHECK(kind IN ('person','org','place','event','group','self')),
  importance REAL NOT NULL DEFAULT 1.0,
  created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS alias(
  person_id INTEGER NOT NULL REFERENCES person(id),
  name TEXT NOT NULL,
  phonetic_key TEXT NOT NULL,
  UNIQUE(person_id, name)
);
CREATE INDEX IF NOT EXISTS alias_phon ON alias(phonetic_key);

CREATE TABLE IF NOT EXISTS note(
  id INTEGER PRIMARY KEY,
  raw_transcript TEXT NOT NULL,
  created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS fact(
  id INTEGER PRIMARY KEY,
  person_id INTEGER NOT NULL REFERENCES person(id),
  text TEXT NOT NULL,
  category TEXT NOT NULL CHECK(category IN ('fam','wrk','hea','int','pre','evt')),
  event_date TEXT,              -- ISO yyyy-mm-dd or NULL
  event_time TEXT,              -- ISO HH:MM or NULL (only meaningful with event_date)
  recurrence TEXT,              -- 'yearly' or NULL; briefing scores distance to
                                -- the NEAREST occurrence, so birthdays never age out
  is_loop INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'active',   -- active|resolved|stale
  supersedes_fact_id INTEGER REFERENCES fact(id),  -- this fact corrects that one
  source_note_id INTEGER NOT NULL REFERENCES note(id),
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS fact_person ON fact(person_id, status);

-- Edges carry the same provenance guarantee as facts (invariant 2): every
-- edge can answer "why does it think this?". attrs is a small JSON object
-- (whitelisted keys: role, since, date) for "works_at as engineer since 2024"
-- and dated met_at edges — first sighting wins, later duplicates are ignored.
-- status mirrors fact.status: a wrong edge is retracted, never deleted, so
-- "why did it once think this?" stays answerable. Every read path filters
-- status='active' — see engine._ADJ_SQL / edges_within / slice.
CREATE TABLE IF NOT EXISTS edge(
  person_a INTEGER NOT NULL REFERENCES person(id),
  person_b INTEGER NOT NULL REFERENCES person(id),
  relation TEXT NOT NULL,
  attrs TEXT,                                   -- JSON or NULL
  status TEXT NOT NULL DEFAULT 'active',        -- active|stale
  source_note_id INTEGER REFERENCES note(id),
  retracted_note_id INTEGER REFERENCES note(id),   -- the note that corrected it
  created_at REAL,
  UNIQUE(person_a, person_b, relation)
);

CREATE TABLE IF NOT EXISTS contact(             -- other people's shared channels
  id INTEGER PRIMARY KEY,
  person_id INTEGER NOT NULL REFERENCES person(id),
  channel TEXT NOT NULL,                        -- phone|email|handle|other
  value TEXT NOT NULL,
  source_note_id INTEGER NOT NULL REFERENCES note(id),
  created_at REAL NOT NULL,
  UNIQUE(person_id, channel, value)
);

CREATE TABLE IF NOT EXISTS gift(                -- exchange log: never re-gift
  id INTEGER PRIMARY KEY,
  person_id INTEGER NOT NULL REFERENCES person(id),
  item TEXT NOT NULL,
  direction TEXT NOT NULL DEFAULT 'given' CHECK(direction IN ('given','received')),
  occasion TEXT,
  event_date TEXT,                              -- ISO yyyy-mm-dd or NULL
  source_note_id INTEGER NOT NULL REFERENCES note(id),
  created_at REAL NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS fact_fts USING fts5(
  text, content='fact', content_rowid='id'
);
CREATE TRIGGER IF NOT EXISTS fact_ai AFTER INSERT ON fact BEGIN
  INSERT INTO fact_fts(rowid, text) VALUES (new.id, new.text);
END;

CREATE TABLE IF NOT EXISTS fact_vec(
  fact_id INTEGER PRIMARY KEY REFERENCES fact(id),
  embedding BLOB NOT NULL
);

CREATE TABLE IF NOT EXISTS media(
  id INTEGER PRIMARY KEY,
  person_id INTEGER NOT NULL REFERENCES person(id),
  kind TEXT NOT NULL DEFAULT 'photo',
  local_path TEXT NOT NULL,
  tg_file_id TEXT,                                -- Telegram file_id: resend without re-upload
  caption TEXT,
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS media_person ON media(person_id);

CREATE TABLE IF NOT EXISTS er_log(          -- calibration data for §5 weights
  id INTEGER PRIMARY KEY,
  mention TEXT, candidate_person INTEGER, s_name REAL, s_phon REAL,
  s_ctx REAL, p REAL, decision TEXT, created_at REAL
);

-- A note with an ambiguous reference is retained for provenance but is not
-- ingested until the user chooses a concrete existing entity.  This is
-- deliberately separate from ER's pending duplicate confirmation: no
-- speculative person is created for a contextual phrase such as "Disha's
-- father".
CREATE TABLE IF NOT EXISTS pending_reference(
  id INTEGER PRIMARY KEY,
  note_id INTEGER NOT NULL REFERENCES note(id),
  reference TEXT NOT NULL,
  candidate_ids TEXT NOT NULL,       -- JSON integer list, frozen for this prompt
  bindings TEXT NOT NULL DEFAULT '{}',
  status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','resolved','completed')),
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS pending_reference_note ON pending_reference(note_id, status);
"""


@dataclass
class Person:
    id: int
    canonical_name: str
    importance: float


# Additive column migrations for DBs created before the column existed.
# CREATE TABLE IF NOT EXISTS is a no-op on an existing table, so new columns
# must be ALTERed in. Append-only: never drop or rewrite.
MIGRATIONS = [
    ("fact", "event_time", "ALTER TABLE fact ADD COLUMN event_time TEXT"),
    ("person", "kind",
     "ALTER TABLE person ADD COLUMN kind TEXT NOT NULL DEFAULT 'person'"),
    ("fact", "recurrence", "ALTER TABLE fact ADD COLUMN recurrence TEXT"),
    ("edge", "attrs", "ALTER TABLE edge ADD COLUMN attrs TEXT"),
    ("edge", "source_note_id",
     "ALTER TABLE edge ADD COLUMN source_note_id INTEGER REFERENCES note(id)"),
    ("edge", "created_at", "ALTER TABLE edge ADD COLUMN created_at REAL"),
    ("fact", "supersedes_fact_id",
     "ALTER TABLE fact ADD COLUMN supersedes_fact_id INTEGER REFERENCES fact(id)"),
    ("edge", "status",
     "ALTER TABLE edge ADD COLUMN status TEXT NOT NULL DEFAULT 'active'"),
    ("edge", "retracted_note_id",
     "ALTER TABLE edge ADD COLUMN retracted_note_id INTEGER REFERENCES note(id)"),
]


def migrate(con: sqlite3.Connection) -> None:
    for table, column, ddl in MIGRATIONS:
        cols = {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}
        if column not in cols:
            con.execute(ddl)
    con.commit()


SELF_ID = 0     # the note-taker's reserved node; seeded once, never resolved by ER


def connect(path: str = ":memory:", check_same_thread: bool = True) -> sqlite3.Connection:
    con = sqlite3.connect(path, check_same_thread=check_same_thread)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    migrate(con)
    con.execute(
        "INSERT OR IGNORE INTO person(id, canonical_name, kind, importance, created_at)"
        " VALUES(?, 'me', 'self', 1.0, 0)", (SELF_ID,))
    con.commit()
    return con


def now() -> float:
    return time.time()
