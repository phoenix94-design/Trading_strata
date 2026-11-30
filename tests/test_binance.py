"""Binance USDⓈ-M connector: signing, rules, paper trading and the live order flow on a fake exchange."""
import hashlib
import hmac
import re

import pytest

from strata.futures.binance import BinanceClient, BinanceError, BinanceLiveExecutor, _wire
from strata.futures.executors import PaperExecutor
from strata.futures.plan import TradePlan, load_plans
from strata.futures.trader import TradeManager, trading_mode

QQQ = {"symbol": "QQQUSDT", "status": "TRADING", "contractType": "TRADIFI_PERPETUAL", "marginAsset": "USDT",
       "filters": [{"filterType": "PRICE_FILTER", "tickSize": "0.01", "minPrice": "0.01", "maxPrice": "20000"},
                   {"filterType": "LOT_SIZE", "stepSize": "0.01", "minQty": "0.01", "maxQty": "20000"},
                   {"filterType": "MARKET_LOT_SIZE", "stepSize": "0.01", "minQty": "0.01", "maxQty": "2000"},
                   {"filterType": "MIN_NOTIONAL", "notional": "5"},
                   {"filterType": "PERCENT_PRICE", "multiplierUp": "1.0300", "multiplierDown": "0.9700"}]}
CLIENT_ID = re.compile(r"^[.A-Z:/a-z0-9_-]{1,36}$")


def qqq_trade(**kw):
    base = dict(id="b1", pair="QQQUSDT", side="long", entry="market", margin=50, leverage=5,
                margin_currency="USDT",
                take_profits=[{"price": 665, "percent": 50}, {"price": 675, "percent": 50}],
                sl1=648, sl2=644, sl1_timer_minutes=10)
    base.update(kw)
    return base


class FakeBinance(BinanceClient):
    """An in-memory Binance: records every request (after the same encoding as the real client)."""

    def __init__(self, price=655.0, amt=0.0, orders=None, algo=None, hedge=False, keys=True, **kw):
        super().__init__("key" if keys else "", "secret" if keys else "", **kw)
        self.price, self.amt, self.entry, self.hedge = price, amt, 0.0, hedge
        self.orders = {o["orderId"]: o for o in (orders or [])}
        self.algo = {o["algoId"]: o for o in (algo or [])}
        self.calls, self.next_id, self.t, self.isolated = [], 1000, 1_795_962_700_000, False

    def request(self, method, path, params=None, signed=False):
        p = {k: _wire(v) for k, v in (params or {}).items() if v is not None}
        self.calls.append((method, path, p, signed))
        if signed and not self.has_keys:
            raise BinanceError("BINANCE_API_KEY / BINANCE_API_SECRET missing in .env")
        if path == "/fapi/v1/exchangeInfo":
            return {"symbols": [QQQ]}
        if path == "/fapi/v1/premiumIndex":
            self.t += 1000
            return {"symbol": "QQQUSDT", "markPrice": str(self.price), "time": self.t}
        if path == "/fapi/v1/positionSide/dual":
            return {"dualSidePosition": self.hedge}
        if path == "/fapi/v3/positionRisk":
            if not self.amt:
                return []
            return [{"symbol": "QQQUSDT", "positionSide": "BOTH", "positionAmt": f"{self.amt:.2f}",
                     "entryPrice": str(self.entry), "liquidationPrice": "540"}]
        if path == "/fapi/v1/openOrders":
            return [o for o in self.orders.values() if o["status"] in ("NEW", "PARTIALLY_FILLED")]
        if path == "/fapi/v1/openAlgoOrders":
            return [o for o in self.algo.values() if o["algoStatus"] == "NEW"]
        if path == "/fapi/v1/order" and method == "POST":
            self.next_id += 1
            qty = float(p["quantity"])
            if p["type"] == "MARKET":
                signed_qty = qty if p["side"] == "BUY" else -qty
                if p.get("reduceOnly") == "true":
                    signed_qty = max(-abs(self.amt), min(abs(self.amt), signed_qty))
                    if (self.amt > 0 and signed_qty > 0) or (self.amt < 0 and signed_qty < 0):
                        signed_qty = 0
                if self.amt == 0:
                    self.entry = self.price
                self.amt = round(self.amt + signed_qty, 8)
                return {"orderId": self.next_id, "clientOrderId": p.get("newClientOrderId"), "status": "FILLED",
                        "executedQty": f"{abs(signed_qty):.2f}", "avgPrice": str(self.price),
                        "reduceOnly": p.get("reduceOnly") == "true"}
            o = {"orderId": self.next_id, "clientOrderId": p.get("newClientOrderId"), "status": "NEW",
                 "origQty": p["quantity"], "executedQty": "0", "avgPrice": "0", "price": p["price"],
                 "side": p["side"], "type": "LIMIT", "reduceOnly": False}
            self.orders[o["orderId"]] = o
            return o
        if path == "/fapi/v1/order" and method == "GET":
            return self.orders[int(p["orderId"])]
        if path == "/fapi/v1/order" and method == "DELETE":
            self.orders[int(p["orderId"])]["status"] = "CANCELED"
            return self.orders[int(p["orderId"])]
        if path == "/fapi/v1/algoOrder" and method == "POST":
            self.next_id += 1
            o = {"algoId": self.next_id, "clientAlgoId": p.get("clientAlgoId"), "algoStatus": "NEW",
                 "orderType": p["type"], "side": p["side"], "quantity": p["quantity"],
                 "triggerPrice": p["triggerPrice"], "workingType": p["workingType"], "reduceOnly": True}
            self.algo[o["algoId"]] = o
            return o
        if path == "/fapi/v1/algoOrder" and method == "DELETE":
            self.algo[int(p["algoId"])]["algoStatus"] = "CANCELED"
            return {"algoId": int(p["algoId"]), "code": "200"}
        if path == "/fapi/v1/marginType":
            if self.isolated:
                raise BinanceError("No need to change margin type.", code=-4046)
            self.isolated = True
            return {"code": 200, "msg": "success"}
        if path == "/fapi/v1/leverage":
            return {"symbol": "QQQUSDT", "leverage": int(p["leverage"])}
        if path == "/fapi/v1/leverageBracket":
            return [{"symbol": "QQQUSDT", "brackets": [
                {"bracket": 2, "initialLeverage": 20, "notionalCap": 300000, "notionalFloor": 150000,
                 "maintMarginRatio": 0.025},
                {"bracket": 1, "initialLeverage": 25, "notionalCap": 150000, "notionalFloor": 0,
                 "maintMarginRatio": 0.02}]}]
        if path == "/fapi/v1/commissionRate":
            return {"symbol": "QQQUSDT", "makerCommissionRate": "0.0000", "takerCommissionRate": "0.0004"}
        raise AssertionError(f"unexpected call {method} {path}")

    def sent(self, path, method="POST"):
        return [p for m, pa, p, _ in self.calls if m == method and pa == path]


def manager(tmp_path, executor, trades, **guards):
    plans, rejected = load_plans(trades)
    return TradeManager(plans, executor, tmp_path, tmp_path, rejected, state_file="b.json", csv_file="b.csv",
                        **guards)


# ---------------- transport ----------------
class StubHTTP:
    def __init__(self, status=200, payload=None):
        self.sent, self.status, self.payload = [], status, payload if payload is not None else []

    def request(self, method, url, headers=None, timeout=None):
        self.sent.append((method, url, headers))
        status, payload = self.status, self.payload

        class R:
            status_code = status
            text = str(payload)

            @staticmethod
            def json():
                return payload
        return R()


def test_signed_request_follows_the_sdk_scheme(monkeypatch):
    c = BinanceClient("key", "secret")
    c.http = StubHTTP()
    monkeypatch.setattr("strata.futures.binance.time.time", lambda: 1_795_962_700.123)
    c._synced_at = 1_795_962_700.123                          # clock already in sync
    c.open_orders("QQQUSDT")
    method, url, headers = c.http.sent[0]
    query = "symbol=QQQUSDT&recvWindow=5000&timestamp=1795962700123"
    sig = hmac.new(b"secret", query.encode(), hashlib.sha256).hexdigest()
    assert method == "GET" and url == f"https://fapi.binance.com/fapi/v1/openOrders?{query}&signature={sig}"
    assert headers == {"X-MBX-APIKEY": "key"}
    c.new_order("QQQUSDT", "SELL", "MARKET", "0.19", reduce_only=True, client_id="st-abc-tp-1")
    method, url, _ = c.http.sent[1]
    assert method == "POST" and "reduceOnly=true" in url and "timeInForce" not in url and "price=" not in url
    assert "newOrderRespType=RESULT" in url and url.split("&signature=")[0].endswith("timestamp=1795962700123")


def test_errors_carry_the_binance_code():
    c = BinanceClient("key", "secret")
    c.http = StubHTTP(400, {"code": -2019, "msg": "Margin is insufficient."})
    c._synced_at = 1e12
    with pytest.raises(BinanceError) as e:
        c.open_orders("QQQUSDT")
    assert e.value.code == -2019 and "Margin is insufficient" in str(e.value)


def test_missing_keys_fail_clearly():
    with pytest.raises(BinanceError, match="BINANCE_API_KEY"):
        BinanceClient().request("GET", "/fapi/v1/openOrders", {"symbol": "QQQUSDT"}, signed=True)


# ---------------- rules and sizing ----------------
def test_rules_use_the_account_bracket_and_fees_when_keys_exist():
    inst = FakeBinance().rules("QQQUSDT")
    assert (inst.qty_step, inst.min_qty, inst.min_notional, inst.price_tick) == (0.01, 0.01, 5.0, 0.01)
    assert inst.max_leverage == 25 and inst.mmr == 0.02                    # bracket 1, not bracket 2
    assert inst.maker_fee_pct == 0 and inst.taker_fee_pct == pytest.approx(0.04)      # the account's own rates


def test_rules_without_keys_are_conservative():
    inst = FakeBinance(keys=False).rules("QQQUSDT")
    assert inst.mmr == 0.025 and inst.max_leverage == 20


def test_sizing_in_qqq_units():
    inst = FakeBinance().rules("QQQUSDT")
    plan = TradePlan(**qqq_trade())
    qty = plan.quantity(655.0, inst)                         # 50 x5 / 655 = 0.3816 -> 0.38
    assert qty == 0.38 and plan.split(qty, inst) == [0.19, 0.19] and inst.fmt_qty(qty) == "0.38"


# ---------------- paper ----------------
def test_paper_trade_on_mark_prices_sends_no_orders(tmp_path):
    client = FakeBinance(keys=False)
    mgr = manager(tmp_path, PaperExecutor(client), [qqq_trade()])
    mgr.tick(now=1_795_962_701)
    st = mgr.state["b1"]
    assert st.phase == "open" and st.qty == 0.38
    client.price = 647.0
    mgr.tick(now=1_795_962_702)
    assert st.timer_started_at is not None
    mgr.tick(now=1_795_962_702 + 601)
    assert st.phase == "closed" and "timer" in st.note
    assert not client.sent("/fapi/v1/order") and not client.sent("/fapi/v1/algoOrder")


def test_inr_or_usd_margin_is_refused_on_binance(tmp_path):
    mgr = manager(tmp_path, PaperExecutor(FakeBinance(keys=False)), [qqq_trade(margin_currency="INR")])
    mgr.tick(now=1_795_962_701)
    assert mgr.state["b1"].phase == "rejected" and "USDT" in mgr.state["b1"].note


# ---------------- live (fake exchange) ----------------
def test_live_entry_sets_isolated_and_leverage_and_places_reduce_only_stops(tmp_path):
    client = FakeBinance()
    mgr = manager(tmp_path, BinanceLiveExecutor(client), [qqq_trade()])
    mgr.tick(now=1_795_962_701)
    st = mgr.state["b1"]
    assert st.phase == "open" and client.amt == 0.38 and st.qty == 0.38
    assert client.sent("/fapi/v1/marginType") == [{"symbol": "QQQUSDT", "marginType": "ISOLATED"}]
    assert client.sent("/fapi/v1/leverage") == [{"symbol": "QQQUSDT", "leverage": 5}]
    (entry,) = client.sent("/fapi/v1/order")
    assert (entry["side"], entry["type"], entry["quantity"]) == ("BUY", "MARKET", "0.38") and "reduceOnly" not in entry
    sl, tp = client.sent("/fapi/v1/algoOrder")
    assert (sl["type"], sl["triggerPrice"], sl["side"], sl["quantity"]) == ("STOP_MARKET", "644.00", "SELL", "0.38")
    assert (tp["type"], tp["triggerPrice"], tp["quantity"]) == ("TAKE_PROFIT_MARKET", "675.00", "0.38")
    assert sl["reduceOnly"] == tp["reduceOnly"] == "true" and sl["workingType"] == "MARK_PRICE"
    assert sl["algoType"] == "CONDITIONAL"
    assert all(CLIENT_ID.match(x) for x in (entry["newClientOrderId"], sl["clientAlgoId"], tp["clientAlgoId"]))


def test_live_partial_tp_resizes_stops_and_close_leaves_manual_orders(tmp_path):
    client = FakeBinance()
    mgr = manager(tmp_path, BinanceLiveExecutor(client), [qqq_trade()])
    mgr.tick(now=1_795_962_701)
    first = [a for a, o in client.algo.items()]
    # Ishwar adds his own orders on the same symbol afterwards: a normal one and a stop
    client.orders[1] = {"orderId": 1, "clientOrderId": "web_manual", "status": "NEW", "reduceOnly": False}
    client.algo[2] = {"algoId": 2, "clientAlgoId": "web_manual_sl", "algoStatus": "NEW"}
    client.price = 665.5                                     # TP1
    mgr.tick(now=1_795_962_702)
    reduce = client.sent("/fapi/v1/order")[-1]
    assert (reduce["side"], reduce["quantity"], reduce["reduceOnly"]) == ("SELL", "0.19", "true")
    assert client.amt == 0.19
    assert all(client.algo[a]["algoStatus"] == "CANCELED" for a in first)
    live_stops = [o for o in client.algo.values() if o["algoStatus"] == "NEW" and o["algoId"] != 2]
    assert sorted(o["quantity"] for o in live_stops) == ["0.19", "0.19"]
    client.price = 643.5                                     # sl2
    mgr.tick(now=1_795_962_703)
    st = mgr.state["b1"]
    assert st.phase == "closed" and client.amt == 0
    assert client.sent("/fapi/v1/order")[-1]["reduceOnly"] == "true"
    assert client.orders[1]["status"] == "NEW" and client.algo[2]["algoStatus"] == "NEW"     # untouched
    assert all(o["algoStatus"] == "CANCELED" for a, o in client.algo.items() if a != 2)


@pytest.mark.parametrize("setup, trade_kw, reason", [
    (dict(hedge=True), {}, "Hedge mode"),
    (dict(amt=1.0), {}, "already has an open position"),
    (dict(orders=[{"orderId": 9, "clientOrderId": "manual", "status": "NEW"}]), {}, "open orders"),
    (dict(algo=[{"algoId": 9, "clientAlgoId": "manual", "algoStatus": "NEW"}]), {}, "open orders"),
    ({}, dict(entry=600, entry_expiry_minutes=30, sl1=590, sl2=588, take_profits=[{"price": 620, "percent": 100}]),
     "outside Binance's band"),
])
def test_live_refuses_when_the_symbol_is_not_free(tmp_path, setup, trade_kw, reason):
    client = FakeBinance(**setup)
    mgr = manager(tmp_path, BinanceLiveExecutor(client), [qqq_trade(**trade_kw)])
    mgr.tick(now=1_795_962_701)
    assert mgr.state["b1"].phase == "rejected" and reason in mgr.state["b1"].note
    assert not client.sent("/fapi/v1/order") and not client.sent("/fapi/v1/algoOrder")
    assert not client.sent("/fapi/v1/leverage")                             # nothing changed on the account


def test_live_short_uses_buy_side_stops(tmp_path):
    client = FakeBinance()
    mgr = manager(tmp_path, BinanceLiveExecutor(client),
                  [qqq_trade(side="short", take_profits=[{"price": 645, "percent": 100}], sl1=662, sl2=666)])
    mgr.tick(now=1_795_962_701)
    assert client.amt == -0.38
    sl, tp = client.sent("/fapi/v1/algoOrder")
    assert client.sent("/fapi/v1/order")[0]["side"] == "SELL" and sl["side"] == tp["side"] == "BUY"
    assert sl["triggerPrice"] == "666.00" and tp["triggerPrice"] == "645.00"


def test_margin_type_already_isolated_is_fine(tmp_path):
    client = FakeBinance()
    client.isolated = True
    mgr = manager(tmp_path, BinanceLiveExecutor(client), [qqq_trade()])
    mgr.tick(now=1_795_962_701)
    assert mgr.state["b1"].phase == "open"


def test_limit_entry_filling_in_pieces_resizes_the_stops(tmp_path):
    client = FakeBinance()
    mgr = manager(tmp_path, BinanceLiveExecutor(client), [qqq_trade(entry=650, entry_expiry_minutes=60)])
    mgr.tick(now=1_795_962_701)
    st = mgr.state["b1"]
    entry = next(iter(client.orders.values()))
    assert st.phase == "entry_working" and entry["price"] == "650.00" and entry["origQty"] == "0.38"

    def fill(q):
        entry["executedQty"], entry["avgPrice"] = f"{q:.2f}", "650"
        entry["status"] = "FILLED" if q >= 0.38 else "PARTIALLY_FILLED"
        client.amt, client.entry = q, 650.0

    def stops():
        return sorted(o["quantity"] for o in client.algo.values() if o["algoStatus"] == "NEW")

    fill(0.1)
    mgr.tick(now=1_795_962_702)
    assert stops() == ["0.10", "0.10"]
    fill(0.38)
    mgr.tick(now=1_795_962_703)
    assert st.phase == "open" and stops() == ["0.38", "0.38"]


def test_binance_has_its_own_live_switch():
    env = {"TRADING_MODE": "paper", "TRADING_MODE_BINANCE": "live"}
    assert trading_mode(env, "binance") == "live" and trading_mode(env, "coindcx") == "paper"


def test_failed_fee_lookup_is_retried_within_a_minute(monkeypatch):
    client = FakeBinance()
    real = client.request

    def flaky(method, path, params=None, signed=False):
        if path == "/fapi/v1/commissionRate" and client.flaky:
            raise BinanceError("Invalid API-key, IP, or permissions for action.", code=-2015)
        return real(method, path, params, signed)
    client.flaky, client.request = True, flaky
    ex = BinanceLiveExecutor(client)
    plan = TradePlan(**qqq_trade())
    now = [1_000_000.0]
    monkeypatch.setattr("strata.futures.executors.time.time", lambda: now[0])
    first = ex.instrument(plan)
    assert first.provisional and first.taker_fee_pct == 0.05            # defaults while the key isn't working
    client.flaky = False
    now[0] += 30
    assert ex.instrument(plan) is first                                 # still cached for now
    now[0] += 31
    second = ex.instrument(plan)
    assert not second.provisional and second.taker_fee_pct == pytest.approx(0.04) and second.mmr == 0.02


def test_startup_check_reports_the_key_state():
    assert "no Binance keys" in FakeBinance(keys=False).startup_check()
    assert "one-way" in FakeBinance().startup_check()
    assert "HEDGE" in FakeBinance(hedge=True).startup_check()
