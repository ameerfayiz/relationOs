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
from relation_os.config import BriefingConfig, Config, ServerConfig
from relation_os.engine import Engine
from relation_os.extract import (ContactOut, EdgeOut, EntityOut, Extraction,
                                 FactOut, FactParticipantOut, GiftOut,
                                 find_window, normalize_extraction)
from relation_os.server import create_app
from tests.conftest import JPEG, make_engine, v1_database


def _client(tmp_path):
    # Pushes open at any hour: no test may depend on the time it runs at.
    return TestClient(create_app(Config(
        db_path=str(tmp_path / "t.db"), server=ServerConfig(),
        briefing=BriefingConfig(hour=0, quiet_start=0, quiet_end=0))),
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

    def extract(self, transcript, note_ts, tz=None):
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
           files={"file": ("p.jpg", JPEG, "image/jpeg")})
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
    def http_multipart(url, fields, files, headers=None):
        path = url.split(":8321", 1)[1]
        r = c.post(path, data=fields, files=files, headers=headers or {})
        if r.status_code >= 400:
            raise urllib.error.HTTPError(url, r.status_code, "x", {},
                                         io.BytesIO(r.content))
        return r.json()
    monkeypatch.setattr(tb, "_http", http)
    monkeypatch.setattr(tb, "_http_multipart", http_multipart)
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
                files={"file": ("a.jpg", JPEG)}).json()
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


def test_the_synthesis_prompt_says_what_the_last_touch_field_means():
    """Live finding: "when did I last speak to Grandma?" was answered "I don't
    have a record" with `P1 Grandma | l:call today` in its context — the
    legend explained every line but the P line's `l:`, so the model could
    not read the one field that answers the question."""
    from relation_os.answer import Synthesizer
    e = make_engine()
    e.ingest("person: Grandma; hea: recovering from her hip operation; call:")
    prompt = Synthesizer(e, None).prepare(
        "when did I last speak to Grandma?").prompt
    assert "| l:call today" in prompt
    assert "l:<channel> <when> on a P line = the last time the user was" \
        in " ".join(prompt.split())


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
    logged = bot.handle_callback(tap)
    assert logged.text.startswith(
        f"✓ logged — called Arjun @{_day()}" + _suffix_label(_day()))
    # no rhythm yet: one is offered, never set
    assert [b["callback_data"] for b in logged.buttons[0]] == [
        f"e:{pid}:14", f"e:{pid}:30", f"e:{pid}:90"]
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


# ============ persona 12: the forgetful keeper ================================
# Asks to be reminded ("in 2 hours", "Friday at 5pm"), sets a rhythm for the
# people who matter, ignores pushes, snoozes them, and runs the bot on a phone
# that drops sends. What used to go wrong:
#   * a push that failed after its claim was lost for the day (no lease)
#   * a nudge about a PERSON could not be logged (notification_log.fact_id NOT NULL)
#   * the bot pushed on its own cadence, at any hour, in the user's night
#   * "remind me Friday at 5pm" lost its date (B5 licensed no bare weekday)
#   * "in 2 hours" left the model to add hours; an invented time stood
#   * nothing knew who you meant to keep in touch with

from relation_os.engine import (LEASE_S, OVERDUE_CAP, REMINDER_GRACE_S,  # noqa: E402
                                PushPolicy)

UTC = dt.timezone.utc
OPEN = PushPolicy(hour=0, quiet_start=0, quiet_end=0)       # any hour


def _ts(y, mo, d, h=12, mi=0):
    return dt.datetime(y, mo, d, h, mi, tzinfo=UTC).timestamp()


def _utc_engine(name="7"):
    e = make_engine(name)
    e.tz_name = "UTC"
    return e


def _pid(e, name):
    return e.con.execute("SELECT id FROM entity WHERE tenant_id=? AND "
                         "canonical_name=? ORDER BY id", (e.tenant_id, name)
                         ).fetchone()[0]


def _claim(e, now, policy=OPEN):
    return e.claim_due(policy, within_days=3, now=now)


# ---- 2.1 the delivery ledger ----

def test_a_push_that_failed_after_its_claim_comes_back_after_the_lease():
    e = _utc_engine()
    e.ingest("person: Arjun; hea: surgery @2026-04-16")
    now = _ts(2026, 4, 15)
    first = _claim(e, now)
    assert [i["reason"] for i in first] == ["date"]
    assert _claim(e, now + 60) == []                     # leased: not doubled
    again = _claim(e, now + LEASE_S + 1)                  # never acked: retried
    assert again[0]["ledger_ids"] == first[0]["ledger_ids"]
    assert e.ack_notifications(again[0]["ledger_ids"], now=now + LEASE_S + 2) == 1
    assert _claim(e, now + 3 * LEASE_S) == []            # delivered: done for today


def test_an_ack_cannot_settle_another_users_push():
    a, b = _utc_engine("7"), None
    a.ingest("person: Arjun; hea: surgery @2026-04-16")
    item = _claim(a, _ts(2026, 4, 15))[0]
    b = Engine(a.con, None, db_tenant(a.con, "8"))
    assert b.ack_notifications(item["ledger_ids"]) == 0
    assert _claim(a, _ts(2026, 4, 15) + LEASE_S + 1)       # still a's to retry


def db_tenant(con, uid):
    from relation_os import db
    return db.ensure_tenant(con, db.Identity("telegram", uid))


def test_the_bot_acks_what_it_sent_and_not_what_failed(tmp_path, monkeypatch):
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    bot.route(70, _msg(1, f"person: Arjun; loop: surgery @{_day(1)}; "
                          f"person: Meera; loop: exam @{_day(1)}"))
    tries = []

    def send(self, chat, reply):
        tries.append(reply.text)
        if "Meera" in reply.text:
            raise ConnectionError("telegram unreachable")
    monkeypatch.setattr(type(bot), "send", send)
    assert bot.push_due_briefings(7) == 1                 # Arjun went, Meera failed
    h = {"X-User-Id": "telegram:7"}
    rows = c.app.state.make_engine(h["X-User-Id"]).con.execute(
        "SELECT f.text, n.delivered_at IS NOT NULL FROM notification_log n "
        "JOIN fact f ON f.id=n.fact_id ORDER BY f.text").fetchall()
    assert [tuple(r) for r in rows] == [("exam", 0), ("surgery", 1)]


def test_a_reminder_still_fires_after_the_morning_digest_listed_it():
    e = _utc_engine()
    e.ingest("person: Arjun; loop: call him @2026-04-15 17:00")
    digest = _claim(e, _ts(2026, 4, 15, 8))
    e.ack_notifications([i for d in digest for i in d["ledger_ids"]])
    assert [d["reason"] for d in digest] == ["date"]
    later = _claim(e, _ts(2026, 4, 15, 17, 1))
    assert [(d["reason"], d["lead"]) for d in later] == [("reminder", "call him")]


def test_an_upgraded_ledger_keeps_what_was_already_pushed(tmp_path):
    """Every v6 row was a delivered date push: the upgrade must not push it
    again the same day."""
    from relation_os import db
    from relation_os.extract import RuleExtractor
    from tests.conftest import V1Engine, v1_database
    path = str(tmp_path / "v1.db")
    con, tids = v1_database(path, users=("7",))
    V1Engine(con, RuleExtractor(), tids["7"]).ingest(
        "person: Arjun; hea: surgery @2026-04-16")
    con.execute("INSERT INTO notification_log(tenant_id, fact_id, sent_date, "
                "created_at) VALUES(?, 1, '2026-04-15', 1.0)", (tids["7"],))
    con.commit()
    con.close()
    db.upgrade_file(path)
    con = db.connect(path)
    assert [tuple(r) for r in con.execute(
        "SELECT reason, fact_id, entity_id, delivered_at FROM notification_log")
            ] == [("date", 1, None, 1.0)]
    e = Engine(con, None, tids["7"])
    e.tz_name = "UTC"
    assert _claim(e, _ts(2026, 4, 15)) == []
    assert _claim(e, _ts(2026, 4, 16))                     # a new day: due again


# ---- 2.2 the server decides timing ----

@pytest.mark.parametrize("hour,allowed", [(7, False), (8, True), (21, True),
                                          (22, False), (3, False)])
def test_digests_wait_for_the_users_hour_and_respect_quiet_hours(hour, allowed):
    e = _utc_engine()
    e.ingest("person: Arjun; hea: surgery @2026-04-16")
    got = _claim(e, _ts(2026, 4, 15, hour), PushPolicy(8, 22, 7))
    assert bool(got) is allowed


def test_the_hour_is_the_users_not_the_servers():
    """08:00 in Kolkata is 02:30 UTC: the digest goes then, not at 08:00 UTC."""
    e = _utc_engine()
    e.tz_name = "Asia/Kolkata"
    e.ingest("person: Arjun; hea: surgery @2026-04-16")
    policy = PushPolicy(8, 22, 7)
    assert _claim(e, _ts(2026, 4, 15, 2, 0), policy) == []          # 07:30 IST
    assert _claim(e, _ts(2026, 4, 15, 2, 31), policy)              # 08:01 IST


def test_a_timed_reminder_pushes_in_quiet_hours():
    e = _utc_engine()
    e.ingest("person: Arjun; loop: pick him up @2026-04-15 23:30")
    got = _claim(e, _ts(2026, 4, 15, 23, 31), PushPolicy(8, 22, 7))
    assert [d["reason"] for d in got] == ["reminder"]


def test_a_misread_next_friday_still_fires_on_next_friday(monkeypatch):
    """Live finding (Gemini): "next Friday" came back as THIS week's Friday on
    the fact and its loop, though the prompt listed the right day. The guard
    used to drop both dates and the 5pm with them — a reminder that never
    fires. The transcript names one day and the facts carry one wrong day, so
    the boundary repairs it: the reminder fires next Friday at 17:00."""
    wed = _ts(2026, 7, 22)
    monkeypatch.setattr("relation_os.engine.now", lambda: wed)

    def sloppy():
        return Extraction(
            entities=[EntityOut("Sahal", "person")],
            facts=[FactOut("Sahal", "needs to call Sahal", "evt",
                           event_date="2026-07-24", event_time="17:00"),
                   FactOut("Sahal", "call Sahal", "evt", is_loop=True,
                           event_date="2026-07-24", event_time="17:00")])
    e = make_engine("7", extractor=_Fixed(sloppy))
    e.tz_name = "UTC"
    e.defer_or_ingest("remind me to call Sahal next Friday at 5pm")
    assert _claim(e, _ts(2026, 7, 24, 17, 1)) == []          # not this Friday
    got = _claim(e, _ts(2026, 7, 31, 17, 1))
    assert "reminder" in [d["reason"] for d in got]


@pytest.mark.parametrize("start,end,quiet", [
    (22, 7, [22, 23, 0, 6]), (1, 5, [1, 2, 4]), (0, 0, [])])
def test_quiet_hours_wrap_midnight(start, end, quiet):
    p = PushPolicy(0, start, end)
    assert [h for h in range(24) if p.quiet(h)] == sorted(
        h for h in range(24) if h in quiet or (
            (start <= h < end) if start < end else
            (start != end and (h >= start or h < end))))


@pytest.mark.parametrize("field", ["hour", "quiet_start", "quiet_end"])
def test_a_bad_push_hour_fails_the_start(tmp_path, field):
    from relation_os.config import BriefingConfig, ConfigError
    with pytest.raises(ConfigError, match=field):
        create_app(Config(db_path=str(tmp_path / "t.db"),
                          briefing=BriefingConfig(**{field: 24})))


def test_the_peek_names_why_each_item_is_due(tmp_path):
    c, h = _client(tmp_path), {"X-User-Id": "telegram:7"}
    c.post("/v1/notes", json={"text": f"person: Arjun; loop: surgery @{_day(1)}"},
           headers=h)
    due = c.get("/v1/due-briefings", headers=h).json()["due"]
    assert [(d["reason"], d["lead"]) for d in due] == [
        ("date", "Arjun — coming up")]


# ---- 2.3 timed reminders ----

def test_the_prompt_lists_times_so_the_model_never_adds_hours():
    from relation_os.extract import date_anchors
    tz = zoneinfo.ZoneInfo("Asia/Kolkata")
    ts = dt.datetime(2026, 4, 15, 22, 5, tzinfo=tz).timestamp()
    times = date_anchors(ts, tz).splitlines()[-1]
    assert times == ("times: now=22:05, in 30 minutes=22:35, in 1 hour=23:05, "
                     "in 2 hours=2026-04-16 00:05, in 3 hours=2026-04-16 01:05, "
                     "tonight=20:00")


@pytest.mark.parametrize("said,date,time_,kept", [
    ("remind me in 2 hours to call Arjun", "2026-04-15", "16:05",
     ("2026-04-15", "16:05")),
    ("remind me in 2 hours to call Arjun", "2026-04-15", "17:00",
     ("2026-04-15", None)),                       # invented minute: dropped
    ("remind me friday at 5pm to call Arjun", "2026-04-17", "17:00",
     ("2026-04-17", "17:00")),                    # bare weekday: kept (was lost)
    ("remind me friday at 5pm to call Arjun", "2026-04-24", "17:00",
     ("2026-04-24", "17:00")),                    # the other reading it lists
    ("I saw Arjun last friday", "2026-04-17", None, (None, None)),
    ("remind me to call Arjun", "2026-04-15", "18:30", ("2026-04-15", None)),
    ("call Arjun this evening", "2026-04-15", "19:00", ("2026-04-15", "19:00")),
])
def test_relative_times_and_weekdays_are_licensed_not_invented(
        said, date, time_, kept):
    from relation_os.extract import normalize_extraction
    ts = _ts(2026, 4, 15, 14, 5)                  # a Wednesday
    ext = Extraction(facts=[FactOut("Arjun", "call Arjun", "evt", date,
                                    is_loop=True, event_time=time_)])
    normalize_extraction(ext, said, ts, UTC)
    assert (ext.facts[0].event_date, ext.facts[0].event_time) == kept


def test_a_reminder_fires_at_its_minute_and_not_after_it_went_stale():
    e = _utc_engine()
    e.ingest("person: Arjun; loop: call him @2026-04-15 17:00")
    assert [d.reason for d in e.due_items(now=_ts(2026, 4, 15, 16, 59))
            if d.reason == "reminder"] == []
    late = _ts(2026, 4, 15, 17) + REMINDER_GRACE_S + 60
    assert all(d.reason != "reminder" for d in e.due_items(now=late))
    assert [d.reason for d in e.due_items(now=_ts(2026, 4, 15, 17, 0))
            if d.reason == "reminder"] == ["reminder"]


def test_a_reminder_in_another_timezone_fires_on_its_clock():
    e = _utc_engine()
    e.tz_name = "Asia/Kolkata"
    e.ingest("person: Arjun; loop: call him @2026-04-15 17:00")
    fire = _ts(2026, 4, 15, 11, 30)                         # 17:00 IST
    assert [d.reason for d in e.due_items(now=fire - 60)
            if d.reason == "reminder"] == []
    assert [d.reason for d in e.due_items(now=fire)
            if d.reason == "reminder"] == ["reminder"]


def test_snoozing_a_reminder_moves_it_append_only():
    e = _utc_engine()
    e.ingest("person: Arjun; loop: call him @2026-04-15 17:00")
    fid = e.con.execute("SELECT id FROM fact").fetchone()[0]
    now = _ts(2026, 4, 15, 17, 2)
    moved = e.snooze_fact(fid, "1h", now=now)
    assert (moved["event_date"], moved["event_time"]) == ("2026-04-15", "18:02")
    rows = [tuple(r) for r in e.con.execute(
        "SELECT id, status, supersedes_fact_id, event_time, is_loop FROM fact "
        "ORDER BY id")]
    assert rows == [(fid, "stale", None, "17:00", 1),
                    (moved["fact_id"], "active", fid, "18:02", 1)]
    with pytest.raises(ValueError, match="already done or moved"):
        e.snooze_fact(fid, "1h", now=now)                  # the double tap
    assert [d.lead for d in e.due_items(now=_ts(2026, 4, 15, 18, 3))
            if d.reason == "reminder"] == ["call him"]
    tomorrow = e.snooze_fact(moved["fact_id"], "tomorrow", now=now)
    assert (tomorrow["event_date"], tomorrow["event_time"]) == (
        "2026-04-16", "18:02")


def test_reminder_chips_through_the_bot(tmp_path, monkeypatch):
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    at = dt.datetime.now() - dt.timedelta(minutes=2)
    bot.route(70, _msg(1, f"person: Arjun; loop: call him "
                          f"@{at:%Y-%m-%d %H:%M}"))
    sent = []
    monkeypatch.setattr(type(bot), "send",
                        lambda self, chat, reply: sent.append(reply))
    bot.push_due_briefings(7)
    reminder = next(r for r in sent if r.text.startswith("⏰"))
    chips = [b["callback_data"] for b in reminder.buttons[0]]
    fid = chips[0].split(":")[1]
    assert chips == [f"d:{fid}", f"z:{fid}:1h", f"z:{fid}:tomorrow"]
    tap = {"id": "q", "from": {"id": 7}, "message": {"message_id": 9,
                                                       "chat": {"id": 70}}}
    assert bot.handle_callback({**tap, "data": chips[1]}).startswith("⏰ moved to")
    assert "already done or moved" in bot.handle_callback({**tap, "data": chips[1]})
    statuses = [(f["text"], f["status"]) for f in _export(c)["facts"]]
    assert statuses == [("call him", "stale"), ("call him", "active")]


@pytest.mark.parametrize("fact,status", [(99999, 404)])
def test_snoozing_someone_elses_reminder_is_unknown(tmp_path, fact, status):
    c, h = _client(tmp_path), {"X-User-Id": "telegram:7"}
    c.post("/v1/notes", json={"text": "person: Arjun; loop: call @2026-04-15 17:00"},
           headers=h)
    mine = _export(c)["facts"][0]["id"]
    assert c.post(f"/v1/facts/{mine}/snooze", json={"by": "1h"},
                  headers={"X-User-Id": "telegram:8"}).status_code == 404
    assert c.post(f"/v1/facts/{fact}/snooze", json={"by": "1h"},
                  headers=h).status_code == status
    assert c.post(f"/v1/facts/{mine}/snooze", json={"by": "next year"},
                  headers=h).status_code == 422


# ---- 2.4 keep-in-touch rhythm ----

def test_an_imported_address_book_is_never_nagged():
    e = _utc_engine()
    entries = [{"name": f"Contact {i}",
                "contacts": [{"channel": "phone", "value": f"98450{i:05d}"}]}
               for i in range(50)]
    e.import_contacts(entries, prepared=e.prepare_contacts(entries))
    assert e.con.execute("SELECT count(*) FROM entity WHERE kind='person'"
                         ).fetchone()[0] == 50
    assert [d for d in e.due_items(now=_ts(2029, 1, 1))
            if d.reason == "overdue"] == []


def test_a_rhythm_nudges_when_it_has_been_longer_and_a_touch_resets_it():
    e = _utc_engine()
    e.ingest("person: Arjun; hea: knee surgery; call: @2026-03-01")
    pid = _pid(e, "Arjun")
    e.set_cadence(pid, 30, now=_ts(2026, 3, 1))
    assert [d for d in e.due_items(now=_ts(2026, 3, 30))
            if d.reason == "overdue"] == []                  # 29 days: not yet
    nudge = [d for d in e.due_items(now=_ts(2026, 4, 17))
             if d.reason == "overdue"]
    assert [(d.entity_id, d.lead) for d in nudge] == [
        (pid, "47 days since you called Arjun (you aim for monthly)")]
    assert {f["text"] for f in nudge[0].facts} == {"knee surgery", "called"}
    e.ingest("person: Arjun; met: lunch @2026-04-16")
    assert [d for d in e.due_items(now=_ts(2026, 4, 17))
            if d.reason == "overdue"] == []


def test_someone_never_touched_counts_from_the_day_the_rhythm_was_set():
    e = _utc_engine()
    e.ingest("person: Meera; int: chess")
    pid = _pid(e, "Meera")
    e.set_cadence(pid, 14, now=_ts(2026, 4, 1))
    leads = [d.lead for d in e.due_items(now=_ts(2026, 4, 15))
             if d.reason == "overdue"]
    assert leads == ["14 days and nothing logged with Meera "
                     "(you aim for every 2 weeks)"]


def test_at_most_three_nudges_a_day_most_overdue_first():
    e = _utc_engine()
    for i, (name, imp) in enumerate([("A", 1.0), ("B", 1.0), ("C", 3.0),
                                     ("D", 1.0), ("E", 1.0)]):
        e.ingest(f"person: {name}; int: chess")
        pid = _pid(e, name)
        e.con.execute("UPDATE entity SET importance=? WHERE id=?", (imp, pid))
        e.set_cadence(pid, 10 + i, now=_ts(2026, 3, 1))
    now = _ts(2026, 4, 1, 9)
    first = _claim(e, now)
    assert len(first) == OVERDUE_CAP
    assert first[0]["entity"] == "C"                        # importance 3 ranks first
    e.ack_notifications([i for d in first for i in d["ledger_ids"]], now=now)
    assert _claim(e, now + 3600) == []                       # the day's three are spent
    nxt = _claim(e, _ts(2026, 4, 2, 9))                      # the others, tomorrow
    assert sorted(d["entity"] for d in nxt) == sorted(
        {"A", "B", "C", "D", "E"} - {d["entity"] for d in first})


def test_a_nudge_is_not_repeated_daily_but_an_undelivered_one_is_retried():
    e = _utc_engine()
    e.ingest("person: Arjun; int: chess")
    pid = _pid(e, "Arjun")
    e.set_cadence(pid, 30, now=_ts(2026, 1, 1))
    lost = _claim(e, _ts(2026, 3, 1, 9))                     # never acked
    assert _claim(e, _ts(2026, 3, 2, 9))                     # retried next day
    e.ack_notifications([i for d in _claim(e, _ts(2026, 3, 2, 10))
                         for i in d["ledger_ids"]] + lost[0]["ledger_ids"])
    e.ack_notifications([r[0] for r in e.con.execute(
        "SELECT id FROM notification_log")])
    for day in (3, 4, 5, 6, 8):                              # gap: max(3, 30//4)=7
        assert _claim(e, _ts(2026, 3, day, 9)) == [], day
    assert _claim(e, _ts(2026, 3, 9, 9))


def test_not_this_week_holds_the_nudge_for_a_week():
    e = _utc_engine()
    e.ingest("person: Arjun; int: chess")
    pid = _pid(e, "Arjun")
    e.set_cadence(pid, 7, now=_ts(2026, 1, 1))
    assert e.snooze_nudges(pid, 7, now=_ts(2026, 3, 1)) == "2026-03-07"
    for day in range(1, 8):
        assert [d for d in e.due_items(now=_ts(2026, 3, day))
                if d.reason == "overdue"] == [], day
    assert [d.reason for d in e.due_items(now=_ts(2026, 3, 8))] == ["overdue"]


@pytest.mark.parametrize("every,status", [(0, 422), (5000, 422), (-3, 422),
                                          (30, 200), (None, 200)])
def test_a_rhythm_must_be_sane(tmp_path, every, status):
    c, h = _client(tmp_path), {"X-User-Id": "telegram:7"}
    c.post("/v1/notes", json={"text": "person: Arjun; int: chess"}, headers=h)
    pid = _person(c, "Arjun")
    r = c.put(f"/v1/entities/{pid}/cadence", json={"every_days": every},
              headers=h)
    assert r.status_code == status
    assert c.get(f"/v1/facts?entity_id={pid}", headers=h).json()[
        "every_days"] == (every if status == 200 else None)


def test_a_rhythm_is_yours_and_never_for_yourself(tmp_path):
    c, h = _client(tmp_path), {"X-User-Id": "telegram:7"}
    c.post("/v1/notes", json={"text": "person: Arjun; int: chess"}, headers=h)
    pid = _person(c, "Arjun")
    me = next(n["id"] for n in c.get("/v1/graph", headers=h).json()["nodes"]
              if n["kind"] == "self")
    assert c.put(f"/v1/entities/{pid}/cadence", json={"every_days": 7},
                 headers=h).json()["every_days"] == 7      # the owner can
    for target, who in ((me, h), (pid, {"X-User-Id": "telegram:8"})):
        assert c.put(f"/v1/entities/{target}/cadence", json={"every_days": 7},
                     headers=who).status_code == 404
        assert c.post(f"/v1/entities/{target}/snooze", json={"days": 7},
                      headers=who).status_code == 404


def test_every_through_the_bot_asks_which_namesake(tmp_path, monkeypatch):
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    h = {"X-User-Id": "telegram:7"}
    c.post("/v1/notes", json={"text": "person: Arjun; hea: knee surgery"},
           headers=h)
    r = c.post("/v1/notes", json={"text": "person: another Arjun; int: pens"},
               headers=h).json()
    c.post(f"/v1/references/{r['pending_references'][0]['id']}/select",
           json={"candidate_id": None}, headers=h)
    ask = bot.handle(70, "/every Arjun 2w", 7)
    assert ask.text == "❓ Which Arjun did you mean?"
    chip = ask.buttons[1][0]["callback_data"]
    assert chip.startswith("e:") and chip.endswith(":14")
    done = bot.handle_callback({"id": "q", "data": chip, "from": {"id": 7}})
    assert done == "🔁 I'll nudge you when it's been longer than 2 weeks"
    assert bot.handle(70, "/every Arjun soon", 7).startswith("usage:")
    assert "don't know anyone" in bot.handle(70, "/every Nobody 1m", 7)


def test_every_off_clears_the_rhythm(tmp_path, monkeypatch):
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    bot.route(70, _msg(1, "person: Meera; int: chess"))
    assert bot.handle(70, "/every Meera 1m", 7).endswith("longer than a month")
    assert bot.handle(70, "/every Meera off", 7) == (
        "🔕 no keep-in-touch rhythm for them")
    assert c.get("/v1/facts?person=Meera", headers={"X-User-Id": "telegram:7"}
                 ).json()["every_days"] is None


def test_a_nudge_push_carries_touch_and_not_now(tmp_path, monkeypatch):
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    h = {"X-User-Id": "telegram:7"}
    bot.route(70, _msg(1, f"person: Arjun; int: chess; call: @{_day(-40)}"))
    pid = _person(c, "Arjun")
    c.put(f"/v1/entities/{pid}/cadence", json={"every_days": 30}, headers=h)
    sent = []
    monkeypatch.setattr(type(bot), "send",
                        lambda self, chat, reply: sent.append(reply))
    bot.push_due_briefings(7)
    (nudge,) = [r for r in sent if r.text.startswith("☕")]
    assert nudge.text.splitlines()[0] == (
        "☕ 40 days since you called Arjun (you aim for monthly)")
    assert [b["callback_data"] for b in nudge.buttons[1]] == [f"q:{pid}"]
    tap = {"id": "q", "data": f"q:{pid}", "from": {"id": 7}}
    assert bot.handle_callback(tap).startswith("⏰ ok")
    assert all(d["reason"] != "overdue" for d in
               c.get("/v1/due-briefings", headers=h).json()["due"])


def test_a_touch_offers_a_rhythm_only_to_someone_without_one(tmp_path, monkeypatch):
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    bot.route(70, _msg(1, "person: Arjun; int: chess"))
    pid = _person(c, "Arjun")
    tap = {"id": "q", "from": {"id": 7},
           "message": {"message_id": 3, "chat": {"id": 70}}}
    first = bot.handle_callback({**tap, "data": f"t:{pid}:met"})
    assert first.buttons and "keep in touch" in first.text
    bot.handle_callback({**tap, "data": f"e:{pid}:30"})
    tap["message"]["message_id"] = 4
    second = bot.handle_callback({**tap, "data": f"t:{pid}:call"})
    assert isinstance(second, str) and second.startswith("✓ logged")


def test_merging_keeps_the_rhythm_and_the_ledger():
    e = _utc_engine()
    e.ingest("person: Arjun; int: chess; person: AJ; int: pens")
    arjun, aj = _pid(e, "Arjun"), _pid(e, "AJ")
    e.set_cadence(aj, 14, now=_ts(2026, 1, 1))
    e.snooze_nudges(aj, 7, now=_ts(2026, 3, 1))
    e.merge_entity(aj, arjun)                    # used to fail on the ledger FK
    assert e.cadence_of(arjun) == 14
    assert [d for d in e.due_items(now=_ts(2026, 3, 3))
            if d.reason == "overdue"] == []      # the snooze followed
    assert [d.entity_id for d in e.due_items(now=_ts(2026, 3, 10))
            if d.reason == "overdue"] == [arjun]


def test_a_rhythm_round_trips_and_a_bad_one_is_refused(tmp_path):
    import json
    c, h = _client(tmp_path), {"X-User-Id": "telegram:7"}
    c.post("/v1/notes", json={"text": "person: Arjun; int: chess"}, headers=h)
    pid = _person(c, "Arjun")
    c.put(f"/v1/entities/{pid}/cadence", json={"every_days": 30}, headers=h)
    dump = _export(c)

    def restore(d):
        return c.post("/v1/import/graph", headers=h, files={
            "file": ("d.json", json.dumps(d).encode(), "application/json")})
    assert restore(dump).status_code == 200
    arjun = next(x for x in _export(c)["entities"]
                 if x["canonical_name"] == "Arjun")
    assert (arjun["touch_every_days"], arjun["touch_every_since"]) == (30, _day())
    for bad in ("30", 0, True, 99999):
        d = copy.deepcopy(dump)
        next(x for x in d["entities"] if x["canonical_name"] == "Arjun")[
            "touch_every_days"] = bad
        assert restore(d).status_code == 422, bad


def test_the_new_reads_are_index_searches():
    from relation_os import db
    con = db.connect(":memory:")
    tid = db.ensure_tenant(con, db.CLI_IDENTITY)
    e = Engine(con, None, tid)
    traced = []
    con.set_trace_callback(traced.append)
    e.claim_due(OPEN, now=_ts(2026, 4, 15))
    con.set_trace_callback(None)
    for sql in traced:
        if not sql.lstrip().upper().startswith("SELECT"):
            continue
        plan = " ".join(r[3] for r in con.execute("EXPLAIN QUERY PLAN " + sql))
        assert "SCAN" not in plan, (sql, plan)


# ============ persona 13: the reconnector ======================================
# Logs coffees and calls but never sets a rhythm; mentions a friend's surgery
# and forgets to ask how it went; wants a nudge to sound like them. What used
# to go wrong:
#   * nothing noticed a rhythm the user already had (only a typed /every set one)
#   * the briefing looked only forward: "surgery was 2 days ago" never surfaced
#   * a set rhythm was confirmed as "longer than monthly"

from relation_os.engine import (FOLLOWUP_CAP, SUGGEST_CAP,  # noqa: E402
                                suggest_cadence)


@pytest.mark.parametrize("dates,expected", [
    (["2026-03-01", "2026-03-22"], None),                     # 2 days: no rhythm yet
    (["2026-03-01", "2026-03-01", "2026-03-22"], None),       # a day counts once
    (["2026-03-01", "2026-03-22", "2026-04-12"], (21, 30)),   # 3 weeks -> monthly
    (["2026-04-01", "2026-04-08", "2026-04-15", "2026-04-29"], (7, 14)),
    (["2026-01-01", "2026-03-02", "2026-05-01"], (60, 90)),
    (["2026-04-10", "2026-04-11", "2026-04-12"], (1, 7)),     # daily chats: weekly
])
def test_a_rhythm_is_the_users_own_history_snapped_to_a_preset(dates, expected):
    assert suggest_cadence(dates) == expected


def _reconnector(name="Meera", days=("2026-03-01", "2026-03-22", "2026-04-12")):
    e = _utc_engine()
    for d in days:
        e.ingest(f"person: {name}; met: coffee @{d}")
    return e


def _reasons(items, reason):
    return [i for i in items if (i["reason"] if isinstance(i, dict)
                                 else i.reason) == reason]


def test_a_rhythm_is_offered_once_from_the_users_own_touches():
    e = _reconnector()
    now = _ts(2026, 4, 13, 9)
    offer = _reasons(_claim(e, now), "suggest")
    assert [(o["entity"], o["lead"], o["every_days"]) for o in offer] == [
        ("Meera", "You talk to Meera about every 3 weeks — nudge you if it's "
                  "been longer than a month?", 30)]
    e.ack_notifications(offer[0]["ledger_ids"], now=now)
    assert _reasons(_claim(e, now + 86400), "suggest") == []        # never re-asked
    assert _reasons(e.due_items(now=now + 86400), "suggest") == []  # nor peeked


def test_a_dropped_offer_comes_back_the_next_day():
    e = _reconnector()
    now = _ts(2026, 4, 13, 9)
    assert len(_reasons(_claim(e, now), "suggest")) == 1          # never acked
    assert _reasons(_claim(e, now + 60), "suggest") == []           # leased
    assert len(_reasons(_claim(e, now + 86400), "suggest")) == 1


@pytest.mark.parametrize("why", ["has a rhythm", "touched long ago",
                                 "two days of contact", "a place", "a reminder"])
def test_no_rhythm_is_offered_without_a_reason(why):
    days = ("2026-03-01", "2026-03-22", "2026-04-12")
    if why == "touched long ago":
        days = ("2026-01-01", "2026-01-22", "2026-02-12")
    if why == "two days of contact":
        days = ("2026-03-22", "2026-04-12")
    e = _reconnector(days=days)
    for d in ("2026-03-02", "2026-03-23", "2026-04-11"):     # the control: offered
        e.ingest(f"person: Arjun; call: @{d}")
    meera = _pid(e, "Meera")
    if why == "has a rhythm":
        e.set_cadence(meera, 90, now=_ts(2026, 4, 12))
    if why == "a place":
        e.con.execute("UPDATE entity SET kind='place' WHERE id=?", (meera,))
    if why == "a reminder":
        e.con.execute("UPDATE fact SET interaction=NULL, is_loop=1 "
                      "WHERE entity_id=?", (meera,))
    assert [o.entity for o in _reasons(e.due_items(now=_ts(2026, 4, 13, 9)),
                                       "suggest")] == ["Arjun"]


def test_an_address_book_and_a_quiet_graph_get_no_offers():
    e = _utc_engine()
    entries = [{"name": f"Contact {i}"} for i in range(30)]
    e.import_contacts(entries, prepared=e.prepare_contacts(entries))
    e.ingest("person: Meera; int: chess")
    assert e.due_items(now=_ts(2026, 4, 13, 9)) == []
    for d in ("2026-03-02", "2026-03-23", "2026-04-11"):      # the one with a rhythm
        e.ingest(f"person: Arjun; call: @{d}")
    assert [o.entity for o in e.due_items(now=_ts(2026, 4, 13, 9))] == ["Arjun"]


def test_one_offer_a_day_the_best_evidenced_first():
    e = _reconnector()
    for d in ("2026-02-01", "2026-02-15", "2026-03-01", "2026-03-15", "2026-03-29",
              "2026-04-12"):
        e.ingest(f"person: Arjun; call: @{d}")
    now = _ts(2026, 4, 13, 9)
    first = _reasons(_claim(e, now), "suggest")
    assert [o["entity"] for o in first] == ["Arjun"]       # 6 days of contact beat 3
    assert SUGGEST_CAP == 1
    e.ack_notifications(first[0]["ledger_ids"], now=now)
    assert _reasons(_claim(e, now + 3600), "suggest") == []           # today's spent
    assert [o["entity"] for o in _reasons(_claim(e, now + 86400), "suggest")] == [
        "Meera"]


def test_a_shared_dinner_counts_for_everyone_at_the_table():
    e = _utc_engine()
    for d in ("2026-03-01", "2026-03-22", "2026-04-12"):
        e.ingest(f"person: Arjun; met: dinner @{d} | with: Meera")
    offered = {o.entity for o in _reasons(e.due_items(now=_ts(2026, 4, 13, 9)),
                                          "suggest")}
    assert offered == {"Arjun"}                     # one a day: the cap holds
    e.set_cadence(_pid(e, "Arjun"), 30, now=_ts(2026, 4, 13))
    assert [o.entity for o in _reasons(e.due_items(now=_ts(2026, 4, 13, 9)),
                                       "suggest")] == ["Meera"]


# ---- 2.6 follow-ups ----

def test_an_event_two_days_ago_asks_how_it_went_once():
    e = _utc_engine()
    e.ingest("person: Sahal; hea: knee surgery @2026-04-13")
    now = _ts(2026, 4, 15, 9)
    ask = _reasons(_claim(e, now), "followup")
    assert [(a["entity"], a["lead"]) for a in ask] == [
        ("Sahal", "Sahal — knee surgery, 2d ago · ask how it went?")]
    assert ask[0]["briefing"][0]["days_until"] == -2
    e.ack_notifications(ask[0]["ledger_ids"], now=now)
    assert _reasons(_claim(e, now + 86400), "followup") == []       # once ever


@pytest.mark.parametrize("note,why", [
    ("person: Sahal; hea: knee surgery @2026-04-11", "four days ago"),
    ("person: Sahal; hea: knee surgery @2026-04-15", "today: not over yet"),
    ("person: Sahal; wrk: started at Zoho @2026-04-13", "work news"),
    ("person: Sahal; loop: call about the surgery @2026-04-13", "a plan"),
    ("person: Sahal; met: lunch @2026-04-13", "itself a touch"),
    ("person: me; hea: my knee surgery @2026-04-13", "the user's own"),
])
def test_no_follow_up_where_there_is_nothing_to_ask(note, why):
    e = _utc_engine()
    e.ingest(note)
    e.ingest("person: Arjun; hea: flu @2026-04-13")             # the control: asked
    assert [a.entity for a in _reasons(e.due_items(now=_ts(2026, 4, 15, 9)),
                                       "followup")] == ["Arjun"], why


def test_a_touch_since_the_event_means_you_already_asked():
    e = _utc_engine()
    e.ingest("person: Sahal; hea: knee surgery @2026-04-13")
    e.ingest("person: Arjun; hea: flu @2026-04-13")             # the control: asked
    e.ingest("person: Sahal; call: @2026-04-14")
    assert [a.entity for a in _reasons(e.due_items(now=_ts(2026, 4, 15, 9)),
                                       "followup")] == ["Arjun"]


def test_at_most_three_follow_ups_a_day_most_recent_first():
    e = _utc_engine()
    for name, day in (("A", 13), ("B", 13), ("C", 14), ("D", 14), ("E", 13)):
        e.ingest(f"person: {name}; evt: moved house @2026-04-{day}")
    now = _ts(2026, 4, 15, 9)
    first = _reasons(_claim(e, now), "followup")
    assert len(first) == FOLLOWUP_CAP == 3
    assert [f["entity"] for f in first][:2] == ["C", "D"]
    e.ack_notifications([i for f in first for i in f["ledger_ids"]], now=now)
    assert _reasons(_claim(e, now + 3600), "followup") == []           # spent
    rest = _reasons(_claim(e, now + 86400), "followup")
    assert {f["entity"] for f in rest} | {f["entity"] for f in first} == set("ABCDE")
    assert len(rest) == 2                  # the rest, while still inside the window


# ---- through the bot, and the opener ----

def test_the_bot_offers_a_rhythm_and_a_yes_sets_it(tmp_path, monkeypatch):
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    h = {"X-User-Id": "telegram:7"}
    for delta in (-30, -16, -2):
        c.post("/v1/notes", json={"text": f"person: Meera; met: coffee @{_day(delta)}"},
               headers=h)
    sent = []
    monkeypatch.setattr(type(bot), "send", lambda self, chat, r: sent.append(r))
    bot.push_due_briefings(7)
    offer = next(r for r in sent if r.text.startswith("💡"))
    pid = _person(c, "Meera")
    assert offer.text == ("💡 You talk to Meera about every 2 weeks — nudge you "
                          "if it's been longer than a month?")     # 1.5 x 14d -> 30
    assert [(b["text"], b["callback_data"]) for b in offer.buttons[0]] == [
        ("🔁 yes, every month", f"e:{pid}:30"), ("no thanks", f"e:{pid}:0")]
    assert all(d["reason"] != "suggest"                          # delivered: done
               for d in c.get("/v1/due-briefings", headers=h).json()["due"])
    tap = {"id": "q", "data": f"e:{pid}:30", "from": {"id": 7},
           "message": {"message_id": 9, "chat": {"id": 70}}}
    assert bot.handle_callback(tap) == ("🔁 I'll nudge you when it's been "
                                        "longer than a month")
    assert c.get(f"/v1/facts?entity_id={pid}", headers=h).json()["every_days"] == 30


def test_the_bot_asks_how_it_went_with_touch_chips(tmp_path, monkeypatch):
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    c.post("/v1/notes", json={"text": f"person: Sahal; hea: knee surgery @{_day(-2)}"},
           headers={"X-User-Id": "telegram:7"})
    sent = []
    monkeypatch.setattr(type(bot), "send", lambda self, chat, r: sent.append(r))
    assert bot.push_due_briefings(7) == 1
    pid = _person(c, "Sahal")
    assert sent[0].text == "💬 Sahal — knee surgery, 2d ago · ask how it went?"
    assert [b["callback_data"] for b in sent[0].buttons[0]] == [
        f"t:{pid}:call", f"t:{pid}:met", f"t:{pid}:message"]
    assert bot.push_due_briefings(7) == 0                       # acked: asked once


class _FakeLLM:
    def __init__(self, holder, reply="How's the knee healing, Sahal?", fail=False):
        self.holder, self.reply, self.fail, self.prompts = holder, reply, fail, []

    def complete(self, prompt, max_tokens=1000, temperature=0.2, json_mode=False):
        assert not self.holder["lock"].locked(), "the opener ran under the lock"
        self.prompts.append(prompt)
        if self.fail:
            raise TimeoutError("provider down")
        return self.reply


def _opener_client(tmp_path, monkeypatch, llm_kw=None):
    from relation_os import config as cfg_mod
    from relation_os.answer import Opener
    holder: dict = {}
    llm = _FakeLLM(holder, **(llm_kw or {}))
    monkeypatch.setattr(cfg_mod, "build_opener", lambda cfg: Opener(llm))
    c = _client(tmp_path)
    holder["lock"] = c.app.state.lock
    return c, llm


def test_a_nudge_carries_an_opener_phrased_outside_the_lock(tmp_path, monkeypatch):
    c, llm = _opener_client(tmp_path, monkeypatch, {
        "reply": "<think>hmm</think>\n\"How's the knee healing, Sahal?\"\nextra"})
    h = {"X-User-Id": "telegram:7"}
    c.post("/v1/notes", json={"text": f"person: Sahal; hea: knee surgery @{_day(-2)}; "
                                      f"evt: exam @{_day(1)}"}, headers=h)
    due = c.post("/v1/due-briefings/claim", headers=h).json()["due"]
    by = {d["reason"]: d for d in due}
    assert by["followup"]["opener"] == "How's the knee healing, Sahal?"
    assert "opener" not in by["date"]                    # only a nudge about a person
    assert len(llm.prompts) == 1 and "- knee surgery" in llm.prompts[0]
    assert "exam" not in llm.prompts[0]                  # only the push's own facts


def test_a_failing_opener_never_costs_the_push(tmp_path, monkeypatch):
    c, _ = _opener_client(tmp_path, monkeypatch, {"fail": True})
    bot = _bot_on(c, monkeypatch)
    c.post("/v1/notes", json={"text": f"person: Sahal; hea: knee surgery @{_day(-2)}"},
           headers={"X-User-Id": "telegram:7"})
    sent = []
    monkeypatch.setattr(type(bot), "send", lambda self, chat, r: sent.append(r))
    assert bot.push_due_briefings(7) == 1
    assert "✍️" not in sent[0].text


def test_the_opener_renders_under_the_nudge():
    from relation_os.telegram_bot import Bot
    text = Bot._due_text({"reason": "followup", "entity_id": 1, "entity": "Sahal",
                          "lead": "Sahal — knee surgery, 2d ago · ask how it went?",
                          "briefing": [{"text": "knee surgery", "is_loop": False,
                                        "event_date": None, "event_time": None}],
                          "opener": "How's the knee?"})
    assert text == ("💬 Sahal — knee surgery, 2d ago · ask how it went?\n"
                    "✍️ How's the knee?")


def test_the_opener_is_off_by_default_and_needs_a_model():
    from relation_os import config as cfg_mod
    from relation_os.answer import Opener
    from relation_os.config import LLMConfig
    assert cfg_mod.build_opener(Config()) is None
    assert cfg_mod.build_opener(Config(briefing=BriefingConfig(opener=True))) is None
    on = Config(briefing=BriefingConfig(opener=True),
                llm=LLMConfig(provider="groq", groq_api_key="k"))
    assert isinstance(cfg_mod.build_opener(on), Opener)


def test_the_follow_up_and_offer_reads_are_index_searches():
    e = _reconnector()
    e.ingest("person: Sahal; hea: knee surgery @2026-04-11")
    traced = []
    e.con.set_trace_callback(traced.append)
    due = e.claim_due(OPEN, now=_ts(2026, 4, 13, 9))
    e.con.set_trace_callback(None)
    assert {d["reason"] for d in due} >= {"followup", "suggest"}   # both reads ran
    for sql in traced:
        if not sql.lstrip().upper().startswith("SELECT"):
            continue
        plan = " ".join(r[3] for r in e.con.execute("EXPLAIN QUERY PLAN " + sql))
        assert "SCAN" not in plan, (sql, plan)


# ============ persona 14: the importer =========================================
# Brings their life in from elsewhere — a calendar export, WhatsApp chats —
# and groups people into circles. What used to go wrong (or could not be done):
#   * a calendar or a chat history could not be brought in at all
#   * a date the ENGINE parsed (a calendar's next meeting) was dropped as an
#     unlicensed future date and then re-stamped with today
#   * a rhythm had to be set person by person

import json  # noqa: E402

from relation_os import importer as imp_mod  # noqa: E402
from relation_os.engine import MEETING_LEAD_S  # noqa: E402
from relation_os.extract import (  # noqa: E402
    RuleExtractor, synthetic_extraction, tag_transcript)


def _edges(c, uid=7):
    return sorted((e["a_name"], e["relation"], e["b_name"], e["status"])
                  for e in _export_edges(c, uid))


def _export_edges(c, uid=7):
    dump = _export(c, uid)
    names = {x["id"]: x["canonical_name"] for x in dump["entities"]}
    return [{"a_name": names[e["entity_a"]], "b_name": names[e["entity_b"]],
             "relation": e["relation"], "status": e["status"]}
            for e in dump["edges"]]


# ---- 4.1 circles ----

def test_a_tag_is_a_note_that_puts_people_in_a_named_circle(tmp_path):
    c, h = _client(tmp_path), {"X-User-Id": "telegram:7"}
    r = c.post("/v1/circles/tag", json={"members": ["Arjun", " Meera ", "me"],
                                        "circle": "College  friends"}, headers=h)
    assert r.status_code == 200
    assert {(e["a_name"], e["b_name"]) for e in r.json()["edges"]} == {
        ("Arjun", "College friends"), ("Meera", "College friends"),
        ("me", "College friends")}
    c.post("/v1/circles/tag", json={"members": ["Arjun"], "circle": "college friends"},
           headers=h)                                    # again: the same circle
    kinds = {x["canonical_name"]: x["kind"] for x in _export(c)["entities"]}
    assert kinds["College friends"] == "group" and len(kinds) == 4
    assert [e for e in _edges(c) if e[0] == "Arjun"] == [
        ("Arjun", "member_of", "College friends", "active")]


@pytest.mark.parametrize("body", [
    {"members": ["Arjun, Rao"], "circle": "x"}, {"members": [" "], "circle": "x"},
    {"members": ["Arjun"], "circle": " "}, {"members": ["A=B"], "circle": "x"},
    {"members": [], "circle": "x"}, {"members": ["A"] * 51, "circle": "x"}])
def test_a_malformed_tag_is_refused(tmp_path, body):
    c = _client(tmp_path)
    assert c.post("/v1/circles/tag", json=body,
                  headers={"X-User-Id": "telegram:7"}).status_code == 422


def test_a_tag_naming_a_namesake_asks_and_the_answer_needs_no_model(
        tmp_path, monkeypatch):
    from relation_os import config as cfg_mod

    class NoModelForTags(RuleExtractor):
        def extract(self, transcript, note_ts, **kw):
            assert not transcript.startswith("(tagged:"), "a tag reached the model"
            return super().extract(transcript, note_ts)
    monkeypatch.setattr(cfg_mod, "build_extractor", lambda cfg: NoModelForTags())
    c, h = _client(tmp_path), {"X-User-Id": "telegram:7"}
    c.post("/v1/notes", json={"text": "person: Arjun; hea: knee"}, headers=h)
    r = c.post("/v1/notes", json={"text": "person: another Arjun; int: pens"},
               headers=h).json()
    c.post(f"/v1/references/{r['pending_references'][0]['id']}/select",
           json={"candidate_id": None}, headers=h)
    ask = c.post("/v1/circles/tag", json={"members": ["Arjun"], "circle": "gym"},
                 headers=h).json()["pending_references"][0]
    assert ask["reference"] == "Arjun" and len(ask["candidates"]) == 2
    assert _edges(c) == []                                   # nothing written yet
    pick = ask["candidates"][1]["id"]
    done = c.post(f"/v1/references/{ask['id']}/select",
                  json={"candidate_id": pick}, headers=h).json()
    assert [(e["a_name"], e["b_name"]) for e in done["edges"]] == [("Arjun", "gym")]
    dump = _export(c)
    edge = next(e for e in dump["edges"] if e["relation"] == "member_of")
    assert edge["entity_a"] == pick


def test_a_tag_transcript_round_trips_to_its_extraction():
    ext = synthetic_extraction(tag_transcript(["Arjun", "Meera"], "college"))
    assert [(e.mention, e.kind) for e in ext.entities] == [
        ("college", "group"), ("Arjun", "person"), ("Meera", "person")]
    assert [(e.a, e.relation, e.b) for e in ext.edges] == [
        ("Arjun", "member_of", "college"), ("Meera", "member_of", "college")]
    assert synthetic_extraction("tagged: Arjun = college") is None


def _circle(e, members, circle, every, set_on):
    e.defer_or_ingest(tag_transcript(members, circle))
    gid = e.con.execute("SELECT id FROM entity WHERE kind='group' AND "
                        "canonical_name=?", (circle,)).fetchone()[0]
    e.con.execute("UPDATE edge SET created_at=?", (set_on,))   # tagged that day
    e.set_cadence(gid, every, now=set_on)
    return gid


def test_a_circle_rhythm_reaches_every_member():
    e = _utc_engine()
    for name in ("Arjun", "Meera", "Sahal"):
        e.ingest(f"person: {name}; int: chess")
    _circle(e, ["Arjun", "Meera"], "college", 60, _ts(2026, 1, 1))
    e.set_cadence(_pid(e, "Meera"), 14, now=_ts(2026, 1, 1))     # her own is tighter
    leads = sorted(d.lead for d in _reasons(e.due_items(now=_ts(2026, 3, 5)),
                                            "overdue"))
    assert leads == ["63 days and nothing logged with Arjun (you aim for every "
                     "2 months with college)",
                     "63 days and nothing logged with Meera (you aim for every "
                     "2 weeks)"]                                  # Sahal: no rhythm


def test_joining_a_circle_late_is_counted_from_the_day_you_joined():
    e = _utc_engine()
    e.ingest("person: Arjun; int: chess")
    _circle(e, ["Arjun"], "college", 30, _ts(2026, 1, 1))
    e.ingest("person: Meera; int: chess")
    e.defer_or_ingest(tag_transcript(["Meera"], "college"))
    e.con.execute("UPDATE edge SET created_at=? WHERE entity_a=?",
                  (_ts(2026, 1, 25), _pid(e, "Meera")))
    names = [d.entity for d in _reasons(e.due_items(now=_ts(2026, 2, 5)), "overdue")]
    assert names == ["Arjun"]                                    # Meera: 11 days in


def test_leaving_a_circle_ends_its_rhythm():
    e = _utc_engine()
    e.ingest("person: Arjun; int: chess")
    _circle(e, ["Arjun"], "college", 30, _ts(2026, 1, 1))
    assert [d.entity for d in _reasons(e.due_items(now=_ts(2026, 3, 1)),
                                       "overdue")] == ["Arjun"]   # the control
    e.con.execute("UPDATE edge SET status='stale'")
    assert _reasons(e.due_items(now=_ts(2026, 3, 1)), "overdue") == []


def test_a_rhythm_is_for_a_person_or_a_circle(tmp_path):
    c, h = _client(tmp_path), {"X-User-Id": "telegram:7"}
    c.post("/v1/notes", json={"text": "org: Zoho; wrk: makes software"}, headers=h)
    zoho = next(x["id"] for x in _export(c)["entities"] if x["kind"] == "org")
    r = c.put(f"/v1/entities/{zoho}/cadence", json={"every_days": 30}, headers=h)
    assert r.status_code == 422 and "person or a circle" in r.json()["detail"]


def test_a_circle_member_is_never_offered_a_rhythm_of_their_own():
    e = _reconnector()
    offered = [d.entity for d in _reasons(e.due_items(now=_ts(2026, 4, 13, 9)),
                                          "suggest")]
    assert offered == ["Meera"]                                     # the control
    _circle(e, ["Meera"], "college", 60, _ts(2026, 1, 1))
    assert _reasons(e.due_items(now=_ts(2026, 4, 13, 9)), "suggest") == []


def test_every_reaches_a_circle_through_the_bot(tmp_path, monkeypatch):
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    h = {"X-User-Id": "telegram:7"}
    tagged = _text(bot.handle(70, "/tag Arjun, Meera = college", 7))
    assert "college" in tagged
    assert bot.handle(70, "/every college 2m", 7) == (
        "🔁 I'll nudge you when it's been longer than 2 months")
    gid = c.get("/v1/facts?person=college&kind=group", headers=h).json()["entity_id"]
    assert c.get(f"/v1/facts?entity_id={gid}", headers=h).json()["every_days"] == 60
    assert bot.handle(70, "/tag nobody", 7) == "usage: /tag <name>, <name> = <circle>"
    assert c.get("/v1/facts?person=x&kind=planet", headers=h).status_code == 422


# ---- 4.2 calendar ----

def _ics(*events, owner="me@x.com"):
    head = "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n" + (
        f"X-WR-CALNAME:{owner}\r\n" if owner else "")
    return head + "".join(events) + "END:VCALENDAR\r\n"


def _vevent(summary, start, *lines):
    body = "".join(f"{ln}\r\n" for ln in lines)
    return (f"BEGIN:VEVENT\r\nSUMMARY:{summary}\r\nDTSTART{start}\r\n{body}"
            "END:VEVENT\r\n")


_ARJUN = "ATTENDEE;CN=Arjun Rao;PARTSTAT=ACCEPTED:mailto:arjun@x.com"
_ME = "ORGANIZER;CN=Me:mailto:me@x.com"


def test_a_messy_calendar_export_parses_to_the_people_who_were_there():
    text = _ics(
        _vevent("Q3 planning\\, budget", ";TZID=Asia/Kolkata:20260415T170000",
                _ME, 'ATTENDEE;CN="Rao: Arjun";PARTSTAT=ACCEPTED:mailto:Arjun@X.com',
                "ATTENDEE;CN=Meera;PARTSTAT=DECLINED:mailto:meera@x.com",
                "ATTENDEE;CN=Room 4;CUTYPE=ROOM:mailto:room@x.com",
                "LOCATION:https://meet.google.com/abc-def",
                "BEGIN:VALARM", "SUMMARY:ping", "END:VALARM"),
        _vevent("Lunch", ":20260416", _ARJUN),                 # all-day
        _vevent("Long\r\n  title", ":20260417T090000", _ARJUN),  # folded, floating
        _vevent("Standup", ":20260401T040000Z", _ARJUN, "RRULE:FREQ=WEEKLY"),
        _vevent("Arjun bday", ";VALUE=DATE:19900301", _ARJUN, "RRULE:FREQ=YEARLY"),
        _vevent("Off", ":20260418T090000Z", _ARJUN, "STATUS:CANCELLED"),
        _vevent("Dentist", ":20260419T090000Z", _ME),           # only me
        _vevent("Ancient", ":20200101T090000Z", _ARJUN))
    got = imp_mod.ics_events(text, UTC, dt.date(2026, 4, 20), 365, 90)
    assert [(e["summary"], e["date"], e["time"], e["recurrence"], e["online"],
             [a["email"] or a["name"] for a in e["attendees"]])
            for e in got["events"]] == [
        ("Q3 planning, budget", "2026-04-15", "11:30", None, True, ["arjun@x.com"]),
        ("Lunch", "2026-04-16", None, None, False, ["arjun@x.com"]),
        ("Long title", "2026-04-17", "09:00", None, False, ["arjun@x.com"]),
        ("Standup", "2026-04-01", "04:00", "weekly", False, ["arjun@x.com"]),
        ("Arjun bday", "1990-03-01", None, "yearly", False, ["arjun@x.com"])]
    assert got["skipped"] == {"cancelled": 1, "repeating": 0, "out of range": 1,
                              "no one else": 1}
    assert got["events"][0]["attendees"][0]["name"] == "Rao: Arjun"


def test_a_calendar_import_files_meetings_under_the_people_in_them(tmp_path):
    c, h = _client(tmp_path), {"X-User-Id": "telegram:7"}
    c.post("/v1/notes", json={"text": "person: Arjun Rao; contact: email arjun@x.com"},
           headers=h)
    d = lambda n: (dt.date.today() + dt.timedelta(days=n)).strftime("%Y%m%d")  # noqa: E731
    text = _ics(
        _vevent("Coffee", f":{d(-3)}T090000", _ME, _ARJUN,
                "ATTENDEE;CN=Meera:mailto:meera@x.com"),
        _vevent("Review", f":{d(3)}T090000", _ARJUN, "LOCATION:https://zoom.us/j/1"))
    up = lambda: c.post("/v1/import/calendar", headers=h, files={  # noqa: E731
        "file": ("work.ics", text.encode(), "text/calendar")}).json()
    first = up()
    assert (first["events"], [p["name"] for p in first["created"]],
            [p["name"] for p in first["merged"]]) == (2, ["Meera"], ["Arjun Rao"])
    facts = {f["text"]: f for f in _export(c)["facts"]}
    assert (facts["Coffee"]["event_date"], facts["Coffee"]["interaction"]) == (
        _day(-3), "met")
    # the next meeting keeps ITS date (the engine parsed it) and is no touch yet
    assert (facts["Review"]["event_date"], facts["Review"]["event_time"],
            facts["Review"]["interaction"]) == (_day(3), "09:00", None)
    meera = c.get("/v1/facts?person=Meera", headers=h).json()
    assert [f["text"] for f in meera["facts"]] == ["Coffee"]       # a participant
    assert meera["last_touch"]["date"] == _day(-3)
    again = up()                                                   # the same file
    assert again["events"] == 0 and again["skipped"]["already saved"] == 2
    assert len(_export(c)["facts"]) == 2
    people = [x["canonical_name"] for x in _export(c)["entities"]
              if x["kind"] == "person"]
    assert sorted(people) == ["Arjun Rao", "Meera"]                # nobody twice


def test_a_meeting_is_briefed_half_an_hour_before_it_starts():
    e = _utc_engine()
    e.ingest("person: Arjun; hea: knee surgery")
    e.ingest("person: Arjun; evt: Q3 review @2026-04-15 17:00 | with: Meera")
    at = _ts(2026, 4, 15, 17)
    assert _reasons(e.due_items(now=at - MEETING_LEAD_S - 60), "meeting") == []
    item = _reasons(e.due_items(now=at - 25 * 60), "meeting")
    assert [(i.lead, [f["text"] for f in i.facts]) for i in item] == [
        ("Q3 review with Arjun, Meera at 17:00 — in 25 min",
         ["Q3 review", "knee surgery"])]
    assert _reasons(e.due_items(now=at + 60), "meeting") == []      # started
    first = _reasons(_claim(e, at - 20 * 60, BriefingConfig(
        hour=23, quiet_start=22, quiet_end=7).policy()), "meeting")
    assert len(first) == 1                       # at its time, whatever the hour
    e.ack_notifications(first[0]["ledger_ids"], now=at - 20 * 60)
    assert _reasons(_claim(e, at - 10 * 60), "meeting") == []      # once


@pytest.mark.parametrize("note", [
    "person: Arjun; loop: call him @2026-04-15 17:00",            # a reminder's job
    "person: me; evt: dentist @2026-04-15 17:00",                 # your own
    "person: Arjun; evt: Q3 review @2026-04-15"])                 # no time
def test_no_meeting_briefing_without_a_meeting(note):
    e = _utc_engine()
    e.ingest(note)
    e.ingest("person: Meera; evt: lunch @2026-04-15 17:10")       # the control
    assert [i.entity for i in _reasons(e.due_items(now=_ts(2026, 4, 15, 16, 45)),
                                       "meeting")] == ["Meera"]


def test_the_bot_imports_a_calendar_and_renders_a_meeting(tmp_path, monkeypatch):
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    text = _ics(_vevent("Coffee", f":{(dt.date.today() - dt.timedelta(days=2)).strftime('%Y%m%d')}T090000",
                        _ARJUN, "RRULE:FREQ=HOURLY") +
                _vevent("Lunch", f":{(dt.date.today() - dt.timedelta(days=2)).strftime('%Y%m%d')}T130000",
                        _ARJUN))
    monkeypatch.setattr(type(bot), "_tg_file", lambda self, fid: text.encode())
    out = bot.route(70, {"message_id": 1, "from": {"id": 7},
                         "document": {"file_id": "f", "file_name": "cal.ics"}})
    assert out == ("📅 imported cal.ics: 1 meeting(s) — 1 new people, 0 I "
                   "already knew · skipped: 1 repeating")
    from relation_os.telegram_bot import Bot
    shown = Bot._render_due({"reason": "meeting", "entity_id": 1, "entity": "Arjun",
                             "lead": "Q3 review with Arjun at 17:00 — in 25 min",
                             "briefing": [{"text": "Q3 review", "is_loop": False,
                                           "event_date": None, "event_time": None},
                                          {"text": "knee surgery", "is_loop": False,
                                           "event_date": None, "event_time": None}]})
    assert (shown.text, shown.buttons) == (
        "📅 Q3 review with Arjun at 17:00 — in 25 min\n• knee surgery", None)


# ---- 4.3 WhatsApp chat history ----

def _wa(*days_who, fmt="{d:%d/%m/%Y}, 21:15 - {who}: {msg}"):
    return "\n".join(fmt.format(d=d, who=who, msg=msg) for d, who, msg in days_who)


@pytest.mark.parametrize("text,days", [
    ("15/04/2026, 21:15 - Messages and calls are end-to-end encrypted.\n"
     "15/04/2026, 21:15 - Meera: hi: there\n16/04/2026, 08:01 - Me: yo\n"
     "a second line of the same message", ["2026-04-15", "2026-04-16"]),
    ("[15/04/2026, 21:15:03] Meera: hi\n‎[16/04/2026, 08:01:00] Me: <image>",
     ["2026-04-15", "2026-04-16"]),
    ("4/15/26, 9:15 PM - Meera: hi\n4/16/26, 9:15 AM - Me: hey",
     ["2026-04-15", "2026-04-16"]),
    ("15.04.26, 21:15 - Meera: hallo", ["2026-04-15"]),
    ("03/03/2026, 10:00 - Meera: hi", ["2026-03-03"]),         # same either way
])
def test_whatsapp_exports_in_any_locale_give_the_days_talked(text, days):
    assert imp_mod.whatsapp_days(text, "Meera")["days"] == days


@pytest.mark.parametrize("text,partner,why", [
    ("hello there\nno timestamps", "Meera", "isn't a WhatsApp chat export"),
    ("15/04/2026, 21:15 - Meera: hi\n15/04/2026, 21:16 - Arjun: hey\n"
     "15/04/2026, 21:17 - Me: yo", "Meera", "group chat"),
    ("15/04/2026, 21:15 - Meera: hi", None, "can't tell who"),
    ("03/04/2026, 21:15 - Meera: hi\n04/03/2026, 21:15 - Me: hi", "Meera",
     "day from the month"),
])
def test_an_export_that_cannot_be_read_safely_is_refused(text, partner, why):
    with pytest.raises(ValueError, match=why):
        imp_mod.whatsapp_days(text, partner)


@pytest.mark.parametrize("name,who", [
    ("WhatsApp Chat with Meera.txt", "Meera"), ("WhatsApp Chat - Meera K.zip", "Meera K"),
    ("WhatsApp-Chat mit Meera.txt", "Meera"), ("notes.txt", None)])
def test_the_chat_partner_comes_from_whatsapps_file_name(name, who):
    assert imp_mod.whatsapp_partner(name) == who


def _chat_upload(c, text, name="WhatsApp Chat with Meera.txt", **form):
    return c.post("/v1/import/chat", headers={"X-User-Id": "telegram:7"},
                  data={k: str(v) for k, v in form.items()},
                  files={"file": (name, text.encode(), "text/plain")})


def test_a_chat_history_becomes_dated_touches_and_never_its_words(tmp_path):
    c, h = _client(tmp_path), {"X-User-Id": "telegram:7"}
    today = dt.date.today()
    text = _wa(*[(today - dt.timedelta(days=k), "Meera" if k % 2 else "Me",
                  "the secret plan") for k in (1, 1, 2, 13, 40, 400)])
    r = _chat_upload(c, text).json()
    assert (r["name"], r["days"], r["skipped"]) == (
        "Meera", 4, {"already saved": 0, "out of range": 1})
    assert _chat_upload(c, text).json()["days"] == 0            # nothing twice
    card = c.get(f"/v1/facts?entity_id={r['entity_id']}", headers=h).json()
    assert card["last_touch"] == {"date": _day(-1), "channel": "message",
                                  "ago": "yesterday"}
    assert "secret" not in json.dumps(_export(c))              # dates only


def test_a_chat_with_a_namesake_asks_first_and_writes_nothing(tmp_path):
    c, h = _client(tmp_path), {"X-User-Id": "telegram:7"}
    c.post("/v1/notes", json={"text": "person: Meera; hea: knee"}, headers=h)
    r = c.post("/v1/notes", json={"text": "person: another Meera; int: chess"},
               headers=h).json()
    c.post(f"/v1/references/{r['pending_references'][0]['id']}/select",
           json={"candidate_id": None}, headers=h)
    text = _wa((dt.date.today() - dt.timedelta(days=2), "Meera", "hi"))
    ask = _chat_upload(c, text).json()["ambiguous"]
    assert len(ask["candidates"]) == 2
    assert not any(f["interaction"] for f in _export(c)["facts"])
    pick = ask["candidates"][0]["id"]
    done = _chat_upload(c, text, entity_id=pick).json()
    assert (done["entity_id"], done["days"]) == (pick, 1)
    assert _chat_upload(c, text, entity_id=999999).status_code == 404


def test_a_chat_with_an_unsaved_number_finds_the_contact_by_phone(tmp_path):
    c, h = _client(tmp_path), {"X-User-Id": "telegram:7"}
    c.post("/v1/notes", json={"text": "person: Meera; contact: phone +91 98450 12345"},
           headers=h)
    text = _wa((dt.date.today() - dt.timedelta(days=2), "+91 98450 12345", "hi"))
    r = _chat_upload(c, text, name="WhatsApp Chat with +91 98450 12345.txt").json()
    assert (r["name"], r["days"]) == ("Meera", 1)
    stranger = _chat_upload(c, _wa((dt.date.today() - dt.timedelta(days=2),
                                    "Kiran", "hi")),
                            name="WhatsApp Chat with Kiran.txt").json()
    assert stranger["name"] == "Kiran"                            # added as a contact


def test_an_imported_history_powers_the_rhythm_offer_on_day_one(tmp_path):
    c, h = _client(tmp_path), {"X-User-Id": "telegram:7"}
    today = dt.date.today()
    _chat_upload(c, _wa(*[(today - dt.timedelta(days=k), "Meera", "hi")
                          for k in (2, 23, 44, 65)]))
    offers = [d for d in c.get("/v1/due-briefings", headers=h).json()["due"]
              if d["reason"] == "suggest"]
    assert [(o["entity"], o["every_days"]) for o in offers] == [("Meera", 30)]


def test_the_bot_imports_a_chat_and_asks_which_namesake(tmp_path, monkeypatch):
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    h = {"X-User-Id": "telegram:7"}
    c.post("/v1/notes", json={"text": "person: Meera; hea: knee"}, headers=h)
    r = c.post("/v1/notes", json={"text": "person: another Meera; int: chess"},
               headers=h).json()
    c.post(f"/v1/references/{r['pending_references'][0]['id']}/select",
           json={"candidate_id": None}, headers=h)
    text = _wa((dt.date.today() - dt.timedelta(days=2), "Meera", "hi"))
    monkeypatch.setattr(type(bot), "_tg_file", lambda self, fid: text.encode())
    doc = {"message_id": 1, "from": {"id": 7}, "document": {
        "file_id": "f", "file_name": "WhatsApp Chat with Meera.txt"}}
    ask = type(bot).route(bot, 70, doc)                        # keep the buttons
    assert ask.text == "❓ Which Meera is this chat with?"
    chip = ask.buttons[1][0]["callback_data"]
    tap = {"id": "q", "data": chip, "from": {"id": 7},
           "message": {"message_id": 2, "chat": {"id": 70}}}
    assert bot.handle_callback(tap) == "💬 Meera: logged 1 day(s) you talked"
    assert bot.handle_callback(tap).startswith("✋ that import isn't open")


def test_the_v8_migration_indexes_circle_members(tmp_path):
    from relation_os import db
    path = str(tmp_path / "old.db")
    v1_database(path)[0].close()
    db.upgrade_file(path)
    con = db.connect(path)
    plan = " ".join(r[3] for r in con.execute(
        "EXPLAIN QUERY PLAN SELECT entity_a FROM edge WHERE tenant_id=1 "
        "AND entity_b IN (2, 3) AND relation='member_of' AND status='active'"))
    assert "edge_target" in plan and "SCAN" not in plan


def test_the_circle_and_meeting_reads_are_index_searches():
    e = _utc_engine()
    e.ingest("person: Arjun; evt: Q3 review @2026-04-15 17:00 | with: Meera")
    _circle(e, ["Arjun"], "college", 30, _ts(2026, 1, 1))
    traced = []
    e.con.set_trace_callback(traced.append)
    due = e.claim_due(OPEN, now=_ts(2026, 4, 15, 16, 40))
    e.con.set_trace_callback(None)
    assert {d["reason"] for d in due} >= {"meeting", "overdue"}
    for sql in traced:
        if not sql.lstrip().upper().startswith("SELECT"):
            continue
        plan = " ".join(r[3] for r in e.con.execute("EXPLAIN QUERY PLAN " + sql))
        assert "SCAN" not in plan, (sql, plan)


# ============ persona 15: the screen user ======================================
# Opens the Mini App from the bot's menu button: browses people, searches a
# 2k-name contact book by a fragment of a name, scrolls a long timeline while
# the bot keeps saving notes, answers the questions that scrolled away in the
# chat — and is sometimes not who they claim to be. What used to go wrong (or
# could not be done):
#   * there was no screen at all; a question chip that scrolled away was lost
#   * a person's card and briefing walked EVERY active fact of the tenant
#   * the facts list had no pages: a long history was one response

import json as _json  # noqa: E402
import time as _time  # noqa: E402
import urllib.parse as _up  # noqa: E402

from relation_os import miniapp  # noqa: E402
from relation_os.config import ConfigError, TelegramConfig  # noqa: E402

_BOT = "4242:SCREEN-test"
_TOKEN = "t" * 24


def _screen(tmp_path, bot_token=_BOT):
    return TestClient(create_app(Config(
        db_path=str(tmp_path / "t.db"), server=ServerConfig(internal_token=_TOKEN),
        telegram=TelegramConfig(bot_token=bot_token),
        briefing=BriefingConfig(hour=0, quiet_start=0, quiet_end=0))),
        raise_server_exceptions=False)


def _tma(uid=7, token=_BOT, age=0):
    fields = {"auth_date": str(int(_time.time() - age)),
              "user": _json.dumps({"id": uid, "first_name": "Ann"})}
    fields["hash"] = miniapp.sign(fields, token)
    return {"Authorization": "tma " + _up.urlencode(fields)}


def _bot_h(uid=7):
    return {"X-Internal-Token": _TOKEN, "X-User-Id": f"telegram:{uid}"}


def _tenants(c):
    return c.app.state.make_engine("cli:local").con.execute(
        "SELECT count(*) FROM tenant").fetchone()[0]


def test_the_chat_and_the_screen_open_one_graph(tmp_path):
    c = _screen(tmp_path)
    c.post("/v1/notes", json={"text": "person: Arjun Rao; hea: knee surgery"},
           headers=_bot_h())
    listed = c.get("/v1/entities", headers=_tma(7)).json()["entities"]
    assert [e["canonical_name"] for e in listed] == ["Arjun Rao"]
    assert c.get("/v1/entities", headers=_tma(8)).json()["entities"] == []


@pytest.mark.parametrize("extra", [{"X-User-Id": "telegram:8"},
                                   {"X-Internal-Token": _TOKEN}])
def test_a_page_cannot_claim_another_user_or_borrow_the_bots_token(tmp_path, extra):
    c = _screen(tmp_path)
    r = c.get("/v1/entities", headers={**_tma(7), **extra})
    assert r.status_code == 400 and "carries its own identity" in r.json()["detail"]


def test_a_page_never_reaches_the_bot_only_roster(tmp_path):
    c = _screen(tmp_path)
    assert c.get("/v1/tenants/push-roster?provider=telegram",
                 headers=_tma(7)).status_code == 401
    assert c.get("/v1/tenants/push-roster?provider=telegram",
                 headers={"X-Internal-Token": _TOKEN}).status_code == 200


@pytest.mark.parametrize("headers,why", [
    (_tma(7, age=miniapp.INIT_DATA_MAX_AGE_S + 60), "expired"),
    (_tma(7, token="1:SOMEONE-ELSES-BOT"), "signature"),
    ({"Authorization": "tma "}, "missing"),
    ({"Authorization": "Basic abc"}, "unsupported"),
    ({"Authorization": "Bearer abc"}, "session expired"),
    ({}, "internal token"),
])
def test_a_forged_or_stale_page_is_refused_and_provisions_nobody(tmp_path,
                                                                 headers, why):
    c = _screen(tmp_path)
    before = _tenants(c)
    r = c.post("/v1/message", json={"text": "person: Arjun; int: chess"},
               headers=headers)
    assert r.status_code == 401 and why in r.json()["detail"]
    assert _tenants(c) == before


def test_without_a_bot_token_the_server_takes_no_page(tmp_path):
    c = _screen(tmp_path, bot_token="")
    r = c.get("/v1/entities", headers=_tma(7, token=""))
    assert r.status_code == 401 and "not configured" in r.json()["detail"]


def test_search_finds_a_name_behind_its_label_in_any_script(tmp_path):
    c = _screen(tmp_path)
    e = c.app.state.make_engine("telegram:7")
    e.import_contacts([{"name": n, "contacts": []} for n in (
        "Ma Clg Keerthana", "Arjun Rao", "Arjun Menon", "Ravi", "ശ്രീധർ")])
    find = lambda q: sorted(x["canonical_name"] for x in c.get(  # noqa: E731
        "/v1/entities", params={"q": q}, headers=_tma(7)).json()["entities"])
    assert find("keer") == ["Ma Clg Keerthana"]
    assert find("ARJ") == ["Arjun Menon", "Arjun Rao"]
    assert find("ar ra") == ["Arjun Rao"]              # every token must match
    assert find("ശ്രീ") == ["ശ്രീധർ"]
    assert find("zz") == [] and find("!!") == []


def test_search_and_the_views_are_index_searches():
    e = make_engine("alice")
    e.import_contacts([{"name": f"Person {i}", "contacts": []} for i in range(30)])
    traced = []
    e.con.set_trace_callback(traced.append)
    e.list_entities(q="pers")
    e.list_entities(view="recent")
    e.list_entities(view="overdue")
    e.con.set_trace_callback(None)
    for sql in traced:
        if sql.lstrip().upper().startswith("SELECT"):
            plan = " ".join(r[3] for r in e.con.execute("EXPLAIN QUERY PLAN " + sql))
            assert "SCAN" not in plan.replace("SCAN CONSTANT", ""), (sql, plan)


def test_a_person_page_reads_their_facts_not_the_whole_graph():
    """The card, the briefing and person-scoped retrieval used to walk every
    active fact of the tenant (`entity_id=? OR EXISTS(...)`) — one person's
    page cost the graph. Now two index searches."""
    e = make_engine("alice")
    e.ingest("person: Arjun; hea: knee; int: chess")
    e.ingest("person: Meera; int: pens | with: Arjun")
    arjun = _pid(e, "Arjun")
    traced = []
    e.con.set_trace_callback(traced.append)
    e.briefing_by_id(arjun)
    e.active_facts(arjun)
    e.ask("chess", entity_id=arjun)
    e.facts_in_window("2026-01-01", "2026-12-31", entity_ids=[arjun])
    # a question naming TWO people: with 2+ ids the held-facts subquery used
    # to take fact_tenant too (its status test was not a unary +)
    meera = _pid(e, "Meera")
    e.facts_in_window("2026-01-01", "2026-12-31", entity_ids=[arjun, meera])
    from relation_os.answer import Synthesizer
    Synthesizer(e, None)._same_moment("", [arjun, meera])
    e.con.set_trace_callback(None)
    walks = []
    for sql in traced:
        if not sql.lstrip().upper().startswith("SELECT"):
            continue
        plan = [r[3] for r in e.con.execute("EXPLAIN QUERY PLAN " + sql)]
        walks += [p for p in plan
                  if p.endswith("fact_tenant (tenant_id=? AND status=?)")
                  or "edge_source_note" in p or "edge_tenant" in p]
    assert walks == []
    assert {r["text"] for r in e.active_facts(arjun)} == {"knee", "chess", "pens"}


def test_a_long_timeline_pages_by_keyset_while_notes_keep_arriving(tmp_path):
    c = _screen(tmp_path)
    for i in range(5):
        c.post("/v1/notes", json={"text": f"person: Arjun; int: hobby {i}"},
               headers=_bot_h())
    pid = c.get("/v1/facts?person=Arjun", headers=_tma()).json()["entity_id"]
    seen, before = [], None
    while True:
        q = f"/v1/facts?entity_id={pid}&limit=2" + (f"&before={before}" if before else "")
        page = c.get(q, headers=_tma()).json()
        seen += [f["text"] for f in page["facts"]]
        if len(seen) == 2:          # the bot saves another note mid-scroll
            c.post("/v1/notes", json={"text": "person: Arjun; int: late"},
                   headers=_bot_h())
        before = page["next_before"]
        if before is None:
            break
    assert seen == [f"hobby {i}" for i in (4, 3, 2, 1, 0)]  # no repeat, no gap
    assert c.get(f"/v1/facts?entity_id={pid}&limit=1000",
                 headers=_tma()).json()["next_before"] is None   # clamped, still whole


def test_the_card_is_the_whole_person_and_only_yours(tmp_path):
    c = _screen(tmp_path)
    c.post("/v1/notes", json={"text": "person: Arjun; hea: knee surgery; "
                                      "contact: phone +91 98450 12345; gift: pen"},
           headers=_bot_h())
    c.post("/v1/circles/tag", json={"members": ["Arjun"], "circle": "college"},
           headers=_bot_h())
    college = c.get("/v1/facts?person=college&kind=group", headers=_tma()).json()
    c.put(f"/v1/entities/{college['entity_id']}/cadence", json={"every_days": 60},
          headers=_tma())
    card = c.get("/v1/facts?person=Arjun", headers=_tma()).json()
    assert (card["name"], card["kind"], card["rhythm"]) == (
        "Arjun", "person", {"every_days": 60, "phrase": "every 2 months",
                            "circle": "college"})
    assert card["contacts"] == [{"channel": "phone", "value": "+91 98450 12345"}]
    assert [g["item"] for g in card["gifts"]] == ["pen"]
    assert card["briefing"] == [f["fact_id"] for f in card["facts"]]
    assert c.get(f"/v1/facts?entity_id={card['entity_id']}",
                 headers=_tma(8)).status_code == 404            # another user
    members = c.get(f"/v1/entities?circle={college['entity_id']}",
                    headers=_tma()).json()
    assert [m["canonical_name"] for m in members["entities"]] == ["Arjun"]
    assert c.get(f"/v1/entities?circle={card['entity_id']}",
                 headers=_tma()).status_code == 404             # not a circle
    assert c.get("/v1/entities?view=sideways", headers=_tma()).status_code == 422


def test_the_people_views_show_who_you_talk_to_and_who_you_let_slip(tmp_path):
    c = _screen(tmp_path)
    c.post("/v1/notes", json={"text": "person: Ravi; int: chess"}, headers=_bot_h())
    for name, ago in (("Arjun", 3), ("Meera", 1), ("Sahal", 40)):
        c.post("/v1/notes", json={"text": f"person: {name}; int: x"},
               headers=_bot_h())
        pid = c.get(f"/v1/facts?person={name}", headers=_tma()).json()["entity_id"]
        c.post(f"/v1/entities/{pid}/touch", json={"channel": "call",
                                                  "date": _day(-ago)},
               headers=_tma())
        if name == "Sahal":
            c.put(f"/v1/entities/{pid}/cadence", json={"every_days": 30},
                  headers=_tma())
    recent = c.get("/v1/entities?view=recent", headers=_tma()).json()
    assert [e["canonical_name"] for e in recent["entities"]] == [
        "Meera", "Arjun", "Sahal"]                            # Ravi: never touched
    assert recent["entities"][0]["last_touch"]["ago"] == "yesterday"
    overdue = c.get("/v1/entities?view=overdue", headers=_tma()).json()["entities"]
    assert [(e["canonical_name"], e["overdue_days"]) for e in overdue] == [
        ("Sahal", 10)]


def test_a_question_that_scrolled_away_is_still_answerable(tmp_path):
    c = _screen(tmp_path)
    c.post("/v1/notes", json={"text": "person: Arjun; hea: knee"}, headers=_bot_h())
    r = c.post("/v1/notes", json={"text": "person: another Arjun; int: pens"},
               headers=_bot_h()).json()
    c.post(f"/v1/references/{r['pending_references'][0]['id']}/select",
           json={"candidate_id": None}, headers=_bot_h())
    c.post("/v1/notes", json={"text": "person: Arjun; int: chess"}, headers=_bot_h())
    [ref] = c.get("/v1/references", headers=_tma()).json()["references"]
    assert (ref["reference"], ref["transcript"], ref["allow_new"],
            len(ref["candidates"])) == ("Arjun", "person: Arjun; int: chess",
                                        True, 2)
    out = c.post(f"/v1/references/{ref['id']}/select",
                 json={"candidate_id": ref["candidates"][0]["id"]},
                 headers=_tma()).json()
    assert [f["text"] for f in out["facts"]] == ["chess"]
    assert c.get("/v1/references", headers=_tma()).json()["references"] == []


def test_the_page_is_served_locked_down(tmp_path):
    c = _screen(tmp_path)
    page = c.get("/app/")
    csp = page.headers["content-security-policy"]
    assert page.status_code == 200 and "default-src 'none'" in csp
    assert "script-src 'self' https://telegram.org;" in csp      # no inline script
    assert "connect-src 'self';" in csp
    assert page.headers["x-content-type-options"] == "nosniff"
    for name in ("app.js", "app.css"):
        r = c.get(f"/app/{name}")
        assert r.status_code == 200 and r.headers["content-security-policy"] == csp
    import re as _re
    scripts = _re.findall(r"<script\b[^>]*>", page.text)
    assert scripts and all("src=" in s for s in scripts)          # none inline
    js = c.get("/app/app.js").text
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write",
                 "eval(", "new Function"):
        assert sink not in js, sink                               # text only


def test_the_bot_opens_the_page_from_its_menu(monkeypatch):
    from relation_os import telegram_bot as tb
    assert TelegramConfig().menu_button() is None
    with pytest.raises(ConfigError, match="https"):
        TelegramConfig(webapp_url="http://host/app/").menu_button()
    calls = []

    def http(method, url, payload=None, headers=None):
        calls.append((url.rsplit("/", 1)[-1].split("?")[0], payload))
        if "getUpdates" in url:
            raise KeyboardInterrupt            # stop the poll loop
        return {"ok": True}
    monkeypatch.setattr(tb, "_http", http)
    bot = tb.Bot(Config(server=ServerConfig(), telegram=TelegramConfig(
        bot_token="1:x", webapp_url="https://crm.example/app/")))
    with pytest.raises(KeyboardInterrupt):
        bot.run()
    assert calls[0] == ("setChatMenuButton", {"menu_button": {
        "type": "web_app", "text": "Open",
        "web_app": {"url": "https://crm.example/app/"}}})


def test_a_call_logged_today_is_not_announced_as_coming_up(tmp_path):
    """Seen on the Mini App's Today screen: the call logged that morning came
    back as "Arjun — coming up · called" (a touch is dated the day it
    happened, so the dated digest took it for an event). The bot pushed it
    the same way."""
    c = _screen(tmp_path)
    c.post("/v1/notes", json={"text": f"person: Arjun; evt: review @{_day(1)}"},
           headers=_bot_h())
    pid = c.get("/v1/facts?person=Arjun", headers=_tma()).json()["entity_id"]
    c.post(f"/v1/entities/{pid}/touch", json={"channel": "call"}, headers=_tma())
    due = c.get("/v1/due-briefings", headers=_tma()).json()["due"]
    assert [(d["reason"], [f["text"] for f in d["briefing"]]) for d in due] == [
        ("date", ["review"])]


# ============ persona: the family caregiver and the code-switcher =============
# Live Gemini findings (evals/live_eval.py): what real users type when they
# talk about their own family, and when they mix languages.

def test_a_caregiver_writing_dad_files_him_as_their_father(monkeypatch):
    """"Dad has a cardiology appointment on 12 Jan" — the model named the
    person "Dad" and related him to nobody. A bare role word is the
    note-taker's own: the edge into SELF is written, so the next "Dad" is
    the same man and the graph walks from me to him."""
    monkeypatch.setattr("relation_os.engine.now", lambda: _ts(2026, 12, 16))

    def sloppy():
        return Extraction(
            entities=[EntityOut("Dad", "person"), EntityOut("Dr. Menon", "person")],
            facts=[FactOut("Dad", "cardiology appointment with Dr. Menon", "hea",
                           event_date="2027-01-12", event_time="10:30")],
            edges=[EdgeOut("Dad", "client_of", "Dr. Menon")])
    e = make_engine("7", extractor=_Fixed(sloppy))
    e.tz_name = "UTC"
    e.defer_or_ingest("Dad has a cardiology appointment with Dr. Menon on "
                      "12 Jan at 10:30am")
    dad = e.con.execute("SELECT id FROM entity WHERE tenant_id=? AND "
                        "canonical_name='Dad'", (e.tenant_id,)).fetchone()[0]
    assert e.paths(e.self_id, dad)[0] == [("parent", False, dad)]
    assert e.con.execute(
        "SELECT relation FROM edge WHERE tenant_id=? AND entity_a=? AND "
        "entity_b=? AND status='active'", (e.tenant_id, dad, e.self_id)
    ).fetchone()[0] == "parent"


def test_a_hinglish_month_keeps_its_date(monkeypatch):
    """"Kal Rohit se mila, uski shaadi March mein hai": Gemini dated the
    wedding 2027-03-15 — right — and the boundary threw it away, because only
    an English preposition before a month counted as naming it."""
    monkeypatch.setattr("relation_os.engine.now", lambda: _ts(2026, 12, 16))

    def model():
        return Extraction(
            entities=[EntityOut("Rohit", "person")],
            facts=[FactOut("Rohit", "wedding is in March", "fam",
                           event_date="2027-03-15")])
    e = make_engine("7", extractor=_Fixed(model))
    e.tz_name = "UTC"
    e.defer_or_ingest("Kal Rohit se mila, uski shaadi March mein hai")
    assert e.con.execute("SELECT event_date FROM fact WHERE tenant_id=?",
                         (e.tenant_id,)).fetchone()[0] == "2027-03-15"


# ============ persona: the free-tier user on a busy model ======================
# Live finding (evals/live_eval.py on Gemini's free tier): a 503 "high demand"
# or 429 quota answer escaped the server as a 500 — which no client retries.

class _Busy:
    """An extractor double whose provider fails `times` times, then answers."""

    def __init__(self, err, times=1):
        self.err, self.times = err, times

    def extract(self, transcript, note_ts, tz=None):
        if self.times:
            self.times -= 1
            raise self.err
        from relation_os.extract import RuleExtractor
        return RuleExtractor().extract(transcript, note_ts)


def _busy_client(tmp_path, monkeypatch, extractor):
    from relation_os import config as cfg_mod
    monkeypatch.setattr(cfg_mod, "build_extractor", lambda c: extractor)
    return _client(tmp_path)


def test_a_busy_model_is_a_retryable_503_that_wrote_nothing(tmp_path, monkeypatch):
    from relation_os.llm import ProviderHTTPError
    busy = ProviderHTTPError("https://x", 503, "high demand", retry_after=37.2)
    c = _busy_client(tmp_path, monkeypatch, _Busy(busy))
    h = {"X-User-Id": "telegram:7", "Idempotency-Key": "k1"}
    r = c.post("/v1/notes", json={"text": "person: Arjun; int: chess"}, headers=h)
    assert r.status_code == 503 and r.headers["Retry-After"] == "38"
    assert "busy" in r.json()["detail"]
    assert _facts(c) == []
    again = c.post("/v1/notes", json={"text": "person: Arjun; int: chess"},
                   headers=h)                           # the same key, retried
    assert again.status_code == 200 and _facts(c) == [("chess", "active")]


def test_a_refused_model_is_the_servers_502_not_a_retry(tmp_path, monkeypatch):
    from relation_os.llm import ProviderHTTPError
    c = _busy_client(tmp_path, monkeypatch, _Busy(ProviderHTTPError("https://x", 401, "bad key")))
    r = c.post("/v1/notes", json={"text": "person: Arjun; int: chess"},
               headers={"X-User-Id": "telegram:7"})
    assert r.status_code == 502 and "Retry-After" not in r.headers
    assert _facts(c) == []


def test_the_bot_says_busy_not_broken():
    from relation_os.telegram_bot import friendly_error
    assert friendly_error(503, "the language model is busy right now — try "
                          "again in a minute").startswith("⏳")
    assert "settings" in friendly_error(502, "refused")


# ------------------------------------------------- the self-reflector (/me)
# A user who talks about themselves as much as about others, then asks the
# bot what it knows about them:
#   * "me" used to be scored like a stranger's name on every read path — /me
#     had nothing to open, and "/facts me" answered "unknown person";
#   * the card for SELF must not offer touch chips (you cannot call yourself).

def test_the_self_reflector_sees_themselves_in_one_glance(tmp_path, monkeypatch):
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    empty = bot.route(90, _msg(1, "/me"))
    assert "nothing about you yet" in empty and "no conversations logged" in empty
    bot.route(90, _msg(2, "person: me; wrk: nurse at Aster; int: crosswords"))
    bot.route(90, _msg(3, "person: Dad; hea: knee surgery"))   # B14: your Dad
    bot.route(90, _msg(4, f"person: Dad; call: @{_day(-1)}"))
    bot.route(90, _msg(5, f"person: Meera; met: lunch @{_day(-2)}"))
    me = bot.route(90, _msg(6, "/me"))
    assert me.startswith("👤 You")
    assert "• work: nurse at Aster" in me and "• interests: crosswords" in me
    assert "your parent Dad" in me
    assert "last 90 days: 2 people · 1 call, 1 met" in me
    assert bot.route(90, _msg(7, "/facts me")) == me      # one read, one renderer
    from relation_os import telegram_bot as tb
    reply = tb.Bot.route(bot, 90, _msg(8, "/me"))
    assert not getattr(reply, "buttons", None)          # no touch chips on you
    assert "/me" in tb._HELP_TEXT


def test_the_page_has_a_you_tab_over_your_own_card(tmp_path):
    """Every tab names a view the script defines, and You reads the same
    /facts?person=me card the bot's /me does — no page-only route."""
    import re as _re
    c = _screen(tmp_path)
    tabs = _re.findall(r'data-view="(\w+)"', c.get("/app/").text)
    js = c.get("/app/app.js").text
    views = _re.search(r"const VIEWS = \{([^}]*)\}", js).group(1)
    assert "you" in tabs
    for tab in tabs:
        assert _re.search(rf"\b{tab}\b", views), tab
    assert '"/facts?person=me' in js


def test_an_employer_spelled_two_ways_is_one_org_not_a_person_and_an_org():
    """Live bot listing: "1 voicestack — 0 facts" (a person!) beside "3
    Voicestack [org]". The model named the employer only on the edge, ingest
    made it a person, and the org declared next time could never match it;
    the same happened inside ONE note when the edge spelled it lower-case."""
    e = make_engine()
    e.extractor = _Fixed(lambda: Extraction(
        edges=[EdgeOut("user", "works_at", "voicestack")]))
    e.ingest("i work at voicestack")
    e.extractor = _Fixed(lambda: Extraction(
        entities=[EntityOut("Disha", "person"), EntityOut("Voicestack", "org")],
        facts=[FactOut("Disha", "engineer", "wrk")],
        edges=[EdgeOut("Disha", "works_at", "voicestack")]))
    e.ingest("Disha is an engineer at Voicestack")
    rows = e.con.execute("SELECT canonical_name, kind FROM entity WHERE "
                         "tenant_id=? AND kind!='self' ORDER BY id",
                         (e.tenant_id,)).fetchall()
    assert [tuple(r) for r in rows] == [("voicestack", "org"),
                                        ("Disha", "person")]
    org = e.resolve_lookup("Voicestack", kind="org")[1]
    assert len(e.edges_within([org], depth=1)) == 2     # you AND Disha work there


def test_an_address_said_at_two_grains_is_one_place_chain_not_a_move():
    """Live: "Voicestack is situated in technopark phase 3 (trivandrum)" kept
    the location as fact text only — "who do I know in Technopark?" had no
    node to start from. Replayed: the model's answer under the place rule
    (a synonym relation, places undeclared), then the same office named at a
    coarser grain, then a real move."""
    e = make_engine()
    e.extractor = _Fixed(lambda: Extraction(
        entities=[EntityOut("Voicestack", "org")],
        edges=[EdgeOut("Voicestack", "situated_in", "Technopark Phase 3"),
               EdgeOut("Technopark Phase 3", "located_in", "Trivandrum")]))
    e.ingest("Voicestack is situated in technopark phase 3 (trivandrum).")
    kinds = dict(e.con.execute("SELECT canonical_name, kind FROM entity WHERE "
                               "tenant_id=? AND kind!='self'", (e.tenant_id,)))
    assert kinds == {"Voicestack": "org", "Technopark Phase 3": "place",
                     "Trivandrum": "place"}

    def located():
        return sorted(tuple(r) for r in e.con.execute(
            "SELECT a.canonical_name, b.canonical_name FROM edge x "
            "JOIN entity a ON a.id=x.entity_a JOIN entity b ON b.id=x.entity_b "
            "WHERE x.tenant_id=? AND x.relation='located_in' AND x.status='active'",
            (e.tenant_id,)))
    e.extractor = _Fixed(lambda: Extraction(
        entities=[EntityOut("Voicestack", "org"), EntityOut("Trivandrum", "place")],
        edges=[EdgeOut("Voicestack", "located_in", "Trivandrum")]))
    e.ingest("Voicestack is in Trivandrum")
    assert ("Voicestack", "Technopark Phase 3") in located()   # not retracted
    e.extractor = _Fixed(lambda: Extraction(
        entities=[EntityOut("Voicestack", "org"), EntityOut("Kochi", "place")],
        edges=[EdgeOut("Voicestack", "located_in", "Kochi")]))
    e.ingest("Voicestack moved to Kochi")
    assert located() == [("Technopark Phase 3", "Trivandrum"),
                         ("Voicestack", "Kochi")]


# ============ the command explorer: bare, malformed and unknown commands =======

def test_a_bare_or_malformed_command_answers_its_usage_never_small_talk(
        tmp_path, monkeypatch):
    """Live screenshot: "/brief", "/answer" and "/merge" with no arguments each
    fell through to the intent classifier, which called them small talk —
    "👋 tell me about someone" — and "/brief me" said "I don't know anyone
    called me yet". A command is answered by its own usage (the /help line),
    an unknown one is named, and none of them ever reaches /message."""
    from relation_os import telegram_bot as tb
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    bot.route(70, _msg(1, "person: me; wrk: works at Voicestack"))
    bot.route(70, _msg(2, "person: Disha; fam: married on 2024-08-03"))
    sent = []
    http = tb._http
    monkeypatch.setattr(tb, "_http", lambda m, url, *a, **k: (
        sent.append(url), http(m, url, *a, **k))[1])
    for n, (said, want) in enumerate([
            ("/brief", "usage: /brief <person>"),
            ("/answer", "usage: /answer <question>"),
            ("/merge", "usage: /merge <dup_id> <target_id>"),
            ("/merge 3", "usage: /merge <dup_id> <target_id>"),   # half the args
            ("/done abc", "usage: /done <fact_id>"),               # not an id
            ("/photo", "usage: /photo <person>"),
            ("/bogus", "I don't know /bogus"),
            ("/brief me", "works at Voicestack"),                  # you, not "me"
            ("/BRIEF@RelationOsBot Disha", "married on 2024-08-03"),
    ], start=3):
        assert want in bot.route(70, _msg(n, said)), said
    assert not [u for u in sent if u.endswith("/message")]


def test_a_namesake_brief_asks_which_one(tmp_path, monkeypatch):
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    bot.route(70, _msg(1, "person: Arjun; wrk: photographer"))
    bot.route(70, _msg(2, "person: another Arjun; wrk: trainer"))
    h = {"X-User-Id": "telegram:7"}
    ref = c.get("/v1/references", headers=h).json()["references"][0]
    c.post(f"/v1/references/{ref['id']}/select", json={"candidate_id": None},
           headers=h)                          # "someone else": a second Arjun
    assert "Which Arjun" in bot.route(70, _msg(4, "/brief Arjun"))
    assert c.get("/v1/brief/nobody", headers=h).status_code == 404


# ============ the small talker: greetings that teach ===========================

def test_a_greeting_teaches_the_next_thing_worth_knowing(tmp_path, monkeypatch):
    """Live: every "hi" got the same canned "👋 tell me about someone". Small
    talk now answers with ONE tip picked from what this user has not used yet
    (no model under `provider: rule`: the tip is the reply), naming someone
    they actually know — and still saves nothing."""
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    first = bot.route(70, _msg(1, "hi"))
    assert "Arjun is my college friend" in first          # a new user: add someone
    bot.route(70, _msg(2, "person: Meera; int: kites"))
    later = bot.route(70, _msg(3, "thanks!"))
    assert "Meera" in later and "tell me about someone" not in later
    notes = c.get("/v1/export", headers={"X-User-Id": "telegram:7"}).json()["notes"]
    assert len(notes) == 1                                 # greetings stored nothing


# ============ the second-brain keeper: things and their connections ===========
# A user who tells the bot about their car, their passport, the books friends
# recommend and the ideas they have — not only about people. Before migration
# 11 a thing had no node: "car service due Saturday" was text under "you", so
# nothing could link to the car, "/facts car" found nobody, and "Arjun
# recommended Deep Work" had nowhere to point.

def _thing_note(e, ext, text="note"):
    e.extractor = _Fixed(lambda: ext)
    return e.ingest(text)


def _kinds(e):
    return {r["canonical_name"]: r["kind"] for r in e.con.execute(
        "SELECT canonical_name, kind FROM entity WHERE tenant_id=? "
        "AND kind!='self'", (e.tenant_id,))}


def _edges_named(e):
    return sorted((r["a"], r["relation"], r["b"]) for r in e.con.execute(
        "SELECT pa.canonical_name a, ed.relation, pb.canonical_name b "
        "FROM edge ed JOIN entity pa ON pa.id=ed.entity_a "
        "JOIN entity pb ON pb.id=ed.entity_b "
        "WHERE ed.tenant_id=? AND ed.status='active'", (e.tenant_id,)))


def test_an_older_file_upgrades_to_hold_things_and_keeps_every_row(tmp_path,
                                                                   monkeypatch):
    """Migration 11 rebuilds the entity table (SQLite cannot alter a CHECK):
    a v10 file keeps every entity id, alias, fact, edge and rhythm, and then
    accepts a thing — the same shape a fresh file has."""
    from relation_os import db
    from relation_os.extract import RuleExtractor
    from tests.conftest import V1Engine
    from tests.test_migrations import _shape
    path = str(tmp_path / "v10.db")
    con, tids = v1_database(path, users=("7",))
    V1Engine(con, RuleExtractor(), tids["7"]).ingest(
        "person: Arjun; alias: AJ; wrk: photographer; edge: Arjun friend user")
    con.close()
    v10 = tuple(m for m in db.MIGRATIONS if m.version <= 10)
    monkeypatch.setattr(db, "MIGRATIONS", v10)
    monkeypatch.setattr(db, "SCHEMA_VERSION", 10)
    db.upgrade_file(path)
    con = db.connect(path)
    con.execute("UPDATE entity SET touch_every_days=30, touch_every_since="
                "'2026-01-01' WHERE canonical_name='Arjun'")
    con.commit()
    v10_row = ("SELECT id, tenant_id, canonical_name, kind, importance, created_at, "
               "touch_every_days, touch_every_since FROM entity ORDER BY id")
    before = [tuple(r) for r in con.execute(v10_row)]
    rows = {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            for t in ("alias", "fact", "edge")}
    con.close()
    monkeypatch.undo()
    db.upgrade_file(path)
    con = db.connect(path)
    assert [tuple(r) for r in con.execute(v10_row)] == before
    assert {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            for t in rows} == rows
    assert list(con.execute("PRAGMA foreign_key_check")) == []
    assert _shape(con) == _shape(db.connect(":memory:"))
    e = Engine(con, RuleExtractor(), tids["7"])
    e.ingest("thing: car; evt: service due")
    assert _kinds(e)["car"] == "thing"
    assert e.cadence_of(_pid(e, "Arjun")) == 30


def test_a_thing_is_a_node_its_facts_and_owner_hang_off():
    e = make_engine("7")
    e.ingest("thing: car; evt: service at the Maruti showroom @2026-12-26; "
             "edge: user owns car")
    e.ingest("thing: car; pre: needs new tyres")          # the same car, no ask
    assert _kinds(e) == {"car": "thing"}
    car = _pid(e, "car")
    assert {f["text"] for f in e.active_facts(car)} == {
        "service at the Maruti showroom", "needs new tyres"}
    assert ("me", "owns", "car") in _edges_named(e)
    assert e.describe_entity(car)["hint"] == "yours"       # never "your owns"


def test_kinds_never_cross_match_and_a_name_lookup_finds_either():
    """A thing named like a person stays two nodes; a lookup by name alone
    asks between them — two exact holders in two kinds have no safe winner —
    and one holder of any kind binds."""
    e = make_engine("7")
    e.ingest("person: Rust; wrk: plumber")
    e.ingest("thing: Rust; int: want to learn it this year")
    assert sorted(r[0] for r in e.con.execute(
        "SELECT kind FROM entity WHERE canonical_name='Rust'")) == ["person", "thing"]
    decision, _, ids = e.resolve_lookup("rust", None)
    assert decision == e.ASK and len(ids) == 2
    e.ingest("thing: Deep Work; int: on focus")
    assert e.resolve_lookup("deep work", None)[:2] == (e.BIND, _pid(e, "Deep Work"))
    assert e.resolve_lookup("deep work")[0] == e.NEW      # kind=person: nobody


def test_an_undeclared_owned_or_made_thing_is_not_a_person():
    """B16: the far end of owns/created never is a person — a model that
    names the laptop only on the edge must not mint a person "laptop"; a
    declared kind still wins ("Arjun owns a bakery" declared an org), and
    "has" stays out of owns (kinship: "Arjun has a daughter")."""
    from relation_os.extract import normalize_relation
    e = make_engine("7")
    _thing_note(e, Extraction(
        entities=[EntityOut("Arjun", "person"), EntityOut("Crumbs", "org")],
        edges=[EdgeOut("user", "owns", "laptop"), EdgeOut("Arjun", "owner", "Crumbs"),
               EdgeOut("James Clear", "author", "Atomic Habits")]))
    kinds = _kinds(e)
    assert (kinds["laptop"], kinds["Crumbs"], kinds["Atomic Habits"]) == (
        "thing", "org", "thing")
    assert ("James Clear", "created", "Atomic Habits") in _edges_named(e)
    assert normalize_relation("has") == "has"


def test_a_recommendation_connects_a_friend_to_a_book(tmp_path, monkeypatch):
    """"Arjun recommended Deep Work": the book is a node, the edge points from
    the friend, and the book's own graph shows who it came from."""
    c = _client(tmp_path)
    h = {"X-User-Id": "telegram:7"}
    _thing_note(c.app.state.make_engine("telegram:7"), Extraction(
        entities=[EntityOut("Arjun", "person"), EntityOut("Deep Work", "thing")],
        facts=[FactOut("Deep Work", "book on focus", "int")],
        edges=[EdgeOut("Arjun", "suggested", "Deep Work")]),
        "Arjun recommended Deep Work")
    g = c.get("/v1/graph", params={"person": "deep work"}, headers=h).json()
    assert {n["name"] for n in g["nodes"]} == {"Deep Work", "Arjun"}
    assert [(x["relation"]) for x in g["edges"]] == ["recommended"]
    book = c.get("/v1/facts", params={"person": "deep work"}, headers=h).json()
    assert book["kind"] == "thing" and book["touchable"] is False
    assert [f["text"] for f in book["facts"]] == ["book on focus"]


def test_a_things_card_offers_no_touch_and_a_touch_on_it_is_refused(tmp_path,
                                                                     monkeypatch):
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    bot.route(70, _msg(1, "thing: passport; evt: expires @2027-03-15"))
    from relation_os import telegram_bot as tb
    raw = tb.Bot.route(bot, 70, _msg(2, "/facts passport"))
    assert "expires" in _text(raw) and not getattr(raw, "buttons", None)
    assert "conversation" not in _text(raw)
    h = {"X-User-Id": "telegram:7"}
    pid = c.get("/v1/facts", params={"person": "passport"}, headers=h
                ).json()["entity_id"]
    r = c.post(f"/v1/entities/{pid}/touch", json={"channel": "call"}, headers=h)
    assert r.status_code == 404 and "not someone you talk to" in r.json()["detail"]
    assert "[thing]" in bot.route(70, _msg(3, "/entities"))


def test_a_timed_errand_on_a_thing_is_no_meeting_push():
    """The pre-meeting push is about meeting someone: "car service at 10:00"
    is the note-taker's own errand, like their own appointment."""
    e = _utc_engine()
    e.ingest("thing: car; evt: service @2026-04-16 10:00")
    e.ingest("person: Arjun; evt: coffee @2026-04-16 10:00")
    got = _claim(e, _ts(2026, 4, 16, 9, 45))
    assert [d["entity"] for d in got if d["reason"] == "meeting"] == ["Arjun"]


def test_namesake_things_are_asked_about_with_whose_each_is():
    """Two things called "car" (mine, Arjun's) are a namesake question like
    two Arjuns, and each chip says whose it is."""
    e = make_engine("7")
    e.ingest("thing: car; edge: user owns car")
    e.ingest("person: Arjun")
    asked = e.defer_or_ingest("thing: another car; edge: Arjun owns car")
    ref = asked["pending_reference"]                # "another" never binds silently
    assert ref.kind == "thing" and [e.describe_entity(i)["hint"]
                                    for i in ref.candidate_ids] == ["yours"]
    e.select_reference(ref.id, None)                # "someone else": Arjun's car
    cars = [r[0] for r in e.con.execute(
        "SELECT id FROM entity WHERE canonical_name='car' ORDER BY id")]
    assert len(cars) == 2
    hints = {e.describe_entity(i)["hint"] for i in cars}
    assert hints == {"yours", "Arjun owns"}


def test_a_restore_keeps_things_and_the_prompt_teaches_them():
    from relation_os.llm_extract import PROMPT
    e = make_engine("7")
    e.ingest("thing: car; edge: user owns car; evt: service due")
    dump = e.export()
    e2 = make_engine("8")
    e2.import_graph(e2.prepare_import(dump))
    assert _kinds(e2) == {"car": "thing"}
    assert ("me", "owns", "car") in _edges_named(e2)
    assert "kind: person | org | place | event | group | thing." in PROMPT
    assert '("Arjun\'s car")' in PROMPT


def test_a_chip_reads_each_edge_from_the_right_side():
    """"you parent Nisha" makes Nisha your child, and from an org's side its
    hint names who works there — never "your parent" / "works at Doshak"."""
    e = make_engine("7")
    e.ingest("person: Nisha; edge: user parent Nisha")
    e.ingest("org: Zohi; person: Doshak; edge: Doshak works_at Zohi")
    assert e.describe_entity(_pid(e, "Nisha"))["hint"] == "your child"
    assert e.describe_entity(_pid(e, "Zohi"))["hint"] == "Doshak works there"


# ============ the list maker: "all my…", "how many…", "every thing I…" =========
# A user who asks for SETS: every open to-do, all their health notes, every
# book a friend recommended, how many of something. Retrieval returns the
# eight facts most LIKE a question, so "what's still open?" saw eight of
# twenty-five loops and the model, never told there were more, answered as if
# that was all. The intent classifier now reads the set (`ListSelector`, the
# WHAT axis), `Engine.facts_listed` / `list_entities(kind=)` read it by index,
# and the context block says how many there are.

class _ListModel:
    """Both model calls of a /message question: the classifier answers the
    canned intent JSON for each message (keyed by its text), synthesis
    records its prompt."""

    def __init__(self, intents):
        self.intents, self.prompts = intents, []

    def complete(self, prompt, max_tokens=1000, temperature=0.2, json_mode=False):
        if prompt.startswith("Classify what the user wants"):
            text = prompt.split('Message: "', 1)[1].split('"\n', 1)[0]
            return self.intents[text]
        self.prompts.append(prompt)
        return "here you go"


def _lister(tmp_path, monkeypatch, intents):
    import relation_os.config as cfg_mod
    import relation_os.llm as llm_mod
    from relation_os.config import LLMConfig
    from relation_os.extract import RuleExtractor
    model = _ListModel(intents)
    monkeypatch.setattr(llm_mod.LLMClient, "complete",
                        lambda self, *a, **k: model.complete(*a, **k))
    monkeypatch.setattr(cfg_mod, "build_extractor", lambda c: RuleExtractor())
    c = TestClient(create_app(Config(
        db_path=str(tmp_path / "t.db"), server=ServerConfig(),
        llm=LLMConfig(provider="groq", groq_api_key="x"))),
        raise_server_exceptions=False)
    return c, model


_H7 = {"X-User-Id": "telegram:7"}


def _ask(c, model, text):
    r = c.post("/v1/message", json={"text": text}, headers=_H7)
    assert r.status_code == 200, r.text
    return r.json(), model.prompts[-1]


def test_a_list_question_sees_the_whole_set_and_how_many_there_are(tmp_path,
                                                                    monkeypatch):
    c, model = _lister(tmp_path, monkeypatch, {
        "what's still on my plate?":
            '{"kind":"question","person":null,"list":{"open":true}}'})
    for i in range(25):
        c.post("/v1/notes", json={"text": f"person: Arjun; loop: errand number {i}"},
               headers=_H7)
    c.post("/v1/notes", json={"text": "person: Arjun; hea: knee surgery; met:"},
           headers=_H7)
    body, prompt = _ask(c, model, "what's still on my plate?")
    assert body["scope"]["listing"] == {"category": None, "kind": None,
                                        "open": True}
    assert "# listing — open loops: 20 of 25 shown, newest first (5 more not shown)" \
        in prompt
    listed = prompt.split("# listing", 1)[1].split("\n#", 1)[0]
    assert all(f"errand number {i}" in listed for i in range(5, 25))
    assert "knee surgery" not in listed and " met" not in listed  # not a loop, a touch


def test_how_many_is_counted_for_the_model_and_a_short_set_says_all(tmp_path,
                                                                   monkeypatch):
    c, model = _lister(tmp_path, monkeypatch, {
        "how many health things did I tell you?":
            '{"kind":"question","person":null,"list":{"category":"hea"}}',
        "anything about my hobbies?":
            '{"kind":"question","person":null,"list":{"category":"int"}}'})
    c.post("/v1/notes", json={"text": "person: user; hea: migraine; hea: low iron"},
           headers=_H7)
    c.post("/v1/notes", json={"text": "person: Meera; hea: asthma; wrk: architect"},
           headers=_H7)
    _, prompt = _ask(c, model, "how many health things did I tell you?")
    assert "# listing — hea: all 3:" in prompt                 # "my" ≠ only mine
    assert "asthma" in prompt.split("# listing", 1)[1]
    _, prompt = _ask(c, model, "anything about my hobbies?")
    assert "# listing — int: none recorded" in prompt          # never "you told me nothing"


def test_every_thing_i_told_you_about_lists_things_with_whose_each_is(tmp_path,
                                                                      monkeypatch):
    c, model = _lister(tmp_path, monkeypatch, {
        "what things have I told you about?":
            '{"kind":"question","person":null,"list":{"kind":"thing"}}'})
    for note in ("thing: car; edge: user owns car; evt: service due",
                 "person: Arjun; thing: Deep Work; edge: Arjun recommended Deep Work",
                 "thing: passport; pre: in the blue folder"):
        c.post("/v1/notes", json={"text": note}, headers=_H7)
    _, prompt = _ask(c, model, "what things have I told you about?")
    listed = prompt.split("# listing — thing: all 3:", 1)[1].split("\n#", 1)[0]
    assert "car | k:thing | yours" in listed
    assert "Deep Work | k:thing | Arjun recommended" in listed
    assert "passport | k:thing | in the blue folder" in listed
    assert "Arjun | k:person" not in listed                    # people are not things
    page = c.get("/v1/entities", params={"kind": "thing"}, headers=_H7).json()
    assert page["total"] == 3 and {r["kind"] for r in page["entities"]} == {"thing"}
    assert c.get("/v1/entities", params={"kind": "book"},
                 headers=_H7).status_code == 422


def test_a_list_about_a_named_person_is_theirs_only(tmp_path, monkeypatch):
    c, model = _lister(tmp_path, monkeypatch, {
        "what do I still owe Arjun?":
            '{"kind":"question","person":null,"list":{"open":true}}'})
    c.post("/v1/notes", json={"text": "person: Arjun; loop: return his drill"},
           headers=_H7)
    c.post("/v1/notes", json={"text": "person: Meera; loop: send her the photos"},
           headers=_H7)
    _, prompt = _ask(c, model, "what do I still owe Arjun?")
    listed = prompt.split("# listing — open loops: all 1:", 1)[1].split("\n#", 1)[0]
    assert "return his drill" in listed and "photos" not in listed


def test_a_model_that_garbles_the_selector_still_gets_an_answer(tmp_path,
                                                                monkeypatch):
    """A selector outside the vocabularies is dropped, never guessed at (a
    wrong set reads as "you told me nothing") and never fails the question."""
    c, model = _lister(tmp_path, monkeypatch, {
        "all my health stuff":
            '{"kind":"question","person":null,"list":{"category":"health"}}',
        "every book":
            '{"kind":"question","person":null,"list":"books"}',
        "remember: Arjun loves kites":
            '{"kind":"note","person":null,"list":{"open":true}}'})
    c.post("/v1/notes", json={"text": "person: user; hea: migraine"}, headers=_H7)
    body, prompt = _ask(c, model, "all my health stuff")
    assert body["answer"] == "here you go" and body["scope"]["listing"] is None
    assert "# listing" not in prompt
    body, _ = _ask(c, model, "every book")
    assert body["scope"]["listing"] is None
    r = c.post("/v1/message", json={"text": "remember: Arjun loves kites"},
               headers=_H7).json()
    assert r["intent"] == "note"                              # a note lists nothing


def test_a_follow_up_keeps_the_set_it_was_about(tmp_path, monkeypatch):
    c, model = _lister(tmp_path, monkeypatch, {
        "what's on my to-do list?":
            '{"kind":"question","person":null,"list":{"open":true}}',
        "which one is oldest?": '{"kind":"question","person":null,"list":null}'})
    c.post("/v1/notes", json={"text": "person: Arjun; loop: return his drill"},
           headers=_H7)
    _ask(c, model, "what's on my to-do list?")
    body, prompt = _ask(c, model, "which one is oldest?")
    assert body["scope"]["inherited"] is True
    assert body["scope"]["listing"]["open"] is True
    assert "# listing — open loops: all 1:" in prompt


def test_the_offline_grammar_reads_a_list_from_the_vocabularies():
    from relation_os.extract import ListSelector
    from relation_os.intent import RuleIntentClassifier
    r = RuleIntentClassifier()
    assert r.classify("list open hea").listing == ListSelector("hea", None, True)
    assert r.classify("list things").listing == ListSelector(kind="thing")
    assert r.classify("list my stuff").listing is None        # not a phrasebook
    assert r.classify("who is Arjun").listing is None


def test_list_reads_are_index_searches_and_two_people_do_not_cost_the_graph():
    """Each selector seeks its own partial index; a per-person listing — and
    every reader of facts held by TWO OR MORE people — seeks those people's
    facts. With 2+ ids, `facts_held` used to walk `fact_tenant` (every active
    fact of the tenant) for any question naming two people."""
    from relation_os.extract import ListSelector as L
    e = make_engine("7")
    plans: list[str] = []

    def trace(sql):
        if sql.lstrip().startswith("SELECT"):
            plans.append(" | ".join(r[3] for r in e.con.execute(
                "EXPLAIN QUERY PLAN " + sql)))
    e.con.set_trace_callback(trace)
    for sel, ids in ((L("hea"), None), (L(open_loops=True), None),
                     (L("hea", "thing"), None), (L("hea"), [1, 2, 3]),
                     (L(open_loops=True), [1, 2])):
        plans.clear()
        e.facts_listed(sel, ids)
        joined = " ".join(plans)
        assert "SCAN" not in joined, (sel, joined)
        assert "fact_tenant (" not in joined.replace(
            "fact_tenant (tenant_id=? AND status=? AND rowid=?)", ""), (sel, joined)
        assert ("fact_tenant_entity" if ids else
                "fact_category" if sel.category else "fact_open") in joined
    plans.clear()
    e.list_entities(kind="thing")
    assert all("entity_kind (tenant_id=? AND kind=?)" in p for p in plans), plans
    e.con.set_trace_callback(None)


def test_an_older_file_gains_the_list_indexes_and_keeps_every_row(tmp_path,
                                                                 monkeypatch):
    from relation_os import db
    from relation_os.extract import RuleExtractor
    from tests.conftest import V1Engine
    from tests.test_migrations import _shape
    path = str(tmp_path / "v11.db")
    con, tids = v1_database(path, users=("7",))
    V1Engine(con, RuleExtractor(), tids["7"]).ingest(
        "person: Arjun; loop: return his drill; hea: knee surgery")
    con.close()
    monkeypatch.setattr(db, "MIGRATIONS",
                        tuple(m for m in db.MIGRATIONS if m.version <= 11))
    monkeypatch.setattr(db, "SCHEMA_VERSION", 11)
    db.upgrade_file(path)
    con = db.connect(path)
    before = [tuple(r) for r in con.execute("SELECT * FROM fact ORDER BY id")]
    con.close()
    monkeypatch.undo()
    db.upgrade_file(path)
    con = db.connect(path)
    assert [tuple(r) for r in con.execute("SELECT * FROM fact ORDER BY id")] == before
    assert _shape(con) == _shape(db.connect(":memory:"))
    e = Engine(con, RuleExtractor(), tids["7"])
    rows, total = e.facts_listed(__import__(
        "relation_os.extract", fromlist=["ListSelector"]).ListSelector(open_loops=True))
    assert total == 1 and rows[0]["text"] == "return his drill"


# ============ the teacher: every answer about who-is-who is kept ===============
# er_log held every candidate a name was scored against — never whether it was
# the one meant, so the "training set" of invariant 7 had no labels and the ER
# constants could only ever be hand-tuned. A user tells us three ways: tapping
# "which Arjun?", merging two entities, splitting a note off the wrong one.
# Each answer now labels the pass it settles (er_log.note_id/outcome, v13).

def _er_rows(e, note_id=None):
    sql = ("SELECT lower(mention) m, candidate_entity c, decision, note_id, "
           "outcome FROM er_log WHERE tenant_id=?")
    args: tuple = (e.tenant_id,)
    if note_id is not None:
        sql += " AND note_id=?"
        args += (note_id,)
    return [dict(r) for r in e.con.execute(sql + " ORDER BY id", args)]


def _two_arjuns(e):
    """Two people called Arjun, made the way a user makes them: "met another
    Arjun" asks, and "someone else" creates the namesake."""
    e.ingest("person: Arjun; wrk: photographer")
    res = e.defer_or_ingest("person: another Arjun; wrk: surgeon")
    e.select_reference(res["pending_reference"].id, None)
    return [r[0] for r in e.con.execute(
        "SELECT id FROM entity WHERE tenant_id=? AND canonical_name='Arjun' "
        "ORDER BY id", (e.tenant_id,))]


def test_picking_which_arjun_labels_the_question_that_was_asked():
    e = make_engine("7")
    photographer, surgeon = _two_arjuns(e)[:2]
    res = e.defer_or_ingest("person: Arjun; int: kites")
    ref, note = res["pending_reference"], res["note_id"]
    asked = _er_rows(e, note)
    assert {r["c"] for r in asked} >= {photographer, surgeon}    # the pass is the note's
    assert all(r["outcome"] is None for r in asked)              # nobody answered yet
    e.select_reference(ref.id, surgeon)
    by = {r["c"]: r["outcome"] for r in _er_rows(e, note) if r["m"] == "arjun"}
    assert by[surgeon] == "same" and by[photographer] == "different"


def test_someone_else_says_no_candidate_was_meant():
    e = make_engine("7")
    _two_arjuns(e)
    res = e.defer_or_ingest("person: Arjun; int: kites")
    e.select_reference(res["pending_reference"].id, None)
    rows = [r for r in _er_rows(e, res["note_id"]) if r["m"] == "arjun"]
    assert rows and {r["outcome"] for r in rows} == {"different"}


def test_a_merge_says_the_name_was_the_target_after_all():
    e = make_engine("7")
    e.ingest("person: Arjun Rao; wrk: photographer at Zoho")
    target = _pid(e, "Arjun Rao")
    [pc] = e.ingest("person: Arjun; int: kites", auto_confirm=False)  # CLI: write now
    note = _er_rows(e)[-1]["note_id"]
    assert note is not None
    e.merge_entity(pc.dup_id, target)
    [row] = [r for r in _er_rows(e, note) if r["c"] == target]
    assert row["outcome"] == "same"


def test_a_split_says_the_silent_bind_was_wrong_and_names_the_right_one():
    e = make_engine("7")
    e.ingest("person: Sahal; wrk: photographer")
    e.ingest("person: Shahal; wrk: trainer")
    sahal, shahal = _pid(e, "Sahal"), _pid(e, "Shahal")
    e.ingest("person: Sahal; hea: twisted ankle at the gym")      # bound silently
    fid = e.con.execute("SELECT id, source_note_id FROM fact WHERE text LIKE "
                        "'twisted%'").fetchone()
    rows = _er_rows(e, fid["source_note_id"])
    assert rows and all(r["outcome"] is None for r in rows)      # unconfirmed ≠ right
    e.split_fact(fid["id"], target_id=shahal)                    # "it was Shahal"
    by = {r["c"]: r["outcome"] for r in _er_rows(e, fid["source_note_id"])}
    assert by == {sahal: "different", shahal: "same"}


def test_a_lookup_and_an_import_are_never_labelled_and_erasure_takes_the_labels(
        tmp_path):
    c = _client(tmp_path)
    h = {"X-User-Id": "telegram:7"}
    c.post("/v1/notes", json={"text": "person: Arjun; wrk: photographer"}, headers=h)
    c.post("/v1/notes", json={"text": "person: Arjun Rao; wrk: surgeon"}, headers=h)
    r = c.post("/v1/notes", json={"text": "person: Arjun; int: kites"}, headers=h).json()
    c.get("/v1/facts", params={"person": "Arjun"}, headers=h)    # a read scores too
    if r.get("pending_references"):
        ref = r["pending_references"][0]
        c.post(f"/v1/references/{ref['id']}/select",
               json={"candidate_id": ref["candidates"][0]["id"]}, headers=h)
    e = c.app.state.make_engine("telegram:7")
    rows = _er_rows(e)
    assert all(r["outcome"] is None for r in rows if r["note_id"] is None)
    assert any(r["note_id"] is None for r in rows)               # the lookup's pass
    from relation_os.server import CLEAR_CONFIRM
    out = c.post("/v1/clear", json={"confirm": CLEAR_CONFIRM, "scope": "account"},
                 headers=h)
    assert out.status_code == 200, out.text
    assert e.con.execute("SELECT COUNT(*) FROM er_log").fetchone()[0] == 0


def test_labelling_reads_by_index_never_the_tenant():
    e = make_engine("7")
    photographer, surgeon = _two_arjuns(e)[:2]
    res = e.defer_or_ingest("person: Arjun; int: kites")
    plans: list[str] = []

    def trace(sql):
        if sql.lstrip().upper().startswith(("SELECT", "UPDATE")):
            plans.append(" | ".join(r[3] for r in e.con.execute(
                "EXPLAIN QUERY PLAN " + sql)))
    e.con.set_trace_callback(trace)
    e._record_er_outcome([res["note_id"]], [surgeon], mentions=["Arjun"])
    e._notes_about(photographer)
    e._stamp_er_log(res["note_id"], 0)
    e.con.set_trace_callback(None)
    joined = " ".join(plans)
    assert "SCAN" not in joined and "er_log_tenant" not in joined, joined
    assert "er_log_note" in joined


def test_an_older_file_gains_er_outcomes_and_keeps_its_scoring_rows(tmp_path,
                                                                    monkeypatch):
    from relation_os import db
    from relation_os.extract import RuleExtractor
    from tests.conftest import V1Engine
    from tests.test_migrations import _shape
    path = str(tmp_path / "v12.db")
    con, tids = v1_database(path, users=("7",))
    v1 = V1Engine(con, RuleExtractor(), tids["7"])
    v1.ingest("person: Arjun Rao; wrk: photographer")
    v1.ingest("person: Arjun; int: kites")
    con.close()
    monkeypatch.setattr(db, "MIGRATIONS",
                        tuple(m for m in db.MIGRATIONS if m.version <= 12))
    monkeypatch.setattr(db, "SCHEMA_VERSION", 12)
    db.upgrade_file(path)
    con = db.connect(path)
    before = [tuple(r) for r in con.execute("SELECT * FROM er_log ORDER BY id")]
    assert before
    con.close()
    monkeypatch.undo()
    db.upgrade_file(path)
    con = db.connect(path)
    after = [tuple(r) for r in con.execute(
        "SELECT * FROM er_log ORDER BY id")]
    assert [a[:len(before[0])] for a in after] == before         # rows kept
    assert {a[len(before[0]):] for a in after} == {(None, None, None)}
    assert _shape(con) == _shape(db.connect(":memory:"))
    assert list(con.execute("PRAGMA foreign_key_check")) == []


# ============ the operator: pooled calibration, numbers only ===================
# The person running a hosted deployment asks "can matching learn from what my
# users answered?" — without any one user's names leaving their graph, without
# a handful of users speaking for everyone, and without anything changing
# until a human reviews it.

def _labelled_deployment(n_tenants, rows_each, w=(1.6, 1.0, -0.4), seed=7,
                         mention="Zxqv Secretname"):
    """A deployment whose users answered `rows_each` questions each, the
    answers drawn from a known P(same) = sigmoid(w·(bits, s_ctx, 1))."""
    import math
    import random
    from relation_os import db
    rng = random.Random(seed)
    con = db.connect(":memory:")
    for t in range(n_tenants):
        tid = db.ensure_tenant(con, db.Identity("telegram", str(1000 + t)))
        for _ in range(rows_each):
            bits, ctx = rng.uniform(-4, 5), rng.uniform(0, 1)
            p = 1 / (1 + math.exp(-(w[0] * bits + w[1] * ctx + w[2])))
            con.execute(
                "INSERT INTO er_log(tenant_id, mention, candidate_entity, p, "
                "decision, bits, s_ctx, outcome, created_at) "
                "VALUES(?,?,?,?,?,?,?,?,0)",
                (tid, mention, 1, p, "confirm", bits, ctx,
                 "same" if rng.random() < p else "different"))
    con.commit()
    return con


def test_a_proposal_needs_twenty_users_and_says_why_not():
    from relation_os import calibrate
    con = _labelled_deployment(19, 80)
    r = calibrate.propose_er_weights(con)
    assert r["proposal"] is None and r["tenants"] == 19
    assert "at least 20 users (have 19)" in calibrate.er_report(con)


def test_pooled_answers_recover_the_weights_that_produced_them():
    from relation_os import calibrate
    con = _labelled_deployment(25, 80)
    r = calibrate.propose_er_weights(con)
    p = r["proposal"]
    assert abs(p["W_BITS"] - 1.6) < 0.3 and abs(p["BIAS"] + 0.4) < 0.5
    assert r["proposed"]["log_loss"] <= r["current"]["log_loss"]
    text = calibrate.er_report(con)
    assert "proposed W_BITS=" in text and "nothing was written" in text


def test_one_heavy_user_cannot_outvote_everyone_and_no_name_is_read():
    from relation_os import calibrate
    con = _labelled_deployment(24, 40)
    heavy = _labelled_deployment(1, 3000, w=(-2.0, 0.0, 0.0), seed=9)
    tid = con.execute("INSERT INTO tenant(created_at) VALUES(0)").lastrowid
    con.executemany(
        "INSERT INTO er_log(tenant_id, mention, candidate_entity, p, decision, "
        "bits, s_ctx, outcome, created_at) VALUES(?,?,?,?,?,?,?,?,0)",
        [(tid, *r) for r in heavy.execute(
            "SELECT mention, candidate_entity, p, decision, bits, s_ctx, outcome "
            "FROM er_log")])
    con.commit()
    samples, tenants = calibrate.labelled_samples(con)
    assert tenants == 25
    assert len(samples) == 24 * 40 + calibrate.MAX_ROWS_PER_TENANT
    read: list[str] = []
    con.set_trace_callback(read.append)
    before = con.total_changes
    report = calibrate.er_report(con)
    con.set_trace_callback(None)
    assert con.total_changes == before                      # never writes
    assert not any("mention" in sql for sql in read)        # never reads a name
    assert "Zxqv" not in report and "Secretname" not in report
    assert calibrate.propose_er_weights(con)["proposal"]["W_BITS"] > 0


def test_answers_that_ignore_the_name_get_no_proposal():
    from relation_os import calibrate
    con = _labelled_deployment(25, 80, w=(-1.0, 0.5, 0.0))
    r = calibrate.propose_er_weights(con)
    assert r["proposal"] is None and "W_BITS" in r["reason"]


def test_calibrate_reads_a_real_deployment_and_touches_nothing(tmp_path,
                                                              capsys):
    """Twenty users each answer one "which Arjun?" — the labels pool across
    the deployment; the command opens the file read-only and leaves it
    byte-identical, and a missing file is reported, never created."""
    import hashlib
    from relation_os import calibrate, db
    from relation_os.extract import RuleExtractor
    path = tmp_path / "graph.db"
    con = db.connect(str(path))
    for t in range(20):
        e = Engine(con, RuleExtractor(),
                   db.ensure_tenant(con, db.Identity("telegram", str(500 + t))))
        _two_arjuns(e)
        res = e.defer_or_ingest("person: Arjun; int: kites")
        e.select_reference(res["pending_reference"].id,
                           res["pending_reference"].candidate_ids[0])
    con.commit()
    samples, tenants = calibrate.labelled_samples(con)
    assert tenants == 20 and {s[2] for s in samples} == {0, 1}
    con.close()
    cfg = tmp_path / "c.yaml"
    cfg.write_text(f"db:\n  path: {path}\n")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    assert calibrate.main(["--config", str(cfg)]) == 0
    out = capsys.readouterr().out
    assert "from 20 user(s)" in out
    assert hashlib.sha256(path.read_bytes()).hexdigest() == digest
    cfg.write_text(f"db:\n  path: {tmp_path / 'nope.db'}\n")
    calibrate.main(["--config", str(cfg)])
    assert "no database" in capsys.readouterr().out
    assert not (tmp_path / "nope.db").exists()


# ============ the life dumper: one rambling message, a life filed everywhere ===
# Live finding (evals/live_eval.py, Gemini): a second brain is told the user's
# life in unstructured dumps, and a good extraction files each memory on what
# it is ABOUT — the root canal on the dentist, the drill with Rahul, the $20
# on Tom. Then every first-person question ("when is MY root canal?", "who
# owes ME money?") narrowed its context to the note-taker's own node and
# answered "I don't have anything about a root canal". And a fact reached by
# content ("our plumber is Klaus") came without the number stored beside it.
# The extractions below are the model's own output, replayed.

from relation_os.answer import Synthesizer  # noqa: E402

_DUMP = ("ugh long day. dentist said i need a root canal, booked it for the "
         "14th at 4pm. also priya is moving to berlin in march for her new job "
         "at SAP!! and i lent my drill to rahul next door, need it back")


def _next_dom(e, day):
    d = e.today_date()
    while d.day != day:
        d += dt.timedelta(days=1)
    return d.isoformat()


def _replay(e, ext, text):
    """Ingest the model's own output for `text`, then hand the engine back
    to the grammar for the notes that follow."""
    from relation_os.extract import RuleExtractor
    try:
        return _thing_note(e, ext, text)
    finally:
        e.extractor = RuleExtractor()


def _dump(e):
    return _replay(e, Extraction(
        entities=[EntityOut("dentist"), EntityOut("Priya"),
                  EntityOut("SAP", "org"), EntityOut("Berlin", "place"),
                  EntityOut("Rahul"), EntityOut("drill", "thing")],
        facts=[FactOut("i", "long day", "evt"),
               FactOut("dentist", "said I need a root canal, booked it for "
                       "the 14th at 4pm", "hea", _next_dom(e, 14),
                       event_time="16:00"),
               FactOut("Priya", "moving to berlin in march for her new job",
                       "wrk"),
               FactOut("drill", "lent to rahul next door", "evt"),
               FactOut("Rahul", "get drill back", "evt", is_loop=True)],
        edges=[EdgeOut("Priya", "works_at", "SAP"),
               EdgeOut("Priya", "located_in", "Berlin"),
               EdgeOut("user", "owns", "drill")]), _DUMP)


def test_a_rambling_dump_files_each_memory_on_what_it_is_about():
    e = make_engine("7")
    _dump(e)
    assert _kinds(e) == {"dentist": "person", "Priya": "person", "SAP": "org",
                         "Berlin": "place", "Rahul": "person", "drill": "thing"}
    assert {("Priya", "works_at", "SAP"), ("Priya", "located_in", "Berlin"),
            ("me", "owns", "drill")} <= set(_edges_named(e))
    rc = [f for f in e.active_facts(_pid(e, "dentist")) if "root canal" in f["text"]]
    assert [(f["event_date"], f["event_time"]) for f in rc] == [
        (_next_dom(e, 14), "16:00")]
    assert [f["text"] for f in e.active_facts(_pid(e, "Rahul")) if f["is_loop"]
            ] == ["get drill back"]
    assert [f["text"] for f in e.active_facts(e.self_id)] == ["long day"]


def test_a_first_person_question_reaches_the_life_filed_on_others():
    """SELF's own facts lead a first-person question, and the life filed on
    other nodes is reached through the same "also relevant" net as any
    anchor's — it used to be cut off entirely."""
    e = make_engine("7")
    _dump(e)
    e.ingest("person: Tom; evt: owes me $20 for the pizza")
    s = Synthesizer(e, None)
    for q, want in (("when is my root canal?", "root canal"),
                    ("who has my drill?", "lent to rahul"),
                    ("who owes me money?", "owes me $20")):
        ctx = s.prepare(q).context
        assert want in ctx, (q, ctx)
    first = s.prepare("when is my root canal?").context.splitlines()[0]
    assert "[me]" in first and "long day" in first       # SELF still leads
    root = next(line for line in s.prepare("when is my root canal?")
                .context.splitlines() if "root canal" in line)
    assert f"@{_next_dom(e, 14)} 16:00" in root           # the date rides along


def test_a_fact_found_by_content_brings_its_contacts():
    """The plumber is found by what the user said about him; his number is
    a C line beside it — two at most per person, newest first, one seek on
    contact_entity each."""
    e = make_engine("7")
    _replay(e, Extraction(
        entities=[EntityOut("Klaus")],
        facts=[FactOut("Klaus", "our plumber, fixed the boiler last month",
                       "wrk")],
        contacts=[ContactOut("Klaus", "phone", "+49 151 2345678")]),
        "our plumber Klaus came, number +49 151 2345678, he fixed the boiler")
    s = Synthesizer(e, None)
    for q in ("what's the plumber's number?", "what's my plumber's number?"):
        assert "C [Klaus] phone +49 151 2345678" in s.prepare(q).context, q
    for n in ("111", "222", "333"):
        e.ingest(f"person: Klaus; contact: phone +49151000{n}")
    ctx = s.prepare("what's the plumber's number?").context
    assert [ln for ln in ctx.splitlines() if ln.startswith("C ")] == [
        "C [Klaus] phone +49151000333", "C [Klaus] phone +49151000222"]
    traced: list[str] = []
    e.con.set_trace_callback(traced.append)
    s.prepare("what's the plumber's number?")
    e.con.set_trace_callback(None)
    sql = next(t for t in traced if t.lstrip().startswith("SELECT channel"))
    plan = " ".join(r[3] for r in e.con.execute("EXPLAIN QUERY PLAN " + sql))
    assert "contact_entity" in plan, plan


def test_a_first_person_question_through_the_server_sees_the_whole_life(
        tmp_path, monkeypatch):
    """The served path ranks SELF's vectors and the tenant's from one
    embedding off the lock (`rank`), and the prompt the model gets holds
    the answer it used to be denied."""
    c, model = _lister(tmp_path, monkeypatch, {
        "who owes me money?": '{"kind":"question","person":null,"list":null}'})
    for t in ("person: me; int: plays chess",
              "person: Tom; evt: owes me $20 for the pizza"):
        c.post("/v1/notes", json={"text": t}, headers=_H7)
    body, prompt = _ask(c, model, "who owes me money?")
    assert body["scope"]["entities"] == []
    assert "owes me $20" in prompt and "plays chess" in prompt



# ============ the self-corrector: "april actually, not march" =================
# Live finding: a correction in chat gives only the NEW value. Read alone,
# "oops, priya moves in april actually, not march" has no subject matter —
# the model extracted nothing from it, twice out of twice — so the corrector
# retracted the March move and stored no April one: the user corrected a
# date and lost the whole fact. The target-selection call already sees the
# stored fact beside the correction; it now restates the corrected claim
# (`restated`), and the extractor reads that sentence.

class _ByText:
    """An extractor double: the model's own answer per text it reads,
    nothing for anything else — and it records what it was asked."""

    def __init__(self, answers):
        self.answers, self.read = answers, []

    def extract(self, transcript, note_ts, tz=None):
        self.read.append(transcript)
        return copy.deepcopy(self.answers.get(transcript, Extraction()))


class _Corrects:
    """The target-selection model: a canned JSON answer, prompts recorded."""

    def __init__(self, answer):
        self.answer, self.prompts = answer, []

    def complete(self, prompt, max_tokens=1000, temperature=0.2, json_mode=False):
        self.prompts.append(prompt)
        return self.answer


def _in_months(e, n):
    """The 15th of the month `n` months after today, and that month's name."""
    d = e.today_date().replace(day=15)
    for _ in range(n):
        d = (d.replace(day=28) + dt.timedelta(days=4)).replace(day=15)
    return d.isoformat(), d.strftime("%B").lower()


def _moving(e, month, iso):
    return Extraction(
        entities=[EntityOut("priya"), EntityOut("berlin", "place"),
                  EntityOut("SAP", "org")],
        facts=[FactOut("priya", f"moving to berlin in {month} for a job at SAP",
                       "wrk", iso)],
        edges=[EdgeOut("priya", "located_in", "berlin"),
               EdgeOut("priya", "works_at", "SAP")])


def _corrector(e, answer):
    from relation_os.correct import LLMCorrector
    model = _Corrects(answer)
    return LLMCorrector(e, model, Synthesizer(e, None)), model


def test_an_elliptical_correction_keeps_the_fact_with_the_new_value():
    e = make_engine("7")
    old_iso, old_m = _in_months(e, 2)
    new_iso, new_m = _in_months(e, 3)
    said = f"priya is moving to berlin in {old_m} for a job at SAP"
    fix = f"oops, priya moves in {new_m} actually, not {old_m}"
    restated = f"Priya is moving to Berlin in {new_m.title()} for a job at SAP"
    e.extractor = _ByText({said: _moving(e, old_m, old_iso),
                           restated: _moving(e, new_m, new_iso)})
    e.ingest(said)
    old = e.con.execute("SELECT id FROM fact").fetchone()[0]
    corr, model = _corrector(e, json.dumps(
        {"retract_fact_ids": [old], "wrong_person": None, "restated": restated}))
    res = corr.apply(fix)
    assert '"restated":null' in model.prompts[0].replace(" ", "")
    assert e.extractor.read == [said, fix, restated]
    assert res.retracted_facts == [old] and len(res.new_facts) == 1
    new = e.con.execute("SELECT * FROM fact WHERE id=?",
                        (res.new_facts[0],)).fetchone()
    assert (new["status"], new["event_date"]) == ("active", new_iso)
    assert e.con.execute("SELECT status FROM fact WHERE id=?",
                         (old,)).fetchone()[0] == "stale"
    assert new["supersedes_fact_id"] == old           # append-only history
    assert e.con.execute("SELECT raw_transcript FROM note WHERE id=?",
                         (new["source_note_id"],)).fetchone()[0] == fix
    assert len(_names(e)) == 3                    # priya, berlin, SAP: no dupes


def test_a_restated_date_the_user_never_said_is_not_stored():
    """The restatement is model text: the boundary licenses dates against
    the user's own words, so a date only the model wrote is dropped — the
    fact stands without it (B5: never a guessed date in an append-only
    graph)."""
    e = make_engine("7")
    iso, month = _in_months(e, 2)
    said = f"priya is moving to pune in {month}"
    fix = "no, it's kochi not pune"
    restated = f"Priya is moving to Kochi in {month.title()}"
    e.extractor = _ByText({
        said: Extraction(entities=[EntityOut("priya")],
                         facts=[FactOut("priya", f"moving to pune in {month}",
                                        "evt", iso)]),
        restated: Extraction(entities=[EntityOut("priya")],
                             facts=[FactOut("priya", f"moving to kochi in {month}",
                                            "evt", iso)])})
    e.ingest(said)
    old = e.con.execute("SELECT id FROM fact").fetchone()[0]
    corr, _ = _corrector(e, json.dumps(
        {"retract_fact_ids": [old], "wrong_person": None, "restated": restated}))
    res = corr.apply(fix)
    new = e.con.execute("SELECT text, event_date FROM fact WHERE id=?",
                        (res.new_facts[0],)).fetchone()
    assert tuple(new) == (f"moving to kochi in {month}", None)


def test_a_correction_that_says_it_all_is_extracted_once():
    """The restatement is read only when the user's own words assert
    nothing — "she works at Zoho now, not Infosys" costs no second call,
    whatever the model restates."""
    e = make_engine("7")
    said, fix = "meera works at infosys", "meera works at zoho now, not infosys"
    e.extractor = _ByText({
        said: Extraction(entities=[EntityOut("meera")],
                         edges=[EdgeOut("meera", "works_at", "infosys")]),
        fix: Extraction(entities=[EntityOut("meera")],
                        edges=[EdgeOut("meera", "works_at", "zoho")])})
    e.ingest(said)
    corr, _ = _corrector(e, json.dumps(
        {"retract_fact_ids": [], "wrong_person": None,
         "restated": "Meera works at Zoho"}))
    corr.apply(fix)
    assert e.extractor.read == [said, fix]
    assert ("meera", "works_at", "zoho") in _edges_named(e)
    assert ("meera", "works_at", "infosys") not in _edges_named(e)


def test_a_wrong_person_correction_restates_nothing():
    """"That was another Sahal" moves facts and ingests nothing — a stray
    restatement must not slip a fact in through the back door."""
    e = make_engine("7")
    e.ingest("person: Sahal; wrk: photographer")
    corr, _ = _corrector(e, json.dumps(
        {"retract_fact_ids": [], "restated": "Sahal is a different person",
         "wrong_person": {"name": "Sahal", "moved_to": None, "other": False}}))
    e.extractor = _ByText({})
    res = corr.apply("that was another Sahal")
    assert res.reattributed and "Sahal is a different person" not in e.extractor.read


def test_the_served_correction_restates_outside_the_lock(tmp_path, monkeypatch):
    """Through /v1/message: the classifier says correction, the corrector
    restates, and the second extraction runs with the lock released."""
    import relation_os.config as cfg_mod
    import relation_os.llm as llm_mod
    from relation_os.config import LLMConfig
    holder: dict = {}
    by_text = _ByText({})

    class _Locked(_ByText):
        def extract(self, transcript, note_ts, tz=None):
            assert not holder["lock"].locked(), "extraction under the DB lock"
            return by_text.extract(transcript, note_ts, tz)

    monkeypatch.setattr(cfg_mod, "build_extractor", lambda c: _Locked({}))

    def complete(self, prompt, max_tokens=1000, temperature=0.2, json_mode=False):
        if prompt.startswith("Classify what the user wants"):
            text = prompt.split('Message: "', 1)[1].split('"\n', 1)[0]
            return ('{"kind":"correction","person":null,"list":null}'
                    if "actually" in text else
                    '{"kind":"note","person":null,"list":null}')
        if prompt.startswith("The user is CORRECTING"):
            fid = int(prompt.split("\nF", 1)[1].split(" ", 1)[0])
            return json.dumps({"retract_fact_ids": [fid], "wrong_person": None,
                               "restated": "Priya is moving to Berlin in "
                                           f"{holder['new_m'].title()}"})
        return "ok"
    monkeypatch.setattr(llm_mod.LLMClient, "complete", complete)
    app = create_app(Config(db_path=str(tmp_path / "t.db"), server=ServerConfig(),
                            llm=LLMConfig(provider="groq", groq_api_key="x")))
    holder["lock"] = app.state.lock
    c = TestClient(app)
    e = make_engine("7")
    old_iso, old_m = _in_months(e, 2)
    new_iso, new_m = _in_months(e, 3)
    holder["new_m"] = new_m
    said = f"priya is moving to berlin in {old_m}"
    by_text.answers = {said: _moving(e, old_m, old_iso),
                       f"Priya is moving to Berlin in {new_m.title()}":
                           _moving(e, new_m, new_iso)}
    assert c.post("/v1/message", json={"text": said}, headers=_H7
                  ).json()["intent"] == "note"
    r = c.post("/v1/message", json={
        "text": f"oops, priya moves in {new_m} actually, not {old_m}"},
        headers=_H7).json()
    assert r["intent"] == "correction" and len(r["retracted_facts"]) == 1
    assert [f["event_date"] for f in r["facts"]] == [new_iso]


def test_a_null_relation_from_the_model_is_dropped_not_a_crash():
    """Live (namesakes persona): the model returned an edge with
    "relation": null and normalize_extraction — the boundary that exists for
    sloppy output — raised AttributeError, a 500 on the user's note. B12
    drops it like an edge with a blank end; the rest of the note stands."""
    ext = Extraction(
        entities=[EntityOut("Priya Nair"), EntityOut("Priya Sharma")],
        facts=[FactOut("Priya Nair", "dinner on friday", "evt")],
        edges=[EdgeOut("Priya Nair", None, "Priya Sharma"),
               EdgeOut("Priya Nair", "  ", "Priya Sharma"),
               EdgeOut("Priya Nair", "friend", "user")])
    out = normalize_extraction(copy.deepcopy(ext), "dinner with priya nair "
                               "on friday", dt.datetime.now().timestamp(), None)
    assert [(x.a, x.relation, x.b) for x in out.edges] == [
        ("Priya Nair", "friend", "user")]
    e = make_engine("7")
    _replay(e, ext, "dinner with priya nair on friday")
    assert _edges_named(e) == [("Priya Nair", "friend", "me")]
    assert [f["text"] for f in e.active_facts(_pid(e, "Priya Nair"))] == [
        "dinner on friday"]


# ---- the busy model, again: a provider failure is not bad output -------------
# Live (quota exhausted mid-persona): the corrector's model call got a 429,
# its "bad output → fall back" `except Exception` swallowed it, and the user
# was told "corrected" while nothing changed — no retraction, no new fact. The
# intent classifier had the same handler: a 429 became a rule-grammar guess
# at what the message meant (invariant 9's misroute). A provider failure
# goes to the ONE boundary — 503, nothing written, retried with the same key.

def _flaky_model(monkeypatch, fail_on, answers):
    """LLMClient.complete: raises a 429 the first time a prompt starting
    with `fail_on` is sent, else answers by prompt prefix."""
    import relation_os.llm as llm_mod
    from relation_os.llm import ProviderHTTPError
    state = {"failed": False}

    def complete(self, prompt, max_tokens=1000, temperature=0.2, json_mode=False):
        if prompt.startswith(fail_on) and not state["failed"]:
            state["failed"] = True
            raise ProviderHTTPError("https://x", 429, "quota", retry_after=12)
        for prefix, answer in answers.items():
            if prompt.startswith(prefix):
                return answer(prompt) if callable(answer) else answer
        return "ok"
    monkeypatch.setattr(llm_mod.LLMClient, "complete", complete)
    return state


def _classify_as(kind):
    return lambda prompt: json.dumps({"kind": kind, "person": None, "list": None})


def _served(tmp_path, monkeypatch):
    import relation_os.config as cfg_mod
    from relation_os.config import LLMConfig
    from relation_os.extract import RuleExtractor
    monkeypatch.setattr(cfg_mod, "build_extractor", lambda c: RuleExtractor())
    return TestClient(create_app(Config(
        db_path=str(tmp_path / "t.db"), server=ServerConfig(),
        llm=LLMConfig(provider="groq", groq_api_key="x"))),
        raise_server_exceptions=False)


def test_a_correction_on_a_busy_model_is_a_503_then_corrects_on_retry(
        tmp_path, monkeypatch):
    fix = "actually priya works at zoho now"
    state = _flaky_model(monkeypatch, "The user is CORRECTING", {
        "Classify what the user wants": lambda p: json.dumps(
            {"kind": "correction" if "actually" in
             p.split('Message: "', 1)[1].split('"\n', 1)[0] else "note",
             "person": None, "list": None}),
        "The user is CORRECTING": lambda p: json.dumps(
            {"retract_fact_ids": [int(p.split("\nF", 1)[1].split(" ", 1)[0])],
             "wrong_person": None, "restated": None})})
    c = _served(tmp_path, monkeypatch)
    c.post("/v1/message", json={"text": "person: priya; wrk: works at infosys"},
           headers=_H7)
    h = {**_H7, "Idempotency-Key": "fix-1"}
    r = c.post("/v1/message", json={"text": f"person: priya; wrk: {fix}"},
               headers=h)
    assert state["failed"] and r.status_code == 503
    assert r.headers["Retry-After"] == "12"
    assert _facts(c) == [("works at infosys", "active")]        # nothing written
    r = c.post("/v1/message", json={"text": f"person: priya; wrk: {fix}"},
               headers=h)                                      # the same key
    assert r.status_code == 200 and r.json()["intent"] == "correction"
    assert sorted(_facts(c)) == [(fix, "active"), ("works at infosys", "stale")]


def test_a_busy_classifier_is_a_503_never_a_grammar_guess(tmp_path, monkeypatch):
    """"who is rashid" classified by the rule grammar while the model was
    out would have been ingested — a question turned into junk notes."""
    _flaky_model(monkeypatch, "Classify what the user wants",
                 {"Classify what the user wants": _classify_as("question")})
    c = _served(tmp_path, monkeypatch)
    r = c.post("/v1/message", json={"text": "person: rashid; int: who is he"},
               headers={**_H7, "Idempotency-Key": "q-1"})
    assert r.status_code == 503 and _facts(c) == []
    assert c.get("/v1/entities", headers=_H7).json()["total"] == 0


def test_unusable_output_still_falls_back(tmp_path, monkeypatch):
    """The fallback stays for what it was for: a model that answered, but
    not with the agreed JSON."""
    _flaky_model(monkeypatch, "never", {
        "Classify what the user wants": "not json at all",
        "The user is CORRECTING": "{broken"})
    c = _served(tmp_path, monkeypatch)
    r = c.post("/v1/message", json={"text": "person: priya; wrk: works at infosys"},
               headers=_H7)
    assert r.status_code == 200 and r.json()["intent"] == "note"   # rule grammar


# ============ the finisher: "done" said in passing ticks off a to-do ==========
# Every kind of user leaves loops open and later just SAYS it is done — in
# their own mess. The model marks the fact `done`; the receipt offers the loop
# it most likely finished; only the user's tap closes it. Each user type runs
# under several seeds: which side the model filed the loop and the completion
# on (the person, or "user" with the person as participant or named elsewhere
# in the note), other people's and the user's own unrelated loops as noise,
# the order they were said, and how sloppily the completion is typed.
import random  # noqa: E402

from relation_os import db  # noqa: E402
from relation_os.llm_extract import LLMExtractor  # noqa: E402
from tests.conftest import tenant_headers  # noqa: E402

# user type -> (person, kind, the loop to finish, a distractor loop of the same
# person, the completion as typed, the model's fact text for it, a near-miss:
# the same topic, not finished)
_FINISHERS = {
    "networker": ("Vikram", "person", "send Vikram the pricing deck",
                  "ask Vikram about the Q3 budget",
                  "Sent Vikram the pricing deck!! finally 🙌",
                  "sent the pricing deck to Vikram",
                  "Vikram says the pricing deck is due Friday"),
    "busy_parent": ("Riya", "person", "pay Riya's school fees",
                    "buy Riya new football shoes",
                    "paid riyas school fees today phew",
                    "paid Riya's school fees",
                    "Riya's school fees went up this term"),
    "founder": ("Lisa", "person", "reply to Lisa about the term sheet",
                "intro Lisa to Kenji",
                "replied to Lisa re: term sheet. fingers crossed",
                "replied to Lisa about the term sheet",
                "Lisa wants a call about the term sheet"),
    "caregiver": ("Mom", "person", "refill Mom's BP meds",
                  "book Mom's eye checkup",
                  "Picked up moms BP meds refill from apollo",
                  "picked up Mom's BP meds refill",
                  "Mom's BP was 150/95 this morning"),
    "code_switcher": ("Rohan", "person", "return 2000 rupees to Rohan",
                      "ask Rohan for the wedding card",
                      "rohan ko 2000 wapas de diye finally",
                      "paid Rohan back the 2000 rupees",
                      "Rohan needs 2000 rupees for the trip"),
    "student": ("Prof Rao", "person", "submit the chem lab report",
                "email Prof Rao about the midterm",
                "SUBMITTED THE CHEM LAB REPORT 😭😭",
                "submitted the chem lab report",
                "chem lab report is 10 pages"),
    "household": ("Rahul", "person", "get the drill back from Rahul",
                  "ask Rahul about the society meeting",
                  "rahul dropped the drill back, ty rahul",
                  "Rahul returned the drill",
                  "Rahul is fixing his shelf with the drill"),
    "traveler": ("passport", "thing", "renew passport",
                 "scan passport for the visa form",
                 "passport renewed!!! 10 more years baby",
                 "passport renewed",
                 "passport expires in March"),
    "health_tracker": ("Dr Shah", "person", "book the dentist follow-up",
                       "ask Dr Shah about the x-ray",
                       "booked the dentist followup for the 14th",
                       "booked the dentist follow-up",
                       "Dr Shah says the follow-up is optional"),
    "scatterbrain": ("Arun", "person", "give Arun his charger back",
                     "ask Arun about the gig",
                     "finaly gave arun his chargr back lol",
                     "gave Arun his charger back",
                     "Arun's charger is the fast one"),
    "keeper": ("Deep Work", "thing", "return Deep Work to Rahul",
               "lend Deep Work to Sana next",
               "gave deep work back to rahul",
               "gave Deep Work back to Rahul",
               "Rahul loved Deep Work"),
    "week_planner": ("plumber", "person", "call the plumber about the kitchen leak",
                     "ask the plumber for the invoice",
                     "called the plumber, kitchen leak fixed 👍",
                     "called the plumber, kitchen leak fixed",
                     "the kitchen leak is getting worse"),
}
# Other people's and the user's own loops — what a real list holds besides.
_NOISE_LOOPS = [("Meera", "call Meera back about the flat"),
                ("user", "renew car insurance"),
                ("user", "buy milk"),
                ("Sana", "send Sana the photos"),
                ("user", "book flights to Goa"),
                ("Kenji", "ask Kenji about the Osaka trip")]


class _Model:
    """The LLM extractor with its network call replaced by what the model
    answered for each message: the real JSON parse and the real boundary run."""

    def __init__(self):
        self.ex = LLMExtractor(provider="groq", api_key="x")
        self.answers: dict[str, dict] = {}
        self.ex._call = self._call

    def _call(self, prompt):
        note = prompt.split('Note: "', 1)[1].split('"\n', 1)[0]
        return json.dumps(self.answers[note.strip()])

    def says(self, e, text, answer):
        self.answers[text.strip()] = answer
        return e.defer_or_ingest(text)


def _ents(*names):
    return [{"mention": n, "kind": k} for n, k in names]


def _messy(rng, text):
    return rng.choice([text, text.lower(), text + " lol", text + "...",
                       text.replace("'", ""), "  " + text + "  "])


def _finisher(kind, seed):
    """The user's history under one seed; returns (engine, model, the loop's
    id, the user type's row, rng)."""
    rng = random.Random(f"{kind}:{seed}")
    name, nkind, loop, other, said, done, near = _FINISHERS[kind]
    m = _Model()
    e = make_engine(extractor=m.ex)
    holder = rng.choice([name, "user"])
    mine = [(holder, loop), (name, other)]
    noise = rng.sample(_NOISE_LOOPS, rng.randint(1, 4))
    said_loops = mine + noise
    rng.shuffle(said_loops)
    for i, (who, text) in enumerate(said_loops):
        k = nkind if who == name else "person"
        entities = [] if who == "user" else [{"mention": who, "kind": k}]
        part = ([{"person": name}] if who == "user" and text == loop
                and nkind == "person" else [])
        if who == "user" and nkind == "thing" and text == loop:
            entities = [{"mention": name, "kind": "thing"}]
        m.says(e, _messy(rng, f"remind me: {text} #{i}"), {
            "entities": entities, "facts": [],
            "open_loops": [{"person": who, "text": text,
                            "participants": part}]})
    loop_id = e.con.execute(
        "SELECT id FROM fact WHERE text=? AND is_loop=1", (loop,)).fetchone()[0]
    return e, m, loop_id, (name, nkind, said, done, near), rng


def _completion(name, nkind, done, rng, flag=True):
    """The model's answer for a completion, filed as a model might: on the
    person, or on the user with the person as participant, or on the user with
    the person carried by another fact of the same note."""
    filing = rng.choice(["subject", "participant", "elsewhere"])
    ents = [{"mention": name, "kind": nkind}]
    if filing == "subject":
        facts = [{"person": name, "text": done, "category": "evt", "done": flag}]
    elif filing == "participant":
        facts = [{"person": "user", "text": done, "category": "evt",
                  "done": flag, "participants": [{"person": name}]}]
    else:
        facts = [{"person": "user", "text": done, "category": "evt", "done": flag},
                 {"person": name, "text": "came up today", "category": "evt"}]
    return {"entities": ents, "facts": facts}


@pytest.mark.parametrize("seed", range(3))
@pytest.mark.parametrize("kind", sorted(_FINISHERS))
def test_every_kind_of_user_is_offered_the_loop_they_just_finished(kind, seed):
    from relation_os.config import _EMBED_THRESHOLDS
    e, m, loop_id, (name, nkind, said, done, _), rng = _finisher(kind, seed)
    r = m.says(e, _messy(rng, said), _completion(name, nkind, done, rng))
    assert r["pending_reference"] is None
    offers = e.loops_done_by(r["completions"], _EMBED_THRESHOLDS["hash"][1])
    assert [o["fact_id"] for o in offers] == [loop_id], (kind, seed, offers)
    # offered, never closed: the loop is open until the user taps
    assert e.con.execute("SELECT status FROM fact WHERE id=?",
                         (loop_id,)).fetchone()[0] == "active"


@pytest.mark.parametrize("seed", range(3))
@pytest.mark.parametrize("kind", sorted(_FINISHERS))
def test_the_same_topic_without_finishing_offers_nothing(kind, seed):
    """"Vikram says the deck is due Friday" is as close in meaning to "send
    Vikram the deck" as "sent Vikram the deck" is — only the model's `done`
    separates them, so a fact without it never asks."""
    from relation_os.config import _EMBED_THRESHOLDS
    e, m, _, (name, nkind, _, _, near), rng = _finisher(kind, seed)
    r = m.says(e, _messy(rng, near), _completion(name, nkind, near, rng, False))
    assert r["completions"] == []
    assert e.loops_done_by(r["completions"], _EMBED_THRESHOLDS["hash"][1]) == []


def test_the_boundary_keeps_done_only_where_it_can_mean_finished():
    ext = Extraction(facts=[
        FactOut("Arun", "returned the tripod", "evt", done=True),
        FactOut("Arun", "get tripod back", "evt", is_loop=True, done=True),
        FactOut("Arun", "maybe", "evt", done="yes"),        # sloppy model
        FactOut("user", "booked the dentist", "hea", event_date="2099-01-14",
                done=True)])                                 # booked now, for later
    normalize_extraction(ext, "booked the dentist for 2099-01-14",
                         dt.datetime(2026, 1, 1).timestamp(), dates_licensed=True)
    assert [f.done for f in ext.facts] == [True, False, False, True]


def test_the_prompt_asks_for_done_only_on_finished_things():
    from relation_os.llm_extract import PROMPT
    assert '"done":false' in PROMPT
    assert "something pending is now finished" in PROMPT
    assert "Never an open loop" in PROMPT


def test_the_grammar_says_done_too():
    e = make_engine()
    e.ingest("person: Arun; loop: get tripod back")
    r = e.defer_or_ingest("person: Arun; done: returned my tripod")
    assert [o["text"] for o in e.loops_done_by(r["completions"], 0.25)] == [
        "get tripod back"]


def test_a_note_never_offers_the_loop_it_just_set():
    e = make_engine()
    r = e.defer_or_ingest("person: Arun; done: returned my tripod; "
                          "loop: get tripod back next time too")
    assert e.loops_done_by(r["completions"], 0.0) == []


def test_closed_withdrawn_and_foreign_loops_are_never_offered():
    con = db.connect(":memory:")
    e = make_engine("alice", con=con)
    bob = make_engine("bob", con=con)
    bob.ingest("person: Arun; loop: get tripod back from Arun")   # bob's, not hers
    e.ingest("person: Arun; loop: get tripod back")
    e.ingest("person: Arun; loop: get the tripod bag back")
    done_one, gone = [r[0] for r in e.con.execute(
        "SELECT id FROM fact WHERE tenant_id=? AND is_loop=1 ORDER BY id",
        (e.tenant_id,))]
    e.resolve_loop(done_one)                                    # ticked off already
    e.supersede_fact(gone)                                      # withdrawn
    e.resolve_loop(gone)                                        # a late tap
    assert e.con.execute("SELECT status FROM fact WHERE id=?",
                         (gone,)).fetchone()[0] == "stale", \
        "a withdrawn loop stays withdrawn — a tap cannot make it 'done'"
    r = e.defer_or_ingest("person: Arun; done: returned my tripod")
    assert e.loops_done_by(r["completions"], 0.0) == []


def test_offers_are_capped_and_best_first():
    e = make_engine()
    for t in ("pay the rent", "pay the electricity bill", "pay the water bill",
              "pay the gas bill", "pay the phone bill"):
        e.ingest(f"person: me; loop: {t}")
    r = e.defer_or_ingest("person: me; done: paid the electricity bill; "
                          "done: paid the water bill; done: paid the gas bill; "
                          "done: paid the phone bill")
    offers = e.loops_done_by(r["completions"], 0.25)
    assert len(offers) == 3                                     # LOOP_OFFER_CAP
    assert "pay the rent" not in [o["text"] for o in offers]


def test_the_offer_reads_by_index(monkeypatch):
    """No read of the offer walks the tenant: completions by id, the note's
    people by source note, candidate loops by the people's indexes."""
    e = make_engine()
    for i in range(20):
        e.ingest(f"person: P{i}; int: likes {i}; loop: call P{i} back")
    r = e.defer_or_ingest("person: P3; done: called P3 back")
    plans = []
    real = e.con

    class Spy:
        def __getattr__(self, a):
            return getattr(real, a)

        def execute(self, sql, args=()):
            plans.extend(row[3] for row in real.execute(
                "EXPLAIN QUERY PLAN " + sql, args))
            return real.execute(sql, args)
    e.con = Spy()
    assert [o["text"] for o in e.loops_done_by(r["completions"], 0.25)] == [
        "call P3 back"]
    walks = [p for p in plans if p.startswith("SCAN")
             or p.endswith("(tenant_id=?)") or "fact_tenant (tenant_id=? AND status=?)" in p]
    assert walks == [], plans


def _done_server(tmp_path, monkeypatch, answers):
    import relation_os.config as cfg_mod
    m = _Model()
    m.answers.update({k.strip(): v for k, v in answers.items()})
    monkeypatch.setattr(cfg_mod, "build_extractor", lambda c: m.ex)
    return _client(tmp_path)


_LOOP_SAID = "remind me to get my tripod back from arun"
_DONE_SAID = "arun finally returned my tripod!!"
_LOOP_ANSWER = {"entities": _ents(("Arun", "person")), "facts": [],
                "open_loops": [{"person": "Arun", "text": "get tripod back from Arun"}]}
_DONE_ANSWER = {"entities": _ents(("Arun", "person")), "facts": [
    {"person": "Arun", "text": "returned my tripod", "category": "evt",
     "done": True}]}


def test_the_receipt_offers_and_the_tap_closes(tmp_path, monkeypatch):
    c = _done_server(tmp_path, monkeypatch, {_LOOP_SAID: _LOOP_ANSWER,
                                             _DONE_SAID: _DONE_ANSWER})
    h = tenant_headers(7)
    c.post("/v1/notes", json={"text": _LOOP_SAID}, headers=h)
    key = {**h, "Idempotency-Key": "chat:1"}
    r = c.post("/v1/notes", json={"text": _DONE_SAID}, headers=key).json()
    (offer,) = r["loop_offers"]
    assert offer["text"] == "get tripod back from Arun"
    assert offer["canonical_name"] == "Arun"
    # the retry of the same message writes nothing and offers nothing anew
    again = c.post("/v1/notes", json={"text": _DONE_SAID}, headers=key).json()
    assert again["replayed"] and again["loop_offers"] == []
    assert c.post(f"/v1/loops/{offer['fact_id']}/resolve",
                  headers=h).status_code == 200
    eng = c.app.state.make_engine("telegram:7")
    assert eng.con.execute("SELECT status FROM fact WHERE id=?",
                           (offer["fact_id"],)).fetchone()[0] == "resolved"
    # resolved: never offered again, gone from the open list
    r = c.post("/v1/notes", json={"text": _DONE_SAID}, headers=h).json()
    assert r["loop_offers"] == []


def test_an_answered_namesake_question_offers_the_right_loop(tmp_path, monkeypatch):
    """The completion named an Arjun the user then picks: the offer is for the
    loop of the Arjun they picked, never the other's."""
    c = _done_server(tmp_path, monkeypatch, {
        "loop a": {"entities": [{"mention": "Arjun", "kind": "person"}], "facts": [
            {"person": "Arjun", "text": "photographer", "category": "wrk"}],
            "open_loops": [{"person": "Arjun", "text": "get tripod back from Arjun"}]},
        "loop b": {"entities": [{"mention": "Arjun", "kind": "person", "new": True}],
                   "facts": [{"person": "Arjun", "text": "plumber", "category": "wrk"}],
                   "open_loops": [{"person": "Arjun", "text": "get ladder back from Arjun"}]},
        "done": {"entities": _ents(("Arjun", "person")), "facts": [
            {"person": "Arjun", "text": "returned the ladder", "category": "evt",
             "done": True}]}})
    h = tenant_headers(7)
    c.post("/v1/notes", json={"text": "loop a"}, headers=h)
    r = c.post("/v1/notes", json={"text": "loop b"}, headers=h).json()
    ref = r["pending_references"][0]
    c.post(f"/v1/references/{ref['id']}/select", json={"candidate_id": None},
           headers=h)
    r = c.post("/v1/notes", json={"text": "done"}, headers=h).json()
    ref = r["pending_references"][0]
    # the hint is each Arjun's most telling fact — here, what is open with him
    plumber = [x["id"] for x in ref["candidates"] if "ladder" in x["hint"]][0]
    r = c.post(f"/v1/references/{ref['id']}/select",
               json={"candidate_id": plumber}, headers=h).json()
    assert [o["text"] for o in r["loop_offers"]] == ["get ladder back from Arjun"]


def test_the_bot_offers_a_done_chip_and_the_tap_ticks_it_off(tmp_path, monkeypatch):
    c = _done_server(tmp_path, monkeypatch, {_LOOP_SAID: _LOOP_ANSWER,
                                             _DONE_SAID: _DONE_ANSWER})
    from relation_os import telegram_bot as tb
    bot = _bot_on(c, monkeypatch)
    msg = {"from": {"id": 7}, "chat": {"id": 7}, "message_id": 1}
    bot.route(7, {**msg, "text": _LOOP_SAID})
    reply = tb.Bot.route(bot, 7, {**msg, "message_id": 2, "text": _DONE_SAID})
    assert "does that finish this?" in reply.text
    assert "[Arun] get tripod back from Arun" in reply.text
    (chip,) = [b for row in reply.buttons for b in row
               if b["callback_data"].startswith("d:")]
    assert chip["text"].startswith("✅ done:")
    out = bot.handle_callback({"id": "q", "from": {"id": 7},
                               "data": chip["callback_data"]})
    assert out == "✅ done"
    eng = c.app.state.make_engine("telegram:7")
    assert eng.con.execute("SELECT status FROM fact WHERE id=?", (
        int(chip["callback_data"][2:]),)).fetchone()[0] == "resolved"


def test_the_page_offers_the_same_tap():
    from relation_os import miniapp
    js = (miniapp.STATIC_DIR / "app.js").read_text()
    assert "r.loop_offers" in js
    assert "`/loops/${o.fact_id}/resolve`" in js


# ============ the routine keeper: reminders that repeat ========================
# "Remind me to take my meds every day at 9", "rent on the 1st of every month",
# "call Amma every Sunday evening": six kinds of routine, each said messily and
# returned by a model that spells the rule its own way, sometimes invents a
# start day, sometimes gives none. Then weeks of the pusher polling every hour:
# every occurrence is pushed exactly once, at its minute in the user's own
# clock, never one before it was told, never on a weekend for a weekday one.

import calendar  # noqa: E402

from relation_os.extract import (RECURRENCES, nearest_occurrence,  # noqa: E402
                                 normalize_recurrence, occurrence_from,
                                 occurrences)

_REAL = PushPolicy(hour=8, quiet_start=22, quiet_end=7)    # a reminder ignores both


def _occurs(rule, anchor, d):
    """The test's own oracle — calendar arithmetic written out plainly, never
    the engine's."""
    if d < anchor and rule != "yearly":
        return False
    last = calendar.monthrange(d.year, d.month)[1]
    return {"daily": True,
            "weekdays": d.weekday() < 5,
            "weekly": (d - anchor).days % 7 == 0,
            "fortnightly": (d - anchor).days % 14 == 0,
            "monthly": d.day == min(anchor.day, last),
            "yearly": d.month == anchor.month
            and d.day == min(anchor.day, last)}[rule]


def _this(weekday, day):                      # the user's "this <weekday>"
    return day + dt.timedelta(days=(weekday - day.weekday()) % 7)


def _first_of_month(day):
    return day if day.day == 1 else (day.replace(day=1) + dt.timedelta(days=32)
                                     ).replace(day=1)


# kind -> (said, who, loop text, rule, its spellings, clock, the first day as
# the model reads it from the told day, days to watch)
_ROUTINES = {
    "pill_taker": ("remind me to take my BP meds every day at 9am pls", "user",
                   "take BP meds", "daily", ["daily", "Daily", " DAILY ", "day"],
                   "09:00", None, 9),
    "office_worker": ("standup every weekday 10:30, remind me", "user",
                      "join standup", "weekdays",
                      ["weekdays", "Weekday", "WEEKDAYS"], "10:30", None, 16),
    "son": ("call amma every sunday evening at 7pm", "Amma", "call Amma",
            "weekly", ["weekly", "Weekly", "week"], "19:00",
            lambda d: _this(6, d), 30),
    "tenant": ("rent is due on the 1st of every month, ping me at 9am", "user",
               "pay rent", "monthly", ["monthly", "Monthly", "month"], "09:00",
               _first_of_month, 75),
    "scrum_master": ("sprint review every other friday 4pm", "user",
                     "run sprint review", "fortnightly",
                     ["fortnightly", "biweekly", "Biweekly"], "16:00",
                     lambda d: _this(4, d), 45),
    "spouse": ("our anniversary is 14 feb, remind me every year at 8am",
               "user", "plan anniversary", "yearly",
               ["yearly", "annually", "Yearly"], "08:00",
               lambda d: dt.date(d.year if (d.month, d.day) <= (2, 14)
                                 else d.year + 1, 2, 14), 12),
}


def _routine(kind, seed):
    """One user of `kind` under one seed: told at a random moment of 2027 in a
    random timezone, the model's answer messy. Returns (engine, model, fact id,
    the anchor the test expects, the told instant, rule, clock, days)."""
    rng = random.Random(f"routine:{kind}:{seed}")
    said, who, text, rule, spellings, clock, first, days = _ROUTINES[kind]
    tz = rng.choice(["UTC", "Asia/Kolkata", "America/New_York"])
    zone = zoneinfo.ZoneInfo(tz)
    if kind == "spouse":
        day = dt.date(2027, 2, 14) - dt.timedelta(days=rng.randint(0, 9))
    else:
        day = dt.date(2027, rng.randint(1, 11), rng.randint(1, 28))
    told = dt.datetime.combine(day, dt.time(rng.randint(6, 22),
                                            rng.choice([0, 15, 45])), zone)
    m = _Model()
    e = make_engine(extractor=m.ex)
    e.tz_name = tz
    model_day = (first(day) if first else
                 rng.choice([None, day + dt.timedelta(days=1)]))  # invented "tomorrow"
    loop = {"person": who, "text": text, "event_time": clock,
            "recurrence": rng.choice(spellings),
            "event_date": model_day.isoformat() if model_day else None}
    entities = [] if who == "user" else _ents((who, "person"))
    said = _messy(rng, said)
    m.answers[said.strip()] = {"entities": entities, "facts": [],
                               "open_loops": [loop]}
    r = e.defer_or_ingest(said, prepared=e.prepare_note(said, told.timestamp()))
    assert r["pending_reference"] is None
    fid = e.con.execute("SELECT id FROM fact WHERE text=? AND is_loop=1",
                        (text,)).fetchone()[0]
    anchor = first(day) if first else day           # a routine starts when told
    return e, m, fid, anchor, told, rule, clock, days


def _poll(e, start, hours, policy=_REAL, ack=True):
    """The pusher, hourly on the hour from `start`: every reminder claimed, as
    (fact id, occurrence day, the local moment it was claimed); everything
    delivered is acknowledged, as the bot does."""
    zone = e._tzinfo()
    t = (start.replace(minute=0, second=0, microsecond=0)
         + dt.timedelta(hours=1)).timestamp()
    pushed, digest = [], []
    for _ in range(hours):
        for item in e.claim_due(policy, within_days=3, now=t):
            f = item["briefing"][0]
            if item["reason"] == "reminder":
                pushed.append((f["fact_id"], f["event_date"],
                               dt.datetime.fromtimestamp(t, zone)))
            elif item["reason"] == "date":
                digest += [x["fact_id"] for x in item["briefing"]]
            if ack:
                e.ack_notifications(item["ledger_ids"], now=t)
        t += 3600
    return pushed, digest


def _expected(rule, anchor, told, clock, end):
    hh, mm = map(int, clock.split(":"))
    zone, out = told.tzinfo, []
    d = told.date()
    while d <= end.date():
        at = dt.datetime.combine(d, dt.time(hh, mm), zone)
        if _occurs(rule, anchor, d) and told < at and at + dt.timedelta(hours=1) <= end:
            out.append(d.isoformat())
        d += dt.timedelta(days=1)
    return out


@pytest.mark.parametrize("seed", range(2))
@pytest.mark.parametrize("kind", sorted(_ROUTINES))
def test_every_occurrence_of_a_routine_is_pushed_once_at_its_minute(kind, seed):
    e, _, fid, anchor, told, rule, clock, days = _routine(kind, seed)
    row = e.con.execute("SELECT recurrence, event_date, event_time FROM fact "
                        "WHERE id=?", (fid,)).fetchone()
    assert tuple(row) == (rule, anchor.isoformat(), clock), (kind, seed)
    pushed, digest = _poll(e, told, days * 24)
    end = (told.replace(minute=0, second=0, microsecond=0)
           + dt.timedelta(hours=days * 24 + 1))
    mine = [(d, at) for f, d, at in pushed if f == fid]
    assert [d for d, _ in mine] == _expected(rule, anchor, told, clock, end), \
        (kind, seed, told)
    hh, mm = map(int, clock.split(":"))
    for d, at in mine:                       # at its minute, in their clock
        due = dt.datetime.combine(dt.date.fromisoformat(d), dt.time(hh, mm),
                                  told.tzinfo)
        assert due <= at < due + dt.timedelta(hours=1)
    assert fid not in digest                 # a timed routine is no morning news
    assert e.con.execute("SELECT status FROM fact WHERE id=?",
                         (fid,)).fetchone()[0] == "active"


@pytest.mark.parametrize("kind", sorted(_ROUTINES))
def test_stop_repeating_ends_the_routine_and_nothing_else(kind):
    e, m, fid, anchor, told, rule, clock, days = _routine(kind, 7)
    after = told + dt.timedelta(hours=days * 12)
    day = (after + dt.timedelta(days=2)).date().isoformat()
    m.says(e, f"remind me to return meera's charger on {day} at 6pm", {
        "entities": _ents(("Meera", "person")), "facts": [], "open_loops": [
            {"person": "Meera", "text": "return Meera's charger",
             "event_date": day, "event_time": "18:00"}]})
    _poll(e, told, days * 12)
    assert e.resolve_loop(fid, series=True) == {"resolved": fid}
    later, _ = _poll(e, after, days * 24)
    assert [p for p in later if p[0] == fid] == []
    assert [d for f, d, _ in later if f != fid] == [day]     # the one-shot stands
    assert e.con.execute("SELECT status FROM fact WHERE id=?",
                         (fid,)).fetchone()[0] == "resolved"


def test_paid_early_settles_the_coming_occurrence_and_late_settles_none():
    """Done is nearest-occurrence: "paid the rent" on the 28th settles the 1st
    (three days away, not the 1st gone by); tapped on the 3rd, the 1st is
    history and next month's reminder still comes."""
    e, _, fid, anchor, told, rule, clock, _ = _routine("tenant", 0)
    zone = told.tzinfo
    first = dt.date.fromisoformat(occurrence_from(anchor, rule, told.date()
                                                  + dt.timedelta(days=1)).isoformat())
    early = dt.datetime.combine(first - dt.timedelta(days=3), dt.time(20), zone)
    r = e.resolve_loop(fid, now=early.timestamp())
    nxt = occurrence_from(anchor, rule, first + dt.timedelta(days=1))
    assert r == {"resolved": fid, "repeats": "monthly", "next": nxt.isoformat()}
    pushed, _ = _poll(e, early, 24 * 40)
    assert [d for f, d, _ in pushed if f == fid] == [nxt.isoformat()]
    late = dt.datetime.combine(nxt + dt.timedelta(days=2), dt.time(12), zone)
    r = e.resolve_loop(fid, now=late.timestamp())      # nearest = the one gone by
    after = occurrence_from(anchor, rule, nxt + dt.timedelta(days=1))
    assert r["next"] == after.isoformat()
    pushed, _ = _poll(e, late, 24 * 35)
    assert after.isoformat() in [d for f, d, _ in pushed if f == fid]


def test_snoozing_a_routine_moves_this_occurrence_only():
    e, _, fid, anchor, told, rule, clock, _ = _routine("pill_taker", 1)
    zone = told.tzinfo
    day = told.date() + dt.timedelta(days=2)
    at = dt.datetime.combine(day, dt.time(9, 5), zone)
    moved = e.snooze_fact(fid, "1h", now=at.timestamp())
    with pytest.raises(ValueError, match="already snoozed"):   # the double tap
        e.snooze_fact(fid, "1h", now=at.timestamp() + 30)
    pushed, _ = _poll(e, at, 48)
    days = [(f, d) for f, d, _ in pushed]
    assert (moved["fact_id"], day.isoformat()) in days      # the moved one, once
    assert (fid, day.isoformat()) not in days               # not twice that day
    assert (fid, (day + dt.timedelta(days=1)).isoformat()) in days  # series goes on
    # "tomorrow" on a daily one: the copy stands in for tomorrow's occurrence
    at2 = dt.datetime.combine(day + dt.timedelta(days=2), dt.time(9, 5), zone)
    moved2 = e.snooze_fact(fid, "tomorrow", now=at2.timestamp())
    tomorrow = (day + dt.timedelta(days=3)).isoformat()
    pushed, _ = _poll(e, at2, 30)
    hits = [(f, d) for f, d, _ in pushed if d == tomorrow]
    assert hits == [(moved2["fact_id"], tomorrow)]


def test_an_untimed_routine_is_the_digests_and_a_settled_one_is_not():
    e = make_engine()
    e.tz_name = "UTC"
    T = "person: user; loop: water the plants @2027-03-01 !weekly"
    e.defer_or_ingest(T, prepared=e.prepare_note(T, _ts(2027, 2, 27)))
    fid = e.con.execute("SELECT id FROM fact WHERE text='water the plants'"
                        ).fetchone()[0]
    items = e.due_items(within_days=3, now=_ts(2027, 3, 6, 9))
    (f,) = [x for i in items if i.reason == "date" for x in i.facts]
    assert (f["fact_id"], f["event_date"]) == (fid, "2027-03-08")
    e.resolve_loop(fid, now=_ts(2027, 3, 6, 9))       # done ahead of Monday
    assert not [i for i in e.due_items(3, now=_ts(2027, 3, 6, 10))
                if i.reason == "date"]
    later = [x for i in e.due_items(3, now=_ts(2027, 3, 13, 9))
             if i.reason == "date" for x in i.facts]
    assert [x["event_date"] for x in later] == ["2027-03-15"]


def test_a_weekly_dinner_gets_its_pre_meeting_push_every_week():
    e = make_engine()
    e.tz_name = "UTC"
    T = "person: Arjun; evt: dinner with Arjun @2027-05-07 20:00 !weekly"
    e.defer_or_ingest(T, prepared=e.prepare_note(T, _ts(2027, 5, 1)))
    seen = []
    for week in range(3):
        day = dt.date(2027, 5, 7) + dt.timedelta(days=7 * week)
        now = dt.datetime.combine(day, dt.time(19, 40), UTC).timestamp()
        items = [i for i in e.claim_due(OPEN, now=now) if i["reason"] == "meeting"]
        seen += [i["briefing"][0]["event_date"] for i in items]
        for i in items:
            e.ack_notifications(i["ledger_ids"], now=now)
        assert not [i for i in e.claim_due(OPEN, now=now + 600)
                    if i["reason"] == "meeting"]                 # once a week
    assert seen == ["2027-05-07", "2027-05-14", "2027-05-21"]


@pytest.mark.parametrize("value,rule", [
    ("weekly", "weekly"), (" Weekly ", "weekly"), ("BIWEEKLY", "fortnightly"),
    ("annually", "yearly"), ("weekday", "weekdays"), ("hourly", None),
    ("every 3 days", None), ("", None), (None, None), (7, None), (["daily"], None)])
def test_the_boundary_folds_a_models_spelling_of_the_rule(value, rule):
    assert normalize_recurrence(value) == rule


def test_a_routine_never_counts_as_a_touch_and_an_undated_weekly_one_repeats_nothing():
    m = _Model()
    e = make_engine(extractor=m.ex)
    r = m.says(e, "i call mom every sunday, and i water plants weekly", {
        "entities": _ents(("Mom", "person")), "facts": [
            {"person": "Mom", "text": "called Mom", "category": "fam",
             "interaction": "call", "recurrence": "weekly",
             "event_date": _this(6, dt.date.today()).isoformat()},
            {"person": "user", "text": "water plants", "category": "pre",
             "recurrence": "weekly"}]})
    assert r["pending_reference"] is None
    rows = {x["text"]: x for x in e.con.execute(
        "SELECT text, interaction, recurrence, event_date FROM fact")}
    assert rows["called Mom"]["interaction"] is None         # a habit, not a call
    assert rows["called Mom"]["recurrence"] == "weekly"
    assert rows["water plants"]["recurrence"] is None         # no anchor
    assert e.last_touch([_pid(e, "Mom")]) == {}


def test_the_occurrence_arithmetic_agrees_with_the_plain_calendar():
    rng = random.Random(14)
    for _ in range(300):
        rule = rng.choice(RECURRENCES)
        y, mo = rng.randint(2024, 2027), rng.randint(1, 12)
        anchor = dt.date(y, mo, rng.randint(1, calendar.monthrange(y, mo)[1]))
        lo = anchor + dt.timedelta(days=rng.randint(-40, 400))
        hi = lo + dt.timedelta(days=rng.randint(0, 120))
        want = [lo + dt.timedelta(days=i) for i in range((hi - lo).days + 1)
                if _occurs(rule, anchor, lo + dt.timedelta(days=i))]
        assert occurrences(anchor, rule, lo, hi) == want, (rule, anchor, lo, hi)
        near = nearest_occurrence(anchor, rule, lo)
        if want or rule != "yearly":
            assert _occurs(rule, anchor, near) or near == anchor


def test_the_answer_reads_the_next_occurrence_off_the_line():
    e = make_engine()
    e.ingest("person: user; loop: join standup @2026-01-05 10:30 !weekdays")
    ctx = Synthesizer(e, None).context("when is my next standup?", [])
    today = e.today_date()
    nxt = next(today + dt.timedelta(days=i) for i in range(4)
               if (today + dt.timedelta(days=i)).weekday() < 5)
    from relation_os.extract import date_label
    assert f"(weekdays, next {date_label(nxt.isoformat())})" in ctx


def test_a_restore_keeps_routines_and_refuses_a_rule_it_does_not_know():
    e = make_engine()
    e.ingest("person: user; loop: pay rent @2027-01-01 09:00 !monthly")
    dump = e.export()
    e2 = make_engine("bob")
    e2.import_graph(e2.prepare_import(copy.deepcopy(dump)))
    assert e2.con.execute("SELECT recurrence FROM fact WHERE tenant_id=? AND "
                          "text='pay rent'", (e2.tenant_id,)).fetchone()[0] == "monthly"
    bad = copy.deepcopy(dump)
    bad["facts"][0]["recurrence"] = "hourly"
    with pytest.raises(ValueError, match="recurrence"):
        e2.import_graph(e2.prepare_import(bad))


def test_the_prompt_teaches_every_rule_and_the_first_occurrence():
    from relation_os.llm_extract import PROMPT
    for rule in RECURRENCES:
        assert f'"{rule}"' in PROMPT
    assert "event_date = its FIRST" in PROMPT


def test_finishing_a_routine_offers_it_and_the_tap_is_this_time_only():
    from relation_os.config import _EMBED_THRESHOLDS
    e, m, fid, anchor, told, rule, clock, _ = _routine("tenant", 3)
    r = m.says(e, "paid the rent!!", {"entities": [], "facts": [
        {"person": "user", "text": "paid the rent", "category": "evt",
         "done": True}]})
    offers = e.loops_done_by(r["completions"], _EMBED_THRESHOLDS["hash"][1])
    assert [o["fact_id"] for o in offers] == [fid]
    assert offers[0]["recurrence"] == "monthly"
    e.resolve_loop(fid)
    assert e.con.execute("SELECT status FROM fact WHERE id=?",
                         (fid,)).fetchone()[0] == "active"


def test_the_bot_offers_stop_on_a_routine_and_says_when_it_comes_back(
        tmp_path, monkeypatch):
    c = _done_server(tmp_path, monkeypatch, {
        "remind me to take meds daily at 9am": {
            "entities": [], "facts": [], "open_loops": [
                {"person": "user", "text": "take meds", "event_time": "09:00",
                 "recurrence": "daily"}]}})
    from relation_os import telegram_bot as tb
    bot = _bot_on(c, monkeypatch)
    msg = {"from": {"id": 7}, "chat": {"id": 7}, "message_id": 1}
    bot.route(7, {**msg, "text": "remind me to take meds daily at 9am"})
    eng = c.app.state.make_engine("telegram:7")
    zone = eng._tzinfo()
    at = dt.datetime.combine(eng.today_date() + dt.timedelta(days=1),
                             dt.time(9, 10), zone).timestamp()
    (item,) = [i for i in eng.claim_due(OPEN, now=at) if i["reason"] == "reminder"]
    reply = tb.Bot._render_due(item)
    datas = [b["callback_data"] for row in reply.buttons for b in row]
    fid = item["briefing"][0]["fact_id"]
    assert datas == [f"d:{fid}", f"z:{fid}:1h", f"z:{fid}:tomorrow", f"ds:{fid}"]
    assert "(daily" in reply.text
    out = bot.handle_callback({"id": "q", "from": {"id": 7}, "data": f"d:{fid}"})
    assert out.startswith("✅ done — next @")
    out = bot.handle_callback({"id": "q", "from": {"id": 7}, "data": f"ds:{fid}"})
    assert out.startswith("🛑 stopped")
    assert eng.con.execute("SELECT status FROM fact WHERE id=?",
                           (fid,)).fetchone()[0] == "resolved"


def test_the_page_offers_stop_on_a_routine():
    from relation_os import miniapp
    js = (miniapp.STATIC_DIR / "app.js").read_text()
    assert "{ series: true }" in js and "f0.recurrence" in js


# ============ the rememberer: what the extractor dropped, the note kept ========
# A rambling message carries more than any extraction keeps: the model files
# "met Arjun, he's into photography" and drops "drives a blue Tesla now". The
# words are in the note — and now within reach: a question whose answer only
# the note holds gets the note's words (N lines), a question the facts already
# answer pays nothing for them, a corrected or edited note never speaks for
# the user again, and /search finds anything they said, in any script.

_DROPPED = {
    # kind: (the message, the model's answer (missing the detail), a question
    #        only the dropped detail answers, the word the answer needs)
    "networker": ("met Arjun at the lake today, he's big into photography and he "
                  "drives a blue Tesla now, wants a Leica for his birthday",
                  {"entities": _ents(("Arjun", "person")), "facts": [
                      {"person": "Arjun", "text": "into photography",
                       "category": "int"}]},
                  "what car does arjun drive?", "tesla"),
    "parent": ("pta meeting was ok, Ms Rao said Kabir needs to practise his "
               "multiplication tables and the school trip is to the planetarium",
               {"entities": _ents(("Ms Rao", "person"), ("Kabir", "person")),
                "facts": [{"person": "Kabir", "text": "needs to practise "
                           "multiplication tables", "category": "fam"}]},
               "where is the school trip going?", "planetarium"),
    "homeowner": ("plumber Suresh fixed the leak, he said the geyser valve is a "
                  "Racold part and the warranty runs till 2028",
                  {"entities": _ents(("Suresh", "person")), "facts": [
                      {"person": "Suresh", "text": "plumber, fixed the leak",
                       "category": "wrk"}]},
                  "which brand is the geyser valve?", "racold"),
    "code_switcher": ("kal Meera ke ghar gaye the, unki beti ka naam Anaya hai "
                      "aur wo bharatanatyam seekh rahi hai",
                      {"entities": _ents(("Meera", "person")), "facts": [
                          {"person": "Meera", "text": "has a daughter named Anaya",
                           "category": "fam"}]},
                      "anaya kya seekh rahi hai?", "bharatanatyam"),
    "traveler": ("landed in Lisbon, the hostel is Lisb'On Hostel near Rossio, "
                 "wifi password is on the fridge",
                 {"entities": _ents(("Lisbon", "place")), "facts": [
                     {"person": "user", "text": "landed in Lisbon",
                      "category": "evt"}]},
                 "what was the name of the hostel near rossio?", "hostel"),
    "malayali": ("ഇന്ന് രാജുവിനെ കണ്ടു, അവന്റെ പുതിയ കട കൊച്ചിയിൽ ആണ്",
                 {"entities": _ents(("Raju", "person")), "facts": [
                     {"person": "Raju", "text": "met today", "category": "evt"}]},
                 "കൊച്ചിയിൽ ആരുടെ കട?", "കൊച്ചിയിൽ"),
}

from relation_os.engine import ClientRequest  # noqa: E402

_SMALLTALK_NOTES = ["gym was brutal today", "rained the whole evening",
                    "finished the book finally", "coffee with the team at 4",
                    "long day, early night"]


def _rememberer(kind, seed):
    rng = random.Random(f"dropped:{kind}:{seed}")
    said, answer, question, word = _DROPPED[kind]
    m = _Model()
    e = make_engine(extractor=m.ex)
    noise = rng.sample(_SMALLTALK_NOTES, rng.randint(0, 4))
    order = noise + [said]
    rng.shuffle(order)
    for text in order:
        m.says(e, text, answer if text == said else {
            "entities": [], "facts": [{"person": "user", "text": text,
                                       "category": "evt"}]})
    return e, m, rng.choice([question, question.upper(), question.rstrip("?"),
                             "hey " + question]), word


@pytest.mark.parametrize("seed", range(3))
@pytest.mark.parametrize("kind", sorted(_DROPPED))
def test_a_detail_the_model_dropped_is_still_answerable(kind, seed):
    e, _, question, word = _rememberer(kind, seed)
    stored = " ".join(r[0] for r in e.con.execute("SELECT text FROM fact"))
    assert word not in stored.lower()                  # the graph never kept it
    ctx = Synthesizer(e, None).context(question, [])
    notes = [ln for ln in ctx.splitlines() if ln.startswith("N")]
    assert notes and word in notes[0].lower(), (kind, seed, ctx)
    assert len(notes) <= 2                             # NOTE_TOP_K


@pytest.mark.parametrize("kind", sorted(_DROPPED))
def test_the_user_finds_it_by_searching_their_own_words(kind):
    e, _, _, word = _rememberer(kind, 0)
    hits = e.search_notes(word, 5)
    assert hits and word in hits[0]["snippet"].lower()


def test_a_question_the_facts_answer_pays_nothing_for_the_note():
    """The note says nothing the facts above it do not: no N line — its ~35
    tokens buy nothing."""
    m = _Model()
    e = make_engine(extractor=m.ex)
    m.says(e, "Arjun collects vintage fountain pens", {
        "entities": _ents(("Arjun", "person")), "facts": [
            {"person": "Arjun", "text": "collects vintage fountain pens",
             "category": "int"}]})
    s = Synthesizer(e, None)
    for q in ["what does arjun collect?", "Arjun's fountain pens?",
              "WHAT PENS DOES ARJUN COLLECT"]:
        ctx = s.context(q, s.detect_people(q))
        assert "\nN" not in ctx and not ctx.startswith("N"), (q, ctx)


def test_stemming_finds_another_inflection():
    e = make_engine()
    e.ingest("person: Meera; int: she drives to Kochi every weekend")
    assert e.search_notes("who is driving to kochi", 3)
    assert e.search_notes("DRIVE", 3)


def test_words_the_user_took_back_never_speak_for_them_again():
    """An edited message: the replaced words are gone from both the answer and
    the search. A corrected one (every fact retired): gone from the answer —
    the user said otherwise since — still found by a search of what they said."""
    m = _Model()
    e = make_engine(extractor=m.ex)
    m.answers["moving to Pune in March, the flat is in Baner"] = {
        "entities": _ents(("Pune", "place")), "facts": [
            {"person": "user", "text": "moving to Pune in March", "category": "evt"}]}
    e.defer_or_ingest("moving to Pune in March, the flat is in Baner",
                      request=ClientRequest.of("chat:1", "notes", "a"))
    m.answers["moving to Pune in March, the flat is in Aundh"] = {
        "entities": _ents(("Pune", "place")), "facts": [
            {"person": "user", "text": "moving to Pune in March", "category": "evt"}]}
    e.defer_or_ingest("moving to Pune in March, the flat is in Aundh",
                      request=ClientRequest.of("chat:1:e1", "notes", "b"),
                      revises="chat:1")
    s = Synthesizer(e, None)
    ctx = s.context("which area is the flat in?", [])
    assert "Aundh" in ctx and "Baner" not in ctx
    assert [r["snippet"] for r in e.search_notes("baner", 5)] == []
    # a note whose every fact was retired: not the user's word any more
    m.says(e, "Kiran's wedding is in Goa, the venue is Taj Fort Aguada", {
        "entities": _ents(("Kiran", "person")), "facts": [
            {"person": "Kiran", "text": "wedding in Goa", "category": "evt"}]})
    fid = e.con.execute("SELECT id FROM fact WHERE text='wedding in Goa'").fetchone()[0]
    e.supersede_fact(fid)
    assert "Aguada" not in s.context("what is the wedding venue?", [])
    assert e.search_notes("aguada", 5)


def test_a_search_is_one_tenants_words_and_hostile_input_is_just_words():
    m = _Model()
    a = make_engine("alice", extractor=m.ex)
    b = make_engine("bob", extractor=m.ex)
    m.says(a, "the locker code is 4471, don't tell anyone", {"entities": [],
           "facts": [{"person": "user", "text": "has a locker", "category": "pre"}]})
    assert b.search_notes("locker code", 5) == []
    assert "4471" not in Synthesizer(b, None).context("what's the locker code?", [])
    for q in ['"', "it's", "NEAR(locker", "locker*", "-code", "a OR", ")(", "",
              "   ", "?", "locker AND", "^code", "locker:code", "😀"]:
        a.search_notes(q, 5)                               # never an FTS error
    assert a.search_notes("LOCKER code!!", 5)


def test_erasure_and_restore_keep_the_search_index_honest(tmp_path):
    m = _Model()
    e = make_engine(extractor=m.ex)
    m.says(e, "the spare key is under the blue flowerpot", {"entities": [],
           "facts": [{"person": "user", "text": "has a spare key", "category": "pre"}]})
    dump = e.export()
    e.clear()
    assert e.search_notes("flowerpot", 5) == []
    m.says(e, "bought a new umbrella", {"entities": [], "facts": [
        {"person": "user", "text": "bought umbrella", "category": "evt"}]})
    assert e.search_notes("flowerpot", 5) == []          # a reused rowid: no ghost
    e.import_graph(e.prepare_import(dump))
    assert e.search_notes("flowerpot", 5)
    assert e.search_notes("umbrella", 5) == []           # replaced, not merged


def test_the_search_reads_by_index():
    e = make_engine()
    for i in range(30):
        e.ingest(f"person: P{i}; int: likes kites number {i}")
    plans = []
    e.con.set_trace_callback(lambda sql: plans.append(sql)
                             if "note_fts MATCH" in sql else None)
    e.search_notes("kites", 3, current=True)
    e.con.set_trace_callback(None)
    (sql,) = plans                         # the statement as run, values bound
    detail = " | ".join(r[3] for r in e.con.execute("EXPLAIN QUERY PLAN " + sql))
    scans = [step for step in detail.split(" | ") if step.startswith("SCAN")]
    assert scans == ["SCAN note_fts VIRTUAL TABLE INDEX 0:M1"]   # the index itself
    assert "note_revises" in detail and "fact_source_note" in detail


def test_an_older_file_gains_note_search_over_the_notes_it_holds(tmp_path,
                                                                monkeypatch):
    from relation_os.extract import RuleExtractor
    from tests.conftest import V1Engine
    from tests.test_migrations import _shape
    path = str(tmp_path / "v13.db")
    con, tids = v1_database(path, users=("7",))
    V1Engine(con, RuleExtractor(), tids["7"]).ingest(
        "person: Arjun; int: photography; he drives a blue Tesla now")
    con.close()
    monkeypatch.setattr(db, "MIGRATIONS",
                        tuple(m for m in db.MIGRATIONS if m.version <= 13))
    monkeypatch.setattr(db, "SCHEMA_VERSION", 13)
    db.upgrade_file(path)
    monkeypatch.undo()
    db.upgrade_file(path)
    con = db.connect(path)
    e = Engine(con, RuleExtractor(), tids["7"])
    (hit,) = e.search_notes("tesla", 5)
    assert "blue Tesla" in hit["snippet"]
    assert _shape(con) == _shape(db.connect(":memory:"))
    e.ingest("person: Meera; int: kites")
    assert e.search_notes("kites", 5)                    # the trigger is live


def test_the_bot_searches_and_a_bare_search_shows_its_usage(tmp_path, monkeypatch):
    c = _done_server(tmp_path, monkeypatch, {
        "met arjun, he drives a blue tesla now": {
            "entities": _ents(("Arjun", "person")), "facts": [
                {"person": "Arjun", "text": "met today", "category": "evt"}]}})
    bot = _bot_on(c, monkeypatch)
    msg = {"from": {"id": 7}, "chat": {"id": 7}, "message_id": 1}
    bot.route(7, {**msg, "text": "met arjun, he drives a blue tesla now"})
    out = bot.route(7, {**msg, "message_id": 2, "text": "/search tesla"})
    assert out.startswith("🔎 ") and "blue tesla" in out
    assert "nothing you said" in bot.route(7, {**msg, "message_id": 3,
                                                "text": "/search zeppelin"})
    assert "usage" in bot.route(7, {**msg, "message_id": 4, "text": "/search"})
    r = c.get("/v1/notes", params={"q": "tesla", "limit": 500},
              headers=tenant_headers(7)).json()
    assert len(r["notes"]) == 1 and r["more"] is False
    assert set(r["notes"][0]) == {"id", "saved", "ago", "snippet"}


# ---- a series' anchor faces licensing even when it lies in the past ------
# Live (Gemini, 2026-12-21, a Monday): "sprint review every other friday at
# 4pm" came back fortnightly from 2025-12-25 — a Thursday a year back. B5 kept
# it as an inert past date, but every future occurrence is computed from a
# series' anchor: the review would have been pushed every other Thursday.

_MON = dict(y=2026, m=12, d=21)                   # a Monday


@pytest.mark.parametrize("said, rule, anchor, kept", [
    # the live answer, replayed: re-anchored on the Friday the user named
    ("sprint review every other friday at 4pm", "fortnightly", "2025-12-25",
     ("2026-12-25", "fortnightly")),
    # a past anchor in phase with a named day stands (rent on this month's 1st)
    ("rent is due on the 1st of every month", "monthly", "2026-12-01",
     ("2026-12-01", "monthly")),
    ("call amma every sunday at 7pm", "weekly", "2026-12-20",
     ("2026-12-20", "weekly")),
    # a weekday the user never named is the model's guess: no routine to push
    ("gym every week at 7pm", "weekly", "2026-12-15", (None, None)),
    # a daily routine's anchor says nothing: it starts the day it was told
    ("meds every day at 9am", "daily", "2025-06-02", ("2026-12-21", "daily")),
])
def test_a_series_anchor_must_fall_in_phase_with_a_day_the_user_named(
        said, rule, anchor, kept):
    ts = _ts(_MON["y"], _MON["m"], _MON["d"], 9, 30)
    ext = Extraction(facts=[FactOut("user", said, "evt", anchor, is_loop=True,
                                    event_time="16:00", recurrence=rule)])
    normalize_extraction(ext, said, ts, UTC)
    assert (ext.facts[0].event_date, ext.facts[0].recurrence) == kept


def test_a_one_shot_past_date_is_still_an_inert_recollection():
    ts = _ts(2026, 12, 21, 9, 30)
    ext = Extraction(facts=[FactOut("Arjun", "met at a conference", "evt",
                                    "2025-03-04")])
    normalize_extraction(ext, "met Arjun at a conference once", ts, UTC)
    assert ext.facts[0].event_date == "2025-03-04"


def test_a_note_snippet_keeps_the_detail_after_the_question_words():
    # Live: "what's arjun's dog called?" got a snippet ending "…is called…":
    # the question's words spanned the 24-word window and FTS5 cut the one
    # word that answered it.
    e = make_engine("snip")
    e.ingest("met Arjun at the lake today, he's big into photography. random "
             "but he drives a blue Tesla now and his dog is called Bruno")
    [hit] = e.search_notes("what's arjun's dog called?", 1)
    assert "Bruno" in hit["snippet"]


# ============ the calendar keeper: the week ahead, and what was really done ====
# A routine's history must say what the USER did: a delivered reminder is not a
# done, a snooze is a move, a day before the routine was told never existed.
# The week view lists every occurrence (a daily one each day, a birthday on its
# day), never a touch, never a moved occurrence twice. Both read one occurrence
# arithmetic and one bounded ledger read.

from relation_os.engine import AGENDA_MAX_DAYS, SETTLED_BY  # noqa: E402


def _first_due(told, clock):
    """The day a timed routine is first due: told after its minute = tomorrow."""
    hh, mm = map(int, clock.split(":"))
    at = dt.datetime.combine(told.date(), dt.time(hh, mm), told.tzinfo)
    return told.date() + dt.timedelta(days=1 if at <= told else 0)


@pytest.mark.parametrize("seed", range(3))
@pytest.mark.parametrize("kind", sorted(_ROUTINES))
def test_a_routines_history_counts_the_users_taps_and_nothing_else(kind, seed):
    e, _, fid, anchor, told, rule, clock, _ = _routine(kind, seed)
    rng = random.Random(f"history:{kind}:{seed}")
    zone, span = told.tzinfo, 21
    first = _first_due(told, clock)
    _poll(e, told, 72)                         # pushes delivered and acked: no done
    end = told.date() + dt.timedelta(days=span)
    tapped = set()
    d = told.date()
    while d < end:
        if _occurs(rule, anchor, d) and d >= first and rng.random() < 0.5:
            at = dt.datetime.combine(d, dt.time(rng.randint(10, 20), 5), zone)
            e.resolve_loop(fid, now=at.timestamp())
            e.resolve_loop(fid, now=at.timestamp() + 60)          # a double tap
            tapped.add(d)
        d += dt.timedelta(days=1)
    now = dt.datetime.combine(end, dt.time(8, 0), zone).timestamp()
    [r] = [x for x in e.routines(AGENDA_MAX_DAYS, now=now) if x["fact_id"] == fid]
    for cell in r["days"]:
        day = dt.date.fromisoformat(cell["date"])
        due = _occurs(rule, anchor, day) and day >= first
        want = (None if not due else "done" if day in tapped
                else "open" if day == end else "missed")
        assert cell["state"] == want, (cell, kind, seed)
    assert r["done"] == sum(c["state"] == "done" for c in r["days"])
    assert r["due"] == sum(c["state"] is not None for c in r["days"])
    assert r["repeat"] and r["days"][-1]["date"] == end.isoformat()
    nxt = end + dt.timedelta(days=1)
    while not _occurs(rule, anchor, nxt):
        nxt += dt.timedelta(days=1)
    assert r["next"]["date"] == nxt.isoformat()


def test_paid_late_counts_for_the_first_and_paid_early_settles_it():
    e, _, fid, anchor, told, rule, clock, _ = _routine("tenant", 0)
    zone = told.tzinfo
    due = anchor if anchor >= _first_due(told, clock) else _first_of_month(
        anchor + dt.timedelta(days=1))
    late = dt.datetime.combine(due + dt.timedelta(days=2), dt.time(19), zone)
    e.resolve_loop(fid, now=late.timestamp())
    [r] = e.routines(7, now=late.timestamp())
    assert r["last"] == {"date": due.isoformat(), "label": r["last"]["label"],
                         "when": "2d ago", "done": True}
    # early for next month: settled, so never pushed — and done, not "moved"
    nxt = _first_of_month(due + dt.timedelta(days=1))
    early = dt.datetime.combine(nxt - dt.timedelta(days=3), dt.time(19), zone)
    e.resolve_loop(fid, now=early.timestamp())
    pushed, _ = _poll(e, early, 24 * 4)
    assert (fid, nxt.isoformat()) not in [(f, d) for f, d, _ in pushed]
    on = dt.datetime.combine(nxt, dt.time(12), zone).timestamp()
    [r] = e.routines(7, now=on)
    assert r["days"][-1]["state"] == "done"


def test_a_done_tap_for_a_day_before_the_routine_was_told_records_nothing():
    e, _, fid, anchor, told, rule, clock, _ = _routine("tenant", 1)
    before = told + dt.timedelta(minutes=5)     # nearest 1st may precede the telling
    e.resolve_loop(fid, now=before.timestamp())
    rows = e.con.execute("SELECT sent_date FROM notification_log WHERE "
                         "reason='done'").fetchall()
    first = _first_due(told, clock)
    assert all(r[0] >= first.isoformat() for r in rows)


def test_a_snoozed_occurrence_is_moved_in_the_history_and_once_in_the_week():
    e, _, fid, anchor, told, rule, clock, _ = _routine("pill_taker", 2)
    zone = told.tzinfo
    day = _first_due(told, clock) + dt.timedelta(days=1)
    at = dt.datetime.combine(day, dt.time(9, 5), zone)
    moved = e.snooze_fact(fid, "tomorrow", now=at.timestamp())
    week = e.agenda(3, day, now=at.timestamp())
    mine = [(o["fact_id"], o["date"]) for o in week if "BP" in o["text"]]
    nxt = (day + dt.timedelta(days=1)).isoformat()
    assert mine == [(moved["fact_id"], nxt),
                    (fid, (day + dt.timedelta(days=2)).isoformat())]
    later = dt.datetime.combine(day + dt.timedelta(days=2), dt.time(12), zone)
    [r] = e.routines(3, now=later.timestamp())
    assert [c["state"] for c in r["days"]] == ["moved", "moved", "open"]


def test_the_week_lists_every_occurrence_and_nothing_that_is_not_ahead():
    e = make_engine()
    e.tz_name = "Asia/Kolkata"
    zone = zoneinfo.ZoneInfo("Asia/Kolkata")
    told = dt.datetime(2027, 3, 8, 7, 0, tzinfo=zone)          # a Monday
    for text in [
        "person: user; loop: take BP meds @2027-03-08 09:00 !daily",
        "person: Leena; fam: birthday @1997-03-12 !yearly",
        "person: Amma; loop: call Amma @2027-03-14 19:00 !weekly",
        "person: Mom; hea: dentist @2027-03-12 16:00",
        "person: user; loop: return tripod @2027-03-20",            # past the week
        "person: user; loop: book cab @2027-03-10",
        "person: Arjun; met: coffee @2027-03-08",                   # a touch
    ]:
        e.defer_or_ingest(text, prepared=e.prepare_note(text, told.timestamp()))
    cab = e.con.execute("SELECT id FROM fact WHERE text='book cab'").fetchone()[0]
    e.resolve_loop(cab, now=told.timestamp())                    # done: gone
    other = make_engine("stranger")
    z = "person: Zed; loop: zed thing @2027-03-09"
    other.defer_or_ingest(z, prepared=other.prepare_note(z, told.timestamp()))
    week = e.agenda(7, now=told.timestamp())
    got = [(o["date"], o["text"]) for o in week]
    meds = [("2027-03-%02d" % d, "take BP meds") for d in range(8, 15)]
    want = sorted(meds + [("2027-03-12", "birthday"), ("2027-03-12", "dentist"),
                          ("2027-03-14", "call Amma")])
    assert sorted(got) == want
    assert [o["date"] for o in week] == sorted(o["date"] for o in week)
    bday = next(o for o in week if o["text"] == "birthday")
    assert (bday["label"], bday["repeat"], bday["when"], bday["done"]) == (
        "Fri 12 Mar", "yearly on 12 Mar", "in 4d", None)
    first = week[0]
    assert (first["time"], first["repeat"], first["done"], first["when"]) == (
        "09:00", "daily", False, "today")
    with pytest.raises(ValueError):
        e.agenda(AGENDA_MAX_DAYS + 1)


def test_done_history_survives_a_restore_and_a_wipe_takes_it():
    e, _, fid, anchor, told, rule, clock, _ = _routine("pill_taker", 0)
    zone = told.tzinfo
    first = _first_due(told, clock)
    for i in (0, 2):
        at = dt.datetime.combine(first + dt.timedelta(days=i), dt.time(10), zone)
        e.resolve_loop(fid, now=at.timestamp())
    now = dt.datetime.combine(first + dt.timedelta(days=3), dt.time(8), zone)
    before = [c["state"] for c in e.routines(4, now=now.timestamp())[0]["days"]]
    assert before == ["done", "missed", "done", "open"]
    dump = e.export()
    assert len(dump["done"]) == 2
    e2 = make_engine("restorer")
    e2.tz_name = e.tz_name
    e2.import_graph(e2.prepare_import(copy.deepcopy(dump)))
    after = [c["state"] for c in e2.routines(4, now=now.timestamp())[0]["days"]]
    assert after == before
    bad = copy.deepcopy(dump)
    bad["done"][0]["date"] = "someday"
    with pytest.raises(ValueError, match="done"):
        e2.import_graph(e2.prepare_import(bad))
    bad["done"][0] = {"fact_id": 999999, "date": first.isoformat()}
    with pytest.raises(ValueError, match="fact id"):
        e2.import_graph(e2.prepare_import(bad))
    e2.clear()
    assert e2.routines(4, now=now.timestamp()) == []
    assert e2.export()["done"] == []


def test_the_calendar_reads_seek_their_indexes():
    """The marks are one seek of notification_once bounded by day (a daily
    routine's years of rows are never read for one week); the routines and
    the week read dated facts on fact_dated, never the tenant's facts."""
    e = make_engine()
    e.ingest("person: user; loop: take BP meds @2027-03-08 09:00 !daily")
    for i in range(30):
        e.ingest(f"person: P{i}; int: likes thing {i}")
    sql: list[str] = []
    e.con.set_trace_callback(sql.append)
    try:
        e.routines(7)
        e.agenda(7)
    finally:
        e.con.set_trace_callback(None)
    plans = {s: " | ".join(r[3] for r in e.con.execute("EXPLAIN QUERY PLAN " + s))
             for s in sql if s.lstrip().upper().startswith("SELECT")}
    marks = [p for s, p in plans.items() if "notification_log" in s]
    assert marks and all("notification_once" in p and "sent_date>" in p
                         for p in marks), marks
    facts = [p for s, p in plans.items() if "FROM fact f" in s]
    assert facts and all("fact_dated" in p for p in facts), facts
    assert set(SETTLED_BY) == {"reminder", "done", "moved"}


def test_the_calendar_routes_are_reads_scoped_to_the_caller(tmp_path):
    c = _client(tmp_path)
    h, other = tenant_headers(31), tenant_headers(32)
    today = c.get("/v1/routines", headers=h).json()
    assert today == {"routines": []}
    r = c.post("/v1/notes", headers=h,
               json={"text": "person: user; loop: water plants !daily"})
    assert r.status_code == 200
    r = c.post("/v1/notes", headers=h,
               json={"text": "person: user; loop: send report @2099-01-01"})
    week = c.get("/v1/agenda", headers=h).json()
    assert week["end"] > week["start"] and week["items"]
    assert all(o["text"] == "water plants" for o in week["items"])
    assert len(week["items"]) == 7                  # a daily routine, each day
    fid = week["items"][0]["fact_id"]
    assert c.post(f"/v1/loops/{fid}/resolve", headers=h, json={}).status_code == 200
    [r] = c.get("/v1/routines?days=3", headers=h).json()["routines"]
    assert [x["state"] for x in r["days"]][-1] == "done"
    assert c.get("/v1/routines", headers=other).json() == {"routines": []}
    assert c.get("/v1/agenda", headers=other).json()["items"] == []
    far = c.get("/v1/agenda?start=2098-12-29&days=7", headers=h).json()
    assert "send report" in [o["text"] for o in far["items"]]
    assert c.get("/v1/agenda?start=soon", headers=h).status_code == 422
    assert c.get(f"/v1/agenda?days={AGENDA_MAX_DAYS + 1}", headers=h).status_code == 422
    assert c.get("/v1/routines?days=0", headers=h).status_code == 422


# ---- the calendar in the chat and on the page: /week, /routines, the views.
# Both clients render the server's labels and counts (no date is computed on
# the client), and a done tap is the reminder push's own `d:` route.

def _chips(reply, kind=None):
    """A reply's callback data; `kind` keeps one callback (`"d"`, `"wk"`)."""
    return [b["callback_data"] for row in (getattr(reply, "buttons", None) or [])
            for b in row if kind is None or b["callback_data"].split(":")[0] == kind]


def test_the_bot_week_shows_every_day_and_offers_done_only_where_a_tap_means_it(
        tmp_path, monkeypatch):
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    soon = (dt.date.today() + dt.timedelta(days=2)).isoformat()
    bot.handle(7, "person: user; loop: water plants !daily", 7)
    bot.handle(7, f"person: user; loop: send report @{soon}", 7)
    week = bot.handle(7, "/week", 7)
    assert week.text.count("📅") == 7                # a header per day
    assert week.text.count("water plants") == 7      # a daily routine, each day
    assert week.text.count("send report") == 1 and "🔁 daily" in week.text
    ids = {f["text"]: f["fact_id"] for f in
           c.get("/v1/facts", headers={"X-User-Id": "telegram:7"}).json()["facts"]}
    # the routine's later days carry no chip: a tap settles TODAY's occurrence
    assert sorted(_chips(week, "d")) == sorted([f"d:{ids['water plants']}",
                                           f"d:{ids['send report']}"])
    tap = {"id": "q", "from": {"id": 7}, "data": f"d:{ids['water plants']}"}
    assert bot.handle_callback(tap).startswith("✅ done — next")
    again = bot.handle(7, "/week", 7)
    assert _chips(again, "d") == [f"d:{ids['send report']}"]
    assert "✅ [me] water plants" in again.text      # today's, ticked off


def test_the_bot_routines_show_the_strip_and_a_chip_for_today_alone(
        tmp_path, monkeypatch):
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    assert "no repeating to-dos yet" in bot.handle(7, "/routines", 7)
    bot.handle(7, "person: user; loop: water plants !daily", 7)
    r = bot.handle(7, "/routines", 7)
    fid = int(_chips(r)[0][2:])
    assert _chips(r) == [f"d:{fid}"]
    assert "······○" in r.text and "done 0 of 1" in r.text   # told today
    bot.handle_callback({"id": "q", "from": {"id": 7}, "data": f"d:{fid}"})
    done = bot.handle(7, "/routines", 7)
    assert "······✅" in done and "done 1 of 1" in done      # no chip: a str
    assert bot.handle(8, "/routines", 8).startswith("🔁 no repeating")  # tenant


def test_the_bot_week_span_is_clamped_and_junk_is_the_default(tmp_path, monkeypatch):
    from relation_os import telegram_bot as tb
    assert tb.WEEK_MAX_DAYS == AGENDA_MAX_DAYS       # the server's ceiling
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    assert "nothing on your calendar" in bot.handle(7, "/week", 7).text
    bot.handle(7, "person: user; loop: water plants !daily", 7)
    assert bot.handle(7, "/week 999", 7).text.count("📅") == AGENDA_MAX_DAYS
    assert bot.handle(7, "/week 2", 7).text.count("📅") == 2
    assert bot.handle(7, "/week soon", 7).text.count("📅") == tb.WEEK_DAYS
    assert "/week" in tb._HELP_TEXT and "/routines" in tb._HELP_TEXT


def test_the_page_reads_the_week_and_the_routines():
    from relation_os import miniapp
    js = (miniapp.STATIC_DIR / "app.js").read_text()
    assert '"/agenda?days=7"' in js and '"/routines"' in js
    assert "week, routines" in js                    # both are views
    # a done is the one loop route, offered on a one-shot or today's occurrence
    assert "/loops/${factId}/resolve" in js and "o.date === r.today" in js
    assert 'go("week")' in js and 'go("routines")' in js   # reached from Today
    assert ".strip" in (miniapp.STATIC_DIR / "app.css").read_text()


# ============ the Telegram users: whole conversations, chip taps and all =====
# Each persona is a person typing into the real bot (`Bot.route`, real Telegram
# updates with message ids and edits) against the real server; the model is
# scripted — `_Model` answers each message with the JSON a correct model
# returns, so the real parse, boundary, resolver and writers all run. What is
# checked is what the user sees (replies, buttons) and what the graph holds.
# These are the manual Telegram walkthrough, run on every commit.

class _Chat:
    """One Telegram chat with the bot. `say` sends a message (registering the
    model's answer for it), `tap` presses a button of the last reply, `edit`
    edits an earlier message."""

    def __init__(self, tmp_path, monkeypatch, uid=7, chat=None, c=None, m=None):
        import relation_os.config as cfg_mod
        from relation_os import telegram_bot as tb
        self.m = m or _Model()
        if c is None:
            monkeypatch.setattr(cfg_mod, "build_extractor", lambda cfg: self.m.ex)
            c = _client(tmp_path)
        self.c, self.uid, self.chat = c, uid, chat or uid
        self.bot = _bot_on(c, monkeypatch)
        self.route = lambda chat_id, msg: tb.Bot.route(self.bot, chat_id, msg)
        self.mid, self.last, self.sent = 0, None, {}

    def say(self, text, answer=None):
        if answer is not None:
            self.m.answers[text.strip()] = answer
        self.mid += 1
        self.sent[self.mid] = text
        self.last = self.route(self.chat, _msg(self.mid, text, uid=self.uid))
        return _text(self.last)

    def edit(self, mid, text, answer=None, when=2000):
        if answer is not None:
            self.m.answers[text.strip()] = answer
        self.last = self.route(self.chat, _msg(mid, text, edit_date=when + mid,
                                               uid=self.uid))
        return _text(self.last)

    def buttons(self, kind=None):
        """The last reply's buttons; `kind` keeps one callback (`"d"`, `"wk"`)."""
        return [b for row in (getattr(self.last, "buttons", None) or [])
                for b in row if kind is None or b["callback_data"].split(":")[0] == kind]

    def tap(self, label):
        """Press the button whose label contains `label` (exactly one)."""
        [b] = [b for b in self.buttons() if label in b["text"]]
        self.last = self.bot.handle_callback(
            {"id": "cb", "from": {"id": self.uid}, "data": b["callback_data"],
             "message": {"message_id": self.mid, "chat": {"id": self.chat}}})
        return _text(self.last)

    def graph(self):
        """(name, kind) of every entity, and (a, relation, b) of active edges."""
        dump = self.c.get("/v1/export", headers={"X-User-Id": f"telegram:{self.uid}"}).json()
        names = {e["id"]: e["canonical_name"] for e in dump["entities"]}
        return ([(e["canonical_name"], e["kind"]) for e in dump["entities"]
                 if e["kind"] != "self"],
                {(names[x["entity_a"]], x["relation"], names[x["entity_b"]])
                 for x in dump["edges"] if x["status"] == "active"})

    def facts(self):
        dump = self.c.get("/v1/export", headers={"X-User-Id": f"telegram:{self.uid}"}).json()
        return [f for f in dump["facts"] if f["status"] == "active"]


_TG_TZ = "Asia/Kolkata"          # every Telegram persona sets this zone first


def _today():
    return dt.datetime.now(zoneinfo.ZoneInfo(_TG_TZ)).date()


def _day(n=0):
    return (_today() + dt.timedelta(days=n)).isoformat()


def test_ravi_dumps_his_life_into_the_chat(tmp_path, monkeypatch):
    """The manual walkthrough, message for message: messy notes, a namesake,
    a pronoun, the Voicestack spelling trap, a correction, an edit, routines,
    the week, a finish in passing and the commands a user fumbles."""
    u = _Chat(tmp_path, monkeypatch)
    assert "timezone" in u.say("/timezone Asia/Kolkata")
    r = u.say("met arjun at the zoho meetup, his daughter got into med school!!", {
        "entities": _ents(("Arjun", "person"), ("Zoho", "org")),
        "facts": [{"person": "Arjun", "text": "daughter got into med school",
                   "category": "fam"},
                  {"person": "Arjun", "text": "met at the Zoho meetup",
                   "category": "evt", "interaction": "met"}],
        "edges": [{"a": "Arjun", "relation": "works_at", "b": "Zoho"}]})
    assert "med school" in r
    r = u.say("working currently at voicestack. Voicestack is situated in "
              "technopark phase 3 (trivandrum)", {
        "entities": _ents(("Voicestack", "org"), ("Technopark Phase 3", "place"),
                          ("Trivandrum", "place")),
        "edges": [{"a": "user", "relation": "works_at", "b": "voicestack"},
                  {"a": "Voicestack", "relation": "located_in",
                   "b": "Technopark Phase 3"},
                  {"a": "Technopark Phase 3", "relation": "located_in",
                   "b": "Trivandrum"}]})
    names, edges = u.graph()
    assert sorted(n for n, _ in names if n.lower() == "voicestack") == ["Voicestack"]
    assert ("Voicestack", "org") in names and ("Trivandrum", "place") in names
    assert ("me", "works_at", "Voicestack") in edges

    # a second Arjun: asked, never guessed — "someone else" creates him
    r = u.say("met another Arjun today, he's a photographer", {
        "entities": [{"mention": "Arjun", "kind": "person", "new": True}],
        "facts": [{"person": "Arjun", "text": "is a photographer",
                   "category": "wrk"}]})
    assert "Arjun" in r and u.buttons()
    u.tap("someone else")
    assert [n for n, _ in u.graph()[0]].count("Arjun") == 2
    # a bare "arjun" now asks which one — on a note and on a read alike
    r = u.say("arjun's knee surgery is on the 3rd", {
        "entities": _ents(("Arjun", "person")),
        "facts": [{"person": "Arjun", "text": "knee surgery", "category": "hea",
                   "event_date": _next_3rd()}]})
    assert "Which Arjun" in r
    u.tap("Zoho")
    surgery = [f for f in u.facts() if f["text"] == "knee surgery"]
    assert surgery and surgery[0]["event_date"] == _next_3rd()
    assert "which arjun" in u.say("/facts arjun").lower()

    # a pronoun lands on whoever was just named, never on a node called "she"
    u.say("Priya is my cousin", {
        "entities": _ents(("Priya", "person")),
        "edges": [{"a": "Priya", "relation": "cousin", "b": "user"}]})
    u.say("she just started a bakery", {
        "entities": _ents(("she", "person")),
        "facts": [{"person": "she", "text": "started a bakery", "category": "wrk"}]})
    assert not [n for n, _ in u.graph()[0] if n.lower() == "she"]
    assert any(f["text"] == "started a bakery" for f in u.facts())

    # a typo edited away: the edit replaces what the original saved
    u.say("Meera likes chss", {"entities": _ents(("Meera", "person")),
                               "facts": [{"person": "Meera", "text": "likes chss",
                                          "category": "int"}]})
    typo = u.mid
    r = u.edit(typo, "Meera likes chess", {
        "entities": _ents(("Meera", "person")),
        "facts": [{"person": "Meera", "text": "likes chess", "category": "int"}]})
    assert "updated" in r
    texts = [f["text"] for f in u.facts()]
    assert "likes chess" in texts and "likes chss" not in texts

    # routines and the calendar
    u.say("take my vitamins every day at 9am", {
        "entities": [], "open_loops": [{"person": "user", "text": "take vitamins",
                                        "event_time": "09:00",
                                        "recurrence": "daily"}]})
    u.say("remind me to buy a gift for Priya on the 3rd", {
        "entities": _ents(("Priya", "person")),
        "open_loops": [{"person": "user", "text": "buy a gift for Priya",
                        "event_date": _next_3rd()}]})
    u.say("water the plants every day", {
        "entities": [], "open_loops": [{"person": "user", "text": "water the plants",
                                        "recurrence": "daily"}]})
    week = u.say("/week")
    # a routine told after its minute starts tomorrow; an untimed one today
    late = dt.datetime.now(zoneinfo.ZoneInfo(_TG_TZ)).strftime("%H:%M") >= "09:00"
    assert week.count("take vitamins") == (6 if late else 7)
    assert week.count("water the plants") == 7
    assert ("buy a gift for Priya" in week) == (_next_3rd() <= _day(6))
    assert [b["text"] for b in u.buttons() if "plants" in b["text"]] == [
        "✅ water the plants"]                           # today's only
    assert u.tap("plants").startswith("✅ done — next")
    routines = u.say("/routines")
    assert "done 1 of 1" in routines
    # before its minute, today's vitamins are still open; the plants are done
    assert [b["text"] for b in u.buttons()] == (
        [] if late else ["✅ take vitamins — today"])

    # finishing the gift in passing: offered, closed only by the tap
    r = u.say("bought Priya's gift finally", {
        "entities": _ents(("Priya", "person")),
        "facts": [{"person": "Priya", "text": "bought her gift", "category": "evt",
                   "done": True}]})
    assert "does that finish" in r
    assert any(f["text"] == "buy a gift for Priya" for f in u.facts())
    u.tap("gift")
    assert not any(f["text"] == "buy a gift for Priya" for f in u.facts())

    # the commands a user fumbles
    assert u.say("/brief").startswith("ℹ️ usage: /brief")
    assert u.say("/merge 3").startswith("ℹ️ usage")
    assert "I don't know /foo" in u.say("/foo")
    assert u.say("/week@relationos_bot").count("📅") == 7
    assert "graph is empty" not in u.say("/entities")


def _next_3rd():
    """The next 3rd of a month after today — "on the 3rd"."""
    d = _today() + dt.timedelta(days=1)
    while d.day != 3:
        d += dt.timedelta(days=1)
    return d.isoformat()


def test_aisha_the_student_types_hinglish(tmp_path, monkeypatch):
    """Code-switched days and clocks: the model reads "kal"/"parso"/"5 baje"
    onto the listed dates — the boundary must keep what it read (it used to
    license English phrases only, so every one of these lost its date)."""
    u = _Chat(tmp_path, monkeypatch)
    u.say(f"/timezone {_TG_TZ}")
    u.say("kal maths ka exam hai 10 baje, padhai karni hai", {
        "entities": [], "facts": [{"person": "user", "text": "maths exam",
                                   "category": "evt", "event_date": _day(1),
                                   "event_time": "10:00"}],
        "open_loops": [{"person": "user", "text": "study for maths exam"}]})
    u.say("parso Riya ka birthday hai yaar, gift lena hai", {
        "entities": _ents(("Riya", "person")),
        "facts": [{"person": "Riya", "text": "birthday", "category": "evt",
                   "event_date": _day(2), "recurrence": "yearly"}],
        "open_loops": [{"person": "user", "text": "buy a gift for Riya",
                        "event_date": _day(2)}]})
    monday = _today() + dt.timedelta(days=(7 - _today().weekday()) % 7)
    u.say("har monday physics tuition hai 5 baje", {
        "entities": [], "facts": [{"person": "user", "text": "physics tuition",
                                   "category": "evt", "event_date": monday.isoformat(),
                                   "event_time": "17:00", "recurrence": "weekly"}]})
    by = {f["text"]: f for f in u.facts()}
    assert (by["maths exam"]["event_date"], by["maths exam"]["event_time"]) == (
        _day(1), "10:00")
    assert (by["birthday"]["event_date"], by["birthday"]["recurrence"]) == (
        _day(2), "yearly")
    assert (by["physics tuition"]["event_time"], by["physics tuition"]["recurrence"]) == (
        "17:00", "weekly")
    week = u.say("/week")
    assert "10:00 [me] maths exam" in week and "[Riya] birthday" in week
    assert week.count("physics tuition") == 1 and "17:00" in week
    # a dated to-do is tappable; the exam and tuition (no to-dos) are not, and
    # an undated to-do has no day on a calendar at all
    assert {b["text"] for b in u.buttons("d")} == {"✅ buy a gift for Riya"}
    assert "study for maths exam" not in week
    two = u.say("/week 14")
    assert two.count("physics tuition") == 2
    # an invented date is still refused: nothing in this note names a day
    u.say("Riya loves sketching", {
        "entities": _ents(("Riya", "person")),
        "facts": [{"person": "Riya", "text": "loves sketching", "category": "int",
                   "event_date": _day(5)}]})
    assert {f["text"]: f for f in u.facts()}["loves sketching"]["event_date"] is None


def test_lakshmi_cares_for_her_parents_in_manglish(tmp_path, monkeypatch):
    """A caregiver: Amma and Achan are HER parents (linked to her, never
    loose people), their routines and appointments, a doctor's number, and
    the day's ticks."""
    u = _Chat(tmp_path, monkeypatch)
    u.say(f"/timezone {_TG_TZ}")
    u.say("Achan has a cardiology checkup naale 10 manikku with Dr. Menon", {
        "entities": _ents(("Achan", "person"), ("Dr. Menon", "person")),
        "facts": [{"person": "Achan", "text": "cardiology checkup with Dr. Menon",
                   "category": "hea", "event_date": _day(1), "event_time": "10:00",
                   "participants": ["Dr. Menon"]}]})
    u.say("Dr. Menon's number is 98470 12345", {
        "entities": _ents(("Dr. Menon", "person")),
        "contacts": [{"person": "Dr. Menon", "channel": "phone",
                      "value": "98470 12345"}]})
    u.say("check Amma's sugar every day", {
        "entities": _ents(("Amma", "person")),
        "open_loops": [{"person": "Amma", "text": "check Amma's sugar",
                        "recurrence": "daily"}]})
    u.say("refill Amma's BP tablets", {
        "entities": _ents(("Amma", "person")),
        "open_loops": [{"person": "Amma", "text": "refill Amma's BP tablets"}]})
    names, edges = u.graph()
    assert {("Achan", "parent", "me"), ("Amma", "parent", "me")} <= edges
    assert sorted(n for n, _ in names) == ["Achan", "Amma", "Dr. Menon"]
    checkup = {f["text"]: f for f in u.facts()}["cardiology checkup with Dr. Menon"]
    assert (checkup["event_date"], checkup["event_time"]) == (_day(1), "10:00")
    card = u.say("/facts dr menon")
    assert "98470 12345" in card
    week = u.say("/week 2")
    assert "10:00 [Achan] cardiology checkup" in week
    u.tap("sugar")
    u.say("/week 2")
    # an undated to-do is no calendar entry: /facts lists it, /done closes it
    assert "refill" not in u.say("/week 2")
    [refill] = [f for f in u.facts() if f["text"] == "refill Amma's BP tablets"]
    assert f"#{refill['id']}" in u.say("/facts amma")
    u.say(f"/done {refill['id']}")
    assert "refill" not in u.say("/facts amma")
    r = u.say("/routines")
    assert "check Amma's sugar" in r and "done 1 of 1" in r
    # tomorrow's sugar check has no chip — a tap would settle today's again
    assert [b["text"] for b in (u.say("/week 2") and u.buttons("d"))] == []


def test_vikram_the_networker_keeps_in_touch(tmp_path, monkeypatch):
    """Meetings in passing, a rhythm by command, a circle, the overdue nudge
    with its one-tap call, and a card that says when you last spoke."""
    u = _Chat(tmp_path, monkeypatch)
    u.say(f"/timezone {_TG_TZ}")
    u.say("had coffee with Neha from Freshworks yesterday, she's hiring PMs", {
        "entities": _ents(("Neha", "person"), ("Freshworks", "org")),
        "facts": [{"person": "Neha", "text": "had coffee", "category": "evt",
                   "event_date": _day(-1), "interaction": "met"},
                  {"person": "Neha", "text": "hiring PMs", "category": "wrk"}],
        "edges": [{"a": "Neha", "relation": "works_at", "b": "Freshworks"}]})
    u.say("called Rahul last week about the Series A", {
        "entities": _ents(("Rahul", "person")),
        "facts": [{"person": "Rahul", "text": "called about the Series A",
                   "category": "wrk", "event_date": _day(-7), "interaction": "call"}]})
    card = u.say("/facts neha")
    assert "last touch: met yesterday" in card
    assert "longer than 5 days" in u.say("/every rahul 5d")
    due = u.say("/briefings")
    assert "Rahul" in due and "Neha" not in due        # 7 days > his 5
    assert any(b["callback_data"].startswith("t:") for b in u.buttons())
    u.tap("📞")                                      # called him just now
    assert "Rahul" not in u.say("/briefings")
    r = u.say("/tag Neha, Rahul = clients")
    assert "clients" in r
    names, edges = u.graph()
    assert {("Neha", "member_of", "clients"), ("Rahul", "member_of", "clients")} <= edges
    assert "longer than 2 months" in u.say("/every clients 2m")
    # the same person typed twice in one breath is one person
    u.say("met neha again, she said the PM role is filled", {
        "entities": _ents(("neha", "person")),
        "facts": [{"person": "neha", "text": "PM role is filled", "category": "wrk",
                   "interaction": "met"}]})
    assert [n for n, _ in u.graph()[0]].count("Neha") == 1


def test_maya_runs_the_house(tmp_path, monkeypatch):
    """Bills and help on a schedule: monthly rent on the 1st, a bill on a
    named day, help that comes every weekday — the week and the routines
    count them right whatever day this runs."""
    u = _Chat(tmp_path, monkeypatch)
    u.say(f"/timezone {_TG_TZ}")
    first = _today().replace(day=1)
    first = (first + dt.timedelta(days=32)).replace(day=1)
    u.say("pay rent on the 1st of every month", {
        "entities": [], "open_loops": [{"person": "user", "text": "pay rent",
                                        "event_date": first.isoformat(),
                                        "recurrence": "monthly"}]})
    soon = _today() + dt.timedelta(days=3)
    nth = {1: "st", 2: "nd", 3: "rd"}.get(soon.day % 10 if soon.day not in (11, 12, 13) else 0, "th")
    u.say(f"electricity bill due on the {soon.day}{nth}", {
        "entities": [], "open_loops": [{"person": "user", "text": "pay electricity bill",
                                        "event_date": soon.isoformat()}]})
    u.say("Sunita comes to clean every weekday", {
        "entities": _ents(("Sunita", "person")),
        "facts": [{"person": "Sunita", "text": "comes to clean", "category": "evt",
                   "recurrence": "weekdays"}]})
    by = {f["text"]: f for f in u.facts()}
    assert by["pay rent"]["recurrence"] == "monthly"
    assert by["pay rent"]["event_date"][8:] == "01"
    assert by["pay electricity bill"]["event_date"] == soon.isoformat()
    week = u.say("/week")
    assert week.count("comes to clean") == 5          # any 7 days hold 5 weekdays
    assert "pay electricity bill" in week
    assert ("pay rent" in week) == (first <= _today() + dt.timedelta(days=6))
    r = u.say("/routines")
    assert "pay rent" in r and "monthly on the 1st" in r
    assert "comes to clean" not in r                  # help coming is no to-do


def test_a_family_shares_one_group_chat(tmp_path, monkeypatch):
    """Two people in one group: each has a graph of their own, a command
    tapped with @botname works, a redelivered update saves once, and an
    edited command is not re-run."""
    mom = _Chat(tmp_path, monkeypatch, uid=7, chat=-100)
    son = _Chat(tmp_path, monkeypatch, uid=8, chat=-100, c=mom.c, m=mom.m)
    for u in (mom, son):
        u.say(f"/timezone {_TG_TZ}")
    mom.say("Grandma's birthday is on the 3rd", {
        "entities": _ents(("Grandma", "person")),
        "facts": [{"person": "Grandma", "text": "birthday", "category": "evt",
                   "event_date": _next_3rd(), "recurrence": "yearly"}]})
    son.mid = 50
    son.say("water the plants every day", {
        "entities": [], "open_loops": [{"person": "user", "text": "water the plants",
                                        "recurrence": "daily"}]})
    assert "water the plants" not in mom.say("/week@relationos_bot 31")
    assert "Grandma" not in son.say("/week 31")
    assert "Grandma" in mom.say("/week 31")
    # Telegram redelivers the same update after a timeout: saved once
    again = son.route(-100, _msg(51, "water the plants every day", uid=8))
    assert "water the plants" in _text(again)
    assert [f["text"] for f in son.facts()].count("water the plants") == 1
    # an edited command is not re-run
    son.say("/timezone Europe/London")
    tz_mid = son.mid
    r = son.edit(tz_mid, "/timezone Asia/Dubai")
    assert "send it again" in r.lower() or "again" in r.lower()


@pytest.mark.parametrize("said, days, time_", [
    ("kal Disha ka birthday hai", 1, None),            # Hindi, tomorrow
    ("kal shaam ko milna hai Disha se", 1, "18:00"),   # + a part of the day
    ("parso exam hai", 2, None),
    ("naale Disha de kalyanam 10 manikku", 1, "10:00"),  # Malayalam
    ("Disha വരും നാളെ", 1, None),                       # in its own script
    ("Disha kal आएगी 5 बजे", 1, "17:00"),
    ("naalai Disha meeting", 1, None),                 # Tamil
])
def test_a_code_switched_day_word_licenses_the_day_the_model_read(said, days, time_):
    """The prompt maps kal/parso/naale onto the listed dates; the boundary must
    keep that date — it used to license English phrases only."""
    import time as _t
    from relation_os.extract import (EntityOut, Extraction, FactOut,
                                     normalize_extraction)
    now = _t.time()
    day = (dt.datetime.fromtimestamp(now).date() + dt.timedelta(days=days)).isoformat()
    ext = Extraction(entities=[EntityOut("Disha", "person")], facts=[
        FactOut("Disha", said, "evt", event_date=day, event_time=time_)])
    f = normalize_extraction(ext, said, now, None).facts[0]
    assert (f.event_date, f.event_time) == (day, time_)


def test_a_day_word_licenses_only_the_days_it_names():
    """"kal" is yesterday or tomorrow — never next week; and a note naming no
    day keeps refusing an invented one."""
    import time as _t
    from relation_os.extract import (EntityOut, Extraction, FactOut,
                                     normalize_extraction)
    now = _t.time()
    today = dt.datetime.fromtimestamp(now).date()
    for said, n in (("Disha is lovely", 1), ("Mani said hi", 1),
                    ("raat ko Disha aayi thi", 3)):
        day = (today + dt.timedelta(days=n)).isoformat()
        ext = Extraction(entities=[EntityOut("Disha", "person")], facts=[
            FactOut("Disha", said, "evt", event_date=day, event_time="17:00")])
        f = normalize_extraction(ext, said, now, None).facts[0]
        assert f.event_date is None, said
    # a wrong day beside the one day word the user said is put back on it
    # (B5's repair, now reached by "kal"), its unlicensed time dropped
    ext = Extraction(entities=[EntityOut("Disha", "person")], facts=[
        FactOut("Disha", "kal milte hain", "evt",
                event_date=(today + dt.timedelta(days=5)).isoformat(),
                event_time="17:00")])
    f = normalize_extraction(ext, "kal milte hain", now, None).facts[0]
    assert (f.event_date, f.event_time) == (
        (today + dt.timedelta(days=1)).isoformat(), None)


def test_the_bot_card_shows_how_to_reach_them_and_what_went_between(
        tmp_path, monkeypatch):
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    bot.handle(7, "person: Menon; contact: phone 98470 12345; gift: a shawl", 7)
    card = _text(bot.handle(7, "/facts menon", 7))
    assert "📇 phone: 98470 12345" in card and "🎁 gave Menon a shawl" in card


def test_a_month_with_no_day_is_its_15th_whatever_shape_the_model_used():
    """Live: Gemini answered "shaadi March mein hai" with "2027-03" — the
    month-only shape — and the boundary lost the date the prompt's own rule
    ("a month with no day: day 15") would have kept."""
    import time as _t
    from relation_os.extract import (EntityOut, Extraction, FactOut,
                                     normalize_event, normalize_extraction)
    assert normalize_event("2027-03") == ("2027-03-15", None)
    assert normalize_event(" 2027-3 ") == ("2027-03-15", None)
    assert normalize_event("2027-13") == (None, None)          # no such month
    assert normalize_event("2027-03-04") == ("2027-03-04", None)
    assert normalize_event("March 2027") == (None, None)       # not the shape
    # through the real parse and boundary, Gemini's own answer
    m = _Model()
    e = make_engine(extractor=m.ex)
    year = e.today_date().year + 1
    m.says(e, "Kal Rohit se mila, uski shaadi March mein hai", {
        "entities": _ents(("Rohit", "person")),
        "facts": [{"person": "Rohit", "text": "wedding is in March",
                   "category": "fam", "event_date": f"{year}-03"}]})
    # ... and a month the user never named is still refused
    m.says(e, "Rohit's wedding is soon", {
        "entities": _ents(("Rohit", "person")),
        "facts": [{"person": "Rohit", "text": "wedding is soon",
                   "category": "fam", "event_date": f"{year}-05"}]})
    dates = dict(e.con.execute("SELECT text, event_date FROM fact").fetchall())
    assert dates == {"wedding is in March": f"{year}-03-15", "wedding is soon": None}


def test_the_calendar_lists_the_day_after_tomorrow():
    """Live: "parso Riya ka birthday hai" came back undated every time — the
    prompt listed no value for two days out, and the model is told to copy a
    listed value, never to add. Now it is listed, licensed and a window."""
    import time as _t
    from relation_os.extract import (EntityOut, Extraction, FactOut, date_anchors,
                                     find_window, normalize_extraction)
    now = _t.time()
    today = dt.datetime.fromtimestamp(now).date()
    two = (today + dt.timedelta(days=2)).isoformat()
    back = (today - dt.timedelta(days=2)).isoformat()
    anchors = date_anchors(now)
    assert f"day after tomorrow={two}" in anchors
    assert f"day before yesterday={back}" in anchors
    w = find_window("anything on the day after tomorrow?", today)
    assert (w.start, w.end) == (two, two)          # not tomorrow as well
    w = find_window("tomorrow or the day after tomorrow?", today)
    assert (w.start, w.end) == ((today + dt.timedelta(days=1)).isoformat(), two)
    said = "dinner with Disha the day after tomorrow"
    ext = Extraction(entities=[EntityOut("Disha", "person")], facts=[
        FactOut("Disha", "dinner", "evt", event_date=two)])
    assert normalize_extraction(ext, said, now, None).facts[0].event_date == two


# ---- the week browser: ◀ ▶ through the calendar. The server computes every
# neighbouring span (invariant 11); the bot and the page follow its links.

def _agenda(c, uid=7, **q):
    return c.get("/v1/agenda", params=q, headers={"X-User-Id": f"telegram:{uid}"}).json()


def test_the_agenda_names_its_neighbours_and_walks_back_to_where_it_began(tmp_path):
    c = _client(tmp_path)
    here = _agenda(c)
    today = dt.date.fromisoformat(here["today"])
    assert here["start"] == here["today"] and here["days"] == 7
    assert here["next"] == (today + dt.timedelta(days=7)).isoformat()
    assert here["prev"] == (today - dt.timedelta(days=7)).isoformat()
    assert here["label"].count("–") == 1                   # "Mon 21 Dec – Sun 27 Dec"
    # three steps on, three back: the same span, whatever month or year it crosses
    r = here
    for _ in range(3):
        r = _agenda(c, start=r["next"])
    assert r["today"] == here["today"]                       # today never moves
    for _ in range(3):
        r = _agenda(c, start=r["prev"])
    assert (r["start"], r["end"]) == (here["start"], here["end"])
    # a fortnight steps by a fortnight
    two = _agenda(c, days=14)
    assert two["next"] == (today + dt.timedelta(days=14)).isoformat()
    # the far ends of the calendar are a refusal, never a 500
    h = {"X-User-Id": "telegram:7"}
    for bad in ("9999-12-30", "0001-01-02", "2026-02-30", "next"):
        assert c.get("/v1/agenda", params={"start": bad}, headers=h).status_code == 422


def test_the_planner_browses_ahead_and_finishes_next_weeks_errand_early(
        tmp_path, monkeypatch):
    """Priya plans ahead: a daily routine, a parcel to post in 9 days, Mom's
    birthday in 3 weeks. This week shows none of the later ones; ▶ does."""
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    today = dt.date.fromisoformat(_agenda(c)["today"])
    nine = (today + dt.timedelta(days=9)).isoformat()
    bday = (today + dt.timedelta(days=21)).replace(year=1960).isoformat()
    bot.handle(7, "person: user; loop: water plants !daily", 7)
    bot.handle(7, f"person: user; loop: post the parcel @{nine}", 7)
    bot.handle(7, f"person: Mom; fam: birthday @{bday} !yearly", 7)

    week = bot.handle(7, "/week", 7)
    assert "post the parcel" not in week.text and "birthday" not in week.text
    assert "🗓" not in week.text                       # this week needs no title
    assert _chips(week, "wk") == [f"wk:{(today - dt.timedelta(days=7)).isoformat()}:7",
                                  f"wk:{(today + dt.timedelta(days=7)).isoformat()}:7"]

    nxt = bot.handle_callback({"id": "q", "from": {"id": 7},
                               "data": _chips(week, "wk")[1]})
    assert nxt.text.startswith("🗓 ")                  # browsing names the span
    assert "post the parcel" in nxt.text and nxt.text.count("water plants") == 7
    fid = int(_chips(nxt, "d")[0].split(":")[1])
    # next week's routine days carry no chip — a tap settles TODAY's occurrence,
    # so a chip there would tick off the wrong day. Only the one-shot is offered.
    assert len(_chips(nxt, "d")) == 1
    assert "today" in [b["text"] for row in nxt.buttons for b in row]
    # /week next is the same span as the tap
    assert bot.handle(7, "/week next", 7).text == nxt.text
    # done early: the parcel is posted, and the week no longer lists it
    assert bot.handle_callback({"id": "q", "from": {"id": 7},
                                "data": f"d:{fid}"}).startswith("✅ done")
    assert "post the parcel" not in bot.handle(7, "/week next", 7).text

    # ▶ ▶ ▶: Mom's birthday, on its day of THIS year
    r, label = week, None
    for _ in range(3):
        r = bot.handle_callback({"id": "q", "from": {"id": 7},
                                 "data": _chips(r, "wk")[-1]})
        if "birthday" in r.text:
            label = r.text
    assert label and "[Mom] birthday" in label and "🔁 yearly" in label
    # "today" brings back this week exactly
    back = [b["callback_data"] for row in r.buttons for b in row if b["text"] == "today"]
    assert bot.handle_callback({"id": "q", "from": {"id": 7},
                                "data": back[0]}).text == week.text


def test_the_routine_keeper_looks_back_and_sees_what_was_missed(tmp_path, monkeypatch):
    """Ravi has stretched daily for ten days and ticked it off on two of them.
    Last week shows ✅ on those, ✗ on the rest, nothing before he started."""
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    e = c.app.state.make_engine("telegram:7")
    today = e.today_date()
    began = _dt_noon(today - dt.timedelta(days=10))
    said = "person: user; loop: stretch !daily"
    e.defer_or_ingest(said, prepared=e.prepare_note(said, ts=began))
    fid = e.con.execute("SELECT id FROM fact WHERE text='stretch'").fetchone()[0]
    for back in (6, 3):                      # ticked off on two days last week
        e.resolve_loop(fid, now=_dt_noon(today - dt.timedelta(days=back)))

    last = bot.handle(7, "/week last", 7)
    stretch = [ln for ln in last.text.splitlines() if "stretch" in ln]
    assert len(stretch) == 7
    assert sum(ln.startswith("✅") for ln in stretch) == 2
    assert sum(ln.startswith("✗") for ln in stretch) == 5
    assert _chips(last, "d") == []           # the past is not ticked off from here
    # two weeks back reaches before he started: only the days since
    earlier = bot.handle_callback({"id": "q", "from": {"id": 7},
                                   "data": _chips(last, "wk")[0]})
    assert sum("stretch" in ln for ln in earlier.text.splitlines()) == 7 - 4
    # and this week's past days were missed too, today's still open
    now = bot.handle(7, "/week", 7)
    assert [ln[:2] for ln in now.text.splitlines() if "stretch" in ln][0] == "☐ "


def _dt_noon(day: dt.date) -> float:
    return dt.datetime.combine(day, dt.time(12)).timestamp()


def test_a_fat_finger_browses_with_junk_and_never_breaks_the_week(tmp_path, monkeypatch):
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    from relation_os import telegram_bot as tb
    today = dt.date.fromisoformat(_agenda(c)["today"])
    bot.handle(7, "person: user; loop: water plants !daily", 7)
    # an explicit start, in any order with a span
    jan = (today + dt.timedelta(days=30)).isoformat()
    for cmd in (f"/week {jan}", f"/week 3 {jan}", f"/WEEK {jan} 3"):
        r = bot.handle(7, cmd, 7)
        assert r.text.startswith("🗓 ") and r.text.count("water plants") in (3, 7)
    # /week next 14 steps a fortnight; /week last soon ignores the junk word
    two = bot.handle(7, "/week next 14", 7)
    assert two.text.count("📅") == 14
    assert _chips(two, "wk")[0] == f"wk:{today.isoformat()}:14"
    last = bot.handle(7, "/week last soon", 7)          # told today: last week is empty
    assert "nothing on your calendar" in last.text
    assert _chips(last, "wk")[-1] == f"wk:{today.isoformat()}:7"
    # an impossible date is the server's refusal, phrased — never a crash
    bad = bot.handle(7, "/week 2026-13-40", 7)
    bad = bad if isinstance(bad, str) else bad.text
    assert "error" not in bad.lower() or "date" in bad.lower()
    assert "Traceback" not in bad
    # a hand-crafted or truncated callback reads as the default span
    assert bot.handle_callback({"id": "q", "from": {"id": 7},
                                "data": f"wk:{jan}"}).text.count("📅") == 7
    junk = bot.handle_callback({"id": "q", "from": {"id": 7}, "data": "wk:soon:7"})
    assert isinstance(junk, str) and "Traceback" not in junk
    assert "/week [next|last|YYYY-MM-DD] [days]" in tb._HELP_TEXT
    # an empty future week still offers the way back
    far = bot.handle(7, f"/week {(today + dt.timedelta(days=400)).isoformat()}", 7)
    assert far.text.count("water plants") == 7      # a daily routine never ends
    bot.handle_callback({"id": "q", "from": {"id": 7},
                         "data": f"ds:{_chips(bot.handle(7, '/week', 7), 'd')[0][2:]}"})
    empty = bot.handle(7, f"/week {(today + dt.timedelta(days=400)).isoformat()}", 7)
    assert "nothing on your calendar" in empty.text
    assert f"wk:{today.isoformat()}:7" in _chips(empty, "wk")   # the way back


def test_a_shared_group_chat_browses_each_members_own_calendar(tmp_path, monkeypatch):
    """Two people in one group: a ▶ chip is a read by WHOEVER taps it — the
    other member taps the same button and sees their own week, never hers."""
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    today = dt.date.fromisoformat(_agenda(c)["today"])
    nine = (today + dt.timedelta(days=9)).isoformat()
    bot.handle(-100, f"person: user; loop: renew passport @{nine}", 7)
    bot.handle(-100, f"person: user; loop: dentist checkup @{nine}", 8)
    mine = bot.handle(-100, "/week next", 7)
    assert "renew passport" in mine.text and "dentist" not in mine.text
    tap = _chips(bot.handle(-100, "/week", 7), "wk")[1]
    theirs = bot.handle_callback({"id": "q", "from": {"id": 8}, "data": tap})
    assert "dentist checkup" in theirs.text and "passport" not in theirs.text
    # her done chip tapped by him closes nothing of hers
    fid = _chips(mine, "d")[0]
    bot.handle_callback({"id": "q", "from": {"id": 8}, "data": fid})
    assert "renew passport" in bot.handle(-100, "/week next", 7).text


def test_the_page_browses_by_the_servers_links():
    from importlib import resources
    js = resources.files("relation_os").joinpath("webapp/app.js").read_text()
    week = js[js.index("async function week("):js.index("// ---- Your routines")]
    assert 'go("week", r.prev)' in week and 'go("week", r.next)' in week
    assert "&start=" in week and "o.date === r.today" in week
    assert "r.start" not in week.replace("r.start !== r.today", "")
    assert "Date(" not in week and "setDate" not in week   # no client date math


# ---- the app user: Google sign-in, linking Telegram, a lost phone ----------------
# A bot user installs the phone app, signs in with Google and links it to the
# chat in one tap; an app-first user brings their memories into the chat; two
# full accounts are never merged; a link someone else sent is cancelled; a lost
# phone is signed out from the chat; a stolen refresh token ends its session;
# an app credential never impersonates anyone or reaches the bot's routes;
# erasing the account signs every device out; a v14 file is upgraded.

def _app(tmp_path, monkeypatch, provider=None, db_path=None):
    from relation_os import auth
    from relation_os.config import AuthConfig
    from tests import oidc
    p = provider or oidc.Provider()
    monkeypatch.setattr(auth, "http_fetch", p.fetch)
    c = TestClient(create_app(Config(
        db_path=db_path or str(tmp_path / "t.db"), server=ServerConfig(),
        briefing=BriefingConfig(hour=0, quiet_start=0, quiet_end=0),
        auth=AuthConfig(oidc_clients={"google": [oidc.CLIENT_ID]}))),
        raise_server_exceptions=False)
    p.lock = c.app.state.lock          # the keys are never fetched under it
    return c, p


def _sign_in(c, sub="g-ravi", device="Pixel 8"):
    from tests import oidc
    r = c.post("/v1/auth/sign-in", json={
        "provider": "google", "id_token": oidc.id_token(sub), "device": device})
    assert r.status_code == 200, r.text
    return r.json()


def _as(tokens):
    return {"Authorization": f"Bearer {tokens['access_token']}"}


def _entity_names(c, headers):
    return sorted(e["canonical_name"] for e in c.get("/v1/entities", headers=headers)
                  .json()["entities"])


def test_a_bot_user_installs_the_app_and_links_it_in_one_tap(tmp_path, monkeypatch):
    c, _ = _app(tmp_path, monkeypatch)
    ravi = _Chat(tmp_path, monkeypatch, c=c)
    ravi.say("person: Arjun; int: chess")
    before = _tenants(c)
    app = _sign_in(c)
    assert app["providers"] == ["google"] and app["token_type"] == "Bearer"
    assert _entity_names(c, _as(app)) == []                  # a fresh account
    c.post("/v1/tenant/tz", json={"tz": "Asia/Kolkata"}, headers=_as(app))
    link = c.post("/v1/auth/link", headers=_as(app)).json()

    asked = ravi.say(f"/start link_{link['code']}")           # the app's deep link
    assert link["match"] in asked and "Pixel 8" in asked and "Google" in asked
    assert _entity_names(c, _as(app)) == []                  # nothing before the tap
    assert "linked" in ravi.tap("Link")

    assert _entity_names(c, _as(app)) == ["Arjun"]           # one graph now
    c.post("/v1/notes", json={"text": "person: Meera; int: yoga"},
           headers=_as(app))
    assert "Meera" in ravi.say("/entities")
    assert _tenants(c) == before                             # the empty one is gone
    assert sorted(c.get("/v1/auth/sessions", headers=_as(app))
                  .json()["providers"]) == ["google", "telegram"]
    eng = c.app.state.make_engine("telegram:7")
    assert eng.con.execute("SELECT tz FROM tenant WHERE id=?",
                           (eng.tenant_id,)).fetchone()[0] == "Asia/Kolkata"
    assert "expired" in ravi.say(f"/link {link['code']}")    # spent
    tablet = _sign_in(c, device="Tablet")                    # a second device
    assert sorted(tablet["providers"]) == ["google", "telegram"]
    assert _entity_names(c, _as(tablet)) == ["Arjun", "Meera"]


def test_an_app_first_user_brings_their_memories_into_the_chat(tmp_path, monkeypatch):
    c, _ = _app(tmp_path, monkeypatch)
    app = _sign_in(c, "g-aisha")
    c.post("/v1/notes", json={"text": "person: Zoya; int: pottery"},
           headers=_as(app))
    code = c.post("/v1/auth/link", headers=_as(app)).json()["code"]
    aisha = _Chat(tmp_path, monkeypatch, c=c, uid=8)
    aisha.say(f"/link {code}")
    assert "memories you saved in the app" in aisha.tap("Link")
    assert "Zoya" in aisha.say("/entities")
    aisha.say("person: Kabir; int: cricket")
    assert _entity_names(c, _as(app)) == ["Kabir", "Zoya"]


def test_two_full_accounts_are_never_merged_until_one_is_cleared(tmp_path, monkeypatch):
    c, _ = _app(tmp_path, monkeypatch)
    ravi = _Chat(tmp_path, monkeypatch, c=c)
    ravi.say("person: Arjun; int: chess")
    app = _sign_in(c)
    c.post("/v1/notes", json={"text": "person: Neha; int: tennis"},
           headers=_as(app))
    code = c.post("/v1/auth/link", headers=_as(app)).json()["code"]
    ravi.say(f"/link {code}")
    assert "both accounts already hold memories" in ravi.tap("Link")
    assert _entity_names(c, _as(app)) == ["Neha"]            # nothing moved
    assert "Neha" not in ravi.say("/entities")
    # the existing erase path, from the app — then the same code links
    c.post("/v1/clear", json={"confirm": "delete everything"}, headers=_as(app))
    ravi.say(f"/link {code}")
    assert "the app now opens everything" in ravi.tap("Link")
    assert _entity_names(c, _as(app)) == ["Arjun"]


def test_a_link_someone_else_sent_never_opens_your_memories_without_your_tap(
        tmp_path, monkeypatch):
    c, _ = _app(tmp_path, monkeypatch)
    victim = _Chat(tmp_path, monkeypatch, c=c)
    victim.say("person: Arjun; int: chess; loop: return the book")
    mallory = _sign_in(c, "g-mallory", device="Mallory's phone")
    code = c.post("/v1/auth/link", headers=_as(mallory)).json()["code"]
    asked = victim.say(f"/start link_{code}")
    assert "Mallory's phone" in asked and "someone may be trying" in asked
    chips = victim.last
    assert "not linked" in victim.tap("Cancel")
    assert _entity_names(c, _as(mallory)) == []
    victim.last = chips                                      # the old chip, tapped late
    assert "isn't open" in victim.tap("Link")
    assert _entity_names(c, _as(mallory)) == []
    # a group member tapping someone else's chip links nothing either
    victim.say(f"/link {code}")
    other = victim.bot.handle_callback({"id": "cb", "from": {"id": 9}, "data": "li",
                                        "message": {"message_id": 1,
                                                    "chat": {"id": 7}}})
    assert "isn't open" in _text(other)
    assert _entity_names(c, _as(mallory)) == []


def test_a_link_code_expires_and_only_the_other_sign_in_can_confirm_it(
        tmp_path, monkeypatch):
    c, _ = _app(tmp_path, monkeypatch)
    ravi = _Chat(tmp_path, monkeypatch, c=c)
    app = _sign_in(c)
    code = c.post("/v1/auth/link", headers=_as(app)).json()["code"]
    own = c.post("/v1/auth/link/confirm", json={"code": code, "confirm": True},
                 headers=_as(app))
    assert own.status_code == 400
    fresh = c.post("/v1/auth/link", headers=_as(app)).json()["code"]
    assert "expired" in ravi.say(f"/link {code}")            # replaced
    store = c.app.state.sessions
    real = store.clock
    store.clock = lambda: real() + 11 * 60
    try:
        assert "expired" in ravi.say(f"/link {fresh}")
    finally:
        store.clock = real
    assert "usage" in ravi.say("/link") and "usage" in ravi.say("/start link_")
    assert "relationOs bot" in ravi.say("/start")            # still the help


def test_a_lost_phone_is_signed_out_from_the_chat(tmp_path, monkeypatch):
    c, _ = _app(tmp_path, monkeypatch)
    ravi = _Chat(tmp_path, monkeypatch, c=c)
    nobody = ravi.say("/devices")
    assert nobody.startswith("📱 no app") and "your id here: telegram:" in nobody
    phone = _sign_in(c, device="Pixel 8")
    code = c.post("/v1/auth/link", headers=_as(phone)).json()["code"]
    ravi.say(f"/link {code}")
    ravi.tap("Link")
    tablet = _sign_in(c, device="Tablet")
    listed = ravi.say("/devices")
    assert "Pixel 8" in listed and "Tablet" in listed and "active just now" in listed
    # What a test build of the app is given really is this account's name.
    ident = listed.rsplit("your id here: ", 1)[1].strip()
    mine = c.get("/v1/auth/sessions", headers={"X-User-Id": ident}).json()
    assert {s["device"] for s in mine["sessions"]} == {"Pixel 8", "Tablet"}
    assert "signed out" in ravi.tap("sign out Pixel 8")
    assert c.get("/v1/entities", headers=_as(phone)).status_code == 401
    assert c.get("/v1/entities", headers=_as(tablet)).status_code == 200
    stranger = {"X-User-Id": "telegram:9"}
    tid = tablet["session_id"]
    assert c.delete(f"/v1/auth/sessions/{tid}", headers=stranger).status_code == 404
    assert c.get("/v1/entities", headers=_as(tablet)).status_code == 200
    assert c.post("/v1/auth/sign-out", headers=_as(tablet)).json()["signed_out"]
    assert c.get("/v1/entities", headers=_as(tablet)).status_code == 401


def test_a_stolen_refresh_token_ends_the_session_and_signing_in_mends_it(
        tmp_path, monkeypatch):
    c, _ = _app(tmp_path, monkeypatch)
    app = _sign_in(c)
    fresh = c.post("/v1/auth/refresh",
                   json={"refresh_token": app["refresh_token"]}).json()
    assert c.get("/v1/entities", headers=_as(fresh)).status_code == 200
    assert c.get("/v1/entities", headers=_as(app)).status_code == 401
    stolen = c.post("/v1/auth/refresh", json={"refresh_token": app["refresh_token"]})
    assert stolen.status_code == 401
    assert c.get("/v1/entities", headers=_as(fresh)).status_code == 401
    assert c.post("/v1/auth/refresh", json={
        "refresh_token": fresh["refresh_token"]}).status_code == 401
    again = _sign_in(c)
    assert c.get("/v1/entities", headers=_as(again)).status_code == 200
    for junk in ("", "rosr_nothing", app["access_token"], "x" * 200):
        assert c.post("/v1/auth/refresh",
                      json={"refresh_token": junk}).status_code == 401


def test_an_app_credential_never_impersonates_or_reaches_the_bots_routes(
        tmp_path, monkeypatch):
    c, _ = _app(tmp_path, monkeypatch)
    app = _sign_in(c)
    for extra in ({"X-User-Id": "telegram:7"}, {"X-Internal-Token": "t"}):
        r = c.get("/v1/entities", headers={**_as(app), **extra})
        assert r.status_code == 400 and "carries its own identity" in r.text
    # even on a dev server with no internal token to withhold
    assert c.get("/v1/tenants/push-roster?provider=google",
                 headers=_as(app)).status_code == 401
    bot = {"X-User-Id": "telegram:7"}
    for path in ("/v1/auth/link", "/v1/auth/sign-out"):
        r = c.post(path, headers=bot)
        assert r.status_code == 401 and "app session" in r.text
    r = c.post("/v1/auth/unlink", json={"provider": "google"}, headers=_as(app))
    assert r.status_code == 400                              # its own sign-in
    assert c.post("/v1/auth/unlink", json={"provider": "telegram"},
                  headers=_as(app)).status_code == 404       # nothing linked


def test_a_refused_sign_in_provisions_nobody(tmp_path, monkeypatch):
    from tests import oidc
    c, provider = _app(tmp_path, monkeypatch)
    before = _tenants(c)

    def sign(**body):
        return c.post("/v1/auth/sign-in", json={"provider": "google", **body})
    assert sign(id_token=oidc.id_token(aud="other-app")).status_code == 401
    assert sign(id_token="garbage").status_code == 401
    assert sign(id_token=oidc.id_token(), device="a\nb").status_code == 422
    assert c.post("/v1/auth/sign-in", json={
        "provider": "github", "id_token": oidc.id_token()}).status_code == 404
    provider.down = True
    down = sign(id_token=oidc.id_token("new-kid-user", header={
        "alg": "RS256", "kid": "never-seen"}))
    assert down.status_code in (401, 503)       # cached keys: refused, never 500
    assert _tenants(c) == before
    (tmp_path / "off").mkdir()
    off = _client(tmp_path / "off")             # app sign-in not configured
    assert off.post("/v1/auth/sign-in", json={
        "provider": "google", "id_token": oidc.id_token()}).status_code == 404


def test_a_provider_outage_on_first_sign_in_is_a_retry_not_a_refusal(
        tmp_path, monkeypatch):
    from tests import oidc
    c, provider = _app(tmp_path, monkeypatch)
    provider.down = True
    r = c.post("/v1/auth/sign-in", json={"provider": "google",
                                         "id_token": oidc.id_token()})
    assert r.status_code == 503 and r.headers["Retry-After"] == "30"
    provider.down = False
    assert _sign_in(c)["providers"] == ["google"]


def test_erasing_the_account_signs_every_device_out_but_clearing_does_not(
        tmp_path, monkeypatch):
    c, _ = _app(tmp_path, monkeypatch)
    ravi = _Chat(tmp_path, monkeypatch, c=c)
    ravi.say("person: Arjun; int: chess")
    app = _sign_in(c)
    ravi.say(f"/link {c.post('/v1/auth/link', headers=_as(app)).json()['code']}")
    ravi.tap("Link")
    ravi.say("/clear")
    ravi.tap("Yes")
    assert c.get("/v1/entities", headers=_as(app)).status_code == 200
    ravi.say("/deleteaccount")
    ravi.tap("Yes")
    assert c.get("/v1/entities", headers=_as(app)).status_code == 401
    con = c.app.state.make_engine("cli:local").con
    assert con.execute("SELECT count(*) FROM auth_session").fetchone()[0] == 0
    fresh = _sign_in(c)                           # a brand-new, empty account
    assert fresh["providers"] == ["google"] and _entity_names(c, _as(fresh)) == []


def test_unlinking_telegram_gives_the_chat_a_fresh_start(tmp_path, monkeypatch):
    c, _ = _app(tmp_path, monkeypatch)
    ravi = _Chat(tmp_path, monkeypatch, c=c)
    ravi.say("person: Arjun; int: chess")
    app = _sign_in(c)
    ravi.say(f"/link {c.post('/v1/auth/link', headers=_as(app)).json()['code']}")
    ravi.tap("Link")
    r = c.post("/v1/auth/unlink", json={"provider": "telegram"}, headers=_as(app))
    assert r.json()["providers"] == ["google"]
    assert "Arjun" not in ravi.say("/entities")              # the chat starts over
    assert _entity_names(c, _as(app)) == ["Arjun"]           # the app keeps them


def test_a_v14_file_upgraded_keeps_everyone_and_learns_sessions(tmp_path, monkeypatch):
    from relation_os import db
    path = str(tmp_path / "v14.db")
    with monkeypatch.context() as m:
        m.setattr(db, "MIGRATIONS", db.MIGRATIONS[:14])
        m.setattr(db, "SCHEMA_VERSION", 14)
        con = db.connect(path)
        db.ensure_tenant(con, db.Identity("telegram", "7"))
        con.close()
    assert db.upgrade_file(path).to_version == db.SCHEMA_VERSION
    c, _ = _app(tmp_path, monkeypatch, db_path=path)
    ravi = _Chat(tmp_path, monkeypatch, c=c)
    ravi.say("person: Arjun; int: chess")
    app = _sign_in(c)
    ravi.say(f"/link {c.post('/v1/auth/link', headers=_as(app)).json()['code']}")
    ravi.tap("Link")
    assert _entity_names(c, _as(app)) == ["Arjun"]


# ============ the scheduled pusher: claims only for whoever is due =============
# The bot used to claim pushes for EVERY user EVERY poll — at a few thousand
# users one cycle outlasted the poll interval and reminders went out late.
# Each claim now stores the tenant's next push moment (`tenant.push_at`), a
# write that could move a push earlier resets it by trigger, and the roster
# lists only the tenants whose moment has come. The proof is differential:
# the same users, the same messy writes at the same instants, polled the old
# way (everyone, every poll) and the new way (the due roster only) — the
# pushes delivered must be identical, item for item and poll for poll, while
# the new way makes a fraction of the claims.

import hashlib  # noqa: E402

from relation_os import db as _db  # noqa: E402
from relation_os.extract import tag_transcript  # noqa: E402

_ZONES = ["UTC", "Asia/Kolkata", "America/New_York", "Asia/Kathmandu"]
_POLL_S = 900


def _local(e, t):
    return dt.datetime.fromtimestamp(t, e._tzinfo())


def _say_at(e, t, text):
    e.defer_or_ingest(text, prepared=e.prepare_note(text, t))


def _hm(rng):
    return f"{rng.randint(6, 22):02d}:{rng.choice([0, 7, 15, 29, 30, 44, 52]):02d}"


def _script(seed, users, start, days):
    """What each user does, at random instants (never aligned to a poll): a
    life of reminders, routines, meetings, dated plans, health news to follow
    up, calls, rhythms, snoozes, ticks, a move to another timezone, a circle.
    Ops are data, applied identically to both worlds."""
    rng = random.Random(f"pusher:{seed}")
    ops = []
    for u in range(users):
        for _ in range(rng.randint(5, 9)):
            t = start + rng.uniform(0, days * 86400 - 3600)
            ops.append((t, u, rng.choice([
                "reminder", "reminder", "routine", "meeting", "dated", "followup",
                "touch", "cadence", "snooze", "done", "tz", "circle", "nudge_off"]),
                rng.random()))
    return sorted(ops, key=lambda o: o[0])


def _apply(e, t, op, r):
    rng = random.Random(r)
    day = _local(e, t).date()
    d = (day + dt.timedelta(days=rng.randint(0, 2))).isoformat()
    who = rng.choice(["Arjun", "Meera", "Sahal", "Ravi"])
    if op == "reminder":
        _say_at(e, t, f"person: me; loop: {rng.choice(['call the bank', 'pay ebill', 'book cab'])} "
                      f"@{d} {_hm(rng)}")
    elif op == "routine":
        rule = rng.choice(["daily", "weekdays", "weekly"])
        _say_at(e, t, f"person: me; loop: take meds @{day.isoformat()} {_hm(rng)} !{rule}")
    elif op == "meeting":
        _say_at(e, t, f"person: {who}; evt: dinner @{d} {_hm(rng)}")
    elif op == "dated":
        _say_at(e, t, f"person: {who}; evt: wedding @{d}")
    elif op == "followup":
        past = (day - dt.timedelta(days=rng.randint(1, 3))).isoformat()
        _say_at(e, t, f"person: {who}; hea: knee surgery @{past}")
    elif op == "touch":
        _say_at(e, t, f"person: {who}; call:")
    elif op in ("cadence", "nudge_off"):
        row = e.con.execute("SELECT id FROM entity WHERE tenant_id=? AND kind='person' "
                            "ORDER BY id", (e.tenant_id,)).fetchall()
        if row:
            pid = row[rng.randrange(len(row))][0]
            if op == "cadence":
                e.set_cadence(pid, rng.choice([1, 2, 7]), now=t)
            else:
                e.snooze_nudges(pid, rng.randint(1, 3), now=t)
    elif op in ("snooze", "done"):
        row = e.con.execute(
            "SELECT id FROM fact WHERE tenant_id=? AND is_loop=1 AND status='active' "
            "AND event_time IS NOT NULL ORDER BY id DESC", (e.tenant_id,)).fetchone()
        if row:
            try:
                if op == "snooze":
                    e.snooze_fact(row[0], rng.choice(["1h", "tomorrow"]), now=t)
                else:
                    e.resolve_loop(row[0], now=t)
            except (ValueError, LookupError):
                pass                                    # a double tap: both worlds alike
    elif op == "tz":
        zone = rng.choice(_ZONES)
        _db.set_tenant_tz(e.con, e.tenant_id, zone)
        e.tz_name = zone
    elif op == "circle":
        names = [n for n in ("Arjun", "Meera", "Sahal") if rng.random() < 0.6] or ["Ravi"]
        _say_at(e, t, tag_transcript(names, "college"))
        gid = e.con.execute("SELECT id FROM entity WHERE tenant_id=? AND kind='group'",
                            (e.tenant_id,)).fetchone()
        if gid:
            e.set_cadence(gid[0], rng.choice([2, 7]), now=t)


def _world(seed, users, policy, start, days, scheduled):
    """One deployment polled every 15 minutes for `days`. `scheduled` = the
    new pusher (claims only the due roster); otherwise the old one (claims
    every user). Returns (pushes as the user sees them, claims made)."""
    rng = random.Random(f"zones:{seed}")
    con = _db.connect(":memory:")
    engs = {}
    for u in range(users):
        e = make_engine(str(9000 + u), con=con)
        zone = rng.choice(_ZONES)
        _db.set_tenant_tz(con, e.tenant_id, zone)
        e.tz_name = zone
        engs[str(9000 + u)] = e
    order = list(engs)
    ops, i = _script(seed, users, start, days), 0
    pushes, claims = [], 0
    t = start + _POLL_S
    while t <= start + days * 86400:
        while i < len(ops) and ops[i][0] <= t:
            ot, u, op, r = ops[i]
            _apply(engs[order[u]], ot, op, r)
            i += 1
        subjects = (_db.push_roster(con, "telegram", due_by=t) if scheduled
                    else [s.split(":")[1] for s in map(str, (_db.Identity(
                        "telegram", k) for k in order))])
        for s in subjects:
            claims += 1
            for item in engs[s].claim_due(policy, within_days=3, now=t):
                seen = (s, t, item["reason"], item["entity"],
                        tuple((f["text"], f.get("event_date")) for f in item["briefing"]))
                pushes.append(seen)
                # a flaky send: ~1 in 6 is never acked and must come back after the lease
                if hashlib.sha256(repr(seen).encode()).digest()[0] >= 42:
                    engs[s].ack_notifications(item["ledger_ids"], now=t)
        t += _POLL_S
    return pushes, claims


_LIVING = PushPolicy(hour=8, quiet_start=22, quiet_end=7)


@pytest.mark.parametrize("policy", [_LIVING, OPEN], ids=["8am-quiet-nights", "any-hour"])
@pytest.mark.parametrize("seed", range(3))
def test_the_due_roster_pushes_exactly_what_polling_everyone_did(seed, policy):
    start = _ts(2027, 3, 26, 0) + seed * 3600 * 7   # spans Europe/US DST weekends
    old, old_claims = _world(seed, 4, policy, start, 3, scheduled=False)
    new, new_claims = _world(seed, 4, policy, start, 3, scheduled=True)
    assert old, "the script must push something"
    assert {p[2] for p in old} >= {"reminder", "date"}
    # Within one poll the order users are claimed in means nothing (the old
    # loop went by user, the roster goes by due moment); what and when must
    # match exactly.
    assert sorted(new) == sorted(old)
    assert new_claims * 4 < old_claims


def test_a_cycle_costs_the_users_with_something_due_not_every_user():
    """300 quiet users and one with a 09:07 reminder, polled every minute for
    a day: after the first cycle (nobody has been looked at yet) each user is
    claimed once more at the next digest opening, and the reminder at its
    minute — the old pusher made 301 claims a minute, 433k a day. Each push
    delivered costs one more look when its lease would have lapsed (a claim
    cannot know the ack will come): the busy user's digest and reminder."""
    con = _db.connect(":memory:")
    engs = {}
    for u in range(301):
        engs[str(5000 + u)] = make_engine(str(5000 + u), con=con)
    busy = engs["5000"]
    busy.tz_name = None
    t0 = _ts(2027, 5, 3, 0, 1)
    _say_at(busy, t0, "person: me; loop: call the bank @2027-05-03 09:07")
    claims, reminders = [], []
    t = t0
    for _ in range(24 * 60):
        due = _db.push_roster(con, "telegram", due_by=t)
        claims += [(s, t) for s in due]
        for s in due:
            for item in engs[s].claim_due(_LIVING, now=t):
                if item["reason"] == "reminder":
                    reminders.append(t)
                engs[s].ack_notifications(item["ledger_ids"], now=t)
        t += 60
    assert reminders == [_ts(2027, 5, 3, 9, 7)]
    assert len(claims) == 301 * 2 + 1 + 2
    plan = " ".join(r[3] for r in con.execute(
        "EXPLAIN QUERY PLAN SELECT ti.subject FROM tenant t CROSS JOIN tenant_identity ti "
        "ON ti.tenant_id=t.id WHERE t.push_at<=? AND ti.provider=? "
        "ORDER BY t.push_at, t.id", (t, "telegram")))
    assert "INDEX tenant_push_at (push_at<?)" in plan, plan
    assert "INDEX tenant_identity_tenant (tenant_id=?" in plan, plan


def _scheduled(e, t):
    e.claim_due(_LIVING, now=t)
    at = e.con.execute("SELECT push_at FROM tenant WHERE id=?", (e.tenant_id,)).fetchone()[0]
    assert at > t
    return at


def _push_at(e):
    return e.con.execute("SELECT push_at FROM tenant WHERE id=?",
                         (e.tenant_id,)).fetchone()[0]


_T = _ts(2027, 5, 3, 13)        # after the digest: the next look is tomorrow 08:00


def _w_reminder(e):
    _say_at(e, _T, "person: me; loop: call mom @2027-05-03 18:30")


def _w_routine(e):
    _say_at(e, _T, "person: me; loop: water plants @2027-05-03 19:00 !daily")


def _w_meeting(e):
    _say_at(e, _T, "person: Meera; evt: lunch @2027-05-03 16:00")


def _w_cadence(e):
    e.set_cadence(_pid(e, "Arjun"), 1, now=_T)


def _w_circle(e):
    _say_at(e, _T, tag_transcript(["Arjun"], "gym"))


def _w_tz(e):
    _db.set_tenant_tz(e.con, e.tenant_id, "Asia/Kolkata")


def _w_snooze(e):
    fid = e.con.execute("SELECT id FROM fact WHERE text='pick up kid'").fetchone()[0]
    e.snooze_fact(fid, "1h", now=_T)


def _w_reopen(e):            # an edit puts a loop back on the books via a new note
    _say_at(e, _T, "person: me; loop: pick up kid @2027-05-04 08:15")


def _w_merge(e):            # the rhythm and the touches move onto AJ
    e.merge_entity(_pid(e, "Arjun"), _pid(e, "AJ"))


def _w_restore(e):
    dump = e.export()
    e.import_graph(e.prepare_import(dump))


@pytest.mark.parametrize("write", [_w_reminder, _w_routine, _w_meeting, _w_cadence,
                                   _w_circle, _w_tz, _w_snooze, _w_reopen,
                                   _w_merge, _w_restore])
def test_any_write_that_could_push_sooner_wakes_the_user(write):
    """Whatever path writes — a note, a rhythm, a circle, a snooze, a merge,
    a restore, a timezone — the user is looked at again on the next cycle:
    the reset is a trigger on the rows pushes are computed from, so a write
    path added tomorrow cannot forget it."""
    e = _utc_engine()
    _say_at(e, _T - 60, "person: Arjun; call: @2027-04-01")
    _say_at(e, _T - 60, "person: AJ; int: chess")
    _say_at(e, _T - 60, "person: me; loop: pick up kid @2027-05-03 15:00")
    e.set_cadence(_pid(e, "Arjun"), 30, now=_T - 60)
    _scheduled(e, _T - 30)
    assert _db.push_roster(e.con, "telegram", due_by=_T) == []
    write(e)
    assert _push_at(e) == 0
    assert _db.push_roster(e.con, "telegram", due_by=_T) == ["7"]


def test_reads_and_acks_leave_the_schedule_alone():
    """Looking is not writing: a card, a question, the peek, an ack, a done
    tick on the ledger — none of them can make a push due sooner, so none of
    them costs a claim."""
    e = _utc_engine()
    _say_at(e, _T - 60, "person: Arjun; int: chess")
    _say_at(e, _T - 60, "person: me; loop: water plants @2027-05-01 19:00 !daily")
    claimed = e.claim_due(_LIVING, now=_T - 30)
    at = _push_at(e)
    e.ack_notifications([i for it in claimed for i in it["ledger_ids"]], now=_T)
    e.card(_pid(e, "Arjun"))
    e.due_items(now=_T)
    e.agenda(7, dt.date(2027, 5, 3))
    e.routines()
    fid = e.con.execute("SELECT id FROM fact WHERE text='water plants'").fetchone()[0]
    e.resolve_loop(fid, now=_T)            # done today: a ledger row, the routine stands
    e.snooze_nudges(_pid(e, "Arjun"), 3, now=_T)
    assert _push_at(e) == at


def test_the_next_look_is_the_soonest_thing_that_could_be_due():
    """Spelled out in a user's own clock (Kolkata, +5:30): a 19:10 reminder,
    a 20:00 dinner (its brief goes at 19:30) and tomorrow's 08:00 digest —
    the next look is the reminder, then the dinner's lead, then the digest;
    an unacked push comes back after its lease whatever else is scheduled."""
    e = _utc_engine()
    _db.set_tenant_tz(e.con, e.tenant_id, "Asia/Kolkata")
    e.tz_name = "Asia/Kolkata"
    k = zoneinfo.ZoneInfo("Asia/Kolkata")

    def at(h, m, day=3):
        return dt.datetime(2027, 5, day, h, m, tzinfo=k).timestamp()
    _say_at(e, at(12, 0), "person: me; loop: call the bank @2027-05-03 19:10")
    _say_at(e, at(12, 0), "person: Meera; evt: dinner @2027-05-03 20:00")
    for item in e.claim_due(_LIVING, now=at(13, 0)):           # today's digest
        e.ack_notifications(item["ledger_ids"], now=at(13, 0))
    assert _push_at(e) == at(13, 10)        # a lease taken just now: looked at again
    assert e.claim_due(_LIVING, now=at(13, 10)) == []
    assert _push_at(e) == at(19, 10)
    for item in e.claim_due(_LIVING, now=at(19, 10)):
        e.ack_notifications(item["ledger_ids"], now=at(19, 10))
    assert _push_at(e) == at(19, 20)        # its lease, should the send have failed
    assert e.claim_due(_LIVING, now=at(19, 20)) == []
    assert _push_at(e) == at(19, 30)
    (dinner,) = e.claim_due(_LIVING, now=at(19, 30))          # dropped: never acked
    assert dinner["reason"] == "meeting"
    assert _push_at(e) == at(19, 30) + 600                    # the lease lapses first
    (again,) = e.claim_due(_LIVING, now=at(19, 40))
    e.ack_notifications(again["ledger_ids"], now=at(19, 40))
    assert _push_at(e) == at(19, 50)
    assert e.claim_due(_LIVING, now=at(19, 50)) == []
    assert _push_at(e) == at(8, 0, day=4)                     # tomorrow's digest


def test_quiet_and_odd_policies_never_lose_a_reminder():
    """A digest hour inside quiet hours never opens: the user is still looked
    at by their reminders, and at least once a day."""
    e = _utc_engine()
    never = PushPolicy(hour=23, quiet_start=22, quiet_end=7)
    assert never.next_digest(_T, dt.timezone.utc) is None
    e.claim_due(never, now=_T)
    assert _push_at(e) == _T + 86400
    _say_at(e, _T + 10, "person: me; loop: lock the door @2027-05-03 23:30")
    e.claim_due(never, now=_T + 20)
    assert _push_at(e) == _ts(2027, 5, 3, 23, 30)


def test_changed_timing_rules_reschedule_everyone(tmp_path, monkeypatch):
    """Stored moments were computed under the configured digest hour: a
    server restarted with another hour (or another release) looks at every
    user again on its first cycle; restarted unchanged, it looks at nobody."""
    def start(hour):
        return TestClient(create_app(Config(
            db_path=str(tmp_path / "t.db"), server=ServerConfig(),
            briefing=BriefingConfig(hour=hour, quiet_start=0, quiet_end=0))))
    c = start(9)
    for uid in (31, 32):
        c.post("/v1/notes", json={"text": "person: Arjun; int: chess"},
               headers={"X-User-Id": f"telegram:{uid}"})
        c.post("/v1/due-briefings/claim", headers={"X-User-Id": f"telegram:{uid}"})
    roster = "/v1/tenants/push-roster?provider=telegram&due=true"
    assert c.get(roster).json()["subjects"] == []
    assert start(9).get(roster).json()["subjects"] == []
    assert sorted(start(10).get(roster).json()["subjects"]) == ["31", "32"]


def test_the_bot_claims_only_for_users_the_server_says_are_due(tmp_path, monkeypatch):
    """The real bot against the real server: two users chat, both are looked
    at once; then only the one who writes something is claimed for again.
    Everyone else costs the bot nothing per cycle."""
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    claimed = []
    real = bot.push_due_briefings
    monkeypatch.setattr(bot, "push_due_briefings",
                        lambda uid: claimed.append(uid) or real(uid))
    for uid in (41, 42):
        c.post("/v1/notes", json={"text": "person: Arjun; int: chess"},
               headers={"X-User-Id": f"telegram:{uid}"})
    bot.push_all_due()
    assert sorted(claimed) == [41, 42]
    claimed.clear()
    bot.push_all_due()
    assert claimed == []
    c.post("/v1/notes", json={"text": "person: me; loop: renew passport @2031-01-01 09:00"},
           headers={"X-User-Id": "telegram:42"})
    bot.push_all_due()
    assert claimed == [42]
    claimed.clear()
    c.post("/v1/tenant/tz", json={"tz": "Asia/Kolkata"},
           headers={"X-User-Id": "telegram:41"})
    bot.push_all_due()
    assert claimed == [41]


def test_a_tenant_credential_still_cannot_list_who_is_due(tmp_path):
    c = _client(tmp_path)
    c.post("/v1/notes", json={"text": "person: Arjun; int: chess"},
           headers={"X-User-Id": "telegram:51"})
    r = c.get("/v1/tenants/push-roster?provider=telegram&due=true",
              headers={"Authorization": "tma x"})
    assert r.status_code == 401


def test_a_v15_file_upgraded_looks_at_everyone_first(tmp_path, monkeypatch):
    """An upgraded file knows nobody's next moment: every user is due on the
    first cycle, the triggers are in place, and the first claim schedules."""
    path = str(tmp_path / "v15.db")
    with monkeypatch.context() as m:
        m.setattr(_db, "MIGRATIONS", _db.MIGRATIONS[:15])
        m.setattr(_db, "SCHEMA_VERSION", 15)
        con = _db.connect(path)
        for uid in ("61", "62"):
            _db.ensure_tenant(con, _db.Identity("telegram", uid))
        con.close()
    assert _db.upgrade_file(path).to_version == _db.SCHEMA_VERSION
    con = _db.connect(path)
    assert sorted(_db.push_roster(con, "telegram", due_by=_T)) == ["61", "62"]
    trig = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    assert {n for n, *_ in _db._PUSH_TRIGGERS} <= trig
    e = Engine(con, None, _db.ensure_tenant(con, _db.Identity("telegram", "61")))
    e.claim_due(_LIVING, now=_T)
    assert _db.push_roster(con, "telegram", due_by=_T) == ["62"]


# ============ the misheard: "Amir is not my name, remove it" =================
# Live finding (a phone screenshot): "My name is Meer", then "my name is Amir",
# then "Its ameer" — and "What's my name?" answered with all three. "Meer and
# amir is not my name, remove them" got "I couldn't tell what to fix": names
# were insert-only, so no correction could take one back, and the corrector saw
# no context at all because the message names nobody.

def _me_named(name):
    return Extraction(entities=[EntityOut("user")], aliases={"user": [name]},
                      facts=[FactOut("user", f"name is {name}", "pre")])


def _person_named(who, *names):
    return Extraction(entities=[EntityOut(who)], aliases={who: list(names)})


def _live_facts(e):
    return [r[0] for r in e.con.execute(
        "SELECT text FROM fact WHERE tenant_id=? AND status='active' ORDER BY id",
        (e.tenant_id,))]


def _pid(e, name):
    return e.con.execute("SELECT id FROM entity WHERE tenant_id=? AND "
                         "canonical_name=?", (e.tenant_id, name)).fetchone()[0]


def _rule_corrector(e):
    from relation_os.correct import RuleCorrector
    return RuleCorrector(e)


def _not_names(*pairs, retract=(), restated=None):
    return json.dumps({"retract_fact_ids": list(retract), "wrong_person": None,
                       "restated": restated,
                       "not_names": [dict(zip(("id", "name", "right"), p)) for p in pairs]})


def test_the_screenshot_a_misheard_name_corrected_then_the_rest_removed():
    e = make_engine("7")
    e.extractor = _ByText({"My name is Meer": _me_named("Meer"),
                           "my name is Amir": _me_named("Amir"),
                           "Its ameer": _me_named("Ameer")})
    e.ingest("My name is Meer")
    e.ingest("my name is Amir")
    amir = e.con.execute("SELECT id FROM fact WHERE text='name is Amir'").fetchone()[0]
    corr, model = _corrector(e, _not_names((e.self_id, "Amir"), retract=[amir]))
    res = corr.apply("Its ameer")
    # nobody is named in "Its ameer": the last thing said is still in front of
    # the model, and so are the names it may take back
    assert "name is Amir" in model.prompts[0]
    assert f"P{e.self_id} (the user): Meer, Amir" in model.prompts[0]
    assert [n["name"] for n in res.retired_names] == ["Amir"]
    assert e.alias_names(e.self_id) == ["Meer", "Ameer"]

    corr, _ = _corrector(e, _not_names())          # the model misses it entirely
    res = corr.apply("Meer and amir is not my name, remove them")
    assert [n["name"] for n in res.retired_names] == ["Meer"]
    assert e.alias_names(e.self_id) == ["Ameer"]
    assert _live_facts(e) == ["name is Ameer"]
    assert _names(e) == []                         # no person called "Meer"
    # history keeps every name, and which note took it back
    gone = e.con.execute("SELECT name, retracted_note_id FROM alias WHERE "
                         "status='stale' ORDER BY rowid").fetchall()
    assert [g[0] for g in gone] == ["Meer", "Amir"] and all(g[1] for g in gone)


def test_the_screenshot_through_the_server_and_the_bot(tmp_path, monkeypatch):
    fixes = iter([_not_names(), _not_names()])
    said = {"My name is Meer": _me_named("Meer"), "my name is Amir": _me_named("Amir")}
    _flaky_model(monkeypatch, "never", {
        "Classify what the user wants": lambda p: json.dumps(
            {"kind": "correction" if "not my name" in p.split('Message: "', 1)[1]
             else "note", "person": None, "list": None}),
        "The user is CORRECTING": lambda p: next(fixes)})
    c = _served(tmp_path, monkeypatch)
    c.app.state.make_engine("telegram:7")
    real = Engine.prepare_note

    def prepare(self, transcript, *a, **k):
        self.extractor = _ByText(said)
        return real(self, transcript, *a, **k)
    monkeypatch.setattr(Engine, "prepare_note", prepare)
    bot = _bot_on(c, monkeypatch)
    for i, t in enumerate(said):
        assert "name is" in bot.route(7, _msg(i + 1, t))
    fix = _msg(3, "Meer is not my name, remove it")
    out = bot.route(7, fix)
    assert "removed the name: Meer" in out and "Amir" not in out, out
    assert bot.route(7, fix) == out                # redelivered: the same answer
    me = c.get("/v1/facts?person=me", headers=_H7).json()
    assert [f["text"] for f in me["facts"]] == ["name is Amir"]
    # another tenant's Meer is untouched and unseen
    other = {"X-User-Id": "telegram:8"}
    c.post("/v1/notes", json={"text": "My name is Meer"}, headers=other)
    r = c.post("/v1/message", json={"text": "Amir is not my name"}, headers=other)
    assert r.json()["retired_names"] == []


@pytest.mark.parametrize("said, whose, gone, left", [
    ("Meer and amir is not my name, remove them", "me", ["Meer", "Amir"], ["Ameer"]),
    ("my name isn't Meer", "me", ["Meer"], ["Amir", "Ameer"]),
    ("my name is not Amir. it's Ameer", "me", ["Amir"], ["Meer", "Ameer"]),
    ("dont call me meer!!", "me", ["Meer"], ["Amir", "Ameer"]),
    ("stop calling me AMIR, its ameer", "me", ["Amir"], ["Meer", "Ameer"]),
    ("Raju is not Rajeev's name", "Rajeev", ["Raju"], ["Rajeev", "Raj"]),
    ("Rajeev's name is not raj", "Rajeev", ["Raj"], ["Rajeev", "Raju"]),
    ("Raju and Raj are not Rajeev's names", "Rajeev", ["Raju", "Raj"], ["Rajeev"]),
])
def test_a_name_denied_in_any_phrasing_is_taken_back(said, whose, gone, left):
    e = make_engine()
    for n in ("Meer", "Amir", "Ameer"):
        e.extractor = _ByText({n: _me_named(n)})
        e.ingest(n)
    e.extractor = _ByText({"r": _person_named("Rajeev", "Raju", "Raj")})
    e.ingest("r")
    pid = e.self_id if whose == "me" else _pid(e, whose)
    res = _rule_corrector(e).apply(said)
    assert sorted(n["name"] for n in res.retired_names) == sorted(gone)
    assert e.alias_names(pid) == left
    assert _names(e) == ["Rajeev"]                  # nobody minted


@pytest.mark.parametrize("said", [
    "I'm not happy", "this is not my car", "I also go by Raju",
    "Sahal is not my friend", "that's not my name", "not my name lol",
    "Zubin is not my name", "my name is not important", "", "   ", "'s name is not",
])
def test_words_that_deny_no_name_i_hold_take_none(said):
    e = make_engine()
    e.extractor = _ByText({"x": _me_named("Ameer")})
    e.ingest("x")
    before = e.alias_names(e.self_id)
    res = _rule_corrector(e).apply(said)
    assert res.retired_names == [] and e.alias_names(e.self_id) == before


@pytest.mark.parametrize("extracted", [
    _person_named("Sahal", "Shahal"),               # one person, two names
    Extraction(entities=[EntityOut("Shahal")]),     # "somebody called Shahal"
    Extraction(entities=[EntityOut("Shahal"), EntityOut("Sahal")]),
    Extraction()])
@pytest.mark.parametrize("model_answers", [True, False])
def test_a_wrong_name_for_someone_else_promotes_the_right_one(extracted, model_answers):
    """"His name is Shahal, not Sahal": he is shown as Shahal from then on,
    his facts stay his, and neither spelling becomes a second person —
    however the extractor read the sentence, and even if the corrector's
    model returned junk."""
    e = make_engine()
    e.ingest("person: Sahal; hea: knee surgery")
    pid = _pid(e, "Sahal")
    fix = "his name is Shahal, not Sahal"
    e.extractor = _ByText({fix: extracted})
    corr, model = _corrector(e, _not_names((pid, "Sahal", "Shahal"))
                             if model_answers else "sorry, what?")
    res = corr.apply(fix)
    assert res.retired_names == [{"entity_id": pid, "name": "Sahal", "entity": "Shahal"}]
    assert _names(e) == ["Shahal"] and _live_facts(e) == ["knee surgery"]
    assert res.reattributed is None


def test_an_only_name_waits_for_the_right_one():
    e = make_engine()
    e.ingest("person: Sahal; int: chess")
    res = _rule_corrector(e).apply("Sahal is not his name")
    assert res.retired_names == [] and "Sahal is the only name" in res.hint
    assert _names(e) == ["Sahal"]


def test_a_nickname_added_removes_nothing_even_when_the_model_corrects():
    e = make_engine()
    e.extractor = _ByText({"a": _me_named("Ameer"),
                           "I also go by Raju": _me_named("Raju")})
    e.ingest("a")
    corr, _ = _corrector(e, _not_names())
    res = corr.apply("I also go by Raju")
    assert res.retired_names == []
    assert e.alias_names(e.self_id) == ["Ameer", "Raju"]


def test_only_the_names_the_model_was_shown_can_go():
    """Ids are grounded: a bystander, an invented id, another tenant's row,
    a name nobody holds and garbage shapes all take nothing."""
    con = _db.connect(":memory:")
    a, b = make_engine("1", con=con), make_engine("2", con=con)
    b.ingest("person: Zara; alias: Zee")
    a.ingest("person: Priya; alias: Pri")
    a.ingest("person: Meera; int: chess")
    zara, priya = _pid(b, "Zara"), _pid(a, "Priya")
    for answer in (_not_names((zara, "Zee"), (priya, "Pri"), (999, "Zee"),
                              (_pid(a, "Meera"), "Nobody")),
                   '{"retract_fact_ids":[],"not_names":["Meera"]}',
                   '{"retract_fact_ids":[],"not_names":[{"id":"x","name":null}]}',
                   '{"retract_fact_ids":[],"not_names":"Pri"}'):
        corr, _ = _corrector(a, answer)
        assert corr.apply("no thats wrong about Meera").retired_names == [], answer
    assert a.alias_names(priya) == ["Priya", "Pri"]
    assert b.alias_names(zara) == ["Zara", "Zee"]


@pytest.mark.parametrize("wrong, right", [
    ("അമീർ", "അമീറ"), ("अमित", "अमिता"), ("李雷", "李磊"), ("José", "Joseph"),
    ("O'Brien", "Obrian"), ("Amir Khan", "Amir")])
def test_names_in_any_script_are_taken_back_whole(wrong, right):
    e = make_engine()
    for n in (right, wrong):
        e.extractor = _ByText({n: _me_named(n)})
        e.ingest(n)
    res = _rule_corrector(e).apply(f"{wrong} is not my name")
    assert [n["name"] for n in res.retired_names] == [wrong]
    assert e.alias_names(e.self_id) == [right]


def test_a_name_taken_back_finds_nobody_anywhere():
    e = make_engine()
    e.ingest("person: Rajeev; alias: Bunty; int: chess")
    pid = _pid(e, "Rajeev")
    _rule_corrector(e).apply("Bunty is not Rajeev's name")
    assert e.resolve_lookup("Bunty")[0] != e.ASK
    assert e.resolve_lookup("Bunty")[1] is None
    assert e._exact_candidates("Bunty", "person") == []
    assert not e.search_entities("bun")
    synth = Synthesizer(e, None)
    assert synth.detect_people("what about Bunty?") == []
    from relation_os.cli import slice_entity_id
    assert "Bunty" not in slice_entity_id(e, pid)
    e.ingest("person: Bunty; int: golf")            # free for somebody else
    assert _names(e) == ["Rajeev", "Bunty"]


def test_only_the_user_brings_a_name_back():
    """A contact file that still spells it the old way does not undo the
    correction; the user saying it again does, on the same row."""
    e = make_engine()
    e.ingest("person: Rajeev; alias: Rajeev Kumar; contact: phone +91 98450 11111")
    pid = _pid(e, "Rajeev")
    _rule_corrector(e).apply("Rajeev Kumar is not Rajeev's name")
    e.import_contacts([{"name": "Rajeev Kumar", "contacts": [
        {"channel": "phone", "value": "+91 98450 11111"}]}])
    assert _names(e) == ["Rajeev"]                  # the shared number: him
    assert "Rajeev Kumar" not in e.alias_names(pid)
    e.add_alias_explicit("Rajeev", "Rajeev Kumar")
    assert "Rajeev Kumar" in e.alias_names(pid)
    assert e.con.execute("SELECT count(*) FROM alias WHERE entity_id=? AND "
                         "name='Rajeev Kumar'", (pid,)).fetchone()[0] == 1
    assert e.resolve_lookup("Rajeev Kumar")[1] == pid


def test_an_edited_introduction_takes_its_old_name_back():
    e = make_engine("7")
    e.extractor = _ByText({"my name is Amir": _me_named("Amir"),
                           "my name is Ameer": _me_named("Ameer")})
    from relation_os.engine import ClientRequest
    e.defer_or_ingest("my name is Amir", request=ClientRequest.of("k1", "a"))
    e.defer_or_ingest("my name is Ameer", request=ClientRequest.of("k2", "b"),
                      revises="k1")
    assert e.alias_names(e.self_id) == ["Ameer"]
    assert _live_facts(e) == ["name is Ameer"]


def test_retired_names_round_trip_a_restore_and_a_bad_one_is_refused():
    e = make_engine()
    e.ingest("person: Rajeev; alias: Bunty; int: chess")
    _rule_corrector(e).apply("Bunty is not Rajeev's name")
    dump = e.export()
    f = make_engine("9")
    f.import_graph(f.prepare_import(copy.deepcopy(dump)))
    pid = _pid(f, "Rajeev")
    assert f.alias_names(pid) == ["Rajeev"]
    assert f.resolve_lookup("Bunty")[1] is None
    row = f.con.execute("SELECT status, retracted_note_id FROM alias "
                        "WHERE name='Bunty'").fetchone()
    assert row[0] == "stale" and f.con.execute(
        "SELECT raw_transcript FROM note WHERE id=?", (row[1],)).fetchone()[0] \
        == "Bunty is not Rajeev's name"
    bad = copy.deepcopy(dump)
    bad["aliases"][0]["status"] = "gone"
    with pytest.raises(ValueError):
        f.import_graph(f.prepare_import(bad))
    assert f.alias_names(pid) == ["Rajeev"]         # refused whole
    f.clear()
    assert f.con.execute("SELECT count(*) FROM alias WHERE tenant_id=? AND "
                         "entity_id!=?", (f.tenant_id, f.self_id)).fetchone()[0] == 0


def test_merging_keeps_a_name_the_duplicate_really_goes_by():
    e = make_engine()
    e.ingest("person: Rajeev; alias: Bunty")
    _rule_corrector(e).apply("Bunty is not Rajeev's name")
    e.ingest("person: Bunty; int: golf")
    pid = _pid(e, "Rajeev")
    e.merge_entity(_pid(e, "Bunty"), pid)           # the user: they are one
    assert "Bunty" in e.alias_names(pid)
    assert e.resolve_lookup("Bunty")[1] == pid


def test_a_v16_file_upgraded_keeps_every_name_and_can_retire_them(tmp_path):
    path = str(tmp_path / "v16.db")
    with pytest.MonkeyPatch.context() as m:
        m.setattr(_db, "MIGRATIONS", _db.MIGRATIONS[:16])
        m.setattr(_db, "SCHEMA_VERSION", 16)
        con = _db.connect(path)
        tid = _db.ensure_tenant(con, _db.CLI_IDENTITY)
        me = _db.tenant_self_id(con, tid)
        for n in ("Meer", "Ameer"):
            con.execute("INSERT INTO alias(tenant_id,entity_id,name) VALUES(?,?,?)",
                        (tid, me, n))
        con.commit()
        con.close()
    _db.upgrade_file(path)
    con = _db.connect(path)
    e = Engine(con, None, _db.ensure_tenant(con, _db.CLI_IDENTITY))
    assert [n for n in e.alias_names(e.self_id) if n != "me"] == ["Meer", "Ameer"]
    from relation_os.extract import RuleExtractor
    e.extractor = RuleExtractor()
    _rule_corrector(e).apply("Meer is not my name")
    assert [n for n in e.alias_names(e.self_id) if n != "me"] == ["Ameer"]


@pytest.mark.parametrize("seed", range(12))
def test_random_people_renaming_themselves_and_others(seed):
    """Names given, denied, given again in any order and phrasing: what a
    person goes by is always exactly what was last said, the index finds
    exactly those names, nobody is minted or left nameless, and every other
    person keeps theirs."""
    rng = random.Random(f"names:{seed}")
    e = make_engine()
    pool = ["Meer", "Amir", "Ameer", "Raju", "Bunty", "Kunju", "Zee", "അമീർ"]
    e.ingest("person: Rajeev; alias: Rajkumar; int: chess")
    e.ingest("person: Kavitha; alias: Kavi; int: tennis")
    rajeev, kavitha = _pid(e, "Rajeev"), _pid(e, "Kavitha")
    held = {e.self_id: [], rajeev: ["Rajeev", "Rajkumar"]}
    for step in range(25):
        who = rng.choice([e.self_id, rajeev])
        mine = held[who]
        taken = {n for names in held.values() for n in names}
        free = [n for n in pool if n not in taken]
        whose = "my" if who == e.self_id else "Rajeev's"
        droppable = [n for n in mine if n != "Rajeev"]
        if free and (not droppable or rng.random() < .5):
            n = rng.choice(free)
            t = f"say {step}"
            e.extractor = _ByText({t: _me_named(n) if who == e.self_id
                                   else _person_named("Rajeev", n)})
            e.defer_or_ingest(t)
            mine.append(n)
        elif droppable:
            n = rng.choice(droppable)
            shown = rng.choice([n, n.lower(), n.upper()])
            text = rng.choice([f"{shown} is not {whose} name",
                               f"{whose} name isn't {shown}",
                               f"no no, {shown} is not {whose} name, remove it"])
            e.extractor = _ByText({})
            res = _rule_corrector(e).apply(text)
            assert [r["name"] for r in res.retired_names] == [n], (text, res)
            mine.remove(n)
        for pid, names in held.items():
            assert sorted(x for x in e.alias_names(pid) if x != "me") == sorted(names)
        for n in pool:
            holder = [p for p, names in held.items() if n in names]
            assert e._exact_candidates(n, "person") == [p for p in holder
                                                        if p != e.self_id]
    assert _names(e) == ["Rajeev", "Kavitha"]
    assert e.alias_names(kavitha) == ["Kavitha", "Kavi"]


def test_reading_and_retiring_names_seeks_its_indexes():
    e = make_engine()
    e.ingest("person: Rajeev; alias: Bunty; int: chess")
    traced: list[str] = []
    e.con.set_trace_callback(traced.append)
    e.alias_names(_pid(e, "Rajeev"))
    e.last_said()
    _rule_corrector(e).apply("Bunty is not Rajeev's name")
    e.con.set_trace_callback(None)
    for sql in traced:
        if not sql.lstrip().startswith(("SELECT", "UPDATE", "DELETE")):
            continue
        for row in e.con.execute("EXPLAIN QUERY PLAN " + sql):
            assert not ("SCAN" in row[3] and ("alias" in row[3] or "fact" in row[3])
                        and "INDEX" not in row[3]), (sql, row[3])
            assert "alias_tenant (" not in row[3], sql


# ============ the map reader: "how do I know her?", on a screen ==============
# The designed map, to-do list and "why do you think this?" read the graph the
# person tapped into — bounded, tenant-scoped, computed by the server.

def _web(e, edges):
    e.ingest("; ".join(["person: me"] + [f"edge: {x}" for x in edges]))


def test_the_map_shows_your_ties_and_the_chain_to_someone_far():
    e = make_engine()
    _web(e, ["me friend Arjun", "Arjun colleague Vikram", "Vikram works_at Zoho",
             "Leena parent Arjun"])
    m = e.neighborhood(e.self_id)
    assert {n["name"] for n in m["nodes"]} == {"me", "Arjun"}
    assert m["path"] is None and m["more"] is False
    wide = e.neighborhood(e.self_id, depth=2)
    assert {n["name"] for n in wide["nodes"]} == {"me", "Arjun", "Vikram", "Leena"}
    far = e.neighborhood(_pid(e, "Zoho"))
    assert [(s["name"], s["relation"]) for s in far["path"]] == [
        ("Arjun", "friend"), ("Vikram", "colleague"), ("Zoho", "workplace")]
    # read from the other side of the same kind of edge
    assert [s["relation"] for s in e.neighborhood(_pid(e, "Leena"))["path"]] \
        == ["friend", "parent"]
    e.ingest("person: Stranger; int: golf")
    lone = e.neighborhood(_pid(e, "Stranger"))
    assert [n["name"] for n in lone["nodes"]] == ["Stranger"] and lone["path"] is None
    assert lone["nodes"][0]["hint"] == "golf"


def _ways(chains):
    return [[s["name"] for s in c] for c in chains]


def test_every_way_you_reach_someone_is_shown_not_the_first_saved():
    """Riswan and you share a workplace AND a college; the map lit up only
    the one that happened to be saved first."""
    e = make_engine()
    _web(e, ["me works_at Voicestack", "me studied_at Mace College",
             "Riswan studied_at Mace College", "Riswan works_at Voicestack"])
    riswan = _pid(e, "Riswan")
    m = e.neighborhood(riswan)
    assert _ways(m["paths"]) == [["Voicestack", "Riswan"], ["Mace College", "Riswan"]]
    assert [[s["relation"] for s in c] for c in m["paths"]] == [
        ["workplace", "works there"], ["place of study", "studied there"]]
    assert m["path"] == m["paths"][0] and m["more_paths"] is False
    # Leading the place too is no other way there; a third way is.
    _web(e, ["me leads Voicestack", "me friend Sahal", "Sahal friend Nihal",
             "Nihal friend Riswan"])
    assert _ways(e.neighborhood(riswan)["paths"]) == [
        ["Voicestack", "Riswan"], ["Mace College", "Riswan"], ["Sahal", "Nihal", "Riswan"]]
    # A friend's way to the same workplace tells nothing new.
    _web(e, ["me friend Dilna", "Dilna works_at Voicestack"])
    assert len(e.neighborhood(riswan)["paths"]) == 3
    # Knowing them directly hides none of it.
    _web(e, ["me friend Riswan"])
    assert _ways(e.neighborhood(riswan)["paths"])[:3] == [
        ["Riswan"], ["Voicestack", "Riswan"], ["Mace College", "Riswan"]]
    # The question in the chat reads the same ways.
    from relation_os.answer import Synthesizer
    ctx = Synthesizer(e, None).prepare("how do I know Riswan?").context
    assert ctx.count("PATH me") == 3
    # What was taken back is no way.
    college = e.con.execute("SELECT rowid FROM edge WHERE entity_a=? AND "
                            "relation='studied_at'", (riswan,)).fetchone()[0]
    e.con.execute("UPDATE edge SET status='stale' WHERE rowid=?", (college,))
    assert ["Mace College", "Riswan"] not in _ways(e.neighborhood(riswan)["paths"])


def test_more_ways_than_a_map_shows_says_so():
    from relation_os.engine import GRAPH_PATHS
    e = make_engine()
    _web(e, [x for i in range(GRAPH_PATHS) for x in (f"me friend F{i}", f"F{i} friend Riswan")])
    m = e.neighborhood(_pid(e, "Riswan"))
    assert len(m["paths"]) == GRAPH_PATHS and m["more_paths"] is False
    _web(e, ["me friend Extra", "Extra friend Riswan"])
    m = e.neighborhood(_pid(e, "Riswan"))
    assert len(m["paths"]) == GRAPH_PATHS and m["more_paths"] is True
    assert e.neighborhood(e.self_id)["paths"] == []


def _ways_by_the_book(beside, a, b, depth, limit, detour):
    """`Engine.paths`' promise, spelled out over every simple chain there is."""
    every, todo = [], [(a,)]
    while todo:
        chain = todo.pop()
        if chain[-1] == b:
            every.append(chain[1:])
        elif len(chain) <= depth:
            todo += [(*chain, n) for n in dict.fromkeys(beside[chain[-1]]) if n not in chain]
    rank = {n: {m: i for i, m in enumerate(dict.fromkeys(near))} for n, near in beside.items()}
    every.sort(key=lambda c: (len(c), [rank[x][y] for x, y in zip((a, *c), c)]))
    out, used = [], set()
    while every and len(out) < limit:
        shortest = len(every[0])
        if out and shortest > len(out[0]) + detour:
            break
        now = [c for c in every if len(c) == shortest]
        out += now[:limit - len(out)]
        used |= {n for c in now for n in c[:-1]}
        every = [c for c in every if len(c) > shortest and not used & set(c)]
    return out


def test_the_ways_between_any_two_people_are_what_a_plain_search_finds():
    """Random webs — cycles, two relations on one pair, islands — asked in
    both directions at every depth."""
    from random import Random

    from relation_os.engine import PATH_DETOUR
    several = longer = 0
    for seed in range(40):
        rng, e = Random(seed), make_engine()
        e.ingest("person: me; int: chess")
        n = rng.randint(4, 11)
        ids = [e.self_id] + [e.con.execute(
            "INSERT INTO entity(tenant_id,kind,canonical_name,created_at) VALUES(?,'person',?,0)",
            (e.tenant_id, f"P{i}")).lastrowid for i in range(n)]
        beside = {i: [] for i in ids}
        for _ in range(rng.randint(n - 2, 2 * n)):
            a, b = rng.sample(ids, 2)
            stale = rng.random() < .1
            done = e.con.execute(
                "INSERT OR IGNORE INTO edge(tenant_id,entity_a,entity_b,relation,status,"
                "source_note_id,created_at) VALUES(?,?,?,?,?,1,0)",
                (e.tenant_id, a, b, rng.choice(["friend", "colleague", "knows"]),
                 "stale" if stale else "active")).rowcount
            if done and not stale:
                beside[a].append(b)
                beside[b].append(a)
        for a in ids:
            for b in ids:
                depth, limit = rng.randint(1, 6), rng.randint(1, 6)
                got = [tuple(x for _, _, x in c) for c in e.paths(a, b, depth, limit)]
                want = [] if a == b else _ways_by_the_book(
                    beside, a, b, depth, limit, PATH_DETOUR)
                assert got == want, (seed, a, b, depth, limit)
                several += len(got) > 1
                longer += bool(got) and len(got[-1]) > len(got[0])
    assert several > 500 and longer > 200


def test_the_ways_to_someone_do_not_walk_the_hub_you_are():
    """You know 5,000 people who all live in one city: finding Riswan, two
    hops away over a workplace, reads a handful of nodes — not your address
    book, and never the tenant's edges."""
    e = make_engine()
    e.ingest("person: me; int: chess")
    def add(name, kind="person"):
        return e.con.execute(
            "INSERT INTO entity(tenant_id,kind,canonical_name,created_at) VALUES(?,?,?,0)",
            (e.tenant_id, kind, name)).lastrowid
    def tie(a, rel, b):
        e.con.execute("INSERT INTO edge(tenant_id,entity_a,entity_b,relation,source_note_id,"
                      "created_at) VALUES(?,?,?,?,1,0)", (e.tenant_id, a, b, rel))
    city, work, riswan = add("Kochi", "place"), add("Voicestack", "org"), add("Riswan")
    for i in range(5000):
        f = add(f"F{i}")
        tie(e.self_id, "friend", f)
        tie(f, "located_in", city)
    tie(e.self_id, "works_at", work)
    tie(riswan, "works_at", work)
    traced: list[str] = []
    e.con.set_trace_callback(traced.append)
    found = e.paths(e.self_id, riswan)
    e.con.set_trace_callback(None)
    assert [[n for _, _, n in c] for c in found] == [[work, riswan]]
    assert len(traced) <= 12, len(traced)
    for sql in traced:
        plan = " | ".join(r[3] for r in e.con.execute("EXPLAIN QUERY PLAN " + sql))
        assert "edge_tenant" not in plan and "SCAN" not in plan, plan
    # Two of 5,000 friends over the city: the first few ways, not all of them.
    traced.clear()
    e.con.set_trace_callback(traced.append)
    assert len(e.paths(e.self_id, city)) == 3
    e.con.set_trace_callback(None)
    assert len(traced) <= 40, len(traced)


def test_a_hub_s_map_is_bounded_and_keeps_its_own_ties():
    """300 friends who also know each other: the map holds a screenful, all of
    it the hub's own ties, says there is more, and reads by node."""
    from relation_os.engine import GRAPH_EDGES
    e = make_engine()
    from relation_os import er
    e.ingest("person: me; int: chess")
    pids = [er.create_entity(e.con, f"Friend {i}", "person", e.tenant_id)
            for i in range(300)]
    rows = [(e.self_id, p) for p in pids] + list(zip(pids, pids[1:]))
    e.con.executemany(
        "INSERT INTO edge(tenant_id,entity_a,entity_b,relation,source_note_id,"
        "created_at) VALUES(?,?,?,'friend',1,0)", [(e.tenant_id, a, b) for a, b in rows])
    traced: list[str] = []
    e.con.set_trace_callback(traced.append)
    m = e.neighborhood(e.self_id)
    e.con.set_trace_callback(None)
    assert len(m["edges"]) == GRAPH_EDGES and m["more"] is True
    assert all(e.self_id in (x["entity_a"], x["entity_b"]) for x in m["edges"])
    assert len(m["nodes"]) == GRAPH_EDGES + 1
    assert len(traced) < 12 * GRAPH_EDGES
    # one friend with an employer of hundreds: every tie drawn hangs together
    m = e.neighborhood(pids[150], depth=2)
    assert len(m["edges"]) == GRAPH_EDGES and m["more"] is True
    drawn, left = {pids[150]}, list(m["edges"])
    while left:
        joined = [x for x in left if drawn & {x["entity_a"], x["entity_b"]}]
        assert joined, "an island: an edge that hangs off nothing on the map"
        drawn |= {i for x in joined for i in (x["entity_a"], x["entity_b"])}
        left = [x for x in left if x not in joined]


def _town(e, random, people):
    """`people` friends of friends, a few hubs, an employer of most: the ids."""
    from relation_os import er
    ids = [er.create_entity(e.con, f"T{i}", random.choice(["person"] * 5 + ["org", "place"]),
                            e.tenant_id) for i in range(people)]
    ties = {(e.self_id if i < 12 else ids[random.randrange(i)], p)
            for i, p in enumerate(ids)}
    ties |= {(p, ids[3]) for p in ids[20:] if random.random() < .5}
    e.con.executemany(
        "INSERT INTO edge(tenant_id,entity_a,entity_b,relation,source_note_id,"
        "created_at) VALUES(?,?,?,'friend',1,0)",
        [(e.tenant_id, a, b) for a, b in ties if a != b])
    return ids


def test_a_map_asked_for_more_reaches_further_one_ring_at_a_time():
    """The phone's map: every tie within `depth` hops up to `limit`, checked
    against a plain walk; whatever is left out, all it draws hangs together."""
    from collections import deque
    from random import Random
    rng = Random(5)
    e = make_engine()
    e.ingest("person: me; int: chess")
    ids = _town(e, rng, 400)
    ties = {(r[0], (r[1], r[2])) for r in e.con.execute(
        "SELECT rowid, entity_a, entity_b FROM edge WHERE tenant_id=?", (e.tenant_id,))}
    beside: dict[int, set[int]] = {}
    for _, (a, b) in ties:
        beside.setdefault(a, set()).add(b)
        beside.setdefault(b, set()).add(a)
    for _ in range(40):
        root = rng.choice([e.self_id, *ids])
        depth, limit = rng.randint(1, 6), rng.choice([5, 20, 90, 400, 3000])
        far, queue = {root: 0}, deque([root])
        while queue:
            n = queue.popleft()
            for m in beside[n]:
                if m not in far:
                    far[m] = far[n] + 1
                    queue.append(m)
        # A tie is drawn when it hangs off someone nearer than `depth`, or
        # joins two of the first ring (a map of one hop shows those too).
        within = {i for i, (a, b) in ties
                  if min(far.get(a, 99), far.get(b, 99)) < depth
                  or depth == 1 and far.get(a) == far.get(b) == 1}
        m = e.neighborhood(root, depth, limit)
        drawn = {x["id"] for x in m["edges"]}
        assert len(drawn) == len(m["edges"]) == min(limit, len(drawn))
        assert drawn <= {i for i, _ in ties}
        if len(within) <= limit:
            assert within <= drawn
        else:
            assert len(drawn) == limit and m["more"] is True
        assert m["more"] or drawn >= within
        # one piece, with the one asked about in it
        reach, left = {root}, list(m["edges"])
        while left:
            joined = [x for x in left if reach & {x["entity_a"], x["entity_b"]}]
            assert joined, "an island"
            reach |= {i for x in joined for i in (x["entity_a"], x["entity_b"])}
            left = [x for x in left if x not in joined]
        assert {n["id"] for n in m["nodes"]} == reach


def test_a_large_map_stays_cheap_and_leaves_the_hints_to_a_tap(tmp_path):
    """Thousands on one map: the read seeks by node, never walks the tenant;
    no per-node description; the server bounds what may be asked of it; a hub
    of 40,000 is no statement too large; other users are on nobody's map."""
    from random import Random
    e = make_engine()
    e.ingest("person: me; int: chess")
    ids = _town(e, Random(2), 2500)
    # someone else's town in the same file
    other = make_engine("stranger", con=e.con)
    _town(other, Random(9), 300)
    traced: list[str] = []
    e.con.set_trace_callback(traced.append)
    m = e.neighborhood(e.self_id, 6, 3000)
    e.con.set_trace_callback(None)
    assert len(m["edges"]) == 3000 and m["more"] is True
    assert {n["id"] for n in m["nodes"]} <= {e.self_id, *ids}
    assert all(n["hint"] is None for n in m["nodes"])
    # one read a node, and a handful for the rings
    assert len(traced) < len(m["nodes"]) + 80
    for sql in {q for q in traced if "json_each" in q}:
        plan = [r[3] for r in e.con.execute("EXPLAIN QUERY PLAN " + sql)]
        assert not any("SCAN e" in p.replace("SCAN json_each", "") or "edge_tenant" in p
                       for p in plan), plan
    small = e.neighborhood(ids[0], 1, 20)
    assert any(n["hint"] for n in small["nodes"] if n["kind"] != "self")


def test_a_reach_of_forty_thousand_is_one_statement():
    e = make_engine()
    e.con.executemany(
        "INSERT INTO entity(tenant_id,kind,canonical_name,created_at) VALUES(?,'person',?,0)",
        [(e.tenant_id, f"F{i}") for i in range(40_000)])
    e.con.execute("INSERT INTO note(tenant_id,raw_transcript,created_at) VALUES(?,'x',0)",
                  (e.tenant_id,))
    e.con.execute(
        "INSERT INTO edge(tenant_id,entity_a,entity_b,relation,source_note_id,created_at) "
        "SELECT tenant_id, ?, id, 'friend', 1, 0 FROM entity "
        "WHERE tenant_id=? AND kind='person'", (e.self_id, e.tenant_id))
    m = e.neighborhood(e.self_id, 6, 3000)
    assert len(m["edges"]) == 3000 and m["more"] is True


def test_the_map_route_bounds_what_is_asked(tmp_path):
    from tests.conftest import tenant_headers
    client = _client(tmp_path)
    h = tenant_headers(42)
    client.post("/v1/notes", json={"text": "person: Arjun; edge: me friend Arjun"}, headers=h)
    for q, code in (("depth=6&limit=3000", 200), ("limit=1", 200), ("depth=7", 422),
                    ("depth=0", 422), ("limit=3001", 422), ("limit=0", 422),
                    ("limit=-5", 422), ("limit=many", 422), ("limit=99999999999999999999", 422)):
        assert client.get(f"/v1/graph?person=me&{q}", headers=h).status_code == code, q
    assert len(client.get("/v1/graph?person=me&depth=6&limit=3000",
                          headers=h).json()["edges"]) == 1


def test_every_directed_relation_has_a_name_for_both_ends():
    from relation_os.extract import (RELATION_ENDS, RELATIONS, ROLE_WALK,
                                     relation_label)
    assert set(RELATION_ENDS) == {r for r in RELATIONS if ROLE_WALK[r] != "either"}
    assert relation_label("friend", True) == relation_label("friend", False) == "friend"
    assert relation_label("plays_chess_with", True) == "plays chess with"


def test_why_reads_back_every_version_in_the_users_own_words(tmp_path):
    c = _client(tmp_path)
    c.post("/v1/notes", json={"text": "person: Arjun; hea: knee surgery @2031-08-03"},
           headers=_H7)
    r = c.post("/v1/correct", json={
        "text": "person: Arjun; hea: knee surgery @2031-08-10"}, headers=_H7).json()
    fid = r["facts"][0]["id"]
    why = c.get(f"/v1/facts/{fid}", headers=_H7).json()
    assert (why["entity"], why["text"], why["label"]) == (
        "Arjun", "knee surgery", "Sun 10 Aug")
    assert [s["label"] for s in why["sources"]] == ["Sun 10 Aug", "Sun 3 Aug"]
    assert [s["words"] for s in why["sources"]] == [
        "person: Arjun; hea: knee surgery @2031-08-10",
        "person: Arjun; hea: knee surgery @2031-08-03"]
    assert all(s["said"] and s["ago"] for s in why["sources"])
    other = {"X-User-Id": "telegram:8"}
    for bad in (f"/v1/facts/{fid}", "/v1/facts/999999"):
        assert c.get(bad, headers=other).status_code == 404
    assert c.get("/v1/facts/nope", headers=_H7).status_code == 422
    # forgotten since: still answerable, and says so
    c.post(f"/v1/forget/{fid}", headers=_H7)
    assert c.get(f"/v1/facts/{fid}", headers=_H7).json()["status"] == "stale"


def test_the_to_do_list_is_every_open_loop_paged_and_nothing_else(tmp_path):
    c = _client(tmp_path)
    for i in range(7):
        c.post("/v1/notes", json={"text": f"person: Rahul; loop: errand {i}"}, headers=_H7)
    c.post("/v1/notes", json={"text": "person: Rahul; int: chess"}, headers=_H7)
    c.post("/v1/notes", json={"text": "person: Zed; loop: not yours"},
           headers={"X-User-Id": "telegram:8"})
    seen, before = [], None
    while True:
        q = {"open": True, "limit": 3, **({"before": before} if before else {})}
        page = c.get("/v1/facts", params=q, headers=_H7).json()
        assert page["total"] == 7
        seen += [f["text"] for f in page["facts"]]
        before = page["next_before"]
        if before is None:
            break
    assert seen == [f"errand {i}" for i in reversed(range(7))]
    first = c.get("/v1/facts", params={"open": True, "limit": 1}, headers=_H7).json()
    c.post(f"/v1/loops/{first['facts'][0]['fact_id']}/resolve", headers=_H7)
    assert c.get("/v1/facts", params={"open": True}, headers=_H7).json()["total"] == 6


def test_the_offline_classifier_knows_a_denied_name_from_a_note():
    from relation_os.intent import RuleIntentClassifier
    kind = {t: RuleIntentClassifier().classify(t).kind for t in (
        "Raju is not my name", "Bunty is not Rajeev's name",
        "don't call him tonight, he's in surgery", "Arjun is not coming")}
    assert list(kind.values()) == ["correction", "correction", "note", "note"]


# ============ the lock screen: the phone takes the pushes, the bot backs it up ==
# An app on the user's phone wakes itself when the server says (`next_in`) and
# claims; the bot is offered that user only for a moment nobody claimed. So a
# push arrives ONCE — on the phone while it lives, in the chat when it does not.

class _Phone:
    """A phone as Android really runs it: an alarm at the server's moment that
    may fire late, a background look every 15 minutes, and hours when it is
    off. What it claims it shows and acks — sometimes it dies in between."""

    def __init__(self, engine, rng, off=()):
        self.e, self.rng, self.off = engine, rng, off
        self.alarm = self.periodic = 0.0

    def alive(self, t):
        return not any(lo <= t < hi for lo, hi in self.off)

    def look(self, t):
        if not self.alive(t) or t < min(self.alarm, self.periodic):
            return []
        due = self.e.claim_due(_LIVING, now=t)
        self.periodic = t + 900
        self.alarm = _db.push_at(self.e.con, self.e.tenant_id) + self.rng.choice([0, 0, 0, 60])
        shown = []
        for item in due:
            if self.rng.random() < 0.1:             # killed before showing it
                continue
            self.e.ack_notifications(item["ledger_ids"], now=t)
            shown.append(item)
        return shown


def _push_keys(who, item):
    if item["reason"] in ("overdue", "suggest"):
        return [(who, item["reason"], item["entity"], None)]
    facts = item["briefing"][:1] if item["reason"] in ("reminder", "meeting") \
        else item["briefing"]
    return [(who, item["reason"], f["text"], f["event_date"]) for f in facts]


def _phones(seed, with_phones):
    """Four users' messy day and a half, polled by the bot every minute."""
    rng = random.Random(f"phones:{seed}")
    con, start, hours = _db.connect(":memory:"), _ts(2027, 5, 3, 0, 1), 36
    engs, phones = {}, {}
    for u in range(4):
        e = make_engine(str(7000 + u), con=con)
        e.tz_name = rng.choice(_ZONES)
        _db.set_tenant_tz(con, e.tenant_id, e.tz_name)
        engs[str(7000 + u)] = e
        # one never dies, one is gone for good by noon, the rest lose hours
        off = [(), [(start + 11 * 3600, 1e12)]][u] if u < 2 else [
            (t := start + rng.uniform(4, 20) * 3600, t + rng.uniform(1, 9) * 3600)]
        phones[str(7000 + u)] = _Phone(e, random.Random(f"{seed}:{u}"), off)
        if with_phones:
            _db.set_push_app(con, e.tenant_id, True)
    ops = [o for o in _script(seed, 4, start, 1.5) if o[2] not in ("snooze", "done", "tz")]
    order, i, got = list(engs), 0, []
    for minute in range(1, hours * 60):
        t = start + minute * 60
        while i < len(ops) and ops[i][0] <= t:
            _apply(engs[order[ops[i][1]]], ops[i][0], ops[i][2], ops[i][3])
            if with_phones and rng.random() < .5:     # said in the app: it looks at once
                phones[order[ops[i][1]]].periodic = 0
            i += 1
        if with_phones:
            for s, p in phones.items():
                got += [(k, t, "phone") for item in p.look(t) for k in _push_keys(s, item)]
        for s in _db.push_roster(con, "telegram", due_by=t):
            for item in engs[s].claim_due(_LIVING, now=t):
                engs[s].ack_notifications(item["ledger_ids"], now=t)
                got += [(k, t, "bot") for k in _push_keys(s, item)]
    return got, phones


@pytest.mark.parametrize("seed", range(4))
def test_each_push_arrives_once_on_the_phone_or_in_the_chat(seed):
    alone, _ = _phones(seed, with_phones=False)
    both, phones = _phones(seed, with_phones=True)
    keys = [k for k, _, _ in both]
    timed = lambda pushes: {k: t for k, t, _ in pushes if k[1] in ("reminder", "meeting")}
    want, have = timed(alone), timed(both)
    assert want, "the script must set reminders"
    # nothing lost, and a timed push never waits past the handoff plus the
    # lease of a phone that died holding it
    end = max(t for _, t, _ in alone) - 1200
    assert {k for k, t in want.items() if t < end} <= set(have)
    late = {k: have[k] - want[k] for k in have if k in want}
    assert all(d <= _db.APP_HANDOFF_S + 900 for d in late.values()), late
    # never twice for the same minute of the same thing
    once = [k for k in keys if k[1] in ("reminder", "meeting")]
    assert len(once) == len(set(once))
    # the phone that never dies gets its own; the dead one's go to the chat
    by = {(k[0], via) for k, _, via in both}
    assert ("7000", "phone") in by
    assert all(via == "bot" for k, t, via in both
               if k[0] == "7001" and not phones["7001"].alive(t))


def test_a_phone_that_sleeps_delays_a_reminder_by_minutes_never_loses_it():
    e = make_engine("7")
    _db.set_push_app(e.con, e.tenant_id, True)
    t0 = _ts(2027, 5, 3, 12, 0)
    _say_at(e, t0, "person: me; loop: call the bank @2027-05-03 15:00")
    def look(t):
        for item in e.claim_due(_LIVING, now=t):
            e.ack_notifications(item["ledger_ids"], now=t)
    look(t0)                                          # this morning's digest...
    look(t0 + 700)                                    # ...its lease, then the phone died
    three = _ts(2027, 5, 3, 15, 0)
    assert _db.push_at(e.con, e.tenant_id) == three
    roster = lambda t: _db.push_roster(e.con, "telegram", due_by=t)
    assert roster(three) == roster(three + _db.APP_HANDOFF_S - 1) == []
    assert roster(three + _db.APP_HANDOFF_S) == ["7"]
    # a write whose timing nobody has read yet: somebody must look
    _say_at(e, t0 + 760, "person: me; loop: post the letter @2027-05-03 13:00")
    assert roster(t0 + 760) == ["7"]
    # switched off: the chat's again, to the minute
    look(t0 + 800), look(t0 + 1500)
    _db.set_push_app(e.con, e.tenant_id, False)
    assert roster(_ts(2027, 5, 3, 13, 0)) == ["7"]


def test_the_app_is_told_when_to_look_again_not_what_time_it_is(tmp_path):
    c = _client(tmp_path)
    assert c.put("/v1/notifications/app", json={"on": True}, headers=_H7).json() == {"on": True}
    first = c.post("/v1/due-briefings/claim", headers=_H7).json()
    assert first["due"] == [] and 0 < first["next_in"] <= 86400
    soon = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=20)
    c.post("/v1/tenant/tz", json={"tz": "UTC"}, headers=_H7)
    c.post("/v1/notes", headers=_H7, json={
        "text": f"person: me; loop: call the bank @{soon.date()} {soon:%H:%M}"})
    due = c.post("/v1/due-briefings/claim", headers=_H7).json()
    c.post("/v1/notifications/ack", headers=_H7,
           json={"ids": [i for d in due["due"] for i in d["ledger_ids"]]})
    assert c.post("/v1/due-briefings/claim", headers=_H7).json()["next_in"] <= 1200
    assert c.put("/v1/notifications/app", json={"on": "sure"}, headers=_H7).status_code in (
        200, 422)
    assert c.put("/v1/notifications/app", json={}, headers=_H7).status_code == 422


def test_linking_keeps_the_phone_as_the_place_pushes_arrive(tmp_path, monkeypatch):
    c, _ = _app(tmp_path, monkeypatch)
    ravi = _Chat(tmp_path, monkeypatch, c=c)
    ravi.say("person: Arjun; int: chess")
    app = _sign_in(c)
    c.put("/v1/notifications/app", json={"on": True}, headers=_as(app))
    code = c.post("/v1/auth/link", headers=_as(app)).json()["code"]
    r = c.post("/v1/auth/link/confirm", json={"code": code, "confirm": True},
               headers={"X-User-Id": f"telegram:{ravi.uid}"})
    assert r.status_code == 200, r.text
    con = c.app.state.make_engine(f"telegram:{ravi.uid}").con
    assert [r[0] for r in con.execute("SELECT push_app FROM tenant t JOIN tenant_identity i "
                                      "ON i.tenant_id=t.id WHERE i.provider='telegram'")] == [1]


# ============ the contact hoarder's leftovers: "same person?" ==================

def _csv(c, rows, headers=_H7):
    body = "Name,Phone\n" + "\n".join(f"{n},{p}" for n, p in rows) + "\n"
    r = c.post("/v1/import/contacts", headers=headers,
               files={"file": ("people.csv", body)})
    assert r.status_code == 200, r.text
    return r.json()


def _pairs(c, headers=_H7):
    page = c.get("/v1/same-person", headers=headers).json()
    assert page["total"] == len(page["questions"])
    return page["questions"]


def test_what_an_import_could_not_decide_waits_for_an_answer(tmp_path):
    c = _client(tmp_path)
    _csv(c, [("Mom", "+91 90000 11111"), ("Arjun Rao", "+91 90000 22222")])
    out = _csv(c, [("Amma", "+91 90000 11111"), ("Arjun Rao", "+91 90000 33333"),
                   ("Zed", "+91 90000 44444")])
    assert len(out["needs_review"]) == 2
    qs = _pairs(c)
    assert [(q["a"]["name"], q["b"]["name"], q["reason"]) for q in qs] == [
        ("Mom", "Amma", "identifier"), ("Arjun Rao", "Arjun Rao", "name")]
    assert qs[1]["a"]["contacts"] != qs[1]["b"]["contacts"]    # what tells them apart
    # yes: the newer card folds into the older; its name and number stay
    done = c.post(f"/v1/same-person/{qs[0]['id']}", json={"same": True}, headers=_H7).json()
    assert done == {"same": True, "entity_id": qs[0]["a"]["id"], "name": "Mom"}
    hit = c.get("/v1/entities", params={"q": "amma"}, headers=_H7).json()["entities"]
    assert [e["canonical_name"] for e in hit] == ["Mom"]
    # no: two people, and never asked again
    assert c.post(f"/v1/same-person/{qs[1]['id']}", json={"same": False},
                  headers=_H7).json()["same"] is False
    assert _pairs(c) == []
    # a second tap, a wrong id, someone else's question, junk
    for qid in (qs[0]["id"], qs[1]["id"], 999):
        assert c.post(f"/v1/same-person/{qid}", json={"same": True},
                      headers=_H7).status_code == 404
    assert c.post("/v1/same-person/1", json={}, headers=_H7).status_code == 422
    assert _pairs(c, {"X-User-Id": "telegram:8"}) == []


def test_another_users_question_is_not_yours_to_answer(tmp_path):
    c = _client(tmp_path)
    _csv(c, [("Mom", "+91 90000 11111")])
    _csv(c, [("Amma", "+91 90000 11111")])
    q = _pairs(c)[0]
    assert c.post(f"/v1/same-person/{q['id']}", json={"same": True},
                  headers={"X-User-Id": "telegram:8"}).status_code == 404
    assert len(_pairs(c)) == 1


@pytest.mark.parametrize("seed", range(5))
def test_random_answers_and_merges_leave_no_question_about_nobody(seed):
    """A hoarder's three phones imported in a row, then merges from anywhere —
    the review screen, /merge in the chat — in any order: every open question
    is about two living people, each pair asked once, "different" stays
    answered, and it all survives a restore."""
    rng = random.Random(f"same:{seed}")
    e = make_engine()
    names = ["Arjun Rao", "Meera", "Mom", "Amma", "Sahal", "Ins Ravi"]
    for f in range(3):
        e.import_contacts([{"name": rng.choice(names), "contacts": [
            {"channel": "phone", "value": f"+91 90000 000{rng.randint(10, 16)}"}]}
            for _ in range(10)], source=f"phone{f}.csv")
    different = set()
    for _ in range(25):
        people = [r[0] for r in e.con.execute(
            "SELECT id FROM entity WHERE tenant_id=? AND kind='person'", (e.tenant_id,))]
        qs, total = e.same_person_questions()
        assert len({(q["a"]["id"], q["b"]["id"]) for q in qs}) == len(qs)
        assert {i for q in qs for i in (q["a"]["id"], q["b"]["id"])} <= set(people)
        if qs and rng.random() < .7:
            q = rng.choice(qs)
            same = rng.random() < .5
            e.answer_same_person(q["id"], same)
            pair = (q["a"]["id"], q["b"]["id"])
            different = {p for p in different if not (same and pair[1] in p)}
            if not same:
                different.add(pair)
        elif len(people) > 2:
            dup, target = rng.sample(people, 2)
            e.merge_entity(dup, target)
            different = {p for p in different if dup not in p}
        still = {(q["a"]["id"], q["b"]["id"]) for q in e.same_person_questions()[0]}
        assert not still & different
    before = [(q["a"]["name"], q["b"]["name"], q["reason"])
              for q in e.same_person_questions()[0]]
    dump = e.export()
    e.import_graph(e.prepare_import(dump))
    assert [(q["a"]["name"], q["b"]["name"], q["reason"])
            for q in e.same_person_questions()[0]] == before
    assert e.con.execute("PRAGMA foreign_key_check").fetchall() == []
    e.clear()
    assert e.same_person_questions() == ([], 0)


def test_a_dump_with_a_made_up_answer_is_refused():
    e = make_engine()
    e.import_contacts([{"name": n, "contacts": [{"channel": "phone", "value": "+91 90000 11111"}]}
                       for n in ("Mom", "Amma")])
    for field, bad in (("status", "merged?"), ("reason", "vibes"), ("entity_b", 999)):
        dump = e.export()
        dump["same_person"][0][field] = bad
        with pytest.raises(ValueError):
            e.import_graph(e.prepare_import(dump))
        assert len(e.same_person_questions()[0]) == 1        # nothing was touched


def test_your_own_number_in_the_contacts_never_offers_to_merge_you():
    e = make_engine()
    e.ingest("person: me; contact: phone +91 90000 11111")
    e.import_contacts([{"name": "Office desk", "contacts": [
        {"channel": "phone", "value": "+91 90000 11111"}]}])
    assert e.same_person_questions() == ([], 0)


# ============ Pip's week: what the last seven days left behind =================

def test_a_busy_week_is_counted_as_it_happened():
    e = make_engine()
    now = _ts(2027, 5, 9, 20)                        # Sunday evening
    day = lambda d, h=12: _ts(2027, 5, d, h)
    _say_at(e, day(1), "person: Oldie; int: golf")                     # before the week
    _say_at(e, day(3, 0), "person: Arjun; alias: AJ; int: chess; call:")
    _say_at(e, day(4), "person: Meera; int: tea; met: lunch")
    _say_at(e, day(5), "person: Meera; call:")
    _say_at(e, day(5), "person: Arjun; loop: return his tripod")
    _say_at(e, day(5), "person: me; loop: take meds @2027-05-05 08:00 !daily")
    loops = {r["text"]: r["id"] for r in e.con.execute("SELECT id, text FROM fact WHERE is_loop=1")}
    e.resolve_loop(loops["return his tripod"], now=day(6))
    e.resolve_loop(loops["return his tripod"], now=day(6))             # a double tap
    e.resolve_loop(loops["take meds"], now=day(7, 9))
    # a person is made when their note is saved, on the real clock; these notes
    # were said on days of our own choosing
    for name, d in (("Oldie", 1), ("Arjun", 3), ("Meera", 4)):
        e.con.execute("UPDATE entity SET created_at=? WHERE canonical_name=?", (day(d), name))
    r = e.recap(now=now)
    assert (r["start"], r["end"], r["label"]) == (
        "2027-05-03", "2027-05-09", "Mon 3 May – Sun 9 May")
    assert r["people"] == 3
    assert [p["name"] for p in r["new_people"]["people"]] == ["Meera", "Arjun"]
    assert r["names"] == [{"entity_id": _pid(e, "Arjun"), "name": "Arjun", "alias": "AJ"}]
    assert r["catch_ups"] == {"count": 3, "people": 2}
    assert r["done"] == 2
    # told on the 5th after 8: due 6, 7, 8, 9 — one ticked, three went by... the
    # 9th is still today
    assert r["missed"] == 2
    assert r["asked"] == r["asked_before"] == 0
    # the week before knew only Oldie
    quiet = e.recap(now=_ts(2027, 5, 2, 20))
    assert quiet["new_people"]["count"] == 1 and quiet["new_facts"] == 1


def test_a_routine_that_was_ended_is_not_a_thing_done():
    e = make_engine()
    t = _ts(2027, 5, 5)
    _say_at(e, t, "person: me; loop: take meds @2027-05-05 08:00 !daily")
    fid = e.con.execute("SELECT id FROM fact WHERE is_loop=1").fetchone()[0]
    e.resolve_loop(fid, series=True, now=t)
    assert e.recap(now=t)["done"] == 0


def test_a_question_asked_this_week_counts_once_and_only_this_week():
    e = make_engine()
    t = _ts(2027, 5, 9)
    for who in ("Arjun Rao", "Arjun Menon"):
        _say_at(e, t - 9 * 86400, f"person: {who}; int: chess")
    _say_at(e, t - 8 * 86400, "person: Arjun; int: golf")
    _say_at(e, t - 86400, "person: Arjun; int: tea")
    r = e.recap(now=t)
    assert (r["asked"], r["asked_before"]) == (1, 1)


def test_the_recap_reads_the_week_never_the_graph(tmp_path):
    e = make_engine()
    e.ingest("person: Arjun; alias: AJ; int: chess; call:")
    traced: list[str] = []
    e.con.set_trace_callback(traced.append)
    e.recap()
    e.con.set_trace_callback(None)
    plans = {s: " | ".join(r[3] for r in e.con.execute("EXPLAIN QUERY PLAN " + s))
             for s in traced if s.lstrip().startswith("SELECT")}
    assert not [(s, p) for s, p in plans.items() if "SCAN" in p.replace("SCAN (", "")], plans
    spans = [p for s, p in plans.items() if "created_at>=" in s]
    assert len(spans) >= 4                       # each by its date index, none by tenant
    assert all("note_created" in p or "entity_created" in p for p in spans), plans
    assert "fact_source_note" in " ".join(spans)
    c = _client(tmp_path)
    assert c.get("/v1/recap", headers=_H7).json()["new_facts"] == 0
    for bad in (0, 32, "x"):
        assert c.get("/v1/recap", params={"days": bad}, headers=_H7).status_code == 422


def test_a_v17_file_gains_the_questions_and_keeps_its_people(tmp_path):
    from relation_os import db
    path = tmp_path / "old.db"
    con = db._open(str(path))
    for m in db.MIGRATIONS[:17]:
        db._apply_step(con, m)
    con.execute("INSERT INTO tenant(id, created_at) VALUES(1, 0)")
    con.execute("INSERT INTO entity(id, tenant_id, canonical_name, kind, created_at) "
                "VALUES(5, 1, 'Mom', 'person', 0)")
    con.commit()
    con.close()
    up = db.upgrade_file(str(path))
    assert (up.from_version, up.to_version) == (17, db.SCHEMA_VERSION)
    con = db.connect(str(path))
    assert con.execute("SELECT push_app FROM tenant").fetchone()[0] == 0
    assert con.execute("SELECT canonical_name FROM entity").fetchone()[0] == "Mom"
    assert con.execute("SELECT count(*) FROM same_person").fetchone()[0] == 0


def test_a_lost_phone_signed_out_from_the_chat_stops_taking_the_pushes(tmp_path, monkeypatch):
    c, _ = _app(tmp_path, monkeypatch)
    a, b = _sign_in(c), _sign_in(c, device="Tablet")
    c.put("/v1/notifications/app", json={"on": True}, headers=_as(a))
    con = c.app.state.make_engine("google:g-ravi").con
    taking = lambda: con.execute("SELECT push_app FROM tenant t JOIN tenant_identity i ON "
                                 "i.tenant_id=t.id WHERE i.subject='g-ravi'").fetchone()[0]
    assert c.delete(f"/v1/auth/sessions/{a['session_id']}", headers=_as(b)).status_code == 200
    assert taking() == 1                         # the tablet still can
    assert c.post("/v1/auth/sign-out", headers=_as(b)).status_code == 200
    assert taking() == 0


# ============ the newlywed: "Disha is my wife", after "my wife" =================
# Live finding (a phone screenshot): "I went to Ooty with my wife" kept
# "me spouse wife", then "Disha is my wife" answered "Nothing worth saving".
# "wife" had become a person's NAME, so the real one either minted a second
# person and orphaned the first, or changed something no receipt showed; and
# with Disha already on record, "my wife" minted a "wife" who REPLACED her.

def _ext(people=(), edges=(), aliases=None, facts=(), new=()):
    return Extraction(
        entities=[EntityOut(p, "person", is_new=p in new) for p in people],
        edges=[EdgeOut(*e) for e in edges], aliases=copy.deepcopy(aliases or {}),
        facts=[FactOut(p, t, "fam") for p, t in facts])


def _tell(e, text, ext):
    """One message whose model answered `ext`, through the server's write path."""
    e.extractor = _Fixed(lambda: copy.deepcopy(ext))
    return e.defer_or_ingest(text)


def _ties(e):
    names = {r[0]: r[1] for r in e.con.execute("SELECT id, canonical_name FROM entity")}
    return sorted((names[r[0]], r[1], names[r[2]]) for r in e.con.execute(
        "SELECT entity_a, relation, entity_b FROM edge WHERE tenant_id=? "
        "AND status='active'", (e.tenant_id,)))


# (relation, the word said, the way the edge reads with a name in it)
_ROLES = [("spouse", w) for w in ("wife", "husband", "partner")] + \
         [("parent", w) for w in ("dad", "Amma", "achan", "mother")] + \
         [("child", w) for w in ("daughter", "son")] + \
         [("sibling", w) for w in ("brother", "chechi", "sis")] + \
         [("reports_to", w) for w in ("boss", "manager")]


def _edge(rel, name):
    return ("user", rel, name) if rel == "reports_to" else (name, rel, "user")


_NAMING_SHAPES = {                       # what a model makes of "Zoya is my <w>"
    "edge": lambda r, w: _ext(["Zoya"], [_edge(r, "Zoya")]),
    "edge and fact": lambda r, w: _ext(["Zoya"], [_edge(r, "Zoya")],
                                       facts=[("Zoya", f"is my {w}")]),
    "both people": lambda r, w: _ext(["Zoya", w], [_edge(r, "Zoya")]),
    "each to the other": lambda r, w: _ext(["Zoya", w], [("Zoya", r, w)]),
    "role as nickname": lambda r, w: _ext(["Zoya"], [_edge(r, "Zoya")], {"Zoya": [f"my {w}"]}),
    "name as nickname": lambda r, w: _ext([f"my {w}"], [], {f"my {w}": ["Zoya"]}),
    "user's": lambda r, w: _ext(["Zoya"], [], {f"user's {w}": ["Zoya"]}),
    "only the person": lambda r, w: _ext(["Zoya"]),
    "nothing at all": lambda r, w: _ext(),
}


@pytest.mark.parametrize("shape", _NAMING_SHAPES)
@pytest.mark.parametrize("rel, word", _ROLES)
def test_naming_someone_known_only_by_a_role(rel, word, shape):
    e = make_engine()
    _tell(e, f"went to Ooty with my {word}",
          _ext([f"my {word}"], [], facts=[(f"my {word}", "loved the Ooty trip")]))
    assert _names(e) == [word]                   # the reference, not "my wife"
    before = _pid(e, word)
    r = _tell(e, f"Zoya is my {word}", _NAMING_SHAPES[shape](rel, word))
    assert r["pending_reference"] is None
    assert _names(e) == ["Zoya"] and _pid(e, "Zoya") == before     # one person, renamed
    assert "loved the Ooty trip" in _live_facts(e)
    assert len(_ties(e)) == 1                    # one relationship, whichever way said
    named = e.note_writeset(r["note_id"])["named"]
    assert [n["name"] for n in named] == ["Zoya"] and named[0]["hint"]
    # "my <role>" is still a way to reach them, for a note and for a lookup
    assert e.resolve_lookup(f"my {word}")[:2] == (e.BIND, before)
    _tell(e, f"my {word} likes tea", _ext([word], facts=[(word, "likes tea")]))
    assert _names(e) == ["Zoya"]


@pytest.mark.parametrize("rel, word", _ROLES)
def test_a_name_first_then_the_role_never_mints_or_replaces(rel, word):
    e = make_engine()
    _tell(e, f"Zoya is my {word}", _ext(["Zoya"], [_edge(rel, "Zoya")]))
    ties = _ties(e)
    r = _tell(e, f"went to Ooty with my {word}",
              _ext([word], [_edge(rel, word)], facts=[("user", "went to Ooty")]))
    assert r["pending_reference"] is None
    assert _names(e) == ["Zoya"] and _ties(e) == ties
    again = _tell(e, f"Zoya is my {word}", _ext(["Zoya"], [_edge(rel, "Zoya")]))
    assert again["about"] == [_pid(e, "Zoya")]   # understood, nothing new to write
    assert not any(e.note_writeset(again["note_id"]).values())


def test_the_screenshot_through_the_server_the_bot_and_a_retry(tmp_path, monkeypatch):
    c = _client(tmp_path)
    said = {"I went to Ooty with my wife on last Friday":
            _ext(["wife"], [("user", "spouse", "wife")],
                 facts=[("user", "went to Ooty with wife on last Friday")]),
            "Disha is my wife": _ext(["Disha"])}
    real = Engine.prepare_note

    def prepare(self, transcript, *a, **k):
        self.extractor = _Fixed(lambda: copy.deepcopy(said[transcript]))
        return real(self, transcript, *a, **k)
    monkeypatch.setattr(Engine, "prepare_note", prepare)
    ask = lambda t, key: c.post("/v1/notes", json={"text": t}, headers={**_H7,
                                "Idempotency-Key": key}).json()
    ask("I went to Ooty with my wife on last Friday", "a")
    first = ask("Disha is my wife", "b")
    assert [(p["name"], p["hint"]) for p in first["named"]] == [("Disha", "your spouse")]
    assert first["known"] == []
    replay = ask("Disha is my wife", "b")        # the reply was lost: same receipt
    assert replay["replayed"] and replay["named"] == first["named"]
    told = ask("Disha is my wife", "c")          # said again another day
    assert told["named"] == [] and [p["name"] for p in told["known"]] == ["Disha"]
    bot = _bot_on(c, monkeypatch)
    out = bot._render_note(first)
    assert "Disha (your spouse)" in _text(out) and "nothing worth" not in _text(out)
    out = _text(bot._render_note(told))
    assert "I already have that" in out and "Disha (your spouse)" in out


@pytest.mark.parametrize("text", [
    "Disha is my wife's friend", "Disha is not my wife", "Disha is my ex-wife",
    "I told my wife Disha is coming", "my wife called Disha", "Is Disha coming with my wife",
    "Disha, my wife and I went out", "Disha met my wife"])
def test_a_note_that_does_not_say_who_she_is_names_nobody(text):
    e = make_engine()
    _tell(e, "with my wife", _ext(["wife"], [("user", "spouse", "wife")]))
    _tell(e, text, _ext(["Disha"], facts=[("Disha", "came up")]))
    assert _names(e) == ["wife", "Disha"]
    assert _ties(e) == [("me", "spouse", "wife")]


@pytest.mark.parametrize("text", ["this is my wife", "She is my boss", "the doctor is my sister",
                                  "hello there", "my wife is pregnant", "who is my boss"])
def test_an_empty_answer_is_not_filled_with_junk(text):
    e = make_engine()
    _tell(e, text, _ext())
    assert _names(e) == []


def test_dad_is_not_mom_and_a_word_never_said_of_anyone_asks():
    e = make_engine()
    _tell(e, "Dad has a checkup", _ext(["Dad"], facts=[("Dad", "checkup")]))
    _tell(e, "Mom called", _ext(["Mom"], facts=[("Mom", "called")]))
    assert _names(e) == ["Dad", "Mom"]
    _tell(e, "Abdul is my father", _ext(["Abdul"], [("Abdul", "parent", "user")]))
    assert _names(e) == ["Abdul", "Mom"]         # Dad's name, never Mom's
    dad, mom = _pid(e, "Abdul"), _pid(e, "Mom")
    for w in ("dad", "my father", "achan", "papa"):
        assert e.resolve_lookup(w)[:2] == (e.BIND, dad), w
    assert e.resolve_lookup("my mother")[:2] == (e.BIND, mom)
    # a sister recorded without anyone saying which word: a question, not a guess
    _tell(e, "Riya and I grew up together", _ext(["Riya"], [("Riya", "sibling", "user")]))
    r = _tell(e, "my sister called", _ext(["sister"], facts=[("sister", "called")]))
    assert r["pending_reference"].candidate_ids == [_pid(e, "Riya")]
    e.select_reference(r["pending_reference"].id, _pid(e, "Riya"))
    assert _tell(e, "my sister is home", _ext(["sister"], facts=[("sister", "is home")]))[
        "pending_reference"] is None             # answered once, never again
    assert _names(e) == ["Abdul", "Mom", "Riya"]


def test_two_brothers_and_a_friend_stay_themselves():
    e = make_engine()
    for who in ("Rahul", "Arun"):
        _tell(e, f"{who} is my brother", _ext([who], [(who, "sibling", "user")]))
    r = _tell(e, "my brother called", _ext(["brother"], facts=[("brother", "called")]))
    assert sorted(r["pending_reference"].candidate_ids) == sorted(
        [_pid(e, "Rahul"), _pid(e, "Arun")])
    for who in ("Neha", "Sara"):                 # "friend" names nobody in particular
        _tell(e, f"{who} is my friend", _ext([who], [(who, "friend", "user")]))
    assert {"Neha", "Sara"} <= set(_names(e))


def test_a_known_contact_named_as_the_wife_takes_what_the_placeholder_held():
    e = make_engine()
    e.import_contacts([{"name": "Disha", "contacts": [{"channel": "phone", "value": "+91 90000 12345"}]}])
    disha = _pid(e, "Disha")
    _tell(e, "my wife had surgery", _ext(["wife"], facts=[("wife", "had surgery")]))
    r = _tell(e, "Disha is my wife", _ext(["Disha"], [("Disha", "spouse", "user")]))
    assert r["pending_reference"] is None
    assert _names(e) == ["Disha"] and _pid(e, "Disha") == disha
    assert e.active_facts(disha)[0]["text"] == "had surgery"
    assert _ties(e) == [("Disha", "spouse", "me")] or _ties(e) == [("me", "spouse", "Disha")]


def test_a_second_wife_by_name_still_asks_and_remarriage_moves_the_word():
    e = make_engine()
    _tell(e, "Disha is my wife", _ext(["Disha"], [("Disha", "spouse", "user")]))
    _tell(e, "met Priya", _ext(["Priya"], facts=[("Priya", "met")]))
    r = _tell(e, "Priya is my wife", _ext(["Priya"], [("Priya", "spouse", "user")]))
    ref = r["pending_reference"]                 # a NAMED spouse is a contradiction
    assert ref is not None and ref.conflict["relation"] == "spouse"
    e.select_reference(ref.id, _pid(e, "Priya"))
    assert e.resolve_lookup("my wife")[:2] == (e.BIND, _pid(e, "Priya"))


def test_an_edited_name_is_taken_back_and_the_placeholder_waits_again():
    from relation_os.engine import ClientRequest
    e = make_engine()
    _tell(e, "my wife loves Ooty", _ext(["wife"], facts=[("wife", "loves Ooty")]))
    for text, key, revises in (("Nisha is my wife", "k1", None), ("Disha is my wife", "k2", "k1")):
        name = text.split()[0]
        e.extractor = _Fixed(lambda: _ext([name], [(name, "spouse", "user")]))
        e.defer_or_ingest(text, request=ClientRequest.of(key, text), revises=revises)
    assert _names(e) == ["Disha"]
    assert "Nisha" not in e.alias_names(_pid(e, "Disha"))
    assert e.active_facts(_pid(e, "Disha"))[0]["text"] == "loves Ooty"


def test_someone_elses_wife_is_named_the_same_way_and_never_mine():
    e = make_engine()
    _tell(e, "my wife is home", _ext(["wife"], facts=[("wife", "is home")]))
    _tell(e, "Arjun's wife is a doctor", _ext(["Arjun"], facts=[("Arjun's wife", "is a doctor")]))
    _tell(e, "Priya is Arjun's wife", _ext(["Priya", "Arjun"], [("Priya", "spouse", "Arjun")]))
    assert sorted(_names(e)) == ["Arjun", "Priya", "wife"]
    assert e.active_facts(_pid(e, "Priya"))[0]["text"] == "is a doctor"
    # "my wife's brother" hangs on my wife, not on someone called "my wife"
    _tell(e, "Disha is my wife", _ext(["Disha"]))
    _tell(e, "my wife's brother is Kiran", _ext([], aliases={"my wife's brother": ["Kiran"]}))
    assert ("Disha", "sibling", "Kiran") in _ties(e)


def test_naming_survives_a_restore_and_stays_in_its_tenant():
    e = make_engine("alice")
    _tell(e, "my wife is home", _ext(["wife"], facts=[("wife", "is home")]))
    from relation_os.db import ensure_tenant
    from tests.conftest import identity
    bob = Engine(e.con, e.extractor, ensure_tenant(e.con, identity("bob")))
    _tell(bob, "Zoya is my wife", _ext(["Zoya"]))
    assert _names(e) == ["wife"]
    e.import_graph(e.prepare_import(json.loads(json.dumps(e.export()))))
    _tell(e, "Disha is my wife", _ext(["Disha"]))
    assert _names(e) == ["Disha"] and _names(bob) == ["Zoya"]


def test_my_wife_in_a_question_reaches_her_by_the_relationship():
    from relation_os.answer import Synthesizer
    e = make_engine()
    _tell(e, "Disha is my wife", _ext(["Disha"], [("user", "spouse", "Disha")],
                                      facts=[("Disha", "allergic to peanuts")]))
    assert "wife" not in e.alias_names(_pid(e, "Disha"))
    s = Synthesizer(e, None)
    assert s.detect_people("what is my wife allergic to?") == [(_pid(e, "Disha"), "Disha")]
    assert s.detect_people("what is my dad allergic to?") == []


def test_alias_command_names_a_placeholder():
    e = make_engine()
    _tell(e, "my wife is home", _ext(["wife"], facts=[("wife", "is home")]))
    e.add_alias_explicit("wife", "Disha")
    assert _names(e) == ["Disha"]


@pytest.mark.parametrize("seed", range(25))
def test_a_family_told_in_any_order_any_shape_is_the_same_family(seed):
    """Each relative is mentioned by role, by name and by "<name> is my <role>",
    shuffled, each answered in a random model shape. However it was told: one
    person each, every word reaches the right one, nobody left called a role."""
    import random
    rng = random.Random(seed)
    family = [("spouse", ("wife", "partner"), "Disha"), ("parent", ("dad", "father", "achan"), "Abdul"),
              ("parent", ("mom", "amma"), "Laila"), ("child", ("daughter",), "Zara"),
              ("reports_to", ("boss", "manager"), "Ravi")]
    e = make_engine()
    says = []
    for rel, words, name in family:
        w = rng.choice(words)
        shape = _NAMING_SHAPES[rng.choice(list(_NAMING_SHAPES))](rel, w)
        shape = json.loads(json.dumps(shape.to_json()).replace("Zoya", name))
        says.append((f"{name} is my {w}", Extraction.from_json(shape)))
        for _ in range(rng.randint(1, 3)):
            v = rng.choice(words)
            says.append((f"my {v} said hi", _ext([rng.choice([v, f"my {v}"])],
                                                 facts=[(v, f"said hi {len(says)}")])))
    rng.shuffle(says)
    for text, ext in says:
        assert _tell(e, text, ext)["pending_reference"] is None, text
    assert sorted(_names(e)) == sorted(n for *_, n in family)
    for rel, words, name in family:
        for w in words:
            assert e.resolve_lookup(f"my {w}")[:2] == (e.BIND, _pid(e, name)), (w, name)
    assert len(_live_facts(e)) >= sum(1 for t, _ in says if "said hi" in t)
    assert len(_ties(e)) == len(family)


def test_the_role_reads_are_index_seeks():
    e = make_engine()
    _tell(e, "my wife is home", _ext(["wife"], facts=[("wife", "is home")]))
    seen = []
    e.con.set_trace_callback(seen.append)
    e.own_role_people("my wife")
    e.own_role_people("dad")
    e._unnamed(_pid(e, "wife"))
    e.con.set_trace_callback(None)
    for sql in seen:
        plan = " ".join(r[3] for r in e.con.execute("EXPLAIN QUERY PLAN " + sql))
        assert "SCAN" not in plan, (sql, plan)


# ============ who you talk to: people, not companies or places =================

@pytest.mark.parametrize("kind, talk, rhythm", [
    ("person", True, True), ("group", False, True), ("org", False, False),
    ("place", False, False), ("event", False, False), ("thing", False, False)])
def test_only_people_are_offered_calls_and_the_server_refuses_what_it_does_not_offer(
        tmp_path, monkeypatch, kind, talk, rhythm):
    from relation_os import er
    c = _client(tmp_path)
    e = c.app.state.make_engine("telegram:7")
    pid = er.create_entity(e.con, "Technopark", kind, e.tenant_id)
    e.con.commit()
    card = c.get(f"/v1/facts?entity_id={pid}", headers=_H7).json()
    assert (card["touchable"], card["rhythmic"]) == (talk, rhythm)
    r = c.post(f"/v1/entities/{pid}/touch", json={"channel": "call"}, headers=_H7)
    assert r.status_code == (200 if talk else 404)
    r = c.put(f"/v1/entities/{pid}/cadence", json={"every_days": 30}, headers=_H7)
    assert (r.status_code == 200) is rhythm
    bot = _bot_on(c, monkeypatch)
    reply = bot._render_facts(card, "Technopark")
    assert bool(getattr(reply, "buttons", None)) is talk
    assert ("no conversation" in _text(reply)) is False or talk


# ============ the describer: "my company", "my doctor", "Arjun's bike" =========
# "wife" was one word of a class: any description of something was stored as its
# NAME. "my company is hiring" replaced Voicestack with an org called "company";
# "my bike is a RE Meteor" left the bike's history on a second thing; and the
# first fix read "Arjun's wife" as the note-taker's own.

def _x(ents=(), edges=(), aliases=None, facts=()):
    return Extraction(entities=[EntityOut(m, k) for m, k in ents],
                      edges=[EdgeOut(*e) for e in edges],
                      aliases=copy.deepcopy(aliases or {}),
                      facts=[FactOut(p, t, "int") for p, t in facts])


# noun, kind, relation the model writes, the real name, does naming ask?
_MINE = [("company", "org", "works_at", "Voicestack"), ("workplace", "org", "works_at", "Zoho"),
         ("college", "org", "studied_at", "MEC"), ("school", "org", "studied_at", "St. Mary's"),
         ("startup", "org", "leads", "Crumbs"), ("hometown", "place", "located_in", "Ooty"),
         ("home town", "place", "hometown", "Munnar"),
         ("flat", "place", None, "Skyline 4B"), ("bike", "thing", "owns", "RE Meteor"),
         ("favourite book", "thing", None, "Deep Work"), ("dog", "thing", "owns", "Bruno"),
         ("doctor", "person", None, "Menon"), ("uncle", "person", None, "Ravi"),
         ("best friend", "person", "friend", "Neha"), ("landlord", "person", None, "Thomas")]


@pytest.mark.parametrize("said_my", [True, False])       # the model kept "my", or dropped it
@pytest.mark.parametrize("noun, kind, rel, name", _MINE)
def test_whatever_my_x_is_naming_it_fills_the_one_already_there(noun, kind, rel, name, said_my):
    e = make_engine()
    m = f"my {noun}" if said_my else noun
    edge = lambda n: [("user", rel, n)] if rel else []
    _tell(e, f"my {noun} was mentioned", _x([(m, kind)], edge(m), facts=[(m, "came up")]))
    first = _pid(e, _names(e)[0])
    r = _tell(e, f"my {noun} is {name}", _x([(name, kind)], edge(name)))
    assert r["pending_reference"] is None
    assert _names(e) == [name] and _pid(e, name) == first
    assert "came up" in _live_facts(e) and len(_ties(e)) == (1 if rel else 0)
    assert [n["name"] for n in e.note_writeset(r["note_id"])["named"]] == [name]
    if noun != "best friend":                    # many may be a friend; one is my bike
        assert e.resolve_lookup(f"my {noun}", None)[:2] == (e.BIND, first)
        _tell(e, f"my {noun} came up again", _x([(m, kind)], facts=[(m, "again")]))
        assert _names(e) == [name]


def test_the_company_on_record_is_never_replaced_by_the_word_company():
    e = make_engine()
    _tell(e, "I work at Voicestack", _x([("Voicestack", "org")], [("user", "works_at", "Voicestack")]))
    for m in ("company", "my company", "my workplace", "user's company"):
        r = _tell(e, "my company is hiring, my workplace is noisy",
                  _x([(m, "org")], [("user", "works_at", m)], facts=[(m, "is hiring")]))
        assert r["pending_reference"] is None
    assert _names(e) == ["Voicestack"]
    assert _ties(e) == [("me", "works_at", "Voicestack")]
    # a new job moves the word with it
    _tell(e, "I work at Zoho now", _x([("Zoho", "org")], [("user", "works_at", "Zoho")]))
    assert e.resolve_lookup("my company", None)[:2] == (e.BIND, _pid(e, "Zoho"))


@pytest.mark.parametrize("name, kind", [("Ravi", "person"), ("Neha", "person")])
def test_is_my_uncle_may_be_another_uncle_so_it_is_asked(name, kind):
    noun = {"Ravi": "uncle", "Neha": "friend"}[name]
    for pick_him in (True, False):
        e = make_engine()
        _tell(e, f"my {noun} had surgery", _x([(f"my {noun}", kind)], facts=[(f"my {noun}", "had surgery")]))
        held = _pid(e, f"my {noun}")
        ref = _tell(e, f"{name} is my {noun}", _x([(name, kind)]))["pending_reference"]
        assert (ref.reference, ref.candidate_ids) == (name, [held])
        e.select_reference(ref.id, held if pick_him else None)
        assert _names(e) == ([name] if pick_him else [f"my {noun}", name])
        owner = _pid(e, name if pick_him else f"my {noun}")
        assert [f["text"] for f in e.active_facts(owner)] == ["had surgery"]


_THEIRS = [("Arjun's {w} is here", True), ("met Arjun, his {w} is here", True),
           ("Arjun came with his {w}", True)]


@pytest.mark.parametrize("word, kind, rel", [
    ("wife", "person", "spouse"), ("dad", "person", "parent"), ("boss", "person", "reports_to"),
    ("doctor", "person", None), ("bike", "thing", "owns")])
@pytest.mark.parametrize("text, _", _THEIRS)
def test_someone_elses_is_never_mine_however_short_the_model_wrote_it(word, kind, rel, text, _):
    e = make_engine()
    mine = _x([("Zoya", kind)], [("user", "owns", "Zoya")] if kind == "thing" else [])
    _tell(e, f"my {word} is Zoya", mine)
    before, ties = _pid(e, "Zoya"), _ties(e)
    said = text.format(w=word)
    edge = [("dad", "parent", "Arjun")] if rel == "parent" else [("Arjun", rel, word)] if rel else []
    r = _tell(e, said, _x([("Arjun", "person"), (word, kind)], edge, facts=[(word, "is here")]))
    assert r["pending_reference"] is None, said
    assert e.active_facts(before) == []          # nothing of theirs landed on mine
    assert set(ties) <= set(_ties(e))
    assert e.resolve_lookup(f"my {word}", None)[:2] == (e.BIND, before)
    # and theirs is one entity, named in place when a role says who it is
    if rel in ("spouse", "parent", "reports_to"):
        tie = ("Omar", "parent", "Arjun") if rel == "parent" else ("Arjun", rel, "Omar")
        n = len(_names(e))
        named = _tell(e, "Omar it is", _x([("Omar", "person"), ("Arjun", "person")], [tie],
                                          {"Arjun's " + word: ["Omar"]}))
        assert named["pending_reference"] is None and len(_names(e)) == n


def test_someone_elses_company_is_an_org_not_a_person_called_that():
    e = make_engine()
    _tell(e, "Arjun's company is hiring", _x([("Arjun", "person")], facts=[("Arjun's company", "is hiring")]))
    assert {r[0] for r in e.con.execute("SELECT kind FROM entity WHERE canonical_name LIKE '%company'")} == {"org"}
    r = _tell(e, "Arjun works at Zoho", _x([("Arjun", "person"), ("Zoho", "org")], [("Arjun", "works_at", "Zoho")]))
    assert r["pending_reference"] is None        # live: "which Arjun?" — Arjun, or "Arjun's company"
    assert _names(e) == ["Arjun", "Zoho"]
    assert [f["text"] for f in e.active_facts(_pid(e, "Zoho"))] == ["is hiring"]


@pytest.mark.parametrize("text", [
    "my bike is in Kochi with RE Meteor", "my bike is not RE Meteor", "is my bike RE Meteor or not",
    "my bike's twin is RE Meteor", "my next bike is RE Meteor", "saw RE Meteor near my bike",
    "RE Meteor beats my bike"])
def test_words_that_do_not_name_the_bike_leave_it_alone(text):
    e = make_engine()
    _tell(e, "my bike needs service", _x([("bike", "thing")], [("user", "owns", "bike")]))
    _tell(e, text, _x([("RE Meteor", "thing")]))
    assert _names(e) == ["bike", "RE Meteor"] and e.alias_names(_pid(e, "bike")) == ["bike"]


def test_a_bare_doctor_or_company_is_not_mine():
    e = make_engine()
    _tell(e, "my doctor is Menon", _x([("Menon", "person")]))
    _tell(e, "I work at Zoho", _x([("Zoho", "org")], [("user", "works_at", "Zoho")]))
    _tell(e, "the doctor at Amrita was rude", _x([("doctor", "person")], facts=[("doctor", "was rude")]))
    _tell(e, "some company called", _x([("company", "org")], facts=[("company", "called")]))
    assert e.active_facts(_pid(e, "Menon")) == [] and e.active_facts(_pid(e, "Zoho")) == []


@pytest.mark.parametrize("ext, text", [
    (_x([("my bike", "thing")], [("user", "owns", "my bike")], {"my bike": ["RE Meteor"]}), "my bike is a RE Meteor"),
    (_x([("Menon", "person")], aliases={"Menon": ["my doctor"]}), "Menon is my doctor"),
    (_x([("Voicestack", "org"), ("my company", "org")]), "my company is Voicestack"),
    (_x([("Arjun", "person"), ("wife", "person")], [("Arjun", "spouse", "wife")]), "Arjun's wife is a doctor"),
    (_x([("Zoya", "person"), ("dad", "person")]), "my dad and Zoya's uncle met"),
    (_x([("doctor", "person")], facts=[("doctor", "late")]), "my doctor was late")])
def test_the_description_rule_is_idempotent(ext, text):
    import time
    once = normalize_extraction(copy.deepcopy(ext), text, time.time())
    twice = normalize_extraction(copy.deepcopy(once), text, time.time())
    assert once.to_json() == twice.to_json()


@pytest.mark.parametrize("seed", range(40))
def test_a_life_described_and_named_in_any_order_is_one_life(seed):
    """Everything of the user's is mentioned as "my <noun>" and named once, in
    random order, the model keeping or dropping the "my"; meanwhile Arjun has a
    wife, a dad, a boss and a bike of his own. One node each, nothing crossed."""
    import random
    rng = random.Random(seed)
    says = []
    for noun, kind, rel, name in rng.sample([m for m in _MINE if m[0] not in ("best friend", "workplace", "home town")], 7):
        edge = lambda n, rel=rel: [("user", rel, n)] if rel and rng.random() < .7 else []
        says.append((f"my {noun} is {name}", _x([(name, kind)], [("user", rel, name)] if rel else [])))
        for i in range(rng.randint(1, 2)):
            m = rng.choice([noun, f"my {noun}"])
            says.append((f"my {noun} again", _x([(m, kind)], edge(m), facts=[(m, f"mine:{name}:{i}")])))
    for word, kind in (("wife", "person"), ("dad", "person"), ("boss", "person"), ("bike", "thing")):
        says.append((f"Arjun's {word} again", _x([("Arjun", "person"), (word, kind)],
                                                 facts=[(word, f"his:{word}")])))
    rng.shuffle(says)
    e = make_engine()
    for text, ext in says:
        r = _tell(e, text, ext)
        assert r["pending_reference"] is None, (text, [e.alias_names(i) for i in r["pending_reference"].candidate_ids])
    for r in e.con.execute("SELECT f.text, p.canonical_name FROM fact f JOIN entity p ON p.id=f.entity_id"):
        what, whose = r[0].split(":")[:2]
        assert r[1] == (whose if what == "mine" else f"Arjun's {whose}"), tuple(r)
    assert len(_names(e)) == len(set(_names(e)))


def test_naming_reads_are_index_seeks():
    e = make_engine()
    _tell(e, "my doctor was late", _x([("my doctor", "person")], facts=[("my doctor", "late")]))
    ext = normalize_extraction(_x([("Menon", "person")]), "my doctor is Menon", 0)
    seen = []
    e.con.set_trace_callback(seen.append)
    assert e._placeholders_named(ext, "my doctor is Menon", {})
    e.con.set_trace_callback(None)
    for sql in seen:
        plan = " ".join(r[3] for r in e.con.execute("EXPLAIN QUERY PLAN " + sql))
        assert "SCAN" not in plan, (sql, plan)


# ============ the renamer: the pencil on every page ==========================

def _named_client(tmp_path):
    c = _client(tmp_path)
    c.post("/v1/notes", json={"text": "person: Voicstack; int: x"}, headers=_H7)
    e = c.app.state.make_engine("telegram:7")
    return c, e


def _rename(c, eid, name, key=None, headers=_H7, **more):
    return c.put(f"/v1/entities/{eid}/name", json={"name": name, **more},
                 headers={**headers, **({"Idempotency-Key": key} if key else {})})


@pytest.mark.parametrize("kind", ["person", "org", "place", "event", "group", "thing"])
def test_anything_on_a_page_can_be_renamed(tmp_path, kind):
    from relation_os import er
    c = _client(tmp_path)
    e = c.app.state.make_engine("telegram:7")
    eid = er.create_entity(e.con, "Technoprk", kind, e.tenant_id)
    e.con.commit()
    r = _rename(c, eid, "  Technopark   Phase 3 ").json()
    assert (r["renamed"], r["was"], r["entity"]["name"]) == (True, "Technoprk", "Technopark Phase 3")
    card = c.get(f"/v1/facts?entity_id={eid}", headers=_H7).json()
    assert (card["name"], card["also"]) == ("Technopark Phase 3", ["Technoprk"])
    for said in ("technopark phase 3", "technoprk"):      # both still find it
        assert c.get("/v1/facts", params={"person": said}, headers=_H7).json()["entity_id"] == eid
    # provenance: the note that says so, and the name it declared
    note = e.con.execute("SELECT raw_transcript FROM note WHERE id=?", (r["note_id"],)).fetchone()[0]
    assert note == "(renamed: Technoprk = Technopark Phase 3)"


def test_a_rename_that_drops_the_old_name_retires_it(tmp_path):
    c, e = _named_client(tmp_path)
    eid = _pid(e, "Voicstack")
    assert _rename(c, eid, "Voicestack", keep_old=False).json()["renamed"]
    assert e.alias_names(eid) == ["Voicestack"]
    assert e.con.execute("SELECT status FROM alias WHERE name='Voicstack'").fetchone()[0] == "stale"
    # only the capitals: one name, never dropped with its own spelling
    assert _rename(c, eid, "VoiceStack", keep_old=False).json()["renamed"]
    assert "VoiceStack" in e.alias_names(eid)
    assert c.get(f"/v1/facts?entity_id={eid}", headers=_H7).json()["also"] == []
    # there and back again: a retired name the user retypes is theirs again
    assert _rename(c, eid, "Voicstack", keep_old=False).json()["renamed"]
    assert e.alias_names(eid) == ["Voicstack"]


def test_a_lost_reply_and_a_reused_key(tmp_path):
    c, e = _named_client(tmp_path)
    eid = _pid(e, "Voicstack")
    first = _rename(c, eid, "Voicestack", key="k").json()
    _rename(c, eid, "Vs")                        # renamed again before the retry
    again = _rename(c, eid, "Voicestack", key="k").json()
    assert again == {**first, "replayed": True}
    assert _names(e) == ["Vs"]                   # the retry changed nothing
    assert _rename(c, eid, "Other", key="k").status_code == 422
    # the name it already has: nothing to write
    notes = e.con.execute("SELECT count(*) FROM note").fetchone()[0]
    assert _rename(c, eid, "Vs").json()["note_id"] is None
    assert e.con.execute("SELECT count(*) FROM note").fetchone()[0] == notes


def test_a_name_already_taken_is_asked_then_joined_or_kept_apart(tmp_path):
    c, e = _named_client(tmp_path)
    c.post("/v1/notes", json={"text": "person: Disha; hea: surgery"}, headers=_H7)
    vs, disha = _pid(e, "Voicstack"), _pid(e, "Disha")
    r = _rename(c, vs, "disha").json()
    assert r["renamed"] is False and [x["id"] for x in r["candidates"]] == [disha]
    assert _names(e) == ["Voicstack", "Disha"]   # nothing written while it is a question
    apart = _rename(c, vs, "Disha", distinct=True).json()
    assert apart["renamed"] and _names(e) == ["Disha", "Disha"]
    assert "ambiguous" in c.get("/v1/facts?person=Disha", headers=_H7).json()
    assert c.post("/v1/confirm", json={"dup_id": vs, "target_id": disha}, headers=_H7).status_code == 200
    assert _names(e) == ["Disha"] and len(e.active_facts(disha)) == 2
    assert _rename(c, vs, "Gone").status_code == 404


@pytest.mark.parametrize("name", ["", "   ", "...", "🙂", "me", "I", "she", "Arjun's wife", "x" * 121])
def test_what_is_not_a_name_is_refused(tmp_path, name):
    c, e = _named_client(tmp_path)
    assert _rename(c, _pid(e, "Voicstack"), name).status_code == 422
    assert _names(e) == ["Voicstack"]


def test_nobody_renames_me_or_another_users(tmp_path):
    c, e = _named_client(tmp_path)
    assert _rename(c, e.self_id, "Boss").status_code == 404
    assert _rename(c, 9999, "X").status_code == 404
    assert _rename(c, _pid(e, "Voicstack"), "Mine", headers={"X-User-Id": "telegram:8"}).status_code == 404
    assert _names(e) == ["Voicstack"]


@pytest.mark.parametrize("name", ["ദിഷ", "Дарья", "O'Brien-Smith", "The \"Rock\"", "My Place Cafe", "R2D2"])
def test_real_names_of_every_shape_survive_and_a_restore(tmp_path, name):
    c, e = _named_client(tmp_path)
    eid = _pid(e, "Voicstack")
    assert _rename(c, eid, name).json()["entity"]["name"] == name
    dump = c.get("/v1/export", headers=_H7).json()
    e.import_graph(e.prepare_import(dump))
    assert _names(e) == [name]
    assert e.resolve_lookup(name, None)[0] == e.BIND


def test_renaming_the_placeholder_by_hand_is_as_good_as_saying_it(tmp_path):
    c = _client(tmp_path)
    e = c.app.state.make_engine("telegram:7")
    _tell(e, "went to Ooty with my wife", _ext(["wife"], [("user", "spouse", "wife")]))
    eid = _pid(e, "wife")
    _rename(c, eid, "Disha")
    _tell(e, "my wife likes tea", _ext(["wife"], facts=[("wife", "likes tea")]))
    r = _tell(e, "Disha is my wife", _ext(["Disha"], [("Disha", "spouse", "user")]))
    assert _names(e) == ["Disha"] and r["about"] == [eid]


def test_the_page_offers_the_pencil_and_asks_before_joining():
    from pathlib import Path
    js = (Path(__file__).parent.parent / "relation_os/webapp/app.js").read_text()
    form = js[js.index("function renameForm"):js.index("function personRows")]
    for part in ('"PUT", `/entities/${card.entity_id}/name`', "newKey()", "r.candidates",
                 '"/confirm"', "send(true)", "keep_old: keep.checked"):
        assert part in form, part
    assert "renameForm(card)" in js and 'card.kind === "self" ? null' in js


# ---- the card reader: Today shows a push as a card (`title` over `detail`),
# worded by the server — a client that worded them did date math or repeated
# the name it had just shown.

def _cards(items):
    return {(i["reason"] if isinstance(i, dict) else i.reason):
            ((i["title"], i["detail"]) if isinstance(i, dict) else (i.title, i.detail))
            for i in items}


def test_every_reason_reads_as_a_card():
    e = _utc_engine()
    e.ingest("person: me; loop: pay rent @2026-04-01 09:00 !monthly")
    e.con.execute("UPDATE fact SET created_at=?", (_ts(2026, 3, 20),))  # told then
    e.ingest("person: Neha; person: Arjun; evt: coffee @2026-05-01 09:20 | with: Neha")
    e.ingest("person: Sahal; hea: knee surgery @2026-04-29")
    e.ingest("person: Leena; fam: birthday @1996-05-03 !yearly")
    e.ingest("person: Rahul; int: chess")
    e.set_cadence(_pid(e, "Rahul"), 30, now=_ts(2026, 3, 1))
    for d in ("2026-03-19", "2026-04-09", "2026-04-30"):
        e.ingest(f"person: Meera; met: lunch @{d}")
    cards = _cards(e.due_items(now=_ts(2026, 5, 1, 9, 5)))
    assert cards["reminder"] == ("Pay rent", "09:00 · monthly on the 1st")
    assert cards["followup"] == ("Sahal", "knee surgery, 2d ago · ask how it went?")
    assert cards["overdue"] == ("Rahul", "61 days, nothing logged · you aim for monthly")
    assert cards["suggest"] == ("You talk to Meera about every 3 weeks",
                                "Shall I nudge you if it's been longer than a month?")
    assert cards["meeting"] == ("Coffee with Arjun, Neha", "09:20 · in 15 min")
    assert ("Leena", "birthday, in 2d · turns 30 · no gift noted yet") in {
        (i.title, i.detail) for i in e.due_items(now=_ts(2026, 5, 1, 9, 5))
        if i.reason == "date"}


@pytest.mark.parametrize("said,shown", [
    ("call Mom", "Call Mom"), ("iPhone repair", "iPhone repair"), ("GST filing", "GST filing"),
    ("മരുന്ന് വാങ്ങുക", "മരുന്ന് വാങ്ങുക"), ("2 tablets", "2 tablets"), ("élan class", "Élan class"),
    ("", ""),
])
def test_a_cards_title_starts_like_a_title(said, shown):
    from relation_os.engine import headline
    assert headline(said) == shown


def test_a_touched_friends_card_counts_from_the_touch_and_names_the_circle():
    e = _utc_engine()
    e.ingest("person: Meera; call: @2026-03-01")
    e.set_cadence(_pid(e, "Meera"), 14, now=_ts(2026, 2, 1))
    (due,) = e.due_items(now=_ts(2026, 4, 1))
    assert (due.title, due.detail) == ("Meera", "31 days · you aim for every 2 weeks")


def test_your_own_dates_are_yours_and_someone_elses_reminder_names_them():
    e = _utc_engine()
    e.ingest("person: me; evt: passport renewal @2026-04-16 10:00")
    e.ingest("person: Arjun; loop: return his book @2026-04-15 09:00")
    cards = _cards(e.due_items(now=_ts(2026, 4, 15, 9, 1)))
    assert cards["reminder"] == ("Return his book", "09:00 · Arjun")
    assert ("You", "passport renewal, tomorrow at 10:00") in {
        (i.title, i.detail) for i in e.due_items(now=_ts(2026, 4, 15, 9, 1))}


def test_a_claimed_card_tells_only_the_facts_it_carries():
    """Two dates with one person, one already pushed today: the second push's
    card must not repeat the first — and a follow-up stays a follow-up."""
    e = _utc_engine()
    now = _ts(2026, 4, 15, 9)
    e.ingest("person: Arjun; hea: knee surgery @2026-04-16")
    first = _reasons(_claim(e, now), "date")
    assert first[0]["detail"] == "knee surgery, tomorrow"
    e.ack_notifications(first[0]["ledger_ids"], now=now)
    e.ingest("person: Arjun; evt: farewell @2026-04-17")
    (again,) = _reasons(_claim(e, now + 60), "date")
    assert again["detail"] == "farewell, in 2d"

    e.ingest("person: Sahal; hea: eye surgery @2026-04-14; evt: exam @2026-04-14")
    ids = {f["text"]: f["id"] for f in e.con.execute("SELECT id, text FROM fact")}
    e._lease("followup", "2026-04-15", fact_id=ids["eye surgery"], now=now + 60)
    (ask,) = _reasons(_claim(e, now + 120), "followup")
    assert ask["reason"] == "followup" and [f["text"] for f in ask["briefing"]] == ["exam"]


def test_today_names_its_day_in_the_users_clock(tmp_path):
    c = _client(tmp_path)
    h = tenant_headers("7")
    for zone in ("Pacific/Kiritimati", "Pacific/Pago_Pago"):     # never the same day
        assert c.post("/v1/tenant/tz", json={"tz": zone}, headers=h).status_code == 200
        from zoneinfo import ZoneInfo
        before = dt.datetime.now(ZoneInfo(zone)).date()
        label = c.get("/v1/due-briefings", headers=h).json()["label"]
        after = dt.datetime.now(ZoneInfo(zone)).date()
        assert label in {f"{d:%a} {d.day} {d:%b}" for d in (before, after)}


# ---- the screen reader, part two: the lists behind Today. Every label a
# screen shows is the server's — a strip's weekday, what two people are to
# each other, what a birthday got last year — so no client computes one.

def test_a_week_strip_names_its_days_and_crosses_a_new_year(tmp_path):
    c = _client(tmp_path)
    h = tenant_headers("7")
    page = c.get("/v1/agenda?start=2026-12-28&days=31", headers=h).json()
    assert [(d["dow"], d["num"]) for d in page["strip"]] == [
        ("Mon", "28"), ("Tue", "29"), ("Wed", "30"), ("Thu", "31"),
        ("Fri", "1"), ("Sat", "2"), ("Sun", "3")]
    assert page["strip"][0]["date"] == page["start"]
    assert len(c.get("/v1/agenda?days=3", headers=h).json()["strip"]) == 3


def test_a_birthday_says_what_you_gave_last_and_only_theirs():
    e = _utc_engine()
    e.ingest("person: Mom; fam: birthday @1960-05-03 !yearly; "
             "gift: saree @2025-05-03")
    e.ingest("person: Mom; gift: earrings; gift: a pen @2025-12-01")
    e.con.execute("UPDATE gift SET direction='received' WHERE item='a pen'")
    e.ingest("person: Leena; fam: birthday @1996-05-04 !yearly")
    e.ingest("person: me; fam: anniversary @2020-05-05 !yearly")
    e.ingest("person: Leena; loop: renew her pass @2026-05-06 !yearly")
    e.con.execute("UPDATE fact SET created_at=?", (_ts(2026, 4, 1),))
    items = e.agenda(31, dt.date(2026, 5, 1), now=_ts(2026, 5, 1))
    says = {(i["entity"], i["text"]): i.get("gift") for i in items}
    assert says[("Mom", "birthday")] == "last gift: saree, 12mo ago"
    assert says[("Leena", "birthday")] == "no gift noted yet"
    assert says[("me", "anniversary")] is None
    assert says[("Leena", "renew her pass")] is None
    e.con.execute("UPDATE gift SET status='stale' WHERE item='saree'")   # taken back
    (mom,) = [i for i in e.agenda(31, dt.date(2026, 5, 1), now=_ts(2026, 5, 1))
              if i["entity"] == "Mom"]
    assert mom["gift"] == "last gift: earrings"


def test_the_gift_read_seeks_and_never_crosses_users():
    from relation_os.db import ensure_tenant
    from tests.conftest import identity
    a = _utc_engine("1")
    b = Engine(a.con, RuleExtractor(), ensure_tenant(a.con, identity("2")))
    b.ingest("person: Mom; gift: saree")
    mom = b.con.execute("SELECT id FROM entity WHERE canonical_name='Mom'").fetchone()[0]
    assert a._last_given({mom}, dt.date(2026, 5, 1)) == {}
    seen = []
    a.con.set_trace_callback(seen.append)
    a._last_given({mom}, dt.date(2026, 5, 1))
    a.con.set_trace_callback(None)
    (sql,) = [s for s in seen if "FROM gift" in s]
    plan = " ".join(r[3] for r in a.con.execute("EXPLAIN QUERY PLAN " + sql))
    assert "tenant_id=? AND entity_id=? AND status=?" in plan


def test_ties_read_right_from_both_ends(tmp_path):
    c = _client(tmp_path)
    h = tenant_headers("7")
    c.post("/v1/notes", headers=h, json={"text": (
        "person: Nisha; person: Boss Ravi; org: Zoho; edge: me parent Nisha; "
        "edge: Kiran reports_to me; edge: Nisha works_at Zoho; edge: me friend Boss Ravi")})
    near = c.get("/v1/graph?person=Nisha", headers=h).json()["edges"]
    ends = {(e["a_name"], e["a_is"], e["b_name"], e["b_is"]) for e in near}
    assert ("me", "parent", "Nisha", "child") in ends
    assert ("Nisha", "works there", "Zoho", "workplace") in ends
    ties = {r["name"]: r["hint"] for r in
            c.get("/v1/facts?person=me", headers=h).json()["profile"]["relationships"]}
    assert ties == {"Nisha": "your child", "Kiran": "reports to you",
                    "Boss Ravi": "your friend"}


def test_a_list_row_and_a_page_say_who_they_are(tmp_path):
    c = _client(tmp_path)
    h = tenant_headers("7")
    c.post("/v1/notes", headers=h, json={"text":
           "person: Arjun; hea: knee surgery; edge: me friend Arjun"})
    c.post("/v1/notes", headers=h, json={"text": "person: Sahal; int: photographer"})
    c.post("/v1/notes", headers=h, json={"text": "person: Blank"})
    rows = {r["canonical_name"]: r for r in c.get("/v1/entities", headers=h).json()["entities"]}
    assert {n: r["hint"] for n, r in rows.items()} == {
        "Arjun": "your friend", "Sahal": "photographer", "Blank": None}
    card = c.get(f"/v1/facts?entity_id={rows['Arjun']['id']}", headers=h).json()
    assert card["hint"] == "your friend"
    assert card["facts"][0]["title"] == "Knee surgery"
    assert c.get("/v1/facts?person=me", headers=h).json()["hint"] is None


def test_a_timeline_margin_names_the_year_once_it_is_another():
    e = _utc_engine()
    today = dt.date(2026, 1, 2)
    assert e.said_label(_ts(2026, 1, 1), today) == "1 Jan"
    assert e.said_label(_ts(2025, 12, 31), today) == "Dec 2025"
    e.tz_name = "Asia/Kolkata"                      # already the 1st there
    assert e.said_label(_ts(2025, 12, 31, 20), today) == "1 Jan"


def test_saying_who_someone_is_never_reads_the_whole_graph():
    """A page of People asks it once a row, so it seeks by person."""
    e = _utc_engine()
    for text in ("person: Arjun; edge: me friend Arjun", "person: Kiran; edge: Kiran works_at Zoho",
                 "person: Sahal; int: chess", "person: Nobody"):
        e.ingest(text)
    seen = []
    e.con.set_trace_callback(seen.append)
    hints = [e.describe_entity(r["id"])["hint"] for r in
             e.con.execute("SELECT id FROM entity WHERE kind!='self' ORDER BY id").fetchall()]
    e.con.set_trace_callback(None)
    assert {"your friend", "works at Zoho", "Kiran works there", "chess", None} == set(hints)
    for sql in (s for s in seen if "FROM edge" in s):
        plan = [r[3] for r in e.con.execute("EXPLAIN QUERY PLAN " + sql)]
        assert not [p for p in plan if "edge_tenant" in p or p.startswith("SCAN edge")], plan


# ============ the tidier: long press → archive or delete, whatever it is =====
#
# One rule for every kind. Archived: in no list and never brought up, still
# known when asked for by name, back by itself when something new is said.
# Deleted: nobody any more — every read, by any route, answers as if it had
# never been told, and the name said again is somebody new.

_KINDS = ["person", "org", "place", "event", "group", "thing"]


def _archive(c, eid, archived=True, headers=_H7):
    return c.put(f"/v1/entities/{eid}/archived", json={"archived": archived}, headers=headers)


def _forget(c, eid, key=None, headers=_H7):
    return c.post(f"/v1/forget-entity/{eid}",
                  headers={**headers, **({"Idempotency-Key": key} if key else {})})


def _get(c, path, headers=_H7, **q):
    r = c.get(f"/v1{path}", params=q, headers=headers)
    assert r.status_code == 200, (path, r.text)
    return r.json()


def _lived_in(tmp_path, kind="person", name="Raju"):
    """A graph where `name` has one of everything a user can store about it,
    beside Meera, who has a memory of her own that mentions it. Today is real:
    the routes read the clock."""
    from relation_os import er
    c = _client(tmp_path)
    e = c.app.state.make_engine("telegram:7")
    _db.set_tenant_tz(e.con, e.tenant_id, "UTC")
    e.tz_name = "UTC"
    now = _time.time()
    day = lambda n: dt.datetime.fromtimestamp(now + n * 86400, dt.timezone.utc).date().isoformat()  # noqa: E731
    eid = er.create_entity(e.con, name, kind, e.tenant_id)
    e.con.commit()
    clock = dt.datetime.fromtimestamp(now - 60, dt.timezone.utc).strftime("%H:%M")
    minute = dt.datetime.fromtimestamp(now - 60, dt.timezone.utc).date().isoformat()
    ext = Extraction(
        entities=[EntityOut(name, kind), EntityOut("Meera", "person")],
        facts=[FactOut(name, "collects brass lamps", "int"),
               FactOut(name, "return the ladder", "wrk", is_loop=True),
               FactOut(name, "ring the bell", "wrk", is_loop=True,
                       event_date=minute, event_time=clock),
               FactOut(name, "water the plants", "wrk", is_loop=True,
                       event_date=day(0), recurrence="daily"),
               FactOut(name, "anniversary", "evt", event_date=day(1)),
               FactOut("Meera", "sang at the temple", "evt",
                       participants=[FactParticipantOut(name)])],
        edges=[EdgeOut(name, "knows", "Meera"), EdgeOut("user", "knows", name)],
        contacts=[ContactOut(name, "phone", "+91 98950 11111")],
        gifts=[GiftOut(name, "received", "a brass lamp")])
    text = f"a long chat about {name}"
    e.defer_or_ingest(text, prepared=e.prepare_note(text, now - 3600, extraction=ext,
                                                    bindings={name: eid}))
    assert e.con.execute("SELECT kind FROM entity WHERE id=?", (eid,)).fetchone()[0] == kind
    return c, e, eid


def _brought_up(c):
    """Every surface that shows things nobody asked for by name → its text."""
    return {
        "people": json.dumps(_get(c, "/entities")),
        "to-dos": json.dumps(_get(c, "/facts", open=True)),
        "facts": json.dumps(_get(c, "/facts")),
        "today": json.dumps(_get(c, "/due-briefings", within_days=3)),
        "week": json.dumps(_get(c, "/agenda")),
        "routines": json.dumps(_get(c, "/routines")),
        "map": json.dumps(_get(c, "/graph", person="me", depth=2)),
        "whole graph": json.dumps(_get(c, "/graph")),
        "you": json.dumps(_get(c, "/facts", person="me")),
        "same person?": json.dumps(_get(c, "/same-person")),
        "review": json.dumps(_get(c, "/references")),
    }


@pytest.mark.parametrize("kind", _KINDS)
def test_archived_is_out_of_every_list_and_comes_back_whole(tmp_path, kind):
    c, e, eid = _lived_in(tmp_path, kind)
    before = _brought_up(c)
    # Meera's own memory ("sang at the temple with Raju") is not Raju's to hide.
    shown = {k for k, text in before.items() if '"Raju"' in text}
    assert shown >= {"people", "to-dos", "facts", "week", "routines", "map", "whole graph", "you"}
    r = _archive(c, eid)
    assert r.json() == {"entity_id": eid, "name": "Raju", "archived": True}
    assert _archive(c, eid).json()["archived"]                # twice is once
    for surface, text in _brought_up(c).items():
        assert '"Raju"' not in text, surface
        assert "ring the bell" not in text and "water the plants" not in text, surface
    # Asked for by name, it is all still there.
    card = _get(c, "/facts", person="raju")
    assert card["entity_id"] == eid and card["archived"] and card["kind"] == kind
    assert {"collects brass lamps", "return the ladder"} <= {f["text"] for f in card["facts"]}
    assert card["contacts"] and card["gifts"]
    assert {n["name"] for n in _get(c, "/graph", entity_id=eid)["nodes"]} == {"me", "Raju", "Meera"}
    assert "collects brass lamps" in Synthesizer(e, None).context("what does Raju collect?", [])
    [row] = _get(c, "/entities", q="raj")["entities"]
    assert row["archived"] and row["id"] == eid
    shelf = _get(c, "/entities", view="archived")
    assert [x["id"] for x in shelf["entities"]] == [eid] and shelf["total"] == 1
    assert _get(c, "/entities", view="archived", q="nobody")["total"] == 0
    # Back: exactly as it was.
    assert _archive(c, eid, False).json()["archived"] is False
    after = _brought_up(c)
    assert {k for k, text in after.items() if '"Raju"' in text} == shown
    assert _get(c, "/entities", view="archived")["total"] == 0


@pytest.mark.parametrize("kind", _KINDS)
def test_deleted_is_nobody_on_every_route(tmp_path, kind):
    c, e, eid = _lived_in(tmp_path, kind)
    meera = _pid(e, "Meera")
    r = _forget(c, eid).json()
    assert (r["forgotten"], r["name"], r["kind"], r["facts"], r["ties"], r["replayed"]) == (
        eid, "Raju", kind, 5, 2, False)
    for surface, text in _brought_up(c).items():
        assert '"Raju"' not in text, surface
        assert "ring the bell" not in text and "brass lamp" not in text, surface
    for path in ("/facts", "/graph"):
        assert c.get(f"/v1{path}", params={"entity_id": eid}, headers=_H7).status_code == 404, path
    assert c.get("/v1/facts?person=Raju", headers=_H7).status_code == 404
    assert c.get("/v1/brief/Raju", headers=_H7).status_code == 404
    assert _get(c, "/entities", q="raj")["total"] == 0
    assert _get(c, "/entities", view="archived")["total"] == 0
    for call in (lambda: _archive(c, eid), lambda: _archive(c, eid, False),
                 lambda: _forget(c, eid), lambda: _rename(c, eid, "Raju 2"),
                 lambda: c.put(f"/v1/entities/{eid}/cadence", json={"every_days": 7}, headers=_H7),
                 lambda: c.post(f"/v1/entities/{eid}/touch", json={"channel": "call"}, headers=_H7)):
        assert call().status_code == 404
    assert c.post("/v1/confirm", json={"dup_id": eid, "target_id": meera},
                  headers=_H7).status_code >= 400
    context = Synthesizer(e, None).context("what does Raju collect?", [])
    assert "brass lamp" not in context and "Raju" not in context, context
    # Meera keeps what was said about her.
    assert "sang at the temple" in {f["text"] for f in _get(c, "/facts", person="Meera")["facts"]}
    # Nothing was destroyed (invariant 1), and the reason is on record (2).
    con = e.con
    assert con.execute("SELECT count(*) FROM fact WHERE entity_id=?", (eid,)).fetchone()[0] == 5
    [why] = {r[0] for r in con.execute(
        "SELECT retracted_note_id FROM edge WHERE status='stale' UNION "
        "SELECT retracted_note_id FROM alias WHERE entity_id=?", (eid,))}
    assert con.execute("SELECT raw_transcript FROM note WHERE id=?", (why,)).fetchone()[0] == "(deleted)"


@pytest.mark.parametrize("kind", _KINDS)
def test_the_name_said_again(tmp_path, kind):
    """After an archive it is the same one, back in sight; after a delete it is
    somebody new who holds nothing of the old one."""
    c, e, eid = _lived_in(tmp_path, kind)

    def said_again():
        ext = Extraction(entities=[EntityOut("Raju", kind)],
                         facts=[FactOut("Raju", "fix the gate", "wrk", is_loop=True)])
        e.defer_or_ingest("Raju, the gate", prepared=e.prepare_note(
            "Raju, the gate", _time.time(), extraction=ext))
        return _get(c, "/facts", person="Raju", kind=kind)

    _archive(c, eid)
    card = said_again()
    assert card["entity_id"] == eid and not card["archived"]
    assert "fix the gate" in _brought_up(c)["to-dos"]     # never a silent reminder
    _forget(c, eid)
    card = said_again()
    assert card["entity_id"] != eid
    assert [f["text"] for f in card["facts"]] == ["fix the gate"]
    assert not card["contacts"] and not card["gifts"]


def test_what_else_brings_someone_back(tmp_path):
    c, e, eid = _lived_in(tmp_path)

    def back():
        out = not _get(c, "/facts", entity_id=eid)["archived"]
        _archive(c, eid)
        return out

    _archive(c, eid)
    c.post(f"/v1/entities/{eid}/touch", json={"channel": "call"}, headers=_H7)
    assert back(), "a call logged"
    c.post("/v1/circles/tag", json={"members": ["Raju"], "circle": "neighbours"}, headers=_H7)
    assert back(), "put in a circle"
    c.post("/v1/notes", json={"text": "person: Meera; int: chess | with: Raju"}, headers=_H7)
    assert back(), "mentioned beside someone"
    # Merging someone current into someone archived: they are one, and current.
    c.post("/v1/notes", json={"text": "person: Rajappan; int: chess"}, headers=_H7)
    c.post("/v1/confirm", json={"dup_id": _pid(e, "Rajappan"), "target_id": eid}, headers=_H7)
    assert back(), "joined by someone current"
    # Settings, reads and an address book do not.
    c.put(f"/v1/entities/{eid}/cadence", json={"every_days": 7}, headers=_H7)
    _get(c, "/facts", person="Raju"), _get(c, "/brief/Raju")
    c.post("/v1/import/contacts", headers=_H7,
           files={"file": ("p.csv", "Name,Phone\nRaju,+91 98950 11111\n")})
    assert _get(c, "/facts", entity_id=eid)["archived"]
    assert _names(e).count("Raju") == 1


def test_only_yours_and_never_yourself(tmp_path):
    c, e, eid = _lived_in(tmp_path)
    stranger = {"X-User-Id": "telegram:8"}
    for bad in (e.self_id, 999_999, 2**63 - 1):
        assert _archive(c, bad).status_code == 404 and _forget(c, bad).status_code == 404
    assert _archive(c, eid, headers=stranger).status_code == 404
    assert _forget(c, eid, headers=stranger).status_code == 404
    assert _archive(c, 2**70).status_code == 422 and _forget(c, 2**70).status_code == 422
    assert c.put(f"/v1/entities/{eid}/archived", json={}, headers=_H7).status_code == 422
    assert '"Raju"' in _brought_up(c)["people"]


def test_a_lost_reply_to_a_delete(tmp_path):
    c, e, eid = _lived_in(tmp_path)
    first = _forget(c, eid, key="del-1").json()
    c.post("/v1/notes", json={"text": "person: Raju; int: chess"}, headers=_H7)
    again = _forget(c, eid, key="del-1").json()       # the retry must not take the new one
    assert again == {**first, "replayed": True}
    assert _get(c, "/facts", person="Raju")["facts"]
    other = _pid(e, "Meera")
    assert _forget(c, other, key="del-1").status_code == 422
    assert _get(c, "/facts", person="Meera")["facts"]


def test_no_push_for_someone_put_away_and_one_the_moment_they_are_back(tmp_path):
    e = _utc_engine()
    t = _ts(2026, 5, 1, 9)
    e.ingest("person: Raju; loop: ring the bell @2026-05-01 10:00")
    e.con.execute("UPDATE fact SET created_at=?", (t,))
    eid = _pid(e, "Raju")
    e.archive_entity(eid, True)
    e.claim_due(OPEN, now=t)
    assert _push_at(e) > _ts(2026, 5, 1, 10, 5)      # nothing of theirs is waited for
    assert e.claim_due(OPEN, now=_ts(2026, 5, 1, 10, 1)) == []
    e.archive_entity(eid, False)
    assert _push_at(e) == 0                           # the roster looks again at once
    items = e.claim_due(OPEN, now=_ts(2026, 5, 1, 10, 2))
    assert ("reminder", "Raju") in {(i["reason"], i["entity"]) for i in items}
    e.forget_entity(eid)
    assert e.claim_due(OPEN, now=_ts(2026, 5, 1, 10, 2) + LEASE_S + 1) == []


def test_a_circle_put_away_stops_nudging_and_keeps_its_rhythm(tmp_path):
    e = _utc_engine()
    t = _ts(2026, 5, 1, 9)
    e.defer_or_ingest(tag_transcript(["Arjun", "Meera"], "college"),
                      prepared=e.prepare_note(tag_transcript(["Arjun", "Meera"], "college"),
                                              t - 90 * 86400))
    gid = _pid(e, "college")
    e.set_cadence(gid, 30, now=t - 90 * 86400)
    late = lambda: {i.entity for i in e.due_items(now=t) if i.reason == "overdue"}  # noqa: E731
    assert late() == {"Arjun", "Meera"}
    e.archive_entity(gid, True)
    assert late() == set()
    e.archive_entity(gid, False)
    e.archive_entity(_pid(e, "Arjun"), True)
    assert late() == {"Meera"}
    e.archive_entity(_pid(e, "Arjun"), False)
    e.forget_entity(gid)
    assert late() == set() and _pid(e, "Arjun")       # the circle went, its people stay


def test_a_question_about_someone_deleted_meanwhile(tmp_path):
    c = _client(tmp_path)
    e = c.app.state.make_engine("telegram:7")
    for text in ("person: Arjun; int: chess", "person: another Arjun; int: golf"):
        r = c.post("/v1/notes", json={"text": text}, headers=_H7).json()
    [ref] = r["pending_references"]                   # "another Arjun" is asked about
    c.post(f"/v1/references/{ref['id']}/select", json={"candidate_id": None}, headers=_H7)
    c.post("/v1/notes", json={"text": "person: Arjun; hea: fever"}, headers=_H7)
    [q] = _get(c, "/references")["references"]
    one, two = [x["id"] for x in q["candidates"]]
    _forget(c, one)
    [q] = _get(c, "/references")["references"]
    assert [x["id"] for x in q["candidates"]] == [two]
    assert c.post(f"/v1/references/{q['id']}/select", json={"candidate_id": one},
                  headers=_H7).status_code >= 400
    assert c.post(f"/v1/references/{q['id']}/select", json={"candidate_id": two},
                  headers=_H7).status_code == 200
    assert "fever" in {f["text"] for f in _get(c, "/facts", entity_id=two)["facts"]}


def test_same_person_questions_drop_with_either_one(tmp_path):
    c = _client(tmp_path)
    e = c.app.state.make_engine("telegram:7")
    c.post("/v1/notes", json={"text": "person: Mom; contact: phone +91 90000 11111"}, headers=_H7)
    _csv(c, [("Amma", "+91 90000 11111")])
    assert len(_pairs(c)) == 1
    amma = _pid(e, "Amma")
    _archive(c, amma)
    assert _pairs(c) == []
    _archive(c, amma, False)
    assert len(_pairs(c)) == 1
    _forget(c, amma)
    assert _pairs(c) == []


def test_the_words_of_a_deleted_mechanic_answer_nothing(tmp_path):
    """A note that only tied someone (no fact) used to stand for ever as "your
    own words" once the tie was gone."""
    c = _client(tmp_path)
    e = c.app.state.make_engine("telegram:7")
    _tell(e, "Raju from Kaloor fixes bikes", _x([("Raju", "person")], [("user", "knows", "Raju")]))
    _tell(e, "the Kaloor market was loud", _x())
    said = lambda current: [r["snippet"] for r in e.search_notes("Kaloor", 5, current=current)]  # noqa: E731
    assert len(said(True)) == 2
    _archive(c, _pid(e, "Raju"))
    assert len(said(True)) == 2                       # archived is still remembered
    _forget(c, _pid(e, "Raju"))
    assert said(True) == ["the Kaloor market was loud"]
    assert len(said(False)) == 2                      # a search finds every word you wrote


def test_a_note_about_two_does_not_retell_the_deleted_one(tmp_path):
    """"Raju owes me 500, and Meera sang": with Raju deleted, Meera's fact
    stands, but the note's words would answer "who owes me money?" with Raju."""
    c = _client(tmp_path)
    e = c.app.state.make_engine("telegram:7")
    _tell(e, "Raju owes me 500, and Meera sang", _x(
        [("Raju", "person"), ("Meera", "person")],
        facts=[("Raju", "owes me money"), ("Meera", "sang")]))
    _tell(e, "Meera sang again with Raju, wearing 500 beads", _x(
        [("Meera", "person"), ("Raju", "person")], facts=[("Meera", "sang again")],
        edges=[("Meera", "knows", "Raju")]))
    assert "Raju owes" in Synthesizer(e, None).context("who has my 500?", [])
    _forget(c, _pid(e, "Raju"))
    assert "Raju" not in Synthesizer(e, None).context("who has my 500?", [])
    assert "sang again" in Synthesizer(e, None).context("what did Meera do?", [])


def test_the_photo_goes_with_them(tmp_path):
    c, e, eid = _lived_in(tmp_path)
    mid = c.post("/v1/media", data={"person": "Raju"}, headers=_H7,
                 files={"file": ("a.jpg", JPEG)}).json()["media_id"]
    assert c.get(f"/v1/media/file/{mid}", headers=_H7).status_code == 200
    _archive(c, eid)
    assert c.get(f"/v1/media/file/{mid}", headers=_H7).status_code == 200
    _forget(c, eid)
    assert c.get(f"/v1/media/file/{mid}", headers=_H7).status_code == 404


def test_both_survive_a_backup_and_a_bad_one_is_refused(tmp_path):
    c, e, eid = _lived_in(tmp_path)
    c.post("/v1/notes", json={"text": "person: Leena; int: chess"}, headers=_H7)
    _archive(c, eid)
    _forget(c, _pid(e, "Leena"))
    dump = c.get("/v1/export", headers=_H7).json()

    def restore(change=lambda d: None):
        d = copy.deepcopy(dump)
        change(d)
        return c.post("/v1/import/graph", headers=_H7,
                      files={"file": ("g.json", json.dumps(d))})

    assert restore().status_code == 200
    assert [x["canonical_name"] for x in _get(c, "/entities", view="archived")["entities"]] == ["Raju"]
    assert c.get("/v1/facts?person=Leena", headers=_H7).status_code == 404

    def of(d, name):
        return next(x for x in d["entities"] if x["canonical_name"] == name)

    # A dump from before statuses: everyone is current.
    def older(d):
        for x in d["entities"]:
            x.pop("status")
    assert restore(older).status_code == 200
    assert _get(c, "/entities", view="archived")["total"] == 0
    # Edited by hand: a deleted one whose names and facts say otherwise.
    def half(d):
        gone = of(d, "Leena")["id"]
        for table in ("aliases", "facts"):
            for x in d[table]:
                if x["entity_id"] == gone:
                    x["status"] = "active"
    assert restore(half).status_code == 200
    assert c.get("/v1/facts?person=Leena", headers=_H7).status_code == 404
    assert "chess" not in json.dumps(_get(c, "/facts"))
    kept = c.get("/v1/export", headers=_H7).json()
    assert restore(lambda d: of(d, "Raju").update(status="hidden")).status_code >= 400
    assert restore(lambda d: of(d, "me").update(status="archived")).status_code >= 400
    assert c.get("/v1/export", headers=_H7).json()["entities"] == kept["entities"]


def test_a_v20_file_upgraded_has_everyone_current(tmp_path, monkeypatch):
    path = str(tmp_path / "v20.db")
    with monkeypatch.context() as m:
        m.setattr(_db, "MIGRATIONS", _db.MIGRATIONS[:20])
        m.setattr(_db, "SCHEMA_VERSION", 20)
        con = _db.connect(path)
        tid = _db.ensure_tenant(con, _db.Identity("telegram", "7"))
        con.execute("INSERT INTO entity(tenant_id, canonical_name, kind, importance, created_at)"
                    " VALUES(?, 'Raju', 'person', .5, 1)", (tid,))
        con.commit()
        con.close()
    with pytest.raises(_db.SchemaError):
        _db.connect(path)
    _db.upgrade_file(path)
    con = _db.connect(path)
    assert [tuple(r) for r in con.execute(
        "SELECT canonical_name, status FROM entity ORDER BY id")] == [
            ("me", "active"), ("Raju", "active")]
    e = make_engine("7", con=con)
    e.archive_entity(_pid(e, "Raju"), True)
    assert e.list_entities(view="archived")["total"] == 1


@pytest.mark.parametrize("seed", range(6))
def test_random_tidying_against_a_plain_list(seed):
    """People, companies and things told about, put away, brought back,
    deleted, mentioned again, renamed and joined for 60 steps, beside a plain
    dictionary of what each should be."""
    rng = random.Random(f"tidier:{seed}")
    e = make_engine(str(700 + seed))
    kinds = {n: k for n, k in zip(
        ["Arjun", "Meera", "Zoho", "Lakeside", "Toolbox", "Kochi", "Quizclub", "Bharath"],
        ["person", "person", "org", "place", "thing", "place", "group", "person"])}
    truth: dict[int, dict] = {}                       # id -> name, kind, state, facts
    n = 0
    for step in range(60):
        live = [i for i, x in truth.items() if x["state"] != "gone"]
        op = rng.choice(["tell", "tell", "tell", "archive", "back", "delete", "rename", "join"])
        if op == "tell" or not live:
            name = rng.choice(list(kinds))
            n += 1
            fact = f"note number {n} zq{n}"
            r = _tell(e, f"{name} {fact}", _x([(name, kinds[name])], facts=[(name, fact)]))
            assert not r["pending_reference"], (step, name)
            [eid] = _held(e, name)
            if eid in truth:
                truth[eid]["state"] = "active"
                truth[eid]["facts"].add(fact)
            else:
                assert name not in {truth[i]["name"] for i in live}
                truth[eid] = dict(name=name, kind=kinds[name], state="active", facts={fact})
        else:
            eid = rng.choice(live)
            if op in ("archive", "back"):
                e.archive_entity(eid, op == "archive")
                truth[eid]["state"] = "archived" if op == "archive" else "active"
            elif op == "delete":
                e.forget_entity(eid)
                truth[eid]["state"] = "gone"
            elif op == "rename":
                e.rename_entity(eid, truth[eid]["name"])            # same name: nothing
            else:
                same = [i for i in live if i != eid and truth[i]["kind"] == truth[eid]["kind"]]
                if same and rng.random() < .3:
                    into = same[0]
                    e.merge_entity(eid, into)
                    gone = truth.pop(eid)
                    truth[into]["facts"] |= gone["facts"]
                    if gone["state"] == "active":
                        truth[into]["state"] = "active"
                    kinds.pop(gone["name"], None)
                    kinds.setdefault("Nisha" + str(step), "person")
        want = lambda state: {i for i, x in truth.items() if x["state"] == state}  # noqa: E731
        assert {r["id"] for r in e.list_entities(limit=100)["entities"]} == want("active"), (step, op)
        assert {r["id"] for r in e.list_entities(view="archived", limit=100)["entities"]
                } == want("archived"), (step, op)
        for i, x in truth.items():
            if x["state"] == "gone":
                assert e.entity(i) is None and e.active_facts(i) == []
                with pytest.raises(LookupError):
                    e.card(i)
            else:
                assert {f["text"] for f in e.active_facts(i)} == x["facts"]
    states = {x["state"] for x in truth.values()}
    assert "gone" in states


def _held(e, name):
    """Who goes by this name and was not deleted."""
    return [r[0] for r in e.con.execute(
        "SELECT id FROM entity WHERE tenant_id=? AND canonical_name=? AND status<>'stale'",
        (e.tenant_id, name))]


def test_putting_away_and_deleting_cost_one_entity_not_the_graph():
    e = make_engine()
    e.ingest("person: Raju; int: chess; contact: phone +91 98950 11111; "
             "edge: Raju works_at Zoho; edge: user friend Raju")
    eid = _pid(e, "Raju")
    seen = []
    e.con.set_trace_callback(seen.append)
    e.archive_entity(eid, True)
    e.list_entities(view="archived")
    e.search_notes("chess", 2, current=True)
    e.forget_entity(eid)
    e.con.set_trace_callback(None)
    checked = 0
    for sql in seen:
        if not sql.lstrip().upper().startswith(("SELECT", "UPDATE", "DELETE")):
            continue
        plan = [r[3] for r in e.con.execute("EXPLAIN QUERY PLAN " + sql)]
        checked += 1
        assert not [p for p in plan if p.startswith("SCAN") and "note_fts" not in p
                    and "VIRTUAL" not in p and "CONSTANT" not in p], (sql, plan)
        assert not [p for p in plan if "edge_tenant" in p or "INDEX fact_tenant " in p and "rowid=?" not in p], (sql, plan)
    assert checked > 8


def test_the_page_puts_away_and_asks_before_deleting():
    from pathlib import Path
    js = (Path(__file__).parent.parent / "relation_os/webapp/app.js").read_text()
    chips = js[js.index("function shelfChips"):js.index("function renameForm")]
    for part in ('"PUT", `/entities/${card.entity_id}/archived`', "archived: !card.archived",
                 '"POST", `/forget-entity/${card.entity_id}`', "newKey()", "hidden: true",
                 "yes, delete", "cannot be undone"):
        assert part in chips, part
    assert 'if (card.kind !== "self") nodes.push(...shelfChips(card))' in js
    assert '["archived", "Archived"]' in js


# ============ where someone is from, and where they live =====================
# "hometown" used to be stored as `located_in`: one value, so saying where
# someone lives retracted where they are from.

_FROM_LIVES = [
    [("hometown", "Munnar"), ("lives in", "Kochi")],
    [("lives in", "Kochi"), ("hometown", "Munnar")],
    [("from", "Munnar"), ("located_in", "Kochi")],
    [("native place", "Munnar"), ("lives in", "Kochi"), ("grew up in", "Munnar")],
    [("lives in", "Munnar"), ("hometown", "Munnar"), ("lives in", "Kochi")]]


def _places(e, who="Arjun"):
    return {(r[0], r[1]) for r in e.con.execute(
        "SELECT x.relation, b.canonical_name FROM edge x JOIN entity a ON a.id=x.entity_a "
        "JOIN entity b ON b.id=x.entity_b WHERE x.tenant_id=? AND a.canonical_name=? "
        "AND x.status='active'", (e.tenant_id, who))}


@pytest.mark.parametrize("told", _FROM_LIVES)
def test_where_someone_is_from_survives_where_they_live(told):
    e = make_engine()
    for rel, place in told:
        r = e.defer_or_ingest("told", prepared=e.prepare_note(
            f"person: Arjun; place: {place}; edge: Arjun {rel.replace(' ', '_')} {place}"))
        if (ref := r["pending_reference"]):      # a move is asked about: the same Arjun
            e.select_reference(ref.id, ref.candidate_ids[0])
    assert _places(e) == {("hometown", "Munnar"), ("located_in", "Kochi")}


def test_a_hometown_inside_the_one_on_record_is_no_contradiction():
    e = make_engine()
    e.ingest("person: Arjun; place: Kerala; edge: Arjun hometown Kerala")
    e.ingest("place: Munnar; edge: Munnar located_in Kerala")
    r = e.defer_or_ingest("x", prepared=e.prepare_note(
        "person: Arjun; edge: Arjun hometown Munnar"))
    assert not r["pending_reference"]
    assert ("hometown", "Munnar") in _places(e)


def test_my_hometown_is_the_place_even_when_the_model_says_located_in():
    """The words decide: a model's `located_in` for "my hometown is Ooty" must
    not make it where the user lives."""
    e = make_engine()
    _tell(e, "my hometown is Ooty", _x([("Ooty", "place")], [("user", "located_in", "Ooty")]))
    _tell(e, "I live in Kochi", _x([("Kochi", "place")], [("user", "located_in", "Kochi")]))
    assert _places(e, "me") == {("hometown", "Ooty"), ("located_in", "Kochi")}
    decision, eid, _ = e.resolve_lookup("my hometown", kind=None)
    assert (decision, e.entity(eid)["canonical_name"]) == ("bind", "Ooty")
    assert e.describe_entity(eid)["hint"] == "where you're from"


# ============ the calendar with a life in it: repeating meetings =============

def _rule(rrule, start=":20260406T100000", *more, today=dt.date(2026, 4, 20), tz=UTC,
          ahead=60):
    got = imp_mod.ics_events(_ics(_vevent("Sync", start, _ARJUN, f"RRULE:{rrule}", *more)),
                             tz, today, 365, ahead)
    return got["events"], got["skipped"]


@pytest.mark.parametrize("rrule, start, want", [
    ("FREQ=WEEKLY", ":20260406T100000", [("weekly", "2026-04-06")]),
    ("FREQ=WEEKLY;BYDAY=TU,TH", ":20260407T100000",
     [("weekly", "2026-04-07"), ("weekly", "2026-04-09")]),
    ("FREQ=WEEKLY;INTERVAL=2;BYDAY=FR", ":20260403T100000", [("fortnightly", "2026-04-03")]),
    ("FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR", ":20260406T100000", [("weekdays", "2026-04-06")]),
    ("FREQ=DAILY", ":20260406T100000", [("daily", "2026-04-06")]),
    ("FREQ=MONTHLY", ":20260405T100000", [("monthly", "2026-04-05")]),
    ("FREQ=MONTHLY;BYMONTHDAY=5", ":20260405T100000", [("monthly", "2026-04-05")]),
    ("FREQ=YEARLY;BYMONTH=5;BYMONTHDAY=3", ";VALUE=DATE:19960503", [("yearly", "1996-05-03")]),
])
def test_a_rule_the_graph_knows_is_one_series(rrule, start, want):
    events, _ = _rule(rrule, start)
    assert [(e["recurrence"], e["date"]) for e in events] == want


@pytest.mark.parametrize("rrule, start, want", [
    ("FREQ=MONTHLY;BYDAY=2TU", ":20260414T100000", ["2026-05-12", "2026-06-09"]),
    ("FREQ=MONTHLY;BYDAY=-1FR", ":20260327T100000", ["2026-04-24", "2026-05-29"]),
    ("FREQ=WEEKLY;INTERVAL=3", ":20260406T100000", ["2026-04-27", "2026-05-18", "2026-06-08"]),
    ("FREQ=WEEKLY;COUNT=4", ":20260406T100000", ["2026-04-20", "2026-04-27"]),
    ("FREQ=WEEKLY;UNTIL=20260504T235959Z", ":20260406T100000",
     ["2026-04-20", "2026-04-27", "2026-05-04"]),
    ("FREQ=MONTHLY", ":20260331T100000", ["2026-05-31"]),     # the 31st: never the 30th
    ("FREQ=YEARLY;BYMONTHDAY=1", ":20260101T100000", ["2026-05-01", "2026-06-01"]),
])
def test_a_rule_it_does_not_know_is_its_coming_days_alone(rrule, start, want):
    events, _ = _rule(rrule, start)
    assert [e["date"] for e in events] == want
    assert {e["recurrence"] for e in events} == {None}


@pytest.mark.parametrize("rrule", [
    "FREQ=HOURLY", "FREQ=WEEKLY;BYDAY=XX", "FREQ=WEEKLY;INTERVAL=0", "INTERVAL=2",
    "FREQ=YEARLY;BYWEEKNO=20", "FREQ=WEEKLY;COUNT=lots", "nonsense", "FREQ=DAILY;UNTIL=soon",
    "FREQ=WEEKLY;INTERVAL=" + "9" * 400, "FREQ=DAILY;COUNT=999999999;BYMONTH=2;BYMONTHDAY=30"])
def test_a_rule_that_cannot_be_read_is_counted_never_guessed(rrule):
    import time
    began = time.perf_counter()
    events, skipped = _rule(rrule, ":19000101T100000")
    assert events == [] and sum(skipped.values()) == 1
    assert time.perf_counter() - began < 5              # a file is not a program to run


def test_a_series_that_ended_is_out_of_range():
    events, skipped = _rule("FREQ=WEEKLY;COUNT=2")
    assert events == [] and skipped["out of range"] == 1


def test_a_meeting_across_time_zones_is_on_the_right_day_there():
    """9 pm Monday in New York is Tuesday morning in Kolkata, and the clocks
    change in New York alone."""
    ist = zoneinfo.ZoneInfo("Asia/Kolkata")
    ny = ";TZID=America/New_York:20260105T210000"
    (e,), _ = _rule("FREQ=WEEKLY", ny, tz=ist)
    assert (e["recurrence"], e["date"], e["time"]) == ("weekly", "2026-01-06", "06:30")
    # Mon–Fri there is Tue–Sat here, which is no rule of ours: day by day
    days, _ = _rule("FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR", ny, tz=ist, ahead=7)
    assert [e["recurrence"] for e in days] == [None] * len(days)
    assert {dt.date.fromisoformat(e["date"]).weekday() for e in days} == {1, 2, 3, 4, 5}


def test_the_rules_agree_with_a_calendar_walked_day_by_day():
    """An oracle that shares nothing with the reader: every day is asked
    whether it belongs."""
    import random
    rng = random.Random(20260420)
    names = "MO TU WE TH FR SA SU".split()
    for _ in range(400):
        start = dt.date(2025, 1, 1) + dt.timedelta(days=rng.randrange(400))
        freq, gap = rng.choice(["DAILY", "WEEKLY", "MONTHLY"]), rng.choice([1, 1, 2, 3])
        on = set(rng.sample(range(7), rng.randrange(1, 4))) if freq == "WEEKLY" else set()
        nth = rng.choice([None, 1, 2, -1]) if freq == "MONTHLY" else None
        count = rng.choice([None, 5, 30])
        monday = start - dt.timedelta(days=start.weekday())

        def belongs(d):
            if freq == "DAILY":
                return (d - start).days % gap == 0
            if freq == "WEEKLY":
                return d.weekday() in on and (d - monday).days // 7 % gap == 0
            if ((d.year - start.year) * 12 + d.month - start.month) % gap:
                return False
            if nth is None:
                return d.day == start.day
            if d.weekday() != start.weekday():
                return False
            back = d + dt.timedelta(days=7)
            return (d.day - 1) // 7 + 1 == nth if nth > 0 else back.month != d.month
        lo, hi = dt.date(2026, 4, 20), dt.date(2026, 7, 19)
        want, d, seen = [], start, 0
        while d <= hi:
            if belongs(d) and (count is None or seen < count):
                seen += 1
                if d >= lo:
                    want.append(d)
            d += dt.timedelta(days=1)
        text = f"FREQ={freq};INTERVAL={gap}" + (f";COUNT={count}" if count else "")
        if on:
            text += ";BYDAY=" + ",".join(names[i] for i in on)
        if nth:
            text += f";BYDAY={nth}{names[start.weekday()]}"
        rule = imp_mod._Rule.parse(text, start)
        assert rule.days(start, lo, hi) == want, (text, start)
        series = rule.series(start)
        if series:
            from relation_os.extract import occurrences
            assert sorted({x for said, first in series for x in
                           occurrences(first, said, max(lo, start), hi)}) == [
                x for x in want if x >= start], (text, start, series)


def _cal(c, *events, h=None):
    return c.post("/v1/import/calendar", headers=h or _H7, files={
        "file": ("w.ics", _ics(*events).encode(), "text/calendar")}).json()


def test_a_weekly_meeting_is_kept_once_and_shown_every_week(tmp_path):
    c = _client(tmp_path)
    c.put("/v1/tenant/tz", json={"tz": "UTC"}, headers=_H7)
    today = dt.datetime.now(UTC).date()
    start = today - dt.timedelta(days=70)
    skip, moved = today + dt.timedelta(days=7), today + dt.timedelta(days=14)
    stamp = lambda d: d.strftime("%Y%m%d")  # noqa: E731
    series = _vevent("1:1", f":{stamp(start)}T235900", _ME, _ARJUN, "UID:a",
                     "RRULE:FREQ=WEEKLY")
    first = _cal(c, series)
    assert first["events"] == 1
    week = lambda: [i["date"] for i in _get(c, "/agenda", days=31)["items"]]  # noqa: E731
    every = [(today + dt.timedelta(days=7 * n)).isoformat() for n in range(5)]
    assert week() == every
    again = _cal(c, series)
    assert again["events"] == 0 and again["skipped"]["already saved"] == 1
    # next month's export: one week cancelled, another moved to the day after
    later = _cal(c, _vevent("1:1", f":{stamp(start)}T235900", _ME, _ARJUN, "UID:a",
                            "RRULE:FREQ=WEEKLY", f"EXDATE:{stamp(skip)}T235900"),
                 _vevent("1:1", f":{stamp(moved + dt.timedelta(days=1))}T235900", _ME, _ARJUN,
                         "UID:a", f"RECURRENCE-ID:{stamp(moved)}T235900"))
    assert later["events"] == 1                          # the moved one, once
    want = sorted({*every} - {skip.isoformat(), moved.isoformat()}
                  | {(moved + dt.timedelta(days=1)).isoformat()})
    assert week() == want
    card = _get(c, "/facts", person="Arjun Rao")
    assert card["last_touch"] is None                    # nobody met them ten times


def test_a_standup_pushes_before_each_and_never_as_the_days_news():
    e = _utc_engine()
    events, _ = _rule("FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR", ":20260406T100000",
                      "EXDATE:20260422T100000")
    entries = imp_mod.attendee_entries(events)
    ids = e.import_contacts(entries)["entities"]
    plan = e.plan_calendar(events, entries, ids, "w.ics")
    e.defer_or_ingest(plan.transcript, prepared=e.prepare_note(
        plan.transcript, extraction=plan.extraction, bindings=plan.bindings))
    e.settle_off(plan)
    e.con.execute("UPDATE fact SET created_at=?", (_ts(2026, 4, 1),))
    e.con.execute("UPDATE note SET created_at=?", (_ts(2026, 4, 1),))
    pushed = []
    now = _ts(2026, 4, 20, 0)
    while now < _ts(2026, 4, 27, 0):
        for i in _claim(e, now):
            pushed.append((i["reason"], dt.datetime.fromtimestamp(now, UTC).strftime("%a %H")))
            e.ack_notifications(i["ledger_ids"], now=now)
        now += 900
    assert pushed == [("meeting", f"{d} 09") for d in ("Mon", "Tue", "Thu", "Fri")]


# ============ birthdays: the age, and what to give ===========================

@pytest.mark.parametrize("note, day, turns", [
    ("person: Leena; evt: birthday @1996-05-03 !yearly", "2026-05-03", "turns 30"),
    ("person: Leena; evt: born @1996-05-03 !yearly", "2026-05-03", "turns 30"),
    ("person: Leena; evt: wedding anniversary @2021-05-03 !yearly", "2026-05-03", "5 years"),
    ("person: Leena; evt: father passed away @2025-05-03 !yearly", "2026-05-03", "1 year"),
    ("person: Leena; evt: birthday @2026-05-03 !yearly", "2026-05-03", None),   # born today
    ("person: Leena; evt: birthday @1796-05-03 !yearly", "2026-05-03", None)])  # a typo
def test_a_yearly_day_says_the_age_when_the_year_was_said(note, day, turns):
    e = _utc_engine()
    e.ingest(note)
    [x] = e.agenda(7, start=dt.date(2026, 4, 30), now=_ts(2026, 4, 30))
    assert (x["date"], x["turns"]) == (day, turns)


def test_an_age_nobody_told_is_never_said():
    """"her birthday is 3 May" is anchored on a year the calendar chose."""
    e = _utc_engine()
    e.extractor = _Fixed(lambda: Extraction(
        entities=[EntityOut("Leena")],
        facts=[FactOut("Leena", "birthday", "evt", event_date="2025-05-03",
                       recurrence="yearly")]))
    e.ingest("Leena's birthday is 3 May")
    [x] = e.agenda(7, start=dt.date(2026, 4, 30), now=_ts(2026, 4, 30))
    assert x["turns"] is None and x["gift"] == "no gift noted yet"


def test_a_birthday_reminds_what_they_like_never_anothers(tmp_path):
    c = _client(tmp_path)
    d = _day(3)
    born = f"1996{d[4:]}"
    for text in ("person: Leena; int: loves hiking", "person: Leena; pre: hates coffee",
                 "person: Leena; int: collects stamps", "person: Leena; wrk: at Zoho",
                 f"person: Leena; evt: birthday @{born} !yearly",
                 "person: Ravi; int: loves cars"):
        c.post("/v1/notes", json={"text": text}, headers=_H7)
    c.post("/v1/notes", json={"text": "person: Leena; int: loves sushi"},
           headers={"X-User-Id": "telegram:8"})
    item = lambda: next(i for i in _get(c, "/agenda")["items"] if i["text"] == "birthday")  # noqa: E731
    got = item()
    age = int(d[:4]) - 1996
    assert (got["turns"], got["hint"]) == (
        f"turns {age}", "remember: collects stamps, hates coffee")
    assert _get(c, "/agenda", headers={"X-User-Id": "telegram:8"})["items"] == []
    due = _get(c, "/due-briefings")
    text = str(due)
    assert f"turns {age}" in text and "sushi" not in text
    dump = c.get("/v1/export", headers=_H7).json()        # and it survives a restore
    r = c.post("/v1/import/graph", json=dump, headers={"X-User-Id": "telegram:9"})
    if r.status_code == 200:
        [x] = [i for i in _get(c, "/agenda", headers={"X-User-Id": "telegram:9"})["items"]]
        assert x["turns"] == f"turns {age}"


def test_a_birthday_costs_its_people_not_the_graph():
    e = _utc_engine()
    e.ingest("person: Leena; int: hiking; evt: birthday @1996-05-03 !yearly")
    seen = []
    e.con.set_trace_callback(seen.append)
    e.agenda(7, start=dt.date(2026, 4, 30), now=_ts(2026, 4, 30))
    e.con.set_trace_callback(None)
    reads = [s for s in seen if s.lstrip().upper().startswith("SELECT")]
    assert any("raw_transcript" in s for s in reads) and len(reads) > 2
    for sql in reads:
        plan = [r[3] for r in e.con.execute("EXPLAIN QUERY PLAN " + sql)]
        assert not [p for p in plan if p.startswith("SCAN") or "INDEX fact_tenant " in p], (sql, plan)


# ============ the tidier in the chat: /archive, /unarchive, /delete ==========

def test_the_words_people_read_are_words(tmp_path, monkeypatch):
    """"org" is the graph's word. Every surface says "organisation"."""
    c, bot = _client(tmp_path), None
    bot = _bot_on(c, monkeypatch)
    bot.handle(7, "org: Zoho; group: College; thing: Bike; place: Kochi; person: Arjun; "
                  "edge: user works_at Zoho", 7)
    for path in ("/entities", "/graph"):
        r = _get(c, path)
        rows = r.get("entities") or r["nodes"]
        words = {x["kind"]: x["kind_word"] for x in rows}
        assert words["org"] == "organisation" and words["group"] == "circle"
        assert words["person"] is None                   # nobody is labelled "person"
    said = _text(bot.handle(7, "/entities", 7))
    assert "[organisation]" in said and "[org]" not in said and "[person]" not in said
    assert _get(c, "/facts", person="Zoho")["kind_word"] == "organisation"


def _tap(bot, data, uid=7, mid=5):
    return bot.handle_callback({"id": "q", "from": {"id": uid}, "data": data,
                                "message": {"message_id": mid, "chat": {"id": uid}}})


def test_the_bot_puts_away_and_brings_back_anything(tmp_path, monkeypatch):
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    say = lambda t: _text(bot.handle(7, t, 7))  # noqa: E731
    assert "nothing put away" in say("/archive")
    say("person: Arjun; int: tea")
    say("org: Zoho; edge: user works_at Zoho")
    assert "put Arjun away" in say("/archive arjun")
    assert "put Zoho away" in say("/archive Zoho")
    shelf = bot.handle(7, "/archive", 7)
    assert "put away (2)" in shelf.text and "Zoho [organisation]" in shelf.text
    assert "Arjun" not in say("/entities")
    assert "tea" in say("/facts Arjun")                  # still there when asked
    assert "Arjun is back" in _text(_tap(bot, _chips(shelf, "ar")[0])) or \
        "Arjun is back" in say("/unarchive Arjun")
    assert "Arjun" in say("/entities")
    assert "that's you" in say("/archive me")
    assert "that's you" in say("/delete me")
    assert "usage" in say("/unarchive") and "usage" in say("/delete")
    assert "⚠️" in say("/archive Nobody") or "don't" in say("/archive Nobody")


def test_the_bot_deletes_only_after_a_yes(tmp_path, monkeypatch):
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    say = lambda t, uid=7: _text(bot.handle(uid, t, uid))  # noqa: E731
    say("person: Arjun; int: tea")
    say("person: Arjun; int: mine", 8)
    ask = bot.handle(7, "/delete Arjun", 7)
    assert "no undo" in ask.text and _chips(ask) == ["di", "dx"]
    assert "tea" in say("/facts Arjun")                  # asked, not done
    assert "isn't open" in _text(_tap(bot, "di", uid=8))  # another member's tap
    _tap(bot, "dx")
    assert "isn't open" in _text(_tap(bot, "di"))        # cancelled is cancelled
    assert "tea" in say("/facts Arjun")
    bot.handle(7, "/delete Arjun", 7)
    assert "deleted Arjun" in _text(_tap(bot, "di"))
    assert "isn't open" in _text(_tap(bot, "di"))        # a double tap
    assert "tea" not in say("/facts Arjun")
    assert "mine" in say("/facts Arjun", 8)
    bot.handle(8, "/delete Arjun", 8)
    bot._pending_delete[8] = (*bot._pending_delete[8][:2], 0.0)  # asked long ago
    assert "isn't open" in _text(_tap(bot, "di", uid=8))
    assert "mine" in say("/facts Arjun", 8)


def test_two_arjuns_are_never_deleted_by_a_guess(tmp_path, monkeypatch):
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    e = c.app.state.make_engine("telegram:7")
    e.import_contacts([{"name": "Arjun Rao", "contacts": [
        {"channel": "phone", "value": f"+91 98950 {n}"}]} for n in ("11111", "22222")])
    a, b = _held(e, "Arjun Rao")
    which = bot.handle(7, "/delete Arjun Rao", 7)
    assert "Which Arjun Rao" in which.text and set(_chips(which, "dw")) == {f"dw:{a}", f"dw:{b}"}
    ask = _tap(bot, f"dw:{b}")
    assert "no undo" in ask.text and _held(e, "Arjun Rao") == [a, b]
    _tap(bot, "di")
    assert _held(e, "Arjun Rao") == [a]
    away = bot.handle(7, "/archive Arjun Rao", 7)        # one left: no question
    assert "put Arjun Rao away" in away.text


@pytest.mark.parametrize("data", ["dw:", "dw:x", "dw:999999", "ar:1", "ar:x:1", "ar:999999:1",
                                  "dw:99999999999999999999", "di:extra", "ar:0:1"])
def test_a_chip_that_makes_no_sense_changes_nothing(tmp_path, monkeypatch, data):
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    bot.handle(7, "person: Arjun; int: tea", 7)
    before = _export(c)["entities"]
    _tap(bot, data)                                      # answered, never a crash
    assert _export(c)["entities"] == before


# ---- circles, by whoever keeps them ------------------------------------------
# A circle could only be made, never added to or left; the picker sent names, so
# two people called Arjun became one member; and you were in none of yours.

def _folk(c, *people, headers=_H7):
    """People of these names, each a person of their own, in order -> ids."""
    e = c.app.state.make_engine(headers["X-User-Id"])
    from relation_os import er
    ids = [er.create_entity(e.con, n, "person", e.tenant_id) for n in people]
    e.con.commit()
    return ids


def _put_in(c, headers=_H7, key=None, **body):
    return c.post("/v1/circles/tag", json=body,
                  headers={**headers, **({"Idempotency-Key": key} if key else {})})


def _me(c, headers=_H7):
    return _get(c, "/facts", headers=headers, person="me")["entity_id"]


def _group(c, name, headers=_H7):
    return next(x["id"] for x in _get(c, "/entities", headers=headers, kind="group")["entities"]
                if x["canonical_name"] == name)


def _inside(c, gid, headers=_H7):
    return {m["id"]: m["edge_id"]
            for m in _get(c, "/entities", headers=headers, circle=gid, limit=100)["entities"]}


def test_two_people_of_one_name_are_two_members_and_nobody_is_asked_about(tmp_path):
    c = _client(tmp_path)
    a, b, meera = _folk(c, "Arjun", "Arjun", "Meera")
    r = _put_in(c, member_ids=[a, b, meera], circle="Book club").json()
    assert not r["pending_references"] and len(r["edges"]) == 3
    gid = _group(c, "Book club")
    assert set(_inside(c, gid)) == {a, b, meera}
    # Later, one more, by id on both ends: no new circle, no new name learned.
    (sahal,) = _folk(c, "Sahal")
    before = len(_export(c)["entities"])
    assert _put_in(c, member_ids=[sahal, a], circle_id=gid).status_code == 200
    assert set(_inside(c, gid)) == {a, b, meera, sahal}
    dump = _export(c)
    assert len(dump["entities"]) == before
    assert not [x for x in dump["aliases"] if x["name"].startswith("#")]
    # The note says it in names, never in ids.
    assert dump["notes"][-1]["raw_transcript"] == "(tagged: Sahal, Arjun = Book club)"


def test_you_are_in_your_own_circles(tmp_path):
    c = _client(tmp_path)
    (meera,) = _folk(c, "Meera")
    me = _me(c)
    _put_in(c, member_ids=[meera, me], circle="Family")
    gid = _group(c, "Family")
    page = _get(c, "/entities", circle=gid)
    assert {m["kind"] for m in page["entities"]} == {"person", "self"} and page["total"] == 2
    assert [x["name"] for x in _get(c, "/facts", person="me")["circles"]] == ["Family"]
    # ... and still in no other list, whatever is typed.
    for q in ({}, {"q": "me"}, {"view": "recent"}, {"kind": "person"}):
        assert me not in [m["id"] for m in _get(c, "/entities", **q)["entities"]], q
    # A rhythm on it nudges about Meera, never about yourself.
    c.put(f"/v1/entities/{gid}/cadence", json={"every_days": 7}, headers=_H7)
    e = c.app.state.make_engine("telegram:7")
    late = e.due_items(now=_time.time() + 30 * 86400)
    assert {d.entity_id for d in late if d.reason == "overdue"} == {meera}


def test_leaving_a_circle_forgets_nobody_and_can_be_undone(tmp_path):
    c = _client(tmp_path)
    arjun, meera = _folk(c, "Arjun", "Meera")
    _put_in(c, member_ids=[arjun, meera], circle="College")
    gid = _group(c, "College")
    edge = _inside(c, gid)[arjun]
    assert _get(c, "/facts", entity_id=arjun)["circles"] == [
        {"entity_id": gid, "name": "College", "edge_id": edge}]
    assert c.post(f"/v1/forget-edge/{edge}", headers=_H7).status_code == 200
    assert c.post(f"/v1/forget-edge/{edge}", headers=_H7).status_code == 404    # a double tap
    assert set(_inside(c, gid)) == {meera}
    assert _get(c, "/facts", entity_id=arjun)["circles"] == []
    assert ("Arjun", "member_of", "College", "stale") in _edges(c)               # history kept
    _put_in(c, member_ids=[arjun], circle_id=gid)                               # undo
    assert set(_inside(c, gid)) == {arjun, meera}
    assert len([x for x in _edges(c) if x[0] == "Arjun"]) == 1


def test_only_people_go_in_a_circle_and_only_into_a_circle_of_yours(tmp_path):
    c = _client(tmp_path)
    (arjun,) = _folk(c, "Arjun")
    c.post("/v1/notes", json={"text": "org: Zoho; wrk: makes software"}, headers=_H7)
    zoho = next(x["id"] for x in _export(c)["entities"] if x["kind"] == "org")
    _put_in(c, member_ids=[arjun], circle="College")
    gid = _group(c, "College")
    other = {"X-User-Id": "telegram:8"}
    (theirs,) = _folk(c, "Vikram", headers=other)
    notes = len(_export(c)["notes"])
    for body, code in [
            ({"member_ids": [zoho], "circle_id": gid}, 422),       # not a person
            ({"member_ids": [gid], "circle_id": gid}, 422),        # a circle in itself
            ({"member_ids": [theirs], "circle_id": gid}, 404),     # someone else's friend
            ({"member_ids": [999999], "circle_id": gid}, 404),
            ({"member_ids": [arjun], "circle_id": arjun}, 404),    # not a circle
            ({"member_ids": [arjun], "circle_id": 999999}, 404),
            ({"member_ids": [arjun]}, 422), ({"circle_id": gid}, 422),
            ({"member_ids": [arjun], "circle": "x", "circle_id": gid}, 422),
            ({"member_ids": [arjun] * 51, "circle_id": gid}, 422),
            ({"member_ids": [2 ** 70], "circle_id": gid}, 422)]:
        assert _put_in(c, **body).status_code == code, body
    assert _put_in(c, headers=other, member_ids=[theirs], circle_id=gid).status_code == 404
    assert len(_export(c)["notes"]) == notes and set(_inside(c, gid)) == {arjun}


def test_a_tap_sent_twice_joins_once_and_a_typed_name_beside_ids_still_asks(tmp_path):
    c = _client(tmp_path)
    a, b, meera = _folk(c, "Arjun", "Arjun", "Meera")
    first = _put_in(c, key="t1", member_ids=[meera], circle="Gym").json()
    again = _put_in(c, key="t1", member_ids=[meera], circle="Gym").json()
    assert again["replayed"] and again["note_id"] == first["note_id"]
    assert _put_in(c, key="t1", member_ids=[a], circle="Gym").status_code == 422
    gid = _group(c, "Gym")
    # Typed "Arjun" + a tapped Meera, into the circle by id: only Arjun is asked
    # about, and the answer keeps the rest as it was tapped.
    ask = _put_in(c, members=["Arjun"], member_ids=[meera], circle_id=gid
                  ).json()["pending_references"][0]
    assert {x["id"] for x in ask["candidates"]} == {a, b}
    c.post(f"/v1/references/{ask['id']}/select", json={"candidate_id": b}, headers=_H7)
    assert set(_inside(c, gid)) == {meera, b}


@pytest.mark.parametrize("name", ["Rao, Arjun", "A=B", "=", "മീര", "Ma Clg Keerthana"])
def test_a_name_the_tag_grammar_cannot_write_still_joins_by_id(tmp_path, name):
    c = _client(tmp_path)
    (pid,) = _folk(c, name)
    assert _put_in(c, member_ids=[pid], circle="Club").status_code == 200
    assert set(_inside(c, _group(c, "Club"))) == {pid}
    assert next(x for x in _export(c)["entities"] if x["id"] == pid)["canonical_name"] == name


def test_a_circle_merged_or_archived_away_is_not_one_you_are_in(tmp_path):
    c = _client(tmp_path)
    (arjun,) = _folk(c, "Arjun")
    _put_in(c, member_ids=[arjun], circle="Gym")
    _put_in(c, member_ids=[arjun], circle="College")
    _archive(c, _group(c, "Gym"))
    names = lambda: [x["name"] for x in _get(c, "/facts", entity_id=arjun)["circles"]]  # noqa: E731
    assert names() == ["College"]
    _forget(c, _group(c, "College"))
    assert names() == []


def test_random_joining_and_leaving_matches_a_plain_set(tmp_path):
    """Sixty taps over people, namesakes, you and three circles, read back from
    both ends every time."""
    import random
    c = _client(tmp_path)
    people = [*_folk(c, "Arjun", "Arjun", "Meera", "Neha", "Sneha"), _me(c)]
    circles = {}
    for name in ("Gym", "College", "Family"):
        _put_in(c, member_ids=[people[0]], circle=name)
        circles[_group(c, name)] = {people[0]}
    rng = random.Random(7)
    for step in range(60):
        gid, pid = rng.choice(list(circles)), rng.choice(people)
        if pid in circles[gid] and rng.random() < .7:
            c.post(f"/v1/forget-edge/{_inside(c, gid)[pid]}", headers=_H7)
            circles[gid].discard(pid)
        else:
            assert _put_in(c, member_ids=[pid], circle_id=gid).status_code == 200
            circles[gid].add(pid)
        assert set(_inside(c, gid)) == circles[gid], step
        assert {x["entity_id"] for x in _get(c, "/facts", entity_id=pid)["circles"]} == {
            g for g, inside in circles.items() if pid in inside}, step


def test_the_circle_reads_seek_their_index():
    e = _utc_engine()
    e.ingest("person: Arjun; int: chess")
    e.defer_or_ingest(tag_transcript(["Arjun"], "college"))
    seen = []
    e.con.set_trace_callback(seen.append)
    e.circles_of(_pid(e, "Arjun"))
    e.con.set_trace_callback(None)
    plan = " ".join(r[3] for r in e.con.execute("EXPLAIN QUERY PLAN " + seen[-1]))
    assert "SCAN" not in plan.replace("SCAN CONSTANT", "") and "entity_a=?" in plan, plan


def test_the_bot_keeps_circles(tmp_path, monkeypatch):
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    say = lambda t, uid=7: bot.handle(uid, t, uid)  # noqa: E731
    assert "no circles yet" in _text(say("/circles"))
    say("/tag Arjun, Meera, me = college")
    say("/tag Neha = college")                               # more people, later
    say("/tag Arjun = gym")
    listed = say("/circles@relationbot")
    assert "your circles (2)" in _text(listed) and len(_chips(listed, "cm")) == 2
    shown = say("/circles college")
    assert _text(shown).startswith("👥 college (4):")
    for who in ("• Arjun", "• Meera", "• Neha", "• you", "/tag <name> = college"):
        assert who in _text(shown), who
    assert _text(_tap(bot, f"cm:{_group(c, 'college')}")) == _text(shown)
    assert "👥 in college" in _text(say("/facts Arjun")) and "👥 in gym" in _text(say("/facts Arjun"))
    chip = next(b["callback_data"] for row in shown.buttons for b in row if "you" in b["text"])
    # Another member of a shared chat taps it: not theirs, nothing changes.
    assert "👥" not in _text(_tap(bot, chip, uid=9))
    assert "• you" in _text(say("/circles college"))
    out = _text(_tap(bot, chip))
    assert out.startswith("✖ took you out of college") and "👥 college (3):" in out
    assert "• you" not in out
    assert "took" not in _text(_tap(bot, chip))              # a stale chip
    last = _chips(say("/circles gym"), "cr")
    assert "nobody is in gym" in _text(_tap(bot, last[0]))
    assert "👥" not in _text(say("/circles nosuch"))


def test_the_bot_asks_which_circle_when_two_share_a_name(tmp_path, monkeypatch):
    c = _client(tmp_path)
    bot = _bot_on(c, monkeypatch)
    from relation_os import er
    e = c.app.state.make_engine("telegram:7")
    gids = [er.create_entity(e.con, "gang", "group", e.tenant_id) for _ in range(2)]
    e.con.commit()
    (arjun,) = _folk(c, "Arjun")
    asked = bot.handle(7, "/circles gang", 7)
    assert set(_chips(asked, "cm")) == {f"cm:{g}" for g in gids}
    # An id says which, where a name cannot.
    bot.handle(7, f"/tag #{arjun}, me = #{gids[1]}", 7)
    assert set(_inside(c, gids[1])) == {arjun, _me(c)} and not _inside(c, gids[0])


# ---------------------------------------------------------------------------
# The photographer: photos from the chat, the page and the phone, of people
# who share a name, of things and of themselves; files that are no photo;
# photos taken back, merged, restored, forgotten.
# ---------------------------------------------------------------------------
_PNG = b"\x89PNG\r\n\x1a\nrest"


def _snap(c, data=JPEG, headers=_H7, name="a.jpg", **whose):
    return c.post("/v1/media", data=whose, headers=headers, files={"file": (name, data)})


def _album(c, entity_id, headers=_H7):
    return [p["media_id"] for p in
            _get(c, "/facts", headers=headers, entity_id=entity_id)["photos"]]


def _files(tmp_path):
    return sorted(p.read_bytes() for p in (tmp_path / "media").rglob("*") if p.is_file())


@pytest.fixture
def snapper(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return _client(tmp_path)


def test_a_photo_for_one_of_two_arjuns_is_asked_about_and_nothing_is_kept(snapper, tmp_path):
    c = snapper
    one, two = _folk(c, "Arjun", "Arjun")
    asked = _snap(c, person="Arjun").json()["ambiguous"]
    assert {x["id"] for x in asked["candidates"]} == {one, two}
    assert _files(tmp_path) == [] and _album(c, one) == _album(c, two) == []
    kept = _snap(c, entity_id=two, caption="at the gym").json()
    assert (kept["entity_id"], kept["person"]) == (two, "Arjun")
    assert _album(c, two) == [kept["media_id"]] and _album(c, one) == []
    shown = _get(c, "/media/Arjun")
    assert shown["media"] == [] and len(shown["ambiguous"]["candidates"]) == 2


@pytest.mark.parametrize("data", [
    b"", b"\x00" * 40, b"<html><script>alert(1)</script></html>", b"<svg onload=x>",
    b"GIF", b"\xff\xd8", b"RIFF\x00\x00\x00\x00WAVEfmt ", b"%PDF-1.7", b"MZ\x90"])
def test_what_is_no_photo_is_refused_whatever_it_is_called(snapper, tmp_path, data):
    (arjun,) = _folk(snapper, "Arjun")
    for name in ("a.jpg", "a.png", "../../a.jpg"):
        r = _snap(snapper, data, name=name, entity_id=arjun)
        assert r.status_code == 422 and "not a photo" in r.json()["detail"]
    assert _snap(snapper, data, person="Somebody New").status_code == 422
    assert _files(tmp_path) == []
    assert _get(snapper, "/entities", q="Somebody")["total"] == 0


def test_a_photo_is_served_as_what_it_is_not_as_what_it_was_called(snapper):
    (arjun,) = _folk(snapper, "Arjun")
    mid = _snap(snapper, _PNG, name="evil.html", entity_id=arjun).json()["media_id"]
    r = snapper.get(f"/v1/media/file/{mid}", headers=_H7)
    assert r.content == _PNG and r.headers["content-type"] == "image/png"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["cache-control"].startswith("private")


def test_a_photo_is_its_owners_alone(snapper, tmp_path):
    c, other = snapper, {"X-User-Id": "telegram:9"}
    (arjun,) = _folk(c, "Arjun")
    mid = _snap(c, entity_id=arjun).json()["media_id"]
    assert c.get(f"/v1/media/file/{mid}", headers=other).status_code == 404
    assert c.post(f"/v1/forget-media/{mid}", headers=other).status_code == 404
    assert c.get("/v1/media/Arjun", headers=other).status_code == 404
    assert _snap(c, headers=other, entity_id=arjun).status_code == 404
    assert _files(tmp_path) == [JPEG] and _album(c, arjun) == [mid]


@pytest.mark.parametrize("whose", [
    {}, {"person": "Arjun", "entity_id": 1}, {"entity_id": "abc"}, {"entity_id": 2**70},
    {"entity_id": 999}, {"person": ""}, {"person": "  "}, {"person": "she"},
    {"person": "Arjun's wife"}])
def test_a_photo_of_nobody_in_particular_is_refused_and_leaves_nothing(
        snapper, tmp_path, whose):
    r = _snap(snapper, **whose)
    assert r.status_code in (404, 422), r.text
    assert _files(tmp_path) == []
    assert _get(snapper, "/entities")["total"] == 0


def test_anything_can_be_pictured_and_so_can_you(snapper):
    c = snapper
    c.post("/v1/notes", headers=_H7, json={"text": "thing: bike; edge: me owns bike"})
    c.post("/v1/notes", headers=_H7, json={"text": "org: Zoho; place: Ooty"})
    for e in _get(c, "/entities")["entities"]:
        mid = _snap(c, entity_id=e["id"]).json()["media_id"]
        assert _album(c, e["id"]) == [mid], e["canonical_name"]
    mid = _snap(c, person="me").json()["media_id"]
    assert [p["media_id"] for p in _get(c, "/facts", person="me")["photos"]] == [mid]
    assert _get(c, "/media/me")["media"][0]["media_id"] == mid


@pytest.mark.parametrize("name", ["A/C Repair", "മീര", "O'Brien & Sons", "50% off", "a?b#c"])
def test_a_photo_is_found_by_whatever_the_name_is(snapper, name):
    from urllib.parse import quote
    (someone,) = _folk(snapper, name)
    mid = _snap(snapper, entity_id=someone).json()["media_id"]
    assert _get(snapper, "/media/" + quote(name, safe=""))["media"][0]["media_id"] == mid


def test_a_photo_taken_back_is_nowhere_and_stays_gone(snapper):
    c = snapper
    (arjun,) = _folk(c, "Arjun")
    old, new = (_snap(c, entity_id=arjun).json()["media_id"] for _ in range(2))
    assert _album(c, arjun) == [new, old]                   # newest first
    assert c.post(f"/v1/forget-media/{new}", headers=_H7).status_code == 200
    assert c.post(f"/v1/forget-media/{new}", headers=_H7).status_code == 404
    assert _album(c, arjun) == [old]
    assert c.get(f"/v1/media/file/{new}", headers=_H7).status_code == 404
    dump = _get(c, "/export")
    c.post("/v1/import/graph", headers=_H7, files={"file": ("g.json", json.dumps(dump))})
    (who,) = _get(c, "/entities")["entities"]
    (left,) = _album(c, who["id"])
    assert c.get(f"/v1/media/file/{left}", headers=_H7).status_code == 200


def test_a_dump_with_a_made_up_photo_status_is_refused_whole(snapper):
    c = snapper
    (arjun,) = _folk(c, "Arjun")
    mid = _snap(c, entity_id=arjun).json()["media_id"]
    dump = _get(c, "/export")
    dump["media"][0]["status"] = "secret"
    r = c.post("/v1/import/graph", headers=_H7, files={"file": ("g.json", json.dumps(dump))})
    assert r.status_code == 422 and _album(c, arjun) == [mid]


def test_joining_two_people_joins_their_photos(snapper):
    c = snapper
    one, two = _folk(c, "Arjun", "Arjun Rao")
    first, second = (_snap(c, entity_id=i).json()["media_id"] for i in (one, two))
    gone = _snap(c, entity_id=one).json()["media_id"]
    c.post(f"/v1/forget-media/{gone}", headers=_H7)
    c.post("/v1/confirm", headers=_H7, json={"dup_id": one, "target_id": two})
    assert _album(c, two) == [second, first]


def test_a_new_photo_brings_someone_back_and_a_deleted_one_takes_none(snapper):
    c = snapper
    (arjun,) = _folk(c, "Arjun")
    c.put(f"/v1/entities/{arjun}/archived", headers=_H7, json={"archived": True})
    _snap(c, entity_id=arjun)
    assert _get(c, "/facts", entity_id=arjun)["archived"] is False
    c.post(f"/v1/forget-entity/{arjun}", headers=_H7)
    assert _snap(c, entity_id=arjun).status_code == 404


def test_random_snapping_matches_a_plain_list(snapper, tmp_path):
    import random
    c, rng = snapper, random.Random(4)
    people = _folk(c, "Arjun", "Meera", "Ravi")
    albums = {p: [] for p in people}
    for _ in range(80):
        who = rng.choice(people)
        if rng.random() < .6 or not albums[who]:
            albums[who].insert(0, _snap(c, entity_id=who).json()["media_id"])
        elif rng.random() < .8:
            mid = albums[who].pop(rng.randrange(len(albums[who])))
            assert c.post(f"/v1/forget-media/{mid}", headers=_H7).status_code == 200
        else:
            assert _snap(c, b"nope", entity_id=who).status_code == 422
        assert _album(c, who) == albums[who]
    e = c.app.state.make_engine("telegram:7")
    assert len(_files(tmp_path)) == e.con.execute("SELECT COUNT(*) FROM media").fetchone()[0]


def test_a_photo_read_seeks_its_person_not_the_album():
    e = make_engine()
    plan = " ".join(r["detail"] for r in e.con.execute(
        "EXPLAIN QUERY PLAN SELECT id FROM media WHERE tenant_id=1 AND entity_id=1 "
        "AND status='active' ORDER BY created_at DESC, id DESC"))
    assert "SEARCH media" in plan and "SCAN" not in plan


# In the chat: the photo waits for "which Arjun?", and so does /photo.
def _camera_bot(c, monkeypatch):
    bot = _bot_on(c, monkeypatch)
    sent = []
    monkeypatch.setattr(bot, "_tg_file", lambda file_id: JPEG)
    monkeypatch.setattr(bot, "send_photo", lambda chat, media, uid: sent.append(media["media_id"]))
    return bot, sent


def _send_photo(bot, caption, uid=7):
    return bot.route(uid, {"message_id": 3, "from": {"id": uid}, "caption": caption,
                           "photo": [{"file_id": "big", "file_size": 9}]})


def test_the_chat_asks_whose_photo_it_is_and_a_tap_puts_it_there(snapper, monkeypatch):
    c = snapper
    one, two = _folk(c, "Arjun", "Arjun")
    bot, sent = _camera_bot(c, monkeypatch)
    assert "Arjun" in _send_photo(bot, "Arjun")
    assert _album(c, one) == _album(c, two) == []
    # Somebody else in the chat taps first: it is not theirs to place.
    assert "isn't waiting" in _text(_tap(bot, f"pa:{two}", uid=9))
    assert "photo attached to Arjun" in _text(_tap(bot, f"pa:{two}"))
    assert "isn't waiting" in _text(_tap(bot, f"pa:{one}"))              # a second tap
    (mid,) = _album(c, two)
    assert _album(c, one) == []
    asked = bot.handle(7, "/photo Arjun", 7)
    assert set(_chips(asked, "ps")) == {f"ps:{one}", f"ps:{two}"} and sent == []
    _tap(bot, f"ps:{two}")
    assert sent == [mid]
    assert "photos" in _text(_tap(bot, f"ps:{one}")) and sent == [mid]   # has none
    _tap(bot, f"ps:{two}", uid=9)                                        # not theirs
    _tap(bot, "ps:nope")
    assert sent == [mid]


def test_a_photo_nobody_placed_in_time_is_let_go(snapper, monkeypatch):
    one, _ = _folk(snapper, "Arjun", "Arjun")
    bot, _sent = _camera_bot(snapper, monkeypatch)
    _send_photo(bot, "Arjun")
    monkeypatch.setattr(type(bot), "RESTORE_TTL", -1)
    assert "isn't waiting" in _text(_tap(bot, f"pa:{one}")) and _album(snapper, one) == []


def test_a_photo_from_the_phone_shows_in_the_chat(snapper, monkeypatch):
    """No Telegram file behind it: the bot sends the server's own bytes."""
    from relation_os import telegram_bot as tb
    (arjun,) = _folk(snapper, "Arjun")
    mid = _snap(snapper, entity_id=arjun).json()["media_id"]
    bot = _bot_on(snapper, monkeypatch)
    out, plain = [], tb._http_multipart

    def urlopen(req, timeout=None):
        import io
        r = snapper.get(req.full_url.split(":8321", 1)[1], headers=dict(req.header_items()))
        return io.BytesIO(r.content if r.status_code == 200 else b"")
    monkeypatch.setattr(tb.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(tb, "_http_multipart", lambda url, fields, files, headers=None: (
        out.append(files["photo"][1]) or {"ok": True} if ":8321" not in url
        else plain(url, fields, files, headers)))
    bot.handle(7, "/photo Arjun", 7)
    assert out == [JPEG] and mid


def test_the_page_shows_photos_as_the_policy_allows(snapper):
    from relation_os import miniapp
    js = (miniapp.STATIC_DIR / "app.js").read_text()
    policy = miniapp.PAGE_HEADERS["Content-Security-Policy"]
    assert "img-src 'self' data: blob:;" in policy and "blob:" not in policy.split("img-src")[0]
    # Fetched with the credential (an <img src> to the API would be a 401),
    # memory given back, and removing asks first.
    assert "fetch(photo.url, { headers: AUTH })" in js and "revokeObjectURL" in js
    assert js.index('confirm("Remove this photo?")') < js.index("/forget-media/")
    assert "innerHTML" not in js
