"""Production-readiness: messy input from different kinds of users.

Each section is one user persona and the mess they really produce. Cases pin
two things: behaviour that already holds under abuse (so it keeps holding), and
regressions for defects these personas uncovered:

  * self-merge (`/confirm X X`) deleted an entity's aliases/edges/contacts, and
    the shared server connection committed that half-merge on the NEXT request
  * a contact import silently merged two different people who share a name but
    carry different phone numbers (invariant 3)
  * blank names minted nameless entities from every extraction slot
  * a restore dump stored unparseable dates verbatim (invariant 11)
  * BOM CSVs, Google/Outlook column spellings, Android quoted-printable and
    folded vCard lines imported nothing or garbage
  * 64-bit-overflow ids answered 500
"""
import copy
import datetime as dt
import zoneinfo

import pytest
from fastapi.testclient import TestClient

from relation_os import importer
from relation_os.config import Config, ServerConfig
from relation_os.engine import Engine
from relation_os.extract import (ContactOut, EdgeOut, EntityOut, Extraction,
                                 FactOut, FactParticipantOut, GiftOut,
                                 find_window, normalize_extraction)
from relation_os.server import create_app
from tests.conftest import make_engine


def _client(tmp_path):
    return TestClient(create_app(Config(db_path=str(tmp_path / "t.db"),
                                        server=ServerConfig())),
                      raise_server_exceptions=False)


def _names(e: Engine) -> list[str]:
    return [r["canonical_name"] for r in e.con.execute(
        "SELECT canonical_name FROM entity WHERE tenant_id=? AND kind!='self' "
        "ORDER BY id", (e.tenant_id,))]


class _Fixed:
    """An extractor double returning a canned Extraction — the shape a sloppy
    LLM can produce, routed through the real Engine._extract boundary."""

    def __init__(self, ext_factory):
        self.ext_factory = ext_factory

    def extract(self, transcript, note_ts):
        return self.ext_factory()


# ============ persona 1: multilingual user (Malayalam / CJK / Arabic) ==========

@pytest.mark.parametrize("name,fact", [
    ("അർജുൻ", "ചായ ഇഷ്ടമാണ്"),        # Malayalam
    ("王小明", "在阿里巴巴工作"),           # Chinese
    ("محمد", "يحب القهوة"),              # Arabic (RTL)
    ("José Núñez", "café con leche"),     # Latin + diacritics
])
def test_non_latin_names_round_trip_and_rebind(name, fact):
    e = make_engine()
    e.ingest(f"person: {name}; int: {fact}")
    res = e.defer_or_ingest(f"person: {name}; int: second note")
    assert res["pending_reference"] is None, "an uncontested exact name must bind"
    assert _names(e) == [name]
    texts = {f["text"] for f in e.active_facts(e.resolve_lookup(name)[1])}
    assert texts == {fact, "second note"}


def test_distinct_non_latin_names_are_distinct_people():
    """A [a-z] tokenizer yields zero tokens for these and collapses every
    non-Latin contact into one block — they must stay separate people."""
    e = make_engine()
    for n in ("അർജുൻ", "മീര", "ശ്രീധർ", "王小明", "李华"):
        assert e.defer_or_ingest(f"person: {n}; int: x")["pending_reference"] is None
    assert len(_names(e)) == 5


@pytest.mark.parametrize("q", ["ചായ", "阿里巴巴", "😀", "قهوة"])
def test_non_latin_and_emoji_queries_do_not_crash_retrieval(q):
    e = make_engine()
    e.ingest("person: അർജുൻ; int: ചായ ഇഷ്ടമാണ്")
    assert isinstance(e.ask(q), list)


# ============ persona 2: careless typist ======================================

@pytest.mark.parametrize("note", ["", "   ", ";;;;", "person:", "person: ;",
                                  "person:   ; int: stuff",
                                  "int: a fact with no subject at all"])
def test_empty_or_subjectless_notes_create_nobody(note):
    e = make_engine()
    e.ingest(note)
    assert _names(e) == []
    assert e.con.execute("SELECT COUNT(*) FROM fact").fetchone()[0] == 0


def test_case_and_whitespace_variants_are_one_person():
    e = make_engine()
    for n in ("person: Bob; int: a", "person:    Bob   ; int:  b  ",
              "PERSON: BOB; INT: c", "person: bob; int: d"):
        assert e.defer_or_ingest(n)["pending_reference"] is None
    assert _names(e) == ["Bob"]
    assert {f["text"] for f in e.active_facts(e.resolve_lookup("Bob")[1])} == \
        {"a", "b", "c", "d"}


@pytest.mark.parametrize("raw", ["@2026-13-45", "@2025-02-29", "@2026-02-30"])
def test_impossible_dates_are_stored_as_null_not_text(raw):
    e = make_engine()
    e.ingest(f"person: Bob; int: thing {raw}")
    assert e.con.execute("SELECT event_date FROM fact").fetchone()[0] is None


def test_impossible_time_keeps_the_date_drops_the_time():
    e = make_engine()
    e.ingest("person: Bob; loop: call @2027-01-01 25:99")
    row = e.con.execute("SELECT event_date, event_time FROM fact").fetchone()
    assert (row[0], row[1]) == ("2027-01-01", None)


def test_half_written_clauses_never_crash_and_never_mint_junk():
    e = make_engine()
    for n in ("person: Bob; edge: Bob", "person: Bob; edge: Bob knows",
              "person: Bob; contact: phone", "person: Bob; gift: ",
              "person: Bob; int: x | with: ", "person: Bob; int: y | with: (boss)"):
        e.ingest(n)
    assert _names(e) == ["Bob"]
    assert e.con.execute("SELECT COUNT(*) FROM edge").fetchone()[0] == 0
    assert e.con.execute("SELECT COUNT(*) FROM contact").fetchone()[0] == 0
    assert e.con.execute("SELECT COUNT(*) FROM gift").fetchone()[0] == 0


def test_empty_category_clauses_store_no_empty_facts():
    e = make_engine()
    e.ingest("person: Bob; int: ; wrk:   ; loop: ; fam: real one")
    assert [r[0] for r in e.con.execute("SELECT text FROM fact")] == ["real one"]


def test_participant_role_without_a_name_is_ignored_but_named_roles_work():
    e = make_engine()
    e.ingest("person: Bob; int: offsite | with: (boss), Meera (manager)")
    assert _names(e) == ["Bob", "Meera"]
    assert e.con.execute(
        "SELECT fp.role FROM fact_participant fp JOIN entity p ON p.id=fp.entity_id "
        "WHERE p.canonical_name='Meera'").fetchone()[0] == "manager"


# ============ persona 3: sloppy LLM output (blank names in every slot) ========

def _blank_everywhere():
    return Extraction(
        entities=[EntityOut("  ", "person"), EntityOut("", "org"),
                  EntityOut("Arjun", "person")],
        aliases={"": ["x"], "Arjun": ["", "  "]},
        facts=[FactOut("", "orphan text", "int"),
               FactOut("Arjun", "pens", "int",
                       participants=[FactParticipantOut("  ")])],
        edges=[EdgeOut("Arjun", "knows", " "), EdgeOut("", "knows", "Arjun")],
        contacts=[ContactOut("", "phone", "123")],
        gifts=[GiftOut(" ", "book")])


def test_blank_names_in_any_slot_never_mint_an_entity():
    e = make_engine(extractor=_Fixed(_blank_everywhere))
    res = e.defer_or_ingest("anything")
    assert res["pending_reference"] is None
    assert _names(e) == ["Arjun"]
    facts = [tuple(r) for r in e.con.execute("SELECT text FROM fact")]
    assert facts == [("pens",)], "the real fact survives; the orphan is dropped"
    assert e.con.execute("SELECT COUNT(*) FROM edge").fetchone()[0] == 0
    assert e.con.execute("SELECT COUNT(*) FROM alias WHERE trim(name)=''"
                         ).fetchone()[0] == 0


def test_blank_name_guard_is_idempotent():
    ext = normalize_extraction(_blank_everywhere(), "x", 0.0)
    snapshot = repr(ext)
    assert repr(normalize_extraction(ext, "x", 0.0)) == snapshot


# ============ persona 4: contact hoarder (CSV / vCard from real phones) =======

def test_excel_csv_with_byte_order_mark_imports():
    rows = importer.parse("﻿Name,Phone\nArjun Rao,+91 98470 12345\n", "c.csv")
    assert rows == [{"name": "Arjun Rao", "contacts": [
        {"channel": "phone", "value": "+91 98470 12345"}]}]


def test_bom_vcard_is_sniffed_without_an_extension():
    rows = importer.parse("﻿BEGIN:VCARD\nFN:Meera\nTEL:1\nEND:VCARD\n", "")
    assert [r["name"] for r in rows] == ["Meera"]


def test_google_contacts_csv_emails_and_multi_value_phones():
    g = ("First Name,Middle Name,Last Name,E-mail 1 - Label,E-mail 1 - Value,"
         "Phone 1 - Label,Phone 1 - Value,Phone 2 - Label,Phone 2 - Value\n"
         "Arjun,,Rao,* Home,arjun@x.com,Mobile,"
         "+91 98470 12345 ::: +91 94470 54321,Work,0484 2345678\n")
    [row] = importer.parse(g, "contacts.csv")
    assert row["name"] == "Arjun Rao"
    assert sorted((c["channel"], c["value"]) for c in row["contacts"]) == [
        ("email", "arjun@x.com"), ("phone", "+91 94470 54321"),
        ("phone", "+91 98470 12345"), ("phone", "0484 2345678")]


def test_outlook_csv_columns():
    [row] = importer.parse("First Name,Last Name,E-mail Address,Business Phone,"
                           "Home Phone\nMeera,Nair,m@x.com,111,222\n", "o.csv")
    assert row["name"] == "Meera Nair"
    assert sorted((c["channel"], c["value"]) for c in row["contacts"]) == [
        ("email", "m@x.com"), ("phone", "111"), ("phone", "222")]


def test_label_and_type_columns_are_never_read_as_values():
    [row] = importer.parse("Name,Phone 1 - Type,Phone 1 - Value,E-mail 1 - Label\n"
                           "A,Mobile,123,* Home\n", "c.csv")
    assert row["contacts"] == [{"channel": "phone", "value": "123"}]


def _qp(text: str) -> str:
    """QP-encode exactly as Android's vCard 2.1 exporter does (=XX per byte)."""
    return "".join(f"={b:02X}" for b in text.encode("utf-8"))


@pytest.mark.parametrize("name", ["അർജുൻ", "राहुल शर्मा", "王小明"])
def test_android_quoted_printable_vcard_name_is_decoded(name):
    v21 = ("BEGIN:VCARD\r\nVERSION:2.1\r\n"
           f"N;CHARSET=UTF-8;ENCODING=QUOTED-PRINTABLE:;{_qp(name)};;;\r\n"
           f"FN;CHARSET=UTF-8;ENCODING=QUOTED-PRINTABLE:{_qp(name)}\r\n"
           "TEL;CELL:+919847012345\r\nEND:VCARD\r\n")
    assert importer.parse(v21, "a.vcf") == [{"name": name, "contacts": [
        {"channel": "phone", "value": "+919847012345"}]}]


def test_quoted_printable_in_a_legacy_charset():
    v21 = ("BEGIN:VCARD\nFN;CHARSET=ISO-8859-1;ENCODING=QUOTED-PRINTABLE:"
           "Jos=E9 N=FA=F1ez\nEND:VCARD\n")
    assert importer.parse(v21, "a.vcf")[0]["name"] == "José Núñez"


def test_quoted_printable_with_an_unknown_charset_falls_back_to_utf8():
    v21 = (f"BEGIN:VCARD\nFN;CHARSET=X-MADE-UP;QUOTED-PRINTABLE:{_qp('Meera')}\n"
           "END:VCARD\n")
    assert importer.parse(v21, "a.vcf")[0]["name"] == "Meera"


def test_vcard_n_field_with_escaped_semicolon():
    rows = importer.parse("BEGIN:VCARD\nN:Rao\\;Kumar;Arjun;;;\nEND:VCARD\n", "a.vcf")
    assert rows[0]["name"] == "Arjun Rao;Kumar"


def test_phonetic_name_column_is_not_a_phone():
    [row] = importer.parse("Name,Phonetic First Name,Mobile Phone\nA,ay,123\n", "c.csv")
    assert row["contacts"] == [{"channel": "phone", "value": "123"}]


def test_quoted_printable_soft_line_breaks_are_joined():
    v21 = ("BEGIN:VCARD\nVERSION:2.1\n"
           "FN;ENCODING=QUOTED-PRINTABLE:Sreedhar =\n=E0=B4=85\nEND:VCARD\n")
    assert importer.parse(v21, "a.vcf")[0]["name"] == "Sreedhar അ"


def test_folded_vcard_lines_are_unfolded_and_escapes_removed():
    v30 = ("BEGIN:VCARD\nVERSION:3.0\n"
           "FN:Rao\\, Arjun Kumar Venkataraman of the Long N\n ame Family\n"
           "EMAIL;TYPE=INTERNET:arjun.kumar@exam\n\tple.com\n"
           "TEL;TYPE=CELL:+91 98470 12345\nEND:VCARD\n")
    [row] = importer.parse(v30, "a.vcf")
    assert row["name"] == "Rao, Arjun Kumar Venkataraman of the Long Name Family"
    assert {"channel": "email", "value": "arjun.kumar@example.com"} in row["contacts"]


def test_truncated_vcard_keeps_only_complete_cards():
    rows = importer.parse("BEGIN:VCARD\nFN:Half\nTEL:1\nBEGIN:VCARD\nFN:Whole\n"
                          "END:VCARD\n", "a.vcf")
    assert [r["name"] for r in rows] == ["Whole"]


@pytest.mark.parametrize("text", ["", "Name,Phone\n", "\x00\x01binary junk",
                                  "Name,Phone\n,,\n , \n"])
def test_empty_or_garbage_contact_files_yield_nothing(text):
    assert importer.parse(text, "x.csv") == []


def test_same_name_different_phones_are_not_silently_merged():
    """Invariant 3: two cards both named 'Arjun Rao' with disjoint numbers are
    two people until the user says otherwise — never one person with both."""
    e = make_engine()
    r = e.import_contacts([
        {"name": "Arjun Rao", "contacts": [{"channel": "phone", "value": "+91 9000000001"}]},
        {"name": "Arjun Rao", "contacts": [{"channel": "phone", "value": "+91 9000000002"}]},
    ])
    assert _names(e) == ["Arjun Rao", "Arjun Rao"]
    owners = {r2[0] for r2 in e.con.execute("SELECT entity_id FROM contact")}
    assert len(owners) == 2
    # ...and the collision is surfaced for the user, not swallowed.
    assert len(r["needs_review"]) == 1


def test_four_labelled_namesakes_stay_four_people():
    e = make_engine()
    e.import_contacts([{"name": "Ins Meenu", "contacts": [
        {"channel": "phone", "value": f"+91 900000000{i}"}]} for i in range(4)])
    assert _names(e) == ["Ins Meenu"] * 4


def test_same_phone_in_different_formats_is_one_contact():
    e = make_engine()
    r = e.import_contacts([
        {"name": "Arjun Rao", "contacts": [{"channel": "phone", "value": "+91 98470 12345"}]},
        {"name": "Arjun Rao", "contacts": [{"channel": "phone", "value": "098470 12345"}]},
        {"name": "arjun rao", "contacts": [{"channel": "phone", "value": "+91-98470-12345"}]},
    ])
    assert _names(e) == ["Arjun Rao"] and r["needs_review"] == []


def test_exact_name_without_conflicting_identifier_still_merges():
    """The veto only fires on DISJOINT identifiers — a re-import of a card with
    no phone (or the same phone) still folds into the one existing person."""
    e = make_engine()
    e.import_contacts([{"name": "Divya", "contacts": [
        {"channel": "phone", "value": "111"}]}])
    r = e.import_contacts([{"name": "Divya", "contacts": []},
                           {"name": "Divya", "contacts": [
                               {"channel": "email", "value": "d@x.com"}]}])
    assert _names(e) == ["Divya"] and len(r["merged"]) == 2


def test_import_never_queries_contacts_per_row():
    """The disjointness veto reads the in-memory identifier index built by the
    import's one up-front scan — a per-row query was O(contacts) each (the
    planner uses the tenant index), i.e. quadratic over the file."""
    e = make_engine()
    e.import_contacts([{"name": "Arjun Rao", "contacts": [
        {"channel": "phone", "value": "+91 9000000000"}]}])
    seen = []
    e.con.set_trace_callback(seen.append)
    r = e.import_contacts([{"name": "Arjun Rao", "contacts": [
        {"channel": "phone", "value": f"+91 90000{i:05d}"}]} for i in range(1, 21)])
    e.con.set_trace_callback(None)
    assert len(r["created"]) == 20          # every row really reached the veto
    scans = [q for q in seen if "FROM contact" in q]
    assert len(scans) == 1, scans


def test_handle_columns_are_recognized_by_word():
    [row] = importer.parse("Name,Twitter Handle,Username\nA,@a,a_1\n", "c.csv")
    assert sorted(c["value"] for c in row["contacts"]) == ["@a", "a_1"]
    assert {c["channel"] for c in row["contacts"]} == {"handle"}


def test_blank_contact_value_from_an_llm_is_dropped_at_the_boundary():
    e = make_engine(extractor=_Fixed(lambda: Extraction(
        entities=[EntityOut("Arjun")],
        contacts=[ContactOut("Arjun", "phone", "   ")],
        facts=[FactOut("Arjun", "pens", "int")])))
    e.defer_or_ingest("x")
    assert e.con.execute("SELECT COUNT(*) FROM contact").fetchone()[0] == 0


def test_blank_and_whitespace_contact_names_are_skipped():
    e = make_engine()
    r = e.import_contacts([{"name": "   ", "contacts": [
        {"channel": "phone", "value": "1"}]}, {"name": None, "contacts": []}])
    assert r["created"] == [] and _names(e) == []


def test_bom_csv_through_the_http_upload(tmp_path):
    c = _client(tmp_path)
    data = "﻿Name,Phone\nArjun Rao,+91 98470 12345\n".encode("utf-8")
    r = c.post("/v1/import/contacts", files={"file": ("c.csv", data, "text/csv")},
               headers={"X-User-Id": "telegram:hoarder"})
    assert r.status_code == 200 and len(r.json()["created"]) == 1


# ============ persona 5: the restorer (backups, hand-edited dumps) ============

def _populated():
    e = make_engine()
    e.ingest("person: Arjun; int: pens; loop: ring @2027-01-02; "
             "edge: Arjun knows Meera; gift: book @2026-01-01")
    return e


def _restore_into(dump):
    e2 = make_engine()
    return e2, e2.import_graph(e2.prepare_import(dump))


def test_round_trip_preserves_stale_history():
    e = _populated()
    fid = e.con.execute("SELECT id FROM fact WHERE text='pens'").fetchone()[0]
    e.supersede_fact(fid)
    e2, _ = _restore_into(e.export())
    rows = dict(e2.con.execute("SELECT text, status FROM fact").fetchall())
    assert rows == {"pens": "stale", "ring": "active"}


@pytest.mark.parametrize("bad", ["next tuesday", "2026-13-01", "", "15/01/2027"])
def test_restore_never_stores_an_unparseable_date(bad):
    d = copy.deepcopy(_populated().export())
    for f in d["facts"]:
        f["event_date"], f["event_time"] = bad, "25:99"
    for g in d["gifts"]:
        g["event_date"] = bad
    e2, _ = _restore_into(d)
    assert {r[0] for r in e2.con.execute("SELECT event_date FROM fact")} == {None}
    assert {r[0] for r in e2.con.execute("SELECT event_time FROM fact")} == {None}
    assert {r[0] for r in e2.con.execute("SELECT event_date FROM gift")} == {None}


def test_restore_keeps_good_dates_verbatim():
    e2, _ = _restore_into(_populated().export())
    assert e2.con.execute("SELECT event_date FROM fact WHERE text='ring'"
                          ).fetchone()[0] == "2027-01-02"
    assert e2.con.execute("SELECT event_date FROM gift").fetchone()[0] == "2026-01-01"


@pytest.mark.parametrize("table,status", [("facts", "deleted"), ("edges", "gone"),
                                          ("facts", "ACTIVE ")])
def test_restore_rejects_unknown_status(table, status):
    d = copy.deepcopy(_populated().export())
    d[table][0]["status"] = status
    e2 = make_engine()
    with pytest.raises(ValueError, match="status"):
        e2.import_graph(e2.prepare_import(d))


@pytest.mark.parametrize("table,field,bad", [
    ("facts", "created_at", "yesterday"),     # used to crash every later slice
    ("facts", "created_at", 1e20),            # ...and this every later briefing
    ("notes", "created_at", "2026-01-01"),
    ("edges", "created_at", float("nan")),
    ("facts", "category", "zzz"),             # used to be a raw IntegrityError
    ("facts", "category", None),
])
def test_restore_refuses_fields_the_readers_cannot_use(table, field, bad):
    d = copy.deepcopy(_populated().export())
    d[table][0][field] = bad
    e2 = make_engine()
    with pytest.raises(ValueError, match=field):
        e2.import_graph(e2.prepare_import(d))


def test_restore_keeps_exact_timestamps_and_defaults_missing_ones():
    e = _populated()
    d = copy.deepcopy(e.export())
    kept = d["facts"][0]["created_at"]
    del d["facts"][1]["created_at"]
    e2, _ = _restore_into(d)
    stamps = [r[0] for r in e2.con.execute("SELECT created_at FROM fact ORDER BY id")]
    assert stamps[0] == kept and stamps[1] is not None


def test_restore_rejects_a_dump_with_two_selves():
    d = copy.deepcopy(_populated().export())
    d["entities"][1]["kind"] = "self"
    e2 = make_engine()
    with pytest.raises(ValueError, match="self"):
        e2.import_graph(e2.prepare_import(d))


@pytest.mark.parametrize("mutate", [
    lambda d: d["facts"][0].__setitem__("entity_id", 9999),
    lambda d: d["edges"][0].__setitem__("entity_b", 9999),
    lambda d: d["entities"][1].__setitem__("kind", "self"),
    lambda d: d["facts"][0].__setitem__("status", "deleted"),
])
def test_a_failed_restore_leaves_the_live_graph_untouched(mutate):
    e = _populated()
    before = (_names(e), [tuple(r) for r in e.con.execute(
        "SELECT text, status FROM fact ORDER BY id")])
    d = copy.deepcopy(e.export())
    mutate(d)
    with pytest.raises(ValueError):
        e.import_graph(e.prepare_import(d))
    assert not e.con.in_transaction
    assert (_names(e), [tuple(r) for r in e.con.execute(
        "SELECT text, status FROM fact ORDER BY id")]) == before


@pytest.mark.parametrize("dump", [{}, {"entities": "oops", "notes": [], "facts": []},
                                  {"entities": [], "notes": [], "facts": None}])
def test_structurally_wrong_dumps_are_refused(dump):
    with pytest.raises(ValueError):
        make_engine().prepare_import(dump)


def test_restore_dump_with_bad_date_through_http(tmp_path):
    import json
    c, h = _client(tmp_path), {"X-User-Id": "telegram:restorer"}
    c.post("/v1/notes", json={"text": "person: Arjun; loop: ring @2027-01-02"}, headers=h)
    dump = c.get("/v1/export", headers=h).json()
    dump["facts"][0]["status"] = "deleted"
    r = c.post("/v1/import/graph", headers=h, files={
        "file": ("d.json", json.dumps(dump).encode(), "application/json")})
    assert r.status_code == 422
    assert [f["text"] for f in c.get("/v1/facts", headers=h).json()["facts"]] == ["ring"]


# ============ persona 6: a family sharing one bot (multi-tenant) ==============

def test_one_tenant_can_never_touch_anothers_ids(tmp_path):
    c = _client(tmp_path)
    A, B = {"X-User-Id": "telegram:alice"}, {"X-User-Id": "telegram:bob"}
    c.post("/v1/notes", json={"text": "person: Arjun; int: pens; "
                           "loop: call @2027-01-05; edge: Arjun knows Meera"},
           headers=A)
    c.post("/v1/media", headers=A, data={"person": "Arjun"},
           files={"file": ("p.jpg", b"\xff\xd8jpeg", "image/jpeg")})
    facts = c.get("/v1/facts", headers=A).json()["facts"]
    graph = c.get("/v1/graph", headers=A).json()
    fid, eid = facts[0]["fact_id"], graph["edges"][0]["edge_id"]
    arjun = next(n["id"] for n in graph["nodes"] if n["name"] == "Arjun")
    meera = next(n["id"] for n in graph["nodes"] if n["name"] == "Meera")

    attempts = [
        c.post(f"/v1/forget/{fid}", headers=B),
        c.post(f"/v1/loops/{fid}/resolve", headers=B),
        c.post(f"/v1/split/{fid}", headers=B),
        c.post(f"/v1/forget-edge/{eid}", headers=B),
        c.post("/v1/confirm", json={"dup_id": meera, "target_id": arjun}, headers=B),
        c.post("/v1/alias", json={"name": f"#{arjun}", "alias": "hacked"}, headers=B),
        c.get("/v1/facts", params={"entity_id": arjun}, headers=B),
        c.get("/v1/graph", params={"entity_id": arjun}, headers=B),
        c.get("/v1/media/file/1", headers=B),
    ]
    assert all(400 <= r.status_code < 500 for r in attempts), \
        [(r.request.url.path, r.status_code) for r in attempts]
    assert c.get("/v1/facts", headers=A).json()["facts"] == facts
    assert c.get("/v1/graph", headers=A).json() == graph
    assert c.get("/v1/entities", headers=B).json()["total"] == 0


def test_same_name_in_two_tenants_is_two_unrelated_people(tmp_path):
    c = _client(tmp_path)
    for uid, fact in (("mom", "likes tea"), ("son", "likes coffee")):
        r = c.post("/v1/notes", json={"text": f"person: Arjun; int: {fact}"},
                   headers={"X-User-Id": f"telegram:{uid}"})
        assert r.json()["pending_references"] == []
    for uid, fact in (("mom", "likes tea"), ("son", "likes coffee")):
        got = c.get("/v1/facts", params={"person": "Arjun"},
                    headers={"X-User-Id": f"telegram:{uid}"}).json()["facts"]
        assert [f["text"] for f in got] == [fact]


# ============ persona 7: fat-finger admin (merges, ids, overflow) =============

def test_merging_an_entity_into_itself_is_refused_and_loses_nothing():
    e = make_engine()
    e.ingest("person: Arjun; int: pens; contact: phone 999; edge: Arjun knows Meera")
    e.ingest("person: Raju; contact: phone 111")
    for name in ("Arjun", "Raju"):
        pid = e.resolve_lookup(name)[1]
        with pytest.raises(ValueError, match="itself"):
            e.merge_entity(pid, pid)
    assert _names(e) == ["Arjun", "Meera", "Raju"]
    assert e.con.execute("SELECT COUNT(*) FROM edge WHERE status='active'"
                         ).fetchone()[0] == 1
    assert e.con.execute("SELECT COUNT(*) FROM contact").fetchone()[0] == 2


def test_self_merge_over_http_never_corrupts_the_next_write(tmp_path):
    c, h = _client(tmp_path), {"X-User-Id": "telegram:admin"}
    c.post("/v1/notes", json={"text": "person: Arjun; int: pens; "
                           "edge: Arjun knows Meera"}, headers=h)
    arjun = c.get("/v1/facts", params={"person": "Arjun"}, headers=h)
    pid = next(n["id"] for n in c.get("/v1/graph", headers=h).json()["nodes"]
               if n["name"] == "Arjun")
    r = c.post("/v1/confirm", json={"dup_id": pid, "target_id": pid}, headers=h)
    assert r.status_code == 404
    c.post("/v1/notes", json={"text": "person: Divya; int: chess"}, headers=h)
    assert c.get("/v1/facts", params={"person": "Arjun"}, headers=h).json() == \
        arjun.json()
    assert len(c.get("/v1/graph", headers=h).json()["edges"]) == 1


def test_a_request_that_fails_mid_write_is_rolled_back(tmp_path, monkeypatch):
    """The server shares ONE connection. A handler that writes and then raises
    must not leave its half-done write for the next request's commit."""
    c, h = _client(tmp_path), {"X-User-Id": "telegram:u"}
    c.post("/v1/notes", json={"text": "person: Arjun; int: pens"}, headers=h)
    fid = c.get("/v1/facts", headers=h).json()["facts"][0]["fact_id"]

    def half_then_boom(self, old_fact_id, new_fact_id=None):
        self.con.execute("UPDATE fact SET status='stale' WHERE id=?", (old_fact_id,))
        raise RuntimeError("provider exploded mid-write")
    monkeypatch.setattr(Engine, "supersede_fact", half_then_boom)
    assert c.post(f"/v1/forget/{fid}", headers=h).status_code == 500
    monkeypatch.undo()

    c.post("/v1/notes", json={"text": "person: Divya; int: chess"}, headers=h)
    assert [f["text"] for f in c.get("/v1/facts", params={"person": "Arjun"},
                                     headers=h).json()["facts"]] == ["pens"]


@pytest.mark.parametrize("method,path,params", [
    ("post", f"/v1/forget/{2**63}", None),
    ("post", f"/v1/loops/{2**63}/resolve", None),
    ("post", f"/v1/split/{2**63}", None),
    ("post", f"/v1/forget-edge/{2**63}", None),
    ("get", "/v1/entities", {"offset": 2**63}),
    ("get", "/v1/media/file/" + str(2**64), None),
    ("get", "/v1/ask", {"q": "x", "top": 2**63}),
    ("get", "/v1/facts", {"entity_id": 2**63}),
])
def test_ids_beyond_64_bits_are_client_errors_not_500(tmp_path, method, path, params):
    c = _client(tmp_path)
    r = getattr(c, method)(path, params=params, headers={"X-User-Id": "telegram:u"})
    assert r.status_code == 422, (r.status_code, r.text)


@pytest.mark.parametrize("path,body", [
    ("/v1/confirm", {"dup_id": 2**63, "target_id": 1}),
    ("/v1/references/1/select", {"candidate_id": 2**64}),
])
def test_body_ids_beyond_64_bits_are_rejected_at_the_boundary(tmp_path, path, body):
    r = _client(tmp_path).post(path, json=body, headers={"X-User-Id": "telegram:u"})
    assert r.status_code == 422


def test_merge_with_self_node_is_refused():
    e = make_engine()
    e.ingest("person: Arjun; int: pens")
    with pytest.raises(ValueError):
        e.merge_entity(e.self_id, e.resolve_lookup("Arjun")[1])


# ============ persona 8: adversarial / weird input ===========================

# (';' is the grammar's clause separator, so the classic payload is spelt
# without it here; the LLM path hands names over as JSON fields, not clauses.)
@pytest.mark.parametrize("name", ["Robert') DROP TABLE fact --",
                                  "%", "_", "O'Brien", "a\"b", "Tab\tName"])
def test_hostile_names_are_stored_literally(name):
    e = make_engine()
    e.ingest(f"person: {name}; int: x")
    assert e.resolve_lookup(name)[0] == "bind"
    assert e.con.execute("SELECT COUNT(*) FROM fact").fetchone()[0] == 1


@pytest.mark.parametrize("q", ['"', '*', 'NEAR(', 'a AND', '-', 'OR', '"unbalanced',
                               "it's", '(', 'col:val', '^', '', '   ', 'x' * 5000])
def test_fts_operator_soup_never_crashes_retrieval(q, tmp_path):
    e = make_engine()
    e.ingest("person: Arjun; int: fountain pens")
    assert isinstance(e.ask(q), list)


def test_fts_soup_over_http(tmp_path):
    c, h = _client(tmp_path), {"X-User-Id": "telegram:u"}
    c.post("/v1/notes", json={"text": "person: Arjun; int: fountain pens"}, headers=h)
    for q in ('"', 'NEAR(', 'a AND', '*'):
        assert c.get("/v1/ask", params={"q": q}, headers=h).status_code == 200


@pytest.mark.parametrize("pronoun", ["she", "He", "they", "them"])
def test_a_pronoun_as_subject_never_becomes_a_person(pronoun):
    e = make_engine()
    e.ingest(f"person: {pronoun}; int: likes jazz")
    assert _names(e) == []


@pytest.mark.parametrize("me", ["me", "I", "myself", "the user"])
def test_self_words_land_on_the_one_self_node(me):
    e = make_engine()
    e.ingest(f"person: {me}; wrk: Zoho")
    assert _names(e) == []
    assert e.con.execute("SELECT entity_id FROM fact").fetchone()[0] == e.self_id


def test_very_long_note_does_not_crash():
    e = make_engine()
    e.ingest("person: Arjun; " + "; ".join(f"int: hobby {i}" for i in range(500)))
    assert e.con.execute("SELECT COUNT(*) FROM fact").fetchone()[0] == 500
    assert len(e.briefing("Arjun")) <= 3          # invariant 4 under load


def test_missing_or_blank_tenant_header_is_401(tmp_path):
    c = _client(tmp_path)
    assert c.post("/v1/notes", json={"text": "x"}).status_code == 401
    assert c.post("/v1/notes", json={"text": "x"},
                  headers={"X-User-Id": "  "}).status_code == 401


@pytest.mark.parametrize("body", [None, {"text": None}, {"txt": "x"}, {"text": 5}])
def test_malformed_note_bodies_are_422(tmp_path, body):
    c = _client(tmp_path)
    r = c.post("/v1/notes", json=body, headers={"X-User-Id": "telegram:u"})
    assert r.status_code == 422


def test_clear_without_the_exact_phrase_never_wipes(tmp_path):
    c, h = _client(tmp_path), {"X-User-Id": "telegram:u"}
    c.post("/v1/notes", json={"text": "person: Arjun; int: pens"}, headers=h)
    for body in (None, {}, {"confirm": "yes"}, {"confirm": "DELETE EVERYTHING "}):
        assert c.post("/v1/clear", json=body, headers=h).status_code == 422
    assert c.get("/v1/entities", headers=h).json()["total"] == 1


# ============ persona 9: night owl across timezones ==========================

@pytest.mark.parametrize("today,phrase,expect", [
    (dt.date(2026, 12, 31), "next month", ("2027-01-01", "2027-01-31")),
    (dt.date(2026, 12, 31), "next week", ("2027-01-04", "2027-01-10")),
    (dt.date(2026, 12, 31), "this weekend", ("2027-01-02", "2027-01-03")),
    (dt.date(2027, 1, 1), "last month", ("2026-12-01", "2026-12-31")),
    (dt.date(2027, 1, 1), "last week", ("2026-12-21", "2026-12-27")),
    (dt.date(2024, 2, 29), "next year", ("2025-01-01", "2025-12-31")),
    (dt.date(2024, 2, 29), "this month", ("2024-02-01", "2024-02-29")),
    (dt.date(2027, 1, 1), "next month", ("2027-02-01", "2027-02-28")),
])
def test_windows_across_year_wrap_and_leap_day(today, phrase, expect):
    w = find_window(f"anything {phrase}?", today)
    assert (w.start, w.end) == expect


def test_unlisted_phrases_resolve_to_no_window_not_a_guess():
    assert find_window("anything in a fortnight-ish?", dt.date(2026, 12, 15)) is None


def test_yesterday_follows_the_tenants_clock_not_the_servers(tmp_path):
    """A note at 00:30 in Kiritimati (UTC+14) is still the previous day in
    UTC. The tenant's 'today' must come from its own tz (invariant 17)."""
    e = make_engine()
    e.con.execute("UPDATE tenant SET tz='Pacific/Kiritimati' WHERE id=?",
                  (e.tenant_id,))
    e = Engine(e.con, e.extractor, e.tenant_id)   # tz is read per Engine
    ts = dt.datetime(2027, 1, 1, 0, 30,
                     tzinfo=zoneinfo.ZoneInfo("Pacific/Kiritimati")).timestamp()
    assert e.today_date(ts) == dt.date(2027, 1, 1)
    assert dt.datetime.fromtimestamp(ts, dt.timezone.utc).date() == dt.date(2026, 12, 31)


@pytest.mark.parametrize("raw", ["Mars/Olympus", "", "UTC+5:30", "../../etc/passwd"])
def test_bogus_timezones_are_refused_or_cleared(tmp_path, raw):
    c, h = _client(tmp_path), {"X-User-Id": "telegram:u"}
    r = c.post("/v1/tenant/tz", json={"tz": raw}, headers=h)
    assert r.status_code in (200, 422)
    if r.status_code == 200:
        assert r.json()["tz"] is None


def test_yearly_birthday_on_feb_29_survives_a_non_leap_year():
    e = make_engine()
    e.ingest("person: Leap; fam: birthday @2000-02-29 !yearly")
    assert e.briefing("Leap")                        # never crashes, still ranks
