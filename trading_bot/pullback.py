"""Trend pullback entries for HERMES.

Keltner side only trades the outer fifth of the channel, so most of a trend
is skipped. A pullback is the other way in: price has run at least one ATR
from the midline in a clear trend, dips back to the midline, and a closed
bar rejects it (tags the midline zone, closes back with the trend, momentum
turning). Nothing here relaxes the risk rules. The caller still sends the
entry through placement.placement_ok, so the retest cost cap, the red-book
block and the same-bet block all apply.

Arguments are plain sequences, oldest first. The closed bar is index -2;
index -1 is the forming bar and is not used for the signal.
"""

SLOPE_BARS = 10
LOOKBACK = 15
MIN_SLOPE_ATR = 0.25
EXTENSION_ATR = 1.0
TOUCH_ATR = 0.25


def _num(x):
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return None if x != x else x


def pullback_side(opens, highs, lows, closes, mids, atrs, hists):
    """Return (BUY|SELL|None, reason, extreme).

    extreme is the closed bar's low for a BUY and high for a SELL: the point
    the pullback has to hold. The reason names why there is no entry.
    """
    n = len(closes)
    if min(len(opens), len(highs), len(lows), len(mids), len(atrs), len(hists)) < n:
        return None, "pullback_short_data", None
    if n < SLOPE_BARS + LOOKBACK + 3:
        return None, "pullback_short_data", None
    c = n - 2
    a = _num(atrs[c])
    mid = _num(mids[c])
    mid_old = _num(mids[c - SLOPE_BARS])
    o, h, l, cl = _num(opens[c]), _num(highs[c]), _num(lows[c]), _num(closes[c])
    h1, h0 = _num(hists[c]), _num(hists[c - 1])
    if None in (a, mid, mid_old, o, h, l, cl, h1, h0) or a <= 0:
        return None, "pullback_bad_data", None

    slope = mid - mid_old
    span = range(c - LOOKBACK, c)

    if slope >= MIN_SLOPE_ATR * a:
        ran = any(
            _num(closes[i]) is not None and _num(mids[i]) is not None
            and closes[i] >= mids[i] + EXTENSION_ATR * a
            for i in span
        )
        if not ran:
            return None, "pullback_no_run", None
        if not (l <= mid + TOUCH_ATR * a and cl > mid and cl > o and cl > l):
            return None, "pullback_no_turn", None
        if cl > mid + EXTENSION_ATR * a:
            return None, "pullback_not_pulled_back", None
        if h1 < h0:
            return None, "pullback_momentum", None
        return "BUY", "pullback_buy", l

    if slope <= -MIN_SLOPE_ATR * a:
        ran = any(
            _num(closes[i]) is not None and _num(mids[i]) is not None
            and closes[i] <= mids[i] - EXTENSION_ATR * a
            for i in span
        )
        if not ran:
            return None, "pullback_no_run", None
        if not (h >= mid - TOUCH_ATR * a and cl < mid and cl < o and cl < h):
            return None, "pullback_no_turn", None
        if cl < mid - EXTENSION_ATR * a:
            return None, "pullback_not_pulled_back", None
        if h1 > h0:
            return None, "pullback_momentum", None
        return "SELL", "pullback_sell", h

    return None, "pullback_no_trend", None


def _series(n=40):
    """Uptrend: midline climbs 0.1 a bar, ATR 1.0, closes ran 1.5 ATR above."""
    mids = [100 + 0.1 * i for i in range(n)]
    atrs = [1.0] * n
    closes = [m + 1.5 for m in mids]
    opens = [c - 0.2 for c in closes]
    highs = [c + 0.3 for c in closes]
    lows = [o - 0.3 for o in opens]
    hists = [0.5] * n
    return opens, highs, lows, closes, mids, atrs, hists


def _check():
    # Clean uptrend pullback: closed bar dipped to the midline, closed back up.
    o, h, l, c, m, a, hs = _series()
    k = len(c) - 2
    l[k] = m[k] + 0.1
    o[k] = m[k] + 0.2
    c[k] = m[k] + 0.7
    h[k] = c[k] + 0.2
    hs[k - 1], hs[k] = 0.1, 0.3
    d, why, ext = pullback_side(o, h, l, c, m, a, hs)
    assert (d, why) == ("BUY", "pullback_buy") and abs(ext - l[k]) < 1e-9, (d, why)

    # Closed bar never reached the midline zone: no entry.
    o2, h2, l2, c2, m2, a2, hs2 = _series()
    d, why, _ = pullback_side(o2, h2, l2, c2, m2, a2, hs2)
    assert d is None and why in ("pullback_no_turn", "pullback_not_pulled_back"), why

    # Bar tagged the midline but closed red: the turn has not happened.
    o3, h3, l3, c3, m3, a3, hs3 = _series()
    k = len(c3) - 2
    l3[k], o3[k], c3[k] = m3[k] + 0.1, m3[k] + 0.7, m3[k] + 0.3
    d, why, _ = pullback_side(o3, h3, l3, c3, m3, a3, hs3)
    assert d is None and why == "pullback_no_turn", why

    # Momentum still falling: wait.
    o4, h4, l4, c4, m4, a4, hs4 = _series()
    k = len(c4) - 2
    l4[k], o4[k], c4[k], h4[k] = m4[k] + 0.1, m4[k] + 0.2, m4[k] + 0.7, m4[k] + 0.9
    hs4[k - 1], hs4[k] = 0.5, 0.2
    d, why, _ = pullback_side(o4, h4, l4, c4, m4, a4, hs4)
    assert d is None and why == "pullback_momentum", why

    # Flat midline: no trend, no pullback.
    o5, h5, l5, c5, m5, a5, hs5 = _series()
    m5 = [100.0] * len(m5)
    d, why, _ = pullback_side(o5, h5, l5, c5, m5, a5, hs5)
    assert d is None and why == "pullback_no_trend", why

    # Downtrend mirror: bounce to the midline, closed bar rejects down.
    n = 40
    m6 = [100 - 0.1 * i for i in range(n)]
    a6 = [1.0] * n
    c6 = [x - 1.5 for x in m6]
    o6 = [x + 0.2 for x in c6]
    l6 = [x - 0.3 for x in c6]
    h6 = [x + 0.3 for x in o6]
    hs6 = [-0.5] * n
    k = n - 2
    h6[k] = m6[k] - 0.1
    o6[k] = m6[k] - 0.2
    c6[k] = m6[k] - 0.7
    l6[k] = c6[k] - 0.2
    hs6[k - 1], hs6[k] = -0.1, -0.3
    d, why, ext = pullback_side(o6, h6, l6, c6, m6, a6, hs6)
    assert (d, why) == ("SELL", "pullback_sell") and abs(ext - h6[k]) < 1e-9, (d, why)

    # Short or broken data never raises and never trades.
    assert pullback_side([1], [1], [1], [1], [1], [1], [1])[0] is None
    o7, h7, l7, c7, m7, a7, hs7 = _series()
    a7[len(c7) - 2] = float("nan")
    assert pullback_side(o7, h7, l7, c7, m7, a7, hs7)[0] is None
    print("PULLBACK_OK")


if __name__ == "__main__":
    _check()
