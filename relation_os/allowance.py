"""How much of the language model one user may use in a day.

Every model call the server makes goes through `llm.post`, and every call costs
the operator money. An `Allowance` is what `post` asks before each call made
for a user, and tells after it (`llm.metered`): tokens, as the provider counts
them, so a long message weighs more than a short one and the setting
(`limits.model_tokens_per_day`) times the provider's price IS the most one user
can cost in a day. A call is refused only once the day is already spent, so a
day may end over by the calls that were under way — never by more.

The day is the UTC one, on purpose: a day in the user's own timezone would
start afresh with every /timezone.

Spent is a `ProviderError`: the model gave no answer and there will be one
later. So nothing was written (model calls run before any write), what only
decorates an answer (a suggested opener, a greeting) is left out as in an
outage, and clients that keep a message for a busy model keep it here too.
"""
from __future__ import annotations

import datetime as _dt
import logging
import math
import time

from . import db
from .llm import ProviderError

DAY_S = 86400
log = logging.getLogger(__name__)


class AllowanceSpent(ProviderError):
    """This user has used today's model calls (the server's 429)."""

    def __init__(self, seconds_left: float):
        hours = math.ceil(seconds_left / 3600)
        super().__init__(
            "You have used up today's AI allowance — it starts again in "
            + ("less than an hour" if hours <= 1 else f"{hours} hours"),
            retry_after=seconds_left)


class Allowance:
    """The deployment's daily limit, kept on each tenant's row. `lock` guards
    the shared connection; it is held for one read or one write, never for a
    call."""

    def __init__(self, con, lock, tokens_per_day: int, clock=time.time):
        self._con, self._lock, self.clock = con, lock, clock
        self.tokens_per_day = tokens_per_day

    def of(self, identity: db.Identity) -> "Meter | None":
        """What `llm.metered` takes for this user; None = no limit is set."""
        return Meter(self, identity) if self.tokens_per_day else None

    def today(self) -> str:
        return _dt.datetime.fromtimestamp(self.clock(), _dt.timezone.utc).date().isoformat()

    def used(self, identity: db.Identity) -> int:
        with self._lock:
            return db.model_tokens(self._con, identity, self.today())

    def add(self, identity: db.Identity, tokens: int) -> None:
        with self._lock:
            db.add_model_tokens(self._con, identity, self.today(), tokens)

    def left_s(self) -> float:
        """Seconds until the next day begins."""
        return DAY_S - self.clock() % DAY_S


class Meter:
    """One user's side of the allowance (`llm.Meter`)."""

    def __init__(self, allowance: Allowance, identity: db.Identity):
        self._allowance, self._identity = allowance, identity

    def admit(self) -> None:
        used = self._allowance.used(self._identity)
        if used >= self._allowance.tokens_per_day:
            log.warning("model allowance spent: %d of %d tokens today", used,
                        self._allowance.tokens_per_day)
            raise AllowanceSpent(self._allowance.left_s())

    def spend(self, tokens: int) -> None:
        self._allowance.add(self._identity, tokens)
