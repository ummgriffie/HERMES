"""INDEX FIRST (Commander, 2026-12-09): while the index market is open, indices get the seat.

Forex is only sent on a scan where no sendable index setup exists. Gold and crypto are
not forex, so they are never held back here. Pure functions: places no orders.

A setup counts as a sendable index setup when:
  * the symbol is a stock index (small_account.INDEX_PREFIXES),
  * it is marked favorable (book_plan sends nothing else),
  * that index is not already open (book_plan skips an open symbol), and
  * its market is open: last tick under OPEN_MAX_AGE_S old by the broker clock.
Setups reach the pending list only after the margin and balance checks, so an index the
account cannot carry never holds forex back.
"""
from small_account import INDEX_PREFIXES

ENABLED = True
OPEN_MAX_AGE_S = 120
FOREX_EXCLUDE_PREFIXES = ("XAU", "XAG")  # metals are not forex


def is_index(symbol):
    name = str(symbol or "").upper().replace("#", "").strip()
    return bool(name) and name.startswith(INDEX_PREFIXES)


def is_forex(symbol, is_crypto=None):
    """True for a currency pair. Indices, metals and crypto are not forex."""
    name = str(symbol or "").upper().replace("#", "").strip()
    if not name or is_index(name) or name.startswith(FOREX_EXCLUDE_PREFIXES):
        return False
    if is_crypto is not None and is_crypto(symbol):
        return False
    return len(name) == 6 and name.isalpha()


def market_open(tick_time, broker_now, trade_allowed=True, max_age=None):
    """Index market is open when trading is allowed and the last tick is fresh."""
    if not trade_allowed:
        return False
    try:
        age = float(broker_now) - float(tick_time)
    except (TypeError, ValueError):
        return False
    limit = OPEN_MAX_AGE_S if max_age is None else max_age
    return 0 <= age <= limit or (age < 0 and age > -limit)


def choose(pending, open_symbols, open_indices, enabled=None, is_crypto=None):
    """Return (pending_to_offer, why).

    open_indices: index symbols whose market is open right now.
    When a sendable index setup exists, forex setups are dropped for this scan.
    Otherwise the list is returned unchanged.
    """
    rows = list(pending or [])
    on = ENABLED if enabled is None else enabled
    if not on:
        return rows, "index first off"
    held = set(open_symbols or [])
    live = set(open_indices or [])
    ready = [
        c for c in rows
        if is_index(c.get("symbol")) and c.get("favorable")
        and c.get("symbol") not in held and c.get("symbol") in live
    ]
    if not ready:
        return rows, "no index setup ready, forex available"
    kept = [c for c in rows if not is_forex(c.get("symbol"), is_crypto)]
    dropped = len(rows) - len(kept)
    names = ", ".join(sorted({c["symbol"] for c in ready}))
    return kept, f"index setup ready ({names}), {dropped} forex setup(s) held back"


def _row(symbol, fav=True):
    return {"symbol": symbol, "signal": "BUY", "favorable": fav, "edge_score": 1.0}


def _check():
    assert is_index("SPXUSD#") and is_index("NDXUSD#") and is_index("DJIUSD#")
    assert not is_index("EURUSD#") and not is_index("XAUUSD#") and not is_index(None)
    assert is_forex("EURUSD#") and is_forex("GBPJPY#") and is_forex("CADCHF#")
    for other in ("XAUUSD#", "SPXUSD#", "NDXUSD#", "", None):
        assert not is_forex(other), other
    crypto = lambda s: str(s).upper().startswith(("SOL", "BTC", "ETH"))
    assert not is_forex("SOLUSD", crypto) and not is_forex("BTCUSD", crypto)

    assert market_open(1000, 1060) and market_open(1000, 1120) and not market_open(1000, 1121)
    assert not market_open(1000, 1010, trade_allowed=False)
    assert not market_open(None, 1000) and not market_open("x", 1000)

    book = [_row("EURUSD#"), _row("SPXUSD#"), _row("XAUUSD#"), _row("GBPUSD#")]
    # Index open and favorable: forex is held back, gold stays.
    out, why = choose(book, set(), {"SPXUSD#"})
    assert [c["symbol"] for c in out] == ["SPXUSD#", "XAUUSD#"], out
    assert "2 forex" in why, why
    # Index market closed: forex is available.
    out, why = choose(book, set(), set())
    assert len(out) == 4 and "forex available" in why
    # Index setup not favorable: it would not be sent, so forex is not blocked.
    weak = [_row("EURUSD#"), _row("NDXUSD#", fav=False)]
    out, _ = choose(weak, set(), {"NDXUSD#"})
    assert len(out) == 2
    # Index already open: its setup cannot be sent, so forex is available.
    out, _ = choose(book, {"SPXUSD#"}, {"SPXUSD#"})
    assert len(out) == 4
    # Only forex setups: unchanged.
    fx = [_row("EURUSD#"), _row("USDJPY#")]
    assert choose(fx, set(), {"SPXUSD#"})[0] == fx
    # Switch off: unchanged.
    assert len(choose(book, set(), {"SPXUSD#"}, enabled=False)[0]) == 4
    # Crypto is never held back.
    mix = [_row("SOLUSD"), _row("NDXUSD#"), _row("USDCHF#")]
    out, _ = choose(mix, set(), {"NDXUSD#"}, is_crypto=crypto)
    assert [c["symbol"] for c in out] == ["SOLUSD", "NDXUSD#"], out
    assert choose([], set(), {"SPXUSD#"})[0] == []
    print("INDEX_FIRST_OK")


if __name__ == "__main__":
    _check()
