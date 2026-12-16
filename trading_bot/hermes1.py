"""HERMES1 launcher.

One MT5 chart, one symbol, the account that terminal is already logged into.
This file never logs into an account and never reads a password. A duplicate
pointed at another terminal cannot be switched onto the account in
mt5_credentials.json.
"""
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
MAGIC_BASE = 241000
MAGIC_SPAN = 800
CLAIM_MAX_AGE = 25


def safe_symbol(symbol):
    return "".join(ch if ch.isalnum() else "_" for ch in (symbol or "").upper())


def magic_for(symbol):
    key = safe_symbol(symbol)
    if not key:
        return MAGIC_BASE
    return MAGIC_BASE + (sum(ord(ch) for ch in key) % MAGIC_SPAN)


def account_ok(expected, actual):
    """True when the terminal account is the chart's account. Never a reason to log in elsewhere."""
    expected = str(expected or "").strip()
    if not expected:
        return True, "terminal account"
    if str(actual) != expected:
        return False, f"terminal {actual} is not the chart account {expected}"
    return True, "matched"


def narrow_symbols(symbols, chart_symbol):
    """Keep one broker symbol. Unknown charts get a small default, not the whole basket."""
    chart_symbol = (chart_symbol or "").strip()
    if not chart_symbol:
        raise SystemExit("HERMES1 needs the chart symbol.")
    key = safe_symbol(chart_symbol)
    found = None
    for name, cfg in symbols.items():
        if safe_symbol(name) == key:
            found = dict(cfg)
            break
    magic = magic_for(chart_symbol)
    if found is None:
        found = {"lot": 0.01, "magic": magic, "max_spread": 400}
    found["magic"] = magic
    found["enabled"] = True
    return {chart_symbol: found}


def common_files():
    app = os.environ.get("APPDATA", "")
    return os.path.join(app, "MetaQuotes", "Terminal", "Common", "Files")


def claim_path(login, symbol, root=None):
    root = root or common_files()
    return os.path.join(root, f"HERMES1_{login}_{safe_symbol(symbol)}_claim.txt")


def symbol_claimed(login, symbol, max_age=CLAIM_MAX_AGE, root=None):
    path = claim_path(login, symbol, root)
    if not path or not os.path.exists(path):
        return False
    try:
        age = time.time() - os.path.getmtime(path)
    except OSError:
        return False
    return age <= max_age


def should_stop(started_at):
    stop = os.environ.get("HERMES1_STOP_FILE", "")
    if stop and os.path.exists(stop):
        return True
    beat = os.environ.get("HERMES1_HEARTBEAT", "")
    if not beat:
        return False
    if not os.path.exists(beat):
        return (time.time() - started_at) > 45
    try:
        age = time.time() - os.path.getmtime(beat)
    except OSError:
        return False
    return age > 30


def write_status(text):
    path = os.environ.get("HERMES1_STATUS", "")
    if not path:
        return
    try:
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
    except OSError:
        pass


def _pid_alive(pid):
    import ctypes
    handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))
    if not handle:
        return False
    ctypes.windll.kernel32.CloseHandle(handle)
    return True


def instance_running(lock_path):
    if not os.path.exists(lock_path):
        return False
    try:
        pid = int(open(lock_path, encoding="utf-8").read().strip())
    except (OSError, ValueError):
        return False
    return _pid_alive(pid)


def _own_folder(login):
    folder = os.path.join(HERE, "hermes1_logs", str(login))
    os.makedirs(folder, exist_ok=True)
    return folder


def _saved_login():
    """Account number only, for 'is this the same PC account?' Never the password."""
    path = os.path.join(HERE, "mt5_credentials.json")
    if not os.path.exists(path):
        return ""
    try:
        import json
        with open(path, encoding="utf-8") as handle:
            return str((json.load(handle) or {}).get("login") or "")
    except (OSError, ValueError):
        return ""


def isolate_account(login):
    """Another account gets its own journal and brain. This account keeps the shared files."""
    login = str(login or "").strip()
    saved = _saved_login()
    if not login or (saved and login == saved):
        os.environ.pop("HERMES1_JOURNAL", None)
        os.environ.pop("HERMES1_MEMORY", None)
        return "shared"
    folder = _own_folder(login)
    os.environ["HERMES1_JOURNAL"] = os.path.join(folder, "trades_journal.jsonl")
    os.environ["HERMES1_MEMORY"] = os.path.join(folder, "learning_memory.json")
    return folder


def parse_args(argv):
    out = {}
    i = 0
    while i < len(argv):
        key = argv[i]
        if key in ("--symbol", "--account", "--heartbeat", "--stop", "--status", "--terminal") and i + 1 < len(argv):
            out[key[2:]] = argv[i + 1]
            i += 2
            continue
        i += 1
    return out


def main(argv=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)
    symbol = args.get("symbol") or os.environ.get("HERMES1_SYMBOL", "")
    account = args.get("account") or os.environ.get("HERMES1_ACCOUNT", "")
    if not symbol:
        print("HERMES1 needs a symbol.")
        return 2
    os.environ["HERMES1_LOCAL"] = "1"
    os.environ["HERMES1_SYMBOL"] = symbol
    os.environ["HERMES1_ACCOUNT"] = str(account)
    for src, env in (
        ("heartbeat", "HERMES1_HEARTBEAT"),
        ("stop", "HERMES1_STOP_FILE"),
        ("status", "HERMES1_STATUS"),
        ("terminal", "HERMES1_TERMINAL"),
    ):
        if args.get(src):
            os.environ[env] = args[src]
    where = isolate_account(account)
    lock = os.path.join(HERE, f"hermes1_{account}_{safe_symbol(symbol)}.pid")
    deadline = time.time() + 8
    while instance_running(lock) and time.time() < deadline:
        time.sleep(0.4)
    if instance_running(lock):
        print(f"HERMES1 already running for {symbol}.")
        return 0
    with open(lock, "w", encoding="utf-8") as handle:
        handle.write(str(os.getpid()))
    log_path = os.path.join(_own_folder(account or "local"), f"{safe_symbol(symbol)}.log")
    log = open(log_path, "a", encoding="utf-8", errors="replace")
    log.write(f"\n==== HERMES1 {symbol} account {account} files {where} ====\n")
    log.flush()
    sys.stdout = log
    sys.stderr = log
    try:
        import runpy
        runpy.run_path(os.path.join(HERE, "hermes.py"), run_name="__main__")
    finally:
        try:
            os.remove(lock)
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
