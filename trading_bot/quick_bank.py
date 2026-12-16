"""Quick bank: book a fast winner before a spike reverses.

Why this exists (journal + M1 replay, 173 closed trades, 2026-11-06..25):
gold touches +$5 inside two minutes and then often gives it back. Bot gold
trades that touched +$5 inside 10 minutes ended at about +$11 net; banking
them at +$5 would have been about +$26 (7 of 25 trades). Manual gold showed the
same shape. Index and yen runners went the other way (one SPX trade peaked at
+$5.80 and finished +$29.10), so only symbols listed here are banked.

Rules, all profit-only:
  * symbol must be in QUICK_BANK_SYMBOLS
  * the position must be younger than the window
  * floating profit must clear the bar, and the bar is always above the
    minimum-winner floor, so a red or near-flat close can never come from here
Buys and sells are treated the same: profit is profit.
"""

QUICK_BANK_SYMBOLS = ("XAUUSD#",)


def should_bank(symbol, profit, age_s, usd, window_min, min_winner, any_symbol=False):
    """Return (bank_now, reason).

    any_symbol is set by small-account mode: every symbol may be banked, and the
    window is not enforced, because a profit at the bar is a profit at any age.
    """
    try:
        profit = float(profit)
        usd = float(usd)
        window_s = float(window_min) * 60.0
        floor = float(min_winner) + 0.05
    except (TypeError, ValueError):
        return False, "bad_input"
    if not any_symbol and symbol not in QUICK_BANK_SYMBOLS:
        return False, "symbol_not_listed"
    if age_s is None:
        return False, "age_unknown"
    try:
        age = float(age_s)
    except (TypeError, ValueError):
        return False, "age_unknown"
    if age < 0 or (age > window_s and not any_symbol):
        return False, "outside_window"
    bar = max(usd, floor)
    if profit < bar:
        return False, "below_bar"
    return True, f"+${profit:.2f} in {age:.0f}s (bar ${bar:.2f}, window {window_min}m)"


def _check():
    # The 18:15 gold buy: +$5.20 after 78 seconds. Banked at the default bar.
    ok, _ = should_bank("XAUUSD#", 5.20, 78, 5.10, 10, 5.0)
    assert ok
    # Slow drift past the window is left to the normal basket and trail.
    assert not should_bank("XAUUSD#", 6.0, 11 * 60, 5.10, 10, 5.0)[0]
    assert should_bank("XAUUSD#", 6.0, 10 * 60, 5.10, 10, 5.0)[0]
    # Not at the bar yet, and never red.
    assert not should_bank("XAUUSD#", 4.90, 30, 5.10, 10, 5.0)[0]
    assert not should_bank("XAUUSD#", -3.0, 30, 5.10, 10, 5.0)[0]
    # A low configured bar cannot go under the minimum-winner floor.
    assert not should_bank("XAUUSD#", 5.00, 30, 1.0, 10, 5.0)[0]
    assert should_bank("XAUUSD#", 5.06, 30, 1.0, 10, 5.0)[0]
    # Runners stay out: SPX, yen and forex are not listed.
    for sym in ("SPXUSD#", "GBPJPY#", "EURUSD#", "NDXUSD#"):
        assert should_bank(sym, 9.0, 30, 5.10, 10, 5.0) == (False, "symbol_not_listed")
    # Missing or junk age never banks.
    assert not should_bank("XAUUSD#", 9.0, None, 5.10, 10, 5.0)[0]
    assert not should_bank("XAUUSD#", 9.0, "x", 5.10, 10, 5.0)[0]
    assert not should_bank("XAUUSD#", 9.0, -5, 5.10, 10, 5.0)[0]
    assert not should_bank("XAUUSD#", "abc", 30, 5.10, 10, 5.0)[0]
    # Small-account mode: any symbol, any age, still never under the bar or the winner floor.
    assert should_bank("EURUSD#", 1.00, 30, 1.00, 3, 0.95, any_symbol=True)[0]
    assert should_bank("GBPJPY#", 1.00, 600, 1.00, 3, 0.95, any_symbol=True)[0]
    assert not should_bank("EURUSD#", 0.99, 30, 1.00, 3, 0.95, any_symbol=True)[0]
    assert not should_bank("EURUSD#", -1.0, 30, 1.00, 3, 0.95, any_symbol=True)[0]
    assert not should_bank("EURUSD#", 2.0, -1, 1.00, 3, 0.95, any_symbol=True)[0]
    assert not should_bank("EURUSD#", 2.0, None, 1.00, 3, 0.95, any_symbol=True)[0]
    # The default path is unchanged: other symbols stay out.
    assert should_bank("EURUSD#", 2.0, 30, 1.00, 3, 0.95) == (False, "symbol_not_listed")
    print("QUICK_BANK_OK")


if __name__ == "__main__":
    _check()
