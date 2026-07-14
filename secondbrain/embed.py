"""Embedding interface.

MVP ships with a deterministic feature-hashing embedder (zero deps, zero
weights, ~microseconds). It captures lexical/context overlap well enough to
drive entity-resolution context scores and fuzzy retrieval in the demo.

Production: replace `embed()` with an on-device sentence model
(EmbeddingGemma-class, Matryoshka-truncated to 256d, int8). The rest of the
codebase only sees `embed(text) -> list[float]` and never changes.
"""
from __future__ import annotations

import hashlib
import math
import re
import struct

from .db import EMBED_DIM

_TOKEN = re.compile(r"[a-z0-9]+")
_STOP = {"the", "a", "an", "is", "was", "to", "of", "and", "he", "she",
         "his", "her", "at", "in", "on", "for", "into", "about", "with"}


def _tokens(text: str) -> list[str]:
    return [t for t in _TOKEN.findall(text.lower()) if t not in _STOP]


def embed(text: str) -> list[float]:
    v = [0.0] * EMBED_DIM
    for tok in _tokens(text):
        h = hashlib.blake2b(tok.encode(), digest_size=8).digest()
        idx = int.from_bytes(h[:4], "little") % EMBED_DIM
        sign = 1.0 if h[4] & 1 else -1.0
        v[idx] += sign
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


def to_blob(v: list[float]) -> bytes:
    return struct.pack(f"{EMBED_DIM}f", *v)


def from_blob(b: bytes) -> list[float]:
    return list(struct.unpack(f"{EMBED_DIM}f", b))


def cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))  # inputs are L2-normalized
