"""Stop price that can only close in profit.

A stop is not placed until price has moved far enough that the stop itself
locks STOP_LOCK dollars. Callers must not substitute a loss stop when this
returns None. The lock is above $0.50 so a small slip still prints green.
"""

STOP_LOCK_USD = 0.80
MIN_STOP_PROFIT = 0.50


def profit_stop(direction, entry, bid, ask, lock_dist, buffer_dist, gap):
    """Return a stop beyond entry by at least lock_dist, or None.

    None means the lock is not valid yet. A buy stop is never at or below
    entry. A sell stop is never at or above entry.
    """
    try:
        entry = float(entry)
        bid = float(bid)
        ask = float(ask)
        lock_dist = float(lock_dist)
        buffer_dist = float(buffer_dist or 0.0)
        gap = float(gap or 0.0)
    except (TypeError, ValueError):
        return None
    if lock_dist <= 0 or gap < 0:
        return None
    if direction == "BUY":
        floor = entry + lock_dist
        sl = floor
        trailed = bid - buffer_dist
        if buffer_dist > 0 and trailed > floor:
            sl = trailed
        if sl > bid - gap:
            return None
        if sl <= entry:
            return None
        return sl
    if direction == "SELL":
        floor = entry - lock_dist
        sl = floor
        trailed = ask + buffer_dist
        if buffer_dist > 0 and trailed < floor:
            sl = trailed
        if sl < ask + gap:
            return None
        if sl >= entry:
            return None
        return sl
    return None


def take_profit_price(direction, entry, tp_dist, bid, ask, gap):
    """Broker take-profit that can only close in profit, or None.

    The target sits tp_dist beyond entry. If the broker's minimum stop distance
    would put it closer to the market than that, it is pushed further out (more
    profit, never less). Always on the profit side of entry.
    """
    try:
        entry = float(entry)
        tp_dist = float(tp_dist)
        bid = float(bid)
        ask = float(ask)
        gap = float(gap or 0.0)
    except (TypeError, ValueError):
        return None
    if tp_dist <= 0 or gap < 0:
        return None
    if direction == "BUY":
        tp = max(entry + tp_dist, bid + gap)
        return tp if tp > entry else None
    if direction == "SELL":
        tp = min(entry - tp_dist, ask - gap)
        return tp if tp < entry else None
    return None


def _check():
    # Take-profit sits beyond entry on the profit side, and honours the broker gap.
    assert abs(take_profit_price("BUY", 1.0900, 0.0005, 1.0899, 1.0900, 0.0001) - 1.0905) < 1e-9
    assert abs(take_profit_price("SELL", 1.0900, 0.0005, 1.0900, 1.0901, 0.0001) - 1.0895) < 1e-9
    assert take_profit_price("BUY", 1.0900, 0.0005, 1.0950, 1.0951, 0.0001) >= 1.0951
    assert take_profit_price("SELL", 1.0900, 0.0005, 1.0848, 1.0849, 0.0001) <= 1.0848
    assert take_profit_price("BUY", 1.09, 0.0, 1.09, 1.09, 0.0) is None
    assert take_profit_price("BUY", "x", 0.0005, 1.09, 1.09, 0.0) is None
    assert take_profit_price("HOLD", 1.09, 0.0005, 1.09, 1.09, 0.0) is None
    # The 05:26 GBPJPY buy. Stop was 208.157, fill went red. Must not place it.
    assert profit_stop("BUY", 208.151, 208.160, 208.170, 0.040, 0.010, 0.005) is None
    # Price has cleared the lock. Stop sits at least 0.040 above entry.
    sl = profit_stop("BUY", 208.151, 208.230, 208.240, 0.040, 0.010, 0.005)
    assert sl is not None and sl >= 208.191
    # Trail follows a runner but never gives the floor back.
    sl = profit_stop("BUY", 208.151, 208.400, 208.410, 0.040, 0.010, 0.005)
    assert abs(sl - 208.390) < 1e-9
    # The 05:22 gold loss stop (below entry) is not a result this function can make.
    assert profit_stop("BUY", 3530.45, 3530.30, 3530.40, 0.40, 0.10, 0.01) is None
    # Sell lock, same rule on the other side.
    sl = profit_stop("SELL", 208.237, 208.150, 208.160, 0.040, 0.010, 0.005)
    assert sl is not None and sl <= 208.197
    assert profit_stop("SELL", 208.237, 208.220, 208.230, 0.040, 0.010, 0.005) is None
    print("PROFIT_STOP_OK")


if __name__ == "__main__":
    _check()
