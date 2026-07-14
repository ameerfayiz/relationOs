"""LLM extractor: free-form sentence -> graph entities (design doc §4).

Provider-agnostic: Anthropic or Groq, selected by constructor arg or env.

Configured via config.yaml (see config.py) — provider, model, api key are
constructor args; no environment variables.

Same Extraction contract as RuleExtractor; drop-in swap. On Android,
replace `_call` with MediaPipe LLM Inference using the identical prompt.
"""
from __future__ import annotations

import json
import re
import time

from .extract import Extraction, FactOut, normalize_event
from .llm import DEFAULT_MODEL, LLMClient

PROMPT = """Extract relationship facts from this spoken note into JSON.

Note timestamp: {date} ({weekday})
Note: "{text}"

Rules:
- One fact per atomic claim; fold sentiment into fact text.
- category: fam(family) wrk(work) hea(health) int(interest) pre(preference) evt(event)
- Resolve relative dates against the note timestamp -> event_date "YYYY-MM-DD", else null.
  The note timestamp's weekday is given above; use it for "last Monday"/"next Friday".
  "yesterday"/"last week" are in the PAST; "next month" is in the FUTURE (day 15 if unknown).
- event_time: "HH:MM" 24-hour if the note states a time of day ("4 pm" -> "16:00"), else null.
  Never put a time inside event_date.
- open_loops: things to ask/do later (follow-ups on future events, promises made).
- Respond with ONLY this JSON, no markdown, no commentary:
{{"people":[{{"mention":"Name","aliases":[]}}],
"facts":[{{"person":"Name","text":"...","category":"fam","event_date":null,"event_time":null}}],
"open_loops":[{{"person":"Name","text":"ask about ...","event_date":null,"event_time":null}}],
"edges":[{{"a":"Name","relation":"spouse","b":"Name"}}]}}"""

_THINK = re.compile(r"<think>.*?</think>", re.DOTALL)  # Qwen-style reasoning blocks


class LLMExtractor:
    def __init__(self, provider: str = "anthropic", model: str | None = None,
                 api_key: str = ""):
        self.client = LLMClient(provider, model, api_key)
        self.provider, self.model, self.api_key = (
            self.client.provider, self.client.model, self.client.api_key)

    # ---- provider call (delegated) ----
    def _call(self, prompt: str) -> str:
        return self.client.complete(prompt)

    # ---- shared parsing ----
    @staticmethod
    def _clean(raw: str) -> str:
        raw = _THINK.sub("", raw).strip()               # strip <think>…</think>
        raw = raw.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        s, e = raw.find("{"), raw.rfind("}")            # tolerate stray prose
        return raw[s:e + 1] if s != -1 and e != -1 else raw

    def extract(self, transcript: str, note_ts: float) -> Extraction:
        lt = time.localtime(note_ts)
        prompt = PROMPT.format(date=time.strftime("%Y-%m-%d", lt),
                               weekday=time.strftime("%A", lt), text=transcript)
        j = json.loads(self._clean(self._call(prompt)))

        out = Extraction()
        for p in j.get("people", []):
            out.people.append(p["mention"])
            if p.get("aliases"):
                out.aliases[p["mention"]] = p["aliases"]
        for f in j.get("facts", []):
            if f.get("category") in {"fam", "wrk", "hea", "int", "pre", "evt"}:
                out.facts.append(self._fact(f, f["category"]))
        for l in j.get("open_loops", []):
            out.facts.append(self._fact(l, "evt", is_loop=True))
        for e in j.get("edges", []):
            out.edges.append((e["a"], e["relation"], e["b"]))
        return out

    @staticmethod
    def _fact(j: dict, category: str, is_loop: bool = False) -> FactOut:
        date, time_ = normalize_event(j.get("event_date"), j.get("event_time"))
        return FactOut(j["person"], j["text"], category, date,
                       is_loop=is_loop, event_time=time_)
