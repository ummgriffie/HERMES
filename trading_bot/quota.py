"""SPEED quota: pace toward $15 banked every 15 minutes. Places no orders.

The Commander set this on 2026-12-07 with the risk caps unchanged. So this module
only changes WHICH setup goes first and HOW OFTEN SPEED looks for one:

  * rank: every candidate is scored by expected dollars per minute =
    dollars at its target / estimated minutes to reach it. Minutes come from a
    random-walk estimate, (target distance / M1 ATR) squared, so a setup whose
    target is close relative to how fast the symbol moves ranks first.
  * pace: while the rolling 15-minute bank is under the quota, SPEED looks for
    the next entry BEHIND_BOOST times as often. At or over the quota it runs at
    the normal SPEED pace.

Lot size, margin caps, spread caps, the profit target and the close-in-profit
rule are NOT touched here. The quota is a pace to aim at, not a promise.
"""
import json
import os
from datetime import datetime

QUOTA_USD = 15.0
WINDOW_S = 900.0          # rolling 15 minutes
BEHIND_BOOST = 2          # entry checks this many times as often while under quota
MAX_EST_MIN = 1440.0      # an estimate longer than a day is treated as a day
STATUS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "quota_status.json")


def _f(x):
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return None if x != x else x


def window_banked(deals, now_ts, entry_codes=(1, 2, 3), window_s=None):
    """Closed buy/sell profit (profit + commission + swap) inside the last window_s seconds."""
    window_s = WINDOW_S if window_s is None else window_s
    total = 0.0
    for d in deals or []:
        if getattr(d, "entry", None) not in entry_codes or getattr(d, "type", None) not in (0, 1):
            continue
        t = _f(getattr(d, "time", None))
        if t is None or now_ts - t > window_s:
            continue
        total += (_f(d.profit) or 0.0) + (_f(getattr(d, "commission", 0)) or 0.0) + (_f(getattr(d, "swap", 0)) or 0.0)
    return round(total, 2)


def est_minutes(target_dist, atr_m1):
    """Random-walk minutes for price to travel target_dist with this M1 ATR. None if unknown."""
    dist, a = _f(target_dist), _f(atr_m1)
    if not dist or not a or dist <= 0 or a <= 0:
        return None
    return min(MAX_EST_MIN, max(1.0, (dist / a) ** 2))


def usd_per_min(usd_at_target, target_dist, atr_m1):
    """Expected dollars per minute for one setup. 0.0 when anything is unknown."""
    usd = _f(usd_at_target)
    mins = est_minutes(target_dist, atr_m1)
    if not usd or usd <= 0 or mins is None:
        return 0.0
    return round(usd / mins, 6)


def usd_at_target(lot, target_dist, tick_size, tick_value):
    lot, dist, ts, tv = _f(lot), _f(target_dist), _f(tick_size), _f(tick_value)
    if not lot or not dist or not ts or not tv:
        return None
    return lot * dist / ts * tv


def entry_factor(f, banked):
    """Pace factor for the SPEED entry clock. Boosted only in SPEED and only while under quota."""
    f = max(1, int(f or 1))
    if f > 1 and (_f(banked) or 0.0) < QUOTA_USD:
        return f * BEHIND_BOOST
    return f


def status(banked, now=None):
    b = _f(banked) or 0.0
    return {
        "updated": (now or datetime.now()).isoformat(timespec="seconds"),
        "window_min": int(WINDOW_S // 60),
        "quota": QUOTA_USD,
        "banked": round(b, 2),
        "left": round(max(0.0, QUOTA_USD - b), 2),
        "met": b >= QUOTA_USD,
        "progress": round(min(100.0, max(0.0, b / QUOTA_USD * 100.0)), 1),
    }


def write_status(banked, path=None):
    body = status(banked)
    path = path or STATUS_FILE
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(body, fh)
        os.replace(tmp, path)
    except OSError:
        pass
    return body


def read_status(path=None):
    """Last status the bot wrote, or None when it has not written one yet."""
    try:
        with open(path or STATUS_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _check():
    class D:
        def __init__(self, t, profit, entry=1, typ=0, commission=0.0, swap=0.0):
            self.time, self.profit, self.entry, self.type = t, profit, entry, typ
            self.commission, self.swap = commission, swap

    now = 10_000.0
    deals = [
        D(now - 60, 4.0), D(now - 899, 3.0, commission=-0.5),   # in window
        D(now - 901, 50.0),                                      # too old
        D(now - 30, 9.0, entry=0),                               # an entry deal, not a close
        D(now - 30, 100.0, typ=2),                               # balance/deposit, not a trade
    ]
    assert window_banked(deals, now) == 6.5, window_banked(deals, now)

    # Close target relative to ATR ranks first; same dollars.
    fast = usd_per_min(5.0, 0.0050, 0.0010)    # 25 min
    slow = usd_per_min(5.0, 0.0050, 0.0005)    # 100 min
    assert fast > slow and abs(fast - 0.2) < 1e-9 and abs(slow - 0.05) < 1e-9
    # More dollars at the same speed ranks first.
    assert usd_per_min(10.0, 0.005, 0.001) > usd_per_min(5.0, 0.005, 0.001)
    assert usd_per_min(5.0, 0.005, 0.0) == 0.0 and usd_per_min(None, 0.005, 0.001) == 0.0
    assert est_minutes(0.001, 0.01) == 1.0 and est_minutes(1.0, 0.0001) == MAX_EST_MIN
    # 0.02 lot, 50 pips EURUSD (tick 0.00001 = $1/lot) -> $10.
    assert abs(usd_at_target(0.02, 0.0050, 0.00001, 1.0) - 10.0) < 1e-9

    # Pace: boosted only in SPEED and only under quota.
    assert entry_factor(5, 3.0) == 10 and entry_factor(5, 15.0) == 5
    assert entry_factor(1, 0.0) == 1
    st = status(6.0)
    assert st["left"] == 9.0 and not st["met"] and st["progress"] == 40.0
    assert status(20.0)["met"] and status(20.0)["progress"] == 100.0
    print("QUOTA_OK")


if __name__ == "__main__":
    _check()
