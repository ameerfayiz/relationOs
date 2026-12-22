"""Scheduled backups (backups.BackupSchedule): on time, across restarts, only
its own files removed, and a real, restorable copy each time."""
import os
import time

import pytest
import yaml

from relation_os import config as cfg_mod
from relation_os import db
from relation_os.backups import BackupSchedule
from relation_os.engine import Engine
from relation_os.extract import RuleExtractor

DAY = 86400.0


@pytest.fixture
def life(tmp_path):
    path = str(tmp_path / "life.db")
    con = db.connect(path)
    e = Engine(con, RuleExtractor(), db.ensure_tenant(con, db.CLI_IDENTITY))
    e.ingest("person: Arjun; int: likes tea")
    return path, e


def _at(monkeypatch, now):
    """The clock the file names are stamped with."""
    real = time.gmtime
    monkeypatch.setattr(db.time, "gmtime", lambda *a: real(*(a or now)))


def test_a_month_of_days_keeps_the_newest_week(life, monkeypatch):
    path, e = life
    now = [1_800_000_000.0]
    _at(monkeypatch, now)
    s = BackupSchedule(path, DAY, 7, clock=lambda: now[0])
    assert s.due_in() == 0                      # none yet: now
    for day in range(30):
        e.ingest(f"person: Arjun; int: fact {day}")
        assert s.due_in() == 0
        s.run()
        assert s.due_in() == DAY
        now[0] += DAY
    kept = s.copies()
    assert len(kept) == 7 and kept[0][0] == now[0] - DAY
    con = db.open_readonly(kept[0][1])          # the newest holds everything
    assert con.execute("SELECT COUNT(*) FROM fact").fetchone()[0] == 31
    con.close()


def test_a_restart_neither_skips_nor_repeats(life, monkeypatch):
    path, _ = life
    now = [1_800_000_000.0]
    _at(monkeypatch, now)
    BackupSchedule(path, DAY, 7, clock=lambda: now[0]).run()
    now[0] += 5 * 3600
    assert BackupSchedule(path, DAY, 7, clock=lambda: now[0]).due_in() == DAY - 5 * 3600
    now[0] += 3 * DAY                           # the machine was off for days
    assert BackupSchedule(path, DAY, 7, clock=lambda: now[0]).due_in() == 0
    now[0] -= 30 * DAY                          # the clock was set back
    assert BackupSchedule(path, DAY, 7, clock=lambda: now[0]).due_in() == DAY


def test_only_its_own_files_are_ever_removed(life, monkeypatch, tmp_path):
    path, _ = life
    now = [1_800_000_000.0]
    _at(monkeypatch, now)
    s = BackupSchedule(path, DAY, 1, clock=lambda: now[0])
    os.makedirs(s.folder)
    others = ["life-20200101T000000Z.db", "life-20200101T000000Z-pre-v9.db",
              "life-20200101T000000Z-auto.db.partial", "notes.txt",
              "other-20200101T000000Z-auto.db", "life-99999999T999999Z-auto.db"]
    for name in others:
        open(os.path.join(s.folder, name), "w").close()
    for _ in range(3):
        s.run()
        now[0] += DAY
    assert sorted(os.listdir(s.folder)) == sorted(
        [*others, os.path.basename(s.copies()[0][1])])


def test_a_failed_copy_costs_no_old_one_and_is_tried_again(life, monkeypatch, caplog):
    path, _ = life
    s = BackupSchedule(path, DAY, 1)
    s.run()
    before = s.copies()
    waits, tries = [], []

    class Stop:
        def wait(self, seconds):
            waits.append(seconds)
            return len(waits) > 2

    def full(*a):
        tries.append(1)
        raise OSError("no space left on device")
    monkeypatch.setattr(db, "backup", full)
    s._stop = Stop()
    s._loop()
    assert len(tries) == 2 and waits[1:] == [3600, 3600]
    assert s.copies() == before and "no space left" in caplog.text


def test_the_thread_copies_while_the_server_writes(life):
    path, e = life
    s = BackupSchedule(path, DAY, 7).start()
    for i in range(500):
        e.ingest(f"person: Arjun; int: busy {i}")
        if s.copies():
            break
        time.sleep(0.01)
    s.stop()
    (_, copy), = s.copies()
    con = db.open_readonly(copy)
    assert con.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    con.close()


@pytest.mark.parametrize("bad", [
    {"every_hours": -1}, {"every_hours": "daily"}, {"every_hours": True},
    {"every_hours": float("nan")}, {"keep": 0}, {"keep": 1.5}])
def test_a_setting_that_would_never_back_up_fails_the_start(bad):
    cfg = cfg_mod.from_dict({"backup": bad})
    with pytest.raises(cfg_mod.ConfigError, match="backup"):
        cfg.backup.schedule("x.db")


def test_on_by_default_off_when_asked_and_elsewhere_when_told(tmp_path):
    s = cfg_mod.Config().backup.schedule(str(tmp_path / "a.db"))
    assert (s.every_s, s.keep, s.folder) == (DAY, 7, str(tmp_path / "backups"))
    assert cfg_mod.from_dict({"backup": {"every_hours": 0}}).backup.schedule("a.db") is None
    other = cfg_mod.from_dict({"backup": {"dir": str(tmp_path / "usb")}})
    assert other.backup.schedule("a.db").folder == str(tmp_path / "usb")


def test_the_server_starts_the_schedule(tmp_path, monkeypatch):
    import uvicorn

    from relation_os import server
    path = tmp_path / "c.yaml"
    path.write_text(yaml.safe_dump({
        "db": {"path": str(tmp_path / "s.db")},
        "server": {"internal_token": "x" * 32}}))
    started = []
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: None)
    monkeypatch.setattr(BackupSchedule, "start", lambda self: started.append(self.db_path))
    assert server.main(["--config", str(path)]) == 0
    assert started == [str(tmp_path / "s.db")]
