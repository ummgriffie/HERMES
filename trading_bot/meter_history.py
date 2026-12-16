"""Historical rebuild of the currency strength meter on closed M15 history. Replay only: no orders, no MT5.

Same maths as currency_strength.compute for the M15 window (16-bar move, 96 bars of volatility) and the H1
window (12-bar move, 72 bars, the forming hour closes at the signal bar). The M5 window (40% of the live
blend) has no deep history in the replay data, so it is left out and the blend is renormalised over M15 and
H1, which is what compute() itself does when a window has no data. The live fast-window veto and the gold and
index own-hour checks need M5, so they are not applied here.

Gap = what verdict() compares with its floor: base strength minus quote strength for a pair, XAU minus USD for
gold, own strength minus 50 for an index. BUY needs gap >= floor, SELL needs -gap >= floor. NaN = no reading.
"""
import math

import numpy as np

import currency_strength as cs

W_M15 = 0.35
W_H1 = 0.25


def z_m15(c, mv=16, fetch=96):
    n = len(c)
    z = np.full(n, np.nan)
    if n < fetch:
        return z
    lr = np.diff(np.log(c))                       # lr[i] = log(c[i+1] / c[i])
    win = np.lib.stride_tricks.sliding_window_view(lr, fetch - 1)
    sd = win.std(axis=1)                          # bar b uses window j = b - (fetch - 1)
    b = np.arange(fetch - 1, n)
    move = np.log(c[b] / c[b - mv])
    den = sd[b - (fetch - 1)] * math.sqrt(mv)
    zz = np.where(den > 0, move / np.where(den > 0, den, 1.0), 0.0)
    z[b] = np.clip(zz, -cs.Z_CAP, cs.Z_CAP)
    return z


def hour_closes(c, t):
    """(hour index of every bar, close of the last bar in each hour)."""
    hb = t // 3600
    ub, first = np.unique(hb, return_index=True)
    last = np.append(first[1:], len(c)) - 1
    return np.searchsorted(ub, hb), c[last]


def z_h1(c, t, mv=12, fetch=72):
    n = len(c)
    z = np.full(n, np.nan)
    k, hc = hour_closes(c, t)
    r = np.zeros(len(hc))
    r[1:] = np.diff(np.log(hc))
    c1, c2 = np.cumsum(r), np.cumsum(r * r)
    nret = fetch - 1
    b = np.nonzero(k >= nret)[0]
    if len(b) == 0:
        return z
    kk = k[b]
    s1 = c1[kk - 1] - c1[kk - nret]               # closed hourly returns k-70 .. k-1
    s2 = c2[kk - 1] - c2[kk - nret]
    lastr = np.log(c[b] / hc[kk - 1])             # the forming hour
    m = (s1 + lastr) / nret
    sd = np.sqrt(np.maximum((s2 + lastr * lastr) / nret - m * m, 0.0))
    move = np.log(c[b] / hc[kk - mv])
    den = sd * math.sqrt(mv)
    zz = np.where(den > 0, move / np.where(den > 0, den, 1.0), 0.0)
    z[b] = np.clip(zz, -cs.Z_CAP, cs.Z_CAP)
    return z


def _blend(tfs):
    num = sum(np.where(np.isnan(tf), 0.0, w * tf) for w, tf in tfs)
    den = sum(np.where(np.isnan(tf), 0.0, w) for w, tf in tfs)
    blend = np.where(den > 0, num / np.where(den > 0, den, 1.0), np.nan)
    out = np.round(50.0 + 50.0 * np.tanh(blend / cs.CURVE), 1)
    return np.where(np.isnan(blend), np.nan, out)


def strengths(pairs, zm, zh):
    """pairs: [(base, quote)], zm / zh: (P, N). Returns {currency: strength array (N,)}."""
    N = zm.shape[1]
    out = {}
    for ccy in cs.MAJORS:
        tfs = []
        for Z, w in ((zm, W_M15), (zh, W_H1)):
            s, cnt = np.zeros(N), np.zeros(N)
            for p, (b, q) in enumerate(pairs):
                if ccy not in (b, q):
                    continue
                v = Z[p]
                m = ~np.isnan(v)
                s += np.where(m, v if ccy == b else -v, 0.0)
                cnt += m
            tfs.append((w, np.where(cnt >= cs.MIN_PAIRS, s / np.maximum(cnt, 1), np.nan)))
        out[ccy] = _blend(tfs)
    return out


def own_strength(c, t):
    return _blend([(W_M15, z_m15(c)), (W_H1, z_h1(c, t))])


def _to_master(master, t, z):
    out = np.full(len(master), np.nan)
    out[np.searchsorted(master, t)] = z
    return out


def build(series):
    """series: name -> (t int64, close). Names: 6-letter pairs of majors, XAUUSD, NDXUSD, SPXUSD...
    Returns (gaps, S, own, master): gaps[name] on that series' own bars."""
    fx = {k: v for k, v in series.items() if len(k) == 6 and k[:3] in cs.MAJORS and k[3:] in cs.MAJORS}
    master = np.unique(np.concatenate([v[0] for v in fx.values()]))
    pairs, zm, zh = [], [], []
    for k, (t, c) in sorted(fx.items()):
        pairs.append((k[:3], k[3:]))
        zm.append(_to_master(master, t, z_m15(c)))
        zh.append(_to_master(master, t, z_h1(c, t)))
    S = strengths(pairs, np.array(zm), np.array(zh))
    okm = sum((~np.isnan(S[c])).astype(int) for c in cs.MAJORS) >= 6      # live "ok": 6 of 8 majors read
    for c in cs.MAJORS:
        S[c] = np.where(okm, S[c], np.nan)
    gaps, own = {}, {}
    for k, (t, c) in series.items():
        pos = np.searchsorted(master, t)
        pos = np.minimum(pos, len(master) - 1)
        inm = master[pos] == t
        if k in fx:
            g = S[k[:3]][pos] - S[k[3:]][pos]
            gaps[k] = np.where(inm, g, np.nan)
        elif k.startswith("XAU") and k[3:] in cs.MAJORS:
            own[k] = own_strength(c, t)
            gaps[k] = np.where(inm, own[k] - S[k[3:]][pos], np.nan)
        elif k.endswith("USD") and k[:-3] in cs.INDEXES:
            own[k] = own_strength(c, t)
            gaps[k] = np.where(inm & ~np.isnan(S["USD"][pos]), own[k] - 50.0, np.nan)
    return gaps, S, own, master


def selftest():
    rng = np.random.default_rng(3)
    n = 1000
    t = (1_700_000_400 // 3600 * 3600 + np.arange(n) * 900).astype(np.int64)
    drift = {c: rng.normal(0, 0.00025) for c in cs.MAJORS}
    series = {}
    for i, a in enumerate(cs.MAJORS):
        for b in cs.MAJORS[i + 1:]:
            lr = rng.normal(drift[a] - drift[b], 0.0008, n)
            series[a + b] = (t, 100 * np.exp(np.cumsum(lr)))
    series["XAUUSD"] = (t, 2000 * np.exp(np.cumsum(rng.normal(0.0001, 0.001, n))))
    series["NDXUSD"] = (t, 15000 * np.exp(np.cumsum(rng.normal(-0.0001, 0.001, n))))
    gaps, S, own, master = build(series)
    hcs = {k: hour_closes(c, t) for k, (t, c) in series.items()}

    def make_fake(b):
        def fake(a, q, tf, count):
            if tf == "M5":
                return None
            if a == "XAU":
                key = "XAUUSD" if q == "USD" else None
            elif a in cs.INDEXES:
                key = a + "USD" if q == "USD" else None
            else:
                key = a + q if a + q in series else (q + a if q + a in series else None)
            if key is None or key not in series:
                return None
            c = series[key][1]
            if tf == "M15":
                s = c[b - count + 1:b + 1]
            else:
                k, hc = hcs[key]
                s = np.append(hc[k[b] - count + 1:k[b]], c[b])
            return list(s), key[:3] if key[:3] in cs.MAJORS or key[:3] == "XAU" else key[:-3], key[-3:] if key[-3:] in cs.MAJORS else "USD"
        return fake

    for b in (700, 850, 999):
        res = cs.compute(make_fake(b))
        assert res["ok"], res
        for r in res["currencies"]:
            ccy = r["ccy"]
            mine = S[ccy][b] if ccy in S else own[ccy + "USD"][b]
            assert abs(mine - r["strength"]) < 0.051, (b, ccy, mine, r["strength"])
    # gap sign: a pair's gap is base minus quote
    b = 850
    assert abs(gaps["USDEUR"][b] - (S["USD"][b] - S["EUR"][b])) < 1e-9
    # no look-ahead: cutting the history changes nothing at earlier bars
    cut = 900
    g2, S2, _, _ = build({k: (v[0][:cut], v[1][:cut]) for k, v in series.items()})
    assert np.allclose(S["EUR"][:cut - 1], S2["EUR"][:cut - 1], equal_nan=True), "look-ahead in meter"
    print("METER_HISTORY_OK", int(np.sum(~np.isnan(gaps["USDEUR"]))), "bars with a reading")


if __name__ == "__main__":
    selftest()
