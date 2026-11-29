"""Read-only check of the Binance API keys: venv/bin/python -m strata.futures.binance_check [SYMBOL]

Proves the signature, the IP restriction and the Futures permission WITHOUT placing or cancelling
anything. It reads: the symbol's rules and mark price (public), then this account's position mode,
position, open orders (normal and stop), leverage bracket, fees and USDT balance (signed).
"""
import sys

from ..config import ROOT, read_env_file
from .binance import BinanceClient, BinanceError


def main(symbol="QQQUSDT"):
    env = read_env_file(ROOT / ".env")
    c = BinanceClient(env.get("BINANCE_API_KEY", ""), env.get("BINANCE_API_SECRET", ""))
    info = c.symbol_info(symbol)
    mark = c.mark(symbol)
    print(f"public  {symbol}: {info.get('contractType')} {info.get('status')}, mark {mark.get('markPrice')}, "
          f"margin {info.get('marginAsset')}")
    try:
        hedge = c.hedge_mode()
        pos = c.position(symbol) or {}
        normal, algo = c.open_orders(symbol), c.open_algo_orders(symbol)
        bracket = c.first_bracket(symbol)
        fees = c.commission(symbol)
        bal = next((b for b in c.request("GET", "/fapi/v3/balance", signed=True) if b.get("asset") == "USDT"), {})
    except BinanceError as e:
        print(f"signed  FAILED: {e}")
        print("        -2015 / -2014 -> wrong key, key not enabled for Futures, or this IP isn't on the key;")
        print("        -1021 -> clock off (timedatectl); -1022 -> wrong secret.")
        return 1
    print(f"signed  OK: position mode {'HEDGE (Strata will refuse to trade)' if hedge else 'one-way'}, "
          f"position {pos.get('positionAmt', 0)} @ {pos.get('entryPrice', '-')}, open orders {len(normal)} + "
          f"{len(algo)} stop orders, max leverage {bracket.get('initialLeverage')}x (MMR "
          f"{bracket.get('maintMarginRatio')}), fees maker {fees.get('makerCommissionRate')} / taker "
          f"{fees.get('takerCommissionRate')}, USDT available {bal.get('availableBalance', '-')}")
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:2]))
