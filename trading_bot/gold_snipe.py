"""Gold Snipe: a dashboard switch that books fast gold winners before they reverse.

Why (journal + M1 replay, see quick_bank.py): gold often touches +$5 inside two
minutes and then gives it back. The quick bank waits for the 50 pip target, so
nothing locks those spikes early. While this switch is ON, hermes.py books a gold
leg the moment it clears the bar inside the window, BEFORE the 50 pip close runs
and without waiting for 50 pips (2026-12-07). When OFF, gold behaves exactly as before.

Rules, all profit-only:
  * gold symbols only (XAU*)
  * the position must be younger than the window (10 minutes)
  * floating profit must clear the bar ($5.10), and the bar is always above the
    minimum-winner floor, so a red or near-flat close can never come from here
  * a leg that clears it inside 2 minutes is tagged 2MIN, later ones FAST
A leg that misses the window is left alone and runs on to its 50 pip target.

The dashboard writes gold_snipe.json. hermes.py reads it every pass, so the
toggle needs no restart once this code is loaded. Default is OFF.
"""
import json
import os
from datetime import datetime

import gold_target

HERE = os.path.dirname(os.path.abspath(__file__))
FLAG_FILE = os.path.join(HERE, "gold_snipe.json")
STATUS_FILE = os.path.join(HERE, "gold_snipe_status.json")

SNIPE = {
    "bar_usd": 5.10,      # same bar as the proven gold quick bank
    "window_min": 10.0,   # a leg older than this is left to its 50 pip target
    "fast_s": 120.0,      # inside this many seconds a bank is tagged 2MIN
}


# ---------------------------------------------------------------- flag file
def is_on(path=None):
    try:
        with open(path or FLAG_FILE, "r", encoding="utf-8") as handle:
            return bool(json.load(handle).get("on"))
    except (OSError, ValueError, AttributeError):
        return False


def set_on(on, path=None):
    path = path or FLAG_FILE
    body = {"on": bool(on), "changed": datetime.now().isoformat(timespec="seconds")}
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(body, handle)
    os.replace(tmp, path)
    return body


def blocks_entry(symbol, path=None):
    """GOLD ONLY (2026-12-11): while the switch is ON, no new trade opens on any non-gold symbol.

    Both order paths (hermes.open_trade and speed_mode._send) ask this first. It blocks entries
    only: trades already open on other symbols keep being managed and closed as usual.
    """
    return is_on(path) and not gold_target.is_gold(symbol)


# ---------------------------------------------------------------- loaded marker
LOADED_FILE = os.path.join(HERE, "gold_snipe_loaded.json")


def mark_loaded(pid=None, path=None):
    """hermes.py calls this once at start: this process has the Gold Snipe code.

    The dashboard uses it to tell an armed bot from a bot that was started before
    the code existed and would ignore the switch.
    """
    path = path or LOADED_FILE
    body = {"pid": int(os.getpid() if pid is None else pid),
            "at": datetime.now().isoformat(timespec="seconds")}
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(body, handle)
        os.replace(tmp, path)
    except OSError:
        pass
    return body


def loaded_by(pids, path=None):
    """True when the process that wrote the marker is one of the running bot pids."""
    try:
        with open(path or LOADED_FILE, "r", encoding="utf-8") as handle:
            pid = int(json.load(handle).get("pid"))
    except (OSError, ValueError, TypeError, AttributeError):
        return False
    # The feed's bot_pids() returns {"pid": n, "started": ...} records; bare numbers still work.
    running = set()
    for p in pids or ():
        try:
            running.add(int(p.get("pid") if isinstance(p, dict) else p))
        except (TypeError, ValueError):
            continue
    return pid in running


# ---------------------------------------------------------------- status
def _fresh(day):
    return {"day": day, "snipes": 0, "two_min": 0, "banked": 0.0, "last": None}


def read_status(path=None):
    """Today's snipe tally. A status file from another day reads as zero."""
    today = datetime.now().date().isoformat()
    try:
        with open(path or STATUS_FILE, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if isinstance(data, dict) and data.get("day") == today:
            return data
    except (OSError, ValueError, AttributeError):
        pass
    return _fresh(today)


def record(profit, age_s, why, path=None):
    """Add one booked snipe to today's tally. Never raises into the trading loop."""
    path = path or STATUS_FILE
    body = read_status(path)
    try:
        profit = float(profit)
    except (TypeError, ValueError):
        profit = 0.0
    body["snipes"] = int(body.get("snipes", 0)) + 1
    if str(why).startswith("2MIN"):
        body["two_min"] = int(body.get("two_min", 0)) + 1
    body["banked"] = round(float(body.get("banked", 0.0)) + profit, 2)
    body["last"] = {
        "at": datetime.now().isoformat(timespec="seconds"),
        "profit": round(profit, 2),
        "age_s": None if age_s is None else round(float(age_s)),
        "why": str(why),
    }
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(body, handle)
        os.replace(tmp, path)
    except OSError:
        pass
    return body


# ---------------------------------------------------------------- the rule
def should_snipe(symbol, profit, age_s, min_winner, bar=None, window_min=None, fast_s=None):
    """Return (bank_now, reason). Reason starts with 2MIN or FAST when it banks."""
    if not gold_target.is_gold(symbol):
        return False, "not_gold"
    bar = SNIPE["bar_usd"] if bar is None else bar
    window_min = SNIPE["window_min"] if window_min is None else window_min
    fast_s = SNIPE["fast_s"] if fast_s is None else fast_s
    try:
        profit = float(profit)
        bar = float(bar)
        window_s = float(window_min) * 60.0
        floor = float(min_winner) + 0.05
        fast_s = float(fast_s)
    except (TypeError, ValueError):
        return False, "bad_input"
    if age_s is None:
        return False, "age_unknown"
    try:
        age = float(age_s)
    except (TypeError, ValueError):
        return False, "age_unknown"
    if age != age or age < 0:
        return False, "age_unknown"
    if age > window_s:
        return False, "outside_window"
    bar = max(bar, floor)
    if profit != profit or profit < bar:
        return False, "below_bar"
    tag = "2MIN" if age <= fast_s else "FAST"
    return True, f"{tag} +${profit:.2f} in {age:.0f}s (bar ${bar:.2f}, window {window_min:g}m)"


def _check():
    import tempfile
    # The 18:15 gold buy: +$5.20 after 78 seconds is a 2MIN snipe.
    ok, why = should_snipe("XAUUSD#", 5.20, 78, 5.0)
    assert ok and why.startswith("2MIN"), why
    # 3 to 10 minutes is still banked, tagged FAST. Past the window is left to the 50 pip target.
    ok, why = should_snipe("XAUUSD#", 6.0, 300, 5.0)
    assert ok and why.startswith("FAST"), why
    assert should_snipe("XAUUSD#", 6.0, 600, 5.0)[0]
    assert should_snipe("XAUUSD#", 6.0, 601, 5.0) == (False, "outside_window")
    # Below the bar, and never red.
    assert should_snipe("XAUUSD#", 5.09, 30, 5.0) == (False, "below_bar")
    assert not should_snipe("XAUUSD#", -3.0, 30, 5.0)[0]
    # A low configured bar cannot go under the minimum-winner floor.
    assert not should_snipe("XAUUSD#", 5.00, 30, 5.0, bar=1.0)[0]
    assert should_snipe("XAUUSD#", 5.06, 30, 5.0, bar=1.0)[0]
    # Gold only, either spelling, buy or sell alike.
    for sym in ("GBPJPY#", "EURUSD#", "SPXUSD#", "SOLUSD", ""):
        assert should_snipe(sym, 9.0, 30, 5.0) == (False, "not_gold")
    assert should_snipe("xauusd", 9.0, 30, 5.0)[0]
    # Junk input never banks.
    for age in (None, "x", -5, float("nan")):
        assert not should_snipe("XAUUSD#", 9.0, age, 5.0)[0]
    assert not should_snipe("XAUUSD#", "abc", 30, 5.0)[0]
    assert not should_snipe("XAUUSD#", float("nan"), 30, 5.0)[0]
    # Flag file: missing means OFF, round trip works.
    tmp = tempfile.mkdtemp()
    flag = os.path.join(tmp, "flag.json")
    assert is_on(flag) is False
    set_on(True, flag)
    assert is_on(flag) is True
    set_on(False, flag)
    assert is_on(flag) is False
    with open(flag, "w", encoding="utf-8") as handle:
        handle.write("{broken")
    assert is_on(flag) is False
    # Gold only: OFF blocks nothing; ON blocks every non-gold symbol and lets gold through.
    assert blocks_entry("EURUSD#", flag) is False
    set_on(True, flag)
    for sym in ("EURUSD#", "GBPJPY#", "BRNUSD#", "SPXUSD#", "NZDCHF#"):
        assert blocks_entry(sym, flag) is True, sym
    for sym in ("XAUUSD#", "XAUUSD", "xauusd"):
        assert blocks_entry(sym, flag) is False, sym
    set_on(False, flag)
    assert blocks_entry("EURUSD#", flag) is False
    # Tally: counts, 2MIN count, sum, and another day reads as zero.
    st = os.path.join(tmp, "status.json")
    assert read_status(st)["snipes"] == 0
    record(5.20, 78, "2MIN +$5.20 in 78s", st)
    body = record(6.10, 300, "FAST +$6.10 in 300s", st)
    assert body["snipes"] == 2 and body["two_min"] == 1 and body["banked"] == 11.30, body
    assert read_status(st)["last"]["profit"] == 6.10
    with open(st, "w", encoding="utf-8") as handle:
        json.dump({"day": "2000-01-01", "snipes": 9, "two_min": 9, "banked": 99.0, "last": None}, handle)
    assert read_status(st)["snipes"] == 0
    print("GOLD_SNIPE_OK")


if __name__ == "__main__":
    _check()
