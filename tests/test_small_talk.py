"""Small talk that teaches: "hi" gets a friendly reply carrying ONE tip.

WHAT is taught is deterministic — a feature this user has not met yet first
(`Engine.small_talk_state` → `answer.pick_lesson`), examples naming someone they
actually know; the model only phrases it (`answer.SmallTalk`), outside the DB
lock, and code checks the phrasing kept the command or example to copy.
"""
from __future__ import annotations

import datetime as dt
import random

from fastapi.testclient import TestClient

from relation_os import config as cfg_mod
from relation_os.answer import SMALL_TALK_LESSONS, SmallTalk, pick_lesson
from relation_os.config import ChatConfig, Config, ServerConfig
from relation_os.server import create_app
from tests.conftest import make_engine

H = {"X-User-Id": "telegram:7"}
NEW = {"name": None, "person": None, "has_people": False, "has_touch": False,
       "has_rhythm": False, "open_questions": 0}
SEASONED = {"name": "Ameer", "person": "Meera", "has_people": True,
            "has_touch": True, "has_rhythm": True, "open_questions": 0}


class _LLM:
    def __init__(self, answer="", error=None):
        self.answer, self.error, self.prompts = answer, error, []

    def complete(self, prompt, max_tokens=1000, temperature=0.2, json_mode=False):
        self.prompts.append(prompt)
        if self.error:
            raise self.error
        return self.answer


# ------------------------------------------------------- what is taught

def test_a_new_user_is_taught_to_tell_me_about_someone():
    for seed in range(20):
        lesson, tip, must = pick_lesson(NEW, random.Random(seed))
        assert lesson.key == "first_person" and must in tip


def test_unmet_features_come_first_and_name_someone_they_know():
    state = {**NEW, "has_people": True, "person": "Meera"}
    seen = {pick_lesson(state, random.Random(s))[0].key for s in range(40)}
    assert seen == {"touch", "rhythm"}                 # the gaps, nothing else
    lesson, tip, must = pick_lesson({**state, "has_touch": True},
                                    random.Random(0))
    assert lesson.key == "rhythm" and must == "/every Meera 1m" and must in tip


def test_waiting_questions_are_a_lesson_with_their_count():
    lesson, tip, _ = pick_lesson({**SEASONED, "open_questions": 2},
                                 random.Random(0))
    assert lesson.key == "review" and "2 quick questions about" in tip
    _, tip, _ = pick_lesson({**SEASONED, "open_questions": 1}, random.Random(0))
    assert "1 quick question about" in tip


def test_a_seasoned_user_gets_a_varied_tip_from_the_pool():
    seen = {pick_lesson(SEASONED, random.Random(s))[0].key for s in range(200)}
    pool = {ls.key for ls in SMALL_TALK_LESSONS if ls.when is None}
    assert seen == pool and len(pool) >= 6
    for s in range(50):
        _, tip, must = pick_lesson(SEASONED, random.Random(s))
        assert "{" not in tip and must in tip              # every slot filled


# ------------------------------------------------------- how it is phrased

def test_the_model_phrases_in_their_tone_with_their_name():
    llm = _LLM("Hey Ameer, all good here! Send \"/brief Meera\" before you meet her.")
    out = SmallTalk(llm)("hey whatsapp", SEASONED,
                         'Before you meet someone, send "/brief Meera" ...',
                         "/brief Meera")
    assert out.startswith("Hey Ameer") and "\n" not in out
    assert "Their name is Ameer." in llm.prompts[0]
    assert '"hey whatsapp"' in llm.prompts[0] and "/brief Meera" in llm.prompts[0]
    # live: "Claim to know nothing else" was read literally — the model told a
    # user with people "I don't know anything about your people yet"
    assert "know nothing" not in llm.prompts[0]
    assert "Say nothing else about them" in llm.prompts[0]


def test_a_phrasing_that_lost_the_lesson_gets_the_tip_verbatim():
    tip = 'Curious what I know about you? Send "/me".'
    out = SmallTalk(_LLM("Hello! Lovely to hear from you."))("hi", NEW, tip, "/me")
    assert out == "Hello! Lovely to hear from you.\n\n" + tip


def test_a_provider_failure_or_empty_answer_is_none():
    assert SmallTalk(_LLM(error=RuntimeError("503")))("hi", NEW, "t", "t") is None
    assert SmallTalk(_LLM("```\n```"))("hi", NEW, "t", "t") is None


def test_the_builder_is_on_by_default_but_needs_a_model():
    assert cfg_mod.build_small_talk(Config()) is None              # provider: rule
    on = Config(llm=cfg_mod.LLMConfig(provider="groq", groq_api_key="k"))
    assert isinstance(cfg_mod.build_small_talk(on), SmallTalk)
    on.chat = ChatConfig(small_talk=False)
    assert cfg_mod.build_small_talk(on) is None


# ------------------------------------------------------- the user's state

def test_state_reads_your_name_the_person_you_last_talked_to_and_your_gaps():
    e = make_engine()
    assert e.small_talk_state() == {**NEW}
    e.add_alias_explicit("me", "Ameer")
    e.ingest("person: Arjun; int: chess")
    e.ingest("person: Meera; int: kites")
    st = e.small_talk_state()
    assert (st["name"], st["person"], st["has_people"], st["has_touch"]) == (
        "Ameer", "Meera", True, False)                    # newest person
    yesterday = (e.today_date() - dt.timedelta(days=1)).isoformat()
    e.ingest(f"person: Arjun; call: @{yesterday}")
    e.set_cadence(e.resolve_lookup("Arjun")[1], 30)
    st = e.small_talk_state()
    assert (st["person"], st["has_touch"], st["has_rhythm"]) == (
        "Arjun", True, True)                              # whom you last called


def test_state_reads_are_index_seeks_not_tenant_scans():
    e = make_engine()
    plans = {sql: " ".join(r[-1] for r in e.con.execute("EXPLAIN QUERY PLAN " + sql,
                                                        args))
             for sql, args in [
                 ("SELECT name FROM alias WHERE entity_id=? AND +tenant_id=? "
                  "ORDER BY rowid", (1, 1)),
                 ("SELECT canonical_name FROM entity WHERE tenant_id=? "
                  "AND kind='person' ORDER BY id DESC LIMIT 1", (1,)),
                 ("SELECT 1 FROM entity WHERE tenant_id=? "
                  "AND touch_every_days IS NOT NULL LIMIT 1", (1,))]}
    assert all("USING" in p and "SCAN alias " not in p for p in plans.values())
    assert "entity_cadence" in list(plans.values())[2]


# ------------------------------------------------------- end to end

def _client(tmp_path, monkeypatch, llm=None, holder=None, **cfg):
    if llm is not None:
        class _Checked(SmallTalk):
            def __call__(self, *a):
                assert not holder["lock"].locked(), "phrased under the DB lock"
                return super().__call__(*a)
        monkeypatch.setattr(cfg_mod, "build_small_talk", lambda c: _Checked(llm))
    app = create_app(Config(db_path=str(tmp_path / "t.db"), server=ServerConfig(),
                            **cfg))
    if holder is not None:
        holder["lock"] = app.state.lock
    return TestClient(app, raise_server_exceptions=False)


def test_hi_without_a_model_answers_with_the_tip_itself(tmp_path, monkeypatch):
    c = _client(tmp_path, monkeypatch)
    r = c.post("/v1/message", json={"text": "hi"}, headers=H).json()
    assert r["intent"] == "chitchat" and r["lesson"] == "first_person"
    assert "Arjun is my college friend" in r["reply"]
    assert c.get("/v1/export", headers=H).json()["notes"] == []   # nothing saved


def test_hi_with_a_model_is_phrased_outside_the_lock(tmp_path, monkeypatch):
    llm, holder = _LLM("Hi there! Tell me about someone — like \"Arjun is my "
                       "college friend, he works at Zoho\"."), {}
    c = _client(tmp_path, monkeypatch, llm, holder)
    r = c.post("/v1/message", json={"text": "hi"}, headers=H).json()
    assert r["reply"].startswith("Hi there!") and len(llm.prompts) == 1


def test_small_talk_off_keeps_the_plain_greeting(tmp_path, monkeypatch):
    c = _client(tmp_path, monkeypatch, chat=ChatConfig(small_talk=False))
    r = c.post("/v1/message", json={"text": "hi"}, headers=H).json()
    assert r == {"intent": "chitchat"}
