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
import re
from dataclasses import dataclass, field

from . import embed
from .db import now
from .engine import SEM_TOP_K
# FUNCTIONAL_RELATIONS moved to extract.py (the relation vocabulary's one home:
# ingest's conflict guard needs it too, and engine importing correct would be
# upside-down). Re-exported here so existing callers keep their import path.
from .extract import (FUNCTIONAL_RELATIONS, Extraction, is_self_mention,
                      normalize_relation)

# A relation with ONE current target: a new value replaces the old one.
# Multi-valued relations (friend, knows, attended, member_of, client_of,
# invested_in, advises, manages) never auto-retract — a person has many clients
# and many investments; only a single-target relation is a contradiction.
# reports_to is functional: one current line manager.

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

# ---- wrong-person (reattribution) phrasing ----
# "that was another Sahal" moves facts to a new namesake; "it was Shahal, not
# Sahal" moves them to a named person; "the other Sahal" to the existing
# namesake. Detection is deliberately loose (the guard is resolution-based
# fallthrough in phase_c, not regex precision): a name is 1-3 tokens, the
# first any case (people type lowercase in chat), continuations Capitalized
# (surname convention) so "another sahal from the gym" captures just "sahal".
# The continuation's [A-Z] sits in a (?-i:) group: the surrounding patterns
# are IGNORECASE for their trigger words, which would otherwise switch the
# capitalization convention off and swallow trailing prose into the name.
_NAME = r"[A-Za-z][\w.'-]*(?:\s+(?-i:[A-Z])[\w.'-]*){0,2}"
_REATTR_PATTERNS = (
    # order matters: "it wasn't Sahal, it was another Sahal" must read as
    # a namesake fork, not target="another Sahal".
    ("new", re.compile(
        rf"\b(?:another|a\s+different)\s+(?P<name>{_NAME})", re.I)),
    ("other", re.compile(
        rf"\bthe\s+other\s+(?P<name>{_NAME})", re.I)),
    ("target", re.compile(       # "that wasn't Sahal, it was Shahal"
        rf"\b(?:it|that)\s+wasn'?t\s+(?P<name>{_NAME})\s*[,;—-]*\s*"
        rf"(?:it\s+was|that\s+was|i\s+meant)\s+(?P<target>{_NAME})", re.I)),
    ("target", re.compile(       # "it was Shahal, not Sahal" / "I meant X, not Y"
        rf"\b(?:it\s+was|that\s+was|he\s+is|she\s+is|it\s+is|i\s+meant)\s+"
        rf"(?:actually\s+)?(?P<target>{_NAME})\s*,?\s+not\s+(?P<name>{_NAME})",
        re.I)),
)


def detect_reattribution(text: str) -> dict | None:
    """Tentative wrong-person reading of a correction, or None. Shared by the
    rule corrector (primary) and the LLM corrector (fallback on bad output)."""
    for shape, pat in _REATTR_PATTERNS:
        m = pat.search(text)
        if not m:
            continue
        clean = lambda s: s.strip(" .,!?") if s else None      # noqa: E731
        return {"wrong_name": clean(m.group("name")),
                "target_name": clean(m.groupdict().get("target")),
                "other": shape == "other"}
    return None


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
    # "that was a different Sahal": facts MOVED, none died — engine.split_fact's
    # summary dict (+ from_entity_id). hint = why nothing happened, when the
    # reattribution was understood but could not be applied safely.
    reattributed: dict | None = None
    hint: str | None = None


@dataclass
class CorrectionPlan:
    """Carries a correction across the released DB lock (Phase 1 lock hygiene):
    the pre-note snapshot marker, the note prepared OUTSIDE the lock
    (extraction + vectors), and the model's chosen retraction targets. Phase C
    replays this under the lock, superseding only targets still valid then.

    `reattribute` is a TENTATIVE wrong-person reading of the correction
    ({wrong_name, target_name, other}): phase_c tries it first and falls
    through to normal supersession when the name doesn't resolve to a person
    holding facts — so a phrase like "she got another award" can never be
    hijacked into moving anyone's facts. `prepared` is therefore always set."""
    # The highest fact id when the correction was read (phase_a). Fact ids only
    # grow and a retired fact never becomes active again, so "id <= before AND
    # active now" is exactly "held before this note, and still holds" — the
    # set of every active fact id it replaces was a tenant-sized read per
    # correction.
    before: int
    prepared: object                                  # engine.PreparedNote
    retract_ids: list[int] = field(default_factory=list)
    use_llm: bool = False
    reattribute: dict | None = None


class RuleCorrector:
    """Deterministic supersession. No network — safe for tests and provider=rule."""

    def __init__(self, eng, t_retract: float = T_RETRACT, t_ask: float = T_ASK):
        self.eng = eng
        # Overridable per embedder space: the module defaults are calibrated to
        # the lexical hashing embedder; a semantic embedder needs re-tuned values
        # (config.correction_thresholds / relation_os.calibrate).
        self.t_retract = t_retract
        self.t_ask = t_ask

    # ---- contract ----
    def apply(self, text: str) -> CorrectionResult:
        """Single-shot convenience (tests, provider=rule). The server drives the
        three phases separately so its network work stays outside the lock; here
        RuleCorrector does no network, so running them back-to-back is safe."""
        return self.phase_c(text, self.phase_b(text, self.phase_a(text)))

    # ---- phased contract (Phase 1: lock guards SQLite only) ----
    def phase_a(self, text: str, prepared=None):
        """DB read (under lock): the snapshot marker before the new truth.
        `prepared` = the note prepared outside the lock, when the caller has
        it already (the server does); else phase_b prepares it."""
        return self._snapshot(), prepared

    def phase_b(self, text: str, ctx) -> CorrectionPlan:
        """Prepare the note. RuleCorrector is only ever paired with RuleExtractor
        (config.build_corrector), so this is offline — no network target-select.
        `prepared` is built even when reattribution is detected: the detection
        is tentative, and phase_c's fallthrough needs the note."""
        before, prepared = ctx
        return CorrectionPlan(before=before,
                              prepared=prepared or self.eng.prepare_note(text),
                              retract_ids=[], use_llm=False,
                              reattribute=detect_reattribution(text))

    def phase_c(self, text: str, plan: CorrectionPlan,
                request=None) -> CorrectionResult:
        """DB writes (under lock): assert the new truth, then retract conflicts.
        A wrong-person correction short-circuits — facts MOVE (split_fact),
        nothing is asserted; unresolvable readings fall through to the normal
        supersession path. `request` (engine.ClientRequest) is stamped on the
        correction's note, so a retry finds it instead of correcting twice."""
        if plan.reattribute is not None:
            moved = self._apply_reattribution(text, plan.reattribute, request)
            if moved is not None:
                return moved
        note_id, new_rows, res = self._ingest_new(plan, request)
        self._retract_by_conflict(plan, new_rows, res)
        res.retracted_edges = self._retract_conflicting_edges(note_id)
        return res

    # ---- wrong-person reattribution ----
    def _apply_reattribution(self, text: str, reatt: dict,
                             request=None) -> CorrectionResult | None:
        """Move the most recent note filed under `wrong_name` to the right
        person. Returns None to fall through: the reading was tentative, and
        only a person actually holding facts makes it real. Ingests NOTHING —
        "that was another Sahal" contains no facts, and an extractor would
        manufacture one out of it.

        Whose facts move: the same-named person with the most recent active
        fact — the conversational "that" is the last thing said about the
        name, and /split <fact_id> stays the surgical tool for older notes.
        """
        eng = self.eng
        wrong_key = (reatt.get("wrong_name") or "").strip()
        if not wrong_key or is_self_mention(wrong_key):
            return None
        holders = eng._exact_candidates(wrong_key, "person")
        recent = None
        for pid in holders:                      # the namesake spoken about last
            row = eng.con.execute(
                "SELECT id, created_at FROM fact WHERE tenant_id=? AND entity_id=? "
                "AND status='active' ORDER BY created_at DESC, id DESC LIMIT 1",
                (eng.tenant_id, pid)).fetchone()
            if row and (recent is None or row["created_at"] > recent[2]):
                recent = (pid, row["id"], row["created_at"])
        if recent is None:
            return None                          # nobody by that name holds facts
        wrong_id, fact_id, _ = recent

        target_id, new_name = None, None
        target_name = (reatt.get("target_name") or "").strip()
        if reatt.get("other"):
            if len(holders) == 2:
                target_id = next(p for p in holders if p != wrong_id)
            elif len(holders) > 2:
                return CorrectionResult(hint=(
                    f"I know {len(holders)} people called {wrong_key!r} — "
                    f"\"the other one\" doesn't pick one for me. "
                    f"Use /facts then /split <fact_id>."))
            # exactly one holder: the user distinguishes a second person the
            # graph doesn't hold yet — same meaning as "another": fork a
            # namesake (live finding: the model reads "another X, not the
            # photographer" as other=true, and a hint here loses the
            # correction entirely).
        elif target_name:
            if is_self_mention(target_name):
                return None                      # "it was me" is not a move
            if eng._reference_key(target_name) == eng._reference_key(wrong_key):
                pass                             # "Sahal, not Sahal" = a namesake
            else:
                ids = [p for p in eng._exact_candidates(target_name, "person")
                       if p != wrong_id]
                if len(ids) > 1:
                    return CorrectionResult(hint=(
                        f"more than one person is called {target_name!r} — "
                        f"use /facts then /split <fact_id>, and /merge into "
                        f"the right one."))
                if len(ids) == 1:
                    target_id = ids[0]
                else:
                    new_name = target_name       # named someone unknown: create
        # The correction utterance is provenance (invariant 2): "why did these
        # rows flip?" answers to this note.
        correction_note = eng._new_note(text, now(), request)
        moved = eng.split_fact(fact_id, target_id=target_id, new_name=new_name,
                               correction_note_id=correction_note)
        moved["from_entity_id"] = wrong_id
        # A namesake fork makes the name ambiguous on purpose (self-heal);
        # moving to a differently-named person creates no ambiguity — the bot
        # words its reply on this.
        moved["namesake"] = target_id is None and new_name is None
        return CorrectionResult(note_id=correction_note, reattributed=moved)

    # ---- shared commit helpers ----
    def _ingest_new(self, plan: CorrectionPlan, request=None):
        """Assert the new truth from the prepared note. Returns (note_id, new fact
        rows, seeded CorrectionResult). A correction still says something true."""
        con = self.eng.con
        note_id = self.eng._new_note(plan.prepared.transcript, plan.prepared.ts,
                                     request)
        self.eng.ingest(plan.prepared.transcript, auto_confirm=True,
                        note_id=note_id, prepared=plan.prepared)
        new_rows = con.execute(
            "SELECT * FROM fact WHERE tenant_id=? AND source_note_id=?",
            (self.eng.tenant_id, note_id)).fetchall()
        return note_id, new_rows, CorrectionResult(
            note_id=note_id, new_facts=[r["id"] for r in new_rows])

    def _retract_by_conflict(self, plan: CorrectionPlan, new_rows,
                             res: CorrectionResult) -> None:
        """Cosine-based supersession: _conflicts only returns facts that are still
        active and existed in the pre-note snapshot, so no stale-target guard is
        needed here."""
        con = self.eng.con
        for new in new_rows:
            for old_id, score in self._conflicts(new, plan.before):
                if score >= self.t_retract:
                    self.eng.supersede_fact(old_id, new["id"])
                    res.retracted_facts.append(old_id)
                elif score >= self.t_ask:
                    old = con.execute(
                        "SELECT text FROM fact WHERE id=? AND tenant_id=?",
                        (old_id, self.eng.tenant_id)).fetchone()
                    res.pending.append(PendingRetraction(
                        old_id, old["text"], round(score, 2), new["id"]))

    # ---- target selection ----
    def _snapshot(self) -> int:
        """`CorrectionPlan.before`: one read of the rowid's maximum."""
        return self.eng.con.execute(
            "SELECT COALESCE(MAX(id), 0) FROM fact").fetchone()[0]

    def _still_active(self, ids, before: int) -> set[int]:
        """Of `ids`, those of this tenant that existed by `before` and are
        active now — one indexed read for the whole list."""
        ids = [i for i in dict.fromkeys(ids) if i <= before]
        if not ids:
            return set()
        return {r["id"] for r in self.eng.con.execute(
            "SELECT id FROM fact WHERE tenant_id=? AND status='active' AND id IN "
            f"({','.join('?' * len(ids))})", (self.eng.tenant_id, *ids))}

    def _conflicts(self, new_fact, before: int) -> list[tuple[int, float]]:
        """Stored facts the new one restates: same entity, same category,
        topically close. Ranked; only pre-existing facts are candidates."""
        nv = embed.from_blob(self.eng.con.execute(
            "SELECT embedding FROM fact_vec WHERE fact_id=? AND tenant_id=?",
            (new_fact["id"], self.eng.tenant_id)).fetchone()["embedding"])
        out = []
        for r in self.eng.con.execute(
                "SELECT f.id, v.embedding FROM fact f JOIN fact_vec v ON v.fact_id=f.id "
                # id <= before: never retract a sibling from this same
                # correction note (or anything written since it was read)
                "WHERE f.tenant_id=? AND f.entity_id=? AND f.category=? "
                "AND f.status='active' AND f.id<=?",
                (self.eng.tenant_id, new_fact["entity_id"], new_fact["category"],
                 before)):
            score = embed.cosine(nv, embed.from_blob(r["embedding"]))
            if score >= self.t_ask:
                out.append((r["id"], score))
        return sorted(out, key=lambda x: -x[1])

    def _retract_conflicting_edges(self, note_id: int) -> list[tuple[int, str, int]]:
        """A functional relation has one current target: asserting a new one
        retracts the old. 'me works_at Voicestack' kills 'me works_at Voicetech'."""
        con = self.eng.con
        tid = self.eng.tenant_id
        gone: list[tuple[int, str, int]] = []
        fresh = con.execute(
            "SELECT entity_a, entity_b, relation FROM edge "
            "WHERE tenant_id=? AND source_note_id=? AND status='active'",
            (tid, note_id)).fetchall()
        for e in fresh:
            if e["relation"] not in FUNCTIONAL_RELATIONS:
                continue
            for old in con.execute(
                    "SELECT entity_a, entity_b, relation FROM edge "
                    "WHERE tenant_id=? AND entity_a=? AND relation=? AND entity_b!=? "
                    "AND status='active'",
                    (tid, e["entity_a"], e["relation"], e["entity_b"])).fetchall():
                if not self.eng._contradicts(old["relation"], old["entity_b"],
                                             e["entity_b"]):
                    continue           # the same place at another grain
                if self.eng.retract_edge(old["entity_a"], old["entity_b"],
                                         old["relation"], note_id):
                    gone.append((old["entity_a"], old["relation"], old["entity_b"]))
        return gone


PROMPT = """The user is CORRECTING something you stored. Decide what to retract.

What you currently believe (F<id> lines are facts; E lines are relationships):
{context}

The user now says: "{text}"

Return the ids of stored facts that the correction makes WRONG — the ones it
replaces or contradicts. Do NOT list facts that are merely related but still
true. If nothing stored is contradicted, return an empty list.

SPECIAL CASE — wrong person, not wrong fact: when the correction says a recent
statement was filed under the WRONG PERSON, the facts must MOVE, not die — set
wrong_person and leave retract_fact_ids EMPTY:
- "that was another Sahal" / "a different Sahal" (a same-name namesake):
  {{"name":"Sahal","moved_to":null,"other":false}}
- "it was Shahal, not Sahal" / "I meant Shahal" (a different, named person):
  {{"name":"Sahal","moved_to":"Shahal","other":false}}
- "no, the OTHER Sahal" (the existing namesake): {{"name":"Sahal","moved_to":null,"other":true}}
`name` = who the facts are wrongly filed under. Otherwise wrong_person is null.
A corrected fact VALUE ("she works at Zoho, not Infosys") is NOT wrong_person.

restated: when the user gives only the new value ("april actually, not
march", "no, Kochi"), the corrected claim as one complete sentence — the fact
it replaces, with the user's new value (e.g. "Priya is moving to Berlin in
April for a job at SAP"). null when the user's words state the claim in full,
or assert nothing new.

Respond with ONLY this JSON, no markdown, no commentary:
{{"retract_fact_ids":[1,2],"wrong_person":null,"restated":null}}"""


# The answer carries a restated sentence beside the ids (~30 tokens).
RESTATE_MAX_TOKENS = 300


def _asserts(ext: Extraction) -> bool:
    """Does an extraction say anything the graph would store?"""
    return bool(ext.facts or ext.edges or ext.gifts or ext.contacts
                or ext.aliases)


class LLMCorrector:
    """Grounds target selection in the slice: the model picks fact ids from
    context rather than guessing. Falls back to the deterministic corrector on
    bad output — a correction must never take the pipeline down."""

    def __init__(self, eng, client, synthesizer,
                 t_retract: float = T_RETRACT, t_ask: float = T_ASK):
        self.eng = eng
        self.client = client
        self.synth = synthesizer
        self.fallback = RuleCorrector(eng, t_retract=t_retract, t_ask=t_ask)

    def apply(self, text: str) -> CorrectionResult:
        """Single-shot convenience (tests). The server drives phase_a/b/c
        separately so the model call and extraction stay outside the DB lock."""
        return self.phase_c(text, self.phase_b(text, self.phase_a(text)))

    # ---- phased contract (Phase 1: LLM call + extraction outside the lock) ----
    def phase_a(self, text: str, prepared=None):
        """DB reads (under lock): slice context + the pre-note snapshot marker.
        Context is read BEFORE the new truth so the model cannot retract it.

        `prepared` (made outside the lock) carries the text's own vector, the
        query its content retrieval ranks by — so no embedding call is made
        under the lock. Without it, retrieval embeds here (offline default)."""
        people = self.synth.detect_people(text)
        context = ""
        if people:
            nearest = (None if prepared is None else
                       self.eng.vectors().nearest(prepared.note_vec, SEM_TOP_K))
            context = self.synth.context(text, people, nearest=nearest)
        return context, self.fallback._snapshot(), prepared

    def phase_b(self, text: str, ctx) -> CorrectionPlan:
        """Network (OUTSIDE lock): the target-selection LLM call AND extraction.
        On bad model output, mark use_llm=False so phase_c falls back to the
        deterministic cosine method on the already-prepared note — and to the
        deterministic reattribution patterns, so "that was another Sahal" still
        works when the model misbehaves."""
        from .llm import ProviderError, clean_json
        context, before, prepared = ctx
        prepared = prepared or self.eng.prepare_note(text)   # outside the lock
        reattribute = restated = None
        try:
            j = json.loads(clean_json(self.client.complete(
                PROMPT.format(context=context or "(nothing stored yet)", text=text),
                max_tokens=RESTATE_MAX_TOKENS, json_mode=True)))
            ids = [int(i) for i in j.get("retract_fact_ids", [])]
            wp = j.get("wrong_person")
            if isinstance(wp, dict) and wp.get("name"):
                reattribute = {
                    "wrong_name": str(wp["name"]),
                    "target_name": (str(wp["moved_to"])
                                    if wp.get("moved_to") else None),
                    "other": bool(wp.get("other"))}
            restated = j.get("restated")
            use_llm = True
        except ProviderError:
            # the provider gave no answer at all: the one boundary (503,
            # nothing written, retried with the same key) — never a guess
            raise
        except Exception:                                          # noqa: BLE001
            ids, use_llm = [], False
        if reattribute is None:
            # The deterministic net runs regardless: a model that answered the
            # retract question correctly but missed the wrong-person reading
            # must not turn "another Sahal" into a lost correction. Tentative
            # either way — phase_c falls through when it doesn't resolve.
            reattribute = detect_reattribution(text)
        if (reattribute is None and isinstance(restated, str)
                and restated.strip() and not _asserts(prepared.extraction)):
            # An elliptical correction ("april actually, not march") asserts
            # nothing on its own — its subject is the fact it corrects, which
            # only the graph holds — so the retraction used to land with
            # nothing in its place. The call that saw both restated it; the
            # one extractor reads that, outside the lock, and the note keeps
            # the user's words (provenance, vector, date licensing).
            prepared = self.eng.prepare_note(text, prepared.ts,
                                             extract_from=restated.strip())
        return CorrectionPlan(before=before, prepared=prepared,
                              retract_ids=ids, use_llm=use_llm,
                              reattribute=reattribute)

    def phase_c(self, text: str, plan: CorrectionPlan,
                request=None) -> CorrectionResult:
        """DB writes (under lock): assert the new truth, then supersede the
        model's targets — but only ids that were active in the pre-note snapshot
        AND are still active now (guards the gap while the lock was released).
        `request` is stamped on the correction's note (see RuleCorrector)."""
        if plan.reattribute is not None:
            moved = self.fallback._apply_reattribution(text, plan.reattribute,
                                                       request)
            if moved is not None:
                return moved
        note_id, new_rows, res = self.fallback._ingest_new(plan, request)
        if not plan.use_llm:
            self.fallback._retract_by_conflict(plan, new_rows, res)
        else:
            valid = self.fallback._still_active(plan.retract_ids, plan.before)
            new_first = new_rows[0]["id"] if new_rows else None
            for fid in dict.fromkeys(plan.retract_ids):
                if fid in valid:
                    self.eng.supersede_fact(fid, new_first)
                    res.retracted_facts.append(fid)
        res.retracted_edges = self.fallback._retract_conflicting_edges(note_id)
        return res
