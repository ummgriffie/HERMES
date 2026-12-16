"""MA cross entry rules for HERMES: 9/21 EMA (short-term momentum) and 50/100 MA (medium-term trend).

Pure functions on CLOSED bars (numpy arrays, oldest first, last element = last completed bar).
No MT5 calls, no orders. hermes.py / speed_mode.py can call verdict() the same way they call range_gate.

9/21 EMA rules (from the Commander's brief and the 9/21 video):
  * Long: 9 EMA crosses above 21 EMA on a completed candle. Short: mirror.
  * Do not chase: the cross is a direction signal. Entry waits for separation, or a pullback to the 9 EMA with a
    bullish (bearish) candle confirmation (the video's "bear flag into the 9 EMA, next candle makes a new low").
  * Chop filters (video: "if the EMAs look like poo poo, price action is also poo poo"):
      - EMAs must be separated by at least SEP_ATR x ATR
      - 21 EMA must not be flat (slope over SLOPE_BARS >= SLOPE_ATR x ATR, in the trade direction)
      - at most MAX_CROSSES crosses in the last CHOP_BARS bars (tangled EMAs = chop)
      - ADX >= ADX_MIN, RSI on the right side of 50
      - 50/100 MA state agrees with the trade (higher trend check)
50/100 MA rules: SMA50 crosses SMA100 (golden/death cross) within the last CROSS50_WITHIN bars, price on the right
  side of both, SMA50 sloping with the trade, ADX >= ADX_MIN.
Stops: swing stop (recent swing low/high, plus a small ATR buffer) or ATR_STOP x ATR, whichever is farther. The stop is
  returned for sizing/vetoes only; HERMES keeps its profit-only rule and never places a loss stop.
GATE_ENABLED stays False until the Commander turns it on.
"""
import numpy as np

GATE_ENABLED = False

FAST, SLOW = 9, 21
MA_FAST, MA_SLOW = 50, 100
SEP_ATR = 0.25
SLOPE_BARS, SLOPE_ATR = 5, 0.10
CHOP_BARS, MAX_CROSSES = 30, 2
ADX_MIN = 20.0
CROSS921_WITHIN = 6
CROSS50_WITHIN = 20
ATR_STOP = 1.5
SWING_BARS = 10
MIN_BARS = 130


def ema(x, n):
    x = np.asarray(x, dtype=float)
    k = 2.0 / (n + 1)
    out = np.empty_like(x)
    out[0] = x[0]
    for i in range(1, len(x)):
        out[i] = x[i] * k + out[i - 1] * (1 - k)
    return out


def sma(x, n):
    x = np.asarray(x, dtype=float)
    out = np.full_like(x, np.nan)
    if len(x) >= n:
        cs = np.cumsum(np.insert(x, 0, 0.0))
        out[n - 1:] = (cs[n:] - cs[:-n]) / n
    return out


def _wilder(x, n):
    x = np.asarray(x, dtype=float)
    out = np.full_like(x, np.nan)
    if len(x) <= n:
        return out
    out[n] = np.nanmean(x[1:n + 1])
    for i in range(n + 1, len(x)):
        out[i] = (out[i - 1] * (n - 1) + x[i]) / n
    return out


def true_range(h, l, c):
    pc = np.roll(c, 1)
    tr = np.maximum(h - l, np.maximum(np.abs(h - pc), np.abs(l - pc)))
    tr[0] = h[0] - l[0]
    return tr


def atr(h, l, c, n=14):
    return _wilder(true_range(h, l, c), n)


def adx(h, l, c, n=14):
    up = np.diff(h, prepend=h[0])
    dn = -np.diff(l, prepend=l[0])
    pdm = np.where((up > dn) & (up > 0), up, 0.0)
    mdm = np.where((dn > up) & (dn > 0), dn, 0.0)
    a = _wilder(true_range(h, l, c), n)
    with np.errstate(divide="ignore", invalid="ignore"):
        pdi = 100 * _wilder(pdm, n) / a
        mdi = 100 * _wilder(mdm, n) / a
        dx = 100 * np.abs(pdi - mdi) / (pdi + mdi)
    dx = np.nan_to_num(dx, nan=0.0)
    out = np.full_like(dx, np.nan)
    if len(dx) > 2 * n:
        out[2 * n] = dx[n + 1:2 * n + 1].mean()
        for i in range(2 * n + 1, len(dx)):
            out[i] = (out[i - 1] * (n - 1) + dx[i]) / n
    return out


def rsi(c, n=14):
    c = np.asarray(c, dtype=float)
    d = np.diff(c, prepend=c[0])
    g = _wilder(np.where(d > 0, d, 0.0), n)
    ls = _wilder(np.where(d < 0, -d, 0.0), n)
    with np.errstate(divide="ignore", invalid="ignore"):
        rs = g / ls
        out = 100 - 100 / (1 + rs)
    out = np.where(ls == 0, 100.0, out)
    return out


def indicators(o, h, l, c):
    o, h, l, c = (np.asarray(v, dtype=float) for v in (o, h, l, c))
    e9, e21 = ema(c, FAST), ema(c, SLOW)
    s50, s100 = sma(c, MA_FAST), sma(c, MA_SLOW)
    return dict(o=o, h=h, l=l, c=c, e9=e9, e21=e21, s50=s50, s100=s100,
                atr=atr(h, l, c), adx=adx(h, l, c), rsi=rsi(c))


def _cross_up(a, b):
    out = np.zeros(len(a), dtype=bool)
    out[1:] = (a[1:] > b[1:]) & (a[:-1] <= b[:-1])
    return out


def _cross_dn(a, b):
    out = np.zeros(len(a), dtype=bool)
    out[1:] = (a[1:] < b[1:]) & (a[:-1] >= b[:-1])
    return out


def _recent(flags, within):
    """True at i when flags was True on any of the bars i-within+1 .. i."""
    cs = np.cumsum(flags.astype(int))
    prev = np.concatenate([np.zeros(within, dtype=int), cs[:-within]]) if within < len(cs) else np.zeros(len(cs), dtype=int)
    return (cs - prev) > 0


def signals(ind):
    """Boolean arrays per bar. A True at bar i means the rule is satisfied once bar i has CLOSED."""
    c, h, l, o = ind["c"], ind["h"], ind["l"], ind["o"]
    e9, e21, s50, s100 = ind["e9"], ind["e21"], ind["s50"], ind["s100"]
    a = ind["atr"]
    n = len(c)
    xu, xd = _cross_up(e9, e21), _cross_dn(e9, e21)
    any_x = xu | xd
    chop_ok = np.zeros(n, dtype=bool)
    cs = np.cumsum(any_x.astype(int))
    if n > CHOP_BARS:
        chop_ok[CHOP_BARS:] = (cs[CHOP_BARS:] - cs[:-CHOP_BARS]) <= MAX_CROSSES
    slope = np.zeros(n)
    slope[SLOPE_BARS:] = e21[SLOPE_BARS:] - e21[:-SLOPE_BARS]
    with np.errstate(invalid="ignore", divide="ignore"):
        sep = np.abs(e9 - e21) / a
        slope_n = slope / a
    ok = ~np.isnan(a) & ~np.isnan(s100) & ~np.isnan(ind["adx"]) & (a > 0)
    trend_up = s50 > s100
    trend_dn = s50 < s100
    adx_ok = ind["adx"] >= ADX_MIN
    sep_ok = sep >= SEP_ATR
    out = {}
    # 9/21 raw cross, nothing else
    out["X921_RAW_BUY"] = xu & ok
    out["X921_RAW_SELL"] = xd & ok
    # 9/21 filtered: recent cross, separated, not flat, not tangled, ADX, RSI, 50/100 agrees
    rec_u, rec_d = _recent(xu, CROSS921_WITHIN), _recent(xd, CROSS921_WITHIN)
    base = ok & chop_ok & adx_ok & sep_ok
    out["X921_FILT_BUY"] = base & rec_u & (e9 > e21) & (slope_n >= SLOPE_ATR) & (ind["rsi"] > 50) & trend_up & (c > e21)
    out["X921_FILT_SELL"] = base & rec_d & (e9 < e21) & (slope_n <= -SLOPE_ATR) & (ind["rsi"] < 50) & trend_dn & (c < e21)
    # 9/21 pullback: trend state is up, the bar dipped to the 9 EMA and closed back above it on a bullish candle
    st_u = _recent(xu, 40) & (e9 > e21)
    st_d = _recent(xd, 40) & (e9 < e21)
    out["X921_PULL_BUY"] = base & st_u & (l <= e9) & (c > e9) & (c > o) & (slope_n >= SLOPE_ATR) & (ind["rsi"] > 50) & trend_up
    out["X921_PULL_SELL"] = base & st_d & (h >= e9) & (c < e9) & (c < o) & (slope_n <= -SLOPE_ATR) & (ind["rsi"] < 50) & trend_dn
    # 50/100 MA
    gu, gd = _cross_up(s50, s100), _cross_dn(s50, s100)
    out["X50100_RAW_BUY"] = gu & ok
    out["X50100_RAW_SELL"] = gd & ok
    s50sl = np.zeros(n)
    s50sl[SLOPE_BARS:] = s50[SLOPE_BARS:] - s50[:-SLOPE_BARS]
    out["X50100_FILT_BUY"] = ok & adx_ok & _recent(gu, CROSS50_WITHIN) & trend_up & (c > s50) & (s50sl > 0)
    out["X50100_FILT_SELL"] = ok & adx_ok & _recent(gd, CROSS50_WITHIN) & trend_dn & (c < s50) & (s50sl < 0)
    out["_xu"], out["_xd"] = xu, xd
    return out


def stop_distance(side, ind, i=-1):
    """Price distance for the stop: the farther of the swing stop and ATR_STOP x ATR."""
    h, l, c, a = ind["h"], ind["l"], ind["c"], ind["atr"]
    i = i % len(c)
    lo = max(0, i - SWING_BARS + 1)
    atr_d = ATR_STOP * a[i]
    if side == "BUY":
        swing = c[i] - (l[lo:i + 1].min() - 0.25 * a[i])
    else:
        swing = (h[lo:i + 1].max() + 0.25 * a[i]) - c[i]
    return float(max(atr_d, swing))


def verdict(side, o, h, l, c, rule="X921_FILT"):
    """(ok, why) for the LAST completed bar. side is BUY or SELL; rule names a family from signals()."""
    if not GATE_ENABLED:
        return True, "ma_cross off"
    if len(c) < MIN_BARS:
        return False, "ma_cross: not enough bars"
    ind = indicators(o, h, l, c)
    sig = signals(ind)
    key = "%s_%s" % (rule, side.upper())
    if key not in sig:
        return False, "ma_cross: unknown rule " + key
    if bool(sig[key][-1]):
        return True, "ma_cross %s" % key
    return False, "ma_cross: no %s (chop or no cross)" % key


TREND_VETO_ENABLED = True   # veto only: never adds an entry, only refuses one against the 50/100 trend
TREND_MIN_BARS = 105


def trend_veto(side, c):
    """(ok, why) for a bot entry. c = closed higher-timeframe closes (M15), oldest first.
    Refuses a BUY while the 50 MA is under the 100 MA and price is under the 50 (and the mirror for a SELL).
    Missing or short data passes (fail open) so a data gap can never stop the bot; the reason says so."""
    if not TREND_VETO_ENABLED:
        return True, "trend veto off"
    c = np.asarray(c, dtype=float)
    if len(c) < TREND_MIN_BARS or np.isnan(c).any():
        return True, "trend veto: not enough M15 bars (passed)"
    s50 = float(c[-50:].mean())
    s100 = float(c[-100:].mean())
    px = float(c[-1])
    side = side.upper()
    if side == "BUY" and s50 < s100 and px < s50:
        return False, "M15 50/100 trend is DOWN (50MA %.5f < 100MA %.5f, price under 50)" % (s50, s100)
    if side == "SELL" and s50 > s100 and px > s50:
        return False, "M15 50/100 trend is UP (50MA %.5f > 100MA %.5f, price over 50)" % (s50, s100)
    return True, "M15 50/100 trend agrees or is mixed"


def _selftest():
    rng = np.random.default_rng(7)
    # clean uptrend after a flat start: filtered BUY must appear, filtered SELL must not
    n = 400
    steps = np.concatenate([np.full(250, 0.08), np.full(20, -0.12), np.full(n - 270, 0.08)])
    c = 100 + np.cumsum(steps) + rng.normal(0, 0.05, n)
    o = np.roll(c, 1)
    o[0] = c[0]
    h = np.maximum(o, c) + 0.04
    l = np.minimum(o, c) - 0.04
    ind = indicators(o, h, l, c)
    sg = signals(ind)
    assert sg["X921_FILT_BUY"].any() or sg["X921_PULL_BUY"].any(), "no filtered buy in uptrend"
    assert not sg["X921_FILT_SELL"].any(), "filtered sell in uptrend"
    assert sg["X921_RAW_BUY"].any(), "raw cross missing"
    # pure chop: filters must refuse far more than the raw cross
    t = np.arange(n)
    cc = 100 + 0.3 * np.sin(t / 3.0) + rng.normal(0, 0.05, n)
    oo = np.roll(cc, 1)
    oo[0] = cc[0]
    hh = np.maximum(oo, cc) + 0.04
    ll = np.minimum(oo, cc) - 0.04
    ic = indicators(oo, hh, ll, cc)
    sc = signals(ic)
    raw = int(sc["X921_RAW_BUY"].sum() + sc["X921_RAW_SELL"].sum())
    filt = int(sc["X921_FILT_BUY"].sum() + sc["X921_FILT_SELL"].sum())
    assert raw > 5, "chop series should cross a lot"
    assert filt <= max(1, raw // 4), "filters let chop through (%d of %d)" % (filt, raw)
    # no look-ahead: a signal on bar i must not change when later bars are appended
    cut = 300
    a1 = signals(indicators(o[:cut], h[:cut], l[:cut], c[:cut]))
    for k in ("X921_RAW_BUY", "X921_FILT_BUY", "X921_PULL_BUY", "X50100_RAW_BUY"):
        assert (a1[k][:cut - 1] == sg[k][:cut - 1]).all(), "look-ahead in " + k
    # stop is positive and at least ATR_STOP x ATR
    assert stop_distance("BUY", ind) >= ATR_STOP * ind["atr"][-1] - 1e-9
    # gate off passes, gate on with too few bars refuses
    assert verdict("BUY", o, h, l, c)[0] is True
    globals()["GATE_ENABLED"] = True
    assert verdict("BUY", o[:50], h[:50], l[:50], c[:50])[0] is False
    globals()["GATE_ENABLED"] = False
    dn = np.linspace(110, 100, 130)
    up = np.linspace(100, 110, 130)
    assert trend_veto("BUY", dn)[0] is False and trend_veto("SELL", dn)[0] is True
    assert trend_veto("SELL", up)[0] is False and trend_veto("BUY", up)[0] is True
    assert trend_veto("BUY", dn[:50])[0] is True
    print("MA_CROSS_OK raw=%d filt=%d" % (raw, filt))


if __name__ == "__main__":
    _selftest()
