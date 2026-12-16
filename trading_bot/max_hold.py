"""60-MINUTE LIMIT (set by the Commander 2026-12-09): a HERMES trade is not held past an hour.

"hermes trades should not be open past an hour" — AUDUSD 1139107 (keltner_upper_sell)
sat red for over 25 hours. Replay of the 51 current forex HERMES trades: 29 were
still open past 60 minutes, and the ones that were wrong at 60 minutes mostly stayed wrong.

This rule overrides the profit-only close for HERMES trades at the 60-minute mark, so
the close can be red. Manual trades (speed_target.is_manual) are never touched: their
own TP/SL decide the exit. Places no orders; hermes.py does the close.
Knobs: ENABLED, MAX_MINUTES.
"""
ENABLED = True
MAX_MINUTES = 60
# Commander 2026-12-11: four overnight losers were closed red by this rule at 60 min
# (NZDCHF -2.45, USDJPY -0.96, EURCHF -2.59, GBPCHF -1.04). A trade that never had room
# to reach profit must not be cut. False = the 60-minute close only banks a green trade;
# a red one is held until it recovers (the manual shield is the last-resort backstop).
CLOSE_RED = False
# RUNNERS (Commander 2026-12-11, "hold winners properly"): a trade whose profit peak
# reached RUNNER_PEAK_USD is not closed at 60 minutes. The profit trail owns its exit,
# so a good trade can run to $50-100 (and lock +$100 from a $105 peak).
RUNNER_PEAK_USD = 8.00
# NET FLOOR (Commander 2026-12-14): GBPJPY 1176730 was closed at 66 min with price
# profit $0.00, a -$0.36 fee loss. MT5 position profit excludes commission and swap,
# so the 60-minute close now banks only when profit + swap + round-trip commission
# is at least NET_FLOOR_USD. Anything under it is held like a red trade (toward its TP).
# Commander 2026-12-14: "the safest close price for trades like that would be .90 cents".
NET_FLOOR_USD = 0.90


def net_profit(pos, entry_commission=None):
    """Profit after swap and round-trip commission. entry_commission is the (negative)
    commission the broker charged on the entry deal; the exit is charged the same again."""
    profit = float(getattr(pos, "profit", 0.0) or 0.0)
    swap = float(getattr(pos, "swap", 0.0) or 0.0)
    try:
        comm = float(entry_commission or 0.0)
    except (TypeError, ValueError):
        comm = 0.0
    return profit + swap + 2.0 * min(comm, 0.0)


def age_minutes(pos_time, server_now):
    """Minutes since the position opened, both in broker server seconds. None if unreadable."""
    try:
        age = (float(server_now) - float(pos_time)) / 60.0
    except (TypeError, ValueError):
        return None
    if age != age or age < 0:
        return None
    return age


def due(pos, server_now, manual, peak=None, entry_commission=None):
    """True when this HERMES position has been open MAX_MINUTES or longer.

    peak: this ticket's highest profit. A runner (peak at RUNNER_PEAK_USD+) is left to the trail.
    entry_commission: commission on the entry deal; the close only banks a net-green trade.
    """
    if not ENABLED or pos is None or manual:
        return False
    age = age_minutes(getattr(pos, "time", None), server_now)
    if age is None or age < MAX_MINUTES:
        return False
    if not CLOSE_RED and net_profit(pos, entry_commission) < NET_FLOOR_USD:
        return False
    try:
        if peak is not None and float(peak) >= RUNNER_PEAK_USD:
            return False
    except (TypeError, ValueError):
        pass
    return True


def _check():
    class P:
        def __init__(self, t, profit=1.0, swap=0.0):
            self.time = t
            self.profit = profit
            self.swap = swap
    now = 1_000_000
    assert not due(P(now - 59 * 60), now, False)
    assert due(P(now - 60 * 60), now, False)
    assert due(P(now - 1543 * 60), now, False)          # the AUDUSD 1139107 case
    assert not due(P(now - 1543 * 60), now, True)       # manual trades are never closed
    assert not due(P(now - 120 * 60, -2.45), now, False)  # red past 60 min is held, not cut
    assert not due(P(now - 120 * 60, 0.81), now, False)   # green under the $0.90 floor is held
    assert due(P(now - 120 * 60, 1.00), now, False)       # green over the floor is still banked
    assert not due(P(now - 1543 * 60, -5.0), now, False)  # AUDUSD-style red stays held too
    assert not due(P(None), now, False)
    assert not due(P(now + 600), now, False)            # clock skew: never close
    assert not due(None, now, False)
    # Runners are held past 60 min; the trail decides their exit.
    assert not due(P(now - 90 * 60, 20.0), now, False, 25.0)
    assert not due(P(now - 90 * 60, 6.0), now, False, 8.0)
    assert due(P(now - 90 * 60, 3.0), now, False, 4.0)    # small green still banked
    assert due(P(now - 90 * 60, 3.0), now, False, "x")
    # Net floor: the GBPJPY 1176730 close (price $0.00, $0.18 commission a side) is held.
    assert not due(P(now - 66 * 60, 0.0), now, False, 0.2, -0.18)
    assert not due(P(now - 66 * 60, 0.70), now, False, 0.9, -0.18)   # 0.70-0.36 = 0.34 net
    assert not due(P(now - 66 * 60, 0.90), now, False, 1.0, -0.18)   # 0.90-0.36 = 0.54 net: held
    assert not due(P(now - 66 * 60, 1.20), now, False, 1.3, -0.18)   # 1.20-0.36 = 0.84 net: held
    assert due(P(now - 66 * 60, 1.26), now, False, 1.3, -0.18)       # 1.26-0.36 = 0.90 net: banked
    assert due(P(now - 66 * 60, 1.50), now, False, 1.6, -0.18)       # 1.14 net: banked
    assert not due(P(now - 66 * 60, 0.95, -0.10), now, False)        # swap pulls it under (0.85)
    assert due(P(now - 66 * 60, 0.90), now, False)                   # no fees: exactly 0.90 banks
    assert not due(P(now - 66 * 60, 0.30), now, False)               # tiny green is held
    assert abs(net_profit(P(0, 1.0, -0.1), -0.18) - 0.54) < 1e-9
    print("MAX_HOLD_OK")


if __name__ == "__main__":
    _check()
