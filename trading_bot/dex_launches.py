"""Coinbase DEX launches for the HERMES crypto scan.

Coinbase's in-app DEX indexes new tokens on Base and Solana the moment they
go on-chain. Those tokens are not in the Advanced Trade product book, so the
live bot cannot send an order until Coinbase also opens a USDC pair.

This module does three things, and never places an order:
  1. Read the public new-pool feed for Base and Solana.
  2. Keep the ones with real liquidity. Dust pools are not a trade.
  3. Hand the scanner every fresh Coinbase listing, with a DEX-matched
     symbol first. A ticker that already had an old Coinbase book is not a
     launch. That is how "ETH" on Base would otherwise buy Ethereum.

A launch is bought only by the existing runner path: breakout, not a chase,
rug guard still on, close only in profit, 2R, trail. A short book can fire
that breakout before 4 hours of bars exist. A coin already up 25% from its
low is late, same as the runner rule.
"""
import calendar
import json
import os
import statistics
import time
import urllib.request

import rug_guard

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.environ.get("HERMES_DEX_FILE") or os.path.join(HERE, "dex_launches.json")

# The two chains Coinbase's DEX tab indexes. Not every chain on GeckoTerminal.
CHAINS = ("base", "solana")
FEED = "https://api.geckoterminal.com/api/v2/networks/{chain}/new_pools?page=1"
SOURCE = "https://api.geckoterminal.com/api/v2/networks/{chain}/new_pools"

LISTING_AGE_S = 30 * 24 * 3600   # a Coinbase book newer than this is still a launch listing
LISTING_MIN_VOL = 2_000          # below the $100k universe floor, still a book a small seat can hit
MIN_LIQ = 8_000                  # on-chain dollars in the pool. Below this it is dust.
MIN_VOL_H1 = 200
MIN_VOL_H24 = 5_000
MIN_BUYS_H1 = 3
WATCH_AGE_S = 7 * 24 * 3600      # keep a launch on the watch this long
HOT_AGE_S = 48 * 3600            # "just launched" for the priority match
MAX_SCAN = 16                    # fresh books forced onto every pass
MAX_WATCH = 20
CACHE_S = 300

QUOTES = {"WETH", "ETH", "USDC", "USDT", "DAI", "USDS", "EURC", "SOL", "WSOL",
          "BTC", "CBBTC", "WBTC", "USD", "BNB", "WBNB"}

LAUNCH_BARS = 6                  # prior 5-minute bars a new book is compared with
LAUNCH_BODY = 0.015              # breakout bar must close this far above its open
LAUNCH_VOL_X = 3.0
LAUNCH_MAX_EXT = 0.25            # already this far off the low: the move happened
LAUNCH_MAX_PRIOR = 0.10

_CACHE = {"at": 0.0, "launches": [], "tradeable": [], "watched": []}


def _num(v):
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _epoch(stamp):
    if not stamp or not isinstance(stamp, str):
        return None
    text = stamp.replace("Z", "+00:00")
    try:
        return calendar.timegm(time.strptime(text[:19], "%Y-%m-%dT%H:%M:%S"))
    except ValueError:
        return None


def symbol_of(name):
    """Left side of 'SPACEX / WETH'. Quote assets and junk names are not a coin."""
    left = str(name or "").split("/")[0]
    sym = "".join(ch for ch in left.upper() if ch.isalnum())
    if not sym or sym in QUOTES or len(sym) > 12 or sym.isdigit():
        return None
    if not any(ch.isalpha() for ch in sym):
        return None
    return sym


def quality(row, now=None):
    """A pool worth watching: real liquidity, some trades, still new."""
    now = now or time.time()
    if not row or not row.get("symbol"):
        return False
    liq = row.get("liq") or 0
    age = row.get("age_s")
    if liq < MIN_LIQ or age is None or age < 0 or age > WATCH_AGE_S:
        return False
    vol_h1 = row.get("vol_h1") or 0
    vol_h24 = row.get("vol_h24") or 0
    buys = row.get("buys_h1") or 0
    if vol_h1 < MIN_VOL_H1 and vol_h24 < MIN_VOL_H24:
        return False
    if buys < MIN_BUYS_H1 and vol_h24 < MIN_VOL_H24:
        return False
    return True


def parse_pools(payload, chain, now=None):
    """Quality launches from one GeckoTerminal new-pools page. Never raises."""
    now = now or time.time()
    out = []
    try:
        data = (payload or {}).get("data") or []
    except AttributeError:
        return []
    for item in data:
        if not isinstance(item, dict):
            continue
        attr = item.get("attributes") or {}
        sym = symbol_of(attr.get("name"))
        if not sym:
            continue
        created = _epoch(attr.get("pool_created_at"))
        vol = attr.get("volume_usd") or {}
        tx = (attr.get("transactions") or {}).get("h1") or {}
        token = ((item.get("relationships") or {}).get("base_token") or {}).get("data") or {}
        token_id = str(token.get("id") or "")
        address = token_id.split("_", 1)[-1] if "_" in token_id else token_id
        row = {
            "symbol": sym, "chain": chain, "name": attr.get("name"),
            "liq": _num(attr.get("reserve_in_usd")) or 0.0,
            "vol_h1": _num(vol.get("h1")) or 0.0,
            "vol_h24": _num(vol.get("h24")) or 0.0,
            "buys_h1": int(tx.get("buys") or 0),
            "age_s": (now - created) if created else None,
            "price": _num(attr.get("base_token_price_usd")),
            "address": address, "pool": attr.get("address"),
        }
        if quality(row, now):
            row["hot"] = row["age_s"] <= HOT_AGE_S
            out.append(row)
    return out


def listing_age(new_at, now=None):
    """Seconds since Coinbase's new_at, or None when the stamp is missing."""
    opened = _epoch(new_at)
    if opened is None:
        return None
    return (now or time.time()) - opened


def listing_ok(product, now=None):
    """A brokerage product young enough, and liquid enough, to scan as a launch."""
    if not isinstance(product, dict):
        return False
    vol = _num(product.get("approximate_quote_24h_volume"))
    if vol is None:
        vol = _num(product.get("volume_usd")) or 0.0
    if vol < LISTING_MIN_VOL:
        return False
    age = listing_age(product.get("new_at"), now)
    return age is not None and 0 <= age <= LISTING_AGE_S


def _coin(row):
    return row.get("coin") or row.get("base_currency_id")


def copied_symbols(launches):
    """Tickers that more than one contract is using on the DEX feed.

    The copy-trade rule: same name, different contract = skip. A fresh Coinbase
    book cannot be matched to "the" DEX launch when two contracts share the
    ticker, so that symbol loses its launch priority.
    """
    seen = {}
    for x in launches or []:
        sym, addr = x.get("symbol"), x.get("address")
        if sym and addr:
            seen.setdefault(sym, set()).add((x.get("chain"), addr))
    return {s for s, a in seen.items() if len(a) > 1}


def scan_symbols(rows, launches=None, now=None):
    """Symbols forced onto every scan pass.

    Fresh Coinbase books first when they also appear on the DEX feed.
    An old book with the same ticker is never added. DEX-only names are
    not returned: there is no USDC order to send.
    """
    now = now or time.time()
    if launches is None:
        launches = (_CACHE.get("launches") or [])
    copies = copied_symbols(launches)
    dex = {x.get("symbol") for x in launches if x.get("symbol") and x.get("symbol") not in copies}
    fresh = []
    for row in rows or []:
        coin = _coin(row)
        if not coin:
            continue
        if row.get("launch") or listing_ok(row, now):
            fresh.append((row.get("new_at") or "", coin))
    fresh.sort(reverse=True)
    symbols = []
    for _stamp, coin in fresh:
        if coin not in symbols:
            symbols.append(coin)
    matched = [c for c in symbols if c in dex]
    rest = [c for c in symbols if c not in matched]
    return (matched + rest)[:MAX_SCAN]


def watched(launches, on_book):
    """DEX launches with no fresh USDC book, hottest and deepest first."""
    on_book = set(on_book or [])
    copies = copied_symbols(launches)
    oldest = {}
    for x in launches or []:
        s = x.get("symbol")
        if s in copies and (x.get("age_s") or 0) > (oldest.get(s, {}).get("age_s") or -1):
            oldest[s] = x
    # A copied ticker shows only its oldest contract, the likely original.
    rows = [x for x in launches or [] if x.get("symbol") not in on_book
            and (x.get("symbol") not in copies or x is oldest.get(x.get("symbol")))]
    rows.sort(key=lambda r: (not r.get("hot"), -(r.get("liq") or 0)))
    out = []
    seen = set()
    for row in rows:
        key = (row.get("chain"), row.get("symbol"))
        if key in seen:
            continue
        seen.add(key)
        out.append({
            "symbol": row.get("symbol"), "chain": row.get("chain"),
            "liq": round(row.get("liq") or 0, 2),
            "age_h": round((row.get("age_s") or 0) / 3600, 2),
            "price": row.get("price"), "hot": bool(row.get("hot")),
            "address": row.get("address"),
            "copies": row.get("symbol") in copies,
        })
        if len(out) >= MAX_WATCH:
            break
    return out


def launch_move(candles):
    """A breakout on a book that is still too young for the 4-hour runner rule.

    Same idea as runner_move: last bar up on heavy volume, through the prior
    highs, and not already extended. None when it is late or thin.
    """
    c = list(candles or [])
    if len(c) < LAUNCH_BARS + 2:
        return None
    last = c[-1]
    prev = c[-(LAUNCH_BARS + 1):-1]
    med = statistics.median([x.get("volume") or 0.0 for x in prev])
    vol = last.get("volume") or 0.0
    if med <= 0 or vol <= 0 or not last.get("open") or not last.get("close"):
        return None
    body = last["close"] / last["open"] - 1
    vol_x = vol / med
    if body < LAUNCH_BODY or vol_x < LAUNCH_VOL_X or last["close"] <= max(x["high"] for x in prev):
        return None
    low = min((x.get("low") or x.get("close") or 0) for x in c)
    ext = (last["close"] / low - 1) if low else 0.0
    ref = prev[0].get("close") or 0
    prior = (prev[-1]["close"] / ref - 1) if ref else 0.0
    if ext > LAUNCH_MAX_EXT or prior > LAUNCH_MAX_PRIOR:
        return None
    score = min(vol_x, 20.0) / 20.0 + min(body, 0.2) / 0.2
    return {"ok": True, "score": round(score, 3), "vol_x": round(vol_x, 1),
            "body": round(body, 4), "ext": round(ext, 4)}


def promote(m):
    """A launch breakout is a runner. A rug is not promoted."""
    if not m:
        return m
    out = dict(m, launch=True)
    if out.get("launch_break") and not out.get("rug"):
        out["runner"] = True
        out["runner_score"] = max(out.get("runner_score") or 0, out.get("launch_score") or 0)
    return out


def launch_metrics(candles):
    """A reading for a book too short for the full metrics() call. None if no breakout."""
    move = launch_move(candles)
    if not move:
        return None
    rg = rug_guard.scan(candles)
    if rg.get("rug"):
        return None
    last = candles[-1]
    return {
        "rug": False, "rug_why": None, "wr": 0.0, "prev_wr": None, "turned": False,
        "up": True, "range_pct": 0.0, "up2": False, "low_age": 0, "off_low": 0.0,
        "snipe_turn": False, "trend": "UP", "ema_gap": 0.0, "chg_1h": None,
        "price": last.get("close"), "spring": False, "drift": 0.0,
        "coiling": False, "early": False, "squeeze": None, "early_score": 0.0, "room": None,
        "runner": True, "runner_score": move["score"], "run_vol_x": move["vol_x"],
        "run_body": move["body"], "launch": True, "launch_break": True,
        "launch_score": move["score"],
    }


def _get(url):
    req = urllib.request.Request(url, headers={
        "Accept": "application/json;version=20230302",
        "User-Agent": "hermes-dex-scan",
    })
    with urllib.request.urlopen(req, timeout=12) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def _save(body):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(body, f, indent=1)
    os.replace(tmp, STATE_FILE)


def refresh(now=None, get=None, write=True):
    """Pull both chains. On failure, keep the last good list. Never raises."""
    now = now or time.time()
    if get is None and _CACHE["at"] and now - _CACHE["at"] < CACHE_S and _CACHE["launches"]:
        return dict(_CACHE)
    get = get or _get
    launches = []
    errors = []
    for chain in CHAINS:
        try:
            launches.extend(parse_pools(get(FEED.format(chain=chain)), chain, now))
        except Exception as exc:
            errors.append(f"{chain}:{type(exc).__name__}")
    if not launches and _CACHE["launches"]:
        _CACHE["at"] = now - CACHE_S + 60
        _CACHE["error"] = ",".join(errors) or "empty"
        return dict(_CACHE)
    _CACHE.update(at=now, launches=launches, error=",".join(errors))
    if write and get is _get:
        try:
            rows = []
            try:
                import coinbase_client
                rows = coinbase_client.universe()
            except Exception:
                rows = []
            body = view_from(launches, now, rows)
            body["tradeable"] = scan_symbols(rows, launches, now)
            body["watched"] = watched(launches, body["tradeable"])
            body["error"] = _CACHE.get("error") or None
            _save(body)
        except OSError:
            pass
    return dict(_CACHE)


def view_from(launches, now=None, rows=None):
    now = int(now or time.time())
    on_book = scan_symbols(rows or [], launches, now) if rows else []
    # When rows are absent, tradeable is filled by the caller that has the book.
    return {
        "ok": True, "updated_at": now,
        "tradeable": on_book,
        "watched": watched(launches, on_book),
        "chains": list(CHAINS),
        "source": SOURCE,
    }


def view(rows=None):
    """Last saved feed, plus a live match when the brokerage rows are passed. Never raises."""
    try:
        launches = _CACHE.get("launches") or []
        if not launches and os.path.exists(STATE_FILE):
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                saved = json.load(f)
            if rows is None:
                return saved
        if rows is not None:
            if not launches:
                refresh(write=False)
                launches = _CACHE.get("launches") or []
            body = view_from(launches, rows=rows)
            body["tradeable"] = scan_symbols(rows, launches)
            body["watched"] = watched(launches, body["tradeable"])
            return body
        if os.path.exists(STATE_FILE):
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
    except (OSError, ValueError):
        pass
    return {"ok": False, "tradeable": [], "watched": [], "chains": list(CHAINS)}
