"""Gold profit target: a fixed 333 pips for every gold trade.

Pip convention for gold in this bot: 1 pip = 10 points = 0.10 in price on a
2-digit XAUUSD feed (hermes.py documents 25 points as ~2.5 pips on XAUUSD#).
So 333 pips = 33.30 of price. At 0.01 lot that is about $33.30.
"""

GOLD_TP_PIPS = 333
GOLD_PIP_PRICE = 0.10


def is_gold(symbol):
    return str(symbol or "").upper().startswith("XAU")


def gold_tp_distance():
    """Price distance from entry to the 333 pip take-profit."""
    return round(GOLD_TP_PIPS * GOLD_PIP_PRICE, 5)


if __name__ == "__main__":
    assert is_gold("XAUUSD#") and is_gold("xauusd") and not is_gold("GBPJPY#")
    assert abs(gold_tp_distance() - 33.30) < 1e-9
    print("GOLD_TARGET_OK", gold_tp_distance())
