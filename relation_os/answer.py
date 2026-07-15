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

import re
import time

import jellyfish

from .cli import event_suffix, render_path, shared_participants_suffix, slice_person_id
from .engine import Engine
from .extract import RELATIONS, mentions_self
from .llm import LLMClient

PROMPT = """You are relationOs: a private memory of facts they \
have saved about people they know.

Today's date: {date}

Facts (line format: F<id> P<person_id> <yymmdd saved> <category> <text> \
[@event-date] [!yearly = repeats every year, e.g. birthdays] [!loop = open \
follow-up]; categories: fam=family wrk=work hea=health int=interest \
pre=preference evt=event. A fact may end in "| shared with:P<id>(name)" \
to name other participants in the same claim/event; it belongs equally to \
those participants. k:org/place/event/group = the entity's kind when \
not a person. E lines are relationships, read left to right ("A parent B" = \
A is B's parent), with optional {{role=... since=... date=...}} attributes. \
PATH lines are connection chains (starting at "me" when from the user, or \
at a named person when answering how two people connect); use them as the \
authoritative route — phrase that chain, do not invent a different one. \
Also use them to explain who the user knows at an organization. C lines \
are contact details the user was given. G lines are the gift log — \
"given" means the user gave it, so never suggest re-gifting a given item):

{context}

Question: {question}

Rules:
- Ground every claim in the facts above; never invent details.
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
- Answer in 1-2 short sentences. Lead with the answer itself.
- Speak plainly, as a friend recalling something. The line format is internal
  scaffolding: never mention fact ids, person ids, categories, or when a fact
  was saved, and never say "the facts"/"the records"/"it is noted that".
- No preamble ("Based on..."), no restating the question, no markdown.
- If you don't know, say so in one sentence and stop. Do not pad, and do not
  explain what you do have unless it actually bears on the question.

Answer:"""

MAX_PEOPLE = 3          # cap context: at most 3 slices per question
GLOBAL_TOP_K = 8        # fallback context size when no person detected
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
        """(person_id, canonical_name) for people mentioned in the question.

        Ids, not names: names are not unique (duplicate people awaiting a merge
        share one), so slicing by name would re-resolve to one arbitrary
        fragment and silently drop the others.

        Word-level match against the alias table: exact (case-insensitive),
        JW >= 0.93, or JW >= 0.85 combined with a phonetic match
        ('arjoon' -> Arjun: JW 0.88 + Metaphone ARJN==ARJN)."""
        from .er import phonetic_key
        words = {w.strip("?,.!'\"").lower() for w in question.split() if len(w) > 2}
        hits: dict[int, str] = {}
        for r in self.eng.con.execute(
                "SELECT a.person_id, a.name, a.phonetic_key, p.canonical_name "
                "FROM alias a JOIN person p ON p.id = a.person_id "
                "WHERE a.tenant_id=? AND p.kind != 'self'",
                (self.eng.tenant_id,)):
            alias = r["name"].lower()
            def near(w: str) -> bool:
                jw = jellyfish.jaro_winkler_similarity(alias, w)
                return jw >= 0.93 or (jw >= 0.85
                                      and phonetic_key(w) == r["phonetic_key"])
            if alias in words or any(near(w) for w in words):
                hits[r["person_id"]] = r["canonical_name"]
        return list(hits.items())[:MAX_PEOPLE]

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
        note_ids = {
            r["source_note_id"]
            for r in self.eng.con.execute(
                f"SELECT source_note_id FROM fact "
                f"WHERE tenant_id=? AND (person_id IN ({ph}) OR EXISTS ("
                f"SELECT 1 FROM fact_participant fp WHERE fp.tenant_id=fact.tenant_id "
                f"AND fp.fact_id=fact.id AND fp.person_id IN ({ph}))) "
                f"AND status='active' AND source_note_id IS NOT NULL",
                (tid, *pids, *pids))
        }
        note_ids |= {
            r["source_note_id"]
            for r in self.eng.con.execute(
                f"SELECT source_note_id FROM edge "
                f"WHERE tenant_id=? AND status='active' "
                f"AND source_note_id IS NOT NULL "
                f"AND (person_a IN ({ph}) OR person_b IN ({ph}))",
                (tid, *pids, *pids))
        }
        if not note_ids:
            return ""
        nh = ",".join("?" * len(note_ids))
        rows = self.eng.con.execute(
            f"SELECT DISTINCT f.id, f.category, f.text, f.event_date, "
            f"f.event_time, p.canonical_name FROM fact f "
            f"JOIN person p ON p.id = f.person_id "
            f"WHERE f.tenant_id=? AND f.status='active' "
            f"AND f.source_note_id IN ({nh}) "
            f"AND f.person_id NOT IN ({ph}) "
            f"LIMIT 10",
            (tid, *note_ids, *pids)).fetchall()
        lines = [f"F{r['id']} [{r['canonical_name']}] {r['category']} {r['text']}"
                 + event_suffix(r) + shared_participants_suffix(self.eng, r["id"])
                 for r in rows
                 if f"F{r['id']} " not in people_slices]
        return ("\n# recorded in the same note (same moment):\n"
                + "\n".join(lines)) if lines else ""

    def _graph_lines(self, pids: list[int], already: str) -> str:
        """Traversal context: edge neighborhood of every detected entity, plus
        connection chains from SELF to each — and, when ≥2 people are named,
        the chain *between* them. That is what answers 'how can Davis connect
        with Mathew': deterministic BFS, the LLM only phrases the PATH line."""
        lines: list[str] = []
        for e in self.eng.edges_within(
                pids, depth=NEIGHBORHOOD_DEPTH, cap=NEIGHBORHOOD_CAP):
            line = (f"E P{e['person_a']}({e['na']}) {e['relation']} "
                    f"P{e['person_b']}({e['nb']})")
            if line not in already and line not in lines:
                lines.append(line)
        for pid in pids:
            for path in self.eng.paths(self.eng.self_id, pid,
                                       max_depth=PATH_DEPTH):
                lines.append(render_path(self.eng.con, path))
        for i, a in enumerate(pids):
            for b in pids[i + 1:]:
                for path in self.eng.paths(a, b, max_depth=PATH_DEPTH):
                    lines.append(render_path(self.eng.con, path, start_id=a))
        return ("\n# graph neighborhood and connection chains:\n"
                + "\n".join(lines)) if lines else ""

    def context(self, question: str, people: list[tuple[int, str]]) -> str:
        if people:
            pids = [pid for pid, _ in people]
            slices = "\n\n".join(slice_person_id(self.eng, pid) for pid in pids)
            return (slices + self._graph_lines(pids, slices)
                    + self._same_moment(slices, pids))
        if mentions_self(question) and not _is_graph_question(question):
            # A first-person-only question should search the tenant's reserved
            # SELF node, not fall back to unrelated whole-graph retrieval.
            rows = self.eng.ask(question, top=GLOBAL_TOP_K,
                                person_id=self.eng.self_id)
            return "\n".join(
                f"F{r['id']} [{r['canonical_name']}] {r['category']} {r['text']}"
                + event_suffix(r)
                + (" !loop" if r["is_loop"] else "")
                for r in rows) or "(no matching facts)"
        rows = self.eng.ask(question, top=GLOBAL_TOP_K)
        lines = [
            f"F{r['id']} [{r['canonical_name']}] {r['category']} {r['text']}"
            + event_suffix(r)
            + (" !loop" if r["is_loop"] else "")
            for r in rows]
        pids = {r["person_id"] for r in rows}
        if pids:                          # relationships of retrieved people
            ph = ",".join("?" * len(pids))
            for e in self.eng.con.execute(
                    f"SELECT e.relation, pa.canonical_name na, pb.canonical_name nb "
                    f"FROM edge e JOIN person pa ON pa.id=e.person_a "
                    f"JOIN person pb ON pb.id=e.person_b "
                    f"WHERE e.tenant_id=? AND e.status='active' "
                    f"AND (e.person_a IN ({ph}) OR e.person_b IN ({ph}))",
                    (self.eng.tenant_id, *pids, *pids)):
                lines.append(f"E {e['na']} {e['relation']} {e['nb']}")
        return "\n".join(dict.fromkeys(lines)) or "(no matching facts)"

    # ---- the synthesis call ----
    def answer(self, question: str) -> dict:
        people = self.detect_people(question)
        ctx = self.context(question, people)
        prompt = PROMPT.format(date=time.strftime("%Y-%m-%d"),
                               context=ctx, question=question)
        return {"answer": self.client.complete(prompt, temperature=0.3),
                "people": [name for _, name in people],
                "context": ctx}
