"""Pullback lane: which entries skip the range gate and the H1+H4 structure check.

Basis (replay 2026-12-04, _replay_gap20_switchoff.py, 11 days, meter gap 20):
  * full chain: 1 trade in 11 days. Range gate and structure catch the same signals,
    so switching off one alone did almost nothing.
  * both off: 35 trades (about 3 a day), 77% hit target inside 1 hour, 94% inside 24 hours,
    against 65% / 91% for raw signals. 33 of the 35 were pullbacks.
  * the only 2 trades still red after 24 hours were XAUUSD, 28 to 61 ATR under water.

So pullbacks skip both gates, except gold USD. Band fades keep both gates.
The meter, Williams (band fades), the M15 trend veto, the fast setup check, the spread
edge and the close-only-in-profit rule are unchanged. Set ENABLED False to restore.
"""

ENABLED = True
EXCLUDE = {"XAUUSD#", "XAUUSD"}


def skips_gates(symbol, entry_type, speed_on=False):
    """True when this entry skips the range gate and the H1+H4 structure check."""
    if speed_on:
        return True  # SPEED button: both gates off for every entry, as before
    if not ENABLED:
        return False
    if str(symbol or "") in EXCLUDE:
        return False
    return str(entry_type or "").startswith("pullback")


def _check():
    assert skips_gates("EURUSD#", "pullback_buy")
    assert skips_gates("GBPJPY#", "pullback_sell")
    assert not skips_gates("EURUSD#", "keltner_lower_buy")      # band fades keep both gates
    assert not skips_gates("XAUUSD#", "pullback_buy")           # gold USD keeps both gates
    assert skips_gates("XAUUSD#", "keltner_upper_sell", speed_on=True)  # SPEED unchanged
    assert not skips_gates(None, None)
    print("PULLBACK_LANE_OK")


if __name__ == "__main__":
    _check()
