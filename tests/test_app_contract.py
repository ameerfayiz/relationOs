"""The phone app's contract with /v1, pinned from the server's side.

The Flutter client (`apps/phone`) parses real server answers in its own tests:
`apps/phone/test/fixtures/*.json`, one per route the app reads. Those files are
written FROM the live server by this module (`python -m tests.test_app_contract`
rewrites them), signed in the way the app signs in — an app session's Bearer
token, never the bot's credential — and this test fails when an answer's SHAPE
(its keys, the types of their values, recursively) drifts from the committed
fixture. A server change that renames or drops a field the app reads therefore
fails HERE, in the server's own suite, not on a user's phone; a deliberate
change regenerates the fixtures and the Dart tests then say what the app must
follow. Values are not compared: ids, dates and distances move every day.
"""
from __future__ import annotations

import datetime as dt
import json
import pathlib
import sys

from fastapi.testclient import TestClient

from relation_os import config as cfg_mod
from relation_os import db
from relation_os.config import BriefingConfig, Config, ServerConfig
from relation_os.server import create_app
from tests.conftest import JPEG

FIXTURES = (pathlib.Path(__file__).resolve().parent.parent
            / "apps" / "phone" / "test" / "fixtures")
APP_USER = db.Identity("google", "contract-user")


class _Phrasing:
    """The model, as far as the app can tell: prose for a question. Its words
    are not the contract; the answer's shape is."""

    def complete(self, prompt, max_tokens=1000, temperature=0.2, json_mode=False):
        if "Question:" in prompt:
            return "Arjun Rao's daughter got into med school, and his knee surgery is in 2d."
        return "Hi! Good to hear from you."


def _scenario(tmp: pathlib.Path) -> dict[str, object]:
    """One app user's day, through the routes the app calls, in the order a
    person would: notes (one parks on a namesake and is answered), a timed
    reminder due now, a plan in two days, a routine, a rhythm someone is past,
    a question, the screens' reads, the one-tap writes, the sign-in reads."""
    build_llm = cfg_mod.build_llm
    cfg_mod.build_llm = lambda cfg: _Phrasing()
    try:
        c = TestClient(create_app(Config(
            db_path=str(tmp / "contract.db"), media_dir=str(tmp / "media"),
            server=ServerConfig(),
            briefing=BriefingConfig(hour=0, quiet_start=0, quiet_end=0))),
            raise_server_exceptions=True)
    finally:
        cfg_mod.build_llm = build_llm
    c.app.state.make_engine(str(APP_USER))          # what sign-in provisions
    tokens = c.app.state.sessions.create(APP_USER, "Pixel 8")
    h = {"Authorization": f"Bearer {tokens.access_token}"}
    out: dict[str, object] = {"sign_in": {**tokens.public(), "providers": ["google"]}}
    key = iter(range(1, 10_000))

    def call(method, path, body=None, keyed=False, **params):
        headers = dict(h)
        if keyed:
            headers["Idempotency-Key"] = f"app:contract-{next(key)}"
        r = c.request(method, "/v1" + path, json=body, params=params or None,
                      headers=headers)
        assert r.status_code == 200, (path, r.status_code, r.text)
        return r.json()

    call("POST", "/tenant/tz", {"tz": "UTC"})
    now = dt.datetime.now(dt.timezone.utc)
    due = now - dt.timedelta(minutes=5)
    soon = (now + dt.timedelta(days=2)).date().isoformat()
    long_ago = (now - dt.timedelta(days=60)).date().isoformat()
    out["message_note"] = call("POST", "/message", {
        "text": "person: Arjun Rao; fam: daughter got into med school; "
                f"hea: knee surgery @{soon}; contact: phone +91 98450 00000; "
                "gift: Deep Work; loop: return his tripod; edge: me friend Arjun Rao"},
        keyed=True)
    call("POST", "/message", {"text": f"person: Meera; call: @{long_ago}"}, keyed=True)
    call("POST", "/message", {"text": f"person: me; loop: call the plumber "
                                      f"@{due.date().isoformat()} {due:%H:%M}"},
         keyed=True)
    call("POST", "/message", {"text": f"person: me; loop: pay rent @{soon} 09:00 !monthly"},
         keyed=True)
    call("POST", "/message", {"text": f"person: me; loop: take BP meds "
                                      f"@{now.date().isoformat()} 23:59 !daily"},
         keyed=True)
    call("POST", "/message", {"text": "person: Arjun; int: chess"}, keyed=True)
    parked = call("POST", "/message",
                  {"text": "person: another Arjun; wrk: works at Zoho"}, keyed=True)
    out["message_parked"] = parked
    out["references"] = call("GET", "/references")
    ref = parked["pending_references"][0]
    out["select_reference"] = call(
        "POST", f"/references/{ref['id']}/select",
        {"candidate_id": ref["candidates"][0]["id"]})
    out["message_done"] = call("POST", "/message", {
        "text": "person: Arjun Rao; done: returned his tripod"}, keyed=True)
    out["message_question"] = call("POST", "/message",
                                   {"text": "what do I know about Arjun Rao?"}, keyed=True)
    out["message_chitchat"] = call("POST", "/message", {"text": "hi"}, keyed=True)
    people = call("GET", "/entities", view="name", limit=50)
    arjun = next(e["id"] for e in people["entities"]
                 if e["canonical_name"] == "Arjun Rao")
    meera = next(e["id"] for e in people["entities"]
                 if e["canonical_name"] == "Meera")
    r = c.post("/v1/media", data={"entity_id": arjun, "caption": "at the gym"},
               files={"file": ("a.jpg", JPEG)}, headers=h)
    assert r.status_code == 200, r.text
    out["photo_added"] = r.json()
    out["photos"] = call("GET", "/media/Arjun Rao")
    out["message_photo"] = call("POST", "/message",
                                {"text": "show me a photo of Arjun Rao"}, keyed=True)
    call("PUT", f"/entities/{meera}/cadence", {"every_days": 30})
    out["due_briefings"] = call("GET", "/due-briefings")
    out["entities"] = call("GET", "/entities", view="name", limit=50)
    out["entities_overdue"] = call("GET", "/entities", view="overdue", limit=50)
    out["card"] = call("GET", "/facts", entity_id=arjun, limit=20)
    out["card_me"] = call("GET", "/facts", person="me", limit=20)
    out["graph"] = call("GET", "/graph", entity_id=arjun)
    call("POST", "/message", {"text": "person: Meera; org: Zoho; edge: Meera works_at Zoho; "
                                      "edge: me friend Meera"}, keyed=True)
    call("POST", "/message", {"text": f"person: Meera; fam: birthday @1990-{soon[5:]} "
                                      "!yearly"}, keyed=True)
    call("POST", "/circles/tag", {"members": ["Arjun Rao", "Meera"],
                                  "circle": "Book club"}, keyed=True)
    # A wife told before her name, the name, and the same thing said again.
    call("POST", "/message", {"text": "person: me; evt: went to Ooty with my wife; "
                                      "edge: me spouse my wife"}, keyed=True)
    out["message_named"] = call("POST", "/message", {
        "text": "person: Disha; edge: Disha spouse me"}, keyed=True)
    out["message_known"] = call("POST", "/message", {
        "text": "person: Disha; edge: me spouse Disha"}, keyed=True)
    out["graph_me"] = call("GET", "/graph", person="me", depth=6, limit=3000)
    zoho = next(e["id"] for e in call("GET", "/entities", q="zoho")["entities"])
    out["graph_far"] = call("GET", "/graph", entity_id=zoho)
    out["rename_taken"] = call("PUT", f"/entities/{meera}/name", {"name": "Disha"})
    out["rename"] = call("PUT", f"/entities/{zoho}/name", {"name": "Zoho Corp"}, keyed=True)
    out["card_org"] = call("GET", "/facts", entity_id=zoho, limit=20)
    out["circles"] = call("GET", "/entities", kind="group", limit=50)
    club = out["circles"]["entities"][0]["id"]
    out["circle_joined"] = call("POST", "/circles/tag", {
        "member_ids": [out["card_me"]["entity_id"]], "circle_id": club}, keyed=True)
    out["circle_members"] = call("GET", "/entities", circle=club, limit=50)
    out["card_in_circle"] = call("GET", "/facts", entity_id=meera, limit=20)
    left = call("GET", "/facts", person="me")["circles"][0]
    out["circle_left"] = call("POST", f"/forget-edge/{left['edge_id']}")
    out["todos"] = call("GET", "/facts", open=True, limit=50)
    out["agenda_month"] = call("GET", "/agenda", days=31)
    out["agenda"] = call("GET", "/agenda", days=7)
    out["routines"] = call("GET", "/routines")
    out["notes_search"] = call("GET", "/notes", q="tripod")
    out["touch"] = call("POST", f"/entities/{arjun}/touch", {"channel": "call"}, keyed=True)
    out["cadence"] = call("PUT", f"/entities/{arjun}/cadence", {"every_days": 14})
    out["quiet"] = call("POST", f"/entities/{meera}/snooze", {"days": 7})
    plumber = next(i for i in out["due_briefings"]["due"] if i["reason"] == "reminder")
    out["snooze"] = call("POST", f"/facts/{plumber['briefing'][0]['fact_id']}/snooze",
                         {"by": "1h"})
    loop = next(f for f in out["card"]["facts"] if f["is_loop"])
    out["resolve"] = call("POST", f"/loops/{loop['fact_id']}/resolve")
    call("POST", "/alias", {"name": "Meera", "alias": "Meeru"})
    out["message_correction"] = call(
        "POST", "/message", {"text": "Meeru is not Meera's name"}, keyed=True)
    later = (now + dt.timedelta(days=9)).date().isoformat()
    moved = call("POST", "/correct", {
        "text": f"person: Arjun Rao; hea: knee surgery @{later}"}, keyed=True)
    out["fact_history"] = call("GET", f"/facts/{moved['facts'][0]['id']}")
    # An import that cannot decide: one shared number under two unlike names,
    # and a second "Meera" with a number of her own.
    call("POST", "/message", {"text": "person: Mom; alias: Mummy; contact: phone +91 90000 11111; "
                                      "person: Meera; contact: phone +91 90000 22222"},
         keyed=True)
    r = c.post("/v1/import/contacts", headers=h, files={"file": (
        "people.csv", "Name,Phone\nAmma,+91 90000 11111\nMeera,+91 90000 33333\n")})
    out["import_contacts"] = r.json()
    out["same_person"] = call("GET", "/same-person")
    out["same_person_answer"] = call(
        "POST", f"/same-person/{out['same_person']['questions'][0]['id']}", {"same": True})
    out["recap"] = call("GET", "/recap")
    zoho = next(n["id"] for n in out["graph_me"]["nodes"] if n["name"] == "Zoho")
    out["photo_forgotten"] = call(
        "POST", f"/forget-media/{out['photo_added']['media_id']}")
    out["archive"] = call("PUT", f"/entities/{zoho}/archived", {"archived": True})
    out["entities_archived"] = call("GET", "/entities", view="archived")
    out["forget_entity"] = call("POST", f"/forget-entity/{zoho}", keyed=True)
    out["push_app"] = call("PUT", "/notifications/app", {"on": True})
    out["claim"] = call("POST", "/due-briefings/claim")
    out["ack"] = call("POST", "/notifications/ack",
                      {"ids": [i for d in out["claim"]["due"] for i in d["ledger_ids"]]})
    out["auth_sessions"] = call("GET", "/auth/sessions")
    out["auth_link"] = call("POST", "/auth/link")
    return out


def _shape(value):
    """What a client can rely on: dict keys (recursively), the kind of every
    value, a list by the union of its elements' shapes. None is 'nullable',
    compatible with any kind (a field that is sometimes null)."""
    if isinstance(value, dict):
        return {k: _shape(v) for k, v in sorted(value.items())}
    if isinstance(value, list):
        merged: object = None
        for v in value:
            merged = _merge(merged, _shape(v))
        return [merged]
    if value is None:
        return None
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "number"
    return type(value).__name__


def _merge(a, b):
    if a is None:
        return b
    if b is None:
        return a
    if isinstance(a, dict) and isinstance(b, dict):
        return {k: _merge(a.get(k), b.get(k)) for k in sorted({*a, *b})}
    if isinstance(a, list) and isinstance(b, list):
        return [_merge(a[0], b[0])]
    return a


def _compatible(want, got, path="$") -> list[str]:
    """Where `got` (the live answer) breaks what `want` (the committed
    fixture) promised: a missing key, a changed kind. Keys the server adds
    are fine; an empty list or a null on either side promises nothing."""
    if want is None or got is None:
        return []
    if isinstance(want, dict):
        if not isinstance(got, dict):
            return [f"{path}: was an object"]
        out = []
        for k, v in want.items():
            if k not in got:
                out.append(f"{path}.{k}: missing")
            else:
                out += _compatible(v, got[k], f"{path}.{k}")
        return out
    if isinstance(want, list):
        if not isinstance(got, list):
            return [f"{path}: was a list"]
        return _compatible(want[0], got[0], f"{path}[]")
    return [] if want == got else [f"{path}: was {want}, now {got}"]


def test_the_server_still_answers_what_the_phone_app_reads(tmp_path):
    live = _scenario(tmp_path)
    assert sorted(p.stem for p in FIXTURES.glob("*.json")) == sorted(live), (
        "fixtures and scenario disagree: run `python -m tests.test_app_contract`")
    broken = {}
    for name, answer in live.items():
        fixture = json.loads((FIXTURES / f"{name}.json").read_text())
        problems = _compatible(_shape(fixture), _shape(answer))
        if problems:
            broken[name] = problems
    assert not broken, (
        "the server's answers no longer match what apps/phone parses "
        "(regenerate with `python -m tests.test_app_contract` and update the "
        f"app): {json.dumps(broken, indent=1)}")


def test_the_scenario_reaches_every_state_the_app_renders(tmp_path):
    """A fixture that never shows a reminder, a parked question or an offered
    loop would pin nothing about them."""
    live = _scenario(tmp_path)
    reasons = {i["reason"] for i in live["due_briefings"]["due"]}
    assert {"reminder", "date", "overdue"} <= reasons
    assert live["message_parked"]["pending_references"]
    assert live["message_done"]["loop_offers"]
    assert live["message_question"]["intent"] == "question"
    assert live["message_chitchat"]["intent"] == "chitchat"
    assert [p["name"] for p in live["message_named"]["named"]] == ["Disha"]
    assert [p["name"] for p in live["message_known"]["known"]] == ["Disha"]
    assert live["rename"]["renamed"] and live["card_org"]["also"] == ["Zoho"]
    assert [c["name"] for c in live["rename_taken"]["candidates"]] == ["Disha"]
    assert (live["card_org"]["touchable"], live["card_org"]["rhythmic"]) == (False, False)
    assert (live["card"]["touchable"], live["card"]["rhythmic"]) == (True, True)
    assert live["card"]["contacts"] and live["card"]["gifts"]
    assert [p["caption"] for p in live["card"]["photos"]] == ["at the gym"]
    assert live["photos"]["media"] == live["card"]["photos"]
    assert live["message_photo"] == {"intent": "photo", "person": "Arjun Rao"}
    assert live["agenda"]["items"] and live["routines"]["routines"]
    assert live["notes_search"]["notes"]
    assert [n["name"] for n in live["message_correction"]["retired_names"]] == ["Meeru"]
    assert live["archive"]["archived"] and live["forget_entity"]["forgotten"]
    assert [e["archived"] for e in live["entities_archived"]["entities"]] == [True]
    assert live["graph_me"]["edges"] and live["graph_me"]["path"] is None
    assert len(live["graph_far"]["path"]) == 2      # you -> Meera -> Zoho
    assert live["graph_far"]["paths"] == [live["graph_far"]["path"]]
    assert live["graph_me"]["paths"] == [] and live["graph_me"]["more_paths"] is False
    assert live["todos"]["total"] == len(live["todos"]["facts"]) > 0
    assert any(i["recurrence"] == "yearly" for i in live["agenda_month"]["items"])
    assert {q["reason"] for q in live["same_person"]["questions"]} == {"identifier", "name"}
    assert live["claim"]["due"] and live["claim"]["next_in"] > 0
    assert live["recap"]["names"] and live["recap"]["new_people"]["people"] and live["recap"]["done"] >= 1
    assert {e["kind"] for e in live["circle_members"]["entities"]} == {"person", "self"}
    assert [x["name"] for x in live["card_in_circle"]["circles"]] == ["Book club"]
    assert live["circles"]["entities"] and len(live["fact_history"]["sources"]) == 2


def test_the_phone_confirms_a_wipe_in_the_servers_own_words():
    from relation_os.server import CLEAR_CONFIRM
    api = FIXTURES.parent.parent / "lib" / "core" / "api" / "relation_api.dart"
    assert f"clearConfirm = '{CLEAR_CONFIRM}'" in api.read_text()


def test_the_phone_knows_the_servers_words_for_a_route_it_does_not_have(tmp_path):
    """A phone newer than its server says "update your server"; no route of ours
    may answer with those same words about something else."""
    client = TestClient(create_app(Config(db_path=str(tmp_path / "r.db"), server=ServerConfig())))
    source = (FIXTURES.parent.parent / "lib" / "core" / "api" / "api_client.dart").read_text()
    words = set(source.split("noRoute = {")[1].split("}")[0].split("'")[1::2])
    assert words == {client.get("/v1/no-such-route").json()["detail"],
                     client.delete("/v1/recap").json()["detail"]}
    ours = (pathlib.Path(cfg_mod.__file__).parent / "server.py").read_text()
    assert not any(f'"{w}"' in ours for w in words)


def _placeholders(value):
    """A committed fixture carries no token-shaped string: a secret scanner
    cannot tell a dead test token from a live one, and nobody should have to."""
    if isinstance(value, dict):
        return {k: ("<" + k + ">" if k in _SECRETS else _placeholders(v))
                for k, v in value.items()}
    if isinstance(value, list):
        return [_placeholders(v) for v in value]
    return value


_SECRETS = {"access_token", "refresh_token", "code"}


def main() -> None:
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        live = _scenario(pathlib.Path(tmp))
    FIXTURES.mkdir(parents=True, exist_ok=True)
    for old in FIXTURES.glob("*.json"):
        old.unlink()
    for name, answer in live.items():
        answer = _placeholders(answer)
        (FIXTURES / f"{name}.json").write_text(
            json.dumps(answer, indent=2, ensure_ascii=False, sort_keys=True) + "\n")
    print(f"wrote {len(live)} fixtures to {FIXTURES}", file=sys.stderr)


if __name__ == "__main__":
    main()
