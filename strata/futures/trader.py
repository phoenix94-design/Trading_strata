"""Timed-stop trade manager (services: strata@coindcx_trades, strata@binance_trades, strata@delta_trades).

The same manager runs on any exchange; the executor (executors.py, delta.py) does the talking.
Runs every trade in the exchange's config file side by side (one active trade per pair). Each trade goes:

    new -> [entering] -> entry_working (limit only) -> open -> closed
                    \\-> rejected / cancelled / failed / hands_off (with a note saying why)

While open, every price tick goes through:
  1. take profits, nearest first: partial closes; the last one closes everything
  2. the sl1/sl2 timed stop (stops.py): timer start / reset, close at sl2, close when the timer runs out

State is saved to state/trades_state.json after every step, so a restart (power cut, crash, update)
continues where it left off, timer included. Once a trade has started, its plan is frozen in the
state file: editing config/trades.yaml can't change or orphan a trade that is already running.

Manual trading is respected: pairs in blocked_pairs (or outside allowed_pairs) are never traded,
a pair that already has a position or open orders is refused, only Strata's own orders are ever
cancelled, and if the position grows beyond Strata's own size (a manual trade was added) Strata
stops touching it ("hands_off") and says so.

To extend: on_take_profit() below is the place for "move the stop after a take profit".
"""
import csv
import logging
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

from ..state import load_json, save_json
from .plan import PlanError, TradePlan, load_plans
from .stops import HIT_SL2, TIMER_EXPIRED, TIMER_RESET, TIMER_STARTED, TimedStop

log = logging.getLogger("strata.trades")

ACTIVE = ("entering", "entry_working", "open")
FINAL = ("closed", "cancelled", "rejected", "failed", "invalid", "hands_off")
# invalid  = the config entry itself is wrong; fixing it (same id) lets it run
# rejected = refused at start time (price, size, busy pair...); never retried by itself


@dataclass
class TradeState:
    phase: str = "new"
    note: str = ""
    plan: dict = field(default_factory=dict)      # frozen copy of the plan once the trade starts
    entry_order_id: str = ""
    entry_placed_at: float = 0.0
    ordered_qty: float = 0.0
    qty: float = 0.0                              # currently open
    entry_price: float = 0.0
    sl1: float = 0.0                              # live stop levels (start as the plan's; a future
    sl2: float = 0.0                              # "move stop" feature changes these)
    tp_qty: list = field(default_factory=list)
    tp_done: list = field(default_factory=list)
    protected: bool = False                       # sl2 + last TP placed on the exchange
    timer_started_at: float | None = None
    last_tick_ms: int = 0
    inr_rate: float = 0.0                         # INR per USDT used to size an INR-margin trade
    order_ids: list = field(default_factory=list) # orders Strata placed for this trade (only these get cancelled)
    realized_pnl: float = 0.0                     # USDT, after fees
    fees: float = 0.0
    opened_at: str = ""
    closed_at: str = ""


def _now_iso():
    return datetime.now().isoformat(timespec="seconds")


class TradeManager:
    def __init__(self, plans, executor, state_dir: Path, log_dir: Path, rejected=None, *,
                 state_file="trades_state.json", csv_file="trades_coindcx_trades.csv",
                 allowed_pairs=None, blocked_pairs=None):
        self.ex = executor
        self.mode = executor.mode
        self.exchange = getattr(executor, "exchange_name", "the exchange")
        self.allowed_pairs = set(allowed_pairs or [])
        self.blocked_pairs = set(blocked_pairs or [])
        self.state_path = Path(state_dir) / state_file
        self.csv_path = Path(log_dir) / csv_file
        raw = load_json(self.state_path, {})
        self.state = {tid: TradeState(**s) for tid, s in raw.items()}
        self.plans = {}
        # running trades keep their frozen plan, whatever the config says now
        for tid, st in self.state.items():
            if st.phase in ACTIVE and st.plan:
                self.plans[tid] = TradePlan(**st.plan)
        for p in plans:
            if p.id in self.plans:
                continue
            self.plans[p.id] = p
            st = self.state.setdefault(p.id, TradeState())
            if st.phase == "invalid":
                self.state[p.id] = TradeState()          # the config was fixed: start fresh
            elif st.phase in FINAL:
                log.info("%s already finished (%s); give a new trade a new id", p.id, st.phase)
        for tid, err in (rejected or {}).items():
            st = self.state.get(tid)
            if st is None or st.phase in ("new", "invalid"):
                self.state[tid] = TradeState(phase="invalid", note=err)
        self.save()

    # ================= bookkeeping =================
    def save(self):
        save_json(self.state_path, {k: asdict(v) for k, v in self.state.items()})

    def record(self, plan, event, qty, price, pnl=None, fee=None, note=""):
        new = not self.csv_path.exists()
        with self.csv_path.open("a", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["time", "mode", "trade", "pair", "side", "event", "qty", "price", "pnl_usdt", "fee_usdt", "note"])
            w.writerow([_now_iso(), self.mode, plan.id, plan.pair, plan.side, event, qty, price,
                        "" if pnl is None else round(pnl, 4), "" if fee is None else round(fee, 4), note])
        log.info("TRADE [%s] %s %s %s %s @ %s pnl=%s %s", self.mode, plan.id, event, qty, plan.pair, price,
                 "" if pnl is None else round(pnl, 4), note)

    def finish(self, plan, st, phase, note):
        st.phase, st.note = phase, note
        st.closed_at = st.closed_at or _now_iso()
        st.timer_started_at = None
        log.info("%s: %s (%s)", plan.id, phase, note)

    # ================= main loop step =================
    def tick(self, now=None):
        now = now or time.time()
        todo = [(tid, st) for tid, st in self.state.items()
                if tid in self.plans and st.phase not in FINAL
                and not (st.phase == "new" and not self.plans[tid].enabled)]
        ticks = {}
        for pair in {self.plans[tid].pair for tid, _ in todo}:
            try:
                ticks[pair] = self.ex.ticks(pair)
            except Exception as e:
                log.warning("no prices for %s this round: %s", pair, e)
        for tid, st in todo:
            plan = self.plans[tid]
            if plan.pair not in ticks:
                continue
            try:
                self.step(plan, st, ticks[plan.pair], now)
            except Exception as e:
                log.exception("%s: error in phase %s", tid, st.phase)
                if st.phase in ("new", "entering"):
                    # never retry an entry automatically: a repeated order could double the position
                    self.finish(plan, st, "failed", f"entry failed: {e}")
                else:
                    st.note = f"error (will retry): {e}"
            finally:
                self.save()
        return ticks

    def step(self, plan, st, all_ticks, now):
        new_ticks = [(t, p) for t, p in all_ticks if t > st.last_tick_ms]
        if st.phase == "new":
            return self.start(plan, st, all_ticks, now)
        if st.phase == "entering":
            return self.recover(plan, st, now)
        if st.phase == "entry_working":
            self.work_entry(plan, st, new_ticks, now)
        elif st.phase == "open":
            self.manage(plan, st, new_ticks, now)
        if all_ticks:
            st.last_tick_ms = max(st.last_tick_ms, all_ticks[-1][0])

    # ================= entry =================
    def start(self, plan, st, all_ticks, now):
        if not plan.enabled:
            return
        if plan.pair in self.blocked_pairs:
            return self.finish(plan, st, "rejected", f"{plan.pair} is in blocked_pairs (kept for manual trading)")
        if self.allowed_pairs and plan.pair not in self.allowed_pairs:
            return self.finish(plan, st, "rejected", f"{plan.pair} is not in allowed_pairs")
        if plan.margin_currency not in self.ex.margin_currencies:
            return self.finish(plan, st, "rejected", f"{self.exchange} trades use margin_currency "
                               f"{' or '.join(self.ex.margin_currencies)}, not {plan.margin_currency}")
        busy = [tid for tid, s in self.state.items() if tid != plan.id and s.phase in ACTIVE
                and self.plans.get(tid) and self.plans[tid].pair == plan.pair]
        if busy:
            return self.finish(plan, st, "rejected", f"{plan.pair} already has an active trade ({busy[0]})")
        if not all_ticks:
            return
        price = all_ticks[-1][1]
        st.last_tick_ms = all_ticks[-1][0]
        inst = self.ex.instrument(plan)
        try:
            entry_ref = price if plan.is_market else plan.entry
            problem = plan.entry_problem(entry_ref, inst.mmr)
            if not problem and not plan.is_market and plan.direction * price <= plan.direction * plan.entry:
                # the limit is already through the market, so it fills now at about this price
                problem = plan.entry_problem(price, inst.mmr)
            if problem:
                raise PlanError(problem)
            if plan.leverage > inst.max_leverage:
                raise PlanError(f"{plan.pair} allows at most {inst.max_leverage:g}x")
            rate = self.ex.inr_per_usdt() if plan.margin_currency == "INR" else None
            qty = plan.quantity(entry_ref, inst, rate)
            plan.split(qty, inst, strict=True)
            self.ex.preflight(plan)
        except Exception as e:
            return self.finish(plan, st, "rejected", str(e))

        st.plan = asdict(plan)
        st.inr_rate = rate or 0.0
        st.ordered_qty = qty
        st.phase = "entering"
        self.save()                                   # saved BEFORE the order: a crash can't cause a double entry
        if plan.is_market:
            filled, avg = self.ex.market_open(plan, st, qty, price)
            self.entry_done(plan, st, filled, avg, now, maker=False)
        else:
            st.entry_order_id = self.ex.limit_open(plan, st, qty, plan.entry)
            st.entry_placed_at = now
            st.phase = "entry_working"
            self.record(plan, "entry_order", qty, plan.entry,
                        note=f"limit, cancels after {plan.entry_expiry_minutes:g} min if not filled")

    def recover(self, plan, st, now):
        """We crashed after deciding to enter. Look at the exchange; never send the entry again."""
        filled, avg, order_id = self.ex.recover_entry(plan, st)
        if order_id:
            st.entry_order_id, st.entry_placed_at, st.phase = order_id, now, "entry_working"
        elif filled > 0:
            self.entry_done(plan, st, filled, avg, now, maker=not plan.is_market)
        else:
            self.finish(plan, st, "failed", f"entry was interrupted and nothing is on {self.exchange}; not retried")

    def work_entry(self, plan, st, new_ticks, now):
        filled, avg, still_open = self.ex.entry_progress(plan, st, new_ticks)
        grew = filled > st.qty + 1e-12
        if filled > 0 and (not st.protected or (self.ex.resize_protection and grew)):
            # first fill: put sl2 on the exchange right away; more fills: re-size it (Delta)
            st.entry_price, st.qty = avg or st.entry_price, filled
            if not self.protect(plan, st, filled, entry_still_open=still_open):
                return                              # couldn't protect: entry cancelled and position closed
        if not still_open:
            if filled > 0:
                return self.entry_done(plan, st, filled, avg, now, maker=True)
            return self.finish(plan, st, "cancelled", "entry order was cancelled outside Strata")
        if now - st.entry_placed_at >= plan.entry_expiry_minutes * 60:
            self.ex.cancel_entry(plan, st)
            filled, avg, _ = self.ex.entry_progress(plan, st, [])
            if filled > 0:
                return self.entry_done(plan, st, filled, avg, now, maker=True,
                                       note=f"partly filled ({filled:g}) before the {plan.entry_expiry_minutes:g} min expiry")
            return self.finish(plan, st, "cancelled", f"limit not filled within {plan.entry_expiry_minutes:g} min")

    def entry_done(self, plan, st, filled, avg, now, maker, note=""):
        inst = self.ex.instrument(plan)
        st.qty, st.entry_price = filled, avg
        st.sl1, st.sl2 = plan.sl1, plan.sl2
        st.tp_qty = plan.split(filled, inst, strict=False)
        st.tp_done = [q <= 0 for q in st.tp_qty]
        st.timer_started_at = None
        st.phase, st.opened_at, st.note = "open", _now_iso(), note
        fee = filled * avg * (inst.maker_fee_pct if maker else inst.taker_fee_pct) / 100
        st.fees += fee
        st.realized_pnl -= fee
        self.record(plan, "entry", filled, avg, pnl=-fee, fee=fee,
                    note=(note or ("market" if plan.is_market else "limit filled"))
                    + f"; TPs {'/'.join(f'{q:g}' for q in st.tp_qty)}; sl1 {st.sl1:g} sl2 {st.sl2:g}"
                    + (f"; INR/USDT {st.inr_rate:g}" if st.inr_rate else ""))
        if (not st.protected or self.ex.resize_protection) and not self.protect(plan, st, filled):
            return
        _, _, liq = self.ex.position(plan, st, liq=True)
        if liq and plan.direction * liq >= plan.direction * st.sl2:
            log.critical("%s: liquidation price %s is at or before sl2 %s: the exchange would liquidate "
                         "before sl2 fires. Lower the leverage on the next trade.", plan.id, liq, st.sl2)
            st.note = f"WARNING: liquidation {liq} before sl2"

    def protect(self, plan, st, filled, entry_still_open=False):
        """Put sl2 (and the last TP) on the exchange. If that fails, close: never hold an unprotected trade."""
        try:
            st.sl1, st.sl2 = st.sl1 or plan.sl1, st.sl2 or plan.sl2
            self.ex.protect(plan, st)
            st.protected = True
            return True
        except Exception as e:
            log.exception("%s: could not place sl2 on %s; closing so the trade is never unprotected", plan.id,
                          self.exchange)
            if entry_still_open:
                self.ex.cancel_entry(plan, st)
            st.qty = st.qty or filled
            self.close(plan, st, st.entry_price, f"could not place stop on {self.exchange}: {e}")
            return False

    # ================= open trade =================
    def manage(self, plan, st, new_ticks, now):
        # 1) did the exchange close (sl2 / last TP fired) or shrink the position while we weren't looking?
        held, _, _ = self.ex.position(plan, st)
        if held <= 0:
            return self.closed_outside(plan, st, new_ticks)
        if held > st.qty * 1.0001 + 1e-12:
            # Someone added to the position by hand. Strata can't tell its part from theirs, so it
            # stops touching the pair rather than closing or cancelling anything that isn't its own.
            log.critical("%s: %s position on %s is %g, more than Strata's %g: a manual trade was added. "
                         "Strata stops managing it.", plan.id, self.exchange, plan.pair, held, st.qty)
            return self.finish(plan, st, "hands_off",
                               f"position grew to {held:g} (Strata's part {st.qty:g}): manual trade detected; "
                               f"Strata no longer manages it. Its exchange stop/take profit may still be set: "
                               f"check {self.exchange} by hand")
        if held < st.qty - 1e-12:
            log.warning("%s: position shrank outside Strata (%g -> %g)", plan.id, st.qty, held)
            st.qty = held

        # 2) every tick, in order
        stop = TimedStop(plan.side, st.sl1, st.sl2, plan.sl1_timer_minutes * 60)
        price = None
        for ts_ms, price in new_ticks:
            if self.take_profits(plan, st, price):
                return
            started, event = stop.on_tick(st.timer_started_at, price, ts_ms / 1000)
            if event == TIMER_STARTED:
                log.info("%s: price %s reached sl1 %s; %g min timer started", plan.id, price, st.sl1,
                         plan.sl1_timer_minutes)
            elif event == TIMER_RESET:
                log.info("%s: price %s back above sl1 %s; timer reset", plan.id, price, st.sl1)
            st.timer_started_at = started
            if event == HIT_SL2:
                return self.close(plan, st, price, f"sl2 {st.sl2:g} reached")
            if event == TIMER_EXPIRED:
                return self.close(plan, st, price, f"sl1 timer ({plan.sl1_timer_minutes:g} min) ran out")
            st.last_tick_ms = ts_ms

        # 3) the timer also runs out between ticks
        if stop.check(st.timer_started_at, now) == TIMER_EXPIRED:
            last = price if price is not None else self.ex.client.last_price(plan.pair)
            self.close(plan, st, last, f"sl1 timer ({plan.sl1_timer_minutes:g} min) ran out")

    def take_profits(self, plan, st, price):
        """Returns True if the trade is now closed."""
        last = len(plan.take_profits) - 1
        for i, tp in enumerate(plan.take_profits):
            if st.tp_done[i]:
                continue
            if not plan.reached(price, tp.price):
                return False                       # take profits are in order: nothing further is hit
            remaining_after = [j for j in range(i + 1, last + 1) if not st.tp_done[j]]
            if not remaining_after or plan.reached(price, plan.take_profits[-1].price):
                # last take profit (or price already past it): close everything in one go
                self.close(plan, st, price, f"take profit {last + 1} ({plan.take_profits[-1].price:g})")
                st.tp_done = [True] * len(st.tp_done)
                return True
            qty = min(st.tp_qty[i], st.qty)
            fill = self.ex.reduce(plan, st, qty, price)
            inst = self.ex.instrument(plan)
            fee = qty * fill * inst.taker_fee_pct / 100
            pnl = plan.direction * (fill - st.entry_price) * qty - fee
            st.qty = round(st.qty - qty, 10)
            st.tp_done[i] = True
            st.realized_pnl += pnl
            st.fees += fee
            self.record(plan, f"tp{i + 1}", qty, fill, pnl=pnl, fee=fee,
                        note=f"take profit {i + 1} at {tp.price:g} ({tp.percent:g}%)")
            if self.ex.resize_protection and not self.protect(plan, st, st.qty):
                return True                        # couldn't re-place the stop for the rest: it was closed
            self.on_take_profit(plan, st, i)
        return False

    def on_take_profit(self, plan, st, index):
        """Hook after take profit #index (0-based) fills. Currently does nothing.

        Future "move the stop after a take profit": change st.sl1 / st.sl2 here, e.g.
            st.sl1 = st.entry_price            # breakeven
        and, if sl2 moved, update the exchange stop with self.ex.protect(plan, st) (on CoinDCX the
        existing whole-position stop has to be cancelled first). The timed stop reads st.sl1 / st.sl2
        on every tick, so nothing else needs to change.
        """

    def close(self, plan, st, price_hint, reason):
        qty = st.qty
        fill = self.ex.close(plan, st, price_hint)
        inst = self.ex.instrument(plan)
        fee = qty * fill * inst.taker_fee_pct / 100
        pnl = plan.direction * (fill - st.entry_price) * qty - fee
        st.realized_pnl += pnl
        st.fees += fee
        st.qty = 0.0
        self.record(plan, "close", qty, fill, pnl=pnl, fee=fee, note=reason)
        self.finish(plan, st, "closed", f"{reason}; total P&L {st.realized_pnl:+.4f} USDT")

    def closed_outside(self, plan, st, new_ticks):
        """The position is gone: the exchange's sl2 or last-TP order fired (e.g. while we were offline)."""
        price = new_ticks[-1][1] if new_ticks else None
        d, last_tp = plan.direction, plan.take_profits[-1].price
        if price is not None and d * price <= d * st.sl1:
            est, why = st.sl2, f"sl2 fired on {self.exchange}"
        elif price is not None and (plan.reached(price, last_tp) or abs(price - last_tp) / last_tp < 0.003):
            est, why = last_tp, f"last take profit fired on {self.exchange}"
        else:
            est, why = (price or st.entry_price), "position closed outside Strata"
        qty = st.qty
        pnl = d * (est - st.entry_price) * qty
        st.realized_pnl += pnl
        st.qty = 0.0
        try:
            self.ex.close(plan, st, est)               # cancels any leftover orders for the position
        except Exception as e:
            log.warning("%s: cleanup after outside close: %s", plan.id, e)
        self.record(plan, "close", qty, est, pnl=pnl, note=f"{why} (price estimated)")
        self.finish(plan, st, "closed", f"{why}; total P&L ~{st.realized_pnl:+.4f} USDT")

    # ================= reporting =================
    def status(self, now=None, ticks=None):
        """One line per running trade, for the log every 5 minutes."""
        now = now or time.time()
        out = []
        for tid, st in self.state.items():
            if st.phase not in ACTIVE:
                continue
            plan = self.plans[tid]
            line = f"{tid}: {st.phase}"
            if st.phase == "open":
                stop = TimedStop(plan.side, st.sl1, st.sl2, plan.sl1_timer_minutes * 60)
                left = stop.seconds_left(st.timer_started_at, now)
                line += (f" {plan.side} {st.qty:g} @ {st.entry_price:g}, sl1 {st.sl1:g} sl2 {st.sl2:g}, "
                         f"TPs done {sum(st.tp_done)}/{len(st.tp_done)}")
                line += f", TIMER {left:.0f}s left" if left is not None else ""
            recent = (ticks or {}).get(plan.pair)
            if recent:
                line += f", last price {recent[-1][1]:g}"
            out.append(line)
        return out


EXCHANGES = {
    # config file (server-only) / example in git / state file / trade log / healthcheck env var
    "coindcx": dict(config="trades.yaml", example="trades.example.yaml", state="trades_state.json",
                    csv="trades_coindcx_trades.csv", hc="HC_PING_COINDCX_TRADES", default_margin=None),
    "delta": dict(config="delta_trades.yaml", example="delta_trades.example.yaml", state="delta_trades_state.json",
                  csv="trades_delta_trades.csv", hc="HC_PING_DELTA_TRADES", default_margin="USD"),
    "binance": dict(config="binance_trades.yaml", example="binance_trades.example.yaml",
                    state="binance_trades_state.json", csv="trades_binance_trades.csv", hc="HC_PING_BINANCE_TRADES",
                    default_margin="USDT"),
}


def trading_mode(env, exchange):
    """TRADING_MODE_<EXCHANGE> (e.g. TRADING_MODE_DELTA=live) overrides TRADING_MODE for one exchange,
    so each exchange goes live on its own. Anything but "live" means paper."""
    mode = (env.get(f"TRADING_MODE_{exchange.upper()}") or env.get("TRADING_MODE") or "paper").strip().lower()
    return "live" if mode == "live" else "paper"


def build_executor(exchange, cfg, env, mode):
    if exchange == "coindcx":
        from .coindcx_futures import CoinDCXFutures
        from .executors import LiveExecutor, PaperExecutor
        client = CoinDCXFutures(env.get("COINDCX_API_KEY", ""), env.get("COINDCX_API_SECRET", ""),
                                notification=cfg.get("notification", "email_notification"))
        return (LiveExecutor if mode == "live" else PaperExecutor)(client, cfg.get("inr_per_usdt"))
    if exchange == "delta":
        from .delta import DeltaClient, DeltaLiveExecutor
        from .executors import PaperExecutor
        client = DeltaClient(env.get("DELTA_API_KEY", ""), env.get("DELTA_API_SECRET", ""),
                             base_url=cfg.get("base_url") or None, price_source=cfg.get("price_source", "mark"))
        return DeltaLiveExecutor(client) if mode == "live" else PaperExecutor(client)
    if exchange == "binance":
        from .binance import BinanceClient, BinanceLiveExecutor
        from .executors import PaperExecutor
        client = BinanceClient(env.get("BINANCE_API_KEY", ""), env.get("BINANCE_API_SECRET", ""),
                               base_url=cfg.get("base_url") or None, price_source=cfg.get("price_source", "mark"))
        return BinanceLiveExecutor(client) if mode == "live" else PaperExecutor(client)
    raise ValueError(f"unknown exchange {exchange!r}")


def run(root: Path, env: dict, exchange="coindcx"):
    """Entry point: main.py --platform coindcx_trades | binance_trades | delta_trades."""
    import yaml

    from ..healthcheck import ping

    x = EXCHANGES[exchange]
    path = root / "config" / x["config"]                    # the server's own file, not in git
    if not path.exists():
        path = root / "config" / x["example"]
        log.warning("config/%s not found; using the example file (copy it to start trading)", x["config"])
    cfg = yaml.safe_load(path.read_text()) or {}
    mode = trading_mode(env, exchange)
    executor = build_executor(exchange, cfg, env, mode)
    raw = cfg.get("trades") or []
    if x["default_margin"]:
        raw = [{"margin_currency": x["default_margin"], **(t or {})} for t in raw]
    plans, rejected = load_plans(raw, log)
    mgr = TradeManager(plans, executor, root / "state", root / "logs", rejected,
                       state_file=x["state"], csv_file=x["csv"],
                       allowed_pairs=cfg.get("allowed_pairs"), blocked_pairs=cfg.get("blocked_pairs"))
    hc = env.get(x["hc"])
    poll = float(cfg.get("poll_seconds", 1))
    log.info("%s timed-stop trader starting in %s mode with %d trade(s) in config", executor.exchange_name,
             mode.upper(), len(plans))
    check = getattr(executor.client, "startup_check", None)
    if check:
        try:
            log.info("  %s", check())
        except Exception as e:
            log.warning("  startup check failed: %s", e)
    if mgr.blocked_pairs or mgr.allowed_pairs:
        log.info("  pair guard: blocked %s, allowed %s", sorted(mgr.blocked_pairs) or "-",
                 sorted(mgr.allowed_pairs) or "all")
    for tid, st in mgr.state.items():
        log.info("  %s: %s %s", tid, st.phase, st.note)
    last_status, last_ping, failures = 0.0, 0.0, 0
    while True:
        try:
            ticks = mgr.tick()
            failures = 0
            now = time.time()
            if now - last_status >= 300:
                for line in mgr.status(now, ticks) or ["no active trades"]:
                    log.info("status: %s", line)
                last_status = now
            if now - last_ping >= 60:
                ping(hc)
                last_ping = now
        except Exception as e:
            failures += 1
            log.exception("loop failed (%d in a row)", failures)
            if failures in (5, 60, 600):
                ping(hc, "fail", repr(e))
        time.sleep(poll)
