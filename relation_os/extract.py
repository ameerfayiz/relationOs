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
     [@yyyy-mm-dd[ hh:mm]] [!yearly]          date/time + recurrence (!daily,
                                              !weekdays, !weekly, !fortnightly,
                                              !monthly, !yearly)
     [" | with: Name (role), Other Name"]     shared-event participants
  "loop: <text> [@yyyy-mm-dd[ hh:mm]]"     -> open loop
  "met|call|msg: [<text>] [@yyyy-mm-dd]"   -> the note-taker met/called/messaged
                                              the subject (an interaction fact)
  "done: <text> [@yyyy-mm-dd]"             -> a fact reporting something finished
                                              (may tick off an open loop)
  "edge: <name> <relation> <name>"         -> typed relationship ('user' = self)
  "contact: <channel> <value>"             -> subject's contact channel
  "gift: <item> [@yyyy-mm-dd]"             -> gift given to subject
A real LLM replaces this grammar with free-form speech.
"""
from __future__ import annotations

import datetime as _dt
import json
import re
from dataclasses import asdict, dataclass, field
from collections.abc import Container
from typing import NamedTuple

# Extractors may emit these; 'self' is reserved. 'event' = a gathering as a
# node (attendees are edges); 'group' = a named circle ("the gym crew") — only
# when the note NAMES one, never derived; 'thing' = anything else the
# note-taker will name again: an object, a document, a book, a project, an
# idea, a skill ("the car", "passport", "Deep Work"). One kind, not five: every
# extra kind is a decision a model can get wrong, and kinds never cross-match
# in ER — book vs idea is a fact ABOUT a thing, not its identity.
# KIND_ORDER is the order a name is looked up across kinds when the kind is
# unknown (a role phrase's base, an explicit alias): people first.
KIND_ORDER = ("person", "org", "place", "group", "event", "thing")
KINDS = set(KIND_ORDER)
# What a kind is called where people read it; None needs no word (a person's
# name says so, and "you" is you).
KIND_WORDS = {"org": "organisation", "place": "place", "group": "circle",
              "event": "event", "thing": "thing"}

EDGE_ATTRS = {"role", "since", "date"}      # whitelisted edge attribute keys
CHANNELS = {"phone", "email", "handle"}     # contact channels; else 'other'


@dataclass
class EntityOut:
    mention: str
    kind: str = "person"
    # The note EXPLICITLY introduces this as a new acquaintance distinct from
    # anyone already known ("met ANOTHER Sahal", "a guy named Sahal"). Identity
    # is otherwise undecidable from text when a same-name entity exists — this
    # is the one reliable signal, so the resolver must not silently bind it.
    is_new: bool = False


@dataclass
class FactOut:
    person: str
    text: str
    category: str
    event_date: str | None = None
    is_loop: bool = False
    event_time: str | None = None
    recurrence: str | None = None       # one of RECURRENCES, or None (one-shot)
    # Other graph entities that took part in this same claim/event.  The
    # primary `person` remains for back-compatibility and is also persisted as
    # a participant by Engine.ingest.
    participants: list["FactParticipantOut"] = field(default_factory=list)
    # Relationship asserted by a shared fact ("married on …" -> spouse).  It
    # lets the engine resolve an omitted participant through a known graph
    # relationship, asking the user whenever that reference is ambiguous.
    relation: str | None = None
    # The note-taker personally interacted with this fact's people
    # (INTERACTIONS: met/call/message/video/email) — never set for hearsay.
    # normalize_extraction (B13) owns its vocabulary and its date.
    interaction: str | None = None
    # The fact reports something pending as now finished ("Arun returned my
    # tripod", "paid the rent"). Never stored: it only lets the save receipt
    # offer to tick off a matching open loop (Engine.loops_done_by) — the user
    # taps, nothing closes by itself. normalize_extraction (B17) owns it.
    done: bool = False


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

    def asserts(self) -> bool:
        """Does it say anything the graph would store? (Entities alone do
        not: a name with nothing about it writes no row.)"""
        return bool(self.facts or self.edges or self.gifts or self.contacts
                    or self.aliases)

    def to_json(self) -> str:
        """The extraction as stored with a parked note (`pending_reference.
        extraction`): what the model said, kept so answering "which X?" needs
        no second model call and keeps the note's own date anchors."""
        return json.dumps(asdict(self), ensure_ascii=False, sort_keys=True)

    @classmethod
    def from_json(cls, text: str) -> "Extraction":
        """`to_json`'s inverse. Unknown keys are ignored (a row written by a
        newer release); a missing one takes its default."""
        d = json.loads(text)

        def build(kind, row):
            names = kind.__dataclass_fields__
            return kind(**{k: v for k, v in row.items() if k in names})

        facts = []
        for f in d.get("facts", []):
            fact = build(FactOut, f)
            fact.participants = [build(FactParticipantOut, p)
                                 for p in f.get("participants", [])]
            facts.append(fact)
        return cls(
            entities=[build(EntityOut, e) for e in d.get("entities", [])],
            aliases={k: list(v) for k, v in d.get("aliases", {}).items()},
            facts=facts,
            edges=[build(EdgeOut, e) for e in d.get("edges", [])],
            contacts=[build(ContactOut, c) for c in d.get("contacts", [])],
            gifts=[build(GiftOut, g) for g in d.get("gifts", [])])


class ExtractionError(RuntimeError):
    """An extractor could not produce an Extraction from the model's output.

    The one honest failure of the LLM extraction contract: the model returned
    text that is not the agreed JSON — almost always a response truncated at the
    token cap when a note names enough entities to overrun it. RuleExtractor is
    deterministic and never raises this; LLMExtractor raises it (instead of
    leaking a json.JSONDecodeError) so the write path can surface a
    user-actionable message rather than a 500. The message is itself the
    user-facing sentence. Callers do NOT fall back to the grammar parser: a
    free-form transcript is not grammar, so a silent RuleExtractor pass would
    store a wrong or empty extraction — worse than asking the user to retry.
    """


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
               "mama", "papa", "appa", "amma", "parent_of",
               # what code-switching users call their parents (never a
               # word that is also a common given name)
               "achan", "achchan", "ammi", "abbu", "abba", "pappa", "maa"},
    "child": {"son", "daughter", "child_of", "kid", "kid_of", "son_of", "daughter_of"},
    "spouse": {"wife", "husband", "married_to", "partner", "spouse_of",
               "boyfriend", "girlfriend", "fiance", "fiancee"},
    "sibling": {"brother", "sister", "sibling_of", "bro", "sis",
                "chettan", "chechi", "bhaiya", "didi", "akka", "thambi"},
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
    "located_in": {"based_in", "lives_in", "located", "located_at",
                   "situated_in", "situated_at", "based_at", "based_out_of",
                   "headquartered_in", "lives_at", "resides_in", "stays_in"},
    # Where someone is FROM is not where they are: as one relation, "lives in
    # Bangalore" retired "from Kochi" (and asked which Arjun was meant).
    "hometown": {"home_town", "from", "comes_from", "hails_from", "native_of",
                 "native_place", "native", "grew_up_in", "originally_from"},
    # Business / professional relations. reports_to is functional (one line
    # manager); the rest are multi-valued (a person has many clients, backers, …).
    "reports_to": {"reports_to", "reporting_to", "reports", "manager", "boss",
                   "supervisor", "line_manager"},
    "manages": {"manages", "manager_of", "supervises", "manages_team",
                "leads_team", "account_manager", "account_manager_of"},
    "client_of": {"client_of", "client", "customer", "customer_of", "buys_from"},
    "vendor_of": {"vendor_of", "vendor", "supplier", "supplier_of", "sells_to",
                  "provider_to"},
    "invested_in": {"invested_in", "investor", "investor_in", "invests_in",
                    "backer", "backer_of", "funded", "funds"},
    "advises": {"advises", "advisor", "adviser", "advisor_of", "advisor_to",
                "mentor", "mentor_of", "consultant_for"},
    # Things (kind 'thing'). "A owns B": B is A's car, laptop, flat; "A
    # recommended B": a book, a film, a doctor; "A created B": an author, a
    # maker, a builder. part_of is member_of above ("the visa is part of the
    # Dubai trip").
    # Never "has": "Arjun has a daughter" is kinship, and owns types its far
    # end a thing (B16).
    "owns": {"owns", "owner", "owner_of", "possesses", "bought", "purchased"},
    "recommended": {"recommends", "recommended", "suggested", "suggests",
                    "recommender", "recommender_of"},
    "created": {"created", "creator", "creator_of", "author", "author_of",
                "wrote", "writer", "writer_of", "made", "maker", "maker_of",
                "built", "builder", "directed", "director", "director_of"},
}
_REL_LOOKUP = {syn: canon for canon, syns in RELATIONS.items() for syn in syns}
_REL_LOOKUP.update({canon: canon for canon in RELATIONS})

# One-value-at-a-time relations: a person has ONE employer, spouse, home city,
# line manager. Two active edges of the same slot are a contradiction, never a
# second truth — the corrector retracts the old one on a correction, and ingest
# supersedes it on a plain note (after the identity question is settled: a
# conflicting value is also the strongest same-name-different-person signal the
# text can carry). Lives here with RELATIONS because functional-ness is a
# property of the vocabulary; correct.py re-exports it for its callers.
FUNCTIONAL_RELATIONS = {"works_at", "spouse", "located_in", "hometown", "leads",
                        "reports_to"}

# One-value relations whose values NEST: a place lies inside a bigger place, so
# "in Trivandrum" after "in Technopark" (Technopark located_in Trivandrum) is
# the same answer at a coarser grain — not a move, not a namesake. The engine
# reads containment from the graph's own located_in chain (`Engine._contradicts`).
NESTED_RELATIONS = {"located_in", "hometown"}

# The far end of a relation that never ends in a person ("A works_at B": B is
# an org; "A owns B": B is a thing — a car, or a bakery the note DECLARES an
# org, since a declared kind always wins). B16 types an undeclared name by it;
# the person-to-person relations, and the ambiguous ones (member_of: a circle
# or a club; recommended: a book or a doctor), are absent — no kind is better
# than a guessed one.
RELATION_OBJECT_KINDS = {"works_at": "org", "studied_at": "org", "leads": "org",
                         "located_in": "place", "hometown": "place", "owns": "thing",
                         "created": "thing"}

# Possessive role phrases ("Disha's dad", "Zoho's employee") → graph relation.
# Every canon + synonym is a valid role word; keeps role-ref in lockstep with
# RELATIONS so "dad" cannot silently fall through like a literal person name.
ROLE_RELATION = dict(_REL_LOOKUP)

# How to walk an active edge when resolving "base's <role>":
#   subject  — the role-holder is entity_a  ("Zoho's employee" via works_at)
#   object   — the role-holder is entity_b  ("Disha's workplace" via works_at)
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
    "works_at": "subject",       # default: "org's employee" → entity_a
    "studied_at": "subject",
    "member_of": "subject",
    "leads": "subject",
    "located_in": "object",      # "Kochi's resident" rare; "person's city" → place
    "hometown": "object",        # "Arjun's hometown" → the place
    # Business relations. "X's <role>" walks to the role-holder:
    "reports_to": "object",      # "X's manager/boss" → the person X reports to (entity_b)
    "manages": "subject",        # "X's account manager" → the person who manages X (entity_a)
    "client_of": "subject",      # "X's client" → entity_a of "client client_of X"
    "vendor_of": "subject",      # "X's vendor/supplier" → entity_a
    "invested_in": "subject",    # "X's investor" → entity_a
    "advises": "subject",        # "X's advisor" → entity_a
    "owns": "subject",           # "the flat's owner" → entity_a of "owner owns flat"
    "recommended": "subject",    # "the book's recommender" → entity_a
    "created": "subject",        # "Deep Work's author" → entity_a
}

# What each end of a directed relation is to the other, for a chain or a map
# read from one side: (the object to the subject, the subject to the object).
# "Arjun works_at Zoho": from Arjun, Zoho is his workplace; from Zoho, he works
# there. The symmetric relations (ROLE_WALK "either") read the same both ways.
RELATION_ENDS = {
    "parent": ("child", "parent"), "child": ("parent", "child"),
    "works_at": ("workplace", "works there"),
    "studied_at": ("place of study", "studied there"),
    "member_of": ("circle", "member"), "leads": ("led by them", "leads it"),
    "located_in": ("location", "located there"),
    "hometown": ("hometown", "from there"),
    "reports_to": ("manager", "reports to them"),
    "manages": ("managed by them", "manager"),
    "client_of": ("supplier", "client"), "vendor_of": ("customer", "supplier"),
    "invested_in": ("investment", "investor"), "advises": ("advisee", "advisor"),
    "owns": ("theirs", "owner"), "recommended": ("recommended by them", "recommended it"),
    "created": ("made by them", "made it"),
}


def relation_label(relation: str, forward: bool) -> str:
    """What the far end of an edge is to the near one; `forward` = the near end
    is the edge's subject. A relation outside the vocabulary reads as stored."""
    ends = RELATION_ENDS.get(relation)
    return ends[0 if forward else 1] if ends else relation.replace("_", " ")


# Role words that flip the default org/place walk (object vs subject).
_ROLE_WALK_OVERRIDE = {
    "employer": "object", "company": "object", "workplace": "object",
    "school": "object", "college": "object",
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


# ---- descriptions: what someone or something is TO somebody, not a name ----
# "my wife", "my company", "my doctor", "Arjun's bike": such words are a
# REFERENCE, so an entity known only by them is a placeholder waiting for a
# name — never someone called "wife", or a company called "company". Two kinds:
#
# * a ROLE the vocabulary ties to one relation, so the graph itself says who is
#   meant. SOLE = the relation holds one value (my wife, my boss, my company);
#   KIN = several may share it and the word's sense tells them apart (Dad is not
#   Mom, my school is not my college).
# * any other noun ("my doctor", "my bike"): nothing but the words themselves.
SOLE_ROLES = frozenset({"spouse", "reports_to", "works_at", "hometown"})
KIN_ROLES = frozenset({"parent", "child", "sibling", "studied_at"})
DEFINITE_ROLES = SOLE_ROLES | KIN_ROLES
_ROLE_SENSE = {w: sense for sense, said in {
    "he": "father dad daddy papa appa achan achchan abbu abba pappa "
          "son son_of brother bro chettan bhaiya thambi",
    "she": "mother mom mum mommy mummy mama amma ammi maa "
           "daughter daughter_of sister sis chechi didi akka",
    "school": "school", "college": "college",
}.items() for w in said.split()}
_MY = r"(?:my|our|mera|meri|mere|ente)"
_OWN = re.compile(rf"^\s*(?P<mine>{_MY}\s+|(?:the\s+)?user['\u2019]s\s+)?"
                  r"(?P<noun>[^'\u2019]+?)\s*$", re.I)


def own_role(mention: str) -> str | None:
    """The role word of a mention that denotes one of the note-taker's own by a
    definite role — "wife", "my wife", "user's wife" -> "wife", "my company" ->
    "company" — or None (a name, someone else's role phrase, "my friend"). A
    person's role needs no "my" (nobody calls someone else's father "Dad"); a
    bare "company" is any company."""
    m = _OWN.match(mention or "")
    word = m.group("noun") if m else ""
    rel = role_relation(word)
    if rel not in DEFINITE_ROLES:
        return None
    if rel in RELATION_OBJECT_KINDS and not (
            m.group("mine") and role_walk(word, rel) == "object"):
        return None                      # "my employee" is not where I work
    return word


def own_noun(mention: str) -> str | None:
    """What a mention says the note-taker's own is: "my doctor" -> "doctor"."""
    m = _OWN.match(mention or "")
    return m.group("noun") if m and m.group("mine") else None


def own_kind(role: str) -> str:
    """The kind of entity one of `own_role`'s words denotes."""
    return RELATION_OBJECT_KINDS.get(role_relation(role) or "", "person")


def own_spelling(noun: str, kind: str) -> str:
    """The one spelling a description of the note-taker's own is kept under. The
    "my" stays, so the name itself says it is no name and a bare "the doctor"
    never matches it; a person's role ("wife", "Dad") and a thing ("car") go by
    the plain word, as people write them and the extraction prompt asks."""
    return noun if kind == "thing" or own_role(noun) else f"my {noun}"


def is_description(name: str) -> bool:
    """A name that only says what this is to somebody — "Arjun's daughter",
    "wife", "my doctor", a lone "company" — until a real one is told. (A thing's
    plain "bike" cannot say so itself: the note that names it does.)"""
    return (is_role_phrase(name) or own_noun(name) is not None
            or own_role(name) is not None or own_role(f"my {name}") is not None)


def said_mine(name: str, transcript: str) -> bool:
    """The note says `name` of the note-taker's own ("my bike"), whether or not
    the mention kept the "my"."""
    return own_noun(name) is not None or re.search(
        rf"\b{_MY}\s+{_WHICH}{re.escape(name)}{_ROLE_END}",
        " ".join((transcript or "").split()), re.I) is not None


def is_plain_word(name: str) -> bool:
    """Written as a common noun ("bike"), not a name ("Bruno")."""
    return name[:1] == name[:1].lower()


def names_many(noun: str) -> bool:
    """A role many people hold at once ("my friend", "my client"): it never
    becomes a name one of them answers to."""
    rel = role_relation(noun)
    return (rel is not None and own_role(f"my {noun}") is None
            and role_walk(noun, rel) != "object")


def role_sense(word: str) -> str | None:
    """Which of a KIN relation's values a role word means ("dad" and "father"
    are one, "mom" another); None = the word does not say ("sibling")."""
    word = own_role(word) or word
    return _ROLE_SENSE.get(re.sub(r"[^a-z]+", "_", word.strip().lower()).strip("_"))


def own_roles_said(text: str) -> list[str]:
    """The definite roles `text` says of the note-taker's own ("my wife's
    birthday" -> ["my wife"]), in order."""
    return [f"my {m.group('role')}" for m in _MY_ROLE.finditer(text or "")]


# "<base>'s <role>" possessive reference ("Disha's dad", "Arjun's daughter").
# The single source shared by the extractor boundary and the engine's role
# machinery: normalize_extraction demotes such a mention from entities
# (invariant 10 — a role phrase is a REFERENCE, never a node), and the engine
# imports this same regex to resolve the holder. Kept in lockstep with
# ROLE_RELATION so "dad" cannot fall through as a literal person name.
ROLE_REF = re.compile(r"^\s*(?P<base>.+?)['’]s\s+(?P<role>.+?)\s*$", re.I)


def is_role_phrase(mention: str) -> bool:
    """True for a possessive role reference whose role maps to a known relation
    ("Disha's father", "Zoho's employee") — a mention that describes an entity
    by its relationship instead of naming it. Pure; the predicate the demotion
    (extract) and the resolver (engine) share."""
    m = ROLE_REF.match(mention or "")
    return bool(m) and role_relation(m.group("role")) is not None


_ROLE_WORDS = "|".join(sorted(
    (w.replace("_", r"[\s_]") for w in ROLE_RELATION
     if own_role(f"my {w}") and not w.endswith(("_of", "_to"))),
    key=len, reverse=True))
_MY_ROLE = re.compile(rf"\b{_MY}\s+(?P<role>{_ROLE_WORDS})\b", re.I)

# Fact categories: the schema CHECKs this set, restore validates against it.
CATEGORIES = {"fam", "wrk", "hea", "int", "pre", "evt"}

# How the note-taker touched a person (fact.interaction). The vocabulary's ONE
# home: the extraction boundary (B13) and restore validate against it; the
# schema carries no CHECK, so it can grow without a table rebuild.
INTERACTIONS = ("met", "call", "message", "video", "email")
# How a fact repeats (fact.recurrence): the vocabulary's ONE home — the
# extraction boundary (B18), ingest and restore validate against it, and the
# occurrence arithmetic below reads it. No CHECK: it can grow without a
# rebuild. `event_date` is the series' anchor (its first occurrence).
RECURRENCES = ("daily", "weekdays", "weekly", "fortnightly", "monthly", "yearly")
_RECURRENCE_SPELLINGS = {"biweekly": "fortnightly", "annually": "yearly",
                         "annual": "yearly", "weekday": "weekdays",
                         "day": "daily", "week": "weekly", "month": "monthly",
                         "year": "yearly"}


def normalize_recurrence(value) -> str | None:
    """A model's or a dump's recurrence -> one of RECURRENCES, or None. Case
    and the obvious spellings fold ("Biweekly", "annually"); anything else
    repeats nothing — never a guessed period."""
    if not isinstance(value, str):
        return None
    word = value.strip().lower()
    word = _RECURRENCE_SPELLINGS.get(word, word)
    return word if word in RECURRENCES else None


# Grammar heads -> interaction; INTERACTION_TEXT = the fact text a bare
# interaction stands for (a grammar head with no body, a one-tap touch).
_INTERACTION_HEADS = {"met": "met", "call": "call", "msg": "message"}
INTERACTION_TEXT = {"met": "met", "call": "called", "message": "messaged",
                     "video": "video called", "email": "emailed"}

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


def name_fact(name: str) -> str:
    """The fact text that states a name — the extraction prompt's own wording
    ("my name is Ameer" -> "name is Ameer"). A name and the fact stating it are
    one claim: a correction that retires either retires both."""
    return f"name is {name}"


def is_self_mention(mention: str) -> bool:
    return mention.strip().strip(".,'\"").lower() in _SELF


# Third-person pronouns stand in for a person the note does NOT name — "she
# works at Voicestack", "call him". They are REFERENCES (like "Disha's father"),
# never names: resolved against who was recently talked about, and never allowed
# to mint an entity literally called "she". Possessives ("his", "their") are
# excluded — they head a role phrase ("her father") the LLM renders as an edge,
# not a bare person mention. "we"/"us"/"our" are first-person and belong to
# _SELF, never here.
_PRONOUNS = {"he", "him", "she", "her", "they", "them"}


def is_pronoun_mention(mention: str) -> bool:
    """A bare third-person pronoun standing in for an unnamed person."""
    return mention.strip().strip(".,'\"").lower() in _PRONOUNS

# Grammar/model date token: ISO date, optionally followed by a time.
_DATE = re.compile(r"@(\d{4}-\d{2}-\d{2})(?:[ T](\d{1,2}:\d{2}))?")
_PARTICIPANTS = re.compile(r"\s*\|\s*with:\s*(.+)$", re.I)
_PARTICIPANT = re.compile(
    r"^\s*(?P<name>[^()]+?)(?:\s*\((?P<role>[^()]+)\)|\s+as\s+(?P<as_role>.+))?\s*$",
    re.I)

_ISO_DATE = re.compile(r"(\d{4})-(\d{1,2})-(\d{1,2})")
# A month with no day ("2027-03" for "shaadi March mein hai"): the extraction
# prompt's own rule is "for a month with no day, use day 15" — applied here
# when a model answers in the month-only shape instead (live, Gemini did, and
# the whole date was lost).
_MONTH_ONLY = re.compile(r"\s*(\d{4})-(\d{1,2})\s*")
MONTH_DAY = 15
# Anchor on non-digit/non-colon rather than \b: in "T16:00:00" a leading "T" is
# a word char, so \b would skip "16" and match the "00:00" seconds pair instead.
_TIME_24H = re.compile(r"(?<![\d:])(\d{1,2}):(\d{2})(?::\d{2})?(?!\d)")
_TIME_12H = re.compile(r"(?<!\d)(\d{1,2})(?::(\d{2}))?\s*([ap])\.?m\.?", re.I)


def normalize_event(date_raw, time_raw=None, undated_time: bool = False,
                    ) -> tuple[str | None, str | None]:
    """Coerce extractor output to (yyyy-mm-dd | None, HH:MM | None).

    The guard at the extraction boundary: model output is untrusted, and
    `event_date` feeds a scorer that parses it strictly. Anything that is not
    a real calendar date is dropped to None rather than persisted — facts are
    append-only (invariant 1), so one bad row would poison briefings forever.
    A time embedded in the date field ("2026-07-06 16:00") is recovered, not
    discarded. A time without a date names no moment and is dropped — unless
    `undated_time` (an extractor's raw read: "meds daily at 9" names no day,
    and the boundary's B18 gives the routine one). A month with no day
    ("2027-03") is its 15th — the prompt's rule, kept when the shape is not.
    """
    date_s = date_raw if isinstance(date_raw, str) else ""
    time_s = time_raw if isinstance(time_raw, str) else ""

    date_out = None
    mo_only = _MONTH_ONLY.fullmatch(date_s)
    if mo_only:
        date_s = f"{mo_only.group(1)}-{mo_only.group(2)}-{MONTH_DAY}"
    m = _ISO_DATE.search(date_s)
    if m:
        y, mo, d = (int(g) for g in m.groups())
        try:                                    # reject 2026-02-31 and friends
            date_out = _dt.date(y, mo, d).isoformat()
        except ValueError:
            date_out = None

    # A time may ride along in the date field; the explicit field wins.
    time_out = _parse_time(time_s) or _parse_time(date_s[m.end():] if m else "")
    return date_out, (time_out if date_out or undated_time else None)


_WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday",
             "Saturday", "Sunday"]


def date_anchors(note_ts: float, tz=None) -> str:
    """Pre-computed calendar for the extraction prompt.

    LLMs cannot reliably do day-of-week arithmetic: asked for "last Monday" on
    a Tuesday, a model will happily return the previous Tuesday. So we never ask
    it to compute a date — we compute every anchor here and let the model do the
    one thing it is good at, mapping a phrase onto a listed value.

    "last <weekday>" = the most recent <weekday> strictly before the note date.
    "this <weekday>" / "next <weekday>" = the current Mon–Sun week's occurrence
    vs the following week's — two distinct listed values, so a speaker's own
    disambiguation ("next Friday, not this week") has an anchor to land on
    (see _relative_day_map, the single home of this arithmetic).

    `tz` (a tzinfo, or None for server-local) decides which calendar day the note
    timestamp falls on — a user 10 hours offset must get their own "today", not
    the server's, or a wrong `event_date` is written into an append-only graph.
    None reproduces the previous server-local behavior exactly.
    """
    today = _dt.datetime.fromtimestamp(note_ts, tz).date()
    iso = _dt.date.isoformat
    m = _relative_day_map(today)
    lines = [f"today={iso(today)} ({_WEEKDAYS[today.weekday()]})",
             f"yesterday={iso(m['yesterday'])}, tomorrow={iso(m['tomorrow'])}",
             f"day before yesterday={iso(m['day before yesterday'])}, "
             f"day after tomorrow={iso(m['day after tomorrow'])}"]
    for name in _WEEKDAYS:
        nm = name.lower()
        lines.append(f"last {name}={iso(m[f'last {nm}'])}, "
                     f"this {name}={iso(m[f'this {nm}'])}, "
                     f"next {name}={iso(m[f'next {nm}'])}")
    lines.append(f"last week={iso(m['last week'])}, "
                 f"next week={iso(m['next week'])}")
    # Months (invariant 11 for years): "in March" said in December is next
    # year's March when it is a plan and this year's when it is a memory. The
    # tense is the model's to read; the year is never its to compute — both
    # readings are listed and the user's own words select, as with weekdays.
    mo = [f"{_MONTH_FULL[i]}={recent:%Y-%m}|{upcoming:%Y-%m}"
          for i, (recent, upcoming) in enumerate(_month_occurrences(today))]
    lines.append(f"last month={_month_window(today, -1).start[:7]}, "
                 f"this month={today:%Y-%m}, "
                 f"next month={_month_window(today, 1).start[:7]}")
    lines.append("months (past|upcoming): " + ", ".join(mo))
    # The clock twin (invariant 11 for times): "in 2 hours" is copied, never
    # added — a listed time that crosses midnight carries its date.
    now = _dt.datetime.fromtimestamp(note_ts, tz)
    times = [f"now={now:%H:%M}"]
    for phrase, (d, t) in _relative_time_map(note_ts, tz).items():
        if phrase in _TIME_LADDER_SHOWN:
            times.append(f"{phrase}={t}" if d == iso(today) else f"{phrase}={d} {t}")
    lines.append("times: " + ", ".join(times))
    return "\n".join(lines)


# Relative TIME phrases -> minutes from the note's instant: the clock twin of
# _relative_day_map, shared by the prompt (date_anchors) and B5's licensing so
# a time the model copied from the prompt is the time licensing expects.
_TIME_LADDER = (("in 30 minutes", 30), ("in half an hour", 30),
                ("in an hour", 60), ("in 1 hour", 60), ("in 2 hours", 120),
                ("in 3 hours", 180))
_TIME_LADDER_SHOWN = {"in 30 minutes", "in 1 hour", "in 2 hours", "in 3 hours",
                      "tonight"}
TONIGHT = "20:00"


def _relative_time_map(note_ts: float, tz=None) -> dict[str, tuple[str, str]]:
    """phrase -> (ISO date, HH:MM) in the tenant's calendar. Elapsed minutes are
    added to the instant, not to the wall clock, so a DST change in between
    cannot shift the answer by an hour."""
    out = {}
    for phrase, minutes in _TIME_LADDER:
        t = _dt.datetime.fromtimestamp(note_ts + minutes * 60, tz)
        out[phrase] = (t.date().isoformat(), f"{t:%H:%M}")
    out["tonight"] = (_dt.datetime.fromtimestamp(note_ts, tz).date().isoformat(),
                      TONIGHT)
    return out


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


# Explicit novelty markers the grammar understands: "person: another Sahal"
# introduces a NEW Sahal, distinct from any existing one. The prefix is
# stripped — "another" is never part of the name, so it must never become an
# alias or a canonical_name. Deterministic mirror of the LLM's `new` field.
_NEW_PREFIX = re.compile(r"^(?:another|a\s+different|different)\s+", re.I)


_REPEAT_MARK = re.compile(r"!(%s)\b" % "|".join(RECURRENCES))


class RuleExtractor:
    def extract(self, transcript: str, note_ts: float, tz=None) -> Extraction:
        # Grammar mode does no date-anchor arithmetic, so tz is accepted (uniform
        # contract) but unused.
        out = Extraction()
        subject: str | None = None
        for clause in [c.strip() for c in transcript.split(";") if c.strip()]:
            head, _, body = clause.partition(":")
            head, body = head.strip().lower(), body.strip()
            if head in KINDS:
                is_new = bool(_NEW_PREFIX.match(body))
                body = _NEW_PREFIX.sub("", body).strip() or body
                subject = body
                if body not in [e.mention for e in out.entities]:
                    out.entities.append(EntityOut(body, head, is_new=is_new))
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
            elif head == "done" and subject:
                f = self._fact(subject, body, "evt")
                f.done = True
                out.facts.append(f)
            elif head in _INTERACTION_HEADS and subject:
                kind = _INTERACTION_HEADS[head]
                f = self._fact(subject, body, "evt")
                f.text = f.text or INTERACTION_TEXT[kind]
                f.interaction = kind
                out.facts.append(f)
            elif head in CATEGORIES and subject:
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
        marker = _REPEAT_MARK.search(body)
        recur = normalize_recurrence(marker.group(1)) if marker else None
        body = _REPEAT_MARK.sub("", body)
        m = _DATE.search(body)
        date, time_ = normalize_event(*(m.groups() if m else (None, None)))
        return FactOut(subject, _DATE.sub("", body).strip(), category,
                       date, is_loop=is_loop, event_time=time_,
                       recurrence=recur, participants=participants)


# ============================ extraction boundary ============================
# The single hygiene funnel between an extractor's typed output and the graph
# (invariant-11 style: model output never reaches append-only storage
# unfiltered). Reached by EVERY extractor and EVERY write path through
# Engine._extract, so the guards below are enforced once, not scattered per path.


def _strip_new_prefix(s: str) -> str:
    """Drop a leading "another"/"a different" novelty marker from a NAME or a
    fact text so it never persists verbatim (B11). Anchored — mid-string
    "another" ("got another award") is left untouched. Idempotent."""
    if not s:
        return s
    return _NEW_PREFIX.sub("", s).strip() or s


# ---- B5 date licensing: the read-side twin of invariant 11 ----
# An `event_date` the transcript gives NO evidence for is an invented commitment
# — permanent, and it pollutes date-scored briefings in an append-only graph.
# We drop only FUTURE dates (a phantom past date is inert; a phantom future date
# proactively surfaces) that the transcript licenses no phrase for. A date IS
# licensed by an explicit calendar form, a fuzzy relative span, or a crisp
# relative phrase whose resolved value (from the SAME calendar the extraction
# prompt ships) matches it. A dangling "next" resolves to nothing and licenses
# nothing — which is the whole bug.
_EXPLICIT_DATE = re.compile(
    r"\b\d{4}-\d{1,2}-\d{1,2}\b"                        # ISO 2026-07-20
    r"|\b\d{1,2}[/-]\d{1,2}(?:[/-]\d{2,4})?\b")         # 20/7, 20-07-2026
_MONTH_NAMES = (r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
                r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|"
                r"nov(?:ember)?|dec(?:ember)?")
_ORD = r"\d{1,2}(?:st|nd|rd|th)?"
_MONTH_DATE = re.compile(               # "august 3" / "aug 3rd" / "3 aug" / "3rd of august"
    r"\b(?:%(m)s)\.?\s+%(d)s\b|\b%(d)s\s+(?:of\s+)?(?:%(m)s)\b"
    % {"m": _MONTH_NAMES, "d": _ORD}, re.I)
# A month word licenses future dates IN THAT MONTH — "in March", "mid-March",
# "by June", and just as much "shaadi March mein hai" (a postposition) or a
# lowercase voice transcript. Evidence is per month rather than per phrase
# shape: a preposition list is one language's grammar, and the harm B5 guards
# against (a date the model invented) cannot hide behind a month the user
# named, since the date must fall in it. "may"/"march" as verbs license only
# May/March dates, which the model has no reason to invent from a verb.
_MONTH_WORDS = tuple(re.compile(r"\b(?:%s)\b" % alt, re.I)
                     for alt in _MONTH_NAMES.split("|"))     # January first
_MONTH_FULL = ["January", "February", "March", "April", "May", "June", "July",
               "August", "September", "October", "November", "December"]


def _month_occurrences(today: _dt.date) -> list[tuple[_dt.date, _dt.date]]:
    """For each month (January first): (its most recent start, its upcoming
    start) relative to `today` — the year a month name means as a memory and
    as a plan. The current month is both: "in December" said in December is
    this one either way. The one home of month-name arithmetic."""
    out = []
    for m in range(1, 13):
        recent = _dt.date(today.year - (m > today.month), m, 1)
        upcoming = _dt.date(today.year + (m < today.month), m, 1)
        out.append((recent, upcoming))
    return out


# A bare day of the month — "on the 25th", "by the 1st", "3rd" — names its
# next occurrence. The ordinal suffix is required: a bare number ("3 more
# months", "45000") is a count, not a day. Like a verb "may", a stray ordinal
# ("4th floor") licenses only a date ON that day, which a model has no reason
# to invent from it.
_DAY_OF_MONTH = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)\b", re.I)


def _next_day_of_month(today: _dt.date, day: int) -> _dt.date | None:
    """The first date on or after `today` whose day of the month is `day`
    (a month without it — 31 in April, 30 in February — is skipped). The one
    home of day-of-month arithmetic."""
    y, m = today.year, today.month
    for _ in range(13):
        try:
            d = _dt.date(y, m, day)
        except ValueError:
            d = None
        if d is not None and d >= today:
            return d
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return None


def _clamped(year: int, month: int, day: int) -> _dt.date:
    """(year, month, day), the day pulled back to the month's last when the
    month is shorter: rent "on the 31st" is due on 30 April and 28 February,
    a 29 February birthday on the 28th off leap years."""
    while True:
        try:
            return _dt.date(year, month, day)
        except ValueError:
            day -= 1


def _month_shift(d: _dt.date, months: int, day: int) -> _dt.date:
    m = d.month - 1 + months
    return _clamped(d.year + m // 12, m % 12 + 1, day)


_PERIOD_DAYS = {"daily": 1, "weekly": 7, "fortnightly": 14}


def occurrence_from(anchor: _dt.date, rule: str, day: _dt.date) -> _dt.date | None:
    """The first occurrence of a series on or after `day` — THE recurrence
    arithmetic, with occurrence_before/occurrences/nearest_occurrence built on
    it (scoring, date windows, reminders, the digest and done-this-time all
    read a series through these, never their own date math). A series starts
    at its anchor; a yearly one (a birthday stored with its birth year) occurs
    in every year. A rule outside RECURRENCES is a one-shot: the anchor, if
    not before `day`."""
    if rule != "yearly":
        day = max(day, anchor)
    if rule in _PERIOD_DAYS:
        p = _PERIOD_DAYS[rule]
        return anchor + _dt.timedelta(days=-(-(day - anchor).days // p) * p)
    if rule == "weekdays":
        while day.weekday() > 4:
            day += _dt.timedelta(days=1)
        return day
    if rule == "monthly":
        d = _clamped(day.year, day.month, anchor.day)
        return d if d >= day else _month_shift(d, 1, anchor.day)
    if rule == "yearly":
        d = _clamped(day.year, anchor.month, anchor.day)
        return d if d >= day else _clamped(day.year + 1, anchor.month, anchor.day)
    return anchor if anchor >= day else None


def occurrence_before(anchor: _dt.date, rule: str, day: _dt.date) -> _dt.date | None:
    """The last occurrence on or before `day` (None before the series began)."""
    if rule != "yearly" and day < anchor:
        return None
    if rule in _PERIOD_DAYS:
        p = _PERIOD_DAYS[rule]
        return anchor + _dt.timedelta(days=(day - anchor).days // p * p)
    if rule == "weekdays":
        while day.weekday() > 4:
            day -= _dt.timedelta(days=1)
        return day if day >= anchor else None
    if rule == "monthly":
        d = _clamped(day.year, day.month, anchor.day)
        d = d if d <= day else _month_shift(d, -1, anchor.day)
        return d if d >= anchor else None
    if rule == "yearly":
        d = _clamped(day.year, anchor.month, anchor.day)
        return d if d <= day else _clamped(day.year - 1, anchor.month, anchor.day)
    return anchor if anchor <= day else None


def occurrences(anchor: _dt.date, rule: str, lo: _dt.date, hi: _dt.date,
                limit: int = 400) -> list[_dt.date]:
    """Every occurrence in [lo, hi], soonest first, at most `limit`."""
    out, d = [], occurrence_from(anchor, rule, lo)
    while d is not None and d <= hi and len(out) < limit:
        out.append(d)
        if rule not in RECURRENCES:
            break
        d = occurrence_from(anchor, rule, d + _dt.timedelta(days=1))
    return out


def nearest_occurrence(anchor: _dt.date, rule: str, day: _dt.date) -> _dt.date:
    """The occurrence nearest `day` — the one a briefing scores (invariant 13)
    and the one a "done" settles; a tie goes to the coming one."""
    ahead = occurrence_from(anchor, rule, day)
    behind = occurrence_before(anchor, rule, day)
    if ahead is None or behind is None:
        return ahead or behind or anchor
    return behind if (day - behind) < (ahead - day) else ahead


_FUZZY_DATE = re.compile(                               # a real but imprecise span
    r"\b(?:next|last|this|coming|past|the)\s+(?:month|year|quarter|weekend|fortnight)\b"
    r"|\bin\s+(?:a|an|\d+)\s+(?:day|week|month|year)s?\b"
    r"|\b\d+\s+(?:day|week|month|year)s?\s+ago\b"
    r"|\bend\s+of\s+(?:the\s+)?(?:week|month|year)\b",
    re.I)


def _relative_day_map(today: _dt.date) -> dict[str, _dt.date]:
    """Every CRISP relative phrase -> the calendar day it names, from `today`.
    The one home of this arithmetic — date_anchors (extraction prompt),
    _relative_date_map (write-path licensing) and date_spans (read-path
    windows) all derive from it, so a phrase can never resolve to different
    days on different paths.

    "this <weekday>" and "next <weekday>" are DISTINCT days: the current
    Mon–Sun week's occurrence vs the following week's. They used to collapse
    onto one date ("this friday" = "next friday" = the upcoming Friday), so a
    user saying "next Friday (not this week, next week)" had no anchor to
    land on — the following week's Friday was not listed anywhere. English
    speakers split on what "next Friday" means; listing both readings lets
    the user's own words select, which is the only deterministic answer to a
    dialect ambiguity. "this monday" said on a Friday is the (past) Monday of
    the current week — a past event date is inert (B5 keeps past dates), and
    that IS what the phrase means. "last <weekday>" stays strictly-before-
    today: "last friday" said on a Saturday means yesterday, not eight days
    ago."""
    def shift(days: int) -> _dt.date:
        return today + _dt.timedelta(days=days)

    monday = today - _dt.timedelta(days=today.weekday())
    m = {"today": today, "tonight": today,
         "tomorrow": shift(1), "yesterday": shift(-1),
         # "parso" / "mattannaal" name these; with no listed value the model,
         # told never to do date arithmetic, rightly answered null (live)
         "day after tomorrow": shift(2), "day before yesterday": shift(-2),
         "last week": shift(-7), "next week": shift(7)}
    for i, name in enumerate(_WEEKDAYS):
        nm = name.lower()
        back = (today.weekday() - i) % 7 or 7      # strictly before today
        m[f"last {nm}"] = shift(-back)
        m[f"this {nm}"] = monday + _dt.timedelta(days=i)
        m[f"next {nm}"] = monday + _dt.timedelta(days=7 + i)
    return m


def _relative_date_map(note_ts: float, tz=None) -> dict[str, str]:
    """Every CRISP relative phrase -> its resolved ISO date: the machine-readable
    twin of date_anchors' prompt text, computed with the identical arithmetic so
    a value the model copied from the prompt matches here. Only phrases that
    resolve to ONE unambiguous day are listed — a dangling "next" never is."""
    today = _dt.datetime.fromtimestamp(note_ts, tz).date()
    return {phrase: _dt.date.isoformat(d)
            for phrase, d in _relative_day_map(today).items()}


_MONTH_ABBR = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
               "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def date_label(date_iso: str, weekday: bool = True) -> str:
    """ISO date -> a precomputed human calendar label: 'Fri 24 Jul'.

    Invariant 11 is not only about arithmetic on dates — deriving a WEEKDAY
    from yyyy-mm-dd is calendar arithmetic too, and the model gets it wrong
    (the bot called Friday 2026-07-24 "this Thursday"). So every rendered
    event date carries its weekday/day/month as literal text to copy.
    Hand-rolled names (like _WEEKDAYS), never strftime %a/%b: those follow
    the server locale, and a Kotlin port must produce byte-identical labels.
    weekday=False (yearly facts) yields '24 Jul' only — a recurring fact's
    stored year is its FIRST year, so the stored date's weekday is wrong for
    every later occurrence. Junk dates label as '' rather than raising:
    rows predating normalize_event may hold anything, and a label must never
    break a listing."""
    try:
        d = _dt.date.fromisoformat(date_iso)
    except (ValueError, TypeError):
        return ""
    md = f"{d.day} {_MONTH_ABBR[d.month - 1]}"
    return f"{_WEEKDAYS[d.weekday()][:3]} {md}" if weekday else md


def calendar_day(date_iso: str) -> dict:
    """One cell of a calendar strip, its weekday and number precomputed:
    {"date": "2026-07-24", "dow": "Fri", "num": "24"}."""
    dow, num, _ = date_label(date_iso).split(" ")
    return {"date": date_iso, "dow": dow, "num": num}


def _ordinal(n: int) -> str:
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def repeat_label(rule: str, anchor_iso: str) -> str:
    """A series' rule as text to copy — 'every Mon', 'monthly on the 1st',
    'yearly on 12 Aug' — the weekday and day computed here (invariant 11),
    from the anchor, which every occurrence of a weekly series shares. '' for
    a rule outside RECURRENCES or a junk anchor."""
    try:
        d = _dt.date.fromisoformat(anchor_iso)
    except (ValueError, TypeError):
        return ""
    day = _WEEKDAYS[d.weekday()][:3]
    return {"daily": "daily", "weekdays": "weekdays",
            "weekly": f"every {day}", "fortnightly": f"every other {day}",
            "monthly": f"monthly on the {_ordinal(d.day)}",
            "yearly": f"yearly on {date_label(anchor_iso, weekday=False)}",
            }.get(rule, "")


class DateWindow(NamedTuple):
    """An inclusive ISO date span a question addresses ("next month" ->
    2026-08-01..2026-08-31). The typed form of the read path's "when" axis:
    resolved deterministically here, consumed by Engine.facts_in_window —
    the model never sees a phrase it would have to do arithmetic on
    (invariant 11)."""
    start: str
    end: str


def _month_window(today: _dt.date, offset: int) -> DateWindow:
    y, m0 = divmod(today.year * 12 + (today.month - 1) + offset, 12)
    first = _dt.date(y, m0 + 1, 1)
    y2, m2 = divmod(y * 12 + m0 + 1, 12)
    last = _dt.date(y2, m2 + 1, 1) - _dt.timedelta(days=1)
    return DateWindow(first.isoformat(), last.isoformat())


def date_spans(today: _dt.date) -> dict[str, DateWindow]:
    """Every relative phrase -> the inclusive span it names: the read-path
    (question) twin of _relative_date_map, built on the same _relative_day_map
    arithmetic. Single-day phrases become one-day spans; week/month/year
    phrases become true calendar spans ("next week" as a WINDOW is Mon..Sun,
    while as an event-date license it stays the +7 representative day —
    different questions, same calendar). Closed class by design: a phrase
    outside it resolves to no window and the question falls through to
    content retrieval, never to a guessed date."""
    iso = _dt.date.isoformat
    spans = {phrase: DateWindow(iso(d), iso(d))
             for phrase, d in _relative_day_map(today).items()
             if phrase not in ("last week", "next week")}
    monday = today - _dt.timedelta(days=today.weekday())

    def week(off: int, first: int = 0, last: int = 6) -> DateWindow:
        return DateWindow(iso(monday + _dt.timedelta(days=off * 7 + first)),
                          iso(monday + _dt.timedelta(days=off * 7 + last)))

    spans["this week"] = week(0)
    spans["next week"] = week(1)
    spans["last week"] = week(-1)
    spans["this weekend"] = week(0, 5, 6)
    spans["next weekend"] = week(1, 5, 6)
    spans["last weekend"] = week(-1, 5, 6)
    spans["this month"] = _month_window(today, 0)
    spans["next month"] = _month_window(today, 1)
    spans["last month"] = _month_window(today, -1)
    spans["this year"] = DateWindow(f"{today.year}-01-01", f"{today.year}-12-31")
    spans["next year"] = DateWindow(f"{today.year + 1}-01-01",
                                    f"{today.year + 1}-12-31")
    spans["last year"] = DateWindow(f"{today.year - 1}-01-01",
                                    f"{today.year - 1}-12-31")
    return spans


def find_window(text: str, today: _dt.date) -> DateWindow | None:
    """The date window a question addresses, or None when it names no time.

    Deterministic phrase match over the date_spans table — the "when" resolver
    of the read path's query scope, sibling of detect_people ("who") and
    _is_graph_question ("how connected"). Several matched phrases union into
    one span ("yesterday and today"). None means the when-axis is simply
    absent; it must never guess."""
    tl = (text or "").lower()
    found = [(m.span(), w) for phrase, w in date_spans(today).items()
             for m in re.finditer(r"\b" + re.escape(phrase) + r"\b", tl)]
    # A phrase inside a longer matched one is part of it, not a second time:
    # "the day after tomorrow" names one day, not tomorrow as well.
    hits = [w for (a, b), w in found
            if not any(c <= a and b <= d and (c, d) != (a, b)
                       for (c, d), _ in found)]
    if not hits:
        return None
    return DateWindow(min(w.start for w in hits), max(w.end for w in hits))


@dataclass(frozen=True)
class ListSelector:
    """WHAT a list question selects ("all my open to-dos", "every book I
    mentioned", "how many health notes?") — the read path's third axis,
    beside WHO (entity ids) and WHEN (`DateWindow`). Retrieval ranks the few
    facts most like the question; a list question asks for a SET and its
    size, which no ranking answers. Read by the intent classifier (the one
    intent reader, invariant 9) and validated here against the vocabularies'
    homes: a category from `CATEGORIES`, an entity kind from `KINDS`, and
    `open_loops` for unfinished things. Facts are selected when a category or
    `open_loops` is given (`Engine.facts_listed`), entities of a kind when
    only the kind is (`Engine.list_entities(kind=)`)."""
    category: str | None = None
    kind: str | None = None
    open_loops: bool = False

    @staticmethod
    def parse(obj) -> "ListSelector | None":
        """A model's (or a stored scope's) selector dict -> ListSelector, or
        None when it selects nothing. An unknown value is dropped, never
        guessed at: a selector the vocabularies do not hold would select an
        empty set and read as "you told me nothing"."""
        if not isinstance(obj, dict):
            return None
        cat = str(obj.get("category") or "").strip().lower() or None
        kind = str(obj.get("kind") or "").strip().lower() or None
        sel = ListSelector(cat if cat in CATEGORIES else None,
                           kind if kind in KINDS else None,
                           obj.get("open") is True
                           or obj.get("open_loops") is True)
        return sel if (sel.category or sel.kind or sel.open_loops) else None

    def selects_facts(self) -> bool:
        return bool(self.category or self.open_loops)

    def as_dict(self) -> dict:
        return {"category": self.category, "kind": self.kind,
                "open": self.open_loops}

    def label(self) -> str:
        """How a listing block names its set ("open loops · hea · thing")."""
        return " · ".join(p for p in (
            "open loops" if self.open_loops else None, self.category,
            self.kind) if p)


def _license_future_dates(ext: "Extraction", transcript: str, note_ts: float,
                          tz=None) -> None:
    text = (transcript or "").lower()
    if (_EXPLICIT_DATE.search(text) or _MONTH_DATE.search(text)
            or _FUZZY_DATE.search(text)):
        return                                     # explicit/fuzzy evidence: keep all
    months = {f"-{m:02d}-" for m, rx in enumerate(_MONTH_WORDS, 1)
              if rx.search(text)}
    licensed = {iso for phrase, iso in _relative_date_map(note_ts, tz).items()
                if re.search(r"\b" + re.escape(phrase) + r"\b", text)}
    today = _dt.datetime.fromtimestamp(note_ts, tz).date()
    # A day word of a language the note mixes in ("kal", "naale") is the
    # user's word as much as "tomorrow" — the prompt maps it to the same
    # listed day, so it licenses that day (both, for a word naming two).
    licensed |= {(today + _dt.timedelta(days=n)).isoformat()
                 for w in set(_words(text)) for n in _DAY_WORDS.get(w, ())}
    # "in 3 hours" said at 22:00 names tomorrow.
    licensed |= {d for phrase, (d, _) in _relative_time_map(note_ts, tz).items()
                 if re.search(r"\b" + re.escape(phrase) + r"\b", text)}
    days = _relative_day_map(today)
    for name in _WEEKDAYS:
        # A bare "Friday" is one of the two readings the prompt lists ("this
        # Friday" / "next Friday"); either is the user's word, not invented.
        nm = name.lower()
        if _BARE_WEEKDAY[nm].search(text):
            licensed |= {days[f"this {nm}"].isoformat(),
                         days[f"next {nm}"].isoformat()}
    # "on the 25th" licenses the 25th's next occurrence — and, through the
    # repair below, puts a misread month back on it.
    licensed |= {d.isoformat() for m in _DAY_OF_MONTH.finditer(text)
                 if (d := _next_day_of_month(today, int(m.group(1))))}
    today_iso = today.isoformat()
    dated = [(f, normalize_event(f.event_date, f.event_time)[0])
             for f in ext.facts]
    # A series' anchor is no recollection: every future occurrence is
    # computed from it, so a past one faces licensing too — it stands when an
    # occurrence lands on a day the user named (rent anchored on this month's
    # 1st, "on the 1st" naming next month's). Live: "every other friday"
    # stored a Thursday a year back, and the reminder would have fired on
    # every other Thursday.
    unlicensed = [(f, d) for f, d in dated
                  if d and d not in licensed and d[4:8] not in months
                  and (d > today_iso
                       or (f.recurrence and not _in_phase(f.recurrence, d,
                                                          licensed)))]
    # The transcript names exactly ONE future day that no fact carries, and
    # the facts carry exactly ONE future day it never names: the model misread
    # the phrase ("next Friday" -> this week's Friday, despite the listed
    # anchor) — once, even when it copied that day onto a fact and its loop.
    # The phrase is the user's and its day is computed here, so the date is
    # repaired, not dropped: dropping it silently turned a reminder into one
    # that never fires. Anything less clear-cut is dropped as before.
    unclaimed = {d for d in licensed if d > today_iso} - {d for _, d in dated}
    if len({d for _, d in unlicensed}) == 1 and len(unclaimed) == 1:
        day = unclaimed.pop()
        for f, _ in unlicensed:
            f.event_date = day
        return
    # A routine starts at the next day the user named for it: when every day
    # the transcript names is one weekday ("every other friday" licenses this
    # Friday and next), the series starts at the soonest — the user's word,
    # read as "from now on"; anything else is not one routine's day to pick.
    start = (min(unclaimed) if unclaimed and len(
        {_dt.date.fromisoformat(d).weekday() for d in unclaimed}) == 1
        else None)
    for f, _ in unlicensed:
        if f.recurrence and f.recurrence not in _EVERY_DAY and start:
            f.event_date = start
        elif f.recurrence in _EVERY_DAY:
            f.event_date = None     # B18 anchors a routine; its time stands trial
        else:
            f.event_date = f.event_time = f.recurrence = None


def _in_phase(rule: str, anchor_iso: str, licensed: set) -> bool:
    """Whether a series anchored on `anchor_iso` occurs on a licensed day."""
    anchor = _dt.date.fromisoformat(anchor_iso)
    return any(occurrence_from(anchor, rule, d) == d
               for d in map(_dt.date.fromisoformat, licensed))


# Day words of the languages a note mixes in — the ones the extraction prompt
# tells the model to map onto the listed dates (Hindi/Urdu, Malayalam, Tamil;
# transliterated and in their own script): word -> every day offset it can
# name. "kal" is yesterday OR tomorrow (the verb's tense decides, the model
# reads it); licensing accepts both, as a bare weekday licenses both its
# readings. Without these a correct "kal Disha ka birthday hai" lost its
# date: only English phrases licensed one. A vocabulary — a language is a row.
_DAY_WORDS: dict[str, tuple[int, ...]] = {
    "aaj": (0,), "kal": (-1, 1), "parso": (-2, 2), "parson": (-2, 2),
    "आज": (0,), "कल": (-1, 1), "परसों": (-2, 2),
    "innu": (0,), "naale": (1,), "nale": (1,), "innale": (-1,),
    "mattannal": (2,), "mattannaal": (2,),
    "ഇന്ന്": (0,), "നാളെ": (1,), "ഇന്നലെ": (-1,), "മറ്റന്നാൾ": (2,),
    "indru": (0,), "naalai": (1,), "nethu": (-1,), "netru": (-1,),
}


def _words(text: str) -> list[str]:
    from .er import words          # the any-script splitter (vowel signs kept)
    return words(text)


_BARE_WEEKDAY = {d.lower(): re.compile(
    r"(?<!last )(?<!this )(?<!next )\b%s\b" % d.lower()) for d in _WEEKDAYS}

# A transcript naming a clock time or a part of the day licenses the time the
# model chose for it; otherwise only a listed relative time ("in 2 hours") does.
_CLOCK = re.compile(
    r"\b\d{1,2}(?::\d{2})?\s*[ap]\.?m\b|\b\d{1,2}:\d{2}\b"
    r"|\b(?:noon|midnight|o'?clock|morning|afternoon|evening|night|tonight"
    r"|lunch(?:time)?|dinner(?:time)?|breakfast)\b", re.I)
# The same evidence in the languages _DAY_WORDS covers: an o'clock word
# ("5 baje", "10 manikku") or a part of the day. Matched as whole words.
_CLOCK_WORDS = frozenset({
    "baje", "bje", "बजे", "subah", "shaam", "raat", "dopahar",
    "सुबह", "शाम", "रात", "दोपहर",
    "manikku", "മണിക്ക്", "raavile", "ravile", "vaikunneram", "vaikittu",
    "uchakku", "rathri", "raathri", "രാവിലെ", "വൈകുന്നേരം", "രാത്രി",
    "kaalai", "maalai", "iravu"})


def _license_future_times(ext: "Extraction", transcript: str, note_ts: float,
                          tz=None) -> None:
    """B5 for the clock: a FUTURE event_time the transcript gives no evidence
    for is dropped (the date stays). A timed loop is a reminder that fires at
    that minute — an invented "17:00" is a push at the wrong time."""
    text = (transcript or "").lower()
    if _CLOCK.search(text) or not _CLOCK_WORDS.isdisjoint(_words(text)):
        return
    now = _dt.datetime.fromtimestamp(note_ts, tz)
    now_key = (now.date().isoformat(), f"{now:%H:%M}")
    licensed = {v for phrase, v in _relative_time_map(note_ts, tz).items()
                if re.search(r"\b" + re.escape(phrase) + r"\b", text)}
    for f in ext.facts:
        d, t = normalize_event(f.event_date, f.event_time)
        if d and t and (d, t) > now_key and (d, t) not in licensed:
            f.event_time = None


# ---- B7 nickname backstop ----
# The prompt stays primary; this recovers the L4 miss the trace showed —
# `calls <name> "<nick>"`. Quoted-string capture only (never a guessed variant),
# attached to the extracted entity whose name sits closest before the quote.
_NICK_RE = re.compile(
    r"\bcall(?:s|ed|ing)?\b(?P<mid>[^'\"]*?)['\"](?P<nick>[^'\"]{1,40})['\"]", re.I)


def _recover_quoted_nicknames(ext: "Extraction", transcript: str) -> None:
    if not transcript or not ext.entities:
        return
    mentions = {" ".join(e.mention.casefold().split()): e.mention
                for e in ext.entities}
    for m in _NICK_RE.finditer(transcript):
        nick = m.group("nick").strip()
        mid = m.group("mid").casefold()
        if not nick:
            continue
        best, best_pos = None, -1
        for key, canon in mentions.items():        # the name nearest the quote
            pos = mid.rfind(key)
            if pos > best_pos:
                best, best_pos = canon, pos
        if best is None or best_pos < 0:
            continue                               # no explicit name -> don't guess
        aliases = ext.aliases.setdefault(best, [])
        if (nick.casefold() != best.casefold()
                and all(nick.casefold() != a.casefold() for a in aliases)):
            aliases.append(nick)


def _blank(name) -> bool:
    return not (name or "").strip()


def _drop_blank_names(ext: Extraction) -> None:
    """B12: remove every record whose naming slot is blank. Idempotent."""
    ext.entities = [e for e in ext.entities if not _blank(e.mention)]
    ext.facts = [f for f in ext.facts
                 if not (_blank(f.person) or _blank(f.text))]
    for f in ext.facts:
        f.participants = [p for p in f.participants if not _blank(p.person)]
    ext.edges = [e for e in ext.edges
                 if not (_blank(e.a) or _blank(e.b) or _blank(e.relation))]
    ext.contacts = [c for c in ext.contacts
                    if not (_blank(c.person) or _blank(c.value))]
    ext.gifts = [g for g in ext.gifts
                 if not (_blank(g.person) or _blank(g.item))]
    aliases = {}
    for key, spellings in ext.aliases.items():
        kept = [a for a in spellings if not _blank(a)]
        if not _blank(key) and kept:
            aliases[key] = kept
    ext.aliases = aliases


def normalize_interaction(interaction, event_date: str | None,
                          is_loop: bool, note_ts: float, tz=None,
                          ) -> tuple[str | None, str | None]:
    """B13 — the one rule for what an interaction is, shared by the extraction
    boundary and restore: (interaction, event_date) as they may be stored.

    An interaction is something that HAPPENED between the note-taker and a
    person, so: a value outside INTERACTIONS names no channel (None); an open
    loop ("call Arjun tomorrow") is a plan, not a touch (None); a FUTURE date
    is a plan too (None — the fact and its date stand). A touch with no date
    happened the day it was told, in the tenant's calendar: computed here,
    never asked of the model (invariant 11), so every touch is datable and
    last-touch never reads a NULL. `event_date` must already be canonical
    (normalize_event)."""
    kind = str(interaction).strip().lower() if interaction else None
    if kind not in INTERACTIONS or is_loop:
        return None, event_date
    today = _dt.datetime.fromtimestamp(note_ts, tz).date().isoformat()
    if event_date is None:
        return kind, today
    if event_date > today:
        return None, event_date
    return kind, event_date


def _normalize_interactions(ext: Extraction, note_ts: float, tz=None) -> None:
    for f in ext.facts:
        date, time_ = normalize_event(f.event_date, f.event_time)
        # A routine ("I call Mom every Sunday") is a plan, not a touch.
        kind, touch_date = normalize_interaction(
            f.interaction, date, f.is_loop or f.recurrence is not None,
            note_ts, tz)
        f.interaction = kind
        if kind is not None and touch_date != date:   # dated by the boundary
            f.event_date, f.event_time, f.recurrence = touch_date, None, None


# A routine whose anchor day says nothing (it happens every day anyway).
_EVERY_DAY = ("daily", "weekdays")


def _normalize_recurrence(ext: Extraction) -> None:
    """B18, first half: the vocabulary (`normalize_recurrence`)."""
    for f in ext.facts:
        f.recurrence = normalize_recurrence(f.recurrence)


def _anchor_recurrence(ext: Extraction, note_ts: float, tz=None) -> None:
    """B18, second half (after B5's dates): a daily or weekday routine with no
    date starts the day it was told, in the tenant calendar — "meds daily at
    9" names no day, and its anchor carries none (computed, never asked of the
    model: invariant 11). Any other series without a date has nothing to
    repeat from, so it repeats nothing; the fact stands."""
    today = _dt.datetime.fromtimestamp(note_ts, tz).date().isoformat()
    for f in ext.facts:
        if f.recurrence and not normalize_event(f.event_date, None)[0]:
            if f.recurrence in _EVERY_DAY:
                f.event_date = today
            else:
                f.recurrence = None


def _normalize_done(ext: Extraction) -> None:
    """B17 — only a real True on a non-loop fact reports something finished:
    an open loop is still to do. A date says nothing either way ("booked the
    dentist for the 14th" is done today; the 14th is the appointment), so
    telling a plan from a completion is the model's, by the prompt."""
    for f in ext.facts:
        f.done = f.done is True and not f.is_loop


def normalize_extraction(ext: Extraction, transcript: str, note_ts: float,
                         tz=None, dates_licensed: bool = False) -> Extraction:
    """The single extraction-normalization boundary (invariant-11 style: model
    output never reaches storage unfiltered). Pure and idempotent — no DB, no
    network; normalizing twice equals once. Mutates and returns the same object.

    Guards (each deterministic):
      B1  Role-phrase demotion — a "<base>'s <role>" mention is a REFERENCE, not
          a node: remove it from entities so it can never mint a literal
          "Arjun's daughter" with blocking alias tokens (invariant 10). Its
          declared aliases survive on ext.aliases; the engine's role machinery
          resolves the holder and applies them.
      B11 Novelty-marker hygiene — "another"/"a different" is stripped from name
          and fact-text fields so it never persists verbatim (is_new parking is
          upstream and untouched).
      B5  Date licensing — a FUTURE event_date the transcript licenses no phrase
          for is dropped to NULL, exactly as invariant 11 drops an unparseable
          date. Conservative: a dangling "next" licenses nothing; "met today"
          and "birthday august 3" keep their dates; a bare weekday licenses
          both readings the prompt lists. Times likewise: a future event_time
          stands only on a clock phrase, a part of the day, or a listed
          relative time ("in 2 hours" -> the prompt's own value).
      B7  Nickname backstop — a quoted `calls <name> "<nick>"` recovers the
          nickname into aliases (the prompt stays primary).
      B12 Blank-name guard — a name that is empty or whitespace names nobody.
          Every slot that names an entity (entity, fact subject, participant,
          edge end, contact, gift, alias) could otherwise mint a nameless node
          that ER can never match again (zero tokens), so each careless
          "person: ;" or model `"name": ""` left one more behind. The record
          hanging off a blank name goes with it — it is about no one — and so
          does a fact, gift or contact with blank content ("int:" with nothing
          after it): append-only storage would keep the empty row forever.
          Ingest relies on this and does not re-check.
      B13 Interactions — `normalize_interaction`: outside INTERACTIONS, on an
          open loop, or dated in the future -> no interaction; undated -> the
          note's day in the tenant calendar. Runs after B5, so a date B5
          refused is re-derived from the note, never from the model.
      B18 Recurrence — `normalize_recurrence` folds the value into
          RECURRENCES (else none); after B5, an undated daily/weekday routine
          is anchored on the note's day and any other undated series repeats
          nothing. B5 drops an unlicensed routine's DATE only (its anchor
          says nothing), and a routine is never an interaction (B13).
      B17 Completions — `done` survives only as a real True on a non-loop
          fact: a to-do reports nothing finished (a date decides nothing —
          "booked the dentist for the 14th" is done now).
      B15 One spelling per note — a slot naming a declared entity by another
          case or spacing ("voicestack" beside the declared "Voicestack")
          takes the declared spelling. Ingest keys the note's new entities by
          spelling, so the variant used to fall through to a fresh resolve —
          under the default kind, a second node.
      B16 Typed relation ends — a name the extraction never declares, met
          only as the far end of a relation that always ends in an org or a
          place (RELATION_OBJECT_KINDS: "works at voicestack"), is declared
          with that kind. Ingest's undeclared-name default is `person`, and
          kinds never cross-match in ER, so the org named properly later was
          a second node. A declared kind always wins (the model may know "I
          work for Arjun" means a person); a name the note also uses any other
          way stays undeclared (no evidence beats contradictory evidence).
      B14 Bare roles — a person named by a role word alone ("Dad", "Boss")
          is the note-taker's: `_link_bare_roles` adds the edge that name
          states when the extraction has none between them.
      B19 Descriptions — "my wife", "my company", "my doctor", "my bike" say
          what something is to the note-taker, not its name: one spelling in
          every slot, and a note that says who or what that is ("my bike is a
          RE Meteor") uses the name, with the relationship as an edge or the
          description as an alias: `_name_descriptions`. A bare "wife" the note
          says of someone else is "Arjun's wife". Runs first, before B1 would
          demote "user's wife" as someone else's.

    `dates_licensed`: the dates came from structured data the ENGINE parsed
    (a calendar file, a chat export's timestamps, a tapped date), not from a
    model reading prose, so there is no phrase to license them and nothing
    to hallucinate — B5 is skipped. Every other guard still runs (B13 still
    makes a future meeting no touch).
    """
    _drop_blank_names(ext)
    _name_descriptions(ext, transcript)
    ext.entities = [e for e in ext.entities if not is_role_phrase(e.mention)]

    for f in ext.facts:
        f.person = _strip_new_prefix(f.person)
        f.text = _strip_new_prefix(f.text)
        for p in f.participants:
            p.person = _strip_new_prefix(p.person)

    _drop_blank_names(ext)
    _one_spelling(ext)
    _type_relation_objects(ext)

    _normalize_recurrence(ext)
    if not dates_licensed:
        _license_future_dates(ext, transcript, note_ts, tz)
    _anchor_recurrence(ext, note_ts, tz)
    if not dates_licensed:
        _license_future_times(ext, transcript, note_ts, tz)
    _normalize_interactions(ext, note_ts, tz)
    _normalize_done(ext)
    _recover_quoted_nicknames(ext, transcript)
    _link_bare_roles(ext)
    return ext


def _one_spelling(ext: "Extraction") -> None:
    """B15: every slot that names a declared entity uses its declared
    spelling (case- and space-insensitive equality)."""
    declared = {_casefold_name(e.mention): e.mention for e in ext.entities}
    _rename_slots(ext, lambda n: declared.get(_casefold_name(n), n))


def _rename_slots(ext: "Extraction", renamed) -> None:
    """Apply `renamed` to every slot that names an entity, outside the entity
    list itself (whose mentions its callers own)."""
    def same(name: str) -> str:
        return renamed(name) if name else name

    for f in ext.facts:
        f.person = same(f.person)
        for p in f.participants:
            p.person = same(p.person)
    for e in ext.edges:
        e.a, e.b = same(e.a), same(e.b)
    for c in ext.contacts:
        c.person = same(c.person)
    for g in ext.gifts:
        g.person = same(g.person)
    aliases: dict[str, list[str]] = {}
    for name, nicks in ext.aliases.items():
        bucket = aliases.setdefault(same(name), [])
        bucket.extend(n for n in nicks if n not in bucket)
    ext.aliases = aliases


def _type_relation_objects(ext: "Extraction") -> None:
    """B16: declare an undeclared name met only as the org/place end of a
    typed relation, with that kind. The near end of a NESTED relation is no
    other use: its values nest, so whatever is located somewhere may itself be
    a place ("Technopark located_in Trivandrum" after "X located_in
    Technopark" types Technopark a place, not a person)."""
    declared = {_casefold_name(e.mention) for e in ext.entities}
    kinds: dict[str, set[str]] = {}
    spelled: dict[str, str] = {}
    other: set[str] = set()                 # used some other way: no inference
    for e in ext.edges:
        rel = normalize_relation(e.relation)
        kind = RELATION_OBJECT_KINDS.get(rel)
        near = () if rel == "located_in" else ((e.a, None),)
        for name, typed in (*near, (e.b, kind)):
            key = _casefold_name(name)
            if typed is None:
                other.add(key)
            else:
                kinds.setdefault(key, set()).add(typed)
                spelled.setdefault(key, name)
    other |= {_casefold_name(p.person) for f in ext.facts for p in f.participants}
    other |= {_casefold_name(c.person) for c in ext.contacts}
    other |= {_casefold_name(g.person) for g in ext.gifts}
    for key, found in kinds.items():
        name = spelled[key]
        if (key in declared or key in other or len(found) != 1
                or is_self_mention(name) or is_pronoun_mention(name)
                or is_role_phrase(name)):
            continue
        ext.entities.append(EntityOut(name, found.pop()))
        declared.add(key)


# Relations a bare role word can hold to the note-taker: person to person.
# The org/place ones (works_at, leads, ...) have an organization at one end,
# the thing ones (owns, created, recommended) a thing, and "knows" is spelled
# by words ("met", "contact") that are not names.
_SELF_ROLES = set(ROLE_WALK) - {"works_at", "studied_at", "member_of", "leads",
                                "located_in", "knows", "owns", "recommended",
                                "created"}


def _casefold_name(name: str) -> str:
    return " ".join(name.split()).casefold()


def _link_bare_roles(ext: "Extraction") -> None:
    """B14: a person NAMED by a bare role word ("Dad", "Amma", "Boss", "my
    sister" said as "Sis"), or "my company", is the note-taker's — nobody calls someone else's
    father "Dad" in their own notes; someone else's is a role phrase ("Riya's
    mom", B1). The relationship is the whole content of such a name, so it
    is written as the edge the name states, unless the extraction already
    relates the two: live, "Dad has a cardiology appointment" stored a "Dad"
    with no edge to the user, and "how is my father doing?" had nothing to
    walk. The direction is role_walk's, with the note-taker as the base."""
    linked = {frozenset((_casefold_name(e.a), _casefold_name(e.b)))
              for e in ext.edges if is_self_mention(e.a) or is_self_mention(e.b)}
    for ent in ext.entities:
        role = own_role(ent.mention)
        if role is None and role_relation(ent.mention) in _SELF_ROLES:
            role = ent.mention                       # "Boss", "Buddy"
        _restate_place(ext, ent.mention, role)
        if (role is not None and ent.kind == own_kind(role)
                and not any(_casefold_name(ent.mention) in pair for pair in linked)):
            ext.edges.append(_own_role_edge(ent.mention, role))


def _restate_place(ext: "Extraction", name: str, role: str | None) -> None:
    """A place the note calls mine by a role ("my hometown") is tied to me by
    THAT relation: written as `located_in` it says I live there, and retires
    where I do."""
    rel = role and role_relation(role)
    if rel in NESTED_RELATIONS:
        for e in ext.edges:
            if (is_self_mention(e.a) and _casefold_name(e.b) == _casefold_name(name)
                    and normalize_relation(e.relation) in NESTED_RELATIONS):
                e.relation = rel


def _own_role_edge(name: str, role: str) -> EdgeOut:
    """"<name> is my <role>" as the edge it states — role_walk's direction,
    with the note-taker as the base."""
    rel = role_relation(role)
    a, b = ("user", name) if role_walk(role, rel) == "object" else (name, "user")
    return EdgeOut(a, rel, b)


# ---- B19 descriptions ----
_NOT_A_NAME = _PRONOUNS | _SELF | {
    "this", "that", "it", "who", "what", "which", "here", "there", "the", "a",
    "an", "his", "their", "your", "you", "not", "and", "or", "if", "so", "no",
    "yes", "maybe", "someone", "nobody", "everyone", "now", "today"}
_WHICH = r"(?:(?:elder|older|eldest|younger|youngest|big|little|only|own|twin|dear|lovely)\s+)?"
_ROLE_END = r"(?![\w'\u2019-])"        # "my wife's friend" states nothing of her
# Any noun of the note-taker's own: one to three words, up to where the phrase
# ends. "My next trip" is a different thing every time, so it describes nothing.
_NOUN = (r"(?!(?:next|last|first|previous|current|new|old|other|idea|plan)\b)"
         r"[^\W\d_][\w-]*(?:\s+[^\W\d_][\w-]*){0,2}?")
_NOUN_END = (r"(?=\W*$|\s*[,.;:!?()]|\s+(?:and|but|from|who|at|in|on|since|now|for|"
             r"with|so|because|which|that|he|she|they|hai|aanu)\b)")
# (never a bare "called": "my wife called Disha" is a phone call)
_CALLED = r"(?:['\u2019]s\s+name)?\s+(?:is|was|named)\s+(?:called\s+|named\s+)?"
_TOLD = re.compile(r"\b(?:tell|tells|told|ask|asks|asked|remind|reminded|"
                   r"inform|informed|show|showed)\s+$", re.I)


def _says(noun: str, end: str) -> tuple[str, str]:
    """How a note says <name> is my <noun>: after the name ("… is my wife", the
    verb-final "… meri wife hai")."""
    return (rf"\s+(?:is|was)\s+{_MY}\s+{_WHICH}(?P<role>{noun}){end}",
            rf"\s+{_MY}\s+{_WHICH}(?P<role>{noun})\s+(?:hai|hain|aanu|aan)\b")


_IS_MY = _says(_ROLE_WORDS, _ROLE_END)
_IS_MY_NOUN = _says(_NOUN, _NOUN_END)
# Before it: "my <role> [is|'s name is] <name>" — a role may stand in apposition
# ("my wife Disha"), another noun needs the verb ("my old Zoho account").
_ROLE_NAMED = rf"\b{_MY}\s+{_WHICH}(?P<role>{_ROLE_WORDS})(?:{_CALLED}|\s+)"
_NOUN_NAMED = rf"\b{_MY}\s+{_WHICH}(?P<role>{_NOUN}){_CALLED}(?:(?:an?|the)\s+)?"
_WHOLE_NOTE = re.compile(
    rf"^\W*(?P<name>[^\W\d_][\w.]*(?:\s+[^\W\d_][\w.]*){{0,2}})(?:{_IS_MY[0]})\W*$", re.I)


def _named(name: str) -> str:
    """`name` in a pattern, as a whole word that is not somebody's ("Disha's")."""
    return (r"(?<!\w)" + r"\s+".join(map(re.escape, name.split()))
            + r"(?!\w|['\u2019]s\b)")


def _stated_as(name: str, transcript: str) -> str | None:
    """What the user's own words say `name` is to them — "wife" of "Disha is my
    wife", "bike" of "my bike is a RE Meteor" — or None."""
    n = _named(name)
    for after, before in ((_IS_MY, _ROLE_NAMED), (_IS_MY_NOUN, _NOUN_NAMED)):
        for rx in after:
            if m := re.search(n + rx, transcript, re.I):
                return m.group("role")
        for m in re.finditer(before + n, transcript, re.I):
            if not _TOLD.search(transcript[:m.start()]):   # "told my wife Disha is…"
                return m.group("role")
    return None


def named_outright(name: str, transcript: str) -> bool:
    """The note says who "my doctor" IS ("my doctor is Menon"), not merely that
    Menon is one ("Menon is my uncle" — you may have three)."""
    transcript = " ".join((transcript or "").split())
    return any(re.search(rx + _named(name), transcript, re.I)
               for rx in (_ROLE_NAMED, _NOUN_NAMED))


def _same_role(a: str, b: str) -> bool:
    """Do two words describe the same one of the note-taker's own?"""
    if a.casefold() == b.casefold():
        return True
    rel = role_relation(a) if own_role(f"my {a}") and own_role(f"my {b}") else None
    return rel is not None and rel == role_relation(b) and (
        rel in SOLE_ROLES or role_sense(a) is not None and role_sense(a) == role_sense(b))


def _slot_kinds(ext: "Extraction") -> dict[str, str]:
    """Every name the extraction uses, as first spelled -> its kind: declared,
    else what the relation it ends says (B16), else a person."""
    kinds = {e.mention: e.kind for e in ext.entities}
    for e in ext.edges:
        kinds.setdefault(e.b, RELATION_OBJECT_KINDS.get(normalize_relation(e.relation), "person"))
        kinds.setdefault(e.a, "person")
    for name in [*(f.person for f in ext.facts),
                 *(p.person for f in ext.facts for p in f.participants),
                 *(c.person for c in ext.contacts), *(g.person for g in ext.gifts),
                 *ext.aliases]:
        kinds.setdefault(name, "person")
    return {n: k for n, k in kinds.items()
            if not is_self_mention(n) and not is_pronoun_mention(n)}


def _rename_all(ext: "Extraction", renamed: dict[str, str]) -> None:
    for e in ext.entities:
        e.mention = renamed.get(e.mention, e.mention)
    _rename_slots(ext, lambda n: renamed.get(n, n))


def _whose(ext: "Extraction", transcript: str) -> None:
    """A bare "wife" or "bike" the note says of SOMEONE ELSE is theirs: "Arjun's
    wife is a doctor" answered with a lone "wife" is written "Arjun's wife", the
    reference B1 and the engine already resolve — it once landed on the
    note-taker's own wife. "his wife" is the one other person the note names."""
    kinds, renamed = _slot_kinds(ext), {}
    for name, kind in kinds.items():
        if not (is_plain_word(name) or own_role(name)) or own_noun(name):
            continue
        noun = rf"{_WHICH}{re.escape(name)}\b"
        if re.search(rf"\b{_MY}\s+{noun}", transcript, re.I):
            continue
        owner = next((o for o in kinds if o != name and re.search(
            rf"(?<!\w){re.escape(o)}['\u2019]s\s+{noun}", transcript, re.I)), None)
        if owner is None and (m := re.search(
                rf"([^\W\d_][\w.]*)['\u2019]s\s+{noun}", transcript, re.I)):
            owner = m.group(1)
        if owner is None and re.search(rf"\b(?:his|her|their)\s+{noun}", transcript, re.I):
            near = {e.a if e.b == name else e.b for e in ext.edges
                    if name in (e.a, e.b)} & set(kinds)
            others = near or {o for o, k in kinds.items() if o != name and k == "person"}
            owner = next(iter(others)) if len(others) == 1 else None
        if owner is not None and _casefold_name(owner) not in _NOT_A_NAME:
            renamed[name] = f"{owner}'s {name}"
    _rename_all(ext, renamed)


def _name_descriptions(ext: "Extraction", transcript: str) -> None:
    """B19: one shape for what the note-taker calls their own, whatever the
    model made of it. "my wife" / "user's wife" / a "doctor" the note calls "my
    doctor" is one reference with one spelling (`own_spelling`); someone else's
    is theirs (`_whose`). And when the note says WHO or WHAT that is — "Disha is
    my wife", "my bike is a RE Meteor", or the model answered {"wife": ["Disha"]}
    — every slot uses the name, and what it was called is kept beside it, for the
    engine to find the placeholder by: a role as the relationship's edge, any
    other noun (and a KIN word: "my dad" is Abdul from now on) as an alias. A
    SOLE role is no alias, since the relationship itself says who holds it today.

    The words decide, not the model: a note the model left without the edge
    (live: "Disha is my wife" answered "nothing worth saving") still states it."""
    transcript = " ".join((transcript or "").split())
    _whose(ext, transcript)
    renamed = {}
    for name, kind in _slot_kinds(ext).items():
        noun = own_noun(name)
        if noun is None and is_plain_word(name) and said_mine(name, transcript):
            noun = name                          # the model dropped the "my"
        if noun is not None and not is_self_mention(noun):
            renamed[name] = own_spelling(noun, kind)
    _rename_all(ext, renamed)

    kinds = _slot_kinds(ext)
    by_key = {_casefold_name(n): n for n in kinds}
    named: dict[str, str] = {}                       # name -> what it is of mine

    def names(name: str, noun: str) -> None:
        name = by_key.get(_casefold_name(name), name)
        role = own_role(f"my {noun}")
        if role is None or kinds.get(name, own_kind(role)) == own_kind(role):
            named.setdefault(name, noun)

    for name in kinds:
        if not is_description(name) and (noun := _stated_as(name, transcript)) \
                and _casefold_name(noun) != _casefold_name(name):
            names(name, noun)
    for key, nicks in ext.aliases.items():
        if noun := own_role(key) or own_noun(key):
            for nick in nicks:
                if nick.strip() and not is_description(nick):
                    names(nick, noun)
                    break                            # the rest are nicknames
        elif not is_self_mention(key):
            for nick in nicks:                       # "my wife", said as an alias
                if noun := own_noun(nick):
                    names(key, noun)
    for e in ext.edges:
        # One note that ties a name to me by a role only one can hold and also
        # says the role ("I work at Zoho, my company is hiring") says one thing.
        rel = normalize_relation(e.relation)
        for name, me in ((e.b, e.a), (e.a, e.b)):
            if rel in SOLE_ROLES and is_self_mention(me) and not is_description(name):
                for other in kinds:
                    if (role := own_role(other)) and role_relation(role) == rel:
                        names(name, role)
    if not named and not ext.facts and all(map(is_description, kinds)):
        # The model kept nothing of a note that says exactly this.
        if (m := _WHOLE_NOTE.match(transcript)) and not (
                set(_casefold_name(m.group("name")).split()) & _NOT_A_NAME
                or is_description(m.group("name"))):
            named[m.group("name")] = m.group("role")
    if not named:
        return

    def called(name: str) -> str:
        """A description -> the one name this note gives it."""
        noun = own_role(name) or own_noun(name) or name
        who = [n for n, r in named.items() if _same_role(r, noun)]
        return who[0] if len(who) == 1 else name

    renamed = {n: called(n) for n in kinds if n not in named}
    ext.entities = [e for e in ext.entities
                    if renamed.get(e.mention, e.mention) == e.mention]
    _rename_slots(ext, lambda n: renamed.get(n, n))
    ext.edges = [e for e in ext.edges if _casefold_name(e.a) != _casefold_name(e.b)]
    declared = {_casefold_name(e.mention) for e in ext.entities}
    for name, noun in named.items():
        role, me = own_role(f"my {noun}"), _casefold_name(name)
        kind = own_kind(role) if role else kinds.get(name, "person")
        if me not in declared:
            ext.entities.append(EntityOut(name, kind))
        _restate_place(ext, name, role)
        if role and not any(
                normalize_relation(e.relation) in DEFINITE_ROLES
                and (is_self_mention(e.a) and _casefold_name(e.b) == me
                     or is_self_mention(e.b) and _casefold_name(e.a) == me)
                for e in ext.edges):
            ext.edges.append(_own_role_edge(name, role))
        nicks = [n for n in ext.aliases.pop(name, ())
                 if _casefold_name(n) != me and not own_role(n)
                 and not _same_role(own_noun(n) or n, noun)]
        if role is None or role_relation(role) in KIN_ROLES:
            # A plain word could be anyone's: the "my" says whose it is.
            nicks.append(noun if role and own_role(noun) else f"my {noun}")
        if nicks:
            ext.aliases[name] = nicks


# ---- engine-authored notes --------------------------------------------------
# A note the engine writes from a structured action (a /tag) carries a
# transcript the engine can turn back into the SAME extraction, without any
# model: answering a parked "which Arjun?" re-extracts the note's transcript,
# and a model handed "(tagged: …)" would guess. Engine._extract consults this
# before the configured extractor.

_TAG_NOTE = re.compile(r"^\(tagged: (?P<members>.+) = (?P<circle>[^=]+)\)$")


def tag_transcript(members: list[str], circle: str) -> str:
    """"Arjun, Meera are in my college circle" as an engine-authored note."""
    names = [" ".join(m.split()) for m in members]
    circle = " ".join(circle.split())
    if not circle or not names or any(not n or "," in n or "=" in n for n in names) \
            or "=" in circle:
        raise ValueError("tag: name the people (comma-separated) and one circle")
    return f"(tagged: {', '.join(dict.fromkeys(names))} = {circle})"


def synthetic_extraction(transcript: str) -> Extraction | None:
    """The extraction of an engine-authored note, or None for anything else.
    A circle is a `group` (a NAMED circle — invariant 10); each member is a
    person (or SELF, by the usual self-mention rule) with a `member_of` edge."""
    m = _TAG_NOTE.match(transcript.strip())
    if m is None:
        return None
    return tag_extraction([n.strip() for n in m.group("members").split(",") if n.strip()],
                          m.group("circle").strip())


def tag_extraction(members: list[str], circle: str, known: Container[str] = ()) -> Extraction:
    """What a circle tag says: a `group` and a `member_of` edge per member.
    `known` = the mentions the caller already holds the entity of: they only
    refer, so they are not declared (nothing is named or learned from them)."""
    return Extraction(
        entities=[EntityOut(circle, kind="group")] * (circle not in known)
        + [EntityOut(n) for n in members if n not in known and not is_self_mention(n)],
        edges=[EdgeOut(n, "member_of", circle) for n in members])
