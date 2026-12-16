"""HERMES MARKET MAP (2026-12-07): structure shifts, order blocks and the trade read, in one place.

One scanner, three users: hermes.py ranks setups with it, hermes_feed.py serves it to the
MARKET MAP page, and _replay_market_map.py measures it. Pure functions on CLOSED bars.
Places no orders and blocks no entry.

What it reads (M15, with H1 as the higher-timeframe bias):
  1. Swings: the same 3-bar fractals as confluence.py, known only K_SWING bars after they print.
  2. Structure events: a CLOSE through the last confirmed swing.
       BOS   = break of structure WITH the current bias (continuation).
       CHOCH = change of character: a break AGAINST the current bias (the market structure shift).
     The bias flips to the side of the latest break.
  3. Order blocks: on each break, the last opposite-coloured candle between the swing that was
     broken's leg origin and the break bar (last down candle before an up break, last up candle
     before a down break). The zone is that candle's high to low. Kept only when the move from
     the zone to the break close is at least MIN_DISPLACE_ATR M15 ATR (a real displacement).
     A zone is SPENT once a bar closes through its far side. TOUCHED counts revisits.
  4. The read, for the side of the bias:
       OB_RETEST : price inside (or within NEAR_ATR of) a live with-bias order block.
       SHIFT     : a fresh CHOCH, price not back at the zone yet. Wait for the retest.
       TREND     : a BOS bias, price between 0.5 and CHASE_ATR from the nearest live zone.
       CHASE     : price more than CHASE_ATR from every live with-bias zone. Late.
       WAIT      : no bias yet, or no live with-bias zone.
     score 0-100 = the setup's base + fresh event + H1 agreement - stale/opposed penalties.

STATUS: display only. The replay found no ranking edge, so RANK_ENABLED is False and hermes.py
does not call rank_factor. The function is kept for a later test.

How HERMES would use it (rank_factor): a pending forex setup on the map's side gets its edge_score
multiplied by up to 1 + score/100. A setup against the map is multiplied by AGAINST_FACTOR.
Nothing is skipped: a ranked-down setup still goes out when nothing better is there.
RANK_ENABLED switches the ranking off without touching the page.
"""
import time

import numpy as np

import confluence as cf

# OFF (2026-12-07): _replay_market_map.py (31 symbols, Apr 2025 to Dec 2026, 180k triggers, +-1 ATR
# in 4 hours, no spread) found no score edge: score 70+ -0.033R vs score<40 -0.031R per trade.
# OB_RETEST was best (+0.001R) and SHIFT worst (-0.064R), both before spread. Ranking by this
# score would reorder setups by noise, so the map is display only. Report:
# market_map_replay_2026-12-07.md
RANK_ENABLED = False
K_SWING = cf.K_SWING
ATR_N = 14
MIN_DISPLACE_ATR = 1.0      # zone-to-break move needed for an order block to count
NEAR_ATR = 0.3              # "at the zone" band outside the order block
CHASE_ATR = 3.0             # farther than this from every live zone = late
FRESH_BARS = 8              # an event this recent (M15 bars, 2 hours) is fresh
STALE_BARS = 64             # an event older than this (16 hours) is stale
MAX_ZONES = 6               # live zones kept per side
AGAINST_FACTOR = 0.6        # rank multiplier for a setup against the map
M15_BARS = 400
H1_BARS = 300
CACHE_S = 60
BASE = {"OB_RETEST": 60, "SHIFT": 35, "TREND": 40, "CHASE": 15, "WAIT": 0}
SIDES = {1: "BUY", -1: "SELL", 0: None}


def atr_series(hi, lo, cl, n=ATR_N):
    """Causal ATR: mean true range of the last n bars, known at each bar's close."""
    hi, lo, cl = (np.asarray(x, float) for x in (hi, lo, cl))
    tr = hi - lo
    if len(cl) > 1:
        pc = cl[:-1]
        tr[1:] = np.maximum.reduce([hi[1:] - lo[1:], np.abs(hi[1:] - pc), np.abs(lo[1:] - pc)])
    cs = np.cumsum(tr)
    out = np.full(len(cl), np.nan)
    if len(cl) >= n:
        out[n - 1] = cs[n - 1] / n
        out[n:] = (cs[n:] - cs[:-n]) / n
    return out


class Scanner:
    """Walks closed bars once, oldest first. state() at bar b uses bars 0..b only."""

    def __init__(self, op, hi, lo, cl, t=None):
        self.o, self.h, self.l, self.c = (np.asarray(x, float) for x in (op, hi, lo, cl))
        self.t = None if t is None else np.asarray(t, float)
        self.n = len(self.c)
        self.sh, self.sl = cf.swing_flags(self.h, self.l, K_SWING)
        self.atr = atr_series(self.h, self.l, self.c)
        self.b = -1
        self.bias = 0
        self.swh = None          # (idx, price, broken)
        self.swl = None
        self.swings = []         # (idx, price, "H"/"L") confirmed so far
        self.events = []         # dicts: kind, side, level, bar, swing_bar
        self.zones = {1: [], -1: []}

    def _new_zone(self, side, b, origin_idx):
        """Last opposite candle between origin_idx and b. Returns a zone dict or None."""
        a = self.atr[b]
        if not a > 0:
            return None
        lo_i = max(0, int(origin_idx))
        for j in range(b - 1, lo_i - 1, -1):
            down = self.c[j] < self.o[j]
            if (side == 1 and down) or (side == -1 and not down and self.c[j] > self.o[j]):
                top, bot = float(self.h[j]), float(self.l[j])
                move = (self.c[b] - top) if side == 1 else (bot - self.c[b])
                if move < MIN_DISPLACE_ATR * a:
                    return None
                return {"side": side, "top": top, "bot": bot, "bar": j, "made": b,
                        "touched": 0, "inside": False, "spent": False,
                        "displace_atr": round(float(move / a), 2)}
        return None

    def step(self):
        b = self.b + 1
        if b >= self.n:
            return False
        self.b = b
        j = b - K_SWING
        if j >= 0:
            if self.sh[j]:
                self.swh = (j, float(self.h[j]), False)
                self.swings.append((j, float(self.h[j]), "H"))
            if self.sl[j]:
                self.swl = (j, float(self.l[j]), False)
                self.swings.append((j, float(self.l[j]), "L"))
            if len(self.swings) > 60:
                self.swings = self.swings[-60:]
        c = self.c[b]
        # zone lifecycle first: this bar's close can spend a zone
        for side in (1, -1):
            keep = []
            for z in self.zones[side]:
                if z["made"] < b:
                    inside = self.l[b] <= z["top"] and self.h[b] >= z["bot"]
                    if inside and not z["inside"]:
                        z["touched"] += 1
                    z["inside"] = inside
                    if (side == 1 and c < z["bot"]) or (side == -1 and c > z["top"]):
                        z["spent"] = True
                if not z["spent"]:
                    keep.append(z)
            self.zones[side] = keep[-MAX_ZONES:]
        # structure breaks on the close
        for side, sw in ((1, self.swh), (-1, self.swl)):
            if sw is None or sw[2]:
                continue
            idx, px, _ = sw
            if (side == 1 and c > px) or (side == -1 and c < px):
                kind = "CHOCH" if self.bias == -side else "BOS"
                self.events.append({"kind": kind, "side": side, "level": px, "bar": b, "swing_bar": idx})
                if len(self.events) > 40:
                    self.events = self.events[-40:]
                self.bias = side
                if side == 1:
                    self.swh = (idx, px, True)
                    origin = self.swl[0] if self.swl is not None and self.swl[0] < b else idx
                else:
                    self.swl = (idx, px, True)
                    origin = self.swh[0] if self.swh is not None and self.swh[0] < b else idx
                z = self._new_zone(side, b, min(origin, idx))
                if z is not None:
                    self.zones[side].append(z)
                    self.zones[side] = self.zones[side][-MAX_ZONES:]
        return True

    def run(self, upto=None):
        stop = self.n - 1 if upto is None else min(int(upto), self.n - 1)
        while self.b < stop:
            self.step()
        return self

    def read(self, h1_bias=None, price=None):
        """The decision read at the current bar."""
        b = self.b
        a = float(self.atr[b]) if b >= 0 else float("nan")
        px = float(self.c[b]) if price is None else float(price)
        last = self.events[-1] if self.events else None
        out = {"bias": SIDES[self.bias], "side": None, "setup": "WAIT", "score": 0,
               "event": None, "event_age": None, "zone": None, "zone_dist_atr": None,
               "h1": SIDES.get(h1_bias) if h1_bias in (1, -1) else ("RANGE" if h1_bias == 0 else None),
               "atr": None if not a > 0 else a, "why": ""}
        if last is not None:
            out["event"] = f"{last['kind']} {SIDES[last['side']]}"
            out["event_age"] = b - last["bar"]
            out["event_level"] = last["level"]
        if self.bias == 0 or not a > 0 or last is None:
            out["why"] = "no structure break yet" if last is None else "no ATR yet"
            out["predict"] = {"dir": "FLAT", "side": None, "path": None, "via": None, "target": None,
                              "target_kind": None, "strength": None, "from": px,
                              "text": "no direction yet: wait for a break of structure"}
            return out
        side = self.bias
        out["side"] = SIDES[side]
        best, bd = None, None
        for z in self.zones[side]:
            if side == 1:
                d = 0.0 if z["bot"] <= px <= z["top"] else (px - z["top"]) / a if px > z["top"] else -1.0
            else:
                d = 0.0 if z["bot"] <= px <= z["top"] else (z["bot"] - px) / a if px < z["bot"] else -1.0
            if d < 0:
                continue
            if bd is None or d < bd:
                best, bd = z, d
        age = out["event_age"]
        if best is None:
            setup = "WAIT"
            why = f"{last['kind']} {SIDES[side]}, no live {SIDES[side]} order block below price" if side == 1 else \
                  f"{last['kind']} {SIDES[side]}, no live {SIDES[side]} order block above price"
        elif bd <= NEAR_ATR:
            setup = "OB_RETEST"
            why = f"price at the {SIDES[side]} order block ({bd:.2f} ATR)"
        elif last["kind"] == "CHOCH" and age <= FRESH_BARS * 2:
            setup = "SHIFT"
            why = f"fresh structure shift {SIDES[side]}, wait for the retest {bd:.1f} ATR away"
        elif bd > CHASE_ATR:
            setup = "CHASE"
            why = f"{bd:.1f} ATR past the nearest order block, late"
        else:
            setup = "TREND"
            why = f"{last['kind']} {SIDES[side]}, order block {bd:.1f} ATR away"
        score = BASE[setup]
        if setup != "WAIT":
            if age is not None and age <= FRESH_BARS:
                score += 10
            elif age is not None and age > STALE_BARS:
                score -= 15
            if h1_bias == side:
                score += 20
                why += ", H1 agrees"
            elif h1_bias == -side:
                score -= 20
                why += ", H1 opposes"
            if best is not None and best["touched"] == 0 and setup == "OB_RETEST":
                score += 10
                why += ", first touch"
        out["setup"] = setup
        out["score"] = int(max(0, min(100, score)))
        out["why"] = why
        if best is not None:
            out["zone"] = {k: best[k] for k in ("top", "bot", "touched", "displace_atr")}
            out["zone"]["age"] = b - best["made"]
            out["zone_dist_atr"] = round(float(bd), 2)
        out["predict"] = self.predict(side, setup, h1_bias, px, a, best)
        return out

    def predict(self, side, setup, h1_bias, px, a, best):
        """The prediction arrow: the structure's expected next leg, drawn on the chart.
        Direction = side of the latest BOS/CHOCH. Target = nearest confirmed swing beyond price on that
        side (else 2 ATR). If price is not at the order block yet, the path pulls back to the zone first.
        Strength = H1 agreement. Display only: it restates the structure read, it is not a tested edge."""
        target, tkind = None, None
        for (_i, p, k) in self.swings:
            if side == 1 and k == "H" and p > px and (target is None or p < target):
                target, tkind = p, "swing high"
            if side == -1 and k == "L" and p < px and (target is None or p > target):
                target, tkind = p, "swing low"
        via = None
        if best is not None and setup in ("SHIFT", "TREND", "CHASE"):
            via = float(best["top"] if side == 1 else best["bot"])
        # the target is always beyond current price, even when the path pulls back first
        if target is None or (side == 1 and target <= px + 0.5 * a) or (side == -1 and target >= px - 0.5 * a):
            target, tkind = float(px + side * 2 * a), "2 ATR mark"
        strength = "STRONG" if h1_bias == side else "COUNTER" if h1_bias == -side else "WEAK"
        word = "UP" if side == 1 else "DOWN"
        if via is None:
            text = f"{word} now toward the {tkind}"
        else:
            text = f"{word} after a pullback to the {SIDES[side]} order block, then toward the {tkind}"
        text += {"STRONG": ", H1 agrees", "COUNTER": ", H1 opposes: counter-trend, small size",
                 "WEAK": ", H1 has no side"}[strength]
        return {"dir": word, "side": SIDES[side], "path": "PULLBACK" if via is not None else "DIRECT",
                "via": via, "target": float(target), "target_kind": tkind, "strength": strength,
                "from": float(px), "text": text}

    def drawing(self, last_n=120):
        """Everything the page draws for the last last_n bars: swings, breaks, live zones."""
        first = max(0, self.b - last_n + 1)
        tt = (lambda i: None if self.t is None else int(self.t[i]))
        return {
            "swings": [{"t": tt(i), "p": p, "k": k} for (i, p, k) in self.swings if i >= first],
            "events": [{"t": tt(e["bar"]), "t0": tt(max(first, e["swing_bar"])), "p": e["level"],
                        "kind": e["kind"], "side": SIDES[e["side"]]} for e in self.events if e["bar"] >= first],
            "zones": [{"t": tt(max(first, z["bar"])), "top": z["top"], "bot": z["bot"],
                       "side": SIDES[z["side"]], "touched": z["touched"]}
                      for s in (1, -1) for z in self.zones[s]],
        }


def bias_of(op, hi, lo, cl):
    """Structure bias at the last closed bar: 1, -1, 0, or None when too short."""
    if len(cl) < 30:
        return None
    return Scanner(op, hi, lo, cl).run().bias


def map_read(m15, h1=None, price=None):
    """m15/h1: dicts with o,h,l,c (and optional t) lists of CLOSED bars, oldest first."""
    if not m15 or len(m15.get("c") or []) < 30:
        return {"ok": False, "why": "not enough M15 bars"}
    h1b = None if not h1 else bias_of(h1["o"], h1["h"], h1["l"], h1["c"])
    sc = Scanner(m15["o"], m15["h"], m15["l"], m15["c"], m15.get("t")).run()
    r = sc.read(h1b, price)
    r["ok"] = True
    return r, sc


def rank_factor(signal, read):
    """Multiplier for a pending setup's edge_score. 1.0 when the map has no view."""
    if not RANK_ENABLED or not read or not read.get("side"):
        return 1.0, "map no view"
    if read["side"] != signal:
        return AGAINST_FACTOR, f"against map {read['side']} {read['setup']}"
    return round(1.0 + read.get("score", 0) / 100.0, 3), f"with map {read['setup']} {read.get('score', 0)}"


# ---------- live MT5 (bot and feed) ----------
_cache = {}


def _bars(mt5, symbol, tf, count):
    r = mt5.copy_rates_from_pos(symbol, tf, 1, count)  # start at 1: closed bars only
    if r is None or len(r) < 30:
        return None
    return {"t": [int(x["time"]) for x in r], "o": [float(x["open"]) for x in r],
            "h": [float(x["high"]) for x in r], "l": [float(x["low"]) for x in r],
            "c": [float(x["close"]) for x in r]}


def live(mt5, symbol, price=None, with_drawing=False):
    """Cached map read for one symbol on live MT5 data. Never raises."""
    hit = _cache.get(symbol)
    now = time.time()
    if hit and now - hit[0] < CACHE_S and (hit[2] is not None or not with_drawing):
        read, drawing = dict(hit[1]), hit[2]
    else:
        try:
            m15 = _bars(mt5, symbol, mt5.TIMEFRAME_M15, M15_BARS)
            h1 = _bars(mt5, symbol, mt5.TIMEFRAME_H1, H1_BARS)
        except Exception as e:
            return {"ok": False, "why": f"bars failed: {e}"}, None
        if m15 is None:
            return {"ok": False, "why": "no M15 bars"}, None
        res = map_read(m15, h1)
        if isinstance(res, dict):
            return res, None
        read, sc = res
        drawing = sc.drawing() if with_drawing else None
        _cache[symbol] = (now, dict(read), drawing)
    if price is not None and read.get("ok"):
        read["price_now"] = float(price)
    return read, drawing


# ---------- timeframe ladder (2026-12-09): display only ----------
# The same Scanner on M5 through monthly. For each timeframe: its structure bias, the price whose
# close would flip that bias (the next CHOCH), how far that is in ATR, and a rough time to get there.
# Strongest timeframe and the trader's check are display rules, NOT a tested edge. HERMES does not
# trade off any of this; the bot's own M15 read (live()) is untouched.
TF_LADDER = (  # name, MT5 constant, seconds per bar, closed bars to scan
    ("M5", "TIMEFRAME_M5", 300, 400),
    ("M15", "TIMEFRAME_M15", 900, 400),
    ("H1", "TIMEFRAME_H1", 3600, 300),
    ("H2", "TIMEFRAME_H2", 7200, 300),
    ("H4", "TIMEFRAME_H4", 14400, 300),
    ("D1", "TIMEFRAME_D1", 86400, 300),
    ("MN1", "TIMEFRAME_MN1", 2592000, 120),
)
TF_NAMES = tuple(t[0] for t in TF_LADDER)
TF_SECONDS = {t[0]: t[2] for t in TF_LADDER}
TF_UP = {"M5": "M15", "M15": "H1", "H1": "H4", "H2": "H4", "H4": "D1", "D1": "MN1", "MN1": None}
TF_WEIGHT = {"M5": 1, "M15": 2, "H1": 3, "H2": 3.5, "H4": 4, "D1": 5, "MN1": 6}
TF_LABEL = {"M5": "5 min", "M15": "15 min", "H1": "1 hour", "H2": "2 hour", "H4": "4 hour",
            "D1": "daily", "MN1": "monthly"}
DECISION_ATR = 0.5          # this close to a flip level = price is at a decision point
TF_CACHE_S = {"M5": 30, "M15": 60, "H1": 120, "H2": 180, "H4": 300, "D1": 600, "MN1": 1800}


def _fmt_span(sec):
    sec = max(0, int(sec))
    if sec < 3600:
        return f"{max(1, round(sec / 60))} min"
    if sec < 86400 * 2:
        return f"{sec / 3600:.1f} h".replace(".0 h", " h")
    if sec < 86400 * 60:
        return f"{round(sec / 86400)} days"
    return f"{round(sec / (86400 * 30))} months"


def _nearest_zone(sc, side, px, a):
    """Nearest live order block on `side` that price is in or above (BUY) / in or below (SELL)."""
    best, bd = None, None
    for z in sc.zones[side]:
        if z["bot"] <= px <= z["top"]:
            d = 0.0
        elif side == 1 and px > z["top"]:
            d = (px - z["top"]) / a
        elif side == -1 and px < z["bot"]:
            d = (z["bot"] - px) / a
        else:
            continue
        if bd is None or d < bd:
            best, bd = z, d
    if best is None:
        return None
    return {"top": best["top"], "bot": best["bot"], "touched": best["touched"], "dist_atr": round(float(bd), 2)}


def regime_levels(sc, price=None):
    """The prices that change this timeframe's structure, read off the scanner's open swings.
    flip: a CLOSE through it turns the bias (a CHOCH). cont: a close through it is the next BOS."""
    b = sc.b
    a = float(sc.atr[b]) if b >= 0 else float("nan")
    px = float(sc.c[b]) if price is None else float(price)
    swh = sc.swh if sc.swh is not None and not sc.swh[2] else None
    swl = sc.swl if sc.swl is not None and not sc.swl[2] else None
    out = {"flip": None, "cont": None, "up_break": None, "down_break": None}

    def lvl(p, after, how):
        d = abs(px - p) / a if a > 0 else None
        through = (how == "above" and px > p) or (how == "below" and px < p)
        return {"level": float(p), "after": after, "how": how, "through_now": bool(through),
                "dist_atr": None if d is None else round(float(d), 2),
                "dist_pct": round(abs(px - p) / px * 100, 3) if px else None}

    if sc.bias == 1:
        if swl:
            out["flip"] = lvl(swl[1], "SELL", "below")
        if swh:
            out["cont"] = lvl(swh[1], "BUY", "above")
    elif sc.bias == -1:
        if swh:
            out["flip"] = lvl(swh[1], "BUY", "above")
        if swl:
            out["cont"] = lvl(swl[1], "SELL", "below")
    else:
        if swh:
            out["up_break"] = lvl(swh[1], "BUY", "above")
        if swl:
            out["down_break"] = lvl(swl[1], "SELL", "below")
    return out


def eta_seconds(dist_atr, tf):
    """Rough time to cover dist_atr: about dist^2 bars if price drifts with no direction (a random
    walk moves ~1 ATR per bar). A guide for patience, not a forecast."""
    if dist_atr is None:
        return None
    bars = max(1.0, float(dist_atr) ** 2)
    return int(bars * TF_SECONDS[tf])


def ladder_from_scanners(scs, price=None):
    """scs: {tf: Scanner already run on that timeframe's closed bars}. Returns the ladder dict."""
    rows = {}
    for tf in TF_NAMES:
        sc = scs.get(tf)
        if sc is None or sc.b < 30:
            rows[tf] = {"tf": tf, "label": TF_LABEL[tf], "ok": False, "why": "not enough bars"}
    biases = {tf: scs[tf].bias for tf in TF_NAMES if tf not in rows}
    for tf in TF_NAMES:
        if tf in rows:
            continue
        sc = scs[tf]
        up = TF_UP[tf]
        r = _name_up(sc.read(biases.get(up) if up else None, price), up)
        px = r.get("price_now", None) or (float(price) if price is not None else float(sc.c[sc.b]))
        a = float(sc.atr[sc.b])
        lv = regime_levels(sc, px)
        for k in ("flip", "cont", "up_break", "down_break"):
            if lv[k] is not None:
                lv[k]["eta_s"] = eta_seconds(lv[k]["dist_atr"], tf)
        last = sc.events[-1] if sc.events else None
        others = [biases[o] for o in biases if o != tf and biases[o] != 0]
        agree = sum(1 for o in others if o == sc.bias) if sc.bias else 0
        strength = 0
        if sc.bias and a > 0:
            strength = 35 if last and last["kind"] == "BOS" else 20       # BOS = trend proven
            fd = lv["flip"]["dist_atr"] if lv["flip"] else None
            strength += 12 if fd is None else min(25, int(8 * fd))       # room before it flips
            strength += int(30 * agree / len(others)) if others else 0  # the other timeframes agree
            strength += int(2 * TF_WEIGHT[tf])                          # higher timeframe, more weight
            if r["setup"] == "CHASE":
                strength -= 10
        rows[tf] = {
            "tf": tf, "label": TF_LABEL[tf], "ok": True, "bias": SIDES[sc.bias],
            "setup": r["setup"], "score": r["score"], "why": r["why"],
            "event": r.get("event"), "event_age": r.get("event_age"),
            "event_age_s": None if r.get("event_age") is None else int(r["event_age"] * TF_SECONDS[tf]),
            "up_tf": up, "up_bias": SIDES.get(biases.get(up)) if up else None,
            "atr": a if a > 0 else None, "agree": agree, "of": len(others),
            "strength": int(max(0, min(100, strength))),
            "flip": lv["flip"], "cont": lv["cont"], "up_break": lv["up_break"], "down_break": lv["down_break"],
            "zone_buy": _nearest_zone(sc, 1, px, a) if a > 0 else None,
            "zone_sell": _nearest_zone(sc, -1, px, a) if a > 0 else None,
            "predict": r.get("predict"),
        }
    ok = [rows[tf] for tf in TF_NAMES if rows[tf]["ok"]]
    # weighted lean across every timeframe
    vote = sum(TF_WEIGHT[x["tf"]] * (1 if x["bias"] == "BUY" else -1 if x["bias"] == "SELL" else 0) for x in ok)
    total = sum(TF_WEIGHT[x["tf"]] for x in ok) or 1
    lean = "BUY" if vote / total >= 0.3 else "SELL" if vote / total <= -0.3 else "MIXED"
    strongest = max((x for x in ok if x["bias"]), key=lambda x: (x["strength"], TF_WEIGHT[x["tf"]]), default=None)
    # next regime change: the flip (or first break) with the shortest rough time
    nxt = None
    for x in ok:
        for k in ("flip", "up_break", "down_break"):
            f = x.get(k)
            if f and f.get("eta_s") is not None and (nxt is None or f["eta_s"] < nxt["eta_s"]):
                nxt = {"tf": x["tf"], "kind": k, "level": f["level"], "after": f["after"], "how": f["how"],
                       "dist_atr": f["dist_atr"], "dist_pct": f["dist_pct"], "eta_s": f["eta_s"],
                       "through_now": f["through_now"]}
    # price triggers: every level that changes some timeframe, nearest first
    trig = []
    for x in ok:
        for k, what in (("flip", "regime flips"), ("up_break", "first break"), ("down_break", "first break"),
                        ("cont", "trend continues")):
            f = x.get(k)
            if f:
                trig.append({"tf": x["tf"], "kind": k, "what": what, "level": f["level"], "after": f["after"],
                             "how": f["how"], "dist_atr": f["dist_atr"], "dist_pct": f["dist_pct"],
                             "through_now": f["through_now"]})
    trig.sort(key=lambda t: (t["dist_pct"] if t["dist_pct"] is not None else 9e9))
    out = {"ok": bool(ok), "tfs": [rows[tf] for tf in TF_NAMES], "lean": lean,
           "lean_pct": int(round(abs(vote) / total * 100)),
           "strongest": strongest["tf"] if strongest else None, "next_change": nxt,
           "triggers": trig[:8], "price": float(price) if price is not None else None}
    out["advice"] = trader_check(out)
    return out


def trader_check(lad):
    """Plain rules to keep the trader's head straight across timeframes. Display only."""
    rows = {x["tf"]: x for x in lad["tfs"] if x.get("ok")}
    adv = []
    st = rows.get(lad.get("strongest"))
    if st:
        opp = "SELL" if st["bias"] == "BUY" else "BUY"
        adv.append(f"Strongest is {TF_LABEL[st['tf']]} ({st['bias']}). {st['bias']} trades on lower timeframes, "
                   f"taken at {st['bias']} order blocks, are with it. A {opp} is counter-trend: small size, quick exit, or skip.")
        if st["setup"] == "CHASE":
            adv.append(f"{TF_LABEL[st['tf']]} is late: price is over {CHASE_ATR:g} ATR past its zone. "
                       "Waiting for a pullback costs nothing; chasing does.")
    else:
        adv.append("No timeframe has a structure side yet. Nothing to follow: sit out until one breaks.")
    m15 = rows.get("M15")
    if st and m15 and m15.get("bias") and m15["bias"] != st["bias"] and st["tf"] != "M15":
        f = st.get("flip")
        lvl = f" until {TF_LABEL[st['tf']]} itself closes {f['how']} {f['level']:g}" if f else ""
        adv.append(f"M15 (HERMES's trading timeframe) reads {m15['bias']} against the {TF_LABEL[st['tf']]} "
                   f"{st['bias']}. Treat it as a pullback, not a new trend{lvl}. Don't flip your bias on one M15 break.")
    if lad["lean"] == "MIXED":
        adv.append("Timeframes disagree. Mixed maps are where overtrading and revenge trades happen: "
                   "pick ONE timeframe before you enter, size small, or stay flat.")
    else:
        adv.append(f"Timeframes lean {lad['lean']} ({lad['lean_pct']}% of the weight). Trade that side or wait.")
    nx = lad.get("next_change")
    if nx:
        word = {"flip": "turns", "up_break": "breaks", "down_break": "breaks"}[nx["kind"]]
        if nx["through_now"]:
            adv.append(f"{TF_LABEL[nx['tf']]} is through its level {nx['level']:g} right now: it {word} {nx['after']} "
                       "if this bar CLOSES there. Let the close decide; don't enter on the wick.")
        else:
            adv.append(f"Next regime change: {TF_LABEL[nx['tf']]} {word} {nx['after']} on a close {nx['how']} "
                       f"{nx['level']:g} ({nx['dist_pct']}% away, roughly {_fmt_span(nx['eta_s'])} if price drifts). "
                       "Price location decides it, not the clock. Low-timeframe flips come first and fail often; "
                       "wait for the next timeframe up to agree.")
    for tf in ("H1", "H2", "H4", "D1", "MN1"):
        x = rows.get(tf)
        f = x.get("flip") if x else None
        if f and f["dist_atr"] is not None and f["dist_atr"] <= DECISION_ATR:
            adv.append(f"Price is at a decision level: {TF_LABEL[tf]} flips {f['after']} on a close {f['how']} "
                       f"{f['level']:g}, only {f['dist_atr']} ATR away. Expect a reaction there; don't add size in front of it.")
            break
    adv.append("Before every entry: name the timeframe, the stop and the target. Don't move up a timeframe "
               "to excuse a loser, or down one to grab an early exit.")
    return adv


def _name_up(r, up):
    """read() words its higher-timeframe check as "H1". Name the real timeframe up instead."""
    new = f"{up} " if up else None
    for holder, key in ((r, "why"), (r.get("predict") or {}, "text")):
        s = holder.get(key)
        if not s:
            continue
        if up is None:
            s = s.replace(", H1 has no side", ", no higher timeframe above it")
        elif up != "H1":
            s = s.replace("H1 ", new)
        holder[key] = s
    return r


_tf_cache = {}


def _tf_scanner(mt5, symbol, tf):
    """Scanner run on one timeframe's closed bars, cached per timeframe. None if too few bars."""
    now = time.time()
    hit = _tf_cache.get((symbol, tf))
    if hit and now - hit[0] < TF_CACHE_S[tf]:
        return hit[1]
    _name, const, _sec, count = next(t for t in TF_LADDER if t[0] == tf)
    code = getattr(mt5, const)
    bars = None
    for n in (count, 60, 36):
        bars = _bars(mt5, symbol, code, n)
        if bars is not None:
            break
    sc = None if bars is None else Scanner(bars["o"], bars["h"], bars["l"], bars["c"], bars["t"]).run()
    _tf_cache[(symbol, tf)] = (now, sc)
    return sc


def live_ladder(mt5, symbol, price=None):
    """Every timeframe for one symbol on live MT5. Never raises."""
    try:
        scs = {tf: _tf_scanner(mt5, symbol, tf) for tf in TF_NAMES}
        return ladder_from_scanners({k: v for k, v in scs.items() if v is not None}, price)
    except Exception as e:
        return {"ok": False, "why": f"ladder failed: {e}", "tfs": [], "advice": []}


def live_tf(mt5, symbol, tf, price=None):
    """Chart read + drawing for one timeframe. M15 is the bot's own cached read."""
    if tf == "M15" or tf not in TF_SECONDS:
        return live(mt5, symbol, price, with_drawing=True)
    try:
        sc = _tf_scanner(mt5, symbol, tf)
        up = TF_UP[tf]
        usc = _tf_scanner(mt5, symbol, up) if up else None
    except Exception as e:
        return {"ok": False, "why": f"bars failed: {e}"}, None
    if sc is None:
        return {"ok": False, "why": f"not enough {tf} bars"}, None
    read = _name_up(sc.read(usc.bias if usc is not None else None, price), up)
    read["ok"] = True
    read["up_tf"] = up  # read["h1"] holds the NEXT timeframe up's bias here (the page labels it with up_tf)
    if price is not None:
        read["price_now"] = float(price)
    return read, sc.drawing()


# ---------- self-test ----------
def _zigzag(up=10, down=4, legs=30, start=100.0, step=1.0):
    path = [start]
    for _ in range(legs):
        for _ in range(up):
            path.append(path[-1] + step)
        for _ in range(down):
            path.append(path[-1] - step)
    cl = np.array(path)
    op = np.r_[cl[0], cl[:-1]]
    return op, np.maximum(op, cl) + 0.2, np.minimum(op, cl) - 0.2, cl


def _selftest():
    global RANK_ENABLED
    op, hi, lo, cl = _zigzag()
    sc = Scanner(op, hi, lo, cl).run()
    assert sc.bias == 1, sc.bias
    assert any(e["kind"] == "BOS" and e["side"] == 1 for e in sc.events), sc.events[-3:]
    assert sc.zones[1], "an up break should leave a bullish order block"
    for z in sc.zones[1]:
        assert z["top"] >= z["bot"]
    # mirror: a downtrend reads SELL
    sd = Scanner(-op, -lo, -hi, -cl).run()
    assert sd.bias == -1 and sd.zones[-1], (sd.bias, sd.zones[-1])

    # a reversal produces a CHOCH (the market structure shift)
    op2, hi2, lo2, cl2 = _zigzag(legs=20)
    tail = [cl2[-1]]
    for _ in range(12):
        for _ in range(10):
            tail.append(tail[-1] - 1.0)
        for _ in range(4):
            tail.append(tail[-1] + 1.0)
    tail = np.array(tail[1:])
    c3 = np.r_[cl2, tail]
    o3 = np.r_[c3[0], c3[:-1]]
    h3, l3 = np.maximum(o3, c3) + 0.2, np.minimum(o3, c3) - 0.2
    s3 = Scanner(o3, h3, l3, c3).run()
    assert s3.bias == -1, s3.bias
    assert any(e["kind"] == "CHOCH" and e["side"] == -1 for e in s3.events), s3.events

    # no lookahead: the read at bar b is the same whether later bars exist or not
    for cut in range(80, len(c3), 37):
        full = Scanner(o3, h3, l3, c3).run(cut)
        part = Scanner(o3[:cut + 1], h3[:cut + 1], l3[:cut + 1], c3[:cut + 1]).run()
        assert full.read() == part.read(), cut

    # price at a bullish zone with bias up -> OB_RETEST; far away -> CHASE or TREND
    z = sc.zones[1][-1]
    r_at = sc.read(h1_bias=1, price=(z["top"] + z["bot"]) / 2)
    assert r_at["setup"] == "OB_RETEST" and r_at["side"] == "BUY", r_at
    r_far = sc.read(h1_bias=1, price=z["top"] + 10 * sc.atr[sc.b])
    assert r_far["setup"] == "CHASE" and r_far["score"] < r_at["score"], r_far
    r_opp = sc.read(h1_bias=-1, price=(z["top"] + z["bot"]) / 2)
    assert r_opp["score"] < r_at["score"]

    # prediction arrow: at the zone it points straight up; far from it, it pulls back to the zone first
    p_at, p_far, p_opp = r_at["predict"], r_far["predict"], r_opp["predict"]
    assert p_at["dir"] == "UP" and p_at["path"] == "DIRECT" and p_at["target"] > p_at["from"], p_at
    assert p_at["strength"] == "STRONG" and p_opp["strength"] == "COUNTER", (p_at, p_opp)
    assert p_far["path"] == "PULLBACK" and p_far["via"] == z["top"] and p_far["target"] > p_far["via"], p_far
    pd = s3.read()["predict"]
    assert pd["dir"] == "DOWN" and pd["target"] < (pd["via"] if pd["via"] is not None else pd["from"]), pd
    assert p_far["target"] > p_far["from"], p_far
    assert pd["target"] < pd["from"], pd
    p0 = Scanner(op[:6], hi[:6], lo[:6], cl[:6]).run().read()["predict"]
    assert p0["dir"] == "FLAT", p0

    # a close through a zone's far side spends it
    zz = {"side": 1, "top": 10.0, "bot": 9.0, "bar": 0, "made": 0, "touched": 0, "inside": False,
          "spent": False, "displace_atr": 2.0}
    s4 = Scanner([10, 10, 8.5], [10.5, 10.5, 10], [9.5, 9.5, 8.4], [10, 10, 8.5])
    s4.zones[1] = [zz]
    s4.b = 1
    s4.step()
    assert not s4.zones[1], "a close under the zone low spends a bullish zone"

    # ranking: with the map boosts, against cuts, no view is neutral
    assert RANK_ENABLED or rank_factor("BUY", {"side": "BUY", "setup": "OB_RETEST", "score": 80})[0] == 1.0
    _was, RANK_ENABLED = RANK_ENABLED, True
    f, _ = rank_factor("BUY", {"side": "BUY", "setup": "OB_RETEST", "score": 80})
    assert f == 1.8, f
    assert rank_factor("SELL", {"side": "BUY", "setup": "TREND", "score": 40})[0] == AGAINST_FACTOR
    assert rank_factor("BUY", {"side": None})[0] == 1.0
    RANK_ENABLED = _was
    res, _sc = map_read({"o": list(op), "h": list(hi), "l": list(lo), "c": list(cl)},
                        {"o": list(op), "h": list(hi), "l": list(lo), "c": list(cl)})
    assert res["ok"] and res["bias"] == "BUY" and res["h1"] == "BUY", res
    d = _sc.drawing()
    assert d["zones"] and d["events"], d

    # timeframe ladder: all up -> lean BUY, a strongest timeframe, flip level below price, advice given
    up_scs = {tf: Scanner(op, hi, lo, cl).run() for tf in TF_NAMES}
    lad = ladder_from_scanners(up_scs)
    assert lad["ok"] and lad["lean"] == "BUY" and lad["lean_pct"] == 100, lad["lean"]
    assert lad["strongest"] in TF_NAMES and len(lad["tfs"]) == 7, lad["strongest"]
    assert lad["strongest"] == "MN1", lad["strongest"]  # equal structure everywhere: highest timeframe wins
    for x in lad["tfs"]:
        assert x["ok"] and x["bias"] == "BUY" and x["agree"] == 6, x
        f = x["flip"]
        assert f is None or (f["after"] == "SELL" and f["how"] == "below" and f["level"] < cl[-1]), f
    nx = lad["next_change"]
    assert nx is not None and nx["tf"] == "M5" and nx["after"] == "SELL", nx  # same distance: shortest bars first
    assert any("Strongest is monthly (BUY)" in a for a in lad["advice"]), lad["advice"]
    assert lad["advice"][-1].startswith("Before every entry"), lad["advice"]
    assert lad["triggers"] and all(t["dist_pct"] is not None for t in lad["triggers"])
    # M5 and M15 turn down under higher timeframes that stay up -> M15 warning, M15 not strongest
    dn = Scanner(o3, h3, l3, c3).run()
    mixed = dict(up_scs, M5=dn, M15=dn)
    lad2 = ladder_from_scanners(mixed)
    rows2 = {x["tf"]: x for x in lad2["tfs"]}
    assert rows2["M15"]["bias"] == "SELL" and rows2["M15"]["flip"]["after"] == "BUY", rows2["M15"]
    assert rows2["M15"]["strength"] < rows2[lad2["strongest"]]["strength"]
    assert lad2["strongest"] != "M15" and any("Treat it as a pullback" in a for a in lad2["advice"]), lad2["advice"]
    # a timeframe with too few bars is reported, not crashed on
    lad3 = ladder_from_scanners({"H1": up_scs["H1"]})
    assert sum(1 for x in lad3["tfs"] if x["ok"]) == 1 and lad3["strongest"] == "H1"
    assert ladder_from_scanners({})["ok"] is False
    assert eta_seconds(2, "H1") == 4 * 3600 and eta_seconds(0.1, "M5") == 300
    rows = {x["tf"]: x for x in lad["tfs"]}
    assert "D1 agrees" in rows["H4"]["why"] and "H1" not in rows["H4"]["why"], rows["H4"]["why"]
    assert "H1 agrees" in rows["M15"]["why"], rows["M15"]["why"]
    nm = _name_up({"why": "x", "predict": {"text": "UP now, H1 has no side"}}, None)
    assert nm["predict"]["text"].endswith("no higher timeframe above it"), nm
    print("MARKET_MAP_OK")
    print("TF_LADDER_OK")


if __name__ == "__main__":
    _selftest()
