"""Daily ceiling and compounding take-profit / basket.

The ceiling is $1100 booked from closed trades in a calendar day. New entries
stop once that is reached. Open winners are not flattened to print the number,
and a red close is still refused.

The basket is 25% of balance, never under $50 and never over $1100. Take-profit
is one third of that basket (three legs), never under $5. On a small balance
the floors hold. Demanding $1100 in one basket would sit until the winner gave
the profit back.

Both figures are whole dollars (2026-12-01). $16.67 was a tenth, and the
Commander asked to see positive whole numbers, not tenths of a profit.
"""

DAILY_CEILING_USD = 1100.0
TAKE_PROFIT_FLOOR_USD = 5.0
BASKET_FLOOR_USD = 50.0
COMPOUND_RATE = 0.25


def whole_profit(usd):
    """Positive whole dollars. A gain under $1 is not a profit yet. Never a tenth."""
    try:
        n = float(usd)
    except (TypeError, ValueError):
        return 0
    if n != n or n < 1.0:
        return 0
    return int(n)


def whole_loss(usd):
    """Whole dollars of a loss, as a positive number. Under $0.50 is not shown as $1."""
    try:
        n = float(usd)
    except (TypeError, ValueError):
        return 0
    if n != n or n >= 0:
        return 0
    return int(round(-n))


def compounding_targets(balance):
    bal = max(float(balance or 0.0), 0.0)
    basket = max(BASKET_FLOOR_USD, min(DAILY_CEILING_USD, bal * COMPOUND_RATE))
    basket = float(int(round(basket)))
    take = max(TAKE_PROFIT_FLOOR_USD, min(basket, basket / 3.0))
    take = float(int(round(take)))
    return {
        "daily_ceiling": DAILY_CEILING_USD,
        "take_profit": take,
        "basket": basket,
        "balance": round(bal, 2),
        "baskets_to_ceiling": int((DAILY_CEILING_USD + basket - 1e-9) // basket),
    }


def _deal_profit(deal):
    return (
        float(getattr(deal, "profit", 0) or 0)
        + float(getattr(deal, "commission", 0) or 0)
        + float(getattr(deal, "swap", 0) or 0)
        + float(getattr(deal, "fee", 0) or 0)
    )


def day_figures(deals, entry_out=1, entry_inout=2, entry_out_by=3):
    """Split closed deals into a true net and whole-dollar profit and loss.

    day_banked stays the real net, so the $1100 ceiling still counts losses.
    day_profit is the positive whole dollars won. A 74 cent close is 0, not a profit.
    day_loss is the whole dollars lost, as a positive number, and is not called profit.
    """
    closed_entries = {entry_out, entry_inout, entry_out_by}
    wins = 0.0
    losses = 0.0
    n = 0
    for deal in deals or []:
        if getattr(deal, "entry", None) not in closed_entries:
            continue
        if getattr(deal, "type", None) not in (0, 1):
            continue
        p = _deal_profit(deal)
        if p > 0:
            wins += p
        elif p < 0:
            losses += p
        n += 1
    return {
        "day_banked": round(wins + losses, 2),
        "day_closes": n,
        "day_profit": whole_profit(wins),
        "day_loss": whole_loss(losses),
        "day_won": round(wins, 2),      # real dollars and cents won today (dashboard)
        "day_lost": round(-losses, 2),  # real dollars and cents lost today, as a positive number
    }


def day_banked_from_deals(deals, entry_out=1, entry_inout=2, entry_out_by=3):
    """Closed buy/sell deals only. Deposits and credits are not day profit."""
    figs = day_figures(deals, entry_out, entry_inout, entry_out_by)
    return figs["day_banked"], figs["day_closes"]


def _check():
    small = compounding_targets(40)
    assert small["daily_ceiling"] == 1100.0
    assert small["basket"] == 50.0
    assert small["take_profit"] == 17.0, small
    assert small["baskets_to_ceiling"] == 22
    mid = compounding_targets(400)
    assert mid["basket"] == 100.0
    assert mid["take_profit"] == 33.0, mid
    full = compounding_targets(4400)
    assert full["basket"] == 1100.0
    assert full["take_profit"] == 367.0, full
    assert compounding_targets(10000)["basket"] == 1100.0
    assert compounding_targets(0)["take_profit"] >= TAKE_PROFIT_FLOOR_USD
    assert compounding_targets(0)["basket"] >= BASKET_FLOOR_USD
    assert whole_profit(0.74) == 0
    assert whole_profit(5.10) == 5
    assert whole_profit(150.09) == 150
    assert whole_profit(-3.70) == 0
    assert whole_loss(-3.70) == 4
    assert whole_loss(-28.37) == 28
    assert whole_loss(-0.40) == 0

    class Deal:
        def __init__(self, profit, entry=1, typ=0):
            self.profit = profit
            self.entry = entry
            self.type = typ
            self.commission = 0
            self.swap = 0
            self.fee = 0

    figs = day_figures([Deal(0.74), Deal(-3.70), Deal(-8.87), Deal(100)])
    assert figs["day_profit"] == 100, figs
    assert figs["day_loss"] == 13, figs
    assert figs["day_closes"] == 4
    assert figs["day_banked"] == round(0.74 - 3.70 - 8.87 + 100, 2)
    print("CEILING_OK")


if __name__ == "__main__":
    _check()
