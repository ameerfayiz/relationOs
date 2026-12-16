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
# Row status vocabularies (schema comments: fact active|resolved|stale, edge
# active|stale). Every read path filters status='active', so a status outside
# these is a row no reader will ever see.
FACT_STATUSES = ("active", "resolved", "stale")
EDGE_STATUSES = ("active", "stale")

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

-- The entity table: holds every node kind (person | org | place | event |
-- group | self). kind='self' is reserved per tenant: the note-taker —
-- extraction and ER must never create or match it (invariant 10). Entity ids
-- are globally unique; tenant_id scopes every query.
CREATE TABLE IF NOT EXISTS entity(
  id INTEGER PRIMARY KEY,
  tenant_id INTEGER NOT NULL REFERENCES tenant(id),
  canonical_name TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'person'
       CHECK(kind IN ('person','org','place','event','group','self')),
  importance REAL NOT NULL DEFAULT 1.0,
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS entity_tenant ON entity(tenant_id);
CREATE UNIQUE INDEX IF NOT EXISTS entity_tenant_self
  ON entity(tenant_id) WHERE kind='self';

CREATE TABLE IF NOT EXISTS alias(
  tenant_id INTEGER NOT NULL REFERENCES tenant(id),
  entity_id INTEGER NOT NULL REFERENCES entity(id),
  name TEXT NOT NULL,
  UNIQUE(entity_id, name)
);
CREATE INDEX IF NOT EXISTS alias_tenant ON alias(tenant_id);
-- Exact-name lookup (Engine._exact_candidates) runs per mention and per
-- imported row: without this it scans every alias of the tenant.
CREATE INDEX IF NOT EXISTS alias_tenant_lname ON alias(tenant_id, lower(name));

-- One row per (alias, token). Keying a whole alias on its FIRST token is what
-- this replaced: "Ma Clg Arun", "Ma Clg Sahala", ... all keyed to 'M', so the
-- label was indexed and the name was not, and no mention ever found them
-- (er.py §5). Tokens are indexed individually -- `key` is the per-token
-- metaphone blocking looks up -- and `df` over this table is what tells ER that
-- 'ma'/'clg' are labels and 'keerthana' is a name: measured per tenant, never
-- a hardcoded stopword list.
CREATE TABLE IF NOT EXISTS alias_token(
  tenant_id INTEGER NOT NULL REFERENCES tenant(id),
  entity_id INTEGER NOT NULL REFERENCES entity(id),
  name TEXT NOT NULL,                           -- the alias this token came from
  token TEXT NOT NULL,                          -- casefolded, script-agnostic
  key TEXT NOT NULL,                            -- metaphone(token), or token itself
  UNIQUE(entity_id, name, token)
);
CREATE INDEX IF NOT EXISTS alias_token_key ON alias_token(tenant_id, key);
CREATE INDEX IF NOT EXISTS alias_token_entity ON alias_token(tenant_id, entity_id);
CREATE INDEX IF NOT EXISTS alias_token_tok ON alias_token(tenant_id, token);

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
  entity_id INTEGER NOT NULL REFERENCES entity(id),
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
CREATE INDEX IF NOT EXISTS fact_entity ON fact(entity_id, status);
CREATE INDEX IF NOT EXISTS fact_tenant ON fact(tenant_id, status);
-- One entity's active facts (er.Corpus.ctx, per ER candidate): the tenant
-- equality would otherwise steer the planner onto fact_tenant, a tenant scan.
CREATE INDEX IF NOT EXISTS fact_tenant_entity ON fact(tenant_id, entity_id, status);

-- A fact may describe a shared event/claim: both spouses' wedding date, the
-- people at a meeting, co-founders of a company, and so on. `fact.entity_id`
-- remains its primary subject for compatibility; this table records every
-- participant, including that primary subject, at ingest time. Participant
-- rows inherit their fact's status, so they are never separately deleted or
-- rewritten.
CREATE TABLE IF NOT EXISTS fact_participant(
  tenant_id INTEGER NOT NULL REFERENCES tenant(id),
  fact_id INTEGER NOT NULL REFERENCES fact(id),
  entity_id INTEGER NOT NULL REFERENCES entity(id),
  role TEXT,
  source_note_id INTEGER NOT NULL REFERENCES note(id),
  created_at REAL NOT NULL,
  PRIMARY KEY(fact_id, entity_id)
);
CREATE INDEX IF NOT EXISTS fact_participant_entity
  ON fact_participant(tenant_id, entity_id, fact_id);

-- Edges carry the same provenance guarantee as facts (invariant 2): every
-- edge can answer "why does it think this?". attrs is a small JSON object
-- (whitelisted keys: role, since, date) for "works_at as engineer since 2024"
-- and dated met_at edges — first sighting wins, later duplicates are ignored.
-- status mirrors fact.status: a wrong edge is retracted, never deleted, so
-- "why did it once think this?" stays answerable. Every read path filters
-- status='active' — see engine._ADJ_SQL / edges_within / slice.
CREATE TABLE IF NOT EXISTS edge(
  tenant_id INTEGER NOT NULL REFERENCES tenant(id),
  entity_a INTEGER NOT NULL REFERENCES entity(id),
  entity_b INTEGER NOT NULL REFERENCES entity(id),
  relation TEXT NOT NULL,
  attrs TEXT,                                   -- JSON or NULL
  status TEXT NOT NULL DEFAULT 'active',        -- active|stale
  source_note_id INTEGER REFERENCES note(id),
  retracted_note_id INTEGER REFERENCES note(id),   -- the note that corrected it
  created_at REAL,
  UNIQUE(entity_a, entity_b, relation)
);
CREATE INDEX IF NOT EXISTS edge_tenant ON edge(tenant_id, status);

CREATE TABLE IF NOT EXISTS contact(             -- other people's shared channels
  id INTEGER PRIMARY KEY,
  tenant_id INTEGER NOT NULL REFERENCES tenant(id),
  entity_id INTEGER NOT NULL REFERENCES entity(id),
  channel TEXT NOT NULL,                        -- phone|email|handle|other
  value TEXT NOT NULL,
  source_note_id INTEGER NOT NULL REFERENCES note(id),
  created_at REAL NOT NULL,
  UNIQUE(entity_id, channel, value)
);
CREATE INDEX IF NOT EXISTS contact_tenant ON contact(tenant_id);

CREATE TABLE IF NOT EXISTS gift(                -- exchange log: never re-gift
  id INTEGER PRIMARY KEY,
  tenant_id INTEGER NOT NULL REFERENCES tenant(id),
  entity_id INTEGER NOT NULL REFERENCES entity(id),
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
  entity_id INTEGER NOT NULL REFERENCES entity(id),
  kind TEXT NOT NULL DEFAULT 'photo',
  local_path TEXT NOT NULL,
  tg_file_id TEXT,                                -- Telegram file_id: resend without re-upload
  caption TEXT,
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS media_entity ON media(entity_id);
CREATE INDEX IF NOT EXISTS media_tenant ON media(tenant_id);

CREATE TABLE IF NOT EXISTS er_log(          -- calibration data for §5 weights
  id INTEGER PRIMARY KEY,
  tenant_id INTEGER NOT NULL REFERENCES tenant(id),
  mention TEXT, candidate_entity INTEGER, s_name REAL, s_phon REAL,
  s_ctx REAL, p REAL, decision TEXT, created_at REAL
);
CREATE INDEX IF NOT EXISTS er_log_tenant ON er_log(tenant_id);

-- A note whose mention does not resolve to exactly one entity is retained for
-- provenance but is NOT ingested until the user chooses. Nothing speculative is
-- written: no entity, no fact, no alias. This is the ONE deferral mechanism the
-- server path uses -- for a contextual phrase ("Disha's father") and for an
-- ambiguous name alike. Materializing a duplicate first and offering to merge it
-- later is the alternative, and it loses: an unanswered chip leaves a junk node
-- behind forever, and that node then becomes the only candidate the NEXT note is
-- asked about.
CREATE TABLE IF NOT EXISTS pending_reference(
  id INTEGER PRIMARY KEY,
  tenant_id INTEGER NOT NULL REFERENCES tenant(id),
  note_id INTEGER NOT NULL REFERENCES note(id),
  reference TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'person',  -- entity kind to create if "someone else"
  candidate_ids TEXT NOT NULL,       -- JSON integer list, frozen for this prompt
  bindings TEXT NOT NULL DEFAULT '{}',
  status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','resolved','completed')),
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS pending_reference_note ON pending_reference(note_id, status);
CREATE INDEX IF NOT EXISTS pending_reference_tenant ON pending_reference(tenant_id, status);

-- Proactive briefing de-duplication (Phase 4.1): one row per fact per local day
-- it was pushed, so repeated /due-briefings polls never re-notify. Append-only.
CREATE TABLE IF NOT EXISTS notification_log(
  id INTEGER PRIMARY KEY,
  tenant_id INTEGER NOT NULL REFERENCES tenant(id),
  fact_id INTEGER NOT NULL REFERENCES fact(id),
  sent_date TEXT NOT NULL,                        -- tenant-local YYYY-MM-DD
  created_at REAL NOT NULL,
  UNIQUE(tenant_id, fact_id, sent_date)
);
CREATE INDEX IF NOT EXISTS notification_log_tenant
  ON notification_log(tenant_id, sent_date);

-- Conversational working memory for synthesis follow-ups ("how do you
-- know?"). One row per Q/A exchange; readers apply a TTL — this is a
-- follow-up window, not a transcript archive. Session state, not graph:
-- deliberately absent from /export (a restore starts a new conversation)
-- but present in _WIPE_ORDER (a wipe leaves nothing behind).
CREATE TABLE IF NOT EXISTS conversation_turn(
  id INTEGER PRIMARY KEY,
  tenant_id INTEGER NOT NULL REFERENCES tenant(id),
  question TEXT NOT NULL,
  answer TEXT NOT NULL,
  scope TEXT,               -- resolved QueryScope JSON (ids + window) the
                            -- answer was built from; what a follow-up inherits
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS conversation_turn_tenant
  ON conversation_turn(tenant_id, id);

-- Process-wide store metadata (not tenant-scoped). meta('embedder') records the
-- tag of the embedder that produced every fact_vec blob; vectors from different
-- embedders are not comparable, so a tag change triggers a re-embed backfill
-- (embed.reconcile_embedder). One embedder space per database file.
CREATE TABLE IF NOT EXISTS meta(
  key TEXT PRIMARY KEY,
  value TEXT
);
"""


@dataclass
class Entity:
    id: int
    canonical_name: str
    importance: float


# Additive column migrations for DBs created before the column existed.
# CREATE TABLE IF NOT EXISTS is a no-op on an existing table, so new columns
# must be ALTERed in. Append-only: never drop or rewrite.
# tenant_id is NOT migrated here — a pre-tenant DB must be deleted (reset_db).
MIGRATIONS = [
    ("fact", "event_time", "ALTER TABLE fact ADD COLUMN event_time TEXT"),
    ("entity", "kind",
     "ALTER TABLE entity ADD COLUMN kind TEXT NOT NULL DEFAULT 'person'"),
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
    # Per-tenant IANA timezone (stdlib zoneinfo). NULL = server-local, so every
    # pinned date/math test stays byte-identical.
    ("tenant", "tz", "ALTER TABLE tenant ADD COLUMN tz TEXT"),
    # Fellegi-Sunter token evidence, in bits — the signal the ER decision now
    # rides on. s_name/s_phon stay for continuity of the calibration history.
    ("er_log", "bits", "ALTER TABLE er_log ADD COLUMN bits REAL"),
    # The kind to create when the user answers a parked reference with "someone
    # else". Rows written before this default to 'person', which is what every
    # pre-existing parked row already meant.
    ("pending_reference", "kind",
     "ALTER TABLE pending_reference ADD COLUMN kind TEXT NOT NULL DEFAULT 'person'"),
    # The resolved query scope (entity ids + date window, JSON) an answer was
    # built from. A follow-up inherits THIS — the anchors actually reasoned
    # about — never a re-detection over the answer's prose, where one roster
    # reply ("dinner with om prakash, davis, …") minted ten anchors. NULL
    # (pre-migration rows) falls back to prose detection for the row's TTL.
    ("conversation_turn", "scope",
     "ALTER TABLE conversation_turn ADD COLUMN scope TEXT"),
]

# Subtractive migrations: DDL that runs while the column is still PRESENT.
# `alias.phonetic_key` was the first-token metaphone blocking key. `alias_token.
# key` replaced it per-token (that first-token key is what bucketed all 20
# "Ma Clg …" contacts under 'M'), after which nothing read the column — export
# selected it only to hand it back to import, and the `alias_phon` index served
# zero queries. A NOT NULL column next to an index named `alias_phon` reads like
# the blocking key it stopped being, which is how the label bug gets wired back
# in. Phonetics live entirely in er.token_key now.
# SQLite refuses DROP COLUMN while an index covers it, so order matters (>=3.35).
DROP_MIGRATIONS = [
    ("alias", "phonetic_key", (
        "DROP INDEX IF EXISTS alias_phon",
        "ALTER TABLE alias DROP COLUMN phonetic_key",
    )),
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
    for table, column, ddls in DROP_MIGRATIONS:
        cols = {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}
        if column in cols:
            for ddl in ddls:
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


# Rename for DBs created before the person->entity rename. Must run BEFORE
# executescript(SCHEMA): SCHEMA's `CREATE TABLE IF NOT EXISTS entity(...)`
# would otherwise see no "entity" table and create a fresh empty one,
# stranding all existing rows under the old "person" name. SQLite's ALTER
# TABLE RENAME (legacy_alter_table stays OFF, the default) rewrites REFERENCES
# person(id) in every other table's schema automatically, so this is the only
# rewrite step needed for the foreign keys themselves.
_ENTITY_COLUMN_RENAMES = (
    ("alias", "person_id", "entity_id"),
    ("alias_token", "person_id", "entity_id"),
    ("fact", "person_id", "entity_id"),
    ("fact_participant", "person_id", "entity_id"),
    ("edge", "person_a", "entity_a"),
    ("edge", "person_b", "entity_b"),
    ("contact", "person_id", "entity_id"),
    ("gift", "person_id", "entity_id"),
    ("media", "person_id", "entity_id"),
    ("er_log", "candidate_person", "candidate_entity"),
)

# Old index names that embedded "person" — dropped so the fresh SCHEMA below
# recreates them under their entity_* names instead of leaving both around.
_ENTITY_INDEX_RENAMES = (
    "person_tenant", "person_tenant_self", "fact_person", "media_person",
    "alias_token_person", "fact_participant_person",
)


def _rename_person_to_entity(con: sqlite3.Connection) -> None:
    tables = {r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    if "person" not in tables or "entity" in tables:
        return
    con.execute("ALTER TABLE person RENAME TO entity")
    for table, old, new in _ENTITY_COLUMN_RENAMES:
        cols = {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}
        if old in cols:
            con.execute(f"ALTER TABLE {table} RENAME COLUMN {old} TO {new}")
    for index in _ENTITY_INDEX_RENAMES:
        con.execute(f"DROP INDEX IF EXISTS {index}")
    con.commit()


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
    _rename_person_to_entity(con)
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
    taken = con.execute("SELECT 1 FROM entity WHERE id=?",
                        (DEFAULT_SELF_ID,)).fetchone()
    if taken is None:
        con.execute(
            "INSERT INTO entity(id, tenant_id, canonical_name, kind, importance, created_at)"
            " VALUES(?, ?, 'me', 'self', 1.0, 0)", (DEFAULT_SELF_ID, tid))
    else:
        con.execute(
            "INSERT INTO entity(tenant_id, canonical_name, kind, importance, created_at)"
            " VALUES(?, 'me', 'self', 1.0, 0)", (tid,))
    con.commit()
    return tid


def get_meta(con: sqlite3.Connection, key: str) -> str | None:
    row = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


def set_meta(con: sqlite3.Connection, key: str, value: str) -> None:
    con.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
    con.commit()


def tenant_tz(con: sqlite3.Connection, tenant_id: int) -> str | None:
    """The tenant's IANA timezone name, or None for server-local."""
    row = con.execute("SELECT tz FROM tenant WHERE id=?", (tenant_id,)).fetchone()
    return row["tz"] if row else None


def set_tenant_tz(con: sqlite3.Connection, tenant_id: int, tz: str | None) -> None:
    con.execute("UPDATE tenant SET tz=? WHERE id=?", (tz, tenant_id))
    con.commit()


def push_roster(con: sqlite3.Connection) -> list[int]:
    """Telegram user ids of every tenant — the recipients of proactive pushes
    when the bot serves everyone. Non-numeric tenants (the CLI's 'cli') are
    not chats and are skipped. For a private chat, chat_id == user_id."""
    return [int(r["telegram_user_id"]) for r in con.execute(
        "SELECT telegram_user_id FROM tenant ORDER BY id")
        if str(r["telegram_user_id"]).isdigit()]


def tenant_self_id(con: sqlite3.Connection, tenant_id: int) -> int:
    row = con.execute(
        "SELECT id FROM entity WHERE tenant_id=? AND kind='self'",
        (tenant_id,)).fetchone()
    if row is None:
        raise RuntimeError(f"tenant {tenant_id} has no SELF row — call ensure_tenant")
    return row["id"]


def now() -> float:
    return time.time()
