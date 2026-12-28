"""Provider-neutral tenant identity and the versioned HTTP API.

A tenant used to BE a Telegram user id (`tenant.telegram_user_id`; the CLI
squatted on the literal "cli"), so a second client — a web UI, a mobile app —
had no way to name its users without pretending they were Telegram ids, and a
web user whose id happened to equal a Telegram id would have opened that
person's graph. A tenant is now reached through identities: (provider, subject)
pairs in `tenant_identity`, asserted on the wire as `X-User-Id:
<provider>:<subject>`. Every engine route lives under /v1 so the next
incompatible change can ship as /v2 beside it; an export dump carries a
`format_version` for the same reason.
"""
from __future__ import annotations

import sqlite3

import pytest
from fastapi.testclient import TestClient

from relation_os import db, server
from relation_os import telegram_bot as tb
from relation_os.config import Config, ServerConfig
from relation_os.engine import EXPORT_FORMAT_VERSION, Engine
from relation_os.extract import RuleExtractor
from relation_os.server import create_app
from tests.conftest import JPEG, V1Engine, make_engine, v1_database

TOKEN = "t" * 32


def _client(tmp_path, token: str = ""):
    cfg = Config(db_path=str(tmp_path / "t.db"),
                 server=ServerConfig(internal_token=token))
    return TestClient(create_app(cfg))


def _h(user: str, token: str = "") -> dict:
    h = {"X-User-Id": user}
    if token:
        h["X-Internal-Token"] = token
    return h


# ------------------------------------------------------------- the identity

@pytest.mark.parametrize("text,provider,subject", [
    ("telegram:12345", "telegram", "12345"),
    ("cli:local", "cli", "local"),
    ("web:auth0|abc:def", "web", "auth0|abc:def"),   # split on the FIRST colon
    ("oidc.example-1:x", "oidc.example-1", "x"),
])
def test_an_identity_is_provider_then_subject(text, provider, subject):
    i = db.Identity.parse(text)
    assert (i.provider, i.subject) == (provider, subject)
    assert str(i) == text                             # round-trips the wire form


@pytest.mark.parametrize("text", [
    "12345",              # a bare Telegram id: which namespace?
    ":12345", "telegram:", "Telegram:1", "tele gram:1", "1tg:1",
    "telegram: 1", "telegram:a\x00b", "p:" + "x" * (db.MAX_SUBJECT + 1),
    "p" * 33 + ":1",
])
def test_an_unqualified_or_malformed_identity_is_refused(text):
    with pytest.raises(ValueError):
        db.Identity.parse(text)


def test_ensure_tenant_takes_an_identity_never_a_bare_string():
    """A bare string is exactly the ambiguity this removes: refuse it loudly
    rather than guess a provider."""
    con = db.connect(":memory:")
    with pytest.raises(TypeError):
        db.ensure_tenant(con, "12345")


def test_one_subject_under_two_providers_is_two_tenants():
    con = db.connect(":memory:")
    tg = db.ensure_tenant(con, db.Identity("telegram", "42"))
    web = db.ensure_tenant(con, db.Identity("web", "42"))
    assert tg != web
    assert db.ensure_tenant(con, db.Identity("telegram", "42")) == tg  # stable
    assert db.tenant_self_id(con, tg) != db.tenant_self_id(con, web)


def test_tenant_lookup_is_a_primary_key_search():
    """Every request resolves its tenant: one PK seek, never a scan."""
    con = db.connect(":memory:")
    plan = " ".join(r[3] for r in con.execute(
        "EXPLAIN QUERY PLAN SELECT tenant_id FROM tenant_identity "
        "WHERE provider=? AND subject=?", ("telegram", "1")))
    assert "SEARCH" in plan and "PRIMARY KEY" in plan


def test_the_roster_is_scoped_to_one_provider():
    con = db.connect(":memory:")
    for i in (db.Identity("telegram", "111"), db.CLI_IDENTITY,
              db.Identity("web", "u-1"), db.Identity("telegram", "222")):
        db.ensure_tenant(con, i)
    assert db.push_roster(con, "telegram") == ["111", "222"]
    assert db.push_roster(con, "web") == ["u-1"]
    assert db.push_roster(con, "nobody") == []
    with pytest.raises(ValueError):
        db.push_roster(con, "Bad Name")


# -------------------------------------------------------------- migration 2

def _graph(con, tid) -> list:
    return [tuple(r) for r in con.execute(
        "SELECT f.id, e.canonical_name, f.text FROM fact f "
        "JOIN entity e ON e.id = f.entity_id WHERE f.tenant_id=? ORDER BY f.id",
        (tid,))]


def test_v1_tenants_keep_their_ids_and_gain_the_identity_they_were_addressed_by(tmp_path):
    path = str(tmp_path / "v1.db")
    con, tids = v1_database(path, users=("cli", "111", "222"))
    db.set_tenant_tz(con, tids["111"], "Asia/Kolkata")
    for user, tid in tids.items():
        V1Engine(con, RuleExtractor(), tid).ingest(f"person: Arjun; int: {user} pens")
    before = {u: _graph(con, t) for u, t in tids.items()}
    con.close()

    up = db.upgrade_file(path)
    assert (up.from_version, up.to_version) == (1, db.SCHEMA_VERSION)
    con = db.connect(path)
    assert {(r["provider"], r["subject"]): r["tenant_id"] for r in con.execute(
        "SELECT * FROM tenant_identity")} == {
        ("cli", "local"): tids["cli"], ("telegram", "111"): tids["111"],
        ("telegram", "222"): tids["222"]}
    # Same tenant ids, so every graph row still belongs to its owner.
    assert db.ensure_tenant(con, db.CLI_IDENTITY) == tids["cli"]
    assert db.ensure_tenant(con, db.Identity("telegram", "111")) == tids["111"]
    assert {u: _graph(con, t) for u, t in tids.items()} == before
    assert db.tenant_tz(con, tids["111"]) == "Asia/Kolkata"
    # The rebuilt tenant table is the fresh shape (no identity column — v4
    # adds only the rewrite generation, v16 the next push moment), and still
    # a real parent.
    assert [r["name"] for r in con.execute("PRAGMA table_info(tenant)")] == [
        "id", "created_at", "tz", "generation", "push_at",
        "push_app", "model_day", "model_tokens"]
    assert con.execute("PRAGMA foreign_key_check").fetchall() == []
    with pytest.raises(sqlite3.IntegrityError):
        con.execute("INSERT INTO note(tenant_id, raw_transcript, created_at) "
                    "VALUES(9999, 'x', 0)")


def test_an_upgraded_file_is_shaped_like_a_fresh_one(tmp_path):
    from tests.test_migrations import _shape
    path = str(tmp_path / "v1.db")
    v1_database(path, users=("cli", "7"))[0].close()
    db.upgrade_file(path)
    assert _shape(db.connect(path)) == _shape(db.connect(":memory:"))


def test_a_rebuild_that_would_orphan_rows_is_refused(tmp_path, monkeypatch):
    """A table rebuild runs with foreign keys off (SQLite cannot drop a parent
    otherwise); the step then proves nothing points nowhere, or rolls back."""
    path = str(tmp_path / "v1.db")
    con, tids = v1_database(path, users=("cli",))
    con.close()

    def lossy(con):
        _orig(con)
        con.execute("DELETE FROM tenant")           # a buggy rebuild
    _orig = db.MIGRATIONS[1].apply
    broken = db.Migration(2, db.MIGRATIONS[1].name, lossy,
                          rebuilds=db.MIGRATIONS[1].rebuilds)
    monkeypatch.setattr(db, "MIGRATIONS", (db.MIGRATIONS[0], broken))
    with pytest.raises(db.SchemaError, match="tenant"):
        db.upgrade_file(path)
    con = sqlite3.connect(path)
    assert con.execute("PRAGMA user_version").fetchone()[0] == 1
    assert con.execute("SELECT COUNT(*) FROM tenant").fetchone()[0] == 1
    con.close()


# --------------------------------------------------------------- the wire

def test_the_header_carries_provider_and_subject(tmp_path):
    c = _client(tmp_path)
    r = c.post("/v1/notes", json={"text": "person: Arjun; int: pens"},
               headers=_h("telegram:42"))
    assert r.status_code == 200
    facts = c.get("/v1/facts", headers=_h("telegram:42")).json()["facts"]
    assert [f["text"] for f in facts] == ["pens"]
    # Same subject, another provider: a stranger with an empty graph.
    assert c.get("/v1/facts", headers=_h("web:42")).json()["facts"] == []


def test_an_unqualified_header_is_a_400_naming_the_format(tmp_path):
    """A bare id is refused, never defaulted to Telegram: guessing a namespace
    is how a web user lands in a Telegram user's graph."""
    c = _client(tmp_path)
    r = c.get("/v1/facts", headers=_h("42"))
    assert r.status_code == 400 and "telegram:12345" in r.json()["detail"]
    con = sqlite3.connect(str(tmp_path / "t.db"))
    assert con.execute("SELECT COUNT(*) FROM tenant").fetchone()[0] == 0  # none made
    con.close()


def test_roster_route_is_per_provider_and_takes_only_the_client_token(tmp_path):
    c = _client(tmp_path, TOKEN)
    for user in ("telegram:111", "web:u-1", "cli:local", "telegram:222"):
        c.post("/v1/notes", json={"text": "person: X; int: y"},
               headers=_h(user, TOKEN))
    url = "/v1/tenants/push-roster"
    tok = {"X-Internal-Token": TOKEN}
    assert c.get(url, params={"provider": "telegram"}).status_code == 401
    assert c.get(url, params={"provider": "telegram"},
                 headers=_h("telegram:111")).status_code == 401
    assert c.get(url, params={"provider": "telegram"}, headers=tok).json() == {
        "provider": "telegram", "subjects": ["111", "222"]}
    assert c.get(url, params={"provider": "web"}, headers=tok).json()[
        "subjects"] == ["u-1"]
    assert c.get(url, params={"provider": "Bad Name"},
                 headers=tok).status_code == 400


def test_every_engine_route_is_versioned(tmp_path):
    """Only liveness (and FastAPI's own docs) sit outside /v1: /health is what
    compose and load balancers probe, and it must not move with the API."""
    paths = set(_client(tmp_path).get("/openapi.json").json()["paths"])
    assert {p for p in paths if not p.startswith(server.API_PREFIX + "/")} == {
        "/health"}
    assert len(paths) >= 25


def test_an_unversioned_engine_path_is_not_served(tmp_path):
    c = _client(tmp_path)
    assert c.get("/facts", headers=_h("telegram:1")).status_code == 404
    assert c.get("/v1/facts", headers=_h("telegram:1")).status_code == 200
    assert c.get("/health").status_code == 200


def test_media_urls_point_inside_the_versioned_api(tmp_path):
    c = _client(tmp_path)
    h = _h("telegram:1")
    c.post("/v1/notes", json={"text": "person: Arjun; int: pens"}, headers=h)
    assert c.post("/v1/media", data={"person": "Arjun"}, headers=h,
                  files={"file": ("a.jpg", JPEG, "image/jpeg")}).status_code == 200
    url = c.get("/v1/media/Arjun", headers=h).json()["media"][0]["url"]
    assert url.startswith(server.API_PREFIX + "/media/file/")
    assert c.get(url, headers=h).content == JPEG


def test_openapi_reports_the_package_version(tmp_path):
    from relation_os import __version__
    assert _client(tmp_path).get("/openapi.json").json()["info"][
        "version"] == __version__


# ------------------------------------------------------------------ the bot

def test_the_bot_speaks_the_servers_api_version():
    """The bot keeps its own copy (it must import without FastAPI) — pinned
    equal, the CLEAR_CONFIRM convention."""
    assert tb.API_PREFIX == server.API_PREFIX


def test_the_bot_asserts_telegram_identities_and_reads_only_its_roster(monkeypatch):
    calls = []

    def fake_http(method, url, payload=None, headers=None):
        calls.append((url, headers))
        if "/tenants/push-roster" in url:
            return {"provider": "telegram", "subjects": ["111", "not-a-chat"]}
        return {"due": []}
    monkeypatch.setattr(tb, "_http", fake_http)
    cfg = Config()
    cfg.server.internal_token = TOKEN
    bot = tb.Bot(cfg)
    assert bot.push_roster() == [111]               # a subject must be a chat id
    assert calls[0][0] == ("http://127.0.0.1:8321/v1/tenants/push-roster"
                           "?provider=telegram&due=true")
    assert bot.tenant_headers(7)["X-User-Id"] == "telegram:7"
    assert bot.api == "http://127.0.0.1:8321/v1"


# ------------------------------------------------------------- export format

def test_an_export_names_its_format_version():
    assert make_engine().export()["format_version"] == EXPORT_FORMAT_VERSION


def test_a_dump_from_before_format_versions_still_restores():
    src = make_engine()
    src.ingest("person: Arjun; int: pens")
    dump = src.export()
    del dump["format_version"]
    dst = make_engine()
    dst.import_graph(dst.prepare_import(dump))
    assert [f["text"] for f in dst.ask("pens")] == ["pens"]


@pytest.mark.parametrize("version,match", [
    (EXPORT_FORMAT_VERSION + 1, "newer"), (0, "format_version"),
    ("1", "format_version"), (True, "format_version")])
def test_a_dump_this_release_cannot_read_is_refused_before_anything_is_touched(
        version, match):
    e = make_engine()
    e.ingest("person: Arjun; int: pens")
    dump = e.export()
    dump["format_version"] = version
    with pytest.raises(ValueError, match=match):
        e.prepare_import(dump)
    assert [f["text"] for f in e.ask("pens")] == ["pens"]   # graph untouched
