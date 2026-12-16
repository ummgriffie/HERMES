"""Currency strength meter shared by HERMES (entry gate) and the dashboard feed.

Old meter: one number per currency, the plain 24h percent change of M15 closes.
That is slow (a move from 20 hours ago counted as much as the last hour) and it
ignored that a 0.3% move is huge on EURCHF and noise on GBPJPY.

This meter:
- reads three windows of bars: M5 (last 1h), M15 (last 4h), H1 (last 12h)
- keeps the forming bar, so the fast window includes the live price
- scores every one of the 28 major pairs in volatility units (move divided by that
  pair's own typical move over the same window, capped at +-3), so quiet and
  wild pairs weigh the same
- scores XAU from its own crosses (XAUUSD and the other gold majors the broker
  has). Those scores do not rewrite USD or the other currencies
- scores NDX, SPX and DJI from their own USD charts. Those scores do not rewrite USD
- averages those scores per currency in each window, then blends the windows
  (fast 40%, medium 35%, slow 25%) so the meter reacts in minutes but is not
  fooled by one spike
- maps the blend to 0-100 with a fixed curve (50 = neutral), so a reading means
  the same thing all day instead of being re-scaled to the strongest currency

verdict() is the FIRST confirmation for every HERMES entry. BUY needs the base
currency clearly stronger than the quote; SELL needs it clearly weaker. Gold is
XAU versus the quote, not the opposite of USD: a strong dollar alone is not a
gold sell. Nasdaq and the S&P are judged on their own move versus neutral, not
against the dollar: a strong USD is not an index sell. If the fast (M5) window
points hard the other way, the entry is refused too. If the meter cannot be
computed, or the last tick is older than STALE_S, an entry on a currency pair,
on gold, or on an index is refused (fail closed). A stale index tick blocks
that index only, so a closed index session does not freeze forex. Crypto has
no leg, so the meter cannot judge it and it passes through unchanged.
"""
import math
import time

MAJORS = ["USD", "EUR", "GBP", "JPY", "AUD", "CAD", "CHF", "NZD"]
METALS = ["XAU"]
# Own-chart symbols: scored from their own USD chart, never against USD. The three indices
# plus the broker's two oils (BRNUSD# Brent, WTIUSD# US crude, added 2026-12-10).
INDEXES = ["NDX", "SPX", "DJI", "BRN", "WTI"]
# (label, timeframe name, bars in the move, bars fetched for the volatility read, weight)
WINDOWS = [
    ("M5", "M5", 12, 72, 0.40),
    ("M15", "M15", 16, 96, 0.35),
    ("H1", "H1", 12, 72, 0.25),
]
Z_CAP = 3.0
CURVE = 1.5            # score at which a currency reads 88 (or 12)
MIN_GAP = 20.0         # strength points base must lead quote (BUY) or trail it (SELL)
CADENCE_GAP = 1.0      # a chosen setup only needs the meter to agree. 20 is not a skip.
FAST_VETO_GAP = 15.0   # M5 gap pointing the other way by this much refuses the entry
GOLD_FIRM = 55.0       # do not sell gold while its own hour is at or above this
GOLD_SOFT = 45.0       # do not buy gold while its own hour is at or below this
GOLD_TURN = 4.0        # own hour leading or trailing the blend by this much is a turn
INDEX_FIRM = 55.0      # do not sell an index while its own hour is at or above this
INDEX_SOFT = 45.0      # do not buy an index while its own hour is at or below this
INDEX_TURN = 4.0       # own hour leading or trailing the blend by this much is a turn
MIN_PAIRS = 5          # a currency needs at least this many pairs scored
METAL_MIN_PAIRS = 1    # one gold cross is enough; this broker has five
INDEX_MIN_PAIRS = 1    # one chart is the whole index
STALE_S = 120          # a tick older than this confirms nothing
CACHE_S = 5
GATE_ENABLED = True

_cache = {"t": 0.0, "data": None}


def to_strength(score):
    return round(50.0 + 50.0 * math.tanh(score / CURVE), 1)


def pair_scores(closes, move_bars):
    """Volatility-scaled move of one pair over the last move_bars closed bars.

    closes: bar closes, oldest first, forming bar included. Returns (z, pct) or None.
    """
    try:
        c = [float(x) for x in closes]
    except (TypeError, ValueError):
        return None
    if len(c) < move_bars + 8 or any(x != x or x <= 0 for x in c):
        return None
    rets = [math.log(c[i] / c[i - 1]) for i in range(1, len(c))]
    mean = sum(rets) / len(rets)
    sd = math.sqrt(sum((r - mean) ** 2 for r in rets) / len(rets))
    if sd <= 0:
        return 0.0, 0.0
    move = math.log(c[-1] / c[-1 - move_bars])
    z = move / (sd * math.sqrt(move_bars))
    z = max(-Z_CAP, min(Z_CAP, z))
    pct = (c[-1] / c[-1 - move_bars] - 1.0) * 100.0
    return z, pct


def _rows(names, per_tf, pcts, min_pairs):
    out = []
    for c in names:
        tf_score = {}
        for label, _tf, _m, _f, _w in WINDOWS:
            v = per_tf[label].get(c, [])
            tf_score[label] = (sum(v) / len(v)) if len(v) >= min_pairs else None
        have = [(w, tf_score[l]) for l, _t, _m, _f, w in WINDOWS if tf_score[l] is not None]
        if not have:
            continue
        wsum = sum(w for w, _ in have)
        blend = sum(w * s for w, s in have) / wsum
        p = pcts.get(c) or []
        row = {
            "ccy": c,
            "score": round(blend, 3),
            "strength": to_strength(blend),
            "change_pct": round(sum(p) / len(p), 3) if p else 0.0,
            "m5": None if tf_score["M5"] is None else to_strength(tf_score["M5"]),
            "m15": None if tf_score["M15"] is None else to_strength(tf_score["M15"]),
            "h1": None if tf_score["H1"] is None else to_strength(tf_score["H1"]),
        }
        m5, h1 = row["m5"], row["h1"]
        if m5 is None or h1 is None:
            row["trend"] = "flat"
        elif m5 - row["strength"] > 4 and row["strength"] >= h1 - 2:
            row["trend"] = "rising"
        elif row["strength"] - m5 > 4 and row["strength"] <= h1 + 2:
            row["trend"] = "falling"
        else:
            row["trend"] = "flat"
        out.append(row)
    return out


def _absorb(per_tf, pcts, used, label, base, quote, z, pct, count_used):
    per_tf[label][base].append(z)
    per_tf[label][quote].append(-z)
    if count_used:
        used.add(base + quote)
    if label == "M15":
        pcts[base].append(pct)
        pcts[quote].append(-pct)


def compute(get_closes):
    """get_closes(a, b, tf_name, count) -> (closes, base, quote) or None.

    Returns the meter dict. Pure: the caller supplies the data (MT5 or a test).
    Gold crosses are scored onto XAU only. They do not move the FX currencies.
    Index charts are scored onto NDX, SPX and DJI only. They do not move USD.
    """
    per_tf = {label: {c: [] for c in MAJORS} for label, *_ in WINDOWS}
    pcts = {c: [] for c in MAJORS}
    used = set()
    for label, tf, move_bars, fetch, _w in WINDOWS:
        for i, a in enumerate(MAJORS):
            for b in MAJORS[i + 1:]:
                got = get_closes(a, b, tf, fetch)
                if got is None:
                    continue
                closes, base, quote = got
                r = pair_scores(closes, move_bars)
                if r is None:
                    continue
                z, pct = r
                _absorb(per_tf, pcts, used, label, base, quote, z, pct, True)
    metal_tf = {label: {m: [] for m in METALS} for label, *_ in WINDOWS}
    metal_pct = {m: [] for m in METALS}
    gold_used = set()
    for metal in METALS:
        for label, tf, move_bars, fetch, _w in WINDOWS:
            for major in MAJORS:
                got = get_closes(metal, major, tf, fetch)
                if got is None:
                    continue
                closes, base, quote = got
                r = pair_scores(closes, move_bars)
                if r is None:
                    continue
                z, pct = r
                if base == metal and quote == major:
                    signed, signed_pct = z, pct
                elif quote == metal and base == major:
                    signed, signed_pct = -z, -pct
                else:
                    continue
                metal_tf[label][metal].append(signed)
                gold_used.add(metal + major)
                if label == "M15":
                    metal_pct[metal].append(signed_pct)
    index_tf = {label: {m: [] for m in INDEXES} for label, *_ in WINDOWS}
    index_pct = {m: [] for m in INDEXES}
    index_used = set()
    for name in INDEXES:
        for label, tf, move_bars, fetch, _w in WINDOWS:
            got = get_closes(name, "USD", tf, fetch)
            if got is None:
                continue
            closes, base, quote = got
            r = pair_scores(closes, move_bars)
            if r is None:
                continue
            z, pct = r
            if base == name:
                signed, signed_pct = z, pct
            elif quote == name:
                signed, signed_pct = -z, -pct
            else:
                continue
            index_tf[label][name].append(signed)
            index_used.add(name)
            if label == "M15":
                index_pct[name].append(signed_pct)
    out = _rows(MAJORS, per_tf, pcts, MIN_PAIRS)
    out.extend(_rows(METALS, metal_tf, metal_pct, METAL_MIN_PAIRS))
    out.extend(_rows(INDEXES, index_tf, index_pct, INDEX_MIN_PAIRS))
    out.sort(key=lambda r: r["strength"], reverse=True)
    return {
        "ok": len([r for r in out if r["ccy"] in MAJORS]) >= 6,
        "pairs_used": len(used),
        "gold_pairs": len(gold_used),
        "index_pairs": len(index_used),
        "window": "M5 1h 40% + M15 4h 35% + H1 12h 25%, volatility-scaled, live bar in",
        "time": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "currencies": out,
    }


def pair_legs(symbol):
    """('EUR','USD') for EURUSD#, ('XAU','USD') for gold, ('NDX', None) for an index.

    The index quote is None on purpose: the signal is the index versus neutral,
    not versus USD. A fully missing pair (crypto) is None, not a one-sided leg.
    """
    s = (symbol or "").upper().rstrip("#")
    for name in INDEXES:
        if s == name or s == name + "USD":
            return name, None
    if len(s) == 6 and s[:3] in MAJORS and s[3:] in MAJORS:
        return s[:3], s[3:]
    if s.startswith("XAU"):
        quote = s[3:6]
        if quote in MAJORS:
            return "XAU", quote
        return ("XAU", "USD") if s.endswith("USD") else None
    if s.startswith("XAG") and s.endswith("USD"):
        return (None, "USD")
    return None


def verdict(symbol, side, data, min_gap=None):
    """(allowed, reason). First confirmation for every entry.

    BUY wants base stronger than quote, SELL wants base weaker. Gold BUY wants
    XAU stronger than USD, gold SELL wants XAU weaker. A strong USD alone is
    not a gold sell. An index BUY wants that index clearly above neutral, an
    index SELL wants it clearly below. A strong USD is not an index signal.
    A stale tick confirms nothing. A stale index tick blocks that index only.
    """
    if not GATE_ENABLED:
        return True, "meter_gate_off"
    legs = pair_legs(symbol)
    if legs is None:
        return True, "meter_n/a (no currency leg)"
    if side not in ("BUY", "SELL"):
        return True, "no_side"
    if not data or not data.get("ok"):
        return False, "meter_unavailable"
    if data.get("stale"):
        age = data.get("age_s")
        return False, "meter_stale" if age is None else f"meter_stale ({age:.0f}s)"
    table = {r["ccy"]: r for r in data["currencies"]}
    base, quote = legs
    if base == "XAU" and "gold_age" in data:   # gold has its own clock (daily metals break)
        g = data.get("gold_age")
        if g is None or g > STALE_S:
            return False, "meter_stale" if g is None else f"meter_stale ({g:.0f}s)"
    if quote is None:     # index: own move versus 50, never versus USD
        ages = data.get("index_age")
        if isinstance(ages, dict):
            age = ages.get(base)
            if age is None or age > STALE_S:
                return False, "meter_stale" if age is None else f"meter_stale ({age:.0f}s)"
        b = table.get(base)
        if b is None:
            return False, "meter_missing_" + base
        gap = b["strength"] - 50.0
        fast = None if b.get("m5") is None else b["m5"] - 50.0
        label = f"{base} {b['strength']:.0f}"
    elif base is None:    # silver: USD is the only leg we can read
        q = table.get(quote)
        if q is None:
            return False, "meter_missing_USD"
        gap = 50.0 - q["strength"]
        fast = None if q["m5"] is None else 50.0 - q["m5"]
        label = f"USD {q['strength']:.0f}"
    else:
        b, q = table.get(base), table.get(quote)
        if b is None or q is None:
            return False, "meter_missing_" + (base if b is None else quote)
        gap = b["strength"] - q["strength"]
        fast = None if b["m5"] is None or q["m5"] is None else b["m5"] - q["m5"]
        label = f"{base} {b['strength']:.0f} vs {quote} {q['strength']:.0f}"
    want = gap if side == "BUY" else -gap
    floor = MIN_GAP if min_gap is None else float(min_gap)
    if want < floor:
        return False, f"meter_not_confirming ({label}, need {floor:.0f} pts for {side})"
    if base == "XAU" and b.get("m5") is not None:
        own = b["m5"]
        # 30 Nov: USD was 84 and the blend said sell, while gold's own hour was
        # already 66 and the price was rising. Relative weakness is not a sell.
        if side == "SELL" and (own >= GOLD_FIRM or own - b["strength"] > GOLD_TURN):
            return False, f"meter_gold_rising ({label}, XAU 1h {own:.0f})"
        if side == "BUY" and (own <= GOLD_SOFT or b["strength"] - own > GOLD_TURN):
            return False, f"meter_gold_falling ({label}, XAU 1h {own:.0f})"
    if base in INDEXES and b.get("m5") is not None:
        own = b["m5"]
        # Same shape as the gold loss: a weak blend is not a sell while the
        # index's own hour is already firm, and a strong blend is not a buy
        # while that hour is already soft.
        if side == "SELL" and (own >= INDEX_FIRM or own - b["strength"] > INDEX_TURN):
            return False, f"meter_index_rising ({label}, {base} 1h {own:.0f})"
        if side == "BUY" and (own <= INDEX_SOFT or b["strength"] - own > INDEX_TURN):
            return False, f"meter_index_falling ({label}, {base} 1h {own:.0f})"
    if fast is not None:
        fast_want = fast if side == "BUY" else -fast
        if fast_want <= -FAST_VETO_GAP:
            return False, f"meter_fast_against ({label}, M5 gap {fast:+.0f})"
    return True, f"meter_ok ({label})"


def lean(symbol, data, min_gap=None):
    """(side, gap_points) the meter backs for this symbol right now, or None.

    Picks the side the strength gap points to, then asks verdict() so the same
    thresholds and the fast-window veto apply. None = the meter backs neither side.
    Only meaningful for symbols with a currency leg (see pair_legs).
    """
    legs = pair_legs(symbol)
    if legs is None or not data or not data.get("ok"):
        return None
    table = {r["ccy"]: r for r in data["currencies"]}
    base, quote = legs
    if quote is None:
        b = table.get(base)
        if b is None:
            return None
        gap = b["strength"] - 50.0
    elif base is None:
        q = table.get(quote)
        if q is None:
            return None
        gap = 50.0 - q["strength"]
    else:
        b, q = table.get(base), table.get(quote)
        if b is None or q is None:
            return None
        gap = b["strength"] - q["strength"]
    side = "BUY" if gap > 0 else "SELL"
    ok, _why = verdict(symbol, side, data, min_gap=min_gap)
    return (side, abs(gap)) if ok else None


def make_mt5_fetch(mt5, sym_name):
    """Build the get_closes callable for compute() from a live MT5 module.

    sym_name maps 'EURUSD' to the broker name or None. Keeps the forming bar
    so the last close is the live price, not the last closed bar.
    """
    tfs = {"M5": mt5.TIMEFRAME_M5, "M15": mt5.TIMEFRAME_M15, "H1": mt5.TIMEFRAME_H1}
    names = {}

    def get(a, b, tf, count):
        key = a + b
        if key not in names:
            n = sym_name(a + b)
            if n is not None:
                names[key] = (n, a, b)
            else:
                n = sym_name(b + a)
                names[key] = (n, b, a) if n is not None else None
        hit = names[key]
        if hit is None:
            return None
        n, base, quote = hit
        rates = mt5.copy_rates_from_pos(n, tfs[tf], 0, count + 1)
        if rates is None or len(rates) < 3:
            return None
        return [float(r["close"]) for r in rates], base, quote

    return get


def _symbol_age(mt5, name):
    if not name:
        return None
    try:
        tick = mt5.symbol_info_tick(name)
    except Exception:
        tick = None
    if tick is None:
        return None
    age = time.time() - float(tick.time)
    if age < 0:
        age = 0.0 if age > -30 else None
    return age


def tick_ages(mt5, sym_name, bases):
    """base -> seconds since that symbol's tick. Missing symbols are omitted."""
    ages = {}
    for base in bases:
        age = _symbol_age(mt5, sym_name(base))
        if age is not None:
            ages[base] = age
    return ages


def tick_age(mt5, sym_name):
    """Seconds since the EURUSD tick, or None (forex freshness).

    Gold and index ages stay separate. Gold and the indices pause for an hour
    every day at 22:00 UTC (17:00 New York) while forex keeps trading; on
    2 Dec that pause staled the whole meter and blocked every forex entry.
    A stale gold tick now blocks gold only, like a stale index blocks that index.
    """
    ages = tick_ages(mt5, sym_name, ("EURUSD",))
    return ages.get("EURUSD")


HEAL_WAIT_S = 0.4     # pause after re-selecting symbols, before the one retry
HEAL_EVERY_S = 10
_heal = {"count": 0, "last": None, "error": None, "t": 0.0}


def heal_state():
    """What the self-heal has done so far (for the dashboard and the tests)."""
    return dict(_heal)


def current(mt5, sym_name, force=False):
    """Cached meter from live MT5 data (recomputed at most every CACHE_S seconds).

    Never raises. A bad or stale read triggers one self-heal (re-select the
    meter symbols, wait, read again). If it is still bad the caller gets an
    unusable reading, so verdict() refuses the entry. Failing closed stays.
    """
    now = time.time()
    if not force and _cache["data"] and now - _cache["t"] < CACHE_S and not _cache["data"].get("stale"):
        return _cache["data"]
    data = _read(mt5, sym_name, now)
    # One heal per HEAL_EVERY_S, so a closed market never slows the bot loop.
    if (not data.get("ok") or data.get("stale")) and now - _heal["t"] >= HEAL_EVERY_S:
        _heal["t"] = now
        try:
            import link_watch
            link_watch.heal(mt5, sym_name)
            time.sleep(HEAL_WAIT_S)
            _heal["count"] += 1
            _heal["last"] = time.strftime("%H:%M:%S")
            again = _read(mt5, sym_name, time.time())
            if again.get("ok") and not again.get("stale"):
                data = again
            elif not data.get("ok") and again.get("ok"):
                data = again       # stale but readable beats unreadable
        except Exception as exc:
            _heal["error"] = f"{type(exc).__name__}: {exc}"
    if data["ok"] and not data["stale"]:
        _cache.update(t=time.time(), data=data)
    return data


def _read(mt5, sym_name, now):
    try:
        data = compute(make_mt5_fetch(mt5, sym_name))
    except Exception as exc:
        return {"ok": False, "stale": True, "age_s": None, "index_age": {},
                "currencies": [], "error": f"{type(exc).__name__}: {exc}"}
    age = None
    try:
        age = tick_age(mt5, sym_name)
    except Exception:
        age = None
    data["age_s"] = None if age is None else round(age, 1)
    data["stale"] = age is None or age > STALE_S
    index_age = {}
    try:
        raw = tick_ages(mt5, sym_name, tuple(n + "USD" for n in INDEXES))
        for name in INDEXES:
            key = name + "USD"
            if key in raw:
                index_age[name] = round(raw[key], 1)
    except Exception:
        index_age = {}
    data["index_age"] = index_age
    try:
        gold = tick_ages(mt5, sym_name, ("XAUUSD",))
        data["gold_age"] = None if "XAUUSD" not in gold else round(gold["XAUUSD"], 1)
    except Exception:
        data["gold_age"] = None
    return data


def _check():
    import random
    rnd = random.Random(7)

    def series(drift, n):
        px, out = 1.0, []
        for _ in range(n):
            px *= math.exp(drift + rnd.gauss(0, 0.0004))
            out.append(px)
        return out

    # EUR strong, JPY weak, everything else flat. XAU flat must not move USD.
    bias = {"EUR": 0.0004, "JPY": -0.0004}

    def fake(a, b, tf, count):
        drift = bias.get(a, 0.0) - bias.get(b, 0.0)
        return series(drift, count), a, b

    d = compute(fake)
    assert d["ok"] and d["pairs_used"] == 28, d["pairs_used"]
    assert d["gold_pairs"] == 8, d["gold_pairs"]
    assert d["index_pairs"] == 5, d["index_pairs"]   # NDX, SPX, DJI plus oil BRN and WTI
    t = {r["ccy"]: r for r in d["currencies"]}
    assert "XAU" in t, d["currencies"]
    assert "NDX" in t and "SPX" in t and "DJI" in t, d["currencies"]
    assert "BRN" in t and "WTI" in t, d["currencies"]
    assert pair_legs("BRNUSD#") == ("BRN", None) and pair_legs("WTIUSD#") == ("WTI", None)
    assert pair_legs("DJIUSD#") == ("DJI", None)
    majors = [r for r in d["currencies"] if r["ccy"] not in ("XAU", "NDX", "SPX", "DJI", "BRN", "WTI")]
    assert majors[0]["ccy"] == "EUR", majors[0]
    assert majors[-1]["ccy"] == "JPY", majors[-1]
    assert t["EUR"]["strength"] > 70 and t["JPY"]["strength"] < 30, (t["EUR"], t["JPY"])
    assert 35 < t["CAD"]["strength"] < 65, t["CAD"]
    assert 35 < t["XAU"]["strength"] < 65, t["XAU"]
    assert 35 < t["USD"]["strength"] < 65, t["USD"]

    assert verdict("EURJPY#", "BUY", d)[0] is True
    assert verdict("EURJPY#", "SELL", d)[0] is False
    assert verdict("JPYEUR", "SELL", d)[0] is True
    assert verdict("GBPJPY#", "BUY", d)[0] is True
    assert verdict("GBPJPY#", "SELL", d)[0] is False
    ok, why = verdict("CADCHF#", "BUY", d)
    assert ok is False and why.startswith("meter_not_confirming"), why

    # Flat gold and a flat dollar confirm neither side.
    assert verdict("XAUUSD#", "BUY", d)[0] is False
    assert verdict("XAUUSD#", "SELL", d)[0] is False
    assert pair_legs("XAUUSD#") == ("XAU", "USD")

    # The 30 Nov loss: USD looked strong, so the old meter sold gold while gold
    # itself was rising. That sell is refused. The buy is allowed.
    rising = {"ok": True, "stale": False, "currencies": [
        {"ccy": "USD", "strength": 60.0, "m5": 58.0},
        {"ccy": "XAU", "strength": 84.0, "m5": 86.0},
    ]}
    ok, why = verdict("XAUUSD#", "SELL", rising)
    assert ok is False and "XAU" in why, why
    assert verdict("XAUUSD#", "BUY", rising)[0] is True
    assert lean("XAUUSD#", rising)[0] == "BUY"

    # A real gold sell: XAU is the weak one, not merely a strong dollar.
    weak_gold = {"ok": True, "currencies": [
        {"ccy": "USD", "strength": 70.0, "m5": 68.0},
        {"ccy": "XAU", "strength": 30.0, "m5": 28.0},
    ]}
    assert verdict("XAUUSD#", "SELL", weak_gold)[0] is True
    assert verdict("XAUUSD#", "BUY", weak_gold)[0] is False
    assert lean("XAUUSD#", weak_gold)[0] == "SELL"

    # Missing XAU fails closed. It does not fall back to "sell gold, USD is strong".
    usd_only = {"ok": True, "currencies": [{"ccy": "USD", "strength": 25.0, "m5": 30.0}]}
    ok, why = verdict("XAUUSD#", "BUY", usd_only)
    assert ok is False and why == "meter_missing_XAU", why
    assert lean("XAUUSD#", usd_only) is None

    # A gold rally must not be written back into USD.
    bias_gold = {"EUR": 0.0004, "JPY": -0.0004, "XAU": 0.0012}

    def fake_gold(a, b, tf, count):
        drift = bias_gold.get(a, 0.0) - bias_gold.get(b, 0.0)
        return series(drift, count), a, b

    dg = compute(fake_gold)
    tg = {r["ccy"]: r for r in dg["currencies"]}
    assert tg["XAU"]["strength"] > 70, tg["XAU"]
    assert 35 < tg["USD"]["strength"] < 65, tg["USD"]

    # 30 Nov 05:14 shape: USD 84, XAU blend 54, but the live hour was already 66.
    # The old meter sold that. This one refuses it.
    loss = {"ok": True, "currencies": [
        {"ccy": "USD", "strength": 84.5, "m5": 88.4},
        {"ccy": "XAU", "strength": 53.8, "m5": 65.9},
    ]}
    ok, why = verdict("XAUUSD#", "SELL", loss)
    assert ok is False and why.startswith("meter_gold_rising"), why

    # Fast window pointing hard the other way refuses an otherwise confirmed gold buy.
    fast_against_gold = {"ok": True, "currencies": [
        {"ccy": "XAU", "strength": 70.0, "m5": 68.0},
        {"ccy": "USD", "strength": 45.0, "m5": 88.0},
    ]}
    ok, why = verdict("XAUUSD#", "BUY", fast_against_gold)
    assert ok is False and why.startswith("meter_fast_against"), why

    # A stale tick confirms nothing, gold or forex.
    stale = {"ok": True, "stale": True, "age_s": 400, "currencies": rising["currencies"]}
    ok, why = verdict("XAUUSD#", "BUY", stale)
    assert ok is False and why.startswith("meter_stale"), why
    assert verdict("EURUSD#", "BUY", stale)[0] is False

    # A flat index chart is neutral. One noisy chart is not a currency average,
    # so neutrality is proved on a zero-move series, not on the random walk.
    assert pair_legs("NDXUSD#") == ("NDX", None)
    assert pair_legs("SPXUSD") == ("SPX", None)

    def fake_flat_idx(a, b, tf, count):
        if a in INDEXES or b in INDEXES:
            return [100.0] * count, a, b
        return fake(a, b, tf, count)

    df = compute(fake_flat_idx)
    tf_idx = {r["ccy"]: r for r in df["currencies"]}
    assert tf_idx["NDX"]["strength"] == 50.0, tf_idx["NDX"]
    assert tf_idx["SPX"]["strength"] == 50.0, tf_idx["SPX"]
    assert 35 < tf_idx["USD"]["strength"] < 65, tf_idx["USD"]
    assert verdict("NDXUSD#", "BUY", df)[0] is False
    assert verdict("NDXUSD#", "SELL", df)[0] is False
    assert lean("SPXUSD#", df) is None
    for s in ("SOLUSD", "BTCUSD", "ETHUSD", "BNBUSD", "BCHUSD"):
        assert verdict(s, "BUY", d)[0] is True and "n/a" in verdict(s, "BUY", d)[1]
        assert verdict(s, "BUY", stale)[0] is True

    # A ripping Nasdaq is a buy. It is not written into USD.
    bias_idx = {"EUR": 0.0004, "JPY": -0.0004, "NDX": 0.0012, "SPX": -0.0012}

    def fake_idx(a, b, tf, count):
        drift = bias_idx.get(a, 0.0) - bias_idx.get(b, 0.0)
        return series(drift, count), a, b

    di = compute(fake_idx)
    ti = {r["ccy"]: r for r in di["currencies"]}
    assert ti["NDX"]["strength"] > 70, ti["NDX"]
    assert ti["SPX"]["strength"] < 30, ti["SPX"]
    assert 35 < ti["USD"]["strength"] < 65, ti["USD"]
    assert verdict("NDXUSD#", "BUY", di)[0] is True
    assert verdict("NDXUSD#", "SELL", di)[0] is False
    assert lean("NDXUSD#", di)[0] == "BUY"
    assert verdict("SPXUSD#", "SELL", di)[0] is True
    assert verdict("SPXUSD#", "BUY", di)[0] is False
    assert lean("SPXUSD#", di)[0] == "SELL"

    # Own hour already firm: do not sell a weak blend. Same shape as the gold loss.
    rising_idx = {"ok": True, "currencies": [
        {"ccy": "NDX", "strength": 30.0, "m5": 66.0},
        {"ccy": "USD", "strength": 84.0, "m5": 88.0},
    ]}
    ok, why = verdict("NDXUSD#", "SELL", rising_idx)
    assert ok is False and why.startswith("meter_index_rising"), why
    falling_idx = {"ok": True, "currencies": [
        {"ccy": "SPX", "strength": 70.0, "m5": 40.0},
    ]}
    ok, why = verdict("SPXUSD#", "BUY", falling_idx)
    assert ok is False and why.startswith("meter_index_falling"), why

    # Missing index fails closed. A strong dollar is not a stand-in.
    ok, why = verdict("NDXUSD#", "BUY", {"ok": True, "currencies": [
        {"ccy": "USD", "strength": 20.0, "m5": 20.0}]})
    assert ok is False and why == "meter_missing_NDX", why
    assert lean("NDXUSD#", {"ok": True, "currencies": [{"ccy": "USD", "strength": 20.0, "m5": 20.0}]}) is None

    # A stale index tick blocks that index only, even when the FX meter is fresh.
    stale_idx = {"ok": True, "stale": False, "index_age": {"NDX": 400.0, "SPX": 1.0}, "currencies": [
        {"ccy": "NDX", "strength": 80.0, "m5": 82.0},
        {"ccy": "SPX", "strength": 80.0, "m5": 82.0},
    ]}
    ok, why = verdict("NDXUSD#", "BUY", stale_idx)
    assert ok is False and why.startswith("meter_stale"), why
    assert verdict("SPXUSD#", "BUY", stale_idx)[0] is True
    assert verdict("NDXUSD#", "BUY", stale)[0] is False

    # Fail closed on a currency pair when the meter has no data.
    assert verdict("EURUSD#", "BUY", None) == (False, "meter_unavailable")
    assert verdict("EURUSD#", "BUY", {"ok": False})[0] is False

    # Fast window pointing hard the other way refuses an otherwise confirmed entry.
    fast_against = {"ok": True, "currencies": [
        {"ccy": "EUR", "strength": 70.0, "m5": 40.0},
        {"ccy": "USD", "strength": 45.0, "m5": 60.0}]}
    ok, why = verdict("EURUSD#", "BUY", fast_against)
    assert ok is False and why.startswith("meter_fast_against"), why

    # lean(): the side the meter backs, with its gap; None when it backs neither.
    sd, sg = lean("EURJPY#", d)
    assert sd == "BUY" and sg >= MIN_GAP, (sd, sg)
    assert lean("JPYEUR", d)[0] == "SELL"
    assert lean("CADCHF#", d) is None
    assert lean("SPXUSD#", d) is None and lean("EURUSD#", None) is None and lean("SOLUSD", d) is None
    assert lean("EURUSD#", fast_against) is None
    assert lean("XAUUSD#", stale) is None

    # Too-short or bad data is skipped, never crashes.
    assert pair_scores([1.0] * 5, 12) is None
    assert pair_scores(["x"] * 40, 12) is None
    assert pair_scores([0.0] * 40, 12) is None
    assert pair_scores([1.0] * 40, 12) == (0.0, 0.0)
    assert to_strength(0) == 50.0
    # A 15-point lead fails the 20-point floor and passes the cadence floor.
    thin = {"ok": True, "currencies": [
        {"ccy": "GBP", "strength": 62.0, "m5": 62.0},
        {"ccy": "CHF", "strength": 47.0, "m5": 47.0},
    ]}
    assert verdict("GBPCHF#", "BUY", thin)[0] is False
    ok_thin, why_thin = verdict("GBPCHF#", "BUY", thin, min_gap=CADENCE_GAP)
    assert ok_thin and "meter_ok" in why_thin, why_thin
    assert lean("GBPCHF#", thin) is None
    assert lean("GBPCHF#", thin, min_gap=CADENCE_GAP)[0] == "BUY"
    print("CURRENCY_STRENGTH_OK")


if __name__ == "__main__":
    _check()
