# Status: where things stand

Updated 2026-11-29. Keep this short. Details live in the linked docs.

## Since 2026-11-29
- **Binance USDⓈ-M connector** (`strata@binance_trades`) for US stock/index perps (QQQUSDT etc.) and
  crypto, checked against Binance's official Python SDK. Paper first; live only on Ishwar's say-so.
  Keys: `BINANCE_API_KEY` / `BINANCE_API_SECRET` (restricted to the server's static IPv4, Futures on,
  no withdrawals). Needs One-way position mode.
- Binance paper-tested on live prices (2026-11-29/30): market and limit entries (the limit filled as
  maker), TP1/TP2, one-tick timer resets and expiry, longs and shorts on QQQUSDT, SPYUSDT and
  NVDAUSDT. The key check passes (one-way mode). Ishwar chose to stay in **paper on both exchanges**
  for now.
- Delta Exchange India connector: built, then **parked** when Ishwar chose Binance (thin volume).
- **Manual-trade guard** on every exchange: `blocked_pairs` / `allowed_pairs`, busy pairs refused,
  only Strata's own orders cancelled, and `hands_off` if a position grows by hand.
- **Per-exchange live switch**: `TRADING_MODE_COINDCX`, `TRADING_MODE_BINANCE` (`TRADING_MODE` = all).
- The server has a static public IPv4 (confirmed 2026-11-24); the CoinDCX keys are in `.env`
  (a read-only call works).

## Since 2026-12-01
- **Zerodha, several accounts** (`strata@zerodha`, `strata@zerodha-2`) and an **Angel One SmartAPI**
  connector (`strata@angelone`), both on the equity engine, paper first:
  [INDIAN_BROKERS.md](INDIAN_BROKERS.md). The keys aren't on the server yet.

- First paper day (2026-12-02): Angel One logged in by itself, but most candle calls were refused
  (rate limit). Fixed: candles only when due, spaced calls, back-off, one-line errors, login reminders.
- Ubuntu's unattended upgrades restarted the strata@ services at 06:19 (needrestart). They are
  restart-safe (state on disk, stops held at the exchange). Optional: to stop such automatic
  restarts, so they happen only at the 03:30 reboot or by hand, create
  `/etc/needrestart/conf.d/strata.conf` containing `$nrconf{override_rc}{qr(^strata@)} = 0;`.
  Ishwar's call, as it also delays library security fixes for these services.

## Done
- Phase 5 on the home server: Strata installed as systemd services, all in **paper mode**.
- **Timed-stop trader** on CoinDCX (`strata@coindcx_trades`, [TIMED_SL_STRATEGY.md](TIMED_SL_STRATEGY.md)),
  checked in paper mode on live prices: sl2 close, one-tick timer reset, timer expiry, partial take
  profit, INR sizing, restart mid-trade.
- Static public IPv4 on the server; CoinDCX keys bound to it (read-only call OK).
- Earlier simple price-level bot (`strata@coindcx_futures`): idle, paper.

## Next (in order)
1. On the server: list every manually traded pair in `blocked_pairs` in `config/trades.yaml` and
   `config/binance_trades.yaml` BEFORE any live mode.
2. Deploy `strata@binance_trades` in paper mode and run a paper trade on QQQUSDT.
3. Ishwar adds `BINANCE_API_KEY` / `BINANCE_API_SECRET`, then run
   `venv/bin/python -m strata.futures.binance_check QQQUSDT` (read-only).
4. First live trades only on Ishwar's say-so: smallest size, low leverage, following the checklists
   in [TIMED_SL_STRATEGY.md](TIMED_SL_STRATEGY.md).

## Later (agreed)
- Move sl1/sl2 after a take profit (e.g. stop to entry after TP1): hook `TradeManager.on_take_profit()`.
  Waiting on Ishwar's decision; the paper SPY short showed why: +0.45 at TP1, then -0.33 on the rest.
- Telegram alerts.
- Alert (Healthchecks fail ping) when private API calls keep failing, e.g. after an IP change.
- Futures websocket instead of polling `/data/trades`.

## Not possible
- The CoinDCX app's "Global Futures" (S&P500, NSDQ100, NVDA, pre-IPO) are not in CoinDCX's API.
  Binance covers the main ones (QQQUSDT, ...) through `strata@binance_trades`.
