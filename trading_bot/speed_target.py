"""SPEED target: what the dashboard SPEED button runs (set by the Commander 2026-12-04).

When the SPEED switch is ON (speed_mode.json), HERMES runs the setup the dollar
replay tested (dollar_target_replay_2026-12-04.md, "both gates off, 20+"):

  * the currency meter still needs its 20-point gap (currency_strength.MIN_GAP)
  * the range gate (wait for pullback) is OFF
  * the H1+H4 structure check is OFF
  * every other entry check is unchanged
  * the lot is the broker minimum (0.01 on forex and gold), the size the replay used
  * the broker take-profit sits at $0.82 of net profit instead of 50 pips

Indices keep their own $25 / $5 floors (index_floor.py). A close is still
profit-only: nothing here creates a loss stop or closes a red trade.

When SPEED is OFF, nothing in this module changes HERMES.
Places no orders.
"""
import index_floor
import pip_target
import speed_mode

TARGET_USD = 0.82
MANUAL_MIN_USD = 5.0  # a manual trade (not opened by HERMES) is never banked under this (2026-12-08)


def active():
    return speed_mode.is_on()


def is_manual(pos):
    """True for a position the Commander opened by hand: magic 0 and no HERMES comment."""
    if pos is None:
        return False
    comment = str(getattr(pos, "comment", "") or "")
    return int(getattr(pos, "magic", 0) or 0) == 0 and not comment.upper().startswith("HERMES")


def _f(x):
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return None if x != x else x


def dollar_pips(info, symbol, lot, usd=TARGET_USD):
    """Pips worth `usd` at this lot, or None when the spec or lot is unreadable."""
    pip = pip_target.pip_price(info, symbol)
    tick_size = None if info is None else _f(getattr(info, "trade_tick_size", None))
    tick_value = None if info is None else _f(getattr(info, "trade_tick_value", None))
    lot = _f(lot)
    if not pip or not tick_size or not tick_value or not lot or tick_size <= 0 or tick_value <= 0 or lot <= 0:
        return None
    usd_per_pip = (pip / tick_size) * tick_value * lot
    return usd / usd_per_pip


def target_pips(info, symbol, lot, on=None):
    """Take-profit distance in pips. SPEED on: the pips worth $0.82 (indices keep their
    floor). SPEED off: exactly index_floor.target_pips, as before."""
    on = active() if on is None else on
    if not on or index_floor.is_index(symbol):
        return index_floor.target_pips(info, symbol, lot)
    return dollar_pips(info, symbol, lot)


def position_target_pips(info, symbol, pos, on=None):
    """target_pips for this open position, with manual trades floored at MANUAL_MIN_USD."""
    base = target_pips(info, symbol, getattr(pos, "volume", None), on)
    if not is_manual(pos):
        return base
    floor = dollar_pips(info, symbol, getattr(pos, "volume", None), MANUAL_MIN_USD)
    if floor is None:
        return None  # unreadable spec: no target rather than one under $5
    return floor if base is None else max(base, floor)


def gates_off(on=None):
    """True when the range gate and the H1+H4 structure check are skipped."""
    return active() if on is None else bool(on)


def lot(info, sized_lot, symbol=None, on=None):
    """SPEED on: the broker minimum lot (indices keep the sized lot). Off: sized_lot."""
    on = active() if on is None else on
    if not on or index_floor.is_index(symbol) or info is None:
        return sized_lot
    return _f(getattr(info, "volume_min", None)) or sized_lot


def _check():
    class Fx:  # EURUSD-style: 5 digits, $1 per point per lot
        point = 0.00001
        digits = 5
        trade_tick_size = 0.00001
        trade_tick_value = 1.0
        volume_min = 0.01

    class Gold:  # XAUUSD: 2 digits, $1 per 0.01 per lot
        point = 0.01
        digits = 2
        trade_tick_size = 0.01
        trade_tick_value = 1.0
        volume_min = 0.01

    class Idx:
        point = 0.01
        digits = 2
        trade_tick_size = 0.01
        trade_tick_value = 0.1
        volume_min = 0.1

    # $0.82 at 0.01 lot on EURUSD is 8.2 pips.
    p = target_pips(Fx(), "EURUSD#", 0.01, on=True)
    assert abs(p - 8.2) < 1e-9, p
    usd = p * 0.0001 / 0.00001 * 1.0 * 0.01
    assert abs(usd - 0.82) < 1e-9, usd
    # Gold: 1 pip = 0.10 of price = $0.10 at 0.01 lot, so $0.82 is 8.2 gold pips.
    assert abs(target_pips(Gold(), "XAUUSD#", 0.01, on=True) - 8.2) < 1e-9
    # SPEED off: forex target is 100 pips (2026-12-11).
    assert target_pips(Fx(), "EURUSD#", 0.01, on=False) == 100.0
    # Indices keep $25 in both modes.
    assert abs(target_pips(Idx(), "DJIUSD#", 0.1, on=True) - 2500.0) < 1e-6
    # Unreadable spec: no target rather than a wrong one.
    assert target_pips(None, "EURUSD#", 0.01, on=True) is None
    assert target_pips(Fx(), "EURUSD#", 0, on=True) is None
    # Gates and lot.
    assert gates_off(on=True) and not gates_off(on=False)
    assert lot(Fx(), 0.05, "EURUSD#", on=True) == 0.01
    assert lot(Fx(), 0.05, "EURUSD#", on=False) == 0.05
    assert lot(Idx(), 0.3, "DJIUSD#", on=True) == 0.3
    assert TARGET_USD == 0.82
    # MANUAL FLOOR (2026-12-08): a hand-opened trade's target is worth at least $5.
    class Pos:
        def __init__(self, volume, magic, comment):
            self.volume, self.magic, self.comment = volume, magic, comment

    man = Pos(0.10, 0, "")  # the shape of tickets 1137446 / 1137551
    assert is_manual(man) and not is_manual(Pos(0.01, 234011, "HERMES|pullback_buy"))
    assert not is_manual(Pos(0.01, 0, "HERMES|keltner_lower_buy")) and not is_manual(None)
    assert abs(target_pips(Fx(), "EURUSD#", 0.10, on=True) - 0.82) < 1e-9  # was banked at $0.80
    assert abs(position_target_pips(Fx(), "EURUSD#", man, on=True) - 5.0) < 1e-9  # $5 at 0.10 lot
    assert position_target_pips(Fx(), "EURUSD#", Pos(0.01, 0, ""), on=False) == 100.0  # 100 pips, above the $5 floor
    assert abs(position_target_pips(Fx(), "EURUSD#", Pos(0.01, 234011, "HERMES"), on=True) - 8.2) < 1e-9
    assert position_target_pips(None, "EURUSD#", man, on=True) is None
    print("MANUAL_FLOOR_OK")
    print("SPEED_TARGET_OK")


if __name__ == "__main__":
    _check()
