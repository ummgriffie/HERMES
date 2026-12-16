"""Ranking, freshness and the hourly crypto top 10 for the dashboard signal pages.

Display only: nothing here gates, sizes or sends an order.

score = 50 * volatility / the board's highest volatility
      + 50 * signal strength / the board's strongest signal
Rows with a live signal sort above rows with none, then by score, so the most
volatile symbol with the strongest signal sits at the top.

Forex volatility is ATR(14) on M15 as a percent of price, so gold, indexes and
pairs compare fairly. Forex strength is the meter gap HERMES's gate reads
(base minus quote; index or gold versus neutral where the gate does that).
Crypto volatility is the coin's 5-minute range percent, strength is its
coin-strength reading.

since: when the symbol's current signal first appeared. It resets only when
the signal changes. Kept on disk so a feed restart does not zero the timers.

Crypto top 10: picked at the top of each clock hour and held for that hour.
Rows keep their live values. If fewer than 10 signals existed at pick time,
the list tops up from the next best until it holds 10.
"""
import json
import os
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(HERE, "hermes_live", "signal_board_state.json")
CRYPTO_TOP = 10
CRYPTO_QUIET = ("WAIT", "AVOID", "", None)  # AVOID is a warning, not a signal to trade
INDEXES = ("NDX", "SPX", "DJI")

_LOCK = threading.RLock()
_state = None
_dirty = False


def set_state_file(path):
    """Tests point the board at a scratch file."""
    global STATE_FILE, _state, _dirty
    with _LOCK:
        STATE_FILE = path
        _state = None
        _dirty = False


def _load():
    global _state
    if _state is None:
        try:
            with open(STATE_FILE, encoding="utf-8") as f:
                _state = json.load(f)
        except (OSError, ValueError):
            _state = {}
        if not isinstance(_state, dict):
            _state = {}
    return _state


def _flush():
    global _dirty
    if not _dirty:
        return
    try:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_state, f)
        os.replace(tmp, STATE_FILE)
        _dirty = False
    except OSError:
        pass  # a failed write only costs timer history, never the page


def _since(kind, key, signal, now):
    global _dirty
    book = _load().setdefault(kind, {})
    rec = book.get(key)
    if not isinstance(rec, dict) or rec.get("s") != signal:
        rec = {"s": signal, "t": float(now)}
        book[key] = rec
        _dirty = True
    return rec["t"]


def atr_pct(highs, lows, closes, n=14):
    """ATR(n) over the last n bars as a percent of the last close, or None."""
    try:
        h = [float(x) for x in highs]
        lo = [float(x) for x in lows]
        c = [float(x) for x in closes]
    except (TypeError, ValueError):
        return None
    if len(c) < n + 1 or len(h) != len(c) or len(lo) != len(c) or c[-1] <= 0:
        return None
    trs = []
    for i in range(len(c) - n, len(c)):
        trs.append(max(h[i] - lo[i], abs(h[i] - c[i - 1]), abs(lo[i] - c[i - 1])))
    return round(sum(trs) / n / c[-1] * 100.0, 4)


def meter_gap(symbol, data):
    """Signed meter gap for a symbol, the same legs currency_strength.verdict reads.

    Positive favours BUY, negative favours SELL. None when it cannot be read.
    """
    if not data or not data.get("currencies"):
        return None
    table = {r.get("ccy"): r for r in data["currencies"]}
    s = (symbol or "").upper().rstrip("#")
    for name in INDEXES:
        if s == name or s == name + "USD":
            b = table.get(name)
            return None if b is None else b["strength"] - 50.0
    if s.startswith("XAG") and s.endswith("USD"):
        q = table.get("USD")
        return None if q is None else 50.0 - q["strength"]
    if len(s) >= 6:
        b, q = table.get(s[:3]), table.get(s[3:6])
        if b is not None and q is not None:
            return b["strength"] - q["strength"]
    return None


def _scores(rows, vol_key, str_key):
    vmax = max([r.get(vol_key) or 0 for r in rows] or [0])
    smax = max([r.get(str_key) or 0 for r in rows] or [0])
    for r in rows:
        v = r.get(vol_key) or 0
        s = r.get(str_key) or 0
        r["score"] = round((50.0 * v / vmax if vmax > 0 else 0.0)
                           + (50.0 * s / smax if smax > 0 else 0.0), 1)


def rank_forex(gate, data, vols, now):
    """Gate rows from the feed, ranked, each with signal, strength, volatility and since."""
    rows = []
    with _LOCK:
        for g in gate:
            sig = "BUY" if g.get("buy") else "SELL" if g.get("sell") else ""
            gap = meter_gap(g.get("symbol"), data)
            r = dict(g)
            r["signal"] = sig
            r["gap"] = None if gap is None else round(gap, 1)
            r["strength_pts"] = None if gap is None else round(abs(gap), 1)
            r["vol_pct"] = (vols or {}).get(g.get("symbol"))
            r["since"] = _since("forex", g.get("symbol"), sig or "NONE", now)
            rows.append(r)
        _flush()
    _scores(rows, "vol_pct", "strength_pts")
    rows.sort(key=lambda r: (0 if r["signal"] else 1, -r["score"]))
    for i, r in enumerate(rows, 1):
        r["rank"] = i
    return rows


def crypto_board(coins, now, top=CRYPTO_TOP):
    """The hour's top crypto signals: {hour_start, next_rotate, rows, picked}."""
    keep = ("coin", "price", "target", "net_per_100", "why", "action", "strength",
            "range_pct", "trend", "wr", "age", "product_id")
    allc = {}
    for c in coins or []:
        if isinstance(c, dict) and c.get("coin"):
            row = {k: c.get(k) for k in keep}
            row["strength_pts"] = abs(c.get("strength") or 0)
            row["vol_pct"] = c.get("range_pct")
            allc[c["coin"]] = row
    _scores(list(allc.values()), "vol_pct", "strength_pts")
    live = [r for r in allc.values() if r.get("action") not in CRYPTO_QUIET]
    ranked = sorted(live, key=lambda r: -r["score"])
    hour = int(now // 3600)
    global _dirty
    with _LOCK:
        st = _load()
        for r in allc.values():  # every coin's clock runs, so a pick shows its true age
            r["since"] = _since("crypto", r["coin"], r.get("action") or "WAIT", now)
        pick = st.get("crypto_hour")
        if not isinstance(pick, dict) or pick.get("h") != hour or not isinstance(pick.get("coins"), list):
            pick = {"h": hour, "coins": [r["coin"] for r in ranked[:top]]}
            st["crypto_hour"] = pick
            _dirty = True
        elif len(pick["coins"]) < top:
            extra = [r["coin"] for r in ranked if r["coin"] not in pick["coins"]][:top - len(pick["coins"])]
            if extra:
                pick["coins"].extend(extra)
                _dirty = True
        coins_now = list(pick["coins"])
        _flush()
    rows = []
    for coin in coins_now:
        r = dict(allc.get(coin) or {"coin": coin, "score": 0.0, "since": now})
        r["signal"] = r.get("action") or "WAIT"
        rows.append(r)
    rows.sort(key=lambda r: (0 if r["signal"] not in CRYPTO_QUIET else 1, -(r.get("score") or 0)))
    for i, r in enumerate(rows, 1):
        r["rank"] = i
    return {"hour_start": hour * 3600, "next_rotate": (hour + 1) * 3600,
            "rows": rows, "picked": len(coins_now), "top": top}
