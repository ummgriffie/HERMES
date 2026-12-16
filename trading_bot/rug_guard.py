"""HERMES rug guard: spot coins that collapsed or are bleeding out BEFORE we buy them, and
shelve the ones that did, so capital is not parked in a coin that stays underwater.

Nothing here sells anything. HERMES closes only in profit, so the defence is at the door:
  1. scan(candles)       reads a coin's 5-minute bars and says whether it looks rugged
  2. shelve / shelved    a flagged coin is refused for a cooldown, shared by paper and live
  3. watch_held(...)     a held position that sinks hard is labelled \"rug\" and shelved for longer,
                         so it is never bought again while it waits to recover into profit

The checks are all on bars the engine already fetches, so there are no new API calls.
"""
import json
import os
import statistics
import time

HERE = os.path.dirname(os.path.abspath(__file__))
RUG_FILE = os.environ.get("HERMES_RUG_FILE") or os.path.join(HERE, "rug_flags.json")

LOOKBACK = 60            # 5-minute bars read (5 hours)
CRASH_FROM_HIGH = 0.30   # price this far under its 5-hour high: collapsed
CLIFF_BODY = 0.12        # one bar that closed this far under its open...
CLIFF_BARS = 36          # ...within this many bars, and not half-recovered since
VOL_DEAD_DD = 0.15       # down this far from the high AND volume has dried up
VOL_DEAD_X = 0.20        # recent median volume under this share of the volume around the high
STAIR_BLOCK = 12         # three one-hour blocks, each with a lower high than the last
STAIR_DROP = 0.12        # and price this far under the first block's high
DEAD_SHARE = 0.5         # share of the last 24 bars with no range or no volume: nobody is trading
SHELF_DAYS = 1.0         # a coin flagged by the scan is refused this long
HELD_SHELF_DAYS = 7.0    # a held coin that sank is refused this long
HELD_DD = 0.20           # a held position this far under its entry is stuck
HELD_RUG_DD = 0.10       # ...or this far under it while the scan also says rug


def _f(x, k):
    try:
        return float(x.get(k) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def scan(candles):
    """{'rug': bool, 'why': str or None, 'flags': [..]} for bars oldest first. Too little data is
    never a rug, so a new listing is not flagged just for being new."""
    c = list(candles or [])[-LOOKBACK:]
    if len(c) < 24:
        return {"rug": False, "why": None, "flags": []}
    flags = []
    try:
        closes = [_f(x, "close") for x in c]
        highs = [_f(x, "high") for x in c]
        px = closes[-1]
        hi = max(highs)
        hi_i = highs.index(hi)
        dd = 1.0 - px / hi if hi > 0 else 0.0

        if dd >= CRASH_FROM_HIGH:
            flags.append(f"collapsed {dd * 100:.0f}% from its 5h high")

        for x in c[-CLIFF_BARS:]:
            o, cl = _f(x, "open"), _f(x, "close")
            if o > 0 and cl / o - 1 <= -CLIFF_BODY and px < (o + cl) / 2:
                flags.append(f"cliff bar {abs(cl / o - 1) * 100:.0f}% and not recovered")
                break

        vols = [_f(x, "volume") for x in c]
        around = vols[max(0, hi_i - 3):hi_i + 4]
        peak_med = statistics.median(around) if around else 0.0
        recent_med = statistics.median(vols[-12:])
        if dd >= VOL_DEAD_DD and peak_med > 0 and recent_med < peak_med * VOL_DEAD_X:
            flags.append("volume died after the spike")

        if len(c) >= STAIR_BLOCK * 3:
            h = [max(highs[-STAIR_BLOCK * (3 - i):len(highs) - STAIR_BLOCK * (2 - i)]) for i in range(3)]
            if h[0] > h[1] > h[2] and h[0] > 0 and 1.0 - px / h[0] >= STAIR_DROP:
                flags.append(f"3-hour staircase down, {(1.0 - px / h[0]) * 100:.0f}% under the first high")

        last = c[-24:]
        dead = sum(1 for x in last if _f(x, "high") <= _f(x, "low")
                   or ("volume" in x and _f(x, "volume") <= 0))   # a bar with no volume field is unknown, not dead
        if dead / len(last) >= DEAD_SHARE:
            flags.append("no real trading in the last 2 hours")
    except Exception:
        return {"rug": False, "why": None, "flags": []}
    return {"rug": bool(flags), "why": "; ".join(flags) or None, "flags": flags}


# ------------------------------------------------------------------ shelf (shared file)
def load_shelf(path=None):
    try:
        with open(path or RUG_FILE, "r", encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_shelf(d, path=None):
    p = path or RUG_FILE
    tmp = p + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(d, fh, indent=1, sort_keys=True)
        os.replace(tmp, p)
    except OSError:
        pass


def shelved(shelf, coin, now=None):
    """The reason this coin is refused right now, or None."""
    e = (shelf or {}).get(coin)
    if e and (now or time.time()) < e.get("until", 0):
        return e.get("why") or "rug flagged"
    return None


def shelve(coin, why, days=SHELF_DAYS, now=None, path=None):
    """Refuse `coin` for `days`. A shorter flag never shortens a longer one already in force.
    Returns True when the file changed."""
    now = now or time.time()
    shelf = load_shelf(path)
    until = now + days * 86400
    cur = shelf.get(coin) or {}
    if cur.get("until", 0) >= until:
        return False
    shelf[coin] = {"ts": int(now), "until": int(until), "why": why}
    for k in [k for k, v in shelf.items() if v.get("until", 0) < now - 30 * 86400]:
        del shelf[k]
    _save_shelf(shelf, path)
    return True


# ------------------------------------------------------------------ held positions
def watch_held(pos, px, m=None, now=None, path=None):
    """Label a held position that is sinking like a rug and shelve its coin. It is NOT sold:
    close-only-in-profit still holds. Returns the reason once flagged, else None."""
    try:
        entry = float(pos.get("entry") or 0)
        if entry <= 0 or px <= 0:
            return None
        low = min(float(pos.get("low") or entry), px)
        dd = 1.0 - low / entry
        now_dd = 1.0 - px / entry
        scan_rug = bool((m or {}).get("rug"))
        why = None
        if dd >= HELD_DD:
            why = f"held coin sank {dd * 100:.0f}% under entry"
        elif scan_rug and now_dd >= HELD_RUG_DD:
            why = f"{(m or {}).get('rug_why') or 'rug pattern'}; {now_dd * 100:.0f}% under entry"
        if not why:
            return None
        if not pos.get("rug"):
            pos["rug"] = True
            pos["rug_why"] = why
            shelve(pos["coin"], why, HELD_SHELF_DAYS, now, path)
        return pos.get("rug_why")
    except Exception:
        return None
