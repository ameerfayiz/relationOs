"""Ingest, retrieval (§6) and briefing ranking (§7)."""
from __future__ import annotations

import math
import sqlite3
import time
from dataclasses import dataclass

from . import embed, er
from .db import now
from .extract import Extraction, normalize_event

RRF_K = 60
# Briefing weights (§7)
W_LOOP, W_REC, W_DATE, W_IMP = 3.0, 1.0, 2.0, 0.5
LAMBDA = math.log(2) / 45.0          # 45-day recency half-life
DATE_TAU_DAYS = 14.0


def _event_epoch(event_date) -> float | None:
    """event_date -> epoch seconds, or None if absent/unparseable.

    Ingest normalizes event_date, but rows written before that guard existed
    may hold junk, and facts are never rewritten. date_prox stays day-granular
    (event_time is display-only), so the pinned scoring constants are unchanged.
    """
    if not event_date:
        return None
    try:
        return time.mktime(time.strptime(event_date, "%Y-%m-%d"))
    except (ValueError, TypeError):
        return None


@dataclass
class PendingConfirm:
    mention: str
    person_id: int
    p: float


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

        for mention in ext.people:
            r = er.resolve(self.con, mention, transcript)
            if r.decision == "match" or (r.decision == "confirm" and auto_confirm):
                pid_of[mention] = r.person_id
                er.add_alias(self.con, r.person_id, mention)
            elif r.decision == "confirm":
                pending.append(PendingConfirm(mention, r.person_id, r.p))
                pid_of[mention] = er.create_person(self.con, mention)
            else:
                pid_of[mention] = er.create_person(self.con, mention)
            for a in ext.aliases.get(mention, []):
                er.add_alias(self.con, pid_of[mention], a)

        for f in ext.facts:
            pid = pid_of.get(f.person) or self._resolve_or_create(f.person, transcript)
            date, time_ = normalize_event(f.event_date, f.event_time)
            fid = self.con.execute(
                "INSERT INTO fact(person_id,text,category,event_date,event_time,"
                "is_loop,source_note_id,created_at) VALUES(?,?,?,?,?,?,?,?)",
                (pid, f.text, f.category, date, time_, int(f.is_loop),
                 note_id, ts)).lastrowid
            self.con.execute(
                "INSERT INTO fact_vec(fact_id, embedding) VALUES(?,?)",
                (fid, embed.to_blob(embed.embed(f.text))))

        for a, rel, b in ext.edges:
            pa = pid_of.get(a) or self._resolve_or_create(a, transcript)
            pb = pid_of.get(b) or self._resolve_or_create(b, transcript)
            self.con.execute(
                "INSERT OR IGNORE INTO edge(person_a, person_b, relation) VALUES(?,?,?)",
                (pa, pb, rel))

        self.con.commit()
        return pending

    def _resolve_or_create(self, mention: str, ctx: str) -> int:
        r = er.resolve(self.con, mention, ctx)
        if r.person_id is not None and r.decision in ("match", "confirm"):
            return r.person_id
        return er.create_person(self.con, mention)

    def merge_person(self, dup_id: int, target_id: int) -> None:
        """User confirmed a gray-zone match: fold dup into target. Facts,
        aliases and edges move; provenance untouched; dup row removed."""
        c = self.con
        c.execute("UPDATE fact SET person_id=? WHERE person_id=?", (target_id, dup_id))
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
        today = today or time.time()
        r = er.resolve(self.con, person, person)
        if r.person_id is None:
            return []
        imp = self.con.execute(
            "SELECT importance FROM person WHERE id=?", (r.person_id,)).fetchone()[0]
        out = []
        for f in self.con.execute(
                "SELECT f.*, p.canonical_name FROM fact f JOIN person p ON p.id=f.person_id "
                "WHERE f.person_id=? AND f.status='active'", (r.person_id,)):
            dt_days = max(0.0, (today - f["created_at"]) / 86400.0)
            score = W_LOOP * f["is_loop"] + W_REC * math.exp(-LAMBDA * dt_days) + W_IMP * imp
            ed = _event_epoch(f["event_date"])
            if ed is not None:
                score += W_DATE * math.exp(-abs(ed - today) / 86400.0 / DATE_TAU_DAYS)
            out.append((score, f))
        out.sort(key=lambda x: -x[0])
        return out[:top]
