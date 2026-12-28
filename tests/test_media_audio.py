import io

from fastapi.testclient import TestClient

from relation_os.config import Config
from relation_os.intent import Intent
from relation_os.server import create_app
from tests.conftest import JPEG, tenant_headers


def client(tmp_path, monkeypatch=None):
    cfg = Config(db_path=str(tmp_path / "t.db"), media_dir=str(tmp_path / "media"))
    app = create_app(cfg)
    return TestClient(app), tenant_headers()


def test_audio_note_transcribe_and_ingest(tmp_path, monkeypatch):
    import relation_os.stt as stt
    monkeypatch.setattr(stt.GroqTranscriber, "transcribe",
                        lambda self, data, filename="x": "person: Arjun; int: fountain pens")
    c, h = client(tmp_path)
    r = c.post("/v1/notes/audio", files={"file": ("v.ogg", io.BytesIO(b"OGGDATA"))},
               headers=h)
    assert r.status_code == 200
    j = r.json()
    assert j["transcript"].startswith("person: Arjun")
    assert j["facts"][0]["text"] == "fountain pens"


def test_media_attach_and_retrieve(tmp_path):
    c, h = client(tmp_path)
    c.post("/v1/notes", json={"text": "person: Arjun; int: fountain pens"}, headers=h)
    r = c.post("/v1/media", data={"person": "Arjun", "tg_file_id": "TGF1",
                               "caption": "Arjun at gym"},
               files={"file": ("a.jpg", io.BytesIO(JPEG))},
               headers=h)
    assert r.status_code == 200 and r.json()["person"] == "Arjun"
    # no duplicate person created
    assert len(c.get("/v1/entities", headers=h).json()["entities"]) == 1

    r = c.get("/v1/media/Arjun", headers=h)
    m = r.json()["media"][0]
    assert m["tg_file_id"] == "TGF1"
    f = c.get(m["url"], headers=h)
    assert f.status_code == 200 and f.content.startswith(b"\xff\xd8")

    assert c.get("/v1/media/Nobody", headers=h).status_code == 404


def test_media_alias_resolution(tmp_path):
    c, h = client(tmp_path)
    c.post("/v1/notes", json={"text": "person: Arjun; alias: AJ; int: gym at 6am"},
           headers=h)
    r = c.post("/v1/media", data={"person": "AJ"},
               files={"file": ("a.jpg", io.BytesIO(JPEG))},
               headers=h)
    assert r.json()["person"] == "Arjun"       # resolved via alias, not new person
    assert c.get("/v1/media/Arjun", headers=h).status_code == 200


def test_self_media_uses_reserved_self_entity(tmp_path):
    """SELF references never create a literal `me` entity for media."""
    c, h = client(tmp_path)
    r = c.post("/v1/media", data={"person": "myself", "caption": "selfie"},
               files={"file": ("selfie.jpg", io.BytesIO(JPEG + b"SELFIE"))},
               headers=h)
    assert r.status_code == 200
    assert r.json()["person"] == "me"
    assert r.json()["entity_id"] == 0
    assert c.get("/v1/entities", headers=h).json()["entities"] == []

    photos = c.get("/v1/media/my", headers=h)
    assert photos.status_code == 200
    assert photos.json()["person"] == "me"
    assert c.get(photos.json()["media"][0]["url"], headers=h).content == JPEG + b"SELFIE"


def test_bot_self_photo_caption_targets_user(monkeypatch):
    """Natural self-photo captions are converted before the media API call."""
    import relation_os.telegram_bot as tb
    from relation_os.config import Config
    from relation_os.telegram_bot import Bot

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
    assert captured["headers"]["X-User-Id"] == "telegram:42"


def test_media_isolated_across_tenants(tmp_path):
    c, _ = client(tmp_path)
    ha, hb = tenant_headers(1), tenant_headers(2)
    c.post("/v1/notes", json={"text": "person: Arjun; int: pens"}, headers=ha)
    r = c.post("/v1/media", data={"person": "Arjun", "tg_file_id": "A1"},
               files={"file": ("a.jpg", io.BytesIO(JPEG))}, headers=ha)
    mid = r.json()["media_id"]
    assert c.get(f"/v1/media/file/{mid}", headers=hb).status_code == 404
    assert c.get("/v1/media/Arjun", headers=hb).status_code == 404
    assert c.get(f"/v1/media/file/{mid}", headers=ha).status_code == 200


def test_photo_ask_parsing():
    """Photo detection moved from the bot's regex into the intent classifier."""
    from relation_os.intent import PHOTO, RuleIntentClassifier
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
