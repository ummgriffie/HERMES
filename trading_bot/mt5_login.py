"""Authorize the local MetaTrader 5 terminal for HERMES.

No password is printed, and none is written into a startup file.
Credentials come from mt5_credentials.json, then MT5_LOGIN / MT5_PASSWORD /
MT5_SERVER. Placeholder values such as YOUR_BROKER_SERVER are ignored.

On load this attaches to a terminal that is already running. It never
sends an empty password (that is the -6 Authorization failed error). Calling
initialize with the terminal path starts terminal64.exe, so attach never
passes that path and never calls initialize while the terminal is closed.
Only authorize(launch=True), used by the dashboard Start button, may open
MetaTrader on screen. While the bot is running, mt5_keep may start the same
terminal with no window if the process was closed, so trading continues.
If the Algo Trading switch is off during that Start, it turns the switch on
and restarts terminal64.exe once. Open broker positions are not closed.
"""
import os
import subprocess
import sys
import time

import MetaTrader5 as mt5

HERE = os.path.dirname(os.path.abspath(__file__))
TERMINAL = r"C:\\Program Files\\MetaTrader 5\\terminal64.exe"
START_INI = os.path.join(HERE, "hermes_mt5.ini")
LOCK_PATH = os.path.join(HERE, ".mt5_auth.lock")
PLACEHOLDERS = {
    "",
    "your_actual_account_number",
    "your_broker_server",
    "your_password",
    "password",
    "changeme",
}

# [Experts] Enabled is the "Allow algorithmic trading" checkbox.
# Account/Profile = 1 means "turn algo trading off when the account or profile
# changes", which clears the switch on every login. Api=0 leaves the external
# Python API allowed (Api=1 is the disable-Python checkbox on this build).
EXPERTS = {
    "AllowDllImport": "1",
    "Enabled": "1",
    "Account": "0",
    "Profile": "0",
    "Chart": "0",
    "Api": "0",
}


def _real(value):
    if value is None:
        return None
    text = str(value).strip()
    if text.lower() in PLACEHOLDERS:
        return None
    return text


def load_credentials():
    # A profile chosen on the dashboard (accounts.json) comes first.
    try:
        import accounts
        chosen = accounts.active_mt5()
    except Exception as exc:
        print(f"Could not read accounts.json: {exc}")
        chosen = None
    if chosen:
        return {"login": chosen["login"], "password": chosen["password"],
                "server": chosen["server"], "terminal": chosen.get("terminal")}
    return builtin_credentials()


def builtin_credentials():
    """mt5_credentials.json, then MT5_LOGIN / MT5_PASSWORD / MT5_SERVER."""
    creds = {}
    path = os.path.join(HERE, "mt5_credentials.json")
    if os.path.exists(path):
        try:
            import json
            with open(path, encoding="utf-8") as handle:
                creds = json.load(handle) or {}
        except (OSError, ValueError) as exc:
            print(f"Could not read mt5_credentials.json: {exc}")
    login = _real(creds.get("login")) or _real(os.getenv("MT5_LOGIN"))
    password = _real(creds.get("password")) or _real(os.getenv("MT5_PASSWORD"))
    server = _real(creds.get("server")) or _real(os.getenv("MT5_SERVER"))
    try:
        login = int(login) if login else None
    except (TypeError, ValueError):
        login = None
    return {"login": login, "password": password, "server": server, "terminal": None}


def terminal_path():
    """terminal64.exe of the chosen account's broker, else the default install."""
    path = load_credentials().get("terminal")
    return path if path and os.path.isfile(path) else TERMINAL


def login_to(creds, timeout=15000):
    """Log the open terminal into creds. Password may be None (terminal's saved one)."""
    kw = {"server": creds["server"], "timeout": timeout}
    if creds.get("password"):
        kw["password"] = creds["password"]
    if not mt5.login(int(creds["login"]), **kw):
        return False
    acc = mt5.account_info()
    return bool(acc and acc.login == int(creds["login"]))


def _read_ini(path):
    raw = open(path, "rb").read()
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        return raw.decode("utf-16"), "utf-16"
    return raw.decode("utf-8", errors="replace"), "utf-8"


def _write_ini(path, text, encoding):
    if encoding == "utf-16":
        open(path, "wb").write(text.encode("utf-16"))
    else:
        with open(path, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)


def _set_section(text, section, values):
    lines = text.splitlines()
    out = []
    current = ""
    seen = set()
    wrote_section = False

    def flush_missing():
        for key, val in values.items():
            if key not in seen:
                out.append(f"{key}={val}")
                seen.add(key)

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            if current == section:
                flush_missing()
            current = stripped[1:-1]
            wrote_section = wrote_section or current == section
            out.append(line)
            continue
        if current == section and "=" in stripped and not stripped.startswith(";"):
            key = stripped.split("=", 1)[0].strip()
            if key in values:
                out.append(f"{key}={values[key]}")
                seen.add(key)
                continue
        out.append(line)
    if current == section:
        flush_missing()
    if not wrote_section:
        if out and out[-1].strip():
            out.append("")
        out.append(f"[{section}]")
        for key, val in values.items():
            out.append(f"{key}={val}")
    return "\r\n".join(out) + "\r\n"


def find_data_dir(login):
    root = os.path.expandvars(r"%APPDATA%\MetaQuotes\Terminal")
    if not os.path.isdir(root) or not login:
        return None
    needle = f"Login={login}"
    for entry in os.listdir(root):
        ini = os.path.join(root, entry, "config", "common.ini")
        if not os.path.isfile(ini):
            continue
        try:
            text, _enc = _read_ini(ini)
        except OSError:
            continue
        if needle in text:
            return os.path.join(root, entry)
    return None


def enable_algo_trading(login):
    """Turn on Allow algorithmic trading in the terminal's saved config."""
    data = find_data_dir(login)
    if not data:
        print("MT5 data folder for this login was not found. Startup config will still request algo trading.")
        return False
    path = os.path.join(data, "config", "common.ini")
    text, encoding = _read_ini(path)
    _write_ini(path, _set_section(text, "Experts", EXPERTS), encoding)
    print("Algo trading enabled in terminal config.")
    return True


def write_start_ini(creds):
    login = creds.get("login") or ""
    server = creds.get("server") or ""
    # Password is omitted on purpose. The terminal uses the saved account password.
    body = "\r\n".join([
        "; HERMES startup. No password is stored here.",
        "[Common]",
        f"Login={login}",
        f"Server={server}",
        "",
        "[Experts]",
        *[f"{key}={val}" for key, val in EXPERTS.items()],
        "",
    ])
    with open(START_INI, "w", encoding="utf-8", newline="") as handle:
        handle.write(body)
    return START_INI


def terminal_running():
    out = subprocess.run(
        ["tasklist", "/FI", "IMAGENAME eq terminal64.exe", "/FO", "CSV", "/NH"],
        capture_output=True, text=True, timeout=20, creationflags=0x08000000,
    ).stdout
    return "terminal64.exe" in out.lower()


def stop_terminal():
    mt5.shutdown()
    if not terminal_running():
        return
    subprocess.run(["taskkill", "/IM", "terminal64.exe", "/T"], capture_output=True, text=True,
                   timeout=20, creationflags=0x08000000)
    deadline = time.time() + 12
    while terminal_running() and time.time() < deadline:
        time.sleep(0.5)
    if terminal_running():
        subprocess.run(
            ["taskkill", "/IM", "terminal64.exe", "/F", "/T"],
            capture_output=True, text=True, timeout=20, creationflags=0x08000000,
        )
        deadline = time.time() + 8
        while terminal_running() and time.time() < deadline:
            time.sleep(0.4)


def launch_terminal():
    term = terminal_path()
    if not os.path.isfile(term):
        print("MISSING", term)
        return False
    subprocess.Popen(
        [term, f"/config:{START_INI}"],
        cwd=os.path.dirname(term),
        close_fds=True,
    )
    return True


def _session(require_trade):
    acc = mt5.account_info()
    term = mt5.terminal_info()
    if not acc or not term or not term.connected:
        return None
    return acc, term


def attach(require_trade=False, timeout=8000):
    """Connect to a terminal that is already open. Never starts terminal64.exe."""
    if not terminal_running():
        return False
    mt5.shutdown()
    # Do not pass TERMINAL. The MetaTrader library starts terminal64.exe when
    # initialize is given that path, and it can also start the default terminal
    # when none is running. The closed-terminal check above is the gate.
    ok = mt5.initialize(timeout=timeout)
    if not ok:
        return False
    got = _session(require_trade)
    if not got:
        return False
    acc, term = got
    creds = load_credentials()
    if creds["login"] and acc.login != creds["login"]:
        return False
    if require_trade and not term.trade_allowed:
        return False
    return True


def attach_local(timeout=8000, terminal=None):
    """HERMES1: the terminal that is already open, whatever account it is on.

    Never calls login(). A mismatch with HERMES1_ACCOUNT is a stop, not a
    reason to switch the terminal onto the credentials file.
    """
    wanted = os.environ.get("HERMES1_TERMINAL") or terminal or ""
    if wanted and not os.path.isfile(wanted):
        wanted = ""
    mt5.shutdown()
    ok = mt5.initialize(wanted, timeout=timeout) if wanted else mt5.initialize(timeout=timeout)
    if not ok:
        print("HERMES1 could not attach to the open terminal:", mt5.last_error())
        return False
    acc = mt5.account_info()
    term = mt5.terminal_info()
    if not acc or not term or not term.connected:
        print("HERMES1 attached but the terminal has no account session.")
        return False
    expected = os.environ.get("HERMES1_ACCOUNT", "").strip()
    if expected and str(acc.login) != expected:
        print(
            f"HERMES1 stopped: this terminal is {acc.login}, the chart asked for {expected}. "
            "Not switching accounts."
        )
        return False
    if not term.trade_allowed:
        print("HERMES1: Algo Trading is off in this terminal.")
        return False
    print(f"HERMES1 attached to login {acc.login} on {acc.server}. No account switch.")
    return True


def _status_line(mode, ok):
    err = "" if ok else " " + str(mt5.last_error())
    acc = mt5.account_info() if ok else None
    term = mt5.terminal_info() if ok else None
    extra = ""
    if acc and term:
        extra = f" login {acc.login} trade_allowed {bool(term.trade_allowed)}"
    print(f"MT5 authorized via {mode}: {'OK' if ok else 'FAILED'}{err}{extra}")


def _hold_lock():
    import msvcrt
    handle = open(LOCK_PATH, "a+")
    deadline = time.time() + 90
    while True:
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            return handle
        except OSError:
            if time.time() >= deadline:
                return handle
            time.sleep(0.4)


def _release_lock(handle):
    import msvcrt
    try:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    except OSError:
        pass
    try:
        handle.close()
    except OSError:
        pass


def _wait_until_ready(seconds=50):
    creds = load_credentials()
    deadline = time.time() + seconds
    last = None
    while time.time() < deadline:
        mt5.shutdown()
        term = terminal_path()
        path = term if os.path.isfile(term) else None
        ok = mt5.initialize(path, timeout=8000) if path else mt5.initialize(timeout=8000)
        last = mt5.last_error()
        if ok:
            acc = mt5.account_info()
            term = mt5.terminal_info()
            if acc and creds["login"] and acc.login != creds["login"] and creds["server"]:
                # Terminal came up on another account: log it into the chosen one.
                login_to(creds)
                acc = mt5.account_info()
                term = mt5.terminal_info()
            right_login = acc and (not creds["login"] or acc.login == creds["login"])
            if right_login and term and term.connected and term.trade_allowed:
                return True
        time.sleep(2)
    print("MT5 not ready after restart:", last)
    return False


def authorize(launch=False):
    """Attach to MT5. Opens the terminal only when launch=True (dashboard Start)."""
    creds = load_credentials()
    lock = _hold_lock()
    try:
        if attach(require_trade=True):
            _status_line("open terminal", True)
            return True
        if not launch:
            print("MT5 is closed. It stays closed until the dashboard Start button.")
            return False

        # Start was pressed. Enable algo trading, then open the terminal once.
        positions = []
        if attach(require_trade=False):
            positions = [
                (p.ticket, p.symbol, round(p.profit, 2))
                for p in (mt5.positions_get() or [])
            ]
        if positions:
            print("Open positions left on the broker:", positions)

        write_start_ini(creds)
        print("Restarting MT5 so algorithmic trading is on. Positions stay at the broker.")
        stop_terminal()
        enable_algo_trading(creds.get("login"))
        if not launch_terminal():
            _status_line("terminal launch", False)
            return False
        ok = _wait_until_ready()
        _status_line("terminal restart", ok)
        if ok:
            still = [(p.ticket, p.symbol, round(p.profit, 2)) for p in (mt5.positions_get() or [])]
            print("Open positions after restart:", still)
        return ok
    finally:
        _release_lock(lock)


def connect():
    """Back-compat name. Authorizes on load. Does not send a blank password."""
    return authorize()


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    sys.exit(0 if authorize() else 1)
