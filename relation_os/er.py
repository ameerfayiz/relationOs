"""Entity resolution (design doc §5): block, weigh evidence, decide.

Names are scored as BAGS OF TOKENS weighed by how much information each token
carries, not as whole strings. "Ma Clg Keerthana" is a label plus a name, and
only the corpus knows which is which: 'clg' appears in 20 contacts, 'keerthana'
in one. That is measured per tenant (`Evidence`), never hardcoded — every user
invents their own prefixes.

score signals, per candidate:
  bits   : Fellegi-Sunter token evidence, log2(m/u) per agreeing token,
           log2((1-m)/(1-u)) against per mention token that finds no home --
           and, when the record ALSO holds a token the mention never matched,
           the record's side of that clash too (see `_clash`)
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

3. A CLASH IS NOT A GRAY ZONE. "Kriti Shah" against the record "Kriti Brown"
   names two different surnames: each side holds a name the other lacks
   (`names_compatible`'s own definition of incompatible). Scored as "one token
   found no home", a rare shared first name outweighs it by more as the graph
   grows (agree bits are capped at log2(N+1), a disagreement is not), so a
   300-person graph silently MERGED Kriti Shah into Kriti Brown. A clash costs
   both sides and can never be a silent match -- at most a question.

Every scoring pass is written to er_log for later weight calibration.
All lookups are tenant-scoped — tenants never share candidates.
"""
from __future__ import annotations

import functools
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


def words(text: str) -> list[str]:
    """Free text -> its casefolded words, in order, in ANY script: runs of
    letters, digits AND combining marks — a Malayalam or Devanagari vowel
    sign is part of its word ("കൊച്ചിയിൽ" is one word, not four letters). The
    splitter for searching text (`engine.fts_query`); `tokens` below, the
    name tokenizer ER's index is built on, still splits at marks — changing
    it means re-indexing every alias, its own change."""
    out: list[str] = []
    buf: list[str] = []
    for ch in unicodedata.normalize("NFKC", text).casefold():
        if unicodedata.category(ch)[0] in ("L", "N", "M"):
            buf.append(ch)
        elif buf:
            out.append("".join(buf))
            buf = []
    if buf:
        out.append("".join(buf))
    return out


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


@functools.lru_cache(maxsize=1 << 16)
def token_key(t: str) -> str:
    """Metaphone of one token, falling back to the token itself.

    Non-Latin scripts return '' from metaphone, so the fallback degrades that
    token to exact-match-only — never wrong, just less forgiving. Pure, so it is
    memoized: scoring asks for the same tokens' keys on every candidate pair.
    """
    return jellyfish.metaphone(t) or t.upper()


@functools.lru_cache(maxsize=1 << 16)
def _has_digit(t: str) -> bool:
    return any(c.isdigit() for c in t)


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

    A pure value object: df[token] = distinct alias names carrying the token, n =
    distinct alias names. Resolution reads it through a `Corpus`, which builds it
    from the rows it already loads and keeps it counted as a batch writes names
    (`add_name`) — never re-derived from the DB per mention.
    """

    def __init__(self, df: dict[str, int], n: int):
        self.df = df
        self._size(n)

    def _size(self, names: int) -> None:
        self._names = names
        self.n = max(names, 1)
        # A sample of N cannot resolve a probability below ~1/N. Without this,
        # a df=1 typo claims unbounded evidence.
        self.cap = math.log2(self.n + 1)

    def add_name(self, toks: list[str]) -> None:
        """Count one alias name the corpus did not hold before — the incremental
        form of for_tenant's DISTINCT-name counts. `toks` = tokens(name)."""
        for t in toks:
            self.df[t] = self.df.get(t, 0) + 1
        self._size(self._names + 1)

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
            "ON e.id=a.entity_id WHERE a.tenant_id=? AND a.status='active' "
            "AND e.kind=?", (tenant_id, kind)).fetchone()[0]
        return cls({r["token"]: r["c"] for r in rows}, n)

    def count(self, t: str) -> int:
        """Distinct names carrying `t`. The one read of `df`, so a corpus can
        supply counts on demand (`Corpus`) instead of holding every token."""
        return self.df.get(t, 0)

    def u(self, t: str) -> float:
        """P(a random name carries this token). Smoothed so df=0 stays finite."""
        return (self.count(t) + 0.5) / (self.n + 1)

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


def _agreement(t: str, others: list[str],
               jw: dict[str, float] | None = None) -> str:
    """Best agreement level between token `t` and any token of the other name."""
    return _match(t, others, jw)[0]


def _match(t: str, others: list[str],
           jw: dict[str, float] | None = None) -> tuple[str, str | None]:
    """(best agreement level, the other name's token that earned it).

    The Fellegi-Sunter multi-level comparison: exact, phonetic, fuzzy, or
    disagree. The phonetic level is what carries Sreedhar/Sridhar (both SRTHR),
    whose Jaro-Winkler is 0.895 — under any sane fuzz cutoff.

    `jw`, when given, is JW(t, u) for every token u at or above BLOCK_JW (the
    Corpus already computed them to block); a token missing from it scores 0.
    The verdict is identical: a fuzzy winner needs FUZZ_JW > BLOCK_JW, so no
    token below BLOCK_JW can ever be one.
    """
    if t in others:
        return "exact", t
    kt = token_key(t)
    digits_t = _has_digit(t)
    for u_ in others:
        # Digits are identity, not spelling: spam2 is not spam3, however close.
        if token_key(u_) == kt and not (digits_t or _has_digit(u_)):
            return "phon", u_
    best, bt = 0.0, None
    for u_ in others:
        s = (jw.get(u_, 0.0) if jw is not None
             else jellyfish.jaro_winkler_similarity(t, u_))
        if s > best:
            best, bt = s, u_
    if bt and best >= FUZZ_JW and not (digits_t or _has_digit(bt)):
        return "fuzzy", bt
    return "disagree", None


def _pair_agrees(t: str, u_: str, jw: float | None = None) -> bool:
    """Does token `u_` of one name explain token `t` of the other — exact,
    phonetic or fuzzy, the levels `_agreement` accepts? `jw` = JW(t, u_) when
    the caller already has it."""
    if t == u_:
        return True
    if _has_digit(t) or _has_digit(u_):
        return False              # digits are identity, not spelling
    if token_key(t) == token_key(u_):
        return True
    s = jellyfish.jaro_winkler_similarity(t, u_) if jw is None else jw
    return s >= FUZZ_JW


def _clash(levels: list[tuple[str, str | None]], tm: list[str], tn: list[str], ev: Evidence,
           jw: dict[str, dict[str, float]] | None = None) -> tuple[float, bool]:
    """(the record's side of a clash in bits <= 0, whether the names clash —
    or agree only through a variant spelling the graph knows as a name).

    A spoken mention is a partial observation: record tokens it never stated
    are MISSING, not disagreement ("Keerthana" does not assert "not Ma Clg").
    That holds only while the mention adds nothing of its own. A mention token
    that finds no home in a record which ALSO holds a token the mention never
    matched is two names in one slot — "Kriti Shah" vs "Kriti Brown",
    `names_compatible`'s own contradiction — so the record's unmatched token is
    real disagreement too, scored exactly as a complete-vs-complete comparison
    scores it (`partial=False`).

    Each homeless mention token answers for at most ONE record token, and the
    record tokens that cost least go first ("Keerthana Nair" against "Ma Clg
    Keerthana" pays for one label, not both): the charitable reading, because
    the alternative to a match here is a question, never a silent merge.
    `jw[t]` = the corpus's JW memo for mention token t (`Corpus.near`).
    """
    # A near-spelling stands in for a typo only while the mentioned spelling is
    # not a name of its own: when the graph already knows "sneha" as written,
    # "Sneha" meeting "Neha" is two names that look alike, not one misspelt —
    # evidence, but never a silent merge.
    variant = any(lv in ("phon", "fuzzy") and ev.count(t) > 0
                  for t, (lv, _) in zip(tm, levels))
    homeless = sum(1 for lv, _ in levels if lv == "disagree")
    if not homeless:
        return 0.0, variant
    unmatched = [u_ for u_ in tn if not any(
        _pair_agrees(t, u_, None if jw is None else jw[t].get(u_, 0.0))
        for t in tm)]
    if not unmatched:
        return 0.0, variant
    costs = sorted((ev.disagree_bits(u_) for u_ in unmatched), reverse=True)
    return sum(costs[:homeless]), True


def match_bits(mention: str, name: str, ev: Evidence, partial: bool = True) -> float:
    """Evidence that `mention` refers to `name`, in bits.

    `partial=True` (an utterance): a spoken mention is a partial observation --
    saying "Keerthana" does not assert "not Ma Clg", so record tokens the
    mention never stated are MISSING, weight 0 -- unless the mention adds a
    token of its own that the record cannot explain, which makes it a clash
    (`_clash`). `partial=False` (import dedup,
    record vs record): both names are complete, so an unmatched token on either
    side is real evidence of difference.
    """
    tm, tn = tokens(mention), tokens(name)
    if not tm or not tn:
        return -math.inf          # no tokens = no evidence, not "a 0-bit tie"
    levels = [_match(t, tn) for t in tm]
    total = _sum_bits(levels, _weights(tm, ev), ev)
    if partial:
        return total + _clash(levels, tm, tn, ev)[0]
    for u_ in tn:
        if _agreement(u_, tm) == "disagree":
            total += ev.disagree_bits(u_)
    return total


def _weights(tm: list[str], ev: Evidence) -> list[tuple[float, float]]:
    """(agree_bits, disagree_bits) per mention token. A mention's weights are
    fixed for one resolve, so they are computed once, not once per candidate."""
    return [(ev.agree_bits(t), ev.disagree_bits(t)) for t in tm]


def _sum_bits(matches: list[tuple[str, str | None]],
              weights: list[tuple[float, float]], ev: Evidence) -> float:
    """Bits for a mention given each token's `_match` and `_weights` — the one
    place a level becomes evidence, shared by match_bits and resolve.

    A phonetic or fuzzy agreement is only as informative as the COMMONER of
    its two spellings: any record carrying "neha" agrees with a mentioned
    "sneha" at the fuzzy level, so that agreement is as likely between
    strangers as "neha" is common — crediting it with the rarity of "sneha"
    alone silently merged Sneha Bose into Neha Bose in a 2,000-name graph.
    """
    total = 0.0
    for (level, partner), (agree, disagree) in zip(matches, weights):
        if level == "exact":
            total += agree
        elif level == "phon":
            total += min(agree, ev.agree_bits(partner)) * PHON_DISCOUNT
        elif level == "fuzzy":
            total += min(agree, ev.agree_bits(partner)) * FUZZ_DISCOUNT
        else:
            total += disagree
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
    if all(ev.count(t) == 0 for t in tm):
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


_IN_CHUNK = 500          # bound parameters per IN (...) list


def _chunks(items: list, size: int = _IN_CHUNK):
    for i in range(0, len(items), size):
        yield items[i:i + size]


class _CorpusEvidence(Evidence):
    """`Evidence` whose token counts are read on demand, through the corpus.

    A mention needs the counts of its own tokens and its candidates' tokens —
    never the whole table. Each count is one GROUP BY over `alias_token_tok`
    (an index range per token), memoized, and kept exact by the corpus's
    write-through (`add_name` only bumps counts already read: an unread one is
    read from the table, which already holds the write).
    """

    def __init__(self, corpus: "Corpus", n: int):
        super().__init__({}, n)
        self._corpus = corpus

    def count(self, t: str) -> int:
        if t not in self.df:
            self._corpus._load_counts([t])
        return self.df[t]

    def add_name(self, toks: list[str]) -> None:
        for t in toks:
            if t in self.df:
                self.df[t] += 1
        self._size(self._names + 1)


class Corpus:
    """What `resolve` reads about one tenant's names of one kind — read from
    the indexes as a mention needs it, memoized, and kept current by the
    writes made through it.

    Resolution is a competition over the corpus, but a mention only ever meets
    its BLOCK: the entities sharing a token key or a near token, their aliases,
    and the counts of the tokens involved. Each of those is an index search
    (`alias_token_key`, `alias_token_tok`, `alias`'s UNIQUE(entity_id, name),
    `fact_tenant_entity`), so a mention costs its block, not the graph. What is
    still tenant-wide is the token VOCABULARY the fuzzy sweep walks ("Jon" vs
    "Jonas" share no key, so only JW finds the pair) — one index-only DISTINCT
    read per corpus, and a vocabulary grows far slower than the names using it.
    It is the tenant's, not the kind's: blocking filters by kind, so a token
    only another kind carries surfaces nobody.

    A batch (one per note per kind, one per lookup, ONE per contact import)
    shares one Corpus so a name met twice is read once. A batch that WRITES
    names between mentions must write through `create_entity`/`add_alias`:
    they call the module writers (the one SQL path) and update what is already
    memoized, so row 400 of a file sees row 10 exactly as a fresh corpus would.
    Fact centroids are memoized, so a corpus is valid only while the batch
    writes no facts — analysis, lookup and contact import write none; ingest
    builds no Corpus.
    """

    def __init__(self, con: sqlite3.Connection, tenant_id: int, kind: str):
        self.con, self.tenant_id, self.kind = con, tenant_id, kind
        self.evidence: Evidence = _CorpusEvidence(self, self._count_names())
        self._blocks: dict[tuple[str, str], set[int]] = {}   # ("k"|"t", v) -> entities
        # entity -> [(name, name.lower(), tokens(name))], token-less names
        # included: they still carry the full-string s_name column.
        self._names: dict[int, list[tuple[str, str, list[str]]]] = {}
        self._vocab: set[str] | None = None            # tenant tokens, on first near()
        self._near: dict[str, dict[str, float]] = {}   # mention token -> {v: JW>=BLOCK_JW}
        self._centroid: dict[int, list[float] | None] = {}

    @classmethod
    def load(cls, con: sqlite3.Connection, tenant_id: int,
             kind: str = "person") -> "Corpus":
        return cls(con, tenant_id, kind)

    # -- reads -----------------------------------------------------------------

    def _count_names(self) -> int:
        # Same semantics as Evidence.for_tenant: DISTINCT names of this kind.
        return self.con.execute(
            "SELECT COUNT(DISTINCT a.name) FROM alias a JOIN entity e "
            "ON e.id=a.entity_id WHERE a.tenant_id=? AND a.status='active' "
            "AND e.kind=?",
            (self.tenant_id, self.kind)).fetchone()[0]

    def _load_counts(self, toks: list[str]) -> None:
        df = self.evidence.df
        todo = [t for t in dict.fromkeys(toks) if t not in df]
        for part in _chunks(todo):
            for t in part:
                df[t] = 0
            for r in self.con.execute(
                    "SELECT t.token, COUNT(DISTINCT t.name) c FROM alias_token t "
                    "JOIN entity e ON e.id=t.entity_id "
                    f"WHERE t.tenant_id=? AND t.token IN ({','.join('?' * len(part))}) "
                    "AND e.kind=? GROUP BY t.token",
                    (self.tenant_id, *part, self.kind)):
                df[r["token"]] = r["c"]

    def _vocabulary(self) -> set[str]:
        if self._vocab is None:
            self._vocab = {r[0] for r in self.con.execute(
                "SELECT DISTINCT token FROM alias_token WHERE tenant_id=?",
                (self.tenant_id,))}
        return self._vocab

    def near(self, t: str) -> dict[str, float]:
        """JW(t, v) for every vocabulary token v with JW >= BLOCK_JW, memoized
        per mention token: a label ("ma", "clg") recurs on every row of a book."""
        hit = self._near.get(t)
        if hit is None:
            hit = {}
            for v in self._vocabulary():
                s = jellyfish.jaro_winkler_similarity(t, v)
                if s >= BLOCK_JW:
                    hit[v] = s
            self._near[t] = hit
        return hit

    def _block(self, col: str, values: list[str]) -> set[int]:
        """Entities of this kind carrying any of `values` in `col` (key|token),
        each value read once per corpus."""
        tag = "k" if col == "key" else "t"
        todo = [v for v in dict.fromkeys(values) if (tag, v) not in self._blocks]
        for part in _chunks(todo):
            for v in part:
                self._blocks[(tag, v)] = set()
            for r in self.con.execute(
                    f"SELECT t.{col} v, t.entity_id FROM alias_token t "
                    "JOIN entity e ON e.id=t.entity_id "
                    f"WHERE t.tenant_id=? AND t.{col} IN ({','.join('?' * len(part))}) "
                    "AND e.kind=?", (self.tenant_id, *part, self.kind)):
                self._blocks[(tag, r["v"])].add(r["entity_id"])
        out: set[int] = set()
        for v in values:
            out |= self._blocks[(tag, v)]
        return out

    def candidates(self, tm: list[str]) -> set[int]:
        """Blocking: share any token key, OR any token pair within JW>=0.80.

        The fuzzy sweep is not redundant with the key: "Jon"/"Jonas" key to
        JN/JNS and would never meet, and a typo that shifts the metaphone would
        drop out of the candidate set entirely — scoring can only rank what
        blocking surfaces.

        Kinds never cross-match (a person named Zoho is not the org Zoho): a
        Corpus holds one kind. The reserved self row is excluded the same way.
        """
        near = [v for t in tm for v in self.near(t)]
        return (self._block("key", [token_key(t) for t in tm])
                | self._block("token", near))

    def _load_names(self, ids) -> None:
        todo = sorted(i for i in ids if i not in self._names)
        for part in _chunks(todo):
            for i in part:
                self._names[i] = []
            for r in self.con.execute(
                    # `+tenant_id`: the UNIQUE(entity_id, name) index, never
                    # a walk of the tenant's aliases on alias_tenant.
                    "SELECT a.entity_id, a.name FROM alias a JOIN entity e "
                    "ON e.id=a.entity_id WHERE +a.tenant_id=? "
                    "AND a.status='active' AND e.kind=? AND "
                    f"a.entity_id IN ({','.join('?' * len(part))}) ORDER BY a.rowid",
                    (self.tenant_id, self.kind, *part)):
                self._add_name(r["entity_id"], r["name"])

    def names(self, entity_id: int) -> list[tuple[str, str, list[str]]]:
        """Every alias of one entity of this kind (none for another kind), as
        (name, lower, tokens). Callers asking about a block `prefetch` it."""
        self._load_names([entity_id])
        return self._names[entity_id]

    def prefetch(self, ids, toks: list[str]) -> None:
        """Read a block's aliases and its tokens' counts in a few statements
        instead of one per candidate."""
        self._load_names(ids)
        self._load_counts(toks + [t for i in ids for _, _, tn in self._names[i]
                                  for t in tn])

    def ctx(self, entity_id: int, note_vec: list[float]) -> float:
        """s_ctx: cosine(note vector, centroid of the entity's active fact
        vectors). Retracted facts must not shape identity."""
        if entity_id not in self._centroid:
            rows = self.con.execute(
                "SELECT v.embedding FROM fact_vec v JOIN fact f ON f.id=v.fact_id "
                "WHERE f.tenant_id=? AND f.entity_id=? AND f.status='active' "
                "LIMIT 200", (self.tenant_id, entity_id)).fetchall()
            centroid = None
            if rows:
                vecs = [embed.from_blob(r["embedding"]) for r in rows]
                centroid = [sum(col) for col in zip(*vecs)]
                n = math.sqrt(sum(x * x for x in centroid)) or 1.0
                centroid = [x / n for x in centroid]
            self._centroid[entity_id] = centroid
        centroid = self._centroid[entity_id]
        return 0.0 if centroid is None else max(0.0, embed.cosine(note_vec, centroid))

    # -- write-through ---------------------------------------------------------

    def create_entity(self, name: str, alias: bool = True) -> int:
        eid = create_entity(self.con, name, self.kind, self.tenant_id, alias=False)
        self._centroid[eid] = None                  # a new entity has no facts
        self._names[eid] = []                       # ...and no aliases yet
        if alias:
            self.add_alias(eid, name)
        return eid

    def add_alias(self, entity_id: int, name: str) -> None:
        con, tid = self.con, self.tenant_id
        if con.execute("SELECT 1 FROM alias WHERE entity_id=? AND name=?",
                       (entity_id, name)).fetchone():
            add_alias(con, entity_id, name, tid)    # held, or retired: a no-op
            return
        row = con.execute("SELECT kind FROM entity WHERE id=? AND tenant_id=?",
                          (entity_id, tid)).fetchone()
        mine = row is not None and row["kind"] == self.kind
        # A name is new to the corpus when no entity of this kind carries it.
        fresh = mine and con.execute(
            "SELECT 1 FROM alias a JOIN entity e ON e.id=a.entity_id "
            "WHERE a.tenant_id=? AND lower(a.name)=lower(?) AND a.name=? "
            "AND a.status='active' AND e.kind=? LIMIT 1", (tid, name, name, self.kind)).fetchone() is None
        add_alias(con, entity_id, name, tid)
        toks = tokens(name)
        for t in toks:
            self._add_vocab(t)                      # the vocabulary is tenant-wide
        if not mine:
            return                                  # written, outside this kind
        if fresh:
            self.evidence.add_name(toks)
        for t in toks:
            for tag, v in (("k", token_key(t)), ("t", t)):
                if (tag, v) in self._blocks:
                    self._blocks[(tag, v)].add(entity_id)
        if entity_id in self._names:
            self._add_name(entity_id, name)

    def _add_name(self, entity_id: int, name: str) -> None:
        self._names.setdefault(entity_id, []).append(
            (name, name.lower(), tokens(name)))

    def _add_vocab(self, token: str) -> None:
        if self._vocab is None or token in self._vocab:
            return                  # unread: the read will see the table's row
        self._vocab.add(token)
        for t, hit in self._near.items():          # keep every memo exact
            s = jellyfish.jaro_winkler_similarity(t, token)
            if s >= BLOCK_JW:
                hit[token] = s


def _score_alias(tm: list[str], tn: list[str], weights, ev: Evidence,
                 near: dict[str, dict[str, float]]) -> tuple[float, bool, bool]:
    """(bits, phonetic-or-exact agreement seen, clash) of a mention against one
    alias — one agreement pass feeds all three."""
    levels = [_match(t, tn, near[t]) for t in tm]
    penalty, clash = _clash(levels, tm, tn, ev, near)
    return (_sum_bits(levels, weights, ev) + penalty,
            any(lv in ("exact", "phon") for lv, _ in levels), clash)


def resolve(con: sqlite3.Connection, mention: str, note_text: str,
            kind: str = "person", tenant_id: int = 0, embedder=None,
            note_vec: list[float] | None = None,
            corpus: Corpus | None = None) -> Resolution:
    # The note-context vector (s_ctx) may be supplied pre-computed so a semantic
    # embedder's network call happens OUTSIDE the DB lock (Phase 1/2 seam). When
    # absent, embed here — with the active embedder, or the lexical default.
    if note_vec is None:
        note_vec = (embedder or embed).embed(note_text)
    # A batch passes its corpus (one per note per kind, one per import);
    # a lone call reads its own.
    if corpus is None:
        corpus = Corpus.load(con, tenant_id, kind)
    elif (corpus.tenant_id, corpus.kind) != (tenant_id, kind):
        raise ValueError(f"corpus is ({corpus.tenant_id}, {corpus.kind}), "
                         f"not ({tenant_id}, {kind})")
    ev = corpus.evidence
    tm = tokens(mention)
    near = {t: corpus.near(t) for t in tm}
    block = corpus.candidates(tm)
    corpus.prefetch(block, tm)
    weights = _weights(tm, ev)
    mention_l = mention.lower()

    # (bits, pid, s_name, phon, clash), best alias per candidate by bits.
    evidence: list[tuple] = []
    for pid in block:
        bits, phon, clash, s_name = -math.inf, False, False, 0.0
        for _, nm_l, tn in corpus.names(pid):
            s_name = max(s_name, jellyfish.jaro_winkler_similarity(mention_l, nm_l))
            if not tn:
                continue              # no tokens = no evidence, not "a 0-bit tie"
            b, ph, cl = _score_alias(tm, tn, weights, ev, near)
            phon = phon or ph
            if b > bits or (b == bits and clash and not cl):
                bits, clash = b, cl
        if bits > -math.inf:
            evidence.append((bits, pid, s_name, phon, clash))
    if not evidence:
        return Resolution("new", None, 0.0)

    # Context can move a candidate by at most W_CTX bits, so one more than
    # W_CTX + MARGIN_BITS behind the best evidence can neither lead, nor be a
    # rival of whoever leads, nor be the runner-up a leader's margin is taken
    # against: its context cannot change any decision, and is not read (a
    # common first name blocks hundreds of people in a large graph). It is
    # still logged (invariant 7), with s_ctx NULL.
    top = max(q[0] for q in evidence)
    scored: list[tuple] = []          # (p, bits, pid, clash, er_log row)
    for bits, pid, s_name, phon, clash in evidence:
        s_ctx = (corpus.ctx(pid, note_vec)
                 if bits >= top - W_CTX - MARGIN_BITS else None)
        z = W_BITS * bits + W_CTX * (s_ctx or 0.0) + BIAS
        p = 1.0 / (1.0 + math.exp(-z))
        # s_name/s_phon keep their columns for the calibration history, but the
        # decision rides on `bits`; er_log gains it via MIGRATIONS.
        scored.append((p, bits, pid, clash,
                       [tenant_id, mention, pid, s_name, 1.0 if phon else 0.0,
                        s_ctx, p, "?", bits]))

    scored.sort(key=lambda q: q[:3], reverse=True)
    p, bits, pid, clash, lead = scored[0]
    # The margin is taken against the strongest OTHER evidence — whoever holds
    # it, not whoever happens to sit second once context is added.
    runner_bits = max((q[1] for q in scored[1:]), default=-math.inf)
    novel = novelty_bits(mention, ev)

    # NEW is a hypothesis like any other, so the SAME margin governs it. A hard
    # "novelty beats the leader -> new" cutoff decides a coin flip silently; a
    # near-tie between "misspelling of Sridhar" and "a new Sreedhar" is the
    # user's call, not the scorer's.
    if novel - bits >= MARGIN_BITS or p < T_CONFIRM:
        result = Resolution("new", None, p)
    else:
        ambiguous = bits - max(runner_bits, novel) < MARGIN_BITS
        # A clash ("Kriti Shah" vs "Kriti Brown") is never a silent merge,
        # however rare the name they share: at most a question.
        decision = ("match" if (p >= T_MATCH and not ambiguous and not clash)
                    else "confirm")
        rivals = [q[2] for q in scored if bits - q[1] < MARGIN_BITS]
        lead[7] = decision            # the leader's row carries the verdict
        result = Resolution(decision, pid, p,
                            rivals if decision == "confirm" else [pid])
    # Every candidate scored is logged (invariant 7), in one statement.
    ts = now()
    con.executemany(
        "INSERT INTO er_log(tenant_id,mention,candidate_entity,s_name,s_phon,"
        "s_ctx,p,decision,bits,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
        [(*q[4], ts) for q in scored])
    return result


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
              tenant_id: int = 0, declared: bool = False,
              note_id: int | None = None) -> bool:
    """THE alias write. True when the name was not already one of the entity's.

    `declared` = somebody SAID this is the entity's name ("I call her Disha",
    /alias, the pick answering "which X?"), as against a spelling learned from a
    mention or a contact file. Only a declaration brings back a name the user
    retired: they said it is not the name, and no inference outranks that.
    `note_id` = the note that declares it (provenance, invariant 2)."""
    fresh = con.execute(
        "INSERT OR IGNORE INTO alias(tenant_id, entity_id, name, source_note_id) "
        "VALUES(?,?,?,?)", (tenant_id, entity_id, name, note_id)).rowcount > 0
    if not fresh and con.execute(
            "SELECT status FROM alias WHERE entity_id=? AND name=?",
            (entity_id, name)).fetchone()[0] != "active":
        if not declared:
            return False
        con.execute(
            "UPDATE alias SET status='active', retracted_note_id=NULL, "
            "source_note_id=? WHERE entity_id=? AND name=?",
            (note_id, entity_id, name))
        fresh = True
    index_tokens(con, entity_id, name, tenant_id)
    return fresh


def retire_alias(con: sqlite3.Connection, entity_id: int, name: str,
                 note_id: int | None = None) -> None:
    """`add_alias`'s inverse: the name flips stale (never DELETEd) and leaves
    the token index — which is all blocking, token counts, detection and search
    read, so none of them can meet a retired name."""
    con.execute(
        "UPDATE alias SET status='stale', retracted_note_id=? "
        "WHERE entity_id=? AND name=? AND status='active'",
        (note_id, entity_id, name))
    con.execute("DELETE FROM alias_token WHERE entity_id=? AND name=?",
                (entity_id, name))
