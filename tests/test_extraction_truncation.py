"""A note that overruns the extractor's token budget must not 500.

Regression for the 2026-07-21 Telegram trace: the note
  "Me, om prakash, davis, littisha, Shruthi, prabanj, riswan, akhil,
   abhijith, ben was there for that dinner"
names ten people in one utterance. The LLM extraction ran under the shared
1000-token default, so the provider cut the JSON off mid-object and
`json.loads` raised a bare `JSONDecodeError` at llm_extract.py — which escaped
`prepare_note` all the way to FastAPI as a 500 ("Internal Server Error").

The fix has two halves:
  * extraction gets its own, larger `EXTRACT_MAX_TOKENS` budget (its output
    scales with entity/fact count, unlike the fixed intent/correction calls);
  * an unparseable completion becomes a typed `ExtractionError` carrying a
    user-facing sentence, translated once at the server boundary into a 422 the
    bot renders as "try a shorter note" — never a 500.
"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from relation_os.config import Config, LLMConfig
from relation_os.extract import ExtractionError
from relation_os.llm_extract import EXTRACT_MAX_TOKENS, LLMExtractor
from relation_os.server import create_app
from relation_os.telegram_bot import friendly_error
from tests.conftest import tenant_headers

# A response truncated at the token cap: a valid JSON prefix with no close — the
# exact shape json.loads chokes on ("Expecting ',' delimiter" in the trace).
_TRUNCATED = '{"entities":[{"mention":"om prakash","kind":"person","aliases":[]'


def test_extraction_uses_a_larger_budget_than_the_fixed_calls():
    """Pins the budget: extraction must not run under the old shared default
    that truncated a ten-person note. Intent (100) and correction (200) are
    fixed-size; extraction scales with the note, so it gets real headroom."""
    assert EXTRACT_MAX_TOKENS >= 4096

    captured = {}
    ex = LLMExtractor(provider="groq", api_key="x")
    ex.client.complete = lambda prompt, **kw: captured.update(kw) or "{}"
    ex.extract("anything", 0.0)
    assert captured.get("max_tokens") == EXTRACT_MAX_TOKENS


def test_truncated_json_raises_typed_extraction_error_not_jsondecode():
    """The extractor turns unparseable model output into the contract failure,
    so callers never see a raw JSONDecodeError leak upward."""
    ex = LLMExtractor(provider="groq", api_key="x")
    ex._call = lambda _p: _TRUNCATED
    with pytest.raises(ExtractionError) as exc:
        ex.extract("Me, om prakash, davis, littisha and six others at dinner", 0.0)
    assert "shorter note" in str(exc.value).lower()


def test_note_with_unparseable_extraction_returns_422_not_500(tmp_path, monkeypatch):
    """End to end: a truncated extraction answers 422 with an actionable
    detail, not the 500 the trace showed."""
    # Force the truncation the token cap once produced, without any network.
    monkeypatch.setattr(LLMExtractor, "_call", lambda self, _p: _TRUNCATED)
    cfg = Config(db_path=str(tmp_path / "t.db"),
                 llm=LLMConfig(provider="groq", groq_api_key="x"))
    c = TestClient(create_app(cfg))
    r = c.post("/v1/notes",
               json={"text": "Me, om prakash, davis, littisha, Shruthi, "
                             "prabanj, riswan, akhil, abhijith, ben at dinner"},
               headers=tenant_headers())
    assert r.status_code == 422
    assert "shorter note" in r.json()["detail"].lower()


def test_bot_renders_the_shorter_note_message_cleanly():
    """The chat user sees the plain sentence, not the generic 422 wrapper."""
    msg = friendly_error(422, "couldn't process that — try a shorter note")
    assert msg == "😅 Couldn't process that — try a shorter note."
