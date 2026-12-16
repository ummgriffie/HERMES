"""Range-position gate: wait for the pullback, never buy the top or sell the bottom.

Shared by hermes.py (regular mode) and speed_mode.py. It only refuses an entry,
it never creates one. Position is where price sits inside the recent high/low
range of CLOSED bars: 0.0 is the bottom, 1.0 is the top.

  BUY  refused when price sits in the top of the range (a chase).
  SELL refused when price sits in the bottom of the range (selling the hole).

Two windows are checked so a buy cannot hide at the top of the last few
minutes inside a wide hour, and the reverse for a sell. Insufficient or flat
data refuses, the same as the currency meter.

LOCATION (2026-12-08): buy low, sell high, on EVERY entry path. The pullback lane
and the SPEED button used to skip this gate entirely, and EURUSD ticket 1135029
(pullback_buy, SPEED on) was bought at 100% of its 15/60/200-bar range and above
M1 EMA 20/50/100/200. location() cannot be switched off by either of them.
  BUY  needs price in the bottom BOTTOM_MAX of the range OR under both MA lines.
  SELL needs price in the top BOTTOM_MAX of the range OR over both MA lines.
  Either way, never in the top (BUY) / bottom (SELL) of the last SHORT_BARS bars.

Knobs: LONG_BARS, SHORT_BARS, LONG_MAX, SHORT_MAX, MIN_BARS, GATE_ENABLED,
LOCATION_ENABLED, BOTTOM_MAX, MA_SPANS.

M15 ZONE (2026-12-09): AUDUSD ticket 1139107 (keltner_upper_sell) passed location()
as "sell_over_ma": price had bounced over the M1 EMA 20/50, but it sat at 26% of the
last 20 M15 bars and 17% of the last 100 H1 bars, the bottom of the range on the chart.
htf_zone() is checked at the order sender, on every path, with no MA exemption:
  SELL refused in the bottom HTF_EDGE of the last HTF_BARS closed M15 bars.
  BUY  refused in the top HTF_EDGE.
Replay of the 51 current forex HERMES trades (_replay_htf_location_sum.py): entries
in that worst 35% were right at +60 min 55% of the time (avg +1.0 pips); the rest
68% (avg +3.3 pips). Small sample. Knobs: HTF_ENABLED, HTF_BARS, HTF_EDGE.
"""

GATE_ENABLED = True
LONG_BARS = 60
SHORT_BARS = 15
LONG_MAX = 0.60    # BUY needs position <= this over the long window (SELL mirror: >= 1 - this)
SHORT_MAX = 0.65   # same over the short window
MIN_BARS = 20
MIN_RANGE_ATR = 1.0  # a range narrower than this many ATR is noise, not a range
LOCATION_ENABLED = True
BOTTOM_MAX = 0.40    # BUY in the bottom 40% of the LONG_BARS range (SELL: top 40%)
MA_SPANS = (50, 200)  # "under the MA lines" = under both of these EMAs of the closes (was 20/50 until 2026-12-11)
MA_FETCH_BARS = 260   # closed M1 bars read for the MA lines; the 200 EMA needs more than the bot's 60-100 bar frames
HTF_ENABLED = True
HTF_BARS = 20        # closed M15 bars (5 hours)
HTF_EDGE = 0.35      # SELL refused under 35% of that range, BUY refused over 65%


def _f(x):
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return None if x != x else x


def position(highs, lows, price, bars):
    """(0..1 position, range size) over the last `bars` bars, or None if unknown/flat."""
    price = _f(price)
    hs = [_f(h) for h in list(highs)[-bars:]]
    ls = [_f(l) for l in list(lows)[-bars:]]
    if price is None or not hs or None in hs or None in ls:
        return None
    hi, lo = max(hs + [price]), min(ls + [price])
    if hi <= lo:
        return None
    return (price - lo) / (hi - lo), hi - lo


def _ema(closes, span):
    k = 2.0 / (span + 1.0)
    e = None
    for x in closes:
        x = _f(x)
        if x is None:
            return None
        e = x if e is None else e + k * (x - e)
    return e


def long_closes(mt5, symbol, fallback):
    """Closed M1 closes deep enough for the slowest MA line (bar 0, still forming, is skipped).
    Falls back to `fallback` when the broker returns too little."""
    try:
        rates = mt5.copy_rates_from_pos(symbol, mt5.TIMEFRAME_M1, 1, MA_FETCH_BARS)
    except Exception:
        rates = None
    if rates is None or len(rates) < max(MA_SPANS):
        return fallback
    return [float(r["close"]) for r in rates]


def location(side, highs, lows, price, closes=None, atr=None):
    """(ok, why): buy low, sell high. Never skipped by the pullback lane or SPEED.
    closes are CLOSED bars (for the MA lines); without them only the range decides."""
    if not LOCATION_ENABLED:
        return True, "location_off"
    if side not in ("BUY", "SELL"):
        return False, "range_bad_side"
    if len(highs) < MIN_BARS or len(lows) < MIN_BARS:
        return False, "range_no_data"
    long_ = position(highs, lows, price, LONG_BARS)
    short = position(highs, lows, price, SHORT_BARS)
    if long_ is None or short is None:
        return False, "range_no_data"
    lp, sp = long_[0], short[0]
    if side == "BUY" and sp > SHORT_MAX:
        return False, f"buy_at_top_of_recent_swing ({sp:.0%} of {SHORT_BARS} bars)"
    if side == "SELL" and sp < 1 - SHORT_MAX:
        return False, f"sell_at_bottom_of_recent_swing ({sp:.0%} of {SHORT_BARS} bars)"
    emas = []
    if closes is not None and len(closes) >= max(MA_SPANS):
        emas = [_ema(list(closes), s) for s in MA_SPANS]
        if None in emas:
            emas = []
    p = _f(price)
    under = bool(emas) and p < min(emas)
    over = bool(emas) and p > max(emas)
    a = _f(atr)
    flat = bool(a and a > 0 and long_[1] < MIN_RANGE_ATR * a)  # no real range: MA lines decide
    if side == "BUY":
        if under:
            return True, f"buy_under_ma ({lp:.0%} of range)"
        if not flat and lp <= BOTTOM_MAX:
            return True, f"buy_low_in_range ({lp:.0%} of {LONG_BARS} bars)"
        return False, f"buy_not_low ({lp:.0%} of {LONG_BARS} bars, not under MA {'/'.join(map(str, MA_SPANS))})"
    if over:
        return True, f"sell_over_ma ({lp:.0%} of range)"
    if not flat and lp >= 1 - BOTTOM_MAX:
        return True, f"sell_high_in_range ({lp:.0%} of {LONG_BARS} bars)"
    return False, f"sell_not_high ({lp:.0%} of {LONG_BARS} bars, not over MA {'/'.join(map(str, MA_SPANS))})"


def verdict(side, highs, lows, price, atr=None, closes=None):
    """(ok, why). highs/lows/closes are CLOSED bars, oldest first; price is the live price."""
    if not GATE_ENABLED:
        return location(side, highs, lows, price, closes, atr)
    if side not in ("BUY", "SELL"):
        return False, "range_bad_side"
    if len(highs) < MIN_BARS or len(lows) < MIN_BARS:
        return False, "range_no_data"
    long_ = position(highs, lows, price, LONG_BARS)
    short = position(highs, lows, price, SHORT_BARS)
    if long_ is None or short is None:
        return False, "range_no_data"
    a = _f(atr)
    if a and a > 0 and long_[1] < MIN_RANGE_ATR * a:
        return False, "range_too_flat"
    lp, sp = long_[0], short[0]
    if side == "BUY":
        if lp > LONG_MAX:
            return False, f"buy_at_top_of_range ({lp:.0%} of {LONG_BARS} bars)"
        if sp > SHORT_MAX:
            return False, f"buy_at_top_of_recent_swing ({sp:.0%} of {SHORT_BARS} bars)"
    else:
        if lp < 1 - LONG_MAX:
            return False, f"sell_at_bottom_of_range ({lp:.0%} of {LONG_BARS} bars)"
        if sp < 1 - SHORT_MAX:
            return False, f"sell_at_bottom_of_recent_swing ({sp:.0%} of {SHORT_BARS} bars)"
    return location(side, highs, lows, price, closes, atr)


def htf_zone(side, highs, lows, price):
    """(ok, why) on CLOSED M15 bars, oldest first. No MA exemption. Missing data refuses."""
    if not HTF_ENABLED:
        return True, "m15_zone_off"
    if side not in ("BUY", "SELL"):
        return False, "range_bad_side"
    if len(highs) < HTF_BARS or len(lows) < HTF_BARS:
        return False, "m15_zone_no_data"
    pos = position(highs, lows, price, HTF_BARS)
    if pos is None:
        return False, "m15_zone_no_data"
    p = pos[0]
    if side == "SELL" and p < HTF_EDGE:
        return False, f"sell_at_bottom_of_m15_range ({p:.0%} of {HTF_BARS} M15 bars)"
    if side == "BUY" and p > 1 - HTF_EDGE:
        return False, f"buy_at_top_of_m15_range ({p:.0%} of {HTF_BARS} M15 bars)"
    return True, f"m15_zone_ok ({p:.0%} of {HTF_BARS} M15 bars)"


def live_htf_zone(mt5, symbol, side, price):
    """htf_zone on the broker's last HTF_BARS closed M15 bars (bar 0, still forming, is skipped)."""
    if not HTF_ENABLED:
        return True, "m15_zone_off"
    try:
        rates = mt5.copy_rates_from_pos(symbol, mt5.TIMEFRAME_M15, 1, HTF_BARS)
    except Exception:
        rates = None
    if rates is None or len(rates) < HTF_BARS:
        return False, "m15_zone_no_data"
    return htf_zone(side, [float(r["high"]) for r in rates], [float(r["low"]) for r in rates], price)


def zone_read(highs, lows, bid, ask):
    """The M15 ZONE reading for display (MARKET MAP), both sides at once. Uses htf_zone itself,
    with the ask for BUY and the bid for SELL, exactly as the order sender prices them."""
    out = {"ok": False, "bars": HTF_BARS, "edge": HTF_EDGE, "enabled": HTF_ENABLED}
    b_ok, b_why = htf_zone("BUY", highs, lows, ask)
    s_ok, s_why = htf_zone("SELL", highs, lows, bid)
    out.update(buy_ok=b_ok, buy_why=b_why, sell_ok=s_ok, sell_why=s_why)
    a, b = _f(ask), _f(bid)
    mid = (a + b) / 2 if a is not None and b is not None else (a if a is not None else b)
    if len(highs) < HTF_BARS or len(lows) < HTF_BARS or mid is None:
        out["zone"] = "NO DATA"
        return out
    hs = [_f(h) for h in list(highs)[-HTF_BARS:]]
    ls = [_f(l) for l in list(lows)[-HTF_BARS:]]
    if None in hs or None in ls:
        out["zone"] = "NO DATA"
        return out
    pos = position(hs, ls, mid, HTF_BARS)
    if pos is None:
        out["zone"] = "NO DATA"
        return out
    hi, lo = max(hs + [mid]), min(ls + [mid])
    p = pos[0]
    out.update(ok=True, pos=round(p, 4), hi=hi, lo=lo,
               sell_floor=lo + HTF_EDGE * (hi - lo), buy_ceiling=hi - HTF_EDGE * (hi - lo),
               zone="BOTTOM" if p < HTF_EDGE else "TOP" if p > 1 - HTF_EDGE else "MIDDLE")
    return out


def live_zone_read(mt5, symbol, bid, ask):
    """zone_read on the broker's last HTF_BARS closed M15 bars. Never raises."""
    try:
        rates = mt5.copy_rates_from_pos(symbol, mt5.TIMEFRAME_M15, 1, HTF_BARS)
    except Exception:
        rates = None
    if rates is None or len(rates) < HTF_BARS:
        return zone_read([], [], bid, ask)
    return zone_read([float(r["high"]) for r in rates], [float(r["low"]) for r in rates], bid, ask)


def _check():
    n = 60
    # Range 100..110 swinging. Price 109.5 = top; 100.5 = bottom; 105 = middle.
    highs = [110.0 if i % 10 == 0 else 108.0 for i in range(n)]
    lows = [100.0 if i % 10 == 5 else 102.0 for i in range(n)]
    ok, why = verdict("BUY", highs, lows, 109.5)
    assert not ok and why.startswith("buy_at_top"), why
    ok, why = verdict("SELL", highs, lows, 100.5)
    assert not ok and why.startswith("sell_at_bottom"), why
    # Buying the bottom and selling the top is fine.
    assert verdict("BUY", highs, lows, 100.5)[0]
    assert verdict("SELL", highs, lows, 109.5)[0]
    # Middle of the range: both sides wait only for the short window.
    assert verdict("BUY", highs, lows, 104.0)[0]
    assert not verdict("BUY", highs, lows, 107.0)[0]
    assert not verdict("SELL", highs, lows, 103.0)[0]
    # Top of the last few minutes inside a wide hour is still a chase.
    h2 = [110.0] + [105.0] * (n - 1)
    l2 = [100.0] + [103.0] * (n - 1)
    ok, why = verdict("BUY", h2, l2, 105.0)
    assert not ok and why.startswith("buy_at_top_of_recent"), why
    # Too little data, flat range, bad side: refuse.
    assert verdict("BUY", highs[:5], lows[:5], 105.0) == (False, "range_no_data")
    assert verdict("BUY", [1.0] * n, [1.0] * n, 1.0) == (False, "range_no_data")
    assert verdict("BUY", highs, lows, 104.0, atr=20.0) == (False, "range_too_flat")
    assert verdict("HOLD", highs, lows, 104.0)[0] is False
    assert verdict("BUY", highs, lows, float("nan")) == (False, "range_no_data")
    # LOCATION (2026-12-08): the EURUSD 1135029 shape. A steady climb, buy at the very top.
    up_h = [1.0800 + i * 0.00005 for i in range(n)]
    up_l = [h - 0.0002 for h in up_h]
    up_c = [h - 0.0001 for h in up_h]
    ok, why = location("BUY", up_h, up_l, up_h[-1], up_c)
    assert not ok, why
    assert not verdict("BUY", up_h, up_l, up_h[-1], closes=up_c)[0]
    # Middle of the range, over the MAs: not low enough, refused (verdict allowed 55% before).
    nm = 210  # the 200 EMA needs 200+ closes (2026-12-11: MA lines are EMA 50/200)
    mid_c = [105.0] * nm
    ok, why = location("BUY", highs, lows, 105.5, mid_c)
    assert not ok and why.startswith("buy_not_low"), why
    assert "50/200" in why, why
    # Same spot but under the MA lines: allowed. Mirror for SELL over the MAs.
    assert location("BUY", highs, lows, 105.5, [107.0] * nm)[0]
    assert location("SELL", highs, lows, 104.5, [103.0] * nm)[0]
    assert not location("SELL", highs, lows, 104.5, mid_c)[0]
    # Too few closes for the 200 EMA: the MA exemption is off, the range alone decides.
    assert not location("BUY", highs, lows, 105.5, [107.0] * 100)[0]
    # long_closes: 260 closed M1 bars from the broker, fallback when the broker gives too few.
    class _M:
        TIMEFRAME_M1 = 1
        def __init__(self, k): self.k = k
        def copy_rates_from_pos(self, s, tf, start, cnt):
            assert start == 1 and cnt == MA_FETCH_BARS
            return None if self.k is None else [{"close": float(i)} for i in range(self.k)]
    assert len(long_closes(_M(260), "X", [1.0])) == 260
    assert long_closes(_M(50), "X", [1.0]) == [1.0] and long_closes(_M(None), "X", [1.0]) == [1.0]
    assert MA_SPANS == (50, 200)
    # Bottom of the range buys and top of the range sells pass on range alone.
    assert location("BUY", highs, lows, 101.0)[0] and location("SELL", highs, lows, 109.0)[0]
    # Flat range: only the MA lines decide.
    assert not location("BUY", highs, lows, 101.0, [100.0] * nm, atr=20.0)[0]  # bottom, but over the MAs
    assert location("BUY", highs, lows, 101.0, [103.0] * nm, atr=20.0)[0]
    # The gate switch does not switch location off.
    global GATE_ENABLED
    GATE_ENABLED = False
    try:
        assert not verdict("BUY", up_h, up_l, up_h[-1], closes=up_c)[0]
    finally:
        GATE_ENABLED = True
    assert location("HOLD", highs, lows, 105.0)[0] is False
    # M15 ZONE (2026-12-09): the AUDUSD 1139107 shape. Down range 0.6560..0.6600 on M15,
    # sell at 0.65655 = 14%: refused, even though M1 would call it "over the MA".
    zh = [0.6600 - i * 0.0002 for i in range(20)]
    zl = [h - 0.0003 for h in zh]
    ok, why = htf_zone("SELL", zh, zl, 0.65655)
    assert not ok and why.startswith("sell_at_bottom_of_m15"), why
    assert htf_zone("BUY", zh, zl, 0.65655)[0]           # buying that low is allowed
    assert htf_zone("SELL", zh, zl, 0.6595)[0]           # selling the top is allowed
    assert not htf_zone("BUY", zh, zl, 0.6595)[0]        # buying the top is refused
    assert htf_zone("SELL", zh[:5], zl[:5], 0.6590) == (False, "m15_zone_no_data")
    assert htf_zone("SELL", zh, zl, float("nan")) == (False, "m15_zone_no_data")
    assert htf_zone("HOLD", zh, zl, 0.6590)[0] is False
    # The MARKET MAP reading gives the same verdicts as htf_zone, ask for BUY, bid for SELL.
    zr = zone_read(zh, zl, 0.65655, 0.65665)
    assert zr["ok"] and zr["zone"] == "BOTTOM" and not zr["sell_ok"] and zr["buy_ok"], zr
    assert (zr["sell_ok"], zr["sell_why"]) == htf_zone("SELL", zh, zl, 0.65655)
    assert (zr["buy_ok"], zr["buy_why"]) == htf_zone("BUY", zh, zl, 0.65665)
    assert zr["lo"] < zr["sell_floor"] < zr["buy_ceiling"] < zr["hi"], zr
    zt = zone_read(zh, zl, 0.6595, 0.6596)
    assert zt["zone"] == "TOP" and zt["sell_ok"] and not zt["buy_ok"], zt
    assert zone_read(zh, zl, 0.6580, 0.6581)["zone"] == "MIDDLE"
    zn = zone_read(zh[:5], zl[:5], 0.6590, 0.6591)
    assert not zn["ok"] and zn["zone"] == "NO DATA" and not zn["buy_ok"] and not zn["sell_ok"], zn
    print("M15_ZONE_MAP_OK")
    print("M15_ZONE_OK")
    print("LOCATION_OK")
    print("RANGE_GATE_OK")


if __name__ == "__main__":
    _check()
