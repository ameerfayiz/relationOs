import io

from fastapi.testclient import TestClient

from secondbrain.config import Config
from secondbrain.intent import Intent
from secondbrain.server import create_app


def client(tmp_path, monkeypatch=None):
    cfg = Config(db_path=str(tmp_path / "t.db"), media_dir=str(tmp_path / "media"))
    app = create_app(cfg)
    return TestClient(app)


def test_audio_note_transcribe_and_ingest(tmp_path, monkeypatch):
    import secondbrain.stt as stt
    monkeypatch.setattr(stt.GroqTranscriber, "transcribe",
                        lambda self, data, filename="x": "person: Arjun; int: fountain pens")
    c = client(tmp_path)
    r = c.post("/notes/audio", files={"file": ("v.ogg", io.BytesIO(b"OGGDATA"))})
    assert r.status_code == 200
    j = r.json()
    assert j["transcript"].startswith("person: Arjun")
    assert j["facts"][0]["text"] == "fountain pens"


def test_media_attach_and_retrieve(tmp_path):
    c = client(tmp_path)
    c.post("/notes", json={"text": "person: Arjun; int: fountain pens"})
    r = c.post("/media", data={"person": "Arjun", "tg_file_id": "TGF1",
                               "caption": "Arjun at gym"},
               files={"file": ("a.jpg", io.BytesIO(b"\xff\xd8JPEG"))})
    assert r.status_code == 200 and r.json()["person"] == "Arjun"
    # no duplicate person created
    assert len(c.get("/people").json()["people"]) == 1

    r = c.get("/media/Arjun")
    m = r.json()["media"][0]
    assert m["tg_file_id"] == "TGF1"
    f = c.get(m["url"])
    assert f.status_code == 200 and f.content.startswith(b"\xff\xd8")

    assert c.get("/media/Nobody").status_code == 404


def test_media_alias_resolution(tmp_path):
    c = client(tmp_path)
    c.post("/notes", json={"text": "person: Arjun; alias: AJ; int: gym at 6am"})
    r = c.post("/media", data={"person": "AJ"},
               files={"file": ("a.jpg", io.BytesIO(b"IMG"))})
    assert r.json()["person"] == "Arjun"       # resolved via alias, not new person
    assert c.get("/media/Arjun").status_code == 200


def test_photo_ask_parsing():
    """Photo detection moved from the bot's regex into the intent classifier."""
    from secondbrain.intent import PHOTO, RuleIntentClassifier
    c = RuleIntentClassifier()
    assert c.classify("show me picture of arjun") == Intent(
        PHOTO, "show me picture of arjun", "arjun")
    assert c.classify("photo of Meera").person == "Meera"
    assert c.classify("met arjun at gym").kind != PHOTO
