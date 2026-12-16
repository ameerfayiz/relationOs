"""Phase 3.2: per-tenant timezone. A user 10 hours offset must get their own
'today'/'yesterday' — otherwise a wrong event_date is written permanently into
an append-only graph. Default NULL = server-local, so pinned date tests are
byte-identical."""
import datetime as _dt
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

import relation_os.telegram_bot as tb
from relation_os import db
from relation_os.config import Config
from relation_os.engine import Engine
from relation_os.extract import date_anchors
from relation_os.server import create_app
from tests.conftest import tenant_headers

# A noon-UTC instant that falls on different calendar days east and west.
_BOUNDARY = _dt.datetime(2026, 6, 15, 12, 0, tzinfo=_dt.timezone.utc).timestamp()


# ---- date_anchors ----
def test_date_anchors_are_timezone_aware():
    akl = date_anchors(_BOUNDARY, ZoneInfo("Pacific/Auckland"))
    hnl = date_anchors(_BOUNDARY, ZoneInfo("Pacific/Honolulu"))
    assert akl.splitlines()[0].startswith("today=2026-06-16 ")   # UTC+12
    assert hnl.splitlines()[0].startswith("today=2026-06-15 ")   # UTC-10
    assert akl != hnl


def test_date_anchors_default_is_server_local_and_unchanged():
    ts = 1_700_000_000.0
    expected = _dt.date.fromtimestamp(ts).isoformat()
    # None reproduces the previous _dt.date.fromtimestamp behavior exactly.
    assert f"today={expected} " in date_anchors(ts)


# ---- engine resolution ----
def test_engine_resolves_tenant_tz():
    con = db.connect(":memory:")
    tid = db.ensure_tenant(con, db.CLI_IDENTITY)
    db.set_tenant_tz(con, tid, "Pacific/Auckland")
    e = Engine(con, None, tid)
    assert e.tz_name == "Pacific/Auckland"
    assert e.today_date(_BOUNDARY) == _dt.date(2026, 6, 16)
    assert e.local_ymd(_BOUNDARY) == "260616"


def test_engine_default_tz_is_server_local():
    con = db.connect(":memory:")
    tid = db.ensure_tenant(con, db.CLI_IDENTITY)
    e = Engine(con, None, tid)
    assert e.tz_name is None
    assert e.today_date(_BOUNDARY) == _dt.datetime.fromtimestamp(_BOUNDARY).date()


# ---- server endpoint ----
def test_tenant_tz_endpoint_sets_validates_and_clears(tmp_path):
    c = TestClient(create_app(Config(db_path=str(tmp_path / "t.db"))))
    h = tenant_headers()
    assert c.post("/v1/tenant/tz", json={"tz": "Asia/Kolkata"},
                  headers=h).json()["tz"] == "Asia/Kolkata"
    # unknown zone rejected, never stored
    assert c.post("/v1/tenant/tz", json={"tz": "Mars/Phobos"},
                  headers=h).status_code == 422
    # empty clears back to server-local
    assert c.post("/v1/tenant/tz", json={"tz": ""}, headers=h).json()["tz"] is None


@pytest.mark.parametrize("typed", [
    "asia/kolkata", "ASIA/KOLKATA", "Asia/kolkata", "  Asia/Kolkata  ",
])
def test_tenant_tz_accepts_any_case_and_stores_canonical(tmp_path, typed):
    """IANA zones are case-sensitive, but nobody types exact case into a chat.
    'asia/kolkata' used to 422; it must resolve to canonical Asia/Kolkata."""
    c = TestClient(create_app(Config(db_path=str(tmp_path / "t.db"))))
    h = tenant_headers()
    r = c.post("/v1/tenant/tz", json={"tz": typed}, headers=h)
    assert r.status_code == 200
    assert r.json()["tz"] == "Asia/Kolkata"          # canonical spelling stored


def test_tenant_tz_stored_value_is_usable_by_the_engine(tmp_path):
    """The stored name must round-trip into a real ZoneInfo, not just validate."""
    app = create_app(Config(db_path=str(tmp_path / "t.db")))
    c = TestClient(app)
    c.post("/v1/tenant/tz", json={"tz": "pacific/auckland"}, headers=tenant_headers())
    eng = app.state.make_engine(str(db.CLI_IDENTITY))
    assert eng.tz_name == "Pacific/Auckland"
    assert eng._tzinfo() is not None                  # resolves, not silently None
    assert eng.today_date(_BOUNDARY) == _dt.date(2026, 6, 16)


def test_unknown_tz_error_names_the_input_and_suggests_a_format(tmp_path):
    c = TestClient(create_app(Config(db_path=str(tmp_path / "t.db"))))
    detail = c.post("/v1/tenant/tz", json={"tz": "IST"},
                    headers=tenant_headers()).json()["detail"]
    assert "IST" in detail and "Asia/Kolkata" in detail   # actionable, not bare 422


# ---- bot command ----
def test_bot_timezone_command(monkeypatch):
    captured = {}

    def fake_http(method, url, payload=None, headers=None):
        captured["url"], captured["payload"] = url, payload
        return {"tz": "Asia/Kolkata"}

    monkeypatch.setattr(tb, "_http", fake_http)
    out = tb.Bot(Config()).handle(1, "/timezone Asia/Kolkata", user_id=1)
    assert captured["url"].endswith("/tenant/tz")
    assert captured["payload"] == {"tz": "Asia/Kolkata"}
    assert "Asia/Kolkata" in out
