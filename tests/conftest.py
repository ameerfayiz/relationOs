"""Shared fixtures for multi-tenant tests."""
from relation_os import db
from relation_os.engine import Engine
from relation_os.extract import RuleExtractor

# Default test tenant: first SELF row gets id=0 (DEFAULT_SELF_ID).
DEFAULT_TG_USER = "cli"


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
