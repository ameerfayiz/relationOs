"""Ingest, retrieval (§6) and briefing ranking (§7)."""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import math
import re
import sqlite3
import statistics
import time
import zoneinfo
from collections import defaultdict
from dataclasses import dataclass, field, replace
from itertools import islice
from typing import NamedTuple

from . import embed, er
from .db import (ALIAS_STATUSES, CONTACT_STATUSES, EDGE_STATUSES, ENTITY_STATUSES,
                 FACT_STATUSES, GIFT_STATUSES, MEDIA_STATUSES,
                 SAME_PERSON_REASONS, SAME_PERSON_STATUSES,
                 carry_model_tokens, delete_tenant, move_identities, now, set_push_at,
                 tenant_generation, tenant_self_id,
                 tenant_tz)
from .extract import (CATEGORIES, CHANNELS, DEFINITE_ROLES, FUNCTIONAL_RELATIONS,
                      INTERACTION_TEXT, INTERACTIONS, KIND_ORDER, KIND_WORDS, KINDS,
                      NESTED_RELATIONS, RECURRENCES, ROLE_REF, ROLE_WALK, SOLE_ROLES,
                      Extraction, FactOut, FactParticipantOut, clean_edge_attrs,
                      RELATION_OBJECT_KINDS, is_description, is_plain_word, is_pronoun_mention,
                      is_role_phrase, named_outright, names_many, own_kind, own_noun,
                      own_role, own_spelling, role_sense, said_mine,
                      is_self_mention, name_fact, normalize_event, normalize_extraction,
                      nearest_occurrence, normalize_interaction, normalize_relation,
                      date_label, occurrence_before, occurrence_from, occurrences,
                      relation_label, repeat_label, role_relation, role_walk, synthetic_extraction,
                      tag_extraction, tag_transcript)

RRF_K = 60
NOTE_TOP_K = 2          # raw-note snippets a synthesis context carries
NOTE_SNIPPET_TOKENS = 32  # words around the match in one snippet (FTS5 max 64):
#   FTS5 centres the matched words, and the detail a question asks for usually
#   comes right after them ("his dog is called Bruno") — at 24, a question
#   whose words spanned the window cut the answer off (live: "called…")
SEM_TOP_K = 20          # cosine retriever depth fed to RRF
# The shape of `Engine.export()` — the portable backup/restore format, which
# outlives any one release. Bump it when the dump changes shape; a restore
# refuses a dump newer than the code reading it. Dumps written before the
# field existed have the v1 shape and carry no number.
EXPORT_FORMAT_VERSION = 1
# Briefing weights (§7)
W_LOOP, W_REC, W_DATE, W_IMP = 3.0, 1.0, 2.0, 0.5
LAMBDA = math.log(2) / 45.0          # 45-day recency half-life
DATE_TAU_DAYS = 14.0

# Self-relations too generic to distinguish one duplicate from another: "knows"
# (which absorbs met/acquaintance/contact) is true of nearly everyone in the
# graph, and "your knows" reads badly besides. describe_entity prefers a real
# fact over it, and only falls back to it when there is nothing else to say.
_GENERIC_SELF_RELATIONS = {"knows"}

# A relation read from the note-taker's side when SELF is its subject ("you
# own it"): "your <relation>" only reads right for a noun relation held
# toward you ("your spouse"). Unlisted ones fall back to "you: <relation>".
_SELF_SUBJECT_HINTS = {"owns": "yours", "works_at": "where you work",
                       "studied_at": "where you studied", "leads": "you lead it",
                       "located_in": "where you are",
                       "hometown": "where you're from", "member_of": "your circle",
                       "recommended": "you recommended it",
                       "created": "you made it"}

_INVERSE_RELATIONS = {"parent": "child", "child": "parent"}

# Who you call, meet or message: people. An allow-list, so a kind added later is
# not someone to talk to until it is said to be — as a deny-list it offered
# "Called / Met / Messaged" on a company, a place and a gathering.
TOUCHABLE_KINDS = ("person",)
# What a keep-in-touch rhythm can be set on: a person, or a circle of them.
RHYTHM_KINDS = ("person", "group")
# Who can be in a circle: people, and you.
MEMBER_KINDS = ("person", "self")
# A timed fact about these is your own errand (the dentist, the car service),
# not an appointment with someone: no pre-meeting push.
_ERRAND_KINDS = ("self", "thing")

# Proactive pushes.
LEASE_S = 600                  # a claimed, unacknowledged push is retried after this
REMINDER_GRACE_S = 6 * 3600    # a reminder this late is stale, not urgent
OVERDUE_CAP = 3                # keep-in-touch nudges per day (glanceable, invariant 4)
DUE_SCAN_CAP = 200             # dated facts one look-ahead reads
MAX_CADENCE_DAYS = 3650
SNOOZES = ("1h", "tomorrow")
MEETING_LEAD_S = 30 * 60       # a pre-meeting briefing this long before the event
PUSH_STEP_S = 900              # every zone's local hours begin on a UTC quarter-hour
PUSH_SEARCH_S = 3 * 86400      # how far ahead the next digest opening is looked for
PUSH_IDLE_S = 86400            # with no digest ever open, look again after this
# The calendar reads (Engine.agenda / Engine.routines): every occurrence of a
# window, a daily routine once per day — so the window is bounded, and so is
# what one answer holds.
AGENDA_MAX_DAYS = 31
AGENDA_CAP = 300
ROUTINE_DAYS = 7               # the history strip a routine shows by default
ROUTINES_CAP = 100
GIFT_HINTS = 2                 # interests shown beside a birthday
RECAP_DAYS = 7                 # "Pip's week"
RECAP_SHOWN = 5                # new faces and names a recap shows (the rest is counted)
# What settles one occurrence of a series in the ledger (its reminder is not
# pushed): it was pushed, the user ticked it off, or a snooze moved it. Only
# `done` is the user's own word that it happened — the history counts nothing else.
SETTLED_BY = ("reminder", "done", "moved")
IMPORT_HISTORY_DAYS = 365      # how far back an imported history reaches
CALENDAR_AHEAD_DAYS = 90
# The People list's views (list_entities): by name; people you talked to in
# the last RECENT_DAYS, latest first; people past their rhythm, furthest first;
# what the user put away.
ENTITY_VIEWS = ("name", "recent", "overdue", "archived")
PATHS = 3              # ways from one entity to another a question is answered with
PATH_DETOUR = 2        # hops another way may be longer than the shortest
GRAPH_PATHS = 5        # ways to someone a map shows
GRAPH_EDGES = 20       # ties a neighborhood shows unless asked for more
GRAPH_MAX_EDGES = 3000 # ... and the most it ever does (one answer, not the graph)
GRAPH_DEPTH = 6        # hops a map may reach
GRAPH_HINTS = 60       # nodes a map describes: past it, whoever is asked about
HISTORY_CAP = 20       # versions of one fact its history reads back
LIST_TOP_K = 20        # rows a list question's listing block shows (the total is counted)
RECENT_DAYS = 365
LOOP_OFFER_CAP = 3     # open loops a save receipt offers to tick off (invariant 4's glance)
LOOP_SCAN = 200        # candidate loops read per offer: the newest held by its people
OPEN_QUESTIONS_CAP = 50   # parked references a Review screen lists at once
# The note-taker's own profile (Engine.profile): what they said about
# themselves, their relationships, and how they keep in touch lately.
PROFILE_DAYS = 90              # the contact-pattern window
PROFILE_ABOUT_CAP = 3          # self facts shown per category, newest first
PROFILE_EDGES_CAP = 12         # relationships shown, named relations before "knows"
PROFILE_TOP = 5                # people you talked to on the most days
PROFILE_SLIPPING = 3           # people furthest past their rhythm
NEST_DEPTH = 8                 # containment levels read (desk → campus → city → state …)
PROFILE_CATEGORIES = ("wrk", "int", "pre", "fam", "hea", "evt")  # display order       # and a calendar import forward
FOLLOWUP_CAP = 3               # "ask how it went" pushes per day
FOLLOWUP_DAYS = (1, 3)         # a one-shot event this many days ago is worth asking about
FOLLOWUP_CATEGORIES = ("hea", "evt", "fam")
SUGGEST_CAP = 1                # rhythm suggestions per day — an offer, not a feed
SUGGEST_RECENT_DAYS = 14       # only someone touched lately is worth an offer
SUGGEST_MIN_TOUCHES = 3        # distinct days of contact before a rhythm is a rhythm
CADENCE_PRESETS = (7, 14, 30, 60, 90, 180, 365)
_TOUCH_VERB = {"met": "you met", "call": "you called", "message": "you messaged",
               "video": "your video call with", "email": "you emailed"}


def cadence_phrase(days: int) -> str:
    """A rhythm in words, precomputed for the push (invariant 11)."""
    return {1: "daily", 7: "weekly", 14: "every 2 weeks", 30: "monthly",
            60: "every 2 months", 90: "every 3 months", 180: "every 6 months",
            365: "yearly"}.get(days, f"every {days} days")


_BORN = re.compile(r"\b(?:birth|b-?day|born|turns?|turning)", re.I)


def years_phrase(text: str, n: int) -> str | None:
    """What a yearly day is the n-th of: "turns 30" for a birthday, "5 years"
    for any other (a wedding, a loss: never "turns")."""
    if not 0 < n <= 130:
        return None
    if _BORN.search(text):
        return f"turns {n}"
    return f"{n} year{'s' if n != 1 else ''}"


def headline(text: str) -> str:
    """A fact's text as a card's title: "Pay rent". A first word that has its
    own capitals ("iPhone repair") keeps them; a script without case is left."""
    return text[:1].upper() + text[1:] if text.split(" ", 1)[0].islower() else text


def cadence_span(days: int) -> str:
    """A rhythm as a stretch of time ("longer than a month")."""
    return {7: "a week", 14: "2 weeks", 30: "a month", 60: "2 months",
            90: "3 months", 180: "6 months", 365: "a year"}.get(days, f"{days} days")


def gap_phrase(days: float) -> str:
    """A typical gap between touches, in words ("every 3 weeks")."""
    if days <= 1:
        return "every day"
    if days < 14:
        return f"every {round(days)} days"
    if days < 60:
        n = round(days / 7)
        return "every week" if n == 1 else f"every {n} weeks"
    n = round(days / 30.44)
    return "every month" if n == 1 else f"every {n} months"


def suggest_cadence(dates) -> tuple[float, int] | None:
    """(median gap in days, suggested rhythm) from the days someone was in
    touch, or None below SUGGEST_MIN_TOUCHES distinct days. Pure arithmetic —
    the "intelligence" is the user's own history: 1.5 × the median gap (room
    for a normal late week), snapped to the nearest preset by ratio."""
    days = sorted({_dt.date.fromisoformat(d) for d in dates if d})
    if len(days) < SUGGEST_MIN_TOUCHES:
        return None
    gap = statistics.median((b - a).days for a, b in zip(days, days[1:]))
    target = 1.5 * gap
    return gap, min(CADENCE_PRESETS, key=lambda p: abs(math.log(p / target)))


def _event_epoch(event_date, recurrence: str | None = None,
                 today: float | None = None, tz=None) -> float | None:
    """event_date -> epoch seconds of the SCORING occurrence, or None.

    A series (recurrence in RECURRENCES): the occurrence nearest to `today`
    (extract.nearest_occurrence) — otherwise a birthday stored 14 months ago
    scores as ancient history and the ranker stops surfacing it, which defeats
    the flagship briefing move; a weekly call is as near as its next Sunday.
    One-shot dates return as stored.

    Ingest normalizes event_date, but rows written before that guard existed
    may hold junk, and facts are never rewritten. date_prox stays day-granular
    (event_time is display-only), so the pinned scoring constants are unchanged.
    """
    if not event_date:
        return None
    try:
        t = time.strptime(event_date, "%Y-%m-%d")
    except (ValueError, TypeError):
        return None
    if recurrence not in RECURRENCES or today is None:
        return time.mktime(t)
    occ = nearest_occurrence(_dt.date(t.tm_year, t.tm_mon, t.tm_mday), recurrence,
                             _dt.datetime.fromtimestamp(today, tz).date())
    return time.mktime(occ.timetuple())


def _series_next(row, day: _dt.date) -> _dt.date | None:
    """A fact row's first occurrence on or after `day` (a series' next, a
    one-shot's own date); None for an unparseable anchor or one gone by."""
    try:
        anchor = _dt.date.fromisoformat(row["event_date"])
    except (TypeError, ValueError):
        return None
    return occurrence_from(anchor, row["recurrence"], day)


def _series_days(row, lo: _dt.date, hi: _dt.date, tz) -> list[_dt.date]:
    """A series row's occurrences in [lo, hi] (extract.occurrences). A LOOP
    series begins when it was told: a to-do cannot have been due before it
    existed, so "meds every day" said on Thursday has no missed Wednesday, and
    "every day at 9" said at 10 starts tomorrow (the push rule, `_timed`). A
    series that is not a loop (a birthday, a weekly standup) is a fact about
    the world and occurs from its anchor. [] for an unparseable anchor."""
    try:
        anchor = _dt.date.fromisoformat(row["event_date"])
    except (TypeError, ValueError):
        return []
    if row["is_loop"]:
        first = _dt.datetime.fromtimestamp(row["created_at"], tz).date()
        try:
            at = _dt.datetime.combine(first, _dt.time.fromisoformat(row["event_time"]), tz)
            if at.timestamp() <= row["created_at"]:
                first += _dt.timedelta(days=1)
        except (TypeError, ValueError):
            pass                                        # untimed: the told day counts
        lo = max(lo, first)
    return occurrences(anchor, row["recurrence"], lo, hi) if lo <= hi else []


def fts_query(text: str) -> str:
    """User text -> an FTS5 MATCH expression: every distinct word (er.words
    — any script, vowel signs kept) as a quoted string, OR-ed; the index's
    own tokenizer reads each one. Raw text is never passed through: an
    apostrophe or "?" is FTS5 syntax and crashes the query. '' = no words.
    The ONE builder fact and note retrieval share."""
    return " OR ".join('"' + w.replace('"', '""') + '"'
                       for w in dict.fromkeys(er.words(text)))


@dataclass
class PendingConfirm:
    mention: str
    entity_id: int          # the existing candidate to merge INTO (target)
    p: float
    dup_id: int             # the entity just created for this mention (source)


@dataclass
class PendingReference:
    """A mention that does not resolve to exactly one entity.

    Nothing has been created: the raw note waits unchanged until the user picks
    a candidate — or, when `allow_new`, says none of them fit and the mention
    names someone new. `kind` is what that someone would be created as.

    `suspected_new` / `conflict` shape the QUESTION, not the machinery: the
    note explicitly introduced a new same-named person, or the note contradicts
    a one-value relation the candidate already holds. Both are render-time
    context for the one immediate ask — the select flow never needs them, so
    neither is persisted (no schema change).
    """
    id: int
    note_id: int
    reference: str
    candidate_ids: list[int]
    kind: str = "person"
    allow_new: bool = True
    suspected_new: bool = False
    # {"relation", "existing_id", "claimed"} — the slot-holder contradiction
    conflict: dict | None = None
    # The reference is a bare pronoun ("she"): render "Who do you mean by 'she'?"
    # rather than "Which she?". allow_new is always False for a pronoun.
    pronoun: bool = False


@dataclass
class _Analysis:
    """One pass of reference analysis over an extraction.

    Either every mention is accounted for (`reference is None` — `bindings`
    names the entity for each mention that resolved to an existing one, and the
    rest are new), or the first unresolved mention is here with the slate to
    put in front of the user.
    """
    ext: Extraction
    bindings: dict[str, int]
    reference: str | None = None
    kind: str = "person"
    candidates: list[int] = field(default_factory=list)
    allow_new: bool = True
    suspected_new: bool = False
    conflict: dict | None = None
    pronoun: bool = False


@dataclass
class _Naming:
    """A note naming what the graph knew only by a description."""
    name: str
    kind: str
    held: list[int]                  # the placeholders it may be
    known_as: frozenset[str] = frozenset()    # plain words that describe it here
    sure: bool = True                # False: the words leave it open — ask


def _ordered_union(*id_lists: list[int]) -> list[int]:
    """Concatenate id lists, first occurrence wins. Order is the slate's order:
    the caller passes the best-ranked source first."""
    seen: set[int] = set()
    return [i for ids in id_lists for i in ids
            if i is not None and not (i in seen or seen.add(i))]


@dataclass
class PreparedNote:
    """The network-bound half of ingest, computed with NO DB access so it can run
    OUTSIDE the SQLite lock (CLAUDE.md: the lock guards SQLite only). Holds the
    extraction and the precomputed fact vectors (aligned by index with
    `extraction.facts`). `embed()` is microseconds today; after the Phase 2
    embedder swap it is a network call — the seam is here so that phase slots in
    without re-touching the lock discipline."""
    transcript: str
    ts: float
    extraction: Extraction
    fact_vecs: list[bytes]         # to_blob(embed(f.text)) per fact, in order
    note_vec: list[float]          # embed(transcript): the ER context vector (s_ctx)
    # Mentions the caller already resolved to ids (a one-tap touch names its
    # person by id): analysis starts from them and never re-scores them, and
    # defer_or_ingest re-checks each id under the lock.
    bindings: dict[str, int] = field(default_factory=dict)


class ParkedNote(NamedTuple):
    """What answering a parked note is prepared from: `prepare_note(*parked)`."""
    transcript: str
    ts: float
    extraction: Extraction | None


@dataclass(frozen=True)
class PushPolicy:
    """When pushes may go out, in the TENANT's local hours (config.briefing).
    Digests wait for `hour`; quiet hours [quiet_start, quiet_end) hold them —
    equal ends mean none. A reminder ignores both: the user chose its time."""
    hour: int = 8
    quiet_start: int = 22
    quiet_end: int = 7

    def quiet(self, hour: int) -> bool:
        a, b = self.quiet_start, self.quiet_end
        if a == b:
            return False
        return a <= hour < b if a < b else (hour >= a or hour < b)

    def digest_open(self, local: _dt.datetime) -> bool:
        return local.hour >= self.hour and not self.quiet(local.hour)

    def next_digest(self, now: float, tz) -> float | None:
        """When a NEW digest may next go out, in `tz`'s clock: today's opening
        when it has not come yet, else the next day's (a digest open now has
        just been claimed — what it holds changes by the day, never within
        it). Stepped over UTC quarter-hours, where every zone's local hours
        begin (DST included); None when the hours never open."""
        local = _dt.datetime.fromtimestamp(now, tz)
        open_now = self.digest_open(local)
        t = (now // PUSH_STEP_S + 1) * PUSH_STEP_S
        while t <= now + PUSH_SEARCH_S:
            at = _dt.datetime.fromtimestamp(t, tz)
            if self.digest_open(at) and (not open_now or at.date() > local.date()):
                return t
            t += PUSH_STEP_S
        return None

    def fingerprint(self, within_days: int) -> str:
        """The timing rules a stored push moment was computed under (with the
        release and the server's own zone, for tenants with none): when they
        change, every moment is recomputed (`db.reset_push_schedule`)."""
        from . import __version__
        return (f"{__version__}|{self.hour},{self.quiet_start},{self.quiet_end}|"
                f"{within_days}|{time.tzname}|{time.timezone}")


@dataclass
class DueItem:
    """One push: why (`reason`: date | reminder | meeting | followup |
    overdue | suggest), about whom, its precomputed headline, ≤3 facts (invariant 4),
    and for a suggestion the rhythm offered. `lead` says it in one line (a
    push); `title` over `detail` says the same on a card, where every distance
    and rule is still the server's to word (invariant 11)."""
    reason: str
    entity_id: int
    entity: str
    lead: str
    title: str
    detail: str
    facts: list[dict]
    every_days: int | None = None

    def as_dict(self) -> dict:
        out = {"reason": self.reason, "entity_id": self.entity_id,
               "entity": self.entity, "lead": self.lead,
               "title": self.title, "detail": self.detail,
               "briefing": self.facts}
        if self.every_days is not None:
            out["every_days"] = self.every_days
        return out


@dataclass
class ImportPlan:
    """The one note of a structured action — a history import, a circle tag:
    its transcript, what it says, the people already bound to it, and what
    was left out (and why)."""
    transcript: str
    extraction: Extraction
    bindings: dict[str, int]
    count: int
    skipped: dict[str, int]
    # Occurrences of the file's repeating meetings that are not happening, by
    # which series: (subject, first date, casefolded text) -> days.
    off: dict[tuple[int, str, str], list[str]] = field(default_factory=dict)


def _entity_id(name: str) -> int | None:
    """The id in "#<id>" — how a command names one entity exactly."""
    m = re.fullmatch(r"#(\d{1,18})", name.strip())
    return int(m[1]) if m else None


def _tag_name(row: sqlite3.Row) -> str:
    """An entity's name inside a tag transcript, whose grammar owns , and =."""
    return " ".join(re.sub("[,=]", " ", row["canonical_name"]).split()) or f"#{row['id']}"


def _attendee_key(attendee: dict) -> str:
    """An attendee's identity within one import: the email, else the name."""
    email = (attendee.get("email") or "").strip().lower()
    return email or " ".join((attendee.get("name") or "").split())


@dataclass
class PreparedImport:
    """A validated export dump plus a re-embedded vector per fact, computed with
    NO DB access so the (network) embedding runs OUTSIDE the lock — same seam as
    PreparedNote. `fact_vecs` is aligned by index with `payload["facts"]`."""
    payload: dict
    fact_vecs: list[bytes]


@dataclass
class PreparedContacts:
    """The network-bound half of a contact import — the ER context vector of
    every distinct name in the file — computed with NO DB access so the
    embedding runs OUTSIDE the lock. Same seam as PreparedNote/PreparedImport."""
    name_vecs: dict[str, list[float]]


def _norm_ident(channel: str, value: str) -> str | None:
    """Canonical phone/email for identity comparison, or None when the value
    carries no identity (blanks, short codes, channels that aren't unique).

    Phones compare by their last 10 digits so "+91 98765 43210" and
    "09876543210" are the same line; under 7 digits is a short code, not a
    person. A missed match costs at most a review line — never a wrong merge.
    """
    v = (value or "").strip()
    if channel == "email":
        return v.lower() or None
    if channel == "phone":
        digits = re.sub(r"\D", "", v)
        return digits[-10:] if len(digits) >= 7 else None
    return None


# The Idempotency-Key a client may send with a note: an opaque request id
# (the bot uses "<chat_id>:<message_id>"), unique per tenant.
MAX_CLIENT_KEY = 255


def check_client_key(key: str) -> str:
    """Validate an idempotency key: 1-MAX_CLIENT_KEY printable characters with
    no surrounding whitespace. One request has one spelling of its key."""
    if (not isinstance(key, str) or not key or key != key.strip()
            or not key.isprintable() or len(key) > MAX_CLIENT_KEY):
        raise ValueError(f"an idempotency key is 1-{MAX_CLIENT_KEY} printable "
                         f"characters without surrounding spaces")
    return key


class AccountConflict(Exception):
    """Two accounts asked to become one both hold memories. Merging two graphs
    would duplicate every entity or silently reconcile them (invariant 3), so
    a link joins an account only while one side is empty."""


class IdempotencyConflict(Exception):
    """An idempotency key was reused for a different request. Replaying the
    first request's answer would silently drop the second (an edited message
    keeps its message id); the client must send a new key."""


@dataclass(frozen=True)
class ClientRequest:
    """One client request, as idempotency sees it: its Idempotency-Key and a
    fingerprint of what it asked (route + payload). The key decides "seen
    before?"; the fingerprint decides "the SAME request?" — a reuse for another
    request is an IdempotencyConflict, never a replay."""
    key: str
    fingerprint: str

    @classmethod
    def of(cls, key: str | None, *parts: str | bytes | None) -> ClientRequest | None:
        """None without a key (an unkeyed request is never deduplicated);
        otherwise the validated key (ValueError) and a length-prefixed sha256
        of the parts, so ("ab", "c") and ("a", "bc") never collide."""
        if key is None:
            return None
        h = hashlib.sha256()
        for part in parts:
            raw = (b"" if part is None
                   else part.encode() if isinstance(part, str) else bytes(part))
            h.update(b"-" if part is None else b"+")
            h.update(len(raw).to_bytes(8, "big"))
            h.update(raw)
        return cls(check_client_key(key), h.hexdigest())


def _names_someone(name: str) -> bool:
    """A typed `name` can be what somebody or something is called: not blank,
    not "me", not "she", not "Arjun's wife"."""
    return bool(er.tokens(name)) and not (
        is_self_mention(name) or is_pronoun_mention(name) or is_role_phrase(name))


class Engine:
    def __init__(self, con: sqlite3.Connection, extractor, tenant_id: int,
                 embedder=None, media=None):
        self.con = con
        self.extractor = extractor
        # Owner of the photo FILES behind media rows (media.MediaStore). None =
        # no file side (tests, in-memory use): rows only, nothing on disk.
        self.media = media
        # Embedder is a swappable contract (invariant 6). Defaults to the lexical
        # hashing embedder so tests and offline use stay byte-identical.
        self.embedder = embedder or embed.HashEmbedder()
        self.tenant_id = tenant_id
        self.self_id = tenant_self_id(con, tenant_id)
        # Per-tenant IANA timezone; None = server-local (pinned tests unchanged).
        self.tz_name = tenant_tz(con, tenant_id)
        # The graph this engine was built against (see is_current).
        self.generation = self._read_generation()

    def _read_generation(self) -> int | None:
        return tenant_generation(self.con, self.tenant_id)

    def is_current(self) -> bool:
        """False once a wholesale rewrite (clear, restore, account deletion)
        ran after this engine was built: its SELF id and every id it planned
        with name a graph that no longer exists. A caller that released the
        DB lock between reading and writing checks this before writing."""
        return self._read_generation() == self.generation

    def _tzinfo(self):
        """Resolve the tenant's tzinfo, or None (server-local) — including when an
        unknown name somehow slipped past validation."""
        if not self.tz_name:
            return None
        try:
            return zoneinfo.ZoneInfo(self.tz_name)
        except Exception:                                          # noqa: BLE001
            return None

    def local_now(self, ts: float | None = None) -> _dt.datetime:
        """The tenant-tz-aware wall clock for 'now' (or ts).

        The single instant the synthesis Now: header renders its date, time and
        weekday from, so they can never disagree — a 23:59 UTC stamp is already
        tomorrow in Kolkata, and reading three separate clocks would split it
        across two days (invariant 17)."""
        ts = time.time() if ts is None else ts
        return _dt.datetime.fromtimestamp(ts, self._tzinfo())

    def today_date(self, ts: float | None = None) -> _dt.date:
        """The calendar date 'now' (or ts) falls on in the tenant's timezone."""
        return self.local_now(ts).date()

    def local_ymd(self, ts: float) -> str:
        """created_at -> 'yymmdd' in the tenant's timezone (slice rendering)."""
        return _dt.datetime.fromtimestamp(ts, self._tzinfo()).strftime("%y%m%d")

    def local_stamp(self, ts: float) -> str:
        """created_at -> 'yymmdd HH:MM' in the tenant's timezone.

        The saved stamp: when the user said it — the only clock same-day
        facts have ("reached mall" 10:29 vs "going shopping" 10:31), and
        what answers "when did I tell you that". event_date/event_time stay
        the *happened-at* time; this is the *recorded-at* time (invariant 17:
        both render in the tenant's calendar, never the server's)."""
        return _dt.datetime.fromtimestamp(
            ts, self._tzinfo()).strftime("%y%m%d %H:%M")

    def age_phrase(self, created_at: float, now_ts: float | None = None) -> str:
        """Coarse elapsed-time bucket since a fact was saved, precomputed for the
        synthesis prompt to copy — invariant 11 ("never let the model do date
        arithmetic") applied to the read path, the read-side twin of
        date_anchors. Buckets: 'just now' (<1m), then 'Nm ago' / 'Nh ago' /
        'Nd ago' in whichever unit fits.

        Rounded to the NEAREST unit, not floored: a fact saved 2h41m ago is
        "3h ago", not "2h ago" — flooring systematically undersells, worst in
        the day bucket where "1d 23h" would read "1d ago". A round that spills
        over (59m40s → 60m) promotes to the next unit ("1h ago") instead of
        printing an out-of-range count.

        Elapsed seconds only, so it is timezone-independent: a duration is
        absolute, and the tenant tz shapes the Now: header and local_stamp but
        never this. Clock skew (a future created_at) clamps to 'just now' rather
        than reporting a negative age."""
        now_ts = time.time() if now_ts is None else now_ts
        secs = max(0.0, now_ts - created_at)
        if secs < 60:
            return "just now"
        mins = round(secs / 60)
        if mins < 60:
            return f"{mins}m ago"
        hours = round(secs / 3600)
        if hours < 24:
            return f"{hours}h ago"
        return f"{round(secs / 86400)}d ago"

    def day_delta_phrase(self, date_iso: str,
                         today: _dt.date | None = None) -> str:
        """Coarse day-granular distance of a calendar date from today, for the
        synthesis prompt to copy — age_phrase's twin for the OTHER clock: that
        one buckets created_at (elapsed, tz-free), this one buckets an
        event_date in the tenant's calendar (invariant 17), and it must exist
        for the same reason (invariant 11: a window answer says "in 3w"
        because the line said so, never because the model subtracted dates).
        Both directions, same rounding style: days under two weeks, then
        weeks, then months (30.44-day mean, so "in 12mo" never misreads a
        year as 13 lunar months)."""
        d = _dt.date.fromisoformat(date_iso)
        today = self.today_date() if today is None else today
        n = (d - today).days
        if n == 0:
            return "today"
        if n == 1:
            return "tomorrow"
        if n == -1:
            return "yesterday"
        mag = abs(n)
        if mag < 14:
            count = f"{mag}d"
        elif mag < 61:
            count = f"{round(mag / 7)}w"
        else:
            count = f"{round(mag / 30.44)}mo"
        return f"in {count}" if n > 0 else f"{count} ago"

    # ---------------- conversational working memory ----------------
    def record_turn(self, question: str, answer: str,
                    scope: str | None = None) -> None:
        """Persist one Q/A exchange as context for short follow-ups
        ("how do you know?"). Session state, not graph: absent from /export,
        wiped by clear/import_graph (_WIPE_ORDER). `scope` is the resolved
        QueryScope JSON the answer was built from — what a follow-up inherits
        (the ids actually reasoned about), instead of re-detecting people over
        the answer's PROSE, where one chatty roster reply minted ten anchors."""
        self.con.execute(
            "INSERT INTO conversation_turn(tenant_id, question, answer,"
            " scope, created_at) VALUES(?,?,?,?,?)",
            (self.tenant_id, question, answer, scope, now()))
        self.con.commit()

    def recent_turns(self, limit: int = 3,
                     max_age_s: float = 1800.0) -> list[sqlite3.Row]:
        """Latest Q/A turns inside the follow-up window, oldest first.

        The TTL is enforced at read time (rows are cheap; a DELETE here would
        make a read path a writer): a question an hour after the exchange is
        a new conversation and must inherit nothing from the old one."""
        rows = self.con.execute(
            "SELECT question, answer, scope, created_at FROM conversation_turn "
            "WHERE tenant_id=? AND created_at>=? ORDER BY id DESC LIMIT ?",
            (self.tenant_id, time.time() - max_age_s, limit)).fetchall()
        return rows[::-1]

    def _extract(self, transcript: str, ts: float,
                 extraction: Extraction | None = None,
                 extract_from: str | None = None):
        """Extract, then funnel through the ONE normalization boundary so every
        extractor and every write path shares the same hygiene guards (B1/B5/B7/
        B11) — the read-path twin of invariant 11's date_anchors. tz is passed to
        the extractor only when set, so 2-arg test-double extractors stay
        compatible; normalize_extraction is pure, so it is safe outside the lock
        (invariant 16). `extract_from` is what the extractor reads when it is
        not the user's words (an elliptical correction, restated); the
        boundary still licenses against the transcript — the user's words —
        so a model-written sentence never licenses a model-written date."""
        tz = self._tzinfo()
        # An extraction the caller built (a touch, an import) carries dates
        # the engine parsed from structured data: licensed by construction.
        licensed = extraction is not None
        if extraction is None:          # a note the engine authored (a /tag)
            extraction = synthetic_extraction(transcript)
        if extraction is not None:      # built by the engine itself
            ext = extraction
        elif tz is not None:
            ext = self.extractor.extract(extract_from or transcript, ts, tz=tz)
        else:
            ext = self.extractor.extract(extract_from or transcript, ts)
        return normalize_extraction(ext, transcript, ts, tz,
                                    dates_licensed=licensed)

    def entity(self, entity_id: int) -> sqlite3.Row | None:
        """The row of an entity this tenant holds — THE read by id. None for
        an unknown one, another tenant's, or one the user forgot: an id a
        client still carries names nobody then."""
        return self.con.execute(
            "SELECT * FROM entity WHERE id=? AND tenant_id=? AND status<>'stale'",
            (entity_id, self.tenant_id)).fetchone()

    def _owns_entity(self, pid: int) -> bool:
        return self.entity(pid) is not None

    def _kind_of(self, entity_id: int) -> str | None:
        row = self.entity(entity_id)
        return None if row is None else row["kind"]

    def _owns_fact(self, fact_id: int) -> bool:
        return self.con.execute(
            "SELECT 1 FROM fact WHERE id=? AND tenant_id=?",
            (fact_id, self.tenant_id)).fetchone() is not None

    # ---------------- ingest ----------------
    def prepare_note(self, transcript: str, ts: float | None = None,
                     extraction: Extraction | None = None,
                     bindings: dict[str, int] | None = None,
                     extract_from: str | None = None) -> PreparedNote:
        """Extract + embed with NO DB access, so the network work happens OUTSIDE
        the lock (CLAUDE.md invariant). `ingest(prepared=...)` then runs entirely
        under the lock without any network I/O. An `extraction` the engine built
        itself skips the extractor but not the normalization boundary;
        `extract_from` is read instead of the transcript (see `_extract`) —
        the note, its provenance and its vector stay the user's words."""
        ts = now() if ts is None else ts
        ext = self._extract(transcript, ts, extraction, extract_from)
        # The note and its facts in ONE request: a semantic embedder is a
        # network round trip the user is waiting for.
        note_vec, *fact_vecs = self.embedder.embed_batch(
            [transcript, *(f.text for f in ext.facts)])
        vecs = [embed.to_blob(v) for v in fact_vecs]
        return PreparedNote(transcript, ts, ext, vecs, note_vec,
                            dict(bindings or {}))

    def touch_subject(self, entity_id: int) -> str:
        """The name a one-tap touch is filed under: an entity of this tenant,
        never SELF (the note-taker does not interact with themselves). Read
        under the lock, before prepare_touch runs outside it."""
        row = self.entity(entity_id)
        if row is None or row["kind"] == "self":
            raise ValueError(f"unknown entity: {entity_id}")
        if row["kind"] not in TOUCHABLE_KINDS:
            raise ValueError(f"{row['canonical_name']} is a {row['kind']}, "
                             f"not someone you talk to")
        return row["canonical_name"]

    def prepare_touch(self, entity_id: int, name: str, channel: str,
                      date: str | None = None,
                      ts: float | None = None) -> PreparedNote:
        """One tap ("📞 called Arjun") as the note that says it: a synthetic
        transcript and the interaction fact a note saying it would extract.
        So a touch has provenance, supersedes, splits, exports and passes the
        boundary (B13) like any note, through the one write path
        (defer_or_ingest). The mention is bound to `entity_id`, so no ER runs
        and a namesake is never asked about. NO DB access (`name` comes from
        touch_subject); a refusal is a ValueError, before anything is written."""
        if channel not in INTERACTIONS:
            raise ValueError(f"unknown channel {channel!r} — one of: "
                             + ", ".join(INTERACTIONS))
        ts = now() if ts is None else ts
        day = None
        if date is not None:
            day, _ = normalize_event(date, None)
            if day is None:
                raise ValueError(f"not a date: {date!r} (use YYYY-MM-DD)")
            if day > self.today_date(ts).isoformat():
                raise ValueError("a touch is something that happened — "
                                 f"{day} is in the future")
        ext = Extraction(facts=self._touch_facts(name, channel, [day]))
        return self.prepare_note(f"(logged: {INTERACTION_TEXT[channel]} {name})",
                                 ts, extraction=ext,
                                 bindings={self._reference_key(name): entity_id})

    @staticmethod
    def _touch_facts(name: str, channel: str, days) -> list[FactOut]:
        """The fact a note saying "I called Arjun (on D)" extracts — one per
        day. The touch's ONE shape: a tap, an imported chat history."""
        return [FactOut(name, INTERACTION_TEXT[channel], "evt", event_date=d,
                        interaction=channel) for d in days]

    # ---------------- history imports (calendar, chat) ----------------
    # An import is ONE note carrying many facts whose people are already
    # bound (`ImportPlan.bindings`), so it goes through the one write path —
    # prepare_note outside the lock (one embedding batch for the file),
    # defer_or_ingest under it — never asks "which Arjun?", and re-importing
    # the same file writes nothing new (a fact already stored is skipped).

    def calendar_events(self, text: str) -> dict:
        """An .ics export's events in this tenant's clock and import window
        (`importer.ics_events`). NO DB access — it runs outside the lock."""
        from .importer import ics_events
        return ics_events(text, self._tzinfo(), self.today_date(),
                          IMPORT_HISTORY_DAYS, CALENDAR_AHEAD_DAYS)

    def plan_calendar(self, events: list[dict], entries: list[dict],
                      entity_ids: list[int | None], source: str) -> "ImportPlan":
        """Calendar events (importer.ics_events, already in the tenant's clock)
        as one note's facts. `entries`/`entity_ids` are the attendees as
        import_contacts resolved them (an email is a hard identifier), in the
        same order. Each meeting is an `evt` fact about its first attendee
        with the rest as participants; a past one is a touch (`video` when it
        was online, else `met` — B13 drops it from a future one). SELF never
        attends its own meetings; an event nobody else is left in, or one
        already stored, is skipped. A repeating one is one series (never a
        touch); the days it is off travel as `ImportPlan.off`, those of a
        series stored by an earlier import included."""
        who = {_attendee_key(e): pid for e, pid in zip(entries, entity_ids)
               if pid is not None and pid != self.self_id}
        known = self._dated_facts([e["date"] for e in events])
        facts, bindings, skipped = [], {}, {"no one else": 0, "already saved": 0}
        off: dict[tuple[int, str, str], list[str]] = {}
        for ev in events:
            people = list(dict.fromkeys(
                k for k in (_attendee_key(a) for a in ev["attendees"]) if k in who))
            if not people:
                skipped["no one else"] += 1
                continue
            text = ev["summary"] or "meeting"
            key = (who[people[0]], ev["date"], text.casefold())
            if ev["off"]:
                off[key] = ev["off"]
            if key in known:
                skipped["already saved"] += 1
                continue
            known.add(key)
            for k in people:
                bindings[self._reference_key(k)] = who[k]
            facts.append(FactOut(
                people[0], text, "evt", event_date=ev["date"],
                event_time=ev.get("time"),
                recurrence=ev["recurrence"],
                interaction="video" if ev["online"] else "met",
                participants=[FactParticipantOut(k) for k in people[1:]]))
        return ImportPlan(f"(calendar import: {source}; {len(facts)} events)",
                          Extraction(facts=facts), bindings, len(facts), skipped,
                          off)

    def settle_off(self, plan: "ImportPlan", now: float | None = None) -> None:
        """The days a stored series is not happening, once the plan is written:
        each is a `moved` occurrence — off the calendar, no push. Idempotent."""
        now = time.time() if now is None else now
        if not plan.off:
            return
        for r in self._series_facts():
            for day in plan.off.get((r["entity_id"], r["event_date"],
                                     r["text"].casefold()), ()):
                self._settle(r["id"], day, now, "moved")
        self.con.commit()

    def _series_facts(self) -> list[sqlite3.Row]:
        """The live repeating facts (fact_dated, one seek per rule)."""
        return self.con.execute(
            "SELECT id, entity_id, event_date, text FROM fact WHERE tenant_id=? "
            f"AND status='active' AND recurrence IN ({','.join('?' * len(RECURRENCES))}) "
            "AND event_date IS NOT NULL", (self.tenant_id, *RECURRENCES)).fetchall()

    def _dated_facts(self, dates) -> set[tuple[int, str, str]]:
        """(subject, date, casefolded text) of the live dated facts across
        `dates`' span, and of every live series — reads on fact_dated."""
        dates = sorted(d for d in dates if d)
        if not dates:
            return set()
        rows = self.con.execute(
            "SELECT entity_id, event_date, text FROM fact WHERE tenant_id=? "
            "AND status='active' AND recurrence IS NULL "
            "AND event_date IS NOT NULL AND event_date BETWEEN ? AND ?",
            (self.tenant_id, dates[0], dates[-1])).fetchall()
        return {(r["entity_id"], r["event_date"], r["text"].casefold())
                for r in [*rows, *self._series_facts()]}

    def plan_circle(self, members: list[str], member_ids: list[int],
                    circle: str | None, circle_id: int | None) -> "ImportPlan":
        """People put in a circle, as the note that says it (`tag_transcript`).
        A typed name resolves, and asks, like any note's; an id — `member_ids`,
        `circle_id`, or "#<id>" where a name goes — is who was tapped, bound
        already: two people of one name are two members, and nobody is asked
        about. ValueError for what cannot be in a circle, LookupError for an
        id that is not this tenant's."""
        if (circle is None) == (circle_id is None):
            raise ValueError("tag: one circle, by name or by id")
        typed = [_entity_id(m) or m for m in members]
        said, shown, bindings = [], [], {}
        for who in dict.fromkeys([*typed, *member_ids]):
            if isinstance(who, str):
                name = mention = " ".join(who.split())
            else:
                row = self.entity(who)
                if row is None:
                    raise LookupError(f"unknown entity: #{who}")
                if row["kind"] not in MEMBER_KINDS:
                    raise ValueError(f"{row['canonical_name']} is not a person — "
                                     "a circle is of people")
                name, mention = _tag_name(row), "me"
                if who != self.self_id:
                    mention = f"#{who}"
                    bindings[mention] = who
            shown.append(name)
            said.append(mention)
        group = " ".join((circle or "").split())
        circle_id = circle_id or _entity_id(group)
        named = group
        if circle_id is not None:
            if self._kind_of(circle_id) != "group":
                raise LookupError(f"unknown circle: #{circle_id}")
            group, named = f"#{circle_id}", _tag_name(self.entity(circle_id))
            bindings[group] = circle_id
        return ImportPlan(tag_transcript(shown, named),
                          tag_extraction(said, group, known=bindings),
                          bindings, len(said), {})

    def plan_history(self, entity_id: int, channel: str, days,
                     source: str, now: float | None = None) -> "ImportPlan":
        """A conversation history (the DAYS someone was in touch — never what
        was said) as one note of touches: the last IMPORT_HISTORY_DAYS, one
        per day, skipping days already logged on that channel — so the
        last-talked and rhythm features work from the first day."""
        if channel not in INTERACTIONS:
            raise ValueError(f"unknown channel {channel!r}")
        name = self.touch_subject(entity_id)
        today = self.today_date(now)
        lo = (today - _dt.timedelta(days=IMPORT_HISTORY_DAYS)).isoformat()
        have = {r["event_date"] for r in self._touch_rows([entity_id])
                if r["interaction"] == channel}
        window = sorted({d for d in days if lo <= d <= today.isoformat()})
        new = [d for d in window if d not in have]
        skipped = {"already saved": len(window) - len(new),
                   "out of range": len(set(days)) - len(window)}
        return ImportPlan(
            f"(chat import: {source}; {INTERACTION_TEXT[channel]} {name} "
            f"on {len(new)} days)",
            Extraction(facts=self._touch_facts(name, channel, new)),
            {self._reference_key(name): entity_id}, len(new), skipped)

    def resolve_partner(self, partner: str, note_vec: list[float] | None = None
                        ) -> tuple[str, int | None, list[int]]:
        """Who an exported chat is with, as the read path resolves a name
        (bind / ask / new — never parks): a phone number (WhatsApp names an
        unsaved contact by it) by the contact identifier, else the name
        through resolve_lookup."""
        key = _norm_ident("phone", partner) \
            if re.fullmatch(r"[+\d\s().-]{7,}", partner.strip()) else None
        if key is None:
            return self.resolve_lookup(partner, note_vec=note_vec)
        holders = sorted({r["entity_id"] for r in self.con.execute(
            "SELECT entity_id, value FROM contact WHERE tenant_id=? "
            "AND channel='phone' AND status='active'", (self.tenant_id,))
            if _norm_ident("phone", r["value"]) == key})
        if len(holders) == 1:
            return self.BIND, holders[0], []
        return (self.ASK, None, holders) if holders else (self.NEW, None, [])

    def _new_note(self, transcript: str, ts: float,
                  request: ClientRequest | None = None,
                  revises_note_id: int | None = None) -> int:
        """The one note INSERT of the write path. A keyed note is unique per
        tenant (note_client_key), so the database itself refuses a second note
        for one client request; its fingerprint is what a later reuse of the
        key is checked against."""
        return self.con.execute(
            "INSERT INTO note(tenant_id, raw_transcript, created_at, client_key, "
            "client_fingerprint, revises_note_id) VALUES(?,?,?,?,?,?)",
            (self.tenant_id, transcript, ts,
             None if request is None else request.key,
             None if request is None else request.fingerprint,
             revises_note_id)).lastrowid

    def note_for_key(self, client_key: str | None) -> sqlite3.Row | None:
        """The note a request with this idempotency key wrote, or None. One
        index search on note_client_key."""
        if client_key is None:
            return None
        return self.con.execute(
            "SELECT id, raw_transcript, client_fingerprint, client_receipt, "
            "revises_note_id FROM note WHERE tenant_id=? AND client_key=?",
            (self.tenant_id, client_key)).fetchone()

    def replay_note(self, request: ClientRequest | None) -> dict | None:
        """The result of the note an earlier request with this idempotency key
        wrote, or None (no key, or a request not seen before). A key reused for
        a different request raises IdempotencyConflict — replaying the first
        answer would drop the second request without a word.

        A note's receipt is a provenance read (note_writeset), so a retry is
        answered from the note's CURRENT state rather than a stored response: a
        note parked on a question still pending replays that question (same
        reference id — no second pending row); one answered since replays what
        it saved. What a replay cannot recover: the ask's render-only context
        (suspected_new/conflict, never persisted — the question itself and its
        candidates are). A request whose outcome is NOT provenance (a
        correction) stored it as the note's receipt: that replays verbatim."""
        if request is None:
            return None
        row = self.note_for_key(request.key)
        if row is None:
            return None
        if row["client_fingerprint"] not in (None, request.fingerprint):
            # NULL = a note keyed before fingerprints were recorded (v3): its
            # payload is unknown, so the key alone has to stand for it.
            raise IdempotencyConflict(
                "already used for a different request — send a new key")
        nid = row["id"]
        base = {"note_id": nid, "replayed": True,
                "transcript": row["raw_transcript"],
                "revises_note_id": row["revises_note_id"]}
        if row["client_receipt"] is not None:
            return {**base, "receipt": json.loads(row["client_receipt"])}
        ref = self.con.execute(
            "SELECT id, reference, kind, candidate_ids FROM pending_reference "
            "WHERE note_id=? AND tenant_id=? AND status='pending' "
            "ORDER BY id DESC LIMIT 1", (nid, self.tenant_id)).fetchone()
        pending = None if ref is None else self._parked(ref, nid)
        return {**base, "pending_confirms": [], "pending_reference": pending}

    def _parked(self, ref: sqlite3.Row, note_id: int) -> PendingReference:
        """A stored question, rebuilt as it was asked (a replay, the Review
        list). Not recoverable: the render-only suspected_new/conflict."""
        pronoun = is_pronoun_mention(ref["reference"])
        return PendingReference(
            ref["id"], note_id, ref["reference"],
            [i for i in json.loads(ref["candidate_ids"]) if self._owns_entity(i)],
            ref["kind"], pronoun=pronoun,
            # the same rule the ask was built with: a role phrase or a
            # pronoun can only mean someone the graph already holds
            allow_new=not (pronoun or self._is_role_reference(ref["reference"])))

    def open_questions(self, limit: int = OPEN_QUESTIONS_CAP
                       ) -> list[tuple[PendingReference, str]]:
        """Every note still waiting on "which X did you mean?", newest first,
        with its transcript — the Review screen. A chip that scrolled away in
        a chat is still answerable here, through the same select path. One
        seek on pending_reference_tenant, at most `limit` rows."""
        asked = [(self._parked(r, r["note_id"]), r["raw_transcript"])
                 for r in self.con.execute(
                    "SELECT r.id, r.note_id, r.reference, r.kind, r.candidate_ids, "
                    "n.raw_transcript FROM pending_reference r "
                    "JOIN note n ON n.id=r.note_id WHERE r.tenant_id=? "
                    "AND r.status='pending' ORDER BY r.id DESC LIMIT ?",
                    (self.tenant_id, max(1, min(int(limit), OPEN_QUESTIONS_CAP))))]
        # "She" whose every candidate was merged away or forgotten since has
        # no answer left to tap.
        return [(ref, text) for ref, text in asked if ref.candidate_ids or ref.allow_new]

    # ---------------- "are these two the same person?" ------------------------
    def _ask_same_person(self, a: int, b: int, reason: str, ts: float,
                         status: str = "open") -> None:
        """Keep one pair's question — the ONE writer of `same_person`. A pair
        already asked (or answered "different") is not asked again; a person
        and themselves is no question, nor is SELF (never merged). The caller
        owns the transaction."""
        if a != b and self.self_id not in (a, b):
            self.con.execute(
                "INSERT OR IGNORE INTO same_person(tenant_id, entity_a, entity_b, "
                "reason, status, created_at) VALUES(?,?,?,?,?,?)",
                (self.tenant_id, min(a, b), max(a, b), reason, status, ts))

    def _repoint_same_person(self, dup_id: int, target_id: int) -> None:
        """A merge: questions about the dup are about the target now, and the
        one it answers is gone. An index seek per end."""
        rows = self.con.execute(
            "SELECT * FROM same_person WHERE tenant_id=? AND entity_a=? "
            "UNION SELECT * FROM same_person WHERE tenant_id=? AND entity_b=?",
            (self.tenant_id, dup_id) * 2).fetchall()
        for r in rows:
            self.con.execute("DELETE FROM same_person WHERE id=?", (r["id"],))
            other = r["entity_b"] if r["entity_a"] == dup_id else r["entity_a"]
            self._ask_same_person(target_id, other, r["reason"], r["created_at"],
                                  r["status"])

    def same_person_questions(self, limit: int = OPEN_QUESTIONS_CAP
                              ) -> tuple[list[dict], int]:
        """The open pairs, oldest first, and how many there are: each side as
        a candidate chip describes it plus its contact details — what tells
        two cards apart (invariant 3: answerable without opening the DB)."""
        def side(eid: int) -> dict:
            return {**self.describe_entity(eid),
                    "contacts": [c["value"] for c in self.contacts(eid, 2)]}
        # A pair with someone put away or forgotten is no question any more.
        pairs = ("FROM same_person s JOIN entity a ON a.id=s.entity_a "
                 "JOIN entity b ON b.id=s.entity_b WHERE s.tenant_id=? "
                 "AND s.status='open' AND a.status='active' AND b.status='active'")
        rows = self.con.execute(
            f"SELECT s.id, s.entity_a, s.entity_b, s.reason {pairs} "
            "ORDER BY s.id LIMIT ?",
            (self.tenant_id, max(1, min(int(limit), OPEN_QUESTIONS_CAP)))).fetchall()
        total = self.con.execute(
            f"SELECT count(*) {pairs}", (self.tenant_id,)).fetchone()[0]
        return [{"id": r["id"], "reason": r["reason"], "a": side(r["entity_a"]),
                 "b": side(r["entity_b"])} for r in rows], total

    def answer_same_person(self, question_id: int, same: bool) -> dict:
        """The user's answer: the same person — merge the newer card into the
        older (`merge_entity`, which keeps every fact and name) — or two
        people, remembered so the pair is never asked again. LookupError for a
        question that is not open (answered, merged away, another tenant's)."""
        row = self.con.execute(
            "SELECT entity_a, entity_b FROM same_person WHERE id=? AND tenant_id=? "
            "AND status='open'", (question_id, self.tenant_id)).fetchone()
        if row is None:
            raise LookupError(f"no open question: {question_id}")
        if same:
            self.merge_entity(row["entity_b"], row["entity_a"])
        else:
            self.con.execute("UPDATE same_person SET status='different' WHERE id=?",
                             (question_id,))
            self.con.commit()
        return {"same": same, "entity_id": row["entity_a"],
                "name": self.describe_entity(row["entity_a"])["name"]}

    def record_receipt(self, note_id: int | None, receipt: dict) -> None:
        """Keep the answer of a keyed request whose outcome is not provenance
        (a correction: which facts it retracted, which it asks about), so a
        retry replays it instead of correcting twice. Unkeyed notes keep none."""
        if note_id is None:
            return
        self.con.execute(
            "UPDATE note SET client_receipt=? WHERE id=? AND tenant_id=? "
            "AND client_key IS NOT NULL",
            (json.dumps(receipt, sort_keys=True), note_id, self.tenant_id))
        self.con.commit()

    def _retire_revised(self, revised_id: int, note_id: int) -> None:
        """An edited message replaces what its earlier version said: every row
        the revised note — and any earlier edit of it — still holds active is
        retired. Append-only (invariant 1): facts, gifts and contacts flip
        stale, edges flip stale with `retracted_note_id` = the edit, an
        unanswered question is closed, and a name it declared is taken back
        (`_drop_name`); nothing is deleted, and
        note.revises_note_id answers "why". What the edit restates comes back
        as a fresh row (a contact is revived: `_write_contact`).

        Runs BEFORE the edit is analyzed: the old wording must not contradict
        its own replacement (a job named in both versions would otherwise ask
        "job change, or a different Arjun?") nor be a pronoun's antecedent.
        No commit: the edit's park/ingest commits it, so a failure rolls the
        retirement back with the rest."""
        tid = self.tenant_id
        chain = ("WITH RECURSIVE chain(id) AS (SELECT ? UNION "
                 "SELECT n.id FROM note n JOIN chain c ON n.revises_note_id=c.id "
                 "WHERE n.tenant_id=?) ")
        self.con.execute(
            chain + "UPDATE fact SET status='stale' WHERE tenant_id=? "
            "AND status='active' AND source_note_id<>? "
            "AND source_note_id IN (SELECT id FROM chain)",
            (revised_id, tid, tid, note_id))
        self.con.execute(
            chain + "UPDATE edge SET status='stale', retracted_note_id=? "
            "WHERE tenant_id=? AND status='active' AND source_note_id<>? "
            "AND source_note_id IN (SELECT id FROM chain)",
            (revised_id, tid, note_id, tid, note_id))
        for table in ("gift", "contact"):
            self.con.execute(
                chain + f"UPDATE {table} SET status='stale' WHERE tenant_id=? "
                "AND status='active' AND source_note_id<>? "
                "AND source_note_id IN (SELECT id FROM chain)",
                (revised_id, tid, tid, note_id))
        for r in self.con.execute(
                chain + "SELECT entity_id, name FROM alias WHERE tenant_id=? "
                "AND source_note_id IN (SELECT id FROM chain) "
                "AND source_note_id<>? AND +status='active'",
                (revised_id, tid, tid, note_id)).fetchall():
            self._drop_name(r["entity_id"], r["name"], note_id)
        self.con.execute(
            chain + "UPDATE pending_reference SET status='completed' "
            "WHERE tenant_id=? AND status<>'completed' AND note_id<>? "
            "AND note_id IN (SELECT id FROM chain)",
            (revised_id, tid, tid, note_id))

    def ingest(self, transcript: str, auto_confirm: bool = True,
               note_id: int | None = None, extraction: Extraction | None = None,
               bindings: dict[str, int] | None = None,
               prepared: PreparedNote | None = None,
               completions: list[int] | None = None,
               about: list[int] | None = None,
               ) -> list[PendingConfirm]:
        """Store note, extract, resolve people, persist facts/edges.

        Gray-zone resolutions: if auto_confirm, treat as match (demo mode);
        otherwise returned to caller to render a confirm chip.

        `prepared` carries a pre-extracted, pre-embedded note so ingest performs
        zero network I/O (it can run under the DB lock). When absent, ingest
        extracts and embeds inline — every existing caller/test stays unchanged.

        `completions`, when supplied, is an out-collector the write-receipt
        reads: the ids of facts the extraction marked `done` (B17) — a
        render-time signal, never stored, that the receipt turns into "tick
        off this open loop?" (`loops_done_by`). `about` likewise collects who
        and what the note named, so a note that only restates what is already
        on record can say so instead of "nothing worth saving".
        """
        if prepared is not None:
            ts, ext = prepared.ts, prepared.extraction
            fact_vecs, note_vec = prepared.fact_vecs, prepared.note_vec
        else:
            ts = now()
            ext = extraction or self._extract(transcript, ts)
            fact_vecs, note_vec = None, None       # er.resolve embeds inline (offline default)
        if note_id is None:
            note_id = self._new_note(transcript, ts)
        bindings = bindings or {}
        er_since = self._er_mark()        # what this write scores is this note's

        pending: list[PendingConfirm] = []
        pid_of: dict[str, int] = {}

        for ent in ext.entities:
            if is_pronoun_mention(ent.mention):
                # A pronoun is never an entity — resolved to a recent person
                # below, or dropped. Skipping here is the first half of the
                # "never mint a 'she' node" guarantee.
                continue
            if is_self_mention(ent.mention):
                # Never create a node for the user (invariant 10); aliases stated
                # for "user" (e.g. own name) land on the reserved SELF row.
                for a in ext.aliases.get(ent.mention, []):
                    if a and not is_self_mention(a):
                        self._apply_alias(self.self_id, a, note_id)
                continue
            kind = ent.kind if ent.kind in KINDS else "person"
            bound = bindings.get(self._reference_key(ent.mention))
            if bound is not None:
                # Already settled — by reference analysis, or by the user
                # answering a parked question. Do not re-score it.
                pid_of[ent.mention] = bound
                self._learn_name(bound, ent.mention, note_id, known_as=frozenset(
                    own_spelling(noun, kind).casefold() for noun in
                    map(own_noun, ext.aliases.get(ent.mention, [])) if noun))
            else:
                r = er.resolve(self.con, ent.mention, transcript, kind, self.tenant_id,
                               embedder=self.embedder, note_vec=note_vec)
                if r.decision == "match" or (r.decision == "confirm" and auto_confirm):
                    pid_of[ent.mention] = r.entity_id
                    er.add_alias(self.con, r.entity_id, ent.mention, self.tenant_id)
                elif r.decision == "confirm":
                    # Only reachable for a caller that asked to ingest an
                    # unresolved note anyway (auto_confirm=False, e.g. the CLI).
                    # The server path resolves first and never lands here.
                    dup = er.create_entity(self.con, ent.mention, kind, self.tenant_id)
                    pid_of[ent.mention] = dup
                    pending.append(PendingConfirm(ent.mention, r.entity_id, r.p, dup))
                else:
                    pid_of[ent.mention] = er.create_entity(
                        self.con, ent.mention, kind, self.tenant_id)
            for a in ext.aliases.get(ent.mention, []):
                self._apply_alias(pid_of[ent.mention], a, note_id)

        # Pronouns resolve HERE — after the entity loop, so a person this note
        # just introduced ("Met Priya. She's a doctor") is available in pid_of.
        # Whatever still cannot be placed is stripped from the rows below, so no
        # write path mints a 'she' node. On the /notes path analysis pre-bound
        # the resolvable ones; this is their safety net and the sole mechanism
        # for the correction/CLI path.
        self._bind_and_strip_pronouns(ext, bindings, pid_of)
        self._fold_placeholders(ext, transcript, bindings, pid_of)

        # Role-phrase references ("Arjun's daughter") are resolved HERE, never in
        # the entity loop above: normalize_extraction (B1) demotes them from
        # ext.entities so they can never mint a literal descriptor node whose
        # tokens poison every later "Arjun" (invariant 10). For each, take the
        # holder the analysis phase bound, else the base's lone related holder,
        # else an anonymous person materialized and joined by the right edge —
        # then apply any declared alias, so "Arjun's daughter is Nisha" renames
        # the placeholder in place. Runs after the entity loop so a base named
        # THIS note is in pid_of, and before facts/edges so both attach to her.
        for mention, _, _ in self._extraction_references(ext):
            if is_self_mention(mention) or not self._is_role_reference(mention):
                continue
            key = self._reference_key(mention)
            holder = bindings.get(key)
            if holder is None:
                holder = next((pid for m, pid in pid_of.items()
                               if self._reference_key(m) == key), None)
            if holder is None:
                holder = self._materialize_role_endpoint(
                    mention, pid_of, bindings, note_id, ts,
                    named=next((pid_of[a] for a in ext.aliases.get(mention, [])
                                if a in pid_of), None))
            if holder is None:
                continue
            pid_of[mention] = holder
            for a in ext.aliases.get(mention, []):
                self._apply_alias(holder, a, note_id)

        for fi, f in enumerate(ext.facts):
            # Facts about the note-taker attach to the ONE reserved SELF row —
            # never to a newly created "speaker"/"I" node (invariant 10). This is
            # what makes "my name is Ameer" storable, and therefore correctable.
            pid = self._edge_endpoint(f.person, pid_of, transcript, bindings,
                                      note_vec=note_vec)
            date, time_ = normalize_event(f.event_date, f.event_time)
            recur = f.recurrence if date else None     # B18's vocabulary
            fid = self._insert_fact(pid, f, date, time_, recur, note_id, ts)
            if f.done and completions is not None:
                completions.append(fid)
            vec = (fact_vecs[fi] if fact_vecs is not None
                   else embed.to_blob(self.embedder.embed(f.text)))
            self.con.execute(
                "INSERT INTO fact_vec(fact_id, tenant_id, embedding) VALUES(?,?,?)",
                (fid, self.tenant_id, vec))
            # A fact has one compatibility primary subject plus zero or more
            # additional participants. The primary is recorded here too, so a
            # fresh database has one uniform participant representation without
            # rewriting old fact rows.
            self.con.execute(
                "INSERT INTO fact_participant(tenant_id,fact_id,entity_id,role,"
                "source_note_id,created_at) VALUES(?,?,?,?,?,?)",
                (self.tenant_id, fid, pid, "subject", note_id, ts))
            participant_ids = {pid}
            for participant in f.participants:
                participant_id = self._fact_participant_endpoint(
                    participant.person, pid_of, transcript, bindings, note_vec=note_vec)
                if participant_id in participant_ids:
                    continue
                participant_ids.add(participant_id)
                self.con.execute(
                    "INSERT INTO fact_participant(tenant_id,fact_id,entity_id,role,"
                    "source_note_id,created_at) VALUES(?,?,?,?,?,?)",
                    (self.tenant_id, fid, participant_id, participant.role,
                     note_id, ts))

        for e in ext.edges:
            pa = self._edge_endpoint(e.a, pid_of, transcript, bindings, note_vec=note_vec)
            pb = self._edge_endpoint(e.b, pid_of, transcript, bindings, note_vec=note_vec)
            if pa == pb:                       # self-loop: extraction noise
                continue
            rel = normalize_relation(e.relation)
            if rel in FUNCTIONAL_RELATIONS:
                # One-value relation: the asserted target replaces any other —
                # flip stale with provenance, never DELETE (invariant 1). The
                # identity question, when one existed, was already settled by
                # the analysis phase's conflict ask; by the time a note reaches
                # ingest the subject IS this entity, so a divergent old value
                # is a contradiction, exactly as correct.py treats it.
                self._supersede_functional(pa, pb, rel, note_id)
            if ROLE_WALK.get(rel) == "either" and self.con.execute(
                    "SELECT 1 FROM edge WHERE entity_a=? AND entity_b=? "
                    "AND relation=? AND +tenant_id=?",
                    (pb, pa, rel, self.tenant_id)).fetchone():
                pa, pb = pb, pa                # "A spouse B" IS "B spouse A"
            attrs = clean_edge_attrs(e.attrs)
            cur = self.con.execute(
                "INSERT OR IGNORE INTO edge(tenant_id, entity_a, entity_b, relation, attrs,"
                "source_note_id, created_at) VALUES(?,?,?,?,?,?,?)",
                (self.tenant_id, pa, pb, rel,
                 json.dumps(attrs, sort_keys=True) if attrs else None,
                 note_id, ts))
            if cur.rowcount == 0:
                # UNIQUE(entity_a,entity_b,relation) collided. If the row is
                # stale (retracted once), the note re-asserts it: revive by
                # status flip — "remarried", "moved back". First sighting still
                # wins on attrs/provenance; an already-active row is untouched.
                self.con.execute(
                    "UPDATE edge SET status='active', retracted_note_id=NULL "
                    "WHERE tenant_id=? AND entity_a=? AND entity_b=? "
                    "AND relation=? AND status='stale'",
                    (self.tenant_id, pa, pb, rel))

        for c in ext.contacts:
            if is_self_mention(c.person):
                continue
            pid = self._edge_endpoint(c.person, pid_of, transcript, bindings,
                                      note_vec=note_vec)
            self._write_contact(pid, c.channel, c.value, note_id, ts)

        for g in ext.gifts:
            if is_self_mention(g.person):
                continue
            pid = self._edge_endpoint(g.person, pid_of, transcript, bindings,
                                      note_vec=note_vec)
            date, _ = normalize_event(g.event_date)
            self.con.execute(
                "INSERT INTO gift(tenant_id, entity_id, item, direction, occasion, event_date,"
                "source_note_id, created_at) VALUES(?,?,?,?,?,?,?,?)",
                (self.tenant_id, pid, g.item.strip(),
                 g.direction if g.direction in ("given", "received") else "given",
                 g.occasion, date, note_id, ts))

        self._bring_back((*pid_of.values(), *bindings.values()))
        if about is not None:
            about += dict.fromkeys(pid for pid in pid_of.values() if pid != self.self_id)
        self._stamp_er_log(note_id, er_since)
        self.con.commit()
        return pending

    def _write_contact(self, entity_id: int, channel: str, value: str,
                       note_id: int, ts: float) -> None:
        """The one contact write of ingest and contact import. A channel the
        entity already holds is not duplicated (UNIQUE); one retired since (an
        edited message took it back) is revived by status flip — the edge
        rule: first sighting keeps its provenance."""
        channel = channel if channel in CHANNELS else "other"
        value = value.strip()
        cur = self.con.execute(
            "INSERT OR IGNORE INTO contact(tenant_id, entity_id, channel, value,"
            "source_note_id, created_at) VALUES(?,?,?,?,?,?)",
            (self.tenant_id, entity_id, channel, value, note_id, ts))
        if cur.rowcount == 0:
            self.con.execute(
                "UPDATE contact SET status='active' WHERE tenant_id=? "
                "AND entity_id=? AND channel=? AND value=? AND status='stale'",
                (self.tenant_id, entity_id, channel, value))

    def _edge_endpoint(self, mention: str, pid_of: dict[str, int],
                       transcript: str, bindings: dict[str, int] | None = None,
                       note_vec: list[float] | None = None) -> int:
        """The entity a row of this note names -> its id. 'my'/'me'/'user' is the reserved SELF
        node — the one place self-reference is meaningful (invariant 10):
        'Rashid is my flatmate' becomes an edge SELF-flatmate-Rashid, which is
        what makes 'friend of a friend' chains traversable from you."""
        if is_self_mention(mention):
            return self.self_id
        if bindings and (pid := bindings.get(self._reference_key(mention))) is not None:
            return pid
        if mention in pid_of:
            return pid_of[mention]
        return self._resolve_or_create(mention, transcript, note_vec=note_vec)

    def _insert_fact(self, pid: int, f: FactOut, date: str | None,
                     time_: str | None, recur: str | None, note_id: int,
                     ts: float) -> int:
        """Ingest's fact row: an extracted claim, already normalized."""
        return self.con.execute(
            "INSERT INTO fact(tenant_id,entity_id,text,category,event_date,event_time,"
            "recurrence,is_loop,supersedes_fact_id,source_note_id,created_at,"
            "interaction) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (self.tenant_id, pid, f.text, f.category, date, time_, recur,
             int(f.is_loop), None, note_id, ts, f.interaction)).lastrowid

    def _fact_participant_endpoint(self, mention: str, pid_of: dict[str, int],
                                   transcript: str,
                                   bindings: dict[str, int] | None = None,
                                   note_vec: list[float] | None = None) -> int:
        """Resolve a shared-fact participant using the same guards as edges."""
        return self._edge_endpoint(mention, pid_of, transcript, bindings, note_vec=note_vec)

    def _resolve_or_create(self, mention: str, ctx: str, kind: str = "person",
                           note_vec: list[float] | None = None) -> int:
        r = er.resolve(self.con, mention, ctx, kind, self.tenant_id,
                       embedder=self.embedder, note_vec=note_vec)
        if r.entity_id is not None and r.decision in ("match", "confirm"):
            self._bring_back([r.entity_id])
            return r.entity_id
        return er.create_entity(self.con, mention, kind, self.tenant_id)

    # ---------------- reference disambiguation ----------------
    # Possessive mentions ("Disha's dad", "Zoho's employee", "Arjun's best
    # friend") match extract.ROLE_REF — the single shared regex, imported so the
    # extractor boundary (demotion) and the resolver stay in lockstep.

    @staticmethod
    def _reference_key(mention: str) -> str:
        return " ".join(mention.strip().casefold().split())

    def _exact_candidates(self, mention: str, kind: str = "person") -> list[int]:
        """Exact aliases are intentionally handled before ER scoring.

        A same-name collision has no safe score-based winner: the user must
        choose which canonical entity the utterance refers to.
        """
        # Driven from alias so the (tenant_id, lower(name)) index answers it;
        # entity-first scans every entity of the tenant per mention.
        return [r["id"] for r in self.con.execute(
            "SELECT DISTINCT p.id FROM alias a JOIN entity p ON p.id=a.entity_id "
            "WHERE a.tenant_id=? AND lower(a.name)=lower(?) "
            "AND a.status='active' AND p.tenant_id=? AND p.kind=? ORDER BY p.id",
            (self.tenant_id, mention.strip(), self.tenant_id, kind))]

    def alias_names(self, entity_id: int) -> list[str]:
        """Every name this entity goes by now, oldest first (a retired one is
        history). THE read of an entity's names outside a `Corpus`; one seek on
        the alias UNIQUE(entity_id, name) index (`+tenant_id`: never
        alias_tenant, every name of the tenant)."""
        return [r["name"] for r in self.con.execute(
            "SELECT name FROM alias WHERE +tenant_id=? AND entity_id=? "
            "AND status='active' ORDER BY rowid", (self.tenant_id, entity_id))]

    def _drop_name(self, entity_id: int, name: str, note_id: int | None) -> bool:
        """Retire one name of an entity — THE retirement path (a correction, an
        edited message). Append-only like a fact's (invariant 1): the name flips
        stale with the note that took it back, and the facts that only STATED it
        ("name is Meer" — the extractor's own wording) go stale with it, or the
        next answer would read the name straight back out of the facts.

        An entity is always called something: retiring the name it is shown
        under promotes its newest other name, and an only name is not retired
        (False) — the caller says so rather than leaving someone nameless. The
        note-taker is "me" whatever their names. No commit."""
        key = name.strip().casefold()
        names = self.alias_names(entity_id)
        gone = [n for n in names if n.casefold() == key]
        if not gone:
            return False
        if entity_id != self.self_id:
            left = [n for n in names if n.casefold() != key]
            shown = self.con.execute(
                "SELECT canonical_name FROM entity WHERE id=? AND tenant_id=?",
                (entity_id, self.tenant_id)).fetchone()[0]
            if shown.casefold() == key:
                if not left:
                    return False
                # a name this very note declares is the replacement
                said = [r[0] for r in self.con.execute(
                    "SELECT name FROM alias WHERE entity_id=? AND +tenant_id=? "
                    "AND status='active' AND source_note_id=? ORDER BY rowid",
                    (entity_id, self.tenant_id, note_id))
                    if r[0].casefold() != key]
                self.con.execute(
                    "UPDATE entity SET canonical_name=? WHERE id=? AND tenant_id=?",
                    ((said or left)[-1], entity_id, self.tenant_id))
        for n in gone:
            er.retire_alias(self.con, entity_id, n, note_id)
        self.con.execute(
            "UPDATE fact SET status='stale' WHERE tenant_id=? AND entity_id=? "
            "AND status='active' AND lower(text)=lower(?)",
            (self.tenant_id, entity_id, name_fact(name.strip())))
        return True

    def retire_names(self, drops, note_id: int | None = None
                     ) -> tuple[list[dict], list[dict]]:
        """Retire `drops` — (entity_id, name) pairs — for a correction:
        (retired, kept), each `{entity_id, entity, name}` with `entity` what the
        entity is called afterwards. `kept` = an only name, which waits for its
        replacement. A name the entity does not hold is neither."""
        retired, kept = [], []
        for eid, name in dict.fromkeys(drops):
            held = next((n for n in self.alias_names(eid)
                         if n.casefold() == name.strip().casefold()), None)
            if held is not None:
                (retired if self._drop_name(eid, held, note_id)
                 else kept).append((eid, held))
        self.con.commit()

        def rows(pairs):
            return [{"entity_id": eid, "name": n, "entity": self.con.execute(
                        "SELECT canonical_name FROM entity WHERE id=? "
                        "AND tenant_id=?", (eid, self.tenant_id)).fetchone()[0]}
                    for eid, n in pairs]
        return rows(retired), rows(kept)

    def _walk_related(self, base_id: int, relation: str, walk: str) -> list[int]:
        """Active-edge candidates for a possessive role, directed correctly."""
        if walk == "parent_of_base":
            # X's dad/father: parents of X (also via inverted child edges)
            rows = self.con.execute(
                "SELECT entity_a AS id FROM edge WHERE tenant_id=? AND entity_b=? "
                "AND relation='parent' AND status='active' "
                "UNION SELECT entity_b AS id FROM edge WHERE tenant_id=? AND entity_a=? AND "
                "relation='child' AND status='active'",
                (self.tenant_id, base_id, self.tenant_id, base_id))
        elif walk == "child_of_base":
            # X's son/daughter: children of X
            rows = self.con.execute(
                "SELECT entity_b AS id FROM edge WHERE tenant_id=? AND entity_a=? "
                "AND relation='parent' AND status='active' "
                "UNION SELECT entity_a AS id FROM edge WHERE tenant_id=? AND entity_b=? AND "
                "relation='child' AND status='active'",
                (self.tenant_id, base_id, self.tenant_id, base_id))
        elif walk == "subject":
            # Org's employee / group's member: role-holder is entity_a
            rows = self.con.execute(
                "SELECT entity_a AS id FROM edge WHERE tenant_id=? AND entity_b=? "
                "AND relation=? AND status='active'",
                (self.tenant_id, base_id, relation))
        elif walk == "object":
            # Person's workplace / school: role-holder is entity_b
            rows = self.con.execute(
                "SELECT entity_b AS id FROM edge WHERE tenant_id=? AND entity_a=? "
                "AND relation=? AND status='active'",
                (self.tenant_id, base_id, relation))
        else:  # either — spouse, sibling, friend, flatmate, colleague, knows
            rows = self.con.execute(
                "SELECT CASE WHEN entity_a=? THEN entity_b ELSE entity_a END AS id "
                "FROM edge WHERE tenant_id=? AND (entity_a=? OR entity_b=?) AND relation=? "
                "AND status='active'",
                (base_id, self.tenant_id, base_id, base_id, relation))
        return [r["id"] for r in rows]

    def _is_role_reference(self, mention: str) -> bool:
        """True for "Disha's dad" — a mention that describes an entity by its
        relationship instead of naming it. Delegates to the shared predicate so
        the extractor boundary and the resolver never diverge. Such a mention can
        only ever be answered with an entity the graph already holds: "someone
        else" would create a person literally called "Disha's dad"."""
        return is_role_phrase(mention)

    def _role_candidates(self, mention: str, bindings: dict[str, int]) -> list[int] | None:
        """Return graph candidates for "Disha's dad", or None if not a role ref."""
        m = ROLE_REF.match(mention)
        if not m:
            return None
        relation = role_relation(m.group("role"))
        if relation is None:
            return None
        base = m.group("base").strip()
        base_id = bindings.get(self._reference_key(base))
        if base_id is None and is_self_mention(base):
            base_id = self.self_id
        if base_id is None:
            base_id = self.own_role_people(base)[0]      # "my wife's brother"
        if base_id is None:
            # Role phrases bind people/orgs/places — try each entity kind.
            ids = []
            for kind in KIND_ORDER:
                ids = self._exact_candidates(base, kind)
                if ids:
                    break
            if len(ids) != 1:
                return []                    # base is unresolved or ambiguous
            base_id = ids[0]
        walk = role_walk(m.group("role"), relation)
        return self._walk_related(base_id, relation, walk)

    def _resolve_base_id(self, base: str, pid_of: dict[str, int],
                         bindings: dict[str, int]) -> int | None:
        """The base of a role phrase → a single entity id, or None if it is
        unknown or ambiguous. Consults this note's bindings and freshly-created
        entities (pid_of) before the graph, so a base introduced in the SAME
        note ("Met Arjun, his daughter …") is resolvable."""
        key = self._reference_key(base)
        if is_self_mention(base):
            return self.self_id
        if key in bindings:
            return bindings[key]
        for mention, pid in pid_of.items():
            if self._reference_key(mention) == key:
                return pid
        if (own := self.own_role_people(base)[0]) is not None:
            return own
        for kind in KIND_ORDER:
            ids = self._exact_candidates(base, kind)
            if ids:
                return ids[0] if len(ids) == 1 else None
        return None

    def _materialize_role_endpoint(self, mention: str, pid_of: dict[str, int],
                                   bindings: dict[str, int], note_id: int,
                                   ts: float, named: int | None = None) -> int | None:
        """"Arjun's daughter" / "Arjun's company" with no such holder yet → an
        anonymous entity of the kind the role denotes, joined to the resolved
        base by the correct edge and named in place by a later note — never a
        literal "Arjun's company" node (invariant 10). `named` = who this very
        note says that is: they get the edge, nobody is made up. Returns the holder's id
        (a lone existing one, or the one just created), or None when the phrase
        can't be materialized (unknown/ambiguous base)."""
        m = ROLE_REF.match(mention)
        if not m:
            return None
        relation = role_relation(m.group("role"))
        if relation is None:
            return None
        base_id = self._resolve_base_id(m.group("base").strip(), pid_of, bindings)
        if base_id is None:
            return None
        walk = role_walk(m.group("role"), relation)
        holders = self._walk_related(base_id, relation, walk)
        if len(holders) == 1:
            return holders[0]           # analysis normally binds this; be safe
        if len(holders) > 1:
            return None                 # ambiguous — leave for the ask path
        # No holder: create it anonymous, NO alias (the descriptor must
        # never enter blocking), and the edge that makes the role query find her.
        kind = (RELATION_OBJECT_KINDS.get(relation, "person")
                if walk == "object" else "person")
        new_id = named if named is not None else er.create_entity(
            self.con, mention.strip(), kind, self.tenant_id, alias=False)
        if walk == "parent_of_base":
            a, b, rel = new_id, base_id, "parent"     # new is base's parent
        elif walk == "child_of_base":
            a, b, rel = base_id, new_id, "parent"     # base is new's parent
        elif walk == "subject":                        # Zoho's employee
            a, b, rel = new_id, base_id, relation
        else:                                          # spouse/friend/his company
            a, b, rel = base_id, new_id, relation
        self.con.execute(
            "INSERT OR IGNORE INTO edge(tenant_id, entity_a, entity_b, relation,"
            "source_note_id, created_at) VALUES(?,?,?,?,?,?)",
            (self.tenant_id, a, b, rel, note_id, ts))
        return new_id

    def _apply_alias(self, entity_id: int, alias: str, note_id: int) -> None:
        """Record a name the note DECLARES, promoting a role placeholder to
        its real name. "Arjun's daughter" was a stand-in canonical_name with no alias of its own; the
        first real name she is given ("Nisha") becomes her canonical name, so
        she displays as Nisha, not the descriptor — and a two-hop "granddaughter"
        can never be read off the descriptor. Real people are untouched: the
        guard fires only when the current name is itself a role phrase.

        `note_id` is the name's provenance — what the receipt reports and an
        edit takes back. A mere case variant of a name already held carries
        none: the note declared nothing new. What someone calls their own ("my
        doctor") is kept in its one spelling, and one many people answer to
        ("my friend") is nobody's name."""
        if (noun := own_noun(alias)) is not None:
            if names_many(noun):
                return
            alias = own_spelling(noun, self._kind_of(entity_id) or "person")
        existed = self.con.execute(
            "SELECT 1 FROM alias WHERE tenant_id=? AND entity_id=? "
            "AND lower(name)=lower(?) AND status='active'",
            (self.tenant_id, entity_id, alias)).fetchone() is not None
        er.add_alias(self.con, entity_id, alias, self.tenant_id, declared=True,
                     note_id=None if existed else note_id)
        self._promote(entity_id, alias)

    def _promote(self, entity_id: int, name: str,
                 known_as: frozenset[str] = frozenset()) -> None:
        """Show something known only by a description ("wife", "my doctor", or
        one of `known_as`, casefolded) under the real name just learned."""
        row = self.con.execute(
            "SELECT canonical_name FROM entity WHERE id=? AND tenant_id=?",
            (entity_id, self.tenant_id)).fetchone()
        if (row and self._describes(row["canonical_name"], known_as)
                and not self._describes(name, known_as)):
            self.con.execute(
                "UPDATE entity SET canonical_name=? WHERE id=? AND tenant_id=?",
                (name, entity_id, self.tenant_id))

    @staticmethod
    def _describes(name: str, known_as: frozenset[str] = frozenset()) -> bool:
        return is_description(name) or name.casefold() in known_as

    def _learn_name(self, entity_id: int, mention: str, note_id: int | None,
                    declared: bool = False,
                    known_as: frozenset[str] = frozenset()) -> None:
        """A mention was tied to `entity_id`: remember it if it is a NAME.
        Aliases are what blocking searches, so an unrecorded one makes the same
        question come back forever. A role phrase is not a name (Abdul does not
        go by "Disha's father"), nor is a role one holds at a time ("my wife" is
        whoever the spouse edge says) or many hold ("my friend"). The first real
        name of someone or something known only by a description is this note's
        to declare — it is the news."""
        role, noun = own_role(mention), own_noun(mention)
        if (self._is_role_reference(mention)
                or role is not None and role_relation(role) in SOLE_ROLES
                or noun is not None and names_many(noun)):
            return
        if not self._describes(mention, known_as) and self._unnamed(entity_id, known_as):
            self._apply_alias(entity_id, mention, note_id)
            self._promote(entity_id, mention, known_as)
        else:
            er.add_alias(self.con, entity_id, mention, self.tenant_id,
                         declared=declared)

    def _unnamed(self, entity_id: int,
                 known_as: frozenset[str] = frozenset()) -> bool:
        """Known only by what it is to someone: "wife" before anyone said Disha.
        `known_as` = plain words the note at hand says are such a description
        (a thing's "bike", which cannot say so itself)."""
        row = self.con.execute(
            "SELECT canonical_name FROM entity WHERE id=? AND tenant_id=? "
            "AND kind<>'self'", (entity_id, self.tenant_id)).fetchone()
        return row is not None and all(
            self._describes(n, known_as)
            for n in [row["canonical_name"], *self.alias_names(entity_id)])

    def own_role_people(self, mention: str) -> tuple[int | None, list[int]]:
        """Who "wife" / "my dad" — or what "my company" — means, from the
        relationships the graph holds of the note-taker: (the one it surely is,
        everyone it may be) — (None, []) when it is no such role or nobody
        recorded fits. A SOLE role is whoever holds it. A KIN word is matched by
        sense against the role words each holder answers to: Dad is the "father"
        meant, Mom is not, and one never described either way may be."""
        role = own_role(mention)
        if role is None:
            return None, []
        rel = role_relation(role)
        same = self._walk_related(self.self_id, rel, role_walk(role, rel))
        unsaid: list[int] = []
        if rel not in SOLE_ROLES and same:
            same, unsaid = self._by_sense(same, role)
        slate = same or unsaid
        return (same[0] if len(same) == 1 else None), slate

    def _by_sense(self, holders: list[int], role: str) -> tuple[list[int], list[int]]:
        """(relatives the word names, relatives it may name)."""
        want, same, unsaid = role_sense(role), [], []
        for pid in holders:
            senses = {role_sense(n) for n in self.alias_names(pid) if own_role(n)} - {None}
            if want is not None and want in senses:
                same.append(pid)
            elif want is None or not senses:
                unsaid.append(pid)
        return same, unsaid

    def _placeholders_named(self, ext: Extraction, transcript: str,
                            bindings: dict[str, int],
                            pid_of: dict[str, int] | None = None
                            ) -> list[_Naming]:
        """The placeholders this note gives a name to, found the two ways a
        description can say who it means: through the RELATIONSHIP ("Disha is my
        wife" when only "wife" is on record, "Arjun works at Zoho" beside
        "Arjun's company") — for a KIN relation the note must say which one, so
        "Abdul is my father" never names Mom — and through the WORDS, for a noun
        no relation stands for ("my bike is a RE Meteor" beside "bike").

        The words alone are sure when the note says who that IS ("my doctor is
        Menon"); "Ravi is my uncle" beside a nameless "my uncle" may be another
        one, which only the user can tell (invariant 3)."""
        kinds = {self._reference_key(e.mention): e.kind for e in ext.entities}
        out = []
        for e in ext.edges:
            rel = normalize_relation(e.relation)
            if rel not in DEFINITE_ROLES:
                continue
            flip = {"parent": "child", "child": "parent"}
            one_way = ROLE_WALK[rel] in ("object", "subject")    # works_at, reports_to
            for name, other, walk in (
                    (e.a, e.b, f"{rel}_of_base" if rel in flip else "either"),
                    (e.b, e.a, f"{flip[rel]}_of_base" if rel in flip
                     else "object" if one_way else "either")):
                if (is_self_mention(name) or is_pronoun_mention(name)
                        or is_description(name) or one_way and name == e.a):
                    continue
                owner = (self.self_id if is_self_mention(other)
                         else bindings.get(self._reference_key(other),
                                           (pid_of or {}).get(other)))
                if owner is None:
                    continue
                kind = kinds.get(self._reference_key(name), "person")
                held = [h for h in self._walk_related(owner, rel, walk)
                        if self._unnamed(h) and self._kind_of(h) == kind]
                if held and rel not in SOLE_ROLES:
                    said = [n for n in ext.aliases.get(name, ()) if own_role(n)]
                    held = self._by_sense(held, said[0])[0] if (
                        said and owner == self.self_id) else []
                if held:
                    out.append(_Naming(name, kind, held))
        for name, nicks in ext.aliases.items():
            if is_role_phrase(name):             # "Arjun's dad is Omar", Omar declared
                held = [h for h in self._role_candidates(name, bindings) or ()
                        if self._unnamed(h)]
                out += [_Naming(n, kinds[self._reference_key(n)], held) for n in nicks
                        if held and self._reference_key(n) in kinds]
                continue
            kind = kinds.get(self._reference_key(name), "person")
            for noun in filter(None, map(own_noun, nicks)):
                if is_self_mention(name) or own_role(f"my {noun}"):
                    continue
                spelled = own_spelling(noun, kind)
                known_as = frozenset({spelled.casefold()})
                held = [h for h in self._exact_candidates(spelled, kind)
                        if self._unnamed(h, known_as)]
                if held:
                    out.append(_Naming(
                        name, kind, held, known_as,
                        sure=kind != "person" or named_outright(name, transcript)))
        return out

    def _fold_placeholders(self, ext: Extraction, transcript: str,
                           bindings: dict[str, int],
                           pid_of: dict[str, int]) -> None:
        """The note names a placeholder with someone or something the graph
        ALREADY knows (a contact called Disha): what "wife" collected is hers.
        The user stated the identity, so this is a merge they made, not a guess."""
        for n in self._placeholders_named(ext, transcript, bindings, pid_of):
            pid = bindings.get(self._reference_key(n.name), pid_of.get(n.name))
            if (pid is None or not n.sure or len(n.held) != 1 or n.held[0] == pid
                    or not self._owns_entity(n.held[0])):
                continue
            self._merge_rows(n.held[0], pid)
            for known in (bindings, pid_of):
                known.update({k: pid for k, v in known.items() if v == n.held[0]})

    def _extraction_references(self, ext: Extraction) -> list[tuple[str, str, bool]]:
        """Every mention the extraction names, deduped, as (mention, kind,
        is_new). Only the entity list can carry the explicit-new marker —
        facts/edges/gifts refer to people by name, they cannot introduce one."""
        refs: list[tuple[str, str, bool]] = [
            (e.mention, e.kind, e.is_new) for e in ext.entities]
        refs += [(f.person, "person", False) for f in ext.facts]
        refs += [(p.person, "person", False)
                 for f in ext.facts for p in f.participants]
        refs += [(e.a, "person", False) for e in ext.edges]
        refs += [(e.b, "person", False) for e in ext.edges]
        refs += [(c.person, "person", False) for c in ext.contacts]
        refs += [(g.person, "person", False) for g in ext.gifts]
        # An alias key that no longer names an entity is a role phrase B1 demoted
        # from ext.entities but that still carries a real name ("Arjun's daughter
        # is Nisha"): keep it referenced so analysis can resolve/ask and the role
        # loop can apply its alias. For an ordinary entity the key dedupes away.
        refs += [(name, "person", False) for name in ext.aliases]
        seen = set()
        return [(m, k, n) for m, k, n in refs
                if m and self._reference_key(m) not in seen
                and not seen.add(self._reference_key(m))]

    def _add_inferred_shared_participants(self, ext: Extraction,
                                          bindings: dict[str, int]) -> None:
        """Turn an omitted relationship participant into a resolvable reference.

        "Abhijith married on June 23" is a relationship assertion but does not
        name the spouse. If the graph already has one or more active spouse
        candidates, add the contextual reference "Abhijith's spouse". The
        normal reference flow then binds the sole candidate or asks the user to
        choose among several. No candidate means no inference — especially
        important for former relationships and incomplete graphs.
        """
        from .extract import FactParticipantOut

        for fact in ext.facts:
            if fact.participants or not fact.relation:
                continue
            if is_self_mention(fact.person):
                primary_ids = [self.self_id]
            else:
                bound = bindings.get(self._reference_key(fact.person))
                primary_ids = [bound] if bound is not None else self._exact_candidates(
                    fact.person)
            if len(primary_ids) != 1:
                continue
            related = self._walk_related(primary_ids[0], fact.relation, "either")
            if related:
                fact.participants.append(FactParticipantOut(
                    f"{fact.person}'s {fact.relation.replace('_', ' ')}",
                    fact.relation))

    # What one mention turned out to mean.
    BIND, ASK, NEW = "bind", "ask", "new"
    DROP = "drop"          # a pronoun with no antecedent: write nothing, never create

    def _resolve_mention(self, mention: str, kind: str, transcript: str,
                         note_vec: list[float] | None,
                         corpus: "er.Corpus",
                         is_new: bool = False
                         ) -> tuple[str, int | None, list[int]]:
        """Decide what one mention refers to: (decision, entity_id, candidates).

        Two INDEPENDENT sources of candidates, unioned — neither is sufficient:

        * exact alias equality is structural and has no score. A same-name
          collision has no safe score-based winner, so two rows literally called
          "Sahal" are always a question, whatever ER makes of them.
        * ER's rival slate is evidential, and it sees what string equality
          cannot: "Sahal" against the contact "Ma Hst Sahal" is a match on
          tokens and nothing at all on strings.

        Asking about only the first set is what let bare-"Sahal" duplicates breed
        — they were the only *exact* matches, so the labelled contacts ER ranked
        top were never offered, and picking neither minted another bare "Sahal"
        for the next note to be asked about instead.

        Writes only to er_log (invariant 7). No entity, alias or fact is created
        here: that is the caller's job once the mention is unambiguous.
        """
        role, noun = own_role(mention), own_noun(mention)
        mine = role is not None or said_mine(mention, transcript)
        if noun and role is None:                # a lookup's "my car" is the "car"
            mention = own_spelling(noun, kind)
        exact = self._exact_candidates(mention, kind)
        if role and kind == own_kind(role) and not is_new:
            # "my wife" is whoever the graph says she is, not a string to match
            # — live, with Disha on record it minted a "wife" who replaced her
            # ("my company" did the same to Voicestack). A KIN word someone
            # answers to is their name (exact, below).
            if not exact or role_relation(role) in SOLE_ROLES:
                pid, slate = self.own_role_people(mention)
                if pid is not None:
                    return self.BIND, pid, []
                if slate:
                    return self.ASK, None, slate
        r = er.resolve(self.con, mention, transcript, kind, self.tenant_id,
                       embedder=self.embedder, note_vec=note_vec,
                       corpus=corpus)
        rivals = (r.rivals if r.decision == "confirm"
                  else [r.entity_id] if r.decision == "match" else [])
        plausible = [pid for pid in rivals if not self._apart(mention, mine, pid)]
        if len(plausible) < len(rivals):
            rivals = plausible
            r.decision = "confirm" if rivals else "new"
        contested = [pid for pid in rivals if pid not in set(exact)]

        if is_new:
            # The note EXPLICITLY introduced this as a distinct new person
            # ("met another Sahal"). Binding to an existing row would be the
            # exact silent merge the marker exists to prevent — but creating
            # blind would trust a fallible extractor flag with a duplicate
            # node, so when anyone plausibly matches, the user confirms with
            # one tap ("someone else" creates). Nobody matching means the
            # name is simply new: asking then would be noise.
            slate = _ordered_union(rivals, exact)
            if slate:
                return self.ASK, None, slate
            return self.NEW, None, []
        if len(exact) > 1:
            # A same-name collision has no safe score-based winner (invariant 3),
            # whatever ER makes of it.
            return self.ASK, None, _ordered_union(rivals, exact)
        if len(exact) == 1:
            if contested:
                # Something OTHER than the literal name-holder is in the running:
                # the labelled contact "Ma Hst Sahal" against a person recorded
                # as plain "Sahal". Both go up.
                return self.ASK, None, _ordered_union(rivals, exact)
            # One row literally carries this name and nothing competes for it.
            # That is identity, not a gray zone — ER's score is beside the point,
            # and it is timid here anyway: a cold-start corpus caps a token at
            # ~log2(N+1) bits, so the only Abhijith in a 3-name graph scores
            # "confirm" against himself. Asking "which Abhijith?" of a graph
            # holding exactly one is noise, and noise is how a user learns to tap
            # through questions without reading them.
            return self.BIND, exact[0], []
        if r.decision == "match":
            return self.BIND, r.entity_id, []
        if r.decision == "confirm":
            # rivals first: they are ranked, and invariant 3 wants the whole
            # slate, not the one that happened to win on context.
            return self.ASK, None, _ordered_union(rivals, exact)
        return self.NEW, None, []

    # "Arjun's bike": whose it is, and the plain word for what it is. A capital
    # makes it a name of its own ("Arjun's Cafe", "St. Mary's School").
    _OWNED = re.compile(r"^(?P<owner>.+?)['\u2019]s\s+(?P<noun>[^\W\d_A-Z].*)$")

    def _apart(self, mention: str, mine: bool, pid: int) -> bool:
        """A rival ER found on shared words that the words themselves rule out:
        WHOSE something is tells two apart where token evidence sees only that
        both say "bike" (or both say "my"). My bike is not Arjun's, Arjun is not
        "Arjun's uncle", and "my school" is not "my college"."""
        said = self._OWNED.match(mention)

        def share(a: str, b: str) -> bool:
            return bool(set(er.tokens(a)) & set(er.tokens(b)))

        def fits(name: str) -> bool:
            held, noun = self._OWNED.match(name), own_noun(name)
            if noun is not None or own_noun(mention) is not None:
                return own_noun(mention) is not None and noun is not None and share(
                    noun, own_noun(mention))
            if said is not None:
                if held is None:                 # a plain "bike" is the user's own
                    return (share(said["noun"], name)
                            and name.casefold() != said["noun"].casefold())
                return share(said["noun"], held["noun"]) and share(said["owner"], held["owner"])
            if held is not None:
                return not mine and share(mention, held["noun"])
            # A common noun is no name to mishear: a "bike" is not a "book".
            return not (mine and is_plain_word(mention)) or share(mention, name)

        return not any(map(fits, self.alias_names(pid)))

    def _slot_holders(self, eid: int, relation: str) -> list[int]:
        """Current active target(s) of a one-value relation for this entity.
        spouse is symmetric (stored in either direction); the rest read
        left→right, so the slot lives on entity_a."""
        if relation == "spouse":
            rows = self.con.execute(
                "SELECT CASE WHEN entity_a=? THEN entity_b ELSE entity_a END AS id "
                "FROM edge WHERE tenant_id=? AND (entity_a=? OR entity_b=?) "
                "AND relation='spouse' AND status='active'",
                (eid, self.tenant_id, eid, eid))
        else:
            rows = self.con.execute(
                "SELECT entity_b AS id FROM edge WHERE tenant_id=? AND entity_a=? "
                "AND relation=? AND status='active'",
                (self.tenant_id, eid, relation))
        return [r["id"] for r in rows]

    def _within(self, place: int) -> set[int]:
        """Every place `place` lies in, through active `located_in` edges —
        the containment chain Technopark → Trivandrum → Kerala. Bounded BFS,
        one seek on the edge's own UNIQUE(entity_a…) index per level (the
        unary `+` keeps `edge_tenant` out of the plan; pinned)."""
        seen: set[int] = set()
        frontier = {place}
        for _ in range(NEST_DEPTH):
            if not frontier:
                break
            marks = ",".join("?" * len(frontier))
            frontier = {r[0] for r in self.con.execute(
                f"SELECT entity_b FROM edge WHERE +tenant_id=? "
                f"AND entity_a IN ({marks}) AND relation='located_in' "
                f"AND +status='active'", (self.tenant_id, *frontier))} - seen - {place}
            seen |= frontier
        return seen

    def _contradicts(self, relation: str, held: int, claimed: int | None) -> bool:
        """Is `claimed` a different value of a one-value slot whose current
        value is `held`? For a NESTED relation (`extract.NESTED_RELATIONS`),
        a value that contains the other or lies inside it is the same answer
        at another grain — "in Trivandrum" restates "in Technopark" — never a
        move, never a namesake. The one predicate the conflict ask, ingest's
        supersession and the corrector's retraction all apply."""
        if claimed is None or held == claimed:
            return claimed is None
        if relation not in NESTED_RELATIONS:
            return True
        return claimed not in self._within(held) and held not in self._within(claimed)

    def _functional_conflict(self, ext: Extraction, bindings: dict[str, int],
                             fresh: set[str]
                             ) -> tuple[str, list[int], dict] | None:
        """First one-value-relation contradiction between the note's edges and
        the graph, or None.

        A conflicting value is simultaneously the strongest implicit signal of
        a same-name-different-person collision AND a routine life update (job
        change) — only the user can tell which, so it is an ask, never a guess.
        Questioned endpoint: a person THIS pass bound by name. A binding the
        user just confirmed (`fresh` excludes it) or one derived structurally
        (role phrase) is settled identity — its conflict is an update, applied
        by ingest's supersession, not re-asked. When the slot owner is SELF
        ("my wife is Disha" against a recorded spouse), the recorded holder
        joins the slate: the mention may be her nickname, and answering with
        her both binds and teaches the alias.
        """
        for e in ext.edges:
            rel = normalize_relation(e.relation)
            if rel not in FUNCTIONAL_RELATIONS:
                continue
            pairs = (((e.a, e.b), (e.b, e.a)) if rel == "spouse"
                     else ((e.a, e.b),))
            for owner_m, other_m in pairs:
                own = (self.self_id if is_self_mention(owner_m)
                       else bindings.get(self._reference_key(owner_m)))
                # An unbound slot OWNER is a new entity: no slot, no conflict.
                # An unbound TARGET is the opposite — it will be created, so it
                # is definitionally different from every current holder ("works
                # at CultGym" where CultGym is new is the case that matters
                # most, not an exemption).
                if own is None:
                    continue
                oth = (self.self_id if is_self_mention(other_m)
                       else bindings.get(self._reference_key(other_m)))
                if oth == own:
                    continue
                # Someone known only as "wife" contradicts nobody: the note
                # is naming them (`_placeholders_named`).
                holders = [h for h in self._slot_holders(own, rel)
                           if self._contradicts(rel, h, oth) and not self._unnamed(h)]
                if not holders:
                    continue
                if (self._reference_key(owner_m) in fresh
                        and self._kind_of(own) == "person"):
                    return owner_m, [own], {
                        "relation": rel, "existing_id": holders[0],
                        "claimed": other_m}
                if (self._reference_key(other_m) in fresh
                        and self._kind_of(oth) == "person"):
                    person_holders = [h for h in holders
                                      if self._kind_of(h) == "person"]
                    return other_m, _ordered_union(person_holders, [oth]), {
                        "relation": rel, "existing_id": holders[0],
                        "claimed": None}
                # No questionable endpoint (SELF↔pre-bound): a plain update —
                # ingest's supersession applies it.
        return None

    def last_said(self) -> list[int]:
        """The active facts of the most recent note that still holds any — what
        a correction naming nobody ("no, Kochi", "it's Ameer") is about: the
        conversational "that" is the last thing said. One backward seek on
        fact_source_note; the note-taker's own facts included."""
        return [r[0] for r in self.con.execute(
            "SELECT id FROM fact WHERE tenant_id=? AND +status='active' "
            "AND source_note_id=(SELECT source_note_id FROM fact "
            "INDEXED BY fact_source_note WHERE tenant_id=? AND status='active' "
            "AND source_note_id IS NOT NULL ORDER BY source_note_id DESC LIMIT 1) "
            "ORDER BY id", (self.tenant_id, self.tenant_id))]

    def _last_note_people(self) -> list[int]:
        """Distinct persons named in the most recent note that named anyone —
        the antecedent window for a pronoun. Primary subjects AND participants
        ('Abhijith married Archana' makes a following 'she' ambiguous, correctly).
        SELF is excluded: 'she'/'he' is never the note-taker. Ordered for a
        stable slate."""
        rows = self.con.execute(
            "WITH people(nid, eid) AS ("
            "  SELECT f.source_note_id, f.entity_id FROM fact f "
            "  JOIN entity e ON e.id=f.entity_id "
            "  WHERE f.tenant_id=? AND f.status='active' AND e.kind='person' "
            "  AND f.entity_id!=? "
            "  UNION "
            "  SELECT f.source_note_id, fp.entity_id FROM fact_participant fp "
            "  JOIN fact f ON f.id=fp.fact_id AND f.tenant_id=fp.tenant_id "
            "  JOIN entity e ON e.id=fp.entity_id "
            "  WHERE fp.tenant_id=? AND f.status='active' AND e.kind='person' "
            "  AND fp.entity_id!=?) "
            "SELECT DISTINCT eid FROM people WHERE nid=("
            "  SELECT MAX(nid) FROM people) ORDER BY eid",
            (self.tenant_id, self.self_id, self.tenant_id, self.self_id)).fetchall()
        # A participant row outlives the person it names (it has no status).
        return [r["eid"] for r in rows if self._owns_entity(r["eid"])]

    def _resolve_pronoun(self, bindings: dict[str, int],
                         pid_of: dict[str, int] | None = None
                         ) -> tuple[str, int | None, list[int]]:
        """Who a bare 'she'/'he'/'they' refers to: (decision, entity_id, slate).

        Salience, tightest first — a pronoun points at the last person actually
        talked about, so ambiguity is 'two people at the SAME level', never
        'two people ever':
          * persons THIS note names (pid_of = created/resolved this ingest;
            bindings = pre-bound by analysis or the caller): one binds, several
            ask;
          * else the most recent PRIOR note's persons: one binds, several ask;
          * nobody to point at → DROP (write nothing; NEVER create a 'she' node).
        Gender is deliberately ignored — guessing it from a stored name
        misgenders real people, and a recency miss has a one-sentence exit
        ('no — that was Priya') through the reattribution layer.
        """
        this_pass: list[int] = []
        for src in ((pid_of or {}).values(), bindings.values()):
            for pid in src:
                if (pid != self.self_id and pid not in this_pass
                        and self._kind_of(pid) == "person"):
                    this_pass.append(pid)
        pool = this_pass or self._last_note_people()
        if len(pool) == 1:
            return self.BIND, pool[0], []
        if len(pool) >= 2:
            return self.ASK, None, pool
        return self.DROP, None, []

    def _bind_and_strip_pronouns(self, ext: Extraction, bindings: dict[str, int],
                                 pid_of: dict[str, int] | None = None) -> None:
        """Ingest-side guarantee (every write path funnels here): resolve each
        pronoun to a binding where recency allows, then REMOVE every row still
        pointing at an unresolved pronoun — so a 'she' the engine could not
        place is dropped, never materialized as an entity. An AMBIGUOUS pronoun
        this deep (analysis would have parked it) is also dropped: ingest cannot
        ask, and a wrong guess is worse than a dropped row."""
        for mention, _, _ in self._extraction_references(ext):
            key = self._reference_key(mention)
            if key in bindings or not is_pronoun_mention(mention):
                continue
            decision, pid, _ = self._resolve_pronoun(bindings, pid_of)
            if decision == self.BIND:
                bindings[key] = pid

        def loose(m: str) -> bool:      # an unresolved pronoun row must not write
            return (is_pronoun_mention(m)
                    and self._reference_key(m) not in bindings)

        ext.entities = [e for e in ext.entities
                        if not is_pronoun_mention(e.mention)]
        ext.facts = [f for f in ext.facts if not loose(f.person)]
        for f in ext.facts:
            f.participants = [p for p in f.participants if not loose(p.person)]
        ext.edges = [e for e in ext.edges
                     if not (loose(e.a) or loose(e.b))]
        ext.contacts = [c for c in ext.contacts if not loose(c.person)]
        ext.gifts = [g for g in ext.gifts if not loose(g.person)]

    def _analyze_references(self, transcript: str, bindings: dict[str, int],
                            ts: float, ext: Extraction | None = None,
                            note_vec: list[float] | None = None,
                            note_id: int | None = None) -> _Analysis:
        """Resolve every mention in the note, stopping at the first that needs
        the user. Extraction (a network call) may be supplied pre-computed so it
        can happen OUTSIDE the lock; only the analysis below touches the DB.

        Confident matches are bound here, so ingest does not re-resolve them.
        The er_log rows the pass writes are stamped with `note_id`: the note a
        later answer about this mention labels (`_record_er_outcome`).
        """
        since = self._er_mark()
        try:
            return self._analyze(transcript, bindings, ts, ext, note_vec)
        finally:
            if note_id is not None:
                self._stamp_er_log(note_id, since)

    def _er_mark(self) -> int:
        """The newest er_log row now — rows after it are the ones a pass about
        to run writes (the server holds the lock; a CLI is the one writer)."""
        return self.con.execute("SELECT COALESCE(MAX(id), 0) FROM er_log"
                                ).fetchone()[0]

    def _stamp_er_log(self, note_id: int, since: int) -> None:
        """Tie the scoring rows written after `since` to the note they scored
        (er_log.note_id, migration 13) — a rowid range, never a scan."""
        self.con.execute("UPDATE er_log SET note_id=? WHERE id>? AND tenant_id=? "
                         "AND note_id IS NULL", (note_id, since, self.tenant_id))

    def _record_er_outcome(self, note_ids, same=(), *, mentions=None,
                           candidates=None) -> int:
        """THE er_log labeller: the scoring rows of `note_ids` — narrowed to
        `mentions` (case-folded) and/or `candidates` — become `same` when their
        candidate is in `same`, else `different`. Called where the user states
        identity: an answered question (`select_reference`), a merge
        (`merge_entity`), a split (`split_fact`). The latest answer wins: a split
        after a confirmed pick relabels. Returns the rows labelled."""
        notes = [n for n in dict.fromkeys(note_ids) if n is not None]
        same = list(same)
        labelled = 0
        for i in range(0, len(notes), 400):
            part = notes[i:i + 400]
            where = [f"tenant_id=? AND note_id IN ({','.join('?' * len(part))})"]
            args: list = [self.tenant_id, *part]
            if mentions is not None:
                ms = list({m.casefold() for m in mentions})
                where.append(f"lower(mention) IN ({','.join('?' * len(ms))})")
                args += ms
            if candidates is not None:
                cs = list(candidates)
                where.append(f"candidate_entity IN ({','.join('?' * len(cs))})")
                args += cs
            labelled += self.con.execute(
                "UPDATE er_log SET outcome=CASE WHEN candidate_entity IN "
                f"({','.join('?' * len(same)) or 'NULL'}) THEN 'same' "
                "ELSE 'different' END, decided_at=? WHERE " + " AND ".join(where),
                (*same, now(), *args)).rowcount
        return labelled

    def _notes_about(self, entity_id: int) -> set[int]:
        """Every note that wrote a row about `entity_id`, in any status — the
        notes whose mention was bound to it (provenance, invariant 2). Each
        table on its own (tenant, entity) index."""
        tid = self.tenant_id
        out: set[int] = set()
        for sql, args in (
                ("SELECT source_note_id FROM fact WHERE tenant_id=? AND entity_id=?",
                 (tid, entity_id)),
                ("SELECT f.source_note_id FROM fact_participant fp JOIN fact f "
                 "ON f.id=fp.fact_id WHERE fp.tenant_id=? AND fp.entity_id=?",
                 (tid, entity_id)),
                ("SELECT source_note_id FROM edge WHERE entity_a=? AND +tenant_id=?",
                 (entity_id, tid)),
                ("SELECT source_note_id FROM edge WHERE tenant_id=? AND entity_b=?",
                 (tid, entity_id)),
                ("SELECT source_note_id FROM contact WHERE tenant_id=? AND entity_id=?",
                 (tid, entity_id)),
                ("SELECT source_note_id FROM gift WHERE tenant_id=? AND entity_id=?",
                 (tid, entity_id))):
            out |= {r[0] for r in self.con.execute(sql, args) if r[0] is not None}
        return out

    def _analyze(self, transcript: str, bindings: dict[str, int], ts: float,
                 ext: Extraction | None, note_vec: list[float] | None
                 ) -> _Analysis:
        ext = self._extract(transcript, ts) if ext is None else ext
        bindings = dict(bindings)
        self._add_inferred_shared_participants(ext, bindings)
        # One corpus snapshot per kind, not per mention: token frequencies must
        # not shift between two mentions of the same note, and re-deriving them
        # per mention rescans every alias for nothing.
        corpora: dict[str, er.Corpus] = {}
        fresh: set[str] = set()          # keys bound by THIS pass, not the caller
        for mention, kind, is_new in self._extraction_references(ext):
            key = self._reference_key(mention)
            if key in bindings or is_self_mention(mention):
                continue
            if is_pronoun_mention(mention):
                # A pronoun points at a recent person, never names a new one.
                # Resolved after named mentions in the same note are bound
                # (they come first in _extraction_references), so "Met Priya.
                # She's a doctor" sees Priya as this-pass. allow_new is False:
                # tapping a chip must never create an entity called "she".
                decision, pid, cands = self._resolve_pronoun(bindings)
                if decision == self.BIND:
                    bindings[key] = pid
                elif decision == self.ASK:
                    return _Analysis(ext, bindings, mention, "person", cands,
                                     allow_new=False, pronoun=True)
                # DROP: no antecedent — leave unbound, ingest strips the row.
                continue
            role_ids = self._role_candidates(mention, bindings)
            if role_ids is not None:
                if len(role_ids) == 1:
                    bindings[key] = role_ids[0]
                    continue
                if len(role_ids) > 1:
                    return _Analysis(ext, bindings, mention, "person", role_ids,
                                     allow_new=False)
                continue
            kind = kind if kind in KINDS else "person"
            if kind not in corpora:
                corpora[kind] = er.Corpus.load(self.con, self.tenant_id, kind)
            decision, pid, candidates = self._resolve_mention(
                mention, kind, transcript, note_vec, corpora[kind], is_new=is_new)
            if decision == self.ASK:
                return _Analysis(ext, bindings, mention, kind, candidates,
                                 suspected_new=is_new)
            if decision == self.BIND:
                bindings[key] = pid
                fresh.add(key)
        # Every mention settled — now the structural identity check. A note
        # asserting a one-value relation the bound entity already holds with a
        # DIFFERENT target is either an update (job change) or a same-name
        # different-person collision; only the user can tell which. Checked only
        # for FRESH binds: a binding the user just confirmed (select_reference
        # re-analysis) must not re-ask the question it answers.
        for n in self._placeholders_named(ext, transcript, bindings):
            # "Disha is my wife": a name nobody has yet, for the person known
            # only as "wife" — it is hers, in place (an edit can take it back).
            key = self._reference_key(n.name)
            if key in bindings or any(e.is_new and self._reference_key(e.mention) == key
                                      for e in ext.entities):
                continue
            if len(n.held) > 1 or not n.sure:
                return _Analysis(ext, bindings, n.name, n.kind, n.held)
            bindings[key] = n.held[0]
        conflict = self._functional_conflict(ext, bindings, fresh)
        if conflict is not None:
            mention, cand_ids, payload = conflict
            return _Analysis(ext, bindings, mention, "person", cand_ids,
                             conflict=payload)
        return _Analysis(ext, bindings)

    def _park(self, note_id: int, a: _Analysis, ts: float) -> PendingReference:
        """Hold the note and return the choice to put to the user."""
        rid = self._insert_pending(note_id, a, ts)
        self.con.commit()
        # suspected_new/conflict/pronoun shape the immediate question only; the
        # select flow re-analyzes from scratch, so none needs a column.
        return PendingReference(rid, note_id, a.reference, a.candidates,
                                a.kind, a.allow_new,
                                suspected_new=a.suspected_new,
                                conflict=a.conflict, pronoun=a.pronoun)

    def _insert_pending(self, note_id: int, a: _Analysis, ts: float) -> int:
        """The pending_reference row — with the extraction it was analyzed
        with, so the answer re-analyzes the same reading (`parked_note`)."""
        return self.con.execute(
            "INSERT INTO pending_reference(tenant_id,note_id,reference,kind,"
            "candidate_ids,bindings,extraction,created_at) VALUES(?,?,?,?,?,?,?,?)",
            (self.tenant_id, note_id, a.reference, a.kind,
             json.dumps(a.candidates), json.dumps(a.bindings),
             a.ext.to_json(), ts)).lastrowid

    def defer_or_ingest(self, transcript: str,
                        prepared: PreparedNote | None = None,
                        request: ClientRequest | None = None,
                        revises: str | None = None) -> dict:
        """Hold a note only when an existing-reference choice is required.

        `prepared` (from prepare_note, computed outside the lock) supplies the
        extraction + fact vectors so this method does zero network I/O.

        `request` (the request's Idempotency-Key + fingerprint) makes the write
        happen at most once: when a note already carries the key — an earlier
        attempt that finished while this one was extracting — this returns that
        note's replay and writes nothing.

        `revises` is the idempotency key of the request this one EDITS (a
        corrected message): the note it wrote is retired (`_retire_revised`)
        and this one recorded as its revision. A key naming no note (the
        original was a question, or never arrived) revises nothing."""
        replay = self.replay_note(request)
        if replay is not None:
            return replay
        prepared = prepared if prepared is not None else self.prepare_note(transcript)
        for pid in prepared.bindings.values():
            # Resolved outside the lock: a merge or erase since then may have
            # removed the entity. Refused before the note is written.
            if not self._owns_entity(pid):
                raise ValueError(f"unknown entity: {pid}")
        ts = prepared.ts
        revised = self.note_for_key(revises)
        revised_id = None if revised is None else revised["id"]
        note_id = self._new_note(transcript, ts, request, revised_id)
        if revised_id is not None:
            self._retire_revised(revised_id, note_id)
        a = self._analyze_references(transcript, prepared.bindings, ts,
                                     ext=prepared.extraction,
                                     note_vec=prepared.note_vec, note_id=note_id)
        if a.reference is not None:
            return {"note_id": note_id, "pending_confirms": [],
                    "pending_reference": self._park(note_id, a, ts),
                    "revises_note_id": revised_id}
        # Analysis bound every mention it could resolve — a possessive phrase
        # such as "Disha's father", and every name that matched one entity
        # outright — so ingest attaches to Abdul rather than creating a literal
        # "Disha's father", and never re-scores a name analysis already settled.
        completions: list[int] = []
        about: list[int] = []
        pending = self.ingest(transcript, auto_confirm=False, note_id=note_id,
                              prepared=prepared, bindings=a.bindings,
                              completions=completions, about=about)
        return {"note_id": note_id, "pending_confirms": pending,
                "pending_reference": None,
                "completions": completions, "about": about,
                "revises_note_id": revised_id}

    def parked_note(self, reference_id: int) -> ParkedNote:
        """Validate a still-pending reference and return what its answer is
        prepared from (`prepare_note(*parked)`, OUTSIDE the lock): the note's
        transcript, the moment it was said, and the extraction it was analyzed
        with. Answering a question is not a new utterance — re-asking the model
        cost a call per tap, could read the note differently the second time,
        and anchored "next Friday" to the day of the tap. A row parked before
        the extraction was kept (migration 10) re-extracts, at the note's ts."""
        row = self.con.execute(
            "SELECT n.raw_transcript, n.created_at, r.extraction "
            "FROM pending_reference r JOIN note n ON n.id=r.note_id "
            "WHERE r.id=? AND r.tenant_id=? AND r.status='pending'",
            (reference_id, self.tenant_id)).fetchone()
        if row is None:
            raise ValueError("unknown or already resolved reference")
        return ParkedNote(row["raw_transcript"], row["created_at"],
                          None if row["extraction"] is None
                          else Extraction.from_json(row["extraction"]))

    def _create_for_reference(self, row) -> int:
        """The user said none of the candidates fit: this mention names someone
        new. Creating it HERE, on the answer, is the whole point — a speculative
        node minted at ask-time and never confirmed is exactly the junk that
        poisons the next note's candidate slate."""
        if self._is_role_reference(row["reference"]) or is_pronoun_mention(
                row["reference"]):
            # A role phrase ("Disha's father") or a pronoun ("she") can only
            # mean someone already in the graph — creating "she" as a person is
            # exactly the bug this whole path prevents. allow_new is False for
            # both, so a well-behaved client never reaches here.
            raise ValueError("this reference must name an existing entity")
        kind = row["kind"] if row["kind"] in KINDS else "person"
        return er.create_entity(self.con, row["reference"], kind, self.tenant_id)

    def select_reference(self, reference_id: int, candidate_id: int | None = None,
                         prepared: PreparedNote | None = None) -> dict:
        """Apply one user choice, then either ask the next one or ingest once.

        `candidate_id=None` means "none of these" — the mention names someone
        new, who is created now and bound, so the re-analysis below cannot ask
        about it again.

        `prepared` = `prepare_note(*parked_note(id))`, made outside the lock
        (the server's path); the status='pending' re-check below guards the gap
        since it was read. Without it the same preparation runs inline."""
        row = self.con.execute(
            "SELECT * FROM pending_reference WHERE id=? AND tenant_id=? AND status='pending'",
            (reference_id, self.tenant_id)).fetchone()
        if row is None:
            raise ValueError("unknown or already resolved reference")
        if prepared is None:
            prepared = self.prepare_note(*self.parked_note(reference_id))
        # Someone settled before this question who was merged away or forgotten
        # while it waited is a name to resolve again.
        bindings = {k: i for k, i in json.loads(row["bindings"]).items()
                    if self._owns_entity(i)}
        if candidate_id is None:
            candidate_id = self._create_for_reference(row)
        else:
            candidates = json.loads(row["candidate_ids"])
            if candidate_id not in candidates:
                raise ValueError("candidate is not offered for this reference")
            if not self._owns_entity(candidate_id):
                raise ValueError("candidate is not offered for this reference")
            if not is_pronoun_mention(row["reference"]):
                # The user just said this IS their name — also one retired
                # before, or the same question would come back forever.
                self._learn_name(candidate_id, row["reference"], row["note_id"],
                                 declared=True)
        bindings[self._reference_key(row["reference"])] = candidate_id
        self.con.execute(
            "UPDATE pending_reference SET status='resolved', bindings=? "
            "WHERE id=? AND tenant_id=?",
            (json.dumps(bindings), reference_id, self.tenant_id))
        # The answer labels the pass that asked: the picked candidate was the
        # one meant, every other one scored for this mention was not ("someone
        # else" = none of them). A role/pronoun question scored nothing.
        self._record_er_outcome([row["note_id"]], [candidate_id],
                                mentions=[row["reference"]])
        a = self._analyze_references(prepared.transcript, bindings, prepared.ts,
                                     ext=prepared.extraction,
                                     note_vec=prepared.note_vec,
                                     note_id=row["note_id"])
        if a.reference is not None:
            return {"note_id": row["note_id"], "pending_confirms": [],
                    "pending_reference": self._park(row["note_id"], a, now())}
        completions: list[int] = []
        about: list[int] = []
        pending = self.ingest(prepared.transcript, auto_confirm=False,
                              note_id=row["note_id"], extraction=a.ext,
                              prepared=prepared, bindings=a.bindings,
                              completions=completions, about=about)
        self.con.execute(
            "UPDATE pending_reference SET status='completed' "
            "WHERE note_id=? AND tenant_id=?",
            (row["note_id"], self.tenant_id))
        self.con.commit()
        return {"note_id": row["note_id"], "pending_confirms": pending,
                "pending_reference": None, "completions": completions,
                "about": about}

    def note_writeset(self, note_id: int) -> dict:
        """Everything a note wrote — the receipt behind the save-ack.

        Everything a note writes keeps `source_note_id` (invariant 2),
        so a note's write set is a plain provenance read: a saved gift is no
        longer swallowed by a fact count (B6), and a fact-less-but-non-empty note
        (a gift, a nickname) never renders "saved 0 fact(s):" (B8). A name of
        the note-taker's own is not a nickname to report, nor is a role word
        ("dad"): the edge says that. An alias that equals the entity's own name
        named a placeholder ("Arjun's daughter is Nisha", "Disha is my wife"):
        not a nickname ("Nisha also means Nisha") but news — `named`, with what
        she is to you. Pure read — safe under or outside the lock."""
        tid = self.tenant_id
        facts = [dict(r) for r in self.con.execute(
            "SELECT f.id, f.text, f.category, f.is_loop, f.event_date, "
            "f.event_time, f.interaction, p.canonical_name "
            "FROM fact f JOIN entity p ON p.id=f.entity_id "
            "WHERE f.tenant_id=? AND f.source_note_id=?", (tid, note_id))]
        gifts = [dict(r) for r in self.con.execute(
            "SELECT g.id, g.item, g.direction, g.occasion, g.event_date, "
            "p.canonical_name FROM gift g JOIN entity p ON p.id=g.entity_id "
            "WHERE g.tenant_id=? AND g.source_note_id=?", (tid, note_id))]
        # source_note_id on an edge is the note that first asserted it, and an
        # INSERT OR IGNORE collision keeps the original — so this is exactly the
        # edges THIS note created, never a duplicate it merely re-touched.
        edges = [dict(r) for r in self.con.execute(
            "SELECT e.relation, pa.canonical_name AS a_name, "
            "pb.canonical_name AS b_name FROM edge e "
            "JOIN entity pa ON pa.id=e.entity_a JOIN entity pb ON pb.id=e.entity_b "
            "WHERE e.tenant_id=? AND e.source_note_id=? AND e.status='active'",
            (tid, note_id))]
        contacts = [dict(r) for r in self.con.execute(
            "SELECT c.channel, c.value, p.canonical_name FROM contact c "
            "JOIN entity p ON p.id=c.entity_id "
            "WHERE c.tenant_id=? AND c.source_note_id=?", (tid, note_id))]
        aliases = [dict(r) for r in self.con.execute(
            "SELECT a.entity_id, a.name AS alias, p.canonical_name FROM alias a "
            "JOIN entity p ON p.id=a.entity_id WHERE a.tenant_id=? "
            "AND a.source_note_id=? AND +a.status='active' AND p.kind<>'self' "
            "ORDER BY a.rowid", (tid, note_id)) if own_role(r["alias"]) is None]
        def shown(a):
            return a["alias"].casefold() == a["canonical_name"].casefold()
        return {"facts": facts, "gifts": gifts, "edges": edges,
                "contacts": contacts,
                "aliases": [a for a in aliases if not shown(a)],
                "named": [self.describe_entity(a["entity_id"])
                          for a in aliases if shown(a)]}

    def loops_done_by(self, fact_ids, min_score: float) -> list[dict]:
        """Open loops the completion facts `fact_ids` may have finished — the
        save receipt's "tick this off?" offer. Never resolves anything: the
        user taps (`resolve_loop`), because closing the wrong to-do silently
        hides it, the loop twin of "never silently retract".

        A completion closes a loop of someone its note is about — any subject
        or participant of the note's facts (a model may file "gave Deep Work
        back to Rahul" under the user with Rahul elsewhere in the note) — or
        one of the note-taker's own (a to-do is SELF's even when it names the
        person: "get tripod back from Arun"). Per completion,
        the one candidate nearest in meaning, and only when that is at least
        `min_score` (the embedder space's ask threshold — the caller's config)
        close: topical closeness alone cannot tell "Arun returned the tripod"
        from "Arun is a photographer", which is why only a `done` fact (B17)
        asks at all. Loops the same note wrote are never offered (a note does
        not finish what it just set). At most `LOOP_OFFER_CAP`, best first.
        Index reads only: the completions by id, the note's people by
        `fact_source_note`, the candidates by `facts_held` (two seeks per
        person), `LOOP_SCAN` newest of them."""
        ids = list(dict.fromkeys(int(i) for i in fact_ids))
        if not ids:
            return []
        tid, ph = self.tenant_id, ",".join("?" * len(ids))
        done = self.con.execute(
            "SELECT f.id, f.entity_id, f.source_note_id, v.embedding FROM fact f "
            "JOIN fact_vec v ON v.fact_id=f.id WHERE f.tenant_id=? "
            f"AND f.id IN ({ph}) AND f.status='active' AND f.is_loop=0",
            (tid, *ids)).fetchall()
        if not done:
            return []
        notes = sorted({r["source_note_id"] for r in done})
        nph = ",".join("?" * len(notes))
        people = {self.self_id}
        # Both arms read the note's facts by rowid off `fact_source_note`:
        # written as a bare `source_note_id IN`, the UNION's dedupe steered the
        # subject arm onto fact_tenant_entity — every fact of the tenant.
        of_notes = (f"(SELECT id FROM fact WHERE tenant_id=? "
                    f"AND source_note_id IN ({nph}))")
        people.update(r[0] for r in self.con.execute(
            f"SELECT entity_id FROM fact WHERE id IN {of_notes} UNION "
            f"SELECT entity_id FROM fact_participant WHERE fact_id IN {of_notes}",
            (tid, *notes, tid, *notes)))
        held, args = self.facts_held(sorted(people))
        loops = self.con.execute(
            "SELECT f.id, f.text, f.event_date, f.event_time, f.recurrence, "
            "p.canonical_name, v.embedding FROM fact f "
            "JOIN entity p ON p.id=f.entity_id JOIN fact_vec v ON v.fact_id=f.id "
            "WHERE f.tenant_id=? AND +f.is_loop=1 AND f.status='active' "
            f"AND +f.source_note_id NOT IN ({nph}) "
            f"AND {held} ORDER BY f.id DESC LIMIT ?",
            (tid, *notes, *args, LOOP_SCAN)).fetchall()
        if not loops:
            return []
        candidates = embed.Vectors((r["id"], r["embedding"]) for r in loops)
        best: dict[int, float] = {}
        for d in done:
            ((score, lid),) = candidates.scored(embed.from_blob(d["embedding"]), 1)
            if score >= min_score:
                best[lid] = max(score, best.get(lid, score))
        by_id = {r["id"]: r for r in loops}
        return [{"fact_id": lid, "text": by_id[lid]["text"],
                 "canonical_name": by_id[lid]["canonical_name"],
                 "event_date": by_id[lid]["event_date"],
                 "event_time": by_id[lid]["event_time"],
                 "recurrence": by_id[lid]["recurrence"]}
                for lid in sorted(best, key=lambda k: (-best[k], -k))
                [:LOOP_OFFER_CAP]]

    # ---------------- correction (§ supersession) ----------------
    def supersede_fact(self, old_fact_id: int, new_fact_id: int | None = None) -> None:
        """Retract a fact: flip it to 'stale' and, if a replacement was stored,
        link the new fact to it. Append-only holds (invariant 1) — the wrong
        fact is never rewritten or deleted, it just stops being read. History
        is the product: "why did it once think this?" stays answerable.
        """
        self.con.execute(
            "UPDATE fact SET status='stale' WHERE id=? AND tenant_id=?",
            (old_fact_id, self.tenant_id))
        if new_fact_id is not None:
            self.con.execute(
                "UPDATE fact SET supersedes_fact_id=? WHERE id=? AND tenant_id=?",
                (old_fact_id, new_fact_id, self.tenant_id))
        self.con.commit()

    def _supersede_functional(self, pa: int, pb: int, relation: str,
                              note_id: int) -> None:
        """Retract the OLD target(s) of a one-value relation being re-asserted
        with a new target. spouse clears both endpoints' other marriages; the
        rest clear entity_a's slot. Status flip with provenance — the old edge
        stays auditable (invariant 1).

        Scoped to edges from EARLIER notes: one utterance cannot both assert
        and retract — a single note naming two targets for the same slot is
        contradictory input to keep verbatim, and a correction always spans
        notes. (Also why a seeded/imported multi-spouse graph stays possible,
        which the ambiguous-role ask then puts to the user.)"""
        if relation == "spouse":
            self.con.execute(
                "UPDATE edge SET status='stale', retracted_note_id=? "
                "WHERE tenant_id=? AND relation='spouse' AND status='active' "
                "AND (source_note_id IS NULL OR source_note_id<>?) AND ("
                "(entity_a=? AND entity_b!=?) OR (entity_b=? AND entity_a!=?) OR "
                "(entity_a=? AND entity_b!=?) OR (entity_b=? AND entity_a!=?))",
                (note_id, self.tenant_id, note_id,
                 pa, pb, pa, pb, pb, pa, pb, pa))
        else:
            for old in self.con.execute(
                    "SELECT entity_b FROM edge WHERE tenant_id=? AND entity_a=? "
                    "AND relation=? AND status='active' AND entity_b!=? "
                    "AND (source_note_id IS NULL OR source_note_id<>?)",
                    (self.tenant_id, pa, relation, pb, note_id)).fetchall():
                if self._contradicts(relation, old[0], pb):
                    self.con.execute(
                        "UPDATE edge SET status='stale', retracted_note_id=? "
                        "WHERE tenant_id=? AND entity_a=? AND entity_b=? "
                        "AND relation=? AND status='active'",
                        (note_id, self.tenant_id, pa, old[0], relation))

    def retract_edge(self, entity_a: int, entity_b: int, relation: str,
                     note_id: int | None = None) -> bool:
        """Retract a wrong relationship. Same rule as facts: status flip, never
        DELETE — a retracted edge must stay auditable, and traversal simply
        stops seeing it."""
        cur = self.con.execute(
            "UPDATE edge SET status='stale', retracted_note_id=? "
            "WHERE tenant_id=? AND entity_a=? AND entity_b=? AND relation=? "
            "AND status='active'",
            (note_id, self.tenant_id, entity_a, entity_b, relation))
        self.con.commit()
        return cur.rowcount > 0

    def retract_edge_by_id(self, edge_id: int,
                           note_id: int | None = None) -> sqlite3.Row | None:
        """Manual retraction by edge rowid (shown in GET /graph). Same append-
        only flip as retract_edge — never DELETE."""
        row = self.con.execute(
            "SELECT rowid AS id, entity_a, entity_b, relation FROM edge "
            "WHERE rowid=? AND tenant_id=? AND status='active'",
            (edge_id, self.tenant_id)).fetchone()
        if row is None:
            return None
        self.retract_edge(row["entity_a"], row["entity_b"], row["relation"],
                          note_id=note_id)
        return row

    def facts_held(self, entity_ids, col: str = "f.id") -> tuple[str, tuple]:
        """(SQL predicate, args): the fact `col` is about one of `entity_ids` —
        their subject OR a participant, the ownership rule every per-person
        read shares. Written as two index searches (fact_tenant_entity ∪
        fact_participant_entity), never as `entity_id=? OR EXISTS(…)`: that
        form made the planner walk EVERY active fact of the tenant with a
        correlated probe per row — a person's card, briefing or retrieval
        cost the whole graph. The participant arm carries no status; every
        caller filters the outer row on it. The subject arm's status is a
        unary `+`: with two or more ids, a bare status made the planner take
        `fact_tenant (tenant_id, status)` — every active fact of the tenant —
        over `fact_tenant_entity`, so a question naming two people paid for
        the graph; `+` leaves the status test on the covering index entry."""
        ids = list(entity_ids)
        ph = ",".join("?" * len(ids))
        return (f"{col} IN (SELECT id FROM fact WHERE tenant_id=? AND entity_id "
                f"IN ({ph}) AND +status='active' UNION SELECT fact_id FROM "
                f"fact_participant WHERE tenant_id=? AND entity_id IN ({ph}))",
                (self.tenant_id, *ids, self.tenant_id, *ids))

    def contacts(self, entity_id: int, limit: int) -> list[sqlite3.Row]:
        """An entity's live contact details, newest first — what a C line of
        model context shows (the slice, synthesis). One seek on contact's
        (tenant, entity, status) index; a retired number identifies nobody."""
        return self.con.execute(
            "SELECT channel, value FROM contact WHERE tenant_id=? AND entity_id=? "
            "AND status='active' ORDER BY created_at DESC LIMIT ?",
            (self.tenant_id, entity_id, limit)).fetchall()

    def active_facts(self, entity_id: int) -> list[sqlite3.Row]:
        held, args = self.facts_held([entity_id])
        return self.con.execute(
            "SELECT f.* FROM fact f WHERE f.tenant_id=? AND f.status='active' "
            f"AND {held} ORDER BY f.created_at DESC",
            (self.tenant_id, *args)).fetchall()

    # ---------------- graph traversal ----------------
    def _expand(self, nodes, adj: dict[int, list[tuple[int, str, bool]]]) -> None:
        """Fill `adj` — id -> [(neighbor, relation, forward)] — for the `nodes`
        it does not hold yet: their active edges on either end, in edge order.
        Traversal reads one BFS level at a time through the edge indexes
        (UNIQUE(entity_a…) out, `edge_target` in; a unary `+` keeps
        `edge_tenant` out of both plans), so a walk costs the nodes it visits —
        it used to read every active edge of the tenant, once per call, and a
        connection question makes several calls. Retracted edges are invisible
        to traversal."""
        todo = sorted({n for n in nodes if n not in adj})
        for i in range(0, len(todo), 500):
            part = todo[i:i + 500]
            ph = ",".join("?" * len(part))
            found: dict[int, list[tuple[int, int, str, bool]]] = {n: [] for n in part}
            for r in self.con.execute(
                    "SELECT rowid, entity_a, entity_b, relation FROM edge "
                    f"WHERE +tenant_id=? AND entity_a IN ({ph}) AND +status='active'",
                    (self.tenant_id, *part)):
                found[r[1]].append((r[0], r[2], r[3], True))
            for r in self.con.execute(
                    "SELECT rowid, entity_a, entity_b, relation FROM edge "
                    f"WHERE tenant_id=? AND entity_b IN ({ph}) AND +status='active'",
                    (self.tenant_id, *part)):
                found[r[2]].append((r[0], r[1], r[3], False))
            for n, lst in found.items():
                lst.sort(key=lambda e: (e[0], not e[3]))
                adj[n] = [(nb, rel, fwd) for _, nb, rel, fwd in lst]

    def paths(self, a: int, b: int, max_depth: int = 4,
              limit: int = PATHS) -> list[list[tuple[str, bool, int]]]:
        """The ways a -> b, shortest first, as [(relation, forward, node), ...].

        Every shortest chain, then longer ones for as long as each is another
        way: through nobody an earlier one goes through (a friend's friend at
        the company you both work at is no news) and at most PATH_DETOUR hops
        longer. No two pass the same people — two relations between one pair
        are one way. At most `limit`; [] if unreachable within max_depth.
        `forward` preserves the stored direction so callers can render
        'me -friend-> X' vs 'X <-parent- Y'. Deterministic — the LLM only
        phrases the result.
        """
        found: list[list[tuple[str, bool, int]]] = []
        adj: dict[int, list[tuple[int, str, bool]]] = {}
        used: set[int] = set()
        while a != b and len(found) < limit:
            direct = bool(found) and len(found[0]) == 1
            chains = self._shortest(a, b, max_depth, limit - len(found),
                                    adj, used, direct)
            if not chains:
                break
            if not found:
                max_depth = min(max_depth, len(chains[0]) + PATH_DETOUR)
            found += chains
            used.update(n for chain in chains for _, _, n in chain[:-1])
        return found

    def _shortest(self, a: int, b: int, max_depth: int, limit: int, adj,
                  without: set[int], indirect: bool,
                  ) -> list[list[tuple[str, bool, int]]]:
        """The first `limit` shortest chains a -> b through nobody in
        `without` (nor the tie a-b itself when `indirect`), in edge order.
        Searched from both ends, the smaller ring first, so a hub at one end
        is not walked to find someone two hops away; `adj` is `_expand`'s and
        outlives the call."""
        def steps(n: int):
            for nb, rel, fwd in adj[n]:
                if nb not in without and not (indirect and {n, nb} == {a, b}):
                    yield nb, rel, fwd

        ahead, back = [{a}], [{b}]        # who stands i hops from a, and from b
        known_a, known_b = {a}, {b}
        while not (meet := ahead[-1] & back[-1]):
            if len(ahead) + len(back) - 2 >= max_depth:
                return []
            rings, known = ((ahead, known_a) if len(ahead[-1]) <= len(back[-1])
                            else (back, known_b))
            self._expand(rings[-1], adj)
            ring = {nb for n in rings[-1] for nb, _, _ in steps(n)} - known
            if not ring:
                return []
            known |= ring
            rings.append(ring)
        # Who may stand at each hop: only those with a way on to b, so the
        # walk below never turns back and reads just the chains it returns.
        hops = [meet]
        for ring in ahead[-2::-1]:
            hops.append({n for n in ring if any(nb in hops[-1] for nb, _, _ in steps(n))})
        hops = hops[::-1] + back[-2::-1]

        def walk(n: int, hop: int):
            if hop == len(hops):
                yield []
                return
            self._expand((n,), adj)
            stood: set[int] = set()
            for nb, rel, fwd in steps(n):
                if nb in hops[hop] and nb not in stood:
                    stood.add(nb)
                    for rest in walk(nb, hop + 1):
                        yield [(rel, fwd, nb), *rest]

        return list(islice(walk(a, 1), limit))

    def edges_within(self, roots: list[int], depth: int = 2,
                     cap: int = 20, current: bool = False) -> list[sqlite3.Row]:
        """Every edge reachable within `depth` hops of any root — the
        neighborhood that answers 'whom do I know from <org>' (person->org is
        hop 1, that person's family/friends are hop 2). Rows carry `id`
        (edge.rowid, the same id GET /graph and /delete-edge use) so a
        person-scoped graph view can reference an edge, not just phrase it.
        Past `cap`, the roots' own edges stay, newest first. `current` leaves
        out whoever was put away, but for the roots themselves."""
        adj: dict[int, list[tuple[int, str, bool]]] = {}
        reach = set(roots)
        frontier = set(roots)
        for _ in range(depth):
            self._expand(frontier, adj)
            frontier = {nb for n in frontier for nb, _, _ in adj[n]} - reach
            reach |= frontier
        if not reach:
            return []
        # The ids go in as one JSON value each: a hub's reach is thousands of
        # them, and SQLite caps how many `?` a statement may hold.
        near, of = json.dumps(sorted(reach)), json.dumps(list(roots))
        ids = "(SELECT value FROM json_each(?))"
        shown = (f"AND (pa.status='active' OR pa.id IN {ids}) "
                 f"AND (pb.status='active' OR pb.id IN {ids}) " if current else "")
        return self.con.execute(
            f"SELECT e.rowid AS id, e.*, pa.canonical_name na, pa.kind ka, "
            f"pb.canonical_name nb, pb.kind kb FROM edge e "
            f"JOIN entity pa ON pa.id=e.entity_a JOIN entity pb ON pb.id=e.entity_b "
            f"WHERE +e.tenant_id=? AND +e.status='active' "
            f"AND e.entity_a IN {ids} AND +e.entity_b IN {ids} {shown}"
            f"ORDER BY (e.entity_a IN {ids} OR e.entity_b IN {ids}) DESC, "
            f"e.rowid DESC LIMIT {int(cap)}",
            (self.tenant_id, near, near, *((of, of) if current else ()),
             of, of)).fetchall()

    def neighborhood(self, entity_id: int, depth: int = 1,
                     limit: int = GRAPH_EDGES) -> dict:
        """The map around one entity: its ties and those among whoever it is
        tied to (`edges_within`, 1 hop, ≤`limit`; `more` when some are not
        shown) — and, one hop at a time to `depth`, whatever room is left goes
        to those people's own ties, never to an edge that hangs off nothing on
        the map; nothing put away is on it. Each node of a map of up to
        GRAPH_HINTS carries the hint a "which X?" chip would (a larger one
        leaves it to whoever is asked about). `paths` are the ways there from
        the note-taker, shortest first (`Engine.paths`, ≤GRAPH_PATHS;
        `more_paths` when there are others), each step with what it is to the
        one before (`relation_label`); `path` is the first, None when nothing
        connects you. Bounded whatever the graph's size."""
        edges = self.edges_within([entity_id], depth=1, cap=limit + 1, current=True)
        drawn = {e["id"] for e in edges}
        near = {entity_id}
        for _ in range(depth - 1):
            ring = {i for e in edges for i in (e["entity_a"], e["entity_b"])} - near
            if not ring or len(edges) > limit:
                break
            near |= ring
            for e in self.edges_within(sorted(ring), depth=1, cap=2 * limit + 1,
                                       current=True):
                if e["id"] not in drawn and near & {e["entity_a"], e["entity_b"]}:
                    drawn.add(e["id"])
                    edges.append(e)
        more, edges = len(edges) > limit, edges[:limit]
        near = {i for e in edges for i in (e["entity_a"], e["entity_b"])}
        paths = [[{**self._node(n), "relation": relation_label(rel, fwd)}
                  for rel, fwd, n in chain]
                 for chain in self.paths(self.self_id, entity_id, limit=GRAPH_PATHS + 1)]
        nodes = sorted((self._node(i) for i in near | {entity_id}),
                       key=lambda n: (n["kind"] != "self", n["kind"] != "person",
                                      n["name"]))
        for n in nodes:
            n["hint"] = (None if n["kind"] == "self" or len(nodes) > GRAPH_HINTS
                         else self.describe_entity(n["id"])["hint"])
        return {"nodes": nodes, "edges": edges, "more": more,
                "path": paths[0] if paths else None, "paths": paths[:GRAPH_PATHS],
                "more_paths": len(paths) > GRAPH_PATHS}

    def _node(self, entity_id: int) -> dict:
        r = self.entity(entity_id)
        return {"id": r["id"], "name": r["canonical_name"], "kind": r["kind"],
                "kind_word": KIND_WORDS.get(r["kind"]),
                "importance": r["importance"]}

    def fact_history(self, fact_id: int) -> dict:
        """Why a fact is believed (invariants 1 and 2, read back): the fact and
        its `sources`, newest first — the note each version came from, in the
        user's own words, down the `supersedes_fact_id` chain. LookupError for
        a fact that is not this tenant's. One primary-key read per version."""
        out, sources, seen = None, [], set()
        nxt: int | None = fact_id
        while nxt is not None and nxt not in seen and len(sources) < HISTORY_CAP:
            seen.add(nxt)
            r = self.con.execute(
                "SELECT f.*, p.canonical_name, n.raw_transcript, "
                "n.created_at AS said_at FROM fact f "
                "JOIN entity p ON p.id=f.entity_id "
                "LEFT JOIN note n ON n.id=f.source_note_id "
                "WHERE f.id=? AND f.tenant_id=?", (nxt, self.tenant_id)).fetchone()
            if r is None:
                if out is None:
                    raise LookupError(f"unknown fact: {fact_id}")
                break
            out = out or {"fact_id": r["id"], "entity_id": r["entity_id"],
                          "entity": r["canonical_name"], "text": r["text"],
                          "label": self.fact_label(r), "status": r["status"],
                          "sources": sources}
            at = r["said_at"] if r["said_at"] is not None else r["created_at"]
            said = _dt.datetime.fromtimestamp(at, self._tzinfo())
            sources.append({
                "text": r["text"], "label": self.fact_label(r),
                "words": r["raw_transcript"], "ago": self.age_phrase(at),
                "said": f"{date_label(said.date().isoformat())}, {said:%H:%M}"})
            nxt = r["supersedes_fact_id"]
        return out

    @staticmethod
    def fact_label(r) -> str | None:
        """When a fact happens, to show as is ("Mon 10 Aug, 09:00", "every
        Mon"); None when undated."""
        if not r["event_date"]:
            return None
        day = repeat_label(r["recurrence"], r["event_date"]) or date_label(r["event_date"])
        return ", ".join(x for x in (day, r["event_time"]) if x)

    def said_label(self, ts: float, today: _dt.date | None = None) -> str:
        """The day a fact was told, for a timeline's margin: "12 Jul", and
        once the year is another, "Jul 2025"."""
        day = _dt.datetime.fromtimestamp(ts, self._tzinfo()).date()
        label = date_label(day.isoformat(), weekday=False)
        if day.year == (today or self.today_date()).year:
            return label
        return f"{label.split(' ')[1]} {day.year}"

    def resolve_lookup(self, name: str, kind: str | None = "person",
                       note_vec: list[float] | None = None
                       ) -> tuple[str, int | None, list[int]]:
        """Resolve a name a READ path was handed: (decision, entity_id, ids).

        Invariant 3 is not a property of the write path — it is a property of
        ambiguous names, and "/facts arjun" against two Arjuns has no more of a
        safe winner than an ingest does. Same slate as `_resolve_mention` (exact
        aliases ∪ ER rivals), so a listing and an ingest never disagree about
        who is a candidate.

        What a read must NOT do is `_park`. Parking exists to hold a note's
        unwritten content until the answer arrives; a lookup carries no payload,
        so the chosen id travels in the callback itself and nothing is persisted.
        A parked read would leave a `pending_reference` row behind every time a
        user idly listed a name and never tapped — the junk accumulation
        invariant 3 exists to prevent.

        A self mention ("me", "myself") is the reserved SELF node (invariant
        10), never scored — the same routing ingest applies — so "/facts me"
        is the note-taker's own card, with its `profile`.

        The mention IS the whole query here, so `transcript=name`: there is no
        surrounding note for s_ctx to score against. Pass `note_vec` to keep the
        embed outside the DB lock (invariant 16).

        `kind=None` is a lookup by name alone ("/facts car", "/brief Zoho"):
        whatever the name names, of any kind. Kinds never cross-match, so each
        kind is resolved on its own and the answers compete under invariant
        3's own rule — an exact name is structural: holders in ONE kind settle
        the kind (the ordinary per-kind rules then apply, a namesake still
        asks); holders in two kinds are a question; with no exact holder the
        kinds whose ER found anyone are unioned, one kind binds as it would
        alone, several ask.
        """
        if is_self_mention(name):            # "me": the one reserved node
            return self.BIND, self.self_id, [self.self_id]
        if kind is None:
            return self._resolve_any_kind(name, note_vec)
        kind = kind if kind in KINDS else "person"
        return self._resolve_mention(
            name, kind, name, note_vec,
            er.Corpus.load(self.con, self.tenant_id, kind))

    def _resolve_any_kind(self, name: str, note_vec: list[float] | None
                          ) -> tuple[str, int | None, list[int]]:
        exact = {k: ids for k in KIND_ORDER
                 if (ids := self._exact_candidates(name, k))}
        if len(exact) > 1:
            return self.ASK, None, [i for ids in exact.values() for i in ids]
        kinds = tuple(exact) or KIND_ORDER
        found = []
        for k in kinds:
            decision, pid, ids = self._resolve_mention(
                name, k, name, note_vec, er.Corpus.load(self.con, self.tenant_id, k))
            if decision != self.NEW or ids:
                found.append((decision, pid, ids))
        if len(found) == 1:
            return found[0]
        if not found:
            return self.NEW, None, []
        return self.ASK, None, [i for _, pid, ids in found
                                for i in (ids or [pid]) if i is not None]

    def describe_entity(self, pid: int) -> dict:
        """Identify an entity well enough for a human to recognise it in a
        confirm chip: kind + the one fact that most distinguishes it.
        '/confirm 7 4' is unanswerable; 'the Zoho where Doshak works' is not."""
        p = self.entity(pid)
        if p is None:
            return {"id": pid, "name": "?", "kind": "person", "kind_word": None,
                    "hint": None}
        # Candidate choices should first explain the person's relation to the
        # note-taker — "your spouse" distinguishes duplicate names better than
        # an arbitrary old fact. But a generic "knows" (every contact "knows"
        # the user) neither reads well as "your knows" nor tells two duplicates
        # apart, so it yields to a real distinguishing fact.
        self_edge = self.con.execute(
            # Each end on its own index, like `_expand`: an OR over the two (or
            # a bare tenant_id) reads every active edge of the tenant.
            "SELECT relation, entity_a, rowid AS id FROM edge WHERE +tenant_id=? "
            "AND entity_a=? AND entity_b=? AND +status='active' UNION ALL "
            "SELECT relation, entity_a, rowid FROM edge WHERE +tenant_id=? "
            "AND entity_a=? AND entity_b=? AND +status='active' "
            "ORDER BY id LIMIT 1",
            (self.tenant_id, pid, self.self_id,
             self.tenant_id, self.self_id, pid)).fetchone()
        hint = None
        if self_edge and self_edge["relation"] not in _GENERIC_SELF_RELATIONS:
            hint = self._self_hint(self_edge)
        if hint is None:                        # the single most-distinguishing fact
            top = self.briefing_by_id(pid, top=1)
            if top:
                hint = top[0][1]["text"]
        if hint is None:                        # no facts: a non-generic edge
            e = self.con.execute(
                "SELECT e.relation, pa.canonical_name na, pb.canonical_name nb, "
                "e.entity_a FROM edge e "
                "JOIN entity pa ON pa.id=e.entity_a JOIN entity pb ON pb.id=e.entity_b "
                "WHERE e.rowid IN (SELECT rowid FROM edge WHERE entity_a=? "
                "UNION ALL SELECT rowid FROM edge WHERE tenant_id=? AND entity_b=?) "
                "AND +e.tenant_id=? AND +e.status='active' "
                "AND e.relation NOT IN (%s) ORDER BY e.rowid LIMIT 1"
                % ",".join("?" * len(_GENERIC_SELF_RELATIONS)),
                (pid, self.tenant_id, pid, self.tenant_id,
                 *_GENERIC_SELF_RELATIONS)).fetchone()
            if e:
                rel = e["relation"].replace("_", " ")
                # From the subject's side "works at Zoho"; from the object's
                # "Doshak works there" — never "works at Doshak" for the org.
                end = relation_label(e["relation"], False)
                hint = (f"{rel} {e['nb']}" if e["entity_a"] == pid
                        else f"{e['na']} {end if end.endswith(' there') else rel}")
        if hint is None and self_edge:          # last resort: "your knows" beats nothing
            hint = self._self_hint(self_edge)
        return {"id": pid, "name": p["canonical_name"], "kind": p["kind"],
                "kind_word": KIND_WORDS.get(p["kind"]), "hint": hint}

    def _self_hint(self, edge) -> str:
        """An edge with the note-taker, phrased from their side: "your spouse"
        when it points at you, "yours" / "where you work" when you are its
        subject — "your owns" and "your works at" read as nonsense."""
        rel = edge["relation"]
        if edge["entity_a"] == self.self_id:
            if ROLE_WALK.get(rel) == "either":      # symmetric: spouse, friend …
                pass
            elif rel in _INVERSE_RELATIONS:          # "you parent X": your child
                rel = _INVERSE_RELATIONS[rel]
            else:
                return _SELF_SUBJECT_HINTS.get(rel, f"you: {rel.replace('_', ' ')}")
        # What they are to you: "your parent", "your client" — or, where that
        # is a phrase, "reports to you".
        end = relation_label(rel, False)
        return (end.replace("to them", "to you") if end.endswith("to them")
                else f"your {end}")

    def merge_entity(self, dup_id: int, target_id: int) -> None:
        """User confirmed a gray-zone match: fold dup into target. Facts,
        aliases and edges move; provenance untouched; dup row removed."""
        self._merge_rows(dup_id, target_id)
        self.con.commit()

    def _merge_rows(self, dup_id: int, target_id: int) -> None:
        """merge_entity inside the caller's transaction."""
        if not (self._owns_entity(dup_id) and self._owns_entity(target_id)):
            raise ValueError("merge targets must belong to this tenant")
        if dup_id == self.self_id or target_id == self.self_id:
            raise ValueError("cannot merge SELF")
        # Every statement below moves rows from dup to target and then DELETEs
        # what is left on dup. With dup == target nothing moves and the deletes
        # erase the entity's aliases, contacts, edges and finally the row itself.
        if dup_id == target_id:
            raise ValueError(f"cannot merge #{dup_id} into itself")
        c = self.con
        tid = self.tenant_id
        # The merge answers what every note bound to dup was scored on: its
        # mention (one of dup's names) was the target after all. Read before
        # the rows move; only rows naming the target are labelled — the other
        # candidates of those passes are unknown, not wrong.
        names = [r[0] for r in c.execute(
            "SELECT name FROM alias WHERE entity_id=? AND tenant_id=?",
            (dup_id, tid))]
        if names:
            self._record_er_outcome(self._notes_about(dup_id), [target_id],
                                    mentions=names, candidates=[target_id])
        c.execute("UPDATE fact SET entity_id=? WHERE entity_id=? AND tenant_id=?",
                  (target_id, dup_id, tid))
        c.execute("UPDATE OR IGNORE fact_participant SET entity_id=? "
                  "WHERE entity_id=? AND tenant_id=?",
                  (target_id, dup_id, tid))
        c.execute("DELETE FROM fact_participant WHERE entity_id=? AND tenant_id=?",
                  (dup_id, tid))
        # A channel both hold collides on UNIQUE and the dup's copy is dropped
        # below — so when the dup's copy is believed and the target's retired,
        # the target's is revived first, or merging would lose a live number.
        c.execute("UPDATE contact SET status='active' WHERE tenant_id=? "
                  "AND entity_id=? AND status='stale' AND EXISTS ("
                  "SELECT 1 FROM contact d WHERE d.tenant_id=contact.tenant_id "
                  "AND d.entity_id=? AND d.channel=contact.channel "
                  "AND d.value=contact.value AND d.status='active')",
                  (tid, target_id, dup_id))
        c.execute("UPDATE OR IGNORE contact SET entity_id=? WHERE entity_id=? AND tenant_id=?",
                  (target_id, dup_id, tid))
        c.execute("DELETE FROM contact WHERE entity_id=? AND tenant_id=?", (dup_id, tid))
        c.execute("UPDATE gift SET entity_id=? WHERE entity_id=? AND tenant_id=?",
                  (target_id, dup_id, tid))
        c.execute("UPDATE media SET entity_id=? WHERE entity_id=? AND tenant_id=?",
                  (target_id, dup_id, tid))
        # A name both hold follows the contact rule above: the one still in
        # use wins over the target's retired copy.
        c.execute("UPDATE alias SET status='active', retracted_note_id=NULL "
                  "WHERE tenant_id=? AND entity_id=? AND status='stale' "
                  "AND name IN (SELECT name FROM alias WHERE entity_id=? "
                  "AND status='active')", (tid, target_id, dup_id))
        c.execute("UPDATE OR IGNORE alias SET entity_id=? WHERE entity_id=? AND tenant_id=?",
                  (target_id, dup_id, tid))
        c.execute("DELETE FROM alias WHERE entity_id=? AND tenant_id=?", (dup_id, tid))
        # The token index follows its alias, or the merged-away name stops
        # blocking and the survivor becomes unfindable by that spelling.
        c.execute("UPDATE OR IGNORE alias_token SET entity_id=? "
                  "WHERE entity_id=? AND tenant_id=?", (target_id, dup_id, tid))
        c.execute("DELETE FROM alias_token WHERE entity_id=? AND tenant_id=?",
                  (dup_id, tid))
        c.execute("UPDATE OR IGNORE edge SET entity_a=? WHERE entity_a=? AND tenant_id=?",
                  (target_id, dup_id, tid))
        c.execute("UPDATE OR IGNORE edge SET entity_b=? WHERE entity_b=? AND tenant_id=?",
                  (target_id, dup_id, tid))
        c.execute("DELETE FROM edge WHERE tenant_id=? AND (entity_a=? OR entity_b=?)",
                  (tid, dup_id, dup_id))
        # A keep-in-touch rhythm set on the dup survives when the target has
        # none; the dup's ledger rows (nudges, snoozes) follow it — a row the
        # target already holds for that day is the same push, and dropped.
        c.execute("UPDATE entity SET (touch_every_days, touch_every_since) = ("
                  "SELECT touch_every_days, touch_every_since FROM entity "
                  "WHERE id=? AND tenant_id=?) WHERE id=? AND tenant_id=? "
                  "AND touch_every_days IS NULL", (dup_id, tid, target_id, tid))
        c.execute("UPDATE OR IGNORE notification_log SET entity_id=? "
                  "WHERE entity_id=? AND tenant_id=?", (target_id, dup_id, tid))
        c.execute("DELETE FROM notification_log WHERE entity_id=? AND tenant_id=?",
                  (dup_id, tid))
        self._repoint_same_person(dup_id, target_id)
        if self.entity(dup_id)["status"] == "active":    # one of them is current
            self._bring_back([target_id])
        c.execute("DELETE FROM entity WHERE id=? AND tenant_id=?", (dup_id, tid))

    def _supersede_copy(self, old: sqlite3.Row,
                        remap: dict[int, int] | None = None, retire: bool = True,
                        **changes) -> int:
        """Supersede `old` (a `SELECT * FROM fact` row) with a copy carrying
        `changes` — the ONE way a fact is re-filed (invariant 1: the original
        flips stale, the copy records supersedes_fact_id). Columns are copied
        from the row itself, never from a hand-kept list, so a column a later
        migration adds (interaction) cannot be silently dropped by a copy.
        Same text, same embedder space: the vector transfers by blob (no
        network — safe under the lock). Participants follow, their entity ids
        through `remap`. `retire=False` keeps `old` standing: one occurrence of
        a series moved (a snoozed weekly reminder) is a copy of it, and the
        series goes on. Caller owns the transaction."""
        own = ("id", "status", "supersedes_fact_id")
        cols = [k for k in old.keys() if k not in own]
        unknown = set(changes) - set(cols)
        if unknown:
            raise ValueError(f"not a fact column: {sorted(unknown)}")
        values = {**{k: old[k] for k in cols}, **changes,
                  "status": "active", "supersedes_fact_id": old["id"]}
        c, tid, remap = self.con, old["tenant_id"], remap or {}
        nid = c.execute(
            f"INSERT INTO fact({','.join(values)}) "
            f"VALUES({','.join('?' * len(values))})",
            list(values.values())).lastrowid
        c.execute(
            "INSERT INTO fact_vec(fact_id, tenant_id, embedding) "
            "SELECT ?, tenant_id, embedding FROM fact_vec WHERE fact_id=? "
            "AND tenant_id=?", (nid, old["id"], tid))
        for fp in c.execute(
                "SELECT * FROM fact_participant WHERE tenant_id=? AND fact_id=?",
                (tid, old["id"])).fetchall():
            c.execute(
                "INSERT OR IGNORE INTO fact_participant(tenant_id,fact_id,"
                "entity_id,role,source_note_id,created_at) VALUES(?,?,?,?,?,?)",
                (tid, nid, remap.get(fp["entity_id"], fp["entity_id"]),
                 fp["role"], fp["source_note_id"], fp["created_at"]))
        if retire:
            c.execute("UPDATE fact SET status='stale' WHERE id=? AND tenant_id=?",
                      (old["id"], tid))
        return nid

    def split_fact(self, fact_id: int, target_id: int | None = None,
                   new_name: str | None = None,
                   correction_note_id: int | None = None) -> dict:
        """merge_entity's inverse — the recovery path for a silent wrong bind.

        "That wasn't the Sahal I know": the note behind `fact_id` was filed
        against the wrong same-named person. No detector can catch every such
        collision at ingest time (the distinguishing information is often not
        in the note), so being able to repair one cheaply is what makes silent
        binding safe at all. Everything that note wrote against that entity
        moves to the right person: facts supersede-and-recreate (invariant 1 —
        the misattribution stays auditable as stale history, never rewritten),
        edges retract-and-recreate, vectors copy by blob (same text, same
        embedder space — zero network, safe under the lock).

        Where they move: `target_id` names an EXISTING person ("it was Shahal,
        not Sahal"); otherwise a new entity is created — named `new_name` when
        the correction names someone unknown, else a namesake ("that was
        another Sahal"). A namesake makes the name ambiguous ON PURPOSE: every
        future bare mention hits the ≥2-candidates path and asks (self-heal).

        `correction_note_id` is provenance for WHY the rows flipped — the
        correction utterance's note — falling back to the original note.
        """
        f = self.con.execute(
            "SELECT * FROM fact WHERE id=? AND tenant_id=?",
            (fact_id, self.tenant_id)).fetchone()
        if f is None:
            raise ValueError(f"unknown fact: {fact_id}")
        wrong, note_id = f["entity_id"], f["source_note_id"]
        if wrong == self.self_id:
            raise ValueError("cannot split facts off the reserved SELF entity")
        ent = self.entity(wrong)
        if ent is None:
            raise ValueError(f"unknown fact: {fact_id}")
        if target_id is not None:
            if target_id == wrong:
                raise ValueError("that is the person the facts are already on")
            if target_id == self.self_id:
                raise ValueError("cannot move facts onto the reserved SELF entity")
            tgt = self.entity(target_id)
            if tgt is None:
                raise ValueError(f"unknown entity: {target_id}")
            if tgt["kind"] != ent["kind"]:
                raise ValueError(
                    f"cannot move facts from a {ent['kind']} to a {tgt['kind']}")
            new_pid, new_name_out = target_id, tgt["canonical_name"]
        else:
            new_pid = er.create_entity(
                self.con, (new_name or ent["canonical_name"]).strip(),
                ent["kind"], self.tenant_id)
            new_name_out = (new_name or ent["canonical_name"]).strip()
        retract_ref = correction_note_id or note_id
        c, tid = self.con, self.tenant_id
        # The split answers the pass that bound this note: `wrong` was not the
        # one meant; a named existing target was (a fresh namesake was never
        # scored — nothing to label).
        same = [target_id] if target_id is not None else []
        self._record_er_outcome([note_id], same, candidates=[wrong, *same])
        self._bring_back(same)

        moved_facts = 0
        for old in c.execute(          # fetchall: the loop inserts into `fact`
                "SELECT * FROM fact WHERE tenant_id=? AND source_note_id=? "
                "AND entity_id=? AND status='active'",
                (tid, note_id, wrong)).fetchall():
            # Participants follow; the wrongly-bound subject becomes the new one.
            self._supersede_copy(old, remap={wrong: new_pid}, entity_id=new_pid)
            moved_facts += 1
        # A shared fact owned by someone else may still list the wrong person as
        # a participant — repoint those rows (they carry no status column).
        # Scoped to OTHER entities' still-active facts: the stale (moved) facts'
        # participant rows are history and must keep their old attribution.
        c.execute(
            "UPDATE OR IGNORE fact_participant SET entity_id=? WHERE tenant_id=? "
            "AND source_note_id=? AND entity_id=? AND fact_id IN ("
            "SELECT id FROM fact WHERE tenant_id=? AND source_note_id=? "
            "AND entity_id!=? AND status='active')",
            (new_pid, tid, note_id, wrong, tid, note_id, wrong))

        moved_edges = 0
        for e in c.execute(
                "SELECT rowid AS id, * FROM edge WHERE tenant_id=? AND "
                "source_note_id=? AND (entity_a=? OR entity_b=?) "
                "AND status='active'", (tid, note_id, wrong, wrong)).fetchall():
            c.execute("UPDATE edge SET status='stale', retracted_note_id=? "
                      "WHERE rowid=? AND tenant_id=?", (retract_ref, e["id"], tid))
            c.execute(
                "INSERT OR IGNORE INTO edge(tenant_id,entity_a,entity_b,relation,"
                "attrs,source_note_id,created_at) VALUES(?,?,?,?,?,?,?)",
                (tid, new_pid if e["entity_a"] == wrong else e["entity_a"],
                 new_pid if e["entity_b"] == wrong else e["entity_b"],
                 e["relation"], e["attrs"], note_id, e["created_at"]))
            moved_edges += 1

        # Gifts and contacts follow like edges: retired on the wrong person,
        # recreated on the right one (the misattribution stays auditable).
        for g in c.execute(
                "SELECT * FROM gift WHERE tenant_id=? AND source_note_id=? "
                "AND entity_id=? AND status='active'",
                (tid, note_id, wrong)).fetchall():
            c.execute("UPDATE gift SET status='stale' WHERE id=? AND tenant_id=?",
                      (g["id"], tid))
            c.execute(
                "INSERT INTO gift(tenant_id, entity_id, item, direction, occasion,"
                "event_date, source_note_id, created_at) VALUES(?,?,?,?,?,?,?,?)",
                (tid, new_pid, g["item"], g["direction"], g["occasion"],
                 g["event_date"], note_id, g["created_at"]))
        for ct in c.execute(
                "SELECT * FROM contact WHERE tenant_id=? AND source_note_id=? "
                "AND entity_id=? AND status='active'",
                (tid, note_id, wrong)).fetchall():
            c.execute("UPDATE contact SET status='stale' WHERE id=? AND tenant_id=?",
                      (ct["id"], tid))
            self._write_contact(new_pid, ct["channel"], ct["value"], note_id,
                                ct["created_at"])
        c.commit()
        return {"new_entity_id": new_pid, "name": new_name_out,
                "moved_facts": moved_facts, "moved_edges": moved_edges,
                "target_existed": target_id is not None}

    def _others(self, entity_id: int) -> sqlite3.Row:
        """The row of an entity the user may rename, put away or forget:
        anyone and anything but themselves. LookupError otherwise."""
        row = self.entity(entity_id)
        if row is None or row["kind"] == "self":
            raise LookupError(f"unknown entity: #{entity_id}")
        return row

    def archive_entity(self, entity_id: int, archived: bool) -> dict:
        """Put someone or something away, or take it back out — a setting on
        the entity like its rhythm, whatever its kind; nothing it holds
        changes. Archived, it is in no list and never brought up (Today, the
        week, a push); a name typed, a question asked or its own page still
        finds it, and telling something new about it brings it back
        (`_bring_back`): a reminder set today must not be a silent one.
        LookupError: unknown, another tenant's, or the note-taker."""
        name = self._others(entity_id)["canonical_name"]
        self.con.execute(
            "UPDATE entity SET status=? WHERE id=? AND tenant_id=?",
            ("archived" if archived else "active", entity_id, self.tenant_id))
        self.con.commit()
        return {"entity_id": entity_id, "name": name, "archived": archived}

    def _bring_back(self, entity_ids) -> None:
        """Whoever of these was put away is current again. No commit."""
        ids = sorted(set(entity_ids))
        self.con.execute(
            "UPDATE entity SET status='active' WHERE tenant_id=? AND status='archived' "
            f"AND id IN ({','.join('?' * len(ids))})", (self.tenant_id, *ids))

    def forget_entity(self, entity_id: int,
                      request: ClientRequest | None = None) -> dict:
        """Forget one person, place or thing and everything believed about it
        — `/forget/{fact_id}` for a whole entity. Append-only like that one
        (invariant 1): rows flip stale, none is deleted; the note that says so
        is what its ties and names name as the reason. A later mention of the
        name is somebody new. Somebody else's memory that merely mentions
        them stays: it is about the other one.

        LookupError: unknown, another tenant's, or the note-taker."""
        row = self._others(entity_id)
        # No name in it: the words of a note are searchable, and the entity it
        # is about is on every row it retires.
        note_id = self._new_note("(deleted)", now(), request)
        gone = self._retire_entity(entity_id, note_id)
        # Not graph: a phrasing of the profile and the last few answers, both
        # of which may still name them.
        for table in ("profile_summary", "conversation_turn"):
            self.con.execute(f"DELETE FROM {table} WHERE tenant_id=?",
                             (self.tenant_id,))
        answer = {"forgotten": entity_id, "name": row["canonical_name"],
                  "kind": row["kind"], **gone}
        self.record_receipt(note_id, answer)
        self.con.commit()
        return answer

    def _retire_entity(self, entity_id: int, note_id: int | None) -> dict:
        """Everything an entity holds, retired with it: its facts, both ends
        of its ties, gifts, contact details, names (so no lookup finds it) and
        rhythm. How many facts and ties that was. Index seeks. No commit."""
        con, key = self.con, (self.tenant_id, entity_id)
        facts = con.execute(
            "UPDATE fact SET status='stale' WHERE tenant_id=? AND entity_id=? "
            "AND status<>'stale'", key).rowcount
        # Each end on its own index (see `_expand`).
        ties = sum(con.execute(
            "UPDATE edge SET status='stale', retracted_note_id=? "
            f"WHERE {tenant}=? AND {end}=? AND +status='active'",
            (note_id, *key)).rowcount
            for tenant, end in (("+tenant_id", "entity_a"), ("tenant_id", "entity_b")))
        for table in ("gift", "contact"):
            con.execute(f"UPDATE {table} SET status='stale' WHERE tenant_id=? "
                        "AND entity_id=? AND status='active'", key)
        for name in self.alias_names(entity_id):
            er.retire_alias(con, entity_id, name, note_id)
        con.execute(
            "UPDATE entity SET status='stale', touch_every_days=NULL, "
            "touch_every_since=NULL WHERE tenant_id=? AND id=?", key)
        return {"facts": facts, "ties": ties}

    def rename_entity(self, entity_id: int, name: str, keep_old: bool = True,
                      distinct: bool = False,
                      request: ClientRequest | None = None) -> dict:
        """The user retypes what something is called, on its own page. Like a
        tag or a tapped touch it is a note that says so, so the name has a
        provenance (invariant 2); the old one stays a name it answers to, or
        with `keep_old=False` is retired the way a correction retires one
        (`_drop_name`) — never rewritten in the facts and notes that used it.

        Somebody else of that kind already called this is a question, not a
        second namesake made in silence (invariant 3): nothing is written and
        they come back as `candidates`, for the client to join the two
        (`merge_entity`) or ask again with `distinct`.

        LookupError: unknown, another tenant's, or the note-taker (always "me").
        ValueError: not a name."""
        name = " ".join(name.split())
        if not _names_someone(name):
            raise ValueError(f"{name!r} is not a name")
        row = self._others(entity_id)
        old = row["canonical_name"]
        if name == old:
            return {"renamed": True, "note_id": None, "was": old, "candidates": [],
                    "entity": self.describe_entity(entity_id)}
        others = [i for i in self._exact_candidates(name, row["kind"]) if i != entity_id]
        if others and not distinct:
            return {"renamed": False, "note_id": None, "was": old,
                    "candidates": [self.describe_entity(i) for i in others],
                    "entity": self.describe_entity(entity_id)}
        note_id = self._new_note(f"(renamed: {old} = {name})", now(), request)
        er.add_alias(self.con, entity_id, name, self.tenant_id, declared=True,
                     note_id=note_id)
        self.con.execute("UPDATE entity SET canonical_name=? WHERE id=? AND tenant_id=?",
                         (name, entity_id, self.tenant_id))
        if not keep_old and old.casefold() != name.casefold():
            self._drop_name(entity_id, old, note_id)
        answer = {"renamed": True, "note_id": note_id, "was": old, "candidates": [],
                  "entity": self.describe_entity(entity_id)}
        self.record_receipt(note_id, answer)
        self.con.commit()
        return answer

    def add_alias_explicit(self, name: str, alias: str) -> dict:
        """User-declared nickname: '/alias Dishana = Disha'. Resolves the base
        by exact alias (or '#<id>'), then teaches the spelling — after which
        both names resolve to her and neither ever asks. Ambiguous base returns
        the slate instead of guessing (invariant 3)."""
        name, alias = name.strip(), alias.strip()
        if not name or not alias:
            raise ValueError("both a name and an alias are required")
        if is_self_mention(alias):
            raise ValueError(f"{alias!r} is reserved for the note-taker")
        if is_self_mention(name):
            ids = [self.self_id]
        elif (pid := _entity_id(name)) is not None:
            ids = [pid] if (self._owns_entity(pid) and pid != self.self_id) else []
        else:
            ids = []
            for kind in KIND_ORDER:
                ids = self._exact_candidates(name, kind)
                if ids:
                    break
        if not ids:
            raise ValueError(f"no entity called {name!r} — say a note about "
                             f"them first, or use #<id> from /entities")
        if len(ids) > 1:
            return {"added": False,
                    "candidates": [self.describe_entity(i) for i in ids]}
        er.add_alias(self.con, ids[0], alias, self.tenant_id, declared=True)
        self._promote(ids[0], alias)             # "/alias wife = Disha"
        self.con.commit()
        return {"added": True, "entity_id": ids[0], "alias": alias,
                "entity": self.describe_entity(ids[0])}

    def new_person(self, name: str) -> int:
        """Somebody met only by a name somebody typed (a photo's caption), for
        a caller whose lookup found nobody. ValueError: not a name. No commit."""
        name = " ".join(name.split())
        if not _names_someone(name):
            raise ValueError(f"unknown person: {name}")
        return er.create_entity(self.con, name, "person", self.tenant_id)

    def attach_photo(self, entity_id: int, local_path: str,
                     tg_file_id: str | None = None,
                     caption: str | None = None) -> int:
        """A photo of someone or something — the note-taker too — and its id.
        Whose it is was settled by the caller: by id, or by a lookup that asks
        when a name is two people's (invariant 3). A photo says as much as a
        note does: whoever was put away is back. LookupError: unknown or
        another tenant's."""
        if self.entity(entity_id) is None:
            raise LookupError(f"unknown person: #{entity_id}")
        photo_id = self.con.execute(
            "INSERT INTO media(tenant_id, entity_id, local_path, tg_file_id, caption, "
            "created_at) VALUES(?,?,?,?,?,?)",
            (self.tenant_id, entity_id, local_path, tg_file_id, caption, now())).lastrowid
        self._bring_back([entity_id])
        self.con.commit()
        return photo_id

    def photos(self, entity_id: int) -> list[sqlite3.Row]:
        """Someone's photos, newest first: one seek on media_entity."""
        return self.con.execute(
            "SELECT id, tg_file_id, caption, created_at FROM media WHERE tenant_id=? "
            "AND entity_id=? AND status='active' ORDER BY created_at DESC, id DESC",
            (self.tenant_id, entity_id)).fetchall()

    def photo_path(self, photo_id: int) -> str | None:
        """Where a photo's file was put, while it may be seen: not one taken
        back, nor one of somebody forgotten. A path is data; `MediaStore.resolve`
        decides whether it is served."""
        row = self.con.execute(
            "SELECT m.local_path FROM media m JOIN entity p ON p.id=m.entity_id "
            "WHERE m.id=? AND m.tenant_id=? AND m.status='active' AND p.status<>'stale'",
            (photo_id, self.tenant_id)).fetchone()
        return None if row is None else row["local_path"]

    def retire_photo(self, photo_id: int) -> bool:
        """Take a photo back: it is shown nowhere any more. A status flip like
        every other row's (invariant 1). False: no such photo here."""
        done = self.con.execute(
            "UPDATE media SET status='stale' WHERE id=? AND tenant_id=? "
            "AND status='active'", (photo_id, self.tenant_id)).rowcount
        self.con.commit()
        return bool(done)

    def search_notes(self, query: str, limit: int = NOTE_TOP_K,
                     current: bool = False) -> list[sqlite3.Row]:
        """The user's own words that match `query`, best first — (id,
        created_at, snippet). The recall net under the graph: a detail no
        extraction kept is still in its note. `current=True` (what synthesis
        reads) keeps only words the user still stands by: not a note an edit
        replaced (`revises_note_id`), nor one whose every fact was retired —
        "moving in March" after "april actually" says nothing true any more —
        nor one that wrote anything about somebody forgotten since: its words
        would say it all again. A search the user runs sees everything they
        said but the replaced. BM25 over `note_fts` (the
        porter-stemmed index of migration 14), tenant-filtered like fact
        retrieval; the filters are index seeks (note_revises, each table's
        *_source_note) on the matches only."""
        q = fts_query(query)
        if not q or limit <= 0:
            return []
        by_note = "x.tenant_id=n.tenant_id AND x.source_note_id=n.id"
        about = " UNION ALL ".join(
            [f"SELECT x.{col} FROM {table} x WHERE {by_note}" for table, col in (
                ("fact", "entity_id"), ("edge", "entity_a"), ("edge", "entity_b"),
                ("gift", "entity_id"), ("contact", "entity_id"), ("alias", "entity_id"))]
            + ["SELECT fp.entity_id FROM fact x JOIN fact_participant fp "
               f"ON fp.fact_id=x.id WHERE {by_note}"])
        retired = ("AND NOT (EXISTS(SELECT 1 FROM fact f WHERE f.tenant_id=n.tenant_id "
                   "AND f.source_note_id=n.id) AND NOT EXISTS(SELECT 1 FROM fact f "
                   "WHERE f.tenant_id=n.tenant_id AND f.source_note_id=n.id "
                   "AND +f.status!='stale')) "
                   f"AND NOT EXISTS(SELECT 1 FROM ({about}) a JOIN entity p "
                   "ON p.id=a.entity_id WHERE p.status='stale') " if current else "")
        return self.con.execute(
            "SELECT n.id, n.created_at, snippet(note_fts, 0, '', '', '…', ?) "
            "AS snippet FROM note_fts JOIN note n ON n.id=note_fts.rowid "
            "WHERE note_fts MATCH ? AND n.tenant_id=? "
            "AND NOT EXISTS(SELECT 1 FROM note r WHERE r.revises_note_id=n.id) "
            f"{retired}ORDER BY bm25(note_fts), n.id DESC LIMIT ?",
            (NOTE_SNIPPET_TOKENS, q, self.tenant_id, int(limit))).fetchall()

    def resolve_loop(self, fact_id: int, series: bool = False,
                     now: float | None = None) -> dict:
        """Tick off a loop. Only an ACTIVE fact flips: a tap on an offer can
        land after an edit or correction retired the loop, and a stale fact
        stays stale — history says it was withdrawn, not done.

        A repeating loop is done ONE OCCURRENCE at a time: the occurrence
        nearest today (extract.nearest_occurrence — the briefing's own) is
        recorded `done` in the ledger, so its reminder is never pushed ("paid
        the rent" on the 28th settles the 1st; tapped on Tuesday, Monday's is
        done late and next Monday still comes) and the routine's history
        shows it (`routines`) — unless it fell before the routine was told,
        which never happened; the series
        stands, and the answer names its `next` occurrence. `series=True`
        ends the routine itself — the same status flip as a one-shot, whose
        `done` is recorded on the day it was ticked off (what `recap` counts)."""
        now = time.time() if now is None else now
        row = self.con.execute(
            "SELECT event_date, event_time, recurrence, is_loop, created_at FROM fact "
            "WHERE id=? AND tenant_id=? AND status='active'",
            (fact_id, self.tenant_id)).fetchone()
        if row is None or not row["recurrence"] or series:
            flipped = self.con.execute(
                "UPDATE fact SET status='resolved' WHERE id=? AND tenant_id=? "
                "AND status='active'", (fact_id, self.tenant_id)).rowcount
            if flipped and row["is_loop"] and not series:   # ended is not done
                self._settle(fact_id, self.today_date(now).isoformat(), now, "done")
            self.con.commit()
            return {"resolved": fact_id}
        today, rule = self.today_date(now), row["recurrence"]
        anchor = _dt.date.fromisoformat(row["event_date"])
        occ = nearest_occurrence(anchor, rule, today)
        if _series_days(row, occ, occ, self._tzinfo()):    # not before it was told
            self._settle(fact_id, occ.isoformat(), now, "done")
        nxt = occurrence_from(anchor, rule, max(occ, today - _dt.timedelta(days=1))
                              + _dt.timedelta(days=1))
        self.con.commit()
        return {"resolved": fact_id, "repeats": rule,
                "next": nxt.isoformat() if nxt else None}

    def _settle(self, fact_id: int, day: str, now: float, how: str) -> None:
        """One occurrence of a series needs no reminder, and says why: `done`
        (the user ticked it off) or `moved` (a snooze put a copy elsewhere) —
        a delivered ledger row of that reason (SETTLED_BY), once per day. A
        push already in flight for it keeps its own `reminder` row: a done is
        never mistaken for a delivery, nor a delivery for a done."""
        self._lease(how, day, fact_id=fact_id, now=now, delivered=True)

    # ---------------- retrieval (§6) ----------------
    def ask(self, query: str, person: str | None = None, top: int = 5,
            *, entity_id: int | None = None,
            query_vec: list[float] | None = None,
            nearest: list[int] | None = None) -> list[sqlite3.Row]:
        """Retrieve facts, optionally scoped to an already-resolved entity id.

        `query_vec` lets the caller embed the query BEFORE taking the lock (a
        network call once the embedder is semantic — Phase 2 query path), and
        `nearest` lets it rank the vectors there too (`vectors`), for the same
        scope: then no vector is read or scored here."""
        if person and entity_id is not None:
            raise ValueError("pass either person or entity_id, not both")
        if query_vec is None and (person or nearest is None):
            query_vec = self.embedder.embed(query)
        pid = entity_id
        if person:
            r = er.resolve(self.con, person, query, tenant_id=self.tenant_id,
                           embedder=self.embedder, note_vec=query_vec)
            pid = r.entity_id
        held, hargs = self.facts_held([pid]) if pid is not None else ("", ())
        pfilter = f"AND {held}" if held else ""
        pargs = (self.tenant_id, *hargs)

        # Retriever 1: BM25 via FTS5 (`fts_query`). If nothing survives
        # tokenization, skip FTS entirely and let the cosine retriever carry
        # the query (RRF tolerates an empty list).
        fts_q = fts_query(query)
        lex: list[int] = []
        if fts_q:
            lex = [r["id"] for r in self.con.execute(
                f"SELECT f.id FROM fact_fts ft JOIN fact f ON f.id=ft.rowid "
                f"WHERE fact_fts MATCH ? AND f.tenant_id=? AND f.status='active' {pfilter} "
                f"ORDER BY bm25(fact_fts) LIMIT 20", (fts_q, *pargs))]

        # Retriever 2: brute-force cosine — ranked by the caller outside the
        # lock when it passes `nearest` (`vectors(...).nearest(...)`, the same
        # scope), else here.
        sem = (nearest if nearest is not None
               else self.vectors(pid).nearest(query_vec, SEM_TOP_K))

        # Reciprocal Rank Fusion
        rrf: dict[int, float] = {}
        for lst in (lex, sem):
            for rank, fid in enumerate(lst, 1):
                rrf[fid] = rrf.get(fid, 0.0) + 1.0 / (RRF_K + rank)
        ordered = sorted(rrf, key=rrf.get, reverse=True)[:top]
        if not ordered:
            return []
        ph = ",".join("?" * len(ordered))
        # status again: a fact ranked outside the lock may have been retracted
        # since.
        rows = self.con.execute(
            f"SELECT f.*, p.canonical_name FROM fact f JOIN entity p ON p.id=f.entity_id "
            f"WHERE f.tenant_id=? AND f.status='active' AND f.id IN ({ph})",
            (self.tenant_id, *ordered)).fetchall()
        by_id = {r["id"]: r for r in rows}
        return [by_id[i] for i in ordered if i in by_id]

    def vectors(self, entity_id: int | None = None) -> embed.Vectors:
        """The active fact vectors `ask` ranks — the tenant's, or those held by
        one entity — read under the lock and ranked off it
        (`Vectors.nearest`), so a question's scan never holds the lock."""
        held, hargs = (self.facts_held([entity_id]) if entity_id is not None
                       else ("", ()))
        return embed.Vectors(self.con.execute(
            "SELECT f.id, v.embedding FROM fact_vec v JOIN fact f ON f.id=v.fact_id "
            f"WHERE f.tenant_id=? AND f.status='active' {'AND ' + held if held else ''}",
            (self.tenant_id, *hargs)))

    def facts_listed(self, sel, entity_ids=None,
                     limit: int = LIST_TOP_K) -> tuple[list[sqlite3.Row], int]:
        """(rows newest first, total): the active facts a `ListSelector`
        selects — its category, open loops, the kind of entity they hang off —
        optionally only those `entity_ids` hold (`facts_held`). The WHAT axis
        read, what answers "all my open to-dos" or "how many health notes":
        ranking returns the few facts most LIKE a question, never a set or its
        size. The total is counted here so the model copies it (invariant 11's
        rule for numbers it would otherwise have to tally).

        Touches are not listed: a call log is the `recent` view and the WHEN
        axis, and one imported chat is a year of `evt` rows that would bury
        every real event. Each selector seeks its own partial index
        (`fact_category`, `fact_open` — migration 12), newest first by the
        rowid the index ends in; with people named, their facts are the seek
        and the unary `+` keeps the selector's index out of the plan."""
        if not sel.selects_facts():
            raise ValueError("a fact listing needs a category or open loops")
        where = ["f.tenant_id=?", "f.status='active'", "f.interaction IS NULL"]
        args: list = [self.tenant_id]
        plus = "+" if entity_ids else ""
        if sel.category:
            where.append(f"{plus}f.category=?")
            args.append(sel.category)
        if sel.open_loops:
            where.append(f"{plus}f.is_loop=1")
        if sel.kind:
            where.append("p.kind=?")
            args.append(sel.kind)
        if entity_ids:
            held, hargs = self.facts_held(entity_ids)
            where.append(held)
            args.extend(hargs)
        else:                               # a list of everything current
            where.append("p.status='active'")
        cond = " AND ".join(where)
        join = "JOIN entity p ON p.id=f.entity_id"
        total = self.con.execute(
            f"SELECT COUNT(*) FROM fact f {join} WHERE {cond}", args).fetchone()[0]
        rows = self.con.execute(
            f"SELECT f.*, p.canonical_name FROM fact f {join} WHERE {cond} "
            "ORDER BY f.id DESC LIMIT ?", (*args, limit)).fetchall()
        return rows, total

    def facts_in_window(self, start: str, end: str,
                        entity_ids: list[int] | None = None,
                        cap: int = 12, told_cap: int | None = None,
                        current: bool = False) -> list[tuple[sqlite3.Row, str | None]]:
        """Active facts a date window selects — the read instrument for
        "anything coming up next month?" (extract.find_window resolves the
        phrase; this resolves the facts). Content retrieval cannot answer a
        question whose only selector is a date range: RRF finds "next month"
        as WORDS, so "nikah on 12th next month" surfaced only when the phrasing
        happened to survive into the fact text. This selects by the indexed
        date columns instead.

        Three arms, deduped by fact id, `cap`-bounded:
        - event: one-shot facts with event_date inside [start, end];
        - series: recurring facts (RECURRENCES) whose first OCCURRENCE in
          the window falls inside it (invariant 13 — a birthday stored as
          1990-08-12 IS "coming up" every August, the rent every month; a plain
          BETWEEN would drop them), by extract.occurrence_from — the one
          recurrence arithmetic, its Feb-29 -> Feb-28 clamp included;
        - told: when the window is not entirely in the future, facts SAVED in
          it (created_at, tenant-tz day bounds — invariant 17). "What did I
          tell you yesterday" is about the recording act, which lives on
          whatever entity the note was about, so this arm answers it even when
          the fact carries no event_date. A future window skips it: nothing
          can have been told in the future. `told_cap` (default: cap) bounds
          this arm alone — a week window over an active journal saves far
          more than it schedules, and the told rows must never crowd the
          dated ones out of the context budget.

        Returns (row, window_date) pairs: window_date is the ISO day the row
        occupies in the window (the occurrence for yearly rows), for the
        caller to render a precomputed distance phrase (invariant 11 — the
        model copies "in 3w", it never subtracts dates); a series' row is its
        next occurrence in the window. None for told-only
        rows, whose _fact_line already carries the saved age. Event rows come
        soonest-first, told-only rows newest-first. `current` (what brings
        things up unasked) skips whoever was put away; a question does not."""
        held, pargs = self.facts_held(entity_ids) if entity_ids else ("", ())
        pfilter = f"AND {held}" if held else ""
        if current:
            pfilter += " AND p.status='active'"
        base = (f"SELECT f.*, p.canonical_name, p.kind FROM fact f "
                f"JOIN entity p ON p.id=f.entity_id "
                f"WHERE f.tenant_id=? AND f.status='active' {pfilter} ")

        dated: list[tuple[str, sqlite3.Row]] = []           # (window_date, row)
        for r in self.con.execute(
                base + "AND f.recurrence IS NULL AND f.event_date IS NOT NULL "
                "AND f.event_date BETWEEN ? AND ? ORDER BY f.event_date "
                f"LIMIT {int(cap)}",
                (self.tenant_id, *pargs, start, end)):
            dated.append((r["event_date"], r))
        start_d = _dt.date.fromisoformat(start)
        end_d = _dt.date.fromisoformat(end)
        for r in self.con.execute(
                base + f"AND f.recurrence IN ({','.join('?' * len(RECURRENCES))}) "
                "AND f.event_date IS NOT NULL",
                (self.tenant_id, *pargs, *RECURRENCES)):
            occ = _series_next(r, start_d)
            if occ is not None and occ <= end_d:
                dated.append((occ.isoformat(), r))
        dated.sort(key=lambda dr: (dr[0], dr[1]["id"]))

        told: list[sqlite3.Row] = []
        if start_d <= self.today_date() and told_cap != 0:
            tz = self._tzinfo()
            lo = _dt.datetime.combine(start_d, _dt.time.min, tz).timestamp()
            hi = _dt.datetime.combine(
                end_d + _dt.timedelta(days=1), _dt.time.min, tz).timestamp()
            told = self.con.execute(
                base + "AND f.created_at >= ? AND f.created_at < ? "
                f"ORDER BY f.created_at DESC "
                f"LIMIT {int(cap if told_cap is None else told_cap)}",
                (self.tenant_id, *pargs, lo, hi)).fetchall()

        out: list[tuple[sqlite3.Row, str | None]] = []
        seen: set[int] = set()
        for wd, r in dated:
            if r["id"] not in seen and len(out) < cap:
                seen.add(r["id"])
                out.append((r, wd))
        for r in told:
            if r["id"] not in seen and len(out) < cap:
                seen.add(r["id"])
                out.append((r, None))
        return out

    # ---------------- briefing (§7) ----------------
    def last_touch(self, entity_ids) -> dict[int, tuple[str, str]]:
        """{entity_id: (date, channel)} — the latest live interaction each
        entity took part in, as a fact's subject or participant ("dinner with
        Arjun and Meera" touched both). One query per batch of ids, never one
        per entity, and index seeks only (fact_tenant_entity for subjects —
        kept beside the participant arm for a restored dump whose subject row
        is missing — fact_participant_entity + the fact primary key for
        participants). Latest = the latest date; same-day ties go to the later
        fact. An entity never touched is absent."""
        best = {}
        for r in self._touch_rows(entity_ids):
            rank = (r["event_date"] or "", r["id"])
            if r["eid"] not in best or rank > best[r["eid"]][0]:
                best[r["eid"]] = (rank, (r["event_date"], r["interaction"]))
        return {eid: touch for eid, (_, touch) in best.items()}

    def _touch_rows(self, entity_ids):
        """Every live interaction each entity took part in — rows of (eid, id,
        event_date, interaction) — the ONE interaction read: last_touch takes
        the latest, a rhythm suggestion the gaps."""
        ids = list(dict.fromkeys(entity_ids))
        tid = self.tenant_id
        for i in range(0, len(ids), 400):          # stay under SQLite's bind cap
            chunk = ids[i:i + 400]
            marks = ",".join("?" * len(chunk))
            yield from self.con.execute(
                "SELECT f.entity_id AS eid, f.id, f.event_date, f.interaction "
                f"FROM fact f WHERE f.tenant_id=? AND f.entity_id IN ({marks}) "
                "AND f.interaction IS NOT NULL AND f.status='active' "
                "UNION SELECT fp.entity_id, f.id, f.event_date, f.interaction "
                "FROM fact_participant fp JOIN fact f ON f.id=fp.fact_id "
                f"WHERE fp.tenant_id=? AND fp.entity_id IN ({marks}) "
                "AND f.tenant_id=? AND f.interaction IS NOT NULL "
                "AND f.status='active'",
                (tid, *chunk, tid, *chunk, tid)).fetchall()

    def briefing(self, person: str, top: int = 3,
                 today: float | None = None) -> list[tuple[float, sqlite3.Row]]:
        """Briefing by NAME: resolved by `resolve_lookup`, the read path's one
        resolver ("me" is SELF; an ambiguous name briefs nobody rather than
        one namesake at random — the server asks instead)."""
        decision, pid, _ = self.resolve_lookup(person)
        if decision != self.BIND or pid is None:
            return []
        return self.briefing_by_id(pid, top, today)

    def briefing_by_id(self, entity_id: int, top: int = 3,
                       today: float | None = None) -> list[tuple[float, sqlite3.Row]]:
        today = today or time.time()
        row = self.con.execute(
            "SELECT importance FROM entity WHERE id=? AND tenant_id=?",
            (entity_id, self.tenant_id)).fetchone()
        if row is None:
            return []
        imp = row[0]
        out = []
        held, args = self.facts_held([entity_id])
        for f in self.con.execute(
                "SELECT f.*, p.canonical_name FROM fact f JOIN entity p ON p.id=f.entity_id "
                f"WHERE f.tenant_id=? AND f.status='active' AND {held}",
                (self.tenant_id, *args)):
            dt_days = max(0.0, (today - f["created_at"]) / 86400.0)
            score = W_LOOP * f["is_loop"] + W_REC * math.exp(-LAMBDA * dt_days) + W_IMP * imp
            ed = _event_epoch(f["event_date"], f["recurrence"], today, self._tzinfo())
            if ed is not None:
                score += W_DATE * math.exp(-abs(ed - today) / 86400.0 / DATE_TAU_DAYS)
            out.append((score, f))
        out.sort(key=lambda x: -x[0])
        return out[:top]

    # ---------------- proactive pushes (due items + delivery ledger) ----------
    # One pipeline, several triggers (OCP: a new reason is a new _due_* arm, not
    # a new endpoint). GET peeks (due_items: no ledger, no clock gates); the
    # pusher claims (claim_due: gates, leases) and acknowledges (ack).

    def due_items(self, within_days: int = 3,
                  now: float | None = None) -> list["DueItem"]:
        """Everything due now, for a side-effect-free peek: dated facts in the
        look-ahead window, reminders whose minute has come, events worth a
        follow-up, people past their keep-in-touch rhythm, a rhythm worth
        offering."""
        now = time.time() if now is None else now
        today = self.today_date(now)
        return (self._due_dated(today, within_days) + self._due_reminders(now)
                + self._due_meetings(now)
                + self._due_followups(today, FOLLOWUP_CAP, now)
                + self._due_overdue(today, OVERDUE_CAP, now)
                + self._due_suggest(today, SUGGEST_CAP))

    def claim_due(self, policy: "PushPolicy", within_days: int = 3,
                  now: float | None = None) -> list[dict]:
        """What to push NOW, each item leased in the ledger (`ledger_ids`; the
        client acks them after a successful send). The server decides timing,
        in the tenant's clock: digests (date, overdue) only once the local hour
        reaches `policy.hour` and never in quiet hours; a reminder at its
        minute, quiet hours or not — the user chose that time. What one ledger
        row is about is `_LEASE_GRAIN`; a row's day is the day it was pushed,
        except a reminder's (its own date: once). A follow-up and a suggestion
        are once EVER — their triggers skip one already delivered — and the
        per-day caps count what was delivered today."""
        now = time.time() if now is None else now
        today = self.today_date(now)
        day = today.isoformat()
        items = self._due_reminders(now) + self._due_meetings(now)
        if policy.digest_open(self.local_now(now)):
            def left(reason: str, cap: int) -> int:
                return cap - self._sent_today(reason, day)
            items = (self._due_dated(today, within_days) + items
                     + self._due_followups(today, left("followup", FOLLOWUP_CAP), now)
                     + self._due_overdue(today, left("overdue", OVERDUE_CAP), now)
                     + self._due_suggest(today, left("suggest", SUGGEST_CAP)))
        out = []
        for item in items:
            grain = self._LEASE_GRAIN[item.reason]
            if grain == "entity":
                ids = [self._lease(item.reason, day, entity_id=item.entity_id,
                                   now=now)]
            else:
                # "first": the item IS its first fact (a reminder, a meeting —
                # the rest is briefing), pushed once for that fact's date;
                # "facts": every fact is its own row, once per push day.
                targets = item.facts[:1] if grain == "first" else item.facts
                leased = [(self._lease(item.reason, f["event_date"]
                                       if grain == "first" else day,
                                       fact_id=f["fact_id"], now=now), f)
                          for f in targets]
                ids = [lid for lid, _ in leased]
                if grain == "facts":
                    facts = [f for lid, f in leased if lid is not None]
                    if facts:
                        item = (self._date_item(item.entity_id, item.entity, facts, today)
                                if item.reason == "date" else replace(item, facts=facts))
            ids = [i for i in ids if i is not None]
            if ids:
                out.append({**item.as_dict(), "ledger_ids": ids})
        set_push_at(self.con, self.tenant_id, self._next_push(policy, now))
        self.con.commit()
        return out

    # What one ledger row is about, per reason: each fact of the push, the
    # push's own (first) fact, or the person.
    _LEASE_GRAIN = {"date": "facts", "followup": "facts", "reminder": "first",
                    "meeting": "first", "overdue": "entity", "suggest": "entity"}

    def _sent_today(self, reason: str, day: str) -> int:
        return self.con.execute(
            "SELECT count(*) FROM notification_log WHERE tenant_id=? "
            "AND sent_date=? AND reason=? AND delivered_at IS NOT NULL",
            (self.tenant_id, day, reason)).fetchone()[0]

    def _delivered(self, reason: str, ids) -> set[int]:
        """The facts — or, for a person-grained reason, the people — a
        `reason` push was ever delivered about (the once-ever reasons). One
        seek of notification_once per batch, by its own expressions."""
        ids, out = list(ids), set()
        key = ("coalesce(entity_id, 0)" if self._LEASE_GRAIN[reason] == "entity"
               else "coalesce(fact_id, 0)")
        lead = "" if key.startswith("coalesce(fact") else "coalesce(fact_id, 0)=0 AND "
        for i in range(0, len(ids), 400):
            chunk = ids[i:i + 400]
            out.update(r[0] for r in self.con.execute(
                f"SELECT {key} FROM notification_log WHERE tenant_id=? "
                f"AND reason=? AND {lead}{key} IN ({','.join('?' * len(chunk))}) "
                "AND delivered_at IS NOT NULL",
                (self.tenant_id, reason, *chunk)))
        return out

    def ack_notifications(self, ids, now: float | None = None) -> int:
        """The client delivered these pushes: their leases become permanent.
        Another tenant's ids match nothing."""
        ids = [int(i) for i in ids][:500]
        if not ids:
            return 0
        n = self.con.execute(
            "UPDATE notification_log SET delivered_at=? WHERE tenant_id=? "
            f"AND delivered_at IS NULL AND id IN ({','.join('?' * len(ids))})",
            (time.time() if now is None else now, self.tenant_id, *ids)).rowcount
        self.con.commit()
        return n

    def _lease(self, reason: str, sent_date: str, fact_id: int | None = None,
               entity_id: int | None = None, now: float | None = None,
               delivered: bool = False) -> int | None:
        """The ONE ledger writer. A new (reason, fact, entity, day) row is a
        fresh lease; an existing one is re-leased only when it was claimed
        more than LEASE_S ago and never acknowledged — a push that failed after
        its claim is retried, never lost and never doubled. None = not yours
        to push. `delivered` records a settled row (a snooze is no push)."""
        now = time.time() if now is None else now
        cur = self.con.execute(
            "INSERT OR IGNORE INTO notification_log(tenant_id, reason, fact_id, "
            "entity_id, sent_date, created_at, delivered_at) VALUES(?,?,?,?,?,?,?)",
            (self.tenant_id, reason, fact_id, entity_id, sent_date, now,
             now if delivered else None))
        if cur.rowcount:
            return cur.lastrowid
        row = self.con.execute(
            "SELECT id FROM notification_log WHERE tenant_id=? AND reason=? "
            "AND coalesce(fact_id, 0)=? AND coalesce(entity_id, 0)=? "
            "AND sent_date=? AND delivered_at IS NULL AND created_at<=?",
            (self.tenant_id, reason, fact_id or 0, entity_id or 0, sent_date,
             now - LEASE_S)).fetchone()
        if row is None:
            return None
        self.con.execute("UPDATE notification_log SET created_at=? WHERE id=?",
                         (now, row["id"]))
        return row["id"]

    @staticmethod
    def _due_fact(f, days_until: int, on: str | None = None) -> dict:
        """A pushed fact; `on` = the occurrence a series is pushed for (its
        event_date in the push — and the day its ledger row is for)."""
        return {"fact_id": f["id"], "text": f["text"], "title": headline(f["text"]),
                "is_loop": bool(f["is_loop"]), "days_until": days_until,
                "event_date": on or f["event_date"], "event_time": f["event_time"],
                "recurrence": f["recurrence"]}

    def _timed(self, lo: _dt.date, hi: _dt.date, is_loop: bool,
               where: str = "", args: tuple = ()) -> list[tuple[sqlite3.Row, _dt.datetime]]:
        """Active TIMED facts occurring in [lo, hi] as (row, the occurrence's
        moment in the tenant clock), soonest first — THE read of "what is
        timed on these days" (loops: reminders; the rest: meetings). One-shots
        by their date, series by every occurrence in the span
        (extract.occurrences); both on fact_dated. A series never occurs
        before it was told: "every day at 9", said at 10, starts tomorrow."""
        tz = self._tzinfo()
        out = []
        for r, day in self._occurring(
                lo, hi, f"AND f.is_loop=? AND f.event_time IS NOT NULL {where}",
                (int(is_loop), *args)):
            try:
                at = _dt.datetime.combine(day, _dt.time.fromisoformat(r["event_time"]), tz)
            except ValueError:
                continue
            if r["recurrence"] is None or at.timestamp() > r["created_at"]:
                out.append((r, at))
        out.sort(key=lambda ra: (ra[1], ra[0]["id"]))
        return out

    def _occurring(self, lo: _dt.date, hi: _dt.date, where: str = "",
                   args: tuple = ()) -> list[tuple[sqlite3.Row, _dt.date]]:
        """Active dated facts occurring in [lo, hi] as (row, day), one pair per
        occurrence — THE occurrence read, under `_timed` (pushes) and `agenda`
        (the calendar): one-shots by their date, series by `_series_days`, both
        seeks on fact_dated. Nothing of someone put away occurs here. `where`
        narrows by fact (f) or entity (p) columns."""
        sel = ("SELECT f.*, p.canonical_name, p.kind FROM fact f JOIN entity p "
               "ON p.id=f.entity_id WHERE f.tenant_id=? AND f.status='active' "
               f"AND f.event_date IS NOT NULL AND p.status='active' {where} ")
        head = (self.tenant_id, *args)
        out = []
        for r in self.con.execute(
                sel + "AND f.recurrence IS NULL AND f.event_date BETWEEN ? AND ?",
                (*head, lo.isoformat(), hi.isoformat())):
            try:
                out.append((r, _dt.date.fromisoformat(r["event_date"])))
            except ValueError:
                continue
        tz = self._tzinfo()
        for r in self.con.execute(
                sel + f"AND f.recurrence IN ({','.join('?' * len(RECURRENCES))}) "
                "AND f.event_date <= ?", (*head, *RECURRENCES, hi.isoformat())):
            out.extend((r, d) for d in _series_days(r, lo, hi, tz))
        return out

    def _settled(self, fact_ids, lo: _dt.date, hi: _dt.date) -> set[tuple[int, str]]:
        """(fact, day) occurrences in [lo, hi] whose reminder is not to be
        pushed: delivered, ticked off ahead ("paid the rent" on the 28th
        settles the 1st) or moved by a snooze — a series' done is a settled
        occurrence, never a resolved series."""
        return set(self._marks(fact_ids, lo, hi))

    def _marks(self, fact_ids, lo: _dt.date, hi: _dt.date) -> dict[tuple[int, str], str]:
        """{(fact, day): how} for the settled occurrences of `fact_ids` in
        [lo, hi] — `how` in SETTLED_BY, the user's own (done, then moved) over a
        delivery when a day holds several. One seek of notification_once per
        batch of 400, bounded by day: a daily routine's years of rows are never
        read for one week."""
        ids, out = list(dict.fromkeys(fact_ids)), {}
        rank = {how: i for i, how in enumerate(SETTLED_BY)}
        for i in range(0, len(ids), 400):
            chunk = ids[i:i + 400]
            for fid, day, how in self.con.execute(
                    "SELECT coalesce(fact_id, 0), sent_date, reason "
                    "FROM notification_log WHERE tenant_id=? AND reason IN "
                    f"({','.join('?' * len(SETTLED_BY))}) AND coalesce(fact_id, 0) "
                    f"IN ({','.join('?' * len(chunk))}) AND coalesce(entity_id, 0)=0 "
                    "AND sent_date BETWEEN ? AND ? AND delivered_at IS NOT NULL",
                    (self.tenant_id, *SETTLED_BY, *chunk,
                     lo.isoformat(), hi.isoformat())):
                if rank[how] > rank.get(out.get((fid, day)), -1):
                    out[(fid, day)] = how
        return out

    # ---------------- the calendar: what occurs when, and what was done ------
    def agenda(self, days: int = 7, start: _dt.date | None = None,
               now: float | None = None) -> list[dict]:
        """Every occurrence in [start, start+days) — the week view: one-shot
        dates, birthdays and routines on each day they occur (a daily routine
        once per day), soonest first, ≤AGENDA_CAP. A touch is not on the
        calendar (it is dated the day it happened); an occurrence a snooze
        moved is not either — its copy stands on the new day. Each entry
        carries its precomputed `label`, `repeat` and `when` (invariant 11)
        and, for a loop, `done` (a series occurrence ticked off; an active
        one-shot is open by definition); someone's yearly day also carries
        `_yearly_day`'s."""
        if not 1 <= days <= AGENDA_MAX_DAYS:
            raise ValueError(f"days must be 1..{AGENDA_MAX_DAYS}")
        today = self.today_date(now)
        start = today if start is None else start
        end = start + _dt.timedelta(days=days - 1)
        occ = self._occurring(start, end, "AND f.interaction IS NULL")
        marks = self._marks([r["id"] for r, _ in occ if r["recurrence"]], start, end)
        out = []
        for r, day in occ:
            how = marks.get((r["id"], day.isoformat()))
            if how != "moved":
                out.append(self._occurrence(r, day, today, how == "done"))
        out.sort(key=lambda o: (o["date"], o["time"] or "99:99", o["fact_id"]))
        out = out[:AGENDA_CAP]
        extra = self._yearly_day([r for r, _ in occ], today)
        for o in out:
            if o["fact_id"] in extra:
                o.update(extra[o["fact_id"]](o["date"]))
        return out

    def _yearly_day(self, rows, today: _dt.date) -> dict:
        """For the yearly days of people among `rows` (birthdays,
        anniversaries — not to-dos): {fact: day -> {"turns", "gift", "hint"}},
        what a card about that day says beside its name. `turns` = "turns 30" /
        "5 years", None unless the user SAID the year (the anchor of "her
        birthday is 3 May" holds a year nobody named); `gift` = the last one;
        `hint` = what they are into, newest first, for the next one."""
        theirs = {r["id"]: r for r in rows if r["kind"] == "person"
                  and r["recurrence"] == "yearly" and not r["is_loop"]}
        if not theirs:
            return {}
        people = {r["entity_id"] for r in theirs.values()}
        given, into = self._last_given(people, today), self._into(people)
        said = self._years_said(theirs.values())

        def on(r):
            def day(iso: str) -> dict:
                n = int(iso[:4]) - int(r["event_date"][:4])
                return {"turns": years_phrase(r["text"], n) if r["id"] in said else None,
                        "gift": given.get(r["entity_id"], "no gift noted yet"),
                        "hint": into.get(r["entity_id"])}
            return day
        return {i: on(r) for i, r in theirs.items()}

    def _years_said(self, facts) -> set[int]:
        """Of dated `facts`, those whose own note names the year they carry
        (their notes by primary key)."""
        by_note = defaultdict(list)
        for f in facts:
            by_note[f["source_note_id"]].append(f)
        ids, out = list(by_note), set()
        for i in range(0, len(ids), 400):
            chunk = ids[i:i + 400]
            for n in self.con.execute(
                    "SELECT id, raw_transcript FROM note WHERE +tenant_id=? AND id IN "
                    f"({','.join('?' * len(chunk))})", (self.tenant_id, *chunk)):
                years = set(re.findall(r"(?<!\d)\d{4}(?!\d)", n["raw_transcript"]))
                out |= {f["id"] for f in by_note[n["id"]]
                        if f["event_date"][:4] in years}
        return out

    def _into(self, entity_ids) -> dict[int, str]:
        """{entity: "remember: loves hiking, hates coffee"} — their newest
        GIFT_HINTS interests and preferences (fact_tenant_entity)."""
        ids, out = sorted(entity_ids), defaultdict(list)
        for i in range(0, len(ids), 400):
            chunk = ids[i:i + 400]
            for r in self.con.execute(
                    "SELECT entity_id, text FROM fact WHERE tenant_id=? "
                    f"AND entity_id IN ({','.join('?' * len(chunk))}) "
                    "AND status='active' AND +category IN ('int', 'pre') "
                    "AND +is_loop=0 AND interaction IS NULL ORDER BY id DESC",
                    (self.tenant_id, *chunk)):
                if len(out[r["entity_id"]]) < GIFT_HINTS:
                    out[r["entity_id"]].append(r["text"])
        return {e: "remember: " + ", ".join(texts) for e, texts in out.items()}

    def _last_given(self, entity_ids, today: _dt.date) -> dict[int, str]:
        """{entity: "last gift: a saree, 9mo ago"} — what the user last gave
        each of them, so a birthday never gets the same thing twice. Seeks
        gift's (tenant, entity, status) index."""
        ids, out = sorted(entity_ids), {}
        for i in range(0, len(ids), 400):
            chunk = ids[i:i + 400]
            for r in self.con.execute(
                    "SELECT entity_id, item, event_date FROM gift WHERE tenant_id=? "
                    f"AND entity_id IN ({','.join('?' * len(chunk))}) "
                    "AND status='active' AND +direction='given' "
                    "ORDER BY coalesce(event_date, ''), id",
                    (self.tenant_id, *chunk)):
                when = (f", {self.day_delta_phrase(r['event_date'], today)}"
                        if r["event_date"] else "")
                out[r["entity_id"]] = f"last gift: {r['item']}{when}"
        return out

    def _occurrence(self, r, day: _dt.date, today: _dt.date, done: bool) -> dict:
        iso = day.isoformat()
        return {"fact_id": r["id"], "entity_id": r["entity_id"],
                "entity": r["canonical_name"], "text": r["text"],
                "title": headline(r["text"]),
                "category": r["category"], "date": iso, "label": date_label(iso),
                "time": r["event_time"], "when": self.day_delta_phrase(iso, today),
                "is_loop": bool(r["is_loop"]), "recurrence": r["recurrence"],
                "repeat": repeat_label(r["recurrence"], r["event_date"]) or None,
                "done": done if r["is_loop"] else None}

    def routines(self, days: int = ROUTINE_DAYS, now: float | None = None) -> list[dict]:
        """Every open repeating to-do with its last `days` days — the history
        strip, ending today: one cell per day, `state` = done (the user ticked
        that occurrence off), moved (a snooze put it elsewhere), missed (it
        passed with no tap), open (today's, still to do) or None (no
        occurrence that day). Only the user's taps count: a delivered reminder
        is not a done. Also the latest occurrence on or before today (`last`,
        reaching before the strip — the rent paid on the 1st) and the next one
        after today (`next`). Counts are computed (`done` of `due`). The
        routines are the active loop series (fact_dated), ≤ROUTINES_CAP, by time
        of day; the marks are one bounded ledger read."""
        if not 1 <= days <= AGENDA_MAX_DAYS:
            raise ValueError(f"days must be 1..{AGENDA_MAX_DAYS}")
        today, tz = self.today_date(now), self._tzinfo()
        lo = today - _dt.timedelta(days=days - 1)
        rows = self.con.execute(
            "SELECT f.*, p.canonical_name FROM fact f JOIN entity p "
            "ON p.id=f.entity_id WHERE f.tenant_id=? AND f.status='active' "
            f"AND f.recurrence IN ({','.join('?' * len(RECURRENCES))}) "
            "AND f.event_date IS NOT NULL AND +f.is_loop=1 AND p.status='active' "
            "ORDER BY coalesce(f.event_time, '99:99'), f.id LIMIT ?",
            (self.tenant_id, *RECURRENCES, ROUTINES_CAP)).fetchall()
        plans = []
        for r in rows:
            strip = set(_series_days(r, lo, today, tz))
            before = occurrence_before(_dt.date.fromisoformat(r["event_date"]),
                                       r["recurrence"], today)
            last = before if before and _series_days(r, before, before, tz) else None
            plans.append((r, strip, last))
        first = min([lo, *(last for _, _, last in plans if last)])
        marks = self._marks([r["id"] for r, _, _ in plans], first, today)
        out = []
        for r, strip, last in plans:
            cells = []
            for i in range(days):
                day = lo + _dt.timedelta(days=i)
                how = marks.get((r["id"], day.isoformat()))
                state = (None if day not in strip else "done" if how == "done"
                         else "moved" if how == "moved"
                         else "open" if day == today else "missed")
                cells.append({"date": day.isoformat(), "label": date_label(day.isoformat()),
                              "state": state})
            nxt = occurrence_from(_dt.date.fromisoformat(r["event_date"]),
                                  r["recurrence"], today + _dt.timedelta(days=1))
            out.append({
                "fact_id": r["id"], "entity_id": r["entity_id"],
                "entity": r["canonical_name"], "text": r["text"],
                "title": headline(r["text"]),
                "time": r["event_time"], "recurrence": r["recurrence"],
                "repeat": repeat_label(r["recurrence"], r["event_date"]),
                "days": cells,
                "done": sum(c["state"] == "done" for c in cells),
                "due": sum(c["state"] in ("done", "missed", "open") for c in cells),
                "last": last and {
                    "date": last.isoformat(), "label": date_label(last.isoformat()),
                    "when": self.day_delta_phrase(last.isoformat(), today),
                    "done": marks.get((r["id"], last.isoformat())) == "done"},
                "next": nxt and {
                    "date": nxt.isoformat(), "label": date_label(nxt.isoformat()),
                    "when": self.day_delta_phrase(nxt.isoformat(), today)}})
        return out

    def recap(self, days: int = RECAP_DAYS, now: float | None = None) -> dict:
        """The last `days` days, ending today, as the graph kept them —
        computed on read, no model: what is known in all, what is new (facts,
        people, names you declared), how often a name had to be asked about
        against the span before, to-dos ticked off and routine days missed,
        and who you caught up with. Notes and entities by when they were made
        (note_created, entity_created), a note's facts and questions by note,
        the ledger by day, touches on fact_dated: a week of rows, never the
        graph."""
        if not 1 <= days <= AGENDA_MAX_DAYS:
            raise ValueError(f"days must be 1..{AGENDA_MAX_DAYS}")
        today, tid = self.today_date(now), self.tenant_id
        first = today - _dt.timedelta(days=days - 1)
        midnight = lambda d: _dt.datetime.combine(d, _dt.time.min, self._tzinfo()).timestamp()
        lo, hi = midnight(first), midnight(today + _dt.timedelta(days=1))

        # Said as the two indexes say it (note_created, entity_created): SQLite
        # before 3.50 does not work out that a range on a NOT NULL column
        # implies the index's own condition, and walked the tenant instead.
        def between(col: str) -> str:
            return f"{col} IS NOT NULL AND {col}>=? AND {col}<?"

        def one(sql: str, *args) -> int:
            return self.con.execute(sql, args).fetchone()[0]

        def asked(since: float, until: float) -> int:
            return one("SELECT count(*) FROM note n CROSS JOIN pending_reference r "
                       f"ON r.note_id=n.id WHERE n.tenant_id=? AND {between('n.created_at')}",
                       tid, since, until)
        new = [dict(r) for r in self.con.execute(
            "SELECT id AS entity_id, canonical_name AS name FROM entity "
            f"WHERE tenant_id=? AND {between('created_at')} "
            "AND +kind='person' AND status='active' ORDER BY created_at DESC, id DESC",
            (tid, lo, hi))]
        names = [dict(r) for r in self.con.execute(
            "SELECT a.entity_id, p.canonical_name AS name, a.name AS alias "
            "FROM note n CROSS JOIN alias a ON a.tenant_id=n.tenant_id "
            "AND a.source_note_id=n.id JOIN entity p ON p.id=a.entity_id "
            f"WHERE n.tenant_id=? AND {between('n.created_at')} "
            "AND a.status='active' AND a.name<>p.canonical_name "
            # the unary +: the span is read, not every note newest first
            "ORDER BY +n.id DESC LIMIT ?", (tid, lo, hi, RECAP_SHOWN))]
        met: dict[int, set[str]] = {}
        for eid, _, day, _ in self._window_touches(first.isoformat(), today.isoformat()):
            if eid != self.self_id:
                met.setdefault(eid, set()).add(day)
        return {
            "start": first.isoformat(), "end": today.isoformat(), "days": days,
            "label": f"{date_label(first.isoformat())} – {date_label(today.isoformat())}",
            "people": one("SELECT count(*) FROM entity WHERE tenant_id=? "
                          "AND kind='person' AND status<>'stale'", tid),
            "facts": one("SELECT count(*) FROM fact WHERE tenant_id=? "
                         "AND status='active'", tid),
            "new_facts": one(
                "SELECT count(*) FROM note n CROSS JOIN fact f ON f.tenant_id=n.tenant_id "
                "AND f.source_note_id=n.id WHERE n.tenant_id=? "
                f"AND {between('n.created_at')} AND f.status='active'", tid, lo, hi),
            "new_people": {"count": len(new), "people": new[:RECAP_SHOWN]},
            "names": names,
            "asked": asked(lo, hi),
            "asked_before": asked(midnight(first - _dt.timedelta(days=days)), lo),
            "done": one("SELECT count(*) FROM notification_log WHERE tenant_id=? "
                        "AND sent_date BETWEEN ? AND ? AND reason='done'",
                        tid, first.isoformat(), today.isoformat()),
            "missed": sum(c["state"] == "missed" for r in self.routines(days, now)
                          for c in r["days"]),
            "catch_ups": {"count": sum(map(len, met.values())), "people": len(met)}}

    def _due_dated(self, today: _dt.date, within_days: int) -> list["DueItem"]:
        """Dated facts and loops whose (next) occurrence is in [today,
        today+within_days], per person, ≤3 each (invariant 4). The date window
        is facts_in_window's — one read of dated facts, birthdays by occurrence
        (invariant 13), on the fact_dated index. A touch is not coming up: it
        happened (an interaction is dated the day it took place), so the call
        you logged this morning is never announced back to you as an event.
        A series is listed at its next occurrence, unless it is a TIMED
        reminder or a timed meeting more frequent than yearly (its own minute
        pushes every occurrence — neither "meds at 9" nor the daily stand-up is
        morning news) or that occurrence was already settled."""
        end = today + _dt.timedelta(days=within_days)
        rows = [(f, wd) for f, wd in self.facts_in_window(
                    today.isoformat(), end.isoformat(), cap=DUE_SCAN_CAP,
                    told_cap=0, current=True)
                if f["interaction"] is None and not (
                    f["recurrence"] and f["event_time"] and (
                        f["is_loop"] or f["recurrence"] != "yearly"
                        and f["kind"] not in _ERRAND_KINDS))]
        settled = self._settled((f["id"] for f, _ in rows if f["recurrence"]),
                                today, end)
        extra = self._yearly_day([f for f, _ in rows], today)
        groups: dict[int, list] = {}
        for f, wd in rows:
            if (f["id"], wd) in settled:
                continue
            groups.setdefault(f["entity_id"], []).append(
                ((_dt.date.fromisoformat(wd) - today).days, f, wd))
        out = []
        for eid, facts in groups.items():
            facts.sort(key=lambda df: (df[0], not df[1]["is_loop"]))  # soonest; loops first
            name = facts[0][1]["canonical_name"]
            out.append(self._date_item(
                eid, name, [self._due_fact(f, d, wd) | (
                    extra[f["id"]](wd) if f["id"] in extra else {})
                    for d, f, wd in facts[:3]], today))
        out.sort(key=lambda x: x.facts[0]["days_until"])
        return out

    def _date_item(self, eid: int, name: str, facts: list[dict],
                   today: _dt.date) -> "DueItem":
        """What is coming up with someone: the pushed facts, and nothing else,
        make the card's second line."""
        return DueItem(
            "date", eid, name, f"{name} — coming up",
            "You" if eid == self.self_id else name,
            " · ".join(f"{f['text']}, {self.day_delta_phrase(f['event_date'], today)}"
                       + (f" at {f['event_time']}" if f["event_time"] else "")
                       + "".join(f" · {x}" for x in (
                           f.get("turns"), f.get("gift"), f.get("hint")) if x)
                       for f in facts), facts)

    def _due_reminders(self, now: float) -> list["DueItem"]:
        """Open loops with a time whose minute has come (within
        REMINDER_GRACE_S: a reminder the pusher could not deliver for hours is
        stale, not urgent) — a series at each occurrence, unless that one was
        already settled. Times are the tenant's wall clock."""
        timed = [(f, at) for f, at in self._timed(
                     self.today_date(now - REMINDER_GRACE_S),
                     self.today_date(now), True)
                 if now - REMINDER_GRACE_S < at.timestamp() <= now]
        settled = self._settled((f["id"] for f, _ in timed),
                                self.today_date(now - REMINDER_GRACE_S),
                                self.today_date(now))
        return [DueItem("reminder", f["entity_id"], f["canonical_name"],
                        f["text"], headline(f["text"]),
                        " · ".join(filter(None, (
                            f["event_time"],
                            repeat_label(f["recurrence"], f["event_date"]),
                            f["entity_id"] != self.self_id and f["canonical_name"]))),
                        [self._due_fact(f, 0, at.date().isoformat())])
                for f, at in timed
                if (f["id"], at.date().isoformat()) not in settled]

    def _meetings(self, lo: _dt.date, hi: _dt.date):
        """Timed events about someone you meet (never SELF's own appointment,
        never a thing's service slot): `_timed` for the pre-meeting push,
        without the occurrences of a series that were called off."""
        timed = self._timed(
            lo, hi, False,
            "AND p.kind NOT IN (%s)" % ",".join("?" * len(_ERRAND_KINDS)),
            _ERRAND_KINDS)
        off = self._settled((f["id"] for f, _ in timed if f["recurrence"]), lo, hi)
        return [(f, at) for f, at in timed
                if (f["id"], at.date().isoformat()) not in off]

    def _next_push(self, policy: "PushPolicy", now: float) -> float:
        """The earliest moment after `now` anything could become pushable
        WITHOUT a write (a write resets the moment by trigger — db migration
        16): the next digest opening, the next timed reminder's minute, the
        next pre-meeting lead, an unacknowledged lease that lapses. Timed
        reads stop at the digest horizon, where the next claim looks again."""
        horizon = policy.next_digest(now, self._tzinfo()) or now + PUSH_IDLE_S
        moments = [horizon]
        lo, hi = self.today_date(now), self.today_date(horizon + MEETING_LEAD_S)
        moments += [at.timestamp() for _, at in self._timed(lo, hi, True)
                    if at.timestamp() > now][:1]
        moments += [at.timestamp() - MEETING_LEAD_S for _, at in self._meetings(lo, hi)
                    if at.timestamp() - MEETING_LEAD_S > now][:1]
        lease = self.con.execute(
            "SELECT min(created_at) FROM notification_log WHERE tenant_id=? "
            "AND delivered_at IS NULL AND created_at>?",
            (self.tenant_id, now - LEASE_S)).fetchone()[0]
        if lease is not None:
            moments.append(lease + LEASE_S)
        return min(moments)

    def _due_meetings(self, now: float) -> list["DueItem"]:
        """A pre-meeting briefing MEETING_LEAD_S before a timed event (a
        calendar meeting, "dinner with Arjun at 8"): the event, who else is
        there, and the subject's top facts — on the reminder machinery,
        pushed whatever the hour (its time was chosen, like a reminder's),
        once per event. Not a loop (that is a reminder) and never SELF's own
        appointment; once it has started it is no longer ahead of you."""
        out = []
        for f, moment in self._meetings(self.today_date(now),
                                        self.today_date(now + MEETING_LEAD_S)):
            at = moment.timestamp()
            if not at - MEETING_LEAD_S <= now < at:
                continue
            others = [r[0] for r in self.con.execute(
                "SELECT p.canonical_name FROM fact_participant fp JOIN entity p "
                "ON p.id=fp.entity_id WHERE fp.fact_id=? AND fp.tenant_id=? "
                "AND fp.entity_id NOT IN (?, ?) AND p.status<>'stale' "
                "ORDER BY p.canonical_name",
                (f["id"], self.tenant_id, f["entity_id"], self.self_id))]
            mins = max(1, round((at - now) / 60))
            name = f["canonical_name"]
            title = f"{f['text']} with {', '.join([name, *others])}"
            lead = f"{title} at {f['event_time']} — in {mins} min"
            brief = [self._due_fact(b, 0) for _, b in
                     self.briefing_by_id(f["entity_id"], top=3, today=now)
                     if b["id"] != f["id"]][:2]
            out.append(DueItem("meeting", f["entity_id"], name, lead,
                               headline(title), f"{f['event_time']} · in {mins} min",
                               [self._due_fact(f, 0, moment.date().isoformat()),
                                *brief]))
        return out

    def _due_followups(self, today: _dt.date, limit: int,
                       now: float | None = None) -> list["DueItem"]:
        """"Sahal — knee surgery, 2d ago · ask how it went?": a one-shot
        health/event/family fact about a person dated FOLLOWUP_DAYS ago, not a
        loop (a plan is a reminder) nor itself a touch, asked about once ever
        and only while nothing was logged with them since (a touch on or after
        the day means you already asked). fact_dated serves the read; at most
        `limit` people, the most recent event first."""
        if limit <= 0:
            return []
        lo = (today - _dt.timedelta(days=FOLLOWUP_DAYS[1])).isoformat()
        hi = (today - _dt.timedelta(days=FOLLOWUP_DAYS[0])).isoformat()
        cats = ",".join("?" * len(FOLLOWUP_CATEGORIES))
        rows = self.con.execute(
            "SELECT f.*, p.canonical_name, p.importance FROM fact f "
            "JOIN entity p ON p.id=f.entity_id WHERE f.tenant_id=? "
            "AND f.status='active' AND f.recurrence IS NULL "
            "AND f.event_date IS NOT NULL AND f.event_date BETWEEN ? AND ? "
            f"AND f.is_loop=0 AND f.interaction IS NULL AND f.category IN ({cats}) "
            "AND p.kind='person' AND p.status='active' "
            "ORDER BY f.event_date DESC, f.id LIMIT ?",
            (self.tenant_id, lo, hi, *FOLLOWUP_CATEGORIES, DUE_SCAN_CAP)).fetchall()
        if not rows:
            return []
        done = self._delivered("followup", [f["id"] for f in rows])
        touches = self.last_touch({f["entity_id"] for f in rows})
        groups: dict[int, list] = {}
        for f in rows:
            touch = touches.get(f["entity_id"])
            if f["id"] in done or (touch and touch[0] and touch[0] >= f["event_date"]):
                continue
            groups.setdefault(f["entity_id"], []).append(f)
        out = []
        for eid, facts in list(groups.items())[:limit]:
            first, name = facts[0], facts[0]["canonical_name"]
            ago = self.day_delta_phrase(first["event_date"], today)
            ask = f"{first['text']}, {ago} · ask how it went?"
            out.append(DueItem(
                "followup", eid, name, f"{name} — {ask}", name, ask,
                [self._due_fact(f, (_dt.date.fromisoformat(f["event_date"])
                                    - today).days) for f in facts[:3]]))
        return out

    def _due_suggest(self, today: _dt.date, limit: int) -> list["DueItem"]:
        """"You talk to Meera about every 3 weeks — nudge you if it's been
        longer than a month?": for a person touched in the last
        SUGGEST_RECENT_DAYS with no rhythm yet and SUGGEST_MIN_TOUCHES days of
        contact, the rhythm their own history implies (`suggest_cadence` —
        arithmetic, no model). Offered once ever. Candidates come from recent
        touches only (fact_dated: every touch is dated), so the cost is the
        last two weeks' contacts, never the graph."""
        if limit <= 0:
            return []
        lo = (today - _dt.timedelta(days=SUGGEST_RECENT_DAYS)).isoformat()
        recent = [r[0] for r in self.con.execute(
            "SELECT id FROM fact WHERE tenant_id=? AND status='active' "
            "AND recurrence IS NULL AND event_date IS NOT NULL "
            "AND event_date BETWEEN ? AND ? AND interaction IS NOT NULL "
            "ORDER BY event_date DESC LIMIT ?",
            (self.tenant_id, lo, today.isoformat(), DUE_SCAN_CAP))]
        if not recent:
            return []
        marks = ",".join("?" * len(recent))
        eids = [r[0] for r in self.con.execute(
            "SELECT entity_id FROM fact WHERE id IN (" + marks + ") "
            "UNION SELECT entity_id FROM fact_participant WHERE tenant_id=? "
            f"AND fact_id IN ({marks})", (*recent, self.tenant_id, *recent))]
        people = self.con.execute(
            "SELECT id, canonical_name, importance FROM entity WHERE tenant_id=? "
            f"AND id IN ({','.join('?' * len(eids))}) AND kind='person' "
            "AND touch_every_days IS NULL AND status='active'",
            (self.tenant_id, *eids)).fetchall()
        skip = self._delivered("suggest", [p["id"] for p in people]) \
            | set(self._rhythms())           # a circle's rhythm already covers them
        people = [p for p in people if p["id"] not in skip]
        dates: dict[int, set] = {}
        for r in self._touch_rows([p["id"] for p in people]):
            dates.setdefault(r["eid"], set()).add(r["event_date"])
        ranked = []
        for p in people:
            found = suggest_cadence(dates.get(p["id"], ()))
            if found:
                ranked.append((-len(dates[p["id"]]), -p["importance"], p["id"],
                               p, found))
        ranked.sort(key=lambda x: x[:3])
        out = []
        for *_, p, (gap, every) in ranked[:limit]:
            name = p["canonical_name"]
            habit = f"You talk to {name} about {gap_phrase(gap)}"
            offer = f"nudge you if it's been longer than {cadence_span(every)}?"
            out.append(DueItem("suggest", p["id"], name, f"{habit} — {offer}",
                               habit, f"Shall I {offer}", [], every))
        return out

    def _due_overdue(self, today: _dt.date, limit: int,
                     now: float | None = None) -> list["DueItem"]:
        """People past the rhythm the USER set for them (touch_every_days —
        never a default: an imported address book is not a to-do list).
        Days since the last touch, or since the rhythm was set for someone
        never touched; ranked by how far past it they are × importance; at
        most `limit`. Not re-nudged within max(3, cadence/4) days of the last
        delivered nudge, nor while snoozed. The body is the person's briefing:
        a nudge with a reason to call. A circle's rhythm reaches its members
        (`_rhythms`)."""
        if limit <= 0:
            return []
        past = self._past_rhythm(today)
        if not past:
            return []
        ids = list(past)
        people = self._people(ids)
        marks = self._nudge_marks(ids, today)
        day = today.isoformat()
        ranked = []
        for pid, (days, cadence, _, _) in past.items():
            if pid not in people:
                continue
            snoozed, nudged = marks.get(pid, (None, None))
            if snoozed and snoozed >= day:
                continue
            if nudged and (today - _dt.date.fromisoformat(nudged)).days \
                    < max(3, cadence // 4):
                continue
            ranked.append((days / cadence * people[pid]["importance"], pid))
        ranked.sort(key=lambda x: (-x[0], x[1]))
        out = []
        for _, pid in ranked[:limit]:
            name = people[pid]["canonical_name"]
            days, cadence, circle, touch = past[pid]
            since = (f"{days} days since {_TOUCH_VERB.get(touch[1], 'you talked to')} "
                     f"{name}" if touch else
                     f"{days} days and nothing logged with {name}")
            aim = cadence_phrase(cadence) + (f" with {circle}" if circle else "")
            facts = [self._due_fact(f, 0) for _, f in
                     self.briefing_by_id(pid, top=3, today=now)]
            out.append(DueItem(
                "overdue", pid, name, f"{since} (you aim for {aim})", name,
                f"{days} days{'' if touch else ', nothing logged'} · you aim for {aim}",
                facts))
        return out

    def _past_rhythm(self, today: _dt.date
                     ) -> dict[int, tuple[int, int, str | None, tuple | None]]:
        """{person: (days since, every_days, circle, last touch)} for everyone
        past their effective rhythm (`_rhythms`) — the ONE overdue computation:
        the nudge pipeline gates it (snooze, re-nudge gap, daily cap), the
        People list's `overdue` view shows it whole. Days count from the last
        touch, else from when the rhythm began. Bounded by the opt-in rhythms."""
        rhythms = self._rhythms()
        touches = self.last_touch(list(rhythms)) if rhythms else {}
        out = {}
        for pid, (cadence, since, circle) in rhythms.items():
            touch = touches.get(pid)
            start = touch[0] if touch and touch[0] else since
            if not start:
                continue
            days = (today - _dt.date.fromisoformat(start)).days
            if days >= cadence:
                out[pid] = (days, cadence, circle, touch)
        return out

    def _people(self, ids) -> dict[int, sqlite3.Row]:
        """{id: (id, canonical_name, kind, importance, status)} of those the
        tenant still holds — primary-key reads in batches."""
        ids, out = list(ids), {}
        for i in range(0, len(ids), 400):
            chunk = ids[i:i + 400]
            out.update((r["id"], r) for r in self.con.execute(
                "SELECT id, canonical_name, kind, importance, status FROM entity "
                f"WHERE tenant_id=? AND status<>'stale' AND id IN ({','.join('?' * len(chunk))})",
                (self.tenant_id, *chunk)))
        return out

    def _rhythms(self) -> dict[int, tuple[int, str | None, str | None]]:
        """{person: (every_days, counted from, circle name | None)} — the
        EFFECTIVE keep-in-touch rhythm: a person's own, else the tightest of
        their circles' ("college friends every 2 months" is one setting). A
        member is counted from the later of the circle's rhythm and the day
        they joined it, so tagging someone never makes them overdue on the
        spot. Opt-in only: no rhythm anywhere, no entry; one put away, person
        or circle, keeps its rhythm for when it is back. Reads the
        entity_cadence partial index and the circles' members on edge_target."""
        out: dict[int, tuple[int, str | None, str | None]] = {}
        circles = {}
        for r in self.con.execute(
                "SELECT id, kind, canonical_name, touch_every_days, "
                "touch_every_since FROM entity WHERE tenant_id=? "
                "AND touch_every_days IS NOT NULL AND status='active'",
                (self.tenant_id,)):
            if r["kind"] == "person":
                out[r["id"]] = (r["touch_every_days"], r["touch_every_since"], None)
            elif r["kind"] == "group":
                circles[r["id"]] = r
        ids = list(circles)
        for i in range(0, len(ids), 400):
            chunk = ids[i:i + 400]
            for m in self.con.execute(
                    "SELECT e.entity_a, e.entity_b, e.created_at FROM edge e "
                    "JOIN entity p ON p.id=e.entity_a WHERE e.tenant_id=? "
                    f"AND e.entity_b IN ({','.join('?' * len(chunk))}) "
                    "AND e.relation='member_of' AND e.status='active' "
                    "AND p.kind='person' AND p.status='active'",
                    (self.tenant_id, *chunk)):
                c = circles[m["entity_b"]]
                joined = (self.today_date(m["created_at"]).isoformat()
                          if m["created_at"] else None)
                since = max(filter(None, (c["touch_every_since"], joined)),
                            default=None)
                mine = out.get(m["entity_a"])
                if mine is None or c["touch_every_days"] < mine[0]:
                    out[m["entity_a"]] = (c["touch_every_days"], since,
                                          c["canonical_name"])
        return out

    def _nudge_marks(self, ids: list[int], today: _dt.date
                     ) -> dict[int, tuple[str | None, str | None]]:
        """{entity_id: (snoozed through, last delivered nudge up to today)},
        one ledger read for every candidate. A nudge delivered today counts:
        the re-nudge gap (≥3 days) then keeps it from taking a second slot."""
        marks: dict[int, list] = {}
        for i in range(0, len(ids), 400):
            chunk = ids[i:i + 400]
            for r in self.con.execute(
                    "SELECT coalesce(entity_id, 0) AS eid, reason, "
                    "max(sent_date) AS d FROM notification_log "
                    "WHERE tenant_id=? AND reason IN ('snooze', 'overdue') "
                    "AND coalesce(fact_id, 0)=0 AND coalesce(entity_id, 0) IN "
                    f"({','.join('?' * len(chunk))}) "
                    "AND (reason='snooze' OR (delivered_at IS NOT NULL "
                    "AND sent_date<=?)) GROUP BY eid, reason",
                    (self.tenant_id, *chunk, today.isoformat())):
                m = marks.setdefault(r["eid"], [None, None])
                m[0 if r["reason"] == "snooze" else 1] = r["d"]
        return {eid: (m[0], m[1]) for eid, m in marks.items()}

    def snooze_nudges(self, entity_id: int, days: int,
                      now: float | None = None) -> str:
        """"Not now": no keep-in-touch nudge about this person for `days`
        days (a ledger row — the graph is untouched). Returns the last quiet
        day."""
        if not (self._owns_entity(entity_id) and entity_id != self.self_id):
            raise LookupError(f"unknown entity: {entity_id}")
        if not 1 <= days <= 365:
            raise ValueError("snooze for 1 to 365 days")
        until = (self.today_date(now) + _dt.timedelta(days=days - 1)).isoformat()
        self._lease("snooze", until, entity_id=entity_id, now=now, delivered=True)
        self.con.commit()
        return until

    def set_cadence(self, entity_id: int, every_days: int | None,
                    now: float | None = None) -> dict:
        """The user's keep-in-touch rhythm for one person (None = none). Its
        clock starts today for someone never touched; a logged touch resets
        it. Opt-in only — nothing ever sets this but the user."""
        kind = self._kind_of(entity_id)
        if kind is None or kind == "self":
            raise LookupError(f"unknown entity: {entity_id}")
        if kind not in RHYTHM_KINDS:
            raise ValueError(f"a rhythm is for a person or a circle, not a {kind}")
        if every_days is not None and not 1 <= every_days <= MAX_CADENCE_DAYS:
            raise ValueError(f"a rhythm is 1 to {MAX_CADENCE_DAYS} days")
        since = None if every_days is None else self.today_date(now).isoformat()
        self.con.execute(
            "UPDATE entity SET touch_every_days=?, touch_every_since=? "
            "WHERE id=? AND tenant_id=?",
            (every_days, since, entity_id, self.tenant_id))
        self.con.commit()
        return {"entity_id": entity_id, "every_days": every_days, "since": since,
                "phrase": None if every_days is None else cadence_phrase(every_days),
                "span": None if every_days is None else cadence_span(every_days)}

    def search_entities(self, q: str) -> set[int]:
        """Entities with a name token starting with EVERY token of `q` — "keer"
        finds `Ma Clg Keerthana`, "ar ra" finds Arjun Rao: a typeahead that
        narrows a list, never an identity decision (that is ER's, and it asks).
        Each query token is a range seek on alias_token_tok — both sides
        tokenized by `er.tokens` (casefolded, any script), so a label never
        hides the name behind it the way a whole-string LIKE prefix would.
        No token in `q`, no match."""
        found: set[int] | None = None
        for tok in er.tokens(q):
            nxt = ord(tok[-1]) + 1
            if 0xD800 <= nxt <= 0xDFFF:          # never bind a lone surrogate
                nxt = 0xE000
            hi = tok[:-1] + chr(min(nxt, 0x10FFFF))
            ids = {r[0] for r in self.con.execute(
                "SELECT DISTINCT entity_id FROM alias_token WHERE tenant_id=? "
                "AND token >= ? AND token < ?", (self.tenant_id, tok, hi))}
            found = ids if found is None else found & ids
            if not found:
                return set()
        return found or set()

    def circle_members(self, circle_id: int) -> dict[int, int]:
        """{who is in a circle: the edge that says so}: the active member_of
        edges INTO the group (one seek on edge_target). LookupError unless it
        is one of this tenant's groups."""
        if self._kind_of(circle_id) != "group":
            raise LookupError(f"unknown circle: #{circle_id}")
        return dict(tuple(r) for r in self.con.execute(
            "SELECT entity_a, rowid FROM edge WHERE tenant_id=? AND entity_b=? "
            "AND relation='member_of' AND status='active'",
            (self.tenant_id, circle_id)))

    def circles_of(self, entity_id: int) -> list[dict]:
        """The circles someone is in, by name: `circle_members` read from the
        other end (one seek per edge end, `+` keeping edge_tenant out)."""
        return [dict(r) for r in self.con.execute(
            "SELECT g.id AS entity_id, g.canonical_name AS name, e.rowid AS edge_id "
            "FROM edge e JOIN entity g ON g.id=e.entity_b "
            "WHERE e.entity_a=? AND +e.tenant_id=? AND e.relation='member_of' "
            "AND e.status='active' AND g.kind='group' AND g.status='active' "
            "ORDER BY g.canonical_name, g.id", (entity_id, self.tenant_id))]

    def _recent_touches(self, lo: str, hi: str) -> dict[int, str]:
        """{entity: latest touch day} over touches dated lo..hi."""
        out: dict[int, str] = {}
        for eid, _, d, _ in self._window_touches(lo, hi):
            if d > out.get(eid, ""):
                out[eid] = d
        return out

    def _window_touches(self, lo: str, hi: str):
        """Every live touch dated lo..hi as (entity, fact id, day, channel),
        subject or participant — a range on fact_dated (every touch is dated,
        B13). The one windowed interaction read: the People list's `recent`
        view takes each entity's latest day, the profile its pattern."""
        for r in self.con.execute(
                "SELECT f.entity_id AS eid, f.id, f.event_date AS d, f.interaction "
                "FROM fact f "
                "WHERE f.tenant_id=? AND f.status='active' AND f.recurrence IS NULL "
                "AND f.event_date IS NOT NULL AND f.event_date BETWEEN ? AND ? "
                "AND f.interaction IS NOT NULL "
                "UNION ALL SELECT fp.entity_id, f.id, f.event_date, f.interaction "
                "FROM fact f JOIN fact_participant fp ON fp.fact_id=f.id "
                "JOIN entity p ON p.id=fp.entity_id AND p.status<>'stale' "
                "WHERE f.tenant_id=? AND f.status='active' AND f.recurrence IS NULL "
                "AND f.event_date IS NOT NULL AND f.event_date BETWEEN ? AND ? "
                "AND f.interaction IS NOT NULL",
                (self.tenant_id, lo, hi, self.tenant_id, lo, hi)):
            yield r["eid"], r["id"], r["d"], r["interaction"]

    def list_entities(self, q: str | None = None, circle: int | None = None,
                      view: str = "name", limit: int = 50, offset: int = 0,
                      today: _dt.date | None = None,
                      kind: str | None = None) -> dict:
        """One page of the People list: `{entities, total}`. Never SELF but
        in a circle it is in.

        `q` narrows by name prefix (`search_entities`), `circle` to a group's
        members (`circle_members`, each row with its `edge_id` — what takes
        them out again), `kind` to one entity kind (`entity_kind`,
        migration 12 — "every thing I told you about" is this read); `view` orders — `name` (people first, then
        by name, ending in id: names are not unique and pages must not
        reshuffle mid-walk), `recent` (only people touched in the last
        RECENT_DAYS, latest first) or `overdue` (only people past their rhythm,
        furthest past first, with `overdue_days`). The two activity views are
        bounded sets — a year of touches, the opt-in rhythms — never the graph.
        `archived` is the shelf of what was put away (`entity_archived`), which
        no other view shows — but a name typed (`q`) finds it, marked
        `archived`: someone looking for it must not read that it is gone.
        Counts, last touch and the hint that tells namesakes apart
        (`describe_entity`) are read for the returned page only."""
        if view not in ENTITY_VIEWS:
            raise ValueError(f"view: one of {', '.join(ENTITY_VIEWS)}")
        if kind is not None and kind not in KINDS:
            raise ValueError(f"kind: one of {', '.join(KIND_ORDER)}")
        today = today or self.today_date()
        keep: set[int] | None = None
        if q is not None:
            keep = self.search_entities(q)
        edges: dict[int, int] = {}
        if circle is not None:
            edges = self.circle_members(circle)
            keep = set(edges) if keep is None else keep & set(edges)
        extra: dict[int, dict] = {}
        shelf = view == "archived"
        if view in ("name", "archived") and keep is None:
            only, kargs = ("kind=?", (kind,)) if kind else ("kind != 'self'", ())
            only += f" AND status='{'archived' if shelf else 'active'}'"
            total = self.con.execute(
                f"SELECT COUNT(*) FROM entity WHERE tenant_id=? AND {only}",
                (self.tenant_id, *kargs)).fetchone()[0]
            page = self.con.execute(
                "SELECT id, canonical_name, kind, status FROM entity "
                f"WHERE tenant_id=? AND {only} "
                "ORDER BY kind='person' DESC, canonical_name, id LIMIT ? OFFSET ?",
                (self.tenant_id, *kargs, limit, offset)).fetchall()
        else:
            if view in ("name", "archived"):
                order = {i: () for i in keep}
            elif view == "recent":
                lo = (today - _dt.timedelta(days=RECENT_DAYS)).isoformat()
                last = self._recent_touches(lo, today.isoformat())
                order = {i: (-_dt.date.fromisoformat(d).toordinal(),)
                         for i, d in last.items()}
            else:
                past = self._past_rhythm(today)
                order = {i: (-days / every,) for i, (days, every, _, _)
                         in past.items()}
                extra = {i: {"overdue_days": days - every}
                         for i, (days, every, _, _) in past.items()}
            if keep is not None:
                order = {i: k for i, k in order.items() if i in keep}
            wanted = (("archived",) if shelf else ("active",) if q is None
                      else ("active", "archived"))
            rows = [r for r in self._people(order).values()
                    if (r["kind"] != "self" or r["id"] in edges)
                    and (kind is None or r["kind"] == kind)
                    and r["status"] in wanted]
            rows.sort(key=lambda r: (*order[r["id"]], r["kind"] != "person",
                                     r["canonical_name"], r["id"]))
            total, page = len(rows), rows[offset:offset + limit]
        ids = [r["id"] for r in page]
        touches = self.last_touch(ids)
        out = []
        for r in page:
            held, args = self.facts_held([r["id"]])
            facts, loops = self.con.execute(
                "SELECT COUNT(*), coalesce(sum(f.is_loop), 0) FROM fact f "
                f"WHERE f.tenant_id=? AND f.status='active' AND {held}",
                (self.tenant_id, *args)).fetchone()
            out.append({"id": r["id"], "canonical_name": r["canonical_name"],
                        "kind": r["kind"], "kind_word": KIND_WORDS.get(r["kind"]),
                        "archived": r["status"] == "archived",
                        "facts": facts, "open_loops": loops,
                        "hint": self.describe_entity(r["id"])["hint"],
                        "last_touch": touches.get(r["id"]),
                        **({"edge_id": edges[r["id"]]} if edges else {}),
                        **extra.get(r["id"], {})})
        return {"entities": out, "total": total}

    def card(self, entity_id: int) -> dict:
        """A person page beyond the fact list: who it is and what else they are
        called, the rhythm in force
        (their own or a circle's), the top-3 briefing (fact ids — the facts are
        on the page), live contact details, the gift log and the photos (rows).
        Index reads only.
        LookupError for an entity this tenant does not hold."""
        row = self.entity(entity_id)
        if row is None:
            raise LookupError(f"unknown entity: #{entity_id}")
        rhythm = self._rhythms().get(entity_id)
        return {
            "entity_id": entity_id, "name": row["canonical_name"],
            "kind": row["kind"], "kind_word": KIND_WORDS.get(row["kind"]),
            "archived": row["status"] == "archived",
            "every_days": row["touch_every_days"],
            "hint": (None if entity_id == self.self_id
                     else self.describe_entity(entity_id)["hint"]),
            "also": [n for n in self.alias_names(entity_id)
                     if n.casefold() != row["canonical_name"].casefold()],
            "touchable": row["kind"] in TOUCHABLE_KINDS,
            "rhythmic": row["kind"] in RHYTHM_KINDS,
            "rhythm": None if rhythm is None else {
                "every_days": rhythm[0], "phrase": cadence_phrase(rhythm[0]),
                "circle": rhythm[2]},
            "circles": self.circles_of(entity_id),
            "last_touch": self.last_touch([entity_id]).get(entity_id),
            "briefing": [f["id"] for _, f in self.briefing_by_id(entity_id, top=3)],
            "contacts": [dict(r) for r in self.con.execute(
                "SELECT channel, value FROM contact WHERE tenant_id=? "
                "AND entity_id=? AND status='active' ORDER BY id",
                (self.tenant_id, entity_id))],
            "gifts": [dict(r) for r in self.con.execute(
                "SELECT item, direction, occasion, event_date FROM gift "
                "WHERE tenant_id=? AND entity_id=? AND status='active' "
                "ORDER BY id DESC", (self.tenant_id, entity_id))],
            "photos": self.photos(entity_id),
            **({"profile": self.profile()} if entity_id == self.self_id else {})}

    def small_talk_state(self, today: _dt.date | None = None) -> dict:
        """What a small-talk reply may personalize with — and which features
        this user has not met yet. Index reads only, never the graph: your name
        (SELF's own aliases, the alias UNIQUE(entity_id, name) index), the
        newest person (a backward walk of entity_tenant), whether you logged a
        touch in the last PROFILE_DAYS (fact_dated), set any rhythm
        (entity_cadence), and how many questions wait (open_questions)."""
        today = today or self.today_date()
        name = next((n for n in self.alias_names(self.self_id)
                     if not is_self_mention(n)), None)
        lo = (today - _dt.timedelta(days=PROFILE_DAYS)).isoformat()
        latest = max(((day, fid, eid) for eid, fid, day, _ in
                      self._window_touches(lo, today.isoformat())
                      if eid != self.self_id), default=None)
        newest = self.con.execute(
            "SELECT canonical_name FROM entity WHERE tenant_id=? "
            "AND kind='person' AND status='active' ORDER BY id DESC LIMIT 1",
            (self.tenant_id,)).fetchone()
        # Examples name someone you actually know: whom you last talked to,
        # else the person you added most recently.
        person = self.entity(latest[2]) if latest else None
        if person is None or person["status"] != "active":
            person = newest
        return {
            "name": name,
            "person": person["canonical_name"] if person else None,
            "has_people": newest is not None,
            "has_touch": latest is not None,
            "has_rhythm": self.con.execute(
                "SELECT 1 FROM entity WHERE tenant_id=? "
                "AND touch_every_days IS NOT NULL LIMIT 1",
                (self.tenant_id,)).fetchone() is not None,
            "open_questions": len(self.open_questions()),
        }

    def profile(self, today: _dt.date | None = None) -> dict:
        """The note-taker as the graph knows them — computed on read, never
        stored, no model: `about` (what they said about themselves: SELF's
        active facts that are neither loops nor touches, ≤PROFILE_ABOUT_CAP per
        category, newest first), `relationships` (SELF's active edges, either
        direction, named relations before "knows", ≤PROFILE_EDGES_CAP),
        `pattern` (the last PROFILE_DAYS of touches: how many people, the
        channel mix by touch, the PROFILE_TOP people talked to on the most
        distinct days) and `slipping` (the PROFILE_SLIPPING people furthest past
        their rhythm — `_past_rhythm`, the one overdue computation). Every read
        is an index seek or a bounded range: SELF's facts on fact_tenant_entity,
        its edges on both edge ends, a quarter of touches on fact_dated, the
        opt-in rhythms."""
        today = today or self.today_date()
        sid, tid = self.self_id, self.tenant_id
        rank = {c: i for i, c in enumerate(PROFILE_CATEGORIES)}
        about = sorted((dict(r) for r in self.con.execute(
            "SELECT id AS fact_id, category, text FROM ("
            " SELECT f.id, f.category, f.text, ROW_NUMBER() OVER ("
            "  PARTITION BY +f.category ORDER BY f.id DESC) AS n FROM fact f"
            " WHERE f.tenant_id=? AND f.entity_id=? AND f.status='active'"
            " AND f.is_loop=0 AND f.interaction IS NULL) WHERE n<=?",
            (tid, sid, PROFILE_ABOUT_CAP))),
            key=lambda r: (rank.get(r["category"], len(rank)), -r["fact_id"]))
        # Unary + keeps a term out of index choice (above: PARTITION BY a
        # bare category sends the planner down fact_category — every active
        # fact of the tenant — to skip sorting SELF's few). Without ANALYZE the planner
        # takes edge_tenant (every active edge of the tenant) over the edge's
        # own end — UNIQUE(entity_a, …) for SELF's edges, edge_target for
        # edges into SELF.
        rels = [dict(r, direction="out") for r in self.con.execute(
            "SELECT e.relation, p.id AS entity_id, p.canonical_name AS name, "
            "p.kind FROM edge e JOIN entity p ON p.id=e.entity_b "
            "WHERE +e.tenant_id=? AND e.entity_a=? AND +e.status='active' "
            "AND p.status='active'",
            (tid, sid))]
        rels += [dict(r, direction="in") for r in self.con.execute(
            "SELECT e.relation, p.id AS entity_id, p.canonical_name AS name, "
            "p.kind FROM edge e JOIN entity p ON p.id=e.entity_a "
            "WHERE e.tenant_id=? AND e.entity_b=? AND +e.status='active' "
            "AND p.status='active'",
            (tid, sid))]
        for r in rels:                  # "your child", "where you work"
            r["hint"] = self._self_hint({
                "relation": r["relation"],
                "entity_a": sid if r["direction"] == "out" else r["entity_id"]})
        rels.sort(key=lambda r: (r["relation"] == "knows", r["relation"],
                                 r["name"], r["entity_id"]))
        lo = (today - _dt.timedelta(days=PROFILE_DAYS - 1)).isoformat()
        days: dict[int, set[str]] = {}
        channels: dict[str, set[int]] = {}
        for eid, fid, d, channel in self._window_touches(lo, today.isoformat()):
            if eid == sid:
                continue
            days.setdefault(eid, set()).add(d)
            channels.setdefault(channel, set()).add(fid)
        # most days first; a tie goes to the one talked to more recently
        people = self._people(days)
        top = sorted((i for i in days if people[i]["status"] == "active"),
                     key=lambda i: (-len(days[i]), -_dt.date.fromisoformat(
                         max(days[i])).toordinal(), i))[:PROFILE_TOP]
        past = sorted(self._past_rhythm(today).items(),
                      key=lambda kv: (-kv[1][0] / kv[1][1], kv[0]))[:PROFILE_SLIPPING]
        names = {**people, **self._people(i for i, _ in past)}
        return {
            "about": about,
            "relationships": rels[:PROFILE_EDGES_CAP],
            "pattern": {
                "days": PROFILE_DAYS, "people": len(days),
                "touches": sum(len(v) for v in channels.values()),
                "channels": dict(sorted(((c, len(f)) for c, f in channels.items()),
                                        key=lambda cf: (-cf[1], cf[0]))),
                "top": [{"entity_id": i, "name": names[i]["canonical_name"],
                         "days": len(days[i])} for i in top]},
            "slipping": [{"entity_id": i, "name": names[i]["canonical_name"],
                          "days": d, "every_days": every,
                          "phrase": cadence_phrase(every), "circle": circle}
                         for i, (d, every, circle, _) in past if i in names]}

    def profile_summary(self) -> dict | None:
        """The stored grounded summary of `profile()` — `{sentences: [{text,
        sources}], input_hash, created_at}` — or None. A cache, not graph."""
        row = self.con.execute(
            "SELECT sentences, input_hash, created_at FROM profile_summary "
            "WHERE tenant_id=?", (self.tenant_id,)).fetchone()
        return None if row is None else {
            "sentences": json.loads(row["sentences"]),
            "input_hash": row["input_hash"], "created_at": row["created_at"]}

    def save_profile_summary(self, input_hash: str, sentences: list[dict],
                             ts: float | None = None) -> None:
        """Replace the summary (one row per tenant). The caller phrased it
        outside the lock from a digest of the profile, and saves it only if
        the profile still has that digest."""
        self.con.execute(
            "INSERT OR REPLACE INTO profile_summary(tenant_id, sentences, "
            "input_hash, created_at) VALUES(?,?,?,?)",
            (self.tenant_id, json.dumps(sentences, ensure_ascii=False),
             input_hash, now() if ts is None else ts))
        self.con.commit()

    def cadence_of(self, entity_id: int) -> int | None:
        row = self.entity(entity_id)
        return None if row is None else row["touch_every_days"]

    def reschedule_fact(self, fact_id: int, date: str,
                        time_: str | None = None, now: float | None = None) -> int:
        """Move an open loop to a new date/time — supersession, not mutation
        (invariant 1): the old loop flips stale, the copy records
        supersedes_fact_id. Only an ACTIVE loop moves: a double-tapped snooze
        finds the first tap's copy already in place.

        A repeating loop moves one OCCURRENCE: the copy is a one-shot at the
        new time, the series stands (`_supersede_copy(retire=False)`) and the
        occurrence nearest today is settled, so it is not pushed twice. A
        series holds one moved occurrence at a time: a second snooze while
        the first is still ahead is the double tap."""
        now = time.time() if now is None else now
        old = self.con.execute("SELECT * FROM fact WHERE id=? AND tenant_id=?",
                               (fact_id, self.tenant_id)).fetchone()
        if old is None:
            raise LookupError(f"unknown fact: {fact_id}")
        if old["status"] != "active" or not old["is_loop"]:
            raise ValueError("that reminder is already done or moved")
        date, time_ = normalize_event(date, time_)
        if date is None:
            raise ValueError("not a date")
        series = old["recurrence"] in RECURRENCES and old["event_date"]
        if series:
            local = self.local_now(now)
            if self.con.execute(
                    "SELECT 1 FROM fact WHERE tenant_id=? AND is_loop=1 "
                    "AND status='active' AND supersedes_fact_id=? "
                    "AND event_date || ' ' || coalesce(event_time, '23:59') > ?",
                    (self.tenant_id, fact_id, f"{local:%Y-%m-%d %H:%M}")).fetchone():
                raise ValueError("that reminder is already snoozed")
            anchor, rule = _dt.date.fromisoformat(old["event_date"]), old["recurrence"]
            occ = nearest_occurrence(anchor, rule, local.date())
            if occ >= local.date():
                self._settle(fact_id, occ.isoformat(), now, "moved")
            moved = _dt.date.fromisoformat(date)       # "tomorrow" on a daily one:
            if occurrence_from(anchor, rule, moved) == moved:   # the copy stands in
                self._settle(fact_id, date, now, "moved")
        nid = self._supersede_copy(old, retire=not series, event_date=date,
                                   event_time=time_, recurrence=None)
        self.con.commit()
        return nid

    def snooze_fact(self, fact_id: int, by: str, now: float | None = None) -> dict:
        """⏰ on a reminder: "1h" = an hour from now; "tomorrow" = tomorrow at
        the reminder's own time (09:00 if it had none). Computed here, in the
        tenant's clock — the client has no timezone."""
        now = time.time() if now is None else now
        if by == "1h":
            at = self.local_now(now + 3600)
            date, time_ = at.date().isoformat(), f"{at:%H:%M}"
        elif by == "tomorrow":
            row = self.con.execute(
                "SELECT event_time FROM fact WHERE id=? AND tenant_id=?",
                (fact_id, self.tenant_id)).fetchone()
            date = (self.today_date(now) + _dt.timedelta(days=1)).isoformat()
            time_ = (row["event_time"] if row else None) or "09:00"
        else:
            raise ValueError(f"snooze by one of: {', '.join(SNOOZES)}")
        nid = self.reschedule_fact(fact_id, date, time_, now)
        return {"fact_id": nid, "event_date": date, "event_time": time_}

    # ---------------- export / import (Phase 4.3) ----------------
    def _dump(self, sql: str) -> list[dict]:
        """Tenant-scoped rows as plain dicts, minus the redundant tenant_id."""
        return [{k: r[k] for k in r.keys() if k != "tenant_id"}
                for r in self.con.execute(sql, (self.tenant_id,))]

    def export(self) -> dict:
        """Full tenant dump — the backup story. Stale facts and retracted edges
        are INCLUDED: history is the product (invariant 1), and provenance
        (source_note_id + the notes themselves) must survive a round trip
        (invariant 2). Media is metadata only; blobs stay on disk."""
        return {
            "format_version": EXPORT_FORMAT_VERSION,
            "tenant_id": self.tenant_id,
            "exported_at": now(),
            "entities": self._dump(
                "SELECT id, canonical_name, kind, importance, created_at, "
                "touch_every_days, touch_every_since, status FROM entity "
                "WHERE tenant_id=? ORDER BY id"),
            "aliases": self._dump(                   # every status, including stale
                "SELECT entity_id, name, status, source_note_id, "
                "retracted_note_id FROM alias "
                "WHERE tenant_id=? ORDER BY entity_id, name"),
            "notes": self._dump(
                "SELECT id, raw_transcript, created_at, revises_note_id FROM note "
                "WHERE tenant_id=? ORDER BY id"),
            "facts": self._dump(                     # every status, including stale
                "SELECT * FROM fact WHERE tenant_id=? ORDER BY id"),
            "fact_participants": self._dump(
                "SELECT fact_id, entity_id, role, source_note_id, created_at "
                "FROM fact_participant WHERE tenant_id=? ORDER BY fact_id, entity_id"),
            "edges": self._dump(                     # every status, including stale
                "SELECT rowid AS id, entity_a, entity_b, relation, attrs, status, "
                "source_note_id, retracted_note_id, created_at FROM edge "
                "WHERE tenant_id=? ORDER BY rowid"),
            "contacts": self._dump(
                "SELECT id, entity_id, channel, value, status, source_note_id, "
                "created_at FROM contact WHERE tenant_id=? ORDER BY id"),
            "gifts": self._dump(                     # every status, including stale
                "SELECT id, entity_id, item, direction, occasion, event_date, "
                "status, source_note_id, created_at FROM gift WHERE tenant_id=? "
                "ORDER BY id"),
            "media": self._dump(
                "SELECT id, entity_id, kind, local_path, tg_file_id, caption, "
                "status, created_at FROM media WHERE tenant_id=? ORDER BY id"),
            # The one ledger row that is history, not dedup state: the user
            # ticked this occurrence of a routine off (Engine.routines).
            "done": self._dump(
                "SELECT fact_id, sent_date AS date, delivered_at AS created_at "
                "FROM notification_log WHERE tenant_id=? AND reason='done' "
                "AND fact_id IS NOT NULL ORDER BY fact_id, sent_date"),
            # Pairs an import asked about; "different" is the user's answer.
            "same_person": self._dump(
                "SELECT entity_a, entity_b, reason, status, created_at "
                "FROM same_person WHERE tenant_id=? ORDER BY id"),
        }

    # Wipe order: children before parents. Every one of these tables is
    # tenant-scoped, so a wipe never reaches another tenant's rows.
    _WIPE_ORDER = ("profile_summary", "conversation_turn", "notification_log",
                   "fact_vec",
                   "pending_reference", "er_log", "same_person",
                   "media", "gift", "contact", "edge", "fact_participant",
                   "fact", "alias_token", "alias", "note", "entity")

    def _wipe_tenant(self) -> dict:
        """DELETE every graph row for this tenant; return what was removed.

        The caller owns the transaction and must have deferred FK checks — this
        is one half of a destructive operation, never a complete one: it leaves
        the tenant without the SELF node invariant 10 requires, and the FTS index
        stale. Only `_rewrite_tenant` calls it, which finishes the job.
        """
        removed = {t: self.con.execute(
            f"SELECT COUNT(*) FROM {t} WHERE tenant_id=?",
            (self.tenant_id,)).fetchone()[0] for t in ("entity", "fact", "note")}
        for table in self._WIPE_ORDER:
            self.con.execute(f"DELETE FROM {table} WHERE tenant_id=?",
                             (self.tenant_id,))
        return removed

    def _ensure_self(self) -> None:
        """Re-seed the tenant's reserved SELF node if the wipe took it (invariant
        10). A tenant without SELF can never answer "how do I know X" again."""
        if self.con.execute(
                "SELECT 1 FROM entity WHERE tenant_id=? AND kind='self'",
                (self.tenant_id,)).fetchone() is None:
            self.con.execute(
                "INSERT INTO entity(tenant_id, canonical_name, kind, importance,"
                " created_at) VALUES(?, 'me', 'self', 1.0, 0)", (self.tenant_id,))

    def clear(self) -> dict:
        """Delete this tenant's entire graph. Irreversible: there is no snapshot
        behind it, so every caller must confirm with the user first.

        What survives: the tenant row itself (with its timezone — a setting, not
        data) and its reserved SELF node, re-seeded empty. The user keeps talking
        to the same bot; it just no longer remembers anything.
        """
        removed, _ = self._rewrite_tenant(self._ensure_self)
        self.self_id = tenant_self_id(self.con, self.tenant_id)  # SELF was re-seeded
        return {"removed": removed}

    def delete_account(self) -> dict:
        """Erase this tenant entirely — the right to be forgotten, where `clear`
        only forgets the graph: every graph row, the tenant itself (with its
        timezone) and every identity that reached it, then its photo files.
        Irreversible, so every caller confirms first.

        Nothing can be left pointing at the deleted tenant: foreign keys are
        checked at COMMIT, so a tenant-scoped table missing from `_WIPE_ORDER`
        fails the whole erasure (rolled back, nothing deleted) rather than
        orphaning rows. The next request from the same identity provisions a
        brand-new, empty tenant. This Engine is unusable afterwards."""
        removed, _ = self._rewrite_tenant(
            lambda: delete_tenant(self.con, self.tenant_id))
        self.self_id = None
        return {"removed": removed}

    def holds_memories(self) -> bool:
        """Has this account been told or given anything — a note, or an
        entity other than SELF (an import writes entities)? Two seeks."""
        con, tid = self.con, self.tenant_id
        return bool(
            con.execute("SELECT 1 FROM note WHERE tenant_id=? LIMIT 1",
                        (tid,)).fetchone()
            or con.execute("SELECT 1 FROM entity WHERE tenant_id=? "
                           "AND kind!='self' LIMIT 1", (tid,)).fetchone())

    def link_account(self, other: "Engine") -> str:
        """Account linking: make this account and `other` one, so every
        identity that reached either reaches the same graph. The EMPTY side
        joins the other (`other` when both are: the account a link is
        confirmed from is the one already in use) and is erased; when both
        hold memories nothing changes (AccountConflict) — the user exports or
        clears one first, never a silent merge. Returns which side joined
        ("other"|"self"); either engine for the joined side is stale after."""
        if other.tenant_id == self.tenant_id:
            raise ValueError("these sign-ins already open one account")
        if not other.holds_memories():
            other._join(self)
            return "other"
        if not self.holds_memories():
            self._join(other)
            return "self"
        raise AccountConflict("both accounts hold memories")

    def _join(self, holder: "Engine") -> None:
        """Hand every identity of this (empty) tenant to `holder` and erase
        this one — `delete_account` with the identities kept, through the one
        wholesale-rewrite path. A timezone the holder never set is carried, and
        so are a phone that takes the pushes (`push_app`) and what today's model
        calls used: two sign-ins are not two allowances."""
        con, tid = self.con, self.tenant_id

        def then():
            con.execute("UPDATE tenant SET tz=coalesce(tz, (SELECT tz FROM "
                        "tenant WHERE id=?)), push_app=max(push_app, (SELECT "
                        "push_app FROM tenant WHERE id=?)) WHERE id=?",
                        (tid, tid, holder.tenant_id))
            carry_model_tokens(con, tid, holder.tenant_id)
            move_identities(con, tid, holder.tenant_id)
            delete_tenant(con, tid)
        self._rewrite_tenant(then)
        self.self_id = None

    def _rewrite_tenant(self, then):
        """THE wholesale-rewrite path (clear, restore, account deletion): wipe
        every graph row, run `then` (re-seed SELF / restore a dump / delete the
        tenant) in the same transaction, rebuild the FTS index, commit — then
        delete the photo files no row names any more. Returns (removed counts
        incl. files, then's result).

        Deferring FK checks to COMMIT is what makes a whole-tenant wipe legal:
        fact.supersedes_fact_id and every source_note_id point inside the set
        being deleted, so row-at-a-time enforcement would reject the deletes.
        SQLite resets this pragma at COMMIT/ROLLBACK. The FTS index is
        external-content with an insert trigger only, so a delete leaves it
        stale and SQLite reuses the freed rowids — a stale entry would then
        match a brand-new fact; hence the rebuild."""
        con = self.con
        con.commit()                    # start from a clean transaction boundary
        con.execute("PRAGMA defer_foreign_keys=ON")
        try:
            removed = self._wipe_tenant()
            # Every engine built before this point is now stale (is_current).
            con.execute("UPDATE tenant SET generation=generation+1 WHERE id=?",
                        (self.tenant_id,))
            result = then()
            con.execute("INSERT INTO fact_fts(fact_fts) VALUES('rebuild')")
            con.execute("INSERT INTO note_fts(note_fts) VALUES('rebuild')")
            con.commit()
        except Exception:
            con.rollback()
            raise
        self.generation = self._read_generation()    # None once deleted
        # Files go only after the rows are committed (see media.py).
        removed["files"] = self._sweep_media()
        return removed, result

    def _sweep_media(self) -> int:
        """Delete this tenant's photo files that no media row names any more."""
        if self.media is None:
            return 0
        keep = [r[0] for r in self.con.execute(
            "SELECT local_path FROM media WHERE tenant_id=?", (self.tenant_id,))]
        return self.media.sweep(self.tenant_id, keep)

    def prepare_import(self, payload: dict) -> PreparedImport:
        """Validate an export dump and embed every fact — NO DB access, so the
        embedding (a network call under GeminiEmbedder) runs outside the lock.

        Vectors are recomputed here rather than carried in the dump: vectors from
        different embedders are not comparable (invariant 6), so re-embedding is
        what lets a dump restore into a store on any embedder.
        """
        if not isinstance(payload, dict) or not all(
                isinstance(payload.get(k), list)
                for k in ("entities", "notes", "facts")):
            raise ValueError(
                "not a relation_os export: expected entities, notes and facts lists")
        version = payload.get("format_version", 1)
        if not isinstance(version, int) or isinstance(version, bool) or version < 1:
            raise ValueError(f"not a relation_os export: format_version {version!r}")
        if version > EXPORT_FORMAT_VERSION:
            raise ValueError(
                f"this export is format v{version}, newer than this relation-os "
                f"reads (v{EXPORT_FORMAT_VERSION}) — upgrade relation-os to restore it")
        vecs = [embed.to_blob(v) for v in self.embedder.embed_batch(
            [str(f.get("text") or "") for f in payload["facts"]])]
        return PreparedImport(payload, vecs)

    def import_graph(self, prepared: PreparedImport) -> dict:
        """REPLACE this tenant's whole graph with an exported dump.

        Destructive by design. Append-only (invariant 1) is a rule about how a
        graph EVOLVES:
        merging a dump into a live graph would either duplicate every entity or
        silently reconcile ids, and a silent wrong merge is exactly what invariant
        3 forbids. Replacing the whole tenant is the one semantics a user can
        actually predict — so callers must confirm first, and the restore is
        atomic: any bad row rolls the tenant back to what it was.

        Ids are remapped, never reused: entity ids are globally unique across
        tenants, so a dump's ids belong to the store that produced it. Stale facts
        and retracted edges come back as they were — history is the product.
        er_log and the notification log are NOT in the dump and do not survive:
        they index rows that no longer exist — except a routine's `done` rows,
        which are the user's history and round-trip with their facts.
        """
        payload, vecs = prepared.payload, prepared.fact_vecs
        if len(vecs) != len(payload["facts"]):
            raise ValueError("prepared vectors do not match the dump's facts")
        ts = now()
        # A restored media row keeps its photo only when it names one of this
        # tenant's own files (restoring your own export); every other file of
        # the tenant's is swept with the rows it belonged to.
        removed, counts = self._rewrite_tenant(
            lambda: self._restore(payload, vecs, ts))
        self.self_id = tenant_self_id(self.con, self.tenant_id)  # SELF re-inserted
        return {"restored": counts, "removed": removed,
                "source_tenant": payload.get("tenant_id"),
                "exported_at": payload.get("exported_at")}

    def _restore(self, payload: dict, vecs: list[bytes], ts: float) -> dict:
        """Insert a dump's rows under fresh ids. Caller owns the transaction."""
        con = self.con

        def _ref(mapping: dict, old, table: str, optional: bool = False):
            """Old id -> new id, or a hard error: a dangling reference means the
            dump is inconsistent, and half a graph is worse than none."""
            if old is None:
                return None
            new = mapping.get(old)
            if new is None:
                if optional:
                    return None
                raise ValueError(
                    f"export references unknown {table} id {old}")
            return new

        # A dump is input: each field the readers depend on is coerced or
        # refused here, never stored as-is for a reader to trip over later. A
        # refusal is a ValueError, which rolls the whole restore back.
        def _choice(row: dict, field: str, allowed, table: str, default=None):
            """A value outside its vocabulary is refused like an unknown kind —
            an unknown status, for one, is a row every read path filters out."""
            value = row.get(field) or default
            if value not in allowed:
                raise ValueError(f"export has an unknown {table} {field}: {value!r}")
            return value

        def _stamp(row: dict) -> float:
            """created_at must be a time the readers can render: a string or an
            out-of-range number used to break every later slice and briefing."""
            raw = row.get("created_at")
            if raw is None:
                return ts
            try:
                stamp = float(raw)
                _dt.datetime.fromtimestamp(stamp, _dt.timezone.utc)
            except (TypeError, ValueError, OverflowError, OSError):
                raise ValueError(
                    f"export has an unreadable created_at: {raw!r}") from None
            return stamp

        notes: dict = {}
        for n in payload["notes"]:
            notes[n.get("id")] = con.execute(
                "INSERT INTO note(tenant_id, raw_transcript, created_at)"
                " VALUES(?,?,?)",
                (self.tenant_id, str(n.get("raw_transcript") or ""),
                 _stamp(n))).lastrowid
        # An edit's link to the note it revised is provenance (why its rows
        # went stale): remapped like every other id, once all notes exist.
        for n in payload["notes"]:
            revised = _ref(notes, n.get("revises_note_id"), "note")
            if revised is None:
                continue
            if revised == notes[n.get("id")]:
                raise ValueError("export has a note that revises itself")
            con.execute("UPDATE note SET revises_note_id=? WHERE id=?",
                        (revised, notes[n.get("id")]))

        # Invariant 10: one SELF per tenant. Said as a ValueError, not left to
        # the UNIQUE index to raise an IntegrityError (a 500 over HTTP).
        if sum(1 for p in payload["entities"] if p.get("kind") == "self") > 1:
            raise ValueError("export has more than one self entity")
        entities: dict = {}
        for p in payload["entities"]:
            kind = p.get("kind") or "person"
            if kind not in KINDS and kind != "self":
                raise ValueError(f"export has an unknown entity kind: {kind!r}")
            # A rhythm is the user's own setting: a whole number of days in
            # range, or none. Its start falls back to today, never to a date
            # the nudger would have to interpret.
            every = p.get("touch_every_days")
            if every is not None and (kind == "self" or isinstance(every, bool)
                                      or not isinstance(every, int)
                                      or not 1 <= every <= MAX_CADENCE_DAYS):
                raise ValueError(f"export has an invalid touch_every_days: "
                                 f"{every!r}")
            since = None if every is None else (
                normalize_event(p.get("touch_every_since"), None)[0]
                or self.today_date(ts).isoformat())
            status = _choice(p, "status", ENTITY_STATUSES, "entity", "active")
            if kind == "self" and status != "active":
                raise ValueError("export puts the note-taker away")
            entities[p.get("id")] = con.execute(
                "INSERT INTO entity(tenant_id, canonical_name, kind, importance,"
                " created_at, touch_every_days, touch_every_since, status)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (self.tenant_id, str(p.get("canonical_name") or "?"), kind,
                 float(p.get("importance") or 1.0),
                 _stamp(p), every, since, status)).lastrowid
        # A dump with no SELF (hand-rolled, or from an older schema) gets a fresh
        # one rather than a tenant that can never answer "how do I know X".
        self._ensure_self()

        for a in payload.get("aliases", []):
            pid = _ref(entities, a.get("entity_id"), "entity")
            name = str(a.get("name") or "")
            # A dump from before the phonetic_key drop still carries the field;
            # it is ignored rather than rejected — nothing reads it any more.
            status = _choice(a, "status", ALIAS_STATUSES, "alias", "active")
            con.execute(
                "INSERT OR IGNORE INTO alias(tenant_id, entity_id, name, status, "
                "source_note_id, retracted_note_id) VALUES(?,?,?,?,?,?)",
                (self.tenant_id, pid, a.get("name"), status,
                 _ref(notes, a.get("source_note_id"), "note"),
                 _ref(notes, a.get("retracted_note_id"), "note")))
            # Tokens are derived, never carried in the dump: a restore rebuilds
            # them so an old export still blocks correctly under the current
            # tokenizer (and so a hand-rolled dump cannot poison the index).
            if status == "active":
                er.index_tokens(con, pid, name, self.tenant_id)

        facts: dict = {}
        for f, vec in zip(payload["facts"], vecs):
            # Invariant 11 holds on the restore path too: a dump is input, and an
            # unparseable date is stored as NULL, never as text the scorer and
            # the synthesis prompt would later have to interpret.
            date, time_ = normalize_event(f.get("event_date"), f.get("event_time"))
            stamp, is_loop = _stamp(f), bool(f.get("is_loop"))
            # A series repeats from its date: an unknown rule is refused, an
            # undated one repeats nothing (the boundary's B18).
            recur = _choice(f, "recurrence", (*RECURRENCES, None), "fact")
            recur = recur if date else None
            # The interaction rule is the extraction boundary's (B13), applied
            # to the dump as it is to a note: an unknown channel is refused, a
            # loop, a routine or a future date is no touch, an undated touch is
            # its day.
            interaction, date = normalize_interaction(
                _choice(f, "interaction", (*INTERACTIONS, None), "fact"),
                date, is_loop or recur is not None, stamp, self._tzinfo())
            fid = con.execute(
                "INSERT INTO fact(tenant_id, entity_id, text, category, event_date,"
                " event_time, recurrence, is_loop, status, source_note_id,"
                " created_at, interaction) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (self.tenant_id, _ref(entities, f.get("entity_id"), "entity"),
                 str(f.get("text") or ""),
                 _choice(f, "category", CATEGORIES, "fact"), date, time_,
                 recur,
                 int(is_loop),
                 _choice(f, "status", FACT_STATUSES, "fact", "active"),
                 _ref(notes, f.get("source_note_id"), "note"),
                 stamp, interaction)).lastrowid
            facts[f.get("id")] = fid
            con.execute(
                "INSERT INTO fact_vec(fact_id, tenant_id, embedding) VALUES(?,?,?)",
                (fid, self.tenant_id, vec))
        # Second pass: a fact's supersedes target may be inserted after it, and the
        # correction chain is what answers "why did it once think this?".
        for f in payload["facts"]:
            if f.get("supersedes_fact_id") is not None:
                con.execute(
                    "UPDATE fact SET supersedes_fact_id=? WHERE id=?",
                    (_ref(facts, f["supersedes_fact_id"], "fact"),
                     facts[f.get("id")]))

        for fp in payload.get("fact_participants", []):
            con.execute(
                "INSERT OR IGNORE INTO fact_participant(tenant_id, fact_id,"
                " entity_id, role, source_note_id, created_at) VALUES(?,?,?,?,?,?)",
                (self.tenant_id, _ref(facts, fp.get("fact_id"), "fact"),
                 _ref(entities, fp.get("entity_id"), "entity"), fp.get("role"),
                 _ref(notes, fp.get("source_note_id"), "note"),
                 _stamp(fp)))

        edges = 0
        for e in payload.get("edges", []):
            try:
                attrs = clean_edge_attrs(json.loads(e["attrs"])) if e.get("attrs") else {}
            except (ValueError, TypeError):     # a hand-edited dump; the edge stands
                attrs = {}
            edges += con.execute(
                "INSERT OR IGNORE INTO edge(tenant_id, entity_a, entity_b, relation,"
                " attrs, status, source_note_id, retracted_note_id, created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (self.tenant_id, _ref(entities, e.get("entity_a"), "entity"),
                 _ref(entities, e.get("entity_b"), "entity"),
                 normalize_relation(str(e.get("relation") or "")),
                 json.dumps(attrs, sort_keys=True) if attrs else None,
                 _choice(e, "status", EDGE_STATUSES, "edge", "active"),
                 _ref(notes, e.get("source_note_id"), "note", optional=True),
                 _ref(notes, e.get("retracted_note_id"), "note", optional=True),
                 _stamp(e))).rowcount

        contacts = 0
        for c in payload.get("contacts", []):
            channel = c.get("channel") or "other"
            contacts += con.execute(
                "INSERT OR IGNORE INTO contact(tenant_id, entity_id, channel, value,"
                " status, source_note_id, created_at) VALUES(?,?,?,?,?,?,?)",
                (self.tenant_id, _ref(entities, c.get("entity_id"), "entity"),
                 channel if channel in CHANNELS else "other",
                 str(c.get("value") or ""),
                 _choice(c, "status", CONTACT_STATUSES, "contact", "active"),
                 _ref(notes, c.get("source_note_id"), "note"),
                 _stamp(c))).rowcount

        for g in payload.get("gifts", []):
            con.execute(
                "INSERT INTO gift(tenant_id, entity_id, item, direction, occasion,"
                " event_date, status, source_note_id, created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (self.tenant_id, _ref(entities, g.get("entity_id"), "entity"),
                 str(g.get("item") or ""), g.get("direction") or "given",
                 g.get("occasion"), normalize_event(g.get("event_date"))[0],
                 _choice(g, "status", GIFT_STATUSES, "gift", "active"),
                 _ref(notes, g.get("source_note_id"), "note"),
                 _stamp(g)))

        for d in payload.get("done", []):
            # A done occurrence of a restored routine — its day a real date, its
            # fact one the dump holds; written as ticking it off writes it.
            day = normalize_event(d.get("date"))[0]
            if day is None:
                raise ValueError(f"export has a done without a date: {d.get('date')!r}")
            self._lease("done", day, fact_id=_ref(facts, d.get("fact_id"), "fact"),
                        now=_stamp(d), delivered=True)

        for q in payload.get("same_person", []):
            self._ask_same_person(
                _ref(entities, q.get("entity_a"), "entity"),
                _ref(entities, q.get("entity_b"), "entity"),
                _choice(q, "reason", SAME_PERSON_REASONS, "same_person"), _stamp(q),
                _choice(q, "status", SAME_PERSON_STATUSES, "same_person", "open"))

        for m in payload.get("media", []):
            # Metadata only, exactly as exported: blobs live on disk and are not in
            # the dump, so a restored row may point at a file this store lacks.
            con.execute(
                "INSERT INTO media(tenant_id, entity_id, kind, local_path,"
                " tg_file_id, caption, status, created_at) VALUES(?,?,?,?,?,?,?,?)",
                (self.tenant_id, _ref(entities, m.get("entity_id"), "entity"),
                 m.get("kind") or "photo", str(m.get("local_path") or ""),
                 m.get("tg_file_id"), m.get("caption"),
                 _choice(m, "status", MEDIA_STATUSES, "media", "active"), _stamp(m)))

        # A forgotten entity holds nothing believed, whatever the dump says.
        for r in con.execute("SELECT id FROM entity WHERE tenant_id=? "
                             "AND status='stale'", (self.tenant_id,)).fetchall():
            self._retire_entity(r["id"], None)

        return {"entities": len(entities), "notes": len(notes), "facts": len(facts),
                "edges": edges, "contacts": contacts,
                "gifts": len(payload.get("gifts", [])),
                "media": len(payload.get("media", []))}

    @staticmethod
    def _idents_disjoint(idents: list[tuple[str, str]],
                         theirs: dict[str, set[str]]) -> bool:
        """True when this entry and an entity (`theirs`: channel -> normalized
        identifiers) BOTH carry identifiers on some shared channel and none
        match. Disjoint phones/emails mean different people, so a name-only
        resemblance is not worth a review line. Pure: import_contacts holds every
        identifier in memory already, so this costs no query per row."""
        mine: dict[str, set[str]] = {}
        for ch, key in idents:
            mine.setdefault(ch, set()).add(key)
        if not mine:
            return False
        shared = [ch for ch in mine if theirs.get(ch)]
        return bool(shared) and all(mine[ch].isdisjoint(theirs[ch])
                                    for ch in shared)

    def prepare_contacts(self, entries: list[dict]) -> PreparedContacts:
        """Embed each distinct contact name — NO DB access, so a semantic
        embedder's calls never run under the lock. `import_contacts(prepared=)`
        then resolves every row against these vectors."""
        names = list(dict.fromkeys(
            n for n in ((e.get("name") or "").strip() for e in entries) if n))
        return PreparedContacts(dict(zip(names, self.embedder.embed_batch(names))))

    def import_contacts(self, entries: list[dict], source: str = "import",
                        prepared: PreparedContacts | None = None) -> dict:
        """Bulk-import contacts (CSV/vCard already parsed to entries).

        Provenance: every row anchors to ONE synthetic note for the whole file
        (invariant 2 holds without inventing a note per contact).

        Batch ER policy — identifiers first, name math second. A phone/email is
        a hard identifier and outranks name similarity in both directions:
        shared identifier + a plausibly similar name = the same contact exported
        twice (SIM/Google dups), merged silently; disjoint identifiers on both
        sides = different people, so a prefix-alike name ("Ma Cls Denoy" vs
        "Ma Cls Megna") produces NO review line. Only genuinely ambiguous rows
        remain: a single exact-alias hit merges; a shared identifier under an
        unlike name ("Mom" vs "Amma") or a name-match with no identifier
        evidence is listed in `needs_review` — and kept (`same_person`) until
        the user answers it. A 200-row
        import must never fire 200 confirm chips (invariant 3 is about
        interactive resolution).

        Resolution reads ONE `er.Corpus` for the whole file and writes every new
        name through it, so each row costs its own block, not a rescan of the
        tenant — and row 400 still sees row 10. `prepared` (from
        prepare_contacts, computed outside the lock) supplies the name vectors;
        without it they are embedded here, the offline default.
        """
        prepared = prepared if prepared is not None else self.prepare_contacts(entries)
        corpus = er.Corpus.load(self.con, self.tenant_id, "person")
        ts = now()
        note_id = self._new_note(
            f"(contact import: {source}; {len(entries)} entries)", ts)
        created, merged, review, placed = [], [], [], []
        # (channel, normalized value) -> holders, over rows already stored AND
        # rows added earlier in this same file (dups travel together).
        # ...and its inverse, entity -> channel -> identifiers, for the
        # disjointness veto. Both come from this ONE scan and are kept current as
        # rows are written, so no row of the file re-queries the contact table.
        ident_index: dict[tuple[str, str], set[int]] = {}
        idents_of: dict[int, dict[str, set[str]]] = {}

        def _index(entity_id: int, channel: str, value: str) -> None:
            key = _norm_ident(channel, value)
            if key:
                ident_index.setdefault((channel, key), set()).add(entity_id)
                idents_of.setdefault(entity_id, {}).setdefault(
                    channel, set()).add(key)

        for row in self.con.execute(
                "SELECT entity_id, channel, value FROM contact WHERE tenant_id=? "
                "AND status='active'",       # a retired number identifies nobody
                (self.tenant_id,)):
            _index(row["entity_id"], row["channel"], row["value"])
        for entry in entries:
            name = (entry.get("name") or "").strip()
            if not name:
                placed.append(None)
                continue
            idents = []
            for c in entry.get("contacts", []):
                channel = c.get("channel", "other")
                key = _norm_ident(channel, c.get("value") or "")
                if key:
                    idents.append((channel, key))
            holders: set[int] = set()
            for ident in idents:
                holders |= ident_index.get(ident, set())
            exact = self._exact_candidates(name)
            # One exact-name holder is a free merge ONLY when the identifiers do
            # not contradict it: two cards both called "Arjun Rao" with disjoint
            # numbers are two people until the user says otherwise (invariant 3),
            # so the collision is created and listed for review, never folded.
            clash = (exact[0] if len(exact) == 1 and self._idents_disjoint(
                idents, idents_of.get(exact[0], {})) else None)
            if len(exact) == 1 and clash is None:     # unambiguous existing person
                pid = exact[0]
                merged.append({"entity_id": pid, "name": name})
            else:
                r = er.resolve(self.con, name, name, "person", self.tenant_id,
                               embedder=self.embedder,
                               note_vec=prepared.name_vecs.get(name),
                               corpus=corpus)
                holder = next(iter(holders)) if len(holders) == 1 else None
                # A shared phone/email is worth far more than any name score, so
                # the identifier decides and the name only vetoes the absurd. The
                # name score must NOT gate this: "Arjun Rao" vs "Arjun Rao Zoho"
                # reads as a contradiction to a token scorer (the extra 'zoho'
                # agrees with nothing) while the phone says plainly it is one
                # person.
                if holder is not None and any(
                        er.names_compatible(name, nm) for nm in
                        self.alias_names(holder)):
                    # Same identifier AND a compatible name: merge, keeping this
                    # file's spelling as an alias.
                    pid = holder
                    corpus.add_alias(pid, name)
                    merged.append({"entity_id": pid, "name": name})
                else:
                    pid = corpus.create_entity(name)
                    created.append({"entity_id": pid, "name": name})
                    reason = "name"
                    if len(holders) == 1:             # shared identifier, unlike name
                        target, reason = next(iter(holders)), "identifier"
                    elif clash is not None:           # same name, other numbers
                        target = clash
                    elif (r.entity_id is not None
                          and r.decision in ("match", "confirm")
                          and not self._idents_disjoint(
                              idents, idents_of.get(r.entity_id, {}))):
                        target = r.entity_id
                    else:
                        target = None
                    if target is not None:
                        # Carry describe_entity so the review line is answerable
                        # without opening the DB (invariant 3) — a batch summary
                        # must say WHICH entity it means, never a bare id pair.
                        self._ask_same_person(target, pid, reason, ts)
                        review.append({"dup_id": pid, "target_id": target,
                                       "name": name, "p": round(r.p, 2),
                                       "target": self.describe_entity(target),
                                       "dup": self.describe_entity(pid)})
            for c in entry.get("contacts", []):
                value = (c.get("value") or "").strip()
                if not value:
                    continue
                channel = c.get("channel", "other")
                self._write_contact(pid, channel, value, note_id, ts)
                _index(pid, channel, value)
            placed.append(pid)
        self.con.commit()
        return {"note_id": note_id, "created": created, "merged": merged,
                "needs_review": review, "entities": placed}
