"""Broker account profiles for HERMES (MT5 and Coinbase).

The dashboard lets the user save several accounts and pick which one HERMES
uses. Profiles live in accounts.json next to the bot. Passwords and private
keys are encrypted with Windows DPAPI for the current Windows user, so the file
is useless on another PC or to another user, and no secret is ever returned by
public_view(). The file is also locked to this Windows user with icacls.

No active profile means "built-in": mt5_login and coinbase_client fall back to
mt5_credentials.json / coinbase_keys.json / environment, exactly as before.
"""
import base64
import ctypes
import json
import os
import re
import secrets
import subprocess
import threading
from ctypes import wintypes

HERE = os.path.dirname(os.path.abspath(__file__))
PATH = os.path.join(HERE, "accounts.json")
LEGACY_MT5 = os.path.join(HERE, "mt5_credentials.json")
KINDS = ("mt5", "coinbase")
_LOCK = threading.Lock()
_NAME_RE = re.compile(r"^organizations/[0-9a-fA-F-]{36}/apiKeys/[0-9a-fA-F-]{36}$")
_SERVER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._\-]{1,63}$")


# ---------- DPAPI (current Windows user) ----------
class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _blob(data):
    buf = ctypes.create_string_buffer(data, len(data))
    return _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf


def _dpapi(data, protect):
    blob_in, _keep = _blob(data)
    out = _Blob()
    crypt = ctypes.windll.crypt32
    fn = crypt.CryptProtectData if protect else crypt.CryptUnprotectData
    desc = "HERMES" if protect else None
    if not fn(ctypes.byref(blob_in), desc, None, None, None, 0x1, ctypes.byref(out)):
        raise OSError("Windows could not " + ("protect" if protect else "unlock") + " the secret")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.cast(out.pbData, ctypes.c_void_p))


def seal(text):
    return base64.b64encode(_dpapi(text.encode("utf-8"), True)).decode("ascii")


def unseal(token):
    """Secret text, or None when it was sealed on another PC / Windows user."""
    if not token:
        return None
    try:
        return _dpapi(base64.b64decode(token), False).decode("utf-8")
    except (OSError, ValueError):
        return None


# ---------- file ----------
def _empty():
    return {k: {"active": None, "profiles": []} for k in KINDS}


def load():
    try:
        with open(PATH, "r", encoding="utf-8") as f:
            data = json.load(f) or {}
    except (OSError, ValueError):
        data = {}
    out = _empty()
    for k in KINDS:
        part = data.get(k) or {}
        out[k]["profiles"] = [p for p in part.get("profiles") or [] if isinstance(p, dict) and p.get("id")]
        ids = {p["id"] for p in out[k]["profiles"]}
        out[k]["active"] = part.get("active") if part.get("active") in ids else None
    return out


def _save(data):
    tmp = PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, PATH)
    user = os.environ.get("USERNAME", "")
    if user and os.name == "nt":
        subprocess.run(["icacls", PATH, "/inheritance:r", "/grant:r", f"{user}:F"],
                       capture_output=True, creationflags=0x08000000)


def _find(data, kind, pid):
    for p in data[kind]["profiles"]:
        if p["id"] == pid:
            return p
    return None


def _clean(text, limit):
    text = str(text or "").strip()
    return text[:limit]


# ---------- add / remove / choose ----------
def add_mt5(label, login, server, password=None, broker=None, terminal=None):
    try:
        login = int(str(login).strip())
    except (TypeError, ValueError):
        raise ValueError("MT5 login must be the account number")
    if login <= 0:
        raise ValueError("MT5 login must be the account number")
    server = _clean(server, 64)
    if not _SERVER_RE.match(server):
        raise ValueError("MT5 server is the name shown at login, e.g. MetaQuotes-Demo")
    terminal = _clean(terminal, 260) or None
    if terminal and (os.path.basename(terminal).lower() != "terminal64.exe" or not os.path.isfile(terminal)):
        raise ValueError("Terminal path must be an existing terminal64.exe")
    prof = {"id": "mt5_" + secrets.token_hex(4), "label": _clean(label, 40) or f"MT5 {login}",
            "broker": _clean(broker, 40), "login": login, "server": server,
            "terminal": terminal, "password": seal(password) if password else None}
    with _LOCK:
        data = load()
        if any(p["login"] == login and p["server"] == server for p in data["mt5"]["profiles"]):
            raise ValueError("That MT5 login and server is already saved")
        data["mt5"]["profiles"].append(prof)
        _save(data)
    return prof["id"]


def add_coinbase(label, key_name, private_key):
    key_name = _clean(key_name, 120)
    if not _NAME_RE.match(key_name):
        raise ValueError("Key name looks like organizations/<id>/apiKeys/<id>")
    private_key = str(private_key or "").strip()
    if "PRIVATE KEY" not in private_key.upper() or len(private_key) > 4000:
        raise ValueError("Paste the whole private key block, BEGIN to END")
    prof = {"id": "cb_" + secrets.token_hex(4), "label": _clean(label, 40) or "Coinbase " + key_name[-4:],
            "key_name": key_name, "private_key": seal(private_key)}
    with _LOCK:
        data = load()
        if any(p["key_name"] == key_name for p in data["coinbase"]["profiles"]):
            raise ValueError("That Coinbase key is already saved")
        data["coinbase"]["profiles"].append(prof)
        _save(data)
    return prof["id"]


def remove(kind, pid):
    if kind not in KINDS:
        raise ValueError("unknown account type")
    with _LOCK:
        data = load()
        if data[kind]["active"] == pid:
            raise ValueError("Switch to another account before removing the one in use")
        if not _find(data, kind, pid):
            raise ValueError("No such saved account")
        data[kind]["profiles"] = [p for p in data[kind]["profiles"] if p["id"] != pid]
        _save(data)


def set_active(kind, pid):
    """pid None = built-in credentials."""
    if kind not in KINDS:
        raise ValueError("unknown account type")
    with _LOCK:
        data = load()
        if pid is not None and not _find(data, kind, pid):
            raise ValueError("No such saved account")
        data[kind]["active"] = pid
        _save(data)


def get(kind, pid):
    return _find(load(), kind, pid) if kind in KINDS else None


# ---------- what the engines read ----------
def mt5_creds(prof):
    """login/password/server/terminal for one MT5 profile (password decrypted)."""
    return {"login": prof["login"], "password": unseal(prof.get("password")),
            "server": prof["server"], "terminal": prof.get("terminal")}


def active_mt5():
    data = load()
    prof = _find(data, "mt5", data["mt5"]["active"]) if data["mt5"]["active"] else None
    return mt5_creds(prof) if prof else None


def coinbase_creds(prof):
    return prof["key_name"], unseal(prof.get("private_key"))


def active_coinbase():
    """(key_name, private_key_text) of the chosen Coinbase key, or None for built-in."""
    data = load()
    prof = _find(data, "coinbase", data["coinbase"]["active"]) if data["coinbase"]["active"] else None
    return coinbase_creds(prof) if prof else None


def home_login():
    """The MT5 login HERMES's journal and GBrain belong to (mt5_credentials.json)."""
    try:
        with open(LEGACY_MT5, "r", encoding="utf-8") as f:
            return int((json.load(f) or {}).get("login") or 0) or None
    except (OSError, ValueError, TypeError):
        return None


def public_view():
    """Safe for the dashboard: never a password or private key."""
    data = load()
    out = {}
    for k in KINDS:
        rows = []
        for p in data[k]["profiles"]:
            if k == "mt5":
                row = {"id": p["id"], "label": p["label"], "broker": p.get("broker") or "",
                       "login": p["login"], "server": p["server"],
                       "terminal": p.get("terminal") or "",
                       "has_password": bool(p.get("password")),
                       "unlocked": (not p.get("password")) or unseal(p["password"]) is not None}
            else:
                row = {"id": p["id"], "label": p["label"],
                       "key": "..." + p["key_name"][-6:],
                       "unlocked": unseal(p.get("private_key")) is not None}
            row["active"] = data[k]["active"] == p["id"]
            rows.append(row)
        out[k] = {"active": data[k]["active"], "profiles": rows}
    out["home_login"] = home_login()
    return out
