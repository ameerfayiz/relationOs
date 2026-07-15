import io

from fastapi.testclient import TestClient

from secondbrain.config import Config
from secondbrain.intent import Intent
from secondbrain.server import create_app
from tests.conftest import tenant_headers


def client(tmp_path, monkeypatch=None):
    cfg = Config(db_path=str(tmp_path / "t.db"), media_dir=str(tmp_path / "media"))
    app = create_app(cfg)
    return TestClient(app), tenant_headers()


def test_audio_note_transcribe_and_ingest(tmp_path, monkeypatch):
    import secondbrain.stt as stt
    monkeypatch.setattr(stt.GroqTranscriber, "transcribe",
                        lambda self, data, filename="x": "person: Arjun; int: fountain pens")
    c, h = client(tmp_path)
    r = c.post("/notes/audio", files={"file": ("v.ogg", io.BytesIO(b"OGGDATA"))},
               headers=h)
    assert r.status_code == 200
    j = r.json()
    assert j["transcript"].startswith("person: Arjun")
    assert j["facts"][0]["text"] == "fountain pens"


def test_media_attach_and_retrieve(tmp_path):
    c, h = client(tmp_path)
    c.post("/notes", json={"text": "person: Arjun; int: fountain pens"}, headers=h)
    r = c.post("/media", data={"person": "Arjun", "tg_file_id": "TGF1",
                               "caption": "Arjun at gym"},
               files={"file": ("a.jpg", io.BytesIO(b"\xff\xd8JPEG"))},
               headers=h)
    assert r.status_code == 200 and r.json()["person"] == "Arjun"
    # no duplicate person created
    assert len(c.get("/people", headers=h).json()["people"]) == 1

    r = c.get("/media/Arjun", headers=h)
    m = r.json()["media"][0]
    assert m["tg_file_id"] == "TGF1"
    f = c.get(m["url"], headers=h)
    assert f.status_code == 200 and f.content.startswith(b"\xff\xd8")

    assert c.get("/media/Nobody", headers=h).status_code == 404


def test_media_alias_resolution(tmp_path):
    c, h = client(tmp_path)
    c.post("/notes", json={"text": "person: Arjun; alias: AJ; int: gym at 6am"},
           headers=h)
    r = c.post("/media", data={"person": "AJ"},
               files={"file": ("a.jpg", io.BytesIO(b"IMG"))},
               headers=h)
    assert r.json()["person"] == "Arjun"       # resolved via alias, not new person
    assert c.get("/media/Arjun", headers=h).status_code == 200


def test_self_media_uses_reserved_self_entity(tmp_path):
    """SELF references never create a literal `me` entity for media."""
    c, h = client(tmp_path)
    r = c.post("/media", data={"person": "myself", "caption": "selfie"},
               files={"file": ("selfie.jpg", io.BytesIO(b"SELFIE"))},
               headers=h)
    assert r.status_code == 200
    assert r.json()["person"] == "me"
    assert r.json()["person_id"] == 0
    assert c.get("/people", headers=h).json()["people"] == []

    photos = c.get("/media/my", headers=h)
    assert photos.status_code == 200
    assert photos.json()["person"] == "me"
    assert c.get(photos.json()["media"][0]["url"], headers=h).content == b"SELFIE"


def test_bot_self_photo_caption_targets_user(monkeypatch):
    """Natural self-photo captions are converted before the media API call."""
    import secondbrain.telegram_bot as tb
    from secondbrain.config import Config
    from secondbrain.telegram_bot import Bot

    captured = {}
    bot = Bot(Config())
    monkeypatch.setattr(bot, "_tg_file", lambda _: b"IMAGE")

    def fake_multipart(url, fields, files, headers=None):
        captured["url"] = url
        captured["fields"] = fields
        captured["headers"] = headers
        return {"person": "me"}

    monkeypatch.setattr(tb, "_http_multipart", fake_multipart)
    reply = bot.handle_photo("file-id", "This is a picture of me (Ameer)", 42)

    assert reply == "📷 photo attached to me"
    assert captured["fields"]["person"] == "user"
    assert captured["headers"]["X-Telegram-User-Id"] == "42"


def test_media_isolated_across_tenants(tmp_path):
    c, _ = client(tmp_path)
    ha, hb = tenant_headers(1), tenant_headers(2)
    c.post("/notes", json={"text": "person: Arjun; int: pens"}, headers=ha)
    r = c.post("/media", data={"person": "Arjun", "tg_file_id": "A1"},
               files={"file": ("a.jpg", io.BytesIO(b"AAA"))}, headers=ha)
    mid = r.json()["media_id"]
    assert c.get(f"/media/file/{mid}", headers=hb).status_code == 404
    assert c.get("/media/Arjun", headers=hb).status_code == 404
    assert c.get(f"/media/file/{mid}", headers=ha).status_code == 200


def test_photo_ask_parsing():
    """Photo detection moved from the bot's regex into the intent classifier."""
    from secondbrain.intent import PHOTO, RuleIntentClassifier
    c = RuleIntentClassifier()
    assert c.classify("show me picture of arjun") == Intent(
        PHOTO, "show me picture of arjun", "arjun")
    assert c.classify("photo of Meera").person == "Meera"
    assert c.classify("show my photo") == Intent(
        PHOTO, "show my photo", "user")
    assert c.classify("show me my photos") == Intent(
        PHOTO, "show me my photos", "user")
    assert c.classify("show a photo of myself") == Intent(
        PHOTO, "show a photo of myself", "myself")
    assert c.classify("met arjun at gym").kind != PHOTO
