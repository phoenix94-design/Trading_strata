"""Read-only check of the Delta API keys: venv/bin/python -m strata.futures.delta_check [SYMBOL]

Proves the signature, the IP whitelist and the key's permissions WITHOUT placing or cancelling
anything. It reads: the product and its mark price (public), then this key's position, open-order
count and leverage for that product (signed). Safe to run any time.
"""
import sys

from ..config import ROOT, read_env_file
from .delta import DeltaClient, DeltaError


def main(symbol="QQQBUSD"):
    env = read_env_file(ROOT / ".env")
    c = DeltaClient(env.get("DELTA_API_KEY", ""), env.get("DELTA_API_SECRET", ""))
    p = c.product(symbol)
    t = c.ticker(symbol)
    print(f"public  {symbol}: product id {p['id']}, contract {p['contract_value']}, tick {p['tick_size']}, "
          f"initial margin {p.get('initial_margin')}%, status {t.get('product_trading_status')}, "
          f"mark {t.get('mark_price')}")
    try:
        pos = c.position(p["id"])
        orders = c.open_orders(p["id"])
        lev = c.request("GET", f"/v2/products/{int(p['id'])}/orders/leverage", auth=True)
    except DeltaError as e:
        print(f"signed  FAILED: {e}")
        print("        invalid_api_key / Signature Mismatch -> check the key and secret in .env;")
        print("        ip_not_whitelisted_for_api_key -> whitelist this server's IPv4 on the key;")
        print("        SignatureExpired -> the server clock is off (timedatectl).")
        return 1
    print(f"signed  OK: position size {pos.get('size')} contracts @ {pos.get('entry_price')}, "
          f"open orders {len(orders)}, leverage {lev.get('leverage') if isinstance(lev, dict) else lev}")
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:2]))
