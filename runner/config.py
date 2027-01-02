"""The runner's config file (config.example.toml says what each value is)."""
from __future__ import annotations

import os
import stat
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path


_OLD_LIMIT = "max_searches"         # of before v1.0.11: read as max_paid_searches when that is not there


class Bad(Exception):
    """The config cannot be used; the sentence names the setting, never a file's content."""


@dataclass
class Config:
    project: str = ""
    service_account_file: str = ""
    agent_secret: str = "aiui-agent-key"
    mcp_url: str = "http://127.0.0.1:8001"
    gateway_url: str = "http://127.0.0.1:8110"
    gateway_key_file: str = ""
    serper_key_file: str = ""
    models: list = field(default_factory=list)
    shopping_sites: list = field(default_factory=lambda: ["canadacomputers"])
    excluded_sellers: list = field(default_factory=list)
    usd_to_cad: float = 1.37
    every_hours: float = 4.0
    max_free_searches: int = 20
    max_paid_searches: int = 2
    max_model_calls: int = 12
    max_minutes: float = 12.0
    run_now_per_day: int = 0
    run_now_gap_minutes: float = 5.0
    hide_reshow_drop_percent: float = 10.0
    search_timeout_s: float = 75.0
    model_timeout_s: float = 120.0
    model_max_tokens: int = 6000
    cache_dir: str = "~/.cache/aiui-agents"

    def path(self, name) -> Path:
        return Path(getattr(self, name)).expanduser()


def load(path) -> Config:
    try:
        said = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as e:
        raise Bad(f"the config file cannot be read ({type(e).__name__})") from None
    except (tomllib.TOMLDecodeError, UnicodeDecodeError):
        raise Bad("the config file is not TOML") from None
    kinds = {f.name: type(getattr(Config(), f.name)) for f in fields(Config)}
    kinds[_OLD_LIMIT] = int
    for name, value in said.items():
        if name not in kinds:
            raise Bad(f"unknown setting: {name}")
        kind = kinds[name]
        if kind is float and type(value) is int:
            said[name] = value = float(value)
        if type(value) is not kind:
            raise Bad(f"{name} must be {'a list' if kind is list else kind.__name__}")
        if kind is list and not all(isinstance(v, str) and v for v in value):
            raise Bad(f"{name} must be a list of names")
        if kind in (int, float) and value < 0:
            raise Bad(f"{name} cannot be negative")
    old = said.pop(_OLD_LIMIT, None)
    if old is not None:
        said.setdefault("max_paid_searches", old)
    cfg = Config(**said)
    for name in ("project", "service_account_file"):
        if not getattr(cfg, name):
            raise Bad(f"{name} is not set")
    if not cfg.usd_to_cad:
        raise Bad("usd_to_cad must be above zero")
    if cfg.models and not cfg.gateway_key_file:
        raise Bad("models are named, but gateway_key_file is not set")
    return cfg


def private(path: Path, name: str) -> Path:
    """This path, if it is a file that its owner alone can read."""
    try:
        mode = os.stat(path).st_mode
    except OSError as e:
        raise Bad(f"{name}: no such file, or not readable ({type(e).__name__})") from None
    if not stat.S_ISREG(mode) or mode & 0o077:
        raise Bad(f"{name}: must be a file that only its owner can read (chmod 400)")
    return path
