"""Every adjustable HERMES parameter, its bounds, and the saved values.

The dashboard settings page reads PARAMS to draw the form and writes
hermes_settings.json. hermes.py loads that file once at startup, so a saved
change takes effect when the bot restarts. A bad or missing value never
reaches the bot: load() falls back to the default for that key, and save()
refuses anything out of range without writing.
"""
import json
import os
import re
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
SETTINGS_FILE = os.path.join(HERE, "hermes_settings.json")


def _p(key, group, label, kind, default, lo=None, hi=None, step=None, help="", warn=""):
    return {
        "key": key, "group": group, "label": label, "kind": kind,
        "default": default, "min": lo, "max": hi, "step": step,
        "help": help, "warn": warn,
    }


PARAMS = [
    # --- Daily targets ---
    _p("daily_ceiling_usd", "Daily targets", "Daily profit ceiling ($)", "float", 1100.0, 10, 100000, 10,
       "New entries stop once this much is booked from closed trades since local midnight."),
    _p("compound_rate", "Daily targets", "Basket size, share of balance", "float", 0.25, 0.01, 1.0, 0.01,
       "The basket close target is balance x this rate, never under the basket floor or over the ceiling."),
    _p("basket_floor_usd", "Daily targets", "Basket target floor ($)", "float", 50.0, 5, 10000, 5,
       "Minimum combined profit before a full set closes together."),
    _p("take_profit_floor_usd", "Daily targets", "Per-leg take-profit floor ($)", "float", 5.0, 1, 1000, 0.5,
       "Saved floor only. The live broker target is 50 pips on every trade, not one third of the basket."),
    _p("min_winner_usd", "Daily targets", "Minimum winner ($)", "float", 5.0, 0.5, 500, 0.5,
       "A software close at or under this profit is refused, except the profit trail. That trail can bank a green trade under this bar when the take-profit was not hit and the trade has given back 1% of the balance from its peak. A red close is still refused."),
    # --- Entry safety ---
    _p("max_adverse_usd", "Entry safety", "Retest cost cap ($)", "float", 1.5, 0.1, 50, 0.1,
       "A new entry is refused when a retest of the rejected extreme, or one ATR, would cost more than this at the lot size. This is the drawdown cap."),
    _p("band_zone_pct", "Entry safety", "Band zone (share of channel)", "float", 0.20, 0.05, 0.5, 0.01,
       "How much of the Keltner channel counts as the upper or lower band."),
    _p("chase_touches", "Entry safety", "Lower-band chase limit (touches)", "int", 4, 1, 20, 1,
       "A buy under a lower band that was already tagged this many times in 30 bars is blocked."),
    _p("adverse_cap_closes", "Entry safety", "Cut a leg that breaks the cap", "bool", False, None, None, None,
       "When on, a leg down by the retest cap is closed at a loss.",
       "Closes red. This overrides the always-close-in-profit rule."),
    # --- Basket and positions ---
    _p("max_open_trades", "Basket & positions", "Max open trades", "int", 30, 1, 40, 1,
       "Safety ceiling. A new favorable setup opens while others are still open, as long as margin can hold the lot. 30 is the most open at once."),
    _p("basket_size", "Basket & positions", "Legs opened together", "int", 1, 1, 10, 1,
       "When the book is flat, this many different highly favorable symbols must be ready. Once the book is open, an individual highly favorable setup can join until the max. 1 opens each setup alone. Cannot exceed max open trades."),
    _p("index_margin_reserve_usd", "Basket & positions", "Index free-margin reserve ($)", "float", 8.0, 0, 1000, 1,
       "An index entry is skipped when it would leave less than this free."),
    _p("index_first_enabled", "Basket & positions", "Index first", "bool", True, None, None, None,
       "While the index market is open, a ready index setup is sent and forex waits that scan. Forex trades only when no index setup is ready. Gold and crypto are not held back."),
    # --- Pullback entries ---
    _p("pullback_enabled", "Pullback entries", "Trend pullback entries", "bool", True, None, None, None,
       "Enter a trend after a dip to the midline and a closed bar that turns back."),
    _p("pullback_slope_bars", "Pullback entries", "Trend slope window (bars)", "int", 10, 3, 30, 1,
       "Bars over which the midline slope is measured."),
    _p("pullback_lookback", "Pullback entries", "Run lookback (bars)", "int", 15, 5, 60, 1,
       "Bars searched for the run away from the midline."),
    _p("pullback_min_slope_atr", "Pullback entries", "Min midline slope (ATR)", "float", 0.25, 0.05, 2, 0.05,
       "Midline must move at least this many ATR over the slope window."),
    _p("pullback_extension_atr", "Pullback entries", "Required run (ATR)", "float", 1.0, 0.3, 4, 0.1,
       "Price must have closed this far from the midline before the dip."),
    _p("pullback_touch_atr", "Pullback entries", "Midline touch zone (ATR)", "float", 0.25, 0.05, 1, 0.05,
       "How near the midline the closed bar has to reach."),
    # --- Stops and trail ---
    _p("giveback_pct", "Stops & trail", "Profit giveback (share of balance)", "float", 0.01, 0.005, 0.05, 0.005,
       "If the take-profit has not been hit, a winner may give back this share of the account balance from its profit peak, but only after the trade is still $3 or more in profit. A smaller winner is left to mature. Then the trail locks the rest. 0.01 is 1%. Manual trades get the same trail. It never places a loss stop."),
    _p("stop_lock_usd", "Stops & trail", "Later profit-lock stop ($)", "float", 6.5, 0.5, 100, 0.5,
       "Saved later lock. The live reversal lock is the profit giveback above, not this dollar stage. Neither one is a loss stop."),
    _p("trail_buffer_usd", "Stops & trail", "Trail buffer ($)", "float", 0.2, 0, 20, 0.05,
       "Room kept behind price by the profit trail."),
    _p("safe_trail_atr_mult", "Stops & trail", "Safe trail (ATR multiple)", "float", 1.5, 0.3, 6, 0.1,
       "Distance of the ATR trail behind price once a trade is in profit."),
    # --- Quick bank ---
    _p("quick_bank_enabled", "Quick bank", "Bank fast winners", "bool", True, None, None, None,
       "Can bank a leg that has already reached 50 pips and cleared this bar inside the window. It never banks before 50 pips, and it never closes red."),
    _p("quick_bank_usd", "Quick bank", "Quick bank bar ($)", "float", 5.10, 1, 500, 0.1,
       "Dollar bar for the quick bank. It does not replace the 50 pip target, and it never acts at or under the minimum winner."),
    _p("quick_bank_window_min", "Quick bank", "Quick bank window (min)", "int", 10, 1, 60, 1,
       "Only legs younger than this can use the quick bank. Older legs stay on the 50 pip target."),
    # --- Small account ---
    _p("small_account_enabled", "Small account", "Small-account mode", "bool", True, None, None, None,
       "Under the graduation balance the lot sizer still measures a dollar bar, about $1 under $50, and can skip a setup whose dollar bar is far away. That filter does not change the 50 pip close. The open-trade cap stays the saved batch."),
    _p("graduate_balance_usd", "Small account", "Graduation balance ($)", "float", 75.0, 20, 100000, 5,
       "At or above this the saved winner bar, basket and leg settings rule again."),
    _p("small_reach_max_atr", "Small account", "Reach limit (M1 ATR)", "float", 1.0, 0.5, 20, 0.5,
       "A small-account entry is skipped when the winner bar is farther than this many M1 ATR from the fill. 1 means about a minute or two. Raising it lets slower symbols trade, but winners then take longer."),
    _p("micro_bar_usd", "Small account", "Micro winner bar ($)", "float", 0.40, 0, 5, 0.05,
       "Below the micro balance the winner bar is this small, so a forex major at 0.01 lot can reach it (about 4 pips at $0.40). 0 turns the micro bar off and the $1 floor returns."),
    _p("micro_below_usd", "Small account", "Micro bar below balance ($)", "float", 25.0, 5, 1000, 5,
       "The micro bar applies under this balance. From here the balance-scaled bar resumes."),
    _p("micro_reach_max_atr", "Small account", "Micro reach limit (M1 ATR)", "float", 3.0, 1, 20, 0.5,
       "While the micro bar is active an entry is skipped when the bar is farther than this many M1 ATR away. 3 means a few minutes, not one or two."),
    _p("gold_tp_reach_max_atr", "Small account", "Gold Snipe / Speed fast-target reach (M1 ATR)", "float", 2.5, 0, 20, 0.5,
       "Gold Snipe and Speed: while the GOLD SNIPE switch or the SPEED switch is ON, a gold entry is skipped when its take-profit is farther than this many M1 ATR from the fill, so gold trades only when it moves fast enough to pay in minutes. The 2-minute $4.62 win was 2.2 ATR away. With Gold Snipe OFF and Speed OFF this has no effect. 0 turns it off."),
    _p("ladder_usd_per_step", "Small account", "Lot ladder: $ per 0.01 lot", "float", 30.0, 5, 100000, 5,
       "Lot = 0.01 per this many dollars of balance. A lower number scales faster and risks more."),
    _p("ladder_max_lot", "Small account", "Lot ladder ceiling", "float", 0.5, 0.01, 5, 0.01,
       "No symbol is sized above this, whatever the balance."),
    # --- Regime ---
    _p("regime_forex_enabled", "Regime", "Forex strategy chooser", "bool", True, None, None, None,
       "When on, a confident reading picks the band fade or the pullback. A good or fast setup is not dropped so a different winner can take the slot. An unsure reading does not skip the setup that is already here."),
    _p("regime_crypto_enabled", "Regime", "Crypto regime chooser", "bool", True, None, None, None,
       "When on, a confident breakout uses the dip. Cells that lost after fees are not taken. A setup marked good or fast is not dropped to wait for a different tier."),
    _p("regime_min_conf", "Regime", "Regime confidence to switch", "float", 0.80, 0.50, 0.99, 0.01,
       "A reading at or above this can switch the strategy. Below it, forex keeps the setup that is here."),
    # --- Timing ---
    _p("entry_cooldown_s", "Timing", "Entry cooldown per symbol (s)", "int", 45, 5, 600, 5,
       "Minimum seconds between setups on one symbol."),
    _p("scan_interval_s", "Timing", "Scan interval (s)", "int", 4, 2, 60, 1,
       "Seconds between full scans."),
]

BY_KEY = {p["key"]: p for p in PARAMS}

# Mirrors SYMBOLS in hermes.py (lot, max_spread). Magic numbers stay in hermes.py.
DEFAULT_SYMBOLS = {
    "XAUUSD#": {"lot": 0.01, "max_spread": 400},
    "GBPJPY#": {"lot": 0.05, "max_spread": 40},
    "NDXUSD#": {"lot": 0.1, "max_spread": 350},
    "SPXUSD#": {"lot": 0.1, "max_spread": 300},
    "DJIUSD#": {"lot": 0.1, "max_spread": 400},
    "BRNUSD#": {"lot": 0.1, "max_spread": 80},
    "WTIUSD#": {"lot": 0.1, "max_spread": 80},
    "USDJPY#": {"lot": 0.05, "max_spread": 30},
    "EURUSD#": {"lot": 0.05, "max_spread": 30},
    "GBPUSD#": {"lot": 0.05, "max_spread": 30},
    "AUDUSD#": {"lot": 0.05, "max_spread": 30},
    "CADCHF#": {"lot": 0.05, "max_spread": 30},
    "EURCHF#": {"lot": 0.05, "max_spread": 30},
    "GBPCHF#": {"lot": 0.05, "max_spread": 30},
    "NZDCHF#": {"lot": 0.05, "max_spread": 30},
    "USDCHF#": {"lot": 0.05, "max_spread": 30},
    "SOLUSD": {"lot": 0.50, "max_spread": 50},
    # Points, from the 2026-11-27 broker read. Caps sit above a normal widen.
    "BTCUSD": {"lot": 0.50, "max_spread": 8000},
    "ETHUSD": {"lot": 0.50, "max_spread": 2000},
    "BNBUSD": {"lot": 0.50, "max_spread": 150},
    "BCHUSD": {"lot": 0.50, "max_spread": 2000},
}
LOT_RANGE = (0.01, 5.0)
SPREAD_RANGE = (1, 8000)  # BTCUSD's saved cap is 8000 points. The form has to accept it.


def defaults():
    values = {p["key"]: p["default"] for p in PARAMS}
    values["symbols"] = {
        name: {"enabled": True, "lot": d["lot"], "max_spread": d["max_spread"]}
        for name, d in DEFAULT_SYMBOLS.items()
    }
    return values


def _coerce(param, raw):
    """Return (value, error). bool is never accepted as a number."""
    kind = param["kind"]
    if kind == "bool":
        if isinstance(raw, bool):
            return raw, None
        return None, "must be true or false"
    if isinstance(raw, bool) or raw is None:
        return None, "must be a number"
    try:
        num = float(raw)
    except (TypeError, ValueError):
        return None, "must be a number"
    if num != num or num in (float("inf"), float("-inf")):
        return None, "must be a finite number"
    if kind == "int":
        if num != int(num):
            return None, "must be a whole number"
        num = int(num)
    if param["min"] is not None and num < param["min"]:
        return None, f"must be at least {param['min']}"
    if param["max"] is not None and num > param["max"]:
        return None, f"must be at most {param['max']}"
    return num, None


def validate(raw):
    """Check a full or partial settings dict. Returns (clean, errors).

    clean holds only the valid keys. errors is a list of "key: reason" text.
    """
    clean, errors = {}, []
    if not isinstance(raw, dict):
        return clean, ["settings must be an object"]
    for key, value in raw.items():
        if key == "symbols":
            continue
        param = BY_KEY.get(key)
        if param is None:
            errors.append(f"{key}: unknown setting")
            continue
        val, err = _coerce(param, value)
        if err:
            errors.append(f"{key}: {err}")
        else:
            clean[key] = val
    if "symbols" in raw:
        syms, serrs = _validate_symbols(raw["symbols"])
        errors.extend(serrs)
        if not serrs:
            clean["symbols"] = syms
    return clean, errors


def _validate_symbols(raw):
    out, errors = {}, []
    if not isinstance(raw, dict):
        return out, ["symbols: must be an object"]
    for name, item in raw.items():
        if name not in DEFAULT_SYMBOLS:
            errors.append(f"symbols.{name}: unknown symbol")
            continue
        if not isinstance(item, dict):
            errors.append(f"symbols.{name}: must be an object")
            continue
        enabled = item.get("enabled", True)
        if not isinstance(enabled, bool):
            errors.append(f"symbols.{name}.enabled: must be true or false")
            continue
        lot, spread = item.get("lot"), item.get("max_spread")
        if isinstance(lot, bool) or not isinstance(lot, (int, float)) or lot != lot \
                or not (LOT_RANGE[0] <= lot <= LOT_RANGE[1]):
            errors.append(f"symbols.{name}.lot: must be {LOT_RANGE[0]} to {LOT_RANGE[1]}")
            continue
        if isinstance(spread, bool) or not isinstance(spread, (int, float)) or spread != spread \
                or not (SPREAD_RANGE[0] <= spread <= SPREAD_RANGE[1]):
            errors.append(f"symbols.{name}.max_spread: must be {SPREAD_RANGE[0]} to {SPREAD_RANGE[1]}")
            continue
        out[name] = {"enabled": enabled, "lot": round(float(lot), 2), "max_spread": int(spread)}
    return out, errors


def _merge(base, clean):
    merged = dict(base)
    merged["symbols"] = {k: dict(v) for k, v in base["symbols"].items()}
    for key, value in clean.items():
        if key == "symbols":
            for name, item in value.items():
                merged["symbols"][name] = dict(item)
        else:
            merged[key] = value
    return merged


def cross_check(values):
    """Rules that span more than one setting. Returns a list of errors."""
    errors = []
    if values["basket_size"] > values["max_open_trades"]:
        errors.append("basket_size: cannot exceed max_open_trades")
    if values["take_profit_floor_usd"] > values["basket_floor_usd"]:
        errors.append("take_profit_floor_usd: cannot exceed basket_floor_usd")
    if values["basket_floor_usd"] > values["daily_ceiling_usd"]:
        errors.append("basket_floor_usd: cannot exceed daily_ceiling_usd")
    return errors


def load(path=None):
    """Saved values over defaults. Never raises; a bad key keeps its default."""
    path = path or SETTINGS_FILE
    values = defaults()
    try:
        with open(path, encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, ValueError):
        return values
    clean, _errors = validate(raw)
    merged = _merge(values, clean)
    if cross_check(merged):
        return values
    return merged


def save(raw, path=None):
    """Validate against the current values, then write atomically.

    Returns (ok, errors, values). Nothing is written unless everything is valid.
    """
    path = path or SETTINGS_FILE
    clean, errors = validate(raw)
    if errors:
        return False, errors, load(path)
    merged = _merge(load(path), clean)
    errors = cross_check(merged)
    if errors:
        return False, errors, load(path)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(merged, handle, indent=2, sort_keys=True)
        os.replace(tmp, path)
    except OSError as exc:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False, [f"could not write settings: {exc}"], load(path)
    return True, [], merged


def reset(path=None):
    path = path or SETTINGS_FILE
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError as exc:
        return False, [f"could not reset settings: {exc}"], load(path)
    return True, [], defaults()


def describe(path=None):
    """What the dashboard needs: form schema, saved values, defaults."""
    return {
        "params": PARAMS,
        "values": load(path),
        "defaults": defaults(),
        "symbols": DEFAULT_SYMBOLS,
        "lot_range": LOT_RANGE,
        "spread_range": SPREAD_RANGE,
    }


def _check():
    base = defaults()
    assert not cross_check(base)
    clean, errs = validate(base)
    assert not errs and len(clean) == len(PARAMS) + 1, errs

    # Out of range, wrong type and unknown keys are refused.
    for bad in ({"max_adverse_usd": 0}, {"max_open_trades": 2.5}, {"scan_interval_s": "fast"},
                {"pullback_enabled": 1}, {"nope": 1}, {"daily_ceiling_usd": True},
                {"daily_ceiling_usd": float("nan")}):
        assert validate(bad)[1], bad
    assert validate({"symbols": {"EURUSD#": {"enabled": True, "lot": 9, "max_spread": 30}}})[1]
    assert validate({"symbols": {"AUDCHF#": {"enabled": True, "lot": 0.05, "max_spread": 30}}})[1]

    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "s.json")
        assert load(path) == defaults()
        ok, errs, vals = save({"max_adverse_usd": 2.0, "pullback_enabled": False}, path)
        assert ok and vals["max_adverse_usd"] == 2.0 and vals["pullback_enabled"] is False
        assert load(path)["max_adverse_usd"] == 2.0
        # Cross-setting rule: legs together cannot exceed max open trades.
        ok, errs, vals = save({"basket_size": 31}, path)
        assert not ok and any("basket_size" in e for e in errs)
        assert load(path)["basket_size"] == 1
        assert load(path)["max_open_trades"] == 30
        ok, errs, _ = save({"max_open_trades": 5, "basket_size": 5}, path)
        assert ok, errs
        # Symbol toggle.
        ok, errs, vals = save({"symbols": {"EURUSD#": {"enabled": False, "lot": 0.05, "max_spread": 30}}}, path)
        assert ok and vals["symbols"]["EURUSD#"]["enabled"] is False
        assert vals["symbols"]["GBPUSD#"]["enabled"] is True
        # A corrupt file falls back to defaults instead of raising.
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{not json")
        assert load(path) == defaults()
        ok, _e, vals = reset(path)
        assert ok and vals == defaults()

    # The symbol list here must match SYMBOLS in hermes.py.
    with open(os.path.join(HERE, "hermes.py"), encoding="utf-8") as handle:
        src = handle.read()
    found = {}
    for m in re.finditer(r'^\s+"([A-Z0-9]+#?)":\s*\{"lot": ([0-9.]+), "magic": \d+, "max_spread": (\d+)\}', src, re.M):
        found[m.group(1)] = {"lot": float(m.group(2)), "max_spread": int(m.group(3))}
    assert found == DEFAULT_SYMBOLS, (set(found) ^ set(DEFAULT_SYMBOLS))
    print("SETTINGS_OK")


if __name__ == "__main__":
    _check()
