"""Pace: SPEED mode is normal HERMES with its clock sped up 5x.

Same strategy, same filters, same dollar bar, same 5-trade book. SPEED only
changes how fast HERMES looks, re-enters and tolerates distance to the bar:

  * scan sleep and the freed-slot sleep are divided by the factor
  * the entry cooldown is divided by the factor
  * the quick-bank window is divided by the factor
  * the reach filter (how many M1 ATRs away the dollar bar may sit) is divided by
    the factor, so only setups whose bar is close enough to be hit about 5x sooner
    are taken. The dollar bar itself is NOT shrunk, so a win is never smaller.
  * idle fill: when HERMES is flat, a meter-backed trade is placed after a wait that is
    also divided by the factor, so a trade is always on, in both modes.

The factor is 5 while the dashboard SPEED switch is ON (speed_mode.json), else 1.
"""
import speed_mode

FACTOR = 5
IDLE_FILL_S = 30.0       # flat this long at normal pace before the idle fill places a trade
ENTRY_EVERY_S = 120.0    # no new entry this long and a seat is free: the fill looks for one (2026-12-04)
MIN_SLEEP_S = 0.2


def factor():
    return FACTOR if speed_mode.is_on() else 1


def sleep_s(base, f):
    f = max(1, int(f))
    return max(MIN_SLEEP_S, float(base) / f) if f > 1 else float(base)


def scaled_profile(prof, f, default_cooldown):
    """Copy of prof with its time-based knobs compressed by f. f <= 1 returns prof unchanged."""
    f = max(1, int(f))
    if f == 1:
        return prof
    out = dict(prof)
    cd = out.get("cooldown_s", default_cooldown)
    out["cooldown_s"] = max(1, int(round(float(cd) / f)))
    if out.get("bank_window_min") is not None:
        out["bank_window_min"] = max(0.2, float(out["bank_window_min"]) / f)
    if out.get("reach_atr") is not None:
        out["reach_atr"] = max(1.0, float(out["reach_atr"]) / f)
    return out


def idle_due(flat_since, now, f):
    """True when HERMES has been flat long enough that the idle fill may place a trade."""
    if flat_since is None:
        return False
    return (now - flat_since) >= IDLE_FILL_S / max(1, int(f))


def entry_due(last_entry, now, f, open_n, max_open):
    """True when no trade has opened for ENTRY_EVERY_S (divided by the SPEED factor)
    and the book has a free seat. Open trades do not stop it, so the pace holds while
    earlier trades are still running. A missing last entry counts as due."""
    try:
        if int(open_n) >= int(max_open):
            return False
    except (TypeError, ValueError):
        return False
    if last_entry is None:
        return True
    return (now - last_entry) >= ENTRY_EVERY_S / max(1, int(f))


def _check():
    base = {"cooldown_s": 15, "bank_window_min": 10, "reach_atr": 14.0, "bar": 1.0, "max_open": 5}
    assert scaled_profile(base, 1, 45) is base
    fast = scaled_profile(base, 5, 45)
    assert fast["cooldown_s"] == 3 and fast["bank_window_min"] == 2.0 and fast["reach_atr"] == 2.8
    assert fast["bar"] == 1.0 and fast["max_open"] == 5          # money and book untouched
    assert base["cooldown_s"] == 15 and base["reach_atr"] == 14.0  # input not mutated
    std = scaled_profile({"bank_window_min": 10}, 5, 45)           # standard tier: no cooldown/reach keys
    assert std["cooldown_s"] == 9 and "reach_atr" not in std
    assert scaled_profile({"reach_atr": 2.0}, 5, 45)["reach_atr"] == 1.0   # floor
    assert sleep_s(4, 1) == 4.0 and abs(sleep_s(4, 5) - 0.8) < 1e-9 and sleep_s(1, 5) == 0.2
    assert not idle_due(None, 100.0, 1)
    assert not idle_due(0.0, 29.0, 1) and idle_due(0.0, 30.0, 1)
    assert not idle_due(0.0, 5.0, 5) and idle_due(0.0, 6.0, 5)
    assert entry_due(None, 0.0, 1, 0, 5) and not entry_due(None, 0.0, 1, 5, 5)
    assert not entry_due(0.0, 119.0, 1, 2, 5) and entry_due(0.0, 120.0, 1, 2, 5)
    assert not entry_due(0.0, 23.0, 5, 1, 5) and entry_due(0.0, 24.0, 5, 1, 5)
    assert not entry_due(0.0, 999.0, 1, 5, 5)   # full book: never forced
    print("PACE_OK")


if __name__ == "__main__":
    _check()
