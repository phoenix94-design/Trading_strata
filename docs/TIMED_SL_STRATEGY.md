# Timed-stop strategy (CoinDCX and Binance futures)

Ishwar's main strategy, agreed 2026-11-17. The same rules and code run on several exchanges:

| Exchange | Service | Trades file (server-only, not in git) | Example in git |
|---|---|---|---|
| CoinDCX (crypto, gold, oil; USDT or ₹ margin) | `strata@coindcx_trades` | `config/trades.yaml` | `config/trades.example.yaml` |
| Binance USDⓈ-M (US stock/index perps such as QQQUSDT, plus crypto; USDT margin) | `strata@binance_trades` | `config/binance_trades.yaml` | `config/binance_trades.example.yaml` |
| Delta Exchange India (built, **parked**: Ishwar chose Binance on 2026-11-29) | `strata@delta_trades` | `config/delta_trades.yaml` | `config/delta_trades.example.yaml` |

`install.sh` creates the trades files from the examples. This file is the handoff: the rules, how to
add a trade, how it runs, and how to change it. Exchange specifics are in "Binance USDⓈ-M Futures"
and "Delta Exchange India" below.

## The rules

| Part | Rule |
|---|---|
| Instruments | CoinDCX futures pairs (`B-XXX_USDT`): crypto plus gold (`B-XAU_USDT`), silver (`B-XAG_USDT`), oil (`B-CL_USDT`, `B-BZ_USDT`), gas, copper. Margin in **USDT** or **INR** (the app's "INR-M Futures"). **The app's "Global Futures" (S&P500, NSDQ100, NVDA, pre-IPO...) are not in CoinDCX's API and can't be automated.** |
| Direction | Long or short. |
| Entry | `market`, or a limit price that is cancelled if it isn't filled within `entry_expiry_minutes`. If only part fills before the expiry, Strata trades that part. |
| Take profits | One or more. Each closes a set **percent** of the position, and the percents must add up to **exactly 100**. The last one closes whatever is left. |
| sl1 / sl2 | Two stops. sl1 is nearer the entry and sl2 is further away. See the next section. |
| Margin, leverage | Asked before every trade. Margin is given in USDT or ₹. |
| Several trades | Yes, side by side. Only one active trade per pair, because each exchange keeps one position per pair. |
| Manual trading | Left alone: see "Manual trades are never touched". |
| Later | Moving the stops after a take profit (hook ready, see "Extending"). Telegram alerts. |

### The two stops (long; a short is the mirror image)

```
          take profits ...
  -------- entry ---------
     SAFE: no timer. One tick here stops AND resets the timer.
  -------- sl1 -----------   price touches sl1 -> timer starts (full length)
     WARNING: timer running
       - timer runs out while price is still here -> close at market   (scenario 3)
       - one tick back above sl1 -> timer stops and resets            (scenario 2)
         (touching sl1 again starts the full timer again)
  -------- sl2 -----------   price touches sl2 -> close at sl2         (scenario 1)
```

### Worked example (confirmed with Ishwar)

Long BTC: limit 63,500; TP1 64,500 (50%), TP2 65,500 (50%); sl1 63,000; sl2 62,500; timer 10 min.
1. The limit fills at 63,500. Straight away, a whole-position stop at 62,500 and a whole-position
   take profit at 65,500 are placed **on CoinDCX**.
2. 10:20 price touches 63,000, so the timer starts. 10:24 price is at 63,200, so the timer resets.
   10:31 price is at 62,950, so the full 10-minute timer starts again.
3. Then one of: 62,500 is reached, so the trade closes at sl2. Or price stays between 62,500 and
   63,000 until 10:41, so it closes at market. Or price climbs back above 63,000, so the timer
   resets; TP1 then sells half and TP2 the rest.

## Adding a trade

Before each trade, ask Ishwar for: pair, margin currency, side, entry (market or limit, plus the
expiry for a limit), take profits with percents, sl1, sl2, timer minutes, **margin and leverage**.
Then append it to `config/trades.yaml` with a **new id** and restart:

```yaml
  - id: btc-2026-11-18-1
    pair: B-BTC_USDT
    margin_currency: USDT        # or INR
    side: long
    entry: 63500                 # or: market
    entry_expiry_minutes: 120    # limit only
    margin: 50                   # USDT (or ₹ if margin_currency: INR)
    leverage: 5
    take_profits:
      - {price: 64500, percent: 50}
      - {price: 65500, percent: 50}
    sl1: 63000
    sl2: 62500
    sl1_timer_minutes: 10
```
```bash
sudo systemctl restart strata@coindcx_trades     # safe at any time: state and timers persist
journalctl -u strata@coindcx_trades -n 30
```

Strata checks the trade before sending anything, and the log says why if it refuses:
- percents add up to 100
- prices are in the right order for the side
- a limit entry has an expiry
- the size is at least the pair's minimum and every take profit part is too (e.g. BTC: 0.001)
- sl2 is well inside the liquidation distance for the leverage
- for a market entry, the current price is between sl1 and TP1
- the pair is not already in use

**Size:** quantity = margin × leverage ÷ entry price (₹ margin is converted at CoinDCX's own INR
rate), rounded **down** to the pair's step. Example: 50 USDT × 5 at 63,500 = 0.003 BTC.

**Fees (per side):** BTC 0.059% for market orders and 0.0236% for limit orders. Gold, silver and oil
are 0.0118%. A market round trip on BTC costs ~0.12%, so take profits very close to the entry can't
make money.

## Manual trades are never touched

Ishwar also trades by hand on the same accounts. Strata protects those trades in four ways:
1. **Pair guard** (top of each trades file): `blocked_pairs` are never traded. If `allowed_pairs`
   is non-empty, only those pairs are traded. Put every pair traded by hand in `blocked_pairs`.
2. **Busy pair refused:** a trade is refused if its pair already has a position or open orders on
   the exchange.
3. **Only its own orders cancelled:** Strata tracks the ids of the orders it placed (on Binance and
   Delta also a client order id prefix `st-`) and cancels only those. On CoinDCX the
   cancel-all-for-position call is used only when every open order on the pair is Strata's.
   Cancel-all and close-all endpoints are never used. On Binance, stop orders live in a separate
   "algo order" list, and both lists are checked.
4. **Hands off if the position grows:** if the exchange position becomes bigger than Strata's own
   size (someone added to it by hand), Strata stops managing it, closes nothing, and sets phase
   `hands_off` with a note. Its exchange stop and take profit may still be on the position, so
   check by hand.

## What runs where

| Piece | Where | Works when the home server is off? |
|---|---|---|
| sl2 | CoinDCX, whole-position `stop_market` (create_tpsl) | **yes** |
| Last take profit | CoinDCX, whole-position `take_profit_market` | **yes** |
| Earlier take profits | Strata, market orders after a position check | no (resumes on restart) |
| sl1 timer | Strata; timer saved to disk | no (if the timer ran out while offline, it closes right after restart) |
| Limit-entry expiry | Strata | no (cancels on restart) |
| Placing sl2 after a limit fill | Strata, right after the fill | **no**: a limit that fills while the server is off has no sl2 until Strata is back (it places it on its first loop). The UPS and auto-restart keep this window short. |

Why: CoinDCX allows one take profit and one stop per position, and has no reduce-only flag. So
partial take profits can't safely sit on the exchange: after a stop they could open a reverse
position. After every close, Strata cancels any leftover orders for the position.

## States (`state/trades_state.json`)

`new` → `entering` → `entry_working` (limit) → `open` → `closed`, or `rejected` / `cancelled` /
`failed` / `invalid`, with a `note` saying why.
- A trade that has started is **frozen**: its plan is copied into the state, and later edits to the
  config are ignored.
- `entering` is saved *before* the entry order is sent. If Strata crashes there, it checks CoinDCX
  on restart and **never resends** the entry.
- `invalid` = the config entry is wrong. Fixing it under the same id lets it run. `rejected` is
  never retried by itself.
- Trade log: `logs/trades_coindcx_trades.csv` (entry, tp1..n, close, with P&L and fees in USDT).
- A status line goes to the journal every 5 min, including the timer's seconds left.

## Going live (only when Ishwar says so)

1. CoinDCX API key with futures permission; put it in `.env` (`chmod 600`). The home server's
   clock must be NTP-synced, because CoinDCX rejects orders whose timestamp is more than 10 s off.
2. First live trade: the smallest size, low leverage, a pair with nothing open, and watch it:
   - [ ] leverage update accepted (`update_leverage`)
   - [ ] entry fills; the position shows on CoinDCX
   - [ ] the app shows a full-position SL at sl2 and TP at the last take profit
   - [ ] a partial take profit reduces the position (no reverse position)
   - [ ] the close leaves no open orders behind
   - [ ] (to close the gap above) whether `create_tpsl` is accepted on a flat position's id before a
         limit entry fills. If it is, sl2 could go on CoinDCX before the fill.
3. Set `TRADING_MODE_COINDCX=live` in `.env` (live for CoinDCX only; `TRADING_MODE_DELTA` does the
   same for Delta, and plain `TRADING_MODE` applies to both), then run
   `sudo systemctl restart strata@coindcx_trades`.

## Binance USDⓈ-M Futures

Why: the CoinDCX app's "Global Futures" (Nasdaq 100, S&P 500, US stocks) are not in CoinDCX's API.
Binance lists them as liquid perpetuals: QQQUSDT traded ~$129M in a day (Delta's QQQBUSD: ~$0.3M).
The API details were checked against Binance's official Python SDK (binance-connector-python).

| Topic | Binance |
|---|---|
| Margin | **USDT** (`margin_currency` defaults to USDT in `binance_trades.yaml`; INR/USD are refused). |
| Size | In the asset itself: QQQUSDT steps of 0.01 QQQ. Quantity = margin × leverage ÷ price, rounded down; e.g. 50 USDT × 5 at 655 = 0.38 QQQ (split 0.19/0.19). Minimum order value 5 USDT. |
| Account setup | **One-way position mode required.** It is account-wide, so Strata never changes it and refuses to trade in Hedge mode. Strata sets ISOLATED margin and the leverage on the symbol before each entry, and only when the symbol is flat with no orders. |
| Leverage | Max and maintenance margin come from the account's first leverage bracket (QQQUSDT: 25x, MMR 2%). Without keys (paper), Strata assumes a conservative 20x and 2.5%. |
| Fees | The account's own rates (`commissionRate`). Without keys: 0.02% maker / 0.05% taker. If the lookup fails (for example right after a key is created), the defaults are used and the lookup is retried every minute. The startup log line says whether the keys work. |
| Prices | `price_source: mark` (default) or `last_traded`. Stops trigger on the same price type (MARK_PRICE / CONTRACT_PRICE). |
| Limit entries | Must be within Binance's band around the mark price (QQQUSDT ±3%), checked before sending. |
| Protection | sl2 = STOP_MARKET and the last take profit = TAKE_PROFIT_MARKET, both reduceOnly algo orders sized to the position, re-placed after every fill and partial take profit. Every exit Strata sends is reduceOnly. |
| Keys | `BINANCE_API_KEY`, `BINANCE_API_SECRET` in `.env`. Restrict the key to the server's static IPv4, enable Futures, never withdrawals. Strata talks to Binance over IPv4 only. |
| Live switch | `TRADING_MODE_BINANCE=live` (or `TRADING_MODE=live` for every exchange). |
| Check keys | `venv/bin/python -m strata.futures.binance_check QQQUSDT` reads the position mode, position, orders, bracket, fees and balance. It never places or cancels anything. |

To confirm on the first live Binance trade (smallest size, low leverage):
- [ ] `binance_check` shows `signed OK` and "one-way"
- [ ] entry fills, and the position shows as ISOLATED at the chosen leverage
- [ ] two reduceOnly stop orders (sl2 and the last TP) show under "TP/SL" or open orders
- [ ] after a partial take profit, they are re-placed for the smaller size
- [ ] the close leaves no Strata orders behind, and manual orders are untouched

## Delta Exchange India

Status: built and tested on a fake exchange, but **parked**. Ishwar chose Binance (2026-11-29)
because Delta's stock perps trade too thinly. Kept for reference; not deployed.

Why it was built: the CoinDCX app's "Global Futures" (Nasdaq 100, S&P 500, US stocks) are not in CoinDCX's API.
Delta India lists them as perpetuals: QQQBUSD (Nasdaq 100), SPYBUSD, TQQQBUSD, NVDABUSD, AAPLBUSD,
TSLABUSD, MSFTBUSD, AMZNBUSD, METABUSD, GOOGLBUSD.

| Topic | Delta |
|---|---|
| Margin | **USD** (`margin_currency` defaults to USD in `delta_trades.yaml`; USDT/INR are refused). |
| Size | Whole **contracts**. QQQBUSD: 1 contract = 0.01 QQQB (~$6.5). Quantity = margin × leverage ÷ price, rounded down to whole contracts; e.g. 100 USD × 5 at 655 = 0.76 = 76 contracts. |
| Leverage | Max = 100 ÷ initial margin (QQQBUSD: 4% → 25x). Set on the product before each entry. |
| Fees | 0.02% maker / 0.02% taker on QQQBUSD, plus 18% GST (Strata adds it in its P&L). |
| Prices | `price_source: mark` (default): the mark price, sampled every poll. `last_traded` uses public trades instead. The stocks trade thinly (QQQBUSD ~$0.3M a day, and a 50-contract market order moved it ~0.5%), so the mark price is the steadier signal. Delta's stop orders trigger on the same price type. |
| Hours | Trades 24/7 (the index follows the QQQB token on Binance). Expect gaps at the US open. Entries need `product_trading_status` = operational. |
| Protection | sl2 and the last take profit are **reduce_only stop orders** (market on trigger), sized to the position and re-placed after every partial take profit. Bracket orders are not used (QQQBUSD has `show_bracket_orders=false`). Every exit Strata sends is `reduce_only`, so it can never flip a position. |
| Keys | `DELTA_API_KEY`, `DELTA_API_SECRET` in `.env`. Trading keys need a whitelisted **India IPv4** (the server's static IPv4). Strata talks to Delta over IPv4 only, because the IPv6 address changes. |
| Check keys | `venv/bin/python -m strata.futures.delta_check QQQBUSD` reads the position, open orders and leverage. It never places or cancels anything. |

To confirm on the first live Delta trade (smallest size, low leverage):
- [ ] `delta_check` shows `signed OK`
- [ ] entry fills in whole contracts, and the position shows on Delta
- [ ] two reduce-only stop orders (sl2 and the last TP) show on Delta at the right prices
- [ ] after a partial take profit, they are re-placed for the smaller size
- [ ] the close leaves no Strata orders behind, and manual orders are untouched

## Code map

| File | What |
|---|---|
| `strata/futures/plan.py` | `TradePlan`: config, validation, sizing, take-profit split. `Instrument`: exchange rules. |
| `strata/futures/stops.py` | `TimedStop`: the sl1/sl2/timer rules, pure logic. |
| `strata/futures/trader.py` | `TradeManager`: runs all trades, the state machine, persistence, CSV, `run()`. |
| `strata/futures/executors.py` | `PaperExecutor` (simulated fills, any exchange) and `LiveExecutor` (CoinDCX orders). |
| `strata/futures/binance.py` | Binance USDⓈ-M: `BinanceClient` (signed REST) and `BinanceLiveExecutor`. |
| `strata/futures/binance_check.py` | Read-only key check for Binance. |
| `strata/futures/net.py` | IPv4-only helper for whitelisted keys. |
| `strata/futures/delta.py` | Delta India (parked): `DeltaClient` and `DeltaLiveExecutor`. |
| `strata/futures/delta_check.py` | Read-only key check for Delta. |
| `strata/futures/coindcx_futures.py` | The CoinDCX REST client, with notes on verified API behaviour. |
| `tests/test_timed_sl.py` | All three stop scenarios, take profits, limits, shorts, restarts, live safety, manual-trade guard. |
| `tests/test_binance.py` | Binance signing, rules, paper trading, and the live order flow on a fake exchange. |
| `tests/test_delta.py` | Delta signing, contracts, paper trading, and the live order flow on a fake exchange. |
| `config/trades.example.yaml` | Template; the live file `config/trades.yaml` exists only on the server. |

## Extending

- **Move the stop after a take profit:** `TradeManager.on_take_profit()` in `trader.py`. Change
  `st.sl1` / `st.sl2` there; the timed stop reads them on every tick. If sl2 moves, also update the
  exchange stop: cancel the old whole-position SL, then call `self.ex.protect()`. Add a per-trade
  option through `TradePlan.extra`, which keeps unknown config keys.
- **Alerts:** call a notifier from `TradeManager.record()` (every fill) and from the
  `TIMER_STARTED` branch in `manage()`.
- **Exact ticks:** prices come from `/data/trades` (the last 30 trades, about 2 s of BTC), polled
  every second. A burst can skip ticks. CoinDCX recommends its futures websocket; swap it in behind
  `Executor.ticks()`.

## CoinDCX API facts used (docs.coindcx.com, 2026-11-17)

- Orders: `POST .../futures/orders/create` with `{"order": {...}}`. Market orders have no price and
  no `time_in_force`. `margin_currency_short_name` is USDT (default) or INR. Leverage must equal
  the position's saved leverage, so Strata calls `positions/update_leverage` first.
- List orders needs `status` and `side`. Positions, orders and cancel-all default to USDT margin,
  so pass `["INR"]` for INR trades.
- `create_tpsl`: only `take_profit_market` / `stop_market`, on the **whole** position. One of each
  per position ("TP already exists").
- `positions/exit` closes the whole position. `cancel_all_open_orders_for_position` clears its
  orders.
- INR margin rate: `POST /api/v1/derivatives/futures/data/conversions` (signed).
- Observed live (2026-11-30, a manual trade): when a position is closed, CoinDCX cancels its
  create_tpsl stop by itself, and no orders are left on the pair. A plain sell for the full size
  closes a long (one position per pair, netted).
- Still not documented: whether the exchange stop triggers on the last price or the mark price.
