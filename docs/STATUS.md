# Status: where things stand

Updated 2026-11-29. Keep this short. Details live in the linked docs.

## Since 2026-11-29
- **Delta Exchange India connector** (`strata@delta_trades`) for US stock/index perps (QQQBUSD etc.),
  built from Delta's docs as quoted by the home server. Paper first; live only on Ishwar's say-so.
  Keys: `DELTA_API_KEY` / `DELTA_API_SECRET` (whitelisted to the server's static IPv4).
- **Manual-trade guard** on both exchanges: `blocked_pairs` / `allowed_pairs`, busy pairs refused,
  only Strata's own orders cancelled, and `hands_off` if a position grows by hand.
- The server now has a static public IPv4 (confirmed 2026-11-24), and the CoinDCX keys are in `.env`
  (a read-only call works).

## Done
- Phase 5 on the home server: Strata installed as systemd services, all in **paper mode**.
- **Timed-stop trader** on CoinDCX (`strata@coindcx_trades`, [TIMED_SL_STRATEGY.md](TIMED_SL_STRATEGY.md)),
  checked in paper mode on live prices: sl2 close, one-tick timer reset, timer expiry, partial take
  profit, INR sizing, restart mid-trade.
- Static public IPv4 on the server; CoinDCX keys bound to it (read-only call OK).
- Earlier simple price-level bot (`strata@coindcx_futures`): idle, paper.

## Next (in order)
1. On the server: list every manually traded pair in `blocked_pairs` in `config/trades.yaml` (and
   `config/delta_trades.yaml`) BEFORE any live mode.
2. Deploy `strata@delta_trades` in paper mode and run a paper trade on QQQBUSD.
3. Ishwar adds `DELTA_API_KEY` / `DELTA_API_SECRET` (key whitelisted to the server's IPv4), then
   run `venv/bin/python -m strata.futures.delta_check QQQBUSD` (read-only).
4. First live trades only on Ishwar's say-so: smallest size, low leverage, following the checklists
   in [TIMED_SL_STRATEGY.md](TIMED_SL_STRATEGY.md).

## Later (agreed)
- Move sl1/sl2 after a take profit: hook `TradeManager.on_take_profit()`.
- Telegram alerts.
- Alert (Healthchecks fail ping) when private API calls keep failing, e.g. after an IP change.
- Futures websocket instead of polling `/data/trades`.

## Not possible
- The CoinDCX app's "Global Futures" (S&P500, NSDQ100, NVDA, pre-IPO) are not in CoinDCX's API.
  Delta India covers the main ones (QQQBUSD, SPYBUSD, NVDABUSD, ...) through `strata@delta_trades`.
