"""Margin-level gate for HERMES entries, and a warning for oversized MANUAL trades.

Why: the 2026-11-25 19:32 stop-out (-$46.99) came from two 0.20-lot manual EURAUD
buys stacked on a ~$69 account, with the bot's EURUSD buy and a SPEED buy added on
top. No entry signal caused it. The margin was simply too thin.

Gate: an entry is refused unless the account margin level stays at or above
MIN_LEVEL_AFTER_PCT after the new trade's margin is added. account.margin covers
EVERY open position, manual ones included, so a big manual trade also holds the
bot back. It only refuses; it never creates an entry. Unknown margin fails closed.

Warning: a MANUAL position is flagged when its own margin is over
MANUAL_SHARE_WARN of the balance, or the whole account margin level is under
LOW_LEVEL_WARN_PCT. It reports only. It never closes or blocks anything.

SPEED keeps its own stricter 500% check in speed_mode.margin_ok.
"""

MARGIN_GATE_ENABLED = True
MIN_LEVEL_AFTER_PCT = 400.0
# Gold at its 0.01 minimum needs ~$18 margin, which is ~147% on a ~$27 account.
# Loosened for gold only (2026-11-30). A mixed set uses the strictest floor.
MIN_LEVEL_BY_SYMBOL = {"XAUUSD#": 120.0}
MANUAL_SHARE_WARN = 0.30
LOW_LEVEL_WARN_PCT = 300.0


def _num(obj, name):
    try:
        v = getattr(obj, name)
        return None if v is None else float(v)
    except (AttributeError, TypeError, ValueError):
        return None


def level_after(account, need):
    """Margin level % after adding `need`, or None when it cannot be computed."""
    equity = _num(account, "equity")
    used = _num(account, "margin")
    if equity is None or used is None or need is None:
        return None
    total = used + float(need)
    if total <= 0:
        return None
    return equity / total * 100.0


def floor_for(symbols=None):
    """Margin-level floor for these symbols: the strictest one wins, default 400."""
    if isinstance(symbols, str):
        symbols = [symbols]
    if not symbols:
        return MIN_LEVEL_AFTER_PCT
    return max(MIN_LEVEL_BY_SYMBOL.get(s, MIN_LEVEL_AFTER_PCT) for s in symbols)


def entry_verdict(account, need, symbols=None):
    """(allowed, reason) for a new entry that will use `need` margin."""
    if not MARGIN_GATE_ENABLED:
        return True, "gate_off"
    if account is None or need is None:
        return False, "margin_unknown"
    floor = floor_for(symbols)
    lvl = level_after(account, need)
    if lvl is None:
        return (True, "no_margin_used") if _num(account, "equity") is not None and (_num(account, "margin") or 0.0) + float(need) <= 0 else (False, "margin_unknown")
    if lvl < floor:
        return False, f"margin_level_{lvl:.0f}pct_under_{floor:.0f}"
    return True, "margin_ok"


def manual_margin_warning(pos_margin, balance, equity, used_margin):
    """Warning dict for one MANUAL position. Never blocks."""
    share = None
    if pos_margin is not None and balance and float(balance) > 0:
        share = float(pos_margin) / float(balance)
    level = None
    if used_margin and float(used_margin) > 0 and equity is not None:
        level = float(equity) / float(used_margin) * 100.0
    reasons = []
    if share is not None and share > MANUAL_SHARE_WARN:
        reasons.append(f"uses {share * 100:.0f}% of balance as margin")
    if level is not None and level < LOW_LEVEL_WARN_PCT:
        reasons.append(f"account margin level {level:.0f}%")
    out = {"share": None if share is None else round(share, 3),
           "level": None if level is None else round(level, 1)}
    if reasons:
        out.update(warn=True, text="OVERSIZED: " + "; ".join(reasons))
    else:
        bits = []
        if share is not None:
            bits.append(f"{share * 100:.0f}% of balance")
        if level is not None:
            bits.append(f"level {level:.0f}%")
        out.update(warn=False, text="margin " + (", ".join(bits) if bits else "unknown"))
    return out


def position_margin(mt5, p):
    """Margin one open position holds, from the broker's own calculator. None if unknown."""
    try:
        typ = mt5.ORDER_TYPE_BUY if p["side"] == "BUY" else mt5.ORDER_TYPE_SELL
        return mt5.order_calc_margin(typ, p["symbol"], p["volume"], p["open_price"])
    except Exception:
        return None
