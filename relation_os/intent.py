"""Intent classification: raw utterance -> what the user actually wants.

Contract: classify(text) -> Intent. Two implementations behind one interface
(invariant 6): RuleIntentClassifier (deterministic, offline, used by tests and
provider=rule) and LLMIntentClassifier (production).

Why this exists: the bot used to decide "is this a question?" with
`text.rstrip().endswith("?")`. "Who is rashid" (no '?') fell through to the
note path, and the extractor manufactured an open loop out of it — junk facts,
permanently, in an append-only graph. Intent is a semantic judgement, so an LLM
makes it; the caller (server -> bot) only routes on the result.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass

# Kinds are a closed set: adding one means teaching every router about it.
NOTE = "note"           # a statement of fact worth remembering
QUESTION = "question"   # a query over the graph -> synthesis
PHOTO = "photo"         # "show me a picture of X"
CHITCHAT = "chitchat"   # greetings, thanks, nothing to store or answer
CORRECTION = "correction"   # retracts something already stored -> supersede

KINDS = {NOTE, QUESTION, PHOTO, CHITCHAT, CORRECTION}


@dataclass
class Intent:
    kind: str
    text: str                    # payload to act on (usually the original text)
    person: str | None = None    # subject, when the kind names one (PHOTO)


class RuleIntentClassifier:
    """Deterministic fallback. No network — safe for tests and provider=rule."""

    _PHOTO = re.compile(r"(?:photo|picture|pic|image)s?\s+of\s+(.+)", re.I)
    _SELF_PHOTO = re.compile(
        r"\bshow\s+(?:me\s+)?(?:my|myself)\s+"
        r"(?:photo|picture|pic|image)s?\b", re.I)
    _ASKS = ("who", "what", "when", "where", "why", "how", "which",
             "is", "are", "was", "were", "do", "does", "did", "can",
             "should", "tell me", "list", "show")
    _CHITCHAT = {"hi", "hello", "hey", "yo", "thanks", "thank you", "ok", "okay",
                 "cool", "nice", "good morning", "good night", "bye"}
    _CORRECTS = ("actually", "sorry i meant", "sorry, i meant", "i meant",
                 "no i meant", "correction", "that's wrong",
                 "thats wrong", "i was wrong", "scratch that", "forget that")
    # The "X, not Y" contrast shape is what actually signals a correction.
    # A bare " not " anywhere ("Arjun is not coming") is an ordinary note — routing
    # it to the corrector can auto-supersede a topically-close fact (Phase 0.4).
    _CONTRAST = re.compile(r",\s*not\s+\w", re.I)
    # Wrong-person corrections: "that was another Sahal" / "it was the other
    # Sahal" / "that wasn't Sahal, it was Shahal". The pronoun+was prefix is
    # required — "the other Sahal called me" is a plain note, not a correction.
    _REATTR = re.compile(
        r"\b(?:it|that|he|she)\s+(?:was|is)\s+(?:actually\s+)?"
        r"(?:another|a\s+different|the\s+other)\b", re.I)
    _WASNT = re.compile(r"\bwasn'?t\s+\w+.*?\b(?:it|that)\s+was\b", re.I)

    @staticmethod
    def _ask_token(low: str) -> str:
        """First token, apostrophes stripped — so what's/Whats -> whats."""
        if not low:
            return ""
        return low.split()[0].replace("'", "").replace("\u2019", "")

    def _is_question(self, s: str, low: str) -> bool:
        if s.endswith("?") or low.startswith("tell me"):
            return True
        tok = self._ask_token(low)
        # "whats"/"whos"/"wheres" count as what/who/where (informal contractions)
        return tok in self._ASKS or (tok.endswith("s") and tok[:-1] in self._ASKS)

    def classify(self, text: str) -> Intent:
        s = text.strip()
        low = s.lower().rstrip("?.!")
        if not low:
            return Intent(CHITCHAT, s)
        if self._SELF_PHOTO.search(s):
            return Intent(PHOTO, s, "user")
        m = self._PHOTO.search(s)
        if m and len(s) < 60:
            return Intent(PHOTO, s, m.group(1).rstrip("?. "))
        if low in self._CHITCHAT:
            return Intent(CHITCHAT, s)
        if self._is_question(s, low):
            return Intent(QUESTION, s)
        # a correction retracts something already stored; check before NOTE
        if (self._CONTRAST.search(low) or self._REATTR.search(low)
                or self._WASNT.search(low) or any(
                low.startswith(c) or f", {c}" in low or f" {c}" in low
                for c in self._CORRECTS)):
            return Intent(CORRECTION, s)
        return Intent(NOTE, s)


PROMPT = """Classify what the user wants. They are talking to a personal memory \
assistant that stores facts about the people they know — INCLUDING themselves.

Message: "{text}"

Kinds:
- note: they are TELLING you something to remember about a person, including
  themselves. Facts, life events, plans, and how someone is doing all count —
  even first-person or short-lived ones ("met Arjun yesterday", "Rashid is my
  flatmate", "Priya got promoted", "I have a headache now", "I had a haircut",
  "I'm feeling sick today", "I'm starting a new job"). If it states something
  that happened or is true, it is a note — not chitchat.
- correction: they are FIXING something they told you before — it contradicts
  or replaces stored information ("sorry I meant Voicestack, not Voicetech",
  "actually his name is Ameer", "no, she works at Zoho now", "that's wrong").
  Also when a previous statement was about the WRONG PERSON: "that was another
  Sahal", "it was Shahal, not Sahal", "no — the other Sahal".
  A correction retracts; a note only adds. If it says a previous statement was
  mistaken, or contrasts a right value against a wrong one, it is a correction.
- question: they are ASKING about what you already know
  ("who is rashid", "when did I last meet Arjun", "what does Priya do")
  A question does NOT need a question mark.
- photo: they want to see a stored picture ("show me a picture of Arjun",
  "show my photos"). For their own photo, set person to literal "user".
- chitchat: ONLY contentless social filler that states no fact — a greeting,
  thanks, or acknowledgement ("hi", "thanks", "ok", "lol", "good morning").
  A first-person statement about the user's own health, day, or life is a
  note, NOT chitchat.

person: the person named, for kind=photo. Otherwise null.

Respond with ONLY this JSON, no markdown, no commentary:
{{"kind":"note|correction|question|photo|chitchat","person":null}}"""


class LLMIntentClassifier:
    """Production classifier. Falls back to rules if the model misbehaves —
    a bad classification must never take the pipeline down."""

    def __init__(self, client, fallback=None):
        self.client = client
        self.fallback = fallback or RuleIntentClassifier()

    def classify(self, text: str) -> Intent:
        from .llm import clean_json
        s = text.strip()
        # This is a deterministic routing rule, not a semantic judgement:
        # "show my photos" always means the reserved note-taker entity.
        if self.fallback._SELF_PHOTO.search(s):
            return Intent(PHOTO, s, "user")
        try:
            j = json.loads(clean_json(
                self.client.complete(PROMPT.format(text=s), max_tokens=100,
                                     json_mode=True)))
            kind = j.get("kind")
            if kind not in KINDS:
                raise ValueError(f"unknown kind: {kind!r}")
            person = j.get("person") or None
            if kind == PHOTO and not person:      # photo without a subject is unroutable
                raise ValueError("photo intent without person")
            return Intent(kind, s, person)
        except Exception:                                          # noqa: BLE001
            return self.fallback.classify(s)
