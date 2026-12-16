"""Coinbase Advanced Trade client for HERMES (read-only for now).

Auth: CDP key. The key NAME (organizations/<id>/apiKeys/<id>) and the EC
private key are read from environment variables by scanning their values, so
it works however the Commander labeled them. No key value is ever printed,
logged or written to disk.
"""
import base64
import json
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.request

import dex_launches

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

HOST = "api.coinbase.com"
_NAME_RE = re.compile(r"organizations/[0-9a-fA-F-]{36}/apiKeys/[0-9a-fA-F-]{36}")
_CACHE = {"at": 0.0, "body": None}
CACHE_SECONDS = 10
# Coinbase caps public calls at 10/s per IP and private calls at 30/s per key.
# A call over the cap comes back 429 and the coin is lost for that pass, so every
# read is paced under the cap. Public stays at 7/s because the dashboard shares the IP.
PUBLIC_RPS = 7.0
PRIVATE_RPS = 20.0
_PACE = {True: {"next": 0.0, "gap": 1.0 / PRIVATE_RPS},
         False: {"next": 0.0, "gap": 1.0 / PUBLIC_RPS}}
_PACE_LOCK = threading.Lock()


def _pace(signed):
    """Wait for this call's slot. Thread-safe, so the parallel scan stays under the cap."""
    with _PACE_LOCK:
        p = _PACE[bool(signed)]
        now = time.monotonic()
        at = max(now, p["next"])
        p["next"] = at + p["gap"]
    if at > now:
        time.sleep(at - now)


KEY_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "coinbase_keys.json")


def _file_values():
    """Values saved by save_coinbase_keys.py (key name + private key), if any.
    The file stays on this computer, next to the bot. Never printed or logged."""
    try:
        with open(KEY_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return [("file:" + k, str(v)) for k, v in data.items()]
    except (OSError, ValueError):
        return []


def _parse_key(val):
    """EC private key object from pasted text (any line breaks), or None."""
    body = val.replace("\\n", "")
    body = re.sub(r"-+\s*(BEGIN|END)\s*EC\s*PRIVATE\s*KEY\s*-+", "", body)
    body = "".join(body.split())
    pem = ("-----BEGIN EC PRIVATE KEY-----\n"
           + "\n".join(body[i:i + 64] for i in range(0, len(body), 64))
           + "\n-----END EC PRIVATE KEY-----\n")
    try:
        return serialization.load_pem_private_key(pem.encode(), None)
    except Exception:
        return None


def _chosen_credentials():
    """The key picked on the dashboard (accounts.json), or None for built-in."""
    try:
        import accounts
        chosen = accounts.active_coinbase()
    except Exception:
        return None
    if not chosen:
        return None
    name, text = chosen
    return name, (_parse_key(text) if text else None)


def _load_credentials():
    """Return (key_name, private_key) or (None, None) parts that are missing.
    A key chosen on the dashboard wins over the environment and coinbase_keys.json."""
    chosen = _chosen_credentials()
    if chosen:
        return chosen
    name, key = None, None
    for var, val in list(os.environ.items()) + _file_values():
        if not val:
            continue
        if name is None:
            m = _NAME_RE.search(val)
            if m:
                name = m.group(0)
        if key is None and "PRIVATEKEY" in val.upper().replace(" ", ""):
            key = _parse_key(val)
    return name, key


def verify_key(key_name, private_key_text):
    """Signed read of the account list with THIS key. Returns the number of wallets.
    Raises RuntimeError on a bad key. Never prints the key."""
    key = _parse_key(private_key_text or "")
    if not key_name or key is None:
        raise RuntimeError("private key could not be read")
    path = "/api/v3/brokerage/accounts?limit=250"
    headers = {"Authorization": "Bearer " + _token(key_name, key, "GET", path.split("?")[0])}
    _pace(True)
    req = urllib.request.Request(f"https://{HOST}{path}", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return len(json.loads(resp.read()).get("accounts") or [])
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Coinbase refused the key (HTTP {e.code})")


def _b64(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _token(name, key, method, path):
    now = int(time.time())
    hdr = {"alg": "ES256", "kid": name, "nonce": secrets.token_hex(16), "typ": "JWT"}
    pl = {"sub": name, "iss": "cdp", "nbf": now, "exp": now + 120,
          "uri": f"{method} {HOST}{path}"}
    si = _b64(json.dumps(hdr).encode()) + "." + _b64(json.dumps(pl).encode())
    r, s = decode_dss_signature(key.sign(si.encode(), ec.ECDSA(hashes.SHA256())))
    return si + "." + _b64(r.to_bytes(32, "big") + s.to_bytes(32, "big"))


def _get(path, signed=True):
    for attempt in range(3):
        headers = {}
        if signed:
            name, key = _load_credentials()
            if not name or not key:
                raise RuntimeError("Coinbase key name or private key not found in the environment")
            headers["Authorization"] = "Bearer " + _token(name, key, "GET", path.split("?")[0])
        _pace(signed)
        req = urllib.request.Request(f"https://{HOST}{path}", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:
            if e.code != 429 or attempt == 2:
                raise
            time.sleep(0.6 * (attempt + 1))     # throttled: back off, do not drop the coin


def _usd_price(currency):
    if currency in ("USD", "USDC", "USDT"):
        return 1.0
    try:
        d = _get(f"/api/v3/brokerage/market/products/{currency}-USD", signed=False)
        return float(d.get("price") or 0)
    except Exception:
        return None


FALLBACK_COINS = ["BTC", "ETH", "SOL", "BNB", "BCH"]
COINS = list(FALLBACK_COINS)          # refreshed in place by universe()
MIN_VOLUME_USD = 100_000              # 24h USD volume floor: skips dead, untradeable books
STABLES = {"USDT", "USDC", "USD", "DAI", "PYUSD", "EURC", "GUSD", "PAX", "USDS", "USDG",
           "FDUSD", "TUSD", "USDP", "BUSD", "LUSD", "FRAX", "RLUSD", "EUR", "GBP"}
PLAN = {"balance_fraction": 0.50, "max_open": 1, "close_only_in_profit": True,
        "coins": COINS, "orders_enabled": False}
_PCACHE = {"at": 0.0, "body": None}
_UNI = {"at": 0.0, "rows": [], "by_coin": {}}
UNIVERSE_SECONDS = 300


def _product_ok(p):
    """A Coinbase spot product HERMES may paper-trade: online, fully open, USD or USDC."""
    if p.get("product_type") != "SPOT" or p.get("quote_currency_id") not in ("USD", "USDC"):
        return False
    if p.get("base_currency_id") in STABLES:
        return False
    if p.get("status") != "online":
        return False
    for flag in ("is_disabled", "trading_disabled", "view_only", "cancel_only",
                 "limit_only", "post_only", "auction_mode"):
        if p.get(flag):
            return False
    return True


def _num(v):
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def universe(force=False):
    """Every tradable Coinbase coin, one row each (USD pair preferred, else USDC).
    One public call, cached 5 min. Falls back to the last good list, then the five
    original coins, if Coinbase does not answer. Never raises."""
    if not force and _UNI["rows"] and time.time() - _UNI["at"] < UNIVERSE_SECONDS:
        return _UNI["rows"]
    try:
        d = _get("/api/v3/brokerage/market/products?product_type=SPOT&limit=2000", signed=False)
        best = {}
        for p in d.get("products", []):
            if not _product_ok(p):
                continue
            px = _num(p.get("price"))
            vol = _num(p.get("approximate_quote_24h_volume"))
            if not px or vol is None:
                continue
            launch = dex_launches.listing_ok(p)
            if vol < MIN_VOLUME_USD and not launch:
                continue
            row = {"coin": p["base_currency_id"], "product_id": p["product_id"], "price": px,
                   "change_24h": _num(p.get("price_percentage_change_24h")),
                   "volume_24h": _num(p.get("volume_24h")), "volume_usd": vol,
                   "quote": p["quote_currency_id"], "listed": True,
                   "new_at": p.get("new_at"), "launch": bool(launch)}
            old = best.get(row["coin"])
            if old is None or (old["quote"] == "USDC" and row["quote"] == "USD"):
                best[row["coin"]] = row
        if best:
            rows = sorted(best.values(), key=lambda r: -r["volume_usd"])
            _UNI.update(at=time.time(), rows=rows, by_coin={r["coin"]: r for r in rows})
            COINS[:] = [r["coin"] for r in rows]
    except Exception:
        _UNI["at"] = time.time() - UNIVERSE_SECONDS + 30     # retry in 30s
    return _UNI["rows"]


def coins():
    """Tradable coin symbols, biggest 24h volume first."""
    rows = universe()
    return [r["coin"] for r in rows] if rows else list(FALLBACK_COINS)


def product_id(coin):
    """Coinbase product id for a coin, e.g. SOL -> SOL-USD (or SOL-USDC)."""
    universe()
    r = _UNI["by_coin"].get(coin)
    return r["product_id"] if r else f"{coin}-USD"


def prices():
    """Public Coinbase prices for every tradable coin. Cached 5s. Never raises."""
    if _PCACHE["body"] and time.time() - _PCACHE["at"] < 5:
        return _PCACHE["body"]
    rows = universe(force=time.time() - _UNI["at"] >= 5)
    if not rows:
        rows = [{"coin": c, "product_id": c + "-USD", "price": None, "change_24h": None,
                 "volume_24h": None, "listed": True} for c in FALLBACK_COINS]
    body = {"ok": any(r["price"] for r in rows), "coins": rows, "count": len(rows),
            "plan": dict(PLAN, coins=[r["coin"] for r in rows]), "ts": int(time.time())}
    if not body["ok"]:
        body["error"] = "no Coinbase prices came back"
    _PCACHE.update(at=time.time(), body=body)
    return body


def balances(force=False):
    """Nonzero Coinbase balances with USD value. Cached 10s. Never raises."""
    if not force and _CACHE["body"] and time.time() - _CACHE["at"] < CACHE_SECONDS:
        return _CACHE["body"]
    try:
        d = _get("/api/v3/brokerage/accounts?limit=250")
        rows, total = [], 0.0
        for a in d.get("accounts", []):
            avail = float((a.get("available_balance") or {}).get("value") or 0)
            hold = float((a.get("hold") or {}).get("value") or 0)
            if avail + hold <= 0:
                continue
            cur = a.get("currency")
            px = _usd_price(cur)
            usd = round((avail + hold) * px, 2) if px is not None else None
            if usd is not None:
                total += usd
            rows.append({"currency": cur, "available": avail, "hold": hold, "usd": usd})
        rows.sort(key=lambda r: -(r["usd"] or 0))
        body = {"ok": True, "total_usd": round(total, 2), "balances": rows,
                "accounts_seen": len(d.get("accounts", [])), "ts": int(time.time())}
    except urllib.error.HTTPError as e:
        body = {"ok": False, "error": f"Coinbase HTTP {e.code}"}
    except Exception as e:
        body = {"ok": False, "error": f"{type(e).__name__}: {e}"}
    _CACHE.update(at=time.time(), body=body)
    return body


def _request(method, path, body=None, signed=True):
    """Signed Coinbase call. Raises RuntimeError with the HTTP status. Never prints a key."""
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    if signed:
        name, key = _load_credentials()
        if not name or not key:
            raise RuntimeError("Coinbase key name or private key not found")
        headers["Authorization"] = "Bearer " + _token(name, key, method, path.split("?")[0])
    req = urllib.request.Request(
        f"https://{HOST}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read()
            return json.loads(raw or b"{}")
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:400]
        raise RuntimeError(f"HTTP {e.code} {detail}")


def product_details(product_id):
    return _get(f"/api/v3/brokerage/market/products/{product_id}", signed=False)


def live_product(coin, quote="USDC"):
    """The pair the account can pay for. Cash is USDC, so USD pairs are not used."""
    try:
        d = product_details(f"{coin}-{quote}")
    except Exception:
        return None
    if not d.get("product_id") or d.get("status") != "online":
        return None
    if d.get("trading_disabled") or d.get("is_disabled"):
        return None
    for flag in ("cancel_only", "view_only", "limit_only", "post_only", "auction_mode"):
        if d.get(flag):
            return None
    if not _num(d.get("price")):
        return None
    return d


def taker_fee():
    """Spot taker rate from the account. Intro tier is 0.9%. Falls back to that."""
    try:
        d = _get("/api/v3/brokerage/transaction_summary")
        return float((d.get("fee_tier") or {}).get("taker_fee_rate") or 0.009)
    except Exception:
        return 0.009


def _floor_inc(amount, increment):
    """Floor a size to the product increment and return a plain decimal string."""
    import decimal
    q = decimal.Decimal(str(increment or "0.01"))
    if q <= 0:
        q = decimal.Decimal("0.01")
    n = (decimal.Decimal(str(amount)) / q).to_integral_value(rounding=decimal.ROUND_DOWN) * q
    s = format(n, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


def _portfolio_id():
    try:
        d = _get("/api/v3/brokerage/accounts?limit=5")
        for a in d.get("accounts") or []:
            pid = a.get("retail_portfolio_id")
            if pid:
                return pid
    except Exception:
        return None
    return None


def place_market(product_id, side, quote_size=None, base_size=None, preview=False):
    """Market IOC. BUY spends quote_size (USDC). SELL spends base_size. preview spends nothing."""
    slot = {}
    if side == "BUY":
        if not quote_size:
            raise ValueError("BUY needs quote_size")
        slot["quote_size"] = str(quote_size)
    else:
        if not base_size:
            raise ValueError("SELL needs base_size")
        slot["base_size"] = str(base_size)
    body = {
        "product_id": product_id,
        "side": side,
        "order_configuration": {"market_market_ioc": slot},
    }
    if not preview:
        body["client_order_id"] = secrets.token_hex(16)
    portfolio = _portfolio_id()
    if portfolio and not preview:
        body["retail_portfolio_id"] = portfolio
    path = "/api/v3/brokerage/orders/preview" if preview else "/api/v3/brokerage/orders"
    return _request("POST", path, body)


def place_limit(product_id, side, base_size, limit_price, post_only=True, preview=False):
    """Limit GTC. post_only=True makes it a maker order (intro tier pays 0.5% instead of the 0.9%
    taker rate) and Coinbase rejects it rather than filling it as a taker. A resting SELL above
    entry can never fill at a loss, so it fits close-only-in-profit. preview spends nothing."""
    if not base_size or not limit_price:
        raise ValueError("limit order needs base_size and limit_price")
    body = {
        "product_id": product_id,
        "side": side,
        "order_configuration": {"limit_limit_gtc": {
            "base_size": str(base_size),
            "limit_price": str(limit_price),
            "post_only": bool(post_only),
        }},
    }
    if not preview:
        body["client_order_id"] = secrets.token_hex(16)
    portfolio = _portfolio_id()
    if portfolio and not preview:
        body["retail_portfolio_id"] = portfolio
    path = "/api/v3/brokerage/orders/preview" if preview else "/api/v3/brokerage/orders"
    return _request("POST", path, body)


def cancel_orders(order_ids):
    """Cancel resting orders by id. Returns Coinbase's per-order results."""
    return _request("POST", "/api/v3/brokerage/orders/batch_cancel", {"order_ids": list(order_ids)})


def order_status(order_id):
    return _get(f"/api/v3/brokerage/orders/historical/{order_id}")


def wait_fill(order_id, tries=8, pause=0.45):
    """Poll until the order is finished. Returns the order object, never raises on a slow fill."""
    last = {}
    for i in range(tries):
        try:
            last = order_status(order_id)
        except Exception as e:
            last = {"error": f"{type(e).__name__}: {e}"}
        order = last.get("order") or last
        status = (order.get("status") or "").upper()
        if status in ("FILLED", "CANCELLED", "EXPIRED", "FAILED"):
            return order
        if i + 1 < tries:
            time.sleep(pause)
    return last.get("order") or last
