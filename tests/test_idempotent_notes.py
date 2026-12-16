"""Idempotent notes: one client request writes at most one note.

A note was identified only by the row id the server gave it, so a retried
request could not be recognised: a timeout after the server had saved, then a
resend, stored every fact twice — and facts are append-only, so the duplicate
stays. Now a note-writing request may carry `Idempotency-Key`; the key lives on
the note row (unique per tenant, migration 3), a repeat writes nothing and
answers the note's current receipt with "replayed": true, and the check runs
before any provider call. The bot keys every message as
"<chat_id>:<message_id>" and retries keyed writes on transient failures.
"""
from __future__ import annotations

import io
import sqlite3
import urllib.error

import pytest
from fastapi.testclient import TestClient

from relation_os import config as cfg_mod
from relation_os import db, server
from relation_os import telegram_bot as tb
from relation_os.config import Config, ServerConfig
from relation_os.engine import MAX_CLIENT_KEY, ClientRequest, check_client_key
from relation_os.extract import RuleExtractor
from relation_os.intent import RuleIntentClassifier
from relation_os.server import create_app
from tests.conftest import V1Engine, make_engine, v1_database

H = {"X-User-Id": "telegram:1"}
NOTE = {"text": "person: Arjun; int: fountain pens"}


def _client(tmp_path) -> TestClient:
    return TestClient(create_app(Config(db_path=str(tmp_path / "t.db"),
                                        media_dir=str(tmp_path / "m"),
                                        server=ServerConfig())))


def _keyed(key: str) -> dict:
    return {**H, "Idempotency-Key": key}


def _count(c, table: str) -> int:
    return c.app.state.make_engine("telegram:1").con.execute(
        f"SELECT COUNT(*) FROM {table}").fetchone()[0]


# ---------------------------------------------------------------- /notes

def test_a_retried_note_is_saved_once_and_answered_from_the_first(tmp_path):
    c = _client(tmp_path)
    first = c.post("/v1/notes", json=NOTE, headers=_keyed("42:7")).json()
    again = c.post("/v1/notes", json=NOTE, headers=_keyed("42:7")).json()
    assert (first["replayed"], again["replayed"]) == (False, True)
    assert again["note_id"] == first["note_id"]
    assert again["facts"] == first["facts"]
    assert (_count(c, "note"), _count(c, "fact")) == (1, 1)


def test_without_a_key_nothing_changes(tmp_path):
    """Keys are opt-in: identical text twice is two notes, as before — only
    the client knows whether a repeat is a retry or a second remark."""
    c = _client(tmp_path)
    c.post("/v1/notes", json=NOTE, headers=H)
    c.post("/v1/notes", json=NOTE, headers=_keyed("42:7"))
    c.post("/v1/notes", json=NOTE, headers=_keyed("42:8"))
    assert _count(c, "note") == 3


def test_a_key_is_scoped_to_its_user(tmp_path):
    c = _client(tmp_path)
    for uid in ("telegram:1", "telegram:2"):
        r = c.post("/v1/notes", json=NOTE,
                   headers={"X-User-Id": uid, "Idempotency-Key": "1:1"}).json()
        assert r["replayed"] is False and len(r["facts"]) == 1


def test_a_parked_note_replays_its_question_not_a_second_one(tmp_path):
    c = _client(tmp_path)
    c.post("/v1/notes", json={"text": "person: Arjun Rao; int: chess"}, headers=H)
    c.post("/v1/notes", json={"text": "person: Arjun Nair; int: golf"}, headers=H)
    ask = {"text": "person: Arjun; int: tea"}
    first = c.post("/v1/notes", json=ask, headers=_keyed("9:1")).json()
    assert first["pending_references"], first
    again = c.post("/v1/notes", json=ask, headers=_keyed("9:1")).json()
    assert again["replayed"] is True
    ref, ref2 = first["pending_references"][0], again["pending_references"][0]
    assert (ref2["id"], ref2["reference"], ref2["allow_new"]) == (
        ref["id"], ref["reference"], ref["allow_new"])
    assert [x["id"] for x in ref2["candidates"]] == [
        x["id"] for x in ref["candidates"]]
    assert _count(c, "pending_reference") == 1

    # Answered since: the replay is now the saved note.
    pick = ref["candidates"][0]["id"]
    c.post(f"/v1/references/{ref['id']}/select", json={"candidate_id": pick},
           headers=H)
    done = c.post("/v1/notes", json=ask, headers=_keyed("9:1")).json()
    assert done["pending_references"] == [] and [f["text"] for f in done["facts"]] == ["tea"]


def test_a_retry_that_raced_the_original_still_writes_once():
    """Both attempts extract (outside the lock); the second reaches the write
    after the first committed — the key is checked again there."""
    e = make_engine()
    p1, p2 = e.prepare_note(NOTE["text"]), e.prepare_note(NOTE["text"])
    first = e.defer_or_ingest(NOTE["text"], prepared=p1, request=ClientRequest.of("r:1", NOTE["text"]))
    second = e.defer_or_ingest(NOTE["text"], prepared=p2, request=ClientRequest.of("r:1", NOTE["text"]))
    assert second["replayed"] and second["note_id"] == first["note_id"]
    assert e.con.execute("SELECT COUNT(*) FROM fact").fetchone()[0] == 1


def test_the_database_refuses_a_second_note_for_one_key():
    e = make_engine()
    e._new_note("a", 0, ClientRequest.of("k", "a"))
    with pytest.raises(sqlite3.IntegrityError):
        e._new_note("b", 0, ClientRequest.of("k", "a"))


# -------------------------------------------- /message and /notes/audio

class _CountingClassifier(RuleIntentClassifier):
    calls = 0

    def classify(self, text):
        type(self).calls += 1
        return super().classify(text)


def test_a_retried_message_is_not_classified_again(tmp_path, monkeypatch):
    _CountingClassifier.calls = 0
    monkeypatch.setattr(cfg_mod, "build_intent_classifier",
                        lambda cfg: _CountingClassifier())
    c = _client(tmp_path)
    first = c.post("/v1/message", json=NOTE, headers=_keyed("5:5")).json()
    again = c.post("/v1/message", json=NOTE, headers=_keyed("5:5")).json()
    assert first["intent"] == again["intent"] == "note"
    assert again["replayed"] and again["note_id"] == first["note_id"]
    assert _CountingClassifier.calls == 1 and _count(c, "fact") == 1


def test_a_retried_voice_note_is_not_transcribed_again(tmp_path, monkeypatch):
    import relation_os.stt as stt
    calls = []
    monkeypatch.setattr(stt.GroqTranscriber, "transcribe",
                        lambda self, data, filename="x": calls.append(1) or NOTE["text"])
    c = _client(tmp_path)
    post = lambda: c.post("/v1/notes/audio", headers=_keyed("8:3"),  # noqa: E731
                          files={"file": ("v.ogg", io.BytesIO(b"OGG"))}).json()
    first, again = post(), post()
    assert again["replayed"] and again["transcript"] == first["transcript"]
    assert len(calls) == 1 and _count(c, "fact") == 1


# ------------------------------------------------------------ the key

@pytest.mark.parametrize("key", ["", " k", "k ", "a\tb", "x" * (MAX_CLIENT_KEY + 1)])
def test_a_malformed_key_is_refused(key):
    with pytest.raises(ValueError):
        check_client_key(key)


def test_a_malformed_key_is_a_400_and_writes_nothing(tmp_path):
    c = _client(tmp_path)
    r = c.post("/v1/notes", json=NOTE, headers=_keyed("x" * (MAX_CLIENT_KEY + 1)))
    assert r.status_code == 400 and "Idempotency-Key" in r.json()["detail"]
    assert _count(c, "note") == 0


def test_the_key_lookup_is_an_index_search():
    con = db.connect(":memory:")
    plan = " ".join(r[3] for r in con.execute(
        "EXPLAIN QUERY PLAN SELECT id, raw_transcript FROM note "
        "WHERE tenant_id=? AND client_key=?", (1, "k")))
    assert "note_client_key" in plan


def test_upgraded_notes_have_no_key_and_new_ones_can(tmp_path):
    path = str(tmp_path / "v1.db")
    con, tids = v1_database(path)
    V1Engine(con, RuleExtractor(), tids["cli"]).ingest(NOTE["text"])
    con.close()
    db.upgrade_file(path)
    con = db.connect(path)
    assert [tuple(r) for r in con.execute(
        "SELECT raw_transcript, client_key FROM note")] == [(NOTE["text"], None)]
    e = make_engine(con=con)
    req = ClientRequest.of("k:1", "person: Divya; int: chess")
    e.defer_or_ingest("person: Divya; int: chess", request=req)
    assert e.replay_note(req)["replayed"]


def test_an_export_carries_no_request_keys():
    e = make_engine()
    e.defer_or_ingest(NOTE["text"], request=ClientRequest.of("k:1", NOTE["text"]))
    assert all(not ({"client_key", "client_fingerprint", "client_receipt"} & set(n))
               for n in e.export()["notes"])


# ------------------------------------------------------------------ bot

def test_the_bot_and_server_name_one_header():
    assert tb.IDEMPOTENCY_HEADER == server.IDEMPOTENCY_HEADER


def test_the_bot_keys_each_message_by_chat_and_message_id(monkeypatch):
    seen = []

    def fake_http(method, url, payload=None, headers=None):
        seen.append((url, (headers or {}).get("Idempotency-Key")))
        return {"intent": "note", "note_id": 1, "facts": [], "gifts": [],
                "edges": [], "contacts": [], "aliases": [],
                "pending_confirms": [], "pending_references": []}
    monkeypatch.setattr(tb, "_http", fake_http)
    bot = tb.Bot(Config())
    bot.route(555, {"message_id": 77, "from": {"id": 1}, "text": "met Arjun"})
    bot.route(555, {"message_id": 78, "from": {"id": 1}, "text": "/note met Divya"})
    assert seen == [("http://127.0.0.1:8321/v1/message", "555:77"),
                    ("http://127.0.0.1:8321/v1/notes", "555:78")]


class _Resp:
    def __init__(self, body=b'{"ok": true}'):
        self.body = body

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _flaky(monkeypatch, failures):
    """urlopen that raises each of `failures` once, then answers."""
    sent = []

    def urlopen(req, timeout=None):
        sent.append(req.get_header("Idempotency-key"))
        if len(sent) <= len(failures):
            raise failures[len(sent) - 1]
        return _Resp()
    monkeypatch.setattr(tb.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(tb, "_RETRY_DELAYS", (0.0, 0.0))
    return sent


def _http_error(code):
    return urllib.error.HTTPError("u", code, "x", {}, io.BytesIO(b""))


def test_a_keyed_write_is_retried_through_transient_failures(monkeypatch):
    sent = _flaky(monkeypatch, [TimeoutError(), _http_error(503)])
    assert tb._http("POST", "http://s/v1/notes", {}, {"Idempotency-Key": "1:2"}) == {
        "ok": True}
    assert sent == ["1:2", "1:2", "1:2"]                  # the same key each time


@pytest.mark.parametrize("headers,failure", [
    ({}, TimeoutError()),                                  # unkeyed: never retried
    ({"Idempotency-Key": "1:2"}, _http_error(500)),        # a bug, not transient
    ({"Idempotency-Key": "1:2"}, _http_error(422)),        # the request is wrong
])
def test_other_failures_are_not_retried(monkeypatch, headers, failure):
    sent = _flaky(monkeypatch, [failure])
    with pytest.raises(type(failure)):
        tb._http("POST", "http://s/v1/notes", {}, headers)
    assert len(sent) == 1


def test_a_keyed_write_gives_up_after_its_retries(monkeypatch):
    sent = _flaky(monkeypatch, [TimeoutError()] * 5)
    with pytest.raises(TimeoutError):
        tb._http("POST", "http://s/v1/notes", {}, {"Idempotency-Key": "1:2"})
    assert len(sent) == 1 + len(tb._RETRY_DELAYS)
