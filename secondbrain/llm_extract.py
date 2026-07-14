"""LLM extractor: free-form sentence -> graph entities (design doc §4).

Provider-agnostic: Anthropic or Groq, selected by constructor arg or env.

Configured via config.yaml (see config.py) — provider, model, api key are
constructor args; no environment variables.

Same Extraction contract as RuleExtractor; drop-in swap. On Android,
replace `_call` with MediaPipe LLM Inference using the identical prompt.
"""
from __future__ import annotations

import json

from .extract import (CHANNELS, KINDS, RELATIONS, ContactOut, EdgeOut,
                      EntityOut, Extraction, FactOut, GiftOut,
                      clean_edge_attrs, date_anchors, normalize_event)
from .llm import DEFAULT_MODEL, LLMClient, clean_json

PROMPT = """Extract entities, facts and relationships from this spoken note into JSON.

Calendar (use these exact values; never compute a date yourself):
{anchors}

Note: "{text}"

Rules:
- entities: every person, organization (company/party/school), place, named
  gathering, or named circle the note says something about.
  kind: person | org | place | event | group.
  event = a specific gathering ("Disha's wedding", "the park meetup") — people
  who were there get an attended edge to it.
  group = a NAMED circle ("the gym crew") — only when the note names one;
  members get member_of edges. Never invent a group from family words.
  Titles and roles (MLA, Dr, CEO, uncle) are NOT entities — "MLA Krishnan" is
  one person, Krishnan; fold the title into a fact ("is an MLA").
- The note-taker is NEVER a *new* person/org/place entity. Self-references
  ("I"/"me"/"my"/"I'm"/"my name is") use the literal string "user":
  • facts about the note-taker: person="user" — DO record these
    ("my name is Ameer" -> fact person=user text="name is Ameer" category=pre;
     "I work at Zoho" -> fact person=user + edge user works_at Zoho).
  • when they state their own name, also emit
    {{"mention":"user","kind":"person","aliases":["Ameer"]}} so the name
    becomes an alias of the reserved self node — never a separate person row.
  • edges to/from the note-taker: endpoint "user"
    ("Rashid is my flatmate" = entity Rashid + fact on Rashid +
     edge {{"a":"Rashid","relation":"flatmate","b":"user"}}).
- edges: every stated relationship, reading a->b left to right
  ("A parent B" = A is B's parent; "A works_at B" = A works at B).
  Prefer these relations: {relations}.
  Optional attrs object per edge: role ("engineer"), since ("2024"),
  date ("2026-07-14" for one-off meetings). Omit attrs when nothing is stated.
  Route connections matter: "Aravind is a BJP worker" = edge member_of;
  "his father knows MLA Krishnan" = entity for the father + edge knows.
- One fact per atomic claim; fold sentiment into fact text. Facts attach to the
  entity they describe (including "user" for the note-taker).
- recurrence: "yearly" on facts that repeat every year (birthday, anniversary,
  death anniversary) — the date still goes in event_date. Otherwise null.
- contacts: contact details SHARED ABOUT OTHERS (phone/email/handle).
  Never record the note-taker's own phone/email/handle.
- gifts: things given or received, so the user never re-gifts.
  direction: "given" (user gave it) | "received".
- Only record what the note actually states. If it states nothing (a greeting,
  a question, small talk), return all lists empty. Never invent an open loop
  just to have something to save.
- category: fam(family) wrk(work) hea(health) int(interest) pre(preference) evt(event)
- Resolve relative dates using the calendar above -> event_date "YYYY-MM-DD", else null.
  Copy the listed value; do not do date arithmetic. For a month with no day
  ("next month"), use day 15. If the note states no date at all, use null.
- event_time: "HH:MM" 24-hour if the note states a time of day ("4 pm" -> "16:00"), else null.
  Never put a time inside event_date.
- open_loops: things to ask/do later (follow-ups on future events, promises made).
- Respond with ONLY this JSON, no markdown, no commentary:
{{"entities":[{{"mention":"Name","kind":"person","aliases":[]}}],
"facts":[{{"person":"Name","text":"...","category":"fam","event_date":null,"event_time":null,"recurrence":null}}],
"open_loops":[{{"person":"Name","text":"ask about ...","event_date":null,"event_time":null}}],
"edges":[{{"a":"Name","relation":"spouse","b":"Name","attrs":null}}],
"contacts":[{{"person":"Name","channel":"phone","value":"..."}}],
"gifts":[{{"person":"Name","item":"...","direction":"given","occasion":null,"event_date":null}}]}}"""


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
    _clean = staticmethod(clean_json)

    def extract(self, transcript: str, note_ts: float) -> Extraction:
        prompt = PROMPT.format(anchors=date_anchors(note_ts), text=transcript,
                               relations=", ".join(sorted(RELATIONS)))
        j = json.loads(self._clean(self._call(prompt)))

        out = Extraction()
        for p in j.get("entities", j.get("people", [])):
            kind = p.get("kind") if p.get("kind") in KINDS else "person"
            out.entities.append(EntityOut(p["mention"], kind))
            if p.get("aliases"):
                out.aliases[p["mention"]] = p["aliases"]
        for f in j.get("facts", []):
            if f.get("category") in {"fam", "wrk", "hea", "int", "pre", "evt"}:
                out.facts.append(self._fact(f, f["category"]))
        for l in j.get("open_loops", []):
            out.facts.append(self._fact(l, "evt", is_loop=True))
        for e in j.get("edges", []):
            out.edges.append(EdgeOut(e["a"], e["relation"], e["b"],
                                     clean_edge_attrs(e.get("attrs"))))
        for c in j.get("contacts", []):
            ch = str(c.get("channel", "")).lower()
            if c.get("person") and c.get("value"):
                out.contacts.append(ContactOut(
                    c["person"], ch if ch in CHANNELS else "other",
                    str(c["value"])))
        for g in j.get("gifts", []):
            if g.get("person") and g.get("item"):
                date, _ = normalize_event(g.get("event_date"))
                out.gifts.append(GiftOut(
                    g["person"], str(g["item"]),
                    g.get("direction") if g.get("direction") in
                    ("given", "received") else "given",
                    g.get("occasion"), date))
        return out

    @staticmethod
    def _fact(j: dict, category: str, is_loop: bool = False) -> FactOut:
        date, time_ = normalize_event(j.get("event_date"), j.get("event_time"))
        recur = "yearly" if (j.get("recurrence") == "yearly" and date) else None
        return FactOut(j["person"], j["text"], category, date,
                       is_loop=is_loop, event_time=time_, recurrence=recur)
