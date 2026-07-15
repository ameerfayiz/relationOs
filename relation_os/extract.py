"""Extraction (design doc §4).

Contract: extract(transcript, note_ts) -> Extraction (people/facts/loops/edges).

Production adapter = one constrained-JSON LLM call (on-device Gemma via
MediaPipe, or cloud behind a toggle). The MVP ships RuleExtractor: a
deterministic parser for a simple dictation grammar, so the whole pipeline
runs offline and tests are reproducible. Swap the extractor, nothing else
moves.

Dictation grammar the mock understands (one clause per ';'):
  "person: Arjun"                          -> subject of following clauses
  "org: Zoho" / "place: Kochi" /
  "event: park meetup" / "group: gym crew" -> non-person entity (also subject)
  "alias: AJ"                              -> extra alias for subject
  "fam|wrk|hea|int|pre|evt: <text>"        -> fact for subject
     [@yyyy-mm-dd[ hh:mm]] [!yearly]          date/time + yearly recurrence
     [" | with: Name (role), Other Name"]     shared-event participants
  "loop: <text> [@yyyy-mm-dd[ hh:mm]]"     -> open loop
  "edge: <name> <relation> <name>"         -> typed relationship ('user' = self)
  "contact: <channel> <value>"             -> subject's contact channel
  "gift: <item> [@yyyy-mm-dd]"             -> gift given to subject
A real LLM replaces this grammar with free-form speech.
"""
from __future__ import annotations

import datetime as _dt
import re
from dataclasses import dataclass, field

# Extractors may emit these; 'self' is reserved. 'event' = a gathering as a
# node (attendees are edges); 'group' = a named circle ("the gym crew") — only
# when the note NAMES one, never derived.
KINDS = {"person", "org", "place", "event", "group"}

EDGE_ATTRS = {"role", "since", "date"}      # whitelisted edge attribute keys
CHANNELS = {"phone", "email", "handle"}     # contact channels; else 'other'


@dataclass
class EntityOut:
    mention: str
    kind: str = "person"


@dataclass
class FactOut:
    person: str
    text: str
    category: str
    event_date: str | None = None
    is_loop: bool = False
    event_time: str | None = None
    recurrence: str | None = None       # 'yearly' | None (birthdays, anniversaries)
    # Other graph entities that took part in this same claim/event.  The
    # primary `person` remains for back-compatibility and is also persisted as
    # a participant by Engine.ingest.
    participants: list["FactParticipantOut"] = field(default_factory=list)
    # Relationship asserted by a shared fact ("married on …" -> spouse).  It
    # lets the engine resolve an omitted participant through a known graph
    # relationship, asking the user whenever that reference is ambiguous.
    relation: str | None = None


@dataclass
class FactParticipantOut:
    person: str
    role: str | None = None


@dataclass
class EdgeOut:
    a: str
    relation: str
    b: str
    attrs: dict[str, str] = field(default_factory=dict)


@dataclass
class ContactOut:
    person: str
    channel: str        # phone | email | handle | other
    value: str


@dataclass
class GiftOut:
    person: str
    item: str
    direction: str = "given"            # given (by user) | received
    occasion: str | None = None
    event_date: str | None = None


@dataclass
class Extraction:
    entities: list[EntityOut] = field(default_factory=list)
    aliases: dict[str, list[str]] = field(default_factory=dict)
    facts: list[FactOut] = field(default_factory=list)
    edges: list[EdgeOut] = field(default_factory=list)
    contacts: list[ContactOut] = field(default_factory=list)
    gifts: list[GiftOut] = field(default_factory=list)


def clean_edge_attrs(raw) -> dict[str, str]:
    """Boundary guard for edge attributes: whitelisted keys, string values,
    length-capped. Model output never reaches storage unfiltered."""
    if not isinstance(raw, dict):
        return {}
    return {k: str(v)[:80] for k, v in raw.items()
            if k in EDGE_ATTRS and v is not None and str(v).strip()}


# ---- relation vocabulary ----
# Traversal breaks if 'dad', 'father' and 'father of' are three different
# relations. Extractor output is normalized to this canonical set; unknown
# relations are kept (lowercased, underscored) — still traversable, just not
# canonical. Direction convention: "a <relation> b" reads left to right
# ("A parent B" = A is B's parent; "A works_at B" = A works at org B).
RELATIONS = {
    "parent": {"father", "mother", "dad", "daddy", "mom", "mum", "mommy", "mummy",
               "mama", "papa", "appa", "amma", "parent_of"},
    "child": {"son", "daughter", "child_of", "kid", "kid_of", "son_of", "daughter_of"},
    "spouse": {"wife", "husband", "married_to", "partner", "spouse_of",
               "boyfriend", "girlfriend", "fiance", "fiancee"},
    "sibling": {"brother", "sister", "sibling_of", "bro", "sis"},
    "friend": {"friend", "friend_of", "buddy", "pal", "bestie", "best_friend"},
    "flatmate": {"roommate", "housemate", "flatmate_of"},
    "colleague": {"coworker", "co_worker", "workmate", "works_with", "colleague_of"},
    "knows": {"acquaintance", "contact", "knows_of", "met", "friends_with"},
    "works_at": {"employee", "employee_of", "employed_by", "works_for", "job_at",
                 "staff", "staff_of", "employer", "company", "workplace"},
    "studied_at": {"student", "studies_at", "student_of", "student_at", "alumnus",
                   "alumnus_of", "alumni", "graduated_from", "school", "college"},
    "member_of": {"member", "part_of", "belongs_to", "worker", "worker_of",
                  "volunteer", "volunteer_of", "activist", "activist_of"},
    "leads": {"leader", "leader_of", "head", "head_of", "ceo", "ceo_of",
              "founder", "founder_of", "president", "president_of", "mla",
              "mla_of", "represents"},
    "located_in": {"based_in", "lives_in", "from", "hometown", "home_town"},
}
_REL_LOOKUP = {syn: canon for canon, syns in RELATIONS.items() for syn in syns}
_REL_LOOKUP.update({canon: canon for canon in RELATIONS})

# Possessive role phrases ("Disha's dad", "Zoho's employee") → graph relation.
# Every canon + synonym is a valid role word; keeps role-ref in lockstep with
# RELATIONS so "dad" cannot silently fall through like a literal person name.
ROLE_RELATION = dict(_REL_LOOKUP)

# How to walk an active edge when resolving "base's <role>":
#   subject  — the role-holder is person_a  ("Zoho's employee" via works_at)
#   object   — the role-holder is person_b  ("Disha's workplace" via works_at)
#   either   — undirected / symmetric
#   parent_of_base / child_of_base — kinship uses parent/child with inverses
ROLE_WALK = {
    "parent": "parent_of_base",
    "child": "child_of_base",
    "spouse": "either",
    "sibling": "either",
    "friend": "either",
    "flatmate": "either",
    "colleague": "either",
    "knows": "either",
    "works_at": "subject",       # default: "org's employee" → person_a
    "studied_at": "subject",
    "member_of": "subject",
    "leads": "subject",
    "located_in": "object",      # "Kochi's resident" rare; "person's city" → place
}

# Role words that flip the default org/place walk (object vs subject).
_ROLE_WALK_OVERRIDE = {
    "employer": "object", "company": "object", "workplace": "object",
    "school": "object", "college": "object",
    "hometown": "object", "home_town": "object",
}


def normalize_relation(rel: str) -> str:
    key = re.sub(r"[^a-z]+", "_", rel.strip().lower()).strip("_")
    return _REL_LOOKUP.get(key, key)


def role_relation(role: str) -> str | None:
    """Map a possessive role word to a canonical relation, or None if unknown.

    Unlike normalize_relation, unknown strings stay unrecognised — so
    "business man" never becomes a fake relation edge walk.
    """
    key = re.sub(r"[^a-z]+", "_", role.strip().lower()).strip("_")
    return ROLE_RELATION.get(key)


def role_walk(role: str, relation: str) -> str:
    """Edge-walk strategy for resolving base's <role> against stored edges."""
    key = re.sub(r"[^a-z]+", "_", role.strip().lower()).strip("_")
    return _ROLE_WALK_OVERRIDE.get(key, ROLE_WALK.get(relation, "either"))


_CATS = {"fam", "wrk", "hea", "int", "pre", "evt"}

# The note-taker is not a node in their own graph. An extractor that emits
# "speaker"/"I" as a person creates a self-person that every later note tries to
# merge against. Filtered engine-side so the guard holds for any extractor.
_SELF = {"i", "me", "my", "myself", "we", "us", "our",
         "speaker", "the speaker", "user", "the user", "narrator"}
_SELF_QUERY_TOKENS = {"i", "me", "my", "mine", "myself",
                      "we", "us", "our", "ours", "ourselves"}


def mentions_self(text: str) -> bool:
    """Whether a user question explicitly refers to the note-taker."""
    tokens = set(re.findall(r"[a-z]+", text.lower()))
    return bool(tokens & _SELF_QUERY_TOKENS)


def is_self_mention(mention: str) -> bool:
    return mention.strip().strip(".,'\"").lower() in _SELF

# Grammar/model date token: ISO date, optionally followed by a time.
_DATE = re.compile(r"@(\d{4}-\d{2}-\d{2})(?:[ T](\d{1,2}:\d{2}))?")
_PARTICIPANTS = re.compile(r"\s*\|\s*with:\s*(.+)$", re.I)
_PARTICIPANT = re.compile(
    r"^\s*(?P<name>.+?)(?:\s*\((?P<role>[^()]+)\)|\s+as\s+(?P<as_role>.+))?\s*$",
    re.I)

_ISO_DATE = re.compile(r"(\d{4})-(\d{1,2})-(\d{1,2})")
# Anchor on non-digit/non-colon rather than \b: in "T16:00:00" a leading "T" is
# a word char, so \b would skip "16" and match the "00:00" seconds pair instead.
_TIME_24H = re.compile(r"(?<![\d:])(\d{1,2}):(\d{2})(?::\d{2})?(?!\d)")
_TIME_12H = re.compile(r"(?<!\d)(\d{1,2})(?::(\d{2}))?\s*([ap])\.?m\.?", re.I)


def normalize_event(date_raw, time_raw=None) -> tuple[str | None, str | None]:
    """Coerce extractor output to (yyyy-mm-dd | None, HH:MM | None).

    The guard at the extraction boundary: model output is untrusted, and
    `event_date` feeds a scorer that parses it strictly. Anything that is not
    a real calendar date is dropped to None rather than persisted — facts are
    append-only (invariant 1), so one bad row would poison briefings forever.
    A time embedded in the date field ("2026-07-06 16:00") is recovered, not
    discarded.
    """
    date_s = date_raw if isinstance(date_raw, str) else ""
    time_s = time_raw if isinstance(time_raw, str) else ""

    date_out = None
    m = _ISO_DATE.search(date_s)
    if m:
        y, mo, d = (int(g) for g in m.groups())
        try:                                    # reject 2026-02-31 and friends
            date_out = _dt.date(y, mo, d).isoformat()
        except ValueError:
            date_out = None

    # A time may ride along in the date field; the explicit field wins.
    time_out = _parse_time(time_s) or _parse_time(date_s[m.end():] if m else "")
    return date_out, (time_out if date_out else None)


_WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday",
             "Saturday", "Sunday"]


def date_anchors(note_ts: float) -> str:
    """Pre-computed calendar for the extraction prompt.

    LLMs cannot reliably do day-of-week arithmetic: asked for "last Monday" on
    a Tuesday, a model will happily return the previous Tuesday. So we never ask
    it to compute a date — we compute every anchor here and let the model do the
    one thing it is good at, mapping a phrase onto a listed value.

    "last <weekday>" = the most recent <weekday> strictly before the note date.
    """
    today = _dt.date.fromtimestamp(note_ts)
    iso = _dt.date.isoformat

    def shift(days: int) -> str:
        return iso(today + _dt.timedelta(days=days))

    lines = [f"today={iso(today)} ({_WEEKDAYS[today.weekday()]})",
             f"yesterday={shift(-1)}, tomorrow={shift(1)}"]
    for i, name in enumerate(_WEEKDAYS):
        back = (today.weekday() - i) % 7 or 7      # strictly before today
        fwd = (i - today.weekday()) % 7 or 7       # strictly after today
        lines.append(f"last {name}={shift(-back)}, next {name}={shift(fwd)}")
    lines.append(f"last week={shift(-7)}, next week={shift(7)}")
    return "\n".join(lines)


def _parse_time(s: str) -> str | None:
    """'4pm' | '4:30 PM' | '16:00' | '16:00:00' -> 'HH:MM'. Else None."""
    if not s:
        return None
    m = _TIME_12H.search(s)
    if m:
        h, mi = int(m.group(1)), int(m.group(2) or 0)
        if not 1 <= h <= 12:
            return None
        h = h % 12 + (12 if m.group(3).lower() == "p" else 0)
    else:
        m = _TIME_24H.search(s)
        if not m:
            return None
        h, mi = int(m.group(1)), int(m.group(2))
    return f"{h:02d}:{mi:02d}" if 0 <= h <= 23 and 0 <= mi <= 59 else None


class RuleExtractor:
    def extract(self, transcript: str, note_ts: float) -> Extraction:
        out = Extraction()
        subject: str | None = None
        for clause in [c.strip() for c in transcript.split(";") if c.strip()]:
            head, _, body = clause.partition(":")
            head, body = head.strip().lower(), body.strip()
            if head in KINDS:
                subject = body
                if body not in [e.mention for e in out.entities]:
                    out.entities.append(EntityOut(body, head))
            elif head == "alias" and subject:
                out.aliases.setdefault(subject, []).append(body)
            elif head == "edge":
                parts = body.split()
                if len(parts) >= 3:
                    out.edges.append(EdgeOut(parts[0], normalize_relation(parts[1]),
                                             " ".join(parts[2:])))
            elif head == "contact" and subject:
                ch, _, val = body.partition(" ")
                if val.strip():
                    out.contacts.append(ContactOut(
                        subject, ch.lower() if ch.lower() in CHANNELS else "other",
                        val.strip()))
            elif head == "gift" and subject:
                m = _DATE.search(body)
                date, _ = normalize_event(*(m.groups() if m else (None, None)))
                out.gifts.append(GiftOut(subject, _DATE.sub("", body).strip(),
                                         event_date=date))
            elif head == "loop" and subject:
                out.facts.append(self._fact(subject, body, "evt", is_loop=True))
            elif head in _CATS and subject:
                out.facts.append(self._fact(subject, body, head))
        return out

    @staticmethod
    def _fact(subject: str, body: str, category: str, is_loop: bool = False) -> FactOut:
        participants = []
        shared = _PARTICIPANTS.search(body)
        if shared:
            body = body[:shared.start()]
            for raw in shared.group(1).split(","):
                match = _PARTICIPANT.match(raw)
                if match and match.group("name").strip():
                    participants.append(FactParticipantOut(
                        match.group("name").strip(),
                        (match.group("role") or match.group("as_role") or "").strip() or None))
        recur = "yearly" if "!yearly" in body else None
        body = body.replace("!yearly", "")
        m = _DATE.search(body)
        date, time_ = normalize_event(*(m.groups() if m else (None, None)))
        return FactOut(subject, _DATE.sub("", body).strip(), category,
                       date, is_loop=is_loop, event_time=time_,
                       recurrence=recur if date else None, participants=participants)
