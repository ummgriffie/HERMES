"""Who gets sent. Places no orders.

A flat book waits for a full basket of highly favorable setups.
An open book can take individual highly favorable setups until the cap.
Buy and sell are not treated differently here. The caller marks favorable
with the same bar for both sides.
"""
import batch_edge


def choose(open_count, open_symbols, pending, basket_size, max_open, same_side_cap=12):
    """Return (to_send, why). to_send is empty when nothing should go out."""
    try:
        room = int(max_open) - int(open_count)
        basket = int(basket_size)
    except (TypeError, ValueError):
        return [], "book size unreadable"
    if room <= 0:
        return [], f"book full at {max_open}. A new setup waits. A runner is not closed to free a seat."
    open_symbols = set(open_symbols or [])
    fav = [
        c for c in (pending or [])
        if c.get("favorable") and c.get("symbol") not in open_symbols
    ]
    if not fav:
        return [], "no highly favorable setup. A weak setup is not sent on either side."
    if int(open_count or 0) <= 0 and basket > 1:
        chosen = batch_edge.pick(fav, basket, cap=same_side_cap)
        if len(chosen) < basket:
            return [], (
                f"flat book waits: {len(chosen)} of {basket} highly favorable. "
                "One setup is not a basket."
            )
        return chosen, f"fresh basket of {len(chosen)}"
    chosen = batch_edge.pick(fav, room, cap=same_side_cap)
    if not chosen:
        return [], "favorable setups repeat a symbol or a currency side already used"
    return chosen, f"individual setup alongside the book, {len(chosen)} of {room} free seats"


def _row(symbol, side, score, favorable=True):
    return {"symbol": symbol, "signal": side, "edge_score": score, "favorable": favorable}


def _check():
    # Flat book: 2 favorable is not a basket of 3.
    sent, why = choose(0, [], [_row("EURUSD#", "BUY", 9), _row("GBPUSD#", "SELL", 8)], 3, 5)
    assert sent == [] and "waits" in why, (sent, why)

    # Flat book: 3 favorable, both directions, sends the set.
    book = [
        _row("EURUSD#", "BUY", 9),
        _row("GBPUSD#", "SELL", 8),
        _row("USDJPY#", "BUY", 7),
        _row("AUDUSD#", "SELL", 1, favorable=False),
    ]
    sent, why = choose(0, [], book, 3, 5)
    assert [c["symbol"] for c in sent] == ["EURUSD#", "GBPUSD#", "USDJPY#"], sent
    assert "fresh basket" in why

    # A weak setup never fills the basket by itself.
    sent, why = choose(0, [], [_row("EURUSD#", "BUY", 9, favorable=False)], 3, 5)
    assert sent == [] and "no highly favorable" in why, why

    # Open book: one highly favorable individual joins. The weak one does not.
    sent, why = choose(
        2, {"EURUSD#", "GBPUSD#"},
        [_row("USDJPY#", "SELL", 6), _row("AUDUSD#", "BUY", 4, favorable=False)],
        3, 5,
    )
    assert [c["symbol"] for c in sent] == ["USDJPY#"], (sent, why)
    assert "individual" in why

    # Cap is 5. A full book sends nothing.
    sent, why = choose(5, {"A", "B", "C", "D", "E"}, [_row("USDJPY#", "BUY", 9)], 3, 5)
    assert sent == [] and "full" in why, why

    # Room for one, two favorable: only one goes, and it is the higher score.
    sent, why = choose(
        4, {"A", "B", "C", "D"},
        [_row("USDJPY#", "BUY", 3), _row("EURJPY#", "SELL", 9)],
        3, 5,
    )
    assert [c["symbol"] for c in sent] == ["EURJPY#"], sent

    # A symbol already open is not sent again.
    sent, why = choose(1, {"EURUSD#"}, [_row("EURUSD#", "BUY", 9)], 3, 5)
    assert sent == [] and "no highly favorable" in why, why

    print("BOOK_PLAN_OK")


if __name__ == "__main__":
    _check()
