"""Fast-setup gate: trade with the hour's move and do not chase the last few bars.

2026-11-30: a GBPJPY short and an AUDUSD short sat red for hours. Replaying 69 past HERMES forex
trades (study files _study_drawdown*.py) showed that the trades which paid fast entered WITH the last
hour's move after a small counter-move, and the ones that bled entered against the hour or chased.
This gate only refuses an entry, it never creates one. It reads CLOSED M1 bars, oldest first.

Both must hold:
  1. HOUR MOVE: the close moved at least HOUR_MIN_ATR M1 ATR in the trade's direction over the last
     HOUR_BARS closed bars (SELL: price fell over the hour, BUY: price rose).
  2. NO CHASE: over the last DRIFT_BARS closed bars price has not already run more than
     DRIFT_MAX_ATR M1 ATR in the trade's direction.

Measured on those 69 trades (older half / newer half): the rule kept 16 of 34 and 11 of 35, blocked
8 of 9 and 14 of 19 slow or bleeding trades, and net P/L of the kept set was +$14.7 and +$29.7 against
-$18.8 and +$19.4 for all. About half of the fast winners are skipped too. The sample is small.

Knobs: GATE_ENABLED, HOUR_BARS, HOUR_MIN_ATR, DRIFT_BARS, DRIFT_MAX_ATR, ATR_BARS, MIN_BARS.
"""

GATE_ENABLED = True
HOUR_BARS = 60
HOUR_MIN_ATR = 1.0
DRIFT_BARS = 3
DRIFT_MAX_ATR = 0.1
ATR_BARS = 14
MIN_BARS = HOUR_BARS + 2


def _f(x):
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return None if x != x else x


def _atr(highs, lows, closes, n=ATR_BARS):
    tr = [highs[0] - lows[0]]
    for i in range(1, len(closes)):
        tr.append(max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1])))
    tail = tr[-n:]
    return sum(tail) / len(tail) if tail else 0.0


def measures(side, highs, lows, closes):
    """(hour_move_atr, drift_atr, atr) in the trade's direction, or None when the data is unusable."""
    hs = [_f(x) for x in highs]
    ls = [_f(x) for x in lows]
    cs = [_f(x) for x in closes]
    if len(cs) < MIN_BARS or None in hs or None in ls or None in cs:
        return None
    a = _atr(hs, ls, cs)
    if not a or a <= 0:
        return None
    s = 1.0 if side == "BUY" else -1.0
    hour = s * (cs[-1] - cs[-1 - HOUR_BARS]) / a
    drift = s * (cs[-1] - cs[-1 - DRIFT_BARS]) / a
    return hour, drift, a


def verdict(side, highs, lows, closes):
    """(ok, why). highs/lows/closes are CLOSED bars, oldest first."""
    if not GATE_ENABLED:
        return True, "structure_gate_off"
    if side not in ("BUY", "SELL"):
        return False, "structure_bad_side"
    m = measures(side, highs, lows, closes)
    if m is None:
        return False, "structure_no_data"
    hour, drift, _a = m
    if hour < HOUR_MIN_ATR:
        return False, f"against_the_hour ({hour:+.1f} ATR over {HOUR_BARS} bars, need {HOUR_MIN_ATR:+.1f})"
    if drift > DRIFT_MAX_ATR:
        return False, f"chasing ({drift:+.1f} ATR in the last {DRIFT_BARS} bars, max {DRIFT_MAX_ATR:+.1f})"
    return True, f"with_the_hour ({hour:+.1f} ATR, last {DRIFT_BARS} bars {drift:+.1f})"


def _series(closes):
    highs = [c + 0.1 for c in closes]
    lows = [c - 0.1 for c in closes]
    return highs, lows, closes


def _check():
    # An hour-long fall, then a small bounce: SELL is with the hour and not chasing.
    fall = [200.0 - i * 0.3 for i in range(70)]
    fall[-3:] = [fall[-4] + 0.05, fall[-4] + 0.10, fall[-4] + 0.08]
    h, l, c = _series(fall)
    ok, why = verdict("SELL", h, l, c)
    assert ok and why.startswith("with_the_hour"), why
    # The same series is against the hour for a BUY.
    ok, why = verdict("BUY", h, l, c)
    assert not ok and why.startswith("against_the_hour"), why

    # Hour-long fall, and the last 3 bars drop hard: a SELL there is chasing.
    chase = [200.0 - i * 0.3 for i in range(70)]
    chase[-1] -= 1.5
    h, l, c = _series(chase)
    ok, why = verdict("SELL", h, l, c)
    assert not ok and why.startswith("chasing"), why

    # Flat hour: no move either way, both sides refused.
    flat = [100.0 + (0.05 if i % 2 else -0.05) for i in range(70)]
    h, l, c = _series(flat)
    assert not verdict("SELL", h, l, c)[0] and not verdict("BUY", h, l, c)[0]

    # BUY mirror of the clean SELL case.
    rise = [100.0 + i * 0.3 for i in range(70)]
    rise[-3:] = [rise[-4] - 0.05, rise[-4] - 0.10, rise[-4] - 0.08]
    h, l, c = _series(rise)
    ok, why = verdict("BUY", h, l, c)
    assert ok, why

    # Thin data, NaN, bad side, and the off switch.
    assert verdict("SELL", h[:10], l[:10], c[:10]) == (False, "structure_no_data")
    bad = list(c)
    bad[-1] = float("nan")
    assert verdict("SELL", h, l, bad) == (False, "structure_no_data")
    assert verdict("HOLD", h, l, c) == (False, "structure_bad_side")
    global GATE_ENABLED
    GATE_ENABLED = False
    assert verdict("SELL", h[:10], l[:10], c[:10])[0]
    GATE_ENABLED = True
    print("STRUCTURE_GATE_OK")


if __name__ == "__main__":
    _check()
