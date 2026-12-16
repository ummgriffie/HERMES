"""HERMES Confluence strategy: the video rules turned into code, plus Fibonacci math.

Pure functions on COMPLETED bars. Places no orders.

  1. Trend = swing structure, not a moving average.
     Swing high/low = 3-bar fractal, known only K bars after it prints.
     Up = higher high + higher low.  Down = lower high + lower low.
     A close through the last opposing swing voids the trend (break of structure).
     Anything else is range/balance -> 0 (videos: do not trade balance).
  2. Location = Fibonacci retracement of the latest confirmed M15 impulse leg
     (leg >= MIN_LEG_ATR x M15 ATR). Pocket 0.382-0.786; a close beyond 0.786 kills the setup.
  3. Zone confluence = an older swing level (old resistance -> support, or the reverse)
     sitting inside the 0.382-0.786 band (S/R flip, the videos' "repeated level").
  4. Trigger = 1 minute micro structure break (close beyond the last 5 M1 bars) after the pocket is touched.
  5. Stop beyond the last 10 M1 bars (be wrong fast). Targets: the leg end (fib 0),
     the 1.618 extension, or break-even + trail at half the open gain (video 2's runner rule).
"""
import numpy as np

K_SWING = 3
MIN_LEG_ATR = 1.5
MAX_LEG_AGE = 48          # M15 bars a leg stays tradable (12 hours)
FIB_TOUCH = 0.382
FIB_KILL = 0.786
FIB_EXT = 1.618


def swing_flags(hi, lo, k=K_SWING):
    hi = np.asarray(hi, float)
    lo = np.asarray(lo, float)
    n = len(hi)
    sh = np.zeros(n, bool)
    sl = np.zeros(n, bool)
    for j in range(k, n - k):
        if hi[j] > hi[j - k:j].max() and hi[j] >= hi[j + 1:j + k + 1].max():
            sh[j] = True
        if lo[j] < lo[j - k:j].min() and lo[j] <= lo[j + 1:j + k + 1].min():
            sl[j] = True
    return sh, sl


def structure_series(hi, lo, cl, k=K_SWING):
    """Trend per bar, known at that bar's close: 1 up, -1 down, 0 range."""
    hi = np.asarray(hi, float)
    lo = np.asarray(lo, float)
    cl = np.asarray(cl, float)
    sh, sl = swing_flags(hi, lo, k)
    n = len(cl)
    out = np.zeros(n, int)
    H, L = [], []
    for b in range(n):
        j = b - k
        if j >= 0:
            if sh[j]:
                H = (H + [hi[j]])[-2:]
            if sl[j]:
                L = (L + [lo[j]])[-2:]
        tr = 0
        if len(H) == 2 and len(L) == 2:
            if H[1] > H[0] and L[1] > L[0]:
                tr = 1
            elif H[1] < H[0] and L[1] < L[0]:
                tr = -1
        if tr == 1 and cl[b] < L[-1]:
            tr = 0
        elif tr == -1 and cl[b] > H[-1]:
            tr = 0
        out[b] = tr
    return out


def leg_state(hi, lo, cl, atr, k=K_SWING, min_leg_atr=MIN_LEG_ATR, max_age=MAX_LEG_AGE):
    """Per bar (known at its close): the live long and short impulse legs.

    Long leg  : origin = lowest low from the swing low before the latest swing high, end = that swing high.
    Short leg : origin = highest high from the swing high before the latest swing low, end = that swing low.
    Returns dict of arrays: L_id, L_end, L_org, L_conf, S_id, S_end, S_org, S_conf (id -1 = none).
    """
    hi = np.asarray(hi, float)
    lo = np.asarray(lo, float)
    cl = np.asarray(cl, float)
    atr = np.asarray(atr, float)
    sh, sl = swing_flags(hi, lo, k)
    n = len(cl)
    o = {key: np.full(n, -1 if key.endswith("_id") else np.nan) for key in
         ("L_id", "L_end", "L_org", "S_id", "S_end", "S_org")}
    o["L_id"] = o["L_id"].astype(int)
    o["S_id"] = o["S_id"].astype(int)
    o["L_conf"] = np.zeros(n, bool)
    o["S_conf"] = np.zeros(n, bool)
    SH, SL = [], []
    for b in range(n):
        j = b - k
        if j >= 0:
            if sh[j]:
                SH = (SH + [(j, hi[j])])[-40:]
            if sl[j]:
                SL = (SL + [(j, lo[j])])[-40:]
        a = atr[b]
        if not a > 0:
            continue
        # long leg
        if SH:
            hj, hp = SH[-1]
            prev = next((s for s in reversed(SL) if s[0] < hj), None)
            if prev is not None and b - hj <= max_age:
                org = lo[prev[0]:hj + 1].min()
                leg = hp - org
                after = slice(hj + 1, b + 1)
                ok = leg >= min_leg_atr * a
                if ok and b > hj:
                    ok = hi[after].max() <= hp and cl[after].min() > hp - FIB_KILL * leg
                if ok:
                    o["L_id"][b], o["L_end"][b], o["L_org"][b] = hj, hp, org
                    band_lo, band_hi = hp - FIB_KILL * leg, hp - FIB_TOUCH * leg
                    o["L_conf"][b] = any(band_lo <= p <= band_hi for (ix, p) in SH[:-1] if ix < prev[0])
        # short leg
        if SL:
            lj, lp = SL[-1]
            prev = next((s for s in reversed(SH) if s[0] < lj), None)
            if prev is not None and b - lj <= max_age:
                org = hi[prev[0]:lj + 1].max()
                leg = org - lp
                after = slice(lj + 1, b + 1)
                ok = leg >= min_leg_atr * a
                if ok and b > lj:
                    ok = lo[after].min() >= lp and cl[after].max() < lp + FIB_KILL * leg
                if ok:
                    o["S_id"][b], o["S_end"][b], o["S_org"][b] = lj, lp, org
                    band_lo, band_hi = lp + FIB_TOUCH * leg, lp + FIB_KILL * leg
                    o["S_conf"][b] = any(band_lo <= p <= band_hi for (ix, p) in SL[:-1] if ix < prev[0])
    return o


def retrace(side, end, org, price):
    """Fraction of the leg given back at `price` (0 = leg end, 1 = origin)."""
    leg = abs(end - org)
    if not leg > 0:
        return np.nan
    return (end - price) / leg if side == 1 else (price - end) / leg


def _selftest():
    rng = np.random.default_rng(7)
    # clean zigzag uptrend: up 10, down 4, repeated
    path = [100.0]
    for _ in range(12):
        for _ in range(10):
            path.append(path[-1] + 1)
        for _ in range(4):
            path.append(path[-1] - 1)
    cl = np.array(path)
    hi, lo = cl + 0.2, cl - 0.2
    st = structure_series(hi, lo, cl)
    assert st[-1] == 1, st[-20:]
    st_dn = structure_series(-lo, -hi, -cl)
    assert st_dn[-1] == -1, st_dn[-20:]
    # flat noise has no trend most of the time
    noise = 100 + rng.normal(0, 0.3, 400).cumsum() * 0.05
    sn = structure_series(noise + 0.1, noise - 0.1, noise)
    assert (sn != 0).mean() < 0.9
    atr = np.full(len(cl), 1.0)
    legs = leg_state(hi, lo, cl, atr)
    assert (legs["L_id"] >= 0).any(), "no long leg found in uptrend"
    # no lookahead: state at bar b must not change when later bars are added
    cut = len(cl) - 15
    a1 = structure_series(hi[:cut], lo[:cut], cl[:cut])
    assert (a1 == st[:cut]).all(), "structure looks ahead"
    l1 = leg_state(hi[:cut], lo[:cut], cl[:cut], atr[:cut])
    assert (l1["L_id"] == legs["L_id"][:cut]).all(), "legs look ahead"
    assert abs(retrace(1, 110, 100, 105) - 0.5) < 1e-9
    assert abs(retrace(-1, 100, 110, 105) - 0.5) < 1e-9
    print("CONFLUENCE_OK")


if __name__ == "__main__":
    _selftest()
