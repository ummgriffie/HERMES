"""Higher-timeframe trend veto for HERMES entries.

HERMES reads M1 bars only, so a band fade can sell straight into an M15 and
H1 uptrend. The journal study (_study_entry_trend.py, 29 bot entries since
2026-11-20) found:
- band sells with M15 and H1 both falling: 7 trades, 6 wins, +$29.37.
- band sells with M15 and H1 both rising: 3 trades, 1 win, -$10.95
  (CHFJPY 1044979 was the -$13.16 of these).

This is a veto only. It never creates an entry, and it blocks only when BOTH
timeframes point against the side, so a flat or split read still trades.
Pullback entries are not gated: their three-leg basket was +$5.36 net with
H1 against, so the sample does not support gating them.
"""
import time

EMA_BARS = 20
SLOPE_BARS = 5
HTF_GATE_ENABLED = True
CACHE_S = 60


def _ema(vals, n):
    k = 2.0 / (n + 1)
    e = vals[0]
    for v in vals[1:]:
        e = v * k + e * (1 - k)
    return e


def trend_from_closes(closes):
    """UP, DOWN or FLAT from closed-bar closes, oldest first. None if too short."""
    try:
        closes = [float(c) for c in closes]
    except (TypeError, ValueError):
        return None
    if len(closes) < EMA_BARS + SLOPE_BARS + 1 or any(c != c for c in closes):
        return None
    now = _ema(closes, EMA_BARS)
    old = _ema(closes[:-SLOPE_BARS], EMA_BARS)
    last = closes[-1]
    if last > now and now > old:
        return "UP"
    if last < now and now < old:
        return "DOWN"
    return "FLAT"


def htf_verdict(side, m15, h1):
    """(allowed, reason). Blocks only when M15 and H1 both oppose the side."""
    if not HTF_GATE_ENABLED:
        return True, "gate_off"
    against = "UP" if side == "SELL" else "DOWN" if side == "BUY" else None
    if against is None:
        return True, "no_side"
    if m15 == against and h1 == against:
        return False, f"htf_against_{against.lower()}trend"
    return True, "htf_ok"


_cache = {}


def htf_for(mt5, symbol):
    """(m15, h1) trends for a symbol, cached for CACHE_S seconds. Unknown is None."""
    hit = _cache.get(symbol)
    now = time.time()
    if hit and now - hit[0] < CACHE_S:
        return hit[1], hit[2]
    out = []
    for tf in (mt5.TIMEFRAME_M15, mt5.TIMEFRAME_H1):
        rates = mt5.copy_rates_from_pos(symbol, tf, 0, 60)
        if rates is None or len(rates) < 2:
            out.append(None)
            continue
        out.append(trend_from_closes([float(r["close"]) for r in rates[:-1]]))
    _cache[symbol] = (now, out[0], out[1])
    return out[0], out[1]


def manual_warning(side, m15, h1):
    """Warning for a MANUAL entry. Never blocks: it only reports the M15 and H1 read.

    Uses the same rule as the bot veto (both timeframes against the side), so a
    manual trade is judged by exactly what HERMES would have refused.
    """
    allowed, why = htf_verdict(side, m15, h1)
    arrow = {"UP": "up", "DOWN": "down", "FLAT": "flat", None: "unknown"}
    reads = f"M15 {arrow.get(m15, 'unknown')}, H1 {arrow.get(h1, 'unknown')}"
    if allowed:
        return {"warn": False, "m15": m15, "h1": h1, "text": reads}
    return {"warn": True, "m15": m15, "h1": h1, "text": f"AGAINST TREND: {reads}"}


def _check():
    w = manual_warning("SELL", "UP", "UP")
    assert w["warn"] is True and w["m15"] == "UP" and w["h1"] == "UP", w
    assert w["text"].startswith("AGAINST TREND"), w
    assert manual_warning("BUY", "UP", "UP")["warn"] is False
    assert manual_warning("BUY", "DOWN", "DOWN")["warn"] is True
    assert manual_warning("SELL", "UP", "FLAT")["warn"] is False
    nw = manual_warning("SELL", None, None)
    assert nw["warn"] is False and nw["text"].endswith("unknown"), nw

    up = [100 + 0.1 * i for i in range(40)]
    down = [100 - 0.1 * i for i in range(40)]
    flat = [100.0] * 40
    assert trend_from_closes(up) == "UP"
    assert trend_from_closes(down) == "DOWN"
    assert trend_from_closes(flat) == "FLAT"
    assert trend_from_closes(up[:10]) is None
    assert trend_from_closes(["x"] * 40) is None

    # CHFJPY 07:05: sold with M15 and H1 both rising. Blocked.
    ok, why = htf_verdict("SELL", "UP", "UP")
    assert ok is False and why == "htf_against_uptrend", why
    assert htf_verdict("BUY", "DOWN", "DOWN")[0] is False
    # Aligned, flat, split or unknown reads still trade.
    assert htf_verdict("SELL", "DOWN", "DOWN") == (True, "htf_ok")
    assert htf_verdict("SELL", "UP", "DOWN")[0] is True
    assert htf_verdict("SELL", "UP", "FLAT")[0] is True
    assert htf_verdict("SELL", None, "UP")[0] is True
    assert htf_verdict("BUY", "UP", "UP")[0] is True
    print("HTF_TREND_OK")


if __name__ == "__main__":
    _check()
