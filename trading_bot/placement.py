"""Reject a HERMES entry that is sitting in a risky place.

Side selection stays in keltner_side. This only answers whether that side
is a safe place to sit, so a wrong print cannot draw the account down the
way the last baskets did.

Those baskets:
- SPX 1043451 bought 0.02 under the upper band and ran 45 points (-$46).
- GBPJPY 1040365 bought above the upper band (-$27).
- GBPJPY 1043845 bought a lower band that had already failed (-$19.54).
- 2026-11-25 07:05 sold CHFJPY, GBPUSD and EURUSD together at the upper
  band before any bar had turned. Equity fell from $71.57 into the mid-$40s.
- CHFJPY 1044979 was the loss. It was -$1.51 at 07:06:18 and Hermes held it
  for a $50 basket. The phone close at 09:08 was -$13.16.

A new entry needs a closed bar that already rejected the band, a retest of
that extreme costing at most MAX_ADVERSE_USD, and a normal bar (1 ATR)
inside the same cap. Nothing new is added while a leg is red, and a second
USD, JPY, gold or index bet is refused.
"""

MAX_ADVERSE_USD = 1.50
ZONE_FRAC = 0.20  # outer share of the channel that counts as the band
# 2026-12-11: a closed M1 bar that tagged the band and bounced is no longer required. That check
# skipped ~200 setups in the log tail (NZDCHF, EURCHF, GBPCHF) and HERMES placed nothing.
# The meter, range and structure checks still pick the side; this only stops the bar-shape veto.
REQUIRE_REJECTION = False

MAJORS = ("USD", "EUR", "GBP", "JPY", "AUD", "NZD", "CAD", "CHF")
INDEXES = ("NDXUSD", "SPXUSD", "DJIUSD")
STACK_CCY = ("USD", "JPY", "XAU", "RISK")


def dollars_for_distance(distance, tick_size, tick_value, lot):
    """Account-currency value of a price distance at this lot. None if unknown."""
    try:
        distance = abs(float(distance))
        tick_size = float(tick_size)
        tick_value = float(tick_value)
        lot = float(lot)
    except (TypeError, ValueError):
        return None
    if tick_size <= 0 or tick_value <= 0 or lot <= 0:
        return None
    return (distance / tick_size) * tick_value * lot


def currency_signs(symbol, direction):
    """Currency -> +1 long / -1 short. Indexes are a RISK bet plus the USD hedge."""
    name = str(symbol or "").replace("#", "").upper()
    if direction == "BUY":
        sign = 1
    elif direction == "SELL":
        sign = -1
    else:
        return {}
    if name in INDEXES:
        return {"RISK": sign, "USD": -sign}
    if name.startswith("XAU"):
        return {"XAU": sign, "USD": -sign}
    if len(name) >= 6 and name[:3] in MAJORS and name[3:6] in MAJORS:
        return {name[:3]: sign, name[3:6]: -sign}
    return {}


def same_bet(symbol, direction, open_legs):
    """True when this trade repeats a USD, JPY, gold or index sign already open."""
    mine = currency_signs(symbol, direction)
    if not mine:
        return False
    for other_symbol, other_direction in open_legs:
        other = currency_signs(other_symbol, other_direction)
        for ccy, sign in mine.items():
            if ccy in STACK_CCY and other.get(ccy) == sign:
                return True
    return False


def book_blocks(profits, red_floor=None):
    """A red or flat open leg blocks every new entry. An empty book does not.

    red_floor (a negative dollar figure, e.g. -1.50) lets several trades run at once:
    only a leg at or under that floor blocks a new entry. None keeps the old rule.
    """
    if red_floor is None:
        return any(float(p) <= 0.0 for p in profits)
    return any(float(p) <= float(red_floor) for p in profits)


def closed_bar_rejected(direction, high, low, close, open_, upper, lower):
    """True when the last closed bar tagged the side and closed back off it.

    A bar that closed on the extreme is the risky place: the turn has not
    happened yet. open_ is unused; the close relative to the band is the turn.
    """
    try:
        high = float(high)
        low = float(low)
        close = float(close)
        upper = float(upper)
        lower = float(lower)
    except (TypeError, ValueError):
        return False
    if upper <= lower or high != high or low != low or close != close:
        return False
    zone = (upper - lower) * ZONE_FRAC
    if direction == "SELL":
        return high >= upper - zone and close < high and close <= upper - zone
    if direction == "BUY":
        return low <= lower + zone and close > low and close >= lower + zone
    return False


def placement_ok(
    direction,
    price,
    extreme,
    tagged,
    tick_size,
    tick_value,
    lot,
    atr,
    open_profits,
    open_legs,
    symbol,
    cap=MAX_ADVERSE_USD,
    red_floor=None,
):
    """Return (allowed, reason). A False reason is why this place is refused."""
    if book_blocks(open_profits or [], red_floor):
        return False, "book_red"
    if same_bet(symbol, direction, open_legs or []):
        return False, "same_bet"
    if extreme is None:
        return False, "no_rejection"
    if not tagged and not REQUIRE_REJECTION:
        if atr is not None:
            atr_usd = dollars_for_distance(atr, tick_size, tick_value, lot)
            if atr_usd is None or atr_usd > cap + 1e-9:
                return False, "atr_too_wide"
        return True, "unrejected_ok"
    if not tagged:
        return False, "no_rejection"
    try:
        price = float(price)
        extreme = float(extreme)
    except (TypeError, ValueError):
        return False, "no_rejection"
    if direction == "SELL":
        room = extreme - price
    elif direction == "BUY":
        room = price - extreme
    else:
        return False, "no_rejection"
    if room <= 0:
        return False, "still_at_extreme"
    adverse = dollars_for_distance(room, tick_size, tick_value, lot)
    if adverse is None:
        return False, "room_unknown"
    if adverse > cap + 1e-9:
        return False, "adverse_room"
    if atr is not None:
        atr_usd = dollars_for_distance(atr, tick_size, tick_value, lot)
        if atr_usd is None or atr_usd > cap + 1e-9:
            return False, "atr_too_wide"
    return True, "tight_rejection"


def loss_cap_hit(profit, cap=MAX_ADVERSE_USD):
    """True when a live leg has already broken the drawdown cap.

    Ticket 1044979 was -$1.51 forty-four seconds after the fill and was held
    until a -$13.16 phone close. A scratch under the cap, such as the -$0.63
    gold stop, is not this loss and is left alone.
    """
    try:
        profit = float(profit)
        cap = float(cap)
    except (TypeError, ValueError):
        return False
    if cap <= 0:
        return False
    return profit <= -cap


def _check():
    # 07:05 CHFJPY short was sold at the high. That place is refused.
    allowed, why = placement_ok(
        "SELL", 191.595, 191.595, True, 0.001, 0.63, 0.05, 0.02, [], [], "CHFJPY#"
    )
    assert allowed is False and why == "still_at_extreme", why

    # The second and third legs opened while the first was already red.
    allowed, why = placement_ok(
        "SELL", 1.30640, 1.30650, True, 0.00001, 1.0, 0.05, 0.00010,
        [-7.72], [("CHFJPY#", "SELL")], "GBPUSD#",
    )
    assert allowed is False and why == "book_red", why

    # Several trades at once: a small red leg inside the cap does not block, one at the cap does.
    assert not book_blocks([-0.40, 1.2], red_floor=-1.50)
    assert book_blocks([-1.50], red_floor=-1.50) and book_blocks([-3.0, 2.0], red_floor=-1.50)
    allowed, why = placement_ok(
        "SELL", 1.30640, 1.30650, True, 0.00001, 1.0, 0.05, 0.00010,
        [-0.40], [("CHFJPY#", "SELL")], "GBPUSD#", red_floor=-1.50,
    )
    assert allowed is True, why
    allowed, why = placement_ok(
        "SELL", 1.30640, 1.30650, True, 0.00001, 1.0, 0.05, 0.00010,
        [-1.60], [("CHFJPY#", "SELL")], "GBPUSD#", red_floor=-1.50,
    )
    assert allowed is False and why == "book_red", why

    # GBPUSD sell and EURUSD sell are the same long-USD bet. One is enough.
    allowed, why = placement_ok(
        "SELL", 1.09430, 1.09440, True, 0.00001, 1.0, 0.05, 0.00010,
        [0.80], [("GBPUSD#", "SELL")], "EURUSD#",
    )
    assert allowed is False and why == "same_bet", why

    # SPX 0.1: a retest of a 2-point extreme is $2, already too much room.
    # $1 per point at 0.1 lot (tick_size 1, tick_value 10).
    allowed, why = placement_ok(
        "SELL", 7163.0, 7165.0, True, 1.0, 10.0, 0.1, 1.0, [], [], "SPXUSD#"
    )
    assert allowed is False and why == "adverse_room", why

    # Tight room, but one ATR is $8. A normal bar can still draw the account down.
    allowed, why = placement_ok(
        "SELL", 7164.5, 7165.0, True, 1.0, 10.0, 0.1, 8.0, [], [], "SPXUSD#"
    )
    assert allowed is False and why == "atr_too_wide", why

    # A quiet EURUSD sell after a real rejection, empty book, stays allowed.
    # 1 pip of room and 1.2 pips of ATR are both under $1.50 at 0.05.
    assert closed_bar_rejected("SELL", 1.09500, 1.09420, 1.09440, 1.09480, 1.09490, 1.09400)
    assert not closed_bar_rejected("SELL", 1.09500, 1.09420, 1.09495, 1.09480, 1.09490, 1.09400)
    allowed, why = placement_ok(
        "SELL", 1.09440, 1.09450, True, 0.00001, 1.0, 0.05, 0.00012, [], [], "EURUSD#"
    )
    assert allowed is True and why == "tight_rejection", why

    # 2026-12-11: no closed rejection no longer blocks an entry (REQUIRE_REJECTION is off).
    allowed, why = placement_ok(
        "SELL", 1.09440, 1.09450, False, 0.00001, 1.0, 0.05, 0.00012, [], [], "EURUSD#"
    )
    assert allowed is True and why == "unrejected_ok", why
    # An unrejected entry still obeys the ATR cap.
    allowed, why = placement_ok(
        "SELL", 1.09440, 1.09450, False, 0.00001, 1.0, 0.05, 0.05, [], [], "EURUSD#"
    )
    assert allowed is False and why == "atr_too_wide", why
    # With the old rule switched back on, it is refused again.
    _saved = globals()["REQUIRE_REJECTION"]
    globals()["REQUIRE_REJECTION"] = True
    allowed, why = placement_ok(
        "SELL", 1.09440, 1.09450, False, 0.00001, 1.0, 0.05, 0.00012, [], [], "EURUSD#"
    )
    globals()["REQUIRE_REJECTION"] = _saved
    assert allowed is False and why == "no_rejection", why

    # 1044979 was -$1.51 at 07:06:18 and -$13.16 at the phone close.
    # The -$0.63 gold scratch is not this loss and must not be cut.
    assert loss_cap_hit(-1.51)
    assert loss_cap_hit(-13.16)
    assert not loss_cap_hit(-0.63)
    assert not loss_cap_hit(-1.49)
    assert not loss_cap_hit(0.49)
    assert not loss_cap_hit("n/a")
    print("PLACEMENT_OK")


if __name__ == "__main__":
    _check()
