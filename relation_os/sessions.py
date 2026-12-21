"""App sign-in sessions — the one owner of the `auth_session` table (migration 15).

An app signs in once with an identity provider (auth.OIDCVerifier) and from
then on carries a session of THIS server's:

  access token   `Authorization: Bearer rosa_…`, ACCESS_TTL_S (15 min) —
                 what every request sends; one index seek to check;
  refresh token  `rosr_…`, traded at POST /v1/auth/refresh for a fresh pair;
                 it ROTATES — each use issues a new one and retires the old.
                 Presenting a retired refresh token again means two holders
                 have it (a stolen copy, or the app's own after a thief used
                 it), so the session ends at once (OAuth 2.0 Security BCP
                 §4.14.2: refresh-token rotation with reuse detection). An
                 unused session lapses after REFRESH_TTL_S.

Only SHA-256 hashes are stored. A session names the identity it signed in as,
never a tenant: account linking moves the identity (db.move_identities) and
its sessions follow. Ending one (sign-out, revoke from another device, the
bot's /devices) deletes the row — sessions are account state, not history.

Account linking rides a session: `start_link` puts one short-lived code on
it (LINK_TTL_S, one at a time, hashed), another client that already knows
who its user is — the bot, which Telegram vouches for — reads it back with
`link_session` and completes the link; `end_link` spends it.

Pure SQL over one connection; callers hold the server's lock (invariant 16:
the network half of a sign-in, verifying the ID token, happens before).
"""
from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass

from . import auth
from .db import Identity

ACCESS_TTL_S = 15 * 60
REFRESH_TTL_S = 60 * 86400           # idle lifetime: each refresh renews it
LINK_TTL_S = 10 * 60
MAX_SESSIONS = 20                    # per identity; signing in past it ends the stalest
MAX_DEVICE = 64


@dataclass(frozen=True)
class Session:
    """A signed-in device as the API shows it — never its secrets."""
    id: int
    identity: Identity
    device: str
    created_at: float
    refreshed_at: float

    def public(self, current: int | None = None) -> dict:
        return {"id": self.id, "provider": self.identity.provider,
                "device": self.device, "created_at": self.created_at,
                "last_active_at": self.refreshed_at,
                "current": self.id == current}


@dataclass(frozen=True)
class Tokens:
    """What a sign-in or a refresh hands the app — the only time the secrets
    exist outside the device."""
    session: Session
    access_token: str
    refresh_token: str

    def public(self) -> dict:
        return {"token_type": "Bearer", "session_id": self.session.id,
                "access_token": self.access_token, "expires_in": ACCESS_TTL_S,
                "refresh_token": self.refresh_token,
                "refresh_expires_in": REFRESH_TTL_S}


def clean_device(device) -> str:
    """A device label as the user will see it in a sessions list: printable,
    trimmed, at most MAX_DEVICE chars. ValueError otherwise."""
    if device is None:
        return ""
    if not isinstance(device, str) or not device.isprintable() \
            or len(device.strip()) > MAX_DEVICE:
        raise ValueError(f"device must be at most {MAX_DEVICE} printable characters")
    return device.strip()


_COLS = "id, provider, subject, device, created_at, refreshed_at"


def _session(row) -> Session:
    return Session(row["id"], Identity(row["provider"], row["subject"]),
                   row["device"], row["created_at"], row["refreshed_at"])


class SessionStore:
    def __init__(self, con: sqlite3.Connection, clock=None):
        self.con = con
        self.clock = clock or time.time

    # ---- signing in -------------------------------------------------------
    def create(self, identity: Identity, device: str = "") -> Tokens:
        """A new session for an identity that already reaches a tenant
        (db.ensure_tenant first). Lapsed sessions of the identity are swept,
        and past MAX_SESSIONS the stalest live one ends — repeated sign-ins
        cannot grow the table without bound."""
        now = self.clock()
        device = clean_device(device)
        con = self.con
        con.execute("DELETE FROM auth_session WHERE provider=? AND subject=? "
                    "AND refresh_expires<=?",
                    (identity.provider, identity.subject, now))
        con.execute(
            "DELETE FROM auth_session WHERE id IN (SELECT id FROM auth_session "
            "WHERE provider=? AND subject=? ORDER BY refreshed_at DESC, id DESC "
            "LIMIT -1 OFFSET ?)",
            (identity.provider, identity.subject, MAX_SESSIONS - 1))
        access, refresh = auth.new_secret(auth.ACCESS_PREFIX), \
            auth.new_secret(auth.REFRESH_PREFIX)
        sid = con.execute(
            "INSERT INTO auth_session(provider, subject, device, access_hash, "
            "access_expires, refresh_hash, refresh_expires, created_at, "
            "refreshed_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (identity.provider, identity.subject, device,
             auth.token_hash(access), now + ACCESS_TTL_S,
             auth.token_hash(refresh), now + REFRESH_TTL_S, now, now)).lastrowid
        con.commit()
        return Tokens(Session(sid, identity, device, now, now), access, refresh)

    def authenticate(self, access_token: str) -> Session | None:
        """The live session an access token belongs to, or None. One seek on
        the UNIQUE access_hash; nothing written (a request is not a refresh)."""
        if not access_token or not access_token.startswith(auth.ACCESS_PREFIX):
            return None
        row = self.con.execute(
            f"SELECT {_COLS}, access_expires FROM auth_session WHERE access_hash=?",
            (auth.token_hash(access_token),)).fetchone()
        if row is None or row["access_expires"] <= self.clock():
            return None
        return _session(row)

    def refresh(self, refresh_token: str) -> Tokens | None:
        """Rotate: a fresh access AND refresh token for a live refresh token,
        the old one retired. A retired one presented again ends its session
        (reuse = theft). None when refused."""
        if not refresh_token or not refresh_token.startswith(auth.REFRESH_PREFIX):
            return None
        now, h, con = self.clock(), auth.token_hash(refresh_token), self.con
        row = con.execute(f"SELECT {_COLS}, refresh_expires FROM auth_session "
                          f"WHERE refresh_hash=?", (h,)).fetchone()
        if row is None:
            reused = con.execute("SELECT id FROM auth_session "
                                 "WHERE prev_refresh_hash=?", (h,)).fetchone()
            if reused is not None:
                con.execute("DELETE FROM auth_session WHERE id=?", (reused["id"],))
                con.commit()
            return None
        if row["refresh_expires"] <= now:
            con.execute("DELETE FROM auth_session WHERE id=?", (row["id"],))
            con.commit()
            return None
        access, refresh = auth.new_secret(auth.ACCESS_PREFIX), \
            auth.new_secret(auth.REFRESH_PREFIX)
        con.execute(
            "UPDATE auth_session SET access_hash=?, access_expires=?, "
            "refresh_hash=?, prev_refresh_hash=?, refresh_expires=?, "
            "refreshed_at=? WHERE id=?",
            (auth.token_hash(access), now + ACCESS_TTL_S, auth.token_hash(refresh),
             h, now + REFRESH_TTL_S, now, row["id"]))
        con.commit()
        s = _session(row)
        return Tokens(Session(s.id, s.identity, s.device, s.created_at, now),
                      access, refresh)

    # ---- ending -------------------------------------------------------------
    def end(self, session_id: int) -> None:
        self.con.execute("DELETE FROM auth_session WHERE id=?", (session_id,))
        self.con.commit()

    def of_tenant(self, tenant_id: int) -> list[Session]:
        """Every live session of every identity reaching a tenant, most
        recently active first: the "your devices" list."""
        return [_session(r) for r in self.con.execute(
            f"SELECT s.id, s.provider, s.subject, s.device, s.created_at, "
            f"s.refreshed_at FROM tenant_identity i JOIN auth_session s "
            f"ON s.provider=i.provider AND s.subject=i.subject "
            f"WHERE i.tenant_id=? AND s.refresh_expires>? "
            f"ORDER BY s.refreshed_at DESC, s.id DESC",
            (tenant_id, self.clock()))]

    def end_of_tenant(self, tenant_id: int, session_id: int) -> bool:
        """Revoke one of a tenant's sessions (a lost phone). False when the
        id names no session of this tenant — another user's is not found."""
        cur = self.con.execute(
            "DELETE FROM auth_session WHERE id=? AND (provider, subject) IN "
            "(SELECT provider, subject FROM tenant_identity WHERE tenant_id=?)",
            (session_id, tenant_id))
        self.con.commit()
        return cur.rowcount == 1

    # ---- account linking ----------------------------------------------------
    def start_link(self, session_id: int) -> tuple[str, str]:
        """A fresh one-time link code on this session (replacing any earlier
        one): (code, match number). Only its hash is kept."""
        code = auth.new_link_code()
        self.con.execute(
            "UPDATE auth_session SET link_hash=?, link_expires=? WHERE id=?",
            (auth.token_hash(code), self.clock() + LINK_TTL_S, session_id))
        self.con.commit()
        return code, auth.match_number(code)

    def link_session(self, code: str) -> Session | None:
        """The live session a link code was issued on, or None (unknown,
        spent or expired). One seek on the UNIQUE link_hash; nothing spent."""
        if not code or not isinstance(code, str) or len(code) > 64:
            return None
        row = self.con.execute(
            f"SELECT {_COLS}, link_expires, refresh_expires FROM auth_session "
            f"WHERE link_hash=?", (auth.token_hash(code),)).fetchone()
        now = self.clock()
        if row is None or row["link_expires"] <= now \
                or row["refresh_expires"] <= now:
            return None
        return _session(row)

    def end_link(self, session_id: int) -> None:
        """Spend the session's link code (once the link is made, or refused
        for good)."""
        self.con.execute("UPDATE auth_session SET link_hash=NULL, "
                         "link_expires=NULL WHERE id=?", (session_id,))
        self.con.commit()
