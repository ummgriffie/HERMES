"""Profit target: 50 pips on every trade. Places no orders.

The Commander set this on 2026-12-01, replacing the $1 climb bar and the 333 pip
gold target. A pip is the same one this bot already uses:

- Forex and indices: point x 10 when the symbol has 3 or 5 digits, otherwise
  one point. That is pip_size() in hermes.py.
- Gold: 1 pip = 0.10 of price, the convention in gold_target.py (10 points on
  a 2-digit XAU feed). 50 pips is 5.00 of price, about $5 at 0.01 lot.

The target is on the profit side of entry only. A trade under 50 pips is not
closed by this module, even if it is a few cents green.
"""

TARGET_PIPS = 50
# Commander, 2026-12-11: forex pairs target 100 pips. Gold, oil and indices keep TARGET_PIPS.
FOREX_TARGET_PIPS = 100
GOLD_PIP_PRICE = 0.10
_CCY = ("USD", "EUR", "GBP", "JPY", "CHF", "CAD", "AUD", "NZD")


def _f(x):
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return None if x != x else x


def is_gold(symbol):
    return str(symbol or "").upper().startswith("XAU")


def is_forex(symbol):
    """True for a currency pair such as EURUSD#. False for gold, oil, crypto and indices."""
    s = str(symbol or "").upper().replace("#", "").strip()
    return len(s) == 6 and s[:3] in _CCY and s[3:] in _CCY


def base_target_pips(symbol):
    """Default take-profit in pips: 100 on forex pairs, 50 everywhere else."""
    return FOREX_TARGET_PIPS if is_forex(symbol) else TARGET_PIPS


def pip_price(info, symbol=None):
    """Price distance of one pip, or None when the symbol spec is unreadable."""
    if is_gold(symbol):
        return GOLD_PIP_PRICE
    point = None if info is None else _f(getattr(info, "point", None))
    digits = None if info is None else getattr(info, "digits", None)
    if not point or point <= 0:
        return None
    return point * (10 if digits in (3, 5) else 1)


def distance(info, symbol=None, pips=None):
    """Price distance of the target. None when the pip size is unknown."""
    pip = pip_price(info, symbol)
    n = base_target_pips(symbol) if pips is None else _f(pips)
    if not pip or n is None or n <= 0:
        return None
    return pip * n


def profit_pips(direction, entry, bid, ask, info, symbol=None):
    """Pips of profit if the trade were closed now. Negative means it is red."""
    pip = pip_price(info, symbol)
    entry, bid, ask = _f(entry), _f(bid), _f(ask)
    if not pip or entry is None or bid is None or ask is None:
        return None
    if direction == "BUY":
        move = bid - entry
    elif direction == "SELL":
        move = entry - ask
    else:
        return None
    return move / pip


def reached(direction, entry, bid, ask, info, symbol=None, pips=None):
    """True only when a close now would book at least the pip target."""
    got = profit_pips(direction, entry, bid, ask, info, symbol)
    need = base_target_pips(symbol) if pips is None else _f(pips)
    if got is None or need is None:
        return False
    return got + 1e-9 >= need


def _check():
    class Info:
        def __init__(self, point, digits):
            self.point = point
            self.digits = digits

    eurusd = Info(0.00001, 5)
    usdjpy = Info(0.001, 3)
    gold = Info(0.01, 2)
    assert abs(pip_price(eurusd, "EURUSD#") - 0.0001) < 1e-12
    assert abs(pip_price(usdjpy, "USDJPY#") - 0.01) < 1e-12
    assert abs(pip_price(gold, "XAUUSD#") - 0.10) < 1e-12
    assert abs(distance(eurusd, "EURUSD#", 50) - 0.005) < 1e-12
    assert abs(distance(gold, "XAUUSD#") - 5.0) < 1e-12
    assert distance(None, "EURUSD#") is None
    # A buy 50 pips up is a target. 49.9 is not. A red trade is not.
    assert reached("BUY", 1.1000, 1.1050, 1.1052, eurusd, "EURUSD#", 50)
    assert not reached("BUY", 1.1000, 1.1049, 1.1051, eurusd, "EURUSD#", 50)
    assert not reached("BUY", 1.1000, 1.0990, 1.0992, eurusd, "EURUSD#", 50)
    assert reached("SELL", 1.1000, 1.0948, 1.0950, eurusd, "EURUSD#", 50)
    assert not reached("SELL", 1.1000, 1.0958, 1.0960, eurusd, "EURUSD#", 50)
    assert reached("BUY", 2300.0, 2305.0, 2305.2, gold, "XAUUSD#")
    assert not reached("BUY", 2300.0, 2304.0, 2304.2, gold, "XAUUSD#")
    assert profit_pips("BUY", 1.1, None, 1.2, eurusd, "EURUSD#") is None
    assert TARGET_PIPS == 50
    assert FOREX_TARGET_PIPS == 100
    assert is_forex("EURUSD#") and is_forex("GBPJPY#") and is_forex("NZDCHF#")
    assert not is_forex("XAUUSD#") and not is_forex("BRNUSD#") and not is_forex("SOLUSD")
    assert not is_forex("NDXUSD#") and not is_forex("WTIUSD#")
    assert base_target_pips("EURUSD#") == 100 and base_target_pips("XAUUSD#") == 50
    assert abs(distance(eurusd, "EURUSD#") - 0.010) < 1e-12
    assert not reached("BUY", 1.1000, 1.1050, 1.1052, eurusd, "EURUSD#")
    assert reached("BUY", 1.1000, 1.1100, 1.1102, eurusd, "EURUSD#")
    print("PIP_TARGET_OK")


if __name__ == "__main__":
    _check()
