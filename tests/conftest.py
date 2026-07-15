"""Shared fixtures for multi-tenant tests."""
from secondbrain import db
from secondbrain.engine import Engine
from secondbrain.extract import RuleExtractor

# Default test tenant: first SELF row gets id=0 (DEFAULT_SELF_ID).
DEFAULT_TG_USER = "cli"


def make_engine(telegram_user_id: str = DEFAULT_TG_USER, extractor=None, con=None):
    """In-memory Engine for a named tenant (default 'cli' keeps SELF_ID==0)."""
    if con is None:
        con = db.connect(":memory:")
    tid = db.ensure_tenant(con, telegram_user_id)
    return Engine(con, extractor or RuleExtractor(), tid)


def tenant_headers(telegram_user_id: str | int = DEFAULT_TG_USER,
                   internal_token: str = "") -> dict:
    h = {"X-Telegram-User-Id": str(telegram_user_id)}
    if internal_token:
        h["X-Internal-Token"] = internal_token
    return h
