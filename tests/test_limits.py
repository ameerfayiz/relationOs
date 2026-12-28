"""What one user may take of a server they share: model tokens a day
(`allowance`, counted at the one model-call seam, `llm.post`), the size of a
request, and what `/health` tells a stranger."""
import datetime as dt
import io
import json
import sqlite3
import threading

import pytest
from fastapi.testclient import TestClient

from relation_os import auth, db, llm, server, stt
from relation_os import config as cfg_mod
from relation_os.allowance import AllowanceSpent
from relation_os.config import (AuthConfig, Config, ConfigError, EmbedConfig,
                                LimitsConfig, LLMConfig, ProfileConfig, ServerConfig,
                                STTConfig)
from relation_os.engine import Engine
from relation_os.extract import RuleExtractor
from relation_os.server import create_app
from tests import oidc
from tests.conftest import JPEG, V1Engine, v1_database
from tests.test_reply_latency import _Provider

NOON = dt.datetime(2027, 3, 10, 12, tzinfo=dt.timezone.utc).timestamp()


def _h(uid=7):
    return {"X-User-Id": f"telegram:{uid}"}


class _Priced(_Provider):
    """The provider, saying what each call used: `cost` tokens a completion."""
    cost = 100

    def __call__(self, req, timeout):
        out = json.loads(super().__call__(req, timeout))
        if "choices" in out:
            out["usage"] = {"prompt_tokens": self.cost - 1, "completion_tokens": 1,
                            "total_tokens": self.cost}
        return json.dumps(out).encode()


@pytest.fixture
def life(tmp_path, monkeypatch):
    """`life(limit)` -> (client, provider): a server at noon UTC."""
    def make(limit, **kw):
        p = _Priced()
        monkeypatch.setattr(llm, "_send", p)
        monkeypatch.setattr(auth, "http_fetch", oidc.Provider().fetch)
        c = TestClient(create_app(Config(
            db_path=str(tmp_path / "t.db"), media_dir=str(tmp_path / "m"),
            server=ServerConfig(),
            llm=LLMConfig(provider="gemini", gemini_api_key="k", groq_api_key="k"),
            embed=EmbedConfig(provider="gemini"), stt=STTConfig(provider="groq"),
            auth=AuthConfig(oidc_clients={"google": [oidc.CLIENT_ID]}),
            limits=LimitsConfig(model_tokens_per_day=limit), **kw)),
            raise_server_exceptions=False)
        c.app.state.allowance.clock = lambda: NOON
        return c, p
    return make


def _say(c, text, uid=7, **headers):
    return c.post("/v1/message", json={"text": text}, headers={**_h(uid), **headers})


def _used(c, uid=7):
    return c.app.state.allowance.used(db.Identity("telegram", str(uid)))


def _spend(c, tokens=1000, uid=7):
    c.get("/v1/entities", headers=_h(uid))                # they have an account
    c.app.state.allowance.add(db.Identity("telegram", str(uid)), tokens)


def _rows(c, table, uid=7):
    e = c.app.state.make_engine(f"telegram:{uid}")
    return e.con.execute(f"SELECT COUNT(*) FROM {table} WHERE tenant_id=?",
                         (e.tenant_id,)).fetchone()[0]


# ---- what a call counts as ---------------------------------------------------

@pytest.mark.parametrize("answer, sent, tokens", [
    ({"usage": {"prompt_tokens": 90, "completion_tokens": 10, "total_tokens": 100}}, 9, 100),
    ({"usage": {"input_tokens": 90, "output_tokens": 10}}, 9, 100),        # Anthropic
    ({"usage": {"input_tokens": 90, "output_tokens": None}}, 9, 90),
    ({"text": "hello", "duration": 10.2}, 9, 327),                         # speech
    ({"data": []}, 4000, 1000),                                            # embedding
    ({"usage": None}, 4000, 1000), ({"usage": {}}, 3, 1),                  # never free
])
def test_every_answer_is_worth_something(answer, sent, tokens):
    assert llm.tokens_of(answer, sent) == tokens


def test_every_call_a_message_makes_is_counted_the_overlapped_ones_too(life):
    c, p = life(10_000)
    assert _say(c, "Arjun likes tea").status_code == 200
    assert p.kinds() == ["embed", "extract", "intent"]
    # extraction runs ahead, on another thread, for the same user
    assert 200 < _used(c) < 400
    assert _used(c, 8) == 0


# ---- spent -------------------------------------------------------------------

def test_a_spent_day_says_so_writes_nothing_and_costs_nobody_else(life):
    c, p = life(1000)
    assert _say(c, "Arjun likes tea").status_code == 200
    _spend(c)
    p.calls.clear()
    notes = _rows(c, "note")
    r = _say(c, "Arjun likes running")
    assert r.status_code == 429 and r.headers["Retry-After"] == str(12 * 3600)
    assert "AI allowance" in r.json()["detail"] and "12 hours" in r.json()["detail"]
    assert p.calls == [] and _rows(c, "note") == notes
    assert _say(c, "Arjun likes tea", uid=8).status_code == 200


def test_a_day_that_ends_in_the_middle_of_a_message_writes_nothing(life):
    """Something of it ran, and what came next found the day spent."""
    c, p = life(100)
    assert _say(c, "Arjun likes tea").status_code == 429
    assert "embed" not in p.kinds() and _used(c) in (100, 200)
    assert _rows(c, "note") == 0 and _rows(c, "entity") == 1


def test_what_needs_no_model_still_answers(life):
    c, _ = life(1000)
    _say(c, "Arjun likes tea")
    _spend(c)
    assert _say(c, "hello").status_code == 429
    arjun = c.get("/v1/entities", headers=_h()).json()["entities"][0]["id"]
    for path in ("/v1/entities", f"/v1/facts?entity_id={arjun}", "/v1/agenda",
                 "/v1/due-briefings", "/v1/export", "/v1/notes?q=tea", "/v1/recap"):
        assert c.get(path, headers=_h()).status_code == 200, path
    fact = c.get("/v1/facts", headers=_h()).json()["facts"][0]["fact_id"]
    assert c.post(f"/v1/forget/{fact}", headers=_h()).status_code == 200


def test_the_message_kept_through_the_limit_is_written_once_when_it_is_over(life):
    """The phone's outbox: the same key, again, after the day turned."""
    c, _ = life(1000)
    _spend(c)
    key = {"Idempotency-Key": "app:1"}
    assert _say(c, "Arjun likes coffee", **key).status_code == 429
    c.app.state.allowance.clock = lambda: NOON + 86400
    assert _say(c, "Arjun likes coffee", **key).json()["facts"]
    assert _say(c, "Arjun likes coffee", **key).json()["replayed"] is True


def test_a_replay_costs_nothing_and_answers_a_user_with_nothing_left(life):
    c, p = life(1000)
    key = {"Idempotency-Key": "app:1"}
    assert _say(c, "Arjun likes tea", **key).status_code == 200
    _spend(c)
    assert _say(c, "something else").status_code == 429
    p.calls.clear()
    assert _say(c, "Arjun likes tea", **key).json()["replayed"] is True and not p.calls


def test_a_new_timezone_is_not_a_new_day(life):
    c, _ = life(1000)
    _spend(c)
    for tz in ("Pacific/Kiritimati", "Pacific/Pago_Pago", "Asia/Kolkata"):
        c.post("/v1/tenant/tz", json={"tz": tz}, headers=_h())
        assert _say(c, "Arjun likes coffee").status_code == 429


def test_clearing_the_memories_does_not_give_the_day_back(life):
    c, _ = life(1000)
    _spend(c)
    c.post("/v1/clear", json={"confirm": server.CLEAR_CONFIRM}, headers=_h())
    assert _say(c, "Arjun likes tea").status_code == 429


def test_two_sign_ins_of_one_person_are_one_allowance(life):
    c, _ = life(100_000)
    _say(c, "Arjun likes tea")
    token = c.post("/v1/auth/sign-in", json={
        "provider": "google", "id_token": oidc.id_token("g-ravi")}).json()["access_token"]
    app = {"Authorization": f"Bearer {token}"}
    c.get("/v1/answer?q=hi", headers=app)               # used in the app, nothing saved
    google = c.app.state.allowance.used(db.Identity("google", "g-ravi"))
    telegram = _used(c)
    assert google > 0 and telegram > 0
    code = c.post("/v1/auth/link", headers=app).json()["code"]
    assert c.post("/v1/auth/link/confirm", json={"code": code, "confirm": True},
                  headers=_h()).status_code == 200
    assert _used(c) == google + telegram
    assert c.app.state.allowance.used(db.Identity("google", "g-ravi")) == google + telegram


@pytest.mark.parametrize("src, dest, want", [
    (("2027-03-10", 5), ("2027-03-10", 7), ("2027-03-10", 12)),
    (("2027-03-10", 5), ("2027-03-09", 7), ("2027-03-10", 5)),
    (("2027-03-09", 5), ("2027-03-10", 7), ("2027-03-10", 7)),
    ((None, 0), ("2027-03-10", 7), ("2027-03-10", 7)),
    (("2027-03-10", 5), (None, 0), ("2027-03-10", 5)),
])
def test_only_todays_use_is_carried(src, dest, want):
    con = db.connect(":memory:")
    a, b = (db.ensure_tenant(con, db.Identity("telegram", s)) for s in "12")
    for tid, use in ((a, src), (b, dest)):
        con.execute("UPDATE tenant SET model_day=?, model_tokens=? WHERE id=?", (*use, tid))
    db.carry_model_tokens(con, a, b)
    assert tuple(con.execute("SELECT model_day, model_tokens FROM tenant WHERE id=?",
                             (b,)).fetchone()) == want


def test_what_only_decorates_an_answer_is_left_out(life):
    """Small talk, your card's summary: the answer comes without them."""
    c, p = life(150, profile=ProfileConfig(summary=True))
    p.intent = lambda text: "chitchat"
    _spend(c, 60)
    r = _say(c, "hello")                    # classified, and then nothing is left
    assert r.status_code == 200 and r.json()["reply"]
    assert "answer" not in p.kinds()
    assert c.get("/v1/facts?person=me", headers=_h()).status_code == 429   # by name: embeds
    me = c.app.state.make_engine("telegram:7").self_id
    card = c.get(f"/v1/facts?entity_id={me}", headers=_h())
    assert card.status_code == 200 and card.json()["summary"] is None


def test_a_recording_is_counted_and_refused_like_a_message(life, monkeypatch):
    c, p = life(2021)
    plain = p.__class__.__call__

    def hear(self, req, timeout):
        if "transcriptions" in req.full_url:
            return json.dumps({"text": "Arjun likes tea", "duration": 60.0}).encode()
        return plain(self, req, timeout)
    monkeypatch.setattr(p.__class__, "__call__", hear)
    send = lambda: c.post("/v1/notes/audio", headers=_h(),  # noqa: E731
                          files={"file": ("a.ogg", b"OggS")})
    assert send().status_code == 200 and _used(c) >= 60 * 32
    assert send().status_code == 429 and _rows(c, "note") == 1


def test_a_failed_call_is_not_charged(life, monkeypatch):
    c, _ = life(1000)

    def down(req, timeout):
        raise OSError("no route")
    monkeypatch.setattr(llm, "_send", down)
    assert _say(c, "Arjun likes tea").status_code == 503
    assert _used(c) == 0


def test_a_flood_goes_over_by_what_was_under_way_and_no_more(life):
    """Twenty at once from one user: each call that starts sees what the
    finished ones used, and once the day is spent none starts."""
    c, p = life(1000)
    codes, gate = [], threading.Barrier(20)

    def one(i):
        gate.wait()
        codes.append(_say(c, f"Arjun likes tea number {i}").status_code)
    threads = [threading.Thread(target=one, args=(i,)) for i in range(20)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert set(codes) <= {200, 429} and 429 in codes
    # at most the calls the server's threads can have under way at once
    assert 1000 <= _used(c) < 1000 + 41 * p.cost * 3
    made = len(p.calls)
    assert _say(c, "one more").status_code == 429 and len(p.calls) == made


def test_no_limit_asks_nobody_and_counts_nothing(life):
    c, _ = life(0)
    assert _say(c, "Arjun likes tea").status_code == 200 and _used(c) == 0


def test_calls_for_nobody_in_particular_are_not_metered(life):
    """The CLI, an evaluation, the re-embed at startup."""
    c, p = life(1)
    assert llm.metered.get() is None
    c.app.state.make_engine("telegram:7").embedder.embed("x")
    assert p.kinds() == ["embed"] and _used(c) == 0


def test_a_stranger_the_server_refuses_uses_nobodys(life):
    c, p = life(100)
    assert c.post("/v1/message", json={"text": "hi"}).status_code in (400, 401, 422)
    assert c.post("/v1/message", json={"text": "hi"},
                  headers={"Authorization": "Bearer rosa_x"}).status_code == 401
    assert not p.calls


def test_the_words_know_an_hour_from_a_day():
    assert "less than an hour" in str(AllowanceSpent(40))
    assert "2 hours" in str(AllowanceSpent(3601))
    assert AllowanceSpent(5).transient          # clients keep the message


# ---- the bot -----------------------------------------------------------------

def test_the_bot_says_what_happened_not_that_it_is_being_rate_limited():
    from relation_os.telegram_bot import friendly_error
    said = friendly_error(429, str(AllowanceSpent(3 * 3600)))
    assert "today's AI allowance" in said and "Nothing was saved" in said and "3 hours" in said and "rate" not in said
    assert "too big" in friendly_error(413, "Content Too Large")
    assert "rate-limited" in friendly_error(429, "slow down")


# ---- a request's size --------------------------------------------------------

def _small(tmp_path, mb=1, **kw):
    return TestClient(create_app(Config(
        db_path=str(tmp_path / "t.db"), media_dir=str(tmp_path / "m"),
        server=ServerConfig(**kw), limits=LimitsConfig(upload_mb=mb))),
        raise_server_exceptions=False)


FILES = [("/v1/media", {"person": "Arjun"}), ("/v1/notes/audio", {}),
         ("/v1/import/contacts", {}), ("/v1/import/calendar", {}),
         ("/v1/import/chat", {}), ("/v1/import/graph", {})]


@pytest.mark.parametrize("path, form", FILES)
def test_a_file_too_big_is_refused_and_leaves_nothing(tmp_path, path, form):
    c = _small(tmp_path)
    r = c.post(path, data=form, headers=_h(),
               files={"file": ("a.jpg", JPEG + b"x" * (2 * 2**20))})
    assert r.status_code == 413
    assert not (tmp_path / "m").exists() and _rows(c, "entity") == 1     # you


@pytest.mark.parametrize("path, form", FILES)
def test_a_file_that_fits_reaches_its_route(tmp_path, monkeypatch, path, form):
    monkeypatch.setattr(stt.GroqTranscriber, "transcribe", lambda *a: "")
    r = _small(tmp_path).post(path, data=form, headers=_h(),
                              files={"file": ("a.jpg", JPEG + b"x" * (2**20 - 9))})
    assert r.status_code != 413


def test_a_body_that_does_not_say_its_size_is_cut_off_as_it_arrives(tmp_path):
    c, sent = _small(tmp_path), []

    def endless():
        for i in range(1000):
            sent.append(i)
            yield b"x" * 2**16
    r = c.post("/v1/message", content=endless(),
               headers={**_h(), "Content-Type": "application/json"})
    assert r.status_code == 413


def test_no_route_but_a_files_takes_a_files_size(tmp_path):
    c = _small(tmp_path, mb=50)
    big = "x" * (2 * 2**20)
    assert c.post("/v1/notes", json={"text": big}, headers=_h()).status_code == 413
    assert c.post("/v1/auth/sign-in", json={"id_token": big}).status_code == 413
    # not even one that is no file, or has no credential to be judged by
    assert c.post("/v1/nowhere", content=big).status_code in (404, 413)
    assert c.post("/v1/message", json={"text": big}).status_code in (400, 413)


def test_every_route_that_takes_a_file_has_the_files_limit(tmp_path):
    """A new upload route left at the ordinary limit would refuse real photos."""
    spec = _small(tmp_path).get("/openapi.json").json()["paths"]
    uploads = {p for p, ops in spec.items() for op in ops.values()
               if "multipart/form-data" in op.get("requestBody", {}).get("content", {})}
    assert uploads == {p for p, _ in FILES}


def test_no_upload_limit_is_no_limit(tmp_path):
    r = _small(tmp_path, mb=0).post("/v1/media", data={"person": "Arjun"}, headers=_h(),
                                    files={"file": ("a.jpg", JPEG + b"x" * (3 * 2**20))})
    assert r.status_code == 200


def test_a_slow_recording_does_not_stop_the_server(life, monkeypatch):
    """Transcription ran on the event loop: every request of every user waited
    for one recording."""
    c, p = life(0)
    started, release = threading.Event(), threading.Event()

    def slow(self, data, filename="x"):
        started.set()
        assert release.wait(20), "/health never answered while a recording was heard"
        return "Arjun likes tea"
    monkeypatch.setattr(stt.GroqTranscriber, "transcribe", slow)
    with c:                                  # one event loop for both requests
        t = threading.Thread(target=lambda: c.post(
            "/v1/notes/audio", headers=_h(), files={"file": ("a.ogg", b"OggS")}))
        t.start()
        assert started.wait(20)
        assert c.get("/health").status_code == 200
        release.set()
        t.join()


# ---- /health -----------------------------------------------------------------

def test_health_tells_a_stranger_only_that_it_is_up(tmp_path):
    c = _small(tmp_path)
    for uid in range(3):
        c.get("/v1/facts", headers=_h(uid + 1))
    assert c.get("/health").json() == {"ok": True}


def test_health_is_not_up_without_its_database(tmp_path):
    c = _small(tmp_path)
    c.app.state.make_engine("telegram:1").con.close()
    assert c.get("/health").status_code == 500


# ---- the settings ------------------------------------------------------------

@pytest.mark.parametrize("bad", [-1, 1.5, "lots", True, None])
@pytest.mark.parametrize("name", ["model_tokens_per_day", "upload_mb"])
def test_a_limit_that_makes_no_sense_stops_the_start(tmp_path, name, bad):
    with pytest.raises(ConfigError, match=name):
        create_app(Config(db_path=str(tmp_path / "t.db"),
                          limits=LimitsConfig(**{name: bad})))


def test_both_are_on_unless_switched_off():
    limits = Config().limits
    assert limits.model_tokens_per_day > 0 and limits.upload_mb > 0
    assert "limits:" in cfg_mod.template_text()


# ---- an older file -----------------------------------------------------------

def test_a_v21_file_gains_both_with_its_photos_still_there(tmp_path, monkeypatch):
    path = str(tmp_path / "t.db")
    con, tids = v1_database(path)
    V1Engine(con, RuleExtractor(), tids["cli"]).ingest("person: Arjun; int: chess")
    con.close()
    con = db._open(path)
    with monkeypatch.context() as then:
        then.setattr(db, "MIGRATIONS", db.MIGRATIONS[:21])
        db.migrate(con)
    arjun = con.execute("SELECT id FROM entity WHERE canonical_name='Arjun'").fetchone()[0]
    con.execute("INSERT INTO media(tenant_id, entity_id, kind, local_path, created_at) "
                "VALUES(?,?,'photo','x.jpg',0)", (tids["cli"], arjun))
    con.commit()
    con.close()
    assert db.inspect(path).version == 21
    db.upgrade_file(path)
    con = db.connect(path)
    e = Engine(con, RuleExtractor(), tids["cli"])
    assert [r["status"] for r in con.execute("SELECT status FROM media")] == ["active"]
    assert len(e.photos(arjun)) == 1
    assert db.model_tokens(con, db.CLI_IDENTITY, "2027-03-10") == 0
    with pytest.raises(sqlite3.IntegrityError):
        con.execute("UPDATE media SET status='gone'")
    con.close()
