"""WizHrmz dashboard app for Windows and Mac.

One window that shows the user's own WizHrmz bot, the WizHrmz indicators and
EA installed in their MetaTrader 5, and their phone link. It does not place
trades. It holds no broker login, no password, and no API key. Each user
points it at their own bot on the Connect tab.
"""
import json
import os
import platform
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

APP_NAME = "WizHrmz"
VERSION = "1.0.0"
IS_WIN = sys.platform.startswith("win")
IS_MAC = sys.platform == "darwin"

if getattr(sys, "frozen", False):
    HERE = getattr(sys, "_MEIPASS", os.path.dirname(sys.executable))
else:
    HERE = os.path.dirname(os.path.abspath(__file__))

PAGE = os.path.join(HERE, "wizhrmz_app.html")
LOGO = os.path.join(HERE, "logo.svg")
ICON_ICO = os.path.join(HERE, "wizhrmz.ico")
HOST = "127.0.0.1"
PORT = 8772
GATE_PORT = 8770
DEFAULT_FEED = "http://127.0.0.1:8765"
DEFAULT_PHONE = "https://www.wizhrmz.com"

INDICATORS = (
    ("WizHrmz_EMA", "EMA 50 and EMA 200. Location lines and the H1 trend."),
    ("WizHrmz_EMA921", "EMA 9 and EMA 21. The cross lines."),
    ("WizHrmz_SMA50100", "SMA 50 and SMA 100. The M15 trend pair."),
    ("WizHrmz_Williams", "Williams %R 14. Levels -80, -50, -20."),
    ("WizHrmz_Keltner", "The channel. SMA of typical price, 2 x true range, period 20."),
    ("WizHrmz_MACD", "MACD 12/26/9 histogram."),
    ("WizHrmz_Fib", "Fibonacci retrace and extension, lookback 20."),
    ("WizHrmz_Liquidity", "Green cloud above highs, red cloud below lows, PDH/PDL."),
    ("WizHrmz_Map", "Buy and sell order blocks from the 3-bar swing map."),
    ("WizHrmz_Strength", "Currency strength, 0-100, 50 neutral."),
    ("WizHrmz_Range", "Bottom 40% buy side, top 40% sell side, last 60 bars."),
)

_cache = {"at": 0.0, "body": None}
_lock = threading.Lock()


# ---------- settings (per user, never shipped inside the app) ----------

def config_dir():
    if IS_WIN:
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
    elif IS_MAC:
        base = os.path.expanduser("~/Library/Application Support")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, APP_NAME)


def config_path():
    return os.path.join(config_dir(), "config.json")


def load_config():
    cfg = {"feed": DEFAULT_FEED, "phone": DEFAULT_PHONE}
    try:
        with open(config_path(), encoding="utf-8") as fh:
            saved = json.load(fh)
        for key in ("feed", "phone"):
            if isinstance(saved.get(key), str):
                cfg[key] = saved[key].strip()
    except (OSError, ValueError):
        pass
    return cfg


def _clean_url(value, allow_blank):
    value = (value or "").strip().rstrip("/")
    if not value:
        return "" if allow_blank else None
    if "://" not in value:
        value = "http://" + value
    parts = urllib.parse.urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def save_config(feed, phone):
    feed_url = _clean_url(feed, allow_blank=False)
    phone_url = _clean_url(phone, allow_blank=True)
    if feed_url is None:
        return {"ok": False, "error": "The bot address must look like http://127.0.0.1:8765"}
    if phone_url is None:
        return {"ok": False, "error": "The phone address must start with https://"}
    os.makedirs(config_dir(), exist_ok=True)
    with open(config_path(), "w", encoding="utf-8") as fh:
        json.dump({"feed": feed_url, "phone": phone_url}, fh, indent=2)
    with _lock:
        _cache["body"] = None
    return {"ok": True}


# ---------- probes ----------

def _port_open(host, port, timeout=0.6):
    sock = socket.socket()
    sock.settimeout(timeout)
    try:
        sock.connect((host, port))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def _get_json(url, timeout=4):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except Exception as exc:
        return {"ok": False, "error": type(exc).__name__}


def _run(cmd, timeout=8):
    kwargs = {"text": True, "timeout": timeout, "stderr": subprocess.DEVNULL}
    if IS_WIN:
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        return subprocess.check_output(cmd, **kwargs)
    except Exception:
        return ""


def _processes(name):
    """Executable paths (Windows) or command lines (Mac) of a running program."""
    if IS_WIN:
        if not name.lower().endswith(".exe"):
            name += ".exe"
        script = (
            "Get-CimInstance Win32_Process -Filter \"name='%s'\" | "
            "Select-Object -ExpandProperty ExecutablePath"
        ) % name
        out = _run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script])
    else:
        out = _run(["pgrep", "-fl", name])
    return [line.strip() for line in out.splitlines() if line.strip()]


def _read_origin(path):
    try:
        raw = open(path, "rb").read()
    except OSError:
        return ""
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        text = raw.decode("utf-16", errors="replace")
    else:
        text = raw.decode("utf-8", errors="replace")
    return " ".join(text.split())


def _data_dirs():
    """(label, MetaTrader data folder, terminal exe or '') for every install found."""
    found = []
    roots = []
    if IS_WIN:
        roots.append(os.path.join(os.environ.get("APPDATA", ""), "MetaQuotes", "Terminal"))
    elif IS_MAC:
        # MetaQuotes' Mac build runs MetaTrader inside its own Wine bottle.
        bottle = os.path.expanduser("~/Library/Application Support/net.metaquotes.wine.metatrader5/drive_c")
        users = os.path.join(bottle, "users")
        if os.path.isdir(users):
            for user in os.listdir(users):
                roots.append(os.path.join(users, user, "AppData", "Roaming", "MetaQuotes", "Terminal"))
        program = os.path.join(bottle, "Program Files", "MetaTrader 5")
        if os.path.isdir(os.path.join(program, "MQL5")):
            found.append(("MetaTrader 5", program, ""))
    for root in roots:
        if not os.path.isdir(root):
            continue
        for name in sorted(os.listdir(root)):
            data = os.path.join(root, name)
            if not os.path.isdir(os.path.join(data, "MQL5", "Indicators")):
                continue
            origin = _read_origin(os.path.join(data, "origin.txt"))
            exe = os.path.join(origin, "terminal64.exe") if (origin and IS_WIN) else ""
            if exe and not os.path.isfile(exe):
                exe = ""
            label = os.path.basename(origin.replace("\\", "/")) if origin else name[:8]
            found.append((label, data, exe))
    return found


def _chart_hits(data_dir):
    hits = []
    root = os.path.join(data_dir, "MQL5", "Profiles", "Charts")
    if not os.path.isdir(root):
        return hits
    for base, _dirs, files in os.walk(root):
        for name in files:
            if not name.lower().endswith(".chr"):
                continue
            try:
                raw = open(os.path.join(base, name), "rb").read()
            except OSError:
                continue
            found = [ind for ind, _n in INDICATORS if ind.encode("ascii") in raw or ind.encode("utf-16le") in raw]
            ea_ascii = b"WizHrmz.ex5" in raw
            ea_wide = "WizHrmz".encode("utf-16le") in raw and "WizHrmz_".encode("utf-16le") not in raw
            if ea_ascii or ea_wide:
                found.append("WizHrmz")
            if found:
                hits.append({"profile": os.path.basename(base), "chart": name, "attached": found})
    return hits


def _ea_notes(dirs):
    notes = []
    folders = set()
    for _label, data, _exe in dirs:
        folders.add(os.path.join(os.path.dirname(data), "Common", "Files"))
    for folder in sorted(folders):
        if not os.path.isdir(folder):
            continue
        for name in sorted(os.listdir(folder)):
            if not name.startswith("HERMES1_") or not name.endswith("_status.txt"):
                continue
            body = name[: -len("_status.txt")]
            try:
                text = open(os.path.join(folder, name), encoding="utf-8", errors="replace").read().strip()
            except OSError:
                text = ""
            stop = os.path.isfile(os.path.join(folder, body + "_stop.flag"))
            # The file name carries the account number, so only the status text is shown.
            notes.append({"text": text[:180], "stop_flag": stop})
    return notes


def _terminals():
    dirs = _data_dirs()
    procs = _processes("terminal64.exe")
    running_paths = {os.path.normcase(p) for p in procs}
    rows = []
    for label, data, exe in dirs:
        if IS_WIN:
            running = bool(exe) and os.path.normcase(exe) in running_paths
        else:
            running = bool(procs)
        ind_dir = os.path.join(data, "MQL5", "Indicators")
        rows.append({
            "label": label,
            "exe": exe if IS_WIN else ("mac" if IS_MAC else ""),
            "running": running,
            "indicators": [
                {"name": ind, "note": note, "compiled": os.path.isfile(os.path.join(ind_dir, ind + ".ex5"))}
                for ind, note in INDICATORS
            ],
            "ea_compiled": os.path.isfile(os.path.join(data, "MQL5", "Experts", "WizHrmz.ex5")),
            "charts": _chart_hits(data),
        })
    return rows, dirs


def _host_answers(url):
    if not url:
        return False, 0
    req = urllib.request.Request(url + "/", headers={"User-Agent": "Mozilla/5.0 WizHrmzApp"})
    try:
        with urllib.request.urlopen(req, timeout=6) as resp:
            return True, resp.status
    except urllib.error.HTTPError as exc:
        return True, exc.code
    except Exception:
        return False, 0


def _feed_is_local(feed):
    host = (urllib.parse.urlsplit(feed).hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1")


def collect_status(force=False):
    now = time.time()
    with _lock:
        if not force and _cache["body"] and now - _cache["at"] < 4:
            return _cache["body"]
    cfg = load_config()
    feed = cfg["feed"] or DEFAULT_FEED
    local = _feed_is_local(feed)
    bot = _get_json(feed + "/api/bot")
    terminals, dirs = _terminals()
    host_up, host_code = _host_answers(cfg["phone"])
    body = {
        "ok": True,
        "name": APP_NAME,
        "version": VERSION,
        "os": platform.system(),
        "config": {"feed": feed, "phone": cfg["phone"], "path": config_path()},
        "bot": {
            "feed_up": "running" in bot,
            "running": bool(bot.get("running")),
            "switched_off": bool(bot.get("switched_off")),
            "hermes_positions": bot.get("hermes_positions"),
            "open_positions": bot.get("open_positions"),
            "dashboard": feed + "/",
            "error": bot.get("error") or "",
        },
        "mt5": {"terminals": terminals, "ea": _ea_notes(dirs), "expected": len(INDICATORS)},
        "phone": {
            "remote": not local,
            "gate_up": local and _port_open(HOST, GATE_PORT),
            "tunnel_up": local and bool(_processes("cloudflared")),
            "host_up": host_up,
            "host_code": host_code,
            "host": cfg["phone"],
        },
    }
    with _lock:
        _cache["at"] = now
        _cache["body"] = body
    return body


def _post_feed(path):
    feed = load_config()["feed"] or DEFAULT_FEED
    req = urllib.request.Request(feed + path, data=b"{}", method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception as exc:
        return {"ok": False, "error": type(exc).__name__}
    return {"ok": bool(data.get("ok", True)), "message": str(data.get("message") or data.get("error") or "")[:240]}


def open_metatrader(wanted):
    if IS_MAC:
        for name in ("MetaTrader 5", "MetaTrader5"):
            if subprocess.call(["open", "-a", name], stderr=subprocess.DEVNULL) == 0:
                return {"ok": True, "message": "Opened MetaTrader 5"}
        return {"ok": False, "error": "MetaTrader 5 is not in Applications"}
    rows, _dirs = _terminals()
    exe = ""
    for row in rows:
        if row["exe"] and (not wanted or os.path.normcase(row["exe"]) == os.path.normcase(wanted)):
            exe = row["exe"]
            break
    if not exe or not os.path.isfile(exe):
        return {"ok": False, "error": "MetaTrader is not installed where the indicators are"}
    subprocess.Popen([exe], cwd=os.path.dirname(exe))
    return {"ok": True, "message": "Opened " + os.path.basename(os.path.dirname(exe))}


# ---------- local page server ----------

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        return

    def _json(self, body, code=200):
        raw = json.dumps(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _file(self, path, content_type):
        try:
            raw = open(path, "rb").read()
        except OSError:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(min(length, 4000)) if length else b"{}"
        try:
            data = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            return self._file(PAGE, "text/html; charset=utf-8")
        if path == "/api/status":
            return self._json(collect_status())
        if path == "/logo.svg":
            return self._file(LOGO, "image/svg+xml")
        if path == "/favicon.ico":
            return self._file(ICON_ICO, "image/x-icon")
        self.send_error(404)

    def do_POST(self):
        if self.client_address[0] not in ("127.0.0.1", "::1"):
            return self._json({"ok": False, "error": "this computer only"}, 403)
        path = self.path.split("?", 1)[0]
        if path in ("/api/bot/start", "/api/bot/stop", "/api/bot/restart"):
            return self._json(_post_feed(path))
        if path == "/api/mt5/open":
            return self._json(open_metatrader(self._body().get("exe") or ""))
        if path == "/api/config":
            data = self._body()
            return self._json(save_config(data.get("feed"), data.get("phone")))
        if path == "/api/open":
            url = _clean_url(self._body().get("url"), allow_blank=False)
            if not url or not url.startswith("https://"):
                return self._json({"ok": False, "error": "https address only"}, 400)
            webbrowser.open(url)
            return self._json({"ok": True})
        self._json({"ok": False, "error": "unknown"}, 404)


def serve():
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()


def start_server():
    if _port_open(HOST, PORT):
        return False
    threading.Thread(target=serve, daemon=True).start()
    for _ in range(50):
        if _port_open(HOST, PORT):
            break
        time.sleep(0.1)
    return True


def main():
    start_server()
    url = "http://%s:%d/" % (HOST, PORT)
    if "--server-only" in sys.argv:
        while True:
            time.sleep(3600)
    try:
        import webview
    except ImportError:
        webview = None
    if webview is None:
        webbrowser.open(url)
        while True:
            time.sleep(3600)
    webview.create_window("WizHrmz", url, width=1440, height=900, min_size=(900, 600), background_color="#000000")
    webview.start()


if __name__ == "__main__":
    main()
