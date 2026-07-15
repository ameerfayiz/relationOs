"""Correction: retract what was wrong, assert what is right (§ supersession).

  "sorry I meant Voicestack, not Voicetech"
    -> assert the new truth (normal ingest)
    -> find what it contradicts   (same entity + category, topically close)
    -> supersede: old fact status='stale', new fact.supersedes_fact_id=old
    -> conflicting functional edges (works_at, spouse, ...) retracted

Nothing is ever deleted or rewritten (invariant 1): a correction is a status
flip plus a link. "Why did it once think this?" stays answerable forever.

Target selection mirrors ER's gray zone (invariant 3): a confident match is
superseded automatically, an uncertain one is returned for the user to confirm.
Never silently retract — deleting the wrong memory is worse than keeping both.

Two implementations behind one contract (invariant 6): RuleCorrector
(deterministic cosine + structural conflict, offline, used by tests) and
LLMCorrector (grounds target selection in the slice, falls back to rules).
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field

from . import embed
from .extract import Extraction, is_self_mention, normalize_relation

# A relation with ONE current target: a new value replaces the old one.
# Multi-valued relations (friend, knows, attended, member_of) never auto-retract
# — knowing two people is not a contradiction.
FUNCTIONAL_RELATIONS = {"works_at", "spouse", "located_in", "leads"}

# Topical closeness between the new claim and a stored one, calibrated against
# the hashing embedder (embed.py), which is LEXICAL, not semantic:
#   "works at Voicetech" vs "works at Voicestack" -> 0.50   (same claim, new value)
#   "works at Infosys"   vs "is a great manager"  -> 0.00   (unrelated)
# The separation is clean, so:
#   >= T_RETRACT: the same claim restated -> supersede automatically.
#   >= T_ASK:     related but not clearly the same -> ask the user.
#
# The limit of the lexical approach: "works at Infosys" vs "moved to Zoho"
# scores 0.00 — no shared tokens, so RuleCorrector cannot see that contradiction
# from text alone. Two things cover it: FUNCTIONAL_RELATIONS retraction is
# structural (works_at conflicts are caught regardless of wording), and
# LLMCorrector reads the slice and selects targets semantically.
T_RETRACT, T_ASK = 0.45, 0.25


@dataclass
class PendingRetraction:
    """An uncertain target: the user decides. Mirrors ER's confirm chip."""
    fact_id: int
    text: str
    score: float
    new_fact_id: int


@dataclass
class CorrectionResult:
    retracted_facts: list[int] = field(default_factory=list)
    retracted_edges: list[tuple[int, str, int]] = field(default_factory=list)
    new_facts: list[int] = field(default_factory=list)
    pending: list[PendingRetraction] = field(default_factory=list)
    note_id: int | None = None


class RuleCorrector:
    """Deterministic supersession. No network — safe for tests and provider=rule."""

    def __init__(self, eng):
        self.eng = eng

    # ---- contract ----
    def apply(self, text: str) -> CorrectionResult:
        con = self.eng.con
        before = self._active_fact_ids()

        # 1. Assert the new truth first: a correction still says something true.
        self.eng.ingest(text, auto_confirm=True)
        note_id = con.execute(
            "SELECT MAX(id) FROM note WHERE tenant_id=?",
            (self.eng.tenant_id,)).fetchone()[0]
        new_rows = con.execute(
            "SELECT * FROM fact WHERE tenant_id=? AND source_note_id=?",
            (self.eng.tenant_id, note_id)).fetchall()

        res = CorrectionResult(note_id=note_id,
                               new_facts=[r["id"] for r in new_rows])

        # 2. Retract what the new truth contradicts.
        for new in new_rows:
            for old_id, score in self._conflicts(new, before):
                if score >= T_RETRACT:
                    self.eng.supersede_fact(old_id, new["id"])
                    res.retracted_facts.append(old_id)
                elif score >= T_ASK:
                    old = con.execute(
                        "SELECT text FROM fact WHERE id=? AND tenant_id=?",
                        (old_id, self.eng.tenant_id)).fetchone()
                    res.pending.append(PendingRetraction(
                        old_id, old["text"], round(score, 2), new["id"]))

        res.retracted_edges = self._retract_conflicting_edges(note_id)
        return res

    # ---- target selection ----
    def _active_fact_ids(self) -> set[int]:
        return {r["id"] for r in self.eng.con.execute(
            "SELECT id FROM fact WHERE tenant_id=? AND status='active'",
            (self.eng.tenant_id,))}

    def _conflicts(self, new_fact, before: set[int]) -> list[tuple[int, float]]:
        """Stored facts the new one restates: same entity, same category,
        topically close. Ranked; only pre-existing facts are candidates."""
        nv = embed.from_blob(self.eng.con.execute(
            "SELECT embedding FROM fact_vec WHERE fact_id=? AND tenant_id=?",
            (new_fact["id"], self.eng.tenant_id)).fetchone()["embedding"])
        out = []
        for r in self.eng.con.execute(
                "SELECT f.id, v.embedding FROM fact f JOIN fact_vec v ON v.fact_id=f.id "
                "WHERE f.tenant_id=? AND f.person_id=? AND f.category=? "
                "AND f.status='active' AND f.id!=?",
                (self.eng.tenant_id, new_fact["person_id"], new_fact["category"],
                 new_fact["id"])):
            if r["id"] not in before:            # never retract a sibling from
                continue                         # this same correction note
            score = embed.cosine(nv, embed.from_blob(r["embedding"]))
            if score >= T_ASK:
                out.append((r["id"], score))
        return sorted(out, key=lambda x: -x[1])

    def _retract_conflicting_edges(self, note_id: int) -> list[tuple[int, str, int]]:
        """A functional relation has one current target: asserting a new one
        retracts the old. 'me works_at Voicestack' kills 'me works_at Voicetech'."""
        con = self.eng.con
        tid = self.eng.tenant_id
        gone: list[tuple[int, str, int]] = []
        fresh = con.execute(
            "SELECT person_a, person_b, relation FROM edge "
            "WHERE tenant_id=? AND source_note_id=? AND status='active'",
            (tid, note_id)).fetchall()
        for e in fresh:
            if e["relation"] not in FUNCTIONAL_RELATIONS:
                continue
            for old in con.execute(
                    "SELECT person_a, person_b, relation FROM edge "
                    "WHERE tenant_id=? AND person_a=? AND relation=? AND person_b!=? "
                    "AND status='active'",
                    (tid, e["person_a"], e["relation"], e["person_b"])):
                if self.eng.retract_edge(old["person_a"], old["person_b"],
                                         old["relation"], note_id):
                    gone.append((old["person_a"], old["relation"], old["person_b"]))
        return gone


PROMPT = """The user is CORRECTING something you stored. Decide what to retract.

What you currently believe (F<id> lines are facts; E lines are relationships):
{context}

The user now says: "{text}"

Return the ids of stored facts that the correction makes WRONG — the ones it
replaces or contradicts. Do NOT list facts that are merely related but still
true. If nothing stored is contradicted, return an empty list.

Respond with ONLY this JSON, no markdown, no commentary:
{{"retract_fact_ids":[1,2]}}"""


class LLMCorrector:
    """Grounds target selection in the slice: the model picks fact ids from
    context rather than guessing. Falls back to the deterministic corrector on
    bad output — a correction must never take the pipeline down."""

    def __init__(self, eng, client, synthesizer):
        self.eng = eng
        self.client = client
        self.synth = synthesizer
        self.fallback = RuleCorrector(eng)

    def apply(self, text: str) -> CorrectionResult:
        from .llm import clean_json

        # Context BEFORE ingesting, so the model cannot retract the new truth.
        people = self.synth.detect_people(text)
        context = self.synth.context(text, people) if people else ""
        before = {r["id"] for r in self.eng.con.execute(
            "SELECT id FROM fact WHERE tenant_id=? AND status='active'",
            (self.eng.tenant_id,))}

        try:
            j = json.loads(clean_json(self.client.complete(
                PROMPT.format(context=context or "(nothing stored yet)", text=text),
                max_tokens=200)))
            ids = [int(i) for i in j.get("retract_fact_ids", [])]
        except Exception:                                          # noqa: BLE001
            return self.fallback.apply(text)

        # Assert the new truth.
        self.eng.ingest(text, auto_confirm=True)
        con = self.eng.con
        note_id = con.execute(
            "SELECT MAX(id) FROM note WHERE tenant_id=?",
            (self.eng.tenant_id,)).fetchone()[0]
        new_rows = con.execute(
            "SELECT id FROM fact WHERE tenant_id=? AND source_note_id=?",
            (self.eng.tenant_id, note_id)).fetchall()
        new_ids = [r["id"] for r in new_rows]
        res = CorrectionResult(note_id=note_id, new_facts=new_ids)

        # Only ids that existed and were active before this note: the model
        # cannot invent a target, retract its own new fact, or double-retract.
        for fid in dict.fromkeys(ids):
            if fid in before:
                self.eng.supersede_fact(fid, new_ids[0] if new_ids else None)
                res.retracted_facts.append(fid)

        res.retracted_edges = self.fallback._retract_conflicting_edges(note_id)
        return res
