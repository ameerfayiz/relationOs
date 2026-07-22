"""Phase 3.1: the long-poll loop dispatches to a worker pool, so one user's slow
request never blocks other users, while a single user's messages stay serialized
(never overlap) via a per-chat lock."""
import threading

import relation_os.telegram_bot as tb
from relation_os.config import Config


def _run_until_stop(bot):
    try:
        bot.run()
    except _Stop:
        pass


class _Stop(BaseException):
    pass


def test_different_chats_run_concurrently(monkeypatch):
    # Chat A's handler blocks until chat B's handler has run. If the loop were
    # sequential, A (dispatched first) would block forever and B would never run.
    started_a = threading.Event()
    release_a = threading.Event()
    b_done = threading.Event()
    polls = []

    def fake_route(self, chat, msg):
        if chat == 111:                       # A: block until B releases it
            started_a.set()
            assert release_a.wait(2), "chat B never ran — updates were serialized"
            return "A"
        assert started_a.wait(2)              # B: only after A is mid-flight
        b_done.set()
        release_a.set()
        return "B"

    def fake_http(method, url, payload=None, headers=None):
        if "getUpdates" in url:
            polls.append(1)
            if len(polls) > 1:
                raise _Stop()
            return {"result": [
                {"update_id": 1, "message": {"from": {"id": 1},
                                             "chat": {"id": 111}, "text": "a"}},
                {"update_id": 2, "message": {"from": {"id": 2},
                                             "chat": {"id": 222}, "text": "b"}},
            ]}
        raise AssertionError(url)

    monkeypatch.setattr(tb, "_http", fake_http)
    monkeypatch.setattr(tb.Bot, "route", fake_route)
    monkeypatch.setattr(tb.Bot, "send", lambda self, chat, text: None)
    _run_until_stop(tb.Bot(Config()))
    assert b_done.is_set()                    # B completed while A was blocked


def test_same_chat_is_serialized(monkeypatch):
    # Two updates for ONE chat must not run concurrently. Whichever handler
    # acquires the chat lock first blocks; the other cannot even enter route()
    # until it releases. (A plain Lock is not FIFO, so this asserts mutual
    # exclusion, not order.)
    entered: list[str] = []
    enter_lock = threading.Lock()
    first_blocking = threading.Event()
    release = threading.Event()
    second_entered = threading.Event()
    polls = []

    def fake_route(self, chat, msg):
        with enter_lock:
            entered.append(msg["text"])
            is_first = len(entered) == 1
        if is_first:
            first_blocking.set()
            assert release.wait(2)
        else:
            second_entered.set()
        return "ok"

    def fake_http(method, url, payload=None, headers=None):
        if "getUpdates" in url:
            polls.append(1)
            if len(polls) > 1:
                raise _Stop()
            return {"result": [
                {"update_id": 1, "message": {"from": {"id": 1},
                                             "chat": {"id": 777}, "text": "one"}},
                {"update_id": 2, "message": {"from": {"id": 1},
                                             "chat": {"id": 777}, "text": "two"}},
            ]}
        raise AssertionError(url)

    monkeypatch.setattr(tb, "_http", fake_http)
    monkeypatch.setattr(tb.Bot, "route", fake_route)
    monkeypatch.setattr(tb.Bot, "send", lambda self, chat, text: None)

    def release_after_check():
        first_blocking.wait(2)
        # the other update is blocked on the same chat lock -> cannot enter route
        assert not second_entered.wait(0.2), "same-chat updates ran concurrently"
        release.set()

    watcher = threading.Thread(target=release_after_check)
    watcher.start()
    _run_until_stop(tb.Bot(Config()))
    watcher.join(2)
    assert sorted(entered) == ["one", "two"]   # both handled, never overlapping
