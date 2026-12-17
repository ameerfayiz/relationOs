"""Embedding interface (invariant 6: interfaces over implementations).

Two implementations behind one `Embedder` contract:
  - HashEmbedder   : deterministic feature-hashing, zero deps/weights, ~µs. The
                     default and the offline/test space. LEXICAL, not semantic.
  - GeminiEmbedder : gemini-embedding-001, Matryoshka-truncated to EMBED_DIM.
                     Semantic — makes "whom do I know in finance" rank a Goldman
                     analyst above fountain pens.

Vectors are 256-d, L2-normalized, stored as float32 blobs. `to_blob`/`from_blob`/
`cosine` are format/math shared across embedders — the ONLY thing that varies is
`embed(text)`. Vectors from different embedders are NOT comparable, so each
embedder carries a `tag` and the store records meta('embedder'); `reconcile_embedder`
re-embeds everything when the active tag differs (space identity + backfill).
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import struct

from .db import EMBED_DIM

_TOKEN = re.compile(r"[a-z0-9]+")
_STOP = {"the", "a", "an", "is", "was", "to", "of", "and", "he", "she",
         "his", "her", "at", "in", "on", "for", "into", "about", "with"}


def _tokens(text: str) -> list[str]:
    return [t for t in _TOKEN.findall(text.lower()) if t not in _STOP]


def _l2(v: list[float]) -> list[float]:
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


def _hash_embed(text: str) -> list[float]:
    v = [0.0] * EMBED_DIM
    for tok in _tokens(text):
        h = hashlib.blake2b(tok.encode(), digest_size=8).digest()
        idx = int.from_bytes(h[:4], "little") % EMBED_DIM
        sign = 1.0 if h[4] & 1 else -1.0
        v[idx] += sign
    return _l2(v)


def embed(text: str) -> list[float]:
    """Backward-compatible module-level embedder (the hashing / default space).
    Kept for callers that only need the lexical default; new code should hold an
    Embedder instance so the semantic swap is transparent."""
    return _hash_embed(text)


def to_blob(v: list[float]) -> bytes:
    return struct.pack(f"{EMBED_DIM}f", *v)


def from_blob(b: bytes) -> list[float]:
    return list(struct.unpack(f"{EMBED_DIM}f", b))


def cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))  # inputs are L2-normalized


class Embedder:
    """text -> L2-normalized EMBED_DIM vector. `tag` names the vector space;
    vectors across tags must never be compared (see reconcile_embedder)."""

    tag = "embedder"

    def embed(self, text: str) -> list[float]:
        raise NotImplementedError

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        return [self.embed(t) for t in texts]


class HashEmbedder(Embedder):
    """The current deterministic feature-hashing embedder — offline, the default
    and the test space. Its lexical behavior is pinned by existing tests and by
    correct.py's T_RETRACT/T_ASK calibration; do not change its output."""

    tag = "hash-256-v1"

    def embed(self, text: str) -> list[float]:
        return _hash_embed(text)


class GeminiEmbedder(Embedder):
    """gemini-embedding-001 truncated to EMBED_DIM via Matryoshka
    (`dimensions`) and L2-normalized client-side, so every stored blob
    format stays identical to the hash space — only `tag` differs. Reuses
    llm.post() so provider retry/backoff comes free (invariant 14)."""

    tag = "gemini-embedding-001-256"
    BATCH = 100        # texts per request: a re-embed is N/100 calls, not N

    def __init__(self, api_key: str = "", model: str = "gemini-embedding-001"):
        self.api_key = api_key
        self.model = model

    def embed(self, text: str) -> list[float]:
        return self.embed_batch([text])[0]

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        from . import llm
        out: list[list[float]] = []
        for i in range(0, len(texts), self.BATCH):
            chunk = texts[i:i + self.BATCH]
            data = llm.post(f"{llm.GEMINI_OPENAI_BASE}/embeddings", json.dumps({
                "model": self.model, "input": chunk, "dimensions": EMBED_DIM,
            }).encode(), {"Content-Type": "application/json",
                          **llm.bearer(self.api_key)})
            # The response omits a zero `index` (proto3 default elision), so
            # order by index with 0 as the default rather than trusting order.
            rows = sorted(data["data"], key=lambda r: r.get("index", 0))
            if len(rows) != len(chunk):
                raise ValueError(f"embedder returned {len(rows)} vectors "
                                 f"for {len(chunk)} texts")
            out.extend(_l2(r["embedding"]) for r in rows)
        return out


def reconcile_embedder(con, embedder: Embedder) -> int:
    """Guarantee the store's fact vectors live in the active embedder's space.

    If meta('embedder') already equals the active tag, do nothing. Otherwise
    re-embed every fact vector (batched) and update the tag. At <=100k facts this
    is minutes, once. Returns the number of vectors re-embedded. Run at startup,
    before serving — a mismatched, un-migrated store must never be queried.
    """
    from . import db
    stored = db.get_meta(con, "embedder")
    if stored == embedder.tag:
        return 0
    rows = con.execute(
        "SELECT f.id, f.text FROM fact f JOIN fact_vec v ON v.fact_id=f.id").fetchall()
    if rows:
        vecs = embedder.embed_batch([r["text"] for r in rows])
        for r, vec in zip(rows, vecs):
            con.execute("UPDATE fact_vec SET embedding=? WHERE fact_id=?",
                        (to_blob(vec), r["id"]))
    db.set_meta(con, "embedder", embedder.tag)
    con.commit()
    return len(rows)
