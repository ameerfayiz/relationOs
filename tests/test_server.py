import pytest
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
    r = c.post("/v1/notes", json={"text":
        "person: Arjun; int: fountain pens; loop: ask about surgery @2026-08-15"},
               headers=h)
    assert r.status_code == 200 and len(r.json()["facts"]) == 2
    note_facts = {f["text"]: f for f in r.json()["facts"]}
    assert note_facts["ask about surgery"]["event_date"] == "2026-08-15"
    assert note_facts["ask about surgery"]["event_time"] is None

    r = c.get("/v1/ask", params={"q": "pens"}, headers=h)
    pens = next(x for x in r.json()["results"] if "pens" in x["text"])
    assert "event_date" in pens and "event_time" in pens

    r = c.get("/v1/brief/Arjun", headers=h)
    b = r.json()["briefing"]
    assert b[0]["is_loop"] is True and len(b) <= 3
    assert b[0]["event_date"] == "2026-08-15"

    listed = c.get("/v1/facts", headers=h).json()["facts"]
    surgery = next(f for f in listed if "surgery" in f["text"])
    assert surgery["event_date"] == "2026-08-15"
    pens_fact = next(f for f in listed if "pens" in f["text"])
    assert pens_fact["event_date"] is None

    fid = b[0]["fact_id"]
    assert c.post(f"/v1/loops/{fid}/resolve", headers=h).status_code == 200
    assert all(x["fact_id"] != fid
               for x in c.get("/v1/brief/Arjun", headers=h).json()["briefing"])


def test_gray_zone_asks_before_writing_anything(tmp_path):
    """A near-name in the gray zone parks the note and asks. It does NOT create
    'Arjoon' and offer to merge it afterwards: an unanswered chip used to leave
    that node behind for good, and the next 'Arjoon' note would then be asked
    about the junk node instead of about Arjun."""
    c, h = client(tmp_path)
    c.post("/v1/notes", json={"text": "person: Arjun; int: fountain pens"}, headers=h)
    r = c.post("/v1/notes", json={"text": "person: Arjoon; hea: knee surgery"},
               headers=h).json()

    assert r["pending_confirms"] == []
    ref = r["pending_references"][0]
    assert ref["reference"] == "Arjoon"
    assert [x["name"] for x in ref["candidates"]] == ["Arjun"]
    assert ref["allow_new"] is True            # "no, a different Arjoon"
    # Nothing was written while the question was open.
    assert [p["canonical_name"] for p in
            c.get("/v1/entities", headers=h).json()["entities"]] == ["Arjun"]

    # Answering "yes, that Arjun" reaches the same end state the merge used to,
    # without a duplicate ever existing.
    c.post(f"/v1/references/{ref['id']}/select",
           json={"candidate_id": ref["candidates"][0]["id"]}, headers=h)
    people = c.get("/v1/entities", headers=h).json()["entities"]
    assert len(people) == 1 and people[0]["facts"] == 2


def test_gray_zone_someone_else_creates_the_new_entity(tmp_path):
    """The other answer: it really is a different person. The node is created
    now, on the answer — never speculatively at ask time."""
    c, h = client(tmp_path)
    c.post("/v1/notes", json={"text": "person: Arjun; int: fountain pens"}, headers=h)
    r = c.post("/v1/notes", json={"text": "person: Arjoon; hea: knee surgery"},
               headers=h).json()
    ref = r["pending_references"][0]

    out = c.post(f"/v1/references/{ref['id']}/select",
                 json={"candidate_id": None}, headers=h).json()
    assert out["pending_references"] == []
    people = {p["canonical_name"]: p["facts"]
              for p in c.get("/v1/entities", headers=h).json()["entities"]}
    assert people == {"Arjun": 1, "Arjoon": 1}


def _seed_people(c, h, n: int) -> list[str]:
    """n entities ER files as new (P<0.55), so the counts below mean something.

    The names carry a digit, which is identity rather than spelling to
    `er._agreement`: Erin007 can only agree with Erin007, never phonetically or
    fuzzily with Erin008. The old "AArin/ABrin/..." stems did NOT satisfy this —
    AGrin vs ACrin under a shared context is a real gray zone — and the seed only
    looked unambiguous because a gray-zone mention used to create its person
    anyway, as a duplicate. Now it parks for the user, so the seed has to mean
    what it says.
    """
    names = [f"Erin{i:03d}" for i in range(n)]
    for name in names:
        c.post("/v1/notes", json={"text": f"person: {name}; int: cricket"},
               headers=h)
    return names


def test_entities_paginates_and_caps_the_page_size(tmp_path):
    """A big graph must not come back as one giant response: /entities defaults
    to 50 a page and refuses to serve more than 100 however it's asked."""
    c, h = client(tmp_path)
    names = _seed_people(c, h, 120)

    first = c.get("/v1/entities", headers=h).json()
    assert len(first["entities"]) == 50          # default page
    assert first["total"] == len(names) == 120  # ...of a known whole
    assert first["limit"] == 50 and first["offset"] == 0

    capped = c.get("/v1/entities", params={"limit": 500}, headers=h).json()
    assert len(capped["entities"]) == 100 and capped["limit"] == 100

    # Junk bounds land on the page, not on a 500 or an empty list.
    assert len(c.get("/v1/entities", params={"limit": 0}, headers=h)
               .json()["entities"]) == 1
    assert c.get("/v1/entities", params={"offset": -5}, headers=h
                 ).json()["offset"] == 0


def test_entities_pages_tile_the_graph_exactly_once(tmp_path):
    """Walking the offsets must yield every entity once — no row skipped
    between pages, none served twice, whatever the page size."""
    c, h = client(tmp_path)
    names = _seed_people(c, h, 120)

    walked = []
    for offset in range(0, 120, 25):
        page = c.get("/v1/entities", params={"limit": 25, "offset": offset},
                     headers=h).json()
        walked += [p["id"] for p in page["entities"]]
    assert len(walked) == len(set(walked)) == len(names)

    beyond = c.get("/v1/entities", params={"offset": 500}, headers=h).json()
    assert beyond["entities"] == [] and beyond["total"] == 120


def test_graph_endpoint(tmp_path):
    c, h = client(tmp_path)
    empty = c.get("/v1/graph", headers=h).json()
    assert any(n["kind"] == "self" for n in empty["nodes"])
    assert empty["edges"] == []

    c.post("/v1/notes", json={
        "text": "person: Rashid; fam: my flatmate; edge: Rashid flatmate user"},
           headers=h)
    g = c.get("/v1/graph", headers=h).json()
    names = {n["name"] for n in g["nodes"]}
    assert {"me", "Rashid"} <= names
    edge = next(e for e in g["edges"]
                if e["relation"] == "flatmate" and e["a_name"] == "Rashid"
                and e["b_name"] == "me")
    assert "edge_id" in edge

    r = c.post(f"/v1/forget-edge/{edge['edge_id']}", headers=h)
    assert r.status_code == 200
    assert r.json()["text"] == "Rashid -flatmate-> me"
    assert c.get("/v1/graph", headers=h).json()["edges"] == []
    assert c.post(f"/v1/forget-edge/{edge['edge_id']}", headers=h).status_code == 404
    assert c.post("/v1/forget-edge/9999", headers=h).status_code == 404


def test_graph_person_filter_scopes_to_that_persons_neighborhood(tmp_path):
    """'/graph arjun' is a lookup of Arjun's own connected graph, not a
    whole-tenant dump. The arg used to be dropped on the floor, so every
    entity and edge in the graph came back regardless of who was asked
    about."""
    c, h = client(tmp_path)
    c.post("/v1/notes", json={
        "text": "person: Arjun; person: Rashid; edge: Arjun colleague Rashid"},
        headers=h)
    c.post("/v1/notes", json={
        "text": "person: Meera; edge: Meera flatmate Rashid"}, headers=h)

    whole = c.get("/v1/graph", headers=h).json()
    assert {"me", "Arjun", "Rashid", "Meera"} <= {n["name"] for n in whole["nodes"]}
    assert len(whole["edges"]) == 2

    scoped = c.get("/v1/graph", params={"person": "Arjun"}, headers=h).json()
    assert {n["name"] for n in scoped["nodes"]} == {"Arjun", "Rashid"}
    assert [e["relation"] for e in scoped["edges"]] == ["colleague"]
    assert "ambiguous" not in scoped

    assert c.get("/v1/graph", params={"person": "Nobody"},
                 headers=h).status_code == 404
    assert c.get("/v1/graph", params={"entity_id": 99999},
                 headers=h).status_code == 404


def test_graph_ambiguous_name_asks_instead_of_drawing_one(tmp_path):
    """Invariant 3 on the READ path: two people named Arjun have no safe
    winner, so drawing one of their graphs silently is a wrong answer wearing
    a right one's clothes. It asks — and answers no nodes/edges while the
    question is open."""
    c, h = client(tmp_path)
    ids = _two_arjuns(c, h)

    r = c.get("/v1/graph", params={"person": "Arjun"}, headers=h).json()
    assert r["nodes"] == [] and r["edges"] == []
    amb = r["ambiguous"]
    assert amb["reference"] == "Arjun"
    assert {x["id"] for x in amb["candidates"]} == set(ids)

    # The answer is the id itself — no server-side pending row to reconcile.
    picked = c.get("/v1/graph", params={"entity_id": ids[1]}, headers=h).json()
    assert "ambiguous" not in picked
    assert any(n["id"] == ids[1] for n in picked["nodes"])


def test_bot_graph_passes_the_person_argument(tmp_path, monkeypatch):
    """The bot must forward '/graph <name>' to the endpoint, and say so when
    that person has no links yet — not silently list the whole graph."""
    c, _ = client(tmp_path)
    cfg = Config()
    bot = Bot(cfg)

    import relation_os.telegram_bot as tb

    def fake_http(method, url, payload=None, headers=None):
        path = url.replace(cfg.telegram.server_url.rstrip("/"), "")
        hdrs = headers or {}
        r = (c.get(path, headers=hdrs) if method == "GET"
             else c.post(path, json=payload, headers=hdrs))
        if r.status_code >= 400:
            import urllib.error, io
            raise urllib.error.HTTPError(url, r.status_code, "", {},
                                         io.BytesIO(r.content))
        return r.json()

    monkeypatch.setattr(tb, "_http", fake_http)
    uid = 44
    bot.handle(1, "person: Arjun; person: Rashid; "
                  "edge: Arjun colleague Rashid", uid)
    bot.handle(1, "person: Meera; int: painting", uid)

    out = bot.handle(1, "/graph Arjun", uid)
    assert "Rashid" in out and "Meera" not in out

    whole = bot.handle(1, "/graph", uid)
    assert "Meera" in whole

    assert "no relationships linked to Meera" in bot.handle(1, "/graph Meera", uid)
    assert "don't know anyone called Nobody" in bot.handle(1, "/graph Nobody", uid)

    # "/graphs arjun" (plural, like /entities and /facts) used to match
    # startswith("/graph") and then have its whole argument — including the
    # stray leading "s" — silently discarded, so it fell back to the full
    # dump. It's tolerated as the same command instead.
    out = bot.handle(1, "/graphs Arjun", uid)
    assert "Rashid" in out and "Meera" not in out


def test_brief_unknown_404(tmp_path):
    c, h = client(tmp_path)
    assert c.get("/v1/brief/Nobody", headers=h).status_code == 404


def test_missing_tenant_header_rejected(tmp_path):
    c, _ = client(tmp_path)
    assert c.post("/v1/notes", json={"text": "person: X; int: y"}).status_code == 401


def test_internal_token_required_when_configured(tmp_path):
    c, _ = client(tmp_path, internal_token="secret")
    # header without token
    r = c.post("/v1/notes", json={"text": "person: X; int: y"},
               headers={"X-User-Id": "cli:local"})
    assert r.status_code == 401
    r = c.post("/v1/notes", json={"text": "person: X; int: y"},
               headers=tenant_headers(internal_token="secret"))
    assert r.status_code == 200


def test_tenants_are_isolated(tmp_path):
    c, _ = client(tmp_path)
    ha, hb = tenant_headers(111), tenant_headers(222)
    c.post("/v1/notes", json={"text": "person: Arjun; int: fountain pens"}, headers=ha)
    c.post("/v1/notes", json={"text": "person: Meera; int: classical dance"}, headers=hb)

    people_a = c.get("/v1/entities", headers=ha).json()["entities"]
    people_b = c.get("/v1/entities", headers=hb).json()["entities"]
    assert [p["canonical_name"] for p in people_a] == ["Arjun"]
    assert [p["canonical_name"] for p in people_b] == ["Meera"]

    assert c.get("/v1/brief/Arjun", headers=hb).status_code == 404
    ask_b = c.get("/v1/ask", params={"q": "fountain pens"}, headers=hb).json()["results"]
    assert not any(x["entity"] == "Arjun" or "pens" in x["text"] for x in ask_b)
    ask_a = c.get("/v1/ask", params={"q": "pens"}, headers=ha).json()["results"]
    assert any("pens" in x["text"] for x in ask_a)

    # Cross-tenant merge / forget must fail closed
    pid_a = people_a[0]["id"]
    people_b_again = c.get("/v1/entities", headers=hb).json()["entities"]
    pid_b = people_b_again[0]["id"]
    assert c.post("/v1/confirm",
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
    # a miss reads like a sentence, not an HTTP status
    assert "don't know anyone called Nobody" in bot.handle(1, "/brief Nobody", uid)


def _wire_bot(c, cfg, monkeypatch):
    """Point the bot's HTTP at a live TestClient — no Telegram network."""
    import relation_os.telegram_bot as tb

    def fake_http(method, url, payload=None, headers=None):
        path = url.replace(cfg.telegram.server_url.rstrip("/"), "")
        if method == "GET":
            r = c.get(path, headers=headers or {})
        else:
            r = c.post(path, json=payload, headers=headers or {})
        return r.json()

    monkeypatch.setattr(tb, "_http", fake_http)


def test_bot_entities_pages_and_says_how_to_get_the_next(tmp_path, monkeypatch):
    """/entities is one tappable page with a footer that names the next one;
    a graph that fits on one page shows no pagination noise at all."""
    c, _ = client(tmp_path)
    cfg = Config()
    bot = Bot(cfg)
    _wire_bot(c, cfg, monkeypatch)
    uid = 42

    _seed_people(c, tenant_headers(uid), 120)   # seed the tenant the bot is

    first = bot.handle(1, "/entities", uid)
    assert len(first.splitlines()) == 50 + 2       # 50 rows + blank + footer
    assert "showing 1-50 of 120" in first
    assert "/entities 2 for the next page" in first

    second = bot.handle(1, "/entities 2", uid)
    assert "showing 51-100 of 120" in second
    rows = lambda s: {ln for ln in s.splitlines() if ln[:1].isdigit()}
    assert rows(first) & rows(second) == set()     # pages don't repeat entities

    last = bot.handle(1, "/entities 3", uid)
    assert "showing 101-120 of 120" in last
    assert "for the next page" not in last          # nothing left to offer

    # Past the end: a sentence, not an empty message or a crash.
    assert "no entities on page 9" in bot.handle(1, "/entities 9", uid)
    # A junk page argument reads page 1 rather than erroring on a read.
    assert "showing 1-50 of 120" in bot.handle(1, "/entities abc", uid)


def test_bot_entities_omits_footer_on_a_small_graph(tmp_path, monkeypatch):
    c, _ = client(tmp_path)
    cfg = Config()
    bot = Bot(cfg)
    _wire_bot(c, cfg, monkeypatch)

    assert bot.handle(1, "/entities", 42) == "graph is empty"
    c.post("/v1/notes", json={"text": "person: Arjun; int: fountain pens"},
           headers=tenant_headers(42))
    listed = bot.handle(1, "/entities", 42)
    assert "1 - Arjun — 1 facts" in listed
    assert "showing" not in listed and "next page" not in listed


def test_bot_allows_everyone_when_allow_list_empty(monkeypatch):
    import relation_os.telegram_bot as tb
    from relation_os.config import Config

    bot = tb.Bot(Config())
    sent, polls = [], []

    class StopBot(BaseException):        # loop-exit sentinel raised from the poll
        pass

    def fake_http(method, url, payload=None, headers=None):
        if "getUpdates?" in url:
            polls.append(1)
            if len(polls) > 1:          # exit once the batch has been dispatched
                raise StopBot()
            return {"result": [{
                "update_id": 1,
                "message": {"from": {"id": 999}, "chat": {"id": 777},
                            "text": "hello"}}]}
        raise AssertionError(url)

    monkeypatch.setattr(tb, "_http", fake_http)
    monkeypatch.setattr(tb.Bot, "route", lambda self, chat_id, msg: "ok")
    monkeypatch.setattr(tb.Bot, "send", lambda self, chat_id, text:
                        sent.append({"chat_id": chat_id, "text": text}))

    try:
        bot.run()          # worker-pool run(); the executor joins on exit
    except StopBot:
        pass

    assert sent == [{"chat_id": 777, "text": "ok"}]


def test_bot_skips_updates_without_a_message(monkeypatch):
    """getUpdates streams non-message updates (my_chat_member fires on /start).
    They must be skipped and acknowledged, not crash the poll loop."""
    import relation_os.telegram_bot as tb
    from relation_os.config import Config

    bot = tb.Bot(Config())          # empty allow-list -> allow_all, no uid filter
    sent, polls = [], []

    class StopBot(BaseException):
        pass

    def fake_http(method, url, payload=None, headers=None):
        if "getUpdates?" in url:
            polls.append(1)
            if len(polls) > 1:
                raise StopBot()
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
    monkeypatch.setattr(tb.Bot, "send", lambda self, chat_id, text:
                        sent.append({"chat_id": chat_id, "text": text}))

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

    class StopBot(BaseException):
        pass

    def fake_http(method, url, payload=None, headers=None):
        if "getUpdates?" not in url:
            raise AssertionError(url)
        polls.append(1)
        if len(polls) == 1:
            raise TimeoutError("read timed out")   # 1st poll: transient timeout
        if len(polls) > 2:
            raise StopBot()                        # 3rd poll: exit
        return {"result": [{                       # 2nd poll: the real message
            "update_id": 1,
            "message": {"from": {"id": 999}, "chat": {"id": 777},
                        "text": "hello"}}]}

    monkeypatch.setattr(tb, "_http", fake_http)
    monkeypatch.setattr(tb.time, "sleep", lambda _: None)
    monkeypatch.setattr(tb.Bot, "route", lambda self, chat_id, msg: "ok")
    monkeypatch.setattr(tb.Bot, "send", lambda self, chat_id, text:
                        sent.append({"chat_id": chat_id, "text": text}))

    try:
        bot.run()
    except StopBot:
        pass

    assert len(polls) == 3          # timeout, message, exit
    assert sent == [{"chat_id": 777, "text": "ok"}]
    assert bot.offset == 2


def _poll_run(monkeypatch, outcomes):
    """Drive Bot.run's poll loop through `outcomes` (an exception to raise or
    a getUpdates result) and return the sleeps it chose."""
    import relation_os.telegram_bot as tb

    class StopBot(BaseException):
        pass

    seq, sleeps = list(outcomes), []

    def fake_http(method, url, payload=None, headers=None):
        assert "getUpdates?" in url, url
        if not seq:
            raise StopBot()
        o = seq.pop(0)
        if isinstance(o, BaseException):
            raise o
        return o

    monkeypatch.setattr(tb, "_http", fake_http)
    monkeypatch.setattr(tb.time, "sleep", sleeps.append)
    try:
        Bot(Config()).run()
    except StopBot:
        pass
    return sleeps


def _http_error(code, body=b"{}"):
    import io
    import urllib.error
    return urllib.error.HTTPError("https://api.telegram.org/x", code, "err",
                                  {}, io.BytesIO(body))


def test_bot_poll_backs_off_while_telegram_is_unreachable(monkeypatch):
    """A Telegram outage (or a DNS failure) used to be retried every second
    for as long as it lasted — a log line a second. The wait now doubles up to
    a cap and starts over after a good poll."""
    import urllib.error

    import relation_os.telegram_bot as tb

    down = urllib.error.URLError("Name or service not known")
    sleeps = _poll_run(monkeypatch, [down, down, down, TimeoutError("read"),
                                     {"result": []}, down])
    assert sleeps == [1, 2, 4, 8, 1]
    assert tb._poll_wait(50) == tb._POLL_MAX_WAIT_S


def test_bot_poll_retries_telegram_rate_limits_and_server_errors(monkeypatch):
    """A 429 or 5xx from Telegram is transient (invariant 14): it used to stop
    the bot outright. Telegram's own retry_after is honoured."""
    limited = _http_error(429, b'{"ok":false,"parameters":{"retry_after":17}}')
    sleeps = _poll_run(monkeypatch, [limited, _http_error(502),
                                     {"result": []}])
    assert sleeps == [17, 2]


def test_bot_poll_stops_on_a_wrong_token(monkeypatch):
    """401 (a wrong bot_token) or 409 (another poller) is the operator's to
    fix: the bot stops visibly instead of retrying forever."""
    import urllib.error

    for code in (401, 404, 409):
        with pytest.raises(urllib.error.HTTPError):
            _poll_run(monkeypatch, [_http_error(code)])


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
    assert "/timezone <IANA>" in help_text
    assert "Voice or audio" in help_text
    assert "picture of Arjun" in help_text


def test_help_lists_every_command_the_bot_handles():
    """Drift guard: a command the bot answers must be discoverable in /help.
    Adding a handler without a help line makes the feature invisible."""
    import inspect
    import re

    import relation_os.telegram_bot as tb

    src = inspect.getsource(tb.Bot.handle) + inspect.getsource(tb.Bot.route)
    handled = set(re.findall(r'startswith\("(/[a-z-]+)', src))
    handled -= {"/start",                     # an alias for /help, not its own entry
                "/graphs"}                    # tolerated plural alias for /graph
    missing = sorted(c for c in handled if c not in tb._HELP_TEXT)
    assert not missing, f"handled but absent from /help: {missing}"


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


def test_facts_person_filter_scopes_to_that_person(tmp_path):
    """'/facts arjun' is a lookup, not a whole-graph dump. The arg used to be
    dropped on the floor by both the bot and the endpoint, so every fact in the
    graph came back under a person's name."""
    c, h = client(tmp_path)
    c.post("/v1/notes", json={"text": "person: Arjun; int: fountain pens"}, headers=h)
    c.post("/v1/notes", json={"text": "person: Rashid; int: cycling"}, headers=h)

    every = c.get("/v1/facts", headers=h).json()["facts"]
    assert {f["text"] for f in every} == {"fountain pens", "cycling"}

    mine = c.get("/v1/facts", params={"person": "Arjun"}, headers=h).json()["facts"]
    assert [f["text"] for f in mine] == ["fountain pens"]

    # Ownership follows briefing_by_id: a fact you merely participate in is yours.
    c.post("/v1/notes", json={"text": "person: Rashid; evt: dinner | with: Arjun"},
           headers=h)
    texts = {f["text"] for f in
             c.get("/v1/facts", params={"person": "Arjun"}, headers=h).json()["facts"]}
    assert "dinner" in texts

    assert c.get("/v1/facts", params={"person": "Nobody"},
                 headers=h).status_code == 404


def test_bot_facts_passes_the_person_argument(tmp_path, monkeypatch):
    """The bot must forward '/facts <name>' to the endpoint, and say so when
    that person has nothing — not silently list the whole graph."""
    c, _ = client(tmp_path)
    cfg = Config()
    bot = Bot(cfg)

    import relation_os.telegram_bot as tb

    def fake_http(method, url, payload=None, headers=None):
        path = url.replace(cfg.telegram.server_url.rstrip("/"), "")
        hdrs = headers or {}
        r = (c.get(path, headers=hdrs) if method == "GET"
             else c.post(path, json=payload, headers=hdrs))
        if r.status_code >= 400:
            import urllib.error, io
            raise urllib.error.HTTPError(url, r.status_code, "", {},
                                         io.BytesIO(r.content))
        return r.json()

    monkeypatch.setattr(tb, "_http", fake_http)
    uid = 43
    bot.handle(1, "person: Arjun; int: fountain pens", uid)
    bot.handle(1, "person: Rashid; int: cycling", uid)

    out = bot.handle(1, "/facts Arjun", uid).text   # one person: a card
    assert "fountain pens" in out and "cycling" not in out
    assert "cycling" in bot.handle(1, "/facts", uid)
    assert "don't know anyone called Nobody" in bot.handle(1, "/facts Nobody", uid)


def _two_arjuns(c, h) -> list[int]:
    """Two entities literally called 'Arjun', via the path a user really takes:
    'another Arjun' parks (L1), and answering 'someone else' creates the
    namesake. Returns both ids."""
    c.post("/v1/notes", json={"text": "person: Arjun; int: fountain pens"}, headers=h)
    r = c.post("/v1/notes", json={"text": "person: another Arjun; hea: knee surgery"},
               headers=h).json()
    ref = r["pending_references"][0]
    c.post(f"/v1/references/{ref['id']}/select", json={"candidate_id": None},
           headers=h)
    ids = [p["id"] for p in c.get("/v1/entities", headers=h).json()["entities"]
           if p["canonical_name"] == "Arjun"]
    assert len(ids) == 2
    return ids


def test_facts_ambiguous_name_asks_instead_of_picking_one(tmp_path):
    """Invariant 3 on the READ path: two people named Arjun have no safe
    winner, so listing one of them silently is a wrong answer wearing a right
    one's clothes. It asks — and answers no facts while the question is open."""
    c, h = client(tmp_path)
    ids = _two_arjuns(c, h)

    r = c.get("/v1/facts", params={"person": "Arjun"}, headers=h).json()
    assert r["facts"] == []                      # nothing guessed at
    amb = r["ambiguous"]
    assert amb["reference"] == "Arjun"
    assert {x["id"] for x in amb["candidates"]} == set(ids)
    # The chip must be answerable without opening the DB (invariant 3).
    assert all(x["hint"] for x in amb["candidates"])

    # The answer is the id itself — no server-side pending row to reconcile.
    picked = c.get("/v1/facts", params={"entity_id": ids[1]}, headers=h).json()
    assert [f["text"] for f in picked["facts"]] == ["knee surgery"]
    assert "ambiguous" not in picked

    assert c.get("/v1/facts", params={"entity_id": 99999},
                 headers=h).status_code == 404


def test_facts_lookup_parks_nothing(tmp_path):
    """A read must not leave state behind. Parking exists to hold a note's
    unwritten content; a listing has none, so an ignored 'which Arjun?' must
    cost the graph nothing — otherwise idle lookups breed pending rows."""
    c, h = client(tmp_path)
    _two_arjuns(c, h)
    before = c.get("/v1/export", headers=h).json()
    before.pop("exported_at")

    c.get("/v1/facts", params={"person": "Arjun"}, headers=h)   # asked, never answered

    after = c.get("/v1/export", headers=h).json()
    after.pop("exported_at")
    assert after == before
    # And the next note is still asked the same question, not a decayed one.
    r = c.post("/v1/notes", json={"text": "person: Arjun; wrk: joined Zoho"},
               headers=h).json()
    assert len(r["pending_references"][0]["candidates"]) == 2


def test_bot_facts_asks_which_arjun_then_lists_the_tapped_one(tmp_path, monkeypatch):
    c, _ = client(tmp_path)
    cfg = Config()
    bot = Bot(cfg)

    import relation_os.telegram_bot as tb

    def fake_http(method, url, payload=None, headers=None):
        base = cfg.telegram.server_url.rstrip("/")
        if not url.startswith(base):
            return {}          # a Telegram API call (answerCallbackQuery) — no-op
        path = url[len(base):]
        hdrs = headers or {}
        r = (c.get(path, headers=hdrs) if method == "GET"
             else c.post(path, json=payload, headers=hdrs))
        if r.status_code >= 400:
            import urllib.error, io
            raise urllib.error.HTTPError(url, r.status_code, "", {},
                                         io.BytesIO(r.content))
        return r.json()

    monkeypatch.setattr(tb, "_http", fake_http)
    uid = 44
    h = tenant_headers(uid)
    ids = _two_arjuns(c, h)

    reply = bot.handle(1, "/facts Arjun", uid)
    assert "Which Arjun" in reply.text
    assert "knee surgery" not in reply.text and "fountain pens" not in reply.text
    # Order is ER's ranking, not id order — but every candidate gets a row.
    taps = [b[0]["callback_data"] for b in reply.buttons]
    assert set(taps) == {f"f:{i}" for i in ids}

    out = bot.handle_callback(
        {"id": "1", "data": f"f:{ids[1]}", "from": {"id": uid}}).text
    assert "knee surgery" in out and "fountain pens" not in out


# --- hosted deployment: the API must fail closed -------------------------------
# A hosted server binds 127.0.0.1 behind its reverse proxy, so "loopback" never
# meant "only the bot can reach me". With no token, anyone could send
# X-User-Id: <your telegram id> and read or erase your graph.

GOOD_TOKEN = "x" * 32


@pytest.mark.parametrize("server, starts", [
    ({}, False),                                            # the old default
    ({"host": "0.0.0.0"}, False),
    ({"internal_token": "secret"}, False),                  # guessable
    ({"allow_unauthenticated": True, "host": "0.0.0.0"}, False),
    ({"allow_unauthenticated": True, "host": "api.example.com"}, False),
    ({"allow_unauthenticated": True}, True),                # explicit dev opt-in
    ({"allow_unauthenticated": True, "host": "::1"}, True),
    ({"internal_token": GOOD_TOKEN, "host": "0.0.0.0"}, True),
])
def test_server_refuses_to_launch_with_an_open_api(tmp_path, monkeypatch,
                                                   server, starts):
    import sys

    import uvicorn
    import yaml

    from relation_os import server as server_mod
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"db": {"path": str(tmp_path / "t.db")},
                                    "server": server}))
    launched = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: launched.append(kw))
    monkeypatch.setattr(sys, "argv", ["server", str(path)])
    if starts:
        server_mod.main()
        assert launched
    else:
        with pytest.raises(SystemExit, match="refusing to start"):
            server_mod.main()
        assert not launched


def test_a_wrong_token_of_the_right_length_is_rejected(tmp_path):
    c, _ = client(tmp_path, internal_token=GOOD_TOKEN)
    near = GOOD_TOKEN[:-1] + "y"
    r = c.post("/v1/notes", json={"text": "person: X; int: y"},
               headers=tenant_headers(internal_token=near))
    assert r.status_code == 401


def test_push_roster_lists_every_chat_tenant_for_the_bot_only(tmp_path):
    """Open signups leave the bot no allow-list to push to; the tenant table is
    the roster. It lists other users, so it takes the bot's token — never a
    tenant identity — and the CLI's non-chat tenant is not a recipient."""
    c, _ = client(tmp_path, internal_token=GOOD_TOKEN)
    for uid in (111, 222):
        c.post("/v1/notes", json={"text": "person: X; int: y"},
               headers=tenant_headers(uid, internal_token=GOOD_TOKEN))
    c.post("/v1/notes", json={"text": "person: X; int: y"},
           headers=tenant_headers("cli", internal_token=GOOD_TOKEN))
    roster = "/v1/tenants/push-roster?provider=telegram"
    assert c.get(roster).status_code == 401
    assert c.get(roster, headers={"X-User-Id": "telegram:111"}).status_code == 401
    r = c.get(roster, headers={"X-Internal-Token": GOOD_TOKEN})
    assert r.status_code == 200
    assert r.json() == {"provider": "telegram", "subjects": ["111", "222"]}
