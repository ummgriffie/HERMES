"""Local MT5 login for HERMES.

No password lives in the code. Credentials come from, in order:
  1. mt5_credentials.json next to this file (kept out of git by .gitignore)
  2. MT5_LOGIN / MT5_PASSWORD / MT5_SERVER environment variables
If neither supplies a password, HERMES attaches to the MT5 terminal that is
already open and logged in on this PC.
"""
import json
import os

import MetaTrader5 as mt5

HERE = os.path.dirname(os.path.abspath(__file__))
CRED_FILE = os.path.join(HERE, "mt5_credentials.json")


def load_credentials():
    creds = {}
    if os.path.exists(CRED_FILE):
        try:
            with open(CRED_FILE, encoding="utf-8") as f:
                creds = json.load(f) or {}
        except (OSError, ValueError) as e:
            print(f"Could not read {CRED_FILE}: {e}")
    login = creds.get("login") or os.getenv("MT5_LOGIN")
    password = creds.get("password") or os.getenv("MT5_PASSWORD")
    server = creds.get("server") or os.getenv("MT5_SERVER")
    return {
        "login": int(login) if login else None,
        "password": password or None,
        "server": server or None,
    }


def connect():
    """Initialize MT5. Returns True on success."""
    c = load_credentials()
    if c["login"] and c["password"] and c["server"]:
        ok = mt5.initialize(login=c["login"], password=c["password"], server=c["server"])
        mode = "local credentials"
    else:
        ok = mt5.initialize()
        mode = "open MT5 terminal"
    if ok:
        acc = mt5.account_info()
        if acc and c["login"] and acc.login != c["login"]:
            print(f"Warning: terminal is on account {acc.login}, expected {c['login']}")
    print(f"MT5 login via {mode}: {'OK' if ok else 'FAILED ' + str(mt5.last_error())}")
    return ok
