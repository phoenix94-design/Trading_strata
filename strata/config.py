import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .accounts import platform_key, split_platform
from .risk import RiskConfig

ROOT = Path(__file__).resolve().parent.parent


def read_env_file(path: Path) -> dict:
    env = {}
    if path.exists():
        for line in path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    return env


@dataclass
class Settings:
    platform: str                 # e.g. zerodha, zerodha-2, angelone
    mode: str
    cfg: dict
    env: dict
    risk: RiskConfig
    state_dir: Path
    log_dir: Path
    paper_cash: float
    symbols: list = field(default_factory=list)
    broker: str = ""              # zerodha
    account: str = ""             # "2" for zerodha-2, "" for the first account


def trading_mode(env, platform):
    """Most specific switch wins: TRADING_MODE_ZERODHA_2, then TRADING_MODE_ZERODHA, then TRADING_MODE.
    So one account can go live while the others stay on paper."""
    broker, _ = split_platform(platform)
    for key in (f"TRADING_MODE_{platform_key(platform)}", f"TRADING_MODE_{broker.upper()}", "TRADING_MODE"):
        if env.get(key):
            mode = env[key].strip().lower()
            if mode not in ("paper", "live"):
                raise ValueError(f"{key} must be paper or live")
            return mode
    return "paper"


def config_path(platform, root=ROOT):
    """config/zerodha-2.yaml if it exists, else the broker's config/zerodha.yaml."""
    own = root / "config" / f"{platform}.yaml"
    return own if own.exists() else root / "config" / f"{split_platform(platform)[0]}.yaml"


def load_settings(platform: str, root: Path = ROOT) -> Settings:
    broker, account = split_platform(platform)
    cfg = yaml.safe_load(config_path(platform, root).read_text())
    # systemd's EnvironmentFile already exported .env; reading it too makes manual runs work
    env = {**read_env_file(root / ".env"), **os.environ}
    mode = trading_mode(env, platform)
    state_dir, log_dir = root / "state", root / "logs"
    state_dir.mkdir(exist_ok=True)
    log_dir.mkdir(exist_ok=True)
    return Settings(platform, mode, cfg, env, RiskConfig(**cfg.get("risk", {})), state_dir, log_dir,
                    float(cfg.get("paper_cash", 100000)), cfg["symbols"], broker, account)
