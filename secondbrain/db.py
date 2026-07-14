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

CREATE TABLE IF NOT EXISTS person(
  id INTEGER PRIMARY KEY,
  canonical_name TEXT NOT NULL,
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
  is_loop INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'active',   -- active|resolved|stale
  source_note_id INTEGER NOT NULL REFERENCES note(id),
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS fact_person ON fact(person_id, status);

CREATE TABLE IF NOT EXISTS edge(
  person_a INTEGER NOT NULL REFERENCES person(id),
  person_b INTEGER NOT NULL REFERENCES person(id),
  relation TEXT NOT NULL,
  UNIQUE(person_a, person_b, relation)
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
]


def migrate(con: sqlite3.Connection) -> None:
    for table, column, ddl in MIGRATIONS:
        cols = {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}
        if column not in cols:
            con.execute(ddl)
    con.commit()


def connect(path: str = ":memory:", check_same_thread: bool = True) -> sqlite3.Connection:
    con = sqlite3.connect(path, check_same_thread=check_same_thread)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    migrate(con)
    return con


def now() -> float:
    return time.time()
