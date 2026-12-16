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


# ============ persona 10: the editor on a flaky connection ===================
# Fixes typos by EDITING the message, taps send on a train, and the bot
# retries every dropped request. Regressions pinned here:
#   * an edited message kept its message id, so its key replayed the ORIGINAL
#     note's receipt and the edit was silently dropped
#   * a key reused for a different request replayed the first one (now 422)
#   * a retried correction corrected twice (/message and /correct ignored keys)
#   * an edited command or caption re-ran the command / re-sent the file

def _bot_on(c, monkeypatch):
    """The real bot against the real server, in-process: the bot's one HTTP
    seam forwards to the TestClient, errors raised the way urllib raises them."""
    import io
    import urllib.error

    from relation_os import telegram_bot as tb

    def http(method, url, payload=None, headers=None):
        if ":8321" not in url:                 # Telegram itself: acknowledged
            return {"ok": True}
        path = url.split(":8321", 1)[1]
        r = c.request(method, path, json=payload, headers=headers or {})
        if r.status_code >= 400:
            raise urllib.error.HTTPError(url, r.status_code, "x", {},
                                         io.BytesIO(r.content))
        return r.json()
    monkeypatch.setattr(tb, "_http", http)
    bot = tb.Bot(Config(server=ServerConfig()))
    route = bot.route
    bot.route = lambda chat, msg: _text(route(chat, msg))  # noqa: E731
    return bot


def _text(reply):
    """A bot answer as the user reads it (a Reply carries buttons too)."""
    return getattr(reply, "text", reply)


def _msg(mid, text, edit_date=None, uid=7):
    m = {"message_id": mid, "from": {"id": uid}, "text": text}
    if edit_date is not None:
        m["edit_date"] = edit_date
    return m


def _facts(c, uid=7):
    """(text, status) of every fact the user has, stale included."""
    dump = c.get("/v1/export", headers={"X-User-Id": f"telegram:{uid}"}).json()
    return [(f["text"], f["status"]) for f in dump["facts"]]


def test_an_edited_message_replaces_what_its_original_saved(tmp_path, monkeypatch):
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    bot.route(70, _msg(1, "person: Arjun; int: chss"))
    reply = bot.route(70, _msg(1, "person: Arjun; int: chess", edit_date=1001))
    assert "updated" in reply and "chess" in reply
    assert _facts(c) == [("chss", "stale"), ("chess", "active")]


def test_every_edit_replaces_the_previous_version_not_just_the_first(
        tmp_path, monkeypatch):
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    bot.route(70, _msg(1, "person: Arjun; int: chss"))
    bot.route(70, _msg(1, "person: Arjun; int: chess", edit_date=1001))
    bot.route(70, _msg(1, "person: Arjun; int: chess and go", edit_date=1002))
    assert [t for t, s in _facts(c) if s == "active"] == ["chess and go"]
    dump = c.get("/v1/export", headers={"X-User-Id": "telegram:7"}).json()
    first = dump["notes"][0]["id"]
    assert [n["revises_note_id"] for n in dump["notes"]] == [None, first, first]


def test_a_redelivered_edit_is_applied_once(tmp_path, monkeypatch):
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    bot.route(70, _msg(1, "person: Arjun; int: chss"))
    edit = _msg(1, "person: Arjun; int: chess", edit_date=1001)
    bot.route(70, edit)
    again = bot.route(70, edit)                  # Telegram redelivers an update
    assert "chess" in again
    assert _facts(c) == [("chss", "stale"), ("chess", "active")]


def test_an_edit_does_not_argue_with_the_version_it_replaces(tmp_path, monkeypatch):
    """The old wording is retired BEFORE the edit is analyzed: a job named in
    the typo'd version must not turn the fix into "job change, or a different
    Arjun?", and the old edge is retracted with the edit as its provenance."""
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    bot.route(70, _msg(1, "person: Arjun; org: Zoho; edge: Arjun works_at Zoho"))
    reply = bot.route(70, _msg(
        1, "person: Arjun; org: Infosys; edge: Arjun works_at Infosys",
        edit_date=1001))
    assert "which" not in reply.lower() and "updated" in reply
    dump = c.get("/v1/export", headers={"X-User-Id": "telegram:7"}).json()
    edit_note = dump["notes"][-1]["id"]
    edges = {(e["relation"], e["status"], e["retracted_note_id"])
             for e in dump["edges"]}
    assert ("works_at", "stale", edit_note) in edges
    assert ("works_at", "active", None) in edges


def test_an_edit_that_repeats_a_relationship_keeps_it(tmp_path, monkeypatch):
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    bot.route(70, _msg(1, "person: Arjun; int: chss; edge: Arjun knows Meera"))
    bot.route(70, _msg(1, "person: Arjun; int: chess; edge: Arjun knows Meera",
                       edit_date=1001))
    dump = c.get("/v1/export", headers={"X-User-Id": "telegram:7"}).json()
    assert [(e["relation"], e["status"]) for e in dump["edges"]] == [
        ("knows", "active")]


def test_editing_a_parked_note_closes_its_question(tmp_path, monkeypatch):
    c, h = _client(tmp_path), {"X-User-Id": "telegram:7"}
    c.post("/v1/notes", json={"text": "person: Arjun; int: tea"}, headers=h)
    namesake = c.post("/v1/notes", json={"text": "person: another Arjun; wrk: pilot"},
                      headers=h).json()["pending_references"][0]
    c.post(f"/v1/references/{namesake['id']}/select", json={"candidate_id": None},
           headers=h)                            # "someone else": two Arjuns now
    bot = _bot_on(c, monkeypatch)
    ask = c.post("/v1/notes", json={"text": "person: Arjun; int: golf"},
                 headers={**h, "Idempotency-Key": "70:5"}).json()
    ref = ask["pending_references"][0]
    bot.route(70, _msg(5, "person: Divya; int: golf", edit_date=1001))
    stale = c.post(f"/v1/references/{ref['id']}/select",
                   json={"candidate_id": ref["candidates"][0]["id"]}, headers=h)
    assert stale.status_code == 422                     # the old chip is closed
    assert ("golf", "active") in _facts(c)
    assert len([t for t, _ in _facts(c) if t == "golf"]) == 1


def test_an_edited_question_is_answered_again_and_retires_nothing(
        tmp_path, monkeypatch):
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    bot.route(70, _msg(1, "person: Arjun; int: chess"))
    bot.route(70, _msg(2, "who is arjn?"))
    bot.route(70, _msg(2, "who is arjun?", edit_date=1001))
    assert _facts(c) == [("chess", "active")]


def test_an_edit_can_only_revise_the_editors_own_note(tmp_path):
    """`revises` is a key, and keys are per user: naming someone else's key
    revises nothing of theirs."""
    c = _client(tmp_path)
    A, B = {"X-User-Id": "telegram:1"}, {"X-User-Id": "telegram:2"}
    c.post("/v1/notes", json={"text": "person: Arjun; int: chess"},
           headers={**A, "Idempotency-Key": "1:1"})
    r = c.post("/v1/notes", json={"text": "person: Arjun; int: go",
                                  "revises": "1:1"},
               headers={**B, "Idempotency-Key": "2:1"}).json()
    assert r["revises_note_id"] is None
    assert _facts(c, uid=1) == [("chess", "active")]


@pytest.mark.parametrize("revises", ["", " 1:1", "x" * 300, "a\nb"])
def test_a_malformed_revises_key_is_refused(tmp_path, revises):
    c, h = _client(tmp_path), {"X-User-Id": "telegram:1"}
    r = c.post("/v1/notes", json={"text": "person: A; int: b", "revises": revises},
               headers=h)
    assert r.status_code == 422 and "revises" in r.json()["detail"]
    assert _facts(c, uid=1) == []


@pytest.mark.parametrize("edited", [
    _msg(3, "/forget 2", edit_date=1001),
    _msg(3, "/clear", edit_date=1001),
    {"message_id": 3, "from": {"id": 7}, "edit_date": 1001,
     "photo": [{"file_id": "p"}], "caption": "Arjun"},
    {"message_id": 3, "from": {"id": 7}, "edit_date": 1001,
     "document": {"file_id": "d", "file_name": "c.csv"}, "caption": "x"},
])
def test_an_edited_command_or_caption_is_never_run_again(monkeypatch, edited):
    from relation_os import telegram_bot as tb
    calls = []
    monkeypatch.setattr(tb, "_http", lambda *a, **k: calls.append(a) or {})
    reply = tb.Bot(Config()).route(70, edited)
    assert calls == [] and "send that again" in reply


def test_the_same_key_for_a_different_request_is_refused(tmp_path):
    c, h = _client(tmp_path), {"X-User-Id": "telegram:7", "Idempotency-Key": "7:1"}
    c.post("/v1/notes", json={"text": "person: Arjun; int: chess"}, headers=h)
    r = c.post("/v1/notes", json={"text": "person: Arjun; int: tennis"}, headers=h)
    assert r.status_code == 422 and "Idempotency-Key" in r.json()["detail"]
    assert _facts(c) == [("chess", "active")]


@pytest.mark.parametrize("route", ["/v1/message", "/v1/correct"])
def test_a_key_is_bound_to_its_route(tmp_path, route):
    c, h = _client(tmp_path), {"X-User-Id": "telegram:7", "Idempotency-Key": "7:1"}
    c.post("/v1/notes", json={"text": "person: Arjun; int: chess"}, headers=h)
    r = c.post(route, json={"text": "person: Arjun; int: chess"}, headers=h)
    assert r.status_code == 422
    assert _facts(c) == [("chess", "active")]


def test_a_retried_correction_corrects_once(tmp_path):
    c, h = _client(tmp_path), {"X-User-Id": "telegram:7"}
    c.post("/v1/notes", json={"text": "person: Arjun; wrk: works at Infosys"},
           headers=h)
    fix = {"text": "person: Arjun; wrk: works at Voicestack"}
    first = c.post("/v1/correct", json=fix,
                   headers={**h, "Idempotency-Key": "7:9"}).json()
    again = c.post("/v1/correct", json=fix,
                   headers={**h, "Idempotency-Key": "7:9"}).json()
    assert [f["text"] for f in first["retracted_facts"]] == ["works at Infosys"]
    assert again["replayed"] and not first["replayed"]
    assert {k: v for k, v in again.items() if k != "replayed"} == {
        k: v for k, v in first.items() if k != "replayed"}
    assert _facts(c) == [("works at Infosys", "stale"),
                         ("works at Voicestack", "active")]


def test_a_retried_correction_message_is_not_reclassified(tmp_path, monkeypatch):
    from relation_os import config as cfg_mod
    from relation_os.intent import RuleIntentClassifier
    calls = []

    class Counting(RuleIntentClassifier):
        def classify(self, text):
            calls.append(text)
            return super().classify(text)
    monkeypatch.setattr(cfg_mod, "build_intent_classifier", lambda cfg: Counting())
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    bot.route(70, _msg(1, "person: Arjun; wrk: works at Infosys"))
    fix = _msg(2, "person: Arjun; wrk: works at Voicestack, not Infosys")
    first, again = bot.route(70, fix), bot.route(70, fix)
    assert first == again and len(calls) == 2           # note + one correction
    assert _facts(c) == [("works at Infosys", "stale"),
                         ("works at Voicestack, not Infosys", "active")]


def test_a_correction_retry_answers_what_was_decided_then(tmp_path):
    """The stored outcome, not a re-derivation: what the correction retracted
    stays its answer even after later notes change the graph."""
    c, h = _client(tmp_path), {"X-User-Id": "telegram:7"}
    c.post("/v1/notes", json={"text": "person: Arjun; wrk: works at Infosys"},
           headers=h)
    fix = {"text": "person: Arjun; wrk: works at Voicestack"}
    first = c.post("/v1/correct", json=fix,
                   headers={**h, "Idempotency-Key": "7:9"}).json()
    c.post("/v1/forget/%d" % first["facts"][0]["id"], headers=h)
    again = c.post("/v1/correct", json=fix,
                   headers={**h, "Idempotency-Key": "7:9"}).json()
    assert again["retracted_facts"] == first["retracted_facts"]
    assert again["facts"] == first["facts"]


def test_a_correction_that_raced_its_retry_writes_once(tmp_path, monkeypatch):
    """Both attempts plan outside the lock; the other attempt commits the same
    keyed correction while this one is still planning — phase C checks the key
    again and answers the other attempt's outcome instead of correcting twice."""
    from relation_os import config as cfg_mod
    from relation_os.engine import ClientRequest
    c, h = _client(tmp_path), {"X-User-Id": "telegram:7", "Idempotency-Key": "7:9"}
    c.post("/v1/notes", json={"text": "person: Arjun; wrk: works at Infosys"},
           headers={"X-User-Id": "telegram:7"})
    fix = {"text": "person: Arjun; wrk: works at Voicestack"}
    real = cfg_mod.build_corrector
    raced = []

    def build(cfg, eng, synth):
        corrector = real(cfg, eng, synth)
        plan_b = corrector.phase_b

        def phase_b(text, ctx):
            plan = plan_b(text, ctx)
            if not raced:                        # the other attempt lands now
                other = real(cfg, eng, synth)
                req = ClientRequest.of("7:9", "correct", text)
                done = other.phase_c(text, other.phase_b(text, other.phase_a(text)),
                                     req)
                eng.record_receipt(done.note_id, {"note_id": done.note_id})
                raced.append(done.note_id)
            return plan
        corrector.phase_b = phase_b
        return corrector
    monkeypatch.setattr(cfg_mod, "build_corrector", build)
    late = c.post("/v1/correct", json=fix, headers=h).json()
    assert late == {"note_id": raced[0], "replayed": True}
    assert _facts(c) == [("works at Infosys", "stale"),
                         ("works at Voicestack", "active")]


def test_an_unkeyed_correction_is_never_deduplicated(tmp_path):
    c, h = _client(tmp_path), {"X-User-Id": "telegram:7"}
    fix = {"text": "person: Arjun; wrk: works at Voicestack"}
    a = c.post("/v1/correct", json=fix, headers=h).json()
    b = c.post("/v1/correct", json=fix, headers=h).json()
    assert a["note_id"] != b["note_id"] and not b["replayed"]


def test_an_old_v3_key_still_replays_after_the_upgrade(tmp_path):
    """A note keyed before fingerprints existed has none: the key alone stands
    for its request, so a retry straddling the upgrade still writes once."""
    from relation_os import db
    from tests.conftest import v1_database
    path = str(tmp_path / "v3.db")
    con, tids = v1_database(path, users=("7",))
    con.execute("PRAGMA foreign_keys=OFF")     # as migrate() does for a rebuild
    for m in db.MIGRATIONS[1:3]:               # v1 -> v3, the release before
        db._apply_step(con, m)
    con.execute("PRAGMA foreign_keys=ON")
    con.execute(                               # what v3 wrote: a key, no fingerprint
        "INSERT INTO note(tenant_id, raw_transcript, created_at, client_key) "
        "VALUES(?,?,?,?)", (tids["7"], "person: Arjun; int: chess", 1.0, "7:1"))
    con.commit()
    con.close()
    db.upgrade_file(path)
    c = TestClient(create_app(Config(db_path=path, server=ServerConfig())))
    r = c.post("/v1/notes", json={"text": "person: Arjun; int: chess"},
               headers={"X-User-Id": "telegram:7", "Idempotency-Key": "7:1"}).json()
    assert r["replayed"]


def test_revision_reads_are_index_searches():
    from relation_os import db
    con = db.connect(":memory:")
    plans = {
        "note_revises": "SELECT id FROM note WHERE revises_note_id=?",
        "fact_source_note": "SELECT id FROM fact WHERE tenant_id=? AND source_note_id=?",
        "edge_source_note": "SELECT rowid FROM edge WHERE tenant_id=? AND source_note_id=?",
    }
    for index, sql in plans.items():
        plan = " ".join(r[3] for r in con.execute(
            "EXPLAIN QUERY PLAN " + sql, (1,) * sql.count("?")))
        assert index in plan, (index, plan)


def test_fingerprints_never_confuse_two_requests():
    from relation_os.engine import ClientRequest
    of = ClientRequest.of
    assert of(None, "x") is None
    assert of("k", "ab", "c").fingerprint != of("k", "a", "bc").fingerprint
    assert of("k", "notes", None).fingerprint != of("k", "notes", "").fingerprint
    assert of("k", "notes", "x").fingerprint == of("k", "notes", "x").fingerprint
    assert of("😀:1", b"\x00audio").key == "😀:1"      # any printable key


def test_a_revision_survives_export_and_restore(tmp_path, monkeypatch):
    import json
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    bot.route(70, _msg(1, "person: Arjun; int: chss"))
    bot.route(70, _msg(1, "person: Arjun; int: chess", edit_date=1001))
    h = {"X-User-Id": "telegram:7"}
    dump = c.get("/v1/export", headers=h).json()
    r = c.post("/v1/import/graph", headers=h, files={
        "file": ("d.json", json.dumps(dump).encode(), "application/json")})
    assert r.status_code == 200
    back = c.get("/v1/export", headers=h).json()
    ids = [n["id"] for n in back["notes"]]
    assert [n["revises_note_id"] for n in back["notes"]] == [None, ids[0]]


@pytest.mark.parametrize("revises", ["self", 999])
def test_a_dump_with_a_broken_revision_link_is_refused(tmp_path, revises):
    import json
    c, h = _client(tmp_path), {"X-User-Id": "telegram:7"}
    c.post("/v1/notes", json={"text": "person: Arjun; int: chess"}, headers=h)
    dump = c.get("/v1/export", headers=h).json()
    note = dump["notes"][0]
    note["revises_note_id"] = note["id"] if revises == "self" else revises
    r = c.post("/v1/import/graph", headers=h, files={
        "file": ("d.json", json.dumps(dump).encode(), "application/json")})
    assert r.status_code == 422
    assert _facts(c) == [("chess", "active")]


# --- persona 10, continued: erasing while requests are still in flight ------

@pytest.mark.parametrize("scope", ["graph", "account"])
def test_a_note_in_flight_when_the_graph_is_erased_saves_nothing(
        tmp_path, monkeypatch, scope):
    """The note is extracted outside the lock; /clear or /deleteaccount lands
    meanwhile. Its write used to hit a foreign key (a deleted tenant, a SELF
    row that no longer exists) and answer 500."""
    c, h = _client(tmp_path), {"X-User-Id": "telegram:7"}
    c.post("/v1/notes", json={"text": "person: Arjun; int: chess"}, headers=h)
    real = Engine.prepare_note

    def prepare(self, text, ts=None):
        prepared = real(self, text, ts)
        if "golf" in text:
            assert c.post("/v1/clear", headers=h, json={
                "confirm": "delete everything", "scope": scope}).status_code == 200
        return prepared
    monkeypatch.setattr(Engine, "prepare_note", prepare)
    r = c.post("/v1/notes", headers=h, json={
        "text": "person: Divya; int: golf; org: Zoho; edge: user works_at Zoho"})
    assert r.status_code == 409 and "nothing was saved" in r.json()["detail"]
    assert _facts(c) == []


def test_a_correction_in_flight_when_the_graph_is_restored_saves_nothing(
        tmp_path, monkeypatch):
    """A restore remaps every id: a correction planned against the old ids
    must not retract whatever now carries them."""
    import json

    from relation_os import config as cfg_mod
    c, h = _client(tmp_path), {"X-User-Id": "telegram:7"}
    c.post("/v1/notes", json={"text": "person: Arjun; wrk: works at Infosys"},
           headers=h)
    dump = json.dumps(c.get("/v1/export", headers=h).json()).encode()
    real = cfg_mod.build_corrector

    def build(cfg, eng, synth):
        corrector = real(cfg, eng, synth)
        plan_b = corrector.phase_b

        def phase_b(text, ctx):
            plan = plan_b(text, ctx)
            c.post("/v1/import/graph", headers=h,
                   files={"file": ("d.json", dump, "application/json")})
            return plan
        corrector.phase_b = phase_b
        return corrector
    monkeypatch.setattr(cfg_mod, "build_corrector", build)
    r = c.post("/v1/correct", headers=h,
               json={"text": "person: Arjun; wrk: works at Voicestack"})
    assert r.status_code == 409
    assert _facts(c) == [("works at Infosys", "active")]


def test_the_bot_tells_the_user_their_in_flight_note_was_not_saved(monkeypatch):
    from relation_os import server
    from relation_os import telegram_bot as tb
    detail = server.ERASED_IN_FLIGHT
    text = tb.friendly_error(409, detail)
    assert "nothing was saved" in text and "💥" not in text


def test_an_edit_after_clear_is_just_a_new_note(tmp_path, monkeypatch):
    """/clear erased the note the edit points at (keys live on notes): the
    edit revises nothing and saves once."""
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    bot.route(70, _msg(1, "person: Arjun; int: chss"))
    c.post("/v1/clear", headers={"X-User-Id": "telegram:7"},
           json={"confirm": "delete everything"})
    reply = bot.route(70, _msg(1, "person: Arjun; int: chess", edit_date=1001))
    assert "updated" not in reply
    assert _facts(c) == [("chess", "active")]


def test_a_retry_that_outlives_clear_saves_once_into_the_fresh_graph(tmp_path):
    """Keys are erased with the notes that carry them — so a retry arriving
    after /clear is a first request again. It saves once, never twice."""
    c, h = _client(tmp_path), {"X-User-Id": "telegram:7", "Idempotency-Key": "7:1"}
    note = {"text": "person: Arjun; int: chess"}
    c.post("/v1/notes", json=note, headers=h)
    c.post("/v1/clear", headers=h, json={"confirm": "delete everything"})
    first, again = (c.post("/v1/notes", json=note, headers=h).json()
                    for _ in range(2))
    assert not first["replayed"] and again["replayed"]
    assert _facts(c) == [("chess", "active")]


def test_an_old_photo_link_is_gone_after_the_account_is_deleted(tmp_path):
    c = TestClient(create_app(Config(db_path=str(tmp_path / "t.db"),
                                     media_dir=str(tmp_path / "m"),
                                     server=ServerConfig())))
    h = {"X-User-Id": "telegram:7"}
    c.post("/v1/notes", json={"text": "person: Arjun; int: chess"}, headers=h)
    up = c.post("/v1/media", headers=h, data={"person": "Arjun"},
                files={"file": ("a.jpg", b"JPEG")}).json()
    c.post("/v1/clear", headers=h,
           json={"confirm": "delete everything", "scope": "account"})
    assert c.get(f"/v1/media/file/{up['media_id']}", headers=h).status_code == 404
    assert not any((tmp_path / "m").rglob("*.jpg"))


# --- persona 10, continued: the edit restates a gift or fixes a phone -------
# Gifts and contacts had no status, so an edit could not retire them: a
# restated gift was logged twice (the never-re-gift log lied) and a typo'd
# phone number stayed a live identifier forever.

def _export(c, uid=7):
    return c.get("/v1/export", headers={"X-User-Id": f"telegram:{uid}"}).json()


def test_an_edit_that_restates_a_gift_logs_it_once(tmp_path, monkeypatch):
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    bot.route(70, _msg(1, "person: Arjun; gift: fountian pen"))
    bot.route(70, _msg(1, "person: Arjun; gift: fountain pen", edit_date=1001))
    assert [(g["item"], g["status"]) for g in _export(c)["gifts"]] == [
        ("fountian pen", "stale"), ("fountain pen", "active")]
    sliced = c.get("/v1/slice/Arjun", headers={"X-User-Id": "telegram:7"}).json()
    assert "fountain pen" in str(sliced) and "fountian" not in str(sliced)


def test_an_edit_that_fixes_a_phone_retires_the_typo(tmp_path, monkeypatch):
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    bot.route(70, _msg(1, "person: Arjun; contact: phone +91 98450 00001"))
    bot.route(70, _msg(1, "person: Arjun; contact: phone +91 98450 00002",
                       edit_date=1001))
    assert [(x["value"], x["status"]) for x in _export(c)["contacts"]] == [
        ("+91 98450 00001", "stale"), ("+91 98450 00002", "active")]
    sliced = str(c.get("/v1/slice/Arjun", headers={"X-User-Id": "telegram:7"}).json())
    assert "00002" in sliced and "00001" not in sliced


def test_an_edit_that_repeats_a_contact_keeps_it(tmp_path, monkeypatch):
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    bot.route(70, _msg(1, "person: Arjun; int: chss; contact: email a@x.in"))
    bot.route(70, _msg(1, "person: Arjun; int: chess; contact: email a@x.in",
                       edit_date=1001))
    assert [(x["value"], x["status"]) for x in _export(c)["contacts"]] == [
        ("a@x.in", "active")]


def test_a_retired_phone_never_merges_two_people_on_import(tmp_path, monkeypatch):
    """The typo'd number went to the wrong person; a contact card that really
    carries that number must not be folded into them."""
    c, h = _client(tmp_path), {"X-User-Id": "telegram:7"}
    bot = _bot_on(c, monkeypatch)
    bot.route(70, _msg(1, "person: Arjun Rao; contact: phone 9845000001"))
    bot.route(70, _msg(1, "person: Arjun Rao; contact: phone 9845000002",
                       edit_date=1001))
    vcf = ("BEGIN:VCARD\nVERSION:3.0\nFN:Meera Nair\nTEL:9845000001\n"
           "END:VCARD\n")
    r = c.post("/v1/import/contacts", headers=h,
               files={"file": ("c.vcf", vcf.encode(), "text/vcard")}).json()
    assert [x["name"] for x in r["created"]] == ["Meera Nair"] and not r["merged"]
    assert r["needs_review"] == []      # a retired number is no shared identifier
    assert c.get("/v1/entities", headers=h).json()["total"] == 2


def test_a_merge_keeps_a_live_number_the_target_only_held_retired():
    e = make_engine()
    e.ingest("person: Arjun; contact: phone 9845000001")
    e.con.execute("UPDATE contact SET status='stale'")      # retired on target
    target = e.con.execute("SELECT entity_id FROM contact").fetchone()[0]
    e.ingest("person: Arjun K; contact: phone 9845000001")  # live on the dup
    dup = e.con.execute("SELECT id FROM entity WHERE canonical_name='Arjun K'"
                        ).fetchone()[0]
    e.merge_entity(dup, target)
    assert [tuple(r) for r in e.con.execute(
        "SELECT entity_id, value, status FROM contact")] == [
        (target, "9845000001", "active")]


def test_a_split_moves_gifts_and_contacts_append_only():
    e = make_engine()
    e.ingest("person: Sahal; int: chess")
    e.ingest("person: Sahal; int: surfing; gift: wetsuit; contact: email s@x.in")
    fact = e.con.execute("SELECT id FROM fact WHERE text='surfing'").fetchone()[0]
    moved = e.split_fact(fact)
    rows = lambda t, col: [tuple(r) for r in e.con.execute(  # noqa: E731
        f"SELECT entity_id, {col}, status FROM {t} ORDER BY id")]
    old = e.con.execute("SELECT id FROM entity WHERE canonical_name='Sahal' "
                        "ORDER BY id LIMIT 1").fetchone()[0]
    new = moved["new_entity_id"]
    assert rows("gift", "item") == [(old, "wetsuit", "stale"),
                                    (new, "wetsuit", "active")]
    assert rows("contact", "value") == [(old, "s@x.in", "stale"),
                                        (new, "s@x.in", "active")]


def test_retired_gifts_and_contacts_round_trip_a_restore(tmp_path, monkeypatch):
    import json
    c, h = _client(tmp_path), {"X-User-Id": "telegram:7"}
    bot = _bot_on(c, monkeypatch)
    bot.route(70, _msg(1, "person: Arjun; gift: pen; contact: phone 9845000001"))
    bot.route(70, _msg(1, "person: Arjun; gift: book; contact: phone 9845000002",
                       edit_date=1001))
    dump = _export(c)
    r = c.post("/v1/import/graph", headers=h, files={
        "file": ("d.json", json.dumps(dump).encode(), "application/json")})
    assert r.status_code == 200
    back = _export(c)
    for table, col in (("gifts", "item"), ("contacts", "value")):
        assert [(x[col], x["status"]) for x in back[table]] == [
            (x[col], x["status"]) for x in dump[table]]


@pytest.mark.parametrize("table", ["gifts", "contacts"])
def test_a_dump_with_an_unknown_gift_or_contact_status_is_refused(tmp_path, table):
    import json
    c, h = _client(tmp_path), {"X-User-Id": "telegram:7"}
    c.post("/v1/notes", json={"text": "person: Arjun; gift: pen; "
                              "contact: phone 9845000001"}, headers=h)
    dump = _export(c)
    dump[table][0]["status"] = "deleted"
    r = c.post("/v1/import/graph", headers=h, files={
        "file": ("d.json", json.dumps(dump).encode(), "application/json")})
    assert r.status_code == 422
    assert [x["status"] for x in _export(c)[table]] == ["active"]


def test_gift_and_contact_reads_are_index_searches():
    from relation_os import db
    con = db.connect(":memory:")
    for table in ("gift", "contact"):
        for index, where in ((f"{table}_entity", "tenant_id=? AND entity_id=? "
                              "AND status='active'"),
                             (f"{table}_source_note", "tenant_id=? AND "
                              "source_note_id=?")):
            plan = " ".join(r[3] for r in con.execute(
                f"EXPLAIN QUERY PLAN SELECT id FROM {table} WHERE {where}",
                (1,) * where.count("?")))
            assert index in plan, (index, plan)


# ============ persona 11: the keep-in-touch networker ==========================
# Logs who they met, called and messaged — by dictation and by one tap on a
# briefing — and asks "when did I last talk to Arjun?". Nothing in the graph
# recorded that the user and X actually talked: a note NAMING Meera ("Arjun
# told me Meera is pregnant") is hearsay, a contact import names 2,000 people.
# An interaction is a fact (fact.interaction), so it inherits supersession,
# provenance, split, export and the extraction boundary for free.

def _day(delta: int = 0, tz=None) -> str:
    return (dt.datetime.now(tz).date() + dt.timedelta(days=delta)).isoformat()


def _touches(e, *names):
    ids = {n: e.con.execute(
        "SELECT id FROM entity WHERE tenant_id=? AND canonical_name=?",
        (e.tenant_id, n)).fetchone()[0] for n in names}
    got = e.last_touch(ids.values())
    return {n: got.get(i) for n, i in ids.items()}


def test_met_called_and_messaged_are_interactions():
    from relation_os.extract import RuleExtractor
    ext = RuleExtractor().extract(
        "person: Arjun; met: coffee at Blue Tokai; person: Meera; call:; "
        "person: Ravi; msg: sent the deck", 0)
    assert [(f.person, f.text, f.interaction) for f in ext.facts] == [
        ("Arjun", "coffee at Blue Tokai", "met"), ("Meera", "called", "call"),
        ("Ravi", "sent the deck", "message")]


def test_a_reported_fact_is_no_interaction():
    """"Arjun told me Meera is pregnant" names Meera; it is not a touch."""
    e = make_engine()
    e.ingest("person: Meera; fam: pregnant, Arjun told me")
    assert _touches(e, "Meera") == {"Meera": None}


def test_the_prompt_asks_for_interactions_only_firsthand():
    from relation_os.llm_extract import PROMPT
    assert '"interaction":null' in PROMPT
    assert "personally met, called or messaged" in PROMPT
    assert "someone else reported" in PROMPT


def test_a_model_interaction_passes_the_boundary(monkeypatch):
    import json
    from relation_os.llm_extract import LLMExtractor
    ex = LLMExtractor(provider="groq", api_key="x")
    ex._call = lambda p: json.dumps({"entities": [
        {"mention": "Arjun", "kind": "person"}], "facts": [
        {"person": "Arjun", "text": "lunch", "category": "evt",
         "interaction": "MET"},
        {"person": "Arjun", "text": "hugged", "category": "evt",
         "interaction": "hug"}],
        "open_loops": [{"person": "Arjun", "text": "call him back",
                        "interaction": "call"}]})
    e = make_engine(extractor=ex)
    e.ingest("had lunch with Arjun")
    rows = [tuple(r) for r in e.con.execute(
        "SELECT text, interaction, event_date, is_loop FROM fact ORDER BY id")]
    # case-folded into the vocabulary; outside it -> none; a loop is a plan
    assert rows == [("lunch", "met", _day(), 0), ("hugged", None, None, 0),
                    ("call him back", None, None, 1)]


def test_an_interaction_in_the_future_is_a_plan_not_a_touch():
    e = make_engine()
    future = _day(5)
    e.ingest(f"person: Arjun; met: coffee @{future}")
    (row,) = e.con.execute("SELECT interaction, event_date FROM fact").fetchall()
    assert tuple(row) == (None, future)     # the fact and its date stand
    assert _touches(e, "Arjun") == {"Arjun": None}


def test_an_undated_touch_happened_on_the_tenants_today():
    """23:30 UTC is already tomorrow in Kolkata: the touch is dated by the
    user's calendar, computed — never asked of the model (invariant 11)."""
    from relation_os.extract import RuleExtractor, normalize_extraction
    tz = zoneinfo.ZoneInfo("Asia/Kolkata")
    ts = dt.datetime(2026, 3, 9, 23, 30, tzinfo=dt.timezone.utc).timestamp()
    ext = normalize_extraction(RuleExtractor().extract(
        "person: Arjun; call:", ts), "person: Arjun; call:", ts, tz)
    assert (ext.facts[0].interaction, ext.facts[0].event_date) == (
        "call", "2026-03-10")
    again = normalize_extraction(ext, "person: Arjun; call:", ts, tz)
    assert again.facts[0].event_date == "2026-03-10"      # idempotent


def test_a_shared_dinner_touches_everyone_at_the_table():
    e = make_engine()
    e.ingest("person: Arjun; met: dinner | with: Meera, Ravi")
    assert _touches(e, "Arjun", "Meera", "Ravi") == {
        n: (_day(), "met") for n in ("Arjun", "Meera", "Ravi")}


def test_the_latest_touch_wins_and_old_backdated_ones_do_not():
    e = make_engine()
    e.ingest(f"person: Arjun; call: @{_day(-2)}")
    e.ingest(f"person: Arjun; met: wedding @{_day(-40)}")   # told later, older
    assert _touches(e, "Arjun") == {"Arjun": (_day(-2), "call")}


def test_an_edit_that_drops_the_meeting_drops_the_touch(tmp_path, monkeypatch):
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    bot.route(70, _msg(1, "person: Arjun; met: coffee"))
    bot.route(70, _msg(1, "person: Arjun; int: coffee", edit_date=1001))
    card = c.get("/v1/facts?person=Arjun",
                 headers={"X-User-Id": "telegram:7"}).json()
    assert card["last_touch"] is None
    assert [f["text"] for f in card["facts"]] == ["coffee"]


def test_the_slice_says_when_you_last_talked():
    from relation_os.cli import slice_entity
    e = make_engine()
    e.ingest(f"person: Arjun; int: chess; call: @{_day(-3)}")
    head = slice_entity(e, "Arjun").splitlines()[0]
    assert head.endswith("| l:call 3d ago")
    e.ingest("person: Meera; int: chess")
    assert "| l:" not in slice_entity(e, "Meera").splitlines()[0]


def test_last_touch_is_one_indexed_read():
    from relation_os import db
    con = db.connect(":memory:")
    tid = db.ensure_tenant(con, db.CLI_IDENTITY)
    e = Engine(con, None, tid)
    traced = []
    con.set_trace_callback(traced.append)
    e.last_touch(range(1, 1000))
    con.set_trace_callback(None)
    assert len(traced) == 3                 # 999 ids: three 400-id batches
    plan = " ".join(r[3] for r in con.execute(   # the SQL as executed
        "EXPLAIN QUERY PLAN " + traced[0]))
    assert "SCAN" not in plan, plan
    assert "fact_participant_entity" in plan and "fact_tenant_entity" in plan


def test_split_keeps_the_interaction():
    e = make_engine()
    e.ingest("person: Sahal; met: photo walk")
    fid = e.con.execute("SELECT id FROM fact").fetchone()[0]
    out = e.split_fact(fid)
    rows = [tuple(r) for r in e.con.execute(
        "SELECT entity_id, interaction, status, supersedes_fact_id FROM fact "
        "ORDER BY id")]
    first = rows[0][0]
    assert rows == [(first, "met", "stale", None),
                    (out["new_entity_id"], "met", "active", fid)]
    # the touch moved with the fact: the namesake was met, the original not
    assert e.last_touch([first, out["new_entity_id"]]) == {
        out["new_entity_id"]: (_day(), "met")}


def test_interactions_round_trip_and_a_bad_one_is_refused(tmp_path):
    import json
    c, h = _client(tmp_path), {"X-User-Id": "telegram:7"}
    c.post("/v1/notes", json={"text": f"person: Arjun; call: @{_day(-4)}; "
                              "int: chess"}, headers=h)
    dump = _export(c)
    assert [f["interaction"] for f in dump["facts"]] == ["call", None]

    def restore(d):
        return c.post("/v1/import/graph", headers=h, files={
            "file": ("d.json", json.dumps(d).encode(), "application/json")})
    assert restore(dump).status_code == 200
    assert [f["interaction"] for f in _export(c)["facts"]] == ["call", None]

    bad = copy.deepcopy(dump)
    bad["facts"][0]["interaction"] = "telepathy"
    assert restore(bad).status_code == 422
    # a dump is input: a future touch is a plan, an undated one its saved day
    odd = copy.deepcopy(dump)
    odd["facts"][0]["event_date"] = _day(9)
    odd["facts"][1].update(interaction="met", event_date=None)
    assert restore(odd).status_code == 200
    got = [(f["interaction"], f["event_date"]) for f in _export(c)["facts"]]
    saved_day = dt.datetime.fromtimestamp(
        odd["facts"][1]["created_at"]).date().isoformat()
    assert got == [(None, _day(9)), ("met", saved_day)]


def test_an_upgraded_file_keeps_its_facts_and_learns_touches(tmp_path):
    from relation_os import db
    from relation_os.extract import RuleExtractor
    from tests.conftest import V1Engine, v1_database
    path = str(tmp_path / "v1.db")
    con, tids = v1_database(path, users=("7",))
    V1Engine(con, RuleExtractor(), tids["7"]).ingest("person: Arjun; met: chai")
    con.close()
    db.upgrade_file(path)
    c = TestClient(create_app(Config(db_path=path, server=ServerConfig())))
    h = {"X-User-Id": "telegram:7"}
    # the old fact is kept, and is not guessed into an interaction
    assert [(f["text"], f["interaction"]) for f in _export(c)["facts"]] == [
        ("chai", None)]
    c.post("/v1/notes", json={"text": "person: Arjun; call:"}, headers=h)
    card = c.get("/v1/facts?person=Arjun", headers=h).json()
    assert card["last_touch"] == {"date": _day(), "channel": "call",
                                  "ago": "today"}


# ---- one tap: POST /v1/entities/{id}/touch ----

def _person(c, name, uid=7):
    return c.get(f"/v1/facts?person={name}",
                 headers={"X-User-Id": f"telegram:{uid}"}).json()["entity_id"]


def test_a_tap_is_a_note_with_provenance(tmp_path):
    c, h = _client(tmp_path), {"X-User-Id": "telegram:7"}
    c.post("/v1/notes", json={"text": "person: Arjun; int: chess"}, headers=h)
    pid = _person(c, "Arjun")
    r = c.post(f"/v1/entities/{pid}/touch", json={"channel": "call"}, headers=h)
    assert r.status_code == 200
    body = r.json()
    assert [(f["text"], f["interaction"], f["event_date"])
            for f in body["facts"]] == [("called", "call", _day())]
    dump = _export(c)
    note = next(n for n in dump["notes"] if n["id"] == body["note_id"])
    assert note["raw_transcript"] == "(logged: called Arjun)"
    fact = next(f for f in dump["facts"] if f["interaction"])
    assert (fact["source_note_id"], fact["entity_id"]) == (body["note_id"], pid)


def test_a_tap_on_a_namesake_never_asks_which_one(tmp_path):
    c, h = _client(tmp_path), {"X-User-Id": "telegram:7"}
    c.post("/v1/notes", json={"text": "person: Arjun; hea: knee surgery"},
           headers=h)
    r = c.post("/v1/notes", json={"text": "person: another Arjun; int: pens"},
               headers=h).json()
    c.post(f"/v1/references/{r['pending_references'][0]['id']}/select",
           json={"candidate_id": None}, headers=h)
    ids = [x["id"] for x in c.get("/v1/facts?person=Arjun", headers=h)
           .json()["ambiguous"]["candidates"]]
    r = c.post(f"/v1/entities/{ids[1]}/touch", json={"channel": "met"},
               headers=h).json()
    assert r["pending_references"] == [] and len(r["facts"]) == 1
    cards = {i: c.get(f"/v1/facts?entity_id={i}", headers=h).json()
             for i in ids}
    assert cards[ids[1]]["last_touch"]["channel"] == "met"
    assert cards[ids[0]]["last_touch"] is None


def test_a_retried_tap_logs_once_and_a_reused_key_is_refused(tmp_path):
    c, h = _client(tmp_path), {"X-User-Id": "telegram:7"}
    c.post("/v1/notes", json={"text": "person: Arjun; int: chess"}, headers=h)
    pid = _person(c, "Arjun")
    k = {**h, "Idempotency-Key": "70:5:t"}
    first = c.post(f"/v1/entities/{pid}/touch", json={"channel": "call"},
                   headers=k).json()
    again = c.post(f"/v1/entities/{pid}/touch", json={"channel": "call"},
                   headers=k).json()
    assert again["replayed"] and again["note_id"] == first["note_id"]
    assert sum(1 for f in _export(c)["facts"] if f["interaction"]) == 1
    r = c.post(f"/v1/entities/{pid}/touch", json={"channel": "met"}, headers=k)
    assert r.status_code == 422


@pytest.mark.parametrize("payload,status", [
    ({"channel": "telepathy"}, 422),
    ({"channel": "call", "date": "next tuesday"}, 422),
    ({"channel": "call", "date": "2999-01-01"}, 422),     # not yet happened
])
def test_a_bad_tap_writes_nothing(tmp_path, payload, status):
    c, h = _client(tmp_path), {"X-User-Id": "telegram:7"}
    c.post("/v1/notes", json={"text": "person: Arjun; int: chess"}, headers=h)
    pid = _person(c, "Arjun")
    notes = len(_export(c)["notes"])
    r = c.post(f"/v1/entities/{pid}/touch", json=payload, headers=h)
    assert r.status_code == status
    assert len(_export(c)["notes"]) == notes


def test_a_backdated_tap_keeps_its_day(tmp_path):
    c, h = _client(tmp_path), {"X-User-Id": "telegram:7"}
    c.post("/v1/notes", json={"text": "person: Arjun; int: chess"}, headers=h)
    pid = _person(c, "Arjun")
    c.post(f"/v1/entities/{pid}/touch",
           json={"channel": "video", "date": _day(-6)}, headers=h)
    assert c.get(f"/v1/facts?entity_id={pid}", headers=h).json()[
        "last_touch"] == {"date": _day(-6), "channel": "video", "ago": "6d ago"}


def test_you_cannot_touch_yourself_or_someone_elses_contact(tmp_path):
    c = _client(tmp_path)
    h7, h8 = {"X-User-Id": "telegram:7"}, {"X-User-Id": "telegram:8"}
    c.post("/v1/notes", json={"text": "person: Arjun; int: chess"}, headers=h7)
    pid = _person(c, "Arjun")
    me = next(n["id"] for n in c.get("/v1/graph", headers=h7).json()["nodes"]
              if n["kind"] == "self")
    assert c.post(f"/v1/entities/{me}/touch", json={"channel": "call"},
                  headers=h7).status_code == 404
    assert c.post(f"/v1/entities/{pid}/touch", json={"channel": "call"},
                  headers=h8).status_code == 404
    assert c.post("/v1/entities/99999/touch", json={"channel": "call"},
                  headers=h7).status_code == 404
    assert _export(c, uid=8)["facts"] == []


def test_a_person_merged_away_mid_tap_is_refused_not_orphaned():
    """The tap names Arjun by id outside the lock; a merge lands before the
    write. The write re-checks the id and writes nothing."""
    e = make_engine()
    e.ingest("person: Arjun; int: chess; person: AJ; int: pens")
    arjun, aj = (e.con.execute(
        "SELECT id FROM entity WHERE canonical_name=?", (n,)).fetchone()[0]
        for n in ("Arjun", "AJ"))
    prepared = e.prepare_touch(aj, e.touch_subject(aj), "call")
    e.merge_entity(aj, arjun)
    notes = e.con.execute("SELECT count(*) FROM note").fetchone()[0]
    with pytest.raises(ValueError, match="unknown entity"):
        e.defer_or_ingest(prepared.transcript, prepared=prepared)
    assert e.con.execute("SELECT count(*) FROM note").fetchone()[0] == notes


def test_the_tap_embeds_outside_the_lock():
    """prepare_touch is the network half (embedding): it must not touch the
    DB, so the server can run it with the lock released (invariant 16)."""
    e = make_engine()
    e.ingest("person: Arjun; int: chess")
    pid = e.con.execute(
        "SELECT id FROM entity WHERE canonical_name='Arjun'").fetchone()[0]
    traced = []
    e.con.set_trace_callback(traced.append)
    e.prepare_touch(pid, "Arjun", "met")
    e.con.set_trace_callback(None)
    assert traced == []


# ---- the bot: chips on every briefing and person card ----

def test_a_briefing_push_carries_touch_chips_and_a_tap_logs_once(
        tmp_path, monkeypatch):
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    bot.route(70, _msg(1, f"person: Arjun; loop: knee surgery @{_day(1)}"))
    sent = []
    monkeypatch.setattr(type(bot), "send",
                        lambda self, chat, reply: sent.append(reply))
    assert bot.push_due_briefings(7) == 1
    chips = [b["callback_data"] for b in sent[0].buttons[0]]
    pid = _person(c, "Arjun")
    assert chips == [f"t:{pid}:call", f"t:{pid}:met", f"t:{pid}:message"]
    tap = {"id": "q1", "data": chips[0], "from": {"id": 7},
           "message": {"message_id": 55, "chat": {"id": 70}}}
    assert _text(bot.handle_callback(tap)) == (
        f"✓ logged — called Arjun @{_day()}" + _suffix_label(_day()))
    again = bot.handle_callback({**tap, "id": "q2"})     # the double tap
    assert again.startswith("✓ already logged")
    assert sum(1 for f in _export(c)["facts"] if f["interaction"]) == 1


def _suffix_label(iso):
    from relation_os.extract import date_label
    return f" ({date_label(iso)})"


def test_a_persons_card_says_when_you_last_talked(tmp_path, monkeypatch):
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    bot.route(70, _msg(1, "person: Arjun; int: chess"))
    card = bot.handle(70, "/facts Arjun", 7)
    assert card.text.startswith("no conversation logged yet")
    assert [b["callback_data"][:2] for b in card.buttons[0]] == ["t:"] * 3
    bot.route(70, _msg(2, f"person: Arjun; msg: sent the deck @{_day(-2)}"))
    assert bot.handle(70, "/facts Arjun", 7).text.startswith(
        "last touch: message 2d ago")


def test_briefings_label_each_persons_chips(tmp_path, monkeypatch):
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    bot.route(70, _msg(1, f"person: Arjun; loop: surgery @{_day(1)}; "
                          f"person: Meera; loop: exam @{_day(2)}"))
    reply = bot.handle(70, "/briefings", 7)
    assert [[b["text"] for b in row] for row in reply.buttons] == [
        ["📞 Arjun", "☕ Arjun", "💬 Arjun"], ["📞 Meera", "☕ Meera", "💬 Meera"]]
