"""Ingest, retrieval (§6) and briefing ranking (§7)."""
from __future__ import annotations

import json
import math
import re
import sqlite3
import time
from dataclasses import dataclass

from . import embed, er
from .db import now, tenant_self_id
from .extract import (CHANNELS, KINDS, Extraction, clean_edge_attrs,
                      is_self_mention, normalize_event, normalize_relation,
                      role_relation, role_walk)

RRF_K = 60
# Briefing weights (§7)
W_LOOP, W_REC, W_DATE, W_IMP = 3.0, 1.0, 2.0, 0.5
LAMBDA = math.log(2) / 45.0          # 45-day recency half-life
DATE_TAU_DAYS = 14.0


def _event_epoch(event_date, recurrence: str | None = None,
                 today: float | None = None) -> float | None:
    """event_date -> epoch seconds of the SCORING occurrence, or None.

    recurrence='yearly': return the occurrence nearest to `today` (this year's
    or the adjacent year's, whichever is closer) — otherwise a birthday stored
    14 months ago scores as ancient history and the ranker stops surfacing it,
    which defeats the flagship briefing move. One-shot dates return as stored.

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
    if recurrence != "yearly" or today is None:
        return time.mktime(t)
    ty = time.localtime(today).tm_year
    candidates = []
    for year in (ty - 1, ty, ty + 1):
        for day in (t.tm_mday, t.tm_mday - 1):  # Feb 29 -> Feb 28 off leap years
            try:
                candidates.append(time.mktime(time.strptime(
                    f"{year:04d}-{t.tm_mon:02d}-{day:02d}", "%Y-%m-%d")))
                break
            except (ValueError, OverflowError):
                continue
    return min(candidates, key=lambda ed: abs(ed - today)) if candidates else None


@dataclass
class PendingConfirm:
    mention: str
    person_id: int          # the existing candidate to merge INTO (target)
    p: float
    dup_id: int             # the person just created for this mention (source)


@dataclass
class PendingReference:
    """A contextual mention that names several existing graph entities.

    Unlike PendingConfirm, no person has been created.  The raw note waits
    unchanged until the user selects one of these candidates.
    """
    id: int
    note_id: int
    reference: str
    candidate_ids: list[int]


class Engine:
    def __init__(self, con: sqlite3.Connection, extractor, tenant_id: int):
        self.con = con
        self.extractor = extractor
        self.tenant_id = tenant_id
        self.self_id = tenant_self_id(con, tenant_id)

    def _owns_person(self, pid: int) -> bool:
        return self.con.execute(
            "SELECT 1 FROM person WHERE id=? AND tenant_id=?",
            (pid, self.tenant_id)).fetchone() is not None

    def _owns_fact(self, fact_id: int) -> bool:
        return self.con.execute(
            "SELECT 1 FROM fact WHERE id=? AND tenant_id=?",
            (fact_id, self.tenant_id)).fetchone() is not None

    # ---------------- ingest ----------------
    def ingest(self, transcript: str, auto_confirm: bool = True,
               note_id: int | None = None, extraction: Extraction | None = None,
               bindings: dict[str, int] | None = None) -> list[PendingConfirm]:
        """Store note, extract, resolve people, persist facts/edges.

        Gray-zone resolutions: if auto_confirm, treat as match (demo mode);
        otherwise returned to caller to render a confirm chip.
        """
        ts = now()
        if note_id is None:
            note_id = self.con.execute(
                "INSERT INTO note(tenant_id, raw_transcript, created_at) VALUES(?,?,?)",
                (self.tenant_id, transcript, ts)).lastrowid
        ext = extraction or self.extractor.extract(transcript, ts)
        bindings = bindings or {}

        pending: list[PendingConfirm] = []
        pid_of: dict[str, int] = {}

        for ent in ext.entities:
            bound = bindings.get(self._reference_key(ent.mention))
            if bound is not None:
                pid_of[ent.mention] = bound
                continue
            if is_self_mention(ent.mention):
                # Never create a node for the user (invariant 10); aliases stated
                # for "user" (e.g. own name) land on the reserved SELF row.
                for a in ext.aliases.get(ent.mention, []):
                    if a and not is_self_mention(a):
                        er.add_alias(self.con, self.self_id, a, self.tenant_id)
                continue
            kind = ent.kind if ent.kind in KINDS else "person"
            r = er.resolve(self.con, ent.mention, transcript, kind, self.tenant_id)
            if r.decision == "match" or (r.decision == "confirm" and auto_confirm):
                pid_of[ent.mention] = r.person_id
                er.add_alias(self.con, r.person_id, ent.mention, self.tenant_id)
            elif r.decision == "confirm":
                dup = er.create_person(self.con, ent.mention, kind, self.tenant_id)
                pid_of[ent.mention] = dup
                pending.append(PendingConfirm(ent.mention, r.person_id, r.p, dup))
            else:
                pid_of[ent.mention] = er.create_person(self.con, ent.mention, kind, self.tenant_id)
            for a in ext.aliases.get(ent.mention, []):
                er.add_alias(self.con, pid_of[ent.mention], a, self.tenant_id)

        for f in ext.facts:
            # Facts about the note-taker attach to the ONE reserved SELF row —
            # never to a newly created "speaker"/"I" node (invariant 10). This is
            # what makes "my name is Ameer" storable, and therefore correctable.
            pid = (self.self_id if is_self_mention(f.person)
                   else bindings.get(self._reference_key(f.person))
                   or pid_of.get(f.person)
                   or self._resolve_or_create(f.person, transcript))
            date, time_ = normalize_event(f.event_date, f.event_time)
            recur = "yearly" if (f.recurrence == "yearly" and date) else None
            fid = self.con.execute(
                "INSERT INTO fact(tenant_id,person_id,text,category,event_date,event_time,"
                "recurrence,is_loop,supersedes_fact_id,source_note_id,created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (self.tenant_id, pid, f.text, f.category, date, time_, recur,
                 int(f.is_loop), None, note_id, ts)).lastrowid
            self.con.execute(
                "INSERT INTO fact_vec(fact_id, tenant_id, embedding) VALUES(?,?,?)",
                (fid, self.tenant_id, embed.to_blob(embed.embed(f.text))))
            # A fact has one compatibility primary subject plus zero or more
            # additional participants. The primary is recorded here too, so a
            # fresh database has one uniform participant representation without
            # rewriting old fact rows.
            self.con.execute(
                "INSERT INTO fact_participant(tenant_id,fact_id,person_id,role,"
                "source_note_id,created_at) VALUES(?,?,?,?,?,?)",
                (self.tenant_id, fid, pid, "subject", note_id, ts))
            participant_ids = {pid}
            for participant in f.participants:
                participant_id = self._fact_participant_endpoint(
                    participant.person, pid_of, transcript, bindings)
                if participant_id in participant_ids:
                    continue
                participant_ids.add(participant_id)
                self.con.execute(
                    "INSERT INTO fact_participant(tenant_id,fact_id,person_id,role,"
                    "source_note_id,created_at) VALUES(?,?,?,?,?,?)",
                    (self.tenant_id, fid, participant_id, participant.role,
                     note_id, ts))

        for e in ext.edges:
            pa = self._edge_endpoint(e.a, pid_of, transcript, bindings)
            pb = self._edge_endpoint(e.b, pid_of, transcript, bindings)
            if pa == pb:                       # self-loop: extraction noise
                continue
            attrs = clean_edge_attrs(e.attrs)
            self.con.execute(
                "INSERT OR IGNORE INTO edge(tenant_id, person_a, person_b, relation, attrs,"
                "source_note_id, created_at) VALUES(?,?,?,?,?,?,?)",
                (self.tenant_id, pa, pb, normalize_relation(e.relation),
                 json.dumps(attrs, sort_keys=True) if attrs else None,
                 note_id, ts))

        for c in ext.contacts:
            if is_self_mention(c.person) or not c.value.strip():
                continue
            pid = (bindings.get(self._reference_key(c.person))
                   or pid_of.get(c.person)
                   or self._resolve_or_create(c.person, transcript))
            self.con.execute(
                "INSERT OR IGNORE INTO contact(tenant_id, person_id, channel, value,"
                "source_note_id, created_at) VALUES(?,?,?,?,?,?)",
                (self.tenant_id, pid, c.channel if c.channel in CHANNELS else "other",
                 c.value.strip(), note_id, ts))

        for g in ext.gifts:
            if is_self_mention(g.person) or not g.item.strip():
                continue
            pid = (bindings.get(self._reference_key(g.person))
                   or pid_of.get(g.person)
                   or self._resolve_or_create(g.person, transcript))
            date, _ = normalize_event(g.event_date)
            self.con.execute(
                "INSERT INTO gift(tenant_id, person_id, item, direction, occasion, event_date,"
                "source_note_id, created_at) VALUES(?,?,?,?,?,?,?,?)",
                (self.tenant_id, pid, g.item.strip(),
                 g.direction if g.direction in ("given", "received") else "given",
                 g.occasion, date, note_id, ts))

        self.con.commit()
        return pending

    def _edge_endpoint(self, mention: str, pid_of: dict[str, int],
                       transcript: str, bindings: dict[str, int] | None = None) -> int:
        """Edge endpoint -> entity id. 'my'/'me'/'user' is the reserved SELF
        node — the one place self-reference is meaningful (invariant 10):
        'Rashid is my flatmate' becomes an edge SELF-flatmate-Rashid, which is
        what makes 'friend of a friend' chains traversable from you."""
        if is_self_mention(mention):
            return self.self_id
        if bindings and (pid := bindings.get(self._reference_key(mention))) is not None:
            return pid
        if mention in pid_of:
            return pid_of[mention]
        return self._resolve_or_create(mention, transcript)

    def _fact_participant_endpoint(self, mention: str, pid_of: dict[str, int],
                                   transcript: str,
                                   bindings: dict[str, int] | None = None) -> int:
        """Resolve a shared-fact participant using the same guards as edges."""
        return self._edge_endpoint(mention, pid_of, transcript, bindings)

    def _resolve_or_create(self, mention: str, ctx: str, kind: str = "person") -> int:
        r = er.resolve(self.con, mention, ctx, kind, self.tenant_id)
        if r.person_id is not None and r.decision in ("match", "confirm"):
            return r.person_id
        return er.create_person(self.con, mention, kind, self.tenant_id)

    # ---------------- reference disambiguation ----------------
    # Possessive mentions: "Disha's dad", "Zoho's employee", "Arjun's best friend".
    # Role words come from extract.ROLE_RELATION (entire RELATIONS vocabulary).
    _ROLE_REF = re.compile(
        r"^\s*(?P<base>.+?)['’]s\s+(?P<role>.+?)\s*$", re.I)

    @staticmethod
    def _reference_key(mention: str) -> str:
        return " ".join(mention.strip().casefold().split())

    def _exact_candidates(self, mention: str, kind: str = "person") -> list[int]:
        """Exact aliases are intentionally handled before ER scoring.

        A same-name collision has no safe score-based winner: the user must
        choose which canonical entity the utterance refers to.
        """
        return [r["id"] for r in self.con.execute(
            "SELECT DISTINCT p.id FROM person p JOIN alias a ON a.person_id=p.id "
            "WHERE p.tenant_id=? AND p.kind=? AND lower(a.name)=lower(?) ORDER BY p.id",
            (self.tenant_id, kind, mention.strip()))]

    def _walk_related(self, base_id: int, relation: str, walk: str) -> list[int]:
        """Active-edge candidates for a possessive role, directed correctly."""
        if walk == "parent_of_base":
            # X's dad/father: parents of X (also via inverted child edges)
            rows = self.con.execute(
                "SELECT person_a AS id FROM edge WHERE tenant_id=? AND person_b=? "
                "AND relation='parent' AND status='active' "
                "UNION SELECT person_b AS id FROM edge WHERE tenant_id=? AND person_a=? AND "
                "relation='child' AND status='active'",
                (self.tenant_id, base_id, self.tenant_id, base_id))
        elif walk == "child_of_base":
            # X's son/daughter: children of X
            rows = self.con.execute(
                "SELECT person_b AS id FROM edge WHERE tenant_id=? AND person_a=? "
                "AND relation='parent' AND status='active' "
                "UNION SELECT person_a AS id FROM edge WHERE tenant_id=? AND person_b=? AND "
                "relation='child' AND status='active'",
                (self.tenant_id, base_id, self.tenant_id, base_id))
        elif walk == "subject":
            # Org's employee / group's member: role-holder is person_a
            rows = self.con.execute(
                "SELECT person_a AS id FROM edge WHERE tenant_id=? AND person_b=? "
                "AND relation=? AND status='active'",
                (self.tenant_id, base_id, relation))
        elif walk == "object":
            # Person's workplace / school: role-holder is person_b
            rows = self.con.execute(
                "SELECT person_b AS id FROM edge WHERE tenant_id=? AND person_a=? "
                "AND relation=? AND status='active'",
                (self.tenant_id, base_id, relation))
        else:  # either — spouse, sibling, friend, flatmate, colleague, knows
            rows = self.con.execute(
                "SELECT CASE WHEN person_a=? THEN person_b ELSE person_a END AS id "
                "FROM edge WHERE tenant_id=? AND (person_a=? OR person_b=?) AND relation=? "
                "AND status='active'",
                (base_id, self.tenant_id, base_id, base_id, relation))
        return [r["id"] for r in rows]

    def _role_candidates(self, mention: str, bindings: dict[str, int]) -> list[int] | None:
        """Return graph candidates for "Disha's dad", or None if not a role ref."""
        m = self._ROLE_REF.match(mention)
        if not m:
            return None
        relation = role_relation(m.group("role"))
        if relation is None:
            return None
        base = m.group("base").strip()
        base_id = bindings.get(self._reference_key(base))
        if base_id is None:
            # Role phrases bind people/orgs/places — try each entity kind.
            ids = []
            for kind in ("person", "org", "place", "group", "event"):
                ids = self._exact_candidates(base, kind)
                if ids:
                    break
            if len(ids) != 1:
                return []                    # base is unresolved or ambiguous
            base_id = ids[0]
        walk = role_walk(m.group("role"), relation)
        return self._walk_related(base_id, relation, walk)

    def _extraction_references(self, ext: Extraction) -> list[tuple[str, str]]:
        refs: list[tuple[str, str]] = [(e.mention, e.kind) for e in ext.entities]
        refs += [(f.person, "person") for f in ext.facts]
        refs += [(p.person, "person") for f in ext.facts for p in f.participants]
        refs += [(e.a, "person") for e in ext.edges]
        refs += [(e.b, "person") for e in ext.edges]
        refs += [(c.person, "person") for c in ext.contacts]
        refs += [(g.person, "person") for g in ext.gifts]
        seen = set()
        return [(m, k) for m, k in refs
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

    def _analyze_references(self, transcript: str, bindings: dict[str, int],
                            ts: float) -> tuple[Extraction, str | None, list[int], dict[str, int]]:
        """Extract once, bind unique role references, return first ambiguity."""
        ext = self.extractor.extract(transcript, ts)
        bindings = dict(bindings)
        self._add_inferred_shared_participants(ext, bindings)
        for mention, kind in self._extraction_references(ext):
            key = self._reference_key(mention)
            if key in bindings or is_self_mention(mention):
                continue
            role_ids = self._role_candidates(mention, bindings)
            if role_ids is not None:
                if len(role_ids) == 1:
                    bindings[key] = role_ids[0]
                    continue
                if len(role_ids) > 1:
                    return ext, mention, role_ids, bindings
                continue
            candidates = self._exact_candidates(mention, kind if kind in KINDS else "person")
            if len(candidates) > 1:
                return ext, mention, candidates, bindings
        return ext, None, [], bindings

    def defer_or_ingest(self, transcript: str) -> dict:
        """Hold a note only when an existing-reference choice is required."""
        ts = now()
        ext, reference, candidates, bindings = self._analyze_references(transcript, {}, ts)
        if reference is None:
            # _analyze_references may have deterministically resolved a
            # possessive phrase such as "Disha's father". Preserve that
            # binding so ingest attaches the fact to Abdul rather than
            # creating a literal "Disha's father" person.
            pending = self.ingest(transcript, auto_confirm=False, extraction=ext,
                                  bindings=bindings)
            note_id = self.con.execute(
                "SELECT MAX(id) FROM note WHERE tenant_id=?",
                (self.tenant_id,)).fetchone()[0]
            return {"note_id": note_id, "pending_confirms": pending,
                    "pending_reference": None}
        note_id = self.con.execute(
            "INSERT INTO note(tenant_id, raw_transcript, created_at) VALUES(?,?,?)",
            (self.tenant_id, transcript, ts)).lastrowid
        rid = self.con.execute(
            "INSERT INTO pending_reference(tenant_id,note_id,reference,candidate_ids,"
            "bindings,created_at) VALUES(?,?,?,?,?,?)",
            (self.tenant_id, note_id, reference, json.dumps(candidates),
             json.dumps(bindings), ts)).lastrowid
        self.con.commit()
        return {"note_id": note_id, "pending_confirms": [],
                "pending_reference": PendingReference(rid, note_id, reference, candidates)}

    def select_reference(self, reference_id: int, candidate_id: int) -> dict:
        """Apply one user choice, then either ask the next one or ingest once."""
        row = self.con.execute(
            "SELECT * FROM pending_reference WHERE id=? AND tenant_id=? AND status='pending'",
            (reference_id, self.tenant_id)).fetchone()
        if row is None:
            raise ValueError("unknown or already resolved reference")
        candidates = json.loads(row["candidate_ids"])
        if candidate_id not in candidates:
            raise ValueError("candidate is not offered for this reference")
        if not self._owns_person(candidate_id):
            raise ValueError("candidate is not offered for this reference")
        bindings = json.loads(row["bindings"])
        bindings[self._reference_key(row["reference"])] = candidate_id
        self.con.execute(
            "UPDATE pending_reference SET status='resolved', bindings=? "
            "WHERE id=? AND tenant_id=?",
            (json.dumps(bindings), reference_id, self.tenant_id))
        note = self.con.execute(
            "SELECT raw_transcript FROM note WHERE id=? AND tenant_id=?",
            (row["note_id"], self.tenant_id)).fetchone()
        ts = now()
        ext, reference, next_candidates, bindings = self._analyze_references(
            note["raw_transcript"], bindings, ts)
        if reference is not None:
            rid = self.con.execute(
                "INSERT INTO pending_reference(tenant_id,note_id,reference,candidate_ids,"
                "bindings,created_at) VALUES(?,?,?,?,?,?)",
                (self.tenant_id, row["note_id"], reference, json.dumps(next_candidates),
                 json.dumps(bindings), ts)).lastrowid
            self.con.commit()
            return {"note_id": row["note_id"], "pending_confirms": [],
                    "pending_reference": PendingReference(
                        rid, row["note_id"], reference, next_candidates)}
        pending = self.ingest(note["raw_transcript"], auto_confirm=False,
                              note_id=row["note_id"], extraction=ext, bindings=bindings)
        self.con.execute(
            "UPDATE pending_reference SET status='completed' "
            "WHERE note_id=? AND tenant_id=?",
            (row["note_id"], self.tenant_id))
        self.con.commit()
        return {"note_id": row["note_id"], "pending_confirms": pending,
                "pending_reference": None}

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

    def retract_edge(self, person_a: int, person_b: int, relation: str,
                     note_id: int | None = None) -> bool:
        """Retract a wrong relationship. Same rule as facts: status flip, never
        DELETE — a retracted edge must stay auditable, and traversal simply
        stops seeing it."""
        cur = self.con.execute(
            "UPDATE edge SET status='stale', retracted_note_id=? "
            "WHERE tenant_id=? AND person_a=? AND person_b=? AND relation=? "
            "AND status='active'",
            (note_id, self.tenant_id, person_a, person_b, relation))
        self.con.commit()
        return cur.rowcount > 0

    def retract_edge_by_id(self, edge_id: int,
                           note_id: int | None = None) -> sqlite3.Row | None:
        """Manual retraction by edge rowid (shown in GET /graph). Same append-
        only flip as retract_edge — never DELETE."""
        row = self.con.execute(
            "SELECT rowid AS id, person_a, person_b, relation FROM edge "
            "WHERE rowid=? AND tenant_id=? AND status='active'",
            (edge_id, self.tenant_id)).fetchone()
        if row is None:
            return None
        self.retract_edge(row["person_a"], row["person_b"], row["relation"],
                          note_id=note_id)
        return row

    def active_facts(self, person_id: int) -> list[sqlite3.Row]:
        return self.con.execute(
            "SELECT f.* FROM fact f WHERE f.tenant_id=? AND f.status='active' "
            "AND (f.person_id=? OR EXISTS ("
            "SELECT 1 FROM fact_participant fp WHERE fp.tenant_id=f.tenant_id "
            "AND fp.fact_id=f.id AND fp.person_id=?)) ORDER BY f.created_at DESC",
            (self.tenant_id, person_id, person_id)).fetchall()

    # ---------------- graph traversal ----------------
    def _adjacency(self) -> dict[int, list[tuple[int, str, bool]]]:
        """id -> [(neighbor, relation, forward)]. Whole edge table, in memory:
        brute force is ms-fast at this scale (invariant 8), don't 'optimize'.
        Retracted edges are invisible to traversal."""
        adj: dict[int, list[tuple[int, str, bool]]] = {}
        for e in self.con.execute(
                "SELECT person_a, person_b, relation FROM edge "
                "WHERE tenant_id=? AND status='active'", (self.tenant_id,)):
            adj.setdefault(e["person_a"], []).append((e["person_b"], e["relation"], True))
            adj.setdefault(e["person_b"], []).append((e["person_a"], e["relation"], False))
        return adj

    def paths(self, a: int, b: int, max_depth: int = 4,
              limit: int = 3) -> list[list[tuple[str, bool, int]]]:
        """Shortest connection chains a -> b, as [(relation, forward, node), ...].

        BFS over the undirected edge view; `forward` preserves the stored
        direction so callers can render 'me -friend-> X' vs 'X <-parent- Y'.
        Returns up to `limit` paths, all of minimal length; [] if unreachable
        within max_depth. Deterministic — the LLM only phrases the result.
        """
        if a == b:
            return []
        adj = self._adjacency()
        found: list[list[tuple[str, bool, int]]] = []
        frontier: list[tuple[int, list[tuple[str, bool, int]]]] = [(a, [])]
        seen = {a}
        for _ in range(max_depth):
            nxt: list[tuple[int, list[tuple[str, bool, int]]]] = []
            level_seen: set[int] = set()
            for node, path in frontier:
                for nb, rel, fwd in adj.get(node, []):
                    if nb in seen:
                        continue
                    p2 = path + [(rel, fwd, nb)]
                    if nb == b:
                        found.append(p2)
                        if len(found) >= limit:
                            return found
                        continue
                    level_seen.add(nb)
                    nxt.append((nb, p2))
            if found:               # all shortest paths found at this depth
                return found
            seen |= level_seen
            frontier = nxt
        return found

    def edges_within(self, roots: list[int], depth: int = 2,
                     cap: int = 20) -> list[sqlite3.Row]:
        """Every edge reachable within `depth` hops of any root — the
        neighborhood that answers 'whom do I know from <org>' (person->org is
        hop 1, that person's family/friends are hop 2)."""
        adj = self._adjacency()
        reach = set(roots)
        frontier = set(roots)
        for _ in range(depth):
            frontier = {nb for n in frontier for nb, _, _ in adj.get(n, [])} - reach
            reach |= frontier
        if not reach:
            return []
        ph = ",".join("?" * len(reach))
        return self.con.execute(
            f"SELECT e.*, pa.canonical_name na, pa.kind ka, "
            f"pb.canonical_name nb, pb.kind kb FROM edge e "
            f"JOIN person pa ON pa.id=e.person_a JOIN person pb ON pb.id=e.person_b "
            f"WHERE e.tenant_id=? AND e.status='active' "
            f"AND e.person_a IN ({ph}) AND e.person_b IN ({ph}) LIMIT {int(cap)}",
            (self.tenant_id, *reach, *reach)).fetchall()

    def describe_entity(self, pid: int) -> dict:
        """Identify an entity well enough for a human to recognise it in a
        confirm chip: kind + the one fact that most distinguishes it.
        '/confirm 7 4' is unanswerable; 'the Zoho where Doshak works' is not."""
        p = self.con.execute(
            "SELECT id, canonical_name, kind FROM person WHERE id=? AND tenant_id=?",
            (pid, self.tenant_id)).fetchone()
        if p is None:
            return {"id": pid, "name": "?", "kind": "person", "hint": None}
        # Candidate choices should first explain the person's relation to the
        # note-taker — "your spouse" distinguishes duplicate names better than
        # an arbitrary old fact.
        self_edge = self.con.execute(
            "SELECT relation FROM edge WHERE tenant_id=? AND status='active' AND "
            "((person_a=? AND person_b=?) OR (person_a=? AND person_b=?)) "
            "LIMIT 1",
            (self.tenant_id, pid, self.self_id, self.self_id, pid)).fetchone()
        if self_edge:
            hint = f"your {self_edge['relation'].replace('_', ' ')}"
        else:
            hint = None
            top = self.briefing_by_id(pid, top=1)
            if top:
                hint = top[0][1]["text"]
        if hint is None:                        # no facts: describe by relationship
            e = self.con.execute(
                "SELECT e.relation, pa.canonical_name na, pb.canonical_name nb, "
                "e.person_a FROM edge e "
                "JOIN person pa ON pa.id=e.person_a JOIN person pb ON pb.id=e.person_b "
                "WHERE e.tenant_id=? AND e.status='active' "
                "AND (e.person_a=? OR e.person_b=?) LIMIT 1",
                (self.tenant_id, pid, pid)).fetchone()
            if e:
                other = e["nb"] if e["person_a"] == pid else e["na"]
                hint = f"{e['relation'].replace('_', ' ')} {other}"
        return {"id": pid, "name": p["canonical_name"], "kind": p["kind"],
                "hint": hint}

    def merge_person(self, dup_id: int, target_id: int) -> None:
        """User confirmed a gray-zone match: fold dup into target. Facts,
        aliases and edges move; provenance untouched; dup row removed."""
        if not (self._owns_person(dup_id) and self._owns_person(target_id)):
            raise ValueError("merge targets must belong to this tenant")
        if dup_id == self.self_id or target_id == self.self_id:
            raise ValueError("cannot merge SELF")
        c = self.con
        tid = self.tenant_id
        c.execute("UPDATE fact SET person_id=? WHERE person_id=? AND tenant_id=?",
                  (target_id, dup_id, tid))
        c.execute("UPDATE OR IGNORE fact_participant SET person_id=? "
                  "WHERE person_id=? AND tenant_id=?",
                  (target_id, dup_id, tid))
        c.execute("DELETE FROM fact_participant WHERE person_id=? AND tenant_id=?",
                  (dup_id, tid))
        c.execute("UPDATE OR IGNORE contact SET person_id=? WHERE person_id=? AND tenant_id=?",
                  (target_id, dup_id, tid))
        c.execute("DELETE FROM contact WHERE person_id=? AND tenant_id=?", (dup_id, tid))
        c.execute("UPDATE gift SET person_id=? WHERE person_id=? AND tenant_id=?",
                  (target_id, dup_id, tid))
        c.execute("UPDATE media SET person_id=? WHERE person_id=? AND tenant_id=?",
                  (target_id, dup_id, tid))
        c.execute("UPDATE OR IGNORE alias SET person_id=? WHERE person_id=? AND tenant_id=?",
                  (target_id, dup_id, tid))
        c.execute("DELETE FROM alias WHERE person_id=? AND tenant_id=?", (dup_id, tid))
        c.execute("UPDATE OR IGNORE edge SET person_a=? WHERE person_a=? AND tenant_id=?",
                  (target_id, dup_id, tid))
        c.execute("UPDATE OR IGNORE edge SET person_b=? WHERE person_b=? AND tenant_id=?",
                  (target_id, dup_id, tid))
        c.execute("DELETE FROM edge WHERE tenant_id=? AND (person_a=? OR person_b=?)",
                  (tid, dup_id, dup_id))
        c.execute("DELETE FROM person WHERE id=? AND tenant_id=?", (dup_id, tid))
        c.commit()

    def attach_media(self, person_mention: str, local_path: str,
                     tg_file_id: str | None = None,
                     caption: str | None = None) -> tuple[int, int]:
        """Attach a photo to a person (resolve mention, create if new).
        Returns (media_id, person_id)."""
        # Media follows the same reserved-SELF invariant as facts and edges:
        # "me"/"my"/"myself"/"user" must never create a second user entity.
        pid = (self.self_id if is_self_mention(person_mention)
               else self._resolve_or_create(person_mention,
                                            caption or person_mention))
        mid = self.con.execute(
            "INSERT INTO media(tenant_id, person_id, local_path, tg_file_id, caption, created_at)"
            " VALUES(?,?,?,?,?,?)",
            (self.tenant_id, pid, local_path, tg_file_id, caption, now())).lastrowid
        self.con.commit()
        return mid, pid

    def get_media(self, person: str) -> list[sqlite3.Row]:
        if is_self_mention(person):
            pid = self.self_id
        else:
            r = er.resolve(self.con, person, person, tenant_id=self.tenant_id)
            if r.person_id is None:
                return []
            pid = r.person_id
        return self.con.execute(
            "SELECT m.*, p.canonical_name FROM media m JOIN person p ON p.id=m.person_id "
            "WHERE m.tenant_id=? AND m.person_id=? ORDER BY m.created_at DESC",
            (self.tenant_id, pid)).fetchall()

    def resolve_loop(self, fact_id: int) -> None:
        self.con.execute(
            "UPDATE fact SET status='resolved' WHERE id=? AND tenant_id=?",
            (fact_id, self.tenant_id))
        self.con.commit()

    # ---------------- retrieval (§6) ----------------
    def ask(self, query: str, person: str | None = None, top: int = 5,
            *, person_id: int | None = None) -> list[sqlite3.Row]:
        """Retrieve facts, optionally scoped to an already-resolved entity id."""
        if person and person_id is not None:
            raise ValueError("pass either person or person_id, not both")
        pid = person_id
        if person:
            r = er.resolve(self.con, person, query, tenant_id=self.tenant_id)
            pid = r.person_id
        pfilter = (
            "AND (f.person_id=? OR EXISTS (SELECT 1 FROM fact_participant fp "
            "WHERE fp.tenant_id=f.tenant_id AND fp.fact_id=f.id AND fp.person_id=?))"
            if pid is not None else "")
        pargs = (self.tenant_id, *((pid, pid) if pid is not None else ()))

        # Retriever 1: BM25 via FTS5
        fts_q = " OR ".join(t for t in query.lower().split() if t.isalnum()) or query
        lex = [r["id"] for r in self.con.execute(
            f"SELECT f.id FROM fact_fts ft JOIN fact f ON f.id=ft.rowid "
            f"WHERE fact_fts MATCH ? AND f.tenant_id=? AND f.status='active' {pfilter} "
            f"ORDER BY bm25(fact_fts) LIMIT 20", (fts_q, *pargs))]

        # Retriever 2: brute-force cosine
        qv = embed.embed(query)
        scored = []
        for r in self.con.execute(
                f"SELECT f.id, v.embedding FROM fact_vec v JOIN fact f ON f.id=v.fact_id "
                f"WHERE f.tenant_id=? AND f.status='active' {pfilter}", pargs):
            scored.append((embed.cosine(qv, embed.from_blob(r["embedding"])), r["id"]))
        scored.sort(reverse=True)
        sem = [fid for _, fid in scored[:20]]

        # Reciprocal Rank Fusion
        rrf: dict[int, float] = {}
        for lst in (lex, sem):
            for rank, fid in enumerate(lst, 1):
                rrf[fid] = rrf.get(fid, 0.0) + 1.0 / (RRF_K + rank)
        ordered = sorted(rrf, key=rrf.get, reverse=True)[:top]
        if not ordered:
            return []
        ph = ",".join("?" * len(ordered))
        rows = self.con.execute(
            f"SELECT f.*, p.canonical_name FROM fact f JOIN person p ON p.id=f.person_id "
            f"WHERE f.tenant_id=? AND f.id IN ({ph})",
            (self.tenant_id, *ordered)).fetchall()
        by_id = {r["id"]: r for r in rows}
        return [by_id[i] for i in ordered if i in by_id]

    # ---------------- briefing (§7) ----------------
    def briefing(self, person: str, top: int = 3,
                 today: float | None = None) -> list[tuple[float, sqlite3.Row]]:
        r = er.resolve(self.con, person, person, tenant_id=self.tenant_id)
        if r.person_id is None:
            return []
        return self.briefing_by_id(r.person_id, top, today)

    def briefing_by_id(self, person_id: int, top: int = 3,
                       today: float | None = None) -> list[tuple[float, sqlite3.Row]]:
        today = today or time.time()
        row = self.con.execute(
            "SELECT importance FROM person WHERE id=? AND tenant_id=?",
            (person_id, self.tenant_id)).fetchone()
        if row is None:
            return []
        imp = row[0]
        out = []
        for f in self.con.execute(
                "SELECT f.*, p.canonical_name FROM fact f JOIN person p ON p.id=f.person_id "
                "WHERE f.tenant_id=? AND f.status='active' AND "
                "(f.person_id=? OR EXISTS (SELECT 1 FROM fact_participant fp "
                "WHERE fp.tenant_id=f.tenant_id AND fp.fact_id=f.id AND fp.person_id=?))",
                (self.tenant_id, person_id, person_id)):
            dt_days = max(0.0, (today - f["created_at"]) / 86400.0)
            score = W_LOOP * f["is_loop"] + W_REC * math.exp(-LAMBDA * dt_days) + W_IMP * imp
            ed = _event_epoch(f["event_date"], f["recurrence"], today)
            if ed is not None:
                score += W_DATE * math.exp(-abs(ed - today) / 86400.0 / DATE_TAU_DAYS)
            out.append((score, f))
        out.sort(key=lambda x: -x[0])
        return out[:top]
