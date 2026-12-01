"""Daily Kite login: python -m strata.zerodha_login [account]

    venv/bin/python -m strata.zerodha_login        # first account (KITE_API_KEY / KITE_API_SECRET)
    venv/bin/python -m strata.zerodha_login 2      # account "2"   (KITE_API_KEY_2 / KITE_API_SECRET_2)

1. Open the printed URL on your phone/laptop and log in to THAT Zerodha account.
2. You are redirected to the app's redirect URL; copy the `request_token=...` value from it.
3. Paste it here. The token is saved to state/zerodha_token[_<account>].json for today only.

Log in after Zerodha's morning token flush. Zerodha does not allow automating this login, so it
stays a manual step (about 30 seconds a day per account).
"""
import os
import sys
from datetime import datetime

from .accounts import env_name, env_value
from .brokers.zerodha import token_path
from .config import load_settings
from .state import save_json


def main(account=""):
    account = account.strip().lower()
    s = load_settings(f"zerodha-{account}" if account else "zerodha")
    from kiteconnect import KiteConnect
    key, secret = env_value(s.env, "KITE_API_KEY", account), env_value(s.env, "KITE_API_SECRET", account)
    if not (key and secret):
        sys.exit(f"{env_name('KITE_API_KEY', account)} / {env_name('KITE_API_SECRET', account)} missing in .env")
    kite = KiteConnect(api_key=key)
    print(f"Zerodha account: {account or '(first account)'}")
    print("Log in here:\n ", kite.login_url())
    req = input("request_token: ").strip()
    data = kite.generate_session(req, api_secret=secret)
    path = token_path(s.state_dir, account)
    now = datetime.now()
    save_json(path, {"access_token": data["access_token"], "date": now.strftime("%Y-%m-%d"),
                     "at": now.isoformat(timespec="seconds"), "user_id": data.get("user_id", "")})
    os.chmod(path, 0o600)
    print(f"Saved for {data.get('user_id', 'this account')}. Strata picks it up on its next loop.")


if __name__ == "__main__":
    main(*sys.argv[1:2])
