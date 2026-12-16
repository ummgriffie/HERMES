"""Lock a winner near its peak when the take-profit has not been hit.

The giveback is 1% of account balance, measured from that trade's profit peak.
It is never tighter than MIN_GIVEBACK_PIPS (10 pips) at that trade's lot, so a
HERMES winner has room to breathe. Manual trades are not trailed (hermes.py).
That giveback is the reversal. The stop locks the rest, on the profit side of
entry only. A red trade is not closed and is not given a loss stop.
"""
import json
import os

GIVEBACK_PCT = 0.01
# HERMES winners get room too (2026-12-08). The giveback is never tighter than
# this many pips behind the peak, whatever 1% of the balance works out to.
MIN_GIVEBACK_PIPS = 10.0
# A stop closer than this can slip through and print red. Seen on the 05:26 fills.
MIN_LOCK_USD = 0.50
# Do not cut a trade until it can still book this. A smaller winner is left to
# mature. $3, not $33. The old $0.50 floor was the penny pinch.
MATURE_USD = 3.00
# RUNNERS (2026-12-11): a big winner gets a wider giveback so the trail does not
# close it before it matures. From RUNNER_START_USD of peak profit the room is at
# least RUNNER_GIVEBACK_PCT of that peak. $8 peak: $2.40 room. $30 peak: $9 room.
RUNNER_START_USD = 8.00
RUNNER_GIVEBACK_PCT = 0.30
# TIGHTEN AS IT MATURES (2026-12-11): a flat share gives back too much on a big
# runner ($60 peak at 30% is an $18 slide). Each tier is (peak from, share of peak).
# The share shrinks as the peak grows, so a runner is held at first and protected later.
RUNNER_TIERS = ((80.0, 0.15), (40.0, 0.20), (20.0, 0.25), (8.0, 0.30))
# A hand-placed trade gets this much more room than a HERMES trade at every tier.
MANUAL_EXTRA_PCT = 0.10
# MANUAL RUNNERS (2026-12-11): HERMES manages hand-placed winners too, but gently.
# Nothing happens until the peak reaches MANUAL_ARM_USD. Then a broker stop locks the
# peak minus MANUAL_GIVEBACK_PCT of it (at least the 10-pip room). Never a market close.
MANUAL_ARM_USD = 8.00
MANUAL_GIVEBACK_PCT = 0.40
# BREAKEVEN (2026-12-11): a hand-placed trade that peaked at BREAKEVEN_ARM_USD but is
# under the $8 runner start gets a broker stop just over entry, so a small winner
# cannot fall back to red. Stop only, never a market close, never a loss stop.
BREAKEVEN_ARM_USD = 5.00
BREAKEVEN_LOCK_USD = 0.60
# NET FLOOR (Commander 2026-12-15): "never set a stoploss that is less than 2 dollars
# after fees". EURCHF 1181555 (0.30 lot) got a $0.69 breakeven stop 4.5 min in, off a
# $5.18 peak (under 2 pips at that lot), and closed -$1.41 net. No stop may lock less
# than NET_MIN_LOCK_USD after round-trip commission and swap.
NET_MIN_LOCK_USD = 2.00
# BIG WIN LOCK (Commander 2026-12-11): once a trade peaks at BIG_WIN_ARM_USD the
# broker stop locks at least BIG_WIN_LOCK_USD. $105 peak -> stop at +$100. Above
# that the tier trail still tightens, so $100 is a floor, not a cap.
BIG_WIN_ARM_USD = 105.00
BIG_WIN_LOCK_USD = 100.00


def big_win_lock(peak):
    """Dollars the big-win floor locks, or None under the $105 peak."""
    try:
        peak = float(peak)
    except (TypeError, ValueError):
        return None
    if peak != peak or peak < BIG_WIN_ARM_USD:
        return None
    return BIG_WIN_LOCK_USD


def net_floor(fees=0.0):
    """Gross dollars a stop must lock so it still banks NET_MIN_LOCK_USD after fees.

    fees: round-trip commission plus swap cost for this trade, as a positive number.
    """
    try:
        fees = float(fees)
    except (TypeError, ValueError):
        fees = 0.0
    if fees != fees or fees < 0:
        fees = 0.0
    return round(NET_MIN_LOCK_USD + fees, 2)


def breakeven_lock(peak, fees=0.0, min_room=None):
    """Dollars a breakeven stop should lock on a manual winner, or None while it matures.

    The stop locks $2 net of fees. It arms only once the peak clears that lock plus the
    trade's room: the larger of MANUAL_GIVEBACK_PCT of the peak and min_room (10 pips at
    this lot). A bigger lot has bigger room, so it waits for a bigger peak. Never under
    a $5 peak. Called only while manual_lock has no safe lock.
    """
    try:
        peak = float(peak)
    except (TypeError, ValueError):
        return None
    if peak != peak or peak < BREAKEVEN_ARM_USD:
        return None
    try:
        room_floor = float(min_room) if min_room is not None else 0.0
    except (TypeError, ValueError):
        room_floor = 0.0
    if room_floor != room_floor:
        room_floor = 0.0
    lock = net_floor(fees)
    room = max(peak * MANUAL_GIVEBACK_PCT, room_floor)
    if peak - room + 1e-9 < lock:
        return None
    return lock


def runner_pct(peak):
    """Share of the peak a HERMES runner may give back, or 0.0 when it is not a runner yet."""
    try:
        peak = float(peak)
    except (TypeError, ValueError):
        return 0.0
    if peak != peak:
        return 0.0
    for start, pct in RUNNER_TIERS:
        if peak >= start:
            return pct
    return 0.0


def manual_lock(peak, floor=None, min_room=None):
    """Dollars a broker stop should lock on a manual winner, or None while it runs free.

    The giveback share is the HERMES runner share plus MANUAL_EXTRA_PCT, so it also
    shrinks as the peak grows: 40% at $8, 35% at $20, 30% at $40, 25% at $80.
    """
    try:
        peak = float(peak)
    except (TypeError, ValueError):
        return None
    if peak != peak or peak < MANUAL_ARM_USD:
        return None
    try:
        room_floor = float(min_room) if min_room is not None else 0.0
    except (TypeError, ValueError):
        room_floor = 0.0
    if room_floor != room_floor:
        room_floor = 0.0
    base = runner_pct(peak)
    share = base + MANUAL_EXTRA_PCT if base else MANUAL_GIVEBACK_PCT
    lock = round(peak - max(peak * share, room_floor), 2)
    big = big_win_lock(peak)
    if big is not None and lock < big:
        lock = big
    if lock < _floor(floor) or lock <= MIN_LOCK_USD:
        return None
    return lock


def giveback_usd(balance, min_room=None, peak=None):
    """Dollars this trail may give back from the peak. None if the balance is unreadable.

    min_room is the dollar value of MIN_GIVEBACK_PIPS for this one position. The
    larger of it and the 1% share wins, so the trail never sits tighter than that.
    peak (optional): once it reaches RUNNER_START_USD the runner share is a third floor.
    """
    try:
        balance = float(balance)
    except (TypeError, ValueError):
        return None
    if balance <= 0:
        return None
    room = round(balance * GIVEBACK_PCT, 2)
    try:
        floor = float(min_room) if min_room is not None else 0.0
    except (TypeError, ValueError):
        floor = 0.0
    if floor != floor:
        floor = 0.0
    runner = 0.0
    try:
        if peak is not None and float(peak) >= RUNNER_START_USD:
            runner = float(peak) * runner_pct(peak)
    except (TypeError, ValueError):
        runner = 0.0
    room = max(room, floor, runner)
    # BIG WIN LOCK: from a $105 peak the room never lets the lock fall under $100.
    big = big_win_lock(peak)
    if big is not None:
        room = min(room, float(peak) - big)
    return round(room, 2)


def update_peak(stored, profit):
    """Highest profit seen on this ticket. A later dip does not lower it."""
    try:
        profit = float(profit)
    except (TypeError, ValueError):
        return stored
    try:
        stored = float(stored)
    except (TypeError, ValueError):
        return profit
    return profit if profit > stored else stored


def _floor(floor):
    """The maturity floor for this call. None means the shared MATURE_USD."""
    try:
        return MATURE_USD if floor is None else max(float(floor), MATURE_USD)
    except (TypeError, ValueError):
        return MATURE_USD


def lock_usd(peak, balance, floor=None, min_room=None):
    """Dollars the broker stop should lock, or None when that lock is not safe yet.

    None means the stop would sit at or under the slip cushion. Do not invent a
    loss stop in that case. floor raises the maturity floor for one symbol
    (indices use $5, see index_floor.py). It never lowers it under MATURE_USD.
    min_room: dollar value of the 10-pip minimum giveback for this position.
    """
    floor = _floor(floor)
    room = giveback_usd(balance, min_room, peak)
    try:
        peak = float(peak)
    except (TypeError, ValueError):
        return None
    if room is None:
        return None
    lock = round(peak - room, 2)
    # Under the floor the trade has not matured. Do not place a stop that banks less.
    if lock < floor or lock <= MIN_LOCK_USD:
        return None
    return lock


def trail_decision(peak, profit, at_tp, balance, floor=None, min_room=None):
    """Return tp, close, arm, or hold.

    tp: the take-profit is already hit. Leave the close to that target.
    close: the trade gave back the 1% and is still at $3 or more. The caller
    market-closes it, because the take-profit was not hit.
    arm: still inside the 1% band, and a stop can lock $3 or more.
    hold: under $3, not a winner yet, or the lock would bank less than $3.
    floor: per-symbol maturity floor ($5 on indices). None = MATURE_USD.
    min_room: dollar value of the 10-pip minimum giveback for this position.
    """
    if at_tp:
        return "tp"
    floor = _floor(floor)
    room = giveback_usd(balance, min_room, peak)
    try:
        peak = float(peak)
        profit = float(profit)
    except (TypeError, ValueError):
        return "hold"
    if room is None or peak <= 0 or profit <= 0:
        return "hold"
    # Let it mature. Protection does not kick in under the floor.
    if profit < floor or peak < floor:
        return "hold"
    if profit + 1e-9 <= peak - room:
        if profit >= floor and profit > MIN_LOCK_USD:
            return "close"
        return "hold"
    if lock_usd(peak, balance, floor, min_room) is not None:
        return "arm"
    return "hold"


def load(path):
    try:
        with open(path, encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    out = {}
    for key, value in raw.items():
        try:
            out[str(int(key))] = float(value)
        except (TypeError, ValueError):
            continue
    return out


def save(path, peaks):
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    tmp = path + ".tmp"
    body = {str(k): round(float(v), 2) for k, v in peaks.items()}
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(body, handle, indent=2, sort_keys=True)
    os.replace(tmp, path)


def _check():
    # $16.04 balance, the live read. 1% is $0.16.
    assert giveback_usd(16.04) == 0.16
    assert giveback_usd(0) is None
    assert giveback_usd("x") is None
    assert update_peak(None, 1.2) == 1.2
    assert update_peak(10.37, 1.80) == 10.37
    assert update_peak(1.80, 10.37) == 10.37
    # The 02:24 USDCHF sell. Peak $10.37, no take-profit hit.
    # Runner room: $9.00 is inside the $3.11 band, so it holds the stop and runs on.
    assert trail_decision(10.37, 9.00, False, 16.04) == "arm"
    assert trail_decision(10.37, 7.20, False, 16.04) == "close"
    # Still inside the 1% band: arm the stop, do not market-close yet.
    assert trail_decision(10.37, 10.30, False, 16.04) == "arm"
    # Peak $10.37 is a runner: room is 30% of the peak, $3.11, so the lock is $7.26.
    assert lock_usd(10.37, 16.04) == 7.26
    # Take-profit hit: the target is the exit, not the trail.
    assert trail_decision(10.37, 9.00, True, 16.04) == "tp"
    # The open ticket started red and stayed red. No loss stop, no close.
    assert trail_decision(-0.18, -6.78, False, 16.04) == "hold"
    assert lock_usd(-0.18, 16.04) is None
    # A $0.40 peak cannot lock $0.50 after the giveback. Do not place a scratch stop.
    assert lock_usd(0.40, 16.04) is None
    assert trail_decision(0.40, 0.20, False, 16.04) == "hold"
    # Gave the profit back through the cushion. Do not market-close a scratch.
    assert trail_decision(10.37, 0.20, False, 16.04) == "hold"
    # Under $3: leave it alone. The old $0.50 floor was the penny pinch.
    assert trail_decision(2.80, 2.50, False, 16.04) == "hold"
    assert lock_usd(2.80, 16.04) is None
    # Peak $3.10 on a $16 account gives back $0.16. Lock would be $2.94. Not yet.
    assert lock_usd(3.10, 16.04) is None
    assert trail_decision(3.10, 3.05, False, 16.04) == "hold"
    # Peak $4.00, giveback $0.16, lock $3.84. Inside the band: arm, do not cut.
    assert lock_usd(4.00, 16.04) == 3.84
    assert trail_decision(4.00, 3.90, False, 16.04) == "arm"
    # Gave back the 1% and is still at $3 or more: close.
    assert trail_decision(4.00, 3.80, False, 16.04) == "close"
    # Fell through $3 after a $4 peak. Do not market-close under the floor.
    assert trail_decision(4.00, 2.50, False, 16.04) == "hold"
    # This account. 1% of $10.39 is $0.10. A $3.00 lock needs a $3.10 peak.
    assert giveback_usd(10.39) == 0.10
    assert lock_usd(3.09, 10.39) is None
    assert lock_usd(3.10, 10.39) == 3.00
    # Index floor $5 (2026-12-04). A $4.80 index lock is refused, $5 and up is placed.
    assert lock_usd(4.90, 10.39, 5.0) is None
    assert lock_usd(5.10, 10.39, 5.0) == 5.00
    assert trail_decision(4.90, 4.70, False, 10.39, 5.0) == "hold"
    assert trail_decision(8.00, 4.90, False, 10.39, 5.0) == "hold"
    assert trail_decision(8.00, 5.20, False, 10.39, 5.0) == "close"
    # A floor under $3 never weakens the shared floor.
    assert lock_usd(2.90, 10.39, 1.0) is None
    # 10-pip minimum giveback (2026-12-08). EURUSD at 0.03 lot: 10 pips is $3.00.
    # 1% of $40 is $0.40, so the 10 pips win.
    assert giveback_usd(40.0, 3.00) == 3.00
    assert giveback_usd(40.0, None) == 0.40
    assert giveback_usd(400.0, 3.00) == 4.00  # 1% is wider here, so it wins
    assert giveback_usd(40.0, "x") == 0.40
    # Peak $5.00: the old 1% trail closes at $4.55. With 10 pips of room it holds.
    assert trail_decision(5.00, 4.55, False, 40.0) == "close"
    assert trail_decision(5.00, 4.55, False, 40.0, None, 3.00) == "hold"
    # Peak $5.00 minus $3.00 room is $2.00, under $3. No stop yet.
    assert lock_usd(5.00, 40.0, None, 3.00) is None
    # Peak $8.00: lock $5.00. Inside the band arms, more than 10 pips back closes.
    assert lock_usd(8.00, 40.0, None, 3.00) == 5.00
    assert trail_decision(8.00, 6.00, False, 40.0, None, 3.00) == "arm"
    assert trail_decision(8.00, 4.90, False, 40.0, None, 3.00) == "close"
    # Runners (2026-12-11). Peak under $8 keeps the old room, peak $8+ gets 30%.
    assert giveback_usd(40.0, None, 7.99) == 0.40
    assert giveback_usd(40.0, None, 8.0) == 2.40
    assert giveback_usd(40.0, 3.0, 8.0) == 3.0
    assert giveback_usd(40.0, None, 30.0) == 7.5
    assert giveback_usd(40.0, None, "x") == 0.40
    # A $30 peak that pulls back to $24 is held: only a $7.50 giveback closes it.
    assert trail_decision(30.0, 24.0, False, 40.0) == "arm"
    assert trail_decision(30.0, 20.9, False, 40.0) == "close"
    assert lock_usd(30.0, 40.0) == 22.5
    # Tiers: the share of the peak shrinks as the runner grows.
    assert runner_pct(7.99) == 0.0 and runner_pct("x") == 0.0
    assert runner_pct(8) == 0.30 and runner_pct(20) == 0.25
    assert runner_pct(40) == 0.20 and runner_pct(80) == 0.15
    assert giveback_usd(40.0, None, 60.0) == 12.0
    assert giveback_usd(40.0, None, 100.0) == 15.0
    # Manual runners (2026-12-11): free under an $8 peak, then 40% room, stop only.
    assert manual_lock(7.99) is None and manual_lock("x") is None
    assert manual_lock(8.0) == 4.8
    assert manual_lock(30.0) == 19.5
    assert manual_lock(60.0) == 42.0
    assert manual_lock(100.0) == 75.0
    assert manual_lock(10.0, None, 6.0) == 4.0
    assert manual_lock(8.0, 5.0) is None
    # Breakeven (2026-12-15): locks $2 net of fees, only once the peak clears lock + room.
    assert breakeven_lock(4.99) is None and breakeven_lock("x") is None
    assert net_floor(0) == 2.0 and net_floor(2.16) == 4.16 and net_floor(-1) == 2.0 and net_floor("x") == 2.0
    assert breakeven_lock(5.0) == 2.0                 # $5 peak, 40% room $2: lock $2 fits under $3
    assert breakeven_lock(5.0, 0.07, 1.0) == 2.07     # 0.01 lot: tiny fees, 10 pips = $1
    # EURCHF 1181555: 0.30 lot, $5.18 peak, ~$2.16 fees, 10 pips ~$32. No stop yet.
    assert breakeven_lock(5.18, 2.16, 32.0) is None
    # Same trade once it has really run: $40 peak - $32 room = $8, over the $4.16 lock.
    assert breakeven_lock(40.0, 2.16, 32.0) == 4.16
    assert breakeven_lock(36.0, 2.16, 32.0) is None   # $4.00 left is under $4.16
    assert breakeven_lock(5.0, 1.5) is None           # $3.50 lock does not fit under a $5 peak
    # Big win lock (2026-12-11): $105 peak -> stop at +$100, HERMES and manual.
    assert big_win_lock(104.99) is None and big_win_lock("x") is None
    assert big_win_lock(105.0) == 100.0
    assert lock_usd(104.0, 40.0) == 88.4          # under $105: normal 15% tier
    assert lock_usd(105.0, 40.0) == 100.0
    assert lock_usd(105.0, 40.0, None, 3.0) == 100.0
    assert lock_usd(150.0, 40.0) == 127.5         # tier lock already above $100
    assert trail_decision(105.0, 101.0, False, 40.0) == "arm"
    assert trail_decision(105.0, 99.9, False, 40.0) == "close"
    assert manual_lock(105.0) == 100.0
    assert manual_lock(200.0) == 150.0
    # $50-100 winners still get room: a $60 peak holds down to $48.
    assert trail_decision(60.0, 50.0, False, 40.0) == "arm"
    assert lock_usd(60.0, 40.0) == 48.0
    print("PROFIT_TRAIL_OK")


if __name__ == "__main__":
    _check()
