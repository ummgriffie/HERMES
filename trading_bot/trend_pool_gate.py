"""TREND-POOL GATE (2026-12-15): no counter-trend forex entry under an untaken daily pool.

Why: on 12-15 HERMES sold EURCHF and GBPCHF while the H1 trend (EMA50 > EMA200) was UP and today's high
and the previous day's high were still untaken above. Price went up, raided both highs, and the sells
sat in drawdown. The Commander: "that cannot happen again".

Rule: refuse a SELL when the H1 trend is UP and an established buy-side pool sits above price, and the
mirror: refuse a BUY when the H1 trend is DOWN and an established sell-side pool sits below price.
  Established pool above = the previous server day's high while today has not traded through it, or
  today's high once it has stood untouched for AGE_MIN minutes. When price raids it the pool is gone,
  so the trade is allowed again (the correct side of the sweep) until a new pool forms.

Replay `_replay_trend_pool.py --atr` (66 days of M1, 13 symbols, spread charged, target 1 M15 ATR):
  forex, blocked vs kept, half 1 / half 2:
    TP within 60 min   29.5 / 29.1 %   vs 30.9 / 30.8 %
    TP within 8 h      72.5 / 72.4 %   vs 73.8 / 73.1 %
    median worst drawdown 1.56 vs 1.48 targets
  Worse in both halves on both measures, so forex is ON. The edge is small (about 1.5 points).
  Gold and oil were NOT consistent across the halves, so they are off. Nearer-distance versions
  (pool within 1, 2 or 4 ATR) did not pass on forex, so there is no distance limit.

A veto only. It never closes, moves or sizes anything; unreadable data passes.
"""
import math

ENABLED = True
AGE_MIN = 60
EMA_FAST, EMA_SLOW = 50, 200


def applies(symbol):
    s = str(symbol or "").upper().replace("#", "")
    ccy = ("USD", "EUR", "GBP", "JPY", "CHF", "CAD", "AUD", "NZD")
    return len(s) == 6 and s[:3] in ccy and s[3:] in ccy


def _ema(vals, n):
    k = 2.0 / (n + 1)
    e = vals[0]
    for v in vals[1:]:
        e = v + (e - v) * (1 - k)
    return e


def h1_trend(closes):
    """+1 up, -1 down, 0 flat/unknown, from COMPLETED H1 closes (oldest first)."""
    if len(closes) < EMA_SLOW:
        return 0
    d = _ema(closes, EMA_FAST) - _ema(closes, EMA_SLOW)
    return 1 if d > 0 else -1 if d < 0 else 0


def pools(times, highs, lows, price, age=AGE_MIN):
    """(above, below): nearest established pool on each side of price, or None.
    times/highs/lows: completed M1 bars, oldest first (server seconds)."""
    if not times:
        return None, None
    day = int(times[-1]) // 86400
    today = [i for i, t in enumerate(times) if int(t) // 86400 == day]
    prev = [i for i, t in enumerate(times) if int(t) // 86400 < day]
    if not today:
        return None, None
    pday = int(times[prev[-1]]) // 86400 if prev else None
    prev = [i for i in prev if int(times[i]) // 86400 == pday]
    th = max(highs[i] for i in today)
    tl = min(lows[i] for i in today)
    thi = max(i for i in today if highs[i] == th)
    tli = max(i for i in today if lows[i] == tl)
    last = len(times) - 1
    above = below = None
    if prev:
        ph = max(highs[i] for i in prev)
        pl = min(lows[i] for i in prev)
        if th < ph:
            above = ph
        if tl > pl:
            below = pl
    if last - thi >= age and th > price:
        above = th if above is None else min(above, th)
    if last - tli >= age and tl < price:
        below = tl if below is None else max(below, tl)
    return above, below


def verdict(side, trend, above, below):
    if not ENABLED:
        return True, "trend_pool_off"
    if side not in ("BUY", "SELL"):
        return False, "trend_pool_bad_side"
    if side == "SELL" and trend == 1 and above is not None:
        return False, f"sell_against_up_trend_under_untaken_pool {above:.5g} (wait for the sweep)"
    if side == "BUY" and trend == -1 and below is not None:
        return False, f"buy_against_down_trend_over_untaken_pool {below:.5g} (wait for the sweep)"
    return True, "trend_pool_ok"


def live_verdict(mt5, symbol, side, price):
    """verdict on live broker bars. Never raises; an error passes."""
    if not ENABLED:
        return True, "trend_pool_off"
    if not applies(symbol):
        return True, "trend_pool_not_for_symbol"
    try:
        h1 = mt5.copy_rates_from_pos(symbol, mt5.TIMEFRAME_H1, 1, 400)
        m1 = mt5.copy_rates_from_pos(symbol, mt5.TIMEFRAME_M1, 1, 3200)
        if h1 is None or m1 is None or len(h1) < EMA_SLOW or len(m1) < 200:
            return True, "trend_pool_no_data"
        trend = h1_trend([float(r["close"]) for r in h1])
        above, below = pools([int(r["time"]) for r in m1], [float(r["high"]) for r in m1],
                             [float(r["low"]) for r in m1], float(price))
        return verdict(side, trend, above, below)
    except Exception as e:
        return True, f"trend_pool_skipped: {e}"


def _check():
    # day 0 = bars 0..1439, day 1 starts at bar 1440; 1 bar = 60 s
    n = 1600
    t = [i * 60 for i in range(n)]
    hi = [100.1] * n
    lo = [99.9] * n
    hi[100] = 101.0                          # previous-day high, untaken today
    lo[200] = 99.0                           # previous-day low, untaken today
    ab, be = pools(t, hi, lo, 100.0)
    assert ab == 101.0 and be == 99.0, (ab, be)
    ok, why = verdict("SELL", 1, ab, be)
    assert not ok and "up_trend" in why, why     # the 12-15 CHF case: refused
    assert verdict("SELL", -1, ab, be)[0] is True     # with the trend: allowed
    ok, why = verdict("BUY", -1, ab, be)
    assert not ok and "down_trend" in why, why
    assert verdict("BUY", 1, ab, be)[0] is True
    hi2 = list(hi); hi2[1460] = 101.2            # today raids the prev-day high
    ab2, _ = pools(t[:1470], hi2[:1470], lo[:1470], 100.0)
    assert ab2 is None, ab2                      # swept -> the sell is allowed again
    assert verdict("SELL", 1, ab2, None)[0] is True
    ab3, _ = pools(t, hi2, lo, 100.0)            # the new high has stood 60+ min -> a pool again
    assert ab3 == 101.2, ab3
    assert verdict("SELL", 1, None, None)[0] is True
    assert verdict("HOLD", 1, None, None)[0] is False
    assert h1_trend([1.0 + i * 0.01 for i in range(300)]) == 1
    assert h1_trend([5.0 - i * 0.01 for i in range(300)]) == -1
    assert h1_trend([1.0] * 50) == 0
    assert applies("EURCHF#") and applies("GBPCHF#")
    assert not applies("XAUUSD#") and not applies("WTIUSD#") and not applies("SPXUSD#")

    class _FakeMT5:
        TIMEFRAME_M1, TIMEFRAME_H1 = 1, 60

        def copy_rates_from_pos(self, *a):
            raise RuntimeError("no broker")
    assert live_verdict(_FakeMT5(), "EURCHF#", "SELL", 1.0)[0] is True    # broker failure never blocks
    assert live_verdict(_FakeMT5(), "XAUUSD#", "SELL", 1.0)[1] == "trend_pool_not_for_symbol"
    global ENABLED
    ENABLED = False
    assert verdict("SELL", 1, 101.0, None)[0] is True
    ENABLED = True
    print("TREND_POOL_GATE_OK")


if __name__ == "__main__":
    _check()
