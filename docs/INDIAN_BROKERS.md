# Indian brokers: Zerodha (two accounts) and Angel One

Added 2026-12-01. Paper first; live only on Ishwar's explicit say-so. Keys go in `~/strata/.env`, which
Ishwar fills in himself. They are never sent in chat.

## What runs

Each account is its own service running Strata's equity engine: NSE delivery, long only, the
`ema_trend` strategy from `config/<broker>.yaml`, and a GTT stop-loss placed at the broker after
every buy. The timed-stop strategy (`strata/futures/`) is not wired to these brokers yet. That would
need NSE F&O support (lot sizes, expiries, product types) and is a separate piece of work.

| Account | Service | Config (falls back to the broker file) | Daily login |
|---|---|---|---|
| Zerodha, first | `strata@zerodha` | `config/zerodha.yaml` | `venv/bin/python -m strata.zerodha_login` |
| Zerodha, second | `strata@zerodha-2` | `config/zerodha-2.yaml` → `config/zerodha.yaml` | `venv/bin/python -m strata.zerodha_login 2` |
| Angel One | `strata@angelone` | `config/angelone.yaml` | automatic, or `venv/bin/python -m strata.angel_login` |

How accounts work (`strata/accounts.py`): the platform `zerodha-2` means broker `zerodha`, account
`2`. That account's keys are the usual names plus `_2` (`KITE_API_KEY_2`), its files carry `_2`
(`state/zerodha_token_2.json`), and it has its own live switch (`TRADING_MODE_ZERODHA_2`, then
`TRADING_MODE_ZERODHA`, then `TRADING_MODE`). A third account works the same way, e.g. `zerodha-3`.

## .env lines

```
# Zerodha, first account
KITE_API_KEY=
KITE_API_SECRET=
# Zerodha, second account
KITE_API_KEY_2=
KITE_API_SECRET_2=
# Angel One
ANGEL_API_KEY=
ANGEL_CLIENT_CODE=
ANGEL_PIN=              # optional: automatic login
ANGEL_TOTP_SECRET=      # optional: automatic login
SERVER_PUBLIC_IP=       # the static IPv4 (Angel One header; looked up if blank)
# optional
HC_PING_ZERODHA=
HC_PING_ZERODHA_2=
HC_PING_ANGELONE=
```

## Daily logins and which secrets sit on the server

| | Zerodha | Angel One |
|---|---|---|
| Session ends | Every morning (tokens are flushed early in the day; log in after the flush) | Every night at 12 midnight |
| Login | **Manual only.** Zerodha says automating the login is against regulation. Open the printed URL, log in, and paste the `request_token`: about 30 s a day per account. | **Automatic or manual**, Ishwar's choice (below). Angel One's official SDK itself shows the automatic TOTP login. |
| On the server | API key and API secret per account, plus today's access token (chmod 600) | Always: API key and client code. For automatic login, also the **MPIN** and the **TOTP secret** (the text behind the QR code shown when TOTP is enabled). |

**Angel One, the choice:**
- **Manual (safer):** leave `ANGEL_PIN` and `ANGEL_TOTP_SECRET` blank. Each trading morning run
  `venv/bin/python -m strata.angel_login`, type the MPIN (not stored) and the 6-digit code from the
  authenticator app. With only the API key and client code, nobody can log in from the server.
- **Automatic:** fill in both. Strata logs in by itself each trading day. Anyone who can read `.env`
  can then log in to the account, so it relies on the server being locked down (Tailscale only, SSH
  keys, `.env` chmod 600). To avoid an account lockout, Strata waits 15 min after a failed automatic
  login and stops trying after 3 failures until restarted.

Either way, Strata sends a Healthchecks "fail" ping during market hours while a login is missing,
which doubles as the morning reminder. A session the broker rejects is dropped at once.

## One static IP for three accounts?

What the rules say. Sources are broker and vendor summaries of SEBI's Feb 2025 circular and NSE's
implementation standards; confirm with each broker, since they register the IP:
- A static IP belongs to **one client**. It may be shared only within the client's **immediate
  family: self, spouse, dependent children and dependent parents**, and only with the broker's
  consent (a written, registered-email or 2FA-validated request). A sibling, for example, needs his
  own IP.
- Zerodha allows a primary and an optional secondary IP per API key, changeable once a week.
- Angel One: orders and GTT are accepted only from the app's registered primary static IPv4 (from
  1 April 2026). One SmartAPI app per unique primary static IP. Market data doesn't need the IP.

For Ishwar's three accounts:
- **His own Zerodha account and his own Angel One account** can both register the server's IP. It
  is his own IP at two brokers, not shared with another client.
- **The second Zerodha account:** if it belongs to his spouse, a dependent child or a dependent
  parent, the IP can be shared with Zerodha's consent. Otherwise it needs its own static IP. Ask
  Zerodha support before registering it.

## Per-account setup (Ishwar)

**Each Zerodha account:**
1. At developers.kite.trade, log in with that account and create a Kite Connect app. The paid
   Connect plan is needed, because Strata reads live prices and historical candles.
2. Set the app's redirect URL (any URL you can copy from, e.g. `https://127.0.0.1/`), and register
   the static IP on the app.
3. Put the API key and secret in `.env` (`KITE_API_KEY` / `KITE_API_SECRET`, or the `_2` names).
4. Each trading morning, run `zerodha_login` (with `2` for the second account) and paste the
   `request_token`.

**Angel One:**
1. At smartapi.angelone.in, create a **Trading APIs** app and enter the server's static IPv4 as the
   primary IP.
2. Enable TOTP for the account (Angel One app or website). For automatic login, keep the secret
   shown with the QR code.
3. Fill in `ANGEL_API_KEY` and `ANGEL_CLIENT_CODE`. For automatic login, also `ANGEL_PIN` and
   `ANGEL_TOTP_SECRET`.
4. Run `venv/bin/python -m strata.angel_login`. It logs in and shows the available cash.

**Deploy (paper):** `bash deploy/install.sh zerodha zerodha-2 angelone`. Paper mode still needs the
daily login, because prices come from the broker.

## Rate limits (seen on the first paper day, 2026-12-02)

Angel One refused 85 of 89 history (candle) calls with HTTP 403 "Access denied because of exceeding
access rate", although Strata asked only twice a minute. Angel One's stated limit for getCandleData is
3 per second and 180 per minute, but its forum has several reports of the same refusal far below that.
Strata now:
- asks for candles only when a new one should have closed (once an hour per symbol for 1h candles,
  plus a few one-minute retries just after a close if the candle is late)
- keeps Angel One calls at least 0.35 s apart, and history/search calls at least 1 s apart
- after a rate-limit refusal, sends nothing to Angel One for 60 s, then 120, 240... up to 15 min
  (reset by the next normal answer); a rate limit no longer looks like a lost session
- logs one line per failure, summarising repeats every 10 minutes, instead of a traceback each minute
- logs "login needed" every 30 minutes during market hours while a Zerodha/Angel One login is missing

## Verified vs to confirm

- Angel One routes, headers and login body come from the official SDK (angel-one/smartapi-python).
  To confirm on the first trades: GTT price units (rupees assumed), the candle row format
  `[time, open, high, low, close, volume]`, and that orders from the registered IP are accepted.
- Zerodha uses the official `kiteconnect` package, as before.

## Sources

- Static IP and family sharing: [Shoonya](https://shoonya.com/blog/sebi-algo-trading-rules/),
  [FYERS](https://fyers.in/community/t/sebis-new-algo-trading-rules-kick-in-on-april-1-here-is-what-changes-for-you/12267),
  [Groww](https://groww.in/blog/nse-issues-new-compliance-norms-for-retail-algo-trading),
  [AlgoIP](https://algoip.in/compliance),
  [Zerodha Z-Connect overview](https://zerodha.com/z-connect/general/a-comprehensive-overview-of-nses-circular-on-the-new-retail-algo-trading-framework),
  [Zerodha: static IP](https://support.zerodha.com/category/trading-and-markets/general-kite/kite-api/articles/static-ip)
- Angel One: [SmartAPI changes from 1 April 2026](https://www.angelone.in/news/market-updates/what-s-changing-in-angel-one-s-smartapi-access-from-april-1-2026),
  [SmartAPI forum: SEBI updates](https://smartapi.angelone.in/smartapi/forum/post/18437),
  official SDK [angel-one/smartapi-python](https://github.com/angel-one/smartapi-python)
- Zerodha login automation: [Kite forum](https://kite.trade/forum/discussion/9738/totp-and-auto-access-token-generation),
  [daily token refresh](https://kite.trade/forum/discussion/16226/how-to-keep-the-api-running)
