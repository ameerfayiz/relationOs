"""Provider-agnostic LLM completion client (Anthropic | Groq).

Shared by extraction (llm_extract) and synthesis (answer). Configured from
config.yaml only. Also owns the shared HTTP POST used by stt.py.
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request

DEFAULT_MODEL = {
    "anthropic": "claude-haiku-4-5-20251001",
    "groq": "llama-3.3-70b-versatile",
}
# Groq sits behind Cloudflare, which blocks urllib's default UA with a bare
# "error code: 1010" 403. Any identifiable UA gets through.
USER_AGENT = "secondbrain/1.0"
_THINK = re.compile(r"<think>.*?</think>", re.DOTALL)


class ProviderHTTPError(RuntimeError):
    """HTTP error from a provider, carrying the response body.

    urllib discards the body on raise; the body is where providers put the
    actual reason (invalid_api_key, model_decommissioned, rate limits).
    """

    def __init__(self, url: str, code: int, body: str):
        self.url, self.code, self.body = url, code, body
        super().__init__(f"HTTP {code} from {url}: {body[:500]}")


def post(url: str, body: bytes, headers: dict) -> dict:
    """POST bytes, return parsed JSON. Raises ProviderHTTPError with body."""
    req = urllib.request.Request(
        url, data=body, headers={"User-Agent": USER_AGENT, **headers})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise ProviderHTTPError(url, e.code, e.read().decode(errors="replace")) from None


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
        else:
            data = self._post(
                "https://api.groq.com/openai/v1/chat/completions",
                {"model": self.model, "max_completion_tokens": max_tokens,
                 "temperature": temperature,
                 "messages": [{"role": "user", "content": prompt}]},
                {"Authorization": f"Bearer {self.api_key}"})
            text = data["choices"][0]["message"]["content"] or ""
        return _THINK.sub("", text).strip()
