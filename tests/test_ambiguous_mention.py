"""Pins what an unresolved mention must do: ask, and write nothing until answered.

The live failure: a graph imported from a phone's contact list held "Ma Hst
Sahal", "CSIQ Sahal bro" and a spread of other Sahal-ish names, and "Sahal is in
trivandrum" never asked which one. ER was right — it scored the candidates within
a hair of each other and returned `confirm` carrying all of them as rivals — but
the note path threw that away twice over:

  * it asked only about aliases spelled EXACTLY "Sahal", which a labelled contact
    never is, so the real candidates were never offered; and
  * a gray-zone mention materialized a duplicate person up front and offered to
    merge it afterwards, so each unanswered question left another bare "Sahal"
    behind — and those junk nodes were then the only exact matches the NEXT note
    got asked about, which is why the question kept getting worse.

No network: RuleExtractor + the lexical hashing embedder.
"""
from relation_os import er
from tests.conftest import make_engine

# A contact list is "label + name": only the corpus knows which token is which.
CONTACTS = [
    "Ma Hst Sahal", "CSIQ Sahal bro", "Ma Clg Sahala La", "Zzof Sahala",
    "Mm Sahala", "Suhail Sonu", "Ma Hst Suhail", "Uubiog Suhaila",
    "Zz Sahad Nw", "Work Sound System Sahad Seven star", "Ma Clg Keerthana",
    "Ins Meenu", "Ma Clg Meenu", "Tal Gp Arshad Vandur", "Zzt Ragna Miss",
]


def _imported_graph():
    """An engine whose graph came from a contact import, as the live one did."""
    eng = make_engine()
    for name in CONTACTS:
        er.create_entity(eng.con, name, "person", eng.tenant_id)
    eng.con.commit()
    return eng


def _names(eng, ids):
    return [eng.describe_entity(i)["name"] for i in ids]


def _people(eng):
    return [r[0] for r in eng.con.execute(
        "SELECT canonical_name FROM entity WHERE tenant_id=? AND kind!='self'",
        (eng.tenant_id,))]


def test_ask_offers_labelled_contacts_not_only_exact_name_matches():
    """The reproduction. "Sahal" is spelled exactly like none of these contacts,
    so an exact-alias question offers nothing and the note sails through."""
    eng = _imported_graph()
    ref = eng.defer_or_ingest("person: Sahal; pre: is in trivandrum"
                              )["pending_reference"]

    assert ref is not None, "four Sahal-ish contacts is not an answer"
    offered = _names(eng, ref.candidate_ids)
    assert "Ma Hst Sahal" in offered
    assert "CSIQ Sahal bro" in offered
    assert ref.reference == "Sahal" and ref.allow_new


def test_nothing_is_written_while_the_question_is_open():
    eng = _imported_graph()
    before = sorted(_people(eng))
    result = eng.defer_or_ingest("person: Sahal; pre: is in trivandrum")

    assert result["pending_reference"] is not None
    assert sorted(_people(eng)) == before, "no speculative node"
    assert eng.con.execute("SELECT COUNT(*) FROM fact").fetchone()[0] == 0
    # The note itself is kept: provenance survives an unanswered question
    # (invariant 2), and it is what gets ingested once the user taps.
    assert eng.con.execute(
        "SELECT raw_transcript FROM note WHERE id=?",
        (result["note_id"],)).fetchone()[0] == "person: Sahal; pre: is in trivandrum"


def test_repeated_unanswered_asks_never_breed_duplicates():
    """The compounding failure: each ignored chip minted another bare "Sahal",
    which then became the only candidate the next note was asked about."""
    eng = _imported_graph()
    for _ in range(5):
        assert eng.defer_or_ingest(
            "person: Sahal; pre: is in trivandrum")["pending_reference"] is not None

    assert "Sahal" not in _people(eng)
    assert sorted(_people(eng)) == sorted(CONTACTS)


def test_answering_binds_the_note_to_the_chosen_contact():
    eng = _imported_graph()
    ref = eng.defer_or_ingest("person: Sahal; pre: is in trivandrum"
                              )["pending_reference"]
    target = next(i for i in ref.candidate_ids
                  if eng.describe_entity(i)["name"] == "CSIQ Sahal bro")

    out = eng.select_reference(ref.id, target)
    assert out["pending_reference"] is None
    rows = eng.con.execute(
        "SELECT entity_id, text FROM fact WHERE tenant_id=?",
        (eng.tenant_id,)).fetchall()
    assert len(rows) == 1 and rows[0]["entity_id"] == target
    assert "Sahal" not in _people(eng)        # still no bare-name node


def test_answering_teaches_the_name_as_an_alias():
    """The answer is training data. "Sahal" must be recorded as an alias of
    whoever the user picked — aliases are what ER blocking searches, so an
    unlearned one means the graph is no wiser for having asked."""
    eng = _imported_graph()
    ref = eng.defer_or_ingest("person: Sahal; pre: is in trivandrum"
                              )["pending_reference"]
    target = next(i for i in ref.candidate_ids
                  if eng.describe_entity(i)["name"] == "CSIQ Sahal bro")
    eng.select_reference(ref.id, target)

    aliases = {r[0] for r in eng.con.execute(
        "SELECT name FROM alias WHERE entity_id=?", (target,))}
    assert aliases == {"CSIQ Sahal bro", "Sahal"}
    assert eng.con.execute(                      # and it is indexed for blocking
        "SELECT COUNT(*) FROM alias_token WHERE entity_id=? AND token='sahal'",
        (target,)).fetchone()[0] >= 1


def test_a_role_phrase_never_becomes_an_alias():
    """"Disha's father" describes Abdul; it is not a name he goes by. Learning it
    would make every later "Disha's father" block onto him by string, which is
    the graph teaching itself a phrase instead of a person."""
    eng = make_engine()
    eng.ingest("person: Disha; person: Abdul; edge: Abdul parent Disha")
    abdul = eng.con.execute(
        "SELECT id FROM entity WHERE canonical_name='Abdul'").fetchone()[0]

    out = eng.defer_or_ingest("person: Disha's father; hea: knee surgery")
    assert out["pending_reference"] is None      # Abdul is the only candidate
    fact = eng.con.execute(
        "SELECT entity_id FROM fact WHERE text='knee surgery'").fetchone()
    assert fact["entity_id"] == abdul, "the phrase must have bound to Abdul"

    aliases = {r[0] for r in eng.con.execute(
        "SELECT name FROM alias WHERE entity_id=?", (abdul,))}
    assert aliases == {"Abdul"}


def test_someone_else_creates_the_entity_only_on_the_answer():
    eng = _imported_graph()
    ref = eng.defer_or_ingest("person: Sahal; pre: is in trivandrum"
                              )["pending_reference"]

    out = eng.select_reference(ref.id, None)
    assert out["pending_reference"] is None
    sahal = eng.con.execute(
        "SELECT id FROM entity WHERE tenant_id=? AND canonical_name='Sahal'",
        (eng.tenant_id,)).fetchone()
    assert sahal is not None, "the user said it is someone new"
    assert eng.con.execute(
        "SELECT COUNT(*) FROM fact WHERE entity_id=?",
        (sahal["id"],)).fetchone()[0] == 1


def test_same_name_collision_always_asks_whatever_er_scores():
    """Two rows literally called "Sahal" have no safe score-based winner
    (invariant 3) — the tie is the user's to break, not the ranker's."""
    eng = _imported_graph()
    a = er.create_entity(eng.con, "Sahal", "person", eng.tenant_id)
    b = er.create_entity(eng.con, "Sahal", "person", eng.tenant_id)
    eng.con.commit()

    ref = eng.defer_or_ingest("person: Sahal; pre: is in trivandrum"
                              )["pending_reference"]
    assert ref is not None
    assert {a, b} <= set(ref.candidate_ids)
    # ...and the labelled contacts still ride along: they are why the exact
    # matches were never the whole slate.
    assert "Ma Hst Sahal" in _names(eng, ref.candidate_ids)


def test_uncontested_exact_name_binds_without_asking():
    """The other half of the contract. Asking "which Keerthana?" when exactly one
    row carries that name and nothing else competes is noise, and noise is how a
    user learns to tap through questions without reading them."""
    eng = make_engine()
    eng.ingest("person: Keerthana; wrk: works at Zoho")
    before = sorted(_people(eng))

    result = eng.defer_or_ingest("person: Keerthana; hea: knee surgery")
    assert result["pending_reference"] is None
    assert sorted(_people(eng)) == before        # bound, not forked
    assert eng.con.execute("SELECT COUNT(*) FROM fact").fetchone()[0] == 2


def test_a_genuinely_new_name_is_never_questioned():
    eng = _imported_graph()
    result = eng.defer_or_ingest("person: Bartholomew Okonkwo; int: chess")
    assert result["pending_reference"] is None
    assert "Bartholomew Okonkwo" in _people(eng)
