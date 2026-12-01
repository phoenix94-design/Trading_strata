"""Several accounts at the same broker: names, .env keys and files.

A platform is "<broker>" or "<broker>-<account>", e.g. zerodha, zerodha-2, angelone.
Each account runs as its own service (strata@zerodha-2) with its own:
  .env keys   KITE_API_KEY_2, KITE_API_SECRET_2   (no suffix for the first account: KITE_API_KEY)
  config      config/zerodha-2.yaml, falling back to config/zerodha.yaml
  state/logs  state/zerodha_token_2.json, state/engine_zerodha-2.json, logs/trades_zerodha-2.csv
  live switch TRADING_MODE_ZERODHA_2, then TRADING_MODE_ZERODHA, then TRADING_MODE
"""
import re

ACCOUNT_RE = re.compile(r"^[a-z0-9]{1,16}$")


def split_platform(platform):
    """'zerodha-2' -> ('zerodha', '2'); 'zerodha' -> ('zerodha', '')."""
    broker, _, account = platform.partition("-")
    if account and not ACCOUNT_RE.match(account):
        raise ValueError(f"account name {account!r} must be 1-16 lowercase letters or digits")
    return broker, account


def env_name(base, account):
    """The .env key for an account: KITE_API_KEY for the first, KITE_API_KEY_2 for account "2"."""
    return f"{base}_{account.upper()}" if account else base


def env_value(env, base, account):
    return (env.get(env_name(base, account)) or "").strip()


def file_suffix(account):
    """'' for the first account, '_2' for account "2" (keeps the original file names working)."""
    return f"_{account}" if account else ""


def platform_key(platform):
    """zerodha-2 -> ZERODHA_2, for env names such as HC_PING_ZERODHA_2."""
    return platform.upper().replace("-", "_")
