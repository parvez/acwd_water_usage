#!/usr/bin/env python3
"""Try the ACWD portal login and data fetch outside Home Assistant.

    pip install requests beautifulsoup4
    python3 scripts/acwd_cli.py you@example.com

You are asked for your password and for the verification code ACWD sends.
With ``--watch`` the script then keeps the session alive the same way the
integration does and prints how long the portal's login token has left, so
you can see how long a session lasts before a new code is needed.
"""
from __future__ import annotations

import argparse
import getpass
import importlib.util
import logging
from pathlib import Path
import sys
import time

API_PATH = Path(__file__).resolve().parent.parent / "custom_components" / "acwd_water_usage" / "api.py"


def load_api():
    """Import api.py without importing Home Assistant."""
    spec = importlib.util.spec_from_file_location("acwd_api", API_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules["acwd_api"] = module
    spec.loader.exec_module(module)
    return module


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("username", help="ACWD portal username (usually your email)")
    parser.add_argument("--method", choices=["email", "sms"], help="where to send the code")
    parser.add_argument("--days", type=int, default=2, help="days of hourly usage to fetch")
    parser.add_argument("--watch", action="store_true", help="keep the session alive and report the token time")
    parser.add_argument("--debug", action="store_true", help="log each portal request")
    args = parser.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.debug else logging.WARNING)

    api = load_api()
    client = api.AcwdClient(args.username, getpass.getpass("ACWD password: "))

    try:
        challenge = client.login()
        if challenge is None:
            print("Logged in without a verification code.")
        else:
            method = args.method
            if method not in challenge.methods:
                if len(challenge.methods) == 1:
                    method = challenge.methods[0]
                else:
                    choice = input(
                        f"Send the code by [e]mail ({challenge.masked_email}) or [t]ext ({challenge.masked_phone})? "
                    ).strip().lower()
                    method = "sms" if choice.startswith("t") else "email"
            print(client.send_code(method), "->", challenge.destination(method))
            client.verify_code(input(f"Enter the {challenge.code_length}-digit code: "), method)
            print("Logged in.")

        usage = client.fetch_usage(args.days)
        total = sum(value for _, value in usage.records)
        print(f"Meter {usage.meter_number}: {len(usage.records)} readings, {total:.1f} gallons "
              f"from {usage.dates[0]} to {usage.dates[-1]}")
        for stamp, value in usage.records[-5:]:
            print(f"  {stamp}  {value:.2f} gal")
        print("Bill:", usage.billing.get("TotalBill"), "due", usage.billing.get("BillDue"))

        if args.watch:
            started = time.monotonic()
            print("Keeping the session alive every 10 minutes (Ctrl+C to stop).")
            while True:
                remaining = client.keep_alive()
                if remaining is not None and remaining <= 0:
                    print("Token ran out; posting back the dashboard to renew it...")
                    remaining = client.refresh_token()
                    if remaining is not None and remaining <= 0:
                        print("The portal did not renew the token; a new code will be needed.")
                        return 1
                elapsed = (time.monotonic() - started) / 3600
                left = "unknown" if remaining is None else f"{remaining / 3600:.2f} h"
                print(f"{time.strftime('%H:%M')}  session {elapsed:.2f} h old, token left: {left}", flush=True)
                time.sleep(600 if remaining is None or remaining > 600 else remaining + 5)
    except api.AcwdError as err:
        print(f"Failed: {type(err).__name__}: {err}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
