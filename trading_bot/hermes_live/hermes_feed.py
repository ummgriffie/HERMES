"""HERMES live feed.

Reads the logged-in MetaTrader 5 terminal and serves real data as JSON,
plus the HERMES dashboard itself, from one small local web server.

    python hermes_feed.py            -> http://localhost:8765
    iPhone on the same Wi-Fi         -> http://<this-PC-LAN-IP>:8765

Endpoints
    /api/live                       account, open positions, watchlist prices
    /api/candles?symbol=XAUUSD#&tf=M1&n=120
    /api/strength                   currency strength (8 majors + XAU + NDX + SPX + DJI, live bar in)
    /api/regime                     live chooser reading per forex symbol. No orders.
    /api/balance_history?days=30    balance curve rebuilt from closed MT5 deals
    /api/trades                     every closed trade (bot + manual) from MT5 history,
                                    plus open positions, tagged by source
    /api/learning                   what GBrain has learned from those trades
    /api/bot                        is the HERMES bot running? (GET)
    /api/bot/start, /api/bot/stop   switch the bot on/off (POST, dashboard only)
    /api/coinbase/script            is the Coinbase order script running? (GET)
    /api/coinbase/script/start, /api/coinbase/script/stop
                                    switch that script on/off (POST, dashboard only)
Nothing here is simulated: if MT5 is not reachable the API says so.
"""
import json
import os
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import MetaTrader5 as mt5

try:
    import psutil
except ImportError:  # fall back to PowerShell if psutil is ever missing
    psutil = None

HERE = os.path.dirname(os.path.abspath(__file__))
WEB_DIR = os.path.join(HERE, "web")
BOT_DIR = os.path.dirname(HERE)
PORT = int(os.environ.get("HERMES_FEED_PORT", "8765"))
sys.path.insert(0, BOT_DIR)
import trade_journal  # noqa: E402
import htf_trend  # noqa: E402
import margin_gate  # noqa: E402
from gbrain import GBrain  # noqa: E402
import compound_targets  # noqa: E402
import hermes_settings  # noqa: E402
import crypto_mode  # noqa: E402
import forward_test  # noqa: E402
import currency_strength  # noqa: E402
import hmm_regime  # noqa: E402
import link_watch  # noqa: E402
import trade_role  # noqa: E402
import signal_board  # noqa: E402
import dollar_index  # noqa: E402
import market_map  # noqa: E402
import range_gate  # noqa: E402
import traffic_light  # noqa: E402
import trend_light  # noqa: E402
from compound_targets import compounding_targets, day_banked_from_deals, day_figures, whole_loss, whole_profit  # noqa: E402

BRAIN = GBrain()
JOURNAL_STATE = {"last_sync": None, "error": None, "new": 0}

WATCH = ["XAUUSD#", "GBPJPY#", "BRNUSD#", "WTIUSD#", "NDXUSD#", "SPXUSD#", "DJIUSD#", "EURUSD#", "GBPUSD#", "USDJPY#", "AUDUSD#", "CADCHF#", "EURCHF#", "GBPCHF#", "NZDCHF#", "USDCHF#", "SOLUSD", "BTCUSD", "ETHUSD", "BNBUSD", "BCHUSD"]
MAJORS = ["USD", "EUR", "GBP", "JPY", "AUD", "CAD", "CHF", "NZD"]
TF = {"M1": mt5.TIMEFRAME_M1, "M5": mt5.TIMEFRAME_M5, "M15": mt5.TIMEFRAME_M15,
      "H1": mt5.TIMEFRAME_H1, "H4": mt5.TIMEFRAME_H4, "D1": mt5.TIMEFRAME_D1}

LOCK = threading.Lock()          # the MT5 Python API is not thread-safe
STATE = {"connected": False, "error": None}
EQUITY_TRAIL = []                # live equity samples since the feed started
_strength_cache = {"t": 0, "data": None}
_VOL_CACHE = {"t": 0.0, "data": {}}
_HEALTH = {"body": None}
# Day-open and booked P/L do not need to be read on every dashboard poll.
# Reading them every 2 seconds was holding the MT5 lock and leaving charts behind.
_SLOW = {"day_open_t": 0.0, "day_open": {}, "bank_t": 0.0, "banked": 0.0, "closes": 0}
_CANDLE_CACHE = {}


_AUTH_TRIED = False
# terminal_running() spawns tasklist (~0.5-1s). Called on every request with LOCK held, it queued
# every page behind it (MARKET MAP chart waited 10+ s). Reuse the answer for a few seconds.
_TERM_SEEN = {"t": 0.0, "up": False}
TERM_CHECK_S = 5.0


def _terminal_up():
    from mt5_login import terminal_running

    now = time.time()
    if now - _TERM_SEEN["t"] > TERM_CHECK_S:
        _TERM_SEEN["up"] = bool(terminal_running())
        _TERM_SEEN["t"] = now
    return _TERM_SEEN["up"]


def ensure_mt5():
    """Attach for live data. Never opens MetaTrader. Start does that."""
    from mt5_login import attach

    info = mt5.terminal_info() if STATE["connected"] else None
    if info is not None and info.connected and info.trade_allowed and _terminal_up():
        return True
    if not _terminal_up():
        STATE["connected"] = False
        STATE["error"] = "MT5 is closed. Press Start to open it."
        return False
    ok = attach(require_trade=False)
    STATE["connected"] = bool(ok)
    if ok:
        info = mt5.terminal_info()
        if info is not None and not info.trade_allowed:
            STATE["error"] = "MT5 is logged in, but Algo Trading is off."
            return True
        STATE["error"] = None
        return True
    STATE["error"] = f"MT5 not authorized: {mt5.last_error()}"
    return False


def sym_name(base):
    """Map 'EURUSD' to the broker's real name (e.g. 'EURUSD#')."""
    for cand in (base + "#", base):
        info = mt5.symbol_info(cand)
        if info is not None:
            if not info.visible:
                mt5.symbol_select(cand, True)
            return cand
    return None


def _pos_margin(p):
    """Margin one open position holds (broker calculator), or None."""
    try:
        typ = mt5.ORDER_TYPE_BUY if p.type == 0 else mt5.ORDER_TYPE_SELL
        v = mt5.order_calc_margin(typ, p.symbol, p.volume, p.price_open)
        return None if v is None else round(float(v), 2)
    except Exception:
        return None


_KNOWN = set()
_LIVE_SNAP = {"body": None}


def _remember(symbol):
    if symbol in _KNOWN:
        return True
    info = mt5.symbol_info(symbol)
    if info is None:
        return False
    if not info.visible:
        mt5.symbol_select(symbol, True)
    _KNOWN.add(symbol)
    return True


def live():
    """Return the last snapshot. The background loop keeps it fresh, so the page does not wait on MT5."""
    snap = _LIVE_SNAP["body"]
    if snap is not None:
        return snap
    return _build_live()


def live_loop():
    while True:
        try:
            body = _build_live()
            if isinstance(body, dict) and not body.get("ok"):
                _LIVE_SNAP["body"] = body
        except Exception as exc:
            _LIVE_SNAP["body"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        time.sleep(0.25)


def _build_live():
    with LOCK:
        if not ensure_mt5():
            return {"ok": False, "error": STATE["error"]}
        acc = mt5.account_info()
        if acc is None:
            return {"ok": False, "error": f"No account info: {mt5.last_error()}"}
        account = {
            "login": acc.login, "server": acc.server, "currency": acc.currency,
            "balance": round(acc.balance, 2), "equity": round(acc.equity, 2),
            "profit": round(acc.profit, 2), "margin": round(acc.margin, 2),
            "free_margin": round(acc.margin_free, 2), "leverage": acc.leverage,
            "trade_allowed": bool(mt5.terminal_info().trade_allowed),
        }
        positions = []
        for p in mt5.positions_get() or []:
            pips = None
            sinfo = mt5.symbol_info(p.symbol)
            stick = mt5.symbol_info_tick(p.symbol)
            if sinfo is not None and sinfo.point:
                pip_sz = sinfo.point * (10 if sinfo.digits in (3, 5) else 1)
                move = (p.price_current - p.price_open) * (1 if p.type == 0 else -1)
                pips = round(move / pip_sz, 1)
            clock = stick.time if stick is not None else time.time()
            positions.append({
                "pips": pips,
                "ticket": p.ticket, "symbol": p.symbol,
                "type": "BUY" if p.type == 0 else "SELL", "volume": p.volume,
                "open": p.price_open, "current": p.price_current,
                "sl": p.sl, "tp": p.tp, "profit": round(p.profit + p.swap, 2), "swap": round(p.swap, 2),
                "margin": _pos_margin(p),
                "time": datetime.fromtimestamp(p.time).isoformat(),
                "age_sec": max(0, int(clock - p.time)),
            })
        account["pips"] = round(sum(x["pips"] for x in positions if x["pips"] is not None), 1)
        account["margin_level"] = round(acc.equity / acc.margin * 100.0, 1) if acc.margin and acc.margin > 0 else None
        account["margin_floor"] = margin_gate.MIN_LEVEL_AFTER_PCT
        account["margin_warn_level"] = margin_gate.LOW_LEVEL_WARN_PCT
        account["margin_gate_on"] = bool(margin_gate.MARGIN_GATE_ENABLED)
        now_ts = time.time()
        opens = _SLOW["day_open"]
        if now_ts - _SLOW["day_open_t"] > 60 or not opens:
            opens = {}
            for s in WATCH:
                d1 = mt5.copy_rates_from_pos(s, mt5.TIMEFRAME_D1, 0, 1)
                if d1 is not None and len(d1):
                    opens[s] = float(d1[0]["open"])
            dxy_d1 = dollar_index.bars(_dxy_rates(mt5.TIMEFRAME_D1, 1))
            if dxy_d1:
                opens[dollar_index.NAME] = dxy_d1[-1]["o"]
            _SLOW["day_open"] = opens
            _SLOW["day_open_t"] = now_ts
        prices = []
        for s in WATCH:
            if not _remember(s):
                continue
            tick = mt5.symbol_info_tick(s)
            if tick is None:
                continue
            day_open = opens.get(s)
            mid = (tick.bid + tick.ask) / 2
            chg = ((mid - day_open) / day_open * 100) if day_open else None
            age = max(0, int(now_ts - tick.time))
            prices.append({"symbol": s, "bid": tick.bid, "ask": tick.ask,
                           "day_change_pct": round(chg, 3) if chg is not None else None,
                           "crypto": crypto_mode.is_crypto(s),
                           "time": datetime.fromtimestamp(tick.time).isoformat(),
                           "age_sec": age})
        dxy = _dxy_tick()
        if dxy is not None:  # computed from six pairs; not tradable
            v, t = dxy
            day_open = opens.get(dollar_index.NAME)
            chg = ((v - day_open) / day_open * 100) if day_open else None
            prices.append({"symbol": dollar_index.NAME, "bid": round(v, 3), "ask": round(v, 3),
                           "day_change_pct": round(chg, 3) if chg is not None else None,
                           "crypto": False, "synthetic": True,
                           "time": datetime.fromtimestamp(t).isoformat(),
                           "age_sec": max(0, int(now_ts - t))})
        if now_ts - _SLOW["bank_t"] > 20:
            day_start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
            day_deals = mt5.history_deals_get(day_start, datetime.now() + timedelta(minutes=1)) or []
            figs = day_figures(
                day_deals,
                mt5.DEAL_ENTRY_OUT,
                getattr(mt5, "DEAL_ENTRY_INOUT", 2),
                getattr(mt5, "DEAL_ENTRY_OUT_BY", 3),
            )
            _SLOW["bank_t"] = now_ts
            _SLOW["banked"] = figs["day_banked"]
            _SLOW["closes"] = figs["day_closes"]
            _SLOW["day_profit"] = figs["day_profit"]
            _SLOW["day_loss"] = figs["day_loss"]
            _SLOW["day_won"] = figs["day_won"]
            _SLOW["day_lost"] = figs["day_lost"]
        else:
            figs = {
                "day_banked": _SLOW["banked"],
                "day_closes": _SLOW["closes"],
                "day_profit": _SLOW.get("day_profit", 0),
                "day_loss": _SLOW.get("day_loss", 0),
                "day_won": _SLOW.get("day_won", 0.0),
                "day_lost": _SLOW.get("day_lost", 0.0),
            }
        banked, closes = figs["day_banked"], figs["day_closes"]
        ceiling = compounding_targets(account["balance"])
        ceiling["day_banked"] = banked
        ceiling["day_closes"] = closes
        ceiling["day_profit"] = figs["day_profit"]
        ceiling["day_loss"] = figs["day_loss"]
        ceiling["day_won"] = figs["day_won"]    # real dollars and cents for the dashboard
        ceiling["day_lost"] = figs["day_lost"]
        ceiling["remaining"] = round(compound_targets.DAILY_CEILING_USD - banked, 2)
        ceiling["ceiling_hit"] = banked + 1e-9 >= compound_targets.DAILY_CEILING_USD
    now = datetime.now()
    EQUITY_TRAIL.append({"t": now.isoformat(timespec="seconds"),
                         "balance": account["balance"], "equity": account["equity"]})
    del EQUITY_TRAIL[:-720]
    # keep the file the bot + widget already use in sync with the real account
    try:
        with open(os.path.join(BOT_DIR, "latest_balance.json"), "w") as f:
            json.dump({"balance": account["balance"], "equity": account["equity"],
                       "login": account["login"], "server": account["server"],
                       "timestamp": now.isoformat()}, f, indent=2)
    except OSError:
        pass
    try:
        positions = trade_role.attach(
            positions, os.path.join(BOT_DIR, "trade_roles.json"), now=time.time(),
        )
    except Exception:
        pass
    body = {"ok": True, "time": now.isoformat(timespec="seconds"), "account": account,
            "positions": positions, "prices": prices, "equity_trail": EQUITY_TRAIL[-240:],
            "ceiling": ceiling}
    _LIVE_SNAP["body"] = body
    return body


def _dxy_rates(tf_const, n):
    """Rates for the six DXY pairs as {pair: [(t, o, h, l, c)]}. Call with LOCK held."""
    out = {}
    for pair in dollar_index.WEIGHTS:
        name = sym_name(pair)
        rates = mt5.copy_rates_from_pos(name, tf_const, 0, n) if name else None
        if rates is None or not len(rates):
            return {}
        out[pair] = [(int(r["time"]), float(r["open"]), float(r["high"]),
                      float(r["low"]), float(r["close"])) for r in rates]
    return out


def _dxy_tick():
    """Live DXY price from the six pairs' mid prices. Call with LOCK held."""
    px, newest = {}, 0
    for pair in dollar_index.WEIGHTS:
        name = sym_name(pair)
        t = mt5.symbol_info_tick(name) if name else None
        if t is None or not t.bid or not t.ask:
            return None
        px[pair] = (t.bid + t.ask) / 2
        newest = max(newest, int(t.time))
    v = dollar_index.value(px)
    return None if v is None else (v, newest)


MAP_SKIP = ("SOLUSD", "BTCUSD", "ETHUSD", "BNBUSD", "BCHUSD")   # crypto has its own desk


def _m15_zone(symbol, tick):
    """The bot's M15 ZONE check (range_gate.htf_zone) for this symbol right now. Never raises."""
    try:
        return range_gate.live_zone_read(mt5, symbol, None if tick is None else tick.bid,
                                         None if tick is None else tick.ask)
    except Exception as e:
        return {"ok": False, "zone": "NO DATA", "why": f"zone read failed: {e}"}


def _map_trades(symbol, t_from):
    """Every trade on `symbol` that is open or touched the chart window (bar times, server seconds):
    who (HERMES by magic, else MANUAL), side, entry/exit time and price, net result. Call under LOCK.
    Display only, read-only."""
    out = []
    try:
        far = datetime.fromtimestamp(t_from) - timedelta(days=3)
        deals = mt5.history_deals_get(far, datetime.now() + timedelta(days=2), group=symbol) or []
        legs = {}
        for dl in deals:
            if dl.symbol != symbol or dl.position_id == 0:
                continue
            legs.setdefault(dl.position_id, []).append(dl)
        open_ids = {}
        for p in mt5.positions_get(symbol=symbol) or []:
            open_ids[p.ticket] = p
        for pid, ls in legs.items():
            ins = [d for d in ls if d.entry == mt5.DEAL_ENTRY_IN]
            outs = [d for d in ls if d.entry != mt5.DEAL_ENTRY_IN]
            if not ins:
                continue
            e = ins[0]
            x = outs[-1] if outs and pid not in open_ids else None
            if max(e.time, x.time if x else time.time() * 2) < t_from:
                continue
            net = None
            if x is not None:
                net = round(sum(d.profit + d.swap + d.commission for d in ls), 2)
            p = open_ids.get(pid)
            out.append({"id": int(pid), "who": "HERMES" if e.magic in HERMES_MAGICS else "MANUAL",
                        "side": "BUY" if e.type == mt5.DEAL_TYPE_BUY else "SELL", "lots": float(e.volume),
                        "t0": int(e.time), "p0": float(e.price),
                        "t1": int(x.time) if x else None, "p1": float(x.price) if x else None,
                        "net": net if x else (round(p.profit + p.swap, 2) if p else None),
                        "open": x is None})
    except Exception as ex:  # display only: a broker hiccup never breaks the map
        print("map trades skipped:", ex)
    out.sort(key=lambda r: r["t0"])
    return out[-40:]


def market_map_state(symbol=None, tf="M15"):
    """MARKET MAP page: one structure read per watched symbol, ranked best first.
    With symbol: that symbol's read plus the drawing (swings, breaks, live order blocks) on timeframe tf
    (M5, M15, H1, H2, H4, D1, MN1), and the ladder: every timeframe's bias, flip level and strength."""
    if symbol:
        tf = tf if tf in market_map.TF_SECONDS else "M15"
        with LOCK:
            if not ensure_mt5():
                return {"ok": False, "error": STATE["error"]}
            info = mt5.symbol_info(symbol)
            if info is None:
                return {"ok": False, "error": f"Unknown symbol {symbol}"}
            if not info.visible:
                mt5.symbol_select(symbol, True)
            t = mt5.symbol_info_tick(symbol)
            bid = None if t is None else t.bid
            read, drawing = market_map.live_tf(mt5, symbol, tf, bid)
            read = dict(read)
            read["m15_zone"] = _m15_zone(symbol, t)
            ladder = market_map.live_ladder(mt5, symbol, bid)
            rates = mt5.copy_rates_from_pos(symbol, getattr(mt5, dict(
                (n, c) for n, c, _s, _k in market_map.TF_LADDER)[tf]), 0, 120)
            trades = [] if rates is None or not len(rates) else _map_trades(symbol, int(rates[0]["time"]))
        bars = [] if rates is None else [
            {"t": int(r["time"]), "o": float(r["open"]), "h": float(r["high"]),
             "l": float(r["low"]), "c": float(r["close"])} for r in rates]
        drawing = dict(drawing or {})
        drawing["trades"] = trades
        return {"ok": True, "symbol": symbol, "tf": tf, "read": read, "drawing": drawing, "ladder": ladder,
                "bars": bars, "digits": int(info.digits), "server_now": time.time()}
    rows = []
    with LOCK:
        if not ensure_mt5():
            return {"ok": False, "error": STATE["error"]}
        for sym in WATCH:
            if sym in MAP_SKIP:
                continue
            t = mt5.symbol_info_tick(sym)
            read, _ = market_map.live(mt5, sym, None if t is None else t.bid)
            read = dict(read)
            read["symbol"] = sym
            read["m15_zone"] = _m15_zone(sym, t)
            rows.append(read)
    rows.sort(key=lambda r: (bool(r.get("side")), r.get("score", 0)), reverse=True)
    return {"ok": True, "rows": rows, "rank_enabled": market_map.RANK_ENABLED,
            "against_factor": market_map.AGAINST_FACTOR, "server_now": time.time()}


def light_state(symbol):
    """Traffic light for one symbol: GREEN enter, YELLOW wait, RED no trade (traffic_light.py). Display only."""
    if not symbol:
        return {"ok": False, "error": "Pick a symbol."}
    sd = strength()  # takes LOCK itself, cached 5s
    with LOCK:
        if not ensure_mt5():
            return {"ok": False, "error": STATE["error"]}
        info = mt5.symbol_info(symbol)
        if info is None:
            return {"ok": False, "error": f"Unknown symbol {symbol}"}
        if not info.visible:
            mt5.symbol_select(symbol, True)
        out = traffic_light.live(mt5, symbol, sd, currency_strength, range_gate, market_map)
    out["server_now"] = time.time()
    return out


def trend_state(symbol):
    """Separate TREND traffic light for one symbol (trend_light.py). Display only."""
    if not symbol:
        return {"ok": False, "error": "Pick a symbol."}
    sd = strength()
    with LOCK:
        if not ensure_mt5():
            return {"ok": False, "error": STATE["error"]}
        info = mt5.symbol_info(symbol)
        if info is None:
            return {"ok": False, "error": f"Unknown symbol {symbol}"}
        if not info.visible:
            mt5.symbol_select(symbol, True)
        out = trend_light.live(mt5, symbol, sd, currency_strength, market_map)
    out["server_now"] = time.time()
    return out


def candles(symbol, tf, n):
    key = (symbol, tf, n)
    hit = _CANDLE_CACHE.get(key)
    if hit and time.time() - hit[0] < 2.5:
        return hit[1]
    if symbol == dollar_index.NAME:
        with LOCK:
            if not ensure_mt5():
                return {"ok": False, "error": STATE["error"]}
            packs = _dxy_rates(TF.get(tf, mt5.TIMEFRAME_M1), n)
        bars = dollar_index.bars(packs)
        if not bars:
            return {"ok": False, "error": "Not every DXY pair returned bars."}
        body = {"ok": True, "symbol": symbol, "tf": tf, "bars": bars, "synthetic": True}
        _CANDLE_CACHE[key] = (time.time(), body)
        return body
    with LOCK:
        if not ensure_mt5():
            return {"ok": False, "error": STATE["error"]}
        info = mt5.symbol_info(symbol)
        if info is None:
            return {"ok": False, "error": f"Unknown symbol {symbol}"}
        if not info.visible:
            mt5.symbol_select(symbol, True)
        rates = mt5.copy_rates_from_pos(symbol, TF.get(tf, mt5.TIMEFRAME_M1), 0, n)
    if rates is None:
        return {"ok": False, "error": f"No rates: {mt5.last_error()}"}
    body = {"ok": True, "symbol": symbol, "tf": tf, "bars": [
        {"t": int(r["time"]), "o": float(r["open"]), "h": float(r["high"]),
         "l": float(r["low"]), "c": float(r["close"])} for r in rates]}
    _CANDLE_CACHE[key] = (time.time(), body)
    return body



_REGIME = {"t": 0.0, "data": None}


def _chooser_line(view):
    """Dashboard words for one forex reading. Matches choose_forex, not the old skip list."""
    if not view or not view.get("regime"):
        return "No reading. The setup that is already here stays."
    if not view.get("ok"):
        return view.get("plan") or "Under 80% sure. The setup that is here stays."
    name = view.get("name") or "MARKET"
    regime = view.get("regime")
    if regime == "uptrend":
        return (f"{name}: a band-fade sell loses here, so it gives way to a pullback when one is present. "
                "A good or fast fade stays if it is the only payer.")
    if regime == "downtrend":
        return (f"{name}: a band-fade buy loses here, so it gives way to a pullback when one is present. "
                "A good or fast fade stays if it is the only payer.")
    return (f"{name}: a band fade loses in this market. A pullback is the strategy when one is here. "
            "A good or fast fade is not dropped if it is the only payer.")


def regime_board():
    """Live forex readings in the chooser's words. Cached. Does not place or close a trade."""
    cached = _REGIME["data"]
    if cached and time.time() - _REGIME["t"] < 20:
        return cached
    cfg = hmm_regime.settings()
    crypto_rule = (
        "Crypto chooser is off. Buys are not filtered by the reading."
        if not cfg.get("crypto_on") else
        "A confident breakout uses the dip. Other cells, and a reading under 80%, are skipped unless proven. "
        "A setup HERMES's own live closes prove pays (2 or more closed for a net profit), or a coin "
        "that has paid fast before, is kept even on an unsure reading, so a winner is not skipped "
        "for a different one. Nothing is kept in a confident downtrend."
    )
    model = hmm_regime.load_model("forex")
    rows = []
    error = None
    if model is None:
        error = "No forex model on disk."
    else:
        need = hmm_regime.bars_needed(model)
        symbols = [s for s in WATCH if not crypto_mode.is_crypto(s)]
        got = LOCK.acquire(timeout=3)
        packs = []
        if not got:
            error = "Feed is busy reading MT5."
        else:
            try:
                if not ensure_mt5():
                    error = STATE["error"] or "MT5 is not connected."
                else:
                    for sym in symbols:
                        try:
                            rates = mt5.copy_rates_from_pos(sym, mt5.TIMEFRAME_M15, 1, need)
                        except Exception:
                            rates = None
                        packs.append((sym, rates))
            finally:
                LOCK.release()
        if error is None:
            for sym, rates in packs:
                if rates is None or len(rates) < need:
                    rows.append({"symbol": sym, "name": "NO READING", "conf": None,
                                 "chooser": "Not enough closed 15-minute bars."})
                    continue
                reading = hmm_regime.read(
                    [float(r["high"]) for r in rates],
                    [float(r["low"]) for r in rates],
                    [float(r["close"]) for r in rates],
                    model,
                )
                view = hmm_regime.view("forex", reading, cfg["min_conf"])
                rows.append({
                    "symbol": sym,
                    "name": view.get("name"),
                    "conf": view.get("conf"),
                    "ok": view.get("ok"),
                    "regime": view.get("regime"),
                    "chooser": _chooser_line(view),
                })
    body = {
        "ok": error is None,
        "error": error,
        "forex_on": bool(cfg.get("forex_on")),
        "crypto_on": bool(cfg.get("crypto_on")),
        "min_conf": cfg.get("min_conf"),
        "crypto_rule": crypto_rule,
        "rows": rows,
    }
    if error is None:
        _REGIME.update(t=time.time(), data=body)
    return body


def strength():
    """The same meter HERMES uses as its first entry confirmation (currency_strength.py)."""
    cached = _strength_cache["data"]
    if cached and not cached.get("stale") and time.time() - _strength_cache["t"] < 5:
        return cached
    with LOCK:
        if not ensure_mt5():
            return {"ok": False, "error": STATE["error"]}
        data = dict(currency_strength.current(mt5, sym_name, force=True))
        if data.get("ok"):
            dxy = {}
            for label, tf, _move, fetch, _w in currency_strength.WINDOWS:
                packs = _dxy_rates(getattr(mt5, "TIMEFRAME_" + tf), fetch)
                dxy[label] = [b["c"] for b in dollar_index.bars(packs)]
            now_ts = time.time()
            if now_ts - _VOL_CACHE["t"] > 60:
                vols = {}
                for s in WATCH:
                    if currency_strength.pair_legs(s) is None:
                        continue
                    r = mt5.copy_rates_from_pos(s, mt5.TIMEFRAME_M15, 0, 16)
                    if r is not None and len(r) >= 15:
                        vols[s] = signal_board.atr_pct([x["high"] for x in r], [x["low"] for x in r],
                                                       [x["close"] for x in r])
                _VOL_CACHE.update(t=now_ts, data=vols)
    if not data.get("ok"):
        return {"ok": False, "error": "Not enough pairs returned bars for the strength meter."}
    row = dollar_index.meter_row(dxy)
    if row is not None:  # display only: no gate leg reads DXY
        data["currencies"] = sorted(list(data["currencies"]) + [row],
                                    key=lambda r: r["strength"], reverse=True)
    gate = []
    for s in WATCH:
        if currency_strength.pair_legs(s) is None:
            continue
        b_ok, b_why = currency_strength.verdict(s, "BUY", data)
        s_ok, s_why = currency_strength.verdict(s, "SELL", data)
        if b_ok:
            note = b_why
        elif s_ok:
            note = s_why
        elif b_why != s_why:
            note = f"BUY {b_why}; SELL {s_why}"
        else:
            note = b_why
        gate.append({"symbol": s, "buy": b_ok, "sell": s_ok, "note": note})
    data["gate"] = signal_board.rank_forex(gate, data, _VOL_CACHE["data"], time.time())
    data["server_now"] = time.time()
    data["min_gap"] = currency_strength.MIN_GAP
    _strength_cache.update(t=time.time(), data=data)
    return data


def _health_build():
    """One honest link status: MT5, price ticks, strength meter. Reattaches MT5 if it dropped."""
    got = LOCK.acquire(timeout=3)
    if not got:
        prev = _HEALTH["body"]
        if prev:
            return prev
        return {"ok": True, "level": "warn", "text": "Feed is busy reading MT5.", "reasons": [],
                "time": time.time()}
    try:
        connected = bool(ensure_mt5())
        trade_allowed = None
        tick_age = None
        meter_ok = None
        meter_age = None
        if connected:
            try:
                info = mt5.terminal_info()
                trade_allowed = None if info is None else bool(info.trade_allowed)
            except Exception:
                trade_allowed = None
            try:
                tick_age = currency_strength.tick_age(mt5, sym_name)
            except Exception:
                tick_age = None
            try:
                m = currency_strength.current(mt5, sym_name)
                meter_ok = bool(m.get("ok")) and not m.get("stale")
                meter_age = m.get("age_s")
            except Exception:
                meter_ok = False
    finally:
        LOCK.release()
    body = link_watch.assess(connected, trade_allowed, tick_age, meter_ok)
    # A stale meter on a closed market is normal; assess() already folded that in.
    body.update(ok=True, connected=connected, trade_allowed=trade_allowed,
                tick_age_s=None if tick_age is None else round(tick_age, 1),
                meter_age_s=meter_age, meter_ok=meter_ok,
                heals=currency_strength.heal_state().get("count", 0),
                heal_last=currency_strength.heal_state().get("last"),
                time=time.time())
    return body


def health_state():
    body = _HEALTH["body"]
    if body is None or time.time() - body.get("time", 0) > 30:
        body = _health_build()
        _HEALTH["body"] = body
    return body


def health_loop():
    while True:
        try:
            _HEALTH["body"] = _health_build()
        except Exception as exc:  # the watchdog must never die
            _HEALTH["body"] = {"ok": True, "level": "red", "reasons": [],
                               "text": f"Watchdog error: {type(exc).__name__}: {exc}",
                               "time": time.time()}
        time.sleep(5)


def balance_history(days):
    with LOCK:
        if not ensure_mt5():
            return {"ok": False, "error": STATE["error"]}
        acc = mt5.account_info()
        deals = mt5.history_deals_get(datetime.now() - timedelta(days=days),
                                      datetime.now() + timedelta(days=1)) or []
    # walk backwards from the real current balance so the curve ends on it exactly
    deltas = [(d.time, d.profit + d.commission + d.swap + getattr(d, "fee", 0.0))
              for d in deals if (d.profit or d.commission or d.swap)]
    deltas.sort()
    bal = acc.balance if acc else 0.0
    pts = [{"t": datetime.now().isoformat(timespec="seconds"), "balance": round(bal, 2)}]
    for t, delta in reversed(deltas):
        pts.append({"t": datetime.fromtimestamp(t).isoformat(timespec="seconds"),
                    "balance": round(bal, 2)})
        bal -= delta
    if deltas:
        pts.append({"t": datetime.fromtimestamp(deltas[0][0] - 1).isoformat(timespec="seconds"),
                    "balance": round(bal, 2)})
    pts.reverse()
    return {"ok": True, "days": days, "deals": len(deltas), "points": pts}


def journal_sync():
    """Pull newly closed positions from MT5 into the journal and teach GBrain."""
    with LOCK:
        if not ensure_mt5():
            JOURNAL_STATE["error"] = STATE["error"]
            return []
        # The journal and GBrain belong to the home account. Another chosen account
        # must not mix its trades into HERMES's history or learning.
        import accounts
        home = accounts.home_login()
        acc = mt5.account_info()
        if home and acc and acc.login != home:
            JOURNAL_STATE["error"] = f"journal paused: MT5 is on account {acc.login}, not home {home}"
            return []
        new = trade_journal.sync(mt5, BRAIN)
    JOURNAL_STATE.update(last_sync=datetime.now().isoformat(timespec="seconds"),
                         error=None, new=JOURNAL_STATE["new"] + len(new))
    for t in new:
        print(f"JOURNAL {t['source']:6} {t['symbol']} {t['side']} {t['profit']:+.2f} "
              f"({t['close_reason']}) pos {t['position']}", flush=True)
    return new


def journal_loop():
    while True:
        try:
            journal_sync()
        except Exception as e:  # keep syncing; report on the API
            JOURNAL_STATE["error"] = f"{type(e).__name__}: {e}"
        time.sleep(20)


def trades(limit=100):
    journal_sync()
    with LOCK:
        opened = trade_journal.open_positions(mt5) if ensure_mt5() else []
        for o in opened:
            if o.get("source") == "MANUAL":
                o["alert"] = link_watch.drawdown_alert(o.get("profit"))
                try:
                    m15, h1 = htf_trend.htf_for(mt5, o["symbol"])
                    o["htf"] = htf_trend.manual_warning(o["side"], m15, h1)
                except Exception as e:  # a failed read must never break the trades feed
                    o["htf"] = {"warn": False, "m15": None, "h1": None,
                                "text": f"trend unavailable: {e}"}
                try:
                    acct = mt5.account_info()
                    pm = margin_gate.position_margin(mt5, o)
                    o["margin"] = margin_gate.manual_margin_warning(pm, acct.balance, acct.equity, acct.margin)
                except Exception as e:  # a failed read must never break the trades feed
                    o["margin"] = {"warn": False, "share": None, "level": None,
                                   "text": f"margin unavailable: {e}"}
    closed = trade_journal.read_journal(limit)
    today = datetime.now().date().isoformat()
    summary = {}
    for t in trade_journal.read_journal():
        if t["closed_at"].startswith(today):
            s = summary.setdefault(t["source"], {"trades": 0, "net": 0.0, "wins": 0.0, "losses": 0.0})
            s["trades"] += 1
            p = float(t.get("profit") or 0)
            s["net"] = round(s["net"] + p, 2)
            if p > 0:
                s["wins"] = round(s["wins"] + p, 2)
            elif p < 0:
                s["losses"] = round(s["losses"] + p, 2)
            s["profit_usd"] = whole_profit(s["wins"])
            s["loss_usd"] = whole_loss(s["losses"])
            s["won_usd"] = s["wins"]              # real dollars and cents
            s["lost_usd"] = round(-s["losses"], 2)
    return {"ok": True, "open": opened, "trades": closed, "today": summary,
            "sync": JOURNAL_STATE}


def learning():
    m = BRAIN._load_memory()
    keep = ("total_trades", "wins", "losses", "win_rate", "avg_win", "avg_loss", "net_profit",
            "profit_factor", "insights", "by_source", "by_symbol", "by_side", "by_hour",
            "by_entry_type", "by_close_reason", "last_updated")
    return {"ok": True, **{k: m.get(k) for k in keep}, "progress": hermes_progress()}


def hermes_progress():
    """Closed HERMES trades only. Profit ratio is profit factor (gross wins / gross losses).
    The dashboard turns net into a percent of the live balance."""
    rows = [t for t in trade_journal.read_journal() if t.get("source") == "HERMES"]
    rows.sort(key=lambda r: r.get("closed_at") or "")
    wins, losses, curve, run = [], [], [], 0.0
    by_symbol = {}
    for t in rows:
        p = float(t.get("profit") or 0)
        (wins if p > 0 else losses).append(p)
        run += p
        curve.append({"t": t.get("closed_at"), "net": round(run, 2)})
        s = by_symbol.setdefault(t.get("symbol") or "?", {"trades": 0, "wins": 0, "net": 0.0})
        s["trades"] += 1
        s["wins"] += 1 if p > 0 else 0
        s["net"] = round(s["net"] + p, 2)
    gw, gl = sum(wins), sum(losses)
    n = len(rows)
    return {
        "source": "HERMES",
        "trades": n,
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": round(len(wins) / n, 4) if n else None,
        "gross_win": round(gw, 2),
        "gross_loss": round(gl, 2),
        "net": round(gw + gl, 2),
        "profit_usd": whole_profit(gw),
        "won_usd": round(gw, 2),
        "net_usd": int(round(gw + gl)),
        "profit_factor": round(gw / -gl, 2) if gl < 0 else None,
        "avg_win": round(gw / len(wins), 2) if wins else None,
        "avg_loss": round(gl / len(losses), 2) if losses else None,
        "by_symbol": by_symbol,
        "curve": curve[-80:],
    }


# ---------------------------------------------------------------- bot control
# The feed is the process that runs on its own, so it owns START/STOP. A bot it
# starts is its child, outside StarNet whenever the feed itself is.
BOT_SCRIPT = os.path.join(BOT_DIR, "hermes.py")
BOT_LOG = os.path.join(BOT_DIR, "bot_stdout.log")
BOT_FLAG = os.path.join(BOT_DIR, "bot_disabled.flag")   # sticky OFF switch
HERMES_MAGICS = list(range(234006, 234031)) + [235001] + list(range(241000, 241800))  # basket, speed, HERMES1 charts
BOT_LOCK = threading.Lock()
_BOT_PROCS = []
_SCAN = {"t": 0.0, "pids": frozenset()}  # pids last seen running hermes.py
CREATE_NO_WINDOW = 0x08000000


def _is_bot_cmdline(args):
    return any(os.path.basename(str(a)).lower() == "hermes.py" for a in args or [])


def _python_pids():
    """PIDs of python.exe / pythonw.exe. tasklist takes ~3s here; asking every
    process its name through psutil took 20-60s on this PC, so that route is out."""
    pids = set()
    # One hidden call (wildcard covers python.exe and pythonw.exe), with the
    # window forced to SW_HIDE as well as CREATE_NO_WINDOW so nothing can flash.
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0
    out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq python*", "/FO", "CSV", "/NH"],
                         capture_output=True, text=True, timeout=30,
                         creationflags=CREATE_NO_WINDOW, startupinfo=si).stdout
    for line in out.splitlines():
        parts = line.strip().strip('"').split('","')
        if len(parts) > 1 and parts[1].isdigit():
            pids.add(int(parts[1]))
    return pids


def _bot_proc(pid):
    """{pid, started} if pid is a live Python process running hermes.py (instant)."""
    try:
        p = psutil.Process(pid)
        if _is_bot_cmdline(p.cmdline()):
            return {"pid": pid, "started": datetime.fromtimestamp(p.create_time())
                    .isoformat(timespec="seconds")}
    except (psutil.NoSuchProcess, psutil.AccessDenied, ValueError, OSError):
        pass
    return None


def bot_scan():
    """Full scan (~3s). Runs in the background loop and before START/STOP."""
    found = [x for x in map(_bot_proc, _python_pids()) if x]
    _SCAN["pids"] = frozenset(x["pid"] for x in found)
    _SCAN["t"] = time.time()
    return found


def bot_pids(full=False):
    """Python processes running hermes.py (not the cmd.exe wrappers).
    Normal calls only re-check PIDs already known, so the dashboard never waits."""
    _BOT_PROCS[:] = [p for p in _BOT_PROCS if p.poll() is None]   # release exited children
    if psutil is None:
        ps = ("Get-CimInstance Win32_Process | Where-Object { $_.Name -like 'python*' -and "
              "$_.CommandLine -match '[\\\\ \"]hermes\\.py' } | ForEach-Object { $_.ProcessId }")
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", ps],
            capture_output=True, text=True, timeout=60,
            creationflags=CREATE_NO_WINDOW).stdout
        return [{"pid": int(x), "started": None} for x in out.split() if x.strip().isdigit()]
    if full or not _SCAN["t"]:
        return bot_scan()
    found = []
    for pid in set(_SCAN["pids"]) | {p.pid for p in _BOT_PROCS}:
        x = _bot_proc(pid)
        if x:
            found.append(x)
    return found


def bot_scan_loop():
    """Pick up a bot started outside the dashboard (restart_hermes.bat, logon task)."""
    while True:
        try:
            if psutil is not None:
                bot_scan()
                cb_scan()
        except Exception:
            pass
        time.sleep(60)   # was 15: fewer background process launches


def _log_tail(n=6):
    try:
        with open(BOT_LOG, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 4096))
            lines = f.read().decode("utf-8", "replace").splitlines()
        return [ln.strip() for ln in lines if ln.strip()][-n:]
    except OSError:
        return []


def _hermes_positions():
    with LOCK:
        if not ensure_mt5():
            return None
        return sum(1 for p in (mt5.positions_get() or []) if p.magic in HERMES_MAGICS)


def _position_split():
    """(hermes, other) counts. The bot also manages and counts a trade it did not open
    (magic 0) on its own symbols, toward its 5-trade cap, so the page shows both."""
    with LOCK:
        if not ensure_mt5():
            return None, None
        ps = mt5.positions_get() or []
        mine = sum(1 for p in ps if p.magic in HERMES_MAGICS)
        return mine, len(ps) - mine


def bot_status(message=None):
    pids = bot_pids()
    mine, other = _position_split()
    try:
        _book = int(hermes_settings.load().get("max_open_trades", 5))
    except Exception:
        _book = 3
    _mt5s = _mt5_keep_fields(bool(pids))
    return {"ok": True, "running": bool(pids), "pids": pids,
            "switched_off": os.path.exists(BOT_FLAG),
            "hermes_positions": mine,
            "other_positions": other,
            "open_positions": None if mine is None else mine + other,
            "max_open": _book,
            "mt5_keeping": _mt5s.get("keeping"),
            "mt5_terminal": _mt5s.get("terminal"),
            "mt5_window": _mt5s.get("window"),
            "log": _log_tail(), "message": message,
            "time": datetime.now().isoformat(timespec="seconds")}


def bot_start():
    with BOT_LOCK:
        if os.path.exists(BOT_FLAG):
            os.remove(BOT_FLAG)
        if bot_pids(full=True):
            return bot_status("HERMES was already running. No second copy started.")
        from mt5_login import authorize
        if not authorize(launch=True):
            return {"ok": False, "error": "MT5 did not open. HERMES was not started."}
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        base = 0x00000008 | 0x00000200          # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        log = open(BOT_LOG, "ab")
        log.write(f"\n==== START pressed on dashboard {datetime.now():%Y-%m-%d %H:%M:%S} ====\n".encode())
        log.flush()
        proc = None
        for flags in (base | 0x01000000, base):  # try CREATE_BREAKAWAY_FROM_JOB first
            try:
                proc = subprocess.Popen([sys.executable, "-u", BOT_SCRIPT], cwd=BOT_DIR, env=env,
                                        stdin=subprocess.DEVNULL, stdout=log,
                                        stderr=subprocess.STDOUT, creationflags=flags)
                break
            except OSError:
                continue
        log.close()
        if proc is None:
            return {"ok": False, "error": "Could not launch hermes.py"}
        _BOT_PROCS.append(proc)
        for _ in range(8):                      # a crash on boot shows up within seconds
            time.sleep(0.5)
            if proc.poll() is not None:
                tail = " | ".join(_log_tail(3))
                return {"ok": False, "error": f"HERMES exited on start (code {proc.returncode}). {tail}"}
        return bot_status(f"HERMES started (pid {proc.pid}).")


def bot_stop():
    with BOT_LOCK:
        # find the bot BEFORE raising the flag: the scan takes ~3s, and a bot that
        # sees the flag first would be gone and wrongly reported as "already stopped"
        pids = [p["pid"] for p in bot_pids(full=True)]
        with open(BOT_FLAG, "w", encoding="utf-8") as f:
            f.write(f"switched off from the dashboard at {datetime.now().isoformat(timespec='seconds')}\n")
        if not pids:
            return bot_status("HERMES was already stopped.")
        deadline = time.time() + 30           # let it finish its scan and exit by itself
        while time.time() < deadline and bot_pids():
            time.sleep(1)
        forced = []
        for p in bot_pids():                  # still there (older code, or stuck): end it
            try:
                if psutil is not None:
                    psutil.Process(p["pid"]).kill()
                else:
                    os.kill(p["pid"], 9)
                forced.append(p["pid"])
            except Exception:
                pass
        time.sleep(1)
        if bot_pids(full=True):
            return {"ok": False, "error": "HERMES did not stop. Try again, or run restart_hermes.bat."}
        how = f"force-stopped pid {', '.join(map(str, forced))}" if forced else "shut down cleanly"
        return bot_status(f"HERMES stopped ({how}). Open trades were not touched.")


CB_SCRIPT_NAME = "run_coinbase_live.py"
CB_LOG = os.path.join(BOT_DIR, "coinbase_live_stdout.log")
def python_exe():
    """Python on this PC. HERMES_PYTHON overrides it. No path from another machine."""
    override = os.environ.get("HERMES_PYTHON", "").strip().strip('"')
    if override and os.path.isfile(override):
        return override
    exe = getattr(sys, "executable", "") or ""
    if exe and os.path.isfile(exe) and os.path.basename(exe).lower() != "pythonw.exe":
        return exe
    local = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "Python", "Python312", "python.exe")
    if os.path.isfile(local):
        return local
    if exe and os.path.isfile(exe):
        return exe
    return "python"



CB_LOCK = threading.Lock()
_CB_SCAN = {"t": 0.0, "pids": frozenset()}
_CB_SCAN_LOCK = threading.Lock()


def _is_cb_script(args):
    """True only for the Coinbase order script. The feed and hermes.py never match."""
    for arg in args or []:
        if os.path.basename(str(arg)).lower() == "run_coinbase_live.py":
            return True
    return False


def _cb_proc(pid):
    if psutil is None:
        return None
    try:
        p = psutil.Process(pid)
        if _is_cb_script(p.cmdline()):
            return {"pid": pid, "started": datetime.fromtimestamp(p.create_time())
                    .isoformat(timespec="seconds")}
    except (psutil.NoSuchProcess, psutil.AccessDenied, ValueError, OSError):
        pass
    return None


def cb_scan():
    found = [x for x in map(_cb_proc, _python_pids()) if x]
    _CB_SCAN["pids"] = frozenset(x["pid"] for x in found)
    _CB_SCAN["t"] = time.time()
    return found


def cb_pids(full=False):
    """PIDs of run_coinbase_live.py only. Never the feed, never hermes.py."""
    fresh = time.time() - _CB_SCAN["t"] <= 5
    if not full and fresh:
        return [x for x in map(_cb_proc, _CB_SCAN["pids"]) if x]
    if not _CB_SCAN_LOCK.acquire(blocking=full):
        return [x for x in map(_cb_proc, _CB_SCAN["pids"]) if x]
    try:
        if not full and time.time() - _CB_SCAN["t"] <= 5:
            return [x for x in map(_cb_proc, _CB_SCAN["pids"]) if x]
        return cb_scan()
    finally:
        _CB_SCAN_LOCK.release()


def _cb_alive(pids):
    return [row for row in (_cb_proc(pid) for pid in pids) if row]


def coinbase_script_status(message=None):
    import coinbase_live
    pids = cb_pids()
    return {"ok": True, "running": bool(pids), "pids": pids,
            "switched_off": not coinbase_live.script_on(),
            "message": message,
            "time": datetime.now().isoformat(timespec="seconds")}


def _cb_python():
    return python_exe()


def coinbase_script_start():
    with CB_LOCK:
        import coinbase_live
        if not coinbase_live.set_script(True):
            return {"ok": False, "error": "Could not clear the Coinbase off switch."}
        if cb_pids(full=True):
            return coinbase_script_status("Coinbase script was already running. No second copy started.")
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        base = 0x00000008 | 0x00000200
        log = open(CB_LOG, "ab")
        log.write(f"\n==== START pressed on dashboard {datetime.now():%Y-%m-%d %H:%M:%S} ====\n".encode())
        log.flush()
        proc = None
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0
        script = os.path.join(BOT_DIR, CB_SCRIPT_NAME)
        for flags in (base | 0x01000000 | CREATE_NO_WINDOW, base | CREATE_NO_WINDOW, base):
            try:
                proc = subprocess.Popen(
                    [_cb_python(), "-u", script], cwd=BOT_DIR, env=env,
                    stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                    creationflags=flags, startupinfo=si)
                break
            except OSError:
                continue
        log.close()
        if proc is None:
            return {"ok": False, "error": "Could not launch the Coinbase script."}
        for _ in range(8):
            time.sleep(0.5)
            if proc.poll() is not None:
                return {"ok": False, "error": f"Coinbase script exited on start (code {proc.returncode})."}
        _CB_SCAN["pids"] = frozenset(set(_CB_SCAN["pids"]) | {proc.pid})
        _CB_SCAN["t"] = time.time()
        return coinbase_script_status(
            f"Coinbase script started (pid {proc.pid}). Live orders can place again.")


def coinbase_script_stop():
    """Stop the order script only. Does not sell coins and does not touch MT5."""
    with CB_LOCK:
        import coinbase_live
        pids = [p["pid"] for p in cb_pids(full=True)]
        flag_ok = coinbase_live.set_script(
            False,
            note=f"switched off from the dashboard at {datetime.now().isoformat(timespec='seconds')}\n")
        if not pids:
            msg = "Coinbase script was already stopped. No new orders."
            if not flag_ok:
                msg += " The off switch did not save, so logon may start it again."
            return coinbase_script_status(msg)
        for pid in pids:
            try:
                if psutil is not None:
                    psutil.Process(pid).terminate()
                else:
                    os.kill(pid, 15)
            except (OSError, ProcessLookupError):
                pass
            except Exception:
                pass
        deadline = time.time() + 8
        while time.time() < deadline and _cb_alive(pids):
            time.sleep(0.3)
        forced = []
        for row in _cb_alive(pids):
            try:
                if psutil is not None:
                    psutil.Process(row["pid"]).kill()
                else:
                    os.kill(row["pid"], 9)
                forced.append(row["pid"])
            except (OSError, ProcessLookupError):
                pass
        time.sleep(0.4)
        if cb_pids(full=True):
            return {"ok": False, "error": "Coinbase script did not stop. Try again."}
        how = f"force-stopped pid {', '.join(map(str, forced))}" if forced else "shut down cleanly"
        msg = f"Coinbase script stopped ({how}). Open coins were not sold. You can withdraw."
        if not flag_ok:
            msg += " The off switch did not save, so logon may start it again."
        _CB_SCAN["pids"] = frozenset()
        _CB_SCAN["t"] = time.time()
        return coinbase_script_status(msg)


def apply_settings(values):
    """Show the saved targets on the dashboard now. The bot picks all settings up on restart."""
    compound_targets.DAILY_CEILING_USD = values["daily_ceiling_usd"]
    compound_targets.COMPOUND_RATE = values["compound_rate"]
    compound_targets.BASKET_FLOOR_USD = values["basket_floor_usd"]
    compound_targets.TAKE_PROFIT_FLOOR_USD = values["take_profit_floor_usd"]


def settings_state(message=None):
    body = {"ok": True, **hermes_settings.describe(), "saved": os.path.exists(hermes_settings.SETTINGS_FILE)}
    try:
        import lot_cap
        body["lot_ceilings"] = {name: lot_cap.ceiling(name) for name in body.get("symbols", {})}
    except Exception:
        body["lot_ceilings"] = {}
    if message:
        body["message"] = message
    return body


def settings_save(raw):
    try:
        payload = json.loads(raw.decode("utf-8") or "{}")
    except ValueError:
        return {"ok": False, "error": "settings body was not valid JSON"}
    values = payload.get("values") if isinstance(payload, dict) else None
    ok, errors, saved = hermes_settings.save(values)
    if not ok:
        return {"ok": False, "error": "; ".join(errors), "errors": errors}
    apply_settings(saved)
    return settings_state("Saved. Restart HERMES to apply it to trading.")


def settings_reset():
    ok, errors, values = hermes_settings.reset()
    if not ok:
        return {"ok": False, "error": "; ".join(errors), "errors": errors}
    apply_settings(values)
    return settings_state("Defaults restored. Restart HERMES to apply them to trading.")


def _mt5_keep_fields(bot_running):
    try:
        import mt5_keep
        return mt5_keep.snapshot(bot_running)
    except Exception:
        return {"keeping": False, "terminal": None, "window": "unknown"}


def mt5_window(action):
    """Hide or show the MT5 window. Hiding does not stop trading or close a position."""
    import mt5_keep
    if action == "hide":
        n = mt5_keep.hide_windows()
        msg = "MT5 window hidden. HERMES keeps trading." if mt5_keep.terminal_running() else "MT5 is not running."
    else:
        n = mt5_keep.show_windows()
        msg = "MT5 window is back." if n else "MT5 window was not hidden."
    return {"ok": True, "windows": n, "message": msg}


def mt5_keep_loop():
    """While HERMES is running, a closed terminal comes back with no window."""
    import mt5_keep
    last = None
    while True:
        try:
            state = mt5_keep.tick(bool(bot_pids()))
            action = state.get("action")
            if action != last and action not in (None, "holding", "idle"):
                print(f"MT5 KEEP {action}", flush=True)
            last = action
        except Exception as exc:
            print("MT5 KEEP error", type(exc).__name__, flush=True)
        time.sleep(3)


def bot_restart():
    """Stop, then start, so saved settings load. Open trades are never touched."""
    stopped = bot_stop()
    if not stopped.get("ok"):
        return stopped
    return bot_start()


import speed_mode  # noqa: E402


def speed_state(message=None):
    """SPEED slider state. The running bot reads the flag file every pass, so no restart."""
    import pace
    try:
        _cfg = hermes_settings.load()
        _max_open = int(_cfg.get("max_open_trades", 5))
        _batch = int(_cfg.get("basket_size", 3))
        _scan = float(_cfg.get("scan_interval_s", 4))
        _cool = float(_cfg.get("entry_cooldown_s", 45))
    except Exception:
        _max_open, _batch, _scan, _cool = 5, 3, 4.0, 45.0
    _f = pace.FACTOR
    import pip_target
    import speed_target
    import currency_strength
    import quota
    import lot_cap
    return {"ok": True, "on": speed_mode.is_on(), "status": speed_mode.read_status(),
            "bot_running": bool(bot_pids()), "message": message,
            "quota": quota.read_status(),
            "config": {"target_pips": pip_target.TARGET_PIPS,
                       "tp_pips": pip_target.TARGET_PIPS,
                       "forex_tp_pips": pip_target.FOREX_TARGET_PIPS,
                       "speed_target_usd": speed_target.TARGET_USD,
                       "speed_gap": currency_strength.MIN_GAP,
                       "batch": _batch,
                       "max_open": _max_open,
                       "idle_fill": _batch <= 1,
                       "pace": _f,
                       "quota_usd": quota.QUOTA_USD,
                       "quota_window_min": int(quota.WINDOW_S // 60),
                       "quota_boost": quota.BEHIND_BOOST,
                       "lot_caps": {"forex": lot_cap.FOREX_MAX, "index": lot_cap.INDEX_MAX,
                                    "gold": lot_cap.GOLD_MAX},
                       "scan_s": round(max(pace.MIN_SLEEP_S, _scan / _f), 2),
                       "cooldown_s": round(_cool / _f, 1),
                       "idle_s": round(pace.IDLE_FILL_S / _f, 1),
                       "idle_normal_s": pace.IDLE_FILL_S},
            "time": datetime.now().isoformat(timespec="seconds")}


def crypto_state(message=None):
    """CRYPTO switch. The running bot reads the flag file every pass, so no restart."""
    status = crypto_mode.read_status()
    return {"ok": True, "on": crypto_mode.is_on(), "symbol": crypto_mode.SYMBOL,
            "symbols": list(crypto_mode.BOOK),
            "status": status, "bot_running": bool(bot_pids()), "message": message,
            "config": {"max_lot": crypto_mode.MAX_LOT, "min_bar": crypto_mode.MIN_BAR},
            "time": datetime.now().isoformat(timespec="seconds")}


def crypto_set(raw):
    try:
        want = json.loads(raw.decode("utf-8") or "{}").get("on")
    except (ValueError, AttributeError):
        return {"ok": False, "error": "crypto body was not valid JSON"}
    if not isinstance(want, bool):
        return {"ok": False, "error": "send {\"on\": true} or {\"on\": false}"}
    crypto_mode.set_on(want)
    names = ", ".join(crypto_mode.BOOK)
    return crypto_state(
        f"CRYPTO on. A small lot may use free margin on {names}. BTC stays out if it cannot fit."
        if want else "CRYPTO off. No new crypto orders."
    )


import gold_snipe  # noqa: E402


def gold_snipe_state(message=None):
    """GOLD SNIPE switch. The running bot reads the flag file every pass, so no restart."""
    try:
        _reach = float(hermes_settings.load().get("gold_tp_reach_max_atr", 2.5))
    except (TypeError, ValueError):
        _reach = 2.5
    return {"ok": True, "on": gold_snipe.is_on(), "status": gold_snipe.read_status(),
            "bot_loaded": gold_snipe.loaded_by(bot_pids()),
            "bot_running": bool(bot_pids()), "message": message,
            "config": {"bar_usd": gold_snipe.SNIPE["bar_usd"],
                       "window_min": gold_snipe.SNIPE["window_min"],
                       "fast_s": gold_snipe.SNIPE["fast_s"],
                       "reach_max_atr": _reach,
                       "gold_only": True},
            "time": datetime.now().isoformat(timespec="seconds")}


def gold_snipe_set(raw):
    try:
        want = json.loads(raw.decode("utf-8") or "{}").get("on")
    except (ValueError, AttributeError):
        return {"ok": False, "error": "goldsnipe body was not valid JSON"}
    if not isinstance(want, bool):
        return {"ok": False, "error": "send {\"on\": true} or {\"on\": false}"}
    gold_snipe.set_on(want)
    return gold_snipe_state(
        "GOLD SNIPE on. Only gold opens. A gold entry is sent only when its target is within the fast-target "
        "reach (M1 ATR), and a gold leg under 10 minutes old that is $5.10+ green is booked at once, profit only."
        if want else "GOLD SNIPE off. Every tradable symbol opens again, and gold enters without the fast-target gate."
    )


def forward_refresh():
    """Mark every open paper trade from the live tick with the live exits. Never sends an order."""
    trades = forward_test.open_trades()
    if not trades:
        return None
    closed = []
    with LOCK:
        if not ensure_mt5():
            return None
        account = mt5.account_info()
        ticks = {t.get("symbol"): mt5.symbol_info_tick(t.get("symbol")) for t in trades}
    balance = account.balance if account else None
    for symbol, tick in ticks.items():
        if tick is None:
            continue
        row = forward_test.mark(symbol, tick.bid, tick.ask, balance=balance)
        if row:
            closed.append(row)
    return closed or None


def forward_state(message=None):
    """Paper forward-test book. The bot reads the flag every pass, so no restart."""
    try:
        forward_refresh()
    except Exception:
        pass
    return forward_test.public_state(
        message=message,
        bot_running=bool(bot_pids()),
        speed_on=speed_mode.is_on(),
    )


def forward_set(raw):
    try:
        want = json.loads(raw.decode("utf-8") or "{}").get("on")
    except (ValueError, AttributeError):
        return {"ok": False, "error": "forward body was not valid JSON"}
    if not isinstance(want, bool):
        return {"ok": False, "error": "send {\"on\": true} or {\"on\": false}"}
    forward_test.set_on(want)
    return forward_state("FORWARD on. Paper only, live exits. No broker order." if want
                         else "FORWARD off. No new paper entries.")


def speed_set(raw):
    try:
        want = json.loads(raw.decode("utf-8") or "{}").get("on")
    except (ValueError, AttributeError):
        return {"ok": False, "error": "speed body was not valid JSON"}
    if not isinstance(want, bool):
        return {"ok": False, "error": "send {\"on\": true} or {\"on\": false}"}
    speed_mode.set_on(want)
    return speed_state("SPEED on. 20+ meter gap, range gate and H1+H4 structure off, minimum lot, $0.82 take-profit, 5x clock. "
                       "Setups ranked by expected $/min; entry checks 2x more often while under $15 banked in 15 minutes." if want
                       else "SPEED off. HERMES runs its normal rules: 100 pip forex target (50 on gold and oil), every gate on.")


import hmac  # noqa: E402
import secrets  # noqa: E402

ACCESS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "access_token.txt")


def access_token():
    """Secret that unlocks the dashboard when it is opened through the public tunnel."""
    try:
        with open(ACCESS_FILE, encoding="utf-8") as f:
            t = f.read().strip()
        if len(t) >= 24:
            return t
    except OSError:
        pass
    t = secrets.token_urlsafe(32)
    with open(ACCESS_FILE, "w", encoding="utf-8") as f:
        f.write(t)
    return t


def _same_secret(a, b):
    return bool(a) and hmac.compare_digest(str(a).encode(), str(b).encode())


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=WEB_DIR, **kw)

    def log_message(self, *a):
        pass

    def end_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        super().end_headers()

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.end_headers()

    def _send_json(self, body, code=200):
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _same_origin(self):
        """Only the dashboard served by this feed may switch the bot (no other website)."""
        origin = self.headers.get("Origin")
        if not origin:
            return True   # not a browser page (e.g. a local script)
        return urlparse(origin).netloc.lower() == (self.headers.get("Host") or "").lower()

    def _from_this_pc(self):
        """Account changes carry passwords and keys: only a page or script on the HERMES PC.
        Not the LAN, not the public tunnel (it connects from 127.0.0.1 but adds a header),
        and the Host must be localhost so a rebinding website cannot pass as this page."""
        if self.headers.get("Cf-Connecting-Ip") or self.headers.get("X-Forwarded-For"):
            return False
        ip = str(self.client_address[0])
        if ip not in ("127.0.0.1", "::1") and not ip.startswith("::ffff:127."):
            return False
        host = urlparse("//" + (self.headers.get("Host") or "")).hostname or ""
        return host.lower() in ("localhost", "127.0.0.1", "::1")

    def _remote_blocked(self):
        """True when the request came through the public tunnel without the access key.
        Home and LAN requests carry no tunnel header and are not gated."""
        if not (self.headers.get("Cf-Connecting-Ip") or self.headers.get("X-Forwarded-For")):
            return False
        token = access_token()
        u = urlparse(self.path)
        given = (parse_qs(u.query).get("key") or [""])[0]
        if _same_secret(given, token):
            self.send_response(302)
            self.send_header("Set-Cookie", f"hermes_key={token}; Path=/; HttpOnly; Secure; "
                                           "SameSite=Lax; Max-Age=2592000")
            self.send_header("Location", u.path or "/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return True
        have = ""
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "hermes_key":
                have = v
        if _same_secret(have, token) or _same_secret(self.headers.get("X-Hermes-Key"), token):
            return False
        raw = b"HERMES: access key required. Open the full private link."
        self.send_response(401)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)
        return True

    def do_POST(self):
        if self._remote_blocked():
            return
        u = urlparse(self.path)
        if u.path not in ("/api/bot/start", "/api/bot/stop", "/api/bot/restart",
                          "/api/settings", "/api/settings/reset", "/api/speed", "/api/crypto", "/api/goldsnipe",
                          "/api/forward", "/api/coinbase/script/start", "/api/coinbase/script/stop",
                          "/api/coinbase/close", "/api/coinbase/close_profitable",
                          "/api/forex/close", "/api/forex/close_profitable",
                          "/api/accounts/save", "/api/accounts/use", "/api/accounts/remove",
                          "/api/mt5/hide", "/api/mt5/show"):
            return self._send_json({"ok": False, "error": "unknown endpoint"}, 404)
        if not self._same_origin():
            return self._send_json({"ok": False, "error": "bot control only from the HERMES dashboard"}, 403)
        if u.path.startswith("/api/accounts/") and not self._from_this_pc():
            return self._send_json({"ok": False, "error": "Accounts can only be changed on the HERMES PC "
                                    "(open http://localhost:%d there)." % PORT}, 403)
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(min(length, 65536)) if length else b""
        try:
            if u.path == "/api/accounts/save":
                body = accounts_save(raw)
            elif u.path == "/api/accounts/use":
                body = accounts_use(raw)
            elif u.path == "/api/accounts/remove":
                body = accounts_remove(raw)
            elif u.path == "/api/crypto":
                body = crypto_set(raw)
            elif u.path == "/api/goldsnipe":
                body = gold_snipe_set(raw)
            elif u.path == "/api/forward":
                body = forward_set(raw)
            elif u.path == "/api/speed":
                body = speed_set(raw)
            elif u.path == "/api/settings":
                body = settings_save(raw)
            elif u.path == "/api/settings/reset":
                body = settings_reset()
            elif u.path == "/api/mt5/hide":
                body = mt5_window("hide")
            elif u.path == "/api/mt5/show":
                body = mt5_window("show")
            elif u.path == "/api/bot/restart":
                body = bot_restart()
            elif u.path == "/api/coinbase/script/start":
                body = coinbase_script_start()
            elif u.path == "/api/coinbase/script/stop":
                body = coinbase_script_stop()
            elif u.path.startswith("/api/coinbase/close") or u.path.startswith("/api/forex/close"):
                body = manual_close_run(u.path, raw)
            else:
                body = bot_start() if u.path.endswith("/start") else bot_stop()
            print(f"{u.path.strip('/').upper()} -> {body.get('message') or body.get('error')}", flush=True)
        except Exception as e:
            body = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        self._send_json(body)

    def do_GET(self):
        if self._remote_blocked():
            return
        u = urlparse(self.path)
        if not u.path.startswith("/api/"):
            return super().do_GET()
        q = parse_qs(u.query)
        try:
            if u.path == "/api/live":
                body = live()
            elif u.path == "/api/candles":
                body = candles(q.get("symbol", ["XAUUSD#"])[0], q.get("tf", ["M1"])[0],
                               max(10, min(500, int(q.get("n", ["120"])[0]))))
            elif u.path == "/api/regime":
                body = regime_board()
            elif u.path == "/api/strength":
                body = strength()
            elif u.path == "/api/health":
                body = health_state()
            elif u.path == "/api/balance_history":
                body = balance_history(max(1, min(365, int(q.get("days", ["30"])[0]))))
            elif u.path == "/api/trades":
                body = trades()
            elif u.path == "/api/learning":
                body = learning()
            elif u.path == "/api/bot":
                body = bot_status()
            elif u.path == "/api/accounts":
                body = accounts_state(self._from_this_pc())
            elif u.path == "/api/phone":
                body = phone_link_state(self._from_this_pc())
            elif u.path == "/api/settings":
                body = settings_state()
            elif u.path == "/api/speed":
                body = speed_state()
            elif u.path == "/api/crypto":
                body = crypto_state()
            elif u.path == "/api/goldsnipe":
                body = gold_snipe_state()
            elif u.path == "/api/map":
                _ms = q.get("symbol", [""])[0].strip()
                body = market_map_state(_ms or None, q.get("tf", ["M15"])[0].strip().upper() or "M15")
            elif u.path == "/api/forward":
                body = forward_state()
            elif u.path == "/api/light":
                body = light_state(q.get("symbol", [""])[0].strip())
            elif u.path == "/api/trend":
                body = trend_state(q.get("symbol", [""])[0].strip())
            elif u.path == "/api/coinbase/script":
                body = coinbase_script_status()
            elif u.path == "/api/coinbase":
                import coinbase_client
                body = coinbase_client.balances()
            elif u.path == "/api/coinbase/prices":
                import coinbase_client
                body = coinbase_client.prices()
            elif u.path == "/api/coinbase/engine":
                import coinbase_engine
                import coinbase_live
                body = coinbase_live.snapshot() if coinbase_live.enabled() else coinbase_engine.snapshot()
                if coinbase_live.enabled():
                    import manual_close
                    body = manual_close.hide_closed(body)
            elif u.path == "/api/coinbase/market":
                import coinbase_engine
                import coinbase_live
                give = coinbase_live.LIVE_RUNNER_GIVE if coinbase_live.enabled() else None
                body = coinbase_engine.market_view(runner_give=give)
                if body.get("ok"):
                    body["board"] = signal_board.crypto_board(body.get("coins") or [], time.time())
                    body["server_now"] = time.time()
            elif u.path == "/api/coinbase/map5":
                # CRYPTO MARKET MAP: 5m signal board (crypto_signal5.py). Display only, places no orders.
                import crypto_signal5
                body = crypto_signal5.board()
            elif u.path == "/api/coinbase/map5/candles":
                # Closed 5m candles + EMA20/50 for the MARKET MAP chart. Read only.
                import crypto_signal5
                body = crypto_signal5.chart(q.get("coin", ["BTC"])[0], int(q.get("n", ["120"])[0]))
            elif u.path == "/api/coinbase/chart":
                import coinbase_engine
                coin = "".join(ch for ch in q.get("coin", ["BTC"])[0].upper() if ch.isalnum())[:12] or "BTC"
                body = coinbase_engine.chart_data(coin, q.get("tf", ["FIVE_MINUTE"])[0],
                                                  int(q.get("n", ["120"])[0]))
            else:
                body = {"ok": False, "error": "unknown endpoint"}
        except Exception as e:  # report, never crash the server
            body = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        self._send_json(body)


def manual_close_run(path, raw):
    """Dashboard close buttons. Coinbase sells at market; forex closes on MT5 under the MT5 lock."""
    import manual_close
    try:
        data = json.loads(raw or b"{}")
    except ValueError:
        return {"ok": False, "error": "bad request"}
    profitable = path.endswith("_profitable")
    if path.startswith("/api/forex"):
        with LOCK:
            if not ensure_mt5():
                return {"ok": False, "error": STATE["error"] or "MT5 is not connected"}
            return manual_close.forex_close(mt5, data.get("tickets") or [], profitable)
    return manual_close.coinbase_close(data.get("coins") or [], profitable)


# ---------- BROKER ACCOUNTS (Settings page) ----------
def _cb_book_coins():
    try:
        import coinbase_live
        return [p.get("coin") for p in coinbase_live.load().get("positions") or []]
    except Exception:
        return []


def accounts_state(local, message=None):
    import accounts
    import mt5_login
    body = accounts.public_view()
    live_login = None
    if STATE["connected"]:
        with LOCK:
            acc = mt5.account_info()
            live_login = acc.login if acc else None
    built = mt5_login.builtin_credentials()
    body.update(ok=True, can_edit=bool(local), message=message,
                mt5_live_login=live_login,
                mt5_builtin={"login": built.get("login"), "server": built.get("server")},
                bot_running=bool(bot_pids()), cb_running=bool(cb_pids()),
                cb_book=_cb_book_coins())
    return body


def _reset_account_caches():
    EQUITY_TRAIL.clear()
    _SLOW.update(day_open_t=0.0, day_open={}, bank_t=0.0, banked=0.0, closes=0)


def accounts_save(raw):
    import accounts
    data = json.loads(raw or b"{}")
    kind = data.get("kind")
    if kind == "mt5":
        accounts.add_mt5(data.get("label"), data.get("login"), data.get("server"),
                         data.get("password") or None, data.get("broker"), data.get("terminal"))
        return accounts_state(True, "MT5 account saved. Press USE to switch HERMES to it.")
    if kind == "coinbase":
        import coinbase_client
        wallets = coinbase_client.verify_key((data.get("key_name") or "").strip(), data.get("private_key"))
        accounts.add_coinbase(data.get("label"), data.get("key_name"), data.get("private_key"))
        return accounts_state(True, f"Coinbase key works ({wallets} wallets) and is saved. Press USE to switch.")
    return {"ok": False, "error": "unknown account type"}


def _mt5_switch(creds):
    from mt5_login import login_to
    with LOCK:
        mt5.shutdown()
        STATE["connected"] = False
        if not mt5.initialize(timeout=8000):
            return False, f"could not attach to MT5 {mt5.last_error()}"
        if login_to(creds):
            STATE.update(connected=True, error=None)
            return True, ""
        return False, f"MT5 refused the login {mt5.last_error()}"


def accounts_use(raw):
    import accounts
    data = json.loads(raw or b"{}")
    kind, pid = data.get("kind"), data.get("id") or None
    if kind == "mt5":
        import mt5_login
        if bot_pids(full=True):
            return {"ok": False, "error": "Stop HERMES first. Switching the MT5 account under a running bot is refused."}
        if pid:
            prof = accounts.get("mt5", pid)
            if not prof:
                return {"ok": False, "error": "No such saved account"}
            creds = accounts.mt5_creds(prof)
            if prof.get("password") and not creds["password"]:
                return {"ok": False, "error": "This password was saved on another PC or Windows user. Remove it and add it again here."}
        else:
            creds = mt5_login.builtin_credentials()
        if not creds.get("login") or not creds.get("server"):
            return {"ok": False, "error": "That account has no login or server"}
        prev = mt5_login.load_credentials()
        if not _terminal_up():
            accounts.set_active("mt5", pid)
            _reset_account_caches()
            return accounts_state(True, f"MT5 is closed. START will open it on account {creds['login']}.")
        ok, err = _mt5_switch(creds)
        if not ok:
            if prev.get("login") and prev.get("server"):
                _mt5_switch(prev)          # put the terminal back on the account it was on
            return {"ok": False, "error": err}
        accounts.set_active("mt5", pid)
        _reset_account_caches()
        return accounts_state(True, f"MT5 is now on account {creds['login']} ({creds['server']}). Press START when ready.")
    if kind == "coinbase":
        if cb_pids(full=True):
            return {"ok": False, "error": "Stop the Coinbase script first."}
        held = [c for c in _cb_book_coins() if c]
        if held:
            return {"ok": False, "error": "The Coinbase book still holds " + ", ".join(held)
                    + ". Switch once it is empty, so those coins are never managed on the wrong account."}
        import coinbase_client
        if pid:
            prof = accounts.get("coinbase", pid)
            if not prof:
                return {"ok": False, "error": "No such saved account"}
            name, text = accounts.coinbase_creds(prof)
            if not text:
                return {"ok": False, "error": "This key was saved on another PC or Windows user. Remove it and add it again here."}
            coinbase_client.verify_key(name, text)
        accounts.set_active("coinbase", pid)
        coinbase_client._CACHE["at"] = 0.0
        return accounts_state(True, "Coinbase account switched.")
    return {"ok": False, "error": "unknown account type"}


def accounts_remove(raw):
    import accounts
    data = json.loads(raw or b"{}")
    accounts.remove(data.get("kind"), data.get("id"))
    return accounts_state(True, "Account removed.")


PHONE_LINK_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "phone_link.txt")


def phone_link_state(local):
    """Public phone link. The key is returned only to a page on the HERMES PC."""
    link = ""
    try:
        with open(PHONE_LINK_FILE, encoding="utf-8") as handle:
            link = handle.read().strip().split()[0]
    except OSError:
        link = ""
    ready = link.startswith("https://")
    out = {"ok": True, "local": bool(local), "ready": ready}
    if local and ready:
        out["url"] = link
        out["host"] = urlparse(link).hostname or ""
    return out


def lan_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "127.0.0.1"


if __name__ == "__main__":
    print("HERMES live feed")
    apply_settings(hermes_settings.load())
    print("MT5:", "connected" if ensure_mt5() else STATE["error"])
    threading.Thread(target=journal_loop, daemon=True).start()
    threading.Thread(target=bot_scan_loop, daemon=True).start()
    threading.Thread(target=live_loop, daemon=True).start()
    threading.Thread(target=health_loop, daemon=True).start()
    threading.Thread(target=mt5_keep_loop, daemon=True).start()
    try:
        import coinbase_live
        if coinbase_live.enabled():
            # Orders stay with the scheduled live loop. A second loop here
            # only fights the lock and can freeze the book.
            print("Coinbase live book: served only. Orders stay with the scheduler.")
        else:
            import coinbase_engine
            threading.Thread(target=coinbase_engine.engine_loop, daemon=True).start()
    except Exception as exc:
        print("Coinbase paper engine not started:", exc)
    print(f"Dashboard on this PC : http://localhost:{PORT}")
    print(f"Dashboard on iPhone  : http://{lan_ip()}:{PORT}  (same Wi-Fi)")
    # Default listen backlog is 5; the page opens ~12 calls at load, so extras were refused outright.
    ThreadingHTTPServer.request_queue_size = 64
    ThreadingHTTPServer.daemon_threads = True
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
