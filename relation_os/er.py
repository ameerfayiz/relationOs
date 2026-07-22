"""Entity resolution (design doc §5): block, weigh evidence, decide.

Names are scored as BAGS OF TOKENS weighed by how much information each token
carries, not as whole strings. "Ma Clg Keerthana" is a label plus a name, and
only the corpus knows which is which: 'clg' appears in 20 contacts, 'keerthana'
in one. That is measured per tenant (`Evidence`), never hardcoded — every user
invents their own prefixes.

score signals, per candidate:
  bits   : Fellegi-Sunter token evidence, log2(m/u) per agreeing token,
           log2((1-m)/(1-u)) against per mention token that finds no home
  s_ctx  : cosine(note embedding, centroid of candidate's fact embeddings)

z = W_BITS*bits + W_CTX*s_ctx + BIAS
P = sigmoid(z)

P >= 0.90        -> MATCH (auto-merge)
0.55 <= P < 0.90 -> CONFIRM (ask user)
P < 0.55         -> NEW entity

...with one override: a MATCH also requires MARGIN_BITS of daylight over the
runner-up. Evidence can be strong while identity stays ambiguous -- four people
named Meenu each score identically, and the highest s_ctx among them is not an
answer, it is a coin flip. Ambiguity goes to the user (invariant 3).

Two properties this file must never lose:

1. EVIDENCE IS ABSOLUTE, NEVER NORMALIZED. Dividing by the mention's total
   weight makes rarity cancel: a bare "Ins" would score a perfect 1.0 against
   all 16 Ins* contacts, because 100% of its (worthless) information matched.
   Bits add. They do not average.
2. IDENTITY IS A COMPETITION. A pairwise threshold cannot tell "Meenu matches
   one record at 3.2 bits" from "Meenu matches four records at 3.2 bits each".
   Only the candidate set can.

Every scoring pass is written to er_log for later weight calibration.
All lookups are tenant-scoped — tenants never share candidates.
"""
from __future__ import annotations

import collections
import math
import sqlite3
import unicodedata
from dataclasses import dataclass, field

import jellyfish

from . import embed
from .db import now

# Fitted so the historical thresholds keep their meaning: bits=2.0 -> P=0.90
# (T_MATCH) and bits=0.0 -> P=0.55 (T_CONFIRM) at s_ctx=0. Solving
# sigmoid(W_BITS*2 + BIAS)=0.90 and sigmoid(BIAS)=0.55 gives W_BITS~=1.0,
# BIAS~=+0.2. W_CTX keeps its old scale.
W_BITS, W_CTX, BIAS = 1.0, 2.0, 0.2
T_MATCH, T_CONFIRM = 0.90, 0.55
MARGIN_BITS = 1.5        # daylight a leader needs over the runner-up to merge

M_AGREE = 0.9            # P(true duplicates agree on a token) -- typos, nicknames
PHON_DISCOUNT = 0.8      # metaphone-equal (Sreedhar/Sridhar): strong, not exact
FUZZ_JW = 0.92           # token-level near-match
FUZZ_DISCOUNT = 0.5      # a fuzzy agree is worth half an exact agree
NEW_PRIOR_BITS = 1.0     # baseline odds a mention introduces someone new


def tokens(name: str) -> list[str]:
    """Split a name into casefolded tokens, in ANY script.

    A regex class like [a-z] silently drops Malayalam, CJK and Cyrillic: those
    names yield zero tokens and every non-Latin contact collapses into one
    block. Unicode categories are the only portable split.
    """
    out: list[str] = []
    buf: list[str] = []
    for ch in unicodedata.normalize("NFKC", name).casefold():
        if unicodedata.category(ch)[0] in ("L", "N"):
            buf.append(ch)
        elif buf:
            out.append("".join(buf))
            buf = []
    if buf:
        out.append("".join(buf))
    # Repeating a token is not independent evidence: "Ma Cls Ma Cls Ma Cls ..."
    # must not bank the label's bits once per copy.
    seen: set[str] = set()
    return [t for t in out if not (t in seen or seen.add(t))]


def token_key(t: str) -> str:
    """Metaphone of one token, falling back to the token itself.

    Non-Latin scripts return '' from metaphone, so the fallback degrades that
    token to exact-match-only — never wrong, just less forgiving.
    """
    return jellyfish.metaphone(t) or t.upper()


@dataclass
class Resolution:
    decision: str            # match | confirm | new
    entity_id: int | None
    p: float
    # Every candidate within MARGIN_BITS of the leader, best first. On
    # "confirm" this is the disambiguation slate: all four Meenus, not the one
    # that happened to win on context.
    rivals: list[int] = field(default_factory=list)


class Evidence:
    """Token document-frequency over one tenant's aliases -> bits per token.

    Snapshot it once and pass it in when resolving a batch (a contact import):
    recomputing per entry lets the corpus shift underneath the run, so the same
    pair scores differently at row 10 and row 400.
    """

    def __init__(self, df: dict[str, int], n: int):
        self.df = df
        self.n = max(n, 1)
        # A sample of N cannot resolve a probability below ~1/N. Without this,
        # a df=1 typo claims unbounded evidence.
        self.cap = math.log2(self.n + 1)

    @classmethod
    def for_tenant(cls, con: sqlite3.Connection, tenant_id: int,
                   kind: str = "person") -> "Evidence":
        rows = con.execute(
            "SELECT t.token, COUNT(DISTINCT t.name) c FROM alias_token t "
            "JOIN entity e ON e.id=t.entity_id "
            "WHERE t.tenant_id=? AND e.kind=? GROUP BY t.token",
            (tenant_id, kind)).fetchall()
        n = con.execute(
            "SELECT COUNT(DISTINCT a.name) FROM alias a JOIN entity e "
            "ON e.id=a.entity_id WHERE a.tenant_id=? AND e.kind=?",
            (tenant_id, kind)).fetchone()[0]
        return cls({r["token"]: r["c"] for r in rows}, n)

    def u(self, t: str) -> float:
        """P(a random name carries this token). Smoothed so df=0 stays finite."""
        return (self.df.get(t, 0) + 0.5) / (self.n + 1)

    def m(self, t: str) -> float:
        """P(agree on t | true match), clamped to >= u.

        A true duplicate cannot agree on a token LESS often than two strangers
        do. Without the clamp, a token carried by ~97% of names inverts the
        model: agreement pays negative bits and DISagreement pays positive ones,
        because P(disagree|match)=1-m exceeds P(disagree|non-match)=1-u. At
        u -> 1 the honest answer is zero bits either way, which is what this
        gives.
        """
        return max(M_AGREE, self.u(t))

    def agree_bits(self, t: str) -> float:
        return min(math.log2(self.m(t) / self.u(t)), self.cap)

    def disagree_bits(self, t: str) -> float:
        # Capped symmetrically with agree_bits: the sample bounds how much a
        # token can argue in EITHER direction. Without this a 2-name corpus
        # lets one unmatched token veto everything at -2.9 bits while the
        # matching tokens are held to +0.26.
        return max(math.log2((1 - self.m(t)) / (1 - self.u(t))), -self.cap)


def _agreement(t: str, others: list[str]) -> str:
    """Best agreement level between token `t` and any token of the other name.

    The Fellegi-Sunter multi-level comparison: exact, phonetic, fuzzy, or
    disagree. The phonetic level is what carries Sreedhar/Sridhar (both SRTHR),
    whose Jaro-Winkler is 0.895 — under any sane fuzz cutoff.
    """
    if t in others:
        return "exact"
    kt = token_key(t)
    digits_t = any(c.isdigit() for c in t)
    for u_ in others:
        # Digits are identity, not spelling: spam2 is not spam3, however close.
        if token_key(u_) == kt and not (digits_t or any(c.isdigit() for c in u_)):
            return "phon"
    best, bt = 0.0, None
    for u_ in others:
        s = jellyfish.jaro_winkler_similarity(t, u_)
        if s > best:
            best, bt = s, u_
    if bt and best >= FUZZ_JW and not (digits_t or any(c.isdigit() for c in bt)):
        return "fuzzy"
    return "disagree"


def match_bits(mention: str, name: str, ev: Evidence, partial: bool = True) -> float:
    """Evidence that `mention` refers to `name`, in bits.

    `partial=True` (an utterance): a spoken mention is a partial observation --
    saying "Keerthana" does not assert "not Ma Clg", so record tokens the
    mention never stated are MISSING, weight 0. `partial=False` (import dedup,
    record vs record): both names are complete, so an unmatched token on either
    side is real evidence of difference.
    """
    tm, tn = tokens(mention), tokens(name)
    if not tm or not tn:
        return -math.inf          # no tokens = no evidence, not "a 0-bit tie"
    total = 0.0
    for t in tm:
        level = _agreement(t, tn)
        if level == "exact":
            total += ev.agree_bits(t)
        elif level == "phon":
            total += ev.agree_bits(t) * PHON_DISCOUNT
        elif level == "fuzzy":
            total += ev.agree_bits(t) * FUZZ_DISCOUNT
        else:
            total += ev.disagree_bits(t)
    if not partial:
        for u_ in tn:
            if _agreement(u_, tm) == "disagree":
                total += ev.disagree_bits(u_)
    return total


def novelty_bits(mention: str, ev: Evidence) -> float:
    """Evidence for the NEW-PERSON hypothesis, in bits.

    NOT derived from token rarity: rarity is what agree_bits already measures,
    so scoring novelty from u(t) makes both hypotheses the same quantity and
    every unique name ties with its own novelty forever. Novelty is a prior,
    with one data-driven exception: a mention whose tokens are all unseen has
    nothing in the graph to refer to.
    """
    tm = tokens(mention)
    if not tm:
        return math.inf                          # nothing to resolve
    if all(ev.df.get(t, 0) == 0 for t in tm):
        return ev.cap
    return NEW_PRIOR_BITS


BLOCK_JW = 0.80


def names_compatible(a: str, b: str) -> bool:
    """Could these two names denote the same entity, structurally?

    Used ONLY where a hard identifier (phone/email) already corroborates, so
    this is not identity evidence — it is a veto on the absurd. Deliberately
    frequency-free: a 2-entry vCard gives no corpus to measure against, and a
    shared phone number is worth ~30 bits regardless of what the names look
    like.

    True when the names agree on something and one adds only qualifiers:
      "Arjun Rao" vs "Arjun Rao Zoho"   -> compatible (one is the other + org)
      "Ma Cls Megna" vs "Ma Cls Denoy"  -> NOT (each carries a name the other
                                           lacks; a shared landline in a family)
    """
    ta, tb = tokens(a), tokens(b)
    if not ta or not tb:
        return False
    shared = [t for t in ta if _agreement(t, tb) != "disagree"]
    if not shared:
        return False
    only_a = [t for t in ta if _agreement(t, tb) == "disagree"]
    only_b = [t for t in tb if _agreement(t, ta) == "disagree"]
    return not (only_a and only_b)


def _candidates(con: sqlite3.Connection, mention: str, kind: str,
                tenant_id: int) -> list[int]:
    """Blocking: share any token key, OR any token pair within JW>=0.80.

    The fuzzy sweep is not redundant with the key: "Jon"/"Jonas" key to JN/JNS
    and would never meet, and a typo that shifts the metaphone would drop out of
    the candidate set entirely — scoring can only rank what blocking surfaces.
    It scans every token of the kind, which is the same O(corpus) the old
    whole-alias sweep already cost.

    Kinds never cross-match (a person named Zoho is not the org Zoho), and the
    reserved self row is excluded by kind: extractors emit the 'user' token for
    the note-taker, never a mention that resolves here.
    """
    tm = tokens(mention)
    if not tm:
        return []
    keys = [token_key(t) for t in tm]
    q = ",".join("?" * len(keys))
    ids = {r["entity_id"] for r in con.execute(
        f"SELECT DISTINCT t.entity_id FROM alias_token t "
        f"JOIN entity e ON e.id=t.entity_id "
        f"WHERE t.tenant_id=? AND e.kind=? AND t.key IN ({q})",
        (tenant_id, kind, *keys))}
    for r in con.execute(
            "SELECT DISTINCT t.entity_id, t.token FROM alias_token t "
            "JOIN entity e ON e.id=t.entity_id "
            "WHERE t.tenant_id=? AND e.kind=?", (tenant_id, kind)):
        if r["entity_id"] in ids:
            continue
        if any(jellyfish.jaro_winkler_similarity(t, r["token"]) >= BLOCK_JW
               for t in tm):
            ids.add(r["entity_id"])
    return list(ids)


def _ctx_score(con: sqlite3.Connection, entity_id: int, note_vec: list[float],
               tenant_id: int) -> float:
    rows = con.execute(                     # retracted facts must not shape identity
        "SELECT v.embedding FROM fact_vec v JOIN fact f ON f.id=v.fact_id "
        "WHERE f.tenant_id=? AND f.entity_id=? AND f.status='active' LIMIT 200",
        (tenant_id, entity_id)).fetchall()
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
            kind: str = "person", tenant_id: int = 0, embedder=None,
            note_vec: list[float] | None = None,
            evidence: "Evidence | None" = None) -> Resolution:
    # The note-context vector (s_ctx) may be supplied pre-computed so a semantic
    # embedder's network call happens OUTSIDE the DB lock (Phase 1/2 seam). When
    # absent, embed here — with the active embedder, or the lexical default.
    if note_vec is None:
        note_vec = (embedder or embed).embed(note_text)
    ev = evidence or Evidence.for_tenant(con, tenant_id, kind)

    scored: list[tuple[float, float, int, int]] = []   # (p, bits, pid, log_id)
    for pid in _candidates(con, mention, kind, tenant_id):
        names = [r["name"] for r in con.execute(
            "SELECT name FROM alias WHERE tenant_id=? AND entity_id=?",
            (tenant_id, pid))]
        bits = max((match_bits(mention, nm, ev) for nm in names),
                   default=-math.inf)
        if bits == -math.inf:
            continue
        s_ctx = _ctx_score(con, pid, note_vec, tenant_id)
        z = W_BITS * bits + W_CTX * s_ctx + BIAS
        p = 1.0 / (1.0 + math.exp(-z))
        # s_name/s_phon keep their columns for the calibration history, but the
        # decision now rides on `bits`; er_log gains it via MIGRATIONS.
        s_name = max((jellyfish.jaro_winkler_similarity(mention.lower(), nm.lower())
                      for nm in names), default=0.0)
        cur = con.execute(
            "INSERT INTO er_log(tenant_id,mention,candidate_entity,s_name,s_phon,"
            "s_ctx,p,decision,bits,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (tenant_id, mention, pid, s_name,
             1.0 if any(_agreement(t, tokens(nm)) in ("exact", "phon")
                        for nm in names for t in tokens(mention)) else 0.0,
             s_ctx, p, "?", bits, now()))
        scored.append((p, bits, pid, cur.lastrowid))

    if not scored:
        return Resolution("new", None, 0.0)
    scored.sort(reverse=True)
    p, bits, pid, log_id = scored[0]
    runner_bits = scored[1][1] if len(scored) > 1 else -math.inf
    novel = novelty_bits(mention, ev)

    # NEW is a hypothesis like any other, so the SAME margin governs it. A hard
    # "novelty beats the leader -> new" cutoff decides a coin flip silently; a
    # near-tie between "misspelling of Sridhar" and "a new Sreedhar" is the
    # user's call, not the scorer's.
    if novel - bits >= MARGIN_BITS or p < T_CONFIRM:
        return Resolution("new", None, p)
    ambiguous = bits - max(runner_bits, novel) < MARGIN_BITS
    decision = "match" if (p >= T_MATCH and not ambiguous) else "confirm"
    rivals = [q[2] for q in scored if bits - q[1] < MARGIN_BITS]
    con.execute("UPDATE er_log SET decision=? WHERE id=? AND tenant_id=?",
                (decision, log_id, tenant_id))
    return Resolution(decision, pid, p,
                      rivals if decision == "confirm" else [pid])


def create_entity(con: sqlite3.Connection, name: str, kind: str = "person",
                  tenant_id: int = 0, alias: bool = True) -> int:
    cur = con.execute(
        "INSERT INTO entity(tenant_id, canonical_name, kind, created_at) VALUES(?,?,?,?)",
        (tenant_id, name, kind, now()))
    eid = cur.lastrowid
    # `alias=False` creates an entity that blocking can never find by name — for
    # a placeholder whose `name` is a descriptor, not a name it goes by (an
    # anonymous role holder, "Arjun's daughter"). Indexing that descriptor would
    # poison the base's own token ("arjun") and make every later "Arjun"
    # ambiguous. The row is reachable only via its edge until it is named.
    if alias:
        add_alias(con, eid, name, tenant_id)
    return eid


def index_tokens(con: sqlite3.Connection, entity_id: int, name: str,
                 tenant_id: int = 0) -> None:
    """Index one alias's tokens. Must run for EVERY alias write — an alias
    missing from alias_token is invisible to blocking, which fails silently.
    """
    con.executemany(
        "INSERT OR IGNORE INTO alias_token(tenant_id, entity_id, name, token, key)"
        " VALUES(?,?,?,?,?)",
        [(tenant_id, entity_id, name, t, token_key(t)) for t in tokens(name)])


def add_alias(con: sqlite3.Connection, entity_id: int, name: str,
              tenant_id: int = 0) -> None:
    con.execute(
        "INSERT OR IGNORE INTO alias(tenant_id, entity_id, name) VALUES(?,?,?)",
        (tenant_id, entity_id, name))
    index_tokens(con, entity_id, name, tenant_id)
