"""Index entry guard: a trend veto and a loss stop. Places no orders.

Set by the Commander on 2026-12-10 after SPXUSD# 1156215 (SELL 7215.9 at 07:30,
keltner_upper_sell). Every gate passed, there was no loss stop, and the index
rose to 7253.6 over the hour. The trade sat red until the 60-minute rule.

Two rules, indices only (NDXUSD, SPXUSD, DJIUSD). Forex and gold are unchanged.

1. TREND VOTE. The forex veto needs the M15 50 MA over the 100 MA AND price over the
   50 MA. That lags: a fresh rally passes it. For an index, three reads vote on the
   trend: (a) M15 50 MA vs 100 MA, (b) M15 price vs 50 MA, (c) H1 trend. A SELL is
   refused when 2 or more of the 3 point up. A BUY is refused when 2 or more point
   down. Missing data counts as no vote, so a data gap alone never blocks.
2. LOSS STOP. An index entry carries a broker stop worth STOP_USD at its lot. The
   stop only exists on indices. It is replaced by the profit lock once the trade
   is in profit, and the red-stop cleanup in hermes.py leaves it alone.
"""
import numpy as np

ENABLED = True
STOP_USD = 11.0          # 0.1 lot SPX: about 11 index points. The 07:30 trade ended near -$38.
MIN_VOTES = 2
MIN_M15_BARS = 105


def _m15_votes(c):
    """(ma_vote, price_vote): each \"UP\", \"DOWN\", \"FLAT\" or None. c = closed M15 closes, oldest first."""
    try:
        c = np.asarray(c, dtype=float)
    except (TypeError, ValueError):
        return None, None
    if len(c) < MIN_M15_BARS or np.isnan(c).any():
        return None, None
    s50 = float(c[-50:].mean())
    s100 = float(c[-100:].mean())
    px = float(c[-1])
    ma = "UP" if s50 > s100 else "DOWN" if s50 < s100 else "FLAT"
    pv = "UP" if px > s50 else "DOWN" if px < s50 else "FLAT"
    return ma, pv


def trend_verdict(side, m15_closes, h1_trend):
    """(ok, why). h1_trend is \"UP\", \"DOWN\", \"FLAT\" or None (htf_trend.trend_from_closes)."""
    if not ENABLED:
        return True, "index guard off"
    side = str(side).upper()
    if side not in ("BUY", "SELL"):
        return True, "no side"
    against = "UP" if side == "SELL" else "DOWN"
    ma, pv = _m15_votes(m15_closes)
    reads = (("M15 50/100", ma), ("M15 price vs 50", pv), ("H1", h1_trend))
    n = sum(1 for _, v in reads if v == against)
    text = ", ".join(f"{k} {v or 'unknown'}" for k, v in reads)
    if n >= MIN_VOTES:
        return False, f"index trend is {against} ({n} of 3 reads: {text})"
    return True, f"index trend ok ({n} of 3 against: {text})"


def stop_price(side, entry, dist, min_dist):
    """Loss stop price for an index entry, or None when dist is unknown.

    dist is the price distance worth STOP_USD at this lot. min_dist is the broker's
    stop-level gap; the stop is never closer than twice that.
    """
    if not ENABLED:
        return None
    try:
        dist = float(dist)
        entry = float(entry)
    except (TypeError, ValueError):
        return None
    if not dist or dist != dist or dist <= 0:
        return None
    dist = max(dist, 2.0 * float(min_dist or 0.0))
    return entry - dist if str(side).upper() == "BUY" else entry + dist


def is_loss_stop(side, entry, sl):
    """True when sl sits on the loss side of entry (a protective stop, not a profit lock)."""
    if not sl:
        return False
    return sl < entry if str(side).upper() == "BUY" else sl > entry


def _check():
    global ENABLED
    n = 130
    up = np.linspace(100, 110, n)
    dn = np.linspace(110, 100, n)
    # Steady uptrend: all three reads UP. SELL refused, BUY allowed.
    ok, why = trend_verdict("SELL", up, "UP")
    assert ok is False and "3 of 3" in why, why
    assert trend_verdict("BUY", up, "UP")[0] is True
    # Mirror.
    assert trend_verdict("BUY", dn, "DOWN")[0] is False
    assert trend_verdict("SELL", dn, "DOWN")[0] is True
    # Fresh rally the forex veto misses: 50 MA still under the 100 MA, but price is over
    # the 50 and H1 is UP. Two of three: SELL refused.
    fresh = np.concatenate([np.linspace(110, 100, 90), np.linspace(100, 103.5, 40)])
    ma, pv = _m15_votes(fresh)
    assert ma == "DOWN" and pv == "UP", (ma, pv)
    assert trend_verdict("SELL", fresh, "UP")[0] is False
    # Same rally with H1 flat: only one vote, SELL allowed.
    assert trend_verdict("SELL", fresh, "FLAT")[0] is True
    # Missing data: no M15 votes, so a lone H1 vote never blocks.
    assert trend_verdict("SELL", up[:40], None)[0] is True
    assert trend_verdict("SELL", up[:40], "UP")[0] is True
    bad = up.copy()
    bad[5] = np.nan
    assert trend_verdict("SELL", bad, "UP")[0] is True
    # Switch off passes.
    ENABLED = False
    assert trend_verdict("SELL", up, "UP")[0] is True and stop_price("SELL", 7215.9, 11.0, 0.5) is None
    ENABLED = True
    # Stop price: SELL stop above entry, BUY stop below. SPX 0.1 lot, $11 = 11.00 points.
    assert abs(stop_price("SELL", 7215.9, 11.0, 0.5) - 7226.9) < 1e-9
    assert abs(stop_price("BUY", 7215.9, 11.0, 0.5) - 7204.9) < 1e-9
    # Broker stop level wider than the stop: twice the gap wins.
    assert abs(stop_price("SELL", 7215.9, 1.0, 3.0) - 7221.9) < 1e-9
    assert stop_price("SELL", 7215.9, None, 0.5) is None
    assert stop_price("SELL", 7215.9, 0, 0.5) is None
    # Loss stop vs profit lock.
    assert is_loss_stop("SELL", 7215.9, 7226.9) is True
    assert is_loss_stop("SELL", 7215.9, 7210.0) is False
    assert is_loss_stop("BUY", 7215.9, 7204.9) is True
    assert is_loss_stop("BUY", 7215.9, 7220.0) is False
    assert is_loss_stop("BUY", 7215.9, 0.0) is False
    print("INDEX_GUARD_OK")


if __name__ == "__main__":
    _check()
