"""Delta Exchange India connector: signing, contracts, paper trading and the live order flow (fake exchange)."""
import hashlib
import hmac

import pytest

from strata.futures.delta import DeltaClient, DeltaError, DeltaLiveExecutor, instrument_from_product, to_ms
from strata.futures.executors import PaperExecutor
from strata.futures.plan import TradePlan, load_plans
from strata.futures.trader import TradeManager

QQQ = {"id": 1234, "symbol": "QQQBUSD", "contract_value": "0.01", "tick_size": "0.01", "initial_margin": "4",
       "maintenance_margin": "2", "maker_commission_rate": "0.0002", "taker_commission_rate": "0.0002",
       "default_leverage": "25", "state": "live", "contract_type": "perpetual_futures"}


def qqq_trade(**kw):
    base = dict(id="q1", pair="QQQBUSD", side="long", entry="market", margin=100, leverage=5,
                margin_currency="USD",
                take_profits=[{"price": 665, "percent": 50}, {"price": 675, "percent": 50}],
                sl1=648, sl2=644, sl1_timer_minutes=10)
    base.update(kw)
    return base


# ---------------- pure pieces ----------------
def test_signature_is_hmac_of_method_timestamp_path_query_body():
    c = DeltaClient("key", "secret")
    expected = hmac.new(b"secret", b"GET1700000000/v2/orders?product_ids=1&states=open", hashlib.sha256).hexdigest()
    assert c.sign("GET", "/v2/orders", "?product_ids=1&states=open", "", "1700000000") == expected


def test_timestamps_in_any_unit_become_ms():
    assert to_ms(1764400000123456) == 1764400000123      # microseconds (Delta)
    assert to_ms(1764400000123) == 1764400000123         # ms
    assert to_ms(1764400000) == 1764400000000            # seconds
    assert to_ms("1764400000123456") == 1764400000123


def test_product_becomes_instrument():
    inst = instrument_from_product("QQQBUSD", QQQ)
    assert inst.qty_step == 0.01 and inst.min_qty == 0.01 and inst.price_tick == 0.01
    assert inst.max_leverage == 25 and inst.mmr == 0.02
    assert inst.taker_fee_pct == pytest.approx(0.02 * 1.18)          # 0.02% + 18% GST


def test_sizing_in_contracts():
    inst = instrument_from_product("QQQBUSD", QQQ)
    plan = TradePlan(**qqq_trade())
    qty = plan.quantity(655.0, inst)                     # 100 USD x5 / 655 = 0.763 -> 0.76 QQQB
    assert qty == 0.76 and plan.split(qty, inst) == [0.38, 0.38]


def test_price_source_must_be_known():
    with pytest.raises(ValueError):
        DeltaClient(price_source="index")


# ---------------- a fake Delta exchange ----------------
class FakeDelta(DeltaClient):
    """Replaces HTTP with an in-memory exchange and records every request."""

    def __init__(self, price=655.0, position=0, orders=None, status="operational", **kw):
        super().__init__("key", "secret", **kw)
        self.status = status
        self.price, self.size, self.entry = price, position, 0.0
        self.orders = {o["id"]: o for o in (orders or [])}
        self.calls, self.next_id, self.t_us = [], 100, 1_764_400_000_000_000

    def request(self, method, path, params=None, body=None, auth=False):
        self.calls.append((method, path, params, body))
        if path == "/v2/products/QQQBUSD":
            return QQQ
        if path == "/v2/tickers/QQQBUSD":
            self.t_us += 1_000_000
            return {"symbol": "QQQBUSD", "mark_price": str(self.price), "timestamp": self.t_us,
                    "product_trading_status": self.status}
        if path == "/v2/positions":
            return {"size": self.size, "entry_price": str(self.entry)}
        if path == "/v2/positions/margined":
            return [{"product_id": 1234, "size": self.size, "liquidation_price": "600"}]
        if path.endswith("/orders/leverage"):
            return {"leverage": body["leverage"]}
        if path == "/v2/orders" and method == "POST":
            self.next_id += 1
            o = {**body, "id": self.next_id, "state": "open", "unfilled_size": body["size"]}
            if body["order_type"] == "market_order" and "stop_order_type" not in body:
                signed = body["size"] if body["side"] == "buy" else -body["size"]
                if body.get("reduce_only"):
                    signed = max(-abs(self.size), min(abs(self.size), signed)) if self.size else 0
                if self.size == 0:
                    self.entry = self.price
                self.size += signed
                o.update(state="closed", unfilled_size=0, average_fill_price=str(self.price))
            else:
                self.orders[o["id"]] = o
            return o
        if path == "/v2/orders" and method == "GET":
            return [o for o in self.orders.values() if o["state"] == "open"]
        if path.startswith("/v2/orders/") and method == "GET":
            oid = int(path.rsplit("/", 1)[1])
            return self.orders.get(oid) or {"id": oid, "state": "closed", "size": 0, "unfilled_size": 0,
                                            "average_fill_price": str(self.price)}
        if path == "/v2/orders" and method == "DELETE":
            self.orders[body["id"]]["state"] = "cancelled"
            return {}
        raise AssertionError(f"unexpected call {method} {path}")

    def posts(self):
        return [b for m, p, _, b in self.calls if m == "POST" and p == "/v2/orders"]


def run_live(tmp_path, client, trades, **guards):
    plans, rejected = load_plans(trades)
    return TradeManager(plans, DeltaLiveExecutor(client), tmp_path, tmp_path, rejected,
                        state_file="delta_state.json", csv_file="delta.csv", **guards)


# ---------------- paper ----------------
def test_paper_trade_on_mark_prices(tmp_path):
    client = FakeDelta()
    plans, rejected = load_plans([qqq_trade()])
    mgr = TradeManager(plans, PaperExecutor(client), tmp_path, tmp_path, rejected,
                       state_file="delta_state.json", csv_file="delta.csv")
    mgr.tick(now=1_764_400_001)
    st = mgr.state["q1"]
    assert st.phase == "open" and st.qty == 0.76 and st.entry_price == 655.0
    client.price = 647.5                                  # below sl1: timer starts
    mgr.tick(now=1_764_400_002)
    assert st.timer_started_at is not None
    mgr.tick(now=1_764_400_002 + 601)                     # 10 min in the zone
    assert st.phase == "closed" and "timer" in st.note
    assert client.posts() == []                           # paper never sends orders


def test_usdt_margin_is_refused_on_delta(tmp_path):
    client = FakeDelta()
    plans, rejected = load_plans([qqq_trade(margin_currency="USDT")])
    mgr = TradeManager(plans, PaperExecutor(client), tmp_path, tmp_path, rejected,
                       state_file="d.json", csv_file="d.csv")
    mgr.tick(now=1_764_400_001)
    assert mgr.state["q1"].phase == "rejected" and "USD" in mgr.state["q1"].note


# ---------------- live (fake exchange) ----------------
def test_live_entry_sets_leverage_and_places_reduce_only_stops(tmp_path):
    client = FakeDelta()
    mgr = run_live(tmp_path, client, [qqq_trade()])
    mgr.tick(now=1_764_400_001)
    st = mgr.state["q1"]
    assert st.phase == "open" and client.size == 76 and st.qty == pytest.approx(0.76)
    assert ("POST", "/v2/products/1234/orders/leverage", None, {"leverage": "5"}) in client.calls
    entry, sl, tp = client.posts()
    assert entry["order_type"] == "market_order" and entry["size"] == 76 and entry["side"] == "buy"
    assert entry["client_order_id"].startswith("st-")
    assert sl["stop_order_type"] == "stop_loss_order" and sl["stop_price"] == "644.00" and sl["reduce_only"]
    assert tp["stop_order_type"] == "take_profit_order" and tp["stop_price"] == "675.00" and tp["reduce_only"]
    assert sl["side"] == tp["side"] == "sell" and sl["stop_trigger_method"] == "mark_price"


def test_live_partial_tp_then_sl2_close_and_cleanup_leaves_foreign_orders(tmp_path):
    foreign = {"id": 7, "state": "open", "side": "sell", "size": 5, "order_type": "limit_order",
               "client_order_id": "manual"}
    client = FakeDelta()
    mgr = run_live(tmp_path, client, [qqq_trade()])
    mgr.tick(now=1_764_400_001)
    first_stops = [o["id"] for o in client.orders.values() if o.get("stop_order_type")]
    client.orders[7] = foreign                            # Ishwar places a manual order on the same product later
    client.price = 665.2                                  # TP1: reduce_only market for 38 contracts
    mgr.tick(now=1_764_400_002)
    reduce, new_sl, new_tp = client.posts()[3:6]
    assert reduce["reduce_only"] and reduce["size"] == 38 and reduce["side"] == "sell"
    assert "stop_order_type" not in reduce
    assert client.size == 38
    # the exchange stops were re-placed for the 38 contracts that are left
    assert new_sl["stop_order_type"] == "stop_loss_order" and new_sl["size"] == 38 and new_tp["size"] == 38
    assert all(client.orders[i]["state"] == "cancelled" for i in first_stops)
    client.price = 643.0                                  # sl2
    mgr.tick(now=1_764_400_003)
    st = mgr.state["q1"]
    assert st.phase == "closed" and client.size == 0
    assert client.posts()[-1]["reduce_only"] and client.posts()[-1]["size"] == 38
    assert client.orders[7]["state"] == "open"            # the manual order is untouched
    assert all(o["state"] == "cancelled" for oid, o in client.orders.items() if oid != 7)


@pytest.mark.parametrize("setup, reason", [
    (dict(position=10), "already has an open position"),                                 # manual position
    (dict(orders=[{"id": 9, "state": "open", "client_order_id": "manual"}]), "open orders"),  # manual order
    (dict(status="disrupted_cancel_only"), "disrupted_cancel_only"),                     # exchange halted
])
def test_live_refuses_when_the_product_is_not_free(tmp_path, setup, reason):
    client = FakeDelta(**setup)
    mgr = run_live(tmp_path, client, [qqq_trade()])
    mgr.tick(now=1_764_400_001)
    assert mgr.state["q1"].phase == "rejected" and reason in mgr.state["q1"].note
    assert client.posts() == []


def test_live_short_uses_buy_side_stops(tmp_path):
    client = FakeDelta()
    mgr = run_live(tmp_path, client, [qqq_trade(side="short", take_profits=[{"price": 645, "percent": 100}],
                                                sl1=662, sl2=666)])
    mgr.tick(now=1_764_400_001)
    assert client.size == -76
    entry, sl, tp = client.posts()
    assert entry["side"] == "sell" and sl["side"] == tp["side"] == "buy" and sl["stop_price"] == "666.00"


def test_missing_keys_fail_clearly():
    with pytest.raises(DeltaError, match="DELTA_API_KEY"):
        DeltaClient().request("GET", "/v2/positions", auth=True)


class StubHTTP:
    """Captures what DeltaClient.request actually sends."""

    def __init__(self):
        self.sent, self.headers = [], {}

    def request(self, method, url, data=None, headers=None, timeout=None):
        self.sent.append((method, url, data, headers))

        class R:
            status_code = 200
            text = '{"success":true,"result":[]}'

            @staticmethod
            def json():
                return {"success": True, "result": []}
        return R()


def test_signed_request_is_exactly_what_is_sent(monkeypatch):
    c = DeltaClient("key", "secret")
    c.http = StubHTTP()
    monkeypatch.setattr("strata.futures.delta.time.time", lambda: 1_764_400_000.4)
    c.open_orders(164701)
    method, url, data, headers = c.http.sent[0]
    assert url == "https://api.india.delta.exchange/v2/orders?product_ids=164701&states=open,pending"
    assert data is None and headers["timestamp"] == "1764400000" and headers["api-key"] == "key"
    assert headers["signature"] == c.sign("GET", "/v2/orders", "?product_ids=164701&states=open,pending", "",
                                          "1764400000")
    c.cancel_order(5, 164701)                             # DELETE carries a signed JSON body
    method, url, data, headers = c.http.sent[1]
    assert method == "DELETE" and data == '{"id":5,"product_id":164701}'
    assert headers["signature"] == c.sign("DELETE", "/v2/orders", "", data, headers["timestamp"])


def test_public_trades_list_newest_first_in_microseconds():
    class T(DeltaClient):
        def request(self, method, path, params=None, body=None, auth=False):
            return [{"size": 5, "timestamp": 1795961484000000, "price": "654.44", "buyer_role": "maker"},
                    {"size": 3, "timestamp": 1795961411000000, "price": "654.73", "buyer_role": "maker"}]
    ticks = T(price_source="last_traded").ticks("QQQBUSD")
    assert ticks == [(1795961411000, 654.73), (1795961484000, 654.44)]


def test_delta_client_uses_ipv4_only():
    import socket
    import urllib3.util.connection as uc
    before = uc.allowed_gai_family
    try:
        DeltaClient()
        assert uc.allowed_gai_family() == socket.AF_INET
    finally:
        uc.allowed_gai_family = before


def test_limit_entry_filling_in_pieces_resizes_the_stops(tmp_path):
    client = FakeDelta()
    mgr = run_live(tmp_path, client, [qqq_trade(entry=650, entry_expiry_minutes=60)])
    mgr.tick(now=1_764_400_001)
    st = mgr.state["q1"]
    entry = next(o for o in client.orders.values() if o["order_type"] == "limit_order")
    assert st.phase == "entry_working" and entry["size"] == 76 and entry["limit_price"] == "650.00"

    def fill(n):                                          # the exchange fills n contracts in total
        entry["unfilled_size"], entry["average_fill_price"] = 76 - n, "650"
        client.size, client.entry = n, 650.0
        if n == 76:
            entry["state"] = "closed"

    def stop_sizes():
        return sorted(o["size"] for o in client.orders.values()
                      if o.get("stop_order_type") and o["state"] == "open")

    fill(30)
    mgr.tick(now=1_764_400_002)
    assert stop_sizes() == [30, 30] and st.phase == "entry_working"
    fill(50)
    mgr.tick(now=1_764_400_003)
    assert stop_sizes() == [50, 50]
    fill(76)
    mgr.tick(now=1_764_400_004)
    assert st.phase == "open" and stop_sizes() == [76, 76] and st.qty == pytest.approx(0.76)
