"""Shared fixtures for multi-tenant tests."""
import json

import pytest

from relation_os import db
from relation_os.engine import Engine
from relation_os.extract import RuleExtractor

# Default test tenant: first SELF row gets id=0 (DEFAULT_SELF_ID).
DEFAULT_TG_USER = "cli"

# The start of a real photo: what an upload is told by (`media.image_ext`).
JPEG = b"\xff\xd8\xff\xe0JPEG"


@pytest.fixture(autouse=True)
def _own_folder(tmp_path, monkeypatch):
    """Config's default paths (`media/`, `relation_os.db`) are relative: every
    test gets a folder of its own, so none writes into the checkout, sweeps the
    photos of another running beside it, or reads a developer's config.yaml."""
    monkeypatch.chdir(tmp_path)


def identity(user: str | int = DEFAULT_TG_USER) -> db.Identity:
    """Test shorthand -> a real identity: "cli" is the CLI's own tenant, a
    qualified "provider:subject" passes through, anything else is a Telegram
    user (the bot's namespace) — so tests keep naming tenants by a short key."""
    text = str(user)
    if text == DEFAULT_TG_USER:
        return db.CLI_IDENTITY
    if ":" in text:
        return db.Identity.parse(text)
    return db.Identity("telegram", text)


def make_engine(telegram_user_id: str = DEFAULT_TG_USER, extractor=None, con=None):
    """In-memory Engine for a named tenant (default 'cli' keeps SELF_ID==0)."""
    if con is None:
        con = db.connect(":memory:")
    tid = db.ensure_tenant(con, identity(telegram_user_id))
    return Engine(con, extractor or RuleExtractor(), tid)


def tenant_headers(telegram_user_id: str | int = DEFAULT_TG_USER,
                   internal_token: str = "") -> dict:
    h = {"X-User-Id": str(identity(telegram_user_id))}
    if internal_token:
        h["X-Internal-Token"] = internal_token
    return h


def v1_database(path: str, users=(DEFAULT_TG_USER,)):
    """A file exactly as schema v1 (the release before tenant identities) wrote
    it: migration 1 only, tenants keyed by tenant.telegram_user_id ("cli" was
    the CLI's), one SELF each. Upgrade tests start from this rather than a
    current file with its version number rewound, which claims a shape the
    file does not have. Returns (open connection, {user: tenant id})."""
    con = db._open(path)
    db._apply_step(con, db.MIGRATIONS[0])
    tids = {}
    for user in users:
        tid = con.execute("INSERT INTO tenant(telegram_user_id, created_at) "
                          "VALUES(?, 0)", (str(user),)).lastrowid
        con.execute("INSERT INTO entity(id, tenant_id, canonical_name, kind, "
                    "importance, created_at) VALUES(?, ?, 'me', 'self', 1.0, 0)",
                    (None if tids else db.DEFAULT_SELF_ID, tid))
        tids[user] = tid
    con.commit()
    return con, tids


class _V1Names:
    """A connection whose one alias INSERT (er.add_alias) writes the columns a
    v1 table has. Not a TEMP trigger on the view: SQLite before 3.50 refuses
    one that names `main.alias`."""

    def __init__(self, con):
        self._con = con

    def __getattr__(self, name):
        return getattr(self._con, name)

    def execute(self, sql, args=()):
        if sql.startswith("INSERT OR IGNORE INTO alias("):
            sql, args = ("INSERT OR IGNORE INTO main.alias(tenant_id, entity_id, "
                         "name) VALUES(?,?,?)"), args[:3]
        return self._con.execute(sql, args)


class V1Engine(Engine):
    """Writes a graph the way the v1 release did, for seeding `v1_database`
    files: the current engine reads and writes columns later migrations added
    (note `client_key`, v3; note `client_fingerprint`/`revises_note_id` and
    `tenant.generation`, v4; fact `interaction`, v6; pending_reference
    `extraction`, v10; er_log `note_id`, v13; alias `status` and its notes,
    v17; entity `status`, v21), which a v1 file does not have. Each later
    migration that adds a column the engine touches extends this double, so the
    upgrade tests keep starting from data an old release could really have
    written."""

    def __init__(self, con, *args, **kw):
        # Every name read and write goes through alias columns v17 added. A
        # TEMP view on this connection answers the reads (every name active)
        # over the v1 table, _V1Names the writes; the file keeps its v1 shape.
        con.execute("CREATE TEMP VIEW IF NOT EXISTS alias AS SELECT rowid AS "
                    "rowid, tenant_id, entity_id, name, 'active' AS status, "
                    "NULL AS source_note_id, NULL AS retracted_note_id "
                    "FROM main.alias")
        con = _V1Names(con)
        super().__init__(con, *args, **kw)

    def _read_generation(self):              # tenant.generation is v4
        return 0

    def _stamp_er_log(self, note_id, since):  # er_log.note_id is v13
        pass

    def entity(self, entity_id):               # entity.status is v21
        return self.con.execute(
            "SELECT *, 'active' AS status FROM entity WHERE id=? AND tenant_id=?",
            (entity_id, self.tenant_id)).fetchone()

    def _bring_back(self, entity_ids):
        pass

    def _new_note(self, transcript, ts, request=None, revises_note_id=None):
        return self.con.execute(
            "INSERT INTO note(tenant_id, raw_transcript, created_at) VALUES(?,?,?)",
            (self.tenant_id, transcript, ts)).lastrowid

    def _insert_pending(self, note_id, a, ts):  # pending_reference.extraction is v10
        return self.con.execute(
            "INSERT INTO pending_reference(tenant_id,note_id,reference,kind,"
            "candidate_ids,bindings,created_at) VALUES(?,?,?,?,?,?,?)",
            (self.tenant_id, note_id, a.reference, a.kind,
             json.dumps(a.candidates), json.dumps(a.bindings), ts)).lastrowid

    def _insert_fact(self, pid, f, date, time_, recur, note_id, ts):
        return self.con.execute(             # fact.interaction is v6
            "INSERT INTO fact(tenant_id,entity_id,text,category,event_date,"
            "event_time,recurrence,is_loop,source_note_id,created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)",
            (self.tenant_id, pid, f.text, f.category, date, time_, recur,
             int(f.is_loop), note_id, ts)).lastrowid
