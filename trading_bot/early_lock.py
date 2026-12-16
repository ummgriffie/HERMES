"""Early profit lock: a trade that was up $3 does not come back red.

Before this, a broker stop only existed once it could lock $6.50. A trade that climbed
to +$3 or +$4 and turned over had no stop, so it could fall back through zero.

Rule (2026-12-01, Commander's option 2): once a trade is up ARM_USD, put the stop at
break-even plus CUSHION_USD, then trail it GIVE_USD behind the current profit. The stop is
always on the profit side of entry and never moves back. The $6.50 stage in profit_stop.py
and the $5 close bar are untouched: this only fills the gap below $6.50.

10-PIP ROOM (2026-12-08): the trail is never tighter than 10 pips at the trade's lot
(min_room, the same dollar figure the profit trail uses). The gap is the larger of
GIVE_USD and that room, and the lock only arms once profit can hold the cushion with
that full gap behind it. At a 0.01 forex lot 10 pips is $1, so nothing changes there.
"""

ENABLED = True
ARM_USD = 3.0       # profit that arms the lock
CUSHION_USD = 0.60  # locked above break-even; clears the $0.50 slip rule
GIVE_USD = 2.0      # the trail sits this far behind the current profit once it is above the cushion
# RUNNERS (2026-12-11): from RUNNER_START_USD the gap is at least this share of the
# current profit, so a big trade is not locked tight while it is still maturing.
RUNNER_START_USD = 8.0
RUNNER_GAP_PCT = 0.30


def target_lock_usd(profit, current_lock_usd=0.0, min_room=None):
    """Dollars the stop should lock now, or None when it should not move.

    Never below CUSHION_USD, never lower than the lock already in place.
    min_room is the dollar value of 10 pips for this trade; the stop never sits closer.
    """
    if not ENABLED:
        return None
    try:
        profit = float(profit)
        have = float(current_lock_usd or 0.0)
        room = float(min_room or 0.0)
    except (TypeError, ValueError):
        return None
    give = max(GIVE_USD, room)
    if profit >= RUNNER_START_USD:
        give = max(give, profit * RUNNER_GAP_PCT)
    if profit < max(ARM_USD, CUSHION_USD + give):
        return None
    want = max(CUSHION_USD, profit - give)
    if want <= have + 0.01:
        return None
    return round(want, 2)


def _check():
    assert target_lock_usd(2.99) is None                 # not armed yet
    assert target_lock_usd(3.0) == 1.0                   # armed: trails 2.00 behind
    assert target_lock_usd(2.0, 0.0) is None
    assert target_lock_usd(3.0, 1.0) is None             # already locked there
    assert target_lock_usd(4.5, 1.0) == 2.5              # trail follows price up
    assert target_lock_usd(3.5, 2.5) is None             # price fell back: stop never moves down
    assert target_lock_usd("x") is None
    # Whatever the profit, the lock is above break-even.
    for p in (3.0, 3.2, 4.0, 5.9):
        assert target_lock_usd(p) >= CUSHION_USD > 0.5
    # 10-pip room: 0.01 forex lot (10 pips = $1) keeps the old $2 gap.
    assert target_lock_usd(3.0, 0.0, 1.0) == 1.0
    # 0.03 forex lot (10 pips = $3): no lock at +$3, arms at +$3.60, always $3 behind.
    assert target_lock_usd(3.0, 0.0, 3.0) is None
    assert target_lock_usd(3.59, 0.0, 3.0) is None
    assert target_lock_usd(3.6, 0.0, 3.0) == 0.6
    assert target_lock_usd(5.0, 0.0, 3.0) == 2.0
    for p in (3.6, 4.0, 7.5, 20.0):
        assert p - target_lock_usd(p, 0.0, 3.0) >= 3.0 - 1e-9
    # Runners: at +$10 the gap is $3, at +$30 it is $9. Below $8 nothing changes.
    assert target_lock_usd(7.9, 0.0) == 5.9
    assert target_lock_usd(10.0, 0.0) == 7.0
    assert target_lock_usd(30.0, 0.0) == 21.0
    print("EARLY_LOCK_OK")


if __name__ == "__main__":
    _check()
