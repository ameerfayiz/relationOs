from fastapi.testclient import TestClient

from secondbrain.config import Config
from secondbrain.server import create_app
from secondbrain.telegram_bot import Bot


def client(tmp_path):
    cfg = Config(db_path=str(tmp_path / "t.db"))
    return TestClient(create_app(cfg))


def test_note_ask_brief_flow(tmp_path):
    c = client(tmp_path)
    r = c.post("/notes", json={"text":
        "person: Arjun; int: fountain pens; loop: ask about surgery @2026-08-15"})
    assert r.status_code == 200 and len(r.json()["facts"]) == 2

    r = c.get("/ask", params={"q": "pens"})
    assert any("pens" in x["text"] for x in r.json()["results"])

    r = c.get("/brief/Arjun")
    b = r.json()["briefing"]
    assert b[0]["is_loop"] is True and len(b) <= 3

    fid = b[0]["fact_id"]
    assert c.post(f"/loops/{fid}/resolve").status_code == 200
    assert all(x["fact_id"] != fid for x in c.get("/brief/Arjun").json()["briefing"])


def test_confirm_flow_and_people(tmp_path):
    c = client(tmp_path)
    c.post("/notes", json={"text": "person: Arjun; int: fountain pens"})
    r = c.post("/notes", json={"text": "person: Arjoon; hea: knee surgery"})
    pend = r.json()["pending_confirms"]
    assert pend and pend[0]["person_id"] == 1
    dup = [p for p in c.get("/people").json()["people"]
           if p["canonical_name"] == "Arjoon"][0]["id"]
    c.post("/confirm", json={"dup_id": dup, "target_id": 1})
    people = c.get("/people").json()["people"]
    assert len(people) == 1 and people[0]["facts"] == 2


def test_brief_unknown_404(tmp_path):
    assert client(tmp_path).get("/brief/Nobody").status_code == 404


def test_bot_routes_commands(tmp_path, monkeypatch):
    """Bot handler against a live TestClient — no Telegram network."""
    c = client(tmp_path)
    cfg = Config()
    bot = Bot(cfg)

    import secondbrain.telegram_bot as tb

    def fake_http(method, url, payload=None):
        path = url.replace(cfg.telegram.server_url.rstrip("/"), "")
        if method == "GET":
            r = c.get(path)
        else:
            r = c.post(path, json=payload)
        if r.status_code >= 400:
            import urllib.error, io
            raise urllib.error.HTTPError(url, r.status_code, "", {}, io.BytesIO(r.content))
        return r.json()

    monkeypatch.setattr(tb, "_http", fake_http)
    # plain text is classified server-side (provider=rule here) and routed to a note
    assert "saved 1 fact" in bot.handle(1, "person: Arjun; int: fountain pens").text
    assert "fountain pens" in bot.handle(1, "/ask pens")
    assert "fountain pens" in bot.handle(1, "/brief Arjun")
    assert "Arjun — 1 facts" in bot.handle(1, "/people")
    assert "error: 404" in bot.handle(1, "/brief Nobody")


def test_bot_allows_everyone_when_allow_list_empty(monkeypatch):
    import secondbrain.telegram_bot as tb
    from secondbrain.config import Config

    cfg = Config()
    bot = tb.Bot(cfg)
    sent = []

    class StopBot(Exception):
        pass

    def fake_http(method, url, payload=None):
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
    import secondbrain.telegram_bot as tb
    from secondbrain.config import Config

    bot = tb.Bot(Config())          # empty allow-list -> allow_all, no uid filter
    sent = []

    class StopBot(Exception):
        pass

    def fake_http(method, url, payload=None):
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


def test_bot_help_lists_supported_commands():
    bot = Bot(Config())
    help_text = bot.handle(1, "/help")
    assert "/answer <question>" in help_text
    assert "/ask <query>" in help_text
    assert "/brief <person>" in help_text
    assert "/people" in help_text
    assert "/photo <person>" in help_text
    assert "/note <text>" in help_text
    assert "/confirm <dup_id> <target_id>" in help_text
    assert "/done <fact_id>" in help_text
    assert "Voice or audio" in help_text
    assert "picture of Arjun" in help_text
