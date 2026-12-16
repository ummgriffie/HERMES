"""Sunday reopen window for the CADCHF and USDCHF lower-band buy.

The Friday entry and the 64-hour hold gave the return back. The window that
kept it, on the same clock the study used, is the first hour after the
Sunday 17:00 reopen, closed by 4 hours, and only while the close is in profit.

Other symbols are not this rule. A red close is refused.
"""

from datetime import datetime

FAST_ROOTS = ("CADCHF", "USDCHF")
GAP_SECONDS = 2 * 3600
ENTRY_SECONDS = 60 * 60
HOLD_SECONDS = 4 * 3600
REOPEN_HOUR = 17
REOPEN_WEEKDAYS = (6, 0)  # Sunday, or Monday if the broker stamp lands there


def root(symbol):
    return (symbol or "").upper().replace("#", "").strip()


def is_fast_symbol(symbol):
    return root(symbol) in FAST_ROOTS


def _ints(times):
    out = []
    for item in times or []:
        try:
            out.append(int(item))
        except (TypeError, ValueError):
            continue
    return out


def latest_reopen(times):
    """Unix stamp of the newest bar that followed a gap longer than 2 hours."""
    stamps = _ints(times)
    reopen = None
    for i in range(1, len(stamps)):
        if stamps[i] - stamps[i - 1] > GAP_SECONDS:
            reopen = stamps[i]
    return reopen


def entry_allowed(symbol, signal, entry_type, times):
    """Return (allowed, reason).

    Fast symbols may take only a lower-band buy in the first hour after the
    Sunday 17:00 reopen. Every other entry on those symbols is refused.
    Every other symbol is left to the existing rules.
    """
    if not is_fast_symbol(symbol):
        return True, "not_fast_symbol"
    if signal != "BUY" or "keltner_lower_buy" not in (entry_type or ""):
        return False, "fast_window_buy_only"
    reopen = latest_reopen(times)
    if reopen is None:
        return False, "no_reopen_gap"
    stamps = _ints(times)
    if not stamps:
        return False, "no_bars"
    now = stamps[-1]
    if now < reopen or now - reopen > ENTRY_SECONDS:
        return False, "outside_first_hour"
    opened = datetime.fromtimestamp(reopen)
    if opened.weekday() not in REOPEN_WEEKDAYS:
        return False, "not_weekend_reopen"
    if opened.hour != REOPEN_HOUR:
        return False, "not_17_reopen"
    return True, "sunday_reopen_hour"


def exit_due(symbol, age_s, profit, min_profit):
    """Close a fast-symbol leg at 4 hours only when it clears the profit floor.

    A red or scratch close is refused. Other symbols are not this rule.
    """
    if not is_fast_symbol(symbol):
        return False, "not_fast_symbol"
    try:
        age_s = float(age_s)
        profit = float(profit)
        min_profit = float(min_profit)
    except (TypeError, ValueError):
        return False, "no_age"
    if age_s < HOLD_SECONDS:
        return False, "inside_4h"
    if profit <= min_profit:
        return False, "not_in_profit"
    return True, "fast_window_4h"


def _check():
    friday = int(datetime(2026, 11, 27, 16, 45).timestamp())
    sunday = int(datetime(2026, 11, 29, 17, 0).timestamp())
    inside = int(datetime(2026, 11, 29, 17, 30).timestamp())
    late = int(datetime(2026, 11, 29, 18, 5).timestamp())
    wrong_hour = int(datetime(2026, 11, 29, 16, 0).timestamp())
    window = [friday, sunday, inside]
    assert datetime.fromtimestamp(sunday).weekday() == 6
    assert datetime.fromtimestamp(sunday).hour == 17

    assert is_fast_symbol("CADCHF#") and is_fast_symbol("USDCHF")
    assert not is_fast_symbol("EURUSD#")
    assert entry_allowed("EURUSD#", "SELL", "keltner_upper_sell", window) == (
        True, "not_fast_symbol",
    )
    assert entry_allowed("CADCHF#", "BUY", "keltner_lower_buy", [friday, sunday, inside]) == (
        True, "sunday_reopen_hour",
    )
    assert entry_allowed("USDCHF#", "BUY", "keltner_lower_buy", [friday, sunday, late])[0] is False
    assert entry_allowed("CADCHF#", "BUY", "keltner_lower_buy", [friday, wrong_hour, wrong_hour + 60])[1] == (
        "not_17_reopen"
    )
    assert entry_allowed("CADCHF#", "SELL", "keltner_upper_sell", window)[1] == "fast_window_buy_only"
    assert entry_allowed("CADCHF#", "BUY", "pullback_buy", window)[1] == "fast_window_buy_only"
    assert entry_allowed("CADCHF#", "BUY", "keltner_lower_buy", [friday, friday + 60])[1] == "no_reopen_gap"

    assert exit_due("EURUSD#", HOLD_SECONDS, 10, 0.95) == (False, "not_fast_symbol")
    assert exit_due("CADCHF#", HOLD_SECONDS - 1, 10, 0.95) == (False, "inside_4h")
    assert exit_due("USDCHF#", HOLD_SECONDS, 0.95, 0.95) == (False, "not_in_profit")
    assert exit_due("USDCHF#", HOLD_SECONDS, -2.0, 0.95) == (False, "not_in_profit")
    assert exit_due("CADCHF#", HOLD_SECONDS, 2.24, 0.95) == (True, "fast_window_4h")
    assert exit_due("CADCHF#", None, 2.24, 0.95) == (False, "no_age")
    print("FAST_WINDOW_OK")


if __name__ == "__main__":
    _check()
