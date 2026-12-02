"""One loop = reconcile, enforce stops, then let the strategy act on each newly closed candle.

Candles are fetched only when a new one should have closed (about once an hour per symbol for 1h
candles), not on every loop: broker history APIs are rate-limited (Angel One refused most calls
when asked every minute). Errors are logged as one line per symbol, and repeats are summarised.
"""
import csv
import logging
import math
import time
from datetime import datetime, time as dtime

import requests

from . import strategies
from .accounts import platform_key
from .healthcheck import ping
from .risk import daily_loss_hit, kill_switch_on, position_size
from .state import load_json, save_json

log = logging.getLogger("strata")
NSE_OPEN, NSE_CLOSE = dtime(9, 15), dtime(15, 30)
NSE_BROKERS = ("zerodha", "angelone")          # every account of these keeps NSE hours (zerodha-2 too)
INTERVAL_SECONDS = {"1m": 60, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600, "2h": 7200, "4h": 14400}
CANDLE_GRACE = 20            # seconds after a candle closes before asking for it (brokers publish late)
LATE_WINDOW = 300            # if the candle that just closed isn't there yet, retry for up to 5 minutes
RETRY_SOON = 60
DAILY_RECHECK = 1800         # 1d candles: look again every 30 minutes
REPEAT_WINDOW = 600          # the same error for a symbol is logged once per 10 minutes
LOGIN_WARN_EVERY = 1800      # "login needed" is logged every 30 minutes while it lasts


def _expected_errors():
    """Broker/network failures: logged as one line. Anything else also gets its traceback (a bug)."""
    kinds = [RuntimeError, OSError, requests.RequestException]
    try:
        from kiteconnect.exceptions import KiteException
        kinds.append(KiteException)
    except ImportError:
        pass
    return tuple(kinds)


EXPECTED_ERRORS = _expected_errors()


class Engine:
    def __init__(self, settings, broker, data):
        self.s, self.broker, self.data = settings, broker, data
        sc = settings.cfg["strategy"]
        self.strategy = strategies.build(sc["name"], sc.get("params"))
        self.interval = settings.cfg["interval"]
        self.state_path = settings.state_dir / f"engine_{settings.platform}.json"
        self.state = load_json(self.state_path, {"last_candle": {}, "day": "", "day_start_equity": 0})
        self.hc_url = settings.env.get(f"HC_PING_{platform_key(settings.platform)}")
        self._next_fetch = {}          # symbol -> unix time when its next candle should be ready
        self._errors = {}              # symbol -> (message, first logged at, repeats since)
        self._login_warned = 0.0

    def next_fetch_time(self, last_ts, now):
        """When to ask for candles again: just after the candle that is forming now has closed.
        If the candle that closed a moment ago is missing (published late, or the session just
        opened), look again each minute for a few minutes first."""
        step = INTERVAL_SECONDS.get(self.interval)
        if not step or last_ts is None:
            return now + DAILY_RECHECK
        # candles sit on a fixed grid (NSE: 9:15 + k*step, which also lines up across nights)
        boundary = last_ts + math.floor((now - last_ts) / step + 1) * step     # close of the forming candle
        last_close = boundary - step
        if last_ts < last_close - step and now - last_close < LATE_WINDOW:
            return now + RETRY_SOON
        return boundary + CANDLE_GRACE

    def report(self, symbol, error):
        """One log line per failure; the same error again within REPEAT_WINDOW is only counted."""
        msg = f"{type(error).__name__}: {error}"
        now = time.time()
        last = self._errors.get(symbol)
        if last and last[0] == msg and now - last[1] < REPEAT_WINDOW:
            self._errors[symbol] = (msg, last[1], last[2] + 1)
            return
        repeats = f" (and {last[2]} more like it in the last {REPEAT_WINDOW // 60} min)" if last and last[2] else ""
        if isinstance(error, EXPECTED_ERRORS):
            log.warning("%s: %s%s", symbol, msg, repeats)
        else:
            log.error("%s: unexpected %s%s", symbol, msg, repeats, exc_info=error)
        self._errors[symbol] = (msg, now, 0)

    def recovered(self, symbol):
        if self._errors.pop(symbol, None):
            log.info("%s: working again", symbol)

    # ---------- helpers ----------
    def market_open(self, now=None):
        broker = getattr(self.s, "broker", "") or self.s.platform.partition("-")[0]
        if broker not in NSE_BROKERS:
            return True                            # crypto: 24/7
        now = now or datetime.now()
        return now.weekday() < 5 and NSE_OPEN <= now.time() <= NSE_CLOSE

    def equity(self):
        return self.broker.cash() + sum(p.qty * self.data.last_price(p.symbol)
                                        for p in self.broker.positions().values())

    def record(self, side, symbol, qty, price, reason, entry=None):
        path = self.s.log_dir / f"trades_{self.s.platform}.csv"
        new = not path.exists()
        with path.open("a", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["time", "mode", "side", "symbol", "qty", "price", "pnl", "reason"])
            pnl = "" if entry is None else round((price - entry) * qty, 2)
            w.writerow([datetime.now().isoformat(timespec="seconds"), self.s.mode, side, symbol, qty,
                        round(price, 4), pnl, reason])
        log.info("TRADE %s %s %s @ %.4f pnl=%s (%s)", side, qty, symbol, price, pnl, reason)

    # ---------- the loop ----------
    def tick(self):
        if not self.market_open():
            return "market closed"
        # Brokers with a daily login (Zerodha, Angel One) say whether today's session exists. In paper
        # mode the prices still come from the broker, so the same check applies.
        login = self.data if hasattr(self.data, "ready") else self.broker
        if hasattr(login, "ready") and not login.ready():
            hint = getattr(login, "login_hint", "broker login missing")
            if time.time() - self._login_warned >= LOGIN_WARN_EVERY:
                log.warning("%s (market is open, nothing is traded until then)", hint)
                self._login_warned = time.time()
            ping(self.hc_url, "fail", hint)
            return "waiting for login"
        self._login_warned = 0.0

        positions_before = self.broker.positions()
        for sym, price in self.broker.sync():
            self.record("sell", sym, positions_before[sym].qty, price, "closed at broker (stop/GTT or manual)",
                        positions_before[sym].entry)
        positions_before = self.broker.positions()
        for sym, price in self.broker.check_stops():
            self.record("sell", sym, positions_before[sym].qty, price, "stop hit", positions_before[sym].entry)

        equity = self.equity()
        today = datetime.now().strftime("%Y-%m-%d")
        if self.state["day"] != today:
            self.state.update(day=today, day_start_equity=equity)
        blocked = None
        if kill_switch_on(self.s.state_dir):
            blocked = "kill switch (state/KILL) is on"
        elif daily_loss_hit(self.state["day_start_equity"], equity, self.s.risk):
            blocked = f"daily loss limit {self.s.risk.max_daily_loss_pct}% reached"

        for symbol in self.s.symbols:
            try:
                self.handle(symbol, equity, blocked)
                self.recovered(symbol)
            except Exception as e:
                self.report(symbol, e)
        save_json(self.state_path, self.state)
        return f"ok equity={equity:.2f}" + (f" [entries blocked: {blocked}]" if blocked else "")

    def handle(self, symbol, equity, blocked):
        now = time.time()
        if now < self._next_fetch.get(symbol, 0):
            return                                  # the next candle can't have closed yet
        candles = self.data.candles(symbol, self.interval, self.strategy.warmup + 50)
        self._next_fetch[symbol] = self.next_fetch_time(candles[-1].ts if candles else None, now)
        if not candles or self.state["last_candle"].get(symbol) == candles[-1].ts:
            return                                  # nothing new closed yet
        pos = self.broker.positions().get(symbol)
        sig = self.strategy.decide(candles, pos)
        log.info("%s %s close=%.4f -> %s (%s)", symbol, datetime.fromtimestamp(candles[-1].ts),
                 candles[-1].close, sig.action, sig.reason)

        if sig.action == "buy" and pos is None:
            if blocked:
                log.info("skip buy %s: %s", symbol, blocked)
            elif len(self.broker.positions()) >= self.s.risk.max_open_positions:
                log.info("skip buy %s: max open positions", symbol)
            else:
                step, min_qty = self.data.lot(symbol)
                price = self.data.last_price(symbol)
                qty = position_size(equity, self.broker.cash(), price, sig.stop, self.s.risk, step, min_qty)
                if qty > 0:
                    p = self.broker.buy(symbol, qty, sig.stop)
                    self.record("buy", symbol, qty, p.entry, f"{sig.reason}; stop {sig.stop:.4f}")
                else:
                    log.info("skip buy %s: size rounds to 0 (account too small for this stop)", symbol)
        elif sig.action == "sell" and pos is not None:
            price = self.broker.sell(symbol, sig.reason)
            self.record("sell", symbol, pos.qty, price, sig.reason, pos.entry)
        elif pos is not None and sig.stop and sig.stop > pos.stop:
            self.broker.move_stop(symbol, sig.stop)
            log.info("%s stop raised %.4f -> %.4f", symbol, pos.stop, sig.stop)

        self.state["last_candle"][symbol] = candles[-1].ts

    def run_forever(self, poll_seconds):
        log.info("Strata %s starting in %s mode, symbols=%s, interval=%s",
                 self.s.platform, self.s.mode.upper(), self.s.symbols, self.interval)
        while True:
            try:
                status = self.tick()
                log.debug(status)
                if status != "waiting for login":
                    ping(self.hc_url)              # only after a loop that completed
            except Exception as e:
                log.exception("loop failed")
                ping(self.hc_url, "fail", repr(e))
            time.sleep(poll_seconds)
