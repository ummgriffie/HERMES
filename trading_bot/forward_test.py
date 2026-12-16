"""Paper forward test for HERMES.

The dashboard writes forward_mode.json. hermes.py reads it every pass.
ON means a setup that already passed the live gates is also recorded here.
This module never sends a broker order, and it does not block live orders.
Default is OFF.

Exits follow the live rules (2026-12-08):
- Target: the same take-profit the live trade would get, in pips. 50 pips on
  forex and gold, $25 or more on indices, $0.82 while SPEED is on. A crypto
  setup with a dollar target uses that dollar target.
- Profit trail: once the paper trade is $3 or more green ($5 on indices), it
  gives back the larger of 1% of balance and 10 pips from its peak. A stop
  armed at a lock fills at that lock, the way the broker stop would.
- No paper loss stop. A red paper trade is held, as live holds a red leg.

One paper trade per symbol, up to the live max open (no one-at-a-time rule).
"""
import json
import os
import time
from datetime import datetime

import profit_trail

HERE = os.path.dirname(os.path.abspath(__file__))
FLAG_FILE = os.path.join(HERE, "forward_mode.json")
BOOK_FILE = os.path.join(HERE, "forward_book.json")
JOURNAL_FILE = os.path.join(HERE, "forward_journal.jsonl")

MAX_OPEN = 30  # bug ceiling, same as live; hermes.py passes its MAX_OPEN_TRADES
MAX_CLOSED = 40
MAX_EQUITY = 240


def _num(value, default=None):
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    if out != out or out in (float("inf"), float("-inf")):
        return default
    return out


def _now(now=None):
    if isinstance(now, datetime):
        return now
    if isinstance(now, str) and now:
        return datetime.fromisoformat(now)
    return datetime.now()


def _stamp(now=None):
    return _now(now).isoformat(timespec="seconds")


def _empty_book():
    return {"open": [], "closed": [], "equity": [], "stats": {
        "closed_net": 0.0, "wins": 0, "losses": 0, "started": None,
    }}


def _atomic(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write(text)
    # Windows refuses the swap while the feed or bot has the book open for a read
    # (WinError 5 in hermes_live.log). That read lasts milliseconds, so retry briefly.
    for attempt in range(20):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(0.05)


class _FileLock:
    def __init__(self, path):
        self.path = path + ".lock"
        self.handle = None

    def __enter__(self):
        self.handle = open(self.path, "a+")
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(self.handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX)
        return self

    def __exit__(self, *args):
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
        finally:
            self.handle.close()


def is_on(path=None):
    try:
        with open(path or FLAG_FILE, "r", encoding="utf-8") as handle:
            return bool(json.load(handle).get("on"))
    except (OSError, ValueError, AttributeError):
        return False


def set_on(on, path=None, now=None):
    path = path or FLAG_FILE
    body = {"on": bool(on), "changed": _stamp(now)}
    _atomic(path, json.dumps(body))
    return body


def paper_pnl(direction, entry, bid, ask, tick_size, tick_value, lot):
    """Account-currency P/L. Buy exits on bid, sell exits on ask. None if unknown."""
    entry = _num(entry)
    bid = _num(bid)
    ask = _num(ask)
    tick_size = _num(tick_size)
    tick_value = _num(tick_value)
    lot = _num(lot)
    if None in (entry, bid, ask, tick_size, tick_value, lot):
        return None
    if tick_size <= 0 or tick_value <= 0 or lot <= 0 or bid <= 0 or ask <= 0:
        return None
    if direction == "BUY":
        dist = bid - entry
    elif direction == "SELL":
        dist = entry - ask
    else:
        return None
    return (dist / tick_size) * tick_value * lot


def paper_pips(direction, entry, bid, ask, pip):
    """Pips of profit if closed now. None if unknown."""
    entry, bid, ask, pip = _num(entry), _num(bid), _num(ask), _num(pip)
    if None in (entry, bid, ask, pip) or pip <= 0:
        return None
    if direction == "BUY":
        return (bid - entry) / pip
    if direction == "SELL":
        return (entry - ask) / pip
    return None


def _open_list(book):
    """Open paper trades as a list. An old single-trade book is migrated."""
    raw = book.get("open")
    if isinstance(raw, dict):
        return [raw]
    if isinstance(raw, list):
        return [t for t in raw if isinstance(t, dict)]
    return []


def _read_book(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            book = json.load(handle)
    except (OSError, ValueError):
        return _empty_book()
    if not isinstance(book, dict):
        return _empty_book()
    book["open"] = _open_list(book)
    book.setdefault("closed", [])
    book.setdefault("equity", [])
    stats = book.get("stats") if isinstance(book.get("stats"), dict) else {}
    stats.setdefault("closed_net", 0.0)
    stats.setdefault("wins", 0)
    stats.setdefault("losses", 0)
    stats.setdefault("started", None)
    book["stats"] = stats
    return book


def _write_book(path, book):
    _atomic(path, json.dumps(book, indent=2))


def _journal(path, row):
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(row) + "\n")


def _floating(book):
    return sum(_num(t.get("floating"), 0.0) or 0.0 for t in book["open"])


def _equity_point(book, now):
    equity = (_num(book["stats"].get("closed_net"), 0.0) or 0.0) + _floating(book)
    trail = book["equity"]
    point = {"t": _stamp(now), "eq": round(float(equity), 2)}
    if trail and trail[-1].get("t") == point["t"] and trail[-1].get("eq") == point["eq"]:
        return
    trail.append(point)
    if len(trail) > MAX_EQUITY:
        book["equity"] = trail[-MAX_EQUITY:]


def _close(book, trade, profit, reason, now):
    profit = round(float(profit), 2)
    row = dict(trade)
    row["floating"] = profit
    row["profit"] = profit
    row["reason"] = reason
    row["closed"] = _stamp(now)
    book["open"] = [t for t in book["open"] if t.get("id") != trade.get("id")]
    book["closed"] = ([row] + list(book["closed"]))[:MAX_CLOSED]
    stats = book["stats"]
    stats["closed_net"] = round(_num(stats.get("closed_net"), 0.0) + profit, 2)
    if profit > 0:
        stats["wins"] = int(stats.get("wins") or 0) + 1
    elif profit < 0:
        stats["losses"] = int(stats.get("losses") or 0) + 1
    _equity_point(book, now)
    return row


def has_open(symbol=None, path=None):
    trades = _read_book(path or BOOK_FILE)["open"]
    if symbol is None:
        return bool(trades)
    return any(t.get("symbol") == symbol for t in trades)


def open_trades(path=None):
    return [dict(t) for t in _read_book(path or BOOK_FILE)["open"]]


def open_trade(path=None):
    """First open paper trade, or None. Kept for older callers."""
    trades = open_trades(path)
    return trades[0] if trades else None


EXIT_FIELDS = ("pip", "target_pips", "target_usd", "min_room_usd", "trail_floor")


def needs_backfill(symbol, path=None):
    """True when the open paper trade on this symbol predates the live exits."""
    for t in _read_book(path or BOOK_FILE)["open"]:
        if t.get("symbol") == symbol:
            return t.get("target_pips") is None and t.get("target_usd") is None
    return False


def backfill(symbol, fields, path=None):
    """Give an older open paper trade the live exit fields. Fills missing keys only."""
    book_path = path or BOOK_FILE
    with _FileLock(book_path):
        book = _read_book(book_path)
        trade = next((t for t in book["open"] if t.get("symbol") == symbol), None)
        if trade is None:
            return False
        changed = False
        for key in EXIT_FIELDS:
            if trade.get(key) is None and _num(fields.get(key)) is not None:
                trade[key] = _num(fields.get(key))
                changed = True
        trade.setdefault("peak", max(_num(trade.get("floating"), 0.0) or 0.0, 0.0))
        trade.setdefault("stop_lock", None)
        if changed:
            _write_book(book_path, book)
        return changed


def consider(setup, path=None, journal=None, flag=None, now=None, max_open=None):
    """Record one paper trade from a setup that already passed the live gates.

    setup carries the same exits the live trade gets: target_pips (or target_usd
    for a crypto dollar target), pip, min_room_usd (10 pips at this lot) and
    trail_floor. Returns a small result. Never raises on a bad quote.
    """
    book_path = path or BOOK_FILE
    flag_path = flag or FLAG_FILE
    journal_path = journal or JOURNAL_FILE
    if not is_on(flag_path):
        return {"ok": True, "opened": False, "why": "off"}
    setup = setup or {}
    direction = str(setup.get("signal") or "").upper()
    if direction not in ("BUY", "SELL"):
        return {"ok": True, "opened": False, "why": "no signal"}
    bid = _num(setup.get("bid"))
    ask = _num(setup.get("ask"))
    tick_size = _num(setup.get("tick_size"))
    tick_value = _num(setup.get("tick_value"))
    lot = _num(setup.get("lot"))
    if None in (bid, ask, tick_size, tick_value, lot) or bid <= 0 or ask <= 0:
        return {"ok": True, "opened": False, "why": "no quote"}
    entry = ask if direction == "BUY" else bid
    symbol = str(setup.get("symbol") or "")
    if not symbol:
        return {"ok": True, "opened": False, "why": "no symbol"}
    cap = int(_num(max_open, MAX_OPEN) or MAX_OPEN)
    with _FileLock(book_path):
        if not is_on(flag_path):
            return {"ok": True, "opened": False, "why": "off"}
        book = _read_book(book_path)
        if any(t.get("symbol") == symbol for t in book["open"]):
            return {"ok": True, "opened": False, "why": "symbol already open"}
        if len(book["open"]) >= max(cap, 1):
            return {"ok": True, "opened": False, "why": "max open"}
        stamp = _stamp(now)
        trade = {
            "id": "ft-" + stamp.replace(":", "").replace("-", "") + "-" + symbol.replace("#", ""),
            "symbol": symbol,
            "direction": direction,
            "entry_type": str(setup.get("entry_type") or "")[:24],
            "lot": lot,
            "entry": entry,
            "bid": bid,
            "ask": ask,
            "tick_size": tick_size,
            "tick_value": tick_value,
            "pip": _num(setup.get("pip")),
            "target_pips": _num(setup.get("target_pips")),
            "target_usd": _num(setup.get("target_usd")),
            "min_room_usd": _num(setup.get("min_room_usd")),
            "trail_floor": _num(setup.get("trail_floor"), profit_trail.MATURE_USD),
            "balance": _num(setup.get("balance")),
            "speed": bool(setup.get("speed")),
            "peak": 0.0,
            "stop_lock": None,
            "opened": stamp,
            "floating": 0.0,
        }
        book["open"].append(trade)
        if not book["stats"].get("started"):
            book["stats"]["started"] = stamp
        _equity_point(book, now)
        _write_book(book_path, book)
        _journal(journal_path, {"event": "open", **trade})
    return {"ok": True, "opened": True, "why": "opened", "trade": trade}


def exit_decision(trade, pnl, pips, balance=None):
    """Live exit rules for one paper trade. Returns (reason, booked) or (None, None).

    target: the take-profit is reached; booked at the current P/L.
    trail_stop: price came back through an armed lock; booked at that lock.
    profit_trail: gave back the giveback and is still over the floor.
    Red is never closed.
    """
    target_usd = _num(trade.get("target_usd"))
    target_pips = _num(trade.get("target_pips"))
    at_tp = False
    if target_usd is not None and target_usd > 0:
        at_tp = pnl + 1e-9 >= target_usd
    elif target_pips is not None and target_pips > 0 and pips is not None:
        at_tp = pips + 1e-9 >= target_pips
    if at_tp and pnl > 0:
        return "target", pnl
    lock = _num(trade.get("stop_lock"))
    if lock is not None and pnl <= lock:
        return "trail_stop", lock
    bal = _num(balance) or _num(trade.get("balance"))
    peak = _num(trade.get("peak"), 0.0) or 0.0
    floor = _num(trade.get("trail_floor"), profit_trail.MATURE_USD)
    room = _num(trade.get("min_room_usd"))
    decision = profit_trail.trail_decision(peak, pnl, False, bal, floor, room)
    if decision == "close":
        return "profit_trail", pnl
    if decision == "arm":
        new_lock = profit_trail.lock_usd(peak, bal, floor, room)
        if new_lock is not None and (lock is None or new_lock > lock):
            trade["stop_lock"] = new_lock
    return None, None


def mark(symbol, bid, ask, path=None, journal=None, flag=None, now=None, balance=None):
    """Update the open paper trade on this symbol with the live exit rules."""
    book_path = path or BOOK_FILE
    journal_path = journal or JOURNAL_FILE
    with _FileLock(book_path):
        book = _read_book(book_path)
        trade = next((t for t in book["open"] if t.get("symbol") == symbol), None)
        if trade is None:
            return None
        pnl = paper_pnl(
            trade.get("direction"), trade.get("entry"), bid, ask,
            trade.get("tick_size"), trade.get("tick_value"), trade.get("lot"),
        )
        if pnl is None:
            return None
        pips = paper_pips(trade.get("direction"), trade.get("entry"), bid, ask, trade.get("pip"))
        trade["bid"] = _num(bid)
        trade["ask"] = _num(ask)
        trade["floating"] = round(pnl, 2)
        trade["peak"] = round(profit_trail.update_peak(trade.get("peak"), pnl), 2)
        if _num(balance):
            trade["balance"] = _num(balance)
        reason, booked = exit_decision(trade, pnl, pips, balance)
        if reason:
            row = _close(book, trade, booked, reason, now)
            _write_book(book_path, book)
            _journal(journal_path, {"event": "close", **row})
            return row
        _equity_point(book, now)
        _write_book(book_path, book)
        return None


def public_state(path=None, flag=None, message=None, bot_running=None, speed_on=False):
    book = _read_book(path or BOOK_FILE)
    stats = book["stats"]
    wins = int(stats.get("wins") or 0)
    losses = int(stats.get("losses") or 0)
    closed_n = wins + losses
    trades = book["open"]
    floating = _floating(book)
    closed_net = _num(stats.get("closed_net"), 0.0) or 0.0
    on = is_on(flag)
    if not on:
        note = "FORWARD off. No new paper entries."
        if trades:
            note = f"FORWARD off. {len(trades)} open paper trade(s) still marked. No new entries."
    elif bot_running is False:
        note = "ON, but the bot is stopped. Press START."
    elif trades:
        note = f"{len(trades)} paper trade(s) open, ${floating:.2f} floating. No broker order."
        if speed_on:
            note += " SPEED on: new paper targets are $0.82."
    else:
        note = "FORWARD on. Waiting for a setup. No broker order."
        if speed_on:
            note += " SPEED on: paper targets are $0.82."
    return {
        "ok": True,
        "on": on,
        "bot_running": bot_running,
        "speed_on": bool(speed_on),
        "open": trades[0] if trades else None,
        "open_all": trades,
        "closed": list(book.get("closed") or [])[:20],
        "equity": [point.get("eq") for point in (book.get("equity") or []) if isinstance(point, dict)],
        "stats": {
            "closed_net": round(closed_net, 2),
            "floating": round(floating, 2),
            "equity": round(closed_net + floating, 2),
            "wins": wins,
            "losses": losses,
            "trades": closed_n,
            "open": len(trades),
            "win_rate": round(100.0 * wins / closed_n, 1) if closed_n else None,
            "started": stats.get("started"),
        },
        "config": {
            "exits": "live",
            "target": "50 pips, $25+ indices, $0.82 in SPEED",
            "trail_floor_usd": profit_trail.MATURE_USD,
            "min_giveback_pips": profit_trail.MIN_GIVEBACK_PIPS,
            "loss_stop": False,
            "one_per_symbol": True,
            "max_open": MAX_OPEN,
        },
        "note": note,
        "message": message,
        "time": _stamp(),
    }


def _check():
    import tempfile
    folder = tempfile.mkdtemp(prefix="fwd_")
    book = os.path.join(folder, "book.json")
    flag = os.path.join(folder, "flag.json")
    jour = os.path.join(folder, "j.jsonl")
    kw = {"path": book, "journal": jour}
    # EURUSD at 0.03 lot: $0.03 per 0.00001 tick, so $0.30 per pip and 10 pips is $3.00.
    eur = {"symbol": "EURUSD#", "signal": "BUY", "lot": 0.03, "bid": 1.10000, "ask": 1.10000,
           "tick_size": 0.00001, "tick_value": 1.0, "pip": 0.0001, "target_pips": 50,
           "min_room_usd": 3.00, "trail_floor": 3.0, "balance": 40.0}
    assert consider(eur, flag=flag, **kw)["why"] == "off"
    set_on(True, flag)
    assert consider(eur, flag=flag, **kw)["opened"]
    # One per symbol, but a second symbol opens: no one-at-a-time rule.
    assert consider(eur, flag=flag, **kw)["why"] == "symbol already open"
    gbp = dict(eur, symbol="GBPUSD#", signal="SELL")
    assert consider(gbp, flag=flag, **kw)["opened"]
    assert len(open_trades(book)) == 2
    assert consider(dict(eur, symbol="USDJPY#"), flag=flag, max_open=2, **kw)["why"] == "max open"
    # 100 pips red (-$30): no paper loss stop. The old -$1.50 cut is gone.
    assert mark("EURUSD#", 1.0900, 1.0900, balance=40.0, **kw) is None
    assert open_trades(book)[0]["floating"] == -30.0
    # Old $0.80 lock is gone: +$0.90 (3 pips) holds.
    assert mark("EURUSD#", 1.1003, 1.1003, balance=40.0, **kw) is None
    # Peak $8.01 (26.7 pips) minus 10 pips of room arms a $5.01 lock.
    assert mark("EURUSD#", 1.10267, 1.10267, balance=40.0, **kw) is None
    t = [x for x in open_trades(book) if x["symbol"] == "EURUSD#"][0]
    assert abs(t["peak"] - 8.01) < 0.02 and t["stop_lock"] == 5.01, t
    # A 5-pip dip ($1.50) inside the 10-pip room holds.
    assert mark("EURUSD#", 1.10217, 1.10217, balance=40.0, **kw) is None
    # Through the lock: booked at the lock, like the broker stop.
    row = mark("EURUSD#", 1.10100, 1.10100, balance=40.0, **kw)
    assert row and row["reason"] == "trail_stop" and row["profit"] == 5.01, row
    # GBPUSD sell hits the 50-pip target.
    row = mark("GBPUSD#", 1.0950, 1.0950, balance=40.0, **kw)
    assert row and row["reason"] == "target" and abs(row["profit"] - 15.0) < 0.01, row
    st = public_state(path=book, flag=flag)
    assert st["stats"]["wins"] == 2 and st["stats"]["losses"] == 0 and st["open"] is None
    # SPEED $0.82: target_pips is the pips worth $0.82 at that lot.
    spd = dict(eur, symbol="AUDUSD#", target_pips=0.82 / 0.30, speed=True)
    assert consider(spd, flag=flag, **kw)["opened"]
    row = mark("AUDUSD#", 1.10028, 1.10028, balance=40.0, **kw)
    assert row and row["reason"] == "target" and row["profit"] >= 0.82, row
    # Crypto dollar target.
    btc = dict(eur, symbol="BTCUSD", target_pips=None, target_usd=1.02, tick_size=0.01, tick_value=0.01, lot=1.0,
               bid=50000.0, ask=50000.0, pip=None)
    assert consider(btc, flag=flag, **kw)["opened"]
    assert mark("BTCUSD", 50001.0, 50001.0, **kw) is None
    row = mark("BTCUSD", 50103.0, 50103.0, **kw)
    assert row and row["reason"] == "target", row
    # Old single-trade book migrates.
    with open(book, "w", encoding="utf-8") as handle:
        json.dump({"open": {"id": "old", "symbol": "USDCHF#", "lock_usd": 1.05, "floating": 0.25},
                   "closed": [], "equity": [], "stats": {}}, handle)
    assert has_open("USDCHF#", book) and open_trade(book)["id"] == "old"
    assert needs_backfill("USDCHF#", book)
    assert backfill("USDCHF#", {"pip": 0.0001, "target_pips": 50, "min_room_usd": 1.0, "trail_floor": 3.0}, book)
    t = open_trade(book)
    assert t["target_pips"] == 50 and t["peak"] == 0.25 and not needs_backfill("USDCHF#", book)
    print("FORWARD_TEST_OK")


if __name__ == "__main__":
    _check()
