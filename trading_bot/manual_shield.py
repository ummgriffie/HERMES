"""MANUAL SHIELD (2026-12-10): stop the Commander's hand-placed losers before the broker does.

Why: on 2026-12-10 stacked manual gold buys (no stop) rode a falling market. Three closes
by hand took -$150, then the broker's margin stop-out closed the last buy for -$50 at a
49.7% margin level, leaving a $18.80 account. HERMES saw all of it and did nothing,
because manual trades are hands-off by design.

Rule: hands-off stays for winners and for normal drawdown. The shield only wakes when a
manual position is losing AND the account is close to a stop-out:
  1. margin level under LEVEL_TRIGGER_PCT, or
  2. all manual floating losses together at or past LOSS_TRIGGER_PCT of the balance.
It then picks the WORST losing manual position (never a winner, never a HERMES trade) and
closes it, one per cycle, so the loss is capped before the broker takes a bigger one.
Pure decision logic, no MT5 import, so it can be tested alone.
"""

ENABLED = True
# 2026-12-11: at 150% / 25% the shield closed a brand-new manual gold trade at -$1.16, because a
# small account sits near 141% margin level the moment a trade opens. It is now a last resort only,
# just above the broker's own stop-out (hit at 49.7%), so a normal drawdown is never cut.
LEVEL_TRIGGER_PCT = 65.0
LOSS_TRIGGER_PCT = 0.60     # manual floating loss as a share of balance
COOLDOWN_SEC = 20.0         # let the account refresh between two cuts


def margin_level(equity, used_margin):
    """Margin level in percent, or None when nothing is open or inputs are unknown."""
    try:
        if equity is None or used_margin is None or float(used_margin) <= 0:
            return None
        return float(equity) / float(used_margin) * 100.0
    except (TypeError, ValueError):
        return None


def pick(equity, used_margin, balance, manual):
    """Decide whether to cut a manual loser.

    manual: list of (ticket, symbol, profit) for the Commander's open positions.
    Returns None, or (ticket, symbol, profit, reason). Only a losing position is ever returned.
    """
    if not ENABLED or not manual:
        return None
    losers = [m for m in manual if float(m[2]) < 0]
    if not losers:
        return None
    worst = min(losers, key=lambda m: float(m[2]))
    level = margin_level(equity, used_margin)
    if level is not None and level < LEVEL_TRIGGER_PCT:
        return (worst[0], worst[1], float(worst[2]), f"margin_level_{level:.0f}pct_under_{LEVEL_TRIGGER_PCT:.0f}")
    try:
        bal = float(balance)
    except (TypeError, ValueError):
        bal = 0.0
    total = sum(float(m[2]) for m in losers)
    if bal > 0 and -total >= LOSS_TRIGGER_PCT * bal:
        return (worst[0], worst[1], float(worst[2]), f"manual_loss_{-total:.2f}_over_{LOSS_TRIGGER_PCT * 100:.0f}pct_of_balance")
    return None
