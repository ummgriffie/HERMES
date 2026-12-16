"""Crypto switch for HERMES.

The dashboard writes crypto_mode.json. hermes.py and speed_mode.py read it every
pass, so the toggle does not need a restart once this code is loaded. OFF means
no new crypto order. An open crypto trade is still managed. Default is OFF.

SOLUSD on this broker pays about $1 per $1 move per 1.0 lot. plan() first picks
the largest lot that still keeps the margin level at or above 400% and can bank
at least $0.15. When that gate has no room, a small lot may use free margin
instead, as long as the broker minimum fits. BTC at 0.01 needs about $60, so it
stays out while free margin is only a couple of dollars. No fitting lot means
no order.

The book is SOLUSD plus BTCUSD, ETHUSD, BNBUSD and BCHUSD. Those names have no
# on this broker. Crypto quotes stay live when forex is closed, so a fresh
crypto tick can still be an entry after a forex quote has gone stale.
"""
import json
import math
import os
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
FLAG_FILE = os.path.join(HERE, "crypto_mode.json")
STATUS_FILE = os.path.join(HERE, "crypto_status.json")

# Broker names have no #. Magics 234021-234025 sit inside the journal range.
BOOK = ("SOLUSD", "BTCUSD", "ETHUSD", "BNBUSD", "BCHUSD")
SYMBOL = BOOK[0]
CRYPTO_SYMBOLS = set(BOOK)
TICKERS = {"BTC", "ETH", "SOL", "XRP", "LTC", "DOGE", "ADA", "BNB", "DOT", "AVAX", "LINK", "BCH"}
MAX_LOT = 0.50
MIN_BAR = 0.15
MIN_LEVEL = 400.0
REACH_ATR = 5.0
# Leave a few cents so the broker can accept the order. Not a hardcoded account size.
FREE_RESERVE = 0.05
# A free-margin lot may not reach $0.15 inside 5 ATR. The broker still locks this.
SMALL_BAR = 0.02
# A forex quote was 4 hours old while these crypto quotes were under a minute.
QUOTE_MAX_AGE_S = 180


def quote_fresh(tick_time, now, max_age=QUOTE_MAX_AGE_S):
    """True when the broker quote is new enough to enter.

    A negative age is a small clock skew and still counts as fresh. A missing
    time, or a quote older than max_age, is a closed or dead market.
    """
    try:
        age = float(now) - float(tick_time)
    except (TypeError, ValueError):
        return False
    if age != age or age in (float("inf"), float("-inf")):
        return False
    if age < 0:
        return age >= -30
    return age <= float(max_age)


def is_crypto(symbol):
    """True for the crypto book and other crypto-vs-fiat names. Forex pairs are false."""
    name = str(symbol or "").upper().replace("#", "").replace(".", "").replace("-", "")
    if name in CRYPTO_SYMBOLS:
        return True
    for quote in ("USDT", "USD", "EUR"):
        if name.endswith(quote) and name[: -len(quote)] in TICKERS:
            return True
    return False


def is_on(path=None):
    try:
        with open(path or FLAG_FILE, "r", encoding="utf-8") as handle:
            return bool(json.load(handle).get("on"))
    except (OSError, ValueError, AttributeError):
        return False


def set_on(on, path=None):
    path = path or FLAG_FILE
    body = {"on": bool(on), "changed": datetime.now().isoformat(timespec="seconds")}
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(body, handle)
    os.replace(tmp, path)
    return body


def allows_entry(symbol, on=None):
    """New crypto entries need the switch on. Non-crypto is never blocked here."""
    if not is_crypto(symbol):
        return True
    return is_on() if on is None else bool(on)


def _num(value, default=0.0):
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    if out != out or out in (float("inf"), float("-inf")):
        return default
    return out


def _floor_step(lot, step):
    step = _num(step, 0.01) or 0.01
    return round(math.floor(round(lot / step, 6)) * step + 1e-9, 2)


def plan(equity, used_margin, atr, tick_value, tick_size, margin_per_lot,
         vol_min=0.01, vol_step=0.01, vol_max=0.0,
         min_level=MIN_LEVEL, reach_atr=REACH_ATR, min_bar=MIN_BAR, max_lot=MAX_LOT,
         free_margin=None):
    """Return ({lot, bar}, why). The dict is None when no live entry exists.

    margin_per_lot is the broker margin for 1.0 lot. bar is the dollars that lot
    earns over reach_atr * ATR, or SMALL_BAR when the free-margin lot cannot
    reach $0.15 inside that window. The 400% lot is preferred. free_margin is
    used only when that gate cannot hold the broker minimum.
    """
    eq = _num(equity, -1.0)
    used = max(_num(used_margin, 0.0), 0.0)
    level = _num(min_level, MIN_LEVEL)
    if eq <= 0 or level <= 0:
        return None, "no_equity"
    per = _num(margin_per_lot, 0.0)
    if per <= 0:
        return None, "margin"
    move = _num(atr, 0.0) * _num(reach_atr, REACH_ATR)
    size = _num(tick_size, 0.0)
    value = _num(tick_value, 0.0)
    if move <= 0 or size <= 0 or value <= 0:
        return None, "no_quote"
    lo = _num(vol_min, 0.01) or 0.01
    step = _num(vol_step, 0.01) or 0.01
    hi = _num(vol_max, 0.0)
    cap_lot = _num(max_lot, MAX_LOT) or MAX_LOT
    cap_lot = min(cap_lot, MAX_LOT)
    floor = _num(min_bar, MIN_BAR)
    room = eq / (level / 100.0) - used

    def _bar(lot):
        return (move / size) * value * lot

    if room > 0:
        cap = min(cap_lot, room / per)
        if hi > 0:
            cap = min(cap, hi)
        lot = _floor_step(cap, step)
        if lot + 1e-9 >= lo:
            raw = _bar(lot)
            if raw + 1e-9 >= floor:
                return {"lot": lot, "bar": round(raw, 2)}, "ok"
            if room + 1e-9 >= per * lo:
                return None, "bar_too_small"

    free = _num(free_margin, -1.0)
    if free < 0:
        return None, "margin"
    spare = free - FREE_RESERVE
    if spare <= 0 or per * lo > spare + 1e-9:
        return None, "margin"
    lot = _floor_step(lo, step)
    if lot + 1e-9 < lo or lot > cap_lot + 1e-9 or (hi > 0 and lot > hi + 1e-9):
        return None, "margin"
    raw = _bar(lot)
    if raw <= 0:
        return None, "no_quote"
    return {"lot": lot, "bar": max(round(raw, 2), SMALL_BAR), "small": True}, "ok"


def write_status(note, extra=None, path=None):
    body = {
        "on": is_on(),
        "symbol": SYMBOL,
        "symbols": list(BOOK),
        "note": note,
        "updated": datetime.now().isoformat(timespec="seconds"),
    }
    if extra:
        body.update(extra)
    path = path or STATUS_FILE
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(body, handle)
        os.replace(tmp, path)
    except OSError:
        pass
    return body


def read_status(path=None):
    try:
        with open(path or STATUS_FILE, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, AttributeError):
        return {}
