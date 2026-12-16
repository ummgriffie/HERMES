"""Traffic light for one symbol: GREEN = enter, YELLOW = wait for entry, RED = no trade.

Display only. It restates checks HERMES already runs before an order and adds no new rule:
  1. currency strength meter (currency_strength.verdict) -> which sides the meter allows
  2. M15 zone (range_gate.live_zone_read) -> which sides the location allows
  3. M15 structure read (market_map.live) -> the structure's side and setup

GREEN  both gates allow the structure's side, setup is OB_RETEST or TREND, H1 not against.
YELLOW a side is allowed but the entry is not there yet (SHIFT / WAIT / no structure side / H1 against).
RED    no data, both sides refused, structure opposes the only allowed side, or CHASE (late).
The replays found no profit edge in the map score, so this is a read of HERMES's gates, not a forecast.
"""

GO_SETUPS = ("OB_RETEST", "TREND")


def _sides(buy, sell):
    return [s for s, ok in (("BUY", buy), ("SELL", sell)) if ok]


def decide(meter, zone, read):
    """meter: {"buy","sell","note"} or None when the symbol has no meter leg.
    zone: range_gate zone read. read: market_map read. Returns a dict."""
    why = []
    if not zone or not zone.get("ok"):
        return {"light": "RED", "side": None, "action": "NO TRADE",
                "why": ["M15 zone has no data, HERMES refuses both sides"]}
    if meter is not None and meter.get("buy") is None and meter.get("sell") is None:
        return {"light": "RED", "side": None, "action": "NO TRADE",
                "why": ["strength meter has no reading"]}
    m_buy = True if meter is None else bool(meter.get("buy"))
    m_sell = True if meter is None else bool(meter.get("sell"))
    if meter is None:
        why.append("no strength leg for this symbol, meter skipped")
    elif not (m_buy or m_sell):
        why.append("meter refuses both sides: " + str(meter.get("note") or "gap under 20"))
    else:
        why.append("meter allows " + "/".join(_sides(m_buy, m_sell)))
    z_buy, z_sell = bool(zone.get("buy_ok")), bool(zone.get("sell_ok"))
    zp = zone.get("pos")
    ztxt = "M15 zone " + str(zone.get("zone") or "") + ("" if zp is None else f" {round(zp * 100)}%")
    why.append(ztxt + " allows " + ("/".join(_sides(z_buy, z_sell)) or "neither side"))
    allowed = _sides(m_buy and z_buy, m_sell and z_sell)
    read = read or {}
    side, setup, h1 = read.get("side"), read.get("setup") or "WAIT", read.get("h1")
    if read.get("ok") is False:
        return {"light": "RED", "side": None, "action": "NO TRADE",
                "why": why + ["structure read has no data"]}
    if not allowed:
        return {"light": "RED", "side": None, "action": "NO TRADE",
                "why": why + ["no side passes both the meter and the M15 zone"]}
    if not side:
        return {"light": "YELLOW", "side": allowed[0] if len(allowed) == 1 else None, "action": "WAIT",
                "why": why + ["structure has no side yet, wait for a BOS or CHOCH"]}
    if side not in allowed:
        return {"light": "RED", "side": None, "action": "NO TRADE",
                "why": why + [f"structure says {side}, gates only allow {'/'.join(allowed)}"]}
    if setup == "CHASE":
        return {"light": "RED", "side": side, "action": "NO TRADE",
                "why": why + ["CHASE: price is over 3 ATR past every zone, too late"]}
    if setup not in GO_SETUPS:
        hint = ("SHIFT: fresh change of character, wait for the retest of the order block"
                if setup == "SHIFT" else "no live order block on the structure's side yet")
        return {"light": "YELLOW", "side": side, "action": "WAIT", "why": why + [hint]}
    if h1 and h1 in ("BUY", "SELL") and h1 != side:
        return {"light": "YELLOW", "side": side, "action": "WAIT",
                "why": why + [f"{setup.replace('_', ' ')} {side}, but H1 is {h1}, wait for H1 to agree"]}
    return {"light": "GREEN", "side": side, "action": "ENTER " + side,
            "why": why + [f"{setup.replace('_', ' ')} on the {side} side" + (f", H1 {h1}" if h1 else "")]}


TP_ATR = (1.0, 2.0, 3.0)    # take-profit ladder in ATR when the structure gives no better mark
STOP_PAD_ATR = 0.2          # invalidation sits this far beyond the order block


def plan(side, read, bid, ask, digits=5):
    """Entry card for a GREEN light: entry price, why, the level that voids the idea, three targets.

    Entry is the live price (ask for BUY, bid for SELL). TP2 is the structure's own swing target when it
    is a real step past TP1, else 2 ATR. TP3 is at least one ATR past TP2. The invalidation level is an
    idea marker beyond the order block, not an order: HERMES places no stop. Display only."""
    read = read or {}
    atr = read.get("atr")
    px = ask if side == "BUY" else bid
    if not atr or not px or side not in ("BUY", "SELL"):
        return None
    sgn = 1 if side == "BUY" else -1
    tp1 = px + sgn * TP_ATR[0] * atr
    tgt = (read.get("predict") or {}).get("target")
    if tgt is not None and (tgt - tp1) * sgn >= 0.5 * atr:
        tp2, tp2_kind = tgt, (read.get("predict") or {}).get("target_kind") or "structure target"
    else:
        tp2, tp2_kind = px + sgn * TP_ATR[1] * atr, "2 ATR"
    tp3 = max(tp2 + sgn * atr, px + sgn * TP_ATR[2] * atr) if sgn == 1 else min(tp2 + sgn * atr, px + sgn * TP_ATR[2] * atr)
    zone = read.get("zone")
    inval = None
    if zone:
        inval = (zone["bot"] - STOP_PAD_ATR * atr) if side == "BUY" else (zone["top"] + STOP_PAD_ATR * atr)
    r = lambda v: None if v is None else round(float(v), digits)
    setup = (read.get("setup") or "").replace("_", " ")
    expl = [f"{side} at {r(px)}: {setup} on the {side} side. {read.get('why') or ''}".strip()]
    if zone:
        expl.append(f"Order block {r(zone['bot'])} to {r(zone['top'])}, touched {zone.get('touched', 0)} time(s).")
    if inval is not None:
        expl.append(f"The idea is wrong if price closes through {r(inval)}.")
    expl.append("Targets: TP1 one ATR, TP2 " + tp2_kind + ", TP3 a further ATR or more. "
                "HERMES banks in profit by its own trail; these are the levels to expect, not orders.")
    return {"side": side, "entry": r(px), "atr": r(atr), "invalidation": r(inval),
            "tp": [{"n": 1, "price": r(tp1), "note": "1 ATR"},
                   {"n": 2, "price": r(tp2), "note": tp2_kind},
                   {"n": 3, "price": r(tp3), "note": "extension"}],
            "explain": expl}


def live(mt5, symbol, strength_data, currency_strength, range_gate, market_map):
    """Light for one symbol on live MT5 data. Never raises."""
    try:
        t = mt5.symbol_info_tick(symbol)
        bid = None if t is None else t.bid
        ask = None if t is None else t.ask
        zone = range_gate.live_zone_read(mt5, symbol, bid, ask)
        read, _ = market_map.live(mt5, symbol, bid)
        meter = None
        if currency_strength.pair_legs(symbol) is not None:
            if not strength_data or not strength_data.get("ok"):
                meter = {"buy": None, "sell": None, "note": "no meter data"}
            else:
                # Same floor HERMES uses for a chosen setup (hermes.py min_gap=CADENCE_GAP): the meter
                # only has to agree, not lead by 20 points. A meter pointing the other way still refuses.
                gap = currency_strength.CADENCE_GAP
                b_ok, b_why = currency_strength.verdict(symbol, "BUY", strength_data, min_gap=gap)
                s_ok, s_why = currency_strength.verdict(symbol, "SELL", strength_data, min_gap=gap)
                meter = {"buy": b_ok, "sell": s_ok, "note": b_why if b_why == s_why else f"BUY {b_why}; SELL {s_why}"}
        out = decide(meter, zone, read)
        out.update(ok=True, symbol=symbol, setup=(read or {}).get("setup"))
        if out.get("light") == "GREEN":
            info = mt5.symbol_info(symbol)
            out["plan"] = plan(out["side"], read, bid, ask, getattr(info, "digits", 5) or 5)
        return out
    except Exception as e:
        return {"ok": False, "symbol": symbol, "light": "RED", "action": "NO TRADE",
                "why": [f"light read failed: {e}"]}
