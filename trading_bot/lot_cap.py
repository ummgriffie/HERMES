"""Hard lot ceilings set by the Commander on 2026-12-07. Places no orders.

  forex    0.05 lot max (raised from 0.03 on 2026-12-11)
  indices  0.10 lot max
  gold     0.02 lot max (any XAU symbol)

Applied at the two places an order is sent (hermes.open_trade and
speed_mode._send), so every sizing path, leverage growth included, ends
under the ceiling. A lot is only ever lowered here, never raised. Crypto has
no ceiling from this module; its own crypto_mode.plan sizing still applies.
"""
import math

FOREX_MAX = 0.05        # Commander, 2026-12-11: forex lots are 0.05 (was 0.03)
INDEX_MAX = 0.10
GOLD_MAX = 0.02
OIL_MAX = 0.10          # broker minimum for Brent and WTI is 0.1 (2026-12-10 probe)

OIL_PREFIXES = ("BRN", "WTI", "XTI", "XBR", "UKOIL", "USOIL")
INDEX_PREFIXES = ("SPX", "NDX", "NAS", "US30", "US500", "US100", "USTEC", "DJ", "DAX", "DE40",
                  "GER", "UK100", "FTSE", "JP225", "NIKKEI", "HK50", "AUS200", "FRA40", "EU50", "VIX")


def _clean(symbol):
    return str(symbol or "").upper().replace("#", "").strip()


def _is_crypto(symbol):
    try:
        import crypto_mode
        return bool(crypto_mode.is_crypto(symbol))
    except Exception:
        return False


def kind(symbol):
    s = _clean(symbol)
    if s.startswith("XAU"):
        return "gold"
    if s.startswith(INDEX_PREFIXES):
        return "index"
    if s.startswith(OIL_PREFIXES):
        return "oil"
    if _is_crypto(symbol):
        return "crypto"
    return "forex"


def ceiling(symbol):
    """Largest lot allowed for this symbol, or None when this module sets no ceiling."""
    return {"gold": GOLD_MAX, "index": INDEX_MAX, "oil": OIL_MAX, "forex": FOREX_MAX}.get(kind(symbol))


def cap(symbol, lot, step=0.01, vol_min=0.01):
    """Lot lowered to the ceiling (rounded down to the volume step). Never raised.

    Returns None when the broker minimum is already above the ceiling, so no order goes out.
    """
    try:
        lot = float(lot)
    except (TypeError, ValueError):
        return None
    top = ceiling(symbol)
    if top is None or lot <= top + 1e-9:
        return lot
    step = float(step or 0.01)
    vol_min = float(vol_min or step)
    capped = math.floor(top / step + 1e-9) * step
    if capped + 1e-9 < vol_min:
        return None
    digits = max(0, len(("%.8f" % step).rstrip("0").split(".")[1]))
    return round(capped, digits)


def _check():
    assert kind("EURUSD#") == "forex" and kind("USDJPY") == "forex"
    assert kind("XAUUSD#") == "gold" and kind("XAUCHF") == "gold"
    assert kind("NDXUSD") == "index" and kind("SPXUSD#") == "index" and kind("DJIUSD") == "index"
    assert cap("EURUSD#", 0.05) == 0.05 and cap("EURUSD#", 0.08) == 0.05 and cap("EURUSD#", 0.02) == 0.02
    assert cap("XAUUSD#", 0.05) == 0.02 and cap("XAUUSD#", 0.01) == 0.01
    assert cap("NDXUSD", 0.5, step=0.1, vol_min=0.1) == 0.1
    assert cap("NDXUSD", 0.1, step=0.1, vol_min=0.1) == 0.1
    assert cap("SPXUSD", 0.3, step=0.01, vol_min=0.01) == 0.1
    assert cap("XAUUSD#", 0.5, step=0.1, vol_min=0.1) is None   # minimum above the ceiling: no order
    assert kind("BRNUSD#") == "oil" and kind("WTIUSD#") == "oil"
    assert cap("BRNUSD#", 0.1, step=0.1, vol_min=0.1) == 0.1     # oil is not held to the forex 0.03
    assert cap("WTIUSD#", 0.5, step=0.1, vol_min=0.1) == 0.1
    assert cap("EURUSD#", "bad") is None
    print("LOT_CAP_OK")


if __name__ == "__main__":
    _check()
