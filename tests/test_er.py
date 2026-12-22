"""Entity-resolution unit tests (§5). Pins invariant 7: every scoring pass is
logged to er_log, and the decision label attaches to the *winning* candidate."""
import pytest

from relation_os import er
from tests.conftest import make_engine


def make():
    return make_engine()


def test_er_log_labels_best_candidate_not_last():
    # Phase 0.3 / invariant 7: with multiple candidates, the final decision must
    # be written to the highest-scoring candidate's er_log row — not the last one
    # iterated. Winner is created first (smaller id -> iterated first, so a naive
    # "last log id" would mislabel the loser and leave the winner as "?").
    e = make()
    con, tid = e.con, e.tenant_id
    winner = er.create_entity(con, "Jon", tenant_id=tid)     # exact -> P=0.73 confirm
    loser = er.create_entity(con, "Jonas", tenant_id=tid)    # weak  -> P=0.31
    assert winner < loser
    con.execute("DELETE FROM er_log")                        # isolate this pass

    r = er.resolve(con, "Jon", "Jon", tenant_id=tid)
    assert r.decision == "confirm" and r.entity_id == winner

    win = con.execute("SELECT decision FROM er_log WHERE tenant_id=? AND "
                      "candidate_entity=?", (tid, winner)).fetchone()
    lose = con.execute("SELECT decision FROM er_log WHERE tenant_id=? AND "
                       "candidate_entity=?", (tid, loser)).fetchone()
    assert win["decision"] == "confirm"      # the winner carries the decision
    assert lose["decision"] == "?"           # the loser stays unlabeled


def test_er_log_records_every_candidate():
    # Invariant 7: one er_log row per candidate scored, always.
    e = make()
    con, tid = e.con, e.tenant_id
    er.create_entity(con, "Jon", tenant_id=tid)
    er.create_entity(con, "Jonas", tenant_id=tid)
    con.execute("DELETE FROM er_log")
    er.resolve(con, "Jon", "Jon", tenant_id=tid)
    n = con.execute("SELECT COUNT(*) FROM er_log WHERE tenant_id=?", (tid,)).fetchone()[0]
    assert n == 2


# --- token evidence (§5) -----------------------------------------------------
# A user's contact list is "label + name": "Ma Clg Keerthana", "Ins Meenu".
# Which part is the label is knowable only from the corpus, never from a list.

LABELLED = ([f"Ma Clg Person{i}" for i in range(20)]
            + [f"Ins Contact{i}" for i in range(15)]
            + ["Ma Clg Keerthana", "Ma Clg Sahala La", "Ins Meenu",
               "Meenu Moms", "Ma Cls Meenu", "Ma Cls Meenu Docom"])


def labelled_graph():
    e = make_engine()
    e.import_contacts([{"name": n, "contacts": []} for n in LABELLED],
                      source="contacts.vcf")
    return e


def test_a_prefixed_contact_is_found_by_its_name():
    """The reported bug. Keying an alias on its FIRST token sent every
    "Ma Clg …" contact to 'M': the label was indexed and the name was not,
    and saying "Keerthana" matched nothing. Tokens are indexed individually."""
    e = labelled_graph()
    r = er.resolve(e.con, "Keerthana", "Keerthana", "person", e.tenant_id,
                   embedder=e.embedder)
    assert r.decision == "match"
    name = e.con.execute("SELECT canonical_name FROM entity WHERE id=?",
                         (r.entity_id,)).fetchone()[0]
    assert name == "Ma Clg Keerthana"


def test_every_rival_is_offered_when_the_name_is_ambiguous():
    """Four people are called Meenu. The evidence for each is IDENTICAL, so the
    one with the best context is not an answer, it is a coin flip — invariant 3.
    All four go to the user."""
    e = labelled_graph()
    r = er.resolve(e.con, "Meenu", "Meenu", "person", e.tenant_id,
                   embedder=e.embedder)
    assert r.decision == "confirm"          # never a silent merge
    names = {e.con.execute("SELECT canonical_name FROM entity WHERE id=?",
                           (p,)).fetchone()[0] for p in r.rivals}
    assert names == {"Ins Meenu", "Meenu Moms", "Ma Cls Meenu",
                     "Ma Cls Meenu Docom"}


def test_a_shared_label_never_merges_strangers():
    """20 contacts share "Ma Clg". A new one must not be dragged into that block:
    the label is evidence of a category, never of identity."""
    e = labelled_graph()
    r = er.resolve(e.con, "Ma Clg Vishnu Prasad", "Ma Clg Vishnu Prasad",
                   "person", e.tenant_id, embedder=e.embedder)
    assert r.decision == "new" and r.entity_id is None


def test_evidence_is_absolute_never_normalized():
    """A bare label must not score like a name.

    Any scorer that divides by the mention's total weight makes rarity cancel:
    "Ins" would score a perfect 1.0 against all 15 Ins* contacts, because 100%
    of its worthless information matched. Bits add; they do not average.
    """
    e = labelled_graph()
    ev = er.Evidence.for_tenant(e.con, e.tenant_id)
    label = er.match_bits("Ins", "Ins Meenu", ev)
    name = er.match_bits("Keerthana", "Ma Clg Keerthana", ev)
    assert label < name                      # the whole point
    assert 0 < label < 2.0                   # weak positive, not a perfect score
    r = er.resolve(e.con, "Ins", "Ins", "person", e.tenant_id, embedder=e.embedder)
    assert r.decision != "match"


def test_a_token_everybody_has_is_worth_nothing_either_way():
    """As u -> 1 the m/u model inverts: agreement pays negative bits and
    DISagreement pays positive ones, because P(disagree|match)=1-m exceeds
    P(disagree|non-match)=1-u. Clamping m >= u makes a universal token worth
    ~zero bits in both directions, which is the honest answer."""
    ev = er.Evidence({"ma": 99, "keerthana": 1}, 100)
    assert abs(ev.agree_bits("ma")) < 0.15
    assert abs(ev.disagree_bits("ma")) < 0.15
    assert ev.agree_bits("keerthana") > 5.0


def test_repeating_a_token_does_not_multiply_its_evidence():
    """Seeing "Ma Clg" twelve times is not twelve independent observations."""
    ev = er.Evidence({"ma": 20, "clg": 20}, 40)
    once = er.match_bits("Ma Clg", "Ma Clg Keerthana", ev)
    spam = er.match_bits("Ma Clg " * 12, "Ma Clg Keerthana", ev)
    assert once == spam


def test_a_mention_with_no_tokens_resolves_to_nobody():
    """Punctuation and whitespace carry zero evidence. Zero must not read as a
    0-bit tie in which every candidate is equally plausible."""
    e = labelled_graph()
    for junk in ("   ", "!!!", ""):
        r = er.resolve(e.con, junk, junk, "person", e.tenant_id,
                       embedder=e.embedder)
        assert r.decision == "new" and r.entity_id is None


def test_phonetic_agreement_survives_tokenisation():
    """Sreedhar/Sridhar are JW 0.895 — under any sane fuzz cutoff — but share
    the metaphone SRTHR. Losing that channel when moving to tokens would give up
    the one thing the old first-token key was actually good at."""
    e = make_engine()
    pid = er.create_entity(e.con, "Sridhar", tenant_id=e.tenant_id)
    r = er.resolve(e.con, "Sreedhar", "Sreedhar", "person", e.tenant_id,
                   embedder=e.embedder)
    assert r.decision in ("match", "confirm") and r.entity_id == pid


def test_non_latin_names_tokenise_and_never_cross_match():
    """metaphone() returns '' for Malayalam/CJK/Cyrillic, so the key falls back
    to the token. A [a-z] regex would yield zero tokens and collapse every
    non-Latin contact into one block."""
    e = make_engine()
    amir = er.create_entity(e.con, "അമീര് ഫായിസ്", tenant_id=e.tenant_id)
    er.create_entity(e.con, "李伟", tenant_id=e.tenant_id)
    assert er.tokens("അമീര് ഫായിസ്")            # not one empty token
    r = er.resolve(e.con, "അമീര്", "അമീര്", "person", e.tenant_id,
                   embedder=e.embedder)
    assert r.entity_id == amir
    other = er.resolve(e.con, "李明", "李明", "person", e.tenant_id,
                       embedder=e.embedder)
    assert other.decision == "new"           # a different name, not a near-miss


# --- the token index must never drift from the alias table -------------------

def test_every_alias_write_indexes_its_tokens():
    """alias and alias_token must never drift: an alias missing from the index
    is invisible to blocking, and nothing errors — it just resolves to nobody.
    er.add_alias is the only sanctioned writer of either."""
    e = make_engine()
    pid = er.create_entity(e.con, "Ma Clg Keerthana", tenant_id=e.tenant_id)
    er.add_alias(e.con, pid, "Keerthu", e.tenant_id)
    indexed = {r["token"] for r in e.con.execute(
        "SELECT token FROM alias_token WHERE tenant_id=? AND entity_id=?",
        (e.tenant_id, pid))}
    assert indexed == {"ma", "clg", "keerthana", "keerthu"}
    assert er.resolve(e.con, "Keerthu", "Keerthu", "person", e.tenant_id,
                      embedder=e.embedder).entity_id == pid


def test_merge_repoints_the_token_index():
    """A merged-away spelling must keep blocking, or the survivor becomes
    unfindable by the name the user actually said."""
    e = make_engine()
    keep = er.create_entity(e.con, "Ma Clg Keerthana", tenant_id=e.tenant_id)
    dup = er.create_entity(e.con, "Keerthana Menon", tenant_id=e.tenant_id)
    e.merge_entity(dup, keep)
    assert e.con.execute(
        "SELECT COUNT(*) FROM alias_token WHERE tenant_id=? AND entity_id=?",
        (e.tenant_id, dup)).fetchone()[0] == 0
    r = er.resolve(e.con, "Menon", "Menon", "person", e.tenant_id,
                   embedder=e.embedder)
    assert r.entity_id == keep          # the dup's spelling still finds the survivor


def test_clear_wipes_the_token_index():
    """_WIPE_ORDER must list every tenant-scoped table — a missed one orphans
    rows instead of deleting them."""
    e = make_engine()
    er.create_entity(e.con, "Ma Clg Keerthana", tenant_id=e.tenant_id)
    e.clear()
    assert e.con.execute(
        "SELECT COUNT(*) FROM alias_token WHERE tenant_id=?",
        (e.tenant_id,)).fetchone()[0] == 0


def test_the_dead_phonetic_column_is_dropped_from_an_existing_db(tmp_path):
    """alias.phonetic_key was the first-token metaphone blocking key; alias_token
    .key replaced it per-token and nothing read the column afterwards. A NOT NULL
    column beside an index named alias_phon reads like the blocking key it is
    not, so adopting a pre-versioning file (migration 1) drops both — index
    first, or SQLite refuses the column."""
    import pytest
    from relation_os import db

    from tests.conftest import v1_database
    path = str(tmp_path / "old.db")
    con, tids = v1_database(path)
    tid = tids["cli"]
    eid = er.create_entity(con, "Ma Clg Keerthana", tenant_id=tid, alias=False)
    con.execute("INSERT INTO alias(tenant_id, entity_id, name) VALUES(?,?,?)",
                (tid, eid, "Ma Clg Keerthana"))     # v1's alias row
    er.index_tokens(con, eid, "Ma Clg Keerthana", tid)
    con.execute("ALTER TABLE alias ADD COLUMN phonetic_key TEXT NOT NULL DEFAULT ''")
    con.execute("CREATE INDEX alias_phon ON alias(phonetic_key)")
    con.execute("PRAGMA user_version=0")            # as written before versioning
    con.commit()
    con.close()

    with pytest.raises(db.SchemaError, match="relation-os migrate"):
        db.connect(path)                            # opening never migrates
    con = db.connect(path, upgrade=True)
    assert "phonetic_key" not in {r["name"] for r in
                                  con.execute("PRAGMA table_info(alias)")}
    assert "alias_phon" not in {r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='alias'")}
    # The drop is schema-only: aliases and blocking are untouched by it.
    assert con.execute("SELECT COUNT(*) FROM alias").fetchone()[0] == 1
    assert er.resolve(con, "Keerthana", "Keerthana", "person", tid).entity_id is not None
    con.close()

    db.connect(path).close()                        # re-open is a no-op, not an error


# --- the per-batch corpus snapshot ----------------------------------------------
# resolve() reads token statistics, the blocking index, each candidate's aliases
# and each candidate's fact centroid. Re-reading those from SQLite per mention
# (and per candidate) made a 2k-row contact import take most of a minute under
# the server lock. er.Corpus loads them once per batch; these pin that it is
# the SAME data a fresh read would give, and that a batch never rescans.

def _corpus_view(c, mentions):
    vocab = {r[0] for r in c.con.execute("SELECT token FROM alias_token")}
    vocab |= {t for m in mentions for t in er.tokens(m)}
    return ({t: c.evidence.count(t) for t in sorted(vocab)},
            c.evidence.n,
            {m: sorted(c.candidates(er.tokens(m))) for m in mentions},
            {m: {t: c.near(t) for t in er.tokens(m)} for m in mentions},
            {eid: sorted(c.names(eid)) for eid in range(1, 200)})


PROBES = ["Meenu", "Keerthana", "Ma Clg", "Meenuu Nair", "Arjun Rao", "Rao"]


def test_corpus_counts_exactly_what_the_tables_hold():
    """Case variants are distinct names, a shared name counts once, a token-less
    alias still counts toward n, and other kinds stay out — Evidence.for_tenant's
    DISTINCT semantics, taken from the rows the corpus already loaded."""
    e = labelled_graph()
    con, tid = e.con, e.tenant_id
    er.create_entity(con, "Meenu", tenant_id=tid)
    er.create_entity(con, "meenu", tenant_id=tid)
    er.create_entity(con, "!!!", tenant_id=tid)
    er.create_entity(con, "Meenu Labs", "org", tid)
    c = er.Corpus.load(con, tid, "person")
    ev = er.Evidence.for_tenant(con, tid, "person")
    assert {t: c.evidence.count(t) for t in [*ev.df, "nobody"]} == {
        **ev.df, "nobody": 0}
    assert c.evidence.n == ev.n and c.evidence.cap == ev.cap
    org = con.execute("SELECT id FROM entity WHERE kind='org'").fetchone()[0]
    assert c.names(org) == []                   # another kind is not this corpus's


def test_corpus_write_through_equals_a_fresh_load():
    """A contact import writes names between mentions, so row 400 must see row
    10 exactly as a fresh load would — including a JW memo computed BEFORE the
    write, a name another entity already carries, a repeat alias (INSERT OR
    IGNORE writes nothing), and an alias on an entity of another kind."""
    e = labelled_graph()
    con, tid = e.con, e.tenant_id
    org = er.create_entity(con, "Zoho", "org", tid)
    c = er.Corpus.load(con, tid, "person")
    for m in PROBES:                    # warm every memo against the OLD corpus
        c.candidates(er.tokens(m))
    a = c.create_entity("Meenuu Nair")
    c.add_alias(a, "Arjun Rao")
    c.add_alias(a, "Arjun Rao")
    b = c.create_entity("Arjun Rao")
    c.create_entity("anon role holder", alias=False)
    c.add_alias(org, "Rao Labs")
    fresh = er.Corpus.load(con, tid, "person")
    assert _corpus_view(c, PROBES) == _corpus_view(fresh, PROBES)
    assert b in c.candidates(["rao"]) and org not in c.candidates(["rao"])


def test_resolve_refuses_a_corpus_of_another_kind():
    e = make()
    c = er.Corpus.load(e.con, e.tenant_id, "org")
    with pytest.raises(ValueError):
        er.resolve(e.con, "Zoho", "Zoho", "person", e.tenant_id, corpus=c)


def test_contact_import_never_rescans_the_corpus_per_row():
    """The scaling bug: every row re-read token stats and the whole token table
    (blocking), and every candidate re-read its aliases and fact vectors. A
    corpus reads only what a row's block needs, each by an index SEARCH on more
    than the tenant; the two tenant-wide reads (name count, token vocabulary)
    happen once per import, and centroids at most once per entity."""
    e = labelled_graph()
    e.ingest("person: Ma Clg Keerthana; int: fountain pens")
    e.ingest("person: Ins Meenu; wrk: Zoho")
    before = e.con.execute("SELECT COUNT(*) FROM entity WHERE tenant_id=?",
                           (e.tenant_id,)).fetchone()[0]
    sql: list[str] = []
    e.con.set_trace_callback(sql.append)
    e.import_contacts([{"name": f"Ma Clg Friend{i}", "contacts": []}
                       for i in range(30)])
    e.con.set_trace_callback(None)
    selects = [s for s in sql if s.lstrip().upper().startswith("SELECT")]
    plans = [(s, " | ".join(r[3] for r in e.con.execute("EXPLAIN QUERY PLAN " + s)))
             for s in selects if "alias" in s]
    tenant_wide = [s for s, p in plans
                   if "(tenant_id=?)" in p and "alias" in p]
    assert sorted(s.split()[1] for s in tenant_wide) == [
        "COUNT(DISTINCT", "DISTINCT"]
    assert all("SCAN" not in p for _, p in plans)
    assert sum("FROM fact_vec" in s for s in selects) <= before


def test_per_mention_lookups_are_index_searches():
    """The exact-name check (every mention, every imported row) and the
    centroid read (every ER candidate) must SEARCH an index, never scan the
    tenant — with a few thousand aliases a scan per row is the import's
    quadratic term."""
    e = labelled_graph()
    e.ingest("person: Ma Clg Keerthana; int: fountain pens")
    sql: list[str] = []
    e.con.set_trace_callback(sql.append)
    e.resolve_lookup("Keerthana")
    e.con.set_trace_callback(None)
    plans = {s: " | ".join(r[3] for r in e.con.execute("EXPLAIN QUERY PLAN " + s))
             for s in sql if s.lstrip().upper().startswith("SELECT")}
    exact = [p for s, p in plans.items() if "lower(a.name)" in s]
    ctx = [p for s, p in plans.items() if "FROM fact_vec" in s]
    assert exact and all("alias_tenant_lname" in p for p in exact)
    assert ctx and all("fact_tenant_entity" in p for p in ctx)


# --- a clash is never a silent match ---------------------------------------------
# Agree bits grow with the corpus (capped at log2(N+1)) while a homeless token
# cost a fixed ~3.3, so in a few hundred names a rare shared first name
# outweighed a different surname: "Kriti Shah" silently MERGED into "Kriti
# Brown" (and "Keerthana Nair" into the contact "Ma Clg Keerthana"). Each side
# holding a name the other lacks is two names in one slot — at most a question.

_FIRST = ["Arjun", "Meera", "Rahul", "Priya", "Vikram", "Anjali", "Rohan",
          "Divya", "Karthik", "Ananya", "Siddharth", "Lakshmi", "Nikhil",
          "Pooja", "Aditya", "Kavya", "Manoj", "Neha", "Suresh", "Ritu"]
_LAST = ["Menon", "Nair", "Iyer", "Rao", "Sharma", "Gupta", "Reddy", "Pillai",
         "Kapoor", "Das", "Bose", "Joshi", "Patel", "Mehta", "Kumar"]


def _crowd(extra=()):
    e = make()
    c = er.Corpus.load(e.con, e.tenant_id, "person")
    for f in _FIRST:
        for l in _LAST:
            c.create_entity(f"{f} {l}")
    ids = {n: c.create_entity(n) for n in extra}
    e.con.commit()
    return e, ids


def _resolve(e, mention):
    return er.resolve(e.con, mention, mention, "person", e.tenant_id,
                      embedder=e.embedder)


def test_a_different_surname_is_asked_never_merged():
    e, ids = _crowd(["Kriti Brown", "Ma Clg Keerthana"])
    shah = _resolve(e, "Kriti Shah")
    assert shah.decision == "confirm" and shah.entity_id == ids["Kriti Brown"]
    nair = _resolve(e, "Keerthana Nair")
    assert nair.decision == "confirm" and nair.entity_id == ids["Ma Clg Keerthana"]
    # ...while a mention that only leaves tokens out still binds silently
    assert _resolve(e, "Kriti").decision == "match"
    assert _resolve(e, "Keerthana").decision == "match"
    assert _resolve(e, "Kriti Brown").decision == "match"


def test_a_common_first_name_with_another_surname_is_someone_new():
    e, _ = _crowd()
    # "Ananya Brown": twenty-odd Ananyas, no Brown — nothing worth a question
    assert _resolve(e, "Ananya Brown").decision == "new"


def test_a_known_spelling_meeting_its_lookalike_is_asked():
    """"sneha" is a name the graph already holds as written, so "Sneha Bose"
    against "Neha Bose" is two lookalike names, not a typo of one — and the
    fuzzy agreement is worth only as much as the commoner spelling."""
    e, ids = _crowd(["Sneha Verma"])
    r = _resolve(e, "Sneha Bose")
    assert r.decision != "match"
    # an unknown spelling is still a typo of its lookalike
    e, ids = _crowd(["Sreedhar Iyer"])
    assert _resolve(e, "Sridhar Iyer").entity_id == ids["Sreedhar Iyer"]


def test_a_clash_costs_the_records_side_too():
    e, _ = _crowd(["Kriti Brown"])
    ev = er.Evidence.for_tenant(e.con, e.tenant_id)
    added = er.match_bits("Kriti Shah", "Kriti Brown", ev)       # clash
    missing = er.match_bits("Kriti", "Kriti Brown", ev)          # partial
    homeless = er.match_bits("Kriti Shah", "Kriti", ev)          # nothing to clash
    assert added < homeless < missing
    assert added == pytest.approx(missing + ev.disagree_bits("shah")
                                  + ev.disagree_bits("brown"))
