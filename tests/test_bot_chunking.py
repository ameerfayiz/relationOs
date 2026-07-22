"""Phase 0.2: long replies must be chunked (Telegram caps sendMessage at 4096),
and a send failure must never kill the long-poll loop."""
import io
import urllib.error

import pytest

import relation_os.telegram_bot as tb
from relation_os.config import Config
from relation_os.telegram_bot import Bot, Reply, chunk_text

LIMIT = 4096


# ---- friendly errors: the user speaks English, not HTTP ----
def _raise_http(status: int, body: bytes):
    def boom(*a, **k):
        raise urllib.error.HTTPError("u", status, "err", {}, io.BytesIO(body))
    return boom


@pytest.mark.parametrize("status,detail,expected", [
    (422, "empty transcription", "couldn't make out any speech"),
    (422, "no contacts found in file", "couldn't find any contacts"),
    (404, "unknown person: Ravi", "I don't know anyone called Ravi yet"),
    (404, "no photos for: Arjun", "I don't have any photos of Arjun"),
    (404, "unknown fact: 12", "I don't have a fact #12"),
    (404, "unknown edge: 3", "I don't have a relationship #3"),
    (422, "unknown timezone: 'IST' — use an IANA name", "unknown timezone"),
    (401, "missing X-User-Id header", "I don't recognise you"),
    (429, "rate limited", "rate-limited"),
    (501, "synthesis needs llm.provider anthropic|groq", "need an LLM provider"),
    (500, "boom", "Something broke on my side"),
    (404, "some novel thing", "I don't have that"),
])
def test_friendly_error_maps_reasons_to_sentences(status, detail, expected):
    out = tb.friendly_error(status, detail)
    assert expected in out
    assert str(status) not in out, "a raw HTTP status leaked into the reply"


def test_error_detail_unwraps_the_fastapi_envelope():
    e = urllib.error.HTTPError(
        "u", 422, "err", {}, io.BytesIO(b'{"detail":"empty transcription"}'))
    assert tb._error_detail(e) == "empty transcription"
    # non-JSON bodies survive as-is
    e2 = urllib.error.HTTPError("u", 500, "err", {}, io.BytesIO(b"plain boom"))
    assert tb._error_detail(e2) == "plain boom"


def test_failed_voice_note_reads_like_a_sentence_not_an_http_code(monkeypatch):
    # 'error: 422 {"detail":"empty transcription"}' tells a human nothing.
    monkeypatch.setattr(tb, "_http_multipart",
                        _raise_http(422, b'{"detail":"empty transcription"}'))
    monkeypatch.setattr(tb.Bot, "_tg_file", lambda self, fid: b"audio")
    out = Bot(Config()).route(555, {
        "from": {"id": 1}, "voice": {"file_id": "f1"}})
    assert "couldn't make out any speech" in out
    assert "422" not in out and "detail" not in out      # no HTTP leaking through


def test_route_surfaces_the_reason_for_a_failed_photo(monkeypatch):
    monkeypatch.setattr(tb, "_http_multipart",
                        _raise_http(500, b'{"detail":"media dir unwritable"}'))
    monkeypatch.setattr(tb.Bot, "_tg_file", lambda self, fid: b"img")
    out = Bot(Config()).route(555, {
        "from": {"id": 1}, "photo": [{"file_id": "f1", "file_size": 1}],
        "caption": "person: Arjun"})
    # an unmapped 5xx still explains itself and keeps the reason
    assert "Something broke on my side" in out and "media dir unwritable" in out


def test_route_never_raises_out_to_the_worker(monkeypatch):
    # _process_update would turn a raise into a bare repr; route owns it.
    monkeypatch.setattr(tb.Bot, "_tg_file",
                        lambda self, fid: (_ for _ in ()).throw(OSError("disk gone")))
    out = Bot(Config()).route(555, {"from": {"id": 1}, "voice": {"file_id": "f1"}})
    assert "disk gone" in out


def test_photo_of_reports_a_miss_but_never_lies_about_a_real_failure(monkeypatch):
    # 404 = genuinely no photos.
    monkeypatch.setattr(tb, "_http", _raise_http(
        404, b'{"detail":"no photos for: Ghost"}'))
    out = Bot(Config()).route(555, {"from": {"id": 1}, "text": "/photo Ghost"})
    assert "I don't have any photos of Ghost" in out

    # 500 must NOT be reported as "no photos" — that would be a lie.
    monkeypatch.setattr(tb, "_http", _raise_http(500, b'{"detail":"disk on fire"}'))
    out = Bot(Config()).route(555, {"from": {"id": 1}, "text": "/photo Arjun"})
    assert "photos" not in out.lower()
    assert "Something broke on my side" in out and "disk on fire" in out


def test_unreachable_server_says_so_plainly(monkeypatch):
    monkeypatch.setattr(tb, "_http", lambda *a, **k: (_ for _ in ()).throw(
        urllib.error.URLError("Connection refused")))
    out = Bot(Config()).handle(1, "/facts", user_id=1)
    assert "can't reach my brain" in out
    assert "Errno" not in out and "urlopen" not in out


# ---- chunk_text unit tests ----
def test_chunk_text_short_returns_single():
    assert chunk_text("hello") == ["hello"]


def test_chunk_text_exact_limit_is_one_chunk():
    s = "a" * LIMIT
    assert chunk_text(s) == [s]


def test_chunk_text_splits_on_line_boundaries():
    text = "\n".join(f"line {i}" for i in range(2000))    # well over 4096 chars
    chunks = chunk_text(text)
    assert len(chunks) >= 2
    assert all(len(c) <= LIMIT for c in chunks)
    # a pure line-boundary split rejoins to the original with newlines
    assert "\n".join(chunks) == text


def test_chunk_text_hard_splits_a_single_overlong_line():
    s = "a" * 10000
    chunks = chunk_text(s)
    assert all(len(c) <= LIMIT for c in chunks)
    assert "".join(chunks) == s            # hard split preserves content in order
    assert len(chunks) == 3                # 4096 + 4096 + 1808


# ---- send() chunking ----
def _capture_http(monkeypatch):
    sent = []
    monkeypatch.setattr(tb, "_http",
                        lambda m, u, p=None, headers=None: (sent.append(p), {})[1])
    return sent


def test_send_chunks_long_reply(monkeypatch):
    sent = _capture_http(monkeypatch)
    Bot(Config()).send(555, "x\n" * 3000)           # ~6000 chars
    assert len(sent) >= 2
    assert all(len(p["text"]) <= LIMIT for p in sent)
    assert all(p["chat_id"] == 555 for p in sent)


def test_send_buttons_ride_the_last_chunk_only(monkeypatch):
    sent = _capture_http(monkeypatch)
    buttons = [[{"text": "ok", "callback_data": "k:1"}]]
    Bot(Config()).send(1, Reply("y\n" * 3000, buttons=buttons))
    assert len(sent) >= 2
    assert "reply_markup" not in sent[0]
    assert sent[-1]["reply_markup"] == {"inline_keyboard": buttons}


# ---- a send failure must not propagate out of run() ----
def test_send_failure_does_not_kill_the_poller(monkeypatch):
    class Stop(Exception):
        pass

    polls = {"n": 0}

    def fake_http(method, url, payload=None, headers=None):
        if "getUpdates" in url:
            polls["n"] += 1
            if polls["n"] >= 2:
                raise Stop()                        # second poll ends the loop
            return {"result": [{"update_id": 1, "message": {
                "chat": {"id": 555}, "from": {"id": 99}, "text": "hi"}}]}
        if "sendMessage" in url:
            raise urllib.error.HTTPError(url, 400, "Bad Request", {}, None)
        return {}

    monkeypatch.setattr(tb, "_http", fake_http)
    bot = Bot(Config())
    monkeypatch.setattr(bot, "route", lambda chat, msg: "a reply")
    try:
        bot.run()
    except Stop:
        pass
    # the loop survived the HTTP 400 from send and reached the second poll
    assert polls["n"] == 2
