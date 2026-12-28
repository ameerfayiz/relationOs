"""Storage layer. Single SQLite file: graph tables + FTS5 + vector blobs.

Design invariants:
- Append-only: facts are never rewritten, only status-flipped.
- Every fact carries provenance (source note id).
- Embeddings stored as 256-dim float32 blobs; swap EMBED_DIM freely.
- Multi-tenant: every graph row belongs to a tenant. A tenant is reached
  through an `Identity` — an identity provider's name plus that provider's
  user id ("telegram:12345", "cli:local") — so no client's id scheme is baked
  into the graph. Each tenant has its own reserved SELF node (kind='self').
"""
from __future__ import annotations

import os
import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

EMBED_DIM = 256
# Row status vocabularies (schema comments: fact active|resolved|stale, edge
# active|stale). Every read path filters status='active', so a status outside
# these is a row no reader will ever see.
FACT_STATUSES = ("active", "resolved", "stale")
EDGE_STATUSES = ("active", "stale")
# Gifts and contacts retire like edges (migration 5): believed, or not any more.
GIFT_STATUSES = CONTACT_STATUSES = ALIAS_STATUSES = MEDIA_STATUSES = EDGE_STATUSES
# Where an entity stands (migration 21): current, put away by the user (in no
# list, never brought up, still known by name), or forgotten.
ENTITY_STATUSES = ("active", "archived", "stale")
# Why an import asked whether two people are one, strongest sign first, and
# where the question stands (same_person, migration 19; a "yes" is a merge).
SAME_PERSON_REASONS = ("identifier", "name")
SAME_PERSON_STATUSES = ("open", "different")
# How long another client leaves a push to the app that takes them (push_app).
APP_HANDOFF_S = 180

# Reserved for the first tenant seeded in a fresh DB so existing tests and
# slice formats that historically assumed SELF_ID==0 keep working for the
# default "cli" (or first Telegram) namespace. Later tenants get an auto id.
DEFAULT_SELF_ID = 0

# The v1 BASELINE schema: what migration 1 creates. Released schema is never
# edited in place — a change is a new numbered step at the end of `MIGRATIONS`
# (below), so every database, whichever release created it, reaches the same
# shape by the same path. Pinned by checksum in tests/test_migrations.py.
# Connection settings (WAL, foreign keys) are not schema: `_open` applies them.
SCHEMA = """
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


# ---- adopting databases created before schema versioning --------------------
# Before versioning, every connect() inferred what to fix from the file's state:
# a column ALTERed in when absent, one dropped while present, the person ->
# entity rename. Those fixes are FROZEN here as part of migration 1, which is
# how an unversioned (user_version 0) file reaches the baseline. Nothing new is
# ever added to these lists — a schema change is a numbered migration.
# tenant_id is NOT migrated — a pre-tenant DB must be deleted (reset_db).
PREVERSION_ADD_COLUMNS = [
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
PREVERSION_DROP_COLUMNS = [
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


def _adopt_preversion_columns(con: sqlite3.Connection) -> None:
    for table, column, ddl in PREVERSION_ADD_COLUMNS:
        cols = {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}
        if column not in cols:
            con.execute(ddl)
    for table, column, ddls in PREVERSION_DROP_COLUMNS:
        cols = {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}
        if column in cols:
            for ddl in ddls:
                con.execute(ddl)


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


# ---- schema versioning --------------------------------------------------------
# The file records its own schema version in SQLite's header (`PRAGMA
# user_version`, the convention Android Room and browsers use). Migrations are
# ordered, numbered and never edited once released; each runs in its own
# transaction together with its version bump, so a failed step leaves the file
# at the previous version, untouched. Opening a database never migrates it:
# only `migrate` does — reached through `upgrade_file`, which backs up first
# (the server at startup, `relation-os migrate` by hand). A brand-new file is
# the exception: it has nothing to lose, so `connect` creates it at the latest
# version.

class SchemaError(RuntimeError):
    """The file's schema does not match this code: opening it anyway would read
    or write the wrong shape. The message says what to do."""


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    apply: Callable[[sqlite3.Connection], None]     # runs inside a transaction
    # Tables the step rebuilds (create new, copy, drop old, rename) — the
    # standard way to change what ALTER TABLE cannot, e.g. drop a UNIQUE column.
    # Foreign keys are switched off around such a step, as SQLite documents for
    # a rebuild, and checked afterwards against the rebuilt tables.
    rebuilds: tuple[str, ...] = ()


def _statements(script: str) -> list[str]:
    """Split a SQL script into statements (a trigger body's inner `;` included),
    so a migration runs statement by statement inside ONE transaction —
    executescript() would commit it first."""
    out, buf = [], ""
    for line in script.splitlines(keepends=True):
        buf += line
        if sqlite3.complete_statement(buf):
            out.append(buf.strip())
            buf = ""
    rest = [l for l in buf.splitlines() if l.strip() and not l.strip().startswith("--")]
    if rest:
        raise ValueError(f"incomplete SQL statement: {buf.strip()[:80]}")
    return out


def _v1_baseline(con: sqlite3.Connection) -> None:
    """Create the baseline schema — or adopt a file created before versioning,
    applying the state-detected fixes connect() used to run on every open."""
    if _is_legacy_db(con):
        raise SchemaError(LEGACY_ERROR)
    _rename_person_to_entity(con)          # before SCHEMA: see its comment
    for stmt in _statements(SCHEMA):       # IF NOT EXISTS: no-op on present tables
        con.execute(stmt)
    _adopt_preversion_columns(con)


def _v2_tenant_identity(con: sqlite3.Connection) -> None:
    """A tenant is reached through identities, not a Telegram column. Every
    existing tenant keeps its id (so every graph row keeps its owner) and gets
    the identity it was always addressed by: the CLI's literal 'cli' becomes
    cli:local, every other tenant came through the Telegram bot."""
    con.execute("""CREATE TABLE tenant_identity(
      provider TEXT NOT NULL,             -- identity provider: telegram, cli, web, ...
      subject TEXT NOT NULL,              -- that provider's user id
      tenant_id INTEGER NOT NULL REFERENCES tenant(id),
      created_at REAL NOT NULL,
      PRIMARY KEY(provider, subject)
    ) WITHOUT ROWID""")
    con.execute("CREATE INDEX tenant_identity_tenant ON tenant_identity(tenant_id)")
    con.execute(
        "INSERT INTO tenant_identity(provider, subject, tenant_id, created_at) "
        "SELECT CASE telegram_user_id WHEN 'cli' THEN 'cli' ELSE 'telegram' END, "
        "       CASE telegram_user_id WHEN 'cli' THEN 'local' ELSE telegram_user_id END, "
        "       id, created_at FROM tenant")
    con.execute("CREATE TABLE tenant_v2(id INTEGER PRIMARY KEY, "
                "created_at REAL NOT NULL, tz TEXT)")
    con.execute("INSERT INTO tenant_v2(id, created_at, tz) "
                "SELECT id, created_at, tz FROM tenant")
    con.execute("DROP TABLE tenant")
    con.execute("ALTER TABLE tenant_v2 RENAME TO tenant")


def _v3_note_client_key(con: sqlite3.Connection) -> None:
    """A note remembers the client request that wrote it (the Idempotency-Key
    header), so a retried request finds its note instead of writing a second
    one. Unique per tenant; NULL for every note written without a key (the
    partial index holds only keyed notes, and serves the lookup)."""
    con.execute("ALTER TABLE note ADD COLUMN client_key TEXT")
    con.execute("CREATE UNIQUE INDEX note_client_key ON note(tenant_id, client_key) "
                "WHERE client_key IS NOT NULL")


def _v4_request_records(con: sqlite3.Connection) -> None:
    """What a keyed request asked, what it answered, and what it replaced.

    client_fingerprint: a hash of the request a key was first used for — a key
    reused for a DIFFERENT request is refused instead of replaying the first
    one (an edited message used to be answered with its original's receipt and
    silently dropped). NULL on v3 notes: their payload was never recorded.
    client_receipt: the stored answer of a request whose outcome is not
    provenance (a correction's retractions and asks are decided at that
    moment); a note's receipt is still rebuilt from its rows.
    revises_note_id: this note is an edit of that one — the provenance of every
    row the edit retired ("why did it stop believing this?").
    tenant.generation: bumped by every wholesale rewrite (clear, restore,
    account deletion), so a request that planned against the graph and then
    released the lock can tell its plan is void (a SELF id cannot: SQLite may
    hand the re-seeded SELF the same rowid).
    The source-note indexes serve the per-note reads every save makes (the
    receipt, a revision's retirement): they used to scan the tenant's facts."""
    con.execute("ALTER TABLE tenant ADD COLUMN generation INTEGER NOT NULL "
                "DEFAULT 0")
    con.execute("ALTER TABLE note ADD COLUMN client_fingerprint TEXT")
    con.execute("ALTER TABLE note ADD COLUMN client_receipt TEXT")
    con.execute("ALTER TABLE note ADD COLUMN revises_note_id INTEGER "
                "REFERENCES note(id)")
    con.execute("CREATE INDEX note_revises ON note(revises_note_id) "
                "WHERE revises_note_id IS NOT NULL")
    con.execute("CREATE INDEX fact_source_note ON fact(tenant_id, source_note_id)")
    con.execute("CREATE INDEX edge_source_note ON edge(tenant_id, source_note_id)")


def _v5_retire_gifts_and_contacts(con: sqlite3.Connection) -> None:
    """Gifts and contacts gain a status, like edges: an edited message must be
    able to retire the gift or phone number its earlier version logged
    (append-only — they flip stale, never DELETE). The per-entity indexes serve
    the slice's C/G lines (they scanned the tenant's contacts — thousands after
    an import); the per-note ones serve the receipt and a revision's
    retirement."""
    for table in ("contact", "gift"):
        con.execute(f"ALTER TABLE {table} ADD COLUMN status TEXT NOT NULL "
                    "DEFAULT 'active'")
        con.execute(f"CREATE INDEX {table}_entity ON "
                    f"{table}(tenant_id, entity_id, status)")
        con.execute(f"CREATE INDEX {table}_source_note ON "
                    f"{table}(tenant_id, source_note_id)")


def _v6_fact_interactions(con: sqlite3.Connection) -> None:
    """fact.interaction: the note-taker met/called/messaged this fact's people
    (vocabulary: extract.INTERACTIONS, validated at the extraction boundary and
    on restore — no CHECK here, a released step cannot follow the vocabulary).
    NULL on every existing fact: nothing told us those were interactions, and
    guessing from text would invent history. No index of its own: a last-touch
    read seeks a person's facts and participations through the existing
    fact_tenant_entity / fact_participant_entity indexes (a partial
    touch-only index was tried — the planner never chose it)."""
    con.execute("ALTER TABLE fact ADD COLUMN interaction TEXT")


def _v7_proactive(con: sqlite3.Connection) -> None:
    """The proactive layer: one delivery ledger for every reason a push is
    made, keep-in-touch cadences, and an index for date-driven reads.

    notification_log is rebuilt (SQLite cannot relax NOT NULL): a nudge about
    a PERSON has no fact, so fact_id becomes nullable and the row names its
    `reason` (date | reminder | overdue | snooze) and `entity_id`. NULLs are
    distinct in a UNIQUE, so dedup keys on coalesce() expressions.
    `delivered_at` turns a claim into a lease: a claimed row the client never
    acknowledged is claimable again (Engine.LEASE_S), so a push that failed
    after its claim is retried, not lost. It is dedup state, not graph — not
    exported — and every existing row was a delivered date push.

    entity.touch_every_days: the user's chosen rhythm for this person (NULL =
    none: imported contacts are never nagged); touch_every_since: the day it
    was set — the clock for someone never touched since.

    fact_dated serves every read that selects facts by date: the dated
    briefing, timed reminders and the read path's date windows used to scan
    a tenant's active facts."""
    con.execute("""CREATE TABLE notification_log_v7(
      id INTEGER PRIMARY KEY,
      tenant_id INTEGER NOT NULL REFERENCES tenant(id),
      reason TEXT NOT NULL,
      fact_id INTEGER REFERENCES fact(id),
      entity_id INTEGER REFERENCES entity(id),
      sent_date TEXT NOT NULL,                       -- tenant-local YYYY-MM-DD
      created_at REAL NOT NULL,                      -- claimed (lease start)
      delivered_at REAL                              -- acknowledged by the client
    )""")
    con.execute(
        "INSERT INTO notification_log_v7(id, tenant_id, reason, fact_id, "
        "entity_id, sent_date, created_at, delivered_at) "
        "SELECT id, tenant_id, 'date', fact_id, NULL, sent_date, created_at, "
        "created_at FROM notification_log")
    con.execute("DROP TABLE notification_log")
    con.execute("ALTER TABLE notification_log_v7 RENAME TO notification_log")
    con.execute("CREATE UNIQUE INDEX notification_once ON notification_log("
                "tenant_id, reason, coalesce(fact_id, 0), coalesce(entity_id, 0), "
                "sent_date)")
    con.execute("CREATE INDEX notification_log_tenant "     # as before the rebuild
                "ON notification_log(tenant_id, sent_date)")
    con.execute("ALTER TABLE entity ADD COLUMN touch_every_days INTEGER")
    con.execute("ALTER TABLE entity ADD COLUMN touch_every_since TEXT")
    con.execute("CREATE INDEX entity_cadence ON entity(tenant_id) "
                "WHERE touch_every_days IS NOT NULL")
    con.execute("CREATE INDEX fact_dated ON fact(tenant_id, recurrence, event_date) "
                "WHERE status='active' AND event_date IS NOT NULL")


def _v8_edge_target(con: sqlite3.Connection) -> None:
    """Edges are read from their TARGET end too: "who is in my college
    circle" is every active `member_of` edge INTO one group, and a circle's
    keep-in-touch rhythm reaches its members that way. UNIQUE(entity_a, …)
    only serves the source end, so those reads scanned every active edge of
    the tenant (edge_tenant)."""
    con.execute("CREATE INDEX edge_target "
                "ON edge(tenant_id, entity_b, relation, status)")


def _v9_profile_summary(con: sqlite3.Connection) -> None:
    """The note-taker's grounded profile summary (opt-in, `profile.summary`):
    one row per tenant — a CACHE of a model's phrasing of `Engine.profile`,
    each sentence carrying the source keys it rests on, replaced whole when
    the profile's digest has moved. Not graph: never exported, never fed
    back into extraction, ER or synthesis; wiped with the tenant."""
    con.execute("CREATE TABLE profile_summary("
                "tenant_id INTEGER PRIMARY KEY REFERENCES tenant(id), "
                "sentences TEXT NOT NULL, input_hash TEXT NOT NULL, "
                "created_at REAL NOT NULL)")


def _v10_parked_extraction(con: sqlite3.Connection) -> None:
    """A parked note keeps the extraction it was analyzed with
    (`Extraction.to_json`), so answering "which X?" re-analyzes THAT — no
    second model call, and the note's relative dates stay anchored to the day
    it was said, not the day it was answered. NULL on older rows: those
    re-extract, anchored to the note's own timestamp."""
    con.execute("ALTER TABLE pending_reference ADD COLUMN extraction TEXT")


def _v11_thing_kind(con: sqlite3.Connection) -> None:
    """Entities may be things: an object, a document, a book, a project, an
    idea, a skill — whatever the note-taker will name again ("the car", "Deep
    Work"). SQLite cannot alter a CHECK, so the entity table is rebuilt with
    every column and index it holds at v10 (ids kept: every row pointing at an
    entity still points at the same one)."""
    con.execute("""CREATE TABLE entity_v11(
      id INTEGER PRIMARY KEY,
      tenant_id INTEGER NOT NULL REFERENCES tenant(id),
      canonical_name TEXT NOT NULL,
      kind TEXT NOT NULL DEFAULT 'person'
           CHECK(kind IN ('person','org','place','event','group','thing','self')),
      importance REAL NOT NULL DEFAULT 1.0,
      created_at REAL NOT NULL,
      touch_every_days INTEGER,
      touch_every_since TEXT
    )""")
    con.execute(
        "INSERT INTO entity_v11(id, tenant_id, canonical_name, kind, importance, "
        "created_at, touch_every_days, touch_every_since) "
        "SELECT id, tenant_id, canonical_name, kind, importance, created_at, "
        "touch_every_days, touch_every_since FROM entity")
    con.execute("DROP TABLE entity")
    con.execute("ALTER TABLE entity_v11 RENAME TO entity")
    con.execute("CREATE INDEX entity_tenant ON entity(tenant_id)")
    con.execute("CREATE UNIQUE INDEX entity_tenant_self ON entity(tenant_id) "
                "WHERE kind='self'")
    con.execute("CREATE INDEX entity_cadence ON entity(tenant_id) "
                "WHERE touch_every_days IS NOT NULL")


def _v12_listing_indexes(con: sqlite3.Connection) -> None:
    """A list question ("all my health notes", "my open to-dos", "every thing
    I told you about") selects facts by category, by open loop, or by the kind
    of entity they hang off (`Engine.facts_listed`). Each selector is an index
    seek, newest first by the rowid every index ends in — never a walk over
    the tenant's facts.

    The fact indexes are PARTIAL, over what a list reads (active facts; active
    loops): without ANALYZE the planner prefers the index with the most
    equality columns, and a full `(tenant_id, is_loop, status)` index took the
    card's per-person count and the corrector's per-person read away from
    `fact_tenant_entity` — a walk over the tenant. A partial index can serve
    only a query whose WHERE implies its condition, so it can take nothing
    else's plan. Each still names its filtered columns: the planner counts
    equality columns, and a bare `fact_open(tenant_id)` lost to
    `fact_tenant(tenant_id, status)` — every active fact of the tenant."""
    con.execute("CREATE INDEX fact_category ON fact(tenant_id, category) "
                "WHERE status='active'")
    con.execute("CREATE INDEX fact_open ON fact(tenant_id, is_loop, status) "
                "WHERE is_loop=1 AND status='active'")
    con.execute("CREATE INDEX entity_kind ON entity(tenant_id, kind)")


# What the user later said about a scored candidate (er_log.outcome). The
# vocabulary's one home; the column carries no CHECK (a released step cannot
# follow a vocabulary), the one writer (`Engine._record_er_outcome`) does.
ER_OUTCOMES = ("same", "different")


def _v13_er_outcomes(con: sqlite3.Connection) -> None:
    """er_log was the calibration set without its labels: every candidate a
    mention was scored against, never whether that candidate WAS the one meant.
    The user says so three ways — answering a "which Arjun?" question, merging
    two entities, splitting a note off the wrong one — so a pass now records the
    note it scored (`note_id`, stamped by `Engine._analyze_references` /
    `ingest`: NULL for a lookup or an import, which have no note) and each of
    those answers labels that note's rows `outcome` = same|different
    (`decided_at` = when). Labels the user never gave are not invented: a
    silent bind stays NULL — unconfirmed, not right. Session evidence like the
    rest of er_log: in `_WIPE_ORDER`, not exported."""
    con.execute("ALTER TABLE er_log ADD COLUMN note_id INTEGER REFERENCES note(id)")
    con.execute("ALTER TABLE er_log ADD COLUMN outcome TEXT")
    con.execute("ALTER TABLE er_log ADD COLUMN decided_at REAL")
    con.execute("CREATE INDEX er_log_note ON er_log(tenant_id, note_id)")


def _v14_note_search(con: sqlite3.Connection) -> None:
    """The user's own words become searchable. Retrieval reads FACTS — what an
    extractor kept — so a detail the model dropped ("…he drives a blue Tesla
    now") was stored in the note and reachable by no question. `note_fts` is
    the notes' full-text index, maintained exactly as `fact_fts` is: external
    content over `note`, an insert trigger (a note is never updated or
    deleted but by a wholesale rewrite, which rebuilds both indexes), backfilled
    here. Porter stemming so "drive" finds "drives". `Engine.search_notes`
    reads it; nothing writes graph rows from it."""
    con.execute("CREATE VIRTUAL TABLE note_fts USING fts5(raw_transcript, "
                "content='note', content_rowid='id', "
                "tokenize='porter unicode61 remove_diacritics 2')")
    con.execute("CREATE TRIGGER note_ai AFTER INSERT ON note BEGIN "
                "INSERT INTO note_fts(rowid, raw_transcript) "
                "VALUES (new.id, new.raw_transcript); END")
    con.execute("INSERT INTO note_fts(note_fts) VALUES('rebuild')")


def _v15_auth_sessions(con: sqlite3.Connection) -> None:
    """App sign-in sessions (`sessions.SessionStore`). A row is one signed-in
    device: the identity it signed in as (provider, subject — never a tenant
    id, so linking that identity to another tenant carries its sessions with
    it), SHA-256 hashes of its access and refresh tokens (a copy of the file
    signs nobody in), their expiries, the refresh token it rotated away from
    (`prev_refresh_hash`: presenting that one again means it was stolen, and
    the session ends), and at most one pending account-link code. Account
    data, not graph: not in `_WIPE_ORDER` (a /clear keeps you signed in), not
    exported; `delete_tenant` and `unlink_identity` end an identity's
    sessions with it."""
    con.execute("""CREATE TABLE auth_session(
      id INTEGER PRIMARY KEY,
      provider TEXT NOT NULL,
      subject TEXT NOT NULL,
      device TEXT NOT NULL DEFAULT '',
      access_hash TEXT NOT NULL UNIQUE,
      access_expires REAL NOT NULL,
      refresh_hash TEXT NOT NULL UNIQUE,
      prev_refresh_hash TEXT,
      refresh_expires REAL NOT NULL,
      link_hash TEXT UNIQUE,
      link_expires REAL,
      created_at REAL NOT NULL,
      refreshed_at REAL NOT NULL,
      FOREIGN KEY(provider, subject) REFERENCES tenant_identity(provider, subject)
    )""")
    con.execute("CREATE INDEX auth_session_identity "
                "ON auth_session(provider, subject)")
    con.execute("CREATE INDEX auth_session_prev ON auth_session(prev_refresh_hash) "
                "WHERE prev_refresh_hash IS NOT NULL")


# What a push is computed from: a write to any of these can make something
# due sooner than the tenant's stored wake time (`tenant.push_at`), so it
# resets it (0 = "ask again at the next cycle"). Columns, not whole rows: a
# fact's vector or a rename changes no timing. Deletes are absent — a removed
# row can only make a push due LATER, and an early wake finds nothing. Today
# every update that could bring a push sooner also writes a new row (a snooze
# or an edit copies the fact); `fact_push_au` keeps a future one (an undo that
# revives a fact) from depending on that.
_PUSH_TRIGGERS = (
    ("fact_push_ai", "AFTER INSERT ON fact", "", "NEW.tenant_id"),
    ("fact_push_au", "AFTER UPDATE OF status, entity_id, event_date, event_time, "
     "recurrence, is_loop, interaction, category ON fact", "", "NEW.tenant_id"),
    ("participant_push_ai", "AFTER INSERT ON fact_participant", "", "NEW.tenant_id"),
    ("participant_push_au", "AFTER UPDATE OF entity_id ON fact_participant", "",
     "NEW.tenant_id"),
    ("entity_push_ai", "AFTER INSERT ON entity",
     "WHEN NEW.touch_every_days IS NOT NULL", "NEW.tenant_id"),
    ("entity_push_au", "AFTER UPDATE OF touch_every_days, touch_every_since, kind "
     "ON entity", "", "NEW.tenant_id"),
    ("edge_push_ai", "AFTER INSERT ON edge",
     "WHEN NEW.relation='member_of'", "NEW.tenant_id"),
    ("edge_push_au", "AFTER UPDATE OF status ON edge",
     "WHEN NEW.relation='member_of'", "NEW.tenant_id"),
    ("tenant_push_tz", "AFTER UPDATE OF tz ON tenant",
     "WHEN NEW.tz IS NOT OLD.tz", "NEW.id"),
)


def _v16_push_schedule(con: sqlite3.Connection) -> None:
    """When to look at a tenant's pushes again. `tenant.push_at` (UTC epoch
    seconds) is the earliest moment anything could become pushable — the next
    digest opening in the tenant's clock, the next timed reminder or
    pre-meeting lead, a lease that lapses — computed by `Engine.claim_due`
    after it claims; 0 = unknown, look now. The push roster reads only the
    tenants whose moment has come (`tenant_push_at`, a range seek), so a push
    cycle costs the users with something due, not every user. A write that can
    move a push earlier resets it by trigger (`_PUSH_TRIGGERS`): no write path
    — server, CLI or one added later — can forget to. `notification_pending`
    serves the lease read: unacknowledged rows only, a handful per tenant."""
    con.execute("ALTER TABLE tenant ADD COLUMN push_at REAL NOT NULL DEFAULT 0")
    con.execute("CREATE INDEX tenant_push_at ON tenant(push_at)")
    con.execute("CREATE INDEX notification_pending ON notification_log"
                "(tenant_id, created_at) WHERE delivered_at IS NULL")
    for name, event, when, tid in _PUSH_TRIGGERS:
        con.execute(f"CREATE TRIGGER {name} {event} {when} BEGIN "
                    f"UPDATE tenant SET push_at=0 WHERE id={tid} AND push_at<>0; END")


def _v17_retire_names(con: sqlite3.Connection) -> None:
    """Names retire like edges: a misheard "Meer" corrected to "Ameer" stops
    being a name of yours but stays in history (`status`, and
    `retracted_note_id` = the correction). `source_note_id` = the note that
    DECLARED the name, so an edited message can take back the name its earlier
    version gave; NULL for a spelling merely learned from a mention, for the
    name an entity was created under, and for every older row (nothing recorded
    who said it). `alias_token` gets no status: it indexes the names an entity
    is called by NOW, so a retired name's rows leave it."""
    con.execute("ALTER TABLE alias ADD COLUMN status TEXT NOT NULL "
                "DEFAULT 'active'")
    con.execute("ALTER TABLE alias ADD COLUMN source_note_id INTEGER "
                "REFERENCES note(id)")
    con.execute("ALTER TABLE alias ADD COLUMN retracted_note_id INTEGER "
                "REFERENCES note(id)")
    # Partial: it can serve only a read by the declaring note.
    con.execute("CREATE INDEX alias_source_note ON alias(tenant_id, "
                "source_note_id) WHERE source_note_id IS NOT NULL")


def _v18_push_app(con: sqlite3.Connection) -> None:
    """`tenant.push_app` = an app on this user's phone takes their pushes: it
    wakes itself at `push_at` and claims. The roster then offers the tenant to
    another client (the bot) only once a moment has passed by APP_HANDOFF_S
    with nobody claiming — so one push arrives once, on the phone, and a phone
    that is off, asleep or gone delays it by minutes instead of losing it."""
    con.execute("ALTER TABLE tenant ADD COLUMN push_app INTEGER NOT NULL DEFAULT 0")


def _v19_same_person(con: sqlite3.Connection) -> None:
    """"Are these two the same person?" — what an import could not decide
    (invariant 3), kept until the user says. One row per pair, the older
    entity first (`entity_a < entity_b`: a merge folds b into a); `reason` =
    why it was asked; `different` stays, so the pair is never asked again. A
    merge deletes entity rows, so its answer needs no status: the row goes
    with the entity."""
    con.execute("""CREATE TABLE same_person(
      id INTEGER PRIMARY KEY,
      tenant_id INTEGER NOT NULL REFERENCES tenant(id),
      entity_a INTEGER NOT NULL REFERENCES entity(id),
      entity_b INTEGER NOT NULL REFERENCES entity(id),
      reason TEXT NOT NULL,                          -- db.SAME_PERSON_REASONS
      status TEXT NOT NULL DEFAULT 'open',           -- db.SAME_PERSON_STATUSES
      created_at REAL NOT NULL,
      CHECK(entity_a < entity_b),
      UNIQUE(tenant_id, entity_a, entity_b)
    )""")
    con.execute("CREATE INDEX same_person_b ON same_person(tenant_id, entity_b)")
    con.execute("CREATE INDEX same_person_open ON same_person(tenant_id, id) "
                "WHERE status='open'")


def _v20_recap_indexes(con: sqlite3.Connection) -> None:
    """Notes and entities by when they were made: what a week's recap reads
    (its facts through their notes, on fact_source_note). Partial, on a
    condition every row meets: only a query that bounds `created_at` implies
    it, so no tenant-only read is lured off its own index (as full indexes,
    entity_created took over the rhythm read from entity_cadence)."""
    con.execute("CREATE INDEX note_created ON note(tenant_id, created_at) "
                "WHERE created_at IS NOT NULL")
    con.execute("CREATE INDEX entity_created ON entity(tenant_id, created_at) "
                "WHERE created_at IS NOT NULL")


def _v21_entity_status(con: sqlite3.Connection) -> None:
    """People, places and things are put away or forgotten (`entity.status`,
    ENTITY_STATUSES) — by status, like every other row (invariant 1). The
    archived shelf reads `entity_archived`: partial, so only a read that asks
    for it can use it. Bringing someone back can make their reminder due now,
    so a status change wakes the pusher like the writes of migration 16."""
    con.execute("ALTER TABLE entity ADD COLUMN status TEXT NOT NULL "
                "DEFAULT 'active'")
    con.execute("CREATE INDEX entity_archived ON entity(tenant_id) "
                "WHERE status='archived'")
    con.execute("CREATE TRIGGER entity_push_status AFTER UPDATE OF status "
                "ON entity BEGIN UPDATE tenant SET push_at=0 "
                "WHERE id=NEW.tenant_id AND push_at<>0; END")


def _v22_allowance_and_photos(con: sqlite3.Connection) -> None:
    """`tenant.model_tokens` = what a user's model calls used on `model_day`
    (`allowance.Allowance`). One pair of columns, not a row a day: only today's
    is ever read. Account data like tz: a /clear does not hand the day back.
    `media.status` = the edge vocabulary: a photo taken back is not shown
    any more, and its row stays."""
    con.execute("ALTER TABLE tenant ADD COLUMN model_day TEXT")
    con.execute("ALTER TABLE tenant ADD COLUMN model_tokens INTEGER NOT NULL DEFAULT 0")
    con.execute("ALTER TABLE media ADD COLUMN status TEXT NOT NULL DEFAULT 'active' "
                "CHECK(status IN ('active','stale'))")


# Append-only. A new schema change is `Migration(N + 1, "what it does", fn)`;
# a released step is never edited, renumbered or removed.
MIGRATIONS: tuple[Migration, ...] = (
    Migration(1, "baseline schema (adopts pre-versioning databases)", _v1_baseline),
    Migration(2, "provider-neutral tenant identity", _v2_tenant_identity,
              rebuilds=("tenant",)),
    Migration(3, "idempotency key on notes", _v3_note_client_key),
    Migration(4, "request fingerprints, receipts and note revisions",
              _v4_request_records),
    Migration(5, "gifts and contacts retire like edges",
              _v5_retire_gifts_and_contacts),
    Migration(6, "interactions on facts", _v6_fact_interactions),
    Migration(7, "delivery ledger, keep-in-touch cadence, dated-fact index",
              _v7_proactive, rebuilds=("notification_log",)),
    Migration(8, "edge target index (circle members)", _v8_edge_target),
    Migration(9, "profile summary cache", _v9_profile_summary),
    Migration(10, "parked notes keep their extraction", _v10_parked_extraction),
    Migration(11, "things are entities", _v11_thing_kind, rebuilds=("entity",)),
    Migration(12, "list selectors: category, open loop, kind", _v12_listing_indexes),
    Migration(13, "ER outcomes: the user's answer on the pass it settles",
              _v13_er_outcomes),
    Migration(14, "full-text search over the notes", _v14_note_search),
    Migration(15, "app sign-in sessions", _v15_auth_sessions),
    Migration(16, "push schedule: each tenant's next wake", _v16_push_schedule),
    Migration(17, "names retire like edges", _v17_retire_names),
    Migration(18, "an app takes its user's pushes first", _v18_push_app),
    Migration(19, "same-person questions an import leaves", _v19_same_person),
    Migration(20, "recap: notes and entities by when", _v20_recap_indexes),
    Migration(21, "entities are archived or forgotten", _v21_entity_status),
    Migration(22, "each user's model use today; photos retire",
              _v22_allowance_and_photos),
)
SCHEMA_VERSION = MIGRATIONS[-1].version


def schema_version(con: sqlite3.Connection) -> int:
    return con.execute("PRAGMA user_version").fetchone()[0]


def _has_tables(con: sqlite3.Connection) -> bool:
    return con.execute("SELECT 1 FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' "
                       "LIMIT 1").fetchone() is not None


def _newer_error(version: int) -> SchemaError:
    return SchemaError(
        f"the database is at schema v{version}, newer than this relation-os "
        f"(v{SCHEMA_VERSION}); upgrade relation-os, or restore the backup taken "
        f"before the upgrade")


def pending_migrations(con: sqlite3.Connection) -> tuple[Migration, ...]:
    """Steps this file still needs; refuses a file from a newer release."""
    v = schema_version(con)
    if v > SCHEMA_VERSION:
        raise _newer_error(v)
    return tuple(m for m in MIGRATIONS if m.version > v)


def migrate(con: sqlite3.Connection) -> list[Migration]:
    """Apply every pending step in order, each atomically with its version
    bump. Re-reads the version under the write lock, so two processes racing
    to create or upgrade one file apply each step once."""
    applied = []
    for m in MIGRATIONS:
        # foreign_keys cannot change inside a transaction: switch it first.
        fk_on = bool(m.rebuilds) and con.execute("PRAGMA foreign_keys").fetchone()[0]
        if fk_on:
            con.execute("PRAGMA foreign_keys=OFF")
        try:
            if _apply_step(con, m):
                applied.append(m)
        finally:
            if fk_on:
                con.execute("PRAGMA foreign_keys=ON")
    return applied


def _apply_step(con: sqlite3.Connection, m: Migration) -> bool:
    """One step, atomically with its version bump; False if already applied."""
    con.execute("BEGIN IMMEDIATE")
    try:
        v = schema_version(con)
        if v > SCHEMA_VERSION:
            raise _newer_error(v)
        if m.version <= v:
            con.rollback()
            return False
        m.apply(con)
        if m.rebuilds:
            orphans = [r for r in con.execute("PRAGMA foreign_key_check")
                       if r[2] in m.rebuilds]
            if orphans:
                raise SchemaError(f"migration v{m.version} left {len(orphans)} "
                                  f"rows pointing at missing {m.rebuilds} rows")
        con.execute(f"PRAGMA user_version={int(m.version)}")
        con.commit()
    except BaseException:
        con.rollback()
        raise
    return True


def _open(path: str, check_same_thread: bool = True) -> sqlite3.Connection:
    """A connection with the per-connection settings and nothing else."""
    con = sqlite3.connect(path, check_same_thread=check_same_thread)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("PRAGMA journal_mode=WAL")      # persistent; a no-op once set
    return con


def connect(path: str = ":memory:", check_same_thread: bool = True, *,
            upgrade: bool = False) -> sqlite3.Connection:
    """Open the graph. A new (empty) file is created at the latest schema; a
    current one opens with NO DDL at all; an older one is refused unless
    `upgrade` — prefer `upgrade_file`, which backs it up first."""
    con = _open(path, check_same_thread)
    try:
        if _is_legacy_db(con):
            raise SchemaError(LEGACY_ERROR)
        pending = pending_migrations(con)
        if pending:
            if _has_tables(con) and not upgrade:
                raise SchemaError(
                    f"{path} is at schema v{schema_version(con)}; this relation-os "
                    f"needs v{SCHEMA_VERSION}. Run `relation-os migrate` (it backs "
                    f"the file up first), or start the server, which does the same")
            migrate(con)
    except BaseException:
        con.close()
        raise
    # SELF is NOT seeded here — ensure_tenant() creates one SELF per tenant.
    return con


@dataclass(frozen=True)
class SchemaStatus:
    path: str
    exists: bool                 # the file holds a schema (any version)
    version: int
    pending: tuple[Migration, ...]

    @property
    def current(self) -> bool:
        return not self.pending


def _is_file_db(path: str) -> bool:
    return bool(path) and path != ":memory:" and not path.startswith("file:")


def open_readonly(path: str) -> sqlite3.Connection:
    """A reader of an existing file at ANY version (inspect, backup,
    calibrate): opening it creates, migrates and writes nothing."""
    con = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def inspect(path: str) -> SchemaStatus:
    """Where a database file stands, read-only: nothing is created or changed."""
    if not _is_file_db(path) or not os.path.exists(path) or os.path.getsize(path) == 0:
        return SchemaStatus(path, False, 0, MIGRATIONS)
    con = open_readonly(path)
    try:
        if _is_legacy_db(con):
            raise SchemaError(LEGACY_ERROR)
        exists = _has_tables(con)
        version = schema_version(con)
        pending = pending_migrations(con) if exists or version else MIGRATIONS
    finally:
        con.close()
    return SchemaStatus(path, exists, version, pending)


@dataclass(frozen=True)
class Upgrade:
    from_version: int
    to_version: int
    applied: tuple[str, ...]
    backup_path: str | None


def upgrade_file(path: str, backup_dir: str | None = None) -> Upgrade:
    """THE upgrade path (server startup and `relation-os migrate`): back the
    file up, then migrate it. A current file is untouched and gets no backup;
    a new one has nothing to back up and is created by `connect`."""
    st = inspect(path)
    if st.current or not st.exists:
        return Upgrade(st.version, st.version, (), None)
    saved = backup(path, backup_path(path, f"pre-v{SCHEMA_VERSION}", backup_dir))
    con = _open(path)
    try:
        applied = migrate(con)
        to = schema_version(con)
    finally:
        con.close()
    return Upgrade(st.version, to, tuple(f"v{m.version} {m.name}" for m in applied),
                   saved.path)


# ---- backup -------------------------------------------------------------------

@dataclass(frozen=True)
class Backup:
    path: str
    version: int
    size: int


def backup_path(db_path: str, tag: str = "", backup_dir: str | None = None) -> str:
    """`<db dir>/backups/<db name>-<UTC stamp>[-tag].db` unless told otherwise."""
    folder = backup_dir or os.path.join(os.path.dirname(os.path.abspath(db_path)),
                                        "backups")
    stem = Path(db_path).stem
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    return os.path.join(folder, f"{stem}-{stamp}{'-' + tag if tag else ''}.db")


def backup(src_path: str, dest_path: str) -> Backup:
    """A consistent copy of a live database, safe while the server writes.

    SQLite's online backup API copies every page in ONE step under a single
    read transaction, so the copy is a snapshot of committed data — not the
    torn file a plain `cp` of a WAL database can produce. The source is opened
    read-only (a reader, never a second writer — invariant 5) and at any schema
    version, which is the point: it runs before a migration. The copy is one
    self-contained file (rollback journal, no -wal/-shm), private (0600),
    integrity-checked, and written under a temporary name, so a failed backup
    never looks like a good one."""
    if not _is_file_db(src_path):
        raise ValueError(f"cannot back up {src_path!r}: not a database file")
    if not os.path.exists(src_path):
        raise FileNotFoundError(f"no database at {src_path}")
    if os.path.exists(dest_path):
        raise FileExistsError(f"{dest_path} exists — choose another destination")
    os.makedirs(os.path.dirname(os.path.abspath(dest_path)), mode=0o700, exist_ok=True)
    partial = dest_path + ".partial"
    os.close(os.open(partial, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    try:
        src = open_readonly(src_path)
        dst = sqlite3.connect(partial)
        try:
            src.backup(dst)                            # pages=-1: one step
            dst.execute("PRAGMA journal_mode=DELETE")
            check = dst.execute("PRAGMA quick_check").fetchone()[0]
            version = schema_version(dst)
        finally:
            dst.close()
            src.close()
        if check != "ok":
            raise SchemaError(f"backup failed its integrity check: {check}")
        os.replace(partial, dest_path)
    except BaseException:
        if os.path.exists(partial):
            os.remove(partial)
        raise
    return Backup(dest_path, version, os.path.getsize(dest_path))


# ---- tenant identity -----------------------------------------------------------
_PROVIDER = re.compile(r"[a-z][a-z0-9_.-]{0,31}")
MAX_SUBJECT = 256


@dataclass(frozen=True)
class Identity:
    """Who a tenant is to the outside world: an identity provider and that
    provider's user id — OIDC's issuer + subject. Written `provider:subject`
    ("telegram:12345"), the form the API's X-User-Id header carries. The tenant
    id itself is internal and never crosses the API."""
    provider: str
    subject: str

    def __post_init__(self):
        if not isinstance(self.provider, str) or not _PROVIDER.fullmatch(self.provider):
            raise ValueError(f"identity provider {self.provider!r} must be lowercase "
                             f"letters, digits, '_', '.' or '-' (max 32)")
        if (not isinstance(self.subject, str) or not self.subject.strip()
                or self.subject != self.subject.strip()
                or not self.subject.isprintable()
                or len(self.subject) > MAX_SUBJECT):
            raise ValueError(f"identity subject must be 1-{MAX_SUBJECT} printable "
                             f"characters without surrounding spaces")

    @classmethod
    def parse(cls, text: str) -> "Identity":
        # Only the whole value is trimmed (HTTP's own optional whitespace): one
        # identity has one spelling, so "telegram: 1" is refused, not aliased.
        provider, sep, subject = (text or "").strip().partition(":")
        if not sep:
            raise ValueError("expected <provider>:<subject>, e.g. telegram:12345")
        return cls(provider, subject)

    def __str__(self) -> str:
        return f"{self.provider}:{self.subject}"


# The local CLI's own tenant ("cli" before identities existed).
CLI_IDENTITY = Identity("cli", "local")


def ensure_tenant(con: sqlite3.Connection, identity: Identity) -> int:
    """The tenant this identity reaches, created (with its SELF) on first sight.

    One primary-key lookup per call. The first SELF row in a fresh DB is
    forced to id=0 (DEFAULT_SELF_ID) so existing tests and docs stay coherent;
    later tenants get an auto id.
    """
    if not isinstance(identity, Identity):
        raise TypeError(f"ensure_tenant needs an Identity, not {identity!r}")
    row = con.execute(
        "SELECT tenant_id FROM tenant_identity WHERE provider=? AND subject=?",
        (identity.provider, identity.subject)).fetchone()
    if row:
        return row["tenant_id"]
    created = now()
    tid = con.execute("INSERT INTO tenant(created_at) VALUES(?)", (created,)).lastrowid
    con.execute(
        "INSERT INTO tenant_identity(provider, subject, tenant_id, created_at) "
        "VALUES(?,?,?,?)", (identity.provider, identity.subject, tid, created))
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


def delete_tenant(con: sqlite3.Connection, tenant_id: int) -> None:
    """Remove a tenant and every identity that reaches it — ensure_tenant's
    inverse. The caller owns the transaction and must already have wiped the
    tenant's graph (Engine.delete_account): with foreign keys checked at COMMIT,
    any row still pointing at this tenant fails the commit instead of being
    orphaned. The identities' sign-in sessions end with them."""
    con.execute("DELETE FROM auth_session WHERE (provider, subject) IN "
                "(SELECT provider, subject FROM tenant_identity WHERE tenant_id=?)",
                (tenant_id,))
    con.execute("DELETE FROM tenant_identity WHERE tenant_id=?", (tenant_id,))
    con.execute("DELETE FROM tenant WHERE id=?", (tenant_id,))


def tenant_identities(con: sqlite3.Connection, tenant_id: int) -> list[Identity]:
    """Every identity that reaches one tenant (Telegram, an app sign-in…),
    oldest first. One seek on tenant_identity_tenant."""
    return [Identity(r[0], r[1]) for r in con.execute(
        "SELECT provider, subject FROM tenant_identity WHERE tenant_id=? "
        "ORDER BY created_at, provider", (tenant_id,))]


def move_identities(con: sqlite3.Connection, from_tenant: int, to_tenant: int) -> None:
    """Every identity of one tenant now reaches another — account linking's
    one write (`Engine.join_account`). Sessions follow: they name the
    identity, not the tenant. The caller owns the transaction."""
    con.execute("UPDATE tenant_identity SET tenant_id=? WHERE tenant_id=?",
                (to_tenant, from_tenant))


def unlink_identity(con: sqlite3.Connection, tenant_id: int, identity: Identity) -> bool:
    """Detach one identity from its tenant, ending its sessions; the next
    request from it provisions a fresh, empty tenant. Refused (False) when it
    is not this tenant's, or is the tenant's only way in — an account nobody
    can reach is an account deleted without the confirmation erasure takes."""
    ids = tenant_identities(con, tenant_id)
    if identity not in ids or len(ids) < 2:
        return False
    con.execute("DELETE FROM auth_session WHERE provider=? AND subject=?",
                (identity.provider, identity.subject))
    con.execute("DELETE FROM tenant_identity WHERE provider=? AND subject=?",
                (identity.provider, identity.subject))
    con.commit()
    return True


def push_roster(con: sqlite3.Connection, provider: str,
                due_by: float | None = None) -> list[str]:
    """Every subject one provider knows a tenant by — who a client serving
    everyone (the Telegram bot with open signups) pushes to. What a subject
    means (a chat id) is the client's business, not the store's. `due_by`
    keeps only the tenants whose next push moment (`tenant.push_at`) has
    come by then — a range seek on `tenant_push_at`, then one identity seek
    each — so a push cycle reads the users with something to claim, not all.
    A tenant whose phone takes its pushes (`push_app`) is offered only once the
    moment is APP_HANDOFF_S old and still unclaimed — or unknown (0: a write
    just moved it), when somebody must look to learn the next one."""
    Identity(provider, "-")                           # validates the name
    if due_by is None:
        return [r["subject"] for r in con.execute(
            "SELECT subject FROM tenant_identity WHERE provider=? ORDER BY tenant_id",
            (provider,))]
    # CROSS JOIN fixes the loop order: the provider's primary-key prefix
    # would otherwise lead, and the planner walk every user of the provider.
    return [r["subject"] for r in con.execute(
        "SELECT ti.subject FROM tenant t CROSS JOIN tenant_identity ti "
        "ON ti.tenant_id=t.id WHERE t.push_at<=? AND ti.provider=? "
        "AND (t.push_app=0 OR t.push_at=0 OR t.push_at<=?) "
        "ORDER BY t.push_at, t.id", (due_by, provider, due_by - APP_HANDOFF_S))]


def reset_push_schedule(con: sqlite3.Connection, fingerprint: str) -> int:
    """Every stored push moment was computed under some timing rules (the
    push policy, the server's own clock zone, the release). When `fingerprint`
    — those rules — differs from meta('push_schedule'), every tenant is due
    for a fresh look; the embedder tag's reconcile, for the push schedule.
    Returns the tenants reset (0 when the rules are unchanged)."""
    if get_meta(con, "push_schedule") == fingerprint:
        return 0
    n = con.execute("UPDATE tenant SET push_at=0 WHERE push_at<>0").rowcount
    set_meta(con, "push_schedule", fingerprint)
    con.commit()
    return n


def set_push_at(con: sqlite3.Connection, tenant_id: int, at: float) -> None:
    """The tenant's next push moment (UTC epoch seconds); the caller commits."""
    con.execute("UPDATE tenant SET push_at=? WHERE id=?", (at, tenant_id))


def push_at(con: sqlite3.Connection, tenant_id: int) -> float:
    """When to look at the tenant's pushes next (0 = now). One key read."""
    return con.execute("SELECT push_at FROM tenant WHERE id=?",
                       (tenant_id,)).fetchone()[0]


def set_push_app(con: sqlite3.Connection, tenant_id: int, on: bool) -> None:
    """Whether an app on the user's phone takes their pushes; commits."""
    con.execute("UPDATE tenant SET push_app=? WHERE id=?", (int(on), tenant_id))
    con.commit()


def model_tokens(con: sqlite3.Connection, identity: Identity, day: str) -> int:
    """Tokens this identity's tenant has used on `day` (0 for one not
    provisioned yet). Two key reads."""
    row = con.execute(
        "SELECT t.model_tokens FROM tenant_identity i JOIN tenant t ON t.id=i.tenant_id "
        "WHERE i.provider=? AND i.subject=? AND t.model_day=?",
        (identity.provider, identity.subject, day)).fetchone()
    return row[0] if row else 0


def add_model_tokens(con: sqlite3.Connection, identity: Identity, day: str,
                     tokens: int) -> None:
    """Count tokens on the identity's tenant; a new day starts from nothing.
    An account deleted meanwhile counts nowhere. Commits."""
    con.execute(
        "UPDATE tenant SET model_tokens=?+CASE WHEN model_day=? THEN model_tokens "
        "ELSE 0 END, model_day=? WHERE id=(SELECT tenant_id FROM tenant_identity "
        "WHERE provider=? AND subject=?)",
        (tokens, day, day, identity.provider, identity.subject))
    con.commit()


def carry_model_tokens(con: sqlite3.Connection, src: int, dest: int) -> None:
    """One user behind two tenants used what both used. No commit."""
    con.execute(
        "UPDATE tenant SET model_day=s.model_day, model_tokens=s.model_tokens"
        "+CASE WHEN tenant.model_day=s.model_day THEN tenant.model_tokens ELSE 0 END "
        "FROM tenant s WHERE s.id=? AND tenant.id=? "
        "AND s.model_day>=coalesce(tenant.model_day, '')", (src, dest))


def tenant_generation(con: sqlite3.Connection, tenant_id: int) -> int | None:
    """How many wholesale rewrites (clear, restore) the tenant's graph has had;
    None once the tenant is deleted. One primary-key read."""
    row = con.execute("SELECT generation FROM tenant WHERE id=?",
                      (tenant_id,)).fetchone()
    return None if row is None else row[0]


def tenant_self_id(con: sqlite3.Connection, tenant_id: int) -> int:
    row = con.execute(
        "SELECT id FROM entity WHERE tenant_id=? AND kind='self'",
        (tenant_id,)).fetchone()
    if row is None:
        raise RuntimeError(f"tenant {tenant_id} has no SELF row — call ensure_tenant")
    return row["id"]


def now() -> float:
    return time.time()
