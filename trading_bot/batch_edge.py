"""Pick a batch of 3 from what the replays already showed. Places no orders.

A market fill starts negative by the spread. This module does not pretend a fill
can open in profit. It only refuses the entries the replays said were too expensive
to go green quickly, and it ranks the rest so a batch is three different ideas.

Used facts (2026-12-01 reports in this folder):
- Spread above about 15% of one 15-minute ATR ate the result
  (htf_setup_replay_2026-12-01.md). Those names are refused.
- Trades closed inside 2 minutes were the only profitable hold bucket in the
  journal. The last closed 1-minute bar must already have moved at least one
  spread in the trade's direction, so a similar next push can clear the fill.
- The no-chase rule already lives in structure_gate. This module does not
  repeat it, or a steady trend gets refused twice.
- H1+H4 structure, the meter, Williams and the brain stay upstream. This does
  not replace them and does not create a side.
- The same currency on the same side is capped at 2, so one idea is not placed
  three times. London and New York (07:00-21:00 UTC) rank higher. They do not
  block Asia, because a hard session block is not what the held-out cells proved.
"""

SPREAD_MAX_FRAC = 0.15
IMPULSE_SPREADS = 1.0
SAME_SIDE_CAP = 2
SESSION_BONUS = 1.15
BATCH = 3
FAVOR_SPREAD = 0.10
FAVOR_HOUR_ATR = 0.50


def _f(x):
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return None if x != x else x


def _atr(highs, lows, closes, n=14):
    hs, ls, cs = [_f(x) for x in highs], [_f(x) for x in lows], [_f(x) for x in closes]
    if not cs or None in hs or None in ls or None in cs or len(cs) < 2:
        return None
    tr = [hs[0] - ls[0]]
    for i in range(1, len(cs)):
        tr.append(max(hs[i] - ls[i], abs(hs[i] - cs[i - 1]), abs(ls[i] - cs[i - 1])))
    tail = [t for t in tr[-n:] if t is not None and t > 0]
    if not tail:
        return None
    return sum(tail) / len(tail)


def legs(symbol):
    """(base, quote) from a broker name such as EURUSD# or XAUUSD. None if it is not a 6-letter pair."""
    name = "".join(ch for ch in str(symbol or "").upper() if ch.isalpha())
    if len(name) < 6:
        return None, None
    return name[:3], name[3:6]


def cheap(spread_price, m15_atr, max_frac=None):
    """(ok, why, frac). Spread must be at or under max_frac of one closed M15 ATR."""
    cap = SPREAD_MAX_FRAC if max_frac is None else _f(max_frac)
    sp, a = _f(spread_price), _f(m15_atr)
    if cap is None or cap <= 0 or sp is None or sp <= 0 or a is None or a <= 0:
        return False, "edge_spread_unknown", None
    frac = sp / a
    if frac > cap + 1e-12:
        return False, f"spread {frac:.0%} of M15 ATR (max {cap:.0%})", frac
    return True, f"spread {frac:.0%} of M15 ATR", frac


def impulse(side, closes, spread_price, min_spreads=None):
    """(ok, why). The last closed bar already moved at least one spread our way."""
    if side not in ("BUY", "SELL"):
        return False, "edge_bad_side"
    cs = [_f(x) for x in (closes or [])]
    sp = _f(spread_price)
    need = IMPULSE_SPREADS if min_spreads is None else _f(min_spreads)
    if len(cs) < 2 or None in cs[-2:] or sp is None or sp <= 0 or need is None:
        return False, "edge_no_impulse_data"
    sign = 1.0 if side == "BUY" else -1.0
    move = sign * (cs[-1] - cs[-2])
    if move + 1e-12 < sp * need:
        return False, f"no impulse (last bar {move / sp:.2f}x spread, need {need:.1f}x)"
    return True, f"impulse {move / sp:.1f}x spread"


def hour_move(side, closes, highs, lows, bars=60):
    """Hour move in ATR in the trade's direction, or 0 when the tape is too short."""
    cs = [_f(x) for x in (closes or [])]
    if side not in ("BUY", "SELL") or len(cs) <= bars or None in cs[-bars - 1:]:
        return 0.0
    a = _atr(highs or closes, lows or closes, cs)
    if not a:
        return 0.0
    sign = 1.0 if side == "BUY" else -1.0
    return sign * (cs[-1] - cs[-1 - bars]) / a


def in_session(hour_utc):
    """London through New York, 07:00-21:00 UTC. A bad hour is not a session."""
    h = _f(hour_utc)
    if h is None:
        return False
    return 7 <= int(h) < 21


def score(spread_frac, hour_atr, hour_utc=None):
    """Higher is a cheaper spread and a stronger hour. Session is a rank bonus, not a gate."""
    frac = _f(spread_frac)
    hour = _f(hour_atr)
    if frac is None or frac <= 0:
        return 0.0
    base = max(hour or 0.0, 0.0) / frac
    if in_session(hour_utc):
        base *= SESSION_BONUS
    return round(base, 4)


def verdict(side, spread_price, m15_high, m15_low, m15_close, m1_close, m1_high=None, m1_low=None, hour_utc=None):
    """(ok, why, score). Refuses a fat spread or a dead last bar. Never creates a side."""
    m15_atr = _atr(m15_high or [], m15_low or [], m15_close or [])
    ok, why, frac = cheap(spread_price, m15_atr)
    if not ok:
        return False, why, 0.0
    ok2, why2 = impulse(side, m1_close, spread_price)
    if not ok2:
        return False, why2, 0.0
    hour = hour_move(side, m1_close, m1_high, m1_low)
    return True, f"{why}; {why2}", score(frac, hour, hour_utc)


def favor_ok(side, spread_price, m15_high, m15_low, m15_close, m1_close, m1_high=None, m1_low=None):
    """(ok, why). Same bar for BUY and SELL. A verdict pass is not enough to send.

    Spread must be at or under 10% of one 15-minute candle, and the last hour
    must already have moved at least half an ATR the trade's way.
    """
    if side not in ("BUY", "SELL"):
        return False, "favor_bad_side"
    m15_atr = _atr(m15_high or [], m15_low or [], m15_close or [])
    ok, why, frac = cheap(spread_price, m15_atr, FAVOR_SPREAD)
    if not ok:
        return False, why
    hour = hour_move(side, m1_close, m1_high, m1_low)
    if hour + 1e-12 < FAVOR_HOUR_ATR:
        return False, (
            f"hour move {hour:.2f} ATR (favor needs {FAVOR_HOUR_ATR:.2f}, same bar both sides)"
        )
    return True, f"favorable {side} spread {frac:.0%} hour {hour:.2f} ATR"


def _admit(exp, symbol, side, cap):
    base, quote = legs(symbol)
    if not base or side not in ("BUY", "SELL"):
        return True
    sign = 1 if side == "BUY" else -1
    if exp.get((base, sign), 0) >= cap or exp.get((quote, -sign), 0) >= cap:
        return False
    exp[(base, sign)] = exp.get((base, sign), 0) + 1
    exp[(quote, -sign)] = exp.get((quote, -sign), 0) + 1
    return True


def pick(cands, n=None, cap=None):
    """Top n by edge_score, no repeated symbol, same currency-side capped.

    Returns fewer than n when the book cannot fill a clean set. The caller sends
    nothing until the set is complete.
    """
    want = BATCH if n is None else int(n)
    limit = SAME_SIDE_CAP if cap is None else int(cap)
    ranked = sorted(cands or [], key=lambda c: _f(c.get("edge_score")) or 0.0, reverse=True)
    out, exp, seen = [], {}, set()
    for c in ranked:
        sym = c.get("symbol")
        if not sym or sym in seen:
            continue
        trial = dict(exp)
        if not _admit(trial, sym, c.get("signal"), limit):
            continue
        exp = trial
        seen.add(sym)
        out.append(c)
        if len(out) >= want:
            break
    return out


def _rising(n=20, step=1.0):
    close = [100.0 + i * step for i in range(n)]
    high = [c + 0.4 for c in close]
    low = [c - 0.4 for c in close]
    return high, low, close


def _check():
    h, l, c = _rising(20, 1.0)
    # 1.0 spread on a 1.0-step M15 tape is about 50%+ of ATR: refused.
    fat, why, _ = cheap(1.0, _atr(h, l, c))
    assert not fat and "spread" in why, why
    # A 0.05 spread on that tape is cheap.
    ok, why, frac = cheap(0.05, _atr(h, l, c))
    assert ok and frac is not None and frac <= SPREAD_MAX_FRAC, (ok, why, frac)
    assert not cheap(0, 1.0)[0] and not cheap(0.1, None)[0]

    # Last bar must clear one spread. A flat tape does not.
    flat = [1.1] * 8
    assert not impulse("BUY", flat, 0.0001)[0]
    # A 0.0002 rise clears a 0.0001 spread and is not a chase on a wide bar.
    up = [1.1000, 1.1000, 1.1000, 1.1002]
    assert impulse("BUY", up, 0.0001)[0]
    assert not impulse("SELL", up, 0.0001)[0]
    assert not impulse("BUY", up, 0.001)[0]

    m1 = [1.0 + i * 0.0002 for i in range(70)]
    m1[-1] = m1[-2] + 0.0002
    mh = [x + 0.0003 for x in m1]
    ml = [x - 0.0003 for x in m1]
    good, gwhy, gscore = verdict("BUY", 0.00008, h, l, c, m1, mh, ml, hour_utc=14)
    assert good and gscore > 0, (good, gwhy, gscore)
    bad, bwhy, bscore = verdict("BUY", 0.5, h, l, c, m1, mh, ml, hour_utc=14)
    assert not bad and bscore == 0.0 and "spread" in bwhy, bwhy
    dead = list(m1)
    dead[-1] = dead[-2]
    assert not verdict("BUY", 0.00008, h, l, c, dead, mh, ml)[0]

    # Session ranks higher. It does not create a pass on its own.
    assert in_session(14) and in_session(7) and not in_session(6) and not in_session(21)
    assert score(0.10, 2.0, 14) > score(0.10, 2.0, 3)

    # Highly favorable is stricter than the 15% gate, and the same both ways.
    _atr_now = _atr(h, l, c)
    assert cheap(_atr_now * 0.12, _atr_now)[0]
    assert not favor_ok("BUY", _atr_now * 0.12, h, l, c, m1, mh, ml)[0]
    ok_buy, buy_why = favor_ok("BUY", _atr_now * 0.05, h, l, c, m1, mh, ml)
    assert ok_buy and "favorable BUY" in buy_why, buy_why
    assert not favor_ok("SELL", _atr_now * 0.05, h, l, c, m1, mh, ml)[0]
    down = list(reversed(m1))
    dh = [x + 0.0003 for x in down]
    dl = [x - 0.0003 for x in down]
    ok_sell, sell_why = favor_ok("SELL", _atr_now * 0.05, h, l, c, down, dh, dl)
    assert ok_sell and "favorable SELL" in sell_why, sell_why
    assert not favor_ok("BUY", _atr_now * 0.05, h, l, c, down, dh, dl)[0]

    # Top 3 by score. A fourth USD-long is skipped once USD is already long twice.
    book = [
        {"symbol": "EURUSD#", "signal": "BUY", "edge_score": 9},
        {"symbol": "GBPUSD#", "signal": "BUY", "edge_score": 8},
        {"symbol": "AUDUSD#", "signal": "BUY", "edge_score": 7},
        {"symbol": "USDJPY#", "signal": "BUY", "edge_score": 6},
        {"symbol": "EURUSD#", "signal": "BUY", "edge_score": 10},
        {"symbol": "XAUUSD#", "signal": "SELL", "edge_score": 5},
    ]
    chosen = pick(book, 3)
    assert [c["symbol"] for c in chosen] == ["EURUSD#", "GBPUSD#", "USDJPY#"], chosen
    # Two names cannot fill a set of 3.
    assert len(pick(book[:1], 3)) == 1
    assert legs("EURUSD#") == ("EUR", "USD") and legs("XAUUSD#") == ("XAU", "USD")
    assert legs("SOL") == (None, None)
    print("BATCH_EDGE_OK")


if __name__ == "__main__":
    _check()
