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

import time

import jellyfish

from .cli import event_suffix, slice_person
from .engine import Engine
from .llm import LLMClient

PROMPT = """You are the user's second brain: a private memory of facts they \
have saved about people they know.

Today's date: {date}

Facts (line format: F<id> P<person_id> <yymmdd saved> <category> <text> \
[@event-date] [!loop = open follow-up]; categories: fam=family wrk=work \
hea=health int=interest pre=preference evt=event; E lines are relationships):

{context}

Question: {question}

Rules:
- Ground every claim in the facts above; never invent details.
- Reason across facts when useful (interests + upcoming events + family).
- If the facts are insufficient, say so briefly and answer with what's there.
- Be concise: 2-4 sentences, no preamble, no markdown.

Answer:"""

MAX_PEOPLE = 3          # cap context: at most 3 slices per question
GLOBAL_TOP_K = 8        # fallback context size when no person detected


class Synthesizer:
    def __init__(self, eng: Engine, client: LLMClient):
        self.eng = eng
        self.client = client

    # ---- person detection ----
    def detect_people(self, question: str) -> list[str]:
        """Canonical names of people mentioned in the question.
        Word-level match against the alias table: exact (case-insensitive),
        JW >= 0.93, or JW >= 0.85 combined with a phonetic match
        ('arjoon' -> Arjun: JW 0.88 + Metaphone ARJN==ARJN)."""
        from .er import phonetic_key
        words = {w.strip("?,.!'\"").lower() for w in question.split() if len(w) > 2}
        hits: dict[int, str] = {}
        for r in self.eng.con.execute(
                "SELECT a.person_id, a.name, a.phonetic_key, p.canonical_name "
                "FROM alias a JOIN person p ON p.id = a.person_id"):
            alias = r["name"].lower()
            def near(w: str) -> bool:
                jw = jellyfish.jaro_winkler_similarity(alias, w)
                return jw >= 0.93 or (jw >= 0.85
                                      and phonetic_key(w) == r["phonetic_key"])
            if alias in words or any(near(w) for w in words):
                hits[r["person_id"]] = r["canonical_name"]
        return list(hits.values())[:MAX_PEOPLE]

    # ---- context assembly ----
    def _same_moment(self, people_slices: str, pids: list[int]) -> str:
        """Facts recorded in the same notes as the sliced people's facts —
        reconstructs the full moment ('with Disha') via source_note_id."""
        if not pids:
            return ""
        ph = ",".join("?" * len(pids))
        rows = self.eng.con.execute(
            f"SELECT DISTINCT f2.id, f2.category, f2.text, f2.event_date, "
            f"f2.event_time, p.canonical_name FROM fact f1 "
            f"JOIN fact f2 ON f2.source_note_id = f1.source_note_id "
            f"AND f2.person_id NOT IN ({ph}) "
            f"JOIN person p ON p.id = f2.person_id "
            f"WHERE f1.person_id IN ({ph}) AND f2.status='active' "
            f"LIMIT 10", (*pids, *pids)).fetchall()
        lines = [f"F{r['id']} [{r['canonical_name']}] {r['category']} {r['text']}"
                 + event_suffix(r)
                 for r in rows
                 if f"F{r['id']} " not in people_slices]
        return ("\n# recorded in the same note (same moment):\n"
                + "\n".join(lines)) if lines else ""

    def context(self, question: str, people: list[str]) -> str:
        if people:
            slices = "\n\n".join(slice_person(self.eng, p) for p in people)
            pids = [r["id"] for r in self.eng.con.execute(
                "SELECT p.id FROM person p JOIN alias a ON a.person_id=p.id "
                "WHERE p.canonical_name IN (%s) GROUP BY p.id"
                % ",".join("?" * len(people)), people)]
            return slices + self._same_moment(slices, pids)
        rows = self.eng.ask(question, top=GLOBAL_TOP_K)
        lines = [
            f"F{r['id']} [{r['canonical_name']}] {r['category']} {r['text']}"
            + (" !loop" if r["is_loop"] else "")
            for r in rows]
        pids = {r["person_id"] for r in rows}
        if pids:                          # relationships of retrieved people
            ph = ",".join("?" * len(pids))
            for e in self.eng.con.execute(
                    f"SELECT e.relation, pa.canonical_name na, pb.canonical_name nb "
                    f"FROM edge e JOIN person pa ON pa.id=e.person_a "
                    f"JOIN person pb ON pb.id=e.person_b "
                    f"WHERE e.person_a IN ({ph}) OR e.person_b IN ({ph})",
                    (*pids, *pids)):
                lines.append(f"E {e['na']} {e['relation']} {e['nb']}")
        return "\n".join(dict.fromkeys(lines)) or "(no matching facts)"

    # ---- the synthesis call ----
    def answer(self, question: str) -> dict:
        people = self.detect_people(question)
        ctx = self.context(question, people)
        prompt = PROMPT.format(date=time.strftime("%Y-%m-%d"),
                               context=ctx, question=question)
        return {"answer": self.client.complete(prompt, temperature=0.3),
                "people": people,
                "context": ctx}
