"""Runner and lagger. Places no orders.

A runner is profit that keeps rising. The rise can be fast or slow.
Time does not make a runner. Profit under $1 is not a runner.

A lagger has been open a long time and its profit is not rising.
A long hold whose profit is still rising is a runner, not a lagger.

HERMES holds a runner because the profit is still increasing.
It does not hold a lagger for a run. A red close is still refused,
and nothing here banks a trade.
"""
import json
import os

RUNNER_USD = 1.0
RISE_USD = 1.0
GIVEBACK_USD = 0.50
LAGGER_SEC = 30 * 60
RAPID_SEC = 10 * 60
STALL_SEC = 8 * 60
STALL_USD = 0.25
SAMPLE_GAP_S = 20
SAMPLE_KEEP = 48


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _pts(samples):
    out = []
    for row in samples or []:
        if isinstance(row, dict):
            t, p = _f(row.get("t")), _f(row.get("p"))
        else:
            t, p = None, _f(row)
        if p is None:
            continue
        out.append({"t": t, "p": p})
    return out


def _stalled(pts, profit, now):
    """True when the last several minutes did not move the profit."""
    if now is None:
        return False
    recent = [row for row in pts if row["t"] is not None and now - row["t"] <= STALL_SEC + 120]
    recent.append({"t": now, "p": profit})
    timed = [row for row in recent if row["t"] is not None]
    if len(timed) < 2 or timed[-1]["t"] - timed[0]["t"] < STALL_SEC:
        return False
    vals = [row["p"] for row in timed]
    return max(vals) - min(vals) < STALL_USD


def classify(profit, age_sec, samples=None, now=None):
    """Return role, pace, why, hold, and hold_why. Never places an order.

    samples are {"t", "p"} oldest first. `now` is the unix time of this reading.
    The open is treated as $0, so a later reading of $1 or more is a rise.
    """
    profit = _f(profit)
    if profit is None:
        profit = 0.0
    age = _f(age_sec)
    if age is None or age < 0:
        age = 0.0
    pts = _pts(samples)
    opened = None if now is None else now - age
    peak = max([row["p"] for row in pts] + [profit])
    rose = peak + 1e-9 >= RISE_USD and profit + 1e-9 >= RUNNER_USD
    gave_back = rose and profit + GIVEBACK_USD + 1e-9 < peak
    stalled = _stalled(pts, profit, now)
    running = rose and not gave_back and not stalled

    pace = None
    if running:
        role = "runner"
        hit = None
        for row in pts:
            if row["p"] + 1e-9 >= RUNNER_USD and row["t"] is not None:
                hit = row["t"]
                break
        if hit is None and profit + 1e-9 >= RUNNER_USD:
            hit = now
        if opened is not None and hit is not None and hit - opened <= RAPID_SEC:
            pace = "rapid"
        else:
            pace = "extended"
        why = (
            "Profit is rising"
            + (" fast" if pace == "rapid" else " over time")
            + f", now ${profit:.2f}. Time does not make this a runner."
        )
        hold = "runner"
        hold_why = "Held because the profit is still increasing, not because of how long it has been open."
    elif age + 1e-9 >= LAGGER_SEC:
        role = "lagger"
        why = (
            f"Open {age / 60:.0f} min and profit is not rising (${profit:.2f}). "
            "A long hold is a lagger. Time does not make it a runner."
        )
        hold = "rule"
        hold_why = (
            "Not held for a run. A red close is refused, and nothing banks before 50 pips."
        )
    else:
        role = "fresh"
        if profit + 1e-9 < RUNNER_USD:
            why = f"Just placed. Profit ${profit:.2f} is under ${RUNNER_USD:.0f}, so it is not a runner yet."
        elif gave_back:
            why = f"Profit reached ${peak:.2f} and gave back to ${profit:.2f}. Not a runner until it rises again."
        else:
            why = "Just placed. Not a runner until profit is rising, and not a lagger yet."
        hold = "fresh"
        hold_why = "Held because it was just placed. A runner needs rising profit. A lagger is a long stall."

    return {
        "role": role,
        "pace": pace,
        "why": why,
        "hold": hold,
        "hold_why": hold_why,
        "profit": round(profit, 2),
        "age_sec": int(age),
    }


def observe(store, ticket, profit, age_sec, now, gap=None):
    """Append a profit sample and classify. `store` is {ticket: {samples: [...]}}."""
    gap = SAMPLE_GAP_S if gap is None else gap
    key = str(ticket)
    rec = store.setdefault(key, {"samples": []})
    samples = list(rec.get("samples") or [])
    p = round(float(profit), 4)
    t = float(now)
    if not samples or samples[-1].get("t") is None or t - float(samples[-1]["t"]) >= gap:
        samples.append({"t": t, "p": p})
    rec["samples"] = samples[-SAMPLE_KEEP:]
    decision = classify(p, age_sec, rec["samples"], now=t)
    rec.update(decision)
    rec["updated"] = t
    return store, decision


def seat_ticket(roles, min_profit):
    """Oldest lagger that may be banked to free a seat, or None.

    Never a runner. The caller still has to be at the 50 pip target and
    must refuse a red close. This function places nothing.
    """
    floor = _f(min_profit)
    if floor is None:
        floor = RUNNER_USD
    floor = max(floor, RUNNER_USD)
    lag = []
    for row in roles or []:
        if row.get("role") != "lagger" or not row.get("at_target"):
            continue
        profit = _f(row.get("profit"))
        if profit is None or profit + 1e-9 < floor:
            continue
        lag.append(row)
    if not lag:
        return None
    lag.sort(key=lambda row: _f(row.get("age_sec")) or 0.0, reverse=True)
    return lag[0].get("ticket")


def load_samples(path):
    try:
        with open(path, encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, ValueError):
        return {}
    tickets = raw.get("tickets") if isinstance(raw, dict) else None
    if not isinstance(tickets, dict):
        return {}
    return tickets


def save(path, store, live_tickets):
    """Keep samples for trades still open. Drop the rest."""
    keep = {str(t) for t in live_tickets}
    tickets = {k: v for k, v in (store or {}).items() if str(k) in keep}
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump({"tickets": tickets}, handle)
    os.replace(tmp, path)
    return tickets


def attach(positions, path, now=None):
    """Add role fields to dashboard position rows. Reads samples. Places nothing."""
    store = load_samples(path)
    out = []
    for pos in positions or []:
        row = dict(pos)
        key = str(pos.get("ticket"))
        rec = store.get(key) or {}
        samples = rec.get("samples") or []
        age = _f(rec.get("age_sec"))
        if age is None:
            age = _f(pos.get("age_sec")) or 0.0
        decision = classify(pos.get("profit"), age, samples, now=now)
        row["role"] = decision["role"]
        row["role_pace"] = decision["pace"]
        row["role_why"] = decision["why"]
        row["hold_why"] = decision["hold_why"]
        out.append(row)
    return out


def _check():
    # Under $1 after a long hold is a lagger, not a runner. The GBPCHF close.
    slow = classify(0.74, 117.5 * 60, [{"t": 0, "p": 0.2}, {"t": 3600, "p": 0.74}], now=117.5 * 60)
    assert slow["role"] == "lagger" and slow["pace"] is None, slow
    assert "not a runner" in slow["why"].lower() or "does not make it a runner" in slow["why"]

    # Rising profit over a long hold is a runner. Time does not demote it.
    climb = []
    for i, p in enumerate((0.2, 0.8, 1.4, 2.2, 3.1, 4.0)):
        climb.append({"t": i * 1200, "p": p})
    held = classify(4.0, 100 * 60, climb, now=100 * 60)
    assert held["role"] == "runner" and held["pace"] == "extended", held
    assert held["hold"] == "runner"

    # A fast rise is still a runner, and the pace says so.
    fast = classify(2.40, 4 * 60, [{"t": 100, "p": 0.1}, {"t": 200, "p": 2.4}], now=240)
    assert fast["role"] == "runner" and fast["pace"] == "rapid", fast

    # Just placed, under $1: fresh. Not a lagger yet.
    new = classify(0.20, 5 * 60, [{"t": 0, "p": 0.2}], now=300)
    assert new["role"] == "fresh", new

    # Gave back the rise: not a runner. Young, so not a lagger either.
    back = classify(1.20, 12 * 60, [{"t": 0, "p": 0.2}, {"t": 120, "p": 2.4}, {"t": 400, "p": 1.2}], now=720)
    assert back["role"] == "fresh" and back["pace"] is None, back

    # A flat $3 for a long time is a lagger. Profit that is not rising is not a runner.
    flat = [{"t": i * 60, "p": 3.0} for i in range(40)]
    stalled = classify(3.0, 40 * 60, flat, now=40 * 60)
    assert stalled["role"] == "lagger", stalled

    # Seat: a runner is never the one freed. A lagger under $1 is never freed.
    roles = [
        {"ticket": 1, "role": "runner", "profit": 6.0, "at_target": True, "age_sec": 4000},
        {"ticket": 2, "role": "lagger", "profit": 0.74, "at_target": True, "age_sec": 7000},
        {"ticket": 3, "role": "lagger", "profit": 5.40, "at_target": False, "age_sec": 5000},
        {"ticket": 4, "role": "lagger", "profit": 5.10, "at_target": True, "age_sec": 2400},
        {"ticket": 5, "role": "lagger", "profit": 8.0, "at_target": True, "age_sec": 9000},
    ]
    assert seat_ticket(roles, 5.0) == 5, seat_ticket(roles, 5.0)
    assert seat_ticket(roles[:3], 5.0) is None

    print("TRADE_ROLE_OK")


if __name__ == "__main__":
    _check()
