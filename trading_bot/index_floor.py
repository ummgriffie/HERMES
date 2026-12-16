"""Index profit floors. Places no orders.

Set by the Commander on 2026-12-04:
- Every index take-profit is $25 or more. On this broker 50 pips on an index at
  the 0.1 minimum lot is only $0.50 (point 0.01, tick value 0.10), which the
  spread alone can eat. So an index target is the larger of 50 pips and $25.
- The trail never locks or closes an index under $5. A smaller lock gives the
  money back to the market after the spread.

Forex and gold keep their own target and trail floors.
"""
import pip_target

INDEX_NAMES = ("NDXUSD", "SPXUSD", "DJIUSD")
TAKE_PROFIT_USD = 25.0
TRAIL_FLOOR_USD = 5.0
# Closes that are a take-profit, not a trail. On an index these need $25.
TARGET_REASONS = ("pip_target", "profit_target_5", "quick_bank", "fast_window", "gold_snipe")


def is_index(symbol):
    return str(symbol or "").upper().replace("#", "").strip() in INDEX_NAMES


# INDICES PAUSED (Commander, 2026-12-10): no new index trade until the indices can be shown
# to profit. Forex, gold and oil stay tradable. Set False to bring the indices back.
INDICES_PAUSED = True


def paused(symbol):
    """True when this symbol is an index and indices are paused. Blocks new entries only."""
    return INDICES_PAUSED and is_index(symbol)


def trail_floor(symbol, default):
    """Smallest profit the trail may lock or close at on this symbol."""
    try:
        default = float(default)
    except (TypeError, ValueError):
        default = 0.0
    return max(default, TRAIL_FLOOR_USD) if is_index(symbol) else default


def close_floor(symbol, reason):
    """Smallest profit a close may book on an index, or None when not an index."""
    if not is_index(symbol):
        return None
    return TAKE_PROFIT_USD if reason in TARGET_REASONS else TRAIL_FLOOR_USD


def _f(x):
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return None if x != x else x


def target_pips(info, symbol, lot):
    """Pips the take-profit sits at. 50 for forex and gold.

    An index needs the larger of 50 pips and the pips worth $25 at this lot.
    None when an index spec or lot cannot be read: no target is better than a
    wrong small one.
    """
    base = float(pip_target.base_target_pips(symbol))
    if not is_index(symbol):
        return base
    pip = pip_target.pip_price(info, symbol)
    tick_size = None if info is None else _f(getattr(info, "trade_tick_size", None))
    tick_value = None if info is None else _f(getattr(info, "trade_tick_value", None))
    lot = _f(lot)
    if not pip or not tick_size or not tick_value or not lot or tick_size <= 0 or tick_value <= 0 or lot <= 0:
        return None
    usd_per_pip = (pip / tick_size) * tick_value * lot
    need = TAKE_PROFIT_USD / usd_per_pip
    return max(base, need)


def _check():
    class Info:
        point = 0.01
        digits = 2
        trade_tick_size = 0.01
        trade_tick_value = 0.1

    class Fx:
        point = 0.00001
        digits = 5
        trade_tick_size = 0.00001
        trade_tick_value = 1.0

    assert is_index("DJIUSD#") and is_index("NDXUSD#") and is_index("SPXUSD")
    assert not is_index("EURUSD#") and not is_index("XAUUSD#")
    # The live broker spec read 2026-12-04: 50 pips at 0.1 lot is $0.50 on an index.
    # $25 needs 2500 pips (25.00 index points).
    pips = target_pips(Info(), "DJIUSD#", 0.1)
    assert abs(pips - 2500.0) < 1e-6, pips
    usd = pips * 0.01 / 0.01 * 0.1 * 0.1
    assert abs(usd - 25.0) < 1e-6, usd
    # Bigger lot, same $25: fewer points.
    assert abs(target_pips(Info(), "NDXUSD#", 0.5) - 500.0) < 1e-6
    # Never under 50 pips, even on a huge lot.
    assert target_pips(Info(), "SPXUSD#", 1000) == 50.0
    # Forex and gold keep 50.
    assert target_pips(Fx(), "EURUSD#", 0.05) == 100.0
    assert target_pips(None, "XAUUSD#", 0.01) == 50.0
    # Unreadable index spec: no target rather than a small one.
    assert target_pips(None, "DJIUSD#", 0.1) is None
    assert target_pips(Info(), "DJIUSD#", 0) is None
    # Trail floor: $5 on indices, unchanged elsewhere.
    assert trail_floor("DJIUSD#", 3.0) == 5.0
    assert trail_floor("SPXUSD#", 6.5) == 6.5
    assert trail_floor("EURUSD#", 3.0) == 3.0
    # Close floors.
    assert close_floor("NDXUSD#", "pip_target") == 25.0
    assert close_floor("NDXUSD#", "quick_bank") == 25.0
    assert close_floor("NDXUSD#", "profit_trail") == 5.0
    assert close_floor("NDXUSD#", "basket") == 5.0
    assert close_floor("EURUSD#", "pip_target") is None
    print("INDEX_FLOOR_OK")


if __name__ == "__main__":
    _check()
