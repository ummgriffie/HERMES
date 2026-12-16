"""Gold fast-target gate: send a gold entry only when its take-profit is close in M1 ATR terms.

The Commander, 2026-12-13: lock in more trades like HERMES's 2-minute gold win (ticket 1171845,
SELL 0.01, +$4.62 in 120 s), whatever the setup. The study (_study_gold_fast_tp.py, report
gold_fast_tp_study_2026-12-13.md) found the setup matters less than the market's speed: with the
50 pip target (5.00 of price) within 2.5 live M1 ATR20, gold reached it inside 15 minutes about
43-45% of the time on 60 days of bars, against about 29-30% ungated, in both halves of the history.
At 4+ ATR it was 11-13%. The 2-minute win was 2.22 ATR away. Places no orders.
"""

MAX_REACH_ATR = 2.5


def reach_atr(target_dist, atr):
    """How many M1 ATR the take-profit sits from the fill, or None if either is unreadable."""
    try:
        d, a = float(target_dist), float(atr)
    except (TypeError, ValueError):
        return None
    if d != d or a != a or d <= 0 or a <= 0:
        return None
    return d / a


def verdict(target_dist, atr, max_reach=None):
    """(ok, why). Unreadable data passes, so a bad feed never silently stops gold."""
    cap = MAX_REACH_ATR if max_reach is None else float(max_reach)
    r = reach_atr(target_dist, atr)
    if r is None or cap <= 0:
        return True, "reach_unknown"
    if r > cap:
        return False, f"tp_too_far ({r:.1f} ATR, need <= {cap:.1f}: gold too slow for a fast target)"
    return True, f"tp_reach {r:.1f} ATR"


if __name__ == "__main__":
    ok, why = verdict(5.0, 2.26)            # the 2-minute win: 2.22 ATR
    assert ok, why
    ok, why = verdict(5.0, 1.2)             # calm gold: 4.2 ATR
    assert not ok and "tp_too_far" in why, why
    assert verdict(5.0, 2.0)[0]             # exactly 2.5 passes
    assert verdict(None, 2.0)[0] and verdict(5.0, 0)[0] and verdict(5.0, float("nan"))[0]
    assert verdict(5.0, 1.2, max_reach=0)[0]   # 0 turns the gate off
    assert not verdict(5.0, 2.3, max_reach=2.0)[0]
    print("GOLD_REACH_OK")
