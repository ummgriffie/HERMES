"""HERMES structure side filter and structure stop (2026-12-01).

Built from the confluence replay (confluence_strategy_2026-12-01.md, 60 days M1, 31 symbols):
  * Trades WITH H1+H4 swing structure averaged -0.41R, AGAINST averaged -0.60R. The old EMA20
    split showed no difference. Against-structure was the worst group in every cut.
  * Stops at structure (beyond fib 0.886 of the M15 leg) cut spread cost from 0.38R to 0.14R
    per trade compared with stops on the last few M1 bars.

1. side_verdict: a side is allowed only when the H1 AND H4 swing structure both point its way
   (higher high + higher low for BUY, lower high + lower low for SELL). Range or against is
   refused. Unreadable data is refused (hard filter, fails closed).
2. stop_level: the invalidation level for the side = the farther of
      fib 0.886 of the live M15 impulse leg (or, with no live leg, the last confirmed M15 swing)
      and the extreme of the last 10 M1 bars,
   padded by 0.05 M15 ATR. Same formula as _replay_confluence.py STOP_MODE "fib".
   risk_ok refuses an entry when that level is under 0.15 or over 4 M15 ATR away (the replay's bounds).

This level is NOT sent to the broker. HERMES keeps its close-in-profit rule and places no loss
stop. HERMES uses the level to size the lot and in the entry drawdown check, so the trade is
measured against the place it is actually wrong, not the last 1 minute bar.

Pure functions plus one cached MT5 reader (closed bars only). Places no orders.
"""
import time

import numpy as np

import confluence as cf

ENABLED = True            # the side filter
STOP_ENABLED = True       # the structure stop for sizing and the drawdown check
H1_BARS = 300
H4_BARS = 300
M15_BARS = 400
M1_STOP_BARS = 10
STOP_FIB = 0.886
STOP_PAD_ATR = 0.05
MIN_RISK_ATR = 0.15
MAX_RISK_ATR = 4.0
CACHE_S = 60
_NAMES = {1: "up", -1: "down", 0: "range", None: "unknown"}


def _want(side):
    return 1 if side == "BUY" else -1 if side == "SELL" else None


def trend_now(hi, lo, cl):
    """Swing-structure trend at the last CLOSED bar: 1 up, -1 down, 0 range, None unreadable."""
    try:
        hi, lo, cl = (np.asarray(x, float) for x in (hi, lo, cl))
    except (TypeError, ValueError):
        return None
    if len(cl) < 30 or not np.isfinite(cl).all():
        return None
    return int(cf.structure_series(hi, lo, cl)[-1])


def side_verdict(side, h1, h4):
    """(allowed, reason). Allowed only when H1 and H4 structure both agree with the side."""
    if not ENABLED:
        return True, "structure_off"
    want = _want(side)
    if want is None:
        return False, "no_side"
    if h1 is None or h4 is None:
        return False, f"structure_unknown H1 {_NAMES.get(h1)} H4 {_NAMES.get(h4)}"
    if h1 == want and h4 == want:
        return True, f"structure_with H1 {_NAMES[h1]} H4 {_NAMES[h4]}"
    return False, f"structure_not_with H1 {_NAMES.get(h1)} H4 {_NAMES.get(h4)}"


def atr14(hi, lo, cl):
    """Last value of the replay's ATR: mean true range over 14 bars."""
    hi, lo, cl = (np.asarray(x, float) for x in (hi, lo, cl))
    if len(cl) < 15:
        return None
    pc = cl[:-1]
    tr = np.maximum.reduce([hi[1:] - lo[1:], np.abs(hi[1:] - pc), np.abs(lo[1:] - pc)])
    a = float(tr[-14:].mean())
    return a if a > 0 else None


def stop_level(side, m15_hi, m15_lo, m15_cl, m1_hi, m1_lo):
    """Structure invalidation price for the side, or None. Returns {stop, how, atr15}."""
    want = _want(side)
    if want is None:
        return None
    hi, lo, cl = (np.asarray(x, float) for x in (m15_hi, m15_lo, m15_cl))
    a = atr14(hi, lo, cl)
    if a is None or len(m1_hi) < M1_STOP_BARS or len(m1_lo) < M1_STOP_BARS:
        return None
    n = len(cl)
    atr_series = np.full(n, a)
    legs = cf.leg_state(hi, lo, cl, atr_series)
    pre = "L_" if want == 1 else "S_"
    lvl, how = None, None
    if legs[pre + "id"][-1] >= 0:
        end, org = legs[pre + "end"][-1], legs[pre + "org"][-1]
        leg = abs(end - org)
        lvl, how = end - want * STOP_FIB * leg, "fib0.886"
    else:
        sh, sl = cf.swing_flags(hi, lo)
        known = n - cf.K_SWING          # a swing is confirmed K bars after it prints
        idx = np.flatnonzero((sl if want == 1 else sh)[:known])
        if len(idx):
            j = int(idx[-1])
            lvl, how = (lo[j] if want == 1 else hi[j]), "m15_swing"
    if lvl is None:
        return None
    m1h = np.asarray(m1_hi, float)[-M1_STOP_BARS:]
    m1l = np.asarray(m1_lo, float)[-M1_STOP_BARS:]
    if want == 1:
        stop = min(lvl, float(m1l.min())) - STOP_PAD_ATR * a
    else:
        stop = max(lvl, float(m1h.max())) + STOP_PAD_ATR * a
    return {"stop": float(stop), "how": how, "atr15": a}


def risk_ok(side, price, stop, atr15):
    """(ok, risk_distance_or_reason). Uses the replay's 0.15 to 4 M15 ATR bounds."""
    want = _want(side)
    try:
        r = want * (float(price) - float(stop))
        a = float(atr15)
    except (TypeError, ValueError):
        return False, "structure_stop_unknown"
    if r <= 0:
        return False, "price_beyond_structure"
    if r < MIN_RISK_ATR * a:
        return False, f"structure_too_close ({r / a:.2f} M15 ATR)"
    if r > MAX_RISK_ATR * a:
        return False, f"structure_too_far ({r / a:.1f} M15 ATR)"
    return True, r


_cache = {}


def _bars(mt5, symbol, tf, count):
    r = mt5.copy_rates_from_pos(symbol, tf, 1, count)  # start at 1: closed bars only
    if r is None or len(r) < 30:
        return None
    return [float(x["high"]) for x in r], [float(x["low"]) for x in r], [float(x["close"]) for x in r]


def trends_for(mt5, symbol):
    """(h1, h4) structure trends, cached CACHE_S seconds. Unreadable is None."""
    hit = _cache.get(symbol)
    now = time.time()
    if hit and now - hit[0] < CACHE_S:
        return hit[1], hit[2]
    out = []
    for tf, cnt in ((mt5.TIMEFRAME_H1, H1_BARS), (mt5.TIMEFRAME_H4, H4_BARS)):
        try:
            b = _bars(mt5, symbol, tf, cnt)
        except Exception:
            b = None
        out.append(None if b is None else trend_now(*b))
    _cache[symbol] = (now, out[0], out[1])
    return out[0], out[1]


def live_verdict(mt5, symbol, side):
    """Side filter on live MT5 data: (allowed, reason)."""
    h1, h4 = trends_for(mt5, symbol)
    return side_verdict(side, h1, h4)


def live_stop(mt5, symbol, side, price):
    """Structure stop on live MT5 data: (ok, info_or_reason). info = {stop, how, atr15, risk}."""
    if not STOP_ENABLED:
        return True, None
    try:
        m15 = _bars(mt5, symbol, mt5.TIMEFRAME_M15, M15_BARS)
        m1 = _bars(mt5, symbol, mt5.TIMEFRAME_M1, max(M1_STOP_BARS, 30))  # _bars needs 30+
    except Exception:
        m15 = m1 = None
    if m15 is None or m1 is None:
        return False, "structure_stop_unknown (no bars)"
    lv = stop_level(side, m15[0], m15[1], m15[2], m1[0], m1[1])
    if lv is None:
        return False, "structure_stop_unknown (no leg or swing)"
    ok, r = risk_ok(side, price, lv["stop"], lv["atr15"])
    if not ok:
        return False, r
    lv["risk"] = r
    return True, lv


def _selftest():
    # clean zigzag uptrend: up 10, down 4
    path = [100.0]
    for _ in range(30):
        for _ in range(10):
            path.append(path[-1] + 1)
        for _ in range(4):
            path.append(path[-1] - 1)
    cl = np.array(path)
    hi, lo = cl + 0.2, cl - 0.2
    up = trend_now(hi, lo, cl)
    dn = trend_now(-lo, -hi, -cl)
    assert up == 1 and dn == -1, (up, dn)
    assert side_verdict("BUY", 1, 1)[0]
    assert side_verdict("SELL", -1, -1)[0]
    for h1, h4 in ((1, 0), (0, 1), (1, -1), (-1, -1), (0, 0), (None, 1), (1, None)):
        assert not side_verdict("BUY", h1, h4)[0], (h1, h4)
    assert not side_verdict("SELL", 1, 1)[0]
    assert not side_verdict("HOLD", 1, 1)[0]
    assert trend_now([1.0] * 5, [1.0] * 5, [1.0] * 5) is None
    # structure stop sits below price for a BUY, above for a SELL
    lv = stop_level("BUY", hi, lo, cl, hi[-12:], lo[-12:])
    assert lv is not None and lv["stop"] < cl[-1], lv
    lv_s = stop_level("SELL", -lo, -hi, -cl, (-lo)[-12:], (-hi)[-12:])
    assert lv_s is not None and lv_s["stop"] > -cl[-1], lv_s
    # it is never tighter than the last 10 M1 bars
    assert lv["stop"] <= lo[-10:].min()
    # risk bounds
    assert risk_ok("BUY", 100.0, 99.0, 1.0) == (True, 1.0)
    assert not risk_ok("BUY", 100.0, 100.5, 1.0)[0]          # price beyond structure
    assert not risk_ok("BUY", 100.0, 99.95, 1.0)[0]          # too close
    assert not risk_ok("BUY", 100.0, 95.0, 1.0)[0]           # too far
    assert risk_ok("SELL", 100.0, 101.0, 1.0) == (True, 1.0)
    # no lookahead: dropping later bars never changes an earlier verdict
    for cut in range(60, len(cl), 25):
        assert trend_now(hi[:cut], lo[:cut], cl[:cut]) == int(cf.structure_series(hi, lo, cl)[cut - 1])
    print("STRUCTURE_SIDE_OK")


if __name__ == "__main__":
    _selftest()
