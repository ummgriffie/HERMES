"""Small-account profile: bank a small amount at a time, then climb a lot ladder as the balance grows.

Why this exists (journal, 185 closed trades, 2026-11-06..25): trades closed inside
2 minutes netted +$37.47 over 72 trades; every bucket held longer than 2 minutes
was negative (2-5m -$20.16, 5-15m -$66.95, 15-60m -$223.26). The 18:15 gold buy
that made +$5.20 in 78 seconds is that shape. On a $15 account a $5 winner bar is
a third of the balance and almost never prints, so the bar scales with balance.

Pure functions only. hermes.py applies the profile once per scan pass.

Rules:
  * Micro bar: below MICRO_BELOW (default $25) the winner bar is MICRO_BAR (default
    $0.40, 0 turns it off). At 0.01 lot that is about 4 pips on a forex major,
    reachable where $1.00 (10 pips) is not. The reach limit widens to MICRO_REACH_ATR
    for it, so winners take longer than a one-ATR bar would.
  * From MICRO_BELOW up: winner bar = balance / 15, never under $1.00, never over the
    saved bar (the saved settings rule again from the graduation balance up).
  * Below graduation: up to the saved max open trades (5), each setup opens on its
    own as soon as it is ready, and each winner is banked on its own.
  * Below graduation: an entry is taken only when the bar is reachable inside the
    reach limit and is not eaten by the spread. Any symbol that passes may be
    banked at the bar, not just gold.
  * Lot ladder: one 0.01 step per LADDER_USD_PER_STEP dollars of balance, capped
    by LADDER_MAX_LOT. Below graduation it is also capped by the symbol's saved lot.
    Lots only rise as the balance rises, so a small account cannot jump to a big lot.
  * The retest cost cap grows with the balance (10%), never under the saved cap.
Nothing here closes a trade at a loss or creates an entry. It only tightens or
sizes what the existing rules already allow.
"""
import math

ENABLED = True
GRADUATE_BALANCE = 75.0
LADDER_USD_PER_STEP = 30.0
LADDER_MAX_LOT = 0.50
BAR_DIVISOR = 15.0
MIN_BAR = 1.00
ADVERSE_PCT = 0.10
REACH_MAX_ATR = 1.0
SPREAD_MULT = 2.5
MICRO_BAR = 0.40
MICRO_BELOW = 25.0
MICRO_REACH_ATR = 3.0
# Climb to $50. Overlay only: it does not rewrite the saved winner bar or basket.
# On 2026-11-26 the account was $13 and a $0.40 bar was 8 to 16 M1 ATR away, so
# every setup was skipped. $0.25 clears a 0.9-pip major spread and fits inside
# 14 ATR. At $50 the overlay turns off and profile() is the original setup again.
CLIMB_UNTIL = 50.0
CLIMB_BAR = 1.00  # 10 pips at 0.01 lot on a forex major (was 0.25); scales with the lot
CLIMB_REACH_ATR = 14.0
CLIMB_COOLDOWN_S = 15
INDEX_MIN_BALANCE = 25.0
# Leverage sizing (1:1000 account). Margin is rarely the limit, so the lot grows with the
# balance: one extra minimum lot per LEVERAGE_USD_PER_STEP dollars, never past what the
# margin-level rule allows after every leg of the set is open.
LEVERAGE_ENABLED = True
LEVERAGE_USD_PER_STEP = 8.0
LEVERAGE_MAX_MULT = 10
LEVERAGE_MIN_LEVEL_PCT = 400.0
LEVERAGE_ADVERSE_PCT = 0.12
INDEX_PREFIXES = ("SPX", "NDX", "NAS", "US30", "US500", "US100", "USTEC", "DJ", "DAX", "DE40",
                  "GER", "UK100", "FTSE", "JP225", "NIKKEI", "HK50", "AUS200", "FRA40", "EU50", "VIX")


def index_blocked(symbol, balance, min_balance=None):
    """True when symbol is a stock index and the balance is under the index minimum.

    An unreadable balance counts as the smallest account, so the index is blocked.
    """
    floor = _num(INDEX_MIN_BALANCE if min_balance is None else min_balance, 0.0)
    if floor <= 0:
        return False
    name = str(symbol or "").upper().replace("#", "").strip()
    if not name.startswith(INDEX_PREFIXES):
        return False
    return max(_num(balance, 0.0), 0.0) < floor


def _num(value, default=0.0):
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if out == out and out not in (float("inf"), float("-inf")) else default


def profile(balance, base, enabled=None, graduate=None, micro_bar=None):
    """Return the settings to run with this scan.

    base holds the saved values: min_winner, bank_usd, bank_window_min, max_open,
    basket_size, stop_lock, adverse_cap, take_floor, basket_floor.
    An unreadable balance is treated as the smallest account, the safest reading.
    """
    on = ENABLED if enabled is None else enabled
    grad = GRADUATE_BALANCE if graduate is None else graduate
    mbar = _num(MICRO_BAR if micro_bar is None else micro_bar, 0.0)
    bal = max(_num(balance, 0.0), 0.0)
    cap = max(_num(base["adverse_cap"]), round(bal * ADVERSE_PCT, 2))
    out = {
        "tier": "standard",
        "balance": round(bal, 2),
        "bar": _num(base["bank_usd"]),
        "bank_usd": _num(base["bank_usd"]),
        "min_winner": _num(base["min_winner"]),
        "bank_window_min": base["bank_window_min"],
        "bank_all": False,
        "reach_filter": False,
        "reach_atr": REACH_MAX_ATR,
        "max_open": base["max_open"],
        "basket_size": base["basket_size"],
        "stop_lock": _num(base["stop_lock"]),
        "adverse_cap": cap,
        "take_floor": _num(base["take_floor"]),
        "basket_floor": _num(base["basket_floor"]),
        "small": False,
    }
    if not on or bal >= grad:
        return out
    bar = max(MIN_BAR, round(bal / BAR_DIVISOR, 2))
    bar = min(bar, max(_num(base["bank_usd"]), MIN_BAR))
    reach = REACH_MAX_ATR
    if mbar > 0 and bal < _num(MICRO_BELOW, 0.0):
        # The micro bar never exceeds the bar the balance would have given, and never
        # goes under one cent above the winner floor the close guard enforces.
        bar = round(max(min(bar, mbar, _num(base["bank_usd"], mbar)), 0.10), 2)
        reach = max(_num(MICRO_REACH_ATR, REACH_MAX_ATR), REACH_MAX_ATR)
    out.update({
        "tier": "micro" if bal < 40 else "small",
        "bar": bar,
        "bank_usd": bar,
        "min_winner": round(bar - 0.05, 2),
        "bank_all": True,
        "reach_filter": True,
        "reach_atr": reach,
        "max_open": base["max_open"],
        "basket_size": int(_num(base.get("basket_size"), 1)) or 1,
        "stop_lock": round(bar + 0.05, 2),
        "take_floor": bar,
        "basket_floor": bar,
        "small": True,
    })
    return out


def lot_for(config_lot, balance, vol_min, vol_step, vol_max, small,
            usd_per_step=None, max_lot=None):
    """Lot for this symbol and balance. Always at least the broker minimum."""
    per = _num(LADDER_USD_PER_STEP if usd_per_step is None else usd_per_step, LADDER_USD_PER_STEP)
    top = _num(LADDER_MAX_LOT if max_lot is None else max_lot, LADDER_MAX_LOT)
    per = per if per > 0 else LADDER_USD_PER_STEP
    steps = max(int(max(_num(balance), 0.0) // per), 1)
    lot = min(0.01 * steps, top)
    if small:
        lot = min(lot, _num(config_lot, lot) or lot)
    step = _num(vol_step, 0.01) or 0.01
    lot = math.floor(round(lot / step, 6)) * step
    lo = _num(vol_min, 0.01) or 0.01
    lot = max(lot, lo)
    hi = _num(vol_max, 0.0)
    if hi > 0:
        lot = min(lot, hi)
    return round(lot, 2)


# Calculated lot (2026-11-30). The ladder and the margin multiple gave every symbol 0.01 on a
# ~$30 account, so a $1.00 bar sat 16 to 19 M1 ATR away on USDJPY and never printed. The
# lot is now worked out per symbol from the bar: the bigger the lot, the fewer pips the
# bar needs, so the winner prints sooner. Bigger is limited by the saved per-symbol lot,
# the drawdown cap, the spread, the margin headroom and the broker maximum.
SIZER_ENABLED = True
SIZER_TARGET_ATR = 1.5     # size the lot so the bar is about this many M1 ATR away
SIZER_RISK_FRAC = 0.8      # one M1 ATR must stay under this share of the drawdown cap
SIZER_SPREAD_PAD = 1.2     # spread headroom over the SPREAD_MULT the reach rule needs
SIZER_MARGIN_SLOTS = 2     # the 400% margin headroom is shared by this many trades


def sized_lot(bar_usd, atr, tick_size, tick_value, spread_price, vol_min, vol_step, vol_max,
              saved_lot, adverse_cap, margin_per_min, margin_budget, target_atr=None, risk_dist=None):
    """Lot that puts the winner bar about SIZER_TARGET_ATR M1 ATR away, inside every limit.

    Returns {"lot", "limit", "ideal", "dist_atr"} or None when an input is unreadable
    (the caller then keeps the old ladder lot). `limit` names what stopped the lot:
    target (nothing did), saved lot, risk, structure, spread, margin, broker max or floor (the
    broker minimum was already more than a limit allows). Never below the broker minimum.
    risk_dist (2026-12-01): price distance to the structure level (structure_side). When
    given, the drawdown cap must cover that whole distance, in place of one M1 ATR.
    Pure arithmetic: it places nothing.
    """
    bar, a = _num(bar_usd), _num(atr)
    ts, tv = _num(tick_size), _num(tick_value)
    if bar <= 0 or a <= 0 or ts <= 0 or tv <= 0:
        return None
    step = _num(vol_step, 0.01) or 0.01
    lo = _num(vol_min, 0.01) or 0.01
    tgt = _num(SIZER_TARGET_ATR if target_atr is None else target_atr, SIZER_TARGET_ATR)
    if tgt <= 0:
        return None
    usd_per_price = tv / ts                       # dollars per 1.0 of price at 1.0 lot
    ideal = bar / (tgt * a * usd_per_price)       # bar sits tgt ATR away at this lot
    caps = [(ideal, "target")]
    saved = _num(saved_lot)
    if saved > 0:
        caps.append((saved, "saved lot"))
    cap = _num(adverse_cap)
    rd = _num(risk_dist)
    if cap > 0 and rd > 0:
        caps.append((cap / (rd * usd_per_price), "structure"))
    elif cap > 0:
        caps.append((cap * SIZER_RISK_FRAC / (a * usd_per_price), "risk"))
    sp = _num(spread_price)
    if sp > 0:
        caps.append((bar / (SPREAD_MULT * SIZER_SPREAD_PAD * sp * usd_per_price), "spread"))
    mpm, mb = _num(margin_per_min), _num(margin_budget)
    if mpm > 0:
        caps.append((max(mb, 0.0) / mpm * lo, "margin"))
    hi = _num(vol_max)
    if hi > 0:
        caps.append((hi, "broker max"))
    raw, limit = min(caps, key=lambda c: c[0])
    lot = math.floor(round(raw / step, 6)) * step
    if lot < lo:
        lot, limit = lo, "floor"
    lot = round(lot, 2)
    return {"lot": lot, "limit": limit, "ideal": round(ideal, 4),
            "dist_atr": round(bar / (lot * a * usd_per_price), 2),
            "caps": {name: round(v, 4) for v, name in caps}}


def reach_ok(bar_distance, atr, spread_price, max_atr=None):
    """Can the bar be reached fast, and does the spread leave it intact?

    bar_distance: price move worth the bar at this lot. atr: M1 ATR in price.
    spread_price: current spread in price. max_atr: reach limit for this profile
    (the profile's reach_atr); a missing or bad value falls back to REACH_MAX_ATR.
    Returns (ok, why).
    """
    dist, a, sp = _num(bar_distance, 0.0), _num(atr, 0.0), _num(spread_price, 0.0)
    limit = _num(max_atr, 0.0)
    if limit <= 0:
        limit = REACH_MAX_ATR
    if dist <= 0 or a <= 0:
        return False, "reach unknown"
    if dist > a * limit:
        return False, f"bar is {dist / a:.1f} ATR away (limit {limit:.1f})"
    if sp > 0 and dist < sp * SPREAD_MULT:
        return False, f"spread eats the bar (bar {dist / sp:.1f}x spread, need {SPREAD_MULT:.1f}x)"
    return True, f"bar {dist / a:.2f} ATR away"


def apply_climb(prof, balance, base=None, until=None, bar=None, reach=None, cooldown=None):
    """Frequent small winners until the account reaches `until`, then the saved setup.

    At or above the line, `base` (the saved winner bar, basket and leg counts)
    is returned with small-account scaling off. Without `base`, the profile
    already computed is returned unchanged. An unreadable balance is treated
    as still climbing. Nothing here places an order.
    """
    line = _num(CLIMB_UNTIL if until is None else until, CLIMB_UNTIL)
    bal = max(_num(balance, 0.0), 0.0)
    if line > 0 and bal >= line:
        if base is None:
            return prof
        saved = profile(bal, base, enabled=False)
        saved["balance"] = round(bal, 2)
        return saved
    target = _num(CLIMB_BAR if bar is None else bar, CLIMB_BAR)
    # Never above the saved winner bar. The micro tier's own $0.40 is a temporary
    # small-account bar, not the saved one, so it does not cap the 10-pip climb bar.
    ref = base if base is not None else (None if prof.get("tier") == "micro" else prof)
    saved = _num((ref or {}).get("bank_usd"), target)
    target = min(target, saved) if saved > 0 else target
    target = round(max(target, 0.15), 2)
    out = dict(prof)
    out.update({
        "tier": "climb",
        "balance": round(bal, 2),
        "bar": target,
        "bank_usd": target,
        "min_winner": round(target - 0.05, 2),
        "bank_all": True,
        "reach_filter": True,
        "reach_atr": max(_num(CLIMB_REACH_ATR if reach is None else reach, CLIMB_REACH_ATR), 1.0),
        "max_open": int(_num((base or prof).get("max_open"), 1)) or 1,
        "basket_size": int(_num((base or prof).get("basket_size"), 1)) or 1,
        "stop_lock": round(target + 0.05, 2),
        "take_floor": target,
        "basket_floor": target,
        "small": True,
        "cooldown_s": int(_num(CLIMB_COOLDOWN_S if cooldown is None else cooldown, CLIMB_COOLDOWN_S)),
    })
    return out


def leg_margin_budget(equity, used_margin, legs, min_level=None):
    """Margin one leg may use so margin level stays at or above the floor with every leg open."""
    lvl = _num(LEVERAGE_MIN_LEVEL_PCT if min_level is None else min_level, LEVERAGE_MIN_LEVEL_PCT)
    eq = max(_num(equity), 0.0)
    used = max(_num(used_margin), 0.0)
    n = max(int(_num(legs, 1)), 1)
    if lvl <= 0 or eq <= 0:
        return 0.0
    return max(eq / (lvl / 100.0) - used, 0.0) / n


def leverage_mult(balance, equity, used_margin, ref_margin, legs=1, usd_per_step=None, max_mult=None):
    """Whole multiple of the minimum lot the account can carry. Always 1 or more.

    By balance: one step per LEVERAGE_USD_PER_STEP dollars. By margin: how many reference
    minimum lots fit in one leg's margin budget. The smaller of the two, capped.
    An unreadable balance, equity or reference margin gives 1 (the old size).
    """
    if not LEVERAGE_ENABLED:
        return 1
    per = _num(LEVERAGE_USD_PER_STEP if usd_per_step is None else usd_per_step, LEVERAGE_USD_PER_STEP)
    per = per if per > 0 else LEVERAGE_USD_PER_STEP
    cap = max(int(_num(LEVERAGE_MAX_MULT if max_mult is None else max_mult, LEVERAGE_MAX_MULT)), 1)
    ref = _num(ref_margin)
    if ref <= 0:
        return 1
    by_balance = int(max(_num(balance), 0.0) // per)
    by_margin = int(leg_margin_budget(equity, used_margin, legs) // ref)
    return max(1, min(by_balance, by_margin, cap))


def leverage_scale(prof, mult):
    """Attach lot_mult. Small tiers also scale the dollar bars so the pip move stays the same.

    The standard tier keeps its saved dollars: a bigger lot only reaches them in fewer pips.
    """
    m = max(int(_num(mult, 1)), 1)
    out = dict(prof)
    out["lot_mult"] = m
    if m <= 1 or not prof.get("small"):
        return out
    for key in ("bar", "bank_usd", "min_winner", "stop_lock", "take_floor", "basket_floor"):
        out[key] = round(_num(prof.get(key)) * m, 2)
    bal = max(_num(prof.get("balance")), 0.0)
    cap = _num(prof.get("adverse_cap"))
    out["adverse_cap"] = max(cap, min(round(cap * m, 2), round(bal * LEVERAGE_ADVERSE_PCT, 2)))
    return out


def _check():
    base = {"min_winner": 5.0, "bank_usd": 5.10, "bank_window_min": 10, "max_open": 5,
            "basket_size": 1, "stop_lock": 6.5, "adverse_cap": 1.5,
            "take_floor": 5.0, "basket_floor": 50.0}
    # The $15 account: $0.40 micro bar, one trade, one leg, winners clear $0.35, wide reach.
    p = profile(15.46, base)
    assert p["tier"] == "micro" and p["bar"] == 0.40 and p["min_winner"] == 0.35, p
    assert p["reach_atr"] == 3.0 and p["stop_lock"] == 0.45 and p["take_floor"] == 0.40, p
    p15 = profile(15.0, base)
    assert p15["bar"] == 0.40 and p15["min_winner"] == 0.35 and p15["stop_lock"] == 0.45
    assert p15["max_open"] == 5 and p15["basket_size"] == 1 and p15["bank_all"] and p15["reach_filter"]
    assert p15["adverse_cap"] == 1.5 and p15["take_floor"] == 0.40 and p15["basket_floor"] == 0.40
    # Micro bar off: the old $1 floor returns.
    off = profile(15.0, base, micro_bar=0)
    assert off["bar"] == 1.0 and off["reach_atr"] == REACH_MAX_ATR and off["min_winner"] == 0.95
    assert profile(15.46, base, micro_bar=0)["bar"] == 1.03
    # A bad balance reads as the smallest account.
    assert profile(3, base)["bar"] == 0.40
    for bad in (None, "x", float("nan"), -5):
        q = profile(bad, base)
        assert q["tier"] == "micro" and q["bar"] == 0.40, bad
    # The micro bar ends at $25 and the balance rule resumes, with the normal reach limit.
    assert profile(24.99, base)["bar"] == 0.40 and profile(24.99, base)["reach_atr"] == 3.0
    assert profile(25, base)["bar"] == 1.67 and profile(25, base)["reach_atr"] == REACH_MAX_ATR
    assert profile(45, base)["bar"] == 3.0 and profile(45, base)["tier"] == "small"
    assert profile(74.99, base)["bar"] == 5.0
    # A smaller saved bar is never raised by the micro bar.
    tiny = dict(base, bank_usd=0.30, min_winner=0.25)
    assert profile(15, tiny)["bar"] == 0.30
    # Graduation: the saved settings rule again, nothing tightened.
    g = profile(75, base)
    assert g["tier"] == "standard" and g["bar"] == 5.10 and g["min_winner"] == 5.0
    assert g["max_open"] == 5 and g["basket_size"] == 1 and not g["bank_all"] and not g["reach_filter"]
    # A lower saved bar is never raised.
    low = dict(base, bank_usd=2.0)
    assert profile(60, low)["bar"] == 2.0
    # The cap grows with the balance and never drops under the saved cap.
    assert profile(500, base)["adverse_cap"] == 50.0
    assert profile(10, base)["adverse_cap"] == 1.5
    # Switch off: the saved settings rule at any balance.
    assert profile(15, base, enabled=False)["tier"] == "standard"
    # The bar can never sit under the minimum winner the close guard enforces,
    # and it never falls as the balance rises.
    prev = 0.0
    for b in (1, 15, 24, 24.99, 25, 30, 40, 60, 74):
        q = profile(b, base)
        assert q["bank_usd"] > q["min_winner"] and q["stop_lock"] > q["min_winner"], b
        assert q["bar"] >= prev, b
        prev = q["bar"]

    # Lot ladder: 0.01 per $30, capped, snapped to the broker step, never under the minimum.
    assert lot_for(0.02, 15.46, 0.01, 0.01, 100, True) == 0.01
    assert lot_for(0.05, 59.9, 0.01, 0.01, 100, True) == 0.01
    assert lot_for(0.05, 60, 0.01, 0.01, 100, True) == 0.02
    assert lot_for(0.02, 74, 0.01, 0.01, 100, True) == 0.02       # saved lot caps a small account
    assert lot_for(0.02, 300, 0.01, 0.01, 100, False) == 0.10     # standard tier climbs past it
    assert lot_for(0.02, 1100, 0.01, 0.01, 100, False) == 0.36
    assert lot_for(0.02, 100000, 0.01, 0.01, 100, False) == 0.5   # ladder max
    assert lot_for(0.1, 15, 0.1, 0.1, 100, True) == 0.1           # index minimum stays the minimum
    assert lot_for(0.02, 40, 0.05, 0.05, 100, False) == 0.05      # snaps down, then up to the broker minimum
    assert lot_for(0.02, 150, 0.01, 0.05, 100, False) == 0.05     # 0.05 snaps to the step
    assert lot_for(0.02, 1100, 0.01, 0.01, 0.2, False) == 0.2     # broker maximum
    assert lot_for(0.02, "x", 0.01, 0.01, 100, True) == 0.01
    # A lot can never go down as the balance goes up.
    prev = 0
    for b in range(0, 2000, 7):
        cur = lot_for(0.05, b, 0.01, 0.01, 100, b < 75)
        assert cur >= prev - 1e-9 or b == 75, (b, cur, prev)
        prev = cur

    # Reach: the bar must be inside the limit and not eaten by the spread.
    assert reach_ok(1.0, 1.6, 0.2)[0]                 # gold 0.01 lot: $1 move, ATR 1.6, spread 0.2
    assert not reach_ok(1.0, 0.8, 0.2)[0]             # bar further than one ATR
    assert not reach_ok(1.0, 3.0, 0.5)[0]             # spread is half the bar
    assert not reach_ok(None, 1.0, 0.1)[0] and not reach_ok(1.0, 0, 0.1)[0]
    assert not reach_ok("x", "y", "z")[0]
    # The wider limit: 4 pips against a 1.46-pip ATR is 2.7 ATR, in at 3.0, out at 1.0.
    assert not reach_ok(0.00040, 0.000146, 0.00010)[0]
    assert reach_ok(0.00040, 0.000146, 0.00010, max_atr=3.0)[0]
    assert not reach_ok(0.00050, 0.000146, 0.00010, max_atr=3.0)[0]           # 3.4 ATR
    assert not reach_ok(0.00040, 0.000146, 0.00020, max_atr=3.0)[0]           # spread 2 pips eats 4
    assert not reach_ok(0.00040, 0.000146, 0.00010, max_atr="x")[0]           # bad limit -> 1.0
    assert not reach_ok(0.00040, 0.000146, 0.00010, max_atr=-2)[0]
    # Spread multiple is 2.5x: the 2.6x to 2.8x spreads the log showed now pass, 2.4x and worse do not.
    assert SPREAD_MULT == 2.5
    assert reach_ok(0.00040, 0.000146, 0.000150, max_atr=5.0)[0]              # 2.67x spread
    assert not reach_ok(0.00040, 0.000146, 0.000170, max_atr=5.0)[0]          # 2.35x spread
    assert not reach_ok(0.00040, 0.000146, 0.000200, max_atr=5.0)[0]          # 2.0x spread
    # Indices stay out below INDEX_MIN_BALANCE; forex and gold are never touched.
    assert index_blocked("SPXUSD#", 15.46) and index_blocked("NDXUSD#", 24.99)
    assert not index_blocked("SPXUSD#", 25) and not index_blocked("NDXUSD#", 300)
    assert index_blocked("SPXUSD#", None) and index_blocked("SPXUSD#", "x")
    for fx in ("EURUSD#", "USDJPY#", "USDCHF#", "XAUUSD#", "GBPJPY#", "", None):
        assert not index_blocked(fx, 5), fx
    assert not index_blocked("SPXUSD#", 5, min_balance=0)
    # Climb: small and frequent under $50, original profile again at $50.
    climbed = apply_climb(profile(13.0, base), 13.0)
    assert climbed["tier"] == "climb" and climbed["bar"] == 1.00 and climbed["min_winner"] == 0.95
    assert climbed["max_open"] == 5 and climbed["basket_size"] == 1 and climbed["bank_all"]
    assert climbed["reach_atr"] == 14.0 and climbed["cooldown_s"] == 15 and climbed["stop_lock"] == 1.05
    assert apply_climb(profile(49.99, base), 49.99)["tier"] == "climb"
    handed = apply_climb(profile(50.0, base), 50.0, base)
    assert handed["tier"] == "standard" and handed["bar"] == 5.10 and handed["max_open"] == 5, handed
    assert handed["basket_size"] == 1 and not handed["reach_filter"] and "cooldown_s" not in handed
    original = apply_climb(profile(80.0, base), 80.0, base)
    assert original["tier"] == "standard" and original["bar"] == 5.10 and original["max_open"] == 5
    assert apply_climb(profile(None, base), None)["tier"] == "climb"
    # The $1.00 (10 pip) bar a live-tape major can reach, and a wide-spread cross that cannot.
    eurusd = (1.00 / 0.01) * 0.00001
    assert reach_ok(eurusd, 0.00025, 0.00009, max_atr=14.0)[0]
    assert not reach_ok(eurusd, 0.00025, 0.00009, max_atr=1.0)[0]
    assert not reach_ok(eurusd, 0.000021, 0.00009, max_atr=14.0)[0]  # dead tape: skipped, not chased
    assert not reach_ok(eurusd, 0.00025, 0.00045, max_atr=14.0)[0]  # 4.5 pip spread eats the bar
    print("SMALL_ACCOUNT_OK")


if __name__ == "__main__":
    _check()
