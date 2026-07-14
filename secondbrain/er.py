"""Entity resolution (design doc §5): block, score, decide.

score signals:
  s_name : Jaro-Winkler(mention, best alias)
  s_phon : Metaphone key match (0/1)
  s_ctx  : cosine(note embedding, centroid of candidate's fact embeddings)

z = 3.0*s_name + 1.5*s_phon + 2.0*s_ctx - 3.5
P  = sigmoid(z)

P >= 0.90        -> MATCH (auto-merge)
0.55 <= P < 0.90 -> CONFIRM (ask user)
P < 0.55         -> NEW person

Every scoring pass is written to er_log for later weight calibration.
"""
from __future__ import annotations

import math
import sqlite3
from dataclasses import dataclass

import jellyfish

from . import embed
from .db import now

W_NAME, W_PHON, W_CTX, BIAS = 3.0, 1.5, 2.0, -3.5
T_MATCH, T_CONFIRM = 0.90, 0.55


def phonetic_key(name: str) -> str:
    first = name.strip().split()[0] if name.strip() else ""
    return jellyfish.metaphone(first) or first.upper()


@dataclass
class Resolution:
    decision: str            # match | confirm | new
    person_id: int | None
    p: float


def _candidates(con: sqlite3.Connection, mention: str, kind: str) -> list[int]:
    """Blocking: phonetic-key equality OR any-alias JW >= 0.80, within one kind.

    Kinds never cross-match (a person named Zoho is not the org Zoho), and the
    reserved self row is excluded by kind: extractors emit the 'user' token for
    the note-taker, never a mention that resolves here.
    """
    key = phonetic_key(mention)
    ids = {r["person_id"] for r in con.execute(
        "SELECT a.person_id FROM alias a JOIN person p ON p.id=a.person_id "
        "WHERE a.phonetic_key=? AND p.kind=?", (key, kind))}
    for r in con.execute(
            "SELECT a.person_id, a.name FROM alias a "
            "JOIN person p ON p.id=a.person_id WHERE p.kind=?", (kind,)):
        if jellyfish.jaro_winkler_similarity(mention.lower(), r["name"].lower()) >= 0.80:
            ids.add(r["person_id"])
    return list(ids)


def _ctx_score(con: sqlite3.Connection, person_id: int, note_vec: list[float]) -> float:
    rows = con.execute(                     # retracted facts must not shape identity
        "SELECT v.embedding FROM fact_vec v JOIN fact f ON f.id=v.fact_id "
        "WHERE f.person_id=? AND f.status='active' LIMIT 200", (person_id,)).fetchall()
    if not rows:
        return 0.0
    dim = len(note_vec)
    centroid = [0.0] * dim
    for r in rows:
        v = embed.from_blob(r["embedding"])
        for i in range(dim):
            centroid[i] += v[i]
    n = math.sqrt(sum(x * x for x in centroid)) or 1.0
    centroid = [x / n for x in centroid]
    return max(0.0, embed.cosine(note_vec, centroid))


def resolve(con: sqlite3.Connection, mention: str, note_text: str,
            kind: str = "person") -> Resolution:
    note_vec = embed.embed(note_text)
    best: tuple[float, int, float, float, float] | None = None  # (p, pid, sn, sp, sc)

    for pid in _candidates(con, mention, kind):
        s_name = max(
            jellyfish.jaro_winkler_similarity(mention.lower(), r["name"].lower())
            for r in con.execute("SELECT name FROM alias WHERE person_id=?", (pid,))
        )
        s_phon = 1.0 if any(
            r["phonetic_key"] == phonetic_key(mention)
            for r in con.execute("SELECT phonetic_key FROM alias WHERE person_id=?", (pid,))
        ) else 0.0
        s_ctx = _ctx_score(con, pid, note_vec)
        z = W_NAME * s_name + W_PHON * s_phon + W_CTX * s_ctx + BIAS
        p = 1.0 / (1.0 + math.exp(-z))
        con.execute(
            "INSERT INTO er_log(mention,candidate_person,s_name,s_phon,s_ctx,p,decision,created_at)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (mention, pid, s_name, s_phon, s_ctx, p, "?", now()))
        if best is None or p > best[0]:
            best = (p, pid, s_name, s_phon, s_ctx)

    if best is None or best[0] < T_CONFIRM:
        return Resolution("new", None, best[0] if best else 0.0)
    decision = "match" if best[0] >= T_MATCH else "confirm"
    con.execute("UPDATE er_log SET decision=? WHERE id=(SELECT MAX(id) FROM er_log)",
                (decision,))
    return Resolution(decision, best[1], best[0])


def create_person(con: sqlite3.Connection, name: str, kind: str = "person") -> int:
    cur = con.execute(
        "INSERT INTO person(canonical_name, kind, created_at) VALUES(?,?,?)",
        (name, kind, now()))
    pid = cur.lastrowid
    add_alias(con, pid, name)
    return pid


def add_alias(con: sqlite3.Connection, person_id: int, name: str) -> None:
    con.execute(
        "INSERT OR IGNORE INTO alias(person_id, name, phonetic_key) VALUES(?,?,?)",
        (person_id, name, phonetic_key(name)))
