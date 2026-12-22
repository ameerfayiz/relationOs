"""How long a chat message takes to answer: which model calls it makes, which
of them overlap, and what it waits for. Overlap is proven with events — a call
that can only finish once another has STARTED — never by timing a sleep."""
import http.server
import io
import json
import logging
import threading
import time
import urllib.error
import urllib.request

import pytest
from fastapi.testclient import TestClient

from relation_os import llm
from relation_os.config import Config, EmbedConfig, LLMConfig, ServerConfig
from relation_os.server import create_app

_H = {"X-User-Id": "telegram:7"}


class _Provider:
    """The model provider at the transport seam (`llm._send`): answers by what
    the prompt asks, records every call, and can be told to wait."""

    def __init__(self, intent=None, extraction=None, answer="Arjun likes tea."):
        self.intent = intent or (lambda text: "note")
        self.extraction = extraction or (lambda text: {
            "entities": [{"mention": "Arjun", "kind": "person"}],
            "facts": [{"person": "Arjun", "text": "likes tea", "category": "pre"}]})
        self.answer, self.calls, self.lock = answer, [], threading.Lock()
        self.before = lambda kind, text: None

    def kinds(self):
        with self.lock:
            return sorted(k for k, _ in self.calls)

    def __call__(self, req, timeout):
        body = json.loads(req.data)
        if req.full_url.endswith("/embeddings"):
            kind, text = "embed", body["input"]
        else:
            prompt = body["messages"][0]["content"]
            kind = ("intent" if prompt.startswith("Classify") else
                    "extract" if prompt.startswith("Extract") else "answer")
            text = prompt
        with self.lock:
            self.calls.append((kind, text))
        self.before(kind, text)
        if kind == "embed":
            return json.dumps({"data": [
                {"index": i, "embedding": [1.0] + [0.0] * 255}
                for i, _ in enumerate(text)]}).encode()
        if kind == "intent":
            said = self.intent(text)
            out = said if isinstance(said, str) and said.startswith("{") \
                else json.dumps({"kind": said})
        elif kind == "extract":
            got = self.extraction(text)
            out = got if isinstance(got, str) else json.dumps(got)
        else:
            out = self.answer
        return json.dumps({"choices": [{"message": {"content": out}}]}).encode()


@pytest.fixture
def app(tmp_path, monkeypatch):
    def make(provider):
        monkeypatch.setattr(llm, "_send", provider)
        return TestClient(create_app(Config(
            db_path=str(tmp_path / "t.db"), server=ServerConfig(),
            llm=LLMConfig(provider="gemini", gemini_api_key="k"),
            embed=EmbedConfig(provider="gemini"))), raise_server_exceptions=False)
    return make


def _say(c, text, uid=7):
    return c.post("/v1/message", json={"text": text},
                  headers={"X-User-Id": f"telegram:{uid}"}).json()


def _stored(c, uid=7):
    dump = c.get("/v1/export", headers={"X-User-Id": f"telegram:{uid}"}).json()
    return len(dump["notes"]), [f["text"] for f in dump["facts"]]


# ---- the calls overlap --------------------------------------------------------

def test_a_note_is_extracted_while_it_is_still_being_classified(app):
    p, extracting = _Provider(), threading.Event()

    def before(kind, _):
        if kind == "extract":
            extracting.set()
        if kind == "intent":      # one after the other, this would never come
            assert extracting.wait(10), "extraction waited for classification"
    p.before = before
    c = app(p)
    assert _say(c, "met Arjun, he likes tea")["intent"] == "note"
    assert _stored(c) == (1, ["likes tea"])


def test_a_question_is_embedded_while_it_is_still_being_classified(app):
    p = _Provider(intent=lambda t: "question")
    c = app(p)
    embedding = threading.Event()

    def before(kind, _):
        if kind == "embed":
            embedding.set()
        if kind == "intent":
            assert embedding.wait(10), "the question's vector waited"
    p.before = before
    assert _say(c, "who is Arjun?")["intent"] == "question"
    assert p.kinds() == ["answer", "embed", "intent"]        # one of each


def test_a_note_costs_one_embedding_request(app):
    p = _Provider()
    c = app(p)
    _say(c, "met Arjun, he likes tea")
    assert p.kinds() == ["embed", "extract", "intent"]
    (texts,) = [t for k, t in p.calls if k == "embed"]
    assert len(texts) == 2                      # the note and its fact, together


def test_a_follow_up_embeds_the_question_it_really_is(app):
    """"how old is she?" is ranked by its expansion with the last turn: the
    vector started for the bare words must not be used for that."""
    p = _Provider(intent=lambda t: "question")
    c = app(p)
    _say(c, "who likes tea?")
    p.calls.clear()
    _say(c, "how do you know?")
    asked = {t[0] for k, t in p.calls if k == "embed"}    # they overlap: any order
    [full] = asked - {"how do you know?"}
    assert "who likes tea?" in full and "how do you know?" in full


# ---- the classifier alone decides (invariant 9) ---------------------------------

@pytest.mark.parametrize("text, kind", [
    ("what a day, Arjun was there", "chitchat"),
    ("tell me Arjun's news", "question"),
    ("Arjun's photo", "photo"),
    ("good morning Arjun", "chitchat")])
def test_a_wrong_guess_writes_nothing(app, text, kind):
    said = json.dumps({"kind": kind, "person": "Arjun"})
    p = _Provider(intent=lambda t: said)
    c = app(p)
    assert _say(c, text)["intent"] == kind
    assert _stored(c) == (0, [])


def test_a_wrong_guess_that_cannot_be_read_never_shows(app):
    p = _Provider(intent=lambda t: "question", extraction=lambda t: "{ not json")
    c = app(p)
    r = _say(c, "Arjun likes what again")
    assert r["intent"] == "question" and r["answer"]


def test_a_note_that_cannot_be_read_is_still_a_422_with_nothing_written(app):
    c = app(_Provider(extraction=lambda t: "{ not json"))
    r = c.post("/v1/message", json={"text": "met Arjun, likes tea"}, headers=_H)
    assert r.status_code == 422 and _stored(c) == (0, [])


@pytest.mark.parametrize("busy", ["extract", "embed", "intent"])
def test_a_busy_model_is_a_503_and_the_retry_saves_once(app, monkeypatch, busy):
    monkeypatch.setattr(llm, "RETRY_DELAYS", ())
    p, down = _Provider(), [True]
    c = app(p)

    def before(kind, _):
        if kind == busy and down[0]:
            raise urllib.error.HTTPError("u", 429, "slow down", {}, io.BytesIO(b"{}"))
    p.before = before
    h = {**_H, "Idempotency-Key": "app:1"}
    send = lambda: c.post("/v1/message", json={"text": "met Arjun, likes tea"}, headers=h)  # noqa: E731
    assert send().status_code == 503 and _stored(c) == (0, [])
    down[0] = False
    assert send().json()["facts"] and send().json()["replayed"]
    assert _stored(c) == (1, ["likes tea"])


def test_a_crowd_talking_at_once_never_crosses(app):
    """24 users, half of them asking something that looks like a note, more at
    once than there are database threads: each gets their own, once."""
    def words(prompt):
        return next(w for w in prompt.split() if w.startswith("Person"))
    p = _Provider(
        intent=lambda t: "question" if "remind yourself" in t else "note",
        extraction=lambda t: {
            "entities": [{"mention": words(t), "kind": "person"}],
            "facts": [{"person": words(t), "text": f"is {words(t)}", "category": "int"}]})
    c, got = app(p), {}

    def user(i):
        note = _say(c, f"met Person{i} today", uid=i)
        wrong = _say(c, f"Person{i} remind yourself", uid=i)
        got[i] = (note["intent"], wrong["intent"])
    threads = [threading.Thread(target=user, args=(i,)) for i in range(1, 25)]
    [t.start() for t in threads]
    [t.join(60) for t in threads]
    assert set(got.values()) == {("note", "question")} and len(got) == 24
    for i in range(1, 25):
        assert _stored(c, i) == (1, [f"is Person{i}"])


def test_without_a_model_nothing_is_started_ahead():
    from relation_os.config import build_intent_guesser
    assert build_intent_guesser(Config()) is None


# ---- the wait is bounded --------------------------------------------------------

def test_all_the_retries_of_a_call_together_stay_in_the_budget(monkeypatch):
    """Three waits of just under the old per-wait limit held one chat message
    for 90 s — three times as long as the phone waited for it."""
    slept = []
    monkeypatch.setattr(llm.time, "sleep", slept.append)

    def busy(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 429, "x", {"Retry-After": "9"},
                                     io.BytesIO(b"{}"))
    monkeypatch.setattr(llm, "_send", busy)
    with pytest.raises(llm.ProviderError) as e:
        llm.post("https://x.test/v1/chat/completions", b"{}", {})
    assert e.value.transient and e.value.retry_after == 9
    assert slept == [9, 9] and sum(slept) <= llm.MAX_RETRY_WAIT_S


def test_the_log_says_what_took_the_time_and_never_what_was_said(app, caplog):
    c = app(_Provider())
    with caplog.at_level(logging.INFO, "relation_os"):
        _say(c, "met Arjun, his secret is tea")
    lines = [r.getMessage() for r in caplog.records]
    assert sum("model call" in x and "answered in" in x for x in lines) == 3
    assert any(x.startswith("message (note) answered in") for x in lines)
    assert not any("secret" in x or "Arjun" in x for x in lines)


# ---- connections are kept (llm._KeepAlive) ---------------------------------------

class _Site:
    """A local HTTP/1.1 server that counts the connections made to it."""

    def __init__(self, close_after=None, status=200, hold=None):
        site = self
        site.connections, site.requests, site.seen = 0, 0, []

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self):
                site.connections += 1
                self.served = 0
                super().setup()

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                site.requests += 1
                site.seen.append((self.path, self.headers.get("Authorization"), body))
                if hold:
                    hold(self)
                self.send_response(status)
                out = json.dumps({"n": site.requests}).encode()
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)
                self.served += 1
                if close_after and self.served >= close_after:
                    self.close_connection = True      # without having said so

            def log_message(self, *a):
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.httpd.server_port}/v1/x"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()


@pytest.fixture
def site(monkeypatch):
    made = []
    monkeypatch.setattr(urllib.request, "getproxies", dict)

    def make(**kw):
        made.append(_Site(**kw))
        return made[-1]
    yield make
    for s in made:
        s.httpd.shutdown()
        s.httpd.server_close()


def _post(send, url, timeout=5.0):
    return json.loads(send(urllib.request.Request(
        url, data=b"{}", headers={"Authorization": "Bearer k"}), timeout))


def test_calls_one_after_another_share_a_connection(site):
    s, send = site(), llm._KeepAlive()
    assert [_post(send, s.url)["n"] for _ in range(5)] == [1, 2, 3, 4, 5]
    assert s.connections == 1 and s.seen[0] == ("/v1/x", "Bearer k", b"{}")


def test_an_idle_connection_the_provider_closed_is_replaced(site):
    s, send = site(close_after=1), llm._KeepAlive()
    for n in (1, 2, 3):
        assert _post(send, s.url)["n"] == n
        time.sleep(0.05)
    assert s.connections == 3 and s.requests == 3      # nothing sent twice


def test_an_error_answer_keeps_the_connection_and_its_body(site):
    s, send = site(status=429), llm._KeepAlive()
    for _ in range(2):
        with pytest.raises(urllib.error.HTTPError) as e:
            _post(send, s.url)
        assert e.value.code == 429 and b'"n"' in e.value.read()
    assert s.connections == 1


def test_a_call_that_ran_out_of_time_is_not_made_twice(site):
    stuck = threading.Event()
    s = site(hold=lambda h: site_n(s) > 1 and stuck.wait(5))
    send = llm._KeepAlive()
    _post(send, s.url)
    with pytest.raises(TimeoutError):
        _post(send, s.url, timeout=0.2)                # on the reused connection
    stuck.set()
    assert s.requests == 2


def site_n(s):
    return s.requests


def test_calls_at_the_same_time_each_have_their_own_and_few_are_kept(site):
    gate = threading.Barrier(12)
    s = site(hold=lambda h: gate.wait(10))
    send, got = llm._KeepAlive(), []
    ts = [threading.Thread(target=lambda: got.append(_post(send, s.url)["n"]))
          for _ in range(12)]
    [t.start() for t in ts]
    [t.join(20) for t in ts]
    assert sorted(got) and len(got) == 12 and s.connections == 12
    assert sum(map(len, send._idle.values())) == send.MAX_IDLE


def test_a_connection_idle_too_long_is_not_used(site):
    s, send = site(), llm._KeepAlive()
    send.IDLE_S = 0.0
    _post(send, s.url)
    _post(send, s.url)
    assert s.connections == 2


def test_the_machines_proxy_is_honored(site, monkeypatch):
    s, send = site(), llm._KeepAlive()
    proxy = s.url.rsplit("/v1", 1)[0]
    monkeypatch.setattr(urllib.request, "getproxies", lambda: {"http": proxy})
    monkeypatch.setattr(urllib.request, "proxy_bypass", lambda host: False)
    _post(send, "http://provider.test/v1/y")
    assert s.seen[0][0] == "http://provider.test/v1/y"   # asked of the proxy whole
