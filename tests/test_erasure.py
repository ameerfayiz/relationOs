"""Erasure: what a wipe deletes, and what a tenant may read back.

Photo files used to have no owner. The server wrote them, `_wipe_tenant`
deleted only their rows, and nothing ever deleted a file — so /clear left every
photo on disk. The file server also returned whatever path a media row held,
and a graph restore copies `local_path` verbatim from the dump: one crafted
.json sent to the bot read another tenant's photo, or any file the server
could open. There was also no way to delete an account, only its graph.

Now `media.MediaStore` owns the files: one directory per tenant, served only
from there, swept after every wholesale rewrite (clear, restore, account
deletion), rows committed first. `/clear` takes `scope: account` to forget the
user as well — identities, timezone, everything.
"""
from __future__ import annotations

import io
import os
import sqlite3

import pytest
from fastapi.testclient import TestClient

from relation_os import db, server
from relation_os import telegram_bot as tb
from relation_os.config import Config, ServerConfig
from relation_os.media import MediaStore
from relation_os.server import CLEAR_CONFIRM, create_app
from tests.conftest import JPEG, make_engine

A, B = {"X-User-Id": "telegram:1"}, {"X-User-Id": "telegram:2"}


def _client(tmp_path) -> TestClient:
    return TestClient(create_app(Config(
        db_path=str(tmp_path / "t.db"), media_dir=str(tmp_path / "media"),
        server=ServerConfig())))


def _photo(c, h, person="Arjun", data=JPEG, name="a.jpg") -> str:
    """Upload a photo of `person`; return the file path the server stored."""
    c.post("/v1/notes", json={"text": f"person: {person}; int: pens"}, headers=h)
    mid = c.post("/v1/media", data={"person": person}, headers=h,
                 files={"file": (name, io.BytesIO(data if data.startswith(JPEG) else JPEG + data))}).json()["media_id"]
    con = sqlite3.connect(str(c.app_state_db))
    try:
        return con.execute("SELECT local_path FROM media WHERE id=?",
                           (mid,)).fetchone()[0]
    finally:
        con.close()


@pytest.fixture
def c(tmp_path):
    client = _client(tmp_path)
    client.app_state_db = tmp_path / "t.db"
    return client


def _tenant_dir(tmp_path, c, h) -> str:
    tid = c.get("/v1/export", headers=h).json()["tenant_id"]
    return os.path.join(str(tmp_path / "media"), str(tid))


# ------------------------------------------------------------------ /clear

def test_clear_deletes_the_callers_photo_files_and_nobody_elses(c, tmp_path):
    mine, theirs = _photo(c, A), _photo(c, B)
    r = c.post("/v1/clear", json={"confirm": CLEAR_CONFIRM}, headers=A)
    assert r.status_code == 200
    assert r.json()["scope"] == "graph" and r.json()["removed"]["files"] == 1
    assert not os.path.exists(mine)
    assert not os.path.exists(os.path.dirname(mine))      # the empty dir too
    assert os.path.exists(theirs)                          # another tenant's
    # The account itself survives a graph clear.
    assert c.get("/v1/entities", headers=A).json()["total"] == 0


# ------------------------------------------------------- account deletion

def test_deleting_the_account_forgets_the_user_entirely(c):
    photo = _photo(c, A)
    c.post("/v1/tenant/tz", json={"tz": "Asia/Kolkata"}, headers=A)
    _photo(c, B)
    def tenants():
        con = sqlite3.connect(str(c.app_state_db))
        try:
            return con.execute("SELECT COUNT(*) FROM tenant").fetchone()[0]
        finally:
            con.close()
    before = tenants()

    r = c.post("/v1/clear", json={"confirm": CLEAR_CONFIRM, "scope": "account"},
               headers=A)
    assert r.status_code == 200 and r.json()["scope"] == "account"
    assert r.json()["removed"]["files"] == 1 and not os.path.exists(photo)
    assert tenants() == before - 1
    con = sqlite3.connect(str(c.app_state_db))
    assert con.execute("SELECT COUNT(*) FROM tenant_identity WHERE provider="
                       "'telegram' AND subject='1'").fetchone()[0] == 0
    con.close()

    # The same identity later starts a brand-new, empty account.
    assert c.get("/v1/facts", headers=A).json()["facts"] == []
    assert c.post("/v1/tenant/tz", json={"tz": ""}, headers=A).json()["tz"] is None
    # Nobody else noticed.
    assert [f["text"] for f in c.get("/v1/facts", headers=B).json()["facts"]] == ["pens"]


def test_a_deleted_account_gets_no_more_pushes(tmp_path):
    c = TestClient(create_app(Config(
        db_path=str(tmp_path / "t.db"), media_dir=str(tmp_path / "m"),
        server=ServerConfig(internal_token="t" * 32))))
    tok = {"X-Internal-Token": "t" * 32}
    for h in (A, B):
        c.post("/v1/notes", json={"text": "person: X; int: y"}, headers={**h, **tok})
    c.post("/v1/clear", json={"confirm": CLEAR_CONFIRM, "scope": "account"},
           headers={**A, **tok})
    assert c.get("/v1/tenants/push-roster", params={"provider": "telegram"},
                 headers=tok).json()["subjects"] == ["2"]


def test_account_deletion_needs_the_same_confirmation(c):
    _photo(c, A)
    r = c.post("/v1/clear", json={"confirm": "yes", "scope": "account"}, headers=A)
    assert r.status_code == 422
    assert c.post("/v1/clear", json={"confirm": CLEAR_CONFIRM, "scope": "all"},
                  headers=A).status_code == 422          # not a scope
    assert len(c.get("/v1/facts", headers=A).json()["facts"]) == 1


def test_an_erasure_that_would_orphan_rows_deletes_nothing(monkeypatch):
    """Deleting a tenant with a tenant-scoped table missing from _WIPE_ORDER
    must fail the COMMIT (foreign keys), not leave rows pointing at nobody."""
    e = make_engine("alice")
    e.ingest("person: Arjun; int: pens")
    monkeypatch.setattr(type(e), "_WIPE_ORDER",
                        tuple(t for t in e._WIPE_ORDER if t != "note"))
    with pytest.raises(sqlite3.IntegrityError):
        e.delete_account()
    assert e.con.execute("SELECT COUNT(*) FROM fact WHERE tenant_id=?",
                         (e.tenant_id,)).fetchone()[0] == 1
    assert db.ensure_tenant(e.con, db.Identity("telegram", "alice")) == e.tenant_id


# --------------------------------------------------------------- restore

def test_restoring_your_own_export_keeps_its_photos_and_sweeps_the_rest(c, tmp_path):
    kept = _photo(c, A, data=b"KEPT")
    dump = c.get("/v1/export", headers=A).json()
    later = _photo(c, A, person="Divya", data=b"LATER")   # not in the dump

    r = c.post("/v1/import/graph", headers=A, files={
        "file": ("g.json", io.BytesIO(__import__("json").dumps(dump).encode()))})
    assert r.status_code == 200 and r.json()["removed"]["files"] == 1
    assert os.path.exists(kept) and not os.path.exists(later)
    url = c.get("/v1/media/Arjun", headers=A).json()["media"][0]["url"]
    assert c.get(url, headers=A).content == JPEG + b"KEPT"


def test_a_restored_path_is_served_only_from_the_callers_own_directory(c, tmp_path):
    """A dump is input. A media row naming another tenant's photo — or any file
    on the server — reads as no file, and the sweep never touches it."""
    theirs = _photo(c, B, data=b"PRIVATE")
    secret = tmp_path / "server-secret.txt"
    secret.write_bytes(b"TOKEN")
    dump = c.get("/v1/export", headers=A).json()
    dump["entities"].append({"id": 999, "canonical_name": "Arjun",
                             "kind": "person", "importance": 0.5, "created_at": 0})
    dump["aliases"].append({"entity_id": 999, "name": "Arjun"})
    dump["media"] = [{"id": 1, "entity_id": 999, "local_path": p, "kind": "photo"}
                     for p in (theirs, str(secret),
                               os.path.join(os.path.dirname(theirs), "..", "..",
                                            "server-secret.txt"))]
    r = c.post("/v1/import/graph", headers=A, files={
        "file": ("g.json", io.BytesIO(__import__("json").dumps(dump).encode()))})
    assert r.status_code == 200
    for m in c.get("/v1/media/Arjun", headers=A).json()["media"]:
        assert c.get(m["url"], headers=A).status_code == 404
    assert open(theirs, "rb").read() == JPEG + b"PRIVATE" and secret.exists()


# ---------------------------------------------------------------- uploads

@pytest.mark.parametrize("name", ["../../escape.jpg", "/etc/x.png", "a.j/pg",
                                  "noext", "a.verylongextension", "a.jp g"])
def test_an_upload_name_never_chooses_where_the_file_goes(c, tmp_path, name):
    path = _photo(c, A, name=name)
    assert os.path.dirname(os.path.realpath(path)) == os.path.realpath(
        _tenant_dir(tmp_path, c, A))
    assert c.get(c.get("/v1/media/Arjun", headers=A).json()["media"][0]["url"],
                 headers=A).status_code == 200


# ------------------------------------------------------------- the store

def test_the_sweep_deletes_only_unnamed_files_inside_the_tenant_directory(tmp_path):
    store = MediaStore(str(tmp_path / "media"))
    keep, drop = store.save(7, JPEG), store.save(7, JPEG)
    outside = tmp_path / "outside.txt"
    outside.write_text("mine")
    os.symlink(outside, os.path.join(store.tenant_dir(7), "link.jpg"))

    assert store.sweep(7, keep=[keep]) == 2              # drop + the link
    assert os.path.exists(keep) and not os.path.exists(drop)
    assert outside.read_text() == "mine"                 # link removed, not target
    assert store.resolve(7, keep) == os.path.realpath(keep)
    assert store.resolve(8, keep) is None                # another tenant's file
    assert store.sweep(7) == 1 and not os.path.exists(store.tenant_dir(7))
    assert store.sweep(7) == 0                           # nothing there: no error


def test_a_store_that_handles_no_photo_creates_no_directory(tmp_path):
    MediaStore(str(tmp_path / "media"))
    assert not (tmp_path / "media").exists()


# ------------------------------------------------------------------ bot

def test_bot_deleteaccount_warns_then_deletes_on_the_tap(monkeypatch):
    posted = {}

    def fake_http(method, url, payload=None, headers=None):
        if url.endswith("/clear"):
            posted["payload"] = payload
            return {"scope": "account", "removed": {
                "entity": 3, "fact": 9, "note": 4, "files": 2}}
        return {}
    monkeypatch.setattr(tb, "_http", fake_http)
    bot = tb.Bot(Config())
    offer = bot.handle(555, "/deleteaccount", user_id=1)
    assert isinstance(offer, tb.Reply) and "account" in offer.text
    assert "cannot be undone" in offer.text and not posted   # nothing yet
    out = bot.handle_callback({"id": "cq", "data": "ci", "from": {"id": 1}})
    assert posted["payload"] == {"confirm": tb.CLEAR_CONFIRM, "scope": "account"}
    assert "account deleted" in out and "2 photo file(s)" in out
    assert "isn't open" in bot.handle_callback(
        {"id": "cq", "data": "ci", "from": {"id": 1}})       # consumed


def test_bot_spells_the_scopes_the_server_accepts():
    import typing
    scopes = typing.get_args(server.ClearIn.model_fields["scope"].annotation)
    assert set(scopes) == {"graph", "account"}
