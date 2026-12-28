"""HTTP API over the engine. One process owns the SQLite file; every
client (Telegram bot, future phone app, curl) goes through this.

  run the server:
  relation-os serve [--config config.yaml]

  Answer context and question are logged at INFO with their size.

Versioned: every endpoint lives under /v1 (API_PREFIX) except /health, the
unversioned ops probe. A breaking change to a route's shape is a /v2, never an
edit to /v1; FastAPI serves the contract at /openapi.json.

Idempotent writes: POST /notes, /notes/audio, /message, /correct,
/entities/{id}/touch and /circles/tag accept
  Idempotency-Key: <opaque request id, unique per user>
A request whose key already wrote something writes nothing and answers the
first answer with "replayed": true (a note's current receipt; a correction's
stored outcome) — so a client may retry a timed-out or dropped write safely.
Keys are kept on the note (forever, per tenant) with a fingerprint of the
request: the same key for a DIFFERENT request is a 422, never a replay.
Edits: /notes and /message take {"revises": "<key of the edited request>"};
the note that request wrote is retired (facts and edges flip stale, an open
question closes) and the new one records which note it revised.

Limits (config `limits`): each user has so many model tokens a day; a call past
them is a 429 with Retry-After and nothing written, while every read that needs
no model still answers. A request larger than it may be is a 413, unread.

Multi-tenant: every request carries exactly ONE credential (`_credentials`):
  the client's (the bot):
    X-Internal-Token: <server.internal_token>
    X-User-Id: <provider>:<subject>      e.g. telegram:12345, cli:local, web:<uuid>
  or a Telegram Mini App page's:
    Authorization: tma <initData>        (signed by Telegram with the bot token;
                                          names its own user: telegram:<id>)
  or an app's session (from POST /auth/sign-in):
    Authorization: Bearer <access token> (names the identity it signed in as)
Mixing them is a 400; neither a page nor an app reaches the bot-only push roster.
The provider is the client's identity namespace; the server auto-provisions a
tenant (+ SELF node) on an identity's first sight and scopes every Engine to
it. The internal tenant id never crosses the API. Clients never share graphs.

Endpoints (all under /v1):
  GET  /health                                   (unversioned)
  POST /message          {"text": "..."}        -> intent-classified + routed
  POST /notes            {"text": "..."}        -> saved facts + pending confirms
  POST /correct          {"text": "..."}        -> supersede wrong facts/edges
  GET  /notes?q=...[&limit=]                    -> search your own words
  POST /media            (multipart file + entity_id | person[, caption]) -> a photo of them
  GET  /media/{person}                          -> their photos (by id: on /facts' card)
  GET  /media/file/{media_id}                   -> the picture itself
  POST /forget-media/{media_id}                 -> take a photo back
  POST /forget/{fact_id}                        -> retract one fact by id
  POST /forget-edge/{edge_id}                   -> retract one edge by id
  POST /forget-entity/{entity_id}               -> forget someone or something whole
  PUT  /entities/{entity_id}/archived           -> put them away, or bring them back
  POST /confirm          {"dup_id": 2, "target_id": 1}
  GET  /ask?q=...&person=...&top=5
  GET  /brief/{person}
  GET  /slice/{person}
  GET  /entities?limit=50&offset=0[&q=ar&circle=<id>&view=name|recent|overdue]
                                                -> one page + total (limit caps at 100)
  GET  /facts[?person=X[&kind=group]|?entity_id=N][&limit=20&before=<fact id>]
                                                -> active facts with ids, newest first;
                                                   scoped: the person's card
  GET  /references                               -> notes still waiting on "which X?"
  GET  /graph[?person=X]                         -> nodes + active edges (with edge ids);
                                                     scoped to one person's connected
                                                     neighborhood, same as /facts
  POST /loops/{fact_id}/resolve  [{"series": true}] -> done (a repeating one: this time)
  POST /facts/{fact_id}/snooze   {"by": "1h"|"tomorrow"}  -> a reminder, moved
  POST /entities/{id}/touch      {"channel": "call", "date"?: "..."} -> a logged touch
  PUT  /entities/{id}/cadence    {"every_days": 30|null}  -> keep-in-touch rhythm
  POST /entities/{id}/snooze     {"days": 7}              -> no nudges about them for a while
  GET  /due-briefings                            -> what is due (a pure read)
  GET  /agenda[?start=YYYY-MM-DD&days=7]         -> every occurrence in the window (week view) + prev/next starts
  GET  /routines[?days=7]                        -> each repeating to-do, day by day: done/missed
  POST /due-briefings/claim                      -> what to push now, leased
                                                     (incl. a meeting 30 min before it starts)
                                                     + next_in: seconds until the next look
  PUT  /notifications/app        {"on": bool}    -> this user's phone takes their pushes first
  GET  /same-person[?limit=]                     -> pairs an import could not decide
  POST /same-person/{id}         {"same": bool}  -> merge them, or remember they are two
  GET  /recap[?days=7]                           -> the week as the graph kept it
  POST /notifications/ack        {"ids": [...]}  -> those pushes were delivered
  POST /circles/tag      {"members": [...], "circle": "college"} -> a circle (member_of edges);
                         member_ids / circle_id = whoever was tapped, never asked about
  POST /import/contacts  (multipart .csv/.vcf)  -> ADDS people
  POST /import/calendar  (multipart .ics)       -> attendees + one fact per meeting
  POST /import/chat      (multipart WhatsApp .txt[, partner, entity_id])
                                                -> the days you talked, as touches
  POST /import/graph     (multipart /export .json) -> REPLACES the graph
  POST /clear            {"confirm": "...", "scope": "graph"|"account"}
                                                -> erase the graph, or the whole account
  GET  /tenants/push-roster?provider=telegram    -> every subject of one provider (client token only)
  POST /auth/sign-in     {"provider": "google", "id_token": "...", "device"?: "Pixel 8"}
                                                -> an app session: access + refresh token
  POST /auth/refresh     {"refresh_token": "..."} -> a fresh pair (the old one is spent)
  POST /auth/sign-out                            -> end this app session (Bearer only)
  GET  /auth/sessions                            -> signed-in devices + linked sign-ins
  DELETE /auth/sessions/{id}                     -> sign one device out
  POST /auth/link                                -> a one-time code for the bot (Bearer only)
  POST /auth/link/confirm {"code": "...", "confirm": bool}
                                                -> from the other sign-in: preview, or link
  POST /auth/unlink      {"provider": "telegram"} -> detach that sign-in

The Mini App page itself is served at /app/ (unversioned, like /health).
"""
from __future__ import annotations

import concurrent.futures
import contextlib
import contextvars
import datetime as _dt
import functools
import hmac
import json
import logging
import math
import sys
import threading
import time
import zoneinfo
from typing import Annotated, Literal

from fastapi import (APIRouter, Depends, FastAPI, File, Form, Header,
                     HTTPException, Query, UploadFile)
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__
from . import auth
from . import config as cfg_mod
from . import db
from . import importer
from . import intent as intent_mod
from . import miniapp
from . import sessions as sessions_mod
from .sessions import Session, SessionStore, clean_device
from .allowance import Allowance, AllowanceSpent
from .answer import Synthesizer, pick_lesson
from .cli import slice_entity
from .engine import (AGENDA_MAX_DAYS, GRAPH_DEPTH, GRAPH_EDGES, GRAPH_MAX_EDGES, AccountConflict, RECAP_DAYS, ROUTINE_DAYS, ClientRequest, Engine,
                     IdempotencyConflict, check_client_key, headline)
from .extract import (KIND_WORDS, KINDS, ExtractionError, calendar_day, date_label,
                      relation_label)
from .llm import ProviderError, metered

TENANT_HEADER = "X-User-Id"        # <provider>:<subject> (db.Identity)
API_PREFIX = "/v1"
TOKEN_HEADER = "X-Internal-Token"
# A client's request id for a note-writing call: a retry with the same key
# replays the note the first attempt wrote instead of writing another.
IDEMPOTENCY_HEADER = "Idempotency-Key"
ENTITIES_PAGE = 50        # GET /entities default page size
ENTITIES_MAX_PAGE = 100   # ...and its hard ceiling, whatever the caller asks for
KNOWN_SHOWN = 5           # people a note that wrote nothing new is answered with
# The largest request that is not a file. A file route takes `limits.upload_mb`.
JSON_MAX_BYTES = 2**20
FACTS_MAX_PAGE = 100      # GET /facts?limit= ceiling (keyset pages)
PAGE_PATH = "/app"         # the Mini App page (telegram.webapp_url points here)
logger = logging.getLogger(__name__)


@functools.lru_cache(maxsize=1)
def _tz_index() -> dict[str, str]:
    """lower-cased IANA name -> canonical name.

    IANA zones are case-sensitive ('asia/kolkata' is not a zone), and nobody
    types exact case into a chat — so resolve case-insensitively and store the
    canonical spelling. available_timezones() scans the tz database, so cache it
    rather than paying for it on every request.
    """
    return {t.lower(): t for t in zoneinfo.available_timezones()}


def resolve_tz(raw: str) -> str | None:
    """User input -> canonical IANA name, or None if it isn't a real zone."""
    return _tz_index().get(raw.strip().lower())


# Every integer the API accepts (ids, offsets, page sizes) ends up bound into a
# SQLite INTEGER, which is 64-bit. A bare `int` admits more, and the overflow
# then surfaced as a 500 from inside a handler. Typing the boundary makes FastAPI
# answer 422 before any handler runs.
SqlInt = Annotated[int, Field(ge=-2**63, le=2**63 - 1)]


class NoteIn(BaseModel):
    text: str


class MessageIn(NoteIn):
    # The Idempotency-Key of an earlier request this one EDITS (a corrected
    # chat message): the note that request wrote is replaced, not kept beside
    # this one. Honored by /notes and /message; a key naming no note (the
    # original was a question) revises nothing.
    revises: str | None = None


class TouchIn(BaseModel):
    channel: str                       # extract.INTERACTIONS: met, call, message, ...
    # The day it happened (YYYY-MM-DD, the tenant's calendar); omitted = today.
    date: str | None = None


NOTES_PAGE = 10          # matches one /notes search answers with


class ResolveIn(BaseModel):
    series: bool = False        # a repeating loop: end the routine, not this one


class SnoozeIn(BaseModel):
    by: Literal["1h", "tomorrow"]


class CadenceIn(BaseModel):
    every_days: SqlInt | None          # null clears the rhythm


class TagIn(BaseModel):
    """People and a circle, each by name (resolved, asked about) or by id."""
    members: list[str] = Field([], max_length=50)
    member_ids: list[SqlInt] = Field([], max_length=50)
    circle: str | None = None
    circle_id: SqlInt | None = None


class QuietIn(BaseModel):
    days: SqlInt = 7


class AppPushIn(BaseModel):
    on: bool


class SamePersonIn(BaseModel):
    same: bool


class AckIn(BaseModel):
    ids: list[SqlInt] = Field(max_length=500)


class NameIn(BaseModel):
    name: str = Field(max_length=120)
    keep_old: bool = True            # the old name still finds them
    distinct: bool = False           # yes, another one of that name


class ArchivedIn(BaseModel):
    archived: bool


class ConfirmIn(BaseModel):
    dup_id: SqlInt
    target_id: SqlInt


class ReferenceSelectionIn(BaseModel):
    # None = "none of these": the mention names someone new, created on select.
    candidate_id: SqlInt | None = None


class TzIn(BaseModel):
    tz: str


class AliasIn(BaseModel):
    name: str        # existing entity: exact alias or "#<id>"
    alias: str       # the new spelling to teach


class SignInIn(BaseModel):
    provider: str = Field(max_length=32)         # a configured OIDC provider
    id_token: str = Field(max_length=auth.MAX_ID_TOKEN)
    device: str | None = Field(None, max_length=256)   # "Pixel 8" — shown in /devices


class RefreshIn(BaseModel):
    refresh_token: str = Field(max_length=256)


class LinkConfirmIn(BaseModel):
    code: str = Field(max_length=64)
    confirm: bool = False            # False: what would be linked; True: link it


class UnlinkIn(BaseModel):
    provider: str = Field(max_length=32)


class ClearIn(BaseModel):
    confirm: str
    # graph: forget everything, keep the account (identity, timezone).
    # account: forget the user too — identities, settings, photo files.
    scope: Literal["graph", "account"] = "graph"


# What POST /clear demands in its body. /import/graph at least has to be handed a
# valid dump; a wipe takes no payload at all, so without this an empty stray POST
# is enough to destroy a graph. Not security (the caller is already authenticated)
# — it makes the destructive call impossible to make by accident.
CLEAR_CONFIRM = "delete everything"

# The 409 for a request that raced an erase or restore of the same graph.
ERASED_IN_FLIGHT = ("your data was erased or restored while this request was "
                    "being handled — nothing was saved; send it again if you "
                    "still want it")


class _TxLock:
    """The DB lock, and the transaction boundary that goes with it.

    Every request shares ONE connection, so a handler that wrote and then raised
    used to leave its half-done write pending — and the NEXT request's commit,
    for any tenant, made it permanent (a refused self-merge erased an entity's
    aliases and edges exactly this way). Leaving the lock on an exception rolls
    back whatever the block did not commit; a block that committed is untouched.
    Same `locked()` surface as threading.Lock (tests/test_lock_hygiene.py).
    """

    def __init__(self, con):
        self._lock = threading.Lock()
        self._con = con

    def locked(self) -> bool:
        return self._lock.locked()

    def __enter__(self):
        self._lock.acquire()
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is not None and self._con.in_transaction:
                self._con.rollback()
        finally:
            self._lock.release()
        return False


class _Ahead:
    """Model work started before the request knows it needs it, so it overlaps
    the call that decides. `result()` is the work's own result or error; work
    no thread got to yet is done here instead of queued for. It is made for
    whoever this request is for, on whichever thread (`llm.metered`)."""

    def __init__(self, pool: concurrent.futures.Executor, work, *args):
        self._work = functools.partial(work, *args)
        self._future = pool.submit(contextvars.copy_context().run, self._work)

    def result(self):
        return self._work() if self._future.cancel() else self._future.result()

    def drop(self) -> None:
        """Not needed after all: not started if it has not, else ignored."""
        self._future.cancel()


class _PageFiles(StaticFiles):
    """The Mini App's files (`miniapp.STATIC_DIR`), each served with the page's
    security headers (`miniapp.PAGE_HEADERS`: no inline script, no foreign
    origins, framed by Telegram's web client only). Unversioned, like /health:
    a page is not an API contract — it speaks /v1 like any client."""

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers.update(miniapp.PAGE_HEADERS)
        return response


def create_app(cfg: cfg_mod.Config | None = None) -> FastAPI:
    cfg = cfg or cfg_mod.load()
    policy = cfg.briefing.policy()      # a bad hour fails the start
    # Space identity: re-embed every fact if the configured embedder differs from
    # what produced the stored vectors. Runs once at startup, before serving — a
    # mismatched store must never be queried (Phase 2). No-op when tags match.
    # The server is the one process that upgrades the schema: at startup, after
    # a backup, before serving anything (db.upgrade_file).
    store = cfg_mod.open_store(cfg, check_same_thread=False, upgrade=True)
    con, embedder, n_reembedded = store.con, store.embedder, store.reembedded
    # Stored push moments were computed under the timing rules in force then;
    # new rules (policy, release, the server's zone) mean every tenant is
    # looked at afresh on the next push cycle.
    db.reset_push_schedule(con, policy.fingerprint(cfg.briefing.within_days))
    extractor = cfg_mod.build_extractor(cfg)
    stt = cfg_mod.build_transcriber(cfg)
    llm = cfg_mod.build_llm(cfg)
    opener = cfg_mod.build_opener(cfg)  # None unless briefing.opener
    profile_writer = cfg_mod.build_profile_writer(cfg)  # None unless profile.summary
    small_talk = cfg_mod.build_small_talk(cfg)  # None without a model: tip only
    # How close a completion must be to an open loop for the receipt to offer
    # ticking it off: the embedder space's correction ASK threshold — the same
    # "related enough to ask the user" question, already per-embedder.
    loop_offer_min = cfg_mod.correction_thresholds(cfg)[1]
    classifier = cfg_mod.build_intent_classifier(cfg)
    guesser = cfg_mod.build_intent_guesser(cfg)  # None without a model
    # Model calls that overlap another (`_Ahead`): one per request at most, so
    # as many threads as FastAPI runs handlers on; idle ones are never started.
    ahead = concurrent.futures.ThreadPoolExecutor(40, thread_name_prefix="ahead")
    media = cfg_mod.build_media_store(cfg)
    lock = _TxLock(con)              # single SQLite conn: serialized + rolled back on error
    sessions = SessionStore(con)     # app sign-in sessions (auth_session)
    verifiers = cfg_mod.build_verifiers(cfg)   # app sign-in providers; {} = off
    limits = cfg.limits.check()      # a bad number fails the start
    allowance = Allowance(con, lock, limits.model_tokens_per_day)
    # Refused while it is still arriving, whoever sends it: nothing larger is
    # ever read, spooled or parsed. The form around a file is not the file.
    max_upload = limits.upload_mb * 2**20 + 2**16 if limits.upload_mb else sys.maxsize
    app = FastAPI(title="relationOs", version=__version__, max_body_size=JSON_MAX_BYTES)
    api = APIRouter(prefix=API_PREFIX)   # every route but the /health probe

    @app.exception_handler(ExtractionError)
    def _extraction_failed(request, exc: ExtractionError):
        """One boundary for every route that extracts (/notes, /message,
        /correct, /references/*/select all reach the extractor). Unparseable
        model output is not a server fault the user is helpless against — it is
        an over-long note, so answer 422 with the extractor's own user-facing
        sentence, never a 500."""
        return JSONResponse(status_code=422, content={"detail": str(exc)})

    @app.exception_handler(ProviderError)
    def _provider_failed(request, exc: ProviderError):
        """One boundary for every route that calls a model (extraction,
        synthesis, embedding, transcription). Those calls run before any
        write (invariant 16), so the request wrote nothing: a transient
        failure — overload, a rate limit, an unreachable provider — is a 503
        carrying the provider's own wait, which a client may retry with the
        same Idempotency-Key; a refused one (bad key, retired model) is the
        server's configuration, a 502. It used to escape as a 500, which the
        bot never retries."""
        logger.warning("model provider failed on %s: %s",
                       request.url.path, str(exc)[:200])
        if not exc.transient:
            return JSONResponse(status_code=502, content={
                "detail": "the language model refused the request — "
                          "the server's llm settings need a look"})
        wait = exc.retry_after
        return JSONResponse(
            status_code=503, content={
                "detail": "the language model is busy right now — "
                          "try again in a minute"},
            headers={"Retry-After": str(math.ceil(wait))} if wait else None)

    @app.exception_handler(AllowanceSpent)
    def _allowance_spent(request, exc: AllowanceSpent):
        """This user's own limit, not the provider's trouble: a 429 that says
        when it is over. Nothing was written — like any other call that got no
        answer — so a client may keep the message and send it again then."""
        return JSONResponse(
            status_code=429, content={"detail": str(exc)},
            headers={"Retry-After": str(math.ceil(exc.retry_after))})

    @app.exception_handler(IdempotencyConflict)
    def _key_reused(request, exc: IdempotencyConflict):
        """One boundary for every keyed route: a key reused for a different
        request is the client's error (422), never a replay of the first."""
        return JSONResponse(status_code=422,
                            content={"detail": f"{IDEMPOTENCY_HEADER}: {exc}"})

    # Uvicorn configures only its own loggers. Attach to the package's logger so
    # startup, request-size and model-call timing lines are visible in the
    # server terminal (user content only with server.log_prompts).
    package = logging.getLogger(__package__)
    if not package.handlers:
        _h = logging.StreamHandler()
        _h.setFormatter(logging.Formatter("%(levelname)s [%(name)s] %(message)s"))
        package.addHandler(_h)
    package.setLevel(logging.INFO)
    if store.upgrade and store.upgrade.applied:
        up = store.upgrade
        logger.info("database schema v%d -> v%d (%s); backup before upgrade: %s",
                    up.from_version, up.to_version, "; ".join(up.applied),
                    up.backup_path)
    if n_reembedded:
        logger.info("re-embedded %d fact vectors into %s space",
                    n_reembedded, embedder.tag)

    def _log_llm_input(operation: str, context: str, question: str) -> None:
        """Log the size of the dynamic answer input (never the static prompt
        instructions). Its CONTENT is a user's private graph, so it reaches
        the log only when the operator opts in (`server.log_prompts`)."""
        question_bytes = len(question.encode("utf-8"))
        context_bytes = len(context.encode("utf-8"))
        # Tokenization is provider/model-specific; four UTF-8 bytes per token is
        # deliberately labeled as an estimate rather than presenting it as exact.
        logger.info(
            "LLM input for %s: context=%d chars/%d bytes (~%d tokens); "
            "question=%d chars/%d bytes (~%d tokens)",
            operation, len(context), context_bytes, max(1, context_bytes // 4),
            len(question), question_bytes, max(1, question_bytes // 4))
        if cfg.server.log_prompts:
            logger.info("LLM input for %s:\nContext:\n%s\nQuestion:\n%s",
                        operation, context, question)

    def _require_internal(x_internal_token: str | None) -> None:
        """The caller is the bot (the holder of server.internal_token). Compared
        in constant time: `!=` leaks the matching prefix length through timing,
        which a hosted server hands to anyone who can measure its replies. An
        empty configured token is the dev opt-in `main()` allows only on a
        loopback bind (ServerConfig.startup_error)."""
        token = cfg.server.internal_token
        if token and not hmac.compare_digest(
                (x_internal_token or "").encode(), token.encode()):
            raise HTTPException(401, "invalid or missing internal token")

    def _credentials(
            x_user_id: str | None = Header(None, alias=TENANT_HEADER),
            x_internal_token: str | None = Header(None, alias=TOKEN_HEADER),
            authorization: str | None = Header(None),
    ) -> tuple[db.Identity, Session | None]:
        """THE credential check of every tenant route: who is calling,
        verified — and, for an app, which signed-in session it is.

        Exactly one of three credentials, never two, never mixed:
        - the client's (the bot): X-Internal-Token (constant time) + X-User-Id
          naming whose graph it acts for;
        - a Mini App page: `Authorization: tma <initData>`, signed by Telegram
          with the bot token (`miniapp.verify_init_data`);
        - an app: `Authorization: Bearer <access token>` of a session it got
          by signing in (`SessionStore.authenticate`: one index seek under the
          lock — the only credential this server issued itself, so the only
          one it must look up).
        The last two name their own user, so X-User-Id is refused beside them
        (a page or an app cannot claim another id), and so is the internal
        token (neither ever holds it; bot-only routes read that token alone,
        so neither can reach them). Writes nothing; the tenant is provisioned
        by `_require_tenant` under the lock."""
        scheme, _, credential = (authorization or "").partition(" ")
        scheme = scheme.lower()
        if scheme in (miniapp.AUTH_SCHEME, auth.BEARER):
            if x_internal_token is not None or x_user_id is not None:
                raise HTTPException(
                    400, f"Authorization: {scheme} carries its own identity — "
                    f"send it without {TOKEN_HEADER}/{TENANT_HEADER}")
            if scheme == auth.BEARER:
                session = _bearer(credential.strip())
                return session.identity, session
            try:
                return miniapp.verify_init_data(credential.strip(),
                                                cfg.telegram.bot_token), None
            except ValueError as exc:
                raise HTTPException(401, str(exc)) from None
        if authorization is not None:
            raise HTTPException(401, "unsupported Authorization scheme")
        _require_internal(x_internal_token)
        if not x_user_id or not str(x_user_id).strip():
            raise HTTPException(401, f"missing {TENANT_HEADER} header")
        try:
            return db.Identity.parse(x_user_id), None
        except ValueError as exc:
            raise HTTPException(400, f"{TENANT_HEADER}: {exc}") from None

    def _bearer(access_token: str) -> Session:
        with lock:
            session = sessions.authenticate(access_token)
        if session is None:
            raise HTTPException(
                401, "session expired or signed out — refresh it, or sign in again",
                headers={"WWW-Authenticate": "Bearer"})
        return session

    async def _caller(creds=Depends(_credentials)) -> db.Identity:
        """Whose graph this request is about — and whose allowance its model
        calls use. Async on purpose: only then is this the context the handler
        runs in (a sync dependency gets a thread's copy, and what it sets is
        gone). It awaits nothing and touches no lock."""
        metered.set(allowance.of(creds[0]))
        return creds[0]

    def _app_session(creds=Depends(_credentials)) -> Session:
        """A route that only an app's signed-in session may call (it acts on
        that session: start a link, sign out)."""
        if creds[1] is None:
            raise HTTPException(
                401, "this needs an app session (Authorization: Bearer …)",
                headers={"WWW-Authenticate": "Bearer"})
        return creds[1]

    CALLER = Depends(_caller)
    CREDENTIALS = Depends(_credentials)
    APP_SESSION = Depends(_app_session)

    def _require_tenant(identity: db.Identity) -> Engine:
        """Resolve/auto-provision the caller's tenant and return a scoped Engine.

        Must be called under `lock` (or by a route that then acquires the lock
        before using the returned Engine) — Engine holds the shared connection.
        """
        tid = db.ensure_tenant(con, identity)
        return Engine(con, extractor, tid, embedder=embedder, media=media)

    @contextlib.contextmanager
    def _relock(eng: Engine):
        """Re-enter the lock with an engine built in an EARLIER lock block. The
        lock was released meanwhile (network work, invariant 16) and another
        request may have rewritten this tenant wholesale — /clear, a restore,
        account deletion — so what the engine read (its SELF id, the ids it
        planned with, the tenant itself) may name nothing now. Writing then
        used to fail on a foreign key as a 500; it is a 409, nothing written."""
        with lock:
            if not eng.is_current():
                raise HTTPException(409, ERASED_IN_FLIGHT)
            yield

    @app.get("/health")
    def health():
        """Is it up, and does the database answer? Anyone may ask, so it says
        nothing else: how many users there are and whose model they talk to is
        the operator's business."""
        with lock:
            con.execute("SELECT 1 FROM tenant LIMIT 1").fetchone()
        return {"ok": True}

    def _reference_body(eng: Engine, ref) -> dict:
        """One parked question as every surface renders it: a /notes answer,
        a replay, the Review list."""
        return {
            "id": ref.id, "reference": ref.reference, "kind": ref.kind,
            "kind_word": KIND_WORDS.get(ref.kind),
            # A role phrase ("Disha's father") can only be answered with an
            # entity the graph already holds — offering "someone else" there
            # would create a person literally called "Disha's father".
            "allow_new": ref.allow_new,
            "candidates": [eng.describe_entity(pid) for pid in ref.candidate_ids],
            # Why the question is being asked, so the bot can phrase it: the
            # note explicitly introduced a new namesake, contradicts a one-value
            # relation the candidate holds (job change vs collision), or used a
            # pronoun with more than one recent person it could mean.
            "suspected_new": ref.suspected_new,
            "pronoun": ref.pronoun,
            "conflict": (None if ref.conflict is None else {
                "relation": ref.conflict["relation"],
                "existing": eng.describe_entity(ref.conflict["existing_id"]),
                "claimed": ref.conflict.get("claimed"),
            }),
        }

    def _note_response(eng: Engine, result: dict):
        """Render either a completed ingest or one pending reference choice.

        The write set is the FULL receipt of the note — facts (as before) plus
        the gifts, edges, contacts and declared aliases written under it — so a
        saved gift is never invisible (B6) and a fact-less save never reads as
        "saved 0 fact(s):" (B8). A parked note wrote nothing, so its set is empty.
        `loop_offers` = open loops a completion in it may have finished
        (`Engine.loops_done_by`) — offered, never closed: the client's tap
        goes to `POST /loops/{id}/resolve`.
        """
        nid = result["note_id"]
        writeset = eng.note_writeset(nid)
        confirms = [                           # describe_entity reads the DB
            {"mention": p.mention, "entity_id": p.entity_id,
             "p": round(p.p, 2), "dup_id": p.dup_id,
             "target": eng.describe_entity(p.entity_id),
             "dup": eng.describe_entity(p.dup_id)}
            for p in result["pending_confirms"]]
        ref = result["pending_reference"]
        references = [] if ref is None else [_reference_body(eng, ref)]
        # Completions are a write-time signal (never stored), so a replay
        # rebuilt from provenance offers nothing — its first answer did.
        offers = eng.loops_done_by(result.get("completions", ()), loop_offer_min)
        # A note that only says what is already on record wrote nothing, yet it
        # was understood: answer with who it was about, not "nothing to save".
        known = ([] if any(writeset.values()) else
                 [eng.describe_entity(i) for i in result.get("about", ())[:KNOWN_SHOWN]])
        return {"note_id": nid, **writeset, "known": known, "loop_offers": offers,
                "pending_confirms": confirms, "pending_references": references,
                # an edited message: the earlier note this one replaced
                "revises_note_id": result.get("revises_note_id"),
                "replayed": result.get("replayed", False)}

    def _touch_body(eng: Engine, touch: tuple[str, str] | None) -> dict | None:
        """A last touch as the API returns it, its distance precomputed in the
        tenant's calendar (invariant 11: no client subtracts dates)."""
        if touch is None or touch[0] is None:
            return None
        return {"date": touch[0], "channel": touch[1],
                "ago": eng.day_delta_phrase(touch[0])}

    def _profile_summary(eng: Engine, profile: dict) -> dict | None:
        """The grounded summary for your own card — three phases like every
        model call: the stored summary and the profile were read under the
        lock; phrasing (when `ProfileWriter.due`) runs outside it; the answer
        is saved under `_relock` only if the profile still digests the same
        (a note that landed meanwhile is phrased next time). A provider
        failure keeps the last summary: the card never fails for it."""
        sources = profile_writer.sources(profile)
        digest = profile_writer.digest(sources)
        with _relock(eng):
            stored = eng.profile_summary()
        if profile_writer.due(stored, digest, time.time()):
            _log_llm_input("profile", "\n".join(line for _, line in sources), "")
            sentences = profile_writer(sources)
            if sentences:
                with _relock(eng):
                    if profile_writer.digest(
                            profile_writer.sources(eng.profile())) == digest:
                        eng.save_profile_summary(digest, sentences)
                        stored = eng.profile_summary()
        return None if stored is None else {
            "sentences": stored["sentences"], "created_at": stored["created_at"]}

    def _replay(caller: db.Identity, idempotency_key, *request):
        """(engine, request, earlier result or None): the idempotency check every
        keyed route makes FIRST — before extraction, transcription or intent
        classification, so a retry costs no provider call. `request` is what is
        fingerprinted (route + payload): the same key for a different request is
        an IdempotencyConflict (422). Checked again under the write lock for a
        retry that raced the original."""
        with lock:
            eng = _require_tenant(caller)
            try:
                req = ClientRequest.of(idempotency_key, *request)
            except ValueError as exc:
                raise HTTPException(400, f"{IDEMPOTENCY_HEADER}: {exc}") from None
            return eng, req, eng.replay_note(req)

    def _revises(raw: str | None) -> str | None:
        try:
            return None if raw is None else check_client_key(raw)
        except ValueError as exc:
            raise HTTPException(422, f"revises: {exc}") from None

    def _replayed(eng: Engine, replay: dict) -> tuple[str, dict]:
        """(intent, body) of an earlier request's answer. A correction stored
        its receipt; a note's is rebuilt from its rows. Caller holds the lock."""
        if "receipt" in replay:
            return intent_mod.CORRECTION, {**replay["receipt"], "replayed": True}
        return intent_mod.NOTE, _note_response(eng, replay)

    def _save_note(eng: Engine, text: str, req: ClientRequest | None,
                   revises: str | None, begun: _Ahead | None = None,
                   ) -> tuple[str, dict]:
        # Extraction + embedding are network calls: OUTSIDE the lock, then
        # ingest the prepared note under it (invariant 16). `begun` = that
        # preparation, already under way.
        prepared = begun.result() if begun else eng.prepare_note(text)
        with _relock(eng):
            result = eng.defer_or_ingest(text, prepared=prepared, request=req,
                                         revises=revises)
            if result.get("replayed"):         # a retry that raced this one
                return _replayed(eng, result)
            return intent_mod.NOTE, _note_response(eng, result)

    @api.post("/notes")
    def add_note(
            body: MessageIn,
            caller: db.Identity = CALLER,
            idempotency_key: str | None = Header(None, alias=IDEMPOTENCY_HEADER),
    ):
        eng, req, replay = _replay(caller, idempotency_key,
                                   "notes", body.text, body.revises)
        revises = _revises(body.revises)  # after auth; nothing replays a 422
        if replay is not None:
            with _relock(eng):
                return _replayed(eng, replay)[1]
        return _save_note(eng, body.text, req, revises)[1]

    def _save_prepared(eng: Engine, prepared, req: ClientRequest | None) -> dict:
        """A note whose people were picked by id, written and answered like
        any note. Caller holds the lock; 404 when one of them was merged away
        or erased since it was prepared."""
        try:
            result = eng.defer_or_ingest(prepared.transcript,
                                         prepared=prepared, request=req)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from None
        return (_replayed(eng, result)[1] if result.get("replayed")
                else _note_response(eng, result))

    @api.post("/entities/{entity_id}/touch")
    def touch(
            entity_id: SqlInt, body: TouchIn,
            caller: db.Identity = CALLER,
            idempotency_key: str | None = Header(None, alias=IDEMPOTENCY_HEADER),
    ):
        """One tap — "I called / met / messaged them". Saved as the note that
        says it (`Engine.prepare_touch`): same write path, receipt and replay as
        /notes, with the person bound by id (no name resolution, no question)."""
        eng, req, replay = _replay(caller, idempotency_key,
                                   "touch", str(entity_id), body.channel, body.date)
        with _relock(eng):
            if replay is not None:
                return {**_replayed(eng, replay)[1],
                        "every_days": eng.cadence_of(entity_id)}
            try:
                name = eng.touch_subject(entity_id)
            except ValueError as exc:
                raise HTTPException(404, str(exc)) from None
        try:                                   # embedding: outside the lock
            prepared = eng.prepare_touch(entity_id, name, body.channel, body.date)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        with _relock(eng):
            body = _save_prepared(eng, prepared, req)
            # So the client can offer a rhythm to someone who has none.
            return {**body, "every_days": eng.cadence_of(entity_id)}

    @api.put("/entities/{entity_id}/name")
    def rename(
            entity_id: SqlInt, body: NameIn,
            caller: db.Identity = CALLER,
            idempotency_key: str | None = Header(None, alias=IDEMPOTENCY_HEADER),
    ):
        """Retype what someone or something is called (`Engine.rename_entity`).
        `renamed: false` + `candidates` = somebody else already is: join them
        (`POST /confirm`) or send it again with `distinct`."""
        eng, req, replay = _replay(caller, idempotency_key, "rename", str(entity_id),
                                   body.name, str(body.keep_old), str(body.distinct))
        with _relock(eng):
            # Again under the write lock: a retry may have raced the original.
            replay = replay or eng.replay_note(req)
            if replay is not None:
                return _replayed(eng, replay)[1]
            try:
                return {**eng.rename_entity(entity_id, body.name, body.keep_old,
                                            body.distinct, req), "replayed": False}
            except LookupError as exc:
                raise HTTPException(404, str(exc)) from None
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None

    @api.put("/entities/{entity_id}/archived")
    def archive(
            entity_id: SqlInt, body: ArchivedIn,
            caller: db.Identity = CALLER,
    ):
        """Put someone or something away, or bring it back
        (`Engine.archive_entity`): in no list and never brought up, still
        known by name. `GET /entities?view=archived` is the shelf."""
        with lock:
            eng = _require_tenant(caller)
            try:
                return eng.archive_entity(entity_id, body.archived)
            except LookupError as exc:
                raise HTTPException(404, str(exc)) from None

    @api.post("/circles/tag")
    def tag(
            body: TagIn,
            caller: db.Identity = CALLER,
            idempotency_key: str | None = Header(None, alias=IDEMPOTENCY_HEADER),
    ):
        """"Arjun and Meera are in my college circle" — the note that says it
        (`Engine.plan_circle`: a group + member_of edges, no model), so names
        resolve, ask ("which Arjun?") and answer exactly like any note's;
        whoever is picked by id is not asked about. A new circle or one there
        is already: the same request. A circle may then carry a rhythm (PUT
        /entities/{id}/cadence) that reaches every member. Out again: POST
        /forget-edge with the member's `edge_id` (GET /entities?circle=)."""
        eng, req, replay = _replay(caller, idempotency_key,
                                   "tag", body.model_dump_json())
        with _relock(eng):
            if replay is not None:
                return _replayed(eng, replay)[1]
            try:
                plan = eng.plan_circle(**body.model_dump())
            except LookupError as exc:
                raise HTTPException(404, str(exc)) from None
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
        prepared = eng.prepare_note(plan.transcript, extraction=plan.extraction,
                                    bindings=plan.bindings)
        with _relock(eng):
            return _save_prepared(eng, prepared, req)

    @api.post("/references/{reference_id}/select")
    def select_reference(
            reference_id: SqlInt, body: ReferenceSelectionIn,
            caller: db.Identity = CALLER,
    ):
        """Choose one existing entity for a held contextual reference."""
        # (a) short lock: validate the pending row, read the parked note.
        with lock:
            eng = _require_tenant(caller)
            try:
                parked = eng.parked_note(reference_id)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
        # (b) no lock: embed — and extract only for a row parked before the
        # extraction was kept (network either way).
        prepared = eng.prepare_note(*parked)
        # (c) lock: re-check status='pending' (inside select_reference), ingest.
        with _relock(eng):
            try:
                return _note_response(eng, eng.select_reference(
                    reference_id, body.candidate_id, prepared=prepared))
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc

    @api.post("/message")
    def message(
            body: MessageIn,
            caller: db.Identity = CALLER,
            idempotency_key: str | None = Header(None, alias=IDEMPOTENCY_HEADER),
    ):
        """Free-form utterance -> classified intent -> routed result.

        The one place intent is decided. Clients (bot, phone) render the
        result; they never re-guess what the user meant. The classifier is an
        LLM call, so it runs OUTSIDE the db lock — same rule as synthesis.

        The Idempotency-Key binds whatever the message WROTE: a retry of a
        message saved as a note or applied as a correction replays that answer
        without re-classifying. Questions write nothing, so they are answered
        again. `revises` (an edited message) replaces the note its original
        wrote when the edit is a note; a correction corrects on its own terms.
        """
        eng, req, replay = _replay(caller, idempotency_key,
                                   "message", body.text, body.revises)
        revises = _revises(body.revises)  # after auth; nothing replays a 422
        if replay is not None:
            with _relock(eng):
                kind, answer = _replayed(eng, replay)
            return {"intent": kind, **answer}
        began = time.monotonic()
        note, question_vec = _begin(eng, body.text.strip())
        intent = classifier.classify(body.text)     # LLM call, outside the lock
        if note and intent.kind not in (intent_mod.NOTE, intent_mod.CORRECTION):
            note.drop()
        if intent.kind == intent_mod.PHOTO:
            return {"intent": intent.kind, "person": intent.person}
        if intent.kind == intent_mod.CHITCHAT:
            kind, answer = intent.kind, _small_talk(eng, intent.text)
        elif intent.kind == intent_mod.QUESTION:
            kind, answer = intent.kind, _synthesize(
                intent.text, caller, intent.listing, question_vec)
        elif intent.kind == intent_mod.CORRECTION:
            kind, answer = _apply_correction(eng, intent.text, req, note)
        else:
            kind, answer = _save_note(eng, intent.text, req, revises, note)
        logger.info("message (%s) answered in %.2fs", kind,
                    time.monotonic() - began)
        return {"intent": kind, **answer}

    def _begin(eng: Engine, text: str) -> tuple[_Ahead | None, _Ahead | None]:
        """(the note's preparation, the question's vector): whichever the
        message probably needs, started while the model classifies it — one
        after the other, a note waited for classification and THEN extraction.
        Only a head start: the classifier alone decides (invariant 9), and
        nothing is written here. A wrong guess costs the call it made."""
        guess = guesser.classify(text).kind if guesser else None
        if guess in (intent_mod.NOTE, intent_mod.CORRECTION):
            return _Ahead(ahead, eng.prepare_note, text), None
        if guess == intent_mod.QUESTION:
            return None, _Ahead(ahead, embedder.embed, text)
        return None, None

    def _small_talk(eng: Engine, text: str) -> dict:
        """Small talk answers with one tip about relationOs: WHAT to teach is
        picked from the user's own state (a feature not met yet first, read
        under the lock); the model phrases it outside the lock (invariant 16),
        and without one the tip itself is the reply. Nothing is written."""
        if not cfg.chat.small_talk:
            return {}
        with _relock(eng):
            state = eng.small_talk_state()
        lesson, tip, must = pick_lesson(state)
        reply = small_talk(text, state, tip, must) if small_talk else None
        return {"reply": reply or tip, "lesson": lesson.key}

    def _apply_correction(eng: Engine, text: str, req: ClientRequest | None,
                          begun: _Ahead | None = None) -> tuple[str, dict]:
        """Retract what the correction contradicts, assert what it says. The
        answer is stored as the correction note's receipt: which facts it
        retracted and which it asks about are decided now, against the graph
        as it is now — not provenance a retry could rebuild."""
        # Extraction and the text's vector (no lock): phase A ranks the
        # context's content retrieval by that vector instead of embedding.
        prepared = begun.result() if begun else eng.prepare_note(text)
        # Phase A (lock): slice context + the pre-note snapshot marker.
        with _relock(eng):
            synth = Synthesizer(eng, llm) if llm else None
            corrector = cfg_mod.build_corrector(cfg, eng, synth)
            ctx = corrector.phase_a(text, prepared)
        # Phase B (no lock): the target-selection LLM call.
        plan = corrector.phase_b(text, ctx)
        # Phase C (lock): assert the new truth + supersede still-valid targets.
        with _relock(eng):
            replay = eng.replay_note(req)          # a retry that raced this one
            if replay is not None:
                return _replayed(eng, replay)
            r = corrector.phase_c(text, plan, req)
            facts = con.execute(
                "SELECT f.id, f.text, f.event_date, f.event_time, "
                "p.canonical_name FROM fact f "
                "JOIN entity p ON p.id=f.entity_id "
                "WHERE f.tenant_id=? AND f.source_note_id=?",
                (eng.tenant_id, r.note_id)).fetchall()
            retracted = [dict(x) for x in con.execute(
                "SELECT id, text FROM fact WHERE tenant_id=? AND id IN (%s)"
                % (",".join("?" * len(r.retracted_facts)) or "NULL"),
                (eng.tenant_id, *r.retracted_facts))] if r.retracted_facts else []
            answer = {
                "note_id": r.note_id,
                "facts": [dict(f) for f in facts],
                "retracted_facts": retracted,
                "retracted_edges": [{"a": a, "relation": rel, "b": b}
                                    for a, rel, b in r.retracted_edges],
                "pending_retractions": [
                    {"fact_id": p.fact_id, "text": p.text, "score": p.score,
                     "new_fact_id": p.new_fact_id} for p in r.pending],
                # wrong-person correction: facts MOVED (split_fact summary),
                # none died. hint = understood but not safely applicable.
                "reattributed": r.reattributed,
                # names taken back, each with what they are called now
                "retired_names": r.retired_names,
                "hint": r.hint,
            }
            eng.record_receipt(r.note_id, answer)
        return intent_mod.CORRECTION, {**answer, "replayed": False}

    @api.post("/correct")
    def correct(
            body: NoteIn,
            caller: db.Identity = CALLER,
            idempotency_key: str | None = Header(None, alias=IDEMPOTENCY_HEADER),
    ):
        """Retract what the correction contradicts, assert what it says.
        Nothing is deleted — superseded facts flip to 'stale' and keep their
        provenance. Uncertain targets come back as pending_retractions for the
        user to confirm; never silently retract. Keyed like /notes: a retry
        answers the stored outcome and corrects nothing twice."""
        eng, req, replay = _replay(caller, idempotency_key,
                                   "correct", body.text)
        if replay is not None:
            with _relock(eng):
                return _replayed(eng, replay)[1]
        return _apply_correction(eng, body.text, req)[1]

    @api.post("/forget/{fact_id}")
    def forget(
            fact_id: SqlInt,
            caller: db.Identity = CALLER,
    ):
        """Unambiguous manual retraction — briefings already show fact ids."""
        with lock:
            eng = _require_tenant(caller)
            row = con.execute(
                "SELECT id, text FROM fact WHERE id=? AND tenant_id=?",
                (fact_id, eng.tenant_id)).fetchone()
            if row is None:
                raise HTTPException(404, f"unknown fact: {fact_id}")
            eng.supersede_fact(fact_id)
        return {"forgotten": fact_id, "text": row["text"]}

    @api.post("/forget-edge/{edge_id}")
    def forget_edge(
            edge_id: SqlInt,
            caller: db.Identity = CALLER,
    ):
        """Manual edge retraction by id (GET /graph lists edge_id). Append-only:
        status flips to stale — never DELETE."""
        with lock:
            eng = _require_tenant(caller)
            names = con.execute(
                "SELECT e.rowid AS id, e.relation, pa.canonical_name na, "
                "pb.canonical_name nb FROM edge e "
                "JOIN entity pa ON pa.id=e.entity_a "
                "JOIN entity pb ON pb.id=e.entity_b "
                "WHERE e.rowid=? AND e.tenant_id=? AND e.status='active'",
                (edge_id, eng.tenant_id)).fetchone()
            if names is None or eng.retract_edge_by_id(edge_id) is None:
                raise HTTPException(404, f"unknown edge: {edge_id}")
        return {
            "forgotten": edge_id,
            "a": names["na"], "relation": names["relation"], "b": names["nb"],
            "text": f"{names['na']} -{names['relation']}-> {names['nb']}",
        }

    @api.post("/forget-entity/{entity_id}")
    def forget_entity(
            entity_id: SqlInt,
            caller: db.Identity = CALLER,
            idempotency_key: str | None = Header(None, alias=IDEMPOTENCY_HEADER),
    ):
        """Forget a person, place or thing and everything believed about it
        (`Engine.forget_entity`) — status flips, never DELETE. The client must
        have asked: there is no way back but telling it again. 404 for the
        note-taker."""
        eng, req, replay = _replay(caller, idempotency_key, "forget-entity",
                                   str(entity_id))
        with _relock(eng):
            # Again under the write lock: a retry may have raced the original.
            replay = replay or eng.replay_note(req)
            if replay is not None:
                return _replayed(eng, replay)[1]
            try:
                return {**eng.forget_entity(entity_id, req), "replayed": False}
            except LookupError as exc:
                raise HTTPException(404, str(exc)) from None

    @api.post("/notes/audio", max_body_size=max_upload)
    def add_audio_note(
            file: UploadFile = File(...),
            caller: db.Identity = CALLER,
            idempotency_key: str | None = Header(None, alias=IDEMPOTENCY_HEADER),
    ):
        # Checked before transcription: a retried voice note costs no STT call,
        # and a second transcription of the same audio could differ anyway. The
        # audio itself is the fingerprinted payload.
        data = file.file.read()
        eng, req, replay = _replay(caller, idempotency_key,
                                   "notes/audio", data)
        if replay is not None:
            with _relock(eng):
                return {"transcript": replay["transcript"],
                        **_replayed(eng, replay)[1]}
        text = stt.transcribe(data, file.filename or "audio.ogg")
        if not text:
            raise HTTPException(422, "empty transcription")
        return {"transcript": text, **_save_note(eng, text, req, None)[1]}

    def _photo_rows(eng: Engine, rows) -> list[dict]:
        """Photos as every route lists them. `url` answers the same credential
        as any route does, so a page fetches it rather than linking to it."""
        today = eng.today_date()
        return [{"media_id": r["id"], "tg_file_id": r["tg_file_id"],
                 "caption": r["caption"], "said": eng.said_label(r["created_at"], today),
                 "url": f"{API_PREFIX}/media/file/{r['id']}"} for r in rows]

    @api.post("/media", max_body_size=max_upload)
    def add_media(
            person: str | None = Form(None),
            entity_id: SqlInt | None = Form(None),
            tg_file_id: str | None = Form(None),
            caption: str | None = Form(None),
            file: UploadFile = File(...),
            caller: db.Identity = CALLER,
    ):
        """A photo of someone or something: `entity_id` from its own page, or
        `person` = the name under it. A name is resolved like any lookup's:
        two people's answers `ambiguous` and keeps nothing (invariant 3), to be
        sent again with the `entity_id` picked; nobody's is somebody new."""
        if (person is None) == (entity_id is None):
            raise HTTPException(422, "send either person or entity_id")
        with lock:
            eng = _require_tenant(caller)
        name_vec = None if person is None else eng.embedder.embed(person)
        try:
            path = media.save(eng.tenant_id, file.file.read())
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        photo_id = None
        try:
            with _relock(eng):
                if person is not None:
                    decision, entity_id, cands = eng.resolve_lookup(
                        person, None, note_vec=name_vec)
                    if decision == eng.ASK:
                        return {"ambiguous": {
                            "reference": person,
                            "candidates": [eng.describe_entity(i) for i in cands]}}
                    if entity_id is None:
                        entity_id = eng.new_person(person)
                photo_id = eng.attach_photo(entity_id, path, tg_file_id, caption)
                name = eng.entity(entity_id)["canonical_name"]
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        finally:
            if photo_id is None:               # asked, refused or raced an erase
                media.discard(path)
        return {"media_id": photo_id, "entity_id": entity_id, "person": name}

    @api.get("/media/file/{media_id}")
    def media_file(
            media_id: SqlInt,
            caller: db.Identity = CALLER,
    ):
        with lock:
            eng = _require_tenant(caller)
            stored = eng.photo_path(media_id)
        # A stored path is data (a restored dump carries it verbatim): serve it
        # only if it is a file in this tenant's own media directory.
        path = media.resolve(eng.tenant_id, stored)
        if path is None:
            raise HTTPException(404, "not found")
        # The picture behind an id never changes; only its owner may keep it.
        return FileResponse(path, headers={
            "Cache-Control": "private, max-age=86400",
            "X-Content-Type-Options": "nosniff"})

    @api.get("/media/{person:path}")            # a name may hold a "/"
    def list_media(
            person: str,
            caller: db.Identity = CALLER,
    ):
        """Someone's photos by name, newest first; two people of that name are
        asked about like /facts asks. By id they are on the card (`/facts`)."""
        with lock:
            eng = _require_tenant(caller)
        name_vec = eng.embedder.embed(person)
        with _relock(eng):
            decision, entity_id, cands = eng.resolve_lookup(person, None,
                                                            note_vec=name_vec)
            if decision == eng.ASK:
                return {"person": person, "media": [], "ambiguous": {
                    "reference": person,
                    "candidates": [eng.describe_entity(i) for i in cands]}}
            rows = [] if entity_id is None else eng.photos(entity_id)
            if not rows:
                raise HTTPException(404, f"no photos for: {person}")
            return {"person": eng.entity(entity_id)["canonical_name"],
                    "entity_id": entity_id, "media": _photo_rows(eng, rows)}

    @api.post("/forget-media/{media_id}")
    def forget_media(
            media_id: SqlInt,
            caller: db.Identity = CALLER,
    ):
        """Take one photo back (`Engine.retire_photo`)."""
        with lock:
            if not _require_tenant(caller).retire_photo(media_id):
                raise HTTPException(404, f"unknown photo: {media_id}")
        return {"forgotten": media_id}

    @api.post("/confirm")
    def confirm(
            body: ConfirmIn,
            caller: db.Identity = CALLER,
    ):
        with lock:
            eng = _require_tenant(caller)
            try:
                eng.merge_entity(body.dup_id, body.target_id)
            except ValueError as exc:
                raise HTTPException(404, str(exc)) from exc
        return {"merged": body.dup_id, "into": body.target_id}

    @api.get("/same-person")
    def same_person(
            limit: Annotated[int, Query(ge=1, le=50)] = 20,
            caller: db.Identity = CALLER,
    ):
        """Every pair an import could not decide, oldest first, each side
        described (`Engine.same_person_questions`); `reason` = `identifier`
        (they share a number or an email) or `name`."""
        with lock:
            questions, total = _require_tenant(caller).same_person_questions(limit)
        return {"questions": questions, "total": total}

    @api.post("/same-person/{question_id}")
    def answer_same_person(
            question_id: SqlInt, body: SamePersonIn,
            caller: db.Identity = CALLER,
    ):
        with lock:
            eng = _require_tenant(caller)
            try:
                return eng.answer_same_person(question_id, body.same)
            except LookupError as exc:
                raise HTTPException(404, str(exc)) from None

    @api.post("/split/{fact_id}")
    def split(
            fact_id: SqlInt,
            caller: db.Identity = CALLER,
    ):
        """merge's inverse: 'that fact is about a DIFFERENT person of the same
        name'. Moves everything that fact's note said about that person onto a
        newly created namesake (supersede-and-recreate — history stays). Pure
        DB surgery, no network — safe under the lock."""
        with lock:
            eng = _require_tenant(caller)
            try:
                return eng.split_fact(fact_id)
            except ValueError as exc:
                raise HTTPException(404, str(exc)) from exc

    @api.post("/alias")
    def add_alias(
            body: AliasIn,
            caller: db.Identity = CALLER,
    ):
        """Declare a nickname: both spellings then resolve to the same entity
        and neither ever asks. An ambiguous base name comes back as
        `candidates` (invariant 3 — never guess), retry with '#<id>'."""
        with lock:
            eng = _require_tenant(caller)
            try:
                return eng.add_alias_explicit(body.name, body.alias)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc

    @api.get("/ask")
    def ask(
            q: str, person: str | None = None, top: SqlInt = 5,
            caller: db.Identity = CALLER,
    ):
        with lock:
            eng = _require_tenant(caller)
        # Embed the query OUTSIDE the lock (a network call under a semantic
        # embedder — Phase 2 query path), then retrieve under it.
        query_vec = eng.embedder.embed(q)
        with _relock(eng):
            rows = eng.ask(q, person=person, top=top, query_vec=query_vec)
        return {"results": [
            {"fact_id": r["id"], "entity": r["canonical_name"],
             "category": r["category"], "text": r["text"],
             "is_loop": bool(r["is_loop"]),
             "event_date": r["event_date"], "event_time": r["event_time"]}
            for r in rows]}

    def _synthesize(q: str, caller: db.Identity, listing=None,
                    question_vec: _Ahead | None = None) -> dict:
        """Answer a question: DB reads under the lock, LLM call outside it,
        then the Q/A turn recorded under the lock again — the recorded turn
        is what lets the NEXT question ("how do you know?") inherit this
        one's anchors instead of falling to whole-graph retrieval. `listing`
        = the WHAT axis the intent classifier read on /message."""
        if llm is None:
            raise HTTPException(
                501, "synthesis needs llm.provider anthropic|groq in config.yaml")
        with lock:                       # detection + the vectors to rank
            eng = _require_tenant(caller)
            synth = Synthesizer(eng, llm)
            plan = synth.plan(q, listing)
        # embed + score: outside the lock
        synth.rank(plan, question_vec and question_vec.result)
        with _relock(eng):               # context reads the DB
            prep = synth.prepare(q, plan)
        _log_llm_input("question synthesis", prep.history + prep.context, q)
        text = llm.complete(prep.prompt, temperature=0.3)  # outside the db lock
        with _relock(eng):                       # record_turn is a DB write
            eng.record_turn(q, text, prep.scope.to_json())
        # scope makes a wrong answer diagnosable at a glance: which ids and
        # which date window the context was actually built from.
        return {"answer": text, "people": [name for _, name in prep.people],
                "scope": prep.scope.as_dict()}

    @api.get("/answer")
    def answer(
            q: str,
            caller: db.Identity = CALLER,
    ):
        return _synthesize(q, caller)

    @api.get("/brief/{person}")
    def brief(
            person: str,
            caller: db.Identity = CALLER,
    ):
        with lock:
            eng = _require_tenant(caller)
        # The /facts read seam: embed outside the lock, resolve under it —
        # "me" is SELF, and two people called Arjun ask instead of one being
        # briefed silently (invariant 3 on a read).
        name_vec = eng.embedder.embed(person)
        with _relock(eng):
            decision, pid, cands = eng.resolve_lookup(person, None,
                                                      note_vec=name_vec)
            if decision == eng.ASK:
                return {"person": person, "briefing": [], "ambiguous": {
                    "reference": person,
                    "candidates": [eng.describe_entity(i) for i in cands]}}
            items = eng.briefing_by_id(pid) if pid is not None else []
        # Nobody by that name is a 404; a KNOWN person with nothing active
        # briefs empty (the bot used to answer "I don't know anyone called X").
        if pid is None:
            raise HTTPException(404, f"unknown person: {person}")
        return {"person": person, "briefing": [
            {"fact_id": f["id"], "score": round(s, 2), "text": f["text"],
             "is_loop": bool(f["is_loop"]), "event_date": f["event_date"],
             "event_time": f["event_time"]}
            for s, f in items]}

    @api.get("/slice/{person}")
    def slc(
            person: str,
            caller: db.Identity = CALLER,
    ):
        with lock:
            eng = _require_tenant(caller)
            return {"slice": slice_entity(eng, person)}

    @api.get("/entities")
    def entities(
            limit: SqlInt = ENTITIES_PAGE,
            offset: SqlInt = 0,
            q: str | None = None,
            circle: SqlInt | None = None,
            view: str = "name",
            kind: str | None = None,
            caller: db.Identity = CALLER,
    ):
        """One page of entities (`Engine.list_entities`). A 10k-entity graph
        must not become a 10k-row response: `limit` is clamped to
        1..ENTITIES_MAX_PAGE and `total` lets the caller walk the rest. `q` is
        a name-prefix search, `circle` a group's members (you too, when you
        are one; each with the `edge_id` that /forget-edge takes), `view` the order:
        `name` (people first, by name — ending in id, because names are not
        unique and pages must not reshuffle mid-walk), `recent` (people you
        talked to this year, latest first), `overdue` (past their rhythm) or
        `archived` (what you put away — in no other view, though `q` finds it);
        `kind` keeps one entity kind (`thing`: what you told me about; 422 for
        a kind there is not). Each row carries its last touch, its distance
        precomputed."""
        limit = max(1, min(limit, ENTITIES_MAX_PAGE))
        offset = max(0, offset)
        with lock:
            eng = _require_tenant(caller)
            try:
                page = eng.list_entities(q=q, circle=circle, view=view,
                                         limit=limit, offset=offset, kind=kind)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
            except LookupError as exc:
                raise HTTPException(404, str(exc)) from None
            rows = [{**r, "last_touch": _touch_body(eng, r["last_touch"])}
                    for r in page["entities"]]
        return {"entities": rows, "total": page["total"],
                "limit": limit, "offset": offset}

    @api.get("/references")
    def open_references(caller: db.Identity = CALLER):
        """Every note still waiting on a "which X did you mean?" answer, newest
        first (`Engine.open_questions`) — a chip that scrolled away is
        answerable here, through the same POST /references/{id}/select. Each
        is rendered as a parked /notes answer renders it, plus its note."""
        with lock:
            eng = _require_tenant(caller)
            return {"references": [
                {**_reference_body(eng, ref), "note_id": ref.note_id,
                 "transcript": transcript}
                for ref, transcript in eng.open_questions()]}

    @api.get("/notes")
    def search_notes(
            q: str,
            limit: SqlInt | None = None,
            caller: db.Identity = CALLER,
    ):
        """Search your own words: the notes matching `q`, best first, each a
        snippet with its saved stamp and age (`Engine.search_notes`) —
        every note but one an edit replaced: what you said, even if
        corrected since. `more` = there are further, weaker matches."""
        n = max(1, min(limit or NOTES_PAGE, NOTES_PAGE))
        with lock:
            eng = _require_tenant(caller)
            rows = eng.search_notes(q, n + 1)
            notes = [{"id": r["id"], "saved": eng.local_stamp(r["created_at"]),
                      "ago": eng.age_phrase(r["created_at"]),
                      "snippet": " ".join(r["snippet"].split())}
                     for r in rows[:n]]
        return {"notes": notes,
                "more": len(rows) > n}

    @api.get("/facts")
    def facts(
            person: str | None = None,
            entity_id: SqlInt | None = None,
            kind: str | None = None,
            open: bool = False,
            before: SqlInt | None = None,
            limit: SqlInt | None = None,
            caller: db.Identity = CALLER,
    ):
        """Active facts with ids — the lookup list for POST /forget/{fact_id}.

        `person` narrows to one entity's facts (subject OR participant, the same
        ownership rule as briefing_by_id): "/facts arjun" is a lookup, and a
        whole-graph dump is not one. An ambiguous name answers 200 with
        `ambiguous` (candidates, each `describe_entity`) and NO facts — invariant
        3 on the read path: two people called Arjun have no safe winner, and
        listing one of them silently is a wrong answer that looks like a right
        one. `entity_id` is how the answer comes back — the chosen id, no
        re-resolution, no server-side pending state.

        `limit` pages the list newest first by keyset (`before` = the last
        fact id seen; `next_before` is where the next page starts, null at the
        end) — never OFFSET, which re-reads every skipped row. Scoped to one
        entity, the answer is that person's card (`Engine.card`). `kind`
        narrows the name to one entity kind; without it the name may be
        anyone or anything (`resolve_lookup(kind=None)`). `open` lists only
        open loops — the to-do list — with their `total`.
        """
        if kind is not None and kind not in KINDS:
            raise HTTPException(422, f"kind: one of {', '.join(KINDS)}")
        with lock:
            eng = _require_tenant(caller)
        # Same seam as /ask: embed the name OUTSIDE the lock (a network call
        # under a semantic embedder), then resolve + read under it.
        name_vec = (eng.embedder.embed(person)
                    if person is not None and entity_id is None else None)
        with _relock(eng):
            # Everything at once is a list, and a list leaves out what was put away.
            where, args = ("" if entity_id is not None or person is not None
                           else "AND p.status='active' "), ()
            if entity_id is None and person is not None:
                decision, pid, cands = eng.resolve_lookup(person, kind,
                                                          note_vec=name_vec)
                if decision == eng.ASK:
                    return {"facts": [], "ambiguous": {
                        "reference": person,
                        "candidates": [eng.describe_entity(i) for i in cands]}}
                if pid is None:
                    raise HTTPException(404, f"unknown person: {person}")
                entity_id = pid
            if entity_id is not None:
                if eng.entity(entity_id) is None:
                    raise HTTPException(404, f"unknown person: #{entity_id}")
                held, args = eng.facts_held([entity_id])
                where = f"AND {held} "
            total = {}
            if open:        # seeks fact_open; within one entity, their facts
                where += f"AND {'+' if entity_id is not None else ''}f.is_loop=1 "
                total = {"total": con.execute(
                    "SELECT COUNT(*) FROM fact f JOIN entity p ON p.id=f.entity_id "
                    "WHERE f.tenant_id=? AND f.status='active' " + where,
                    (eng.tenant_id, *args)).fetchone()[0]}
            if before is not None:
                where += "AND f.id < ? "
                args = (*args, before)
            page = ""
            if limit is not None:
                limit = max(1, min(limit, FACTS_MAX_PAGE))
                page = f"LIMIT {limit + 1}"       # one more: is there a next page?
            rows = con.execute(
                "SELECT f.id, f.entity_id, f.text, f.category, f.is_loop, "
                "f.event_date, f.event_time, f.recurrence, f.created_at, "
                "p.canonical_name FROM fact f JOIN entity p ON p.id=f.entity_id "
                "WHERE f.tenant_id=? AND f.status='active' " + where
                + "ORDER BY f.id DESC " + page,
                (eng.tenant_id, *args)).fetchall()
            more = limit is not None and len(rows) > limit
            rows = rows[:limit] if more else rows
            paging = {} if limit is None else {
                "next_before": rows[-1]["id"] if more else None}
            # Scoped to one entity, the listing is that person's card: who it
            # is (the id a one-tap touch names), when you last talked, the
            # rhythm in force, the briefing, contact details and gifts.
            card, today = {}, eng.today_date()
            if entity_id is not None:
                card = eng.card(entity_id)
                card["last_touch"] = _touch_body(eng, card["last_touch"])
                card["photos"] = _photo_rows(eng, card["photos"])
        if "profile" in card and profile_writer is not None:   # your own card
            card["summary"] = _profile_summary(eng, card["profile"])
        return {**paging, **total, "facts": [
            {"fact_id": r["id"], "entity": r["canonical_name"],
             "entity_id": r["entity_id"], "label": eng.fact_label(r),
             "title": headline(r["text"]), "said": eng.said_label(r["created_at"], today),
             "category": r["category"], "text": r["text"],
             "is_loop": bool(r["is_loop"]),
             "event_date": r["event_date"], "event_time": r["event_time"]}
            for r in rows], **card}

    @api.get("/facts/{fact_id}")
    def fact_history(
            fact_id: SqlInt,
            caller: db.Identity = CALLER,
    ):
        """Why does it think this? The fact and what you said, version by
        version (`Engine.fact_history`)."""
        with lock:
            eng = _require_tenant(caller)
            try:
                return eng.fact_history(fact_id)
            except LookupError as exc:
                raise HTTPException(404, str(exc)) from None

    def _edge_rows(edges) -> list[dict]:
        """Graph edges as /graph answers them; `a_is`/`b_is` = what each end is
        to the other ("child"/"parent"), to print beside its name as is."""
        out_edges = []
        for e in edges:
            try:
                attrs = json.loads(e["attrs"]) if e["attrs"] else None
            except (ValueError, TypeError):
                attrs = None
            out_edges.append({
                "edge_id": e["id"],
                "a": e["entity_a"], "a_name": e["na"],
                "relation": e["relation"],
                "b": e["entity_b"], "b_name": e["nb"],
                "a_is": relation_label(e["relation"], False),
                "b_is": relation_label(e["relation"], True),
                "attrs": attrs or None,
            })
        return out_edges

    @api.get("/graph")
    def graph(
            person: str | None = None,
            entity_id: SqlInt | None = None,
            depth: Annotated[int, Query(ge=1, le=GRAPH_DEPTH)] = 1,
            limit: Annotated[int, Query(ge=1, le=GRAPH_MAX_EDGES)] = GRAPH_EDGES,
            caller: db.Identity = CALLER,
    ):
        """Nodes + active edges for inspection.

        Unscoped, this is the whole tenant but for what was put away —
        including SELF as 'me' so friend-of-a-friend chains are visible. `person` (or a resolved
        `entity_id`) narrows this to just that entity's connected
        neighborhood (`Engine.neighborhood`, 1 hop — with a hint per node, the
        `paths` from you to them (`path` = the shortest) and `more` when some
        ties are left out: what a map draws; a larger `depth` adds their people's own ties, and
        theirs, while `limit` has room): "/graph arjun" is a
        lookup of Arjun's own graph, not a whole-tenant dump — the same
        distinction `GET /facts?person=` already draws.

        This is the SAME resolution seam as `/facts` (invariant 3 on the read
        path): an ambiguous name answers 200 with `ambiguous` (candidates via
        `describe_entity`) and no nodes/edges — two people called Arjun have
        no safe winner, and drawing one of their graphs silently is a wrong
        answer wearing a right one's clothes. `entity_id` is how the answer
        comes back: the chosen id, no re-resolution, no pending row.
        """
        with lock:
            eng = _require_tenant(caller)
        # Same seam as /facts: embed the name OUTSIDE the lock (a network call
        # under a semantic embedder), then resolve + read under it.
        name_vec = (eng.embedder.embed(person)
                    if person is not None and entity_id is None else None)
        with lock:
            eng = _require_tenant(caller)
            if entity_id is None and person is not None:
                decision, pid, cands = eng.resolve_lookup(person, None,
                                                          note_vec=name_vec)
                if decision == eng.ASK:
                    return {"nodes": [], "edges": [], "ambiguous": {
                        "reference": person,
                        "candidates": [eng.describe_entity(i) for i in cands]}}
                if pid is None:
                    raise HTTPException(404, f"unknown person: {person}")
                entity_id = pid
            if entity_id is not None:
                if eng.entity(entity_id) is None:
                    raise HTTPException(404, f"unknown person: #{entity_id}")
                near = eng.neighborhood(entity_id, depth, limit)
                return {**near, "edges": _edge_rows(near["edges"])}
            else:
                nodes = con.execute(
                    "SELECT id, canonical_name, kind, importance FROM entity "
                    "WHERE tenant_id=? AND status='active' "
                    "ORDER BY kind='self' DESC, kind='person' DESC, "
                    "canonical_name",
                    (eng.tenant_id,)).fetchall()
                edges = con.execute(
                    "SELECT e.rowid AS id, e.entity_a, e.entity_b, e.relation, e.attrs, "
                    "pa.canonical_name na, pb.canonical_name nb "
                    "FROM edge e "
                    "JOIN entity pa ON pa.id=e.entity_a "
                    "JOIN entity pb ON pb.id=e.entity_b "
                    "WHERE e.tenant_id=? AND e.status='active' "
                    "AND pa.status='active' AND pb.status='active' "
                    "ORDER BY e.entity_a, e.relation, e.entity_b",
                    (eng.tenant_id,)).fetchall()
        return {
            "nodes": [{"id": n["id"], "name": n["canonical_name"],
                       "kind": n["kind"],
                       "kind_word": KIND_WORDS.get(n["kind"]),
                       "importance": n["importance"]} for n in nodes],
            "edges": _edge_rows(edges),
        }

    @api.get("/export")
    def export(
            caller: db.Identity = CALLER,
    ):
        """Full tenant JSON dump (the backup story). Includes stale facts and
        retracted edges — history is the product."""
        with lock:
            eng = _require_tenant(caller)
            return eng.export()

    @api.post("/import/contacts", max_body_size=max_upload)
    def import_contacts(
            file: UploadFile = File(...),
            caller: db.Identity = CALLER,
    ):
        """Bulk contact import (CSV/vCard): ADDS people to the existing graph.
        Nothing is removed — see /import/graph for the destructive restore.
        Parsing and the name embeddings are pure and happen outside the lock;
        only the write is serialized (invariant 16)."""
        raw = file.file.read().decode("utf-8", errors="replace")
        entries = importer.parse(raw, file.filename or "")
        if not entries:
            raise HTTPException(422, "no contacts found in file")
        with lock:
            eng = _require_tenant(caller)
        prepared = eng.prepare_contacts(entries)
        with _relock(eng):
            return eng.import_contacts(entries, source=file.filename or "upload",
                                       prepared=prepared)

    @api.post("/import/calendar", max_body_size=max_upload)
    def import_calendar(
            file: UploadFile = File(...),
            caller: db.Identity = CALLER,
    ):
        """An .ics export ADDS its meetings: attendees go through the contact
        import (an email is a hard identifier), meetings become one note's
        facts (`Engine.plan_calendar`) — a past one a touch, a coming one a
        pre-meeting briefing. Parsing and embedding run outside the lock;
        re-importing the same file writes nothing new."""
        raw = file.file.read().decode("utf-8", errors="replace")
        source = file.filename or "calendar.ics"
        with lock:
            eng = _require_tenant(caller)
        parsed = eng.calendar_events(raw)
        entries = importer.attendee_entries(parsed["events"])
        prepared_contacts = eng.prepare_contacts(entries)
        with _relock(eng):
            people = (eng.import_contacts(entries, source=source,
                                          prepared=prepared_contacts)
                      if entries else {"created": [], "merged": [],
                                       "needs_review": [], "entities": []})
            plan = eng.plan_calendar(parsed["events"], entries,
                                     people["entities"], source)
        written = _write_plan(eng, plan)
        skipped = dict(parsed["skipped"])
        for why, n in plan.skipped.items():
            skipped[why] = skipped.get(why, 0) + n
        return {"events": plan.count, "skipped": skipped, "note_id": written,
                "created": people["created"], "merged": people["merged"],
                "needs_review": people["needs_review"]}

    @api.post("/import/chat", max_body_size=max_upload)
    def import_chat(
            file: UploadFile = File(...),
            partner: str | None = Form(None),
            entity_id: SqlInt | None = Form(None),
            caller: db.Identity = CALLER,
    ):
        """A one-to-one WhatsApp export ADDS one `message` touch per day you
        talked (the last year) — dates only, never what was said. The chat
        partner (the file's name, or `partner`) resolves like a lookup: an
        ambiguous name answers `ambiguous` and nothing is written, and the
        answer comes back as `entity_id`; someone unknown is added as a
        contact. Re-importing writes only days not already logged."""
        raw = file.file.read().decode("utf-8", errors="replace")
        source = file.filename or "chat.txt"
        try:
            chat = importer.whatsapp_days(
                raw, partner or importer.whatsapp_partner(source))
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        with lock:
            eng = _require_tenant(caller)
        name = chat["partner"]
        entry = {"name": name, "contacts": (
            [{"channel": "phone", "value": name}]
            if sum(ch.isdigit() for ch in name) >= 7 else [])}
        prepared_contacts = eng.prepare_contacts([entry])  # the one embedding
        with _relock(eng):
            if entity_id is None:
                decision, entity_id, cands = eng.resolve_partner(
                    name, note_vec=prepared_contacts.name_vecs.get(name))
                if decision == eng.ASK:
                    return {"ambiguous": {
                        "reference": name,
                        "candidates": [eng.describe_entity(i) for i in cands]}}
                if entity_id is None:
                    entity_id = eng.import_contacts(
                        [entry], source=source,
                        prepared=prepared_contacts)["entities"][0]
            try:
                subject = eng.touch_subject(entity_id)
                plan = eng.plan_history(entity_id, "message", chat["days"], source)
            except ValueError as exc:          # unknown, SELF, another tenant's
                raise HTTPException(404, str(exc)) from None
        return {"entity_id": entity_id, "name": subject, "days": plan.count,
                "skipped": plan.skipped, "note_id": _write_plan(eng, plan)}

    def _write_plan(eng: Engine, plan) -> int | None:
        """An import plan through the one write path: embed outside the lock,
        defer_or_ingest under it. Nothing to write, no note."""
        if not plan.count:
            with _relock(eng):                 # a stored series' new days off
                eng.settle_off(plan)
            return None
        prepared = eng.prepare_note(plan.transcript, extraction=plan.extraction,
                                    bindings=plan.bindings)
        with _relock(eng):
            try:
                note_id = eng.defer_or_ingest(plan.transcript,
                                              prepared=prepared)["note_id"]
            except ValueError as exc:          # merged or erased meanwhile
                raise HTTPException(409, str(exc)) from None
            eng.settle_off(plan)
            return note_id

    @api.post("/import/graph", max_body_size=max_upload)
    def import_graph(
            file: UploadFile = File(...),
            caller: db.Identity = CALLER,
    ):
        """DESTRUCTIVE restore from an /export dump: the caller's entire graph is
        REPLACED, not merged — merging two id spaces would either duplicate every
        entity or silently reconcile them, which invariant 3 forbids. The caller
        must have confirmed with the user first; this endpoint does not ask.

        Re-embedding the dump's facts is a network call under a semantic embedder,
        so preparation runs outside the lock (invariant 16); only the wipe+restore
        transaction is serialized."""
        raw = file.file.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except ValueError as exc:
            raise HTTPException(
                422, "not a relation_os export: the file isn't valid JSON") from exc
        with lock:
            eng = _require_tenant(caller)
        try:
            prepared = eng.prepare_import(payload)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        with _relock(eng):
            try:
                return eng.import_graph(prepared)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc

    @api.post("/clear")
    def clear(
            body: ClearIn,
            caller: db.Identity = CALLER,
    ):
        """DESTRUCTIVE: delete the caller's entire graph. Irreversible — there is
        no snapshot behind it, so the client must have confirmed with the user
        first (the bot does; this endpoint does not ask). Scoped to the caller's
        tenant like every other route: one user's wipe never touches another's.

        scope=graph: the tenant and its timezone survive; SELF is re-seeded
        empty. scope=account: nothing of the user survives — graph, tenant,
        timezone, every identity, photo files; the next request from the same
        identity starts a new, empty account. Both remove the photo files no
        row names any more.
        """
        if body.confirm != CLEAR_CONFIRM:
            raise HTTPException(
                422, f"clear needs confirm={CLEAR_CONFIRM!r} — refusing to wipe "
                     f"a graph on an unconfirmed request")
        with lock:
            eng = _require_tenant(caller)
            done = eng.delete_account() if body.scope == "account" else eng.clear()
        return {"scope": body.scope, **done}

    @api.get("/due-briefings")
    def due_briefings(
            caller: db.Identity = CALLER,
    ):
        """What's due for this tenant — a PURE read (no ledger, no clock
        gates), so a manual peek never consumes a push. Each item names its
        `reason` (date | reminder | followup | overdue | suggest) and a
        precomputed `lead`, and the same as a card's `title` and `detail`; a
        suggestion carries the `every_days` offered. `label` names the
        tenant's today."""
        with lock:
            eng = _require_tenant(caller)
            return {"label": date_label(eng.today_date().isoformat()),
                    "due": [i.as_dict() for i in eng.due_items(
                        within_days=cfg.briefing.within_days)]}

    @api.get("/agenda")
    def agenda(
            start: str | None = None,
            days: Annotated[int, Query(ge=1, le=AGENDA_MAX_DAYS)] = 7,
            caller: db.Identity = CALLER,
    ):
        """The calendar from `start` (default: today in the tenant's clock) for
        `days` days: every occurrence — dates, birthdays, each day of a
        routine — soonest first (`Engine.agenda`). A pure read."""
        try:
            first = None if start is None else _dt.date.fromisoformat(start)
            if first is not None:           # the span and both neighbours exist
                first - _dt.timedelta(days=days), first + _dt.timedelta(days=2 * days)
        except (ValueError, OverflowError):
            raise HTTPException(422, "start: a date as YYYY-MM-DD") from None
        with lock:
            eng = _require_tenant(caller)
            today = eng.today_date()
            first = first or today
            items = eng.agenda(days, first)
        # Browsing is the server's arithmetic (invariant 11): `prev`/`next` are
        # the starts of the spans either side, `label` names this one, and
        # `today` says which day a routine's done tap would settle — a client
        # follows them, never adds days to a date itself. `strip` is the span's
        # first week, a cell a day.
        step = _dt.timedelta(days=days)
        end = first + _dt.timedelta(days=days - 1)
        return {"start": first.isoformat(), "end": end.isoformat(), "days": days,
                "today": today.isoformat(),
                "prev": (first - step).isoformat(), "next": (first + step).isoformat(),
                "label": f"{date_label(first.isoformat())} – {date_label(end.isoformat())}",
                "strip": [calendar_day((first + _dt.timedelta(days=i)).isoformat())
                          for i in range(min(days, 7))],
                "items": items}

    @api.get("/routines")
    def routines(
            days: Annotated[int, Query(ge=1, le=AGENDA_MAX_DAYS)] = ROUTINE_DAYS,
            caller: db.Identity = CALLER,
    ):
        """Each repeating to-do with its last `days` days, ending today: what
        was ticked off, missed, moved or is still open (`Engine.routines`).
        Only the user's taps count as done. A pure read."""
        with lock:
            eng = _require_tenant(caller)
            return {"routines": eng.routines(days)}

    @api.get("/recap")
    def recap(
            days: Annotated[int, Query(ge=1, le=AGENDA_MAX_DAYS)] = RECAP_DAYS,
            caller: db.Identity = CALLER,
    ):
        """The last `days` days, ending today: what is new, what was asked,
        done and missed, who you caught up with (`Engine.recap`). A pure read."""
        with lock:
            return _require_tenant(caller).recap(days)

    @api.post("/due-briefings/claim")
    def claim_due_briefings(
            caller: db.Identity = CALLER,
    ):
        """What to push NOW (the server owns timing, in the tenant's clock:
        `Engine.claim_due`). Each item is leased under its `ledger_ids`; the
        client acks them after a successful send, or they come back after the
        lease — a failed push is retried, not lost. With `briefing.opener`,
        a keep-in-touch push also carries `opener` — phrased AFTER the lock is
        released (invariant 16): the claim is already leased, so a slow
        provider delays this one answer, never another tenant."""
        with lock:
            eng = _require_tenant(caller)
            now = time.time()
            due = eng.claim_due(policy, cfg.briefing.within_days, now)
            # A delta, not a moment: the client's clock may be wrong, and a
            # client wakes itself by it instead of polling (invariant 11).
            next_in = max(0, math.ceil(db.push_at(con, eng.tenant_id) - now))
        if opener is not None:
            for item in due:
                line = opener(item)
                if line:
                    item["opener"] = line
        return {"due": due, "next_in": next_in}

    @api.put("/notifications/app")
    def app_takes_pushes(
            body: AppPushIn,
            caller: db.Identity = CALLER,
    ):
        """An app on this user's phone takes their pushes: it claims by itself
        when `next_in` runs out, and the push roster offers the user to another
        client (the bot) only when a moment has gone unclaimed for
        `db.APP_HANDOFF_S` — each push once, never lost to a dead phone."""
        with lock:
            eng = _require_tenant(caller)
            db.set_push_app(con, eng.tenant_id, body.on)
        return {"on": body.on}

    @api.post("/notifications/ack")
    def ack_notifications(
            body: AckIn,
            caller: db.Identity = CALLER,
    ):
        with lock:
            eng = _require_tenant(caller)
            return {"acked": eng.ack_notifications(body.ids)}

    @api.post("/facts/{fact_id}/snooze")
    def snooze_fact(
            fact_id: SqlInt, body: SnoozeIn,
            caller: db.Identity = CALLER,
    ):
        """⏰ on a reminder: the loop moves (supersession — the old one goes
        stale), computed in the tenant's clock."""
        with lock:
            eng = _require_tenant(caller)
            try:
                return eng.snooze_fact(fact_id, body.by)
            except LookupError as exc:
                raise HTTPException(404, str(exc)) from None
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None

    @api.put("/entities/{entity_id}/cadence")
    def set_cadence(
            entity_id: SqlInt, body: CadenceIn,
            caller: db.Identity = CALLER,
    ):
        """The user's keep-in-touch rhythm for one person — opt-in only."""
        with lock:
            eng = _require_tenant(caller)
            try:
                return eng.set_cadence(entity_id, body.every_days)
            except LookupError as exc:
                raise HTTPException(404, str(exc)) from None
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None

    @api.post("/entities/{entity_id}/snooze")
    def snooze_nudges(
            entity_id: SqlInt, body: QuietIn,
            caller: db.Identity = CALLER,
    ):
        """"Not now" on a keep-in-touch nudge: none about them for `days`."""
        with lock:
            eng = _require_tenant(caller)
            try:
                return {"entity_id": entity_id,
                        "until": eng.snooze_nudges(entity_id, body.days)}
            except LookupError as exc:
                raise HTTPException(404, str(exc)) from None
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None

    @api.get("/tenants/push-roster")
    def push_roster(
            provider: str,
            due: bool = False,
            x_internal_token: str | None = Header(None, alias=TOKEN_HEADER),
            authorization: str | None = Header(None),
    ):
        """Internal: every subject one identity provider reaches a tenant by —
        who a client serving everyone pushes briefings to (the Telegram bot
        with an empty telegram.allowed_user_ids). The client's credential only:
        it carries no tenant and lists other users, so a tenant credential must
        never reach it — refused by its presence, not only by the token's
        absence (a dev server with no token would otherwise list every user
        to any signed-in page or app). `due=true` lists only the subjects whose
        tenant may have something to push NOW (`tenant.push_at`, set by each
        claim and reset by any write that could move a push earlier): a push
        cycle then claims for the users with something due, not for all."""
        if authorization is not None:
            raise HTTPException(401, "this route takes the client credential only")
        _require_internal(x_internal_token)
        try:
            with lock:
                return {"provider": provider, "subjects": db.push_roster(
                    con, provider, time.time() if due else None)}
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    @api.post("/tenant/tz")
    def set_tz(
            body: TzIn,
            caller: db.Identity = CALLER,
    ):
        """Set the caller's IANA timezone (empty clears it -> server-local). This
        fixes 'yesterday'/'today' resolution for offset users before a wrong
        event_date is written into the append-only graph.

        Input is matched case-insensitively and stored canonically, so
        'asia/kolkata' works as well as 'Asia/Kolkata'."""
        raw = body.tz.strip()
        if not raw:                                    # explicit clear
            with lock:
                eng = _require_tenant(caller)
                db.set_tenant_tz(con, eng.tenant_id, None)
            return {"tz": None}
        tz = resolve_tz(raw)
        if tz is None:
            raise HTTPException(
                422, f"unknown timezone: {raw!r} — use an IANA name "
                     f"like Asia/Kolkata or Europe/London")
        with lock:
            eng = _require_tenant(caller)
            db.set_tenant_tz(con, eng.tenant_id, tz)
        return {"tz": tz}

    @api.post("/loops/{fact_id}/resolve")
    def resolve(
            fact_id: SqlInt,
            body: ResolveIn | None = None,
            caller: db.Identity = CALLER,
    ):
        """Done. A repeating loop is done for this occurrence (the answer
        names the `next`); `{"series": true}` ends the routine."""
        with lock:
            eng = _require_tenant(caller)
            if not eng._owns_fact(fact_id):
                raise HTTPException(404, f"unknown fact: {fact_id}")
            return eng.resolve_loop(fact_id, series=bool(body and body.series))

    # ---- app sign-in, sessions, account linking -------------------------------
    @api.post("/auth/sign-in")
    def sign_in(body: SignInIn):
        """An app signs in with an identity provider's ID token (OIDC) and gets
        a session of this server's: an access token for every request and a
        refresh token to renew it (sessions.SessionStore). The token is
        verified BEFORE the lock — fetching the provider's keys is network
        (invariant 16). The identity reaches its tenant like any other
        (`ensure_tenant`: first sight provisions one); `providers` = every
        sign-in that opens the same account, so the app knows whether
        Telegram is linked yet."""
        verifier = verifiers.get(body.provider)
        if verifier is None:
            raise HTTPException(404, f"sign-in with {body.provider!r} is not "
                                     f"enabled on this server")
        try:
            device = clean_device(body.device)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        try:
            identity = verifier.verify(body.id_token)
        except auth.AuthError as exc:
            raise HTTPException(401, str(exc)) from None
        except auth.KeysUnavailable:
            raise HTTPException(503, "cannot check the sign-in right now — "
                                     "try again in a minute",
                                headers={"Retry-After": "30"}) from None
        with lock:
            tid = db.ensure_tenant(con, identity)
            tokens = sessions.create(identity, device)
            providers = [i.provider for i in db.tenant_identities(con, tid)]
        return {**tokens.public(), "providers": providers}

    @api.post("/auth/refresh")
    def refresh(body: RefreshIn):
        """Trade a refresh token for a fresh pair; the old one is spent. A
        spent one presented again ends the session (it was copied) — the app
        signs in again."""
        with lock:
            tokens = sessions.refresh(body.refresh_token.strip())
        if tokens is None:
            raise HTTPException(401, "sign in again",
                                headers={"WWW-Authenticate": "Bearer"})
        return tokens.public()

    def _phones_left(tid: int) -> None:
        """With no app signed in any more, nobody's phone takes the pushes:
        the other clients are offered them to the minute again."""
        if not sessions.of_tenant(tid):
            db.set_push_app(con, tid, False)

    @api.post("/auth/sign-out")
    def sign_out(session: Session = APP_SESSION):
        """End the calling app session (its tokens stop working at once)."""
        with lock:
            sessions.end(session.id)
            _phones_left(db.ensure_tenant(con, session.identity))
        return {"signed_out": True}

    @api.get("/auth/sessions")
    def list_sessions(creds=CREDENTIALS):
        """Every device signed in to the caller's account (any of its
        identities), most recently active first, and the sign-ins that open
        it. Reachable from the bot too (/devices): a lost phone is revoked
        from wherever the user still is."""
        identity, current = creds
        with lock:
            eng = _require_tenant(identity)
            rows = sessions.of_tenant(eng.tenant_id)
            providers = [i.provider for i in
                         db.tenant_identities(con, eng.tenant_id)]
        cid = current.id if current else None
        # `active` precomputed ("2d ago"): a client computes no dates (inv. 11).
        return {"sessions": [{**r.public(cid), "active": eng.age_phrase(
                    r.refreshed_at)} for r in rows],
                "providers": providers}

    @api.delete("/auth/sessions/{session_id}")
    def revoke_session(session_id: SqlInt, caller: db.Identity = CALLER):
        """Sign one device out (a lost phone). Another account's id is 404."""
        with lock:
            tid = db.ensure_tenant(con, caller)
            if not sessions.end_of_tenant(tid, session_id):
                raise HTTPException(404, f"unknown session: {session_id}")
            _phones_left(tid)
        return {"revoked": session_id}

    @api.post("/auth/link")
    def start_link(session: Session = APP_SESSION):
        """Start linking this app's account with a sign-in the user already
        has elsewhere: a one-time code (sessions.LINK_TTL_S) the app opens the
        bot with (`t.me/<bot>?start=link_<code>`), and the four-digit `match`
        both screens show, so the user confirms the request their own phone
        made. Only the code's hash is kept; a new code replaces the last."""
        with lock:
            code, match = sessions.start_link(session.id)
        return {"code": code, "match": match,
                "expires_in": sessions_mod.LINK_TTL_S}

    @api.post("/auth/link/confirm")
    def confirm_link(body: LinkConfirmIn, caller: db.Identity = CALLER):
        """Answer a link code from the OTHER sign-in (the bot, which Telegram
        vouches for). `confirm: false` = what would be linked (the device,
        its provider, the match number) and writes nothing — the bot shows it
        and asks; `confirm: true` links: the account holding no memories joins
        the other and is erased (`Engine.link_account`), so the bot and the
        app open one graph. Both holding memories is a 409 and nothing
        changes — export or clear one first, never a silent merge. The code is
        spent once the link stands."""
        with lock:
            session = sessions.link_session(body.code.strip())
            if session is None:
                raise HTTPException(404, "this link code is unknown or has "
                                         "expired — make a new one in the app")
            if session.identity == caller:
                raise HTTPException(400, "confirm the link from your other "
                                         "sign-in, not the one that made it")
            here = _require_tenant(caller)
            there = _require_tenant(session.identity)
            linked = here.tenant_id == there.tenant_id
            preview = {"device": session.device,
                       "provider": session.identity.provider,
                       "match": auth.match_number(body.code.strip()),
                       "linked": linked}
            if not body.confirm:
                return preview
            if linked:
                sessions.end_link(session.id)
                return {**preview, "kept": "both"}
            try:
                joined = here.link_account(there)
            except AccountConflict:
                raise HTTPException(
                    409, "both accounts already hold memories — export and "
                         "clear one of them first, then link again") from None
            sessions.end_link(session.id)
            tid = db.ensure_tenant(con, caller)
            providers = [i.provider for i in db.tenant_identities(con, tid)]
        # `kept` = whose graph both sign-ins now open.
        return {**preview, "linked": True, "providers": providers,
                "kept": "this" if joined == "other" else "other"}

    @api.post("/auth/unlink")
    def unlink(body: UnlinkIn, caller: db.Identity = CALLER):
        """Detach every sign-in of one provider from the caller's account
        (their sessions end; the next sign-in with it starts a fresh, empty
        account). Never the caller's own provider, never the last way in."""
        if body.provider == caller.provider:
            raise HTTPException(400, "you are signed in with that — unlink it "
                                     "from another sign-in")
        with lock:
            tid = db.ensure_tenant(con, caller)
            gone = [i for i in db.tenant_identities(con, tid)
                    if i.provider == body.provider]
            if not gone:
                raise HTTPException(404, f"no {body.provider} sign-in is linked")
            for identity in gone:
                db.unlink_identity(con, tid, identity)
            providers = [i.provider for i in db.tenant_identities(con, tid)]
        return {"unlinked": body.provider, "providers": providers}

    # Expose for tests that need to inject tenant without going through Depends.
    # test seam: an engine for an identity (`provider:subject` or Identity)
    app.state.make_engine = lambda ident: _require_tenant(  # type: ignore[attr-defined]
        ident if isinstance(ident, db.Identity) else db.Identity.parse(ident))
    app.state.lock = lock                    # type: ignore[attr-defined]
    app.state.sessions = sessions            # test seam: its clock  # type: ignore[attr-defined]
    app.state.allowance = allowance          # test seam: its clock  # type: ignore[attr-defined]
    app.include_router(api)     # after every route is declared on it
    app.mount(PAGE_PATH, _PageFiles(directory=miniapp.STATIC_DIR, html=True),
              name="page")
    return app


def main(argv: list[str] | None = None) -> int:
    """`relation-os serve [--config PATH]`. Needs the [server] extra."""
    import uvicorn
    args = sys.argv[1:] if argv is None else argv
    cfg = cfg_mod.load_for_cli(cfg_mod.config_path(args))
    problem = cfg.server.startup_error()
    if problem:                  # fail closed: never serve an open API by default
        raise SystemExit(f"refusing to start: {problem}")
    try:
        backups = cfg.backup.schedule(cfg.db_path)
    except cfg_mod.ConfigError as exc:
        raise SystemExit(f"config error: {exc}") from None
    try:
        app = create_app(cfg)
    except (db.SchemaError, OSError) as exc:  # newer/legacy schema, unreadable file
        raise SystemExit(f"database error: {exc}") from None
    if backups is not None:
        backups.start()
    uvicorn.run(app, host=cfg.server.host, port=cfg.server.port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
