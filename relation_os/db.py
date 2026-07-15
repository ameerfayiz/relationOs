"""Storage layer. Single SQLite file: graph tables + FTS5 + vector blobs.

Design invariants:
- Append-only: facts are never rewritten, only status-flipped.
- Every fact carries provenance (source note id).
- Embeddings stored as 256-dim float32 blobs; swap EMBED_DIM freely.
- Multi-tenant: every graph row belongs to a tenant keyed by Telegram
  sender id (or "cli" for local tooling). Each tenant has its own reserved
  SELF node (kind='self').
"""
from __future__ import annotations

import os
import sqlite3
import time
from dataclasses import dataclass

EMBED_DIM = 256

# Reserved for the first tenant seeded in a fresh DB so existing tests and
# slice formats that historically assumed SELF_ID==0 keep working for the
# default "cli" (or first Telegram) namespace. Later tenants get an auto id.
DEFAULT_SELF_ID = 0

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

-- One row per Telegram sender (or 'cli'). Auto-provisioned on first use.
CREATE TABLE IF NOT EXISTS tenant(
  id INTEGER PRIMARY KEY,
  telegram_user_id TEXT NOT NULL UNIQUE,
  created_at REAL NOT NULL
);

-- The entity table (named `person` for historical reasons; holds every node
-- kind). kind='self' is reserved per tenant: the note-taker — extraction and
-- ER must never create or match it (invariant 10). Person ids are globally
-- unique; tenant_id scopes every query.
CREATE TABLE IF NOT EXISTS person(
  id INTEGER PRIMARY KEY,
  tenant_id INTEGER NOT NULL REFERENCES tenant(id),
  canonical_name TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'person'
       CHECK(kind IN ('person','org','place','event','group','self')),
  importance REAL NOT NULL DEFAULT 1.0,
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS person_tenant ON person(tenant_id);
CREATE UNIQUE INDEX IF NOT EXISTS person_tenant_self
  ON person(tenant_id) WHERE kind='self';

CREATE TABLE IF NOT EXISTS alias(
  tenant_id INTEGER NOT NULL REFERENCES tenant(id),
  person_id INTEGER NOT NULL REFERENCES person(id),
  name TEXT NOT NULL,
  phonetic_key TEXT NOT NULL,
  UNIQUE(person_id, name)
);
CREATE INDEX IF NOT EXISTS alias_phon ON alias(phonetic_key);
CREATE INDEX IF NOT EXISTS alias_tenant ON alias(tenant_id);

CREATE TABLE IF NOT EXISTS note(
  id INTEGER PRIMARY KEY,
  tenant_id INTEGER NOT NULL REFERENCES tenant(id),
  raw_transcript TEXT NOT NULL,
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS note_tenant ON note(tenant_id);

CREATE TABLE IF NOT EXISTS fact(
  id INTEGER PRIMARY KEY,
  tenant_id INTEGER NOT NULL REFERENCES tenant(id),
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
CREATE INDEX IF NOT EXISTS fact_tenant ON fact(tenant_id, status);

-- A fact may describe a shared event/claim: both spouses' wedding date, the
-- people at a meeting, co-founders of a company, and so on. `fact.person_id`
-- remains its primary subject for compatibility; this table records every
-- participant, including that primary subject, at ingest time. Participant
-- rows inherit their fact's status, so they are never separately deleted or
-- rewritten.
CREATE TABLE IF NOT EXISTS fact_participant(
  tenant_id INTEGER NOT NULL REFERENCES tenant(id),
  fact_id INTEGER NOT NULL REFERENCES fact(id),
  person_id INTEGER NOT NULL REFERENCES person(id),
  role TEXT,
  source_note_id INTEGER NOT NULL REFERENCES note(id),
  created_at REAL NOT NULL,
  PRIMARY KEY(fact_id, person_id)
);
CREATE INDEX IF NOT EXISTS fact_participant_person
  ON fact_participant(tenant_id, person_id, fact_id);

-- Edges carry the same provenance guarantee as facts (invariant 2): every
-- edge can answer "why does it think this?". attrs is a small JSON object
-- (whitelisted keys: role, since, date) for "works_at as engineer since 2024"
-- and dated met_at edges — first sighting wins, later duplicates are ignored.
-- status mirrors fact.status: a wrong edge is retracted, never deleted, so
-- "why did it once think this?" stays answerable. Every read path filters
-- status='active' — see engine._ADJ_SQL / edges_within / slice.
CREATE TABLE IF NOT EXISTS edge(
  tenant_id INTEGER NOT NULL REFERENCES tenant(id),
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
CREATE INDEX IF NOT EXISTS edge_tenant ON edge(tenant_id, status);

CREATE TABLE IF NOT EXISTS contact(             -- other people's shared channels
  id INTEGER PRIMARY KEY,
  tenant_id INTEGER NOT NULL REFERENCES tenant(id),
  person_id INTEGER NOT NULL REFERENCES person(id),
  channel TEXT NOT NULL,                        -- phone|email|handle|other
  value TEXT NOT NULL,
  source_note_id INTEGER NOT NULL REFERENCES note(id),
  created_at REAL NOT NULL,
  UNIQUE(person_id, channel, value)
);
CREATE INDEX IF NOT EXISTS contact_tenant ON contact(tenant_id);

CREATE TABLE IF NOT EXISTS gift(                -- exchange log: never re-gift
  id INTEGER PRIMARY KEY,
  tenant_id INTEGER NOT NULL REFERENCES tenant(id),
  person_id INTEGER NOT NULL REFERENCES person(id),
  item TEXT NOT NULL,
  direction TEXT NOT NULL DEFAULT 'given' CHECK(direction IN ('given','received')),
  occasion TEXT,
  event_date TEXT,                              -- ISO yyyy-mm-dd or NULL
  source_note_id INTEGER NOT NULL REFERENCES note(id),
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS gift_tenant ON gift(tenant_id);

CREATE VIRTUAL TABLE IF NOT EXISTS fact_fts USING fts5(
  text, content='fact', content_rowid='id'
);
CREATE TRIGGER IF NOT EXISTS fact_ai AFTER INSERT ON fact BEGIN
  INSERT INTO fact_fts(rowid, text) VALUES (new.id, new.text);
END;

CREATE TABLE IF NOT EXISTS fact_vec(
  fact_id INTEGER PRIMARY KEY REFERENCES fact(id),
  tenant_id INTEGER NOT NULL REFERENCES tenant(id),
  embedding BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS fact_vec_tenant ON fact_vec(tenant_id);

CREATE TABLE IF NOT EXISTS media(
  id INTEGER PRIMARY KEY,
  tenant_id INTEGER NOT NULL REFERENCES tenant(id),
  person_id INTEGER NOT NULL REFERENCES person(id),
  kind TEXT NOT NULL DEFAULT 'photo',
  local_path TEXT NOT NULL,
  tg_file_id TEXT,                                -- Telegram file_id: resend without re-upload
  caption TEXT,
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS media_person ON media(person_id);
CREATE INDEX IF NOT EXISTS media_tenant ON media(tenant_id);

CREATE TABLE IF NOT EXISTS er_log(          -- calibration data for §5 weights
  id INTEGER PRIMARY KEY,
  tenant_id INTEGER NOT NULL REFERENCES tenant(id),
  mention TEXT, candidate_person INTEGER, s_name REAL, s_phon REAL,
  s_ctx REAL, p REAL, decision TEXT, created_at REAL
);
CREATE INDEX IF NOT EXISTS er_log_tenant ON er_log(tenant_id);

-- A note with an ambiguous reference is retained for provenance but is not
-- ingested until the user chooses a concrete existing entity.  This is
-- deliberately separate from ER's pending duplicate confirmation: no
-- speculative person is created for a contextual phrase such as "Disha's
-- father".
CREATE TABLE IF NOT EXISTS pending_reference(
  id INTEGER PRIMARY KEY,
  tenant_id INTEGER NOT NULL REFERENCES tenant(id),
  note_id INTEGER NOT NULL REFERENCES note(id),
  reference TEXT NOT NULL,
  candidate_ids TEXT NOT NULL,       -- JSON integer list, frozen for this prompt
  bindings TEXT NOT NULL DEFAULT '{}',
  status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','resolved','completed')),
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS pending_reference_note ON pending_reference(note_id, status);
CREATE INDEX IF NOT EXISTS pending_reference_tenant ON pending_reference(tenant_id, status);
"""


@dataclass
class Person:
    id: int
    canonical_name: str
    importance: float


# Additive column migrations for DBs created before the column existed.
# CREATE TABLE IF NOT EXISTS is a no-op on an existing table, so new columns
# must be ALTERed in. Append-only: never drop or rewrite.
# tenant_id is NOT migrated here — a pre-tenant DB must be deleted (reset_db).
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

LEGACY_ERROR = (
    "This SQLite file is a pre-multi-tenant relation_os database. "
    "Multi-user support requires a clean start. Delete the DB file "
    "(and optionally the media/ directory), or call relation_os.db.reset_db(path)."
)


def migrate(con: sqlite3.Connection) -> None:
    for table, column, ddl in MIGRATIONS:
        cols = {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}
        if column not in cols:
            con.execute(ddl)
    con.commit()


# Back-compat alias: the first tenant's SELF is usually id 0. Prefer
# Engine.self_id — later tenants each have their own SELF row at another id.
SELF_ID = DEFAULT_SELF_ID


def _is_legacy_db(con: sqlite3.Connection) -> bool:
    """True when an untenanted person table already exists on this connection."""
    tables = {r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    if "person" not in tables:
        return False
    cols = {r["name"] for r in con.execute("PRAGMA table_info(person)")}
    return "tenant_id" not in cols


def reset_db(path: str, media_dir: str | None = None) -> None:
    """Delete a DB file (+ WAL/SHM sidecars) and optionally a media directory.

    Explicit only — never invoked implicitly by connect(). Use this for the
    clean-start cutover to multi-tenant schema.
    """
    if path and path != ":memory:":
        for suffix in ("", "-wal", "-shm"):
            p = path + suffix
            if os.path.exists(p):
                os.remove(p)
    if media_dir and os.path.isdir(media_dir):
        for root, dirs, files in os.walk(media_dir, topdown=False):
            for name in files:
                os.remove(os.path.join(root, name))
            for name in dirs:
                os.rmdir(os.path.join(root, name))


def connect(path: str = ":memory:", check_same_thread: bool = True) -> sqlite3.Connection:
    con = sqlite3.connect(path, check_same_thread=check_same_thread)
    con.row_factory = sqlite3.Row
    if _is_legacy_db(con):
        con.close()
        raise RuntimeError(LEGACY_ERROR)
    con.executescript(SCHEMA)
    migrate(con)
    # SELF is NOT seeded here — ensure_tenant() creates one SELF per tenant.
    return con


def ensure_tenant(con: sqlite3.Connection, telegram_user_id: str | int) -> int:
    """Return tenant id for this Telegram sender, creating + seeding SELF if new.

    telegram_user_id is stored as text so CLI can use the literal 'cli'.
    The first SELF row in a fresh DB is forced to id=0 (DEFAULT_SELF_ID) so
    existing tests and docs stay coherent; later tenants get an auto id.
    """
    uid = str(telegram_user_id)
    row = con.execute(
        "SELECT id FROM tenant WHERE telegram_user_id=?", (uid,)).fetchone()
    if row:
        return row["id"]
    tid = con.execute(
        "INSERT INTO tenant(telegram_user_id, created_at) VALUES(?,?)",
        (uid, now())).lastrowid
    # One reserved SELF node per tenant (invariant 10).
    taken = con.execute("SELECT 1 FROM person WHERE id=?",
                        (DEFAULT_SELF_ID,)).fetchone()
    if taken is None:
        con.execute(
            "INSERT INTO person(id, tenant_id, canonical_name, kind, importance, created_at)"
            " VALUES(?, ?, 'me', 'self', 1.0, 0)", (DEFAULT_SELF_ID, tid))
    else:
        con.execute(
            "INSERT INTO person(tenant_id, canonical_name, kind, importance, created_at)"
            " VALUES(?, 'me', 'self', 1.0, 0)", (tid,))
    con.commit()
    return tid


def tenant_self_id(con: sqlite3.Connection, tenant_id: int) -> int:
    row = con.execute(
        "SELECT id FROM person WHERE tenant_id=? AND kind='self'",
        (tenant_id,)).fetchone()
    if row is None:
        raise RuntimeError(f"tenant {tenant_id} has no SELF row — call ensure_tenant")
    return row["id"]


def now() -> float:
    return time.time()
