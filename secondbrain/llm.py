"""Provider-agnostic LLM completion client (Anthropic | Groq | Gemini).

Shared by extraction (llm_extract) and synthesis (answer). Configured from
config.yaml only. Also owns the shared HTTP POST used by stt.py.
"""
from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_MODEL = {
    "anthropic": "claude-haiku-4-5-20251001",
    "groq": "llama-3.3-70b-versatile",
    "gemini": "gemini-flash-lite-latest",
}
# Groq sits behind Cloudflare, which blocks urllib's default UA with a bare
# "error code: 1010" 403. Any identifiable UA gets through.
USER_AGENT = "secondbrain/1.0"
_THINK = re.compile(r"<think>.*?</think>", re.DOTALL)


def clean_json(raw: str) -> str:
    """Strip <think> blocks, markdown fences and stray prose around a JSON body."""
    raw = _THINK.sub("", raw).strip()
    raw = raw.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    s, e = raw.find("{"), raw.rfind("}")
    return raw[s:e + 1] if s != -1 and e != -1 else raw


class ProviderHTTPError(RuntimeError):
    """HTTP error from a provider, carrying the response body.

    urllib discards the body on raise; the body is where providers put the
    actual reason (invalid_api_key, model_decommissioned, rate limits).
    """

    def __init__(self, url: str, code: int, body: str):
        self.url, self.code, self.body = url, code, body
        super().__init__(f"HTTP {code} from {url}: {body[:500]}")


RETRY_CODES = {429, 500, 502, 503, 529}     # transient: rate limits, overload
RETRY_DELAYS = (1.0, 3.0, 8.0)              # seconds between attempts


def post(url: str, body: bytes, headers: dict) -> dict:
    """POST bytes, return parsed JSON. Raises ProviderHTTPError with body.

    Transient provider errors (rate limits, overload) are retried with backoff
    before surfacing — a 429 on Groq's free tier must not become a bot error
    the user sees. Non-transient codes (401, 403, 422) raise immediately.
    """
    req = urllib.request.Request(
        url, data=body, headers={"User-Agent": USER_AGENT, **headers})
    for delay in (*RETRY_DELAYS, None):
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            err = ProviderHTTPError(url, e.code, e.read().decode(errors="replace"))
            if e.code not in RETRY_CODES or delay is None:
                raise err from None
            time.sleep(delay)
    raise AssertionError("unreachable")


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
                 temperature: float = 0.2) -> str:
        if self.provider == "anthropic":
            data = self._post(
                "https://api.anthropic.com/v1/messages",
                {"model": self.model, "max_tokens": max_tokens,
                 "messages": [{"role": "user", "content": prompt}]},
                {"anthropic-version": "2023-06-01",
                 **({"x-api-key": self.api_key} if self.api_key else {})})
            text = "".join(b.get("text", "") for b in data["content"])
        elif self.provider == "groq":
            data = self._post(
                "https://api.groq.com/openai/v1/chat/completions",
                {"model": self.model, "max_completion_tokens": max_tokens,
                 "temperature": temperature,
                 "messages": [{"role": "user", "content": prompt}]},
                {"Authorization": f"Bearer {self.api_key}"})
            text = data["choices"][0]["message"]["content"] or ""
        else:  # Gemini Generative Language API
            # Keep the provider-specific shape from the Gemini REST example.
            # streamGenerateContent without alt=sse returns JSON and lets the
            # shared retrying `post()` implementation remain transport-agnostic.
            model = urllib.parse.quote(self.model, safe="-_.")
            key = urllib.parse.quote(self.api_key, safe="")
            data = self._post(
                "https://generativelanguage.googleapis.com/v1beta/models/"
                f"{model}:streamGenerateContent?key={key}",
                {
                    "contents": [{
                        "role": "user",
                        "parts": [{"text": prompt}],
                    }],
                    "generationConfig": {
                        "maxOutputTokens": max_tokens,
                        "temperature": temperature,
                        "thinkingConfig": {"thinkingLevel": "MINIMAL"},
                    },
                },
                {},
            )
            # The endpoint normally returns one GenerateContentResponse. Be
            # permissive about a response array so a proxy/SDK stream wrapper
            # still produces a usable completion.
            chunks = data if isinstance(data, list) else [data]
            text = "".join(
                part.get("text", "")
                for chunk in chunks
                for candidate in chunk.get("candidates", [])[:1]
                for part in candidate.get("content", {}).get("parts", [])
            )
        return _THINK.sub("", text).strip()
