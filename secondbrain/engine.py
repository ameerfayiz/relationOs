"""Ingest, retrieval (§6) and briefing ranking (§7)."""
from __future__ import annotations

import json
import math
import sqlite3
import time
from dataclasses import dataclass

from . import embed, er
from .db import SELF_ID, now
from .extract import (CHANNELS, KINDS, Extraction, clean_edge_attrs,
                      is_self_mention, normalize_event, normalize_relation)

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


class Engine:
    def __init__(self, con: sqlite3.Connection, extractor):
        self.con = con
        self.extractor = extractor

    # ---------------- ingest ----------------
    def ingest(self, transcript: str, auto_confirm: bool = True) -> list[PendingConfirm]:
        """Store note, extract, resolve people, persist facts/edges.

        Gray-zone resolutions: if auto_confirm, treat as match (demo mode);
        otherwise returned to caller to render a confirm chip.
        """
        ts = now()
        note_id = self.con.execute(
            "INSERT INTO note(raw_transcript, created_at) VALUES(?,?)",
            (transcript, ts)).lastrowid
        ext: Extraction = self.extractor.extract(transcript, ts)

        pending: list[PendingConfirm] = []
        pid_of: dict[str, int] = {}

        for ent in ext.entities:
            if is_self_mention(ent.mention):
                # Never create a node for the user (invariant 10); aliases stated
                # for "user" (e.g. own name) land on the reserved SELF row.
                for a in ext.aliases.get(ent.mention, []):
                    if a and not is_self_mention(a):
                        er.add_alias(self.con, SELF_ID, a)
                continue
            kind = ent.kind if ent.kind in KINDS else "person"
            r = er.resolve(self.con, ent.mention, transcript, kind)
            if r.decision == "match" or (r.decision == "confirm" and auto_confirm):
                pid_of[ent.mention] = r.person_id
                er.add_alias(self.con, r.person_id, ent.mention)
            elif r.decision == "confirm":
                dup = er.create_person(self.con, ent.mention, kind)
                pid_of[ent.mention] = dup
                pending.append(PendingConfirm(ent.mention, r.person_id, r.p, dup))
            else:
                pid_of[ent.mention] = er.create_person(self.con, ent.mention, kind)
            for a in ext.aliases.get(ent.mention, []):
                er.add_alias(self.con, pid_of[ent.mention], a)

        for f in ext.facts:
            # Facts about the note-taker attach to the ONE reserved SELF row —
            # never to a newly created "speaker"/"I" node (invariant 10). This is
            # what makes "my name is Ameer" storable, and therefore correctable.
            pid = (SELF_ID if is_self_mention(f.person)
                   else pid_of.get(f.person)
                   or self._resolve_or_create(f.person, transcript))
            date, time_ = normalize_event(f.event_date, f.event_time)
            recur = "yearly" if (f.recurrence == "yearly" and date) else None
            fid = self.con.execute(
                "INSERT INTO fact(person_id,text,category,event_date,event_time,"
                "recurrence,is_loop,supersedes_fact_id,source_note_id,created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?)",
                (pid, f.text, f.category, date, time_, recur, int(f.is_loop),
                 None, note_id, ts)).lastrowid
            self.con.execute(
                "INSERT INTO fact_vec(fact_id, embedding) VALUES(?,?)",
                (fid, embed.to_blob(embed.embed(f.text))))

        for e in ext.edges:
            pa = self._edge_endpoint(e.a, pid_of, transcript)
            pb = self._edge_endpoint(e.b, pid_of, transcript)
            if pa == pb:                       # self-loop: extraction noise
                continue
            attrs = clean_edge_attrs(e.attrs)
            self.con.execute(
                "INSERT OR IGNORE INTO edge(person_a, person_b, relation, attrs,"
                "source_note_id, created_at) VALUES(?,?,?,?,?,?)",
                (pa, pb, normalize_relation(e.relation),
                 json.dumps(attrs, sort_keys=True) if attrs else None,
                 note_id, ts))

        for c in ext.contacts:
            if is_self_mention(c.person) or not c.value.strip():
                continue
            pid = pid_of.get(c.person) or self._resolve_or_create(c.person, transcript)
            self.con.execute(
                "INSERT OR IGNORE INTO contact(person_id, channel, value,"
                "source_note_id, created_at) VALUES(?,?,?,?,?)",
                (pid, c.channel if c.channel in CHANNELS else "other",
                 c.value.strip(), note_id, ts))

        for g in ext.gifts:
            if is_self_mention(g.person) or not g.item.strip():
                continue
            pid = pid_of.get(g.person) or self._resolve_or_create(g.person, transcript)
            date, _ = normalize_event(g.event_date)
            self.con.execute(
                "INSERT INTO gift(person_id, item, direction, occasion, event_date,"
                "source_note_id, created_at) VALUES(?,?,?,?,?,?,?)",
                (pid, g.item.strip(),
                 g.direction if g.direction in ("given", "received") else "given",
                 g.occasion, date, note_id, ts))

        self.con.commit()
        return pending

    def _edge_endpoint(self, mention: str, pid_of: dict[str, int],
                       transcript: str) -> int:
        """Edge endpoint -> entity id. 'my'/'me'/'user' is the reserved SELF
        node — the one place self-reference is meaningful (invariant 10):
        'Rashid is my flatmate' becomes an edge SELF-flatmate-Rashid, which is
        what makes 'friend of a friend' chains traversable from you."""
        if is_self_mention(mention):
            return SELF_ID
        if mention in pid_of:
            return pid_of[mention]
        return self._resolve_or_create(mention, transcript)

    def _resolve_or_create(self, mention: str, ctx: str, kind: str = "person") -> int:
        r = er.resolve(self.con, mention, ctx, kind)
        if r.person_id is not None and r.decision in ("match", "confirm"):
            return r.person_id
        return er.create_person(self.con, mention, kind)

    # ---------------- correction (§ supersession) ----------------
    def supersede_fact(self, old_fact_id: int, new_fact_id: int | None = None) -> None:
        """Retract a fact: flip it to 'stale' and, if a replacement was stored,
        link the new fact to it. Append-only holds (invariant 1) — the wrong
        fact is never rewritten or deleted, it just stops being read. History
        is the product: "why did it once think this?" stays answerable.
        """
        self.con.execute("UPDATE fact SET status='stale' WHERE id=?", (old_fact_id,))
        if new_fact_id is not None:
            self.con.execute("UPDATE fact SET supersedes_fact_id=? WHERE id=?",
                             (old_fact_id, new_fact_id))
        self.con.commit()

    def retract_edge(self, person_a: int, person_b: int, relation: str,
                     note_id: int | None = None) -> bool:
        """Retract a wrong relationship. Same rule as facts: status flip, never
        DELETE — a retracted edge must stay auditable, and traversal simply
        stops seeing it."""
        cur = self.con.execute(
            "UPDATE edge SET status='stale', retracted_note_id=? "
            "WHERE person_a=? AND person_b=? AND relation=? AND status='active'",
            (note_id, person_a, person_b, relation))
        self.con.commit()
        return cur.rowcount > 0

    def active_facts(self, person_id: int) -> list[sqlite3.Row]:
        return self.con.execute(
            "SELECT * FROM fact WHERE person_id=? AND status='active' "
            "ORDER BY created_at DESC", (person_id,)).fetchall()

    # ---------------- graph traversal ----------------
    def _adjacency(self) -> dict[int, list[tuple[int, str, bool]]]:
        """id -> [(neighbor, relation, forward)]. Whole edge table, in memory:
        brute force is ms-fast at this scale (invariant 8), don't 'optimize'.
        Retracted edges are invisible to traversal."""
        adj: dict[int, list[tuple[int, str, bool]]] = {}
        for e in self.con.execute("SELECT person_a, person_b, relation FROM edge "
                                  "WHERE status='active'"):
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
            f"WHERE e.status='active' "
            f"AND e.person_a IN ({ph}) AND e.person_b IN ({ph}) LIMIT {int(cap)}",
            (*reach, *reach)).fetchall()

    def describe_entity(self, pid: int) -> dict:
        """Identify an entity well enough for a human to recognise it in a
        confirm chip: kind + the one fact that most distinguishes it.
        '/confirm 7 4' is unanswerable; 'the Zoho where Doshak works' is not."""
        p = self.con.execute(
            "SELECT id, canonical_name, kind FROM person WHERE id=?", (pid,)).fetchone()
        if p is None:
            return {"id": pid, "name": "?", "kind": "person", "hint": None}
        hint = None
        top = self.briefing_by_id(pid, top=1)
        if top:
            hint = top[0][1]["text"]
        else:                                   # no facts: describe by relationship
            e = self.con.execute(
                "SELECT e.relation, pa.canonical_name na, pb.canonical_name nb, "
                "e.person_a FROM edge e "
                "JOIN person pa ON pa.id=e.person_a JOIN person pb ON pb.id=e.person_b "
                "WHERE e.status='active' AND (e.person_a=? OR e.person_b=?) LIMIT 1",
                (pid, pid)).fetchone()
            if e:
                other = e["nb"] if e["person_a"] == pid else e["na"]
                hint = f"{e['relation'].replace('_', ' ')} {other}"
        return {"id": pid, "name": p["canonical_name"], "kind": p["kind"],
                "hint": hint}

    def merge_person(self, dup_id: int, target_id: int) -> None:
        """User confirmed a gray-zone match: fold dup into target. Facts,
        aliases and edges move; provenance untouched; dup row removed."""
        c = self.con
        c.execute("UPDATE fact SET person_id=? WHERE person_id=?", (target_id, dup_id))
        c.execute("UPDATE OR IGNORE contact SET person_id=? WHERE person_id=?",
                  (target_id, dup_id))
        c.execute("DELETE FROM contact WHERE person_id=?", (dup_id,))
        c.execute("UPDATE gift SET person_id=? WHERE person_id=?", (target_id, dup_id))
        c.execute("UPDATE media SET person_id=? WHERE person_id=?", (target_id, dup_id))
        c.execute("UPDATE OR IGNORE alias SET person_id=? WHERE person_id=?",
                  (target_id, dup_id))
        c.execute("DELETE FROM alias WHERE person_id=?", (dup_id,))
        c.execute("UPDATE OR IGNORE edge SET person_a=? WHERE person_a=?", (target_id, dup_id))
        c.execute("UPDATE OR IGNORE edge SET person_b=? WHERE person_b=?", (target_id, dup_id))
        c.execute("DELETE FROM edge WHERE person_a=? OR person_b=?", (dup_id, dup_id))
        c.execute("DELETE FROM person WHERE id=?", (dup_id,))
        c.commit()

    def attach_media(self, person_mention: str, local_path: str,
                     tg_file_id: str | None = None,
                     caption: str | None = None) -> tuple[int, int]:
        """Attach a photo to a person (resolve mention, create if new).
        Returns (media_id, person_id)."""
        pid = self._resolve_or_create(person_mention, caption or person_mention)
        mid = self.con.execute(
            "INSERT INTO media(person_id, local_path, tg_file_id, caption, created_at)"
            " VALUES(?,?,?,?,?)",
            (pid, local_path, tg_file_id, caption, now())).lastrowid
        self.con.commit()
        return mid, pid

    def get_media(self, person: str) -> list[sqlite3.Row]:
        r = er.resolve(self.con, person, person)
        if r.person_id is None:
            return []
        return self.con.execute(
            "SELECT m.*, p.canonical_name FROM media m JOIN person p ON p.id=m.person_id "
            "WHERE m.person_id=? ORDER BY m.created_at DESC", (r.person_id,)).fetchall()

    def resolve_loop(self, fact_id: int) -> None:
        self.con.execute("UPDATE fact SET status='resolved' WHERE id=?", (fact_id,))
        self.con.commit()

    # ---------------- retrieval (§6) ----------------
    def ask(self, query: str, person: str | None = None, top: int = 5) -> list[sqlite3.Row]:
        pid = None
        if person:
            r = er.resolve(self.con, person, query)
            pid = r.person_id
        pfilter = "AND f.person_id=?" if pid else ""
        pargs = (pid,) if pid else ()

        # Retriever 1: BM25 via FTS5
        fts_q = " OR ".join(t for t in query.lower().split() if t.isalnum()) or query
        lex = [r["id"] for r in self.con.execute(
            f"SELECT f.id FROM fact_fts ft JOIN fact f ON f.id=ft.rowid "
            f"WHERE fact_fts MATCH ? AND f.status='active' {pfilter} "
            f"ORDER BY bm25(fact_fts) LIMIT 20", (fts_q, *pargs))]

        # Retriever 2: brute-force cosine
        qv = embed.embed(query)
        scored = []
        for r in self.con.execute(
                f"SELECT f.id, v.embedding FROM fact_vec v JOIN fact f ON f.id=v.fact_id "
                f"WHERE f.status='active' {pfilter}", pargs):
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
            f"WHERE f.id IN ({ph})", ordered).fetchall()
        by_id = {r["id"]: r for r in rows}
        return [by_id[i] for i in ordered if i in by_id]

    # ---------------- briefing (§7) ----------------
    def briefing(self, person: str, top: int = 3,
                 today: float | None = None) -> list[tuple[float, sqlite3.Row]]:
        r = er.resolve(self.con, person, person)
        if r.person_id is None:
            return []
        return self.briefing_by_id(r.person_id, top, today)

    def briefing_by_id(self, person_id: int, top: int = 3,
                       today: float | None = None) -> list[tuple[float, sqlite3.Row]]:
        today = today or time.time()
        row = self.con.execute(
            "SELECT importance FROM person WHERE id=?", (person_id,)).fetchone()
        if row is None:
            return []
        imp = row[0]
        out = []
        for f in self.con.execute(
                "SELECT f.*, p.canonical_name FROM fact f JOIN person p ON p.id=f.person_id "
                "WHERE f.person_id=? AND f.status='active'", (person_id,)):
            dt_days = max(0.0, (today - f["created_at"]) / 86400.0)
            score = W_LOOP * f["is_loop"] + W_REC * math.exp(-LAMBDA * dt_days) + W_IMP * imp
            ed = _event_epoch(f["event_date"], f["recurrence"], today)
            if ed is not None:
                score += W_DATE * math.exp(-abs(ed - today) / 86400.0 / DATE_TAU_DAYS)
            out.append((score, f))
        out.sort(key=lambda x: -x[0])
        return out[:top]
