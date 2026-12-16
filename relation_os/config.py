"""YAML config loader. Single source of truth for all settings — no env vars.

Search order: explicit path arg > ./config.yaml > ./config.example.yaml
"""
from __future__ import annotations

import ipaddress
import os
from dataclasses import dataclass, field

import yaml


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
                        "characters — generate one with: python -c \"import "
                        "secrets; print(secrets.token_urlsafe(32))\"")
            return None
        if self.allow_unauthenticated and _is_loopback(self.host):
            return None
        if self.allow_unauthenticated:
            return (f"server.allow_unauthenticated is honored only on a loopback "
                    f"bind, not host {self.host!r} — set server.internal_token")
        return ("server.internal_token is empty, so anyone who can reach the API "
                "could read or erase any user's graph. Set it (the bot reads the "
                "same config and sends it): python -c \"import secrets; "
                "print(secrets.token_urlsafe(32))\". For a localhost-only dev "
                "run, set server.allow_unauthenticated: true instead.")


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


@dataclass
class BriefingConfig:
    """Proactive briefing push (v1 roadmap). Off by default. The bot polls the
    server's /due-briefings for each allowed user and pushes what's due; the
    server dedups per fact per day so polling is safe to repeat."""
    enabled: bool = False
    within_days: int = 3            # look-ahead window for dated facts/loops
    hour: int = 8                   # intended local push hour (tenant tz)
    poll_seconds: int = 3600        # scheduler cadence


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


def load(path: str | None = None) -> Config:
    for candidate in ([path] if path else ["config.yaml", "config.example.yaml"]):
        if candidate and os.path.exists(candidate):
            with open(candidate) as f:
                raw = yaml.safe_load(f) or {}
            return Config(
                db_path=(raw.get("db") or {}).get("path", "relation_os.db"),
                media_dir=(raw.get("db") or {}).get("media_dir", "media"),
                stt=STTConfig(**{k: v for k, v in (raw.get("stt") or {}).items()
                                 if k in STTConfig.__dataclass_fields__}),
                embed=EmbedConfig(**{k: v for k, v in (raw.get("embed") or {}).items()
                                     if k in EmbedConfig.__dataclass_fields__}),
                llm=LLMConfig(**{k: v for k, v in (raw.get("llm") or {}).items()
                                 if k in LLMConfig.__dataclass_fields__}),
                server=ServerConfig(**{k: v for k, v in (raw.get("server") or {}).items()
                                       if k in ServerConfig.__dataclass_fields__}),
                telegram=TelegramConfig(**{k: v for k, v in (raw.get("telegram") or {}).items()
                                           if k in TelegramConfig.__dataclass_fields__}),
                briefing=BriefingConfig(**{k: v for k, v in (raw.get("briefing") or {}).items()
                                           if k in BriefingConfig.__dataclass_fields__}),
            )
    return Config()


def build_extractor(cfg: Config):
    """Extractor factory from config. 'rule' needs no network/key."""
    if cfg.llm.provider == "rule":
        from .extract import RuleExtractor
        return RuleExtractor()
    from .llm_extract import LLMExtractor
    key = _llm_key(cfg)
    return LLMExtractor(provider=cfg.llm.provider, model=cfg.llm.model, api_key=key)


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


def build_llm(cfg: Config):
    """LLMClient for synthesis, or None when provider is 'rule' (no LLM)."""
    if cfg.llm.provider == "rule":
        return None
    from .llm import LLMClient
    key = _llm_key(cfg)
    return LLMClient(provider=cfg.llm.provider, model=cfg.llm.model, api_key=key)


def _llm_key(cfg: Config) -> str:
    """Return the configured provider's API key; config.yaml is the only source."""
    return {
        "anthropic": cfg.llm.anthropic_api_key,
        "groq": cfg.llm.groq_api_key,
        "gemini": cfg.llm.gemini_api_key,
    }.get(cfg.llm.provider, "")
