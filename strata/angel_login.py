"""Angel One login: python -m strata.angel_login [account]

    venv/bin/python -m strata.angel_login        # first account (ANGEL_* keys)
    venv/bin/python -m strata.angel_login 2      # account "2"   (ANGEL_*_2 keys)

* With ANGEL_PIN and ANGEL_TOTP_SECRET in .env, Strata logs in by itself every trading day; running
  this command just tests that login.
* Without them it asks for the MPIN (unless ANGEL_PIN is set) and the 6-digit code from your
  authenticator app, and saves today's session (state/angelone_token[_<account>].json, chmod 600).
Sessions end at midnight, so a manual login is needed once per trading day.
"""
import getpass
import sys

from .brokers.angelone import AngelOne
from .config import load_settings
from .totp import totp


def main(account=""):
    account = account.strip().lower()
    s = load_settings(f"angelone-{account}" if account else "angelone")
    a = AngelOne(s, s.state_dir)
    if not (a.api_key and a.client_code):
        sys.exit("ANGEL_API_KEY and ANGEL_CLIENT_CODE (with the account suffix, if any) are missing in .env")
    print(f"Angel One account: {account or '(first account)'}, client {a.client_code}")
    if a.auto_login:
        a.login(totp(a.totp_secret))
        print("Automatic login works (PIN + TOTP secret in .env). Strata will log in by itself each trading day.")
    else:
        pin = a.pin or getpass.getpass("MPIN (not stored): ")
        code = input("6-digit code from your authenticator app: ").strip()
        a.login(code, pin=pin)
        print("Saved for today. Strata picks it up on its next loop.")
    print(f"Available cash: {a.cash():,.2f}")


if __name__ == "__main__":
    main(*sys.argv[1:2])
