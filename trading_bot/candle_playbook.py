"""HERMES candlestick playbook. Places no orders.

Rules are taken from The Candlestick Trading Bible (transcript:
transcripts/candlestick_bible.txt), not from a guessed strength score.

Each pattern is a different trade:
  pin            long tail, small body. Book: ignore these on small charts.
                 Take them on H1/H4, with the swing trend, at a level.
                 Hold: the tail is a rejection, so the move can run.
  engulf         opposite candle whose body covers the previous body.
                 Book: trend + a level. The level used here is the 50% or
                 61.8% retrace of the live M15 impulse leg.
                 Hold: the book treats this as the next leg, so it can run.
  inside_break   a pause bar, then a close beyond the mother bar, with the trend.
                 Stop is the mother bar. Hold: join the move.
  inside_false   price breaks the mother bar and closes back inside it.
                 Fade that break. Book: a stop-hunt. Bank it, do not hold it.
  star           morning or evening star. Only at a level, with the trend.
                 Bank it. The unfiltered morning star already lost live.
  tweezers       two matching extremes, opposite colors, at a level, with the trend.
                 Bank it.
  doji_reject    dragonfly at a low, gravestone at a high. At a level, with the trend.
                 Bank it.

A pattern alone is not a trade. The replay decides which of these recipes
paid after spread. Until that file says a recipe passed, live_signal returns
nothing, so this module cannot open a trade by itself.
"""
import json
import os

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
APPROVED_PATH = os.path.join(HERE, "candle_book_approved.json")

# Book recipes. `bank` exits at a fixed R. `runner` trails and is allowed to hold.
# `arm` false is a control: it is scored, and it is never allowed to trade.
RECIPES = (
    {"id": "engulf_fib", "pats": ("bull_engulf", "bear_engulf"), "tfs": ("M5", "M15", "M30"),
     "need": ("htf", "fib"), "style": "runner", "arm": True},
    {"id": "inside_trend", "pats": ("inside_break_up", "inside_break_dn"), "tfs": ("M5", "M15", "M30"),
     "need": ("htf",), "style": "runner", "arm": True},
    {"id": "inside_false_trend", "pats": ("inside_false_up", "inside_false_dn"), "tfs": ("M5", "M15", "M30"),
     "need": ("htf",), "style": "bank", "arm": True},
    {"id": "inside_false_level", "pats": ("inside_false_up", "inside_false_dn"), "tfs": ("M5", "M15", "M30"),
     "need": ("lvl",), "style": "bank", "arm": True},
    {"id": "pin_h1", "pats": ("pin_bull", "pin_bear"), "tfs": ("H1",),
     "need": ("htf", "lvl"), "style": "runner", "arm": True},
    {"id": "pin_h4", "pats": ("pin_bull", "pin_bear"), "tfs": ("H4",),
     "need": ("htf4", "lvl"), "style": "runner", "arm": True},
    {"id": "star_pullback", "pats": ("morning_star", "evening_star"), "tfs": ("M15", "M30"),
     "need": ("htf", "lvl"), "style": "bank", "arm": True},
    {"id": "star_counter", "pats": ("morning_star", "evening_star"), "tfs": ("M15", "M30"),
     "need": ("lvl",), "forbid": ("htf",), "style": "bank", "arm": False},
    {"id": "tweezer_level", "pats": ("tweezer_bottom", "tweezer_top"), "tfs": ("M15", "M30"),
     "need": ("htf", "lvl"), "style": "bank", "arm": True},
    {"id": "doji_level", "pats": ("dragonfly", "gravestone"), "tfs": ("M15", "M30", "H1"),
     "need": ("htf", "lvl"), "style": "bank", "arm": True},
)


def _back(x, k):
    pad = np.nan if x.dtype.kind == "f" else False
    return np.r_[np.full(k, pad), x[:-k]]


def detect(o, h, l, c, a):
    """Pattern masks on completed bars. A True at i uses only bars up to i."""
    o = np.asarray(o, float)
    h = np.asarray(h, float)
    l = np.asarray(l, float)
    c = np.asarray(c, float)
    a = np.asarray(a, float)
    body = np.abs(c - o)
    rng = np.maximum(h - l, 1e-12)
    uw = h - np.maximum(o, c)
    lw = np.minimum(o, c) - l
    bull = c > o
    bear = c < o
    o1, h1, l1, c1 = _back(o, 1), _back(h, 1), _back(l, 1), _back(c, 1)
    b1 = _back(body, 1)
    o2, h2, l2, c2 = _back(o, 2), _back(h, 2), _back(l, 2), _back(c, 2)
    b2 = _back(body, 2)
    bull1, bear1 = _back(bull, 1), _back(bear, 1)
    bull2, bear2 = _back(bull, 2), _back(bear, 2)
    big = rng >= 0.6 * a
    out = {}
    # Book pin: long tail, small real body. Stricter than a loose hammer.
    out["pin_bull"] = (1, 1, (lw >= 0.66 * rng) & (uw <= 0.15 * rng) & (body <= 0.33 * rng) & big)
    out["pin_bear"] = (-1, 1, (uw >= 0.66 * rng) & (lw <= 0.15 * rng) & (body <= 0.33 * rng) & big)
    out["bull_engulf"] = (1, 2, bear1 & bull & (c >= o1) & (o <= c1) & (body > b1) & (body >= 0.5 * a))
    out["bear_engulf"] = (-1, 2, bull1 & bear & (c <= o1) & (o >= c1) & (body > b1) & (body >= 0.5 * a))
    out["morning_star"] = (1, 3, bear2 & (b2 >= 0.6 * a) & (b1 <= 0.4 * b2) & bull & (c > (o2 + c2) / 2))
    out["evening_star"] = (-1, 3, bull2 & (b2 >= 0.6 * a) & (b1 <= 0.4 * b2) & bear & (c < (o2 + c2) / 2))
    inside = (h1 <= h2) & (l1 >= l2) & (rng > 0)
    out["inside_break_up"] = (1, 3, inside & (c > h2) & (c1 < h2))
    out["inside_break_dn"] = (-1, 3, inside & (c < l2) & (c1 > l2))
    # False break: the bar breaks the mother, then closes back inside it. Fade that break.
    back_in = (c <= h2) & (c >= l2)
    out["inside_false_up"] = (1, 3, inside & (l < l2) & back_in)
    out["inside_false_dn"] = (-1, 3, inside & (h > h2) & back_in)
    out["tweezer_bottom"] = (1, 2, bear1 & bull & (np.abs(l - l1) <= 0.15 * a) & big)
    out["tweezer_top"] = (-1, 2, bull1 & bear & (np.abs(h - h1) <= 0.15 * a) & big)
    out["dragonfly"] = (1, 1, (lw >= 0.7 * rng) & (uw <= 0.1 * rng) & (body <= 0.15 * rng) & big)
    out["gravestone"] = (-1, 1, (uw >= 0.7 * rng) & (lw <= 0.1 * rng) & (body <= 0.15 * rng) & big)
    return out


def at_level(side, ext, low20, high20, atr):
    if not (atr > 0) or not np.isfinite(low20) or not np.isfinite(high20):
        return False
    if side == 1:
        return ext <= low20 + 0.25 * atr
    return ext >= high20 - 0.25 * atr


def recipes_for(tf, name):
    """Every pre-registered recipe this pattern can belong to on this chart."""
    return [rec for rec in RECIPES if tf in rec["tfs"] and name in rec["pats"]]


def recipe_matches(rec, flags):
    if any(flags.get(k) for k in rec.get("forbid", ())):
        return False
    return all(flags.get(k) for k in rec["need"])


def load_approved(path=APPROVED_PATH):
    """Recipes the replay passed and that are allowed to trade. Missing file means none."""
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    rows = data.get("passed") if isinstance(data, dict) else data
    return [r for r in (rows or []) if r.get("id") and r.get("arm", True)]


def live_signal(tf, name, flags):
    """Return an approved recipe if this bar matches it. Never places an order.

    flags: htf (H1 and H4 with the side), htf4 (H4 with the side), fib, lvl.
    Returns None when nothing is approved. A missing approval file stays off.
    """
    approved = {r["id"] for r in load_approved()}
    hits = []
    for rec in recipes_for(tf, name):
        if rec["id"] not in approved or not rec.get("arm", True):
            continue
        if recipe_matches(rec, flags):
            hits.append(rec)
    if not hits:
        return None
    runners = [r for r in hits if r["style"] == "runner"]
    return runners[0] if runners else hits[0]


def _selftest():
    n = 40
    o = np.full(n, 100.0)
    c = np.full(n, 100.2)
    h = np.full(n, 100.4)
    l = np.full(n, 99.8)
    a = np.full(n, 1.0)
    # Bullish pin at bar 10: long lower tail, small body.
    o[10], c[10], h[10], l[10] = 100.05, 100.15, 100.2, 98.5
    # Bearish engulfing at bar 12, covering bar 11's body.
    o[11], c[11], h[11], l[11] = 100.0, 100.8, 100.9, 99.9
    o[12], c[12], h[12], l[12] = 100.9, 99.7, 101.0, 99.6
    # Inside bar at 14, break up at 15.
    o[13], c[13], h[13], l[13] = 100.0, 101.0, 101.2, 99.6
    o[14], c[14], h[14], l[14] = 100.3, 100.6, 100.8, 100.0
    o[15], c[15], h[15], l[15] = 100.5, 101.5, 101.6, 100.4
    # False break down at 18: inside at 17, break of mother's low, close back inside.
    o[16], c[16], h[16], l[16] = 101.0, 100.0, 101.2, 99.6
    o[17], c[17], h[17], l[17] = 100.4, 100.2, 100.7, 99.9
    o[18], c[18], h[18], l[18] = 100.1, 100.3, 100.5, 99.2
    pats = detect(o, h, l, c, a)
    assert pats["pin_bull"][2][10], "pin not detected"
    assert pats["bear_engulf"][2][12], "engulf not detected"
    assert pats["inside_break_up"][2][15], "inside break not detected"
    assert pats["inside_false_up"][2][18], "false break not detected"
    assert not pats["pin_bull"][2][11]
    # No lookahead: the pin at 10 must still be there if the future is cut off.
    cut = detect(o[:11], h[:11], l[:11], c[:11], a[:11])
    assert cut["pin_bull"][2][10]
    assert recipes_for("H4", "pin_bull")[0]["id"] == "pin_h4"
    assert recipes_for("M1", "pin_bull") == []
    assert recipes_for("M5", "bull_engulf")[0]["style"] == "runner"
    ids = {r["id"] for r in recipes_for("M15", "inside_false_up")}
    assert ids == {"inside_false_trend", "inside_false_level"}
    assert all(not r.get("arm", True) for r in recipes_for("M15", "morning_star") if r["id"] == "star_counter")
    assert live_signal("H4", "pin_bull", {"htf4": True, "lvl": True}) is None
    assert at_level(1, 99.0, 99.1, 101.0, 1.0)
    assert not at_level(1, 100.5, 99.1, 101.0, 1.0)
    print("CANDLE_PLAYBOOK_OK")


if __name__ == "__main__":
    _selftest()
