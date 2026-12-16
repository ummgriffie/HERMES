"""Keep HERMES trading when the MT5 window is closed.

The Python API cannot place or manage trades without terminal64.exe.
Closing the window quits that process. While the bot is running, a missing
terminal is started again with no window, so the screen stays clear and
trading continues. Dashboard Stop leaves a closed terminal closed.

MT5 mobile sees the same broker account. It does not run this bot. The phone
app is the dashboard, reached through the existing phone link.
"""
import json
import os
import subprocess
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.path.join(HERE, "mt5_keep.json")
STOP_FLAG = os.path.join(HERE, "bot_disabled.flag")
SW_HIDE = 0
SW_RESTORE = 9
CREATE_NO_WINDOW = 0x08000000
LAUNCH_GAP_S = 25
HIDE_HOLD_S = 40

_LAST_LAUNCH = 0.0
_HOLD_HIDDEN_UNTIL = 0.0
_CACHE = {"t": 0.0, "pids": [], "visible": 0}


def launch_due(now, last, gap=LAUNCH_GAP_S):
    return (now - last) >= gap


def bot_should_keep(bot_running, stop_flag=None):
    """True only while HERMES is on and the dashboard has not pressed Stop."""
    if not bot_running:
        return False
    flag = STOP_FLAG if stop_flag is None else stop_flag
    return not os.path.exists(flag)


def note(action, path=None, **extra):
    state = {"action": action, "at": time.strftime("%Y-%m-%dT%H:%M:%S"), **extra}
    target = path or STATE_PATH
    try:
        tmp = target + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(state, handle)
        os.replace(tmp, target)
    except OSError:
        pass
    return state


def terminal_pids():
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0
    out = subprocess.run(
        ["tasklist", "/FI", "IMAGENAME eq terminal64.exe", "/FO", "CSV", "/NH"],
        capture_output=True, text=True, timeout=20,
        creationflags=CREATE_NO_WINDOW, startupinfo=si,
    ).stdout
    pids = []
    for line in out.splitlines():
        parts = line.strip().strip('"').split('","')
        if len(parts) > 1 and "terminal64.exe" in parts[0].lower() and parts[1].isdigit():
            pids.append(int(parts[1]))
    return pids


def terminal_running():
    return bool(terminal_pids())


def windows_for(pids, visible_only=False):
    """Top-level MetaTrader windows owned by these pids. Titles only, so a bad pid cannot hide another app."""
    if not pids:
        return []
    try:
        import ctypes
        from ctypes import wintypes
    except Exception:
        return []
    user32 = ctypes.windll.user32
    wanted = set(int(p) for p in pids)
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def visit(hwnd, _lparam):
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value not in wanted:
            return True
        if visible_only and not user32.IsWindowVisible(hwnd):
            return True
        buf = ctypes.create_unicode_buffer(512)
        user32.GetWindowTextW(hwnd, buf, 512)
        klass = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, klass, 256)
        title = buf.value or ""
        name = klass.value or ""
        # This broker's title is the account name, not the word MetaTrader.
        # The frame class is MetaQuotes::MetaTrader::5.00.
        if "MetaTrader" in title or "MetaTrader" in name:
            found.append(hwnd)
        return True

    try:
        user32.EnumWindows(visit, 0)
    except Exception:
        return []
    return found


def _show(hwnds, command):
    if not hwnds:
        return 0
    import ctypes
    user32 = ctypes.windll.user32
    for hwnd in hwnds:
        user32.ShowWindow(hwnd, command)
    return len(hwnds)


def hide_windows(pids=None):
    owned = terminal_pids() if pids is None else pids
    return _show(windows_for(owned, visible_only=True), SW_HIDE)


def show_windows():
    """Bring the MT5 window back. If the process is gone, open it on screen."""
    global _HOLD_HIDDEN_UNTIL
    _HOLD_HIDDEN_UNTIL = 0.0
    pids = terminal_pids()
    if not pids:
        from mt5_login import enable_algo_trading, launch_terminal, load_credentials, write_start_ini
        creds = load_credentials()
        write_start_ini(creds)
        enable_algo_trading(creds.get("login"))
        ok = bool(launch_terminal())
        note("shown", terminal=ok)
        return 1 if ok else 0
    n = _show(windows_for(pids, visible_only=False), SW_RESTORE)
    note("shown", windows=n)
    return n


def settle_hidden():
    if time.time() >= _HOLD_HIDDEN_UNTIL:
        return 0
    return hide_windows()


def _stay_awake(on):
    """Stop idle sleep while HERMES is trading. Closing the laptop lid still sleeps."""
    try:
        import ctypes
        flags = 0x80000000 | (0x00000001 if on else 0)
        ctypes.windll.kernel32.SetThreadExecutionState(flags)
    except Exception:
        pass


def _start_hidden_process():
    from mt5_login import START_INI, enable_algo_trading, load_credentials, terminal_path, write_start_ini
    creds = load_credentials()
    write_start_ini(creds)
    enable_algo_trading(creds.get("login"))
    term = terminal_path()
    if not os.path.isfile(term):
        print("MISSING", term)
        return False
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = SW_HIDE
    subprocess.Popen(
        [term, f"/config:{START_INI}"],
        cwd=os.path.dirname(term),
        startupinfo=si,
        creationflags=CREATE_NO_WINDOW,
        close_fds=True,
    )
    return True


def _burst_hide():
    def run():
        end = time.time() + 20
        while time.time() < end and time.time() < _HOLD_HIDDEN_UNTIL:
            try:
                hide_windows()
            except Exception:
                pass
            time.sleep(0.4)
    threading.Thread(target=run, daemon=True, name="mt5-hide").start()


def launch_hidden(now=None, state_path=None, running=None, start=None):
    """Start terminal64.exe with no window. Does not send a password or an order."""
    global _LAST_LAUNCH, _HOLD_HIDDEN_UNTIL
    clock = time.time() if now is None else now
    is_up = terminal_running if running is None else running
    if is_up():
        return True
    if not launch_due(clock, _LAST_LAUNCH):
        return False
    _LAST_LAUNCH = clock
    starter = _start_hidden_process if start is None else start
    ok = bool(starter())
    if start is None and ok:
        _HOLD_HIDDEN_UNTIL = time.time() + HIDE_HOLD_S
        _burst_hide()
    note("relaunched" if ok else "relaunch_failed", path=state_path, terminal=ok)
    return ok


def refresh(force=False):
    now = time.time()
    if not force and now - _CACHE["t"] < 4:
        return _CACHE
    pids = terminal_pids()
    visible = len(windows_for(pids, visible_only=True)) if pids else 0
    _CACHE.update(t=now, pids=pids, visible=visible)
    return _CACHE


def snapshot(bot_running, stop_flag=None):
    got = refresh()
    pids = got["pids"]
    visible = got["visible"]
    if not pids:
        window = "closed"
    elif visible:
        window = "open"
    else:
        window = "hidden"
    return {
        "keeping": bot_should_keep(bot_running, stop_flag=stop_flag),
        "terminal": bool(pids),
        "window": window,
        "visible_windows": visible,
    }


def tick(bot_running, running=None, launch=None, now=None, state_path=None,
         stop_flag=None, awake=None):
    """One keep-alive pass. Never raises. Never launches while the bot is stopped."""
    is_up = (terminal_running if running is None else running)()
    start = launch_hidden if launch is None else launch
    stay = _stay_awake if awake is None else awake
    keep = bot_should_keep(bot_running, stop_flag=stop_flag)
    stay(keep)
    if not keep:
        return {"keeping": False, "terminal": bool(is_up), "action": "idle"}
    if not is_up:
        ok = start(now=now, state_path=state_path)
        return {
            "keeping": True,
            "terminal": bool(ok),
            "window": "closed",
            "action": "relaunched" if ok else "relaunch_failed",
        }
    hidden = settle_hidden()
    return {"keeping": True, "terminal": True, "action": "hiding" if hidden else "holding"}


def reattach():
    """Reconnect the bot after the terminal comes back. Never starts the terminal."""
    from mt5_login import attach
    if not terminal_running():
        return False
    try:
        return bool(attach(require_trade=False))
    except Exception:
        return False
