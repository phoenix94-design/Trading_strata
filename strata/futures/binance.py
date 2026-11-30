"""Binance USDⓈ-M Futures: REST client and live executor for the timed-stop trader.

Why Binance: it lists liquid perpetuals on US stocks and indices (QQQUSDT ~$129M a day, versus
~$0.3M on Delta India), next to the usual crypto pairs. Service: strata@binance_trades, trades in
config/binance_trades.yaml.

Checked against Binance's official Python SDK (binance/binance-connector-python, USDⓈ-M futures
client and binance_common/utils.py), 2026-11-29:
* Signed calls: every parameter goes in the query string (GET, POST and DELETE alike), plus
  timestamp (ms) and recvWindow; signature = HMAC-SHA256 hex of that exact url-encoded string,
  appended as &signature=. Header X-MBX-APIKEY. Booleans are sent as "true"/"false".
* Normal orders (MARKET, LIMIT): /fapi/v1/order. Stop-loss / take-profit orders are "algo" orders:
  /fapi/v1/algoOrder with algoType=CONDITIONAL. They are listed separately (/fapi/v1/openAlgoOrders),
  so busy-pair checks and cleanup look at both lists.
* Quantities are in the coin or share itself (QQQUSDT: 0.01 QQQ steps); margin is USDT.

How Strata trades here:
* One-way position mode and ISOLATED margin only. The position mode is account-wide, so Strata
  never changes it: in Hedge mode it refuses to trade. Margin type and leverage are set on the
  symbol only when it is flat with no orders (the manual-trade guard already requires that).
* Every exit is reduceOnly, so it can never flip a position.
* sl2 = STOP_MARKET and the last take profit = TAKE_PROFIT_MARKET, reduceOnly and sized to the
  position, re-placed after every fill and partial take profit. They trigger on the mark price
  (price_source "mark", the default) or the last price ("last_traded").
* Only Strata's own orders are cancelled: they are tracked by id and by the client id prefix "st-".
  Cancel-all / auto-cancel endpoints are never used.
* IPv4 only (the API key is whitelisted to the server's static IPv4; its IPv6 changes).
"""
import hashlib
import hmac
import logging
import time
from urllib.parse import urlencode

import requests

from .executors import Executor
from .net import force_ipv4
from .plan import Instrument

log = logging.getLogger("strata.trades")

FAPI = "https://fapi.binance.com"
USER_AGENT = "strata-trader/1.0"
WORKING_TYPE = {"mark": "MARK_PRICE", "last_traded": "CONTRACT_PRICE"}
DEFAULT_FEES = (0.02, 0.05)     # maker / taker % (VIP 0), used until the account's own rates are read
DEFAULT_MMR = 0.025             # conservative maintenance margin when the real bracket isn't available
DEFAULT_MAX_LEVERAGE = 20
NO_CHANGE_NEEDED = -4046        # "No need to change margin type."
UNKNOWN_ORDER = -2011           # cancel of an order that is already gone


class BinanceError(RuntimeError):
    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


def _wire(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    return value


def _filters(info):
    return {f.get("filterType"): f for f in info.get("filters", [])}


class BinanceClient:
    exchange_name = "Binance"
    margin_currencies = ("USDT",)

    def __init__(self, api_key="", api_secret="", base_url=None, price_source="mark", ipv4_only=True,
                 recv_window=5000):
        if price_source not in WORKING_TYPE:
            raise ValueError("price_source must be 'mark' or 'last_traded'")
        if ipv4_only:
            force_ipv4()
        self.key, self.secret = api_key, api_secret
        self.base = (base_url or FAPI).rstrip("/")
        self.price_source = price_source
        self.working_type = WORKING_TYPE[price_source]
        self.recv_window = recv_window
        self.http = requests.Session()
        self.http.headers["User-Agent"] = USER_AGENT
        self._offset_ms, self._synced_at = 0, 0.0
        self._info, self._rules = (0.0, {}), {}

    @property
    def has_keys(self):
        return bool(self.key and self.secret)

    # ================= transport =================
    def sign(self, query):
        return hmac.new(self.secret.encode(), query.encode(), hashlib.sha256).hexdigest()

    def now_ms(self):
        return int(time.time() * 1000) + self._offset_ms

    def sync_time(self):
        """Keep request timestamps on Binance's clock (requests outside recvWindow are rejected)."""
        t0 = time.time()
        server = int(self.request("GET", "/fapi/v1/time")["serverTime"])
        self._offset_ms = server - int((t0 + time.time()) / 2 * 1000)
        self._synced_at = time.time()

    def request(self, method, path, params=None, signed=False):
        params = {k: _wire(v) for k, v in (params or {}).items() if v is not None}
        headers = {"X-MBX-APIKEY": self.key} if self.key else {}
        if signed:
            if not self.has_keys:
                raise BinanceError("BINANCE_API_KEY / BINANCE_API_SECRET missing in .env")
            if time.time() - self._synced_at > 3600:
                self.sync_time()
            params["recvWindow"] = self.recv_window
            params["timestamp"] = self.now_ms()
        query = urlencode(params, True)
        if signed:
            query = (query + "&" if query else "") + "signature=" + self.sign(query)
        r = self.http.request(method, self.base + path + ("?" + query if query else ""), headers=headers, timeout=15)
        try:
            data = r.json()
        except ValueError:
            data = None
        if r.status_code >= 400 or (isinstance(data, dict) and isinstance(data.get("code"), int) and data["code"] < 0):
            code = data.get("code") if isinstance(data, dict) else None
            msg = data.get("msg") if isinstance(data, dict) else r.text[:300]
            raise BinanceError(f"Binance {method} {path} -> {r.status_code} {code}: {msg}", code)
        return data

    # ================= public =================
    def exchange_info(self):
        if time.time() - self._info[0] > 3600:
            info = self.request("GET", "/fapi/v1/exchangeInfo")
            self._info = (time.time(), {s["symbol"]: s for s in info.get("symbols", [])})
        return self._info[1]

    def symbol_info(self, symbol):
        info = self.exchange_info().get(symbol)
        if not info:
            raise BinanceError(f"{symbol} is not a Binance USDⓈ-M futures symbol")
        return info

    def mark(self, symbol):
        return self.request("GET", "/fapi/v1/premiumIndex", {"symbol": symbol})

    def trades(self, symbol, limit=100):
        return self.request("GET", "/fapi/v1/trades", {"symbol": symbol, "limit": limit})

    def ticks(self, pair):
        """[(timestamp_ms, price)], oldest first, from the configured price source."""
        if self.price_source == "mark":
            m = self.mark(pair)
            return [(int(m.get("time") or self.now_ms()), float(m["markPrice"]))]
        return sorted((int(t["time"]), float(t["price"])) for t in self.trades(pair))

    def last_price(self, pair):
        return self.ticks(pair)[-1][1]

    def rules(self, pair, margin_currency=None):
        """Exchange filters, plus the account's real fees and first leverage bracket when keys exist."""
        info = self.symbol_info(pair)
        f = _filters(info)
        lot, tick = f.get("LOT_SIZE", {}), f.get("PRICE_FILTER", {})
        maker, taker = DEFAULT_FEES
        mmr, max_lev = DEFAULT_MMR, DEFAULT_MAX_LEVERAGE
        provisional = False
        if info.get("maintMarginPercent"):
            mmr = float(info["maintMarginPercent"]) / 100
        if info.get("requiredMarginPercent") and float(info["requiredMarginPercent"]) > 0:
            max_lev = 100 / float(info["requiredMarginPercent"])
        if self.has_keys:
            try:
                b = self.first_bracket(pair)
                mmr, max_lev = float(b["maintMarginRatio"]), float(b["initialLeverage"])
                c = self.commission(pair)
                maker, taker = float(c["makerCommissionRate"]) * 100, float(c["takerCommissionRate"]) * 100
            except Exception as e:
                provisional = True               # retried within a minute (Executor.instrument)
                log.warning("%s: account fees/leverage bracket unavailable, using defaults for now: %s", pair, e)
        return Instrument(pair=pair, qty_step=float(lot.get("stepSize", 0.001)), min_qty=float(lot.get("minQty", 0.001)),
                          min_notional=float(f.get("MIN_NOTIONAL", {}).get("notional", 0) or 0),
                          price_tick=float(tick.get("tickSize", 0.01)), maker_fee_pct=maker, taker_fee_pct=taker,
                          mmr=mmr, max_leverage=max_lev, provisional=provisional)

    def price_band(self, pair):
        """(low, high) multipliers of the mark price that limit orders must stay within."""
        pp = _filters(self.symbol_info(pair)).get("PERCENT_PRICE", {})
        return float(pp.get("multiplierDown", 0) or 0), float(pp.get("multiplierUp", 0) or 0)

    def startup_check(self):
        """One line for the startup log: do the keys work, and is the account in one-way mode?"""
        if not self.has_keys:
            return "no Binance keys in .env: paper trades use default fees (0.02%/0.05%) and brackets"
        try:
            if self.hedge_mode():
                return "Binance keys OK, but the account is in HEDGE mode: entries will be refused"
            return "Binance keys OK (one-way mode): account fees and leverage brackets will be used"
        except Exception as e:
            return f"Binance keys NOT working yet ({e}); default fees/brackets until they do"

    # ================= signed =================
    def hedge_mode(self):
        return bool(self.request("GET", "/fapi/v1/positionSide/dual", signed=True).get("dualSidePosition"))

    def position(self, symbol):
        """The one-way (positionSide BOTH) row for a symbol, or None when there is nothing."""
        rows = self.request("GET", "/fapi/v3/positionRisk", {"symbol": symbol}, signed=True) or []
        rows = [r for r in rows if r.get("symbol") == symbol]
        both = [r for r in rows if r.get("positionSide") in (None, "BOTH")]
        return (both or rows or [None])[0]

    def open_orders(self, symbol):
        return self.request("GET", "/fapi/v1/openOrders", {"symbol": symbol}, signed=True) or []

    def open_algo_orders(self, symbol):
        res = self.request("GET", "/fapi/v1/openAlgoOrders", {"algoType": "CONDITIONAL", "symbol": symbol},
                           signed=True)
        if isinstance(res, dict):
            res = res.get("orders") or res.get("rows") or []
        return res or []

    def new_order(self, symbol, side, type_, quantity, price=None, reduce_only=False, client_id=None):
        return self.request("POST", "/fapi/v1/order", {
            "symbol": symbol, "side": side, "type": type_,
            "timeInForce": "GTC" if type_ == "LIMIT" else None,
            "quantity": quantity, "price": price,
            "reduceOnly": True if reduce_only else None,
            "newClientOrderId": client_id, "newOrderRespType": "RESULT"}, signed=True)

    def get_order(self, symbol, order_id):
        return self.request("GET", "/fapi/v1/order", {"symbol": symbol, "orderId": order_id}, signed=True)

    def cancel_order(self, symbol, order_id):
        return self.request("DELETE", "/fapi/v1/order", {"symbol": symbol, "orderId": order_id}, signed=True)

    def new_algo_order(self, symbol, side, type_, quantity, trigger_price, client_id=None):
        """Conditional reduceOnly STOP_MARKET / TAKE_PROFIT_MARKET."""
        return self.request("POST", "/fapi/v1/algoOrder", {
            "algoType": "CONDITIONAL", "symbol": symbol, "side": side, "type": type_,
            "quantity": quantity, "triggerPrice": trigger_price, "workingType": self.working_type,
            "reduceOnly": True, "clientAlgoId": client_id}, signed=True)

    def cancel_algo_order(self, algo_id):
        return self.request("DELETE", "/fapi/v1/algoOrder", {"algoId": algo_id}, signed=True)

    def set_leverage(self, symbol, leverage):
        return self.request("POST", "/fapi/v1/leverage", {"symbol": symbol, "leverage": int(leverage)}, signed=True)

    def set_isolated(self, symbol):
        try:
            return self.request("POST", "/fapi/v1/marginType", {"symbol": symbol, "marginType": "ISOLATED"},
                                signed=True)
        except BinanceError as e:
            if e.code != NO_CHANGE_NEEDED:
                raise

    def first_bracket(self, symbol):
        res = self.request("GET", "/fapi/v1/leverageBracket", {"symbol": symbol}, signed=True)
        rows = res if isinstance(res, list) else [res]
        row = next((r for r in rows if r.get("symbol") == symbol), rows[0])
        return min(row["brackets"], key=lambda b: float(b.get("notionalFloor") or 0))

    def commission(self, symbol):
        return self.request("GET", "/fapi/v1/commissionRate", {"symbol": symbol}, signed=True)


class BinanceLiveExecutor(Executor):
    """Real orders on Binance USDⓈ-M Futures (TRADING_MODE_BINANCE=live)."""
    mode = "live"
    resize_protection = True                  # stop orders have a size: re-place them when the position changes

    def __init__(self, client):
        super().__init__(client)
        self._pos_cache = {}

    def _fetch_rate(self):
        raise BinanceError("Binance trades are margined in USDT; no INR conversion")

    # ---------- helpers ----------
    @staticmethod
    def _prefix(plan):
        return f"st-{hashlib.sha1(plan.id.encode()).hexdigest()[:8]}-"

    def _client_id(self, plan, tag):
        return f"{self._prefix(plan)}{tag}-{int(time.time() * 1000) % 10_000_000}"

    @staticmethod
    def _remember(st, kind, oid):
        key = f"{kind}:{oid}"
        if oid is not None and key not in st.order_ids:
            st.order_ids.append(key)
        return str(oid)

    def _mine(self, plan, st, o, algo=False):
        oid = o.get("algoId") if algo else o.get("orderId")
        cid = str(o.get("clientAlgoId") if algo else o.get("clientOrderId") or "")
        return f"{'a' if algo else 'o'}:{oid}" in st.order_ids or cid.startswith(self._prefix(plan))

    def _row(self, plan, fresh=False):
        hit = self._pos_cache.get(plan.pair)
        if fresh or not hit or time.time() - hit[0] > 2.5:
            hit = (time.time(), self.client.position(plan.pair))
            self._pos_cache[plan.pair] = hit
        return hit[1] or {}

    def _amt(self, plan, fresh=False):
        return float(self._row(plan, fresh).get("positionAmt") or 0)

    def _wait_for(self, plan, predicate, seconds=10):
        """The position row once predicate(positionAmt) holds (a flat symbol has no row: {"positionAmt": "0"}),
        or None after `seconds`."""
        for _ in range(seconds * 2):
            if predicate(self._amt(plan, fresh=True)):
                return self._row(plan) or {"positionAmt": "0"}
            time.sleep(0.5)
        return None

    def position(self, plan, st, liq=False):
        row = self._row(plan)
        amt = float(row.get("positionAmt") or 0)
        if amt * plan.direction <= 0:
            return 0.0, 0.0, None
        liq_price = float(row.get("liquidationPrice") or 0) or None
        return abs(amt), float(row.get("entryPrice") or 0), (liq_price if liq else None)

    def _fill(self, order, price_hint):
        return float(order.get("avgPrice") or 0) or price_hint

    # ---------- entry ----------
    def preflight(self, plan):
        info = self.client.symbol_info(plan.pair)
        if info.get("status") not in (None, "TRADING"):
            raise BinanceError(f"{plan.pair} is not trading on Binance (status {info.get('status')})")
        if self.client.hedge_mode():
            raise BinanceError("the Binance account is in Hedge mode; Strata needs One-way mode and won't change "
                               "this account-wide setting itself")
        if self._amt(plan, fresh=True) != 0:
            raise BinanceError(f"{plan.pair} already has an open position on Binance; close it first")
        if self.client.open_orders(plan.pair) or self.client.open_algo_orders(plan.pair):
            raise BinanceError(f"{plan.pair} has open orders on Binance; cancel them first")
        if not plan.is_market:
            low, high = self.client.price_band(plan.pair)
            mark = float(self.client.mark(plan.pair)["markPrice"])
            if low and high and not mark * low <= plan.entry <= mark * high:
                raise BinanceError(f"limit {plan.entry:g} is outside Binance's band for {plan.pair} "
                                   f"({mark * low:.2f}-{mark * high:.2f} around mark {mark:.2f})")
        self.client.set_isolated(plan.pair)
        self.client.set_leverage(plan.pair, plan.leverage)

    def market_open(self, plan, st, qty, price_hint):
        inst = self.instrument(plan)
        o = self.client.new_order(plan.pair, plan.open_side.upper(), "MARKET", inst.fmt_qty(qty),
                                  client_id=self._client_id(plan, "in"))
        self._remember(st, "o", o.get("orderId"))
        row = self._wait_for(plan, lambda a: a * plan.direction > 0)
        if not row:
            raise BinanceError(f"{plan.id}: market order sent but no position appeared in 10 s; check Binance")
        return abs(float(row["positionAmt"])), float(row.get("entryPrice") or 0) or self._fill(o, price_hint)

    def limit_open(self, plan, st, qty, price):
        inst = self.instrument(plan)
        o = self.client.new_order(plan.pair, plan.open_side.upper(), "LIMIT", inst.fmt_qty(qty),
                                  price=inst.fmt_price(price), client_id=self._client_id(plan, "in"))
        return self._remember(st, "o", o.get("orderId"))

    def entry_progress(self, plan, st, new_ticks):
        o = self.client.get_order(plan.pair, st.entry_order_id)
        return float(o.get("executedQty") or 0), float(o.get("avgPrice") or 0), \
            o.get("status") in ("NEW", "PARTIALLY_FILLED")

    def cancel_entry(self, plan, st):
        try:
            self.client.cancel_order(plan.pair, st.entry_order_id)
        except BinanceError as e:
            log.warning("%s: cancel entry order: %s", plan.id, e)       # already filled or cancelled

    def recover_entry(self, plan, st):
        amt = self._amt(plan, fresh=True)
        filled = abs(amt) if amt * plan.direction > 0 else 0.0
        entry = float(self._row(plan).get("entryPrice") or 0)
        mine = [o for o in self.client.open_orders(plan.pair) if self._mine(plan, st, o) and not o.get("reduceOnly")]
        if mine:
            self._remember(st, "o", mine[0]["orderId"])
        return filled, entry, str(mine[0]["orderId"]) if mine else ""

    # ---------- protection and exits ----------
    def protect(self, plan, st):
        """sl2 (STOP_MARKET) and the last take profit (TAKE_PROFIT_MARKET), reduceOnly, sized to the
        position. Strata's old ones are cancelled first so the reduce-only orders never exceed the
        position (a ~1 s gap, while Strata is watching the price)."""
        inst = self.instrument(plan)
        amt = self._amt(plan, fresh=True)
        if amt * plan.direction <= 0:
            raise BinanceError(f"{plan.id}: no position to protect")
        for o in self.client.open_algo_orders(plan.pair):
            if self._mine(plan, st, o, algo=True):
                self.client.cancel_algo_order(o["algoId"])
        qty, side = inst.fmt_qty(abs(amt)), plan.close_side.upper()
        for type_, price, tag in (("STOP_MARKET", st.sl2, "sl"), ("TAKE_PROFIT_MARKET", plan.take_profits[-1].price, "tp")):
            o = self.client.new_algo_order(plan.pair, side, type_, qty, inst.fmt_price(price),
                                           client_id=self._client_id(plan, tag))
            self._remember(st, "a", o.get("algoId"))

    def reduce(self, plan, st, qty, price_hint):
        inst = self.instrument(plan)
        amt = self._amt(plan, fresh=True)
        q = inst.round_qty(min(qty, abs(amt))) if amt * plan.direction > 0 else 0
        if q <= 0:
            return price_hint
        o = self.client.new_order(plan.pair, plan.close_side.upper(), "MARKET", inst.fmt_qty(q), reduce_only=True,
                                  client_id=self._client_id(plan, "tp"))
        self._remember(st, "o", o.get("orderId"))
        return self._fill(o, price_hint)

    def close(self, plan, st, price_hint):
        inst = self.instrument(plan)
        amt = self._amt(plan, fresh=True)
        fill = price_hint
        if amt * plan.direction > 0:
            o = self.client.new_order(plan.pair, plan.close_side.upper(), "MARKET", inst.fmt_qty(abs(amt)),
                                      reduce_only=True, client_id=self._client_id(plan, "x"))
            self._remember(st, "o", o.get("orderId"))
            if not self._wait_for(plan, lambda a: a * plan.direction <= 0):
                raise BinanceError(f"{plan.id}: close sent but the position is still open; will retry")
            fill = self._fill(o, price_hint)
        self._cleanup(plan, st)
        return fill

    def _cleanup(self, plan, st):
        """Cancel Strata's own leftover orders on this symbol (normal and algo). Never anyone else's."""
        try:
            normal, algo = self.client.open_orders(plan.pair), self.client.open_algo_orders(plan.pair)
        except BinanceError as e:
            log.warning("%s: could not list orders, so nothing is cancelled: %s", plan.id, e)
            return
        for o in normal:
            if self._mine(plan, st, o):
                self._quiet(lambda: self.client.cancel_order(plan.pair, o["orderId"]), plan, o.get("orderId"))
            else:
                log.info("%s: leaving order %s on %s alone (not Strata's)", plan.id, o.get("orderId"), plan.pair)
        for o in algo:
            if self._mine(plan, st, o, algo=True):
                self._quiet(lambda: self.client.cancel_algo_order(o["algoId"]), plan, o.get("algoId"))
            else:
                log.info("%s: leaving stop order %s on %s alone (not Strata's)", plan.id, o.get("algoId"), plan.pair)

    @staticmethod
    def _quiet(fn, plan, oid):
        try:
            fn()
        except BinanceError as e:
            if e.code != UNKNOWN_ORDER:
                log.warning("%s: cancel %s: %s", plan.id, oid, e)
