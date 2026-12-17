"""Provider-agnostic LLM completion client (Anthropic | Groq | Gemini).

Shared by extraction (llm_extract) and synthesis (answer). Configured from
config.yaml only. Also owns the shared HTTP POST used by stt.py.
"""
from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request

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


RETRY_CODES = {429, 500, 502, 503, 529}     # transient: rate limits, overload
RETRY_DELAYS = (1.0, 3.0, 8.0)              # seconds between attempts
# The longest a request waits for one retry. A provider asking for more (an
# exhausted per-minute or daily quota) is answered at once: holding a user's
# request open longer than that helps nobody, and retrying sooner than asked
# only spends another refused call.
MAX_RETRY_WAIT_S = 30.0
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


def post(url: str, body: bytes, headers: dict) -> dict:
    """POST bytes, return parsed JSON. Raises ProviderHTTPError with body,
    or ProviderError when the provider cannot be reached at all.

    Transient provider errors (rate limits, overload) are retried with backoff
    before surfacing — a 429 on Groq's free tier must not become a bot error
    the user sees. Each wait is the schedule's delay or the provider's own
    hint (`retry_hint`), whichever is longer — retrying before the window a
    rate limit names reopens is a wasted call; a hint beyond
    MAX_RETRY_WAIT_S raises at once. Non-transient codes (401, 403, 422)
    raise immediately.
    """
    req = urllib.request.Request(
        url, data=body, headers={"User-Agent": USER_AGENT, **headers})
    for delay in (*RETRY_DELAYS, None):
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            text = e.read().decode(errors="replace")
            err = ProviderHTTPError(url, e.code, text, retry_hint(e.headers, text))
            if not err.transient or delay is None:
                raise err from None
            wait = max(delay, err.retry_after or 0.0)
            if wait > MAX_RETRY_WAIT_S:
                raise err from None
            time.sleep(wait)
        except (urllib.error.URLError, TimeoutError) as e:   # after HTTPError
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
