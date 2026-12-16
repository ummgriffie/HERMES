"""MAP GATE (2026-12-11): HERMES obeys the MARKET MAP before it opens an order.

Why: the map's traffic light refused GBPCHF SELL ("structure says BUY, gates only allow SELL")
while HERMES opened SHORT GBPCHF# at 11:20 on a keltner_upper_sell. The bot checked the M15 zone
(the NO BUY / NO SELL lines) but never the map's structure or its order blocks.

A veto only. It never closes, moves or sizes anything, and a missing or unreadable map passes
(the M15 zone check in range_gate still refuses on missing data). Two refusals:
  1. STRUCTURE  the map's side (the latest BOS/CHOCH) is the other way, and that break is not stale
                (market_map.STALE_BARS M15 bars, 16 hours). A SELL under a BUY structure, or the mirror.
  2. ORDER BLOCK  price is inside, or within market_map.NEAR_ATR of, a live order block of the OTHER
                side: a SELL into a live BUY block (demand) or a BUY into a live SELL block (supply).
Each part has its own switch so it can be turned off without touching the other.
"""
import market_map

ENABLED = True
STRUCTURE_ENABLED = True
BLOCK_ENABLED = True


def verdict(side, read, zones, price):
    """(ok, why). read: market_map read dict. zones: market_map drawing()['zones'] (side BUY/SELL,
    top, bot). price: the order's price (ask for BUY, bid for SELL)."""
    if not ENABLED:
        return True, "map_gate_off"
    if side not in ("BUY", "SELL"):
        return False, "map_gate_bad_side"
    if not read or not read.get("ok"):
        return True, "map_no_data"
    atr = read.get("atr")
    mside = read.get("side")
    if STRUCTURE_ENABLED and mside in ("BUY", "SELL") and mside != side:
        age = read.get("event_age")
        if age is None or age <= market_map.STALE_BARS:
            ev = read.get("event") or "structure"
            return False, (f"{side.lower()}_against_map_structure (map says {mside}, {ev}"
                           + ("" if age is None else f", {age} M15 bars ago") + ")")
    if BLOCK_ENABLED and atr and price:
        pad = market_map.NEAR_ATR * float(atr)
        other = "BUY" if side == "SELL" else "SELL"
        for z in zones or []:
            if z.get("side") != other:
                continue
            if float(z["bot"]) - pad <= float(price) <= float(z["top"]) + pad:
                kind = "demand" if other == "BUY" else "supply"
                return False, (f"{side.lower()}_into_{other.lower()}_order_block "
                               f"({kind} {float(z['bot']):.5g} to {float(z['top']):.5g})")
    return True, "map_ok" + ("" if not mside else f" (map {mside})")


def live_verdict(mt5, symbol, side, price):
    """verdict on the live map (cached 60 s inside market_map). Never raises; an error passes."""
    if not ENABLED:
        return True, "map_gate_off"
    try:
        read, drawing = market_map.live(mt5, symbol, price, with_drawing=True)
        zones = (drawing or {}).get("zones") or []
        return verdict(side, read, zones, price)
    except Exception as e:
        return True, f"map_gate_skipped: {e}"


def _check():
    rd = lambda side, age=3, atr=1.0: {"ok": True, "side": side, "event": f"BOS {side}",
                                       "event_age": age, "atr": atr}
    assert verdict("SELL", rd("BUY"), [], 100.0)[0] is False
    assert verdict("BUY", rd("SELL"), [], 100.0)[0] is False
    assert verdict("SELL", rd("SELL"), [], 100.0)[0] is True
    assert verdict("SELL", rd("BUY", age=market_map.STALE_BARS + 1), [], 100.0)[0] is True   # stale break
    assert verdict("SELL", {"ok": True, "side": None, "atr": 1.0}, [], 100.0)[0] is True      # no side yet
    assert verdict("SELL", {"ok": False}, [], 100.0)[0] is True                               # no data
    assert verdict("SELL", None, None, 100.0)[0] is True
    demand = [{"side": "BUY", "bot": 99.0, "top": 100.5}]
    supply = [{"side": "SELL", "bot": 105.0, "top": 106.0}]
    sell_rd = rd("SELL")
    ok, why = verdict("SELL", sell_rd, demand, 100.0)           # inside a demand block
    assert not ok and "buy_order_block" in why, why
    assert verdict("SELL", sell_rd, demand, 100.7)[0] is False   # 0.2 ATR above the block, within pad
    assert verdict("SELL", sell_rd, demand, 101.0)[0] is True    # 0.5 ATR away, clear
    assert verdict("SELL", sell_rd, supply, 105.5)[0] is True    # a SELL inside SUPPLY is fine
    buy_rd = rd("BUY")
    assert verdict("BUY", buy_rd, supply, 105.5)[0] is False     # a BUY into supply
    assert verdict("BUY", buy_rd, demand, 100.0)[0] is True      # a BUY in demand is fine
    global STRUCTURE_ENABLED, BLOCK_ENABLED, ENABLED
    STRUCTURE_ENABLED = False
    assert verdict("SELL", rd("BUY"), [], 100.0)[0] is True
    STRUCTURE_ENABLED, BLOCK_ENABLED = True, False
    assert verdict("SELL", sell_rd, demand, 100.0)[0] is True
    BLOCK_ENABLED, ENABLED = True, False
    assert verdict("SELL", rd("BUY"), [], 100.0)[0] is True
    ENABLED = True
    assert verdict("HOLD", sell_rd, [], 100.0)[0] is False

    class _FakeMT5:
        TIMEFRAME_M15 = 15
        TIMEFRAME_H1 = 60

        def copy_rates_from_pos(self, *a):
            raise RuntimeError("no broker")
    ok, why = live_verdict(_FakeMT5(), "ZZZ", "SELL", 1.0)
    assert ok, why                                              # broker failure never blocks
    print("MAP_GATE_OK")


if __name__ == "__main__":
    _check()
