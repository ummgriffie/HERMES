"""US Dollar Index (DXY) for the dashboard, built from the ICE formula.

DXY = 50.14348112 * EURUSD^-0.576 * USDJPY^0.136 * GBPUSD^-0.119
      * USDCAD^0.091 * USDSEK^0.042 * USDCHF^0.036

The broker has no DXY symbol, so the feed computes it from these six pairs.
Display only: it is not one of the meter's gate legs and never gates a trade.

Bar highs and lows are bounds: each uses the extreme of every pair that pushes
DXY that way, which may not have happened at the same moment.
"""
import currency_strength

CONST = 50.14348112
WEIGHTS = {"EURUSD": -0.576, "USDJPY": 0.136, "GBPUSD": -0.119,
           "USDCAD": 0.091, "USDSEK": 0.042, "USDCHF": 0.036}
NAME = "DXY"


def value(px):
    """DXY from a dict of pair -> price, or None if any pair is missing."""
    v = CONST
    for pair, w in WEIGHTS.items():
        p = px.get(pair)
        if not p or p <= 0:
            return None
        v *= float(p) ** w
    return v


def bars(rates_by_pair):
    """{pair: [(t, o, h, l, c), ...]} -> DXY bars on the times all six pairs share."""
    maps = {}
    for pair in WEIGHTS:
        rs = rates_by_pair.get(pair)
        if not rs:
            return []
        maps[pair] = {int(r[0]): r for r in rs}
    times = sorted(set.intersection(*(set(m) for m in maps.values())))
    out = []
    for t in times:
        row = {p: maps[p][t] for p in WEIGHTS}
        o = value({p: row[p][1] for p in WEIGHTS})
        c = value({p: row[p][4] for p in WEIGHTS})
        h = value({p: row[p][2] if WEIGHTS[p] > 0 else row[p][3] for p in WEIGHTS})
        lo = value({p: row[p][3] if WEIGHTS[p] > 0 else row[p][2] for p in WEIGHTS})
        if None in (o, h, lo, c):
            continue
        out.append({"t": t, "o": round(o, 3), "h": round(h, 3), "l": round(lo, 3), "c": round(c, 3)})
    return out


def meter_row(closes_by_window):
    """A strength-meter row for DXY, scored like a meter currency.

    closes_by_window: {"M5": [...], "M15": [...], "H1": [...]} DXY closes, oldest
    first, forming bar included. Returns the row dict or None.
    """
    per_tf = {label: {NAME: []} for label, *_ in currency_strength.WINDOWS}
    pcts = {NAME: []}
    for label, _tf, move_bars, _fetch, _w in currency_strength.WINDOWS:
        r = currency_strength.pair_scores(closes_by_window.get(label) or [], move_bars)
        if r is None:
            continue
        per_tf[label][NAME].append(r[0])
        if label == "M15":
            pcts[NAME].append(r[1])
    rows = currency_strength._rows([NAME], per_tf, pcts, 1)
    if not rows:
        return None
    row = rows[0]
    row["display_only"] = True
    return row
