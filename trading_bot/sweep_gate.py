"""SWEEP GATE (2026-12-15): don't enter right in front of an untaken liquidity pool.

Why: the Commander wants HERMES on the correct side of liquidity sweeps, in profit and hitting TP
instead of sitting through drawdown. Replay `_replay_sweep_side.py` (60 days of M1, 13 symbols, spread
charged, no stop, target 1 M15 ATR) tagged every entry:

  PREY  a BUY while the lowest low of the last 2 hours (M1 bars 17-120 back) is still untaken and sits
        within 0.75 M15 ATR under price; a SELL while the 2-hour high is untaken within 0.75 ATR above.
        Price tends to go and raid that pool first, so the trade starts in drawdown.

  TP within 60 min   PREY vs everything else, half 1 / half 2 of the history
    forex  26.9 / 24.8 %  vs CLEAR 30.5 / 30.5 %   (median 98 min to TP vs 79)
    oil    33.6 / 32.4 %  vs CLEAR 38.6 / 39.3 %   (median 71 vs 59)
    gold   38.1 / 30.0 %  vs CLEAR 37.5 / 39.9 %   -> NOT consistent, so gold is off by default
  After the pool is raided and price closes back (SWEPT) the TP rate was slightly higher than CLEAR
  (forex 33.0 / 32.5 %), so a refused trade becomes allowed again once the sweep has happened.
  "Buying right after the highs were swept" was NOT worse, so it is not refused.

A veto only. It never closes, moves or sizes anything; unreadable data passes.
"""
import math

ENABLED = True
GOLD_ENABLED = False        # failed the both-halves test on gold
POOL_FROM, POOL_TO, RECENT = 120, 16, 16
NEAR_ATR = 0.75


def applies(symbol):
    s = str(symbol or "").upper().replace("#", "")
    if s.startswith("XAU"):
        return GOLD_ENABLED
    if s.startswith(("WTI", "BRN")):
        return True
    ccy = ("USD", "EUR", "GBP", "JPY", "CHF", "CAD", "AUD", "NZD")
    return len(s) == 6 and s[:3] in ccy and s[3:] in ccy


def m15_atr(highs, lows, closes, n=14):
    """Wilder-style ATR on completed M15 bars (oldest first). None if too short."""
    if len(closes) < n + 2:
        return None
    a = None
    for i in range(1, len(closes)):
        tr = max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1]))
        a = tr if a is None else a + (tr - a) / n
    return a


def verdict(side, highs, lows, price, atr):
    """(ok, why). highs/lows: completed M1 bars, oldest first, the last one is the bar before entry.
    Refuses only PREY: the pool on the losing side is untaken and within NEAR_ATR of price."""
    if not ENABLED:
        return True, "sweep_gate_off"
    if side not in ("BUY", "SELL"):
        return False, "sweep_gate_bad_side"
    try:
        price, atr = float(price), float(atr)
    except (TypeError, ValueError):
        return True, "sweep_no_data"
    if len(highs) < POOL_FROM or len(lows) < POOL_FROM or not atr > 0 or math.isnan(price):
        return True, "sweep_no_data"
    n = len(lows)
    pool = slice(n - POOL_FROM, n - POOL_TO)          # 104 bars ending 16 bars before the last
    rec = slice(n - RECENT, n)
    if side == "BUY":
        pool_lo = min(lows[pool])
        if min(lows[rec]) >= pool_lo and price - pool_lo <= NEAR_ATR * atr:
            return False, (f"buy_above_untaken_low (2h low {pool_lo:.5g} untouched, "
                           f"{(price - pool_lo) / atr:.2f} ATR under price; wait for the sweep)")
        return True, "sweep_ok"
    pool_hi = max(highs[pool])
    if max(highs[rec]) <= pool_hi and pool_hi - price <= NEAR_ATR * atr:
        return False, (f"sell_under_untaken_high (2h high {pool_hi:.5g} untouched, "
                       f"{(pool_hi - price) / atr:.2f} ATR over price; wait for the sweep)")
    return True, "sweep_ok"


def live_verdict(mt5, symbol, side, price):
    """verdict on live broker bars. Never raises; an error passes."""
    if not ENABLED:
        return True, "sweep_gate_off"
    if not applies(symbol):
        return True, "sweep_gate_not_for_symbol"
    try:
        m1 = mt5.copy_rates_from_pos(symbol, mt5.TIMEFRAME_M1, 1, POOL_FROM + 10)
        m15 = mt5.copy_rates_from_pos(symbol, mt5.TIMEFRAME_M15, 1, 60)
        if m1 is None or m15 is None or len(m1) < POOL_FROM or len(m15) < 20:
            return True, "sweep_no_data"
        atr = m15_atr([float(r["high"]) for r in m15], [float(r["low"]) for r in m15],
                      [float(r["close"]) for r in m15])
        if atr is None:
            return True, "sweep_no_data"
        return verdict(side, [float(r["high"]) for r in m1], [float(r["low"]) for r in m1], price, atr)
    except Exception as e:
        return True, f"sweep_gate_skipped: {e}"


def _check():
    n = 130
    hi = [100.1] * n
    lo = [99.9] * n
    lo[60] = 99.5                                     # 2h low, inside the pool window, untaken
    ok, why = verdict("BUY", hi, lo, 100.0, 1.0)
    assert not ok and "untaken_low" in why, why        # 0.5 ATR above an untaken low -> refused
    assert verdict("BUY", hi, lo, 100.0, 0.5)[0] is True    # 1.0 ATR away -> clear
    lo2 = list(lo); lo2[-3] = 99.3                    # the low has just been swept
    assert verdict("BUY", hi, lo2, 100.0, 1.0)[0] is True
    hi2 = list(hi); hi2[60] = 100.4
    ok, why = verdict("SELL", hi2, lo, 100.0, 1.0)
    assert not ok and "untaken_high" in why, why
    hi3 = list(hi2); hi3[-2] = 100.6                  # highs swept -> sell allowed
    assert verdict("SELL", hi3, lo, 100.0, 1.0)[0] is True
    assert verdict("SELL", hi, lo, 100.0, 1.0)[0] is False  # flat: the high 0.1 over is still a pool
    assert verdict("BUY", hi[:50], lo[:50], 100.0, 1.0)[0] is True        # too few bars
    assert verdict("BUY", hi, lo, 100.0, 0)[0] is True                    # no ATR
    assert verdict("HOLD", hi, lo, 100.0, 1.0)[0] is False
    assert applies("EURUSD#") and applies("WTIUSD#") and applies("BRNUSD#")
    assert not applies("XAUUSD#") and not applies("SPXUSD#")
    a = m15_atr([2.0] * 20, [1.0] * 20, [1.5] * 20)
    assert abs(a - 1.0) < 1e-9, a
    global ENABLED
    ENABLED = False
    assert verdict("BUY", hi, lo, 100.0, 1.0)[0] is True
    ENABLED = True

    class _FakeMT5:
        TIMEFRAME_M1, TIMEFRAME_M15 = 1, 15

        def copy_rates_from_pos(self, *a):
            raise RuntimeError("no broker")
    assert live_verdict(_FakeMT5(), "EURUSD#", "BUY", 1.0)[0] is True     # broker failure never blocks
    assert live_verdict(_FakeMT5(), "XAUUSD#", "BUY", 1.0)[1] == "sweep_gate_not_for_symbol"
    print("SWEEP_GATE_OK")


if __name__ == "__main__":
    _check()
