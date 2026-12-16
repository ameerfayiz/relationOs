"""Phase 4.3: export (the backup story) and the two imports it must not be
confused with.

CONTACT import (CSV/vCard) ADDS people: it anchors every row to ONE synthetic
note (provenance) and never fires a confirm chip per row — near-duplicates come
back as a needs_review list for later /merge.

GRAPH import (an /export dump) REPLACES the tenant's whole graph: ids are
remapped, history (stale facts, retracted edges) comes back intact, and the wipe
is atomic. It is destructive, so every surface confirms before running it.

Export keeps stale facts and retracted edges — history is the product.
"""
import io
import json

import pytest
from fastapi.testclient import TestClient

import relation_os.server as srv
import relation_os.telegram_bot as tb
from relation_os import db, er
from relation_os.config import Config
from relation_os.correct import RuleCorrector
from relation_os.importer import parse, parse_csv, parse_vcard
from relation_os.server import create_app
from tests.conftest import make_engine, tenant_headers

CSV_TEXT = (
    "Name,Email,Phone\n"
    "Arjun Rao,arjun@example.com,+91 99999 11111\n"
    "Meera Nair,meera@example.com,\n"
)

VCARD_TEXT = (
    "BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Arjun Rao\r\n"
    "EMAIL;TYPE=INTERNET:arjun@example.com\r\nTEL;TYPE=CELL:+91 99999 11111\r\n"
    "END:VCARD\r\n"
    "BEGIN:VCARD\r\nVERSION:3.0\r\nN:Nair;Meera;;;\r\n"
    "EMAIL:meera@example.com\r\nEND:VCARD\r\n"
)


# ---- parsers (pure) ----
def test_parse_csv_reads_name_and_channels():
    entries = parse_csv(CSV_TEXT)
    assert [e["name"] for e in entries] == ["Arjun Rao", "Meera Nair"]
    assert {"channel": "email", "value": "arjun@example.com"} in entries[0]["contacts"]
    assert {"channel": "phone", "value": "+91 99999 11111"} in entries[0]["contacts"]
    assert entries[1]["contacts"] == [{"channel": "email", "value": "meera@example.com"}]


def test_parse_vcard_uses_fn_or_assembles_n():
    entries = parse_vcard(VCARD_TEXT)
    assert [e["name"] for e in entries] == ["Arjun Rao", "Meera Nair"]   # FN, then N
    assert {"channel": "phone", "value": "+91 99999 11111"} in entries[0]["contacts"]


def test_parse_sniffs_format():
    assert len(parse(VCARD_TEXT, "contacts.vcf")) == 2
    assert len(parse(CSV_TEXT, "contacts.csv")) == 2
    assert len(parse(VCARD_TEXT, "")) == 2          # sniffed from content


# ---- import policy ----
def test_import_anchors_every_row_to_one_note():
    e = make_engine()
    r = e.import_contacts(parse_csv(CSV_TEXT), source="contacts.csv")
    note_id = r["note_id"]
    rows = e.con.execute(
        "SELECT DISTINCT source_note_id FROM contact WHERE tenant_id=?",
        (e.tenant_id,)).fetchall()
    assert [x["source_note_id"] for x in rows] == [note_id]   # one note for the file
    assert e.con.execute("SELECT COUNT(*) FROM note WHERE tenant_id=?",
                         (e.tenant_id,)).fetchone()[0] == 1
    assert len(r["created"]) == 2 and r["merged"] == []


def test_import_merges_exact_alias_and_defers_gray_zone():
    e = make_engine()
    e.ingest("person: Arjun Rao; int: fountain pens")
    r = e.import_contacts(parse_csv(CSV_TEXT), source="contacts.csv")
    # exact alias -> merged into the existing person, no duplicate created
    assert [m["name"] for m in r["merged"]] == ["Arjun Rao"]
    assert e.con.execute(
        "SELECT COUNT(*) FROM entity WHERE tenant_id=? AND canonical_name='Arjun Rao'",
        (e.tenant_id,)).fetchone()[0] == 1
    # the contact attached to the existing person
    assert e.con.execute(
        "SELECT COUNT(*) FROM contact c JOIN alias a ON a.entity_id=c.entity_id "
        "WHERE c.tenant_id=? AND a.name='Arjun Rao'", (e.tenant_id,)).fetchone()[0] >= 1


def test_import_lists_near_duplicates_instead_of_confirm_chips():
    e = make_engine()
    e.ingest("person: Arjoon; int: fountain pens")      # near-duplicate of "Arjun Rao"
    r = e.import_contacts([{"name": "Arjun", "contacts": []}], source="x.csv")
    # a new person is created; the near-match is deferred to a later /merge
    assert len(r["created"]) == 1
    assert r["needs_review"] and r["needs_review"][0]["name"] == "Arjun"
    assert r["needs_review"][0]["target_id"] != r["needs_review"][0]["dup_id"]


# ---- identifiers outrank name math (batch ER policy) ----
def test_import_disjoint_phones_veto_the_review_line():
    """Prefix-convention names ('Ma Cls ...') score in the confirm band on name
    alone, but different phone numbers mean different people — no review noise."""
    e = make_engine()
    r = e.import_contacts([
        {"name": "Ma Cls Megna",
         "contacts": [{"channel": "phone", "value": "+91 88888 22222"}]},
        {"name": "Ma Cls Denoy",
         "contacts": [{"channel": "phone", "value": "+91 77777 33333"}]},
    ], source="contacts.vcf")
    assert len(r["created"]) == 2
    assert r["needs_review"] == []


def test_import_shared_phone_and_similar_name_merges_the_dup():
    """The same contact exported twice under variant spellings (SIM/Google dups)
    merges by its phone number — formatting differences included."""
    e = make_engine()
    e.import_contacts([{"name": "Arjun Rao", "contacts": [
        {"channel": "phone", "value": "+91 99999 11111"}]}], source="a.vcf")
    r = e.import_contacts([{"name": "Arjun Rao Zoho", "contacts": [
        {"channel": "phone", "value": "09999911111"}]}], source="b.vcf")
    assert r["created"] == [] and r["needs_review"] == []
    assert [m["name"] for m in r["merged"]] == ["Arjun Rao Zoho"]
    assert e.con.execute("SELECT COUNT(*) FROM entity WHERE tenant_id=? AND kind='person'",
                         (e.tenant_id,)).fetchone()[0] == 1
    # the file's spelling survives as an alias of the merged person
    assert e.con.execute(
        "SELECT COUNT(*) FROM alias WHERE tenant_id=? AND name='Arjun Rao Zoho'",
        (e.tenant_id,)).fetchone()[0] == 1


def test_import_shared_phone_under_unlike_name_asks():
    """A shared number under an unlike name ('Mom' vs 'Amma') is genuinely
    ambiguous — never silent-merged (invariant 3), listed for review instead."""
    e = make_engine()
    first = e.import_contacts([{"name": "Mom", "contacts": [
        {"channel": "phone", "value": "+91 99999 11111"}]}], source="a.vcf")
    r = e.import_contacts([{"name": "Amma", "contacts": [
        {"channel": "phone", "value": "99999 11111"}]}], source="b.vcf")
    assert len(r["created"]) == 1
    assert [x["target_id"] for x in r["needs_review"]] == [
        first["created"][0]["entity_id"]]


def test_import_review_line_survives_when_no_shared_channel():
    """The veto needs identifier evidence on BOTH sides — a name match against
    a person with no stored phone still gets its review line."""
    e = make_engine()
    e.ingest("person: Arjoon; int: fountain pens")       # no contact rows
    r = e.import_contacts([{"name": "Arjun", "contacts": [
        {"channel": "phone", "value": "+91 55555 66666"}]}], source="x.csv")
    assert r["needs_review"] and r["needs_review"][0]["name"] == "Arjun"


# ---- export ----
def test_export_includes_history_and_provenance():
    e = make_engine()
    e.ingest("person: Arjun; wrk: works at Infosys; edge: user works_at Infosys")
    RuleCorrector(e).apply("person: Arjun; wrk: works at Voicestack, not Infosys")
    dump = e.export()
    assert {"entities", "notes", "facts", "edges", "contacts", "gifts",
            "media", "aliases"} <= set(dump)
    # stale facts survive the export — "why did it once think this?" stays answerable
    assert any(f["status"] == "stale" for f in dump["facts"])
    assert all(f["source_note_id"] for f in dump["facts"])     # provenance intact
    assert len(dump["notes"]) == 2


def test_export_endpoint_and_import_endpoint(tmp_path):
    c = TestClient(create_app(Config(db_path=str(tmp_path / "t.db"))))
    h = tenant_headers()
    c.post("/v1/notes", json={"text": "person: Arjun; int: fountain pens"}, headers=h)

    dump = c.get("/v1/export", headers=h).json()
    assert any(p["canonical_name"] == "Arjun" for p in dump["entities"])
    assert len(dump["notes"]) == 1

    r = c.post("/v1/import/contacts",
               files={"file": ("contacts.csv", CSV_TEXT, "text/csv")},
               headers=h).json()
    assert len(r["created"]) + len(r["merged"]) == 2
    assert c.post("/v1/import/contacts",
                  files={"file": ("empty.csv", "Name,Email\n", "text/csv")},
                  headers=h).status_code == 422


# ---- bot surfaces ----
def test_bot_export_sends_a_document_not_chat_text(monkeypatch):
    docs, sent = [], []

    def fake_http(method, url, payload=None, headers=None):
        assert url.endswith("/export")
        return {"entities": [{"canonical_name": "Arjun"}], "facts": [{"id": 1}],
                "notes": [{"id": 1}]}

    monkeypatch.setattr(tb, "_http", fake_http)
    monkeypatch.setattr(tb.Bot, "send_document",
                        lambda self, chat, fn, data, mime="application/json",
                        caption="": docs.append((chat, fn, data, caption)))
    monkeypatch.setattr(tb.Bot, "send", lambda self, c, t: sent.append(t))

    out = tb.Bot(Config()).handle(555, "/export", user_id=1)
    assert out is None                     # the document IS the reply, not chat text
    chat, filename, data, caption = docs[0]
    assert chat == 555 and filename.startswith("relation_os-export-")
    assert filename.endswith(".json")
    assert json.loads(data)["entities"][0]["canonical_name"] == "Arjun"
    assert "1 entities" in caption


def test_bot_imports_a_sent_contact_file(monkeypatch):
    posted = {}

    def fake_multipart(url, fields, files, headers=None):
        posted["url"], posted["files"] = url, files
        return {"created": [{"entity_id": 2, "name": "Meera Nair"}],
                "merged": [{"entity_id": 1, "name": "Arjun Rao"}],
                "needs_review": []}

    monkeypatch.setattr(tb, "_http_multipart", fake_multipart)
    monkeypatch.setattr(tb.Bot, "_tg_file", lambda self, fid: CSV_TEXT.encode())
    out = tb.Bot(Config()).route(555, {
        "from": {"id": 1},
        "document": {"file_id": "f1", "file_name": "contacts.csv"}})
    assert posted["url"].endswith("/import/contacts")
    assert posted["files"]["file"][0] == "contacts.csv"
    assert "1 new" in out and "1 merged" in out


def test_bot_import_failure_explains_itself_in_english(monkeypatch):
    """An unrecognized CSV is the likeliest failure — it must say what to send,
    not 'error: 422 {"detail":...}'."""
    import urllib.error

    def boom(url, fields, files, headers=None):
        raise urllib.error.HTTPError(
            url, 422, "Unprocessable Entity", {},
            io.BytesIO(b'{"detail":"no contacts found in file"}'))

    monkeypatch.setattr(tb, "_http_multipart", boom)
    monkeypatch.setattr(tb.Bot, "_tg_file", lambda self, fid: b"Nope,Nada\n1,2\n")
    out = tb.Bot(Config()).route(555, {
        "from": {"id": 1},
        "document": {"file_id": "f1", "file_name": "weird.csv"}})
    assert "couldn't find any contacts" in out      # plain English
    assert "Full Name" in out                       # and how to fix it
    assert "422" not in out and "detail" not in out


def test_bot_ignores_a_non_contact_document(monkeypatch):
    # Guessing at an arbitrary attachment would write junk into an append-only graph.
    monkeypatch.setattr(tb, "_http_multipart",
                        lambda *a, **k: pytest.fail("must not import a .pdf"))
    out = tb.Bot(Config()).route(555, {
        "from": {"id": 1},
        "document": {"file_id": "f1", "file_name": "holiday.pdf"}})
    assert ".csv or .vcf" in out


def test_import_review_line_names_the_entity_not_a_raw_id(monkeypatch):
    """Invariant 3: a review line must be answerable without opening the DB."""
    posted = {}

    def fake_multipart(url, fields, files, headers=None):
        posted["url"] = url
        return {"created": [{"entity_id": 3, "name": "Arjun"}], "merged": [],
                "needs_review": [{
                    "dup_id": 3, "target_id": 1, "name": "Arjun", "p": 0.7,
                    "target": {"id": 1, "name": "Arjoon", "kind": "person",
                               "hint": "into fountain pens"},
                    "dup": {"id": 3, "name": "Arjun", "kind": "person",
                            "hint": None}}]}

    monkeypatch.setattr(tb, "_http_multipart", fake_multipart)
    monkeypatch.setattr(tb.Bot, "_tg_file", lambda self, fid: CSV_TEXT.encode())
    out = tb.Bot(Config()).route(555, {
        "from": {"id": 1},
        "document": {"file_id": "f1", "file_name": "contacts.vcf"}})
    assert "Arjoon (into fountain pens)" in out      # named, not "person #1"
    assert "/merge 3 1" in out


# ---- graph import (the destructive restore) ----
def _seeded_engine(user="cli", con=None):
    e = make_engine(user, con=con)
    e.ingest("person: Arjun; wrk: works at Infosys; edge: user knows Arjun")
    e.ingest("person: Meera; fam: daughter Riya starts school; "
             "edge: Meera parent Riya")
    RuleCorrector(e).apply("person: Arjun; wrk: works at Voicestack, not Infosys")
    return e


def test_graph_import_replaces_and_round_trips_history():
    src = _seeded_engine()
    dump = src.export()

    dst = make_engine("other")                     # a different tenant, new id space
    dst.ingest("person: Ghost; int: to be deleted")
    r = dst.import_graph(dst.prepare_import(dump))

    assert r["removed"]["entity"] == 2             # SELF + Ghost, both gone
    assert [p["canonical_name"] for p in dst.export()["entities"]] == \
        [p["canonical_name"] for p in dump["entities"]]
    assert not dst.con.execute(
        "SELECT 1 FROM entity WHERE tenant_id=? AND canonical_name='Ghost'",
        (dst.tenant_id,)).fetchone()
    # Notes are provenance, not scenery: the replaced graph's notes go with it,
    # and the dump's arrive whole. Leaving the old ones would strand them.
    assert [n["raw_transcript"] for n in dst.export()["notes"]] == \
        [n["raw_transcript"] for n in dump["notes"]]
    # History survives the round trip: the superseded fact and its correction chain.
    facts = dst.export()["facts"]
    assert [f["status"] for f in facts] == [f["status"] for f in dump["facts"]]
    assert any(f["status"] == "stale" for f in facts)
    assert any(f["supersedes_fact_id"] for f in facts)


def test_graph_import_remaps_ids_and_leaves_other_tenants_alone():
    con = db.connect(":memory:")
    src = _seeded_engine("a", con=con)
    bystander = make_engine("b", con=con)
    bystander.ingest("person: Untouched; int: chess")
    before = bystander.export()

    dump = src.export()
    src.import_graph(src.prepare_import(dump))     # restore over itself

    # Ids are remapped, never reused: person ids are global across tenants.
    restored = src.export()
    assert [p["id"] for p in restored["entities"]] != [p["id"] for p in dump["entities"]]
    assert [p["canonical_name"] for p in restored["entities"]] == \
        [p["canonical_name"] for p in dump["entities"]]
    # ...and every reference followed its person, so the graph still reads right.
    assert [(e["relation"]) for e in restored["edges"]] == \
        [(e["relation"]) for e in dump["edges"]]
    assert bystander.export()["entities"] == before["entities"]      # isolation holds


def test_restored_graph_is_queryable_and_traversable():
    """Vectors and the FTS index are derived state, not exported — a restore that
    skipped them would leave a graph that looks right and answers nothing."""
    src = _seeded_engine()
    dst = make_engine("other")
    dst.import_graph(dst.prepare_import(src.export()))

    assert any("Voicestack" in f["text"] for f in dst.ask("where does arjun work"))
    assert dst.con.execute(
        "SELECT COUNT(*) FROM fact_vec WHERE tenant_id=?",
        (dst.tenant_id,)).fetchone()[0] == len(src.export()["facts"])
    # SELF came back as the reserved node, so chains from the user still walk.
    arjun = dst._exact_candidates("Arjun")[0]
    assert dst.paths(dst.self_id, arjun)


def test_restored_fts_does_not_match_a_deleted_facts_text():
    """The FTS index is external-content with an insert trigger only: a stale
    entry plus a reused rowid would make an old fact's text match a new one."""
    src = make_engine("src")
    src.ingest("person: Arjun; int: kitesurfing")
    dst = make_engine("dst")
    dst.ingest("person: Bala; int: philately")     # the text that must not survive
    dst.import_graph(dst.prepare_import(src.export()))

    # The wiped fact's text is out of the index, not merely orphaned in it.
    assert dst.con.execute(
        "SELECT COUNT(*) FROM fact_fts WHERE fact_fts MATCH 'philately'"
    ).fetchone()[0] == 0
    assert dst.con.execute(
        "SELECT COUNT(*) FROM fact_fts WHERE fact_fts MATCH 'kitesurfing'"
    ).fetchone()[0] == 1
    assert any("kitesurfing" in f["text"] for f in dst.ask("kitesurfing"))


def test_graph_import_rejects_junk_without_touching_the_graph():
    e = _seeded_engine()
    before = e.export()
    for junk in ({"hello": "world"}, {"entities": [], "notes": []}, []):
        with pytest.raises(ValueError, match="not a relation_os export"):
            e.prepare_import(junk)
    assert e.export()["entities"] == before["entities"]


def test_graph_import_is_atomic_on_a_dangling_reference():
    """Half a graph is worse than none: a dump whose fact names a person it does
    not carry rolls the tenant back to exactly what it had."""
    e = _seeded_engine()
    before = e.export()
    dump = e.export()
    dump["facts"][0]["entity_id"] = 9999
    with pytest.raises(ValueError, match="unknown entity id"):
        e.import_graph(e.prepare_import(dump))
    assert e.export()["entities"] == before["entities"]
    assert e.export()["facts"] == before["facts"]


def test_graph_import_seeds_self_when_the_dump_has_none():
    """Invariant 10: one reserved SELF per tenant. A dump without one must not
    leave a tenant that can never answer 'how do I know X'."""
    src = _seeded_engine()
    dump = src.export()
    dump["entities"] = [p for p in dump["entities"] if p["kind"] != "self"]
    dump["facts"] = [f for f in dump["facts"] if f["entity_id"] != src.self_id]
    dump["edges"] = [e for e in dump["edges"]
                     if src.self_id not in (e["entity_a"], e["entity_b"])]
    dump["fact_participants"] = [
        fp for fp in dump["fact_participants"] if fp["entity_id"] != src.self_id]

    dst = make_engine("other")
    dst.import_graph(dst.prepare_import(dump))
    assert dst.con.execute(
        "SELECT COUNT(*) FROM entity WHERE tenant_id=? AND kind='self'",
        (dst.tenant_id,)).fetchone()[0] == 1
    assert dst.self_id == db.tenant_self_id(dst.con, dst.tenant_id)


def test_graph_import_endpoint_replaces_the_callers_graph(tmp_path):
    c = TestClient(create_app(Config(db_path=str(tmp_path / "t.db"))))
    h, other = tenant_headers(), tenant_headers(777)
    c.post("/v1/notes", json={"text": "person: Arjun; int: fountain pens"}, headers=h)
    dump = c.get("/v1/export", headers=h).json()

    c.post("/v1/notes", json={"text": "person: Ghost; int: haunting"}, headers=other)
    r = c.post("/v1/import/graph",
               files={"file": ("dump.json", json.dumps(dump), "application/json")},
               headers=other)
    assert r.status_code == 200
    people = [p["canonical_name"] for p in c.get("/v1/export", headers=other).json()["entities"]]
    assert "Arjun" in people and "Ghost" not in people

    # A .json that isn't an export says so, and changes nothing.
    bad = c.post("/v1/import/graph",
                 files={"file": ("x.json", '{"nope": 1}', "application/json")},
                 headers=other)
    assert bad.status_code == 422 and "not a relation_os export" in bad.json()["detail"]
    assert "Arjun" in [p["canonical_name"]
                       for p in c.get("/v1/export", headers=other).json()["entities"]]
    assert c.post("/v1/import/graph",
                  files={"file": ("x.json", "not json at all", "application/json")},
                  headers=other).status_code == 422


# ---- bot surfaces: the destructive one always asks first ----
def test_bot_never_restores_a_sent_export_without_confirmation(monkeypatch):
    monkeypatch.setattr(tb, "_http_multipart",
                        lambda *a, **k: pytest.fail("must not wipe before a tap"))
    monkeypatch.setattr(tb.Bot, "_tg_file",
                        lambda self, fid: pytest.fail("must not even fetch it yet"))
    bot = tb.Bot(Config())
    out = bot.route(555, {"from": {"id": 1},
                          "document": {"file_id": "f1", "file_name": "dump.json"}})
    assert isinstance(out, tb.Reply)
    assert "REPLACES" in out.text and "no undo" in out.text
    assert out.buttons and out.buttons[0][0]["callback_data"] == "gi"
    assert bot._pending_restore[1][0] == "f1"


def test_bot_restores_only_after_the_tap_and_reports_what_it_replaced(monkeypatch):
    posted = {}

    def fake_multipart(url, fields, files, headers=None):
        posted["url"], posted["files"], posted["headers"] = url, files, headers
        return {"restored": {"entities": 3, "facts": 9, "edges": 2, "notes": 4},
                "removed": {"entity": 5, "fact": 12, "note": 6},
                "source_tenant": 1, "exported_at": 0}

    monkeypatch.setattr(tb, "_http", lambda *a, **k: {})     # answerCallbackQuery
    monkeypatch.setattr(tb, "_http_multipart", fake_multipart)
    monkeypatch.setattr(tb.Bot, "_tg_file", lambda self, fid: b'{"entities": []}')
    bot = tb.Bot(Config())
    bot.route(555, {"from": {"id": 1},
                    "document": {"file_id": "f1", "file_name": "dump.json"}})

    out = bot.handle_callback({"id": "cq1", "data": "gi", "from": {"id": 1}})
    assert posted["url"].endswith("/import/graph")
    assert posted["headers"]["X-User-Id"] == "telegram:1"  # the tapper's own graph
    assert "3 entities" in out and "9 facts" in out
    assert "5 entities" in out and "12 facts" in out   # what it replaced
    # The chip is consumed: a second tap must not wipe the graph they just restored.
    assert "isn't open any more" in bot.handle_callback(
        {"id": "cq2", "data": "gi", "from": {"id": 1}})


def test_bot_cancel_leaves_the_graph_alone(monkeypatch):
    monkeypatch.setattr(tb, "_http", lambda *a, **k: {})
    monkeypatch.setattr(tb, "_http_multipart",
                        lambda *a, **k: pytest.fail("cancel must not import"))
    bot = tb.Bot(Config())
    bot.route(555, {"from": {"id": 1},
                    "document": {"file_id": "f1", "file_name": "dump.json"}})
    out = bot.handle_callback({"id": "cq1", "data": "gx", "from": {"id": 1}})
    assert "cancelled" in out and 1 not in bot._pending_restore


def test_bot_import_command_distinguishes_the_two_imports():
    out = tb.Bot(Config()).handle(555, "/import", user_id=1)
    assert "Contact import" in out and "nothing is removed" in out
    assert "REPLACES" in out


# ---- clear (the other destructive surface) ----
def test_clear_erases_the_graph_but_keeps_the_tenant_usable():
    e = _seeded_engine()
    before = e.export()
    r = e.clear()

    assert r["removed"] == {"entity": len(before["entities"]),
                            "fact": len(before["facts"]),
                            "note": len(before["notes"]),
                            "files": 0}        # no media store: rows only
    dump = e.export()
    assert dump["facts"] == [] and dump["notes"] == [] and dump["edges"] == []
    # SELF is re-seeded, not left deleted: the user keeps talking to the same bot.
    assert [p["kind"] for p in dump["entities"]] == ["self"]
    assert e.self_id == db.tenant_self_id(e.con, e.tenant_id)
    assert e.ask("arjun") == []
    # ...and the tenant still works afterwards.
    e.ingest("person: Nikhil; int: cycling")
    assert any(f["text"] == "cycling" for f in e.ask("cycling"))


def test_clear_keeps_the_timezone_and_other_tenants():
    con = db.connect(":memory:")
    e = _seeded_engine("a", con=con)
    db.set_tenant_tz(con, e.tenant_id, "Asia/Kolkata")
    bystander = _seeded_engine("b", con=con)
    before = bystander.export()

    e.clear()
    assert db.tenant_tz(con, e.tenant_id) == "Asia/Kolkata"   # a setting, not data
    assert bystander.export()["facts"] == before["facts"]     # isolation holds
    assert bystander.con.execute(
        "SELECT COUNT(*) FROM fact_fts WHERE fact_fts MATCH 'Voicestack'"
    ).fetchone()[0] == 1          # the FTS rebuild kept the other tenant indexed


def test_clear_endpoint_requires_the_confirm_token(tmp_path):
    c = TestClient(create_app(Config(db_path=str(tmp_path / "t.db"))))
    h = tenant_headers()
    c.post("/v1/notes", json={"text": "person: Arjun; int: fountain pens"}, headers=h)

    # An unconfirmed (or empty) call must never be enough to wipe a graph.
    assert c.post("/v1/clear", json={"confirm": "yes"}, headers=h).status_code == 422
    assert c.post("/v1/clear", json={}, headers=h).status_code == 422
    assert len(c.get("/v1/export", headers=h).json()["facts"]) == 1

    r = c.post("/v1/clear", json={"confirm": srv.CLEAR_CONFIRM}, headers=h)
    assert r.status_code == 200 and r.json()["removed"]["fact"] == 1
    assert c.get("/v1/export", headers=h).json()["facts"] == []


def test_clear_endpoint_wipes_only_the_caller(tmp_path):
    c = TestClient(create_app(Config(db_path=str(tmp_path / "t.db"))))
    mine, theirs = tenant_headers(), tenant_headers(777)
    c.post("/v1/notes", json={"text": "person: Arjun; int: fountain pens"}, headers=mine)
    c.post("/v1/notes", json={"text": "person: Bala; int: philately"}, headers=theirs)

    c.post("/v1/clear", json={"confirm": srv.CLEAR_CONFIRM}, headers=mine)
    assert c.get("/v1/export", headers=mine).json()["facts"] == []
    assert len(c.get("/v1/export", headers=theirs).json()["facts"]) == 1


def test_clear_confirm_token_matches_the_server():
    """The bot reaches the engine over HTTP and spells the token out rather than
    importing the server (FastAPI has no business in the bot process) — so pin the
    two halves of the contract together."""
    assert tb.CLEAR_CONFIRM == srv.CLEAR_CONFIRM


def test_bot_clear_asks_before_it_wipes(monkeypatch):
    monkeypatch.setattr(tb, "_http", lambda *a, **k: pytest.fail("must not wipe"))
    bot = tb.Bot(Config())
    out = bot.handle(555, "/clear", user_id=1)
    assert isinstance(out, tb.Reply)
    assert "cannot be undone" in out.text and "/export first" in out.text
    assert out.buttons[0][0]["callback_data"] == "ci"
    assert 1 in bot._pending_clear


def test_bot_clear_runs_on_the_tap_and_is_consumed(monkeypatch):
    posted = {}

    def fake_http(method, url, payload=None, headers=None):
        if url.endswith("/clear"):
            posted["payload"], posted["headers"] = payload, headers
            return {"removed": {"entity": 4, "fact": 11, "note": 6}}
        return {}                                   # answerCallbackQuery

    monkeypatch.setattr(tb, "_http", fake_http)
    bot = tb.Bot(Config())
    bot.handle(555, "/clear", user_id=1)
    out = bot.handle_callback({"id": "cq1", "data": "ci", "from": {"id": 1}})

    assert posted["payload"] == {"confirm": tb.CLEAR_CONFIRM, "scope": "graph"}
    assert posted["headers"]["X-User-Id"] == "telegram:1"  # the tapper's own graph
    assert "4 entities" in out and "11 facts" in out
    assert "isn't open any more" in bot.handle_callback(
        {"id": "cq2", "data": "ci", "from": {"id": 1}})


def test_bot_clear_cancel_changes_nothing(monkeypatch):
    def fake_http(method, url, payload=None, headers=None):
        if url.endswith("/clear"):
            pytest.fail("cancel must not wipe")
        return {}

    monkeypatch.setattr(tb, "_http", fake_http)
    bot = tb.Bot(Config())
    bot.handle(555, "/clear", user_id=1)
    out = bot.handle_callback({"id": "cq1", "data": "cx", "from": {"id": 1}})
    assert "still here" in out and 1 not in bot._pending_clear


def test_engine_import_review_carries_describe_entity():
    e = make_engine()
    e.ingest("person: Arjoon; int: fountain pens")
    r = e.import_contacts([{"name": "Arjun", "contacts": []}], source="x.csv")
    review = r["needs_review"][0]
    assert review["target"]["name"] == "Arjoon"      # describe_entity, not a bare id
    assert "hint" in review["target"] and "dup" in review


def test_an_old_dump_still_imports_without_its_phonetic_key():
    """alias.phonetic_key is dropped, but dumps taken before that still carry it.
    A restore must ignore the stale field, not choke on it — and the token index
    is rebuilt from the alias either way, so blocking survives the round trip."""
    dst = make_engine("other")
    old = {"entities": [{"id": 5, "canonical_name": "Ma Clg Keerthana",
                       "kind": "person", "importance": 1.0, "created_at": 1.0}],
           "aliases": [{"entity_id": 5, "name": "Ma Clg Keerthana",
                        "phonetic_key": "M"}],          # the dead field
           "notes": [], "facts": [], "edges": [], "contacts": [], "gifts": []}
    dst.import_graph(dst.prepare_import(old))

    assert [a["name"] for a in dst.export()["aliases"]] == ["Ma Clg Keerthana"]
    assert "phonetic_key" not in dst.export()["aliases"][0]   # never re-emitted
    r = er.resolve(dst.con, "Keerthana", "Keerthana", "person", dst.tenant_id)
    assert r.entity_id is not None                            # the name is findable
