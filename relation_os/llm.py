"""Provider-agnostic LLM completion client (Anthropic | Groq | Gemini).

Shared by extraction (llm_extract) and synthesis (answer). Configured from
config.yaml only. Also owns the shared HTTP POST used by stt.py.
"""
from __future__ import annotations

import base64
import contextvars
import http.client
import io
import json
import logging
import math
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Protocol

DEFAULT_MODEL = {
    "anthropic": "claude-haiku-4-5-20251001",
    "groq": "llama-3.3-70b-versatile",
    "gemini": "gemini-flash-lite-latest",
}
# Groq sits behind Cloudflare, which blocks urllib's default UA with a bare
# "error code: 1010" 403. Any identifiable UA gets through.
USER_AGENT = "relation_os/1.0"
# Providers spoken through the OpenAI chat-completions shape: base URL + the
# provider's extra request fields. The key always travels as a Bearer header,
# never in a URL (URLs are logged by every proxy on the way). Gemini's thinking
# stays at "minimal": this is structured extraction, not reasoning, and thinking
# tokens are billed against the same max_completion_tokens budget.
GEMINI_OPENAI_BASE = "https://generativelanguage.googleapis.com/v1beta/openai"
OPENAI_COMPAT = {
    "groq": ("https://api.groq.com/openai/v1", {}),
    "gemini": (GEMINI_OPENAI_BASE, {"reasoning_effort": "minimal"}),
}
# Constrained decoding for a call whose answer is a JSON object: every
# OpenAI-compatible provider spells it this one way. Sampling alone produced
# structurally broken JSON on short notes (a stray "{" before a key) — a
# failure no prompt rule prevents and no amount of cleaning repairs.
JSON_MODE = {"response_format": {"type": "json_object"}}
_THINK = re.compile(r"<think>.*?</think>", re.DOTALL)
logger = logging.getLogger(__name__)


def clean_json(raw: str) -> str:
    """Strip <think> blocks, markdown fences and stray prose around a JSON body."""
    raw = _THINK.sub("", raw).strip()
    raw = raw.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    s, e = raw.find("{"), raw.rfind("}")
    return raw[s:e + 1] if s != -1 and e != -1 else raw


class ProviderError(RuntimeError):
    """A model provider (LLM, embedder, STT) gave no usable answer — the one
    type every `post` failure surfaces as, so the API has one boundary for
    it (server: 503 + Retry-After, nothing written) instead of a 500.
    `transient`: worth retrying (overload, rate limit, unreachable);
    `retry_after`: seconds the provider asked for, when it said."""

    transient = True

    def __init__(self, message: str, retry_after: float | None = None):
        self.retry_after = retry_after
        super().__init__(message)


class ProviderHTTPError(ProviderError):
    """HTTP error from a provider, carrying the response body.

    urllib discards the body on raise; the body is where providers put the
    actual reason (invalid_api_key, model_decommissioned, rate limits).
    """

    def __init__(self, url: str, code: int, body: str,
                 retry_after: float | None = None):
        self.url, self.code, self.body = url, code, body
        self.transient = code in RETRY_CODES
        super().__init__(f"HTTP {code} from {url}: {body[:500]}", retry_after)


class Meter(Protocol):
    """Who a model call is made for, as far as its cost goes."""

    def admit(self) -> None:
        """Raise the ProviderError this call ends in instead of being made."""

    def spend(self, tokens: int) -> None:
        """The call was answered and used this much."""


# Whose calls the ones made from here on are; None (the CLI, a startup
# re-embed) = nobody's in particular. A context variable, not a parameter: the
# extractor, embedder and classifiers are one object for every user, and what
# they are for says nothing about who pays. Work handed to another thread takes
# its context along (server `_Ahead`).
metered: contextvars.ContextVar[Meter | None] = contextvars.ContextVar(
    "metered", default=None)

# Speech has no tokens in its answer, only seconds; this many a second is what
# a model that does count audio in tokens (Gemini) makes of it.
AUDIO_TOKENS_PER_S = 32


def tokens_of(data: dict, sent: int) -> int:
    """What a call used, by the provider's own count: `usage` in the OpenAI or
    the Anthropic spelling, or an audio answer's `duration`. An answer that says
    neither (an embedding) is counted by the `sent` bytes, four to a token."""
    usage = data.get("usage") or {}
    total = usage.get("total_tokens") or (
        (usage.get("input_tokens") or 0) + (usage.get("output_tokens") or 0))
    if not total and data.get("duration"):
        total = math.ceil(float(data["duration"]) * AUDIO_TOKENS_PER_S)
    return int(total) or max(1, sent // 4)


RETRY_CODES = {429, 500, 502, 503, 529}     # transient: rate limits, overload
RETRY_DELAYS = (1.0, 3.0, 8.0)              # seconds between attempts
# The longest a call waits for its retries, ALL of them together. A provider
# asking for more (an exhausted per-minute or daily quota) is answered at once:
# retrying sooner than asked only spends another refused call, and a user's
# request held open past its client's own timeout is sent again while this one
# still runs. (It used to bound each wait: three of them held a chat message
# for up to 90 s.) The caller's 503 carries the hint; the client keeps the
# message and sends it when the provider said.
MAX_RETRY_WAIT_S = 20.0
CALL_TIMEOUT_S = 45.0       # one attempt; a full-length extraction fits in it
_RETRY_DELAY_FIELD = re.compile(r'"retryDelay"\s*:\s*"(\d+(?:\.\d+)?)s"')


def retry_hint(headers, body: str) -> float | None:
    """Seconds the provider asked us to wait, or None when it did not say:
    the standard `Retry-After` header (delta-seconds; an HTTP-date is not
    honored), else the google.rpc.RetryInfo `retryDelay` Gemini puts in the
    body ("37s")."""
    raw = (headers.get("Retry-After") if headers is not None else None) or ""
    try:
        return max(0.0, float(raw.strip()))
    except ValueError:
        pass
    m = _RETRY_DELAY_FIELD.search(body or "")
    return float(m.group(1)) if m else None


class _KeepAlive:
    """`urlopen` over connections that stay open between calls.

    A chat message is several calls to one host, and urllib closes the
    connection after each: every call paid a fresh TCP and TLS handshake
    (two to three round trips) before its first byte. This keeps idle ones
    per host and hands them to whichever thread calls next. It answers like
    urllib — HTTPError for a status >= 400 — and honors the same proxy
    settings (`urllib.request.getproxies`)."""

    IDLE_S = 50.0           # shorter than the providers' own idle timeouts
    MAX_IDLE = 8            # kept per host; a burst's extra ones are closed

    def __init__(self):
        self._lock = threading.Lock()
        self._idle: dict[tuple, list[tuple[http.client.HTTPConnection, float]]] = {}

    def __call__(self, req: urllib.request.Request, timeout: float) -> bytes:
        url = urllib.parse.urlsplit(req.full_url)
        proxy = self._proxy(url)
        key = (url.scheme, url.netloc, proxy)
        target = urllib.parse.urlunsplit(("", "", url.path or "/", url.query, ""))
        if proxy and url.scheme == "http":
            target = req.full_url              # a plain proxy takes the whole URL
        headers = dict(req.header_items())
        conn, reused = self._take(key), True
        while True:
            if conn is None:
                conn, reused = self._open(url, proxy, timeout), False
            try:
                conn.timeout = timeout
                if conn.sock is not None:
                    conn.sock.settimeout(timeout)
                conn.request(req.get_method(), target, req.data, headers)
                resp = conn.getresponse()
                body = resp.read()
                break
            except (OSError, http.client.HTTPException) as e:
                conn.close()
                # The other side may close an idle connection at any moment:
                # that says nothing about the provider, so ask on a new one —
                # but a call that ran out of time is not made twice.
                if not reused or isinstance(e, TimeoutError):
                    raise
                conn = None
        if resp.will_close:
            conn.close()
        else:
            self._give(key, conn)
        if resp.status >= 400:
            raise urllib.error.HTTPError(req.full_url, resp.status, resp.reason,
                                         resp.headers, io.BytesIO(body))
        return body

    @staticmethod
    def _proxy(url) -> str | None:
        if urllib.request.proxy_bypass(url.hostname or ""):
            return None
        return urllib.request.getproxies().get(url.scheme)

    @staticmethod
    def _open(url, proxy: str | None, timeout: float) -> http.client.HTTPConnection:
        kind = (http.client.HTTPSConnection if url.scheme == "https"
                else http.client.HTTPConnection)
        if not proxy:
            return kind(url.hostname, url.port, timeout=timeout)
        via = urllib.parse.urlsplit(proxy if "://" in proxy else f"http://{proxy}")
        conn = kind(via.hostname, via.port, timeout=timeout)
        if url.scheme == "https":
            auth = {}
            if via.username:
                pair = (f"{urllib.parse.unquote(via.username)}:"
                        f"{urllib.parse.unquote(via.password or '')}")
                auth = {"Proxy-Authorization": "Basic "
                        + base64.b64encode(pair.encode()).decode()}
            conn.set_tunnel(url.hostname, url.port or 443, auth)
        return conn

    def _take(self, key) -> http.client.HTTPConnection | None:
        """The most recently used idle connection, or None."""
        stale, found = [], None
        with self._lock:
            idle = self._idle.get(key, [])
            while idle and found is None:
                conn, since = idle.pop()
                if time.monotonic() - since < self.IDLE_S:
                    found = conn
                else:                          # older ones lie below it
                    stale = [conn, *(c for c, _ in idle)]
                    idle.clear()
        for conn in stale:
            conn.close()
        return found

    def _give(self, key, conn) -> None:
        with self._lock:
            idle = self._idle.setdefault(key, [])
            if len(idle) < self.MAX_IDLE:
                idle.append((conn, time.monotonic()))
                return
        conn.close()


_send = _KeepAlive()


def post(url: str, body: bytes, headers: dict) -> dict:
    """POST bytes, return parsed JSON. Raises ProviderHTTPError with body,
    or ProviderError when the provider cannot be reached at all.

    Transient provider errors (rate limits, overload) are retried with backoff
    before surfacing — a 429 on Groq's free tier must not become a bot error
    the user sees. Each wait is the schedule's delay or the provider's own
    hint (`retry_hint`), whichever is longer — retrying before the window a
    rate limit names reopens is a wasted call; one that would take the call's
    waits past MAX_RETRY_WAIT_S in all raises at once. Non-transient codes
    (401, 403, 422) raise immediately.

    One log line per call says how long it took and what it waited out (never
    its content): a slow reply is a slow provider or a rate limit, and the
    operator can only tell which from here.

    A call made for someone (`metered`) is made only while they have some of
    their allowance left, and is counted once it is answered.
    """
    meter = metered.get()
    if meter is not None:
        meter.admit()
    req = urllib.request.Request(
        url, data=body, headers={"User-Agent": USER_AGENT, **headers})
    what = "/".join(urllib.parse.urlsplit(url).path.split("/")[-2:])
    began, waited, refused = time.monotonic(), 0.0, []

    def log(level: int, outcome: str) -> None:
        logger.log(level, "model call %s: %s in %.2fs%s", what, outcome,
                   time.monotonic() - began,
                   f" ({waited:.0f}s of it waiting out HTTP "
                   f"{', '.join(map(str, refused))})" if waited else "")

    for delay in (*RETRY_DELAYS, None):
        try:
            data = json.loads(_send(req, CALL_TIMEOUT_S))
            log(logging.INFO, "answered")
            if meter is not None:
                meter.spend(tokens_of(data, len(body)))
            return data
        except urllib.error.HTTPError as e:
            text = e.read().decode(errors="replace")
            err = ProviderHTTPError(url, e.code, text, retry_hint(e.headers, text))
            wait = max(delay or 0.0, err.retry_after or 0.0)
            if (not err.transient or delay is None
                    or waited + wait > MAX_RETRY_WAIT_S):
                log(logging.WARNING, f"refused (HTTP {e.code})")
                raise err from None
            refused.append(e.code)
            time.sleep(wait)
            waited += wait
        except (OSError, http.client.HTTPException) as e:    # after HTTPError
            log(logging.WARNING, f"no answer ({type(e).__name__})")
            raise ProviderError(f"{url} unreachable: {e}") from e
    raise AssertionError("unreachable")


def bearer(api_key: str) -> dict:
    """The Authorization header for a key, or none: like Anthropic's x-api-key,
    an unset key sends no header (a proxy that injects credentials supplies it)."""
    return {"Authorization": f"Bearer {api_key}"} if api_key else {}


class LLMClient:
    def __init__(self, provider: str = "anthropic", model: str | None = None,
                 api_key: str = ""):
        self.provider = provider.lower()
        if self.provider not in DEFAULT_MODEL:
            raise ValueError(f"unknown provider: {self.provider}")
        self.model = model or DEFAULT_MODEL[self.provider]
        self.api_key = api_key

    def _post(self, url: str, payload: dict, headers: dict) -> dict:
        return post(url, json.dumps(payload).encode(),
                    {"Content-Type": "application/json", **headers})

    def complete(self, prompt: str, max_tokens: int = 1000,
                 temperature: float = 0.2, json_mode: bool = False) -> str:
        """The model's text. `json_mode`: the answer must be one JSON object
        (extraction, intent, correction targets) — the provider's constrained
        decoding where it has one (OpenAI-compatible: JSON_MODE); Anthropic's
        Messages API has no such switch, so there the prompt and clean_json
        carry it as before."""
        if self.provider == "anthropic":
            data = self._post(
                "https://api.anthropic.com/v1/messages",
                {"model": self.model, "max_tokens": max_tokens,
                 "messages": [{"role": "user", "content": prompt}]},
                {"anthropic-version": "2023-06-01",
                 **({"x-api-key": self.api_key} if self.api_key else {})})
            text = "".join(b.get("text", "") for b in data["content"])
        else:  # an OpenAI-compatible chat-completions endpoint
            base, extra = OPENAI_COMPAT[self.provider]
            data = self._post(
                f"{base}/chat/completions",
                {"model": self.model, "max_completion_tokens": max_tokens,
                 "temperature": temperature, **extra,
                 **(JSON_MODE if json_mode else {}),
                 "messages": [{"role": "user", "content": prompt}]},
                bearer(self.api_key))
            text = data["choices"][0]["message"]["content"] or ""
        return _THINK.sub("", text).strip()
