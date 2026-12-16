"""HERMES crypto 5-minute signal (2026-12-13). Display only: places no orders.

Per coin, on CLOSED 5-minute Coinbase candles, returns BUY / SELL / NONE, a 0-100 score and the
hard stop distance in percent of entry. Pure functions on closed bars: the read at bar i uses
bars 0..i only, and the 1-hour bias uses only hours that had fully closed by bar i's close.

The rule (BUY shown, SELL is the mirror). Fixed before any replay; the replay did not tune it.
  1. Trend: 5m EMA20 above EMA50, EMA50 higher than 6 bars ago, and the 1-hour structure bias
     (market_map.Scanner on H1: side of the last close through a swing) is BUY.
  2. Pullback, not a chase: in the 6 bars before the trigger, a low came back to EMA20
     (within 0.2 ATR) while staying above EMA50 - 0.25 ATR.
  3. Trigger: the closed bar is green and closes above the previous bar's high, no more than
     1.0 ATR above EMA20.
  4. Stop: lowest low of the pullback (last 6 bars incl. trigger) minus max(0.1 ATR, spread).
     stop_pct = (entry - stop) / entry * 100, entry = the trigger close (live: current price).
  5. Hard gates. A signal is only BUY/SELL when:
       stop_pct <= MAX_STOP_PCT (0.5)                                   else status STOP_WIDE
       cost_pct <= COST_SHARE * stop_pct, cost = spread + 2 x slippage   else status COST_HIGH
     A setup that fails a gate is reported with its status and side=None, never as a signal.
  6. Score: 50 base, +15 trigger volume > 1.2x its 20-bar mean, +15 the pullback reached a live
     with-side 5m order block (market_map.Scanner), +10 stop_pct <= 0.30, +10 EMA spread >= 1 ATR.

What the replay found is in crypto_5m_signals_2026-12-13.md. Read it before trusting a signal.
At 1000x leverage a 0.1% adverse move is the whole margin, so a 0.5% stop is never reached:
the position is liquidated first.
"""
import json
import csv
import os
import threading
import time
import urllib.error
import urllib.request

import numpy as np

import market_map as mm

COINS = ["BTC", "ETH", "SOL", "BNB", "BCH", "XRP", "DOGE", "LTC", "ADA", "AVAX", "LINK", "DOT"]
BAR_S = 300
EMA_FAST = 20
EMA_SLOW = 50
SLOPE_BARS = 6
PULL_BARS = 6
TOUCH_ATR = 0.2
FLOOR_ATR = 0.25
CHASE_ATR = 1.0
STOP_ATR_BUF = 0.1
MAX_STOP_PCT = 0.5
COST_SHARE = 0.25          # spread + slippage may use at most a quarter of the stop distance
SLIP_PCT = 0.01            # assumed slippage per side, percent (1 bp). Not measured; stated.
VOL_N = 20
COOLDOWN = 6               # bars before the same side may signal again (replay de-duplication)


# ---------------- pure math ----------------
def ema(x, n):
    x = np.asarray(x, float)
    out = np.full(len(x), np.nan)
    if len(x) < n:
        return out
    k = 2.0 / (n + 1)
    out[n - 1] = x[:n].mean()
    for i in range(n, len(x)):
        out[i] = out[i - 1] + k * (x[i] - out[i - 1])
    return out


def h1_from_5m(t, o, h, l, c):
    """Aggregate 5m bars to complete hours. Returns (h1 dict, end_time array)."""
    t = np.asarray(t, float)
    key = (t // 3600).astype(np.int64)
    rows, ends = [], []
    start = 0
    for i in range(1, len(t) + 1):
        if i == len(t) or key[i] != key[start]:
            if i - start == 12:
                rows.append((key[start] * 3600, o[start], max(h[start:i]), min(l[start:i]), c[i - 1]))
                ends.append(key[start] * 3600 + 3600)
            start = i
    a = np.array(rows, float) if rows else np.zeros((0, 5))
    return {"t": a[:, 0], "o": a[:, 1], "h": a[:, 2], "l": a[:, 3], "c": a[:, 4]}, np.array(ends, float)


def h1_bias_series(h1):
    """Structure bias after each closed H1 bar (1, -1, 0)."""
    sc = mm.Scanner(h1["o"], h1["h"], h1["l"], h1["c"])
    out = np.zeros(sc.n, int)
    for j in range(sc.n):
        sc.step()
        out[j] = sc.bias
    return out


def bias_at_5m(t5, h1_end, h1_bias):
    """For each 5m bar, the H1 bias of the last hour fully closed at that bar's close (0 if none)."""
    close_t = np.asarray(t5, float) + BAR_S
    idx = np.searchsorted(h1_end, close_t, side="right") - 1
    out = np.zeros(len(t5), int)
    ok = idx >= 0
    out[ok] = h1_bias[idx[ok]]
    return out


class Frame:
    """Indicators for one coin's closed 5m bars, computed once (causal)."""

    def __init__(self, t, o, h, l, c, v, with_zones=True):
        self.t, self.o, self.h, self.l, self.c, self.v = (np.asarray(x, float) for x in (t, o, h, l, c, v))
        self.n = len(self.c)
        self.e20 = ema(self.c, EMA_FAST)
        self.e50 = ema(self.c, EMA_SLOW)
        self.atr = mm.atr_series(self.h, self.l, self.c)
        vs = np.cumsum(self.v)
        self.vmean = np.full(self.n, np.nan)
        if self.n > VOL_N:
            self.vmean[VOL_N:] = (vs[VOL_N - 1:-1] - np.concatenate([[0.0], vs[:-VOL_N - 1]])) / VOL_N
        self.zone_hit = None
        if with_zones:
            self.zone_hit = self._zone_hits()

    def _zone_hits(self):
        """zone_hit[side][i]: a live with-side 5m order block was touched by bars i-PULL_BARS+1..i."""
        sc = mm.Scanner(self.o, self.h, self.l, self.c)
        hit = {1: np.zeros(self.n, bool), -1: np.zeros(self.n, bool)}
        for i in range(self.n):
            sc.step()
            lo_i = max(0, i - PULL_BARS + 1)
            for side in (1, -1):
                for z in sc.zones[side]:
                    if z["made"] < i and self.l[lo_i:i + 1].min() <= z["top"] and self.h[lo_i:i + 1].max() >= z["bot"]:
                        hit[side][i] = True
                        break
        return hit


def evaluate(f, i, h1_bias, spread_pct, slip_pct=SLIP_PCT, entry=None):
    """The read at closed bar i. Returns a dict with side BUY/SELL/None, status, score, stop_pct."""
    out = {"side": None, "status": "NONE", "score": 0, "stop_pct": None, "stop": None, "entry": None,
           "cost_pct": None, "why": ""}
    if i < max(EMA_SLOW + SLOPE_BARS, VOL_N + 1, PULL_BARS + 1) or i >= f.n:
        out["why"] = "not enough bars"
        return out
    a = f.atr[i]
    if not a > 0 or not np.isfinite(f.e50[i - SLOPE_BARS]):
        out["why"] = "no ATR yet"
        return out
    e20, e50 = f.e20[i], f.e50[i]
    up = e20 > e50 and e50 > f.e50[i - SLOPE_BARS]
    dn = e20 < e50 and e50 < f.e50[i - SLOPE_BARS]
    side = 1 if up else -1 if dn else 0
    if side == 0:
        out["why"] = "5m EMAs flat or crossed"
        return out
    word = "BUY" if side == 1 else "SELL"
    if h1_bias != side:
        out["why"] = f"5m trend {word}, H1 structure {'opposes' if h1_bias == -side else 'has no side'}"
        return out
    p0 = i - PULL_BARS
    if side == 1:
        pull_low = f.l[p0:i].min()
        touched = pull_low <= f.e20[i - 1] + TOUCH_ATR * a
        held = pull_low >= e50 - FLOOR_ATR * a
        trig = f.c[i] > f.o[i] and f.c[i] > f.h[i - 1]
        chase = f.c[i] - e20 > CHASE_ATR * a
    else:
        pull_hi = f.h[p0:i].max()
        touched = pull_hi >= f.e20[i - 1] - TOUCH_ATR * a
        held = pull_hi <= e50 + FLOOR_ATR * a
        trig = f.c[i] < f.o[i] and f.c[i] < f.l[i - 1]
        chase = e20 - f.c[i] > CHASE_ATR * a
    if not touched:
        out["why"] = f"{word} trend, no pullback to EMA20 yet"
        return out
    if not held:
        out["why"] = f"{word} trend, pullback broke EMA50"
        return out
    if not trig:
        out["why"] = f"{word} pullback in place, waiting for a trigger close"
        return out
    if chase:
        out["why"] = f"{word} trigger too far from EMA20 (chase)"
        return out
    px = float(f.c[i]) if entry is None else float(entry)
    buf = max(STOP_ATR_BUF * a, px * spread_pct / 100.0)
    if side == 1:
        stop = float(f.l[i - PULL_BARS + 1:i + 1].min() - buf)
        stop_pct = (px - stop) / px * 100.0
    else:
        stop = float(f.h[i - PULL_BARS + 1:i + 1].max() + buf)
        stop_pct = (stop - px) / px * 100.0
    cost = spread_pct + 2 * slip_pct
    score = 50
    notes = []
    vm = f.vmean[i]
    if vm > 0 and f.v[i] > 1.2 * vm:
        score += 15
        notes.append("volume")
    if f.zone_hit is not None and f.zone_hit[side][i]:
        score += 15
        notes.append("order block")
    if stop_pct <= 0.30:
        score += 10
        notes.append("tight stop")
    if abs(e20 - e50) >= a:
        score += 10
        notes.append("strong trend")
    out.update({"score": min(100, score), "stop_pct": round(stop_pct, 4), "stop": stop, "entry": px,
                "cost_pct": round(cost, 4), "want": word})
    if stop_pct <= 0:
        out.update({"status": "BAD_STOP", "why": "stop on the wrong side of price"})
    elif stop_pct > MAX_STOP_PCT:
        out.update({"status": "STOP_WIDE", "why": f"{word} setup but structural stop {stop_pct:.2f}% > {MAX_STOP_PCT}%"})
    elif cost > COST_SHARE * stop_pct:
        out.update({"status": "COST_HIGH",
                    "why": f"{word} setup but spread+slippage {cost:.3f}% eats over {int(COST_SHARE*100)}% of a {stop_pct:.2f}% stop"})
    else:
        out.update({"side": word, "status": word,
                    "why": f"{word}: pullback to EMA20 in {word} trend, H1 agrees, stop {stop_pct:.2f}%"
                           + (" (" + ", ".join(notes) + ")" if notes else "")})
    return out


# ---------------- live (feed) ----------------
API = "https://api.exchange.coinbase.com/products/%s"
_cache = {"t": 0.0, "body": None}
_lock = threading.Lock()
_pids = {}
CACHE_S = 60
HERE = os.path.dirname(os.path.abspath(__file__))
REPLAY_ROWS = os.path.join(HERE, "_replay_signal5_rows.csv")
REPLAY_RES = os.path.join(HERE, "_replay_signal5_results.json")
REPLAY_HOLD = 24           # bars: the replay's time limit (_replay_signal5.HOLD)
_replay = {"key": None, "body": None}
_chart_cache = {}
CHART_S = 30


def _q(xs, p):
    xs = sorted(xs)
    if not xs:
        return None
    return float(np.percentile(xs, p))


def replay_stats():
    """Measured hold times and outcomes per coin from the replay files. Nothing estimated:
    a coin that was not replayed is absent, and the page shows it as 'not measured'."""
    try:
        key = (os.path.getmtime(REPLAY_ROWS), os.path.getmtime(REPLAY_RES))
    except OSError:
        return {"ok": False, "why": "replay files missing"}
    if _replay["key"] == key:
        return _replay["body"]
    rows = list(csv.DictReader(open(REPLAY_ROWS, encoding="utf-8")))
    res = json.load(open(REPLAY_RES, encoding="utf-8"))
    coins = {}
    for coin in sorted({r["coin"] for r in rows}):
        rs = [r for r in rows if r["coin"] == coin]
        tg = [int(r["bars"]) for r in rs if r["outcome"] == "target"]
        st = [int(r["bars"]) for r in rs if r["outcome"] in ("stop", "gapped_stop")]
        allb = [int(r["bars"]) for r in rs]
        test = (res.get("by_coin", {}).get(coin) or {}).get("test") or {}
        coins[coin] = {
            "n": len(rs), "n_target": len(tg), "n_stop": len(st), "n_timeout": len(rs) - len(tg) - len(st),
            "bars_target_med": _q(tg, 50), "bars_target_p25": _q(tg, 25), "bars_target_p75": _q(tg, 75),
            "bars_stop_med": _q(st, 50), "bars_exit_med": _q(allb, 50),
            "test": {k: test.get(k) for k in ("n", "win_rate", "stop_rate", "exp_gross", "exp_maker+maker 1.0%",
                                              "exp_taker+taker 1.8%", "mae12_lt_0.1", "mae24_lt_0.1",
                                              "mae24_lt_0.5", "gross_t")}}
    at = (res.get("all") or {}).get("test") or {}
    meta = res.get("meta") or []
    body = {"ok": True, "coins": coins, "hold_cap_bars": REPLAY_HOLD,
            "period": (meta[0]["from"] + " to " + meta[0]["to"]) if meta else None,
            "all_test": {k: at.get(k) for k in ("n", "win_rate", "exp_gross", "mae12_lt_0.1", "mae24_lt_0.1",
                                                 "mae24_lt_0.5", "gross_t")},
            "verdict": "No edge: expectancy negative before fees on every replayed coin, both splits. "
                       "All replayed coins, test split (n=%s): only %s%% of signals stayed under 0.1%% adverse "
                       "over 1h and %s%% over 2h, so 1000x would liquidate most entries. Coinbase spot is 1x."
                       % (at.get("n"), at.get("mae12_lt_0.1"), at.get("mae24_lt_0.1")),
            "source": "trading_bot/crypto_5m_signals_2026-12-13.md"}
    _replay.update({"key": key, "body": body})
    return body


def chart(coin, n=120):
    """Closed 5m candles + EMA20/50 for the map chart. Cached CHART_S per coin. Never raises."""
    coin = "".join(ch for ch in str(coin).upper() if ch.isalnum())[:12]
    if coin not in COINS:
        return {"ok": False, "error": "coin not on the map"}
    n = max(30, min(240, int(n)))
    hit = _chart_cache.get(coin)
    if hit and time.time() - hit[0] < CHART_S:
        body = hit[1]
    else:
        try:
            pid = _pid(coin)
            if not pid:
                return {"ok": False, "error": "no Coinbase USD/USDC product"}
            b = _candles(pid, BAR_S, time.time())
            e20, e50 = ema(b["c"], EMA_FAST), ema(b["c"], EMA_SLOW)
            nan = lambda a: [None if not np.isfinite(x) else float(x) for x in a]
            body = {"ok": True, "coin": coin, "pid": pid, "t": [int(x) for x in b["t"]],
                    "o": nan(b["o"]), "h": nan(b["h"]), "l": nan(b["l"]), "c": nan(b["c"]),
                    "ema20": nan(e20), "ema50": nan(e50)}
        except Exception as e:
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}
        _chart_cache[coin] = (time.time(), body)
    out = {k: (v[-n:] if isinstance(v, list) else v) for k, v in body.items()}
    out["bar_s"] = BAR_S
    return out


def _target(side, entry, stop):
    """The replay's exit: 1R, the same distance as the stop on the other side."""
    if entry is None or stop is None:
        return None
    return float(entry + (entry - stop)) if side == "BUY" else float(entry - (stop - entry))


def _get(url, timeout=10):
    req = urllib.request.Request(url, headers={"User-Agent": "hermes-signal5"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def _candles(pid, gran, now):
    rows = _get(API % pid + "/candles?granularity=%d" % gran)
    rows = [r for r in rows if r[0] + gran <= now]          # closed bars only
    rows.sort(key=lambda r: r[0])
    a = np.array(rows, float)
    return {"t": a[:, 0], "o": a[:, 3], "h": a[:, 2], "l": a[:, 1], "c": a[:, 4], "v": a[:, 5]}


def _pid(coin):
    if coin in _pids:
        return _pids[coin]
    for q in ("USD", "USDC"):
        pid = f"{coin}-{q}"
        try:
            _get(API % pid + "/ticker", timeout=6)
            _pids[coin] = pid
            return pid
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
    _pids[coin] = None
    return None


def _levels(sc, px):
    """Nearest live BUY zone below / SELL zone above price, and nearest confirmed swings."""
    sup = [z for z in sc.zones[1] if z["bot"] <= px]
    res = [z for z in sc.zones[-1] if z["top"] >= px]
    s = max(sup, key=lambda z: z["top"]) if sup else None
    r = min(res, key=lambda z: z["bot"]) if res else None
    sw_lo = [p for (_i, p, k) in sc.swings if k == "L" and p < px]
    sw_hi = [p for (_i, p, k) in sc.swings if k == "H" and p > px]
    zf = (lambda z: None if z is None else {"top": z["top"], "bot": z["bot"], "touched": z["touched"]})
    return {"support_zone": zf(s), "resist_zone": zf(r),
            "swing_low": max(sw_lo) if sw_lo else None, "swing_high": min(sw_hi) if sw_hi else None}


def read_coin(coin, now=None):
    now = time.time() if now is None else now
    pid = _pid(coin)
    if not pid:
        return {"coin": coin, "ok": False, "why": "no Coinbase USD/USDC product"}
    tk = _get(API % pid + "/ticker")
    bid, ask = float(tk["bid"]), float(tk["ask"])
    mid = (bid + ask) / 2
    spread_pct = (ask - bid) / mid * 100.0
    b5 = _candles(pid, 300, now)
    b1 = _candles(pid, 3600, now)
    f = Frame(b5["t"], b5["o"], b5["h"], b5["l"], b5["c"], b5["v"])
    h1b = mm.bias_of(b1["o"], b1["h"], b1["l"], b1["c"]) or 0
    i = f.n - 1
    r = evaluate(f, i, h1b, spread_pct)
    # last signal (passing every gate) in the last 12 closed bars: how recent the arrow is
    last = None
    for j in range(i, max(i - 12, 0), -1):
        rj = evaluate(f, j, h1b, spread_pct)
        if rj["side"]:
            last = {"side": rj["side"], "bars_ago": i - j, "t": int(f.t[j]) + BAR_S,
                    "entry": rj["entry"], "stop": rj["stop"], "stop_pct": rj["stop_pct"], "score": rj["score"],
                    "target": _target(rj["side"], rj["entry"], rj["stop"]), "expires": int(f.t[j]) + 2 * BAR_S}
            break
    if r["side"]:
        r["target"] = _target(r["side"], r["entry"], r["stop"])
        r["expires"] = int(f.t[i]) + 2 * BAR_S     # the replay fills at the next bar; valid until it closes
    sc = mm.Scanner(f.o, f.h, f.l, f.c, f.t).run()
    trend = "UP" if f.e20[i] > f.e50[i] else "DOWN" if f.e20[i] < f.e50[i] else "FLAT"
    return {"coin": coin, "pid": pid, "ok": True, "price": float(tk["price"]), "bid": bid, "ask": ask,
            "spread_pct": round(spread_pct, 4), "bar_closed": int(f.t[i]) + BAR_S, "trend5": trend,
            "h1": mm.SIDES.get(h1b) or "NONE", "signal": r, "last_signal": last,
            "levels": _levels(sc, mid)}


def board(coins=None, force=False):
    """All coins, cached CACHE_S seconds. Never raises."""
    with _lock:
        if not force and _cache["body"] and time.time() - _cache["t"] < CACHE_S:
            return _cache["body"]
        rows = []
        for coin in coins or COINS:
            try:
                rows.append(read_coin(coin))
            except Exception as e:
                rows.append({"coin": coin, "ok": False, "why": f"{type(e).__name__}: {e}"})
            time.sleep(0.05)
        rank = {"BUY": 0, "SELL": 0, "STOP_WIDE": 1, "COST_HIGH": 1}
        rows.sort(key=lambda r: (rank.get((r.get("signal") or {}).get("status"), 2),
                                 -((r.get("signal") or {}).get("score") or 0)))
        body = {"ok": True, "rows": rows, "rules": {"max_stop_pct": MAX_STOP_PCT, "cost_share": COST_SHARE,
                "slip_pct": SLIP_PCT, "bar": "5m closed", "places_orders": False},
                "server_now": time.time(), "report": "trading_bot/crypto_5m_signals_2026-12-13.md"}
        try:
            body["replay"] = replay_stats()
        except Exception as e:
            body["replay"] = {"ok": False, "why": f"{type(e).__name__}: {e}"}
        _cache.update({"t": time.time(), "body": body})
        return body


if __name__ == "__main__":
    b = board(["BTC", "ETH"], force=True)
    for r in b["rows"]:
        s = r.get("signal") or {}
        print(r["coin"], r.get("price"), r.get("spread_pct"), r.get("trend5"), r.get("h1"),
              s.get("status"), s.get("stop_pct"), s.get("why"), r.get("why", ""))
