"""YAML config loader. Single source of truth for all settings — no env vars.

Search order: explicit path arg > ./config.yaml > ./config.example.yaml
"""
from __future__ import annotations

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
class ServerConfig:
    host: str = "127.0.0.1"
    port: int = 8321
    # Shared secret the bot sends as X-Internal-Token. Empty = trust any
    # caller that supplies X-Telegram-User-Id (localhost/dev). Set a token
    # whenever the server is reachable beyond the bot process.
    internal_token: str = ""


@dataclass
class TelegramConfig:
    bot_token: str = ""
    allowed_user_ids: list[int] = field(default_factory=list)
    server_url: str = "http://127.0.0.1:8321"
    poll_timeout: int = 30


@dataclass
class Config:
    db_path: str = "secondbrain.db"
    media_dir: str = "media"
    llm: LLMConfig = field(default_factory=LLMConfig)
    stt: STTConfig = field(default_factory=STTConfig)
    server: ServerConfig = field(default_factory=ServerConfig)
    telegram: TelegramConfig = field(default_factory=TelegramConfig)


def load(path: str | None = None) -> Config:
    for candidate in ([path] if path else ["config.yaml", "config.example.yaml"]):
        if candidate and os.path.exists(candidate):
            with open(candidate) as f:
                raw = yaml.safe_load(f) or {}
            return Config(
                db_path=(raw.get("db") or {}).get("path", "secondbrain.db"),
                media_dir=(raw.get("db") or {}).get("media_dir", "media"),
                stt=STTConfig(**{k: v for k, v in (raw.get("stt") or {}).items()
                                 if k in STTConfig.__dataclass_fields__}),
                llm=LLMConfig(**{k: v for k, v in (raw.get("llm") or {}).items()
                                 if k in LLMConfig.__dataclass_fields__}),
                server=ServerConfig(**{k: v for k, v in (raw.get("server") or {}).items()
                                       if k in ServerConfig.__dataclass_fields__}),
                telegram=TelegramConfig(**{k: v for k, v in (raw.get("telegram") or {}).items()
                                           if k in TelegramConfig.__dataclass_fields__}),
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


def build_corrector(cfg: Config, eng, synthesizer=None):
    """Corrector factory. 'rule' = deterministic supersession, no network."""
    from .correct import LLMCorrector, RuleCorrector
    client = build_llm(cfg)
    if client is None or synthesizer is None:
        return RuleCorrector(eng)
    return LLMCorrector(eng, client, synthesizer)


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
