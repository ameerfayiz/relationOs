"""LLM extractor: free-form sentence -> graph entities (design doc §4).

Provider-agnostic: Anthropic, Groq, or Gemini, selected from config.yaml.

Configured via config.yaml (see config.py) — provider, model, api key are
constructor args; no environment variables.

Same Extraction contract as RuleExtractor; drop-in swap. On Android,
replace `_call` with MediaPipe LLM Inference using the identical prompt.
"""
from __future__ import annotations

import json
import re

from .extract import (CHANNELS, KINDS, RELATIONS, ContactOut, EdgeOut,
                      EntityOut, Extraction, ExtractionError, FactOut,
                      FactParticipantOut, GiftOut, clean_edge_attrs,
                      date_anchors, normalize_event, normalize_relation,
                      role_relation)
from .llm import DEFAULT_MODEL, LLMClient, clean_json

# Extraction output scales with the number of entities/facts/edges in a note,
# unlike the fixed-size intent (100) and correction (200) calls. The old shared
# 1000-token default truncated a single note naming ~10 people mid-JSON, so the
# parse crashed. 4096 gives a realistic voice note generous headroom (a note
# does not name dozens of people) while staying bounded and within every
# provider's output ceiling (Anthropic/Groq/Gemini all accept >=4096). The model
# still emits only what the note needs — this is a cap, not a target.
EXTRACT_MAX_TOKENS = 4096

PROMPT = """Extract entities, facts and relationships from this spoken note into JSON.

Calendar (use these exact values; never compute a date yourself):
{anchors}

Note: "{text}"

Rules:
- entities: every person, organization (company/party/school), place, named
  gathering, named circle, or thing the note says something about.
  kind: person | org | place | event | group | thing.
  new: true ONLY when the note EXPLICITLY introduces the entity as a distinct
  new acquaintance — indefinite introductions like "met ANOTHER Sahal",
  "a DIFFERENT Sahal", "met A GUY NAMED Sahal", "a NEW client Sahal",
  "my OTHER friend Sahal". A bare name ("Sahal called me") is NOT new, even if
  the topic is unfamiliar — never infer newness from topic change. The mention
  itself must stay the clean name: "met another Sahal" -> mention "Sahal",
  new true. Default false.
  aliases: other names the note says the SAME entity goes by — nicknames and
  spoken names ("my wife is Dishana, I call her Disha" ->
  {{"mention":"Dishana","kind":"person","aliases":["Disha"]}};
  "Rajeev, who everyone calls Raju" -> aliases ["Raju"]). Only names the note
  states are the same person; never guess variants.
  event = a specific gathering ("Disha's wedding", "the park meetup") — people
  who were there get an attended edge to it.
  group = a NAMED circle ("the gym crew") — only when the note names one;
  members get member_of edges. Never invent a group from family words.
  thing = an object, document, book, film, project, idea or skill the
  note-taker will mention again ("car", "passport", "Deep Work", "Rust").
  Name the note-taker's own plainly ("car", not "my car") and someone else's
  with its owner ("Arjun's car"); whose it is, is also an edge (user owns
  car; Arjun recommended Deep Work; James Clear created Atomic Habits), and
  facts about it attach to it ("car service due Saturday" -> person="car").
  Never a thing for a feeling, an activity or a generic word (gym, coffee).
  Titles and roles (MLA, Dr, CEO, uncle) are NOT entities — "MLA Krishnan" is
  one person, Krishnan; fold the title into a fact ("is an MLA").
- Unnamed people: when the note refers to a person only by a third-person
  pronoun ("she works at Voicestack", "call him"), put the LITERAL pronoun
  (she/he/they/her/him/them) as the person — NEVER guess or substitute a name,
  and NEVER emit a pronoun as an entity. The engine resolves who it means from
  recent context. This applies especially to CORRECTIONS ("actually she moved
  to Zoho"): person="she", not a name you inferred. If the same note names the
  person and then uses a pronoun for them, use the NAME (ordinary coreference).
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
  Possessive family statements MUST emit an edge, not only a text fact:
  "Disha's father is Abdul Gafoor" =
  entities Disha and Abdul Gafoor + edge
  {{"a":"Abdul Gafoor","relation":"parent","b":"Disha","attrs":null}}.
  "Abdul Gafoor is a rubber farmer" remains a fact about Abdul Gafoor.
  Optional attrs object per edge: role ("engineer"), since ("2024"),
  date ("2026-07-14" for one-off meetings). Omit attrs when nothing is stated.
  Route connections matter: "Aravind is a BJP worker" = edge member_of;
  "his father knows MLA Krishnan" = entity for the father + edge knows.
  Where someone or something IS (in, at, based in, situated, lives in) is an
  edge too: "Quill is in Infopark, Kochi" = place entities Infopark and Kochi
  + edges Quill located_in Infopark and Infopark located_in Kochi — each in
  its most specific place, each place in the next larger one.
  An introduction names both people: "Neha introduced me to Vikram" =
  entities Neha and Vikram + edge {{"a":"Neha","relation":"knows","b":"Vikram"}}
  + a fact on Vikram "introduced by Neha" with Neha in participants.
- One fact per atomic claim; fold sentiment into fact text. Facts attach to the
  entity they describe (including "user" for the note-taker). For a claim or
  event shared by multiple named entities, put every OTHER named entity in
  participants with a short role when known: "Abhijith married Archana on
  June 23, 2025" = person=Abhijith, participants=[{{"person":"Archana",
  "role":"spouse"}}], relation="spouse". This makes the one dated fact visible
  from either person's memory. Do not invent an unnamed participant.
- relation: a normalized relationship asserted by the fact (for example
  "spouse" for a marriage date), otherwise null. Use it only when the fact
  truly concerns that relationship; ordinary shared events need null.
- recurrence: how a fact repeats, when the note says it does —
  "daily"|"weekdays"|"weekly"|"fortnightly"|"monthly"|"yearly" ("every
  Monday", "rent on the 1st of each month", "meds daily at 9"; a birthday,
  anniversary or death anniversary is "yearly"). event_date = its FIRST
  occurrence, copied from the dates listed. Otherwise null.
- interaction: "met"|"call"|"message"|"video"|"email" ONLY when the note-taker
  personally met, called or messaged that person (put the others present in
  participants); null for anything someone else reported, and for plans.
  It goes on its own fact about the meeting itself ("called Meera", dated that
  day) — never on a fact about something said there ("moving to Pune").
- done: true ONLY on a fact reporting that something pending is now finished —
  returned, paid back, sent, submitted, booked, fixed, replied, called back
  ("Arun returned my tripod", "paid the rent"); false for news, states, plans
  and ordinary meetings. Never an open loop.
- contacts: contact details SHARED ABOUT OTHERS (phone/email/handle).
  Never record the note-taker's own phone/email/handle.
- gifts: things given or received, so the user never re-gifts.
  direction: "given" (user gave it) | "received".
- Only record what the note actually states. If it states nothing (a greeting,
  a question, small talk), return all lists empty. Never invent an open loop
  just to have something to save. BUT a present-tense first-person activity the
  note-taker is doing or about to do ("heading into shopping now", "at the gym",
  "making dinner for Meera") IS worth saving — an evt or int fact on "user",
  not small talk.
- category: fam(family) wrk(work) hea(health) int(interest) pre(preference) evt(event)
- Resolve relative dates using the calendar above -> event_date "YYYY-MM-DD", else null.
  Copy the listed value; do not do date arithmetic. The note may mix
  languages: a day word in any of them (Hindi kal/parso, Malayalam
  innale/naale) maps to the same listed values; where one word means both
  yesterday and tomorrow (kal), the verb's tense decides. For a month name take its
  year from "months": the past value for something that happened, the upcoming
  one for a plan. For a month with no day ("next month"), use day 15. If the
  note states no date at all, use null.
- event_time: "HH:MM" 24-hour if the note states a time of day ("4 pm" -> "16:00"), else null.
  For "in 2 hours"/"tonight", copy the listed times value (and its date, if shown).
  Never put a time inside event_date.
- open_loops: things to ask/do later (follow-ups on future events, promises made).
- Respond with ONLY this JSON, no markdown, no commentary:
{{"entities":[{{"mention":"Name","kind":"person","aliases":[],"new":false}}],
 "facts":[{{"person":"Name","text":"...","category":"fam","event_date":null,"event_time":null,"recurrence":null,"participants":[{{"person":"Other Name","role":"spouse"}}],"relation":null,"interaction":null,"done":false}}],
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
        return self.client.complete(prompt, max_tokens=EXTRACT_MAX_TOKENS,
                                    json_mode=True)

    # ---- shared parsing ----
    _clean = staticmethod(clean_json)

    def extract(self, transcript: str, note_ts: float, tz=None) -> Extraction:
        prompt = PROMPT.format(anchors=date_anchors(note_ts, tz), text=transcript,
                               relations=", ".join(sorted(RELATIONS)))
        try:
            j = json.loads(self._clean(self._call(prompt)))
        except json.JSONDecodeError as e:
            # The model's output was not the agreed JSON — almost always a
            # response cut off at the token cap when the note names enough
            # entities to overrun it. Raise the typed contract failure so the
            # write path answers with a user-actionable message instead of
            # letting a JSONDecodeError escape as a 500 (invariant: model output
            # never crashes the pipeline).
            raise ExtractionError(
                "couldn't process that — try a shorter note") from e

        out = Extraction()
        for p in j.get("entities", j.get("people", [])):
            kind = p.get("kind") if p.get("kind") in KINDS else "person"
            # `new` is absent from older outputs and the rule fallback — bool()
            # of a missing key keeps every existing behavior byte-identical.
            out.entities.append(EntityOut(p["mention"], kind,
                                          is_new=bool(p.get("new"))))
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
        self._recover_possessive_relation_edges(out)
        return out

    @staticmethod
    def _recover_possessive_relation_edges(out: Extraction) -> None:
        """Recover a relationship the model rendered as a fact.

        Some models return ``fact(person="Disha", text="father is Abdul")``
        for "Disha's father is Abdul" despite the edge instruction. It is safe
        to add an edge only when the asserted target exactly matches another
        extracted entity; a claim such as "Disha's father is a farmer" cannot
        accidentally create a person node called "a farmer".
        """
        entity_by_key = {
            " ".join(entity.mention.casefold().split()): entity.mention
            for entity in out.entities
        }
        existing = {(edge.a.casefold(), edge.relation, edge.b.casefold())
                    for edge in out.edges}
        pattern = re.compile(
            r"^(?P<role>[A-Za-z ]+?)\s+(?:is|was)\s+(?P<target>.+?)[.!]?$",
            re.I)

        for fact in out.facts:
            match = pattern.match(fact.text.strip())
            if not match:
                continue
            relation = role_relation(match.group("role"))
            if relation is None:
                continue
            target_key = " ".join(match.group("target").casefold().split())
            target = entity_by_key.get(target_key)
            if target is None:
                continue
            edge_key = (target.casefold(), relation, fact.person.casefold())
            if edge_key not in existing:
                out.edges.append(EdgeOut(target, relation, fact.person))
                existing.add(edge_key)

    @staticmethod
    def _fact(j: dict, category: str, is_loop: bool = False) -> FactOut:
        # The time is kept without a day: a routine's (B18 anchors it); any
        # other undated time is dropped where it is stored (ingest).
        date, time_ = normalize_event(j.get("event_date"), j.get("event_time"),
                                      undated_time=True)
        participants = []
        for p in j.get("participants") or []:
            if isinstance(p, str):
                name, role = p.strip(), None
            elif isinstance(p, dict):
                name, role = str(p.get("person", "")).strip(), p.get("role")
            else:
                continue
            if name:
                participants.append(FactParticipantOut(
                    name, str(role).strip()[:80] if role is not None else None))
        relation = j.get("relation")
        relation = normalize_relation(str(relation)) if relation else None
        # A marriage date is unambiguously a spouse-related fact even when a
        # provider omitted the optional relation field. This permits a known
        # spouse reference to be confirmed/resolved by the engine.
        if relation is None and category == "fam" and "married" in str(j.get("text", "")).lower():
            relation = "spouse"
        # Raw: normalize_extraction owns the vocabulary and the date rule
        # (B13), what counts as a completion (B17) and how a fact repeats (B18).
        interaction = None if is_loop else j.get("interaction")
        return FactOut(j["person"], j["text"], category, date,
                       is_loop=is_loop, event_time=time_,
                       recurrence=j.get("recurrence"),
                       participants=participants, relation=relation,
                       interaction=interaction, done=j.get("done"))
