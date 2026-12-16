"""Which side of the Keltner channel a new HERMES entry is allowed to take.

The channel has two sides. The expensive side is the upper band. The cheap
side is the lower band. Recent losses were buys on the expensive side
(GBPJPY 1040365, -$27, morning-star buy above the upper band) and buys after
the lower band had already been broken over and over (GBPJPY 1043845, -$19.54).
A candlestick, Fibonacci level, or opening-range tag cannot flip this.

SELL is a real result. There is no buy-only mode.
"""

CHASE_TOUCHES = 4
ZONE_FRAC = 0.20  # outer share of the channel that counts as the band


def entry_side(price, upper, lower, upper_touches=0, lower_touches=0):
    """Return (BUY|SELL|None, reason).

    Above the upper band: SELL. That is the correct side. Buying there is the
    worst position and is rejected even on the first tag.

    Below the lower band, and the band has not already been tagged
    CHASE_TOUCHES times: BUY. That is the cheap side.

    Below the lower band after repeated tags: no trade. Buying the hole is
    how 1043845 lost money, and selling the 4th+ breakdown is a chase.

    Inside the channel: no trade.
    """
    try:
        price = float(price)
        upper = float(upper)
        lower = float(lower)
        upper_touches = int(upper_touches or 0)
        lower_touches = int(lower_touches or 0)
    except (TypeError, ValueError):
        return None, "no_channel"
    if price != price or upper != upper or lower != lower:
        return None, "no_channel"
    if upper <= lower:
        return None, "bad_channel"
    # The outer fifth of the channel counts as that band. A print 0.02 under
    # the upper band is still the expensive side (SPX 1043451).
    zone = (upper - lower) * ZONE_FRAC
    if price >= upper - zone:
        return "SELL", "keltner_upper_sell"
    if price <= lower + zone:
        if lower_touches >= CHASE_TOUCHES:
            return None, "keltner_lower_chase_blocked"
        return "BUY", "keltner_lower_buy"
    return None, "inside_channel"


def _check():
    # 1040365: buy above the upper band, lost $27. Must be a sell, not a buy.
    assert entry_side(209.035, 208.480, 208.289, 5, 1) == ("SELL", "keltner_upper_sell")
    # 1043845: buy under a lower band that had already been tagged. Blocked.
    assert entry_side(208.513, 208.841, 208.705, 1, 6) == (None, "keltner_lower_chase_blocked")
    # Fresh lower tag is a buy. This is the path that replaces the hard buy.
    assert entry_side(208.10, 208.40, 208.16, 0, 1) == ("BUY", "keltner_lower_buy")
    # Inside the channel is not a side.
    assert entry_side(208.30, 208.40, 208.16, 0, 0) == (None, "inside_channel")
    # SPX 1043451 sat 0.02 under the upper band and was bought. That is a sell.
    direction, _reason = entry_side(7165.40, 7165.42, 7152.66, 3, 3)
    assert direction == "SELL"
    print("KELTNER_SIDE_OK")


if __name__ == "__main__":
    _check()
