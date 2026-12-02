"""Angel One SmartAPI connector on a fake HTTP server: login (manual and automatic), data, orders, GTT."""
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

import strata.brokers.angelone as ao
from strata.brokers.angelone import AngelError, AngelOne
from strata.totp import totp

SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
TODAY = datetime.now().strftime("%Y-%m-%d")


class Resp:
    def __init__(self, payload, status=200):
        self.payload, self.status_code = payload, status
        self.text = json.dumps(payload)

    def json(self):
        return self.payload


class FakeAngel:
    """Stands in for apiconnect.angelone.in; records (route, headers, body)."""

    def __init__(self, login_ok=True):
        self.calls, self.login_ok, self.session_error = [], login_ok, False
        self.holdings = []

    def request(self, method, url, headers=None, timeout=None, data=None):
        route = next(k for k, v in ao.ROUTES.items() if url.endswith(v))
        body = json.loads(data) if data else None
        self.calls.append((route, headers, body))
        if self.session_error and route != "login":
            return Resp({"status": False, "message": "Invalid Token", "errorcode": "AG8001", "data": None}, 403)
        if route == "login":
            if not self.login_ok:
                return Resp({"status": False, "message": "Invalid totp", "errorcode": "AB1050", "data": None})
            return Resp({"status": True, "message": "SUCCESS", "errorcode": "",
                         "data": {"jwtToken": "Bearer JWT1", "refreshToken": "R1", "feedToken": "F1"}})
        if route == "search":
            return Resp({"status": True, "data": [{"exchange": "NSE", "tradingsymbol": "NIFTYBEES-EQ",
                                                    "symboltoken": "10576"},
                                                   {"exchange": "NSE", "tradingsymbol": "NIFTYBEES-BL",
                                                    "symboltoken": "999"}]})
        if route == "ltp":
            return Resp({"status": True, "data": {"ltp": 280.5}})
        if route == "rms":
            return Resp({"status": True, "data": {"availablecash": "25000.50", "net": "25000.50"}})
        if route == "candles":
            start = datetime(2026, 11, 27, 9, 15)
            rows = [[(start + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M:%S+05:30"), 280 + i, 281 + i, 279 + i,
                     280.5 + i, 1000] for i in range(5)]
            return Resp({"status": True, "data": rows})
        if route == "place":
            return Resp({"status": True, "data": {"orderid": f"ORD{len(self.calls)}", "uniqueorderid": "u"}})
        if route == "gtt_create":
            return Resp({"status": True, "data": {"id": 777}})
        if route == "gtt_cancel":
            return Resp({"status": True, "data": {"id": body["id"]}})
        if route == "holding":
            return Resp({"status": True, "data": self.holdings})
        raise AssertionError(route)

    def bodies(self, route):
        return [b for r, _, b in self.calls if r == route]


def angel(tmp_path, account="", fake=None, **env):
    base = {"ANGEL_API_KEY": "apikey", "ANGEL_CLIENT_CODE": "A123", "SERVER_PUBLIC_IP": "203.0.113.7"}
    if account:
        base = {f"{k}_{account.upper()}" if k != "SERVER_PUBLIC_IP" else k: v for k, v in base.items()}
    s = SimpleNamespace(account=account, env={**base, **env}, cfg={"exchange": "NSE"}, state_dir=tmp_path)
    a = AngelOne(s, tmp_path)
    a.http = fake or FakeAngel()
    return a


# ---------------- login ----------------
def test_manual_login_saves_a_private_session(tmp_path):
    a = angel(tmp_path)
    assert not a.auto_login and not a.ready()                  # no PIN/TOTP secret: waits for a manual login
    a.login("123456", pin="1111")
    route, headers, body = a.http.calls[0]
    assert route == "login" and body == {"clientcode": "A123", "password": "1111", "totp": "123456"}
    assert headers["X-PrivateKey"] == "apikey" and headers["X-UserType"] == "USER" and headers["X-SourceID"] == "WEB"
    assert headers["X-ClientPublicIP"] == "203.0.113.7" and "Authorization" not in headers
    saved = json.loads(a.token_path.read_text())
    assert saved["jwt"] == "JWT1" and saved["date"] == TODAY and oct(a.token_path.stat().st_mode & 0o777) == "0o600"
    assert a.ready()
    a.cash()
    assert a.http.calls[-1][1]["Authorization"] == "Bearer JWT1"


def test_automatic_login_with_pin_and_totp_secret(tmp_path, monkeypatch):
    monkeypatch.setattr(ao.time, "time", lambda: 1_764_500_000.0)
    monkeypatch.setattr("strata.totp.time.time", lambda: 1_764_500_000.0)
    a = angel(tmp_path, ANGEL_PIN="1111", ANGEL_TOTP_SECRET=SECRET)
    assert a.auto_login and a.ready()
    assert a.http.bodies("login") == [{"clientcode": "A123", "password": "1111", "totp": totp(SECRET, at=1_764_500_000)}]


def test_failed_automatic_login_backs_off_and_gives_up(tmp_path, monkeypatch):
    now = [1_764_500_000.0]
    monkeypatch.setattr(ao.time, "time", lambda: now[0])
    a = angel(tmp_path, fake=FakeAngel(login_ok=False), ANGEL_PIN="0000", ANGEL_TOTP_SECRET=SECRET)
    assert not a.ready() and len(a.http.bodies("login")) == 1
    assert not a.ready() and len(a.http.bodies("login")) == 1       # backing off: no second try yet
    for _ in range(5):
        now[0] += ao.AUTO_LOGIN_BACKOFF + 1
        a.ready()
    assert len(a.http.bodies("login")) == ao.AUTO_LOGIN_MAX_FAILS      # stopped: a wrong MPIN can't lock the account


def test_rejected_session_is_dropped(tmp_path):
    a = angel(tmp_path)
    a.login("123456", pin="1111")
    a.http.session_error = True
    with pytest.raises(AngelError, match="log in again"):
        a.cash()
    assert not a.token_path.exists() and not a.ready()


def test_second_account_uses_its_own_keys_and_files(tmp_path):
    a = angel(tmp_path, account="2")
    assert (a.api_key, a.client_code) == ("apikey", "A123")
    assert a.token_path.name == "angelone_token_2.json" and a.pos_path.name == "live_angelone_2.json"
    assert "strata.angel_login 2" in a.login_hint


def test_missing_keys_fail_clearly(tmp_path):
    s = SimpleNamespace(account="", env={}, cfg={}, state_dir=tmp_path)
    with pytest.raises(AngelError, match="ANGEL_API_KEY"):
        AngelOne(s, tmp_path).cash()


# ---------------- market data ----------------
def test_symbol_lookup_adds_eq_and_is_cached(tmp_path):
    a = angel(tmp_path)
    a.login("123456", pin="1111")
    assert a._symbol("NIFTYBEES") == ("NIFTYBEES-EQ", "10576")
    assert a._symbol("NIFTYBEES") == ("NIFTYBEES-EQ", "10576")
    assert len(a.http.bodies("search")) == 1 and a.http.bodies("search")[0] == {"exchange": "NSE",
                                                                                   "searchscrip": "NIFTYBEES"}
    assert "NSE:NIFTYBEES-EQ" in json.loads(a.sym_path.read_text())


def test_candles_and_last_price(tmp_path):
    a = angel(tmp_path)
    a.login("123456", pin="1111")
    candles = a.candles("NIFTYBEES", "1h", 10)
    assert len(candles) == 5 and candles[0].close == 280.5 and candles[-1].high == 285
    body = a.http.bodies("candles")[0]
    assert body["interval"] == "ONE_HOUR" and body["symboltoken"] == "10576" and len(body["fromdate"]) == 16
    assert a.last_price("NIFTYBEES") == 280.5
    assert a.http.bodies("ltp")[0] == {"exchange": "NSE", "tradingsymbol": "NIFTYBEES-EQ", "symboltoken": "10576"}


# ---------------- orders and GTT ----------------
def test_buy_places_delivery_market_order_and_gtt_stop(tmp_path, monkeypatch):
    monkeypatch.setattr(ao.time, "sleep", lambda s: None)
    a = angel(tmp_path)
    a.login("123456", pin="1111")
    pos = a.buy("NIFTYBEES", 3, 270.0)
    order = a.http.bodies("place")[0]
    assert (order["transactiontype"], order["ordertype"], order["producttype"], order["quantity"]) == \
        ("BUY", "MARKET", "DELIVERY", "3")
    assert order["tradingsymbol"] == "NIFTYBEES-EQ" and order["variety"] == "NORMAL"
    gtt = a.http.bodies("gtt_create")[0]
    assert (gtt["transactiontype"], gtt["producttype"], gtt["qty"], gtt["triggerprice"]) == ("SELL", "DELIVERY", 3, 270.0)
    assert gtt["price"] == round(270 * 0.99, 1) and gtt["timeperiod"] == 365
    assert pos.stop_order_id == "777" and a.positions()["NIFTYBEES"].qty == 3


def test_sell_cancels_the_gtt_then_sells(tmp_path, monkeypatch):
    monkeypatch.setattr(ao.time, "sleep", lambda s: None)
    a = angel(tmp_path)
    a.login("123456", pin="1111")
    a.buy("NIFTYBEES", 3, 270.0)
    a.sell("NIFTYBEES", "signal")
    assert a.http.bodies("gtt_cancel") == [{"id": "777", "symboltoken": "10576", "exchange": "NSE"}]
    assert a.http.bodies("place")[-1]["transactiontype"] == "SELL" and a.positions() == {}


def test_sync_drops_positions_sold_while_away(tmp_path, monkeypatch):
    monkeypatch.setattr(ao.time, "sleep", lambda s: None)
    a = angel(tmp_path)
    a.login("123456", pin="1111")
    a.buy("NIFTYBEES", 3, 270.0)
    a.http.holdings = [{"tradingsymbol": "NIFTYBEES-EQ", "quantity": "3", "t1quantity": "0"}]
    assert a.sync() == []
    a.http.holdings = []                                     # the GTT fired overnight
    assert a.sync() == [("NIFTYBEES", 280.5)] and a.positions() == {}


# ---------------- rate limits ----------------
class RateLimitedAngel(FakeAngel):
    def __init__(self):
        super().__init__()
        self.limited = True

    def request(self, method, url, headers=None, timeout=None, data=None):
        if self.limited and url.endswith(ao.ROUTES["rms"]):
            self.calls.append(("rms", headers, None))
            r = Resp({}, 403)
            r.text = "Access denied because of exceeding access rate"
            return r
        return super().request(method, url, headers, timeout, data)


def test_rate_limit_pauses_requests_and_keeps_the_session(tmp_path, monkeypatch):
    now = [1_764_500_000.0]
    monkeypatch.setattr(ao.time, "time", lambda: now[0])
    monkeypatch.setattr(ao.time, "sleep", lambda s: None)
    a = angel(tmp_path, fake=RateLimitedAngel())
    a.login("123456", pin="1111")
    with pytest.raises(ao.AngelRateLimit, match="pausing Angel One requests for 60 s"):
        a.cash()
    assert a.token_path.exists() and a._jwt == "JWT1"                    # a rate limit is not a lost session
    n = len(a.http.calls)
    with pytest.raises(ao.AngelRateLimit, match="not asking again"):
        a.cash()
    assert len(a.http.calls) == n                                       # refused locally, nothing sent
    now[0] += 61
    with pytest.raises(ao.AngelRateLimit, match="120 s"):               # refused again: the pause doubles
        a.cash()
    now[0] += 121
    a.http.limited = False
    assert a.cash() == 25000.5 and a._cooldown == 0                     # a normal answer resets it


def test_history_calls_are_spaced_out(tmp_path, monkeypatch):
    now = [1_764_500_000.0]
    slept = []
    monkeypatch.setattr(ao.time, "time", lambda: now[0])
    monkeypatch.setattr(ao.time, "sleep", lambda s: (slept.append(round(s, 2)), now.__setitem__(0, now[0] + s)))
    a = angel(tmp_path)
    a.login("123456", pin="1111")
    a._symbols["NSE:BANKBEES-EQ"] = "11439"
    a._symbols["NSE:NIFTYBEES-EQ"] = "10576"
    a.candles("NIFTYBEES", "1h", 10)
    a.candles("BANKBEES", "1h", 10)                                     # straight after: waits ~1 s
    assert slept and slept[-1] == 1.0
