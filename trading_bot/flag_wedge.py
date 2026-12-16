"""Bull and bear flags, and rising and falling wedges, on completed bars.

Places no orders. A signal at bar i uses only bars up to and including i.

Flag (textbook continuation)
  Pole: 8 bars, net move at least 2 ATR, most closes in that direction,
  and the extreme sits at the end of the pole.
  Flag: the next 8 bars give back 12% to 50% of the pole and do not
  already break it. The pause is not a new impulse.
  Entry bar: a close through the flag, in the pole's direction, that has
  not already run 0.5 ATR past the flag.

Wedge
  Two confirmed swing highs and two confirmed swing lows inside the last
  36 bars. A swing is known only 2 bars after it prints.
  Rising: both lines slope up and converge. Textbook trade is the break down.
  Falling: both lines slope down and converge. Textbook trade is the break up.
  The prior close is still inside the lines. This bar closes outside.

The loose flag (6-bar pole, 10-bar flag, 1.5 ATR, retrace to 62%) is a
pre-declared sensitivity, not a setting chosen after the replay.
"""
import numpy as np

POLE = 8
FLAG = 8
RETRACE = (0.12, 0.50)
MIN_POLE_ATR = 2.0
LOOSE = dict(pole=6, flag=10, retrace=(0.12, 0.62), min_pole_atr=1.5)
WEDGE_K = 2
WEDGE_WINDOW = 36


def _atr(h, l, c, n=14):
    h = np.asarray(h, float)
    l = np.asarray(l, float)
    c = np.asarray(c, float)
    pc = np.r_[c[0], c[:-1]]
    tr = np.maximum(h - l, np.maximum(np.abs(h - pc), np.abs(l - pc)))
    out = np.full(len(c), np.nan)
    if len(c) < n:
        return out
    cs = np.cumsum(tr)
    out[n - 1:] = (cs[n - 1:] - np.r_[0.0, cs[:-n]]) / n
    return out


def flag_breaks(o, h, l, c, atr=None, pole=POLE, flag=FLAG, retrace=RETRACE,
                min_pole_atr=MIN_POLE_ATR, efficiency=0.45, shape="strict",
                max_flag=0.55):
    """Breaks of a bull or bear flag. Each item is i, side, stop, height, name."""
    o = np.asarray(o, float)
    h = np.asarray(h, float)
    l = np.asarray(l, float)
    c = np.asarray(c, float)
    n = len(c)
    if atr is None:
        atr = _atr(h, l, c)
    else:
        atr = np.asarray(atr, float)
    lo_r, hi_r = retrace
    out = []
    last = -10 ** 9
    start = pole + flag
    for i in range(start, n):
        if i - last < flag:
            continue
        a = atr[i - 1]
        if not np.isfinite(a) or a <= 0:
            continue
        f0, f1 = i - flag, i
        p0, p1 = f0 - pole, f0
        pole_net = c[p1 - 1] - c[p0]
        ranges = float((h[p0:p1] - l[p0:p1]).sum())
        if ranges <= 0 or abs(pole_net) < min_pole_atr * a:
            continue
        if abs(pole_net) / ranges < efficiency:
            continue
        side = 1 if pole_net > 0 else -1
        steps = np.sign(c[p0 + 1:p1] - c[p0:p1 - 1])
        if (steps == side).mean() < 0.60:
            continue
        hi_at = int(np.argmax(h[p0:p1]))
        lo_at = int(np.argmin(l[p0:p1]))
        if shape == "strict":
            bull_ok = hi_at >= pole - 3 and lo_at <= 3
            bear_ok = lo_at >= pole - 3 and hi_at <= 3
        else:
            bull_ok = hi_at >= pole // 2 and lo_at <= pole // 2
            bear_ok = lo_at >= pole // 2 and hi_at <= pole // 2
        if side == 1 and not bull_ok:
            continue
        if side == -1 and not bear_ok:
            continue
        pole_high = float(h[p0:p1].max())
        pole_low = float(l[p0:p1].min())
        height = pole_high - pole_low
        if height <= 0:
            continue
        fh = float(h[f0:f1].max())
        fl = float(l[f0:f1].min())
        if (fh - fl) > max_flag * abs(pole_net):
            continue
        flag_net = c[f1 - 1] - c[f0]
        if side == 1:
            given = (pole_high - fl) / height
            if not (lo_r <= given <= hi_r):
                continue
            if fh > pole_high or flag_net > 0.15 * abs(pole_net):
                continue
            if c[i] <= fh or c[i] <= o[i] or c[i] > fh + 0.5 * a:
                continue
            stop = fl - 0.1 * a
            name = "bull_flag"
        else:
            given = (fh - pole_low) / height
            if not (lo_r <= given <= hi_r):
                continue
            if fl < pole_low or flag_net < -0.15 * abs(pole_net):
                continue
            if c[i] >= fl or c[i] >= o[i] or c[i] < fl - 0.5 * a:
                continue
            stop = fh + 0.1 * a
            name = "bear_flag"
        out.append(dict(i=i, side=side, stop=float(stop), height=float(abs(pole_net)), name=name))
        last = i
    return out


def chart_flags(o, h, l, c, atr=None):
    """Flag scan a person could mark: pole and flag of 5, 8 or 12 bars.

    One break per bar, the largest pole. This was set before its replay.
    """
    best = {}
    for pole in (5, 8, 12):
        for flag in (5, 8, 12):
            for sig in flag_breaks(o, h, l, c, atr, pole=pole, flag=flag,
                                   retrace=(0.10, 0.55), min_pole_atr=1.5,
                                   efficiency=0.35, shape="half", max_flag=0.65):
                cur = best.get(sig["i"])
                if cur is None or sig["height"] > cur["height"]:
                    best[sig["i"]] = sig
    kept, last = [], -10 ** 9
    for i in sorted(best):
        if i - last < 5:
            continue
        kept.append(best[i])
        last = i
    return kept


def _line(x1, y1, x2, y2, x):
    return y1 + (y2 - y1) * ((x - x1) / (x2 - x1))


def wedge_breaks(o, h, l, c, atr=None, k=WEDGE_K, window=WEDGE_WINDOW):
    """Breaks of rising and falling wedges, textbook side and with-slope side."""
    o = np.asarray(o, float)
    h = np.asarray(h, float)
    l = np.asarray(l, float)
    c = np.asarray(c, float)
    n = len(c)
    if atr is None:
        atr = _atr(h, l, c)
    else:
        atr = np.asarray(atr, float)
    ph, pl = [], []
    for j in range(k, n - k):
        if h[j] > h[j - k:j].max() and h[j] >= h[j + 1:j + k + 1].max():
            ph.append(j)
        if l[j] < l[j - k:j].min() and l[j] <= l[j + 1:j + k + 1].min():
            pl.append(j)
    ph = np.asarray(ph, int)
    pl = np.asarray(pl, int)
    out = []
    last = {}
    for i in range(window, n):
        a = atr[i - 1]
        if not np.isfinite(a) or a <= 0 or len(ph) < 2 or len(pl) < 2:
            continue
        hi_end = int(np.searchsorted(ph, i - k, side="right"))
        lo_end = int(np.searchsorted(pl, i - k, side="right"))
        hi_ix = ph[max(0, hi_end - 3):hi_end]
        lo_ix = pl[max(0, lo_end - 3):lo_end]
        hi_ix = hi_ix[hi_ix >= i - window]
        lo_ix = lo_ix[lo_ix >= i - window]
        if len(hi_ix) < 2 or len(lo_ix) < 2:
            continue
        hx1, hx2 = int(hi_ix[-2]), int(hi_ix[-1])
        lx1, lx2 = int(lo_ix[-2]), int(lo_ix[-1])
        if hx2 - hx1 < 6 or lx2 - lx1 < 6:
            continue
        order = sorted([(hx1, "H"), (hx2, "H"), (lx1, "L"), (lx2, "L")])
        switches = sum(order[t][1] != order[t - 1][1] for t in range(1, 4))
        if switches < 2:
            continue
        up_i = _line(hx1, h[hx1], hx2, h[hx2], i)
        dn_i = _line(lx1, l[lx1], lx2, l[lx2], i)
        up_p = _line(hx1, h[hx1], hx2, h[hx2], i - 1)
        dn_p = _line(lx1, l[lx1], lx2, l[lx2], i - 1)
        if not up_i > dn_i:
            continue
        start = min(hx1, lx1)
        up_s = _line(hx1, h[hx1], hx2, h[hx2], start)
        dn_s = _line(lx1, l[lx1], lx2, l[lx2], start)
        width_s = up_s - dn_s
        width_i = up_i - dn_i
        if width_s < 1.0 * a or width_i < 0.25 * a or width_i > width_s * 0.75:
            continue
        sh = (h[hx2] - h[hx1]) / (hx2 - hx1)
        sl = (l[lx2] - l[lx1]) / (lx2 - lx1)
        span = max(i - start, 1)
        if abs(sh) * span < 0.30 * a and abs(sl) * span < 0.30 * a:
            continue
        if not (dn_p - 0.05 * a <= c[i - 1] <= up_p + 0.05 * a):
            continue
        kind = None
        if sh > 0 and sl > 0 and sl > sh:
            kind = "rise"
        elif sh < 0 and sl < 0 and sh < sl:
            kind = "fall"
        if kind is None:
            continue
        name = side = stop = None
        if kind == "fall" and c[i] > up_i and c[i] > o[i]:
            name, side = "wedge_fall_long", 1
            stop = min(float(l[lx2]), dn_i) - 0.1 * a
        elif kind == "rise" and c[i] < dn_i and c[i] < o[i]:
            name, side = "wedge_rise_short", -1
            stop = max(float(h[hx2]), up_i) + 0.1 * a
        elif kind == "rise" and c[i] > up_i and c[i] > o[i]:
            name, side = "wedge_rise_long", 1
            stop = min(float(l[lx2]), dn_i) - 0.1 * a
        elif kind == "fall" and c[i] < dn_i and c[i] < o[i]:
            name, side = "wedge_fall_short", -1
            stop = max(float(h[hx2]), up_i) + 0.1 * a
        if name is None or i - last.get(name, -10 ** 9) < 8:
            continue
        out.append(dict(i=int(i), side=int(side), stop=float(stop),
                        height=float(width_s), name=name))
        last[name] = i
    return out


def _bull_flag_bars():
    n = 70
    o = np.full(n, 100.0)
    h = np.full(n, 100.2)
    l = np.full(n, 99.8)
    c = np.full(n, 100.0)
    for i, b in enumerate(range(20, 28)):
        c[b] = 100.0 + (i + 1) * 0.8
        o[b] = c[b] - 0.55
        h[b] = c[b] + 0.08
        l[b] = o[b] - 0.08
    for i, b in enumerate(range(28, 36)):
        c[b] = 105.6 - i * 0.12
        o[b] = c[b] + 0.08
        h[b] = max(o[b], c[b]) + 0.06
        l[b] = min(o[b], c[b]) - 0.06
    fh = h[28:36].max()
    c[36] = fh + 0.12
    o[36] = c[36] - 0.10
    h[36] = c[36] + 0.04
    l[36] = o[36] - 0.04
    return o, h, l, c


def _wedge_bars(kind):
    """kind 'fall' builds a falling wedge and an upward break. 'rise' the reverse."""
    n = 80
    o = np.full(n, 100.0)
    c = np.full(n, 100.0)
    h = np.full(n, 100.3)
    l = np.full(n, 99.7)
    if kind == "fall":
        highs = [(12, 112.0), (26, 108.0), (40, 105.0)]
        lows = [(19, 104.0), (33, 102.2), (47, 101.2)]
    else:
        lows = [(12, 100.0), (26, 104.0), (40, 107.0)]
        highs = [(19, 108.0), (33, 110.0), (47, 111.4)]
    for j, px in highs:
        h[j] = px
        c[j] = px - 0.4
        o[j] = px - 0.8
        l[j] = px - 1.1
        for d in (1, 2):
            h[j - d] = min(h[j - d], px - 1.6)
            h[j + d] = min(h[j + d], px - 1.6)
    for j, px in lows:
        l[j] = px
        c[j] = px + 0.4
        o[j] = px + 0.8
        h[j] = min(h[j], px + 1.1)
        for d in (1, 2):
            l[j - d] = max(l[j - d], px + 1.6)
            l[j + d] = max(l[j + d], px + 1.6)
    # Keep non-pivot bars inside the two lines so they do not print extra swings.
    hx = [j for j, _ in highs]
    hy = [px for _, px in highs]
    lx = [j for j, _ in lows]
    ly = [px for _, px in lows]
    for i in range(10, 50):
        if i in hx or i in lx:
            continue
        up = _line(hx[-2], hy[-2], hx[-1], hy[-1], i)
        dn = _line(lx[-2], ly[-2], lx[-1], ly[-1], i)
        mid = (up + dn) / 2
        h[i] = min(h[i], mid + 0.35)
        l[i] = max(l[i], mid - 0.35)
        c[i] = mid
        o[i] = mid
    br = 52
    up = _line(hx[-2], hy[-2], hx[-1], hy[-1], br)
    dn = _line(lx[-2], ly[-2], lx[-1], ly[-1], br)
    if kind == "fall":
        c[br] = up + 0.8
        o[br] = up - 0.3
        h[br] = c[br] + 0.1
        l[br] = o[br] - 0.1
    else:
        c[br] = dn - 0.8
        o[br] = dn + 0.3
        l[br] = c[br] - 0.1
        h[br] = o[br] + 0.1
    c[br - 1] = (up + dn) / 2
    o[br - 1] = c[br - 1]
    return o, h, l, c


def _check():
    o, h, l, c = _bull_flag_bars()
    atr = np.full(len(c), 0.45)
    bull = flag_breaks(o, h, l, c, atr)
    assert any(s["name"] == "bull_flag" and s["i"] == 36 for s in bull), bull
    assert any(s["name"] == "bull_flag" and s["i"] == 36 for s in chart_flags(o, h, l, c, atr))
    assert not flag_breaks(o[:36], h[:36], l[:36], c[:36], atr[:36]), "flag before the break"
    bear = flag_breaks(-o, -l, -h, -c, atr)
    assert any(s["name"] == "bear_flag" for s in bear), bear
    later = flag_breaks(np.r_[o, np.full(20, c[-1])], np.r_[h, np.full(20, h[-1])],
                        np.r_[l, np.full(20, l[-1])], np.r_[c, np.full(20, c[-1])],
                        np.r_[atr, np.full(20, 0.45)])
    assert [s["i"] for s in bull] == [s["i"] for s in later if s["i"] == 36]
    flat = np.full(80, 100.0)
    assert flag_breaks(flat, flat + 0.1, flat - 0.1, flat) == []
    fo, fh, fl, fc = _wedge_bars("fall")
    falls = [s for s in wedge_breaks(fo, fh, fl, fc, np.full(len(fc), 1.2))
             if s["name"] == "wedge_fall_long"]
    assert falls, "falling wedge long not found"
    ro, rh, rl, rc = _wedge_bars("rise")
    rises = [s for s in wedge_breaks(ro, rh, rl, rc, np.full(len(rc), 1.2))
             if s["name"] == "wedge_rise_short"]
    assert rises, "rising wedge short not found"
    assert wedge_breaks(flat, flat + 0.2, flat - 0.2, flat) == []
    print("FLAG_WEDGE_OK")


if __name__ == "__main__":
    _check()
