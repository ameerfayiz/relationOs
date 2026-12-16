"""Pins outbound HTTP behavior shared by llm.py and stt.py. No network."""
import io
import json

import pytest
import urllib.error

import relation_os.llm as llm
from relation_os.llm import LLMClient, ProviderHTTPError
from relation_os.stt import GroqTranscriber


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def capture(monkeypatch, payload=None, error=None):
    """Intercept urlopen; record the Request it was handed."""
    seen = {}

    def fake_urlopen(req, timeout=None):
        seen["req"] = req
        if error:
            raise error
        return FakeResponse(json.dumps(payload).encode())

    monkeypatch.setattr(llm.urllib.request, "urlopen", fake_urlopen)
    return seen


# Groq is behind Cloudflare, which 403s urllib's default UA with "error code:
# 1010" before the request reaches the API. Any identifiable UA gets through.
def test_llm_sends_user_agent(monkeypatch):
    seen = capture(monkeypatch, {"choices": [{"message": {"content": "ok"}}]})
    LLMClient(provider="groq", api_key="k").complete("hi")
    assert seen["req"].get_header("User-agent") == llm.USER_AGENT


def test_gemini_speaks_the_openai_shape_with_a_bearer_key(monkeypatch):
    """Gemini goes through its OpenAI-compatible endpoint: the key travels as a
    Bearer header, never in the URL (proxies and servers log URLs), and
    thinking stays at the minimal level the native call used."""
    seen = capture(monkeypatch, {
        "choices": [{"message": {"content": "gemini answer"}}]})

    result = LLMClient(provider="gemini", api_key="secret-key").complete(
        "hello Gemini", max_tokens=123, temperature=0.1)

    req = seen["req"]
    payload = json.loads(req.data)
    assert result == "gemini answer"
    assert req.full_url == (
        "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions")
    assert "secret-key" not in req.full_url
    assert req.get_header("Authorization") == "Bearer secret-key"
    assert payload == {
        "model": "gemini-flash-lite-latest", "max_completion_tokens": 123,
        "temperature": 0.1, "reasoning_effort": "minimal",
        "messages": [{"role": "user", "content": "hello Gemini"}]}


def test_groq_request_carries_no_gemini_fields(monkeypatch):
    seen = capture(monkeypatch, {"choices": [{"message": {"content": "ok"}}]})
    LLMClient(provider="groq", api_key="k").complete("hi")
    assert seen["req"].full_url == "https://api.groq.com/openai/v1/chat/completions"
    assert "reasoning_effort" not in json.loads(seen["req"].data)


@pytest.mark.parametrize("provider", ["gemini", "groq"])
def test_json_mode_asks_the_provider_for_one_json_object(monkeypatch, provider):
    """A structured call is constrained-decoded: live Gemini emitted a stray
    "{" before "facts" on a three-sentence note, which no cleaning repairs."""
    seen = capture(monkeypatch, {"choices": [{"message": {"content": "{}"}}]})
    LLMClient(provider=provider, api_key="k").complete("x", json_mode=True)
    assert json.loads(seen["req"].data)["response_format"] == {
        "type": "json_object"}
    LLMClient(provider=provider, api_key="k").complete("x")    # prose: free
    assert "response_format" not in json.loads(seen["req"].data)


def test_anthropic_has_no_json_switch_and_sends_none(monkeypatch):
    seen = capture(monkeypatch, {"content": [{"text": "{}"}]})
    LLMClient(provider="anthropic", api_key="k").complete("x", json_mode=True)
    assert "response_format" not in json.loads(seen["req"].data)


class _Recorder:
    """An LLMClient double that records how each call was made."""
    def __init__(self, answer):
        self.answer, self.calls = answer, []

    def complete(self, prompt, max_tokens=1000, temperature=0.2,
                 json_mode=False):
        self.calls.append(json_mode)
        return self.answer


def test_every_structured_caller_asks_for_json_mode():
    """Extraction and intent parse the answer as JSON, so each asks for it
    (the corrector's target call: test_correction's FakeLLM asserts it)."""
    from relation_os.intent import LLMIntentClassifier
    from relation_os.llm_extract import LLMExtractor
    x = LLMExtractor("groq", api_key="k")
    x.client = _Recorder('{"entities": [], "facts": []}')
    x.extract("met Arjun", 1_700_000_000)
    c = LLMIntentClassifier(_Recorder('{"kind": "note"}'))
    c.classify("met Arjun at the cafe")
    assert x.client.calls == [True] and c.client.calls == [True]


@pytest.mark.parametrize("provider", ["gemini", "groq"])
def test_an_unset_key_sends_no_authorization_header(monkeypatch, provider):
    """Like Anthropic's x-api-key: no key, no header — never `Bearer ` with
    nothing after it (a credential-injecting proxy supplies the real one)."""
    seen = capture(monkeypatch, {"choices": [{"message": {"content": "ok"}}]})
    LLMClient(provider=provider).complete("hi")
    assert seen["req"].get_header("Authorization") is None


def test_stt_sends_user_agent(monkeypatch):
    seen = capture(monkeypatch, {"text": "hello"})
    assert GroqTranscriber(api_key="k").transcribe(b"audio") == "hello"
    assert seen["req"].get_header("User-agent") == llm.USER_AGENT


def test_transient_429_retried_then_succeeds(monkeypatch):
    """Rate limits are retried with backoff, not surfaced to the bot user."""
    monkeypatch.setattr(llm.time, "sleep", lambda s: None)
    attempts = []

    def flaky_urlopen(req, timeout=None):
        attempts.append(1)
        if len(attempts) < 3:
            raise urllib.error.HTTPError(
                "u", 429, "Too Many", {}, io.BytesIO(b'{"error":"rate_limit"}'))
        return FakeResponse(json.dumps(
            {"choices": [{"message": {"content": "ok"}}]}).encode())

    monkeypatch.setattr(llm.urllib.request, "urlopen", flaky_urlopen)
    assert LLMClient(provider="groq", api_key="k").complete("hi") == "ok"
    assert len(attempts) == 3


def test_non_transient_401_not_retried(monkeypatch):
    monkeypatch.setattr(llm.time, "sleep", lambda s: None)
    attempts = []

    def denied_urlopen(req, timeout=None):
        attempts.append(1)
        raise urllib.error.HTTPError("u", 401, "No", {}, io.BytesIO(b"{}"))

    monkeypatch.setattr(llm.urllib.request, "urlopen", denied_urlopen)
    with pytest.raises(ProviderHTTPError):
        LLMClient(provider="groq", api_key="bad").complete("hi")
    assert len(attempts) == 1              # auth failure: fail fast, no retries


def test_http_error_surfaces_response_body(monkeypatch):
    body = b'{"error":{"code":"invalid_api_key"}}'
    capture(monkeypatch, error=urllib.error.HTTPError(
        "https://api.groq.com", 401, "Unauthorized", {}, io.BytesIO(body)))
    with pytest.raises(ProviderHTTPError) as e:
        LLMClient(provider="groq", api_key="bad").complete("hi")
    assert e.value.code == 401
    assert "invalid_api_key" in e.value.body


def _rate_limited_then_ok(monkeypatch, headers, body, fail_times=1):
    """urlopen that answers 429 `fail_times` times, then succeeds; records
    every sleep."""
    sleeps, attempts = [], []
    monkeypatch.setattr(llm.time, "sleep", sleeps.append)

    def flaky(req, timeout=None):
        attempts.append(1)
        if len(attempts) <= fail_times:
            raise urllib.error.HTTPError(
                "u", 429, "Too Many", headers, io.BytesIO(body))
        return FakeResponse(json.dumps(
            {"choices": [{"message": {"content": "ok"}}]}).encode())

    monkeypatch.setattr(llm.urllib.request, "urlopen", flaky)
    return sleeps, attempts


def test_retry_waits_as_long_as_retry_after_says(monkeypatch):
    """The fixed 1s/3s/8s schedule spent three refused calls inside a
    per-minute window; the provider's own Retry-After is honored."""
    sleeps, _ = _rate_limited_then_ok(monkeypatch, {"Retry-After": "7"}, b"{}")
    assert LLMClient(provider="groq", api_key="k").complete("hi") == "ok"
    assert sleeps == [7.0]


def test_retry_reads_geminis_retry_delay_from_the_body(monkeypatch):
    body = (b'[{"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", '
            b'"details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo",'
            b' "retryDelay": "12s"}]}}]')
    sleeps, _ = _rate_limited_then_ok(monkeypatch, {}, body)
    assert LLMClient(provider="gemini", api_key="k").complete("hi") == "ok"
    assert sleeps == [12.0]


def test_a_short_hint_never_shortens_the_backoff(monkeypatch):
    sleeps, _ = _rate_limited_then_ok(monkeypatch, {"Retry-After": "0"}, b"{}",
                                      fail_times=2)
    LLMClient(provider="groq", api_key="k").complete("hi")
    assert sleeps == list(llm.RETRY_DELAYS[:2])


def test_a_hint_beyond_the_cap_fails_at_once(monkeypatch):
    """An exhausted quota ("retry in an hour") is answered now — not after
    holding the user's request open and spending three more refused calls."""
    sleeps, attempts = _rate_limited_then_ok(
        monkeypatch, {}, b'{"retryDelay": "3600s"}', fail_times=9)
    with pytest.raises(ProviderHTTPError) as e:
        LLMClient(provider="gemini", api_key="k").complete("hi")
    assert e.value.code == 429
    assert sleeps == [] and len(attempts) == 1


@pytest.mark.parametrize("headers,body,want", [
    ({"Retry-After": "2.5"}, "", 2.5),
    ({"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}, "", None),
    ({}, '"retryDelay": "41s"', 41.0),
    ({}, '{"error": "rate_limit"}', None),
    (None, "", None),
])
def test_retry_hint_parsing(headers, body, want):
    assert llm.retry_hint(headers, body) == want


def test_an_unreachable_provider_is_a_provider_error(monkeypatch):
    """A dropped connection or DNS failure used to escape as a raw URLError —
    a 500 the server's provider boundary never saw."""
    import urllib.error
    from relation_os.llm import ProviderError
    capture(monkeypatch, error=urllib.error.URLError("no route to host"))
    with pytest.raises(ProviderError) as e:
        LLMClient(provider="groq", api_key="k").complete("hi")
    assert e.value.transient and not isinstance(e.value, ProviderHTTPError)


def test_a_provider_http_error_says_whether_to_retry_and_when(monkeypatch):
    monkeypatch.setattr(llm.time, "sleep", lambda s: None)
    capture(monkeypatch, error=llm.urllib.error.HTTPError(
        "u", 401, "x", {}, io.BytesIO(b"invalid key")))
    with pytest.raises(ProviderHTTPError) as e:
        LLMClient(provider="groq", api_key="k").complete("hi")
    assert not e.value.transient and e.value.retry_after is None
    capture(monkeypatch, error=llm.urllib.error.HTTPError(
        "u", 429, "x", {"Retry-After": "90"}, io.BytesIO(b"quota")))
    with pytest.raises(ProviderHTTPError) as e:      # 90s > the cap: at once
        LLMClient(provider="groq", api_key="k").complete("hi")
    assert e.value.transient and e.value.retry_after == 90.0
