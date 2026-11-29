"""Delta Exchange India: REST client and live executor for the timed-stop trader.

Why Delta: it lists perpetuals on US stocks and ETFs (QQQBUSD = Nasdaq 100, SPYBUSD, NVDABUSD, ...),
which CoinDCX's API does not offer. Service: strata@delta_trades, trades in config/delta_trades.yaml.

Things that differ from CoinDCX, and how they are handled:
* Sizes are whole CONTRACTS. One contract = contract_value of the underlying (QQQBUSD: 0.01 QQQB).
  Strata works in underlying units everywhere and converts only at the edge (contracts()).
* Margin and P&L are in USD.
* Orders can be reduce_only, so every exit Strata sends can only shrink a position, never flip it.
* Protection: sl2 and the last take profit go on Delta as reduce_only stop orders (market on
  trigger) the moment anything fills, sized to the position and re-placed whenever it changes
  (bigger fill, partial take profit). Bracket orders are not used: QQQBUSD has
  show_bracket_orders=false. Partial take profits and the sl1 timer run on the home server.
* Prices: price_source "mark" (default) samples the mark price each poll; "last_traded" reads
  public trades. The stocks trade thinly (QQQBUSD ~$0.3M a day), so the mark price is the steadier
  signal, and the exchange stops trigger on the same price type.
* Only Strata's own orders are ever cancelled: they are tracked by id and by a client_order_id
  prefix ("st-"). cancel-all and close-all endpoints are never used.
* Delta only accepts whitelisted IPs and the home server's IPv6 address is not static, so this
  client talks to Delta over IPv4 only.
* Before an entry the product must be "operational" (trading_status).

Checked against docs.delta.exchange (quoted from the home server, 2026-11-29): signing, headers,
order / cancel / positions / leverage bodies, response shapes, microsecond timestamps, public trades
(a list, newest first). Still to confirm on the first live trade: reduce_only stop orders resting
for the whole position, and fills on thin books (a 50-contract market order moved QQQBUSD ~0.5%).
"""
import hashlib
import hmac
import json
import logging
import socket
import time
from urllib.parse import urlencode

import requests
import urllib3.util.connection

from .executors import Executor
from .plan import DEFAULT_MMR, Instrument

log = logging.getLogger("strata.trades")

INDIA_BASE = "https://api.india.delta.exchange"
USER_AGENT = "strata-trader/1.0"
GST = 0.18                      # Indian GST on trading fees, added to the listed commission rates
TRIGGER = {"mark": "mark_price", "last_traded": "last_traded_price"}


class DeltaError(RuntimeError):
    pass


def force_ipv4():
    """Make this process connect over IPv4 only (Delta's IP whitelist; the IPv6 address changes).
    strata@delta_trades runs in its own process, so nothing else is affected."""
    urllib3.util.connection.allowed_gai_family = lambda: socket.AF_INET


def to_ms(ts):
    """Delta timestamps come in microseconds; accept s / ms / us / ns and return ms."""
    t = float(ts)
    if t > 1e17:
        return int(t / 1e6)
    if t > 1e14:
        return int(t / 1e3)
    if t > 1e11:
        return int(t)
    return int(t * 1000)


def instrument_from_product(pair, p):
    """Delta product -> Strata's Instrument. Quantities are in underlying units (contracts x contract_value)."""
    cv = float(p["contract_value"])
    im = float(p.get("initial_margin") or 0)         # percent, e.g. "4" = 4% = 25x
    mm = float(p.get("maintenance_margin") or 0)     # percent
    maker = float(p.get("maker_commission_rate") or 0.0005) * 100 * (1 + GST)
    taker = float(p.get("taker_commission_rate") or 0.0005) * 100 * (1 + GST)
    return Instrument(pair=pair, qty_step=cv, min_qty=cv, min_notional=0.0, price_tick=float(p["tick_size"]),
                      maker_fee_pct=maker, taker_fee_pct=taker, mmr=mm / 100 if mm else DEFAULT_MMR,
                      max_leverage=(100 / im) if im else float(p.get("default_leverage") or 1))


class DeltaClient:
    exchange_name = "Delta"
    margin_currencies = ("USD",)

    def __init__(self, api_key="", api_secret="", base_url=None, price_source="mark", ipv4_only=True):
        if price_source not in TRIGGER:
            raise ValueError("price_source must be 'mark' or 'last_traded'")
        if ipv4_only:
            force_ipv4()
        self.key, self.secret = api_key, api_secret
        self.base = (base_url or INDIA_BASE).rstrip("/")
        self.price_source = price_source
        self.trigger_method = TRIGGER[price_source]
        self.http = requests.Session()
        self.http.headers["User-Agent"] = USER_AGENT
        self._products = {}

    # ================= transport =================
    def sign(self, method, path, query, body, timestamp):
        """HMAC-SHA256 hex of method + timestamp + path + query (with its "?") + body; timestamp in
        seconds, valid for 5 s (docs: "GET1542110948/v2/orders?product_id=1&state=open")."""
        prehash = method + timestamp + path + query + body
        return hmac.new(self.secret.encode(), prehash.encode(), hashlib.sha256).hexdigest()

    def request(self, method, path, params=None, body=None, auth=False):
        query = ("?" + urlencode(params, safe=",")) if params else ""   # signed exactly as sent
        payload = json.dumps(body, separators=(",", ":")) if body is not None else ""
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if auth:
            if not (self.key and self.secret):
                raise DeltaError("DELTA_API_KEY / DELTA_API_SECRET missing in .env")
            ts = str(int(time.time()))
            headers.update({"api-key": self.key, "timestamp": ts,
                            "signature": self.sign(method, path, query, payload, ts)})
        r = self.http.request(method, self.base + path + query, data=payload or None, headers=headers, timeout=15)
        try:
            data = r.json()
        except ValueError:
            data = {}
        if r.status_code >= 400 or (isinstance(data, dict) and data.get("success") is False):
            raise DeltaError(f"Delta {method} {path} -> {r.status_code}: {r.text[:400]}")
        return data.get("result", data) if isinstance(data, dict) else data

    # ================= public =================
    def product(self, symbol):
        hit = self._products.get(symbol)
        if not hit or time.time() - hit[0] > 3600:
            hit = (time.time(), self.request("GET", f"/v2/products/{symbol}"))
            self._products[symbol] = hit
        return hit[1]

    def product_id(self, symbol):
        return int(self.product(symbol)["id"])

    def contract_value(self, symbol):
        return float(self.product(symbol)["contract_value"])

    def ticker(self, symbol):
        return self.request("GET", f"/v2/tickers/{symbol}")

    def trades(self, symbol):
        res = self.request("GET", f"/v2/trades/{symbol}")
        return res.get("trades", []) if isinstance(res, dict) else res

    def ticks(self, pair):
        """[(timestamp_ms, price)], oldest first, from the configured price source."""
        if self.price_source == "mark":
            t = self.ticker(pair)
            ts = to_ms(t["timestamp"]) if t.get("timestamp") else int(time.time() * 1000)
            return [(ts, float(t["mark_price"]))]
        return sorted((to_ms(r["timestamp"]), float(r["price"])) for r in self.trades(pair))

    def last_price(self, pair):
        return self.ticks(pair)[-1][1]

    def rules(self, pair, margin_currency=None):
        return instrument_from_product(pair, self.product(pair))

    # ================= private (body fields as in the docs: decimals as strings, sizes as ints) =================
    def place_order(self, product_id, side, size, order_type, limit_price=None, reduce_only=False,
                    client_order_id=None, time_in_force=None, stop_order_type=None, stop_price=None):
        body = {"product_id": int(product_id), "size": int(size), "side": side, "order_type": order_type}
        if limit_price is not None:
            body["limit_price"] = str(limit_price)
        if time_in_force:
            body["time_in_force"] = time_in_force
        if reduce_only:
            body["reduce_only"] = True
        if client_order_id:
            body["client_order_id"] = client_order_id
        if stop_order_type:
            body["stop_order_type"] = stop_order_type
            body["stop_price"] = str(stop_price)
            body["stop_trigger_method"] = self.trigger_method
        return self.request("POST", "/v2/orders", body=body, auth=True)

    def get_order(self, order_id):
        return self.request("GET", f"/v2/orders/{order_id}", auth=True)

    def open_orders(self, product_id):
        res = self.request("GET", "/v2/orders", params={"product_ids": int(product_id), "states": "open,pending"},
                           auth=True)
        return res if isinstance(res, list) else []

    def cancel_order(self, order_id, product_id):
        return self.request("DELETE", "/v2/orders", body={"id": int(order_id), "product_id": int(product_id)},
                            auth=True)

    def position(self, product_id):
        """{"size": signed contracts (+ long, - short), "entry_price": ...}"""
        return self.request("GET", "/v2/positions", params={"product_id": int(product_id)}, auth=True) or {}

    def margined_positions(self):
        res = self.request("GET", "/v2/positions/margined", auth=True)
        return res if isinstance(res, list) else []

    def set_leverage(self, product_id, leverage):
        return self.request("POST", f"/v2/products/{int(product_id)}/orders/leverage",
                            body={"leverage": str(int(leverage))}, auth=True)


class DeltaLiveExecutor(Executor):
    """Real orders on Delta Exchange India (TRADING_MODE=live)."""
    mode = "live"

    def __init__(self, client):
        super().__init__(client)
        self._pos_cache = {}

    def _fetch_rate(self):
        raise DeltaError("Delta trades are margined in USD; no INR conversion")

    # ---------- helpers ----------
    def _pid(self, plan):
        return self.client.product_id(plan.pair)

    def contracts(self, plan, qty):
        return int(round(qty / self.client.contract_value(plan.pair)))

    def _units(self, plan, contracts):
        return abs(int(contracts)) * self.client.contract_value(plan.pair)

    def _client_id(self, plan, tag):
        h = hashlib.sha1(plan.id.encode()).hexdigest()[:8]
        return f"st-{h}-{tag}-{int(time.time() * 1000) % 10_000_000}"

    @staticmethod
    def _remember(st, order):
        oid = str((order or {}).get("id") or "")
        if oid and oid not in st.order_ids:
            st.order_ids.append(oid)
        return oid

    def _mine(self, plan, st, order):
        cid = str(order.get("client_order_id") or "")
        prefix = f"st-{hashlib.sha1(plan.id.encode()).hexdigest()[:8]}-"
        return str(order.get("id")) in st.order_ids or cid.startswith(prefix)

    def _signed(self, plan, fresh=False):
        key = plan.pair
        hit = self._pos_cache.get(key)
        if fresh or not hit or time.time() - hit[0] > 2.5:
            p = self.client.position(self._pid(plan))
            hit = (time.time(), (int(float(p.get("size") or 0)), float(p.get("entry_price") or 0)))
            self._pos_cache[key] = hit
        return hit[1]

    def _wait_for(self, plan, predicate, seconds=10):
        for _ in range(seconds * 2):
            size, entry = self._signed(plan, fresh=True)
            if predicate(size):
                return size, entry
            time.sleep(0.5)
        return None

    def _liquidation(self, plan):
        try:
            pid = self._pid(plan)
            for p in self.client.margined_positions():
                if int(p.get("product_id") or 0) == pid:
                    return float(p.get("liquidation_price") or 0) or None
        except Exception as e:
            log.warning("%s: liquidation price unavailable: %s", plan.id, e)
        return None

    def position(self, plan, st, liq=False):
        size, entry = self._signed(plan)
        if size * plan.direction <= 0:
            return 0.0, 0.0, None
        return self._units(plan, size), entry, (self._liquidation(plan) if liq else None)

    # ---------- entry ----------
    def preflight(self, plan):
        p = self.client.product(plan.pair)
        if p.get("state") not in (None, "live"):
            raise DeltaError(f"{plan.pair} is not live on Delta (state {p.get('state')})")
        status = self.client.ticker(plan.pair).get("product_trading_status") or p.get("trading_status")
        if status not in (None, "operational"):
            raise DeltaError(f"{plan.pair} trading is {status} on Delta; not entering")
        pid = self._pid(plan)
        size, _ = self._signed(plan, fresh=True)
        if size != 0:
            raise DeltaError(f"{plan.pair} already has an open position on Delta; close it first")
        if self.client.open_orders(pid):
            raise DeltaError(f"{plan.pair} has open orders on Delta; cancel them first")
        self.client.set_leverage(pid, plan.leverage)

    def market_open(self, plan, st, qty, price_hint):
        n = self.contracts(plan, qty)
        self._remember(st, self.client.place_order(self._pid(plan), plan.open_side, n, "market_order",
                                                   client_order_id=self._client_id(plan, "in")))
        got = self._wait_for(plan, lambda s: s * plan.direction > 0)
        if not got:
            raise DeltaError(f"{plan.id}: market order sent but no position appeared in 10 s; check Delta")
        size, entry = got
        return self._units(plan, size), entry or price_hint

    def limit_open(self, plan, st, qty, price):
        inst = self.instrument(plan)
        order = self.client.place_order(self._pid(plan), plan.open_side, self.contracts(plan, qty), "limit_order",
                                        limit_price=inst.fmt_price(price), time_in_force="gtc",
                                        client_order_id=self._client_id(plan, "in"))
        return self._remember(st, order)

    def entry_progress(self, plan, st, new_ticks):
        o = self.client.get_order(st.entry_order_id)
        size, unfilled = int(o.get("size") or 0), int(o.get("unfilled_size") or 0)
        filled = self._units(plan, size - unfilled)
        avg = float(o.get("average_fill_price") or 0)
        return filled, avg, o.get("state") in ("open", "pending")

    def cancel_entry(self, plan, st):
        try:
            self.client.cancel_order(st.entry_order_id, self._pid(plan))
        except DeltaError as e:
            log.warning("%s: cancel entry order: %s", plan.id, e)       # already filled or cancelled

    def recover_entry(self, plan, st):
        size, entry = self._signed(plan, fresh=True)
        filled = self._units(plan, size) if size * plan.direction > 0 else 0.0
        mine = [o for o in self.client.open_orders(self._pid(plan)) if self._mine(plan, st, o)
                and not o.get("stop_order_type")]
        if mine:
            self._remember(st, mine[0])
        return filled, entry, str(mine[0]["id"]) if mine else ""

    # ---------- protection and exits ----------
    resize_protection = True                 # stop orders have a size: re-place them when the position changes

    def protect(self, plan, st):
        """sl2 and the last take profit as reduce_only stop orders on Delta, sized to the position.
        Called after every fill and partial take profit: Strata's old stops are cancelled first, so
        the reduce-only orders never add up to more than the position (a ~1 s gap, while Strata is
        watching the price)."""
        inst = self.instrument(plan)
        size, _ = self._signed(plan, fresh=True)
        if size * plan.direction <= 0:
            raise DeltaError(f"{plan.id}: no position to protect")
        pid, n = self._pid(plan), abs(size)
        for o in self.client.open_orders(pid):
            if o.get("stop_order_type") and self._mine(plan, st, o):
                self.client.cancel_order(o["id"], pid)
        for kind, price, tag in (("stop_loss_order", st.sl2, "sl"),
                                 ("take_profit_order", plan.take_profits[-1].price, "tp")):
            order = self.client.place_order(pid, plan.close_side, n, "market_order", reduce_only=True,
                                            client_order_id=self._client_id(plan, tag),
                                            stop_order_type=kind, stop_price=inst.fmt_price(price))
            self._remember(st, order)

    def reduce(self, plan, st, qty, price_hint):
        size, _ = self._signed(plan, fresh=True)
        n = min(self.contracts(plan, qty), abs(size)) if size * plan.direction > 0 else 0
        if n <= 0:
            return price_hint
        order = self.client.place_order(self._pid(plan), plan.close_side, n, "market_order", reduce_only=True,
                                        client_order_id=self._client_id(plan, "tp"))
        self._remember(st, order)
        return self._fill_price(order, plan, price_hint)

    def close(self, plan, st, price_hint):
        size, _ = self._signed(plan, fresh=True)
        fill = price_hint
        if size * plan.direction > 0:
            order = self.client.place_order(self._pid(plan), plan.close_side, abs(size), "market_order",
                                            reduce_only=True, client_order_id=self._client_id(plan, "x"))
            self._remember(st, order)
            if not self._wait_for(plan, lambda s: s * plan.direction <= 0):
                raise DeltaError(f"{plan.id}: close sent but the position is still open; will retry")
            fill = self._fill_price(order, plan, price_hint)
        self._cleanup(plan, st)
        return fill

    def _fill_price(self, order, plan, price_hint):
        try:
            o = self.client.get_order(order["id"])
            return float(o.get("average_fill_price") or 0) or self.client.last_price(plan.pair)
        except Exception:
            return price_hint

    def _cleanup(self, plan, st):
        """Cancel Strata's own leftover orders (its stops) on this product. Never anyone else's."""
        pid = self._pid(plan)
        try:
            orders = self.client.open_orders(pid)
        except DeltaError as e:
            log.warning("%s: could not list orders, so nothing is cancelled: %s", plan.id, e)
            return
        for o in orders:
            if self._mine(plan, st, o):
                try:
                    self.client.cancel_order(o["id"], pid)
                except DeltaError as e:
                    log.warning("%s: cancel %s: %s", plan.id, o.get("id"), e)
            else:
                log.info("%s: leaving order %s on %s alone (not Strata's)", plan.id, o.get("id"), plan.pair)
