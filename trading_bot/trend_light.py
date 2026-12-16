"""Trend traffic light for one symbol. Separate from traffic_light.py (the pullback light).

The pullback light asks "is this a good place to enter": it wants the M15 zone to allow the side, so it buys
low in the range and sells high. This light asks "is there a trend worth riding": it ignores the range
location and wants everything pointed the same way.

GREEN  structure side, H1 bias and the strength meter all agree, the meter leads by 20 points or more,
       and the setup is OB_RETEST or TREND (a pullback to a block, or a steady leg, not a chase).
YELLOW a trend is forming but something is missing: H1 has no trend yet, a fresh SHIFT, no block to enter
       from, or the meter agrees but leads by under 20.
RED    no data, no structure side, H1 or the meter against it, or CHASE (late).
Display only. HERMES places no order from this light. The replay result is in the report next to the code.
"""

GO_SETUPS = ("OB_RETEST", "TREND")
STRONG_GAP = 20.0            # currency_strength.MIN_GAP: the meter must lead by this many points
TP_ATR = (1.5, 3.0, 5.0)     # trend ladder: wider than the pullback card, trends run further
STOP_PAD_ATR = 0.2
FALLBACK_INVAL_ATR = 1.5


def _out(light, side, action, why):
    return {"kind": "TREND", "light": light, "side": side, "action": action, "why": why}


def decide(meter, read):
    """meter: None (symbol has no meter leg) or {"buy","sell","buy_strong","sell_strong"} booleans, buy/sell
    both None = no reading. read: market_map read. Returns a dict."""
    read = read or {}
    if read.get("ok") is False:
        return _out("RED", None, "NO TRADE", ["structure read has no data"])
    if meter is not None and meter.get("buy") is None and meter.get("sell") is None:
        return _out("RED", None, "NO TRADE", ["strength meter has no reading"])
    side, setup, h1 = read.get("side"), read.get("setup") or "WAIT", read.get("h1")
    if not side:
        return _out("RED", None, "NO TRADE", ["no trend: the structure has no side yet (no BOS or CHOCH)"])
    why = [f"M15 structure trend is {side}"]
    if setup == "CHASE":
        return _out("RED", side, "NO TRADE", why + ["CHASE: price is over 3 ATR past every zone, too late"])
    if meter is None:
        m_ok = strong = True
        why.append("no strength leg for this symbol, meter skipped")
    else:
        key = "buy" if side == "BUY" else "sell"
        m_ok, strong = bool(meter.get(key)), bool(meter.get(key + "_strong"))
        if not m_ok:
            return _out("RED", side, "NO TRADE", why + [f"strength meter does not back {side}"])
        why.append("meter backs " + side + (" and leads by 20 points or more" if strong else ", lead under 20 points"))
    if h1 in ("BUY", "SELL") and h1 != side:
        return _out("RED", side, "NO TRADE", why + [f"H1 is {h1}, against the {side} trend"])
    if h1 not in ("BUY", "SELL"):
        return _out("YELLOW", side, "WAIT", why + ["H1 shows no trend yet, wait for H1 to line up"])
    why.append(f"H1 is {h1}, same side")
    if setup not in GO_SETUPS:
        hint = ("SHIFT: fresh change of character, wait for the retest of the order block"
                if setup == "SHIFT" else "no live order block on the trend's side yet")
        return _out("YELLOW", side, "WAIT", why + [hint])
    if not strong:
        return _out("YELLOW", side, "WAIT", why + ["wait for the meter lead to reach 20 points"])
    return _out("GREEN", side, "RIDE " + side, why + [f"{setup.replace('_', ' ')} on the {side} side"])


def plan(side, read, bid, ask, digits=5):
    """Trend card: entry, why, the level that voids the idea, three wider targets. Display only."""
    read = read or {}
    atr = read.get("atr")
    px = ask if side == "BUY" else bid
    if not atr or not px or side not in ("BUY", "SELL"):
        return None
    sgn = 1 if side == "BUY" else -1
    tps = [px + sgn * k * atr for k in TP_ATR]
    zone = read.get("zone")
    if zone:
        inval = (zone["bot"] - STOP_PAD_ATR * atr) if side == "BUY" else (zone["top"] + STOP_PAD_ATR * atr)
    else:
        inval = px - sgn * FALLBACK_INVAL_ATR * atr
    r = lambda v: None if v is None else round(float(v), digits)
    setup = (read.get("setup") or "").replace("_", " ")
    expl = [f"{side} at {r(px)}: with the trend. {setup}, H1 {read.get('h1')} and the strength meter all agree. "
            f"{read.get('why') or ''}".strip()]
    if zone:
        expl.append(f"Order block {r(zone['bot'])} to {r(zone['top'])}, touched {zone.get('touched', 0)} time(s).")
    expl.append(f"The trend idea is wrong if price closes through {r(inval)}.")
    expl.append("Targets: TP1 1.5 ATR, TP2 3 ATR, TP3 5 ATR. Trend legs run, so these sit wider than the "
                "pullback card. HERMES banks in profit by its own trail; these are levels to expect, not orders.")
    return {"side": side, "entry": r(px), "atr": r(atr), "invalidation": r(inval),
            "tp": [{"n": 1, "price": r(tps[0]), "note": "1.5 ATR"},
                   {"n": 2, "price": r(tps[1]), "note": "3 ATR"},
                   {"n": 3, "price": r(tps[2]), "note": "5 ATR"}],
            "explain": expl}


def live(mt5, symbol, strength_data, currency_strength, market_map):
    """Trend light for one symbol on live MT5 data. Never raises."""
    try:
        t = mt5.symbol_info_tick(symbol)
        bid = None if t is None else t.bid
        ask = None if t is None else t.ask
        read, _ = market_map.live(mt5, symbol, bid)
        meter = None
        if currency_strength.pair_legs(symbol) is not None:
            if not strength_data or not strength_data.get("ok"):
                meter = {"buy": None, "sell": None}
            else:
                lo, hi = currency_strength.CADENCE_GAP, STRONG_GAP
                meter = {"buy": currency_strength.verdict(symbol, "BUY", strength_data, min_gap=lo)[0],
                         "sell": currency_strength.verdict(symbol, "SELL", strength_data, min_gap=lo)[0],
                         "buy_strong": currency_strength.verdict(symbol, "BUY", strength_data, min_gap=hi)[0],
                         "sell_strong": currency_strength.verdict(symbol, "SELL", strength_data, min_gap=hi)[0]}
        out = decide(meter, read)
        out.update(ok=True, symbol=symbol, setup=(read or {}).get("setup"))
        if out["light"] == "GREEN":
            info = mt5.symbol_info(symbol)
            out["plan"] = plan(out["side"], read, bid, ask, getattr(info, "digits", 5) or 5)
        return out
    except Exception as e:
        return {"kind": "TREND", "ok": False, "symbol": symbol, "light": "RED", "action": "NO TRADE",
                "why": [f"trend light read failed: {e}"]}
