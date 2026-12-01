"""Strata entry point.

    venv/bin/python main.py --platform coindcx          # run forever (what systemd does)
    venv/bin/python main.py --platform coindcx --once   # one loop, then exit (for testing)
    venv/bin/python main.py --platform zerodha-2        # second Zerodha account (strata/accounts.py)
    venv/bin/python main.py --platform angelone         # Angel One (config/angelone.yaml)
    venv/bin/python main.py --platform coindcx_futures  # price-level futures bot (config/coindcx_futures.yaml)
    venv/bin/python main.py --platform coindcx_trades   # timed-stop trader on CoinDCX (config/trades.yaml)
    venv/bin/python main.py --platform binance_trades   # timed-stop trader on Binance USDⓈ-M (config/binance_trades.yaml)
    venv/bin/python main.py --platform delta_trades     # timed-stop trader on Delta India (config/delta_trades.yaml)
"""
import argparse
import logging
import os
import re
import sys

from strata import brokers
from strata.config import ROOT, load_settings, read_env_file
from strata.engine import Engine


TRADERS = ("coindcx_futures", "coindcx_trades", "binance_trades", "delta_trades")
ENGINE = re.compile(r"^(zerodha|angelone|coindcx)(-[a-z0-9]{1,16})?$")   # broker, optionally -<account>


def platform_arg(value):
    if value in TRADERS or ENGINE.match(value):
        return value
    raise argparse.ArgumentTypeError(f"unknown platform {value!r}: use {', '.join(TRADERS)}, or "
                                     "zerodha / angelone / coindcx, optionally with -<account> (e.g. zerodha-2)")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--platform", required=True, type=platform_arg)
    ap.add_argument("--once", action="store_true")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    (ROOT / "logs").mkdir(exist_ok=True)
    (ROOT / "state").mkdir(exist_ok=True)
    handlers = [logging.StreamHandler(sys.stdout),                     # -> journalctl
                logging.FileHandler(ROOT / "logs" / f"strata_{args.platform}.log")]
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, handlers=handlers,
                        format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("urllib3").setLevel(logging.WARNING)

    if args.platform in TRADERS:
        env = {**read_env_file(ROOT / ".env"), **os.environ}
        if args.platform == "coindcx_futures":
            from strata.futures.price_levels import run
            run(ROOT, env)
        else:
            from strata.futures.trader import run
            run(ROOT, env, args.platform.removesuffix("_trades"))
        return

    s = load_settings(args.platform)

    broker, data = brokers.build(args.platform, s, s.state_dir)
    engine = Engine(s, broker, data)
    if args.once:
        print(engine.tick())
    else:
        engine.run_forever(int(s.cfg.get("poll_seconds", 60)))


if __name__ == "__main__":
    main()
