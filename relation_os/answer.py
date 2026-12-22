"""Synthesis (design doc §11 put to work): answer questions by reasoning
over graph slices.

  "What gift should I get Arjun?"
    -> detect people mentioned          (alias scan + Jaro-Winkler)
    -> build context: slice(person) per person, else global RRF top-K lines
    -> one LLM call: context + question -> grounded answer

Context is always the token-lean line format (~15 tokens/fact), never the
whole graph. Answers must be grounded: the prompt forbids inventing facts.
"""
from __future__ import annotations

import hashlib
import json
import math
import random
import re
from dataclasses import dataclass

from . import er
from .cli import event_suffix, render_path, shared_participants_suffix, slice_entity_id
from .engine import LIST_TOP_K, NOTE_TOP_K, SEM_TOP_K, Engine
from .extract import (RELATIONS, DateWindow, ListSelector, date_label, find_window,
                      mentions_self, own_roles_said)
from .llm import LLMClient, clean_json

PROMPT = """You are relationOs: a private memory of facts they \
have saved about people they know.

Now: {now}

Facts (line format: F<id> P<entity_id> <yymmdd hh:mm saved> <category> <text> \
(<…ago> = how long since saved, precomputed) [@event-date (Ddd D Mon) — the \
event's calendar day with its weekday, precomputed] \
[(in 3w)/(5d ago) after a dated line = distance to that event, precomputed \
— copy these, never compute your own] \
[(every Mon, next Mon 28 Dec) / (yearly on 12 Aug, next …) = a repeating \
fact: its rule and next occurrence, precomputed] [!loop = open follow-up]; categories: fam=family wrk=work hea=health int=interest \
pre=preference evt=event. A fact may end in "| shared with:P<id>(name)" \
to name other participants in the same claim/event; it belongs equally to \
those participants. k:org/place/event/group/thing = the entity's kind when \
not a person. l:<channel> <when> on a P line = the last time the user was \
in touch with them (precomputed) — answer "when did I last talk to/see X" \
from it. E lines are relationships, read left to right ("A parent B" = \
A is B's parent), with optional {{role=... since=... date=...}} attributes. \
PATH lines are connection chains, shortest first (starting at "me" when from \
the user, or at a named person when answering how two people connect); use them \
as the authoritative routes — phrase those chains, do not invent a different one. \
Also use them to explain who the user knows at an organization. C lines \
are contact details the user was given. G lines are the gift log — \
"given" means the user gave it, so never suggest re-gifting a given item. \
N lines are snippets of the user's own notes, as saved: use them for what \
no fact covers; where a fact disagrees, the fact is the later truth):

{context}

{history}Question: {question}

Rules:
- Ground every claim in the facts above; never invent details.
- The saved stamp (yymmdd hh:mm) is when the user told you a thing, in their
  local time — not when it happened (@event-date is that). Use it to order
  same-day facts and to say when something was saved ("this morning at 10:29").
- Never compute a time, date, or duration: the Now header and each line's
  (…ago) age are precomputed — copy the listed value. For "how long ago" read
  the fact's (…ago); for the current time or date read the Now header.
- Never derive a weekday from a yyyy-mm-dd date — that is date arithmetic too.
  When naming the day of an event, copy the (Ddd D Mon) label printed beside
  its @date ("Fri 24 Jul" -> "Friday, July 24th"). No label, no weekday.
- "# dated within …" lines are events HAPPENING in that period; "# saved
  within …" lines were merely recorded then. Answer questions about upcoming/
  planned/scheduled things only from dated lines; answer "what did I tell
  you"-style questions from saved lines. Never present a saved-line as an
  event occurring in the period.
- Day-parts are judged by the clock, not guessed:
  Morning = before 12:00, afternoon = 12:00-17:00, evening = after 17:00
  (so a 13:16 stamp is afternoon, never "this morning").
- Lines under "Recent conversation", when present, are the exchange this
  question continues. Use them only to work out what a short follow-up
  ("how do you know?", "and her?") refers to; answer the final Question,
  grounded in the facts above — never re-answer an earlier one.
- Reason across facts when useful (interests + upcoming events + family).
- For "how many" or "who" questions, silently enumerate every unique matching
  person from all relevant E lines before answering; do not stop at the first
  matching line. Exclude "me" and non-person entities from a people count.
- For siblings specifically, follow the full connected chain of `sibling` E
  lines in either direction: siblings of a sibling are part of the same sibling
  group. For example, `A sibling me`, `B sibling A`, and `C sibling B` means
  the user has three recorded siblings: A, B, and C. State the count and their
  names when the question asks how many siblings the user has.
- Do not apply that sibling-chain rule to unrelated relationship types; only
  infer connections explicitly supported by the displayed E/PATH lines.
- When two or more people above share the same name (distinct P-ids, one
  canonical name), never leave a mention bare: tell them apart in prose by each
  one's most telling fact ("Arjun — the one with the knee surgery"), so the
  reader knows which one you mean.
- Answer in 1-2 short sentences. Lead with the answer itself.
- Speak plainly, as a friend recalling something. The line format is internal
  scaffolding: never mention fact ids, person ids, categories, or raw stamp
  tokens, and never say "the facts"/"the records"/"it is noted that".
- No preamble ("Based on..."), no restating the question, no markdown.
- If you don't know, say so in one sentence and stop. Do not pad, and do not
  explain what you do have unless it actually bears on the question.

Answer:"""

# Cap context at 3 slices per question — the ≤3-person contract (CLAUDE.md /
# §11). detect_people ranks by evidence bits, so truncation keeps the most
# informative anchors, and graph expansion (edges_within) re-derives a group's
# members from one hub anchor — an event node IS its roster (invariant 10), so
# anchoring ten attendees individually bought nothing but token burn.
MAX_PEOPLE = 3
WINDOW_TOP_K = 12       # facts a date window may pull into the context
# ...of which at most this many from the told arm (saved-then, not
# happening-then): an active journal saves far more than it schedules, and
# the saved block must never crowd the dated block out of the budget.
WINDOW_TOLD_K = 6
# A matched alias token must carry this fraction of the evidence the corpus can
# support (er.Evidence.cap) to count as naming someone. Below it the token is a
# label — 'ma', 'clg', 'ins' — shared by dozens of contacts: a category, not a
# person. A FRACTION, not an absolute: cap scales with corpus size, and an
# absolute floor would silently detect nobody in a small graph.
DETECT_BITS_FRAC = 0.3
# ...and no filter at all below this, because you cannot identify a label
# without a corpus to identify it against. In a 2-person graph both named Arjun,
# 'arjun' is in 100% of names and would score 0 bits — worthless by frequency,
# yet the only name there is.
LABEL_MIN_CORPUS = 20
GLOBAL_TOP_K = 8        # fallback context size when no person detected
AUGMENT_TOP_K = 4       # content-RRF lines added to a person/place-anchored context
CONTACTS_PER_ENTITY = 2  # C lines per entity a content-retrieved fact hangs off
# Conversational working memory: a follow-up window, not a transcript. A short
# deictic question ("how do you know?", "and her?") is answerable only against
# the previous exchange; an hour later it is a new conversation. Small and
# capped — the history block must never crowd facts out of the token budget.
MAX_TURNS = 3
TURN_TTL_S = 30 * 60
TURN_ANSWER_CHARS = 240      # truncate long answers inside the history block
# Deep enough for "how can A connect with B" through multi-hop colleague/
# spouse/org chains; BFS stays trivial at CRM scale (invariant 8).
PATH_DEPTH = 8
# Synthesis E-line neighborhood. Org questions need ≥2 so a person on a
# group under an org appears (person → group → org); 4 also pulls a couple
# of social hops around those people. Cap still binds token budget.
NEIGHBORHOOD_DEPTH = 4
NEIGHBORHOOD_CAP = 40
# Verbs that phrase a traversal without naming a role ("how am I connected to
# X", "who introduced me"). These aren't graph relations, so they live here and
# not in RELATIONS; spelled out with inflections since there is no stemmer.
_CONNECTION_TERMS = {
    "connect", "connected", "connects", "connecting", "connection",
    "know", "knows", "related", "relation", "relationship",
    "relative", "relatives", "introduce", "introduced", "introduces",
}
# Every role word the extractor can turn into an edge is a signal that the
# answer lives in an edge, not a self fact. Sourced straight from RELATIONS
# (the single source of truth for the graph's relation vocabulary) so a synonym
# added there — "roommate", "coworker", "boyfriend" — is recognised here for
# free instead of silently drifting out of a hand-kept copy. Underscored
# synonyms (works_for, part_of) are dropped: the matcher is single-token.
_GRAPH_QUERY_TERMS = _CONNECTION_TERMS | {
    w for words in RELATIONS.values() for w in words if "_" not in w
} | {canon for canon in RELATIONS if "_" not in canon}


def _fact_line(eng: Engine, r) -> str:
    """One retrieved fact in the name-keyed line shape: saved stamp + a
    precomputed (…ago) age.

    The stamp (created_at, tenant tz) is what orders same-day facts and
    answers "when did I tell you" — it was always stored, never serialized,
    so the model literally could not sequence "reached mall" 10:29 against
    "going for shopping" 10:31. The trailing (…ago) is the same created_at as
    an elapsed-time bucket, so a "how long ago" answer copies a value rather
    than subtracting two clocks (invariant 11 on the read path)."""
    return (f"F{r['id']} [{r['canonical_name']}] "
            f"{eng.local_stamp(r['created_at'])} {r['category']} {r['text']} "
            f"({eng.age_phrase(r['created_at'])})")


@dataclass(frozen=True)
class QueryScope:
    """What a question resolved to — the read path's typed contract between
    understanding and context assembly, the synthesis twin of `Extraction`.

    A question addresses orthogonal axes: WHO (resolved entity ids, never
    names — invariant 12), WHEN (a DateWindow from the shared calendar,
    never model arithmetic — invariant 11), WHAT (a ListSelector the intent
    classifier read — "all my open to-dos"), and the structural flags that
    stay derivable from the text. Before this existed, "is it a follow-up?"
    was answered by what the question LACKED (no names, no self-word), so
    "Anything coming up next month?" — which resolves a window and nothing
    else — inherited a previous roster answer's ten anchors and dumped the
    whole graph into the prompt. A scope that resolves ANY axis is
    self-anchored; only a scope empty on every axis inherits.

    Serialized (to_json) onto the conversation_turn it answered, so a
    follow-up inherits the ids actually reasoned about — never a
    re-detection over the answer's prose."""
    entities: tuple[tuple[int, str], ...] = ()
    window: DateWindow | None = None
    inherited: bool = False
    listing: ListSelector | None = None

    def as_dict(self) -> dict:
        return {"entities": [[pid, nm] for pid, nm in self.entities],
                "window": list(self.window) if self.window else None,
                "listing": self.listing.as_dict() if self.listing else None,
                "inherited": self.inherited}

    def to_json(self) -> str:
        return json.dumps(self.as_dict())

    @staticmethod
    def parse(raw) -> "QueryScope | None":
        """Stored-scope JSON -> QueryScope, or None on anything malformed —
        a corrupt session row must degrade to prose fallback, never crash a
        question."""
        try:
            d = json.loads(raw)
            ents = tuple((int(p), str(n)) for p, n in (d.get("entities") or []))
            w = d.get("window")
            return QueryScope(
                ents, DateWindow(str(w[0]), str(w[1])) if w else None,
                listing=ListSelector.parse(d.get("listing")))
        except Exception:                                      # noqa: BLE001
            return None


@dataclass
class PreparedAnswer:
    """Phase 1 of synthesis (every DB read, no LLM call) — the synthesis twin
    of Engine.prepare_note/PreparedNote. The server runs prepare() under the
    lock, the LLM call outside it, and record_turn under it again
    (invariant 16: the lock guards SQLite only, never network I/O)."""
    question: str
    people: list[tuple[int, str]]
    context: str
    history: str
    prompt: str
    scope: QueryScope = QueryScope()


@dataclass
class QueryPlan:
    """Phase 1 of a question, under the lock: its resolved axes, the recent
    turns, the text content retrieval runs on, and the stored vectors that
    retrieval ranks. `Synthesizer.rank` fills `nearest` OUTSIDE the lock — the
    query embedding is a network call under a semantic embedder, and scoring
    every fact of a large graph is the costliest CPU step of a question —
    then `prepare` builds the context under the lock again."""
    question: str
    people: list[tuple[int, str]]
    window: DateWindow | None
    turns: list
    retrieval_q: str
    inherited: bool
    vectors: object = None            # embed.Vectors, released once ranked
    nearest: list[int] | None = None
    listing: ListSelector | None = None
    # A self-anchored question ranks twice from one embedding: SELF's own
    # facts lead, the tenant's back them (`context`'s `_augment`).
    own_vectors: object = None
    own_nearest: list[int] | None = None


# Candidates read per shown snippet: most matches are notes the facts above
# already answer for, and a dropped detail is rarely the best BM25 match.
NOTE_SCAN_FACTOR = 4


def _stem(word: str) -> str:
    """A word's comparable head — 'drives'/'drive' -> 'driv', 'collects' ->
    'colle' — for telling whether two texts share a word in any inflection.
    A crude cut, used only for the redundancy check below (BM25 itself
    matches on the index's porter stems)."""
    return word[:-2] if len(word) > 5 else word[:-1] if len(word) > 3 else word


def _novel(question: str, snippet: str, facts: str) -> bool:
    """Does the note snippet carry a word of the question (3+ letters, any
    inflection) that no fact line does? Only then does it add anything."""
    have, said = set(er.words(facts)), set(er.words(snippet))

    def holds(words, stem):
        return any(w.startswith(stem) for w in words)
    return any(holds(said, _stem(q)) and not holds(have, _stem(q))
               for q in set(er.words(question)) if len(q) >= 3)


def _self_only(question: str, people, window, listing=None) -> bool:
    """Is the note-taker the question's only anchor? The one rule `context`
    branches on and `plan` reads SELF's vectors for. SELF's own facts then
    LEAD the context — never all of it: a second brain files the user's life
    on the things and people it is about ("when is my root canal" lives on
    the dentist, "who owes me money" on Tom), so the `_augment` net every
    other anchor has backs it. A listing is an axis like the others: "list
    my open to-dos" says "my" and means every open loop, not SELF's."""
    return (not people and window is None and listing is None
            and mentions_self(question) and not _is_graph_question(question))


def _render_history(turns) -> str:
    """Recent turns as a compact prompt block; '' when there are none."""
    if not turns:
        return ""
    lines = []
    for t in turns:
        a = t["answer"]
        if len(a) > TURN_ANSWER_CHARS:
            a = a[:TURN_ANSWER_CHARS] + "…"
        lines.append(f"user: {t['question']}\nyou: {a}")
    return ("Recent conversation (the exchange this question continues):\n"
            + "\n".join(lines) + "\n\n")


def _is_graph_question(question: str) -> bool:
    """Whether a question needs relationship traversal rather than a self-fact
    scope. A first-person question whose answer is an edge ('who is my
    roommate', 'how am I connected to Priya') must not be narrowed to SELF's
    own facts — the edge is stored on the other person. Singularize tokens so
    'coworkers'/'friends' match the singular vocabulary."""
    terms = set(re.findall(r"[a-z]+", question.lower()))
    terms |= {t[:-1] for t in terms if t.endswith("s")}
    return bool(terms & _GRAPH_QUERY_TERMS)


class Synthesizer:
    def __init__(self, eng: Engine, client: LLMClient):
        self.eng = eng
        self.client = client

    # ---- person detection ----
    def detect_people(self, question: str) -> list[tuple[int, str]]:
        """(entity_id, canonical_name) for people mentioned in the question.

        Ids, not names: names are not unique (duplicate people awaiting a merge
        share one), so slicing by name would re-resolve to one arbitrary
        fragment and silently drop the others.

        Token-level, weighed by information content — the same bit evidence ER
        blocks on (§5), for the same reason. Comparing a question word against
        the WHOLE alias string cannot see the name inside a label: JW("ma clg
        keerthana", "keerthana") is far under any cutoff and the first-token key
        is 'M', so "who is Keerthana" found nobody at all. Matching per token
        fixes that; weighing by `agree_bits` stops the label tokens ('ma', 'clg')
        from dragging in all 20 classmates. Ranked, because MAX_PEOPLE truncates
        and the most informative match should survive, not an arbitrary one.
        """
        from . import er
        words = [w.strip("?,.!'\"").lower() for w in question.split() if len(w) > 2]
        words = [w for w in words if w]
        if not words:
            return []
        # The name corpus answers both halves from its indexes: which tenant
        # tokens are near a question word (its vocabulary sweep, memoized per
        # word) and what each such token weighs. Only the rows carrying a
        # matched token are then read — never every alias token of the graph.
        corpus = er.Corpus.load(self.eng.con, self.eng.tenant_id, "person")
        ev = corpus.evidence
        floor = (DETECT_BITS_FRAC * ev.cap
                 if ev.n >= LABEL_MIN_CORPUS else -math.inf)
        matched: set[str] = set()
        for w in words:
            kw = er.token_key(w)
            matched |= {tok for tok, jw in corpus.near(w).items()
                        if tok == w or jw >= 0.93
                        or (jw >= 0.85 and er.token_key(tok) == kw)}
        weighed = {tok: ev.agree_bits(tok) for tok in matched}
        tokens = sorted(t for t, bits in weighed.items() if bits >= floor)
        scored: dict[int, tuple[float, str]] = {}
        for i in range(0, len(tokens), 500):
            part = tokens[i:i + 500]
            for r in self.eng.con.execute(
                    "SELECT t.entity_id, t.token, p.canonical_name "
                    "FROM alias_token t JOIN entity p ON p.id = t.entity_id "
                    f"WHERE t.tenant_id=? AND t.token IN ({','.join('?' * len(part))}) "
                    "AND p.kind != 'self'", (self.eng.tenant_id, *part)):
                bits = weighed[r["token"]]   # a label is not a mention of anyone
                prev = scored.get(r["entity_id"])
                if prev is None or bits > prev[0]:
                    scored[r["entity_id"]] = (bits, r["canonical_name"])
        # "my wife's birthday": she goes by Disha, so no word names her — the
        # relationship does, and surer than any name could.
        for role in own_roles_said(question):
            pid = self.eng.own_role_people(role)[0]
            if pid is not None:
                scored[pid] = (math.inf, self.eng.describe_entity(pid)["name"])
        best = sorted(scored.items(), key=lambda kv: (-kv[1][0], kv[0]))
        return [(pid, nm) for pid, (_, nm) in best[:MAX_PEOPLE]]

    # ---- context assembly ----
    def _same_moment(self, people_slices: str, pids: list[int]) -> str:
        """Facts recorded in the same notes as the sliced entities' facts or
        edges — reconstructs the full moment via source_note_id.

        Fact-only seeding misses meetings that hang on SELF (or a co-attendee)
        while the queried person/place only has an edge from that note: hotel
        on me + me→Aravind, or Riswan at beach + Riswan→beach."""
        if not pids:
            return ""
        ph = ",".join("?" * len(pids))
        tid = self.eng.tenant_id
        held, args = self.eng.facts_held(pids, col="fact.id")
        note_ids = {
            r["source_note_id"]
            for r in self.eng.con.execute(
                f"SELECT source_note_id FROM fact WHERE tenant_id=? AND {held} "
                f"AND status='active' AND source_note_id IS NOT NULL",
                (tid, *args))
        }
        # Each end on its own index, as traversal reads (`Engine._expand`):
        # the one-query OR form planned as a walk over every edge of the tenant
        # that has a source note. UNION ALL — a UNION's merge wants
        # source_note_id order and buys it with that same walk; the set dedupes.
        note_ids |= {
            r["source_note_id"]
            for r in self.eng.con.execute(
                f"SELECT source_note_id FROM edge WHERE +tenant_id=? "
                f"AND entity_a IN ({ph}) AND +status='active' "
                f"AND +source_note_id IS NOT NULL UNION ALL "
                f"SELECT source_note_id FROM edge WHERE tenant_id=? "
                f"AND entity_b IN ({ph}) AND +status='active' "
                f"AND +source_note_id IS NOT NULL",
                (tid, *pids, tid, *pids))
        }
        if not note_ids:
            return ""
        nh = ",".join("?" * len(note_ids))
        rows = self.eng.con.execute(
            f"SELECT DISTINCT f.id, f.category, f.text, f.event_date, "
            f"f.event_time, f.recurrence, f.created_at, p.canonical_name FROM fact f "
            f"JOIN entity p ON p.id = f.entity_id "
            # +status: the seek is the notes (fact_source_note); a bare status
            # made the planner walk every active fact of the tenant instead
            f"WHERE f.tenant_id=? AND +f.status='active' "
            f"AND f.source_note_id IN ({nh}) "
            f"AND f.entity_id NOT IN ({ph}) "
            f"LIMIT 10",
            (tid, *note_ids, *pids)).fetchall()
        lines = [_fact_line(self.eng, r)
                 + event_suffix(r, self.eng.today_date()) + shared_participants_suffix(self.eng, r["id"])
                 for r in rows
                 if f"F{r['id']} " not in people_slices]
        return ("\n# recorded in the same note (same moment):\n"
                + "\n".join(lines)) if lines else ""

    def _graph_lines(self, pids: list[int], already: str,
                     traversal: bool) -> str:
        """Traversal context: edge neighborhood of every detected entity, plus
        connection chains from SELF to each — and, when the question is ABOUT
        connections ('how can Davis connect with Mathew'), the chain *between*
        each pair. Deterministic BFS, the LLM only phrases the PATH line.

        The pairwise block is gated on `traversal`: a connection chain answers
        a connection question and nothing else, and ungated it emitted
        O(n²)·paths lines for ANY multi-anchor question — the PATH avalanche
        in the 'anything coming up next month?' trace."""
        lines: list[str] = []
        for e in self.eng.edges_within(
                pids, depth=NEIGHBORHOOD_DEPTH, cap=NEIGHBORHOOD_CAP):
            line = (f"E P{e['entity_a']}({e['na']}) {e['relation']} "
                    f"P{e['entity_b']}({e['nb']})")
            if line not in already and line not in lines:
                lines.append(line)
        for pid in pids:
            for path in self.eng.paths(self.eng.self_id, pid,
                                       max_depth=PATH_DEPTH):
                lines.append(render_path(self.eng.con, path))
        if traversal:
            for i, a in enumerate(pids):
                for b in pids[i + 1:]:
                    for path in self.eng.paths(a, b, max_depth=PATH_DEPTH):
                        lines.append(render_path(self.eng.con, path, start_id=a))
        return ("\n# graph neighborhood and connection chains:\n"
                + "\n".join(lines)) if lines else ""

    def _window_lines(self, window: DateWindow, pids: list[int],
                      already: str) -> str:
        """Facts the asked date window selects (Engine.facts_in_window) —
        the WHEN axis of the context, what actually answers 'anything coming
        up next month?'. Before it, a date-scoped question had no retrieval
        instrument at all: the answer surfaced only if the phrasing ('next
        month') happened to survive verbatim into a fact's text for BM25 to
        stumble on.

        TWO labeled blocks, never one flat list — the two clocks the store
        keeps (event_date = happens-then, created_at = told-then, the
        local_stamp distinction carried into the context). Which clock a
        question means ('anything coming up' vs 'what did I tell you') is the
        question's INTENT, and the model is the system's intent reader — but
        it can only select correctly if the arms stay distinguishable, so the
        labels are the mechanism and a PROMPT rule the pinned contract (the
        same division of labor as PATH lines: deterministic code proposes
        labeled data, the model selects). Detecting direction here by phrase
        ('coming up', 'upcoming') would be a hardcode — one phrasing, one
        locale (see er.py's stopword lesson) — and clipping the window on it
        would silently hide data instead of labeling it. Dated lines end in a
        precomputed distance ('(in 3w)'; yearly occurrences also carry their
        occurrence-year calendar label, since the stored year's weekday is
        wrong) for the model to copy, never compute (invariant 11)."""
        dated: list[str] = []
        saved: list[str] = []
        for r, wd in self.eng.facts_in_window(
                window.start, window.end, entity_ids=pids or None,
                cap=WINDOW_TOP_K, told_cap=WINDOW_TOLD_K):
            if f"F{r['id']} " in already:
                continue
            line = (_fact_line(self.eng, r) + event_suffix(r, self.eng.today_date())
                    + shared_participants_suffix(self.eng, r["id"])
                    + (" !loop" if r["is_loop"] else ""))
            if wd:
                delta = self.eng.day_delta_phrase(wd)
                if r["recurrence"]:          # the occurrence in the window
                    delta = f"{date_label(wd)}, {delta}"
                dated.append(line + f" ({delta})")
            else:
                saved.append(line)
        parts = []
        if dated:
            parts.append(f"\n# dated within {window.start}..{window.end} "
                         f"(the event itself happens then):\n"
                         + "\n".join(dated))
        if saved:
            parts.append(f"\n# saved within {window.start}..{window.end} "
                         f"(recorded then; NOT events happening then):\n"
                         + "\n".join(saved))
        return "".join(parts)

    def _list_lines(self, listing: ListSelector, pids: list[int],
                    already: str) -> str:
        """The set a list question selects (the WHAT axis), under a header
        that carries its size — "12 of 34 shown" — so "how many?" is copied,
        never tallied from a capped block, and a partial list never reads as
        the whole. Facts when the selector names a category or open loops
        (`Engine.facts_listed`, ∩ the people the question names); entities of
        a kind otherwise (`Engine.list_entities(kind=)`), each with its one
        distinguishing hint ("Deep Work — Arjun recommended"). With people
        named, a bare kind is their neighborhood's, which the E lines already
        carry, so it lists nothing more. Composes with a date window as two
        labelled blocks, the window block's own rule."""
        if listing.selects_facts():
            rows, total = self.eng.facts_listed(listing, pids or None,
                                                limit=LIST_TOP_K)
            lines = [_fact_line(self.eng, r) + event_suffix(r, self.eng.today_date())
                     + shared_participants_suffix(self.eng, r["id"])
                     + (" !loop" if r["is_loop"] else "") for r in rows]
        elif not pids:
            page = self.eng.list_entities(kind=listing.kind, limit=LIST_TOP_K)
            total = page["total"]
            lines = []
            for e in page["entities"]:
                hint = self.eng.describe_entity(e["id"])["hint"]
                lines.append(f"P{e['id']} {e['canonical_name']} | k:{e['kind']}"
                             + (f" | {hint}" if hint else ""))
        else:
            return ""
        shown = len(lines)
        head = (f"\n# listing — {listing.label()}: all {total}" if shown == total
                else f"\n# listing — {listing.label()}: {shown} of {total} "
                     f"shown, newest first ({total - shown} more not shown)")
        return (head + ":\n" + "\n".join(lines)) if lines else (
            f"\n# listing — {listing.label()}: none recorded")

    def _augment(self, question: str, already: str,
                 nearest: list[int] | None = None) -> str:
        """Content-RRF safety net for a person/place-anchored context (ARCH-4):
        a fact present in the graph must be reachable from ANY anchor. A thin or
        ORPHAN anchor — "beach" with no attended/located_in edge — otherwise
        short-circuits the people-branch to "no information" even though FTS on
        the question trivially finds the SELF fact that names the beach in its
        text. Always-on (a conditional "only when thin" adds a mode the user
        can't predict) and deduped by F-id, so a rich slice pays ~nothing. The
        precise instruments stay precise: _same_moment is unchanged; this only
        guarantees reachability."""
        lines: list[str] = []
        rows = []
        for r in self.eng.ask(question, top=GLOBAL_TOP_K, nearest=nearest):
            if f"F{r['id']} " in already:
                continue
            rows.append(r)
            lines.append(_fact_line(self.eng, r) + event_suffix(r, self.eng.today_date())
                         + (" !loop" if r["is_loop"] else ""))
            if len(lines) >= AUGMENT_TOP_K:
                break
        lines += [c for c in self._contact_lines(rows) if c not in already]
        return ("\n# also relevant:\n" + "\n".join(lines)) if lines else ""

    def _contact_lines(self, rows) -> list[str]:
        """C lines for the entities retrieved fact lines hang off — name-keyed
        like those lines. A slice carries its person's contacts; a fact
        reached by content ("our plumber is Klaus") must bring them too, or
        "what's the plumber's number?" sees the plumber and not the number.
        The slice's read (`Engine.contacts`), newest `CONTACTS_PER_ENTITY`
        per entity — bounded by the retrieved rows."""
        names: dict[int, str] = {}
        for r in rows:
            names.setdefault(r["entity_id"], r["canonical_name"])
        return [f"C [{name}] {c['channel']} {c['value']}"
                for eid, name in names.items()
                for c in self.eng.contacts(eid, CONTACTS_PER_ENTITY)]

    def context(self, question: str, people: list[tuple[int, str]],
                window: DateWindow | None = None,
                nearest: list[int] | None = None,
                listing: ListSelector | None = None,
                own_nearest: list[int] | None = None) -> str:
        """The facts the axes select, then the user's own words under them
        (`_note_lines`): a detail no extraction kept is still in its note."""
        facts = self._fact_context(question, people, window, nearest,
                                   listing, own_nearest)
        none = facts == "(no matching facts)"
        notes = self._note_lines(question, "" if none else facts)
        if none and notes:
            return notes.lstrip("\n")
        return facts + notes

    def _note_lines(self, question: str, facts: str) -> str:
        """≤NOTE_TOP_K snippets of the notes that best match the question —
        words the user still stands by (`search_notes(current=True)`), each
        with its saved stamp and age (invariant 11). A snippet is shown only
        when it carries a word of the question that no fact line above does
        (`_novel`): a note the facts already answer for costs nothing, one
        holding the detail the extractor dropped ("drives a blue Tesla") is
        the fallback. ~45 tokens a line."""
        rows = [r for r in self.eng.search_notes(
                    question, NOTE_TOP_K * NOTE_SCAN_FACTOR, current=True)
                if _novel(question, r["snippet"], facts)][:NOTE_TOP_K]
        if not rows:
            return ""
        return "\n# your own words (note snippets):\n" + "\n".join(
            f"N{r['id']} {self.eng.local_stamp(r['created_at'])} "
            f"\"{' '.join(r['snippet'].split())}\" "
            f"({self.eng.age_phrase(r['created_at'])})" for r in rows)

    def _fact_context(self, question: str, people: list[tuple[int, str]],
                      window: DateWindow | None = None,
                      nearest: list[int] | None = None,
                      listing: ListSelector | None = None,
                      own_nearest: list[int] | None = None) -> str:
        """Assemble context from the resolved axes. Axes COMPOSE (AND), they
        never compete: 'what's coming up for Arjun next month' is Arjun's
        slice ∩ the window, which the old people-else-window-else-global
        branching could not even represent."""
        if people or window or listing:
            pids = [pid for pid, _ in people]
            ctx = ""
            if people:
                slices = "\n\n".join(
                    slice_entity_id(self.eng, pid) for pid in pids)
                ctx = (slices
                       + self._graph_lines(pids, slices,
                                           traversal=_is_graph_question(question))
                       + self._same_moment(slices, pids))
            if window:
                ctx += self._window_lines(window, pids, ctx)
            if listing:
                ctx += self._list_lines(listing, pids, ctx)
            out = (ctx + self._augment(question, ctx, nearest)).lstrip("\n")
            return out or "(no matching facts)"
        if _self_only(question, people, window):
            # The note-taker's own facts lead; the user's life filed on
            # other nodes stays reachable through the same net as any anchor.
            rows = self.eng.ask(question, top=GLOBAL_TOP_K,
                                entity_id=self.eng.self_id, nearest=own_nearest)
            own = "\n".join(
                _fact_line(self.eng, r)
                + event_suffix(r, self.eng.today_date())
                + (" !loop" if r["is_loop"] else "")
                for r in rows)
            return (own + self._augment(question, own, nearest)).lstrip("\n") \
                or "(no matching facts)"
        rows = self.eng.ask(question, top=GLOBAL_TOP_K, nearest=nearest)
        lines = [
            _fact_line(self.eng, r)
            + event_suffix(r, self.eng.today_date())
            + (" !loop" if r["is_loop"] else "")
            for r in rows]
        pids = {r["entity_id"] for r in rows}
        if pids:                          # relationships of retrieved people
            ph = ",".join("?" * len(pids))
            for e in self.eng.con.execute(
                    f"SELECT e.relation, pa.canonical_name na, pb.canonical_name nb "
                    f"FROM edge e JOIN entity pa ON pa.id=e.entity_a "
                    f"JOIN entity pb ON pb.id=e.entity_b "
                    f"WHERE e.tenant_id=? AND e.status='active' "
                    f"AND (e.entity_a IN ({ph}) OR e.entity_b IN ({ph}))",
                    (self.eng.tenant_id, *pids, *pids)):
                lines.append(f"E {e['na']} {e['relation']} {e['nb']}")
        lines += self._contact_lines(rows)
        return "\n".join(dict.fromkeys(lines)) or "(no matching facts)"

    # ---- the synthesis call ----
    def plan(self, question: str,
             listing: ListSelector | None = None) -> QueryPlan:
        """Resolve the question to its axes and read what retrieval will rank
        — DB reads only, under the lock (see `prepare`). `listing` is the
        WHAT axis the intent classifier read; it is not re-derived here."""
        people = self.detect_people(question)
        window = find_window(question, self.eng.today_date())
        turns = self.eng.recent_turns(limit=MAX_TURNS, max_age_s=TURN_TTL_S)
        retrieval_q = question
        inherited = False
        if turns and not people and window is None and listing is None \
                and not mentions_self(question):
            last = turns[-1]
            stored = QueryScope.parse(last["scope"]) if last["scope"] else None
            if stored and stored.entities:
                people = list(stored.entities)
            else:
                people = self.detect_people(
                    f"{last['question']} {last['answer']}")
            if stored and stored.window:
                window = stored.window
            if stored and stored.listing:
                listing = stored.listing
            # fallback query expansion for content retrieval
            retrieval_q = f"{last['question']} {last['answer']} {question}"
            inherited = bool(people or window or listing)
        own = _self_only(retrieval_q, people, window, listing)
        return QueryPlan(question, people, window, turns, retrieval_q, inherited,
                         self.eng.vectors(), listing=listing,
                         own_vectors=(self.eng.vectors(self.eng.self_id)
                                      if own else None))

    def rank(self, plan: QueryPlan, question_vec=None) -> QueryPlan:
        """Embed the retrieval text and rank the plan's vectors — NO DB access,
        so the server runs it between two lock blocks. `question_vec()` gives
        the question's own vector when the caller had it made already; a
        follow-up retrieves on more than its own words and embeds those."""
        qv = (question_vec() if question_vec and plan.retrieval_q == plan.question
              else self.eng.embedder.embed(plan.retrieval_q))
        plan.nearest = plan.vectors.nearest(qv, SEM_TOP_K)
        if plan.own_vectors is not None:
            plan.own_nearest = plan.own_vectors.nearest(qv, SEM_TOP_K)
        plan.vectors = plan.own_vectors = None
        return plan

    def prepare(self, question: str, plan: QueryPlan | None = None,
                listing: ListSelector | None = None) -> PreparedAnswer:
        """Resolve the question to a QueryScope, then assemble context and
        prompt — DB reads only. `plan` = `rank(plan(question))`, made by the
        server across the lock; without it both run here (offline, tests).

        A question that resolves ANY axis — a person, a date window, or the
        user — is self-anchored and never consults history. Only a scope
        empty on every axis is a conversational follow-up ("how do you
        know?"), and it inherits the PREVIOUS turn's stored scope: the ids
        actually reasoned about, not a re-detection over the answer's prose
        (one roster reply used to mint ten anchors that way — an event hub
        anchor re-derives its attendees through edges instead). A turn
        stored without a scope (pre-migration, or one that anchored nothing)
        falls back to deterministic detect_people over the exchange — no
        rewrite LLM call: the antecedent of a conversational follow-up is
        the last thing said (same principle as reattribution's "that")."""
        if plan is None:
            plan = self.rank(self.plan(question, listing))
        people, window = plan.people, plan.window
        scope = QueryScope(tuple(people), window, plan.inherited, plan.listing)
        ctx = self.context(plan.retrieval_q, people, window, plan.nearest,
                           plan.listing, plan.own_nearest)
        history = _render_history(plan.turns)
        now = self.eng.local_now().strftime("%Y-%m-%d %H:%M (%A)")
        prompt = PROMPT.format(now=now, context=ctx, history=history,
                               question=question)
        return PreparedAnswer(question, people, ctx, history, prompt, scope)

    def answer(self, question: str,
               listing: ListSelector | None = None) -> dict:
        prep = self.prepare(question, listing=listing)
        text = self.client.complete(prep.prompt, temperature=0.3)
        self.eng.record_turn(question, text, prep.scope.to_json())
        return {"answer": text,
                "people": [name for _, name in prep.people],
                "context": prep.context,
                "scope": prep.scope.as_dict()}


# ---- the suggested opener (optional; briefing.opener) ----
OPENER_PROMPT = """You help someone keep in touch with people they know.
Write ONE short, warm message (at most 25 words) they could send {name} now.
Why now: {lead}
What they know about {name} — use ONLY these, never invent anything:
{facts}
Reply with the message only: no quotes, no preamble, no sign-off."""

OPENER_REASONS = ("overdue", "followup")   # a nudge about a person, with facts
OPENER_MAX_TOKENS = 80
OPENER_MAX_CHARS = 280
_THINK = re.compile(r"<think>.*?</think>", re.S | re.I)


class Opener:
    """Phrases a one-line conversation opener for a keep-in-touch push from
    the facts ALREADY in it (the synthesis grounding rule: nothing invented).
    The model only phrases; who to nudge and why stays deterministic.

    Cost: one completion (~300 tokens) per opener-eligible push, at most
    OVERDUE_CAP + FOLLOWUP_CAP a user a day; off unless `briefing.opener`.
    Called by the server OUTSIDE the DB lock (invariant 16), after the claim.
    Never fails a push: any provider error, or an empty reply, is None."""

    def __init__(self, client: LLMClient):
        self.client = client

    def __call__(self, item: dict) -> str | None:
        if item.get("reason") not in OPENER_REASONS:
            return None
        facts = "\n".join(f"- {f['text']}" for f in item.get("briefing") or ())
        prompt = OPENER_PROMPT.format(name=item["entity"], lead=item["lead"],
                                      facts=facts or "- (nothing recorded)")
        try:
            raw = self.client.complete(prompt, max_tokens=OPENER_MAX_TOKENS,
                                       temperature=0.2)
        except Exception:                       # a nicety, never a failure
            return None
        lines = [ln.strip().strip('"“”').strip()
                 for ln in _THINK.sub("", raw or "").splitlines()]
        line = next((ln for ln in lines if ln and not ln.startswith("```")), "")
        return line[:OPENER_MAX_CHARS] or None


# ---------------- small talk that teaches (one tip a reply) ----------------

@dataclass(frozen=True)
class Lesson:
    """One thing a small-talk reply teaches. `text` is the tip itself (also
    the reply when no model phrases it); `must` is the part a phrased reply
    has to keep verbatim — the command or example the user will copy. A
    `when` lesson is a feature this user has not met yet; the rest are the
    general pool. `{person}` is someone the user actually knows."""
    key: str
    text: str
    must: str
    when: object = None              # state -> bool; None = always eligible


SMALL_TALK_LESSONS = (
    Lesson("first_person", 'Tell me about someone you know, like "Arjun is my '
           'college friend, he works at Zoho" — I\'ll remember it for you.',
           "Arjun is my college friend", lambda st: not st["has_people"]),
    Lesson("touch", 'When you talk to someone, just tell me — "called {person} '
           'today" — and I\'ll keep track of when you last spoke.',
           "called {person} today",
           lambda st: st["has_people"] and not st["has_touch"]),
    Lesson("rhythm", 'Want a nudge to stay in touch? Send "/every {person} 1m" '
           'and I\'ll remind you when a month goes by.', "/every {person} 1m",
           lambda st: st["has_people"] and not st["has_rhythm"]),
    Lesson("review", 'I have {questions} about who you meant '
           '— tap the "Which …?" buttons, or open Review in the app.', "Review",
           lambda st: st["open_questions"] > 0),
    Lesson("ask", 'Ask me anything you told me, like "what do I know about '
           '{person}?"', "what do I know about {person}"),
    Lesson("brief", 'Before you meet someone, send "/brief {person}" for the '
           'three things worth remembering.', "/brief {person}"),
    Lesson("remind", 'I do reminders too: "remind me to call {person} tomorrow '
           'at 6pm".', "remind me to call {person}"),
    Lesson("correct", 'Got something wrong? Just say "actually, {person} moved '
           'to Kochi" and I\'ll fix it.', "actually"),
    Lesson("import", "Send me a contacts file (.vcf or .csv) or a calendar "
           "(.ics) and I'll bring those people in.", ".vcf"),
    Lesson("me", 'Curious what I know about you? Send "/me".', "/me"),
    Lesson("tag", 'Group people into circles: "/tag {person}, Meera = college", '
           'then "/every college 2m" keeps the whole group in touch.', "/tag"),
)
SMALL_TALK_EXAMPLE_PERSON = "Arjun"    # before the user has told me about anyone


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}" + ("" if n == 1 else "s")


def pick_lesson(state: dict, rng=random) -> tuple[Lesson, str, str]:
    """(lesson, tip, must) for one small-talk reply — deterministic in WHAT
    may be taught, random in which: a feature the user has not met yet comes
    first (onboarding), else any lesson of the pool. Pure: the state was read
    under the lock, this runs anywhere."""
    gaps = [ls for ls in SMALL_TALK_LESSONS if ls.when and ls.when(state)]
    pool = gaps or [ls for ls in SMALL_TALK_LESSONS if ls.when is None]
    lesson = rng.choice(pool)
    fill = {"person": state.get("person") or SMALL_TALK_EXAMPLE_PERSON,
            "questions": _count(state.get("open_questions", 0), "quick question")}
    return lesson, lesson.text.format(**fill), lesson.must.format(**fill)


SMALL_TALK_PROMPT = """You are relationOs, the user's relationship notebook in a Telegram chat: they tell you about the people in their life, and you remember, remind and answer. They just sent small talk: "{text}"
{who}Reply in their language and tone, in at most two short friendly sentences, then teach this one tip in your own words, keeping every quoted command or example exactly as written: {tip}
Say nothing else about them or their people: you were told only this. No markdown, no lists."""
SMALL_TALK_MAX_TOKENS = 160
SMALL_TALK_MAX_CHARS = 500


class SmallTalk:
    """Phrases a friendly reply to small talk that teaches one relationOs
    feature. Who/what is deterministic (`pick_lesson` over
    `Engine.small_talk_state`); the model only phrases, and code checks that
    the phrasing kept the lesson's command or example (`must`) — a reply that
    lost it gets the tip appended verbatim, so a lesson is never dropped.

    Cost: one completion (~250 tokens in, ≤SMALL_TALK_MAX_TOKENS out) per
    small-talk message; on unless `chat.small_talk` is false. Called by the
    server OUTSIDE the DB lock (invariant 16). Any provider error is None."""

    def __init__(self, client: LLMClient):
        self.client = client

    def __call__(self, text: str, state: dict, tip: str, must: str) -> str | None:
        who = f"Their name is {state['name']}. " if state.get("name") else ""
        prompt = SMALL_TALK_PROMPT.format(text=text[:300], who=who, tip=tip)
        try:
            raw = self.client.complete(prompt, max_tokens=SMALL_TALK_MAX_TOKENS,
                                       temperature=0.2)
        except Exception:                       # a nicety, never a failure
            return None
        reply = " ".join(ln.strip() for ln in _THINK.sub("", raw or "").splitlines()
                         if ln.strip() and not ln.strip().startswith("```"))
        reply = reply.strip('"“” ')[:SMALL_TALK_MAX_CHARS]
        if not reply:
            return None
        if must.casefold() not in reply.casefold():
            reply += "\n\n" + tip             # the lesson survives a sloppy phrasing
        return reply


# ---------------- the note-taker's profile summary (opt-in) ----------------

PROFILE_PROMPT = """You describe a person to themselves from what they told \
their relationship notebook. Write at most {n} short sentences in the second \
person ("You ..."). Use ONLY the numbered sources: never guess a trait, a \
feeling or anything they did not say. "A relation B" reads "A is B's \
relation" ("Dad parent you" = Dad is your parent). Each sentence lists the \
source ids it rests on.
Answer JSON only: {{"sentences": [{{"text": "...", "sources": ["S1"]}}]}}

Sources:
{sources}"""
PROFILE_MAX_SENTENCES = 4
PROFILE_MAX_TOKENS = 400
PROFILE_SENTENCE_CHARS = 240
PROFILE_MIN_SOURCES = 3          # fewer is not a profile, it is a fact list
PROFILE_REFRESH_DAYS = 7         # a moved profile is re-phrased at most weekly
_CATEGORY_WORDS = {"wrk": "work", "int": "interest", "fam": "family",
                   "hea": "health", "pre": "preference", "evt": "event"}


class ProfileWriter:
    """Phrases `Engine.profile` as a few grounded sentences about the
    note-taker, each citing the sources it rests on — the synthesis grounding
    rule with the citations checked by code: a sentence naming no source the
    prompt listed is dropped, never shown. The model phrases; what is known
    stays the computed profile.

    `sources(profile)` is pure (the server reads the profile under the lock,
    digests and phrases outside it, invariant 16); a summary is re-phrased
    only when the digest moved and PROFILE_REFRESH_DAYS have passed (`due`),
    so its cost is at most one completion (~400 tokens) a user a week, and
    none while nothing changes. The slipping list is NOT a source: it moves
    every day and a summary is no place for a nag. Any provider error or
    unusable answer is None — the card shows the computed profile anyway."""

    def __init__(self, client: LLMClient):
        self.client = client

    @staticmethod
    def sources(profile: dict) -> list[tuple[str, str]]:
        """[(key, line)] — what the summary may rest on: each self fact
        (`fact:<id>`), each relationship (`edge:<entity>:<relation>`), and the
        contact pattern (`touches`)."""
        out = [(f"fact:{f['fact_id']}",
                f"{_CATEGORY_WORDS.get(f['category'], f['category'])}: {f['text']}")
               for f in profile["about"]]
        for e in profile["relationships"]:
            rel = e["relation"].replace("_", " ")
            out.append((f"edge:{e['entity_id']}:{e['relation']}",
                        f"you {rel} {e['name']}" if e["direction"] == "out"
                        else f"{e['name']} {rel} you"))
        pat = profile["pattern"]
        if pat["people"]:
            mix = ", ".join(f"{n} {c}" for c, n in pat["channels"].items())
            most = ", ".join(f"{t['name']} ({t['days']} days)" for t in pat["top"])
            out.append(("touches", f"in the last {pat['days']} days you were in "
                        f"touch with {pat['people']} people ({mix}); most "
                        f"often {most}"))
        return out

    @staticmethod
    def digest(sources: list[tuple[str, str]]) -> str:
        return hashlib.sha256("\n".join(
            f"{k}\t{line}" for k, line in sources).encode()).hexdigest()

    @staticmethod
    def due(stored: dict | None, digest: str, now_ts: float) -> bool:
        """Re-phrase? Never phrased yet, or the profile moved and the last
        phrasing is at least PROFILE_REFRESH_DAYS old."""
        if stored is None:
            return True
        return (stored["input_hash"] != digest and
                now_ts - stored["created_at"] >= PROFILE_REFRESH_DAYS * 86400)

    @staticmethod
    def prompt(sources: list[tuple[str, str]]) -> str:
        return PROFILE_PROMPT.format(n=PROFILE_MAX_SENTENCES, sources="\n".join(
            f"S{i} {line}" for i, (_, line) in enumerate(sources, 1)))

    def __call__(self, sources: list[tuple[str, str]]) -> list[dict] | None:
        """[{text, sources: [key, …]}] — only sentences citing at least one
        listed source, at most PROFILE_MAX_SENTENCES — or None."""
        if len(sources) < PROFILE_MIN_SOURCES:
            return None
        try:
            raw = self.client.complete(self.prompt(sources),
                                       max_tokens=PROFILE_MAX_TOKENS,
                                       temperature=0.2, json_mode=True)
            data = json.loads(clean_json(raw or ""))
        except Exception:                       # a nicety, never a failure
            return None
        keys = {f"S{i}": k for i, (k, _) in enumerate(sources, 1)}
        out = []
        items = data.get("sentences") if isinstance(data, dict) else None
        for s in items if isinstance(items, list) else ():
            if not isinstance(s, dict) or not isinstance(s.get("text"), str):
                continue
            text = " ".join(s["text"].split())[:PROFILE_SENTENCE_CHARS]
            cited = s.get("sources")
            cited = [keys[c] for c in cited if isinstance(c, str) and c in keys] \
                if isinstance(cited, list) else []
            if text and cited:
                out.append({"text": text, "sources": list(dict.fromkeys(cited))})
        return out[:PROFILE_MAX_SENTENCES] or None
