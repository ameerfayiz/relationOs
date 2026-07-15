from fastapi.testclient import TestClient

from relation_os.config import Config, ServerConfig
from relation_os.server import create_app
from relation_os.telegram_bot import Bot
from tests.conftest import tenant_headers


def client(tmp_path, internal_token: str = ""):
    cfg = Config(db_path=str(tmp_path / "t.db"),
                 server=ServerConfig(internal_token=internal_token))
    return TestClient(create_app(cfg)), tenant_headers(internal_token=internal_token)


def test_note_ask_brief_flow(tmp_path):
    c, h = client(tmp_path)
    r = c.post("/notes", json={"text":
        "person: Arjun; int: fountain pens; loop: ask about surgery @2026-08-15"},
               headers=h)
    assert r.status_code == 200 and len(r.json()["facts"]) == 2
    note_facts = {f["text"]: f for f in r.json()["facts"]}
    assert note_facts["ask about surgery"]["event_date"] == "2026-08-15"
    assert note_facts["ask about surgery"]["event_time"] is None

    r = c.get("/ask", params={"q": "pens"}, headers=h)
    pens = next(x for x in r.json()["results"] if "pens" in x["text"])
    assert "event_date" in pens and "event_time" in pens

    r = c.get("/brief/Arjun", headers=h)
    b = r.json()["briefing"]
    assert b[0]["is_loop"] is True and len(b) <= 3
    assert b[0]["event_date"] == "2026-08-15"

    listed = c.get("/facts", headers=h).json()["facts"]
    surgery = next(f for f in listed if "surgery" in f["text"])
    assert surgery["event_date"] == "2026-08-15"
    pens_fact = next(f for f in listed if "pens" in f["text"])
    assert pens_fact["event_date"] is None

    fid = b[0]["fact_id"]
    assert c.post(f"/loops/{fid}/resolve", headers=h).status_code == 200
    assert all(x["fact_id"] != fid
               for x in c.get("/brief/Arjun", headers=h).json()["briefing"])


def test_confirm_flow_and_people(tmp_path):
    c, h = client(tmp_path)
    c.post("/notes", json={"text": "person: Arjun; int: fountain pens"}, headers=h)
    r = c.post("/notes", json={"text": "person: Arjoon; hea: knee surgery"}, headers=h)
    pend = r.json()["pending_confirms"]
    assert pend and pend[0]["person_id"] == 1
    dup = [p for p in c.get("/people", headers=h).json()["people"]
           if p["canonical_name"] == "Arjoon"][0]["id"]
    c.post("/confirm", json={"dup_id": dup, "target_id": 1}, headers=h)
    people = c.get("/people", headers=h).json()["people"]
    assert len(people) == 1 and people[0]["facts"] == 2


def test_graph_endpoint(tmp_path):
    c, h = client(tmp_path)
    empty = c.get("/graph", headers=h).json()
    assert any(n["kind"] == "self" for n in empty["nodes"])
    assert empty["edges"] == []

    c.post("/notes", json={
        "text": "person: Rashid; fam: my flatmate; edge: Rashid flatmate user"},
           headers=h)
    g = c.get("/graph", headers=h).json()
    names = {n["name"] for n in g["nodes"]}
    assert {"me", "Rashid"} <= names
    edge = next(e for e in g["edges"]
                if e["relation"] == "flatmate" and e["a_name"] == "Rashid"
                and e["b_name"] == "me")
    assert "edge_id" in edge

    r = c.post(f"/forget-edge/{edge['edge_id']}", headers=h)
    assert r.status_code == 200
    assert r.json()["text"] == "Rashid -flatmate-> me"
    assert c.get("/graph", headers=h).json()["edges"] == []
    assert c.post(f"/forget-edge/{edge['edge_id']}", headers=h).status_code == 404
    assert c.post("/forget-edge/9999", headers=h).status_code == 404


def test_brief_unknown_404(tmp_path):
    c, h = client(tmp_path)
    assert c.get("/brief/Nobody", headers=h).status_code == 404


def test_missing_tenant_header_rejected(tmp_path):
    c, _ = client(tmp_path)
    assert c.post("/notes", json={"text": "person: X; int: y"}).status_code == 401


def test_internal_token_required_when_configured(tmp_path):
    c, _ = client(tmp_path, internal_token="secret")
    # header without token
    r = c.post("/notes", json={"text": "person: X; int: y"},
               headers={"X-User-Id": "cli"})
    assert r.status_code == 401
    r = c.post("/notes", json={"text": "person: X; int: y"},
               headers=tenant_headers(internal_token="secret"))
    assert r.status_code == 200


def test_tenants_are_isolated(tmp_path):
    c, _ = client(tmp_path)
    ha, hb = tenant_headers(111), tenant_headers(222)
    c.post("/notes", json={"text": "person: Arjun; int: fountain pens"}, headers=ha)
    c.post("/notes", json={"text": "person: Meera; int: classical dance"}, headers=hb)

    people_a = c.get("/people", headers=ha).json()["people"]
    people_b = c.get("/people", headers=hb).json()["people"]
    assert [p["canonical_name"] for p in people_a] == ["Arjun"]
    assert [p["canonical_name"] for p in people_b] == ["Meera"]

    assert c.get("/brief/Arjun", headers=hb).status_code == 404
    ask_b = c.get("/ask", params={"q": "fountain pens"}, headers=hb).json()["results"]
    assert not any(x["person"] == "Arjun" or "pens" in x["text"] for x in ask_b)
    ask_a = c.get("/ask", params={"q": "pens"}, headers=ha).json()["results"]
    assert any("pens" in x["text"] for x in ask_a)

    # Cross-tenant merge / forget must fail closed
    pid_a = people_a[0]["id"]
    people_b_again = c.get("/people", headers=hb).json()["people"]
    pid_b = people_b_again[0]["id"]
    assert c.post("/confirm",
                  json={"dup_id": pid_b, "target_id": pid_a},
                  headers=ha).status_code == 404


def test_bot_routes_commands(tmp_path, monkeypatch):
    """Bot handler against a live TestClient — no Telegram network."""
    c, _ = client(tmp_path)
    cfg = Config()
    bot = Bot(cfg)

    import relation_os.telegram_bot as tb

    def fake_http(method, url, payload=None, headers=None):
        path = url.replace(cfg.telegram.server_url.rstrip("/"), "")
        hdrs = headers or {}
        if method == "GET":
            r = c.get(path, headers=hdrs)
        else:
            r = c.post(path, json=payload, headers=hdrs)
        if r.status_code >= 400:
            import urllib.error, io
            raise urllib.error.HTTPError(url, r.status_code, "", {}, io.BytesIO(r.content))
        return r.json()

    monkeypatch.setattr(tb, "_http", fake_http)
    uid = 42
    # plain text is classified server-side (provider=rule here) and routed to a note
    assert "saved 1 fact" in bot.handle(1, "person: Arjun; int: fountain pens", uid).text
    assert "fountain pens" in bot.handle(1, "/ask pens", uid)
    assert "fountain pens" in bot.handle(1, "/brief Arjun", uid)
    assert "1 - Arjun — 1 facts" in bot.handle(1, "/entities", uid)
    # Dated follow-up: gray-zone ER may fork a duplicate Arjun, so exercise the
    # date suffix on note /facts /ask paths rather than assuming a single node.
    note = bot.handle(
        1, "person: Arjun; evt: met for coffee @2026-07-06 16:00", uid)
    assert "met for coffee @2026-07-06 16:00" in note.text
    facts = bot.handle(1, "/facts", uid)
    assert "#1 [Arjun] fountain pens" in facts
    assert "met for coffee @2026-07-06 16:00" in facts
    assert "met for coffee @2026-07-06 16:00" in bot.handle(1, "/ask coffee", uid)
    graph = bot.handle(1, "/graph", uid)
    assert "P1 Arjun" in graph
    bot.handle(1, "person: Rashid; edge: Rashid flatmate user", uid)
    graph = bot.handle(1, "/graph", uid)
    assert "Rashid -flatmate-> me" in graph
    eid = next(int(line.split()[0][1:]) for line in graph.splitlines()
               if "flatmate" in line)
    assert "unlinked" in bot.handle(1, f"/delete-edge {eid}", uid)
    assert "flatmate" not in bot.handle(1, "/graph", uid)
    assert "error: 404" in bot.handle(1, "/brief Nobody", uid)


def test_bot_allows_everyone_when_allow_list_empty(monkeypatch):
    import relation_os.telegram_bot as tb
    from relation_os.config import Config

    cfg = Config()
    bot = tb.Bot(cfg)
    sent = []

    class StopBot(Exception):
        pass

    def fake_http(method, url, payload=None, headers=None):
        if "getUpdates?" in url:
            return {"result": [{
                "update_id": 1,
                "message": {
                    "from": {"id": 999},
                    "chat": {"id": 777},
                    "text": "hello",
                },
            }]}
        raise AssertionError(url)

    monkeypatch.setattr(tb, "_http", fake_http)
    monkeypatch.setattr(tb.Bot, "route", lambda self, chat_id, msg: "ok")
    monkeypatch.setattr(
        tb.Bot,
        "send",
        lambda self, chat_id, text: (sent.append({"chat_id": chat_id, "text": text}),
                                     (_ for _ in ()).throw(StopBot())),
    )

    try:
        bot.run()
    except StopBot:
        pass

    assert sent == [{"chat_id": 777, "text": "ok"}]


def test_bot_skips_updates_without_a_message(monkeypatch):
    """getUpdates streams non-message updates (my_chat_member fires on /start).
    They must be skipped and acknowledged, not crash the poll loop."""
    import relation_os.telegram_bot as tb
    from relation_os.config import Config

    bot = tb.Bot(Config())          # empty allow-list -> allow_all, no uid filter
    sent = []

    class StopBot(Exception):
        pass

    def fake_http(method, url, payload=None, headers=None):
        if "getUpdates?" in url:
            return {"result": [
                {"update_id": 1, "my_chat_member": {"chat": {"id": 777}}},
                {"update_id": 2, "channel_post": {"chat": {"id": 777}}},
                {"update_id": 3, "message": {"from": {"id": 999},
                                             "chat": {"id": 777},
                                             "text": "hello"}},
            ]}
        raise AssertionError(url)

    monkeypatch.setattr(tb, "_http", fake_http)
    monkeypatch.setattr(tb.Bot, "route", lambda self, chat_id, msg: "ok")
    monkeypatch.setattr(
        tb.Bot,
        "send",
        lambda self, chat_id, text: (sent.append({"chat_id": chat_id, "text": text}),
                                     (_ for _ in ()).throw(StopBot())),
    )

    try:
        bot.run()
    except StopBot:
        pass

    assert sent == [{"chat_id": 777, "text": "ok"}]   # only the real message
    assert bot.offset == 4          # skipped updates still acknowledged


def test_bot_retries_transient_poll_timeout(monkeypatch):
    """A getUpdates read timeout is expected network friction, not a crash."""
    import relation_os.telegram_bot as tb

    bot = Bot(Config())
    polls, sent = [], []

    class StopBot(Exception):
        pass

    def fake_http(method, url, payload=None, headers=None):
        if "getUpdates?" not in url:
            raise AssertionError(url)
        polls.append(1)
        if len(polls) == 1:
            raise TimeoutError("read timed out")
        return {"result": [{
            "update_id": 1,
            "message": {
                "from": {"id": 999},
                "chat": {"id": 777},
                "text": "hello",
            },
        }]}

    monkeypatch.setattr(tb, "_http", fake_http)
    monkeypatch.setattr(tb.time, "sleep", lambda _: None)
    monkeypatch.setattr(tb.Bot, "route", lambda self, chat_id, msg: "ok")
    monkeypatch.setattr(
        tb.Bot,
        "send",
        lambda self, chat_id, text: (sent.append({"chat_id": chat_id, "text": text}),
                                     (_ for _ in ()).throw(StopBot())),
    )

    try:
        bot.run()
    except StopBot:
        pass

    assert len(polls) == 2
    assert sent == [{"chat_id": 777, "text": "ok"}]
    assert bot.offset == 2


def test_bot_help_lists_supported_commands():
    bot = Bot(Config())
    help_text = bot.handle(1, "/help", user_id=1)
    assert "/answer <question>" in help_text
    assert "/ask <query>" in help_text
    assert "/brief <person>" in help_text
    assert "/entities" in help_text
    assert "/facts" in help_text
    assert "/graph" in help_text
    assert "/photo <person>" in help_text
    assert "/note <text>" in help_text
    assert "/merge <dup_id> <target_id>" in help_text
    assert "/done <fact_id>" in help_text
    assert "/forget <fact_id>" in help_text
    assert "/delete-edge <edge_id>" in help_text
    assert "Voice or audio" in help_text
    assert "picture of Arjun" in help_text


def test_group_chat_uses_sender_not_chat_id(tmp_path, monkeypatch):
    """Two senders in the same group chat get isolated graphs."""
    c, _ = client(tmp_path)
    cfg = Config()
    bot = Bot(cfg)
    import relation_os.telegram_bot as tb

    def fake_http(method, url, payload=None, headers=None):
        path = url.replace(cfg.telegram.server_url.rstrip("/"), "")
        hdrs = headers or {}
        if method == "GET":
            r = c.get(path, headers=hdrs)
        else:
            r = c.post(path, json=payload, headers=hdrs)
        if r.status_code >= 400:
            import urllib.error, io
            raise urllib.error.HTTPError(url, r.status_code, "", {},
                                         io.BytesIO(r.content))
        return r.json()

    monkeypatch.setattr(tb, "_http", fake_http)
    chat = 9999  # shared group chat id
    bot.handle(chat, "person: Arjun; int: pens", user_id=11)
    bot.handle(chat, "person: Meera; int: dance", user_id=22)
    assert "Arjun" in bot.handle(chat, "/entities", user_id=11)
    assert "Meera" not in bot.handle(chat, "/entities", user_id=11)
    assert "Meera" in bot.handle(chat, "/entities", user_id=22)
