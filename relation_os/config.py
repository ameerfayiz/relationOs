"""YAML config loader. Single source of truth for all settings — no env vars.

Search order: an explicit path (which MUST exist) > ./config.yaml > built-in
defaults. The packaged template (`config.example.yaml`, written out by
`relation-os init-config`) documents every key and its default, and is pinned
equal to the defaults by test. Unknown keys are refused, never ignored: a
misspelled `allowed_user_ids` would otherwise open the bot to everyone.

This module is also the composition root: every factory that turns config into
a live object (`build_*`, `open_store`) lives here and nowhere else.
"""
from __future__ import annotations

import ipaddress
import os
import re
import secrets
import sqlite3
from dataclasses import dataclass, field
from importlib import resources
from typing import NamedTuple

import yaml

DEFAULT_PATH = "config.yaml"
TEMPLATE = "config.example.yaml"          # package data, beside this module


@dataclass
class LLMConfig:
    provider: str = "rule"          # rule | anthropic | groq | gemini
    model: str | None = None
    anthropic_api_key: str = ""
    groq_api_key: str = ""
    gemini_api_key: str = ""


@dataclass
class STTConfig:
    provider: str = "groq"
    model: str = "whisper-large-v3-turbo"


@dataclass
class EmbedConfig:
    """Which vector space facts live in. 'hash' = the offline lexical default
    (pinned by tests); 'gemini' = semantic (reuses llm.gemini_api_key).
    t_retract/t_ask override correction thresholds — the hashing embedder's
    0.45/0.25 are calibrated to lexical scores and MUST be re-tuned when the
    embedder becomes semantic (see relation_os.calibrate)."""
    provider: str = "hash"          # hash | gemini
    t_retract: float | None = None
    t_ask: float | None = None


# A shared secret short enough to guess is no secret: 24 chars of
# `secrets.token_urlsafe` is ~144 bits.
MIN_TOKEN_LEN = 24
_TOKEN_HINT = ("`relation-os init-config` writes a config with one; for an "
               "existing config: python -c \"import secrets; "
               "print(secrets.token_urlsafe(32))\"")


@dataclass
class ServerConfig:
    host: str = "127.0.0.1"
    port: int = 8321
    # Shared secret the bot sends as X-Internal-Token. REQUIRED to launch the
    # server (`startup_error`): without it any caller holding a Telegram id
    # reads and erases that user's graph.
    internal_token: str = ""
    # Dev-only escape hatch: launch without a token. Honored only on a
    # loopback bind — and even there it is the operator's explicit promise that
    # no reverse proxy forwards to this port.
    allow_unauthenticated: bool = False
    # Write the text sent to the model (the user's own facts, names and the
    # question) into the server log. Off by default: the log of a hosted server
    # is read by operators and shipped to log stores — every tenant's private
    # graph has no business there. The size line is always logged.
    log_prompts: bool = False

    def startup_error(self) -> str | None:
        """Why this server must not start, or None.

        A loopback bind does NOT mean only local callers: a hosted server binds
        127.0.0.1 behind its reverse proxy and serves the internet from there.
        So the token is required everywhere, and only an explicit dev opt-in on
        a loopback bind may skip it — never inferred from the bind address.
        """
        if self.internal_token:
            if len(self.internal_token) < MIN_TOKEN_LEN:
                return (f"server.internal_token is shorter than {MIN_TOKEN_LEN} "
                        f"characters — {_TOKEN_HINT}")
            return None
        if self.allow_unauthenticated and _is_loopback(self.host):
            return None
        if self.allow_unauthenticated:
            return (f"server.allow_unauthenticated is honored only on a loopback "
                    f"bind, not host {self.host!r} — set server.internal_token")
        return ("server.internal_token is empty, so anyone who can reach the API "
                "could read or erase any user's graph. Set it (the bot reads the "
                f"same config and sends it) — {_TOKEN_HINT}. For a localhost-only "
                "dev run, set server.allow_unauthenticated: true instead.")


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False              # a hostname: cannot prove it is loopback


@dataclass
class TelegramConfig:
    bot_token: str = ""
    allowed_user_ids: list[int] = field(default_factory=list)
    server_url: str = "http://127.0.0.1:8321"
    poll_timeout: int = 30
    webapp_url: str = ""            # the Mini App page (https://<host>/app/); "" = none

    def menu_button(self) -> dict | None:
        """The bot's chat menu button opening the Mini App, or None when no
        page is configured. Telegram opens only https pages, so any other URL
        fails the start instead of a button that silently does nothing."""
        if not self.webapp_url:
            return None
        if not self.webapp_url.startswith("https://"):
            raise ConfigError("telegram.webapp_url must be an https:// URL "
                              "(Telegram opens Mini Apps over https only)")
        return {"type": "web_app", "text": "Open",
                "web_app": {"url": self.webapp_url}}


@dataclass
class BriefingConfig:
    """Proactive briefing push (v1 roadmap). Off by default. The bot polls the
    server's /due-briefings for each allowed user and pushes what's due; the
    server dedups per fact per day so polling is safe to repeat."""
    enabled: bool = False
    within_days: int = 3            # look-ahead window for dated facts/loops
    hour: int = 8                   # digests wait for this local hour (tenant tz)
    quiet_start: int = 22           # quiet hours [start, end), tenant tz: only
    quiet_end: int = 7              # timed reminders push inside them; equal = none
    poll_seconds: int = 60          # how often the bot asks; the server decides timing
    opener: bool = False            # one LLM line per keep-in-touch push (needs llm.provider)

    def policy(self):
        """The server's push timing (engine.PushPolicy); a bad hour fails the
        start instead of silently never pushing."""
        from .engine import PushPolicy
        for name in ("hour", "quiet_start", "quiet_end"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) \
                    or not 0 <= value <= 23:
                raise ConfigError(f"briefing.{name} must be an hour 0-23, "
                                  f"got {value!r}")
        return PushPolicy(self.hour, self.quiet_start, self.quiet_end)


@dataclass
class ProfileConfig:
    """The note-taker's own card (`/me`). The computed profile is always on;
    `summary` adds a few model-phrased sentences on top, each citing what it
    rests on (one LLM call when the profile has moved, at most weekly)."""
    summary: bool = False


@dataclass
class ChatConfig:
    """Conversation niceties. `small_talk`: a greeting or "thanks" gets a
    friendly model-phrased reply that teaches one feature the user has not
    met yet (one LLM call per small-talk message; without a model, the tip
    alone)."""
    small_talk: bool = True


@dataclass
class AuthConfig:
    """App sign-in (the phone app; the bot and the Mini App need none of it).
    `oidc_clients` maps an identity provider in `auth.OIDC_PROVIDERS` to the
    OAuth client ids this deployment's apps sign in with — an ID token issued
    to any other app is refused. Empty = app sign-in off."""
    oidc_clients: dict = field(default_factory=dict)


@dataclass
class BackupConfig:
    """Scheduled copies of the database, made by the server while it serves
    (backups.BackupSchedule). `every_hours: 0` = none."""
    every_hours: float = 24
    keep: int = 7
    dir: str = ""                   # "" = <db dir>/backups

    def schedule(self, db_path: str):
        """The BackupSchedule these ask for, or None; a bad number fails the
        start instead of silently never backing up."""
        from .backups import BackupSchedule
        for name, kinds, least in (("every_hours", (int, float), 0), ("keep", int, 1)):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, kinds) \
                    or not least <= value < float("inf"):
                raise ConfigError(f"backup.{name} must be a number, {least} or "
                                  f"more, got {value!r}")
        if not self.every_hours:
            return None
        return BackupSchedule(db_path, self.every_hours * 3600, self.keep,
                              self.dir or None)


@dataclass
class LimitsConfig:
    """What one user may take of a server they share. 0 = no limit."""
    model_tokens_per_day: int = 1_000_000   # allowance.Allowance, each user, UTC day
    upload_mb: int = 50             # the largest file (photo, recording, import)

    def check(self) -> "LimitsConfig":
        """These limits, or a ConfigError: a bad number fails the start
        instead of silently limiting nothing."""
        for name in self.__dataclass_fields__:
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ConfigError(f"limits.{name} must be a whole number, 0 or "
                                  f"more, got {value!r}")
        return self


@dataclass
class Config:
    db_path: str = "relation_os.db"
    media_dir: str = "media"
    llm: LLMConfig = field(default_factory=LLMConfig)
    stt: STTConfig = field(default_factory=STTConfig)
    embed: EmbedConfig = field(default_factory=EmbedConfig)
    server: ServerConfig = field(default_factory=ServerConfig)
    telegram: TelegramConfig = field(default_factory=TelegramConfig)
    briefing: BriefingConfig = field(default_factory=BriefingConfig)
    profile: ProfileConfig = field(default_factory=ProfileConfig)
    chat: ChatConfig = field(default_factory=ChatConfig)
    auth: AuthConfig = field(default_factory=AuthConfig)
    backup: BackupConfig = field(default_factory=BackupConfig)
    limits: LimitsConfig = field(default_factory=LimitsConfig)


class ConfigError(ValueError):
    """The config file cannot be used as written. Entry points turn it into a
    one-line exit message (`load_for_cli`), never a traceback."""


_SECTIONS = {"llm": LLMConfig, "stt": STTConfig, "embed": EmbedConfig,
             "server": ServerConfig, "telegram": TelegramConfig,
             "briefing": BriefingConfig, "profile": ProfileConfig,
             "chat": ChatConfig, "auth": AuthConfig, "backup": BackupConfig,
             "limits": LimitsConfig}
_DB_KEYS = {"path": "db_path", "media_dir": "media_dir"}   # yaml key -> field


def load(path: str | None = None) -> Config:
    """Read the config. An explicit `path` must exist: a typo'd --config used
    to fall back silently to defaults — a server on an empty database in the
    working directory. With no path, ./config.yaml, else built-in defaults."""
    if path is None:
        if not os.path.exists(DEFAULT_PATH):
            return Config()
        path = DEFAULT_PATH
    try:
        with open(path) as f:
            raw = yaml.safe_load(f)
    except FileNotFoundError:
        raise ConfigError(f"config file not found: {path}") from None
    except OSError as exc:      # unreadable by this user, or a directory
        raise ConfigError(f"cannot read config file {path}: {exc.strerror}") from None
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path} is not valid YAML: {exc}") from None
    return from_dict(raw or {}, source=path)


def from_dict(raw: dict, source: str = "config") -> Config:
    """Build a Config from parsed YAML, refusing anything it does not know."""
    if not isinstance(raw, dict):
        raise ConfigError(f"{source}: expected a mapping of sections")
    unknown = sorted(set(raw) - {"db", *_SECTIONS})
    if unknown:
        raise ConfigError(f"{source}: unknown section(s) {unknown}; "
                          f"known: {sorted(['db', *_SECTIONS])}")

    def section(name: str, known) -> dict:
        body = raw.get(name) or {}
        if not isinstance(body, dict):
            raise ConfigError(f"{source}: '{name}' must be a mapping")
        bad = sorted(set(body) - set(known))
        if bad:
            raise ConfigError(f"{source}: unknown key(s) {bad} in '{name}'; "
                              f"known: {sorted(known)}")
        return body

    kwargs = {_DB_KEYS[k]: v for k, v in section("db", _DB_KEYS).items()}
    for name, cls in _SECTIONS.items():
        kwargs[name] = cls(**section(name, cls.__dataclass_fields__))
    return Config(**kwargs)


def config_path(args: list[str]) -> str | None:
    """The config path an entry point was given: `--config PATH`,
    `--config=PATH`, or (the older form) a bare first argument."""
    for i, a in enumerate(args):
        if a == "--config":
            if i + 1 >= len(args):
                raise ConfigError("--config needs a path")
            return args[i + 1]
        if a.startswith("--config="):
            return a.split("=", 1)[1]
    return args[0] if args and not args[0].startswith("-") else None


def split_config_arg(args: list[str]) -> tuple[str | None, list[str]]:
    """Pull `--config PATH` out of a command's arguments, keeping the rest in
    order — for the CLI, whose first positional is the command, not a path."""
    out, path, it = [], None, iter(args)
    for a in it:
        if a == "--config":
            path = next(it, None)
            if path is None:
                raise ConfigError("--config needs a path")
        elif a.startswith("--config="):
            path = a.split("=", 1)[1]
        else:
            out.append(a)
    return path, out


def load_for_cli(path: str | None) -> Config:
    """`load` for an entry point: a config problem exits with one line."""
    try:
        return load(path)
    except ConfigError as exc:
        raise SystemExit(f"config error: {exc}") from None


def template_text() -> str:
    """The packaged, fully commented config template."""
    return resources.files(__package__).joinpath(TEMPLATE).read_text()


# Values `render_config` rewrites in the template. Each key must occur exactly
# once as `<indent>key: value`, so a template edit that breaks that fails loudly.
DOCKER_OVERRIDES = {"path": "/data/relation_os.db", "media_dir": "/data/media",
                    "host": "0.0.0.0", "server_url": "http://server:8321"}


def render_config(docker: bool = False, token: str | None = None) -> str:
    """A ready-to-edit config.yaml: the template with a freshly generated
    server.internal_token (the server refuses to start without one), and for
    `docker` the container paths and service URL of compose.yaml."""
    overrides = {"internal_token": token or secrets.token_urlsafe(32)}
    if docker:
        overrides.update(DOCKER_OVERRIDES)
    text = template_text()
    for key, value in overrides.items():
        text, n = re.subn(rf"(?m)^(\s*{re.escape(key)}:)[ \t]*[^#\n]*?([ \t]*(#.*)?)$",
                          lambda m: f'{m.group(1)} "{value}"{m.group(2)}', text)
        if n != 1:
            raise ConfigError(f"template must define '{key}' exactly once, found {n}")
    return text


class Store(NamedTuple):
    con: sqlite3.Connection
    embedder: object
    reembedded: int
    upgrade: object = None          # db.Upgrade when `upgrade=True` was asked


def open_store(cfg: Config, *, check_same_thread: bool = True,
               upgrade: bool = False) -> Store:
    """The one way an entry point opens the graph: bring an older schema up to
    date when asked (`upgrade`: backup first — the server does this at startup),
    connect, wait (not fail) on a briefly locked file, and bring the stored
    vectors into the configured embedder's space (invariant 6) before anything
    reads or writes them. Server and CLI both come through here, so neither can
    write vectors from a different space into a shared file. Without
    `upgrade`, an outdated file is refused (`db.SchemaError`), never migrated."""
    from . import db, embed
    up = db.upgrade_file(cfg.db_path) if upgrade else None
    con = db.connect(cfg.db_path, check_same_thread=check_same_thread)
    con.execute("PRAGMA busy_timeout=5000")
    embedder = build_embedder(cfg)
    return Store(con, embedder, embed.reconcile_embedder(con, embedder), up)


def build_extractor(cfg: Config):
    """Extractor factory from config. 'rule' needs no network/key."""
    if cfg.llm.provider == "rule":
        from .extract import RuleExtractor
        return RuleExtractor()
    from .llm_extract import LLMExtractor
    key = _llm_key(cfg)
    return LLMExtractor(provider=cfg.llm.provider, model=cfg.llm.model, api_key=key)


def build_media_store(cfg: Config):
    """The owner of photo files (db.media_dir): where uploads go, what a tenant
    may read back, and what a wipe deletes."""
    from .media import MediaStore
    return MediaStore(cfg.media_dir)


def build_verifiers(cfg: Config) -> dict:
    """App sign-in: provider name → `auth.OIDCVerifier` for every provider
    `auth.oidc_clients` configures (empty = app sign-in off). A typo'd
    provider or a malformed client-id list fails the start."""
    from . import auth
    try:
        return auth.verifiers(cfg.auth.oidc_clients)
    except ValueError as exc:
        raise ConfigError(str(exc)) from None


def build_transcriber(cfg: Config):
    """STT factory. Uses llm.groq_api_key (Groq hosts whisper-large-v3-turbo)."""
    from .stt import GroqTranscriber
    return GroqTranscriber(api_key=cfg.llm.groq_api_key, model=cfg.stt.model)


def build_embedder(cfg: Config):
    """Embedder factory. 'hash' = the offline lexical default (no key/network);
    'gemini' = semantic, reusing llm.gemini_api_key."""
    from .embed import GeminiEmbedder, HashEmbedder
    if cfg.embed.provider == "gemini":
        return GeminiEmbedder(api_key=cfg.llm.gemini_api_key)
    return HashEmbedder()


# Correction thresholds per embedder space. The hash defaults are pinned by
# tests; the semantic starting points are conservative and meant to be replaced
# by `python -m relation_os.calibrate` output committed into config.yaml.
_EMBED_THRESHOLDS = {
    "hash": (0.45, 0.25),
    "gemini": (0.72, 0.55),
}


def correction_thresholds(cfg: Config) -> tuple[float, float]:
    """Resolve (T_RETRACT, T_ASK): explicit config override wins, else the
    per-embedder default."""
    default = _EMBED_THRESHOLDS.get(cfg.embed.provider, _EMBED_THRESHOLDS["hash"])
    t_retract = cfg.embed.t_retract if cfg.embed.t_retract is not None else default[0]
    t_ask = cfg.embed.t_ask if cfg.embed.t_ask is not None else default[1]
    return t_retract, t_ask


def build_corrector(cfg: Config, eng, synthesizer=None):
    """Corrector factory. 'rule' = deterministic supersession, no network."""
    from .correct import LLMCorrector, RuleCorrector
    t_retract, t_ask = correction_thresholds(cfg)
    client = build_llm(cfg)
    if client is None or synthesizer is None:
        return RuleCorrector(eng, t_retract=t_retract, t_ask=t_ask)
    return LLMCorrector(eng, client, synthesizer, t_retract=t_retract, t_ask=t_ask)


def build_intent_classifier(cfg: Config):
    """Intent classifier factory. 'rule' needs no network/key; the LLM
    classifier falls back to the rule one when the model misbehaves."""
    from .intent import LLMIntentClassifier, RuleIntentClassifier
    client = build_llm(cfg)
    return RuleIntentClassifier() if client is None else LLMIntentClassifier(client)


def build_intent_guesser(cfg: Config):
    """The instant reading of a message that lets the server start the work it
    will probably need while the model still classifies it, or None under
    'rule' — classifying is then itself instant."""
    from .intent import RuleIntentClassifier
    return None if cfg.llm.provider == "rule" else RuleIntentClassifier()


def build_llm(cfg: Config):
    """LLMClient for synthesis, or None when provider is 'rule' (no LLM)."""
    if cfg.llm.provider == "rule":
        return None
    from .llm import LLMClient
    key = _llm_key(cfg)
    return LLMClient(provider=cfg.llm.provider, model=cfg.llm.model, api_key=key)


def build_opener(cfg: Config):
    """The suggested-opener phraser for keep-in-touch pushes, or None: off
    by default (`briefing.opener`), and nothing to phrase with under 'rule'."""
    if not cfg.briefing.opener:
        return None
    llm = build_llm(cfg)
    if llm is None:
        return None
    from .answer import Opener
    return Opener(llm)


def build_profile_writer(cfg: Config):
    """The profile summary phraser, or None: off by default
    (`profile.summary`), and nothing to phrase with under 'rule'."""
    if not cfg.profile.summary:
        return None
    llm = build_llm(cfg)
    if llm is None:
        return None
    from .answer import ProfileWriter
    return ProfileWriter(llm)


def build_small_talk(cfg: Config):
    """The small-talk phraser, or None: on by default (`chat.small_talk`),
    and nothing to phrase with under 'rule' — the tip is then sent as is."""
    if not cfg.chat.small_talk:
        return None
    llm = build_llm(cfg)
    if llm is None:
        return None
    from .answer import SmallTalk
    return SmallTalk(llm)


def _llm_key(cfg: Config) -> str:
    """Return the configured provider's API key; config.yaml is the only source."""
    return {
        "anthropic": cfg.llm.anthropic_api_key,
        "groq": cfg.llm.groq_api_key,
        "gemini": cfg.llm.gemini_api_key,
    }.get(cfg.llm.provider, "")
