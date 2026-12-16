"""Connection watchdog and manual-trade drawdown alerts for HERMES.

Display only. Nothing here closes a trade or opens one. A losing trade is never
closed by this module (the standing rule is to close in profit only).

assess() turns three facts into one level the dashboard and phone can show:
  ok      everything is fresh
  warn    ticks or the strength meter are slowing down
  red     MT5 is down, or the meter is older than the entry gate allows
  closed  the forex week is closed, so quiet ticks are normal

drawdown_alert() flags a manual trade the bot is only babysitting.
heal() re-selects the symbols the meter needs so a dropped Market Watch
entry does not leave the meter blind.
"""
from datetime import datetime, timezone

WARN_S = 45            # a tick this old is slowing down
RED_S = 120            # same limit as currency_strength.STALE_S: entries are refused past it
DD_WARN = -3.0         # manual trade down this much (account currency)
DD_RED = -6.0
METER_SYMBOLS = ("EURUSD", "XAUUSD")


def market_closed(now=None):
    """True during the forex weekend (Fri 22:00 UTC to Sun 22:00 UTC)."""
    now = now or datetime.now(timezone.utc)
    wd, hr = now.weekday(), now.hour      # Mon=0 .. Sun=6
    if wd == 5:
        return True
    if wd == 4 and hr >= 22:
        return True
    if wd == 6 and hr < 22:
        return True
    return False


def assess(connected, trade_allowed, tick_age_s, meter_ok, now=None):
    """One honest status. tick_age_s is the older of the EURUSD/XAUUSD ticks, or None."""
    reasons = []
    level = "ok"

    def bump(to, why):
        nonlocal level
        order = {"ok": 0, "warn": 1, "red": 2}
        if order[to] > order[level]:
            level = to
        reasons.append(why)

    if not connected:
        bump("red", "MT5 is not connected")
    else:
        if trade_allowed is False:
            bump("red", "MT5 Algo Trading is off")
        if tick_age_s is None:
            bump("red", "no price ticks from MT5")
        elif tick_age_s > RED_S:
            bump("red", f"prices are {tick_age_s:.0f}s old")
        elif tick_age_s > WARN_S:
            bump("warn", f"prices are {tick_age_s:.0f}s old")
        if meter_ok is False:
            bump("red", "strength meter has no reading, entries are paused")
    closed = market_closed(now)
    if closed and connected and trade_allowed is not False:
        # Quiet ticks on a closed market are normal. A dead connection still shows red.
        return {"level": "closed", "text": "Market closed. Quiet prices are normal.",
                "reasons": [], "market_closed": True}
    text = "All links fresh." if level == "ok" else "; ".join(reasons).capitalize() + "."
    return {"level": level, "text": text, "reasons": reasons, "market_closed": closed}


def drawdown_alert(profit):
    """None, or a warn/red alert for a losing trade. Alert only; never closes."""
    if profit is None:
        return None
    if profit <= DD_RED:
        return {"level": "red", "text": f"Down ${abs(profit):.2f}. Past the ${abs(DD_RED):.0f} line."}
    if profit <= DD_WARN:
        return {"level": "warn", "text": f"Down ${abs(profit):.2f}. Past the ${abs(DD_WARN):.0f} line."}
    return None


def heal(mt5, sym_name):
    """Re-select the symbols the meter reads. Returns the names it touched."""
    done = []
    for base in METER_SYMBOLS:
        try:
            name = sym_name(base)
            if name:
                mt5.symbol_select(name, True)
                done.append(name)
        except Exception:
            pass
    return done


def _check():
    from datetime import datetime as D, timezone as Z
    tue = D(2026, 12, 1, 12, 0, tzinfo=Z.utc)
    sat = D(2026, 12, 5, 12, 0, tzinfo=Z.utc)
    assert not market_closed(tue) and market_closed(sat)
    assert market_closed(D(2026, 12, 4, 23, 0, tzinfo=Z.utc))      # Fri 23:00
    assert not market_closed(D(2026, 12, 6, 23, 0, tzinfo=Z.utc))  # Sun 23:00
    a = assess(True, True, 5, True, tue)
    assert a["level"] == "ok", a
    assert assess(True, True, 60, True, tue)["level"] == "warn"
    r = assess(True, True, 200, True, tue)
    assert r["level"] == "red" and "200s" in r["text"], r
    assert assess(False, None, None, False, tue)["level"] == "red"
    assert assess(True, False, 5, True, tue)["level"] == "red"
    assert assess(True, True, 5, False, tue)["level"] == "red"
    assert assess(True, True, None, True, tue)["level"] == "red"
    # weekend with a healthy connection is closed, not red
    assert assess(True, True, 9000, True, sat)["level"] == "closed"
    # weekend with a dead connection is still red
    assert assess(False, None, None, False, sat)["level"] == "red"
    assert drawdown_alert(-2.99) is None and drawdown_alert(5) is None and drawdown_alert(None) is None
    assert drawdown_alert(-3.0)["level"] == "warn"
    assert drawdown_alert(-5.99)["level"] == "warn"
    assert drawdown_alert(-6.0)["level"] == "red"

    class M:
        def __init__(self):
            self.sel = []

        def symbol_select(self, n, on):
            self.sel.append(n)
    m = M()
    assert heal(m, lambda b: b + "#") == ["EURUSD#", "XAUUSD#"] and m.sel == ["EURUSD#", "XAUUSD#"]
    assert heal(m, lambda b: 1 / 0) == []     # never raises
    print("LINK_WATCH_OK")


if __name__ == "__main__":
    _check()
