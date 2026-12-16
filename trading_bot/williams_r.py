"""Williams %R gate: enter near the oversold / overbought edge, not mid-move.

Runs second in the entry chain: the currency strength meter first, this gate
next, then every other confirmation. Shared by hermes.py (regular) and
speed_mode.py. It only refuses an entry, it never creates one.

%R = -100 * (highest high - close) / (highest high - lowest low) over PERIOD
CLOSED bars. 0 is the top of the range, -100 the bottom.

  BUY  needs oversold: %R <= OVERSOLD (-80), or it was oversold within the last
       TURN_BARS closed bars and is now turning up but still under BUY_CEIL (-50).
  SELL needs overbought: %R >= OVERBOUGHT (-20), or it was within the last
       TURN_BARS bars and is now turning down but still over SELL_FLOOR (-50).

An optional live price replaces the newest close, so the reading is current.
No usable data refuses, the same as the meter.

Knobs: PERIOD, OVERSOLD, OVERBOUGHT, TURN_BARS, BUY_CEIL, SELL_FLOOR, GATE_ENABLED.
"""

GATE_ENABLED = True
# Trend pullbacks skip this gate (replay 2026-12-04, _replay_pullback_gate.py, 4,369 signals on
# 29 symbols): the gate passed 2.4% of pullbacks, and those won 57% against 64% for the ones
# it refused. Band fades still use it. Set False to put pullbacks back under the gate.
PULLBACK_EXEMPT = True
PERIOD = 14
OVERSOLD = -80.0
OVERBOUGHT = -20.0
TURN_BARS = 3
BUY_CEIL = -50.0
SELL_FLOOR = -50.0


def _f(x):
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return None if x != x else x


def applies(entry_type):
    """True when this entry type must pass the %R gate."""
    if not GATE_ENABLED:
        return False
    return not (PULLBACK_EXEMPT and str(entry_type or "").startswith("pullback"))


def series(highs, lows, closes, period=PERIOD):
    """Williams %R for every bar that has a full window (oldest first), or []."""
    hs = [_f(x) for x in highs]
    ls = [_f(x) for x in lows]
    cs = [_f(x) for x in closes]
    n = min(len(hs), len(ls), len(cs))
    out = []
    for i in range(period - 1, n):
        wh, wl, c = hs[i - period + 1:i + 1], ls[i - period + 1:i + 1], cs[i]
        if c is None or None in wh or None in wl:
            out.append(None)
            continue
        hi, lo = max(wh), min(wl)
        out.append(None if hi <= lo else -100.0 * (hi - c) / (hi - lo))
    return out


def value(highs, lows, closes, price=None, period=PERIOD):
    """Latest %R, with the live price as the newest close when given, or None."""
    hs, ls, cs = list(highs), list(lows), list(closes)
    p = _f(price)
    if p is not None and cs:
        hs.append(p)
        ls.append(p)
        cs.append(p)
    s = series(hs, ls, cs, period)
    return s[-1] if s else None


def verdict(side, highs, lows, closes, price=None):
    """(ok, why). highs/lows/closes are CLOSED bars, oldest first."""
    if not GATE_ENABLED:
        return True, "williams_off"
    if side not in ("BUY", "SELL"):
        return False, "williams_bad_side"
    hs, ls, cs = list(highs), list(lows), list(closes)
    p = _f(price)
    if p is not None and cs:
        hs.append(p)
        ls.append(p)
        cs.append(p)
    s = series(hs, ls, cs)
    if not s or s[-1] is None:
        return False, "williams_no_data"
    now = s[-1]
    recent = [x for x in s[-(TURN_BARS + 1):-1] if x is not None]
    prev = s[-2] if len(s) > 1 else None
    if side == "BUY":
        if now <= OVERSOLD:
            return True, f"oversold (%R {now:.0f})"
        if recent and min(recent) <= OVERSOLD and prev is not None and now > prev and now <= BUY_CEIL:
            return True, f"turning_up_from_oversold (%R {now:.0f})"
        return False, f"williams_not_oversold (%R {now:.0f}, need {OVERSOLD:.0f} or lower for BUY)"
    if now >= OVERBOUGHT:
        return True, f"overbought (%R {now:.0f})"
    if recent and max(recent) >= OVERBOUGHT and prev is not None and now < prev and now >= SELL_FLOOR:
        return True, f"turning_down_from_overbought (%R {now:.0f})"
    return False, f"williams_not_overbought (%R {now:.0f}, need {OVERBOUGHT:.0f} or higher for SELL)"


def _check():
    n = 40
    # Falling then flat low: %R pinned near -100 -> BUY ok, SELL refused.
    closes = [110.0 - i * 0.5 for i in range(n)]
    highs = [c + 0.2 for c in closes]
    lows = [c - 0.2 for c in closes]
    ok, why = verdict("BUY", highs, lows, closes)
    assert ok and why.startswith("oversold"), why
    ok, why = verdict("SELL", highs, lows, closes)
    assert not ok and why.startswith("williams_not_overbought"), why
    # Rising: mirror.
    closes = [100.0 + i * 0.5 for i in range(n)]
    highs = [c + 0.2 for c in closes]
    lows = [c - 0.2 for c in closes]
    ok, why = verdict("SELL", highs, lows, closes)
    assert ok and why.startswith("overbought"), why
    assert not verdict("BUY", highs, lows, closes)[0]
    # Mid-range: neither side.
    closes = [100.0, 110.0] * 10 + [105.0] * 20
    highs = [c + 0.1 for c in closes]
    lows = [c - 0.1 for c in closes]
    assert not verdict("BUY", highs, lows, closes)[0]
    assert not verdict("SELL", highs, lows, closes)[0]
    # A fresh turn up out of oversold still counts for a BUY (a live price can supply it).
    closes = [110.0 - i * 0.5 for i in range(n)]
    highs = [c + 0.2 for c in closes]
    lows = [c - 0.2 for c in closes]
    ok, why = verdict("BUY", highs, lows, closes, price=closes[-1] + 1.6)
    assert ok and why.startswith("turning_up"), why
    # A bounce that already ran past the midline is a late entry.
    assert not verdict("BUY", highs, lows, closes, price=closes[-1] + 5.0)[0]
    # No data / bad side / flat: refuse.
    assert verdict("BUY", [1.0] * 5, [1.0] * 5, [1.0] * 5) == (False, "williams_no_data")
    assert verdict("BUY", [1.0] * 30, [1.0] * 30, [1.0] * 30) == (False, "williams_no_data")
    assert verdict("HOLD", highs, lows, closes)[0] is False
    # Pullbacks are exempt; band fades are not.
    assert applies("keltner_upper_sell") and applies("keltner_lower_buy")
    assert not applies("pullback_buy") and not applies("pullback_sell")
    print("WILLIAMS_R_OK")


if __name__ == "__main__":
    _check()
