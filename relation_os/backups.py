"""Scheduled backups: `db.backup` on a clock, keeping the newest few.

Runs inside the server process (`server.main`), so a deployment needs no cron
and the schedule cannot be forgotten in a second place. It is a reader of the
file, never a second writer (invariant 5): SQLite's online backup copies one
read snapshot while requests go on.

The files themselves are the schedule's only state: when the last one was made
is in its name, so a restarted server neither skips a day nor makes a copy at
every start. Only files this wrote are ever removed — `<db>-<UTC>-auto.db` —
never a copy made by hand (`relation-os backup`) or before a migration.
"""
from __future__ import annotations

import calendar
import logging
import os
import re
import threading
import time

from . import db

logger = logging.getLogger(__name__)

TAG = "auto"
RETRY_S = 3600.0          # after a failed copy (a full disk, an unmounted dir)


class BackupSchedule:
    """A copy of `db_path` every `every_s` seconds, the newest `keep` kept."""

    def __init__(self, db_path: str, every_s: float, keep: int,
                 folder: str | None = None, clock=time.time):
        self.db_path, self.every_s, self.keep = db_path, every_s, keep
        self.clock = clock
        sample = db.backup_path(db_path, TAG, folder)
        self.folder = os.path.dirname(sample)
        stem = os.path.basename(db.backup_path(db_path, "", folder))[:-len("-00000000T000000Z.db")]
        self._mine = re.compile(
            rf"{re.escape(stem)}-(\d{{8}}T\d{{6}}Z)-{TAG}\.db")
        self._stop = threading.Event()

    def copies(self) -> list[tuple[float, str]]:
        """(when, path) of the scheduled copies there are, newest first."""
        try:
            names = os.listdir(self.folder)
        except FileNotFoundError:
            return []
        found = [(m[1], n) for n in names if (m := self._mine.fullmatch(n))]
        out = []
        for stamp, name in found:
            try:
                at = calendar.timegm(time.strptime(stamp, "%Y%m%dT%H%M%SZ"))
            except ValueError:
                continue
            out.append((float(at), os.path.join(self.folder, name)))
        return sorted(out, reverse=True)

    def due_in(self) -> float:
        """Seconds until the next copy; 0 = now. One stamped in the future (the
        clock was set back) counts as made now, so it never blocks the rest."""
        made = self.copies()
        if not made:
            return 0.0
        return max(0.0, self.every_s - max(0.0, self.clock() - made[0][0]))

    def run(self) -> db.Backup:
        """One copy, then the oldest beyond `keep` go. The new one is written
        and checked first: a failure never costs an old copy."""
        made = db.backup(self.db_path, db.backup_path(self.db_path, TAG, self.folder))
        for _, path in self.copies()[self.keep:]:
            os.remove(path)
        return made

    def _loop(self) -> None:
        wait = self.due_in()
        while not self._stop.wait(wait):
            try:
                made = self.run()
                logger.info("backed up to %s (%d bytes)", made.path, made.size)
                wait = self.every_s
            except Exception:                                     # noqa: BLE001
                logger.exception("scheduled backup failed; trying again in an hour")
                wait = min(RETRY_S, self.every_s)

    def start(self) -> "BackupSchedule":
        threading.Thread(target=self._loop, name="backups", daemon=True).start()
        return self

    def stop(self) -> None:
        self._stop.set()
