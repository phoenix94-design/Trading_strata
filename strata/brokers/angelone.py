"""Angel One SmartAPI: NSE cash-market delivery, long only (same role as zerodha.py).
Several accounts are supported (platform angelone, angelone-2, ...; see strata/accounts.py).

Routes, headers and the login call follow Angel One's official SDK (angel-one/smartapi-python,
SmartApi/smartConnect.py), read 2026-12-01:
  login   POST /rest/auth/angelbroking/user/v1/loginByPassword {clientcode, password (= MPIN), totp}
  headers X-PrivateKey (API key), X-UserType USER, X-SourceID WEB, X-ClientLocalIP, X-ClientPublicIP,
          X-MACAddress, Authorization: Bearer <jwtToken>; JSON bodies; {"status", "message",
          "errorcode", "data"} responses.
Sessions end every night at 12 midnight, so a new login is needed each trading day:
  * automatic, when ANGEL_PIN and ANGEL_TOTP_SECRET are in .env (the official SDK's own example
    generates the TOTP from the secret the same way), or
  * manual: venv/bin/python -m strata.angel_login [account] (asks for the MPIN and the 6-digit code).
Since 1 April 2026 Angel One accepts orders and GTT only from the app's registered static IPv4, so
this client talks over IPv4 only.

After every buy Strata places a GTT stop-loss on Angel One's servers, so the stop still works if
the home server is down. To confirm on the first live trade: GTT price units (rupees assumed),
and the candle row format [timestamp, open, high, low, close, volume].
"""
import json
import logging
import socket
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import requests

from ..accounts import env_name, env_value, file_suffix
from ..futures.net import force_ipv4
from ..models import Candle, Position
from ..state import load_json, save_json
from ..totp import totp
from .base import Broker, MarketData

log = logging.getLogger("strata")

BASE = "https://apiconnect.angelone.in"
ROUTES = {
    "login": "/rest/auth/angelbroking/user/v1/loginByPassword",
    "profile": "/rest/secure/angelbroking/user/v1/getProfile",
    "rms": "/rest/secure/angelbroking/user/v1/getRMS",
    "place": "/rest/secure/angelbroking/order/v1/placeOrder",
    "orders": "/rest/secure/angelbroking/order/v1/getOrderBook",
    "ltp": "/rest/secure/angelbroking/order/v1/getLtpData",
    "search": "/rest/secure/angelbroking/order/v1/searchScrip",
    "holding": "/rest/secure/angelbroking/portfolio/v1/getHolding",
    "candles": "/rest/secure/angelbroking/historical/v1/getCandleData",
    "gtt_create": "/gtt-service/rest/secure/angelbroking/gtt/v1/createRule",
    "gtt_cancel": "/gtt-service/rest/secure/angelbroking/gtt/v1/cancelRule",
}
INTERVALS = {"5m": "FIVE_MINUTE", "15m": "FIFTEEN_MINUTE", "30m": "THIRTY_MINUTE", "1h": "ONE_HOUR", "1d": "ONE_DAY"}
INTERVAL_SECONDS = {"5m": 300, "15m": 900, "30m": 1800, "1h": 3600}
INTERVAL_DAYS = {"5m": 1 / 75, "15m": 1 / 25, "30m": 1 / 12, "1h": 1 / 6, "1d": 1.5}
STOP_LIMIT_BUFFER = 0.01        # GTT sells with a limit 1% under the trigger so it fills in a fast drop
SESSION_ERRORS = {"AG8001", "AG8002", "AG8003", "AB8050", "AB8051", "AB1010"}   # invalid / expired session
RATE_ERRORS = {"AB1021"}                                   # "Too many requests"
MIN_GAP = 0.35                  # seconds between any two calls
ROUTE_GAP = {"candles": 1.0, "search": 1.0}   # history/search: official limit 3/s, but 403s come much sooner
RATE_BACKOFF = (60, 900)        # after a rate-limit refusal pause 60 s, doubling up to 15 min
AUTO_LOGIN_BACKOFF = 15 * 60    # after a failed automatic login, wait before trying again
AUTO_LOGIN_MAX_FAILS = 3        # then stop trying until restart: repeated wrong MPINs can lock the account


class AngelError(RuntimeError):
    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


class AngelRateLimit(AngelError):
    """Angel One said "Access denied because of exceeding access rate": back off, don't retry at once."""


def token_path(state_dir, account=""):
    return Path(state_dir) / f"angelone_token{file_suffix(account)}.json"


def _local_ip():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))          # no packet is sent; picks the outgoing interface
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


class AngelOne(MarketData, Broker):
    def __init__(self, settings, state_dir):
        self.account = getattr(settings, "account", "")
        env = settings.env
        self.api_key = env_value(env, "ANGEL_API_KEY", self.account)
        self.client_code = env_value(env, "ANGEL_CLIENT_CODE", self.account)
        self.pin = env_value(env, "ANGEL_PIN", self.account)
        self.totp_secret = env_value(env, "ANGEL_TOTP_SECRET", self.account)
        self.public_ip = env_value(env, "SERVER_PUBLIC_IP", "")
        self.exchange = settings.cfg.get("exchange", "NSE")
        sfx = file_suffix(self.account)
        self.token_path = token_path(state_dir, self.account)
        self.pos_path = Path(state_dir) / f"live_angelone{sfx}.json"
        self.sym_path = Path(state_dir) / "angelone_symbols.json"
        self.login_hint = (f"Angel One login needed{' for account ' + self.account if self.account else ''}: "
                           f"run venv/bin/python -m strata.angel_login {self.account}".rstrip())
        force_ipv4()
        self.http = requests.Session()
        self._jwt = None
        self._mac = ":".join(f"{(uuid.getnode() >> s) & 0xFF:02x}" for s in range(40, -1, -8))
        self._local = _local_ip()
        self._symbols = load_json(self.sym_path, {})
        self._auto_fails, self._auto_next = 0, 0.0
        self._last_any, self._last_route = 0.0, {}
        self._cooldown, self._cooldown_until = 0, 0.0

    @property
    def auto_login(self):
        return bool(self.pin and self.totp_secret and self.client_code)

    # ================= transport =================
    def _public(self):
        if not self.public_ip:
            try:
                self.public_ip = requests.get("https://api.ipify.org", timeout=5).text.strip()
            except requests.RequestException:
                self.public_ip = ""
        return self.public_ip

    def headers(self, auth=True):
        h = {"Content-Type": "application/json", "Accept": "application/json", "X-UserType": "USER",
             "X-SourceID": "WEB", "X-ClientLocalIP": self._local, "X-ClientPublicIP": self._public(),
             "X-MACAddress": self._mac, "X-PrivateKey": self.api_key}
        if auth and self._jwt:
            h["Authorization"] = f"Bearer {self._jwt}"
        return h

    def _throttle(self, route):
        now = time.time()
        wait = max(self._last_any + MIN_GAP - now, self._last_route.get(route, 0) + ROUTE_GAP.get(route, 0) - now)
        if wait > 0:
            time.sleep(wait)
        self._last_any = self._last_route[route] = time.time()

    def _rate_limited(self, route, why):
        self._cooldown = min(max(RATE_BACKOFF[0], self._cooldown * 2), RATE_BACKOFF[1])
        self._cooldown_until = time.time() + self._cooldown
        return AngelRateLimit(f"Angel One {route}: {why}; pausing Angel One requests for {self._cooldown} s")

    def request(self, method, route, body=None, auth=True):
        if not self.api_key:
            raise AngelError(f"{env_name('ANGEL_API_KEY', self.account)} missing in .env")
        left = self._cooldown_until - time.time()
        if left > 0 and route != "login":
            raise AngelRateLimit(f"Angel One rate limit: not asking again for another {left:.0f} s")
        if auth and not self._jwt and not self.ready():
            raise AngelError(self.login_hint)
        self._throttle(route)
        r = self.http.request(method, BASE + ROUTES[route], headers=self.headers(auth), timeout=15,
                              data=json.dumps(body) if body is not None else None)
        text = r.text or ""
        if r.status_code == 429 or "exceeding access rate" in text.lower():
            raise self._rate_limited(route, f"rate limit (HTTP {r.status_code})")
        try:
            data = r.json()
        except ValueError:
            raise AngelError(f"Angel One {route} -> HTTP {r.status_code}: {text[:200]}") from None
        code = data.get("errorcode") or data.get("errorCode")
        if code in RATE_ERRORS:
            raise self._rate_limited(route, f"{code} {data.get('message')}")
        if auth and (r.status_code == 401 or code in SESSION_ERRORS):
            self._expired()
            raise AngelError(f"Angel One session rejected ({code or r.status_code}); log in again", code)
        if r.status_code >= 400 or data.get("status") is False or data.get("success") is False:
            raise AngelError(f"Angel One {route} -> {code or r.status_code}: {data.get('message')}", code)
        self._cooldown = 0                       # a normal answer: the next refusal starts at 60 s again
        return data.get("data")

    # ================= session =================
    def login(self, totp_code, pin=None):
        """Log in for today and save the session (chmod 600). Raises AngelError on failure."""
        if not (self.client_code and (pin or self.pin)):
            raise AngelError(f"{env_name('ANGEL_CLIENT_CODE', self.account)} and an MPIN are needed to log in")
        data = self.request("POST", "login", {"clientcode": self.client_code, "password": pin or self.pin,
                                               "totp": str(totp_code)}, auth=False)
        jwt = str(data["jwtToken"]).removeprefix("Bearer ").strip()
        now = datetime.now()
        save_json(self.token_path, {"jwt": jwt, "refresh": data.get("refreshToken", ""),
                                    "feed": data.get("feedToken", ""), "date": now.strftime("%Y-%m-%d"),
                                    "at": now.isoformat(timespec="seconds")})
        self.token_path.chmod(0o600)
        self._jwt = jwt
        return data

    def ready(self):
        """True when today's session exists. With ANGEL_PIN + ANGEL_TOTP_SECRET it logs in by itself
        (backing off after a failure, and giving up after a few so a wrong MPIN can't lock the account)."""
        tok = load_json(self.token_path, {})
        if tok.get("date") == datetime.now().strftime("%Y-%m-%d") and tok.get("jwt"):
            self._jwt = tok["jwt"]
            return True
        self._jwt = None
        if not self.auto_login or self._auto_fails >= AUTO_LOGIN_MAX_FAILS or time.time() < self._auto_next:
            return False
        try:
            self.login(totp(self.totp_secret))
            self._auto_fails = 0
            log.info("Angel One%s: logged in automatically for today", f" account {self.account}" if self.account else "")
            return True
        except Exception as e:
            self._auto_fails += 1
            self._auto_next = time.time() + AUTO_LOGIN_BACKOFF
            level = log.critical if self._auto_fails >= AUTO_LOGIN_MAX_FAILS else log.warning
            level("Angel One automatic login failed (%d/%d): %s%s", self._auto_fails, AUTO_LOGIN_MAX_FAILS, e,
                  "; stopped trying until restart, use strata.angel_login" if self._auto_fails >= AUTO_LOGIN_MAX_FAILS else "")
            return False

    def _expired(self):
        log.warning("Angel One%s session rejected; a new login is needed",
                    f" account {self.account}" if self.account else "")
        if self.token_path.exists():
            self.token_path.replace(self.token_path.with_suffix(".expired"))
        self._jwt = None

    # ================= symbols =================
    def _symbol(self, symbol):
        """('NIFTYBEES-EQ', '10576'): NSE cash symbols get Angel One's '-EQ' suffix."""
        trading = symbol if "-" in symbol else f"{symbol}-EQ"
        key = f"{self.exchange}:{trading}"
        if key not in self._symbols:
            rows = self.request("POST", "search", {"exchange": self.exchange,
                                                   "searchscrip": trading.rsplit("-", 1)[0]}) or []
            match = next((r for r in rows if r.get("tradingsymbol") == trading), None)
            if not match:
                raise AngelError(f"{trading} not found on {self.exchange} at Angel One")
            self._symbols[key] = str(match["symboltoken"])
            save_json(self.sym_path, self._symbols)
        return trading, self._symbols[key]

    # ================= market data =================
    def candles(self, symbol, interval, limit):
        _, tok = self._symbol(symbol)
        days = max(5, int(limit * INTERVAL_DAYS[interval] * 1.6) + 5)
        to = datetime.now()
        rows = self.request("POST", "candles", {
            "exchange": self.exchange, "symboltoken": tok, "interval": INTERVALS[interval],
            "fromdate": (to - timedelta(days=days)).strftime("%Y-%m-%d %H:%M"),
            "todate": to.strftime("%Y-%m-%d %H:%M")}) or []
        out = [Candle(int(datetime.fromisoformat(r[0]).timestamp()), float(r[1]), float(r[2]), float(r[3]),
                      float(r[4]), float(r[5] if len(r) > 5 else 0)) for r in rows]
        if out and interval != "1d" and to.timestamp() < out[-1].ts + INTERVAL_SECONDS[interval]:
            out = out[:-1]                       # still forming
        if out and interval == "1d" and datetime.fromtimestamp(out[-1].ts).date() == to.date() \
                and (to.hour, to.minute) < (15, 30):
            out = out[:-1]
        return out[-limit:]

    def last_price(self, symbol):
        trading, tok = self._symbol(symbol)
        data = self.request("POST", "ltp", {"exchange": self.exchange, "tradingsymbol": trading, "symboltoken": tok})
        return float(data["ltp"])

    # ================= account =================
    def cash(self):
        data = self.request("GET", "rms") or {}
        return float(data.get("availablecash") or data.get("net") or 0)

    def _saved(self):
        return {k: Position(**v) for k, v in load_json(self.pos_path, {}).items()}

    def _save(self, pos):
        from dataclasses import asdict
        save_json(self.pos_path, {k: asdict(v) for k, v in pos.items()})

    def positions(self):
        return self._saved()

    def _order(self, symbol, side, qty):
        trading, tok = self._symbol(symbol)
        data = self.request("POST", "place", {
            "variety": "NORMAL", "tradingsymbol": trading, "symboltoken": tok, "transactiontype": side,
            "exchange": self.exchange, "ordertype": "MARKET", "producttype": "DELIVERY", "duration": "DAY",
            "price": "0", "squareoff": "0", "stoploss": "0", "quantity": str(int(qty))})
        return str((data or {}).get("orderid", ""))

    def _place_gtt(self, symbol, qty, stop):
        trading, tok = self._symbol(symbol)
        data = self.request("POST", "gtt_create", {
            "tradingsymbol": trading, "symboltoken": tok, "exchange": self.exchange, "producttype": "DELIVERY",
            "transactiontype": "SELL", "price": round(stop * (1 - STOP_LIMIT_BUFFER), 1), "qty": int(qty),
            "disclosedqty": int(qty), "triggerprice": round(stop, 1), "timeperiod": 365})
        return str(data["id"])

    def _cancel_gtt(self, symbol, gtt_id):
        _, tok = self._symbol(symbol)
        try:
            self.request("POST", "gtt_cancel", {"id": gtt_id, "symboltoken": tok, "exchange": self.exchange})
        except AngelError as e:
            log.warning("Angel One: cancel GTT %s: %s", gtt_id, e)       # already triggered or gone

    def buy(self, symbol, qty, stop):
        self._order(symbol, "BUY", qty)
        time.sleep(2)
        pos = Position(symbol, int(qty), self.last_price(symbol), stop, int(time.time()))
        pos.stop_order_id = self._place_gtt(symbol, qty, stop)
        all_pos = self._saved()
        all_pos[symbol] = pos
        self._save(all_pos)
        return pos

    def sell(self, symbol, reason):
        all_pos = self._saved()
        pos = all_pos.pop(symbol)
        if pos.stop_order_id:
            self._cancel_gtt(symbol, pos.stop_order_id)
        self._order(symbol, "SELL", pos.qty)
        self._save(all_pos)
        return self.last_price(symbol)

    def move_stop(self, symbol, new_stop):
        all_pos = self._saved()
        pos = all_pos[symbol]
        if pos.stop_order_id:
            self._cancel_gtt(symbol, pos.stop_order_id)
        pos.stop = new_stop
        pos.stop_order_id = self._place_gtt(symbol, pos.qty, new_stop)
        self._save(all_pos)

    def sync(self):
        """Drop positions whose GTT fired (or that were sold by hand) while Strata wasn't looking."""
        held = {}
        for h in self.request("GET", "holding") or []:
            name = h.get("tradingsymbol", "")
            held[name] = held.get(name, 0) + int(float(h.get("quantity") or 0)) + int(float(h.get("t1quantity") or 0))
        all_pos, gone = self._saved(), []
        for sym in list(all_pos):
            trading, _ = self._symbol(sym)
            if held.get(trading, 0) < all_pos[sym].qty:
                all_pos.pop(sym)
                gone.append((sym, self.last_price(sym)))
        if gone:
            self._save(all_pos)
        return gone
