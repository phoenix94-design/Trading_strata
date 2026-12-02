"""Several accounts per broker (Zerodha x2, Angel One), the Zerodha token handling and TOTP."""
import argparse
import os
from datetime import datetime
from types import SimpleNamespace

import pytest

from strata.accounts import env_name, env_value, file_suffix, platform_key, split_platform
from strata.config import config_path, load_settings, trading_mode
from strata.totp import totp

TODAY = datetime.now().strftime("%Y-%m-%d")


# ---------------- names ----------------
def test_platform_names():
    assert split_platform("zerodha") == ("zerodha", "")
    assert split_platform("zerodha-2") == ("zerodha", "2")
    assert split_platform("angelone-mom") == ("angelone", "mom")
    with pytest.raises(ValueError):
        split_platform("zerodha-Two!")
    assert env_name("KITE_API_KEY", "") == "KITE_API_KEY" and env_name("KITE_API_KEY", "2") == "KITE_API_KEY_2"
    assert env_value({"KITE_API_KEY_2": " abc "}, "KITE_API_KEY", "2") == "abc"
    assert file_suffix("") == "" and file_suffix("2") == "_2" and platform_key("zerodha-2") == "ZERODHA_2"


def test_each_account_goes_live_on_its_own():
    env = {"TRADING_MODE": "paper", "TRADING_MODE_ZERODHA_2": "live"}
    assert trading_mode(env, "zerodha-2") == "live" and trading_mode(env, "zerodha") == "paper"
    assert trading_mode({"TRADING_MODE_ZERODHA": "live"}, "zerodha-2") == "live"           # broker-wide
    assert trading_mode({"TRADING_MODE_ZERODHA": "live", "TRADING_MODE_ZERODHA_2": "paper"}, "zerodha-2") == "paper"
    assert trading_mode({}, "angelone") == "paper"
    with pytest.raises(ValueError):
        trading_mode({"TRADING_MODE": "yes"}, "zerodha")


def test_config_falls_back_to_the_broker_file(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "zerodha.yaml").write_text("symbols: [NIFTYBEES]\ninterval: 1h\n")
    assert config_path("zerodha-2", tmp_path).name == "zerodha.yaml"
    (tmp_path / "config" / "zerodha-2.yaml").write_text("symbols: [BANKBEES]\ninterval: 1h\n")
    assert config_path("zerodha-2", tmp_path).name == "zerodha-2.yaml"
    for k in [k for k in os.environ if k.startswith("TRADING_MODE")]:
        monkeypatch.delenv(k)
    s = load_settings("zerodha-2", tmp_path)
    assert (s.broker, s.account, s.symbols, s.mode) == ("zerodha", "2", ["BANKBEES"], "paper")


def test_main_accepts_account_platforms():
    from main import platform_arg
    for ok in ("zerodha", "zerodha-2", "angelone", "angelone-mom", "binance_trades"):
        assert platform_arg(ok) == ok
    for bad in ("kraken", "zerodha-", "zerodha-2!", "zerodha-TWO"):
        with pytest.raises(argparse.ArgumentTypeError):
            platform_arg(bad)


# ---------------- TOTP (RFC 6238 test vectors, SHA-1) ----------------
def test_totp_matches_rfc_6238():
    secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"                    # base32 of "12345678901234567890"
    assert totp(secret, at=59, digits=8) == "94287082"
    assert totp(secret, at=1111111109, digits=8) == "07081804"
    assert totp(secret, at=1234567890, digits=8) == "89005924"
    assert totp(secret.lower(), at=59) == "287082"                 # 6 digits, case and padding tolerant


# ---------------- Zerodha per account ----------------
def zerodha_settings(tmp_path, account="2", **env):
    return SimpleNamespace(account=account, env={"KITE_API_KEY": "key1", "KITE_API_KEY_2": "key2", **env},
                           cfg={"exchange": "NSE"}, state_dir=tmp_path)


def test_zerodha_second_account_uses_its_own_key_and_token(tmp_path):
    from strata.brokers.zerodha import Zerodha
    from strata.state import save_json
    z = Zerodha(zerodha_settings(tmp_path), tmp_path)
    assert z.api_key == "key2" and z.token_path.name == "zerodha_token_2.json"
    assert z.pos_path.name == "live_zerodha_2.json" and "strata.zerodha_login 2" in z.login_hint
    assert not z.ready()
    save_json(tmp_path / "zerodha_token_2.json", {"access_token": "tok", "date": TODAY})
    assert z.ready() and z.kite.api_key == "key2"
    first = Zerodha(zerodha_settings(tmp_path, account=""), tmp_path)
    assert first.api_key == "key1" and first.token_path.name == "zerodha_token.json" and not first.ready()


def test_zerodha_rejected_token_is_dropped(tmp_path):
    from kiteconnect.exceptions import TokenException
    from strata.brokers.zerodha import Zerodha
    from strata.state import save_json
    z = Zerodha(zerodha_settings(tmp_path), tmp_path)
    save_json(z.token_path, {"access_token": "old", "date": TODAY})
    assert z.ready()

    def boom(*a, **kw):
        raise TokenException("Incorrect `api_key` or `access_token`.")
    z.kite.ltp = boom
    with pytest.raises(TokenException):
        z.last_price("NIFTYBEES")
    assert not z.token_path.exists() and z.token_path.with_suffix(".expired").exists() and not z.ready()


def test_zerodha_login_saves_a_private_token_for_the_account(tmp_path, monkeypatch):
    import strata.zerodha_login as zl

    class FakeKite:
        def __init__(self, api_key):
            self.api_key = api_key

        def login_url(self):
            return f"https://kite.zerodha.com/connect/login?api_key={self.api_key}"

        def generate_session(self, req, api_secret):
            assert (self.api_key, req, api_secret) == ("key2", "REQ", "sec2")
            return {"access_token": "AT2", "user_id": "AB1234"}

    import kiteconnect
    monkeypatch.setattr(kiteconnect, "KiteConnect", FakeKite)
    monkeypatch.setattr(zl, "load_settings", lambda platform: SimpleNamespace(
        env={"KITE_API_KEY_2": "key2", "KITE_API_SECRET_2": "sec2"}, state_dir=tmp_path))
    monkeypatch.setattr("builtins.input", lambda prompt="": "REQ")
    zl.main("2")
    path = tmp_path / "zerodha_token_2.json"
    assert path.exists() and oct(path.stat().st_mode & 0o777) == "0o600"
    assert '"AT2"' in path.read_text() and TODAY in path.read_text()


# ---------------- engine waits for the morning login (paper too) ----------------
def test_engine_waits_for_login_in_paper_mode(tmp_path):
    from strata.brokers.paper import PaperBroker
    from strata.config import Settings
    from strata.engine import Engine
    from strata.risk import RiskConfig

    class NeedsLogin:
        login_hint = "Angel One login needed: run venv/bin/python -m strata.angel_login"

        def ready(self):
            return False

        def candles(self, *a):
            raise AssertionError("no market data before login")

    s = Settings("angelone", "paper", {"strategy": {"name": "ema_trend"}, "interval": "1h"}, {}, RiskConfig(),
                 tmp_path, tmp_path, 100000, ["NIFTYBEES"], "angelone", "")
    data = NeedsLogin()
    eng = Engine(s, PaperBroker("angelone", data, tmp_path, 100000), data)
    eng.market_open = lambda now=None: True
    assert eng.tick() == "waiting for login"


def test_every_nse_account_keeps_market_hours(tmp_path):
    from strata.config import Settings
    from strata.engine import Engine
    from strata.risk import RiskConfig
    sunday, monday_10am = datetime(2026, 11, 29, 10, 0), datetime(2026, 11, 30, 10, 0)
    for platform, broker in (("zerodha", "zerodha"), ("zerodha-2", "zerodha"), ("angelone", "angelone"),
                             ("coindcx", "coindcx")):
        s = Settings(platform, "paper", {"strategy": {"name": "ema_trend"}, "interval": "1h"}, {}, RiskConfig(),
                     tmp_path, tmp_path, 100000, ["X"], broker, platform.partition("-")[2])
        eng = Engine(s, None, None)
        assert eng.market_open(monday_10am)
        assert eng.market_open(sunday) == (broker == "coindcx")        # NSE accounts are closed on Sunday


# ---------------- candle schedule, error logging, login reminder ----------------
def _engine(tmp_path, data=None, interval="1h"):
    from strata.brokers.paper import PaperBroker
    from strata.config import Settings
    from strata.engine import Engine
    from strata.risk import RiskConfig
    s = Settings("angelone", "paper", {"strategy": {"name": "ema_trend"}, "interval": interval}, {}, RiskConfig(),
                 tmp_path, tmp_path, 100000, ["NIFTYBEES", "BANKBEES"], "angelone", "")
    return Engine(s, PaperBroker("angelone", data, tmp_path, 100000) if data else None, data)


def test_candles_are_asked_for_only_when_one_has_closed(tmp_path):
    eng = _engine(tmp_path)
    t = lambda h, m=0, s=0, d=2: datetime(2026, 12, d, h, m, s).timestamp()
    # last closed candle opened 10:15; the one forming now (11:15) closes at 12:15
    assert eng.next_fetch_time(t(10, 15), t(11, 16)) == t(12, 15, 20)
    # the 10:15 candle is late at 11:15:20: look again each minute for a few minutes
    assert eng.next_fetch_time(t(9, 15), t(11, 15, 20)) == t(11, 16, 20)
    assert eng.next_fetch_time(t(9, 15), t(11, 21)) == t(12, 15, 20)              # then wait for the next one
    # morning: yesterday's 15:15 candle is the last one; check briefly after the open, then at 10:15
    assert eng.next_fetch_time(t(15, 15, d=1), t(9, 16)) == t(9, 17)
    assert eng.next_fetch_time(t(15, 15, d=1), t(9, 21)) == t(10, 15, 20)
    assert _engine(tmp_path, interval="1d").next_fetch_time(t(0, 0), t(11, 0)) == t(11, 30)


def test_engine_skips_the_candle_call_until_it_is_due(tmp_path, monkeypatch):
    from strata.models import Candle
    calls = []

    class Data:
        def candles(self, symbol, interval, limit):
            calls.append(symbol)
            return [Candle(int(datetime(2026, 12, 2, 10, 15).timestamp()), 1, 1, 1, 1)]

        def last_price(self, symbol):
            return 1.0

    eng = _engine(tmp_path, Data())
    monkeypatch.setattr("strata.engine.time.time", lambda: datetime(2026, 12, 2, 11, 16).timestamp())
    eng.market_open = lambda now=None: True
    eng.tick()
    eng.tick()                                                       # a minute later in the loop: no new calls
    assert calls == ["NIFTYBEES", "BANKBEES"]
    monkeypatch.setattr("strata.engine.time.time", lambda: datetime(2026, 12, 2, 12, 15, 21).timestamp())
    eng.tick()
    assert calls == ["NIFTYBEES", "BANKBEES", "NIFTYBEES", "BANKBEES"]


def test_repeated_broker_errors_are_one_line_each_ten_minutes(tmp_path, caplog, monkeypatch):
    from strata.brokers.angelone import AngelRateLimit
    eng = _engine(tmp_path)
    now = [1_000_000.0]
    monkeypatch.setattr("strata.engine.time.time", lambda: now[0])
    with caplog.at_level("WARNING", logger="strata"):
        for _ in range(5):
            eng.report("NIFTYBEES", AngelRateLimit("Angel One candles: rate limit"))
            now[0] += 60
        now[0] += 600
        eng.report("NIFTYBEES", AngelRateLimit("Angel One candles: rate limit"))
    lines = [r for r in caplog.records if r.name == "strata"]
    assert len(lines) == 2 and lines[0].exc_info is None                     # no traceback for broker errors
    assert "4 more like it" in lines[1].getMessage()
    caplog.clear()
    with caplog.at_level("ERROR", logger="strata"):
        eng.report("BANKBEES", KeyError("ltp"))                              # a bug: keep the traceback
    assert caplog.records[0].exc_info is not None


def test_missing_login_is_logged_every_half_hour(tmp_path, caplog, monkeypatch):
    class NeedsLogin:
        login_hint = "Zerodha login needed: run venv/bin/python -m strata.zerodha_login"

        def ready(self):
            return False

    eng = _engine(tmp_path, NeedsLogin())
    eng.market_open = lambda now=None: True
    now = [1_000_000.0]
    monkeypatch.setattr("strata.engine.time.time", lambda: now[0])
    with caplog.at_level("WARNING", logger="strata"):
        for _ in range(31):
            eng.tick()
            now[0] += 60
    warnings = [r.getMessage() for r in caplog.records if "login needed" in r.getMessage()]
    assert len(warnings) == 2 and "strata.zerodha_login" in warnings[0]
