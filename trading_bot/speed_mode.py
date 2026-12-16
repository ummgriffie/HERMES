"""SPEED mode: an alternate, self-contained M1 scalper for HERMES.

When the flag file says ON, hermes.py hands every loop pass to cycle() and skips
its normal logic, so none of hermes_settings.json is used. When OFF, hermes.py
runs exactly as before. This module has its own constants (SPEED below).

Rules:
  * Every trade carries a broker take-profit exactly tp_pips (6) from the fill, so it
    closes in profit the moment price gets there. There is no stop loss, matching
    the standing rule that HERMES never closes red.
  * Max 5 open at once. The moment one closes, the next pass opens another.
  * Any broker symbol with full trading is a candidate; spread, lot size and
    margin gates decide which ones are actually allowed.
  * Lot is derived per symbol so a take-profit win is worth about the per-trade target
    ($0.60, or 1% of balance once the balance is over $60).
  * Margin protection: capped margin share, a margin-level floor, a floating-loss
    pause, and at most 2 legs on one side of the same currency.

mt5 is passed in, so this file imports nothing from MetaTrader5 and can be tested
with a fake.
"""
import json
import os
import time
from datetime import datetime

import crypto_mode
import currency_strength
import williams_r
import range_gate
import structure_side  # H1+H4 swing structure side filter (2026-12-01)
import lot_cap  # max lot: forex 0.03, indices 0.10, gold 0.02 (2026-12-07)
import quota  # rank setups by expected dollars per minute (2026-12-07)
import index_floor  # which symbols are indices (2026-12-04)
import index_guard  # index trend vote and loss stop on entry (2026-12-10)
import htf_trend  # H1 trend read for the index vote

HERE = os.path.dirname(os.path.abspath(__file__))
FLAG_FILE = os.path.join(HERE, "speed_mode.json")
STATUS_FILE = os.path.join(HERE, "speed_status.json")

SPEED = {
    "tp_pips": 10.0,            # take-profit distance from the fill (10 pips, the Commander's manual-trade bank)
    "max_open": 5,              # open SPEED trades at once
    "target_usd": 1.00,         # profit wanted from one take-profit win (10 pips at 0.01 lot on a forex pair)
    "target_pct_balance": 0.01, # target grows to 1% of balance once above $60
    "max_target_mult": 2.5,     # skip a symbol whose smallest lot pays more than this x target
    "spread_frac": 0.12,        # spread may be at most this share of the 10 pips (1.2 pips, same cap as before)
    "margin_cap_equity": 0.40,  # open margin may not pass this share of equity
    "min_margin_level": 500.0,  # margin level % that must remain after an entry
    "float_loss_pause_pct": 0.06,  # no new entries while floating loss passes this share of balance
    "per_ccy_max": 2,           # legs on the same side of one currency
    "min_atr_pips": 3.0,        # M1 ATR must be wide enough to reach the take-profit
    "ema_fast": 8,
    "ema_slow": 21,
    "atr_period": 14,
    "stretch_atr": 1.2,         # no chase when price is this many ATR away from the fast EMA
    "risk_atr_mult": 15.0,      # a normal adverse swing is taken as this many M1 ATRs
    "risk_pct_balance": 0.10,   # skip a symbol when that swing would cost more than this share of balance
    "bars": 60,
    "magic": 235001,
    "comment": "HERMES_SPEED",
    "cycle_s": 0.5,             # was 2.0: rest between passes cut 4x
    "scan_budget_s": 2.0,       # was 1.5: more symbols read per pass (about 1.9x symbols per second overall)
    "universe_refresh_s": 60.0,
    "tick_max_age_s": 45,
    "reentry": True,            # a symbol that just closed in profit is re-scanned first, same pass
    "lev_enabled": True,        # grow the lot on a 1:1000 account while risk and margin caps still pass
    "lev_max_mult": 5,          # never more than this multiple of the base lot
    "reentry_window_s": 120.0,  # how long a profitable close keeps its symbol on the hot list
}


# ---------------------------------------------------------------- flag file
def is_on():
    try:
        with open(FLAG_FILE, "r", encoding="utf-8") as f:
            return bool(json.load(f).get("on"))
    except (OSError, ValueError, AttributeError):
        return False


def set_on(on, path=None):
    path = path or FLAG_FILE
    body = {"on": bool(on), "changed": datetime.now().isoformat(timespec="seconds")}
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(body, f)
    os.replace(tmp, path)
    return body


def read_status():
    try:
        with open(STATUS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _write_status(state, extra):
    body = {
        "updated": datetime.now().isoformat(timespec="seconds"),
        "open": state.get("open_count", 0),
        "max_open": SPEED["max_open"],
        "opened_total": state.get("opened_total", 0),
        "closed_total": state.get("closed_total", 0),
        "banked": round(state.get("banked", 0.0), 2),
        "universe": len(state.get("universe", [])),
        "note": state.get("note", ""),
    }
    body.update(extra or {})
    try:
        tmp = STATUS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(body, f)
        os.replace(tmp, STATUS_FILE)
    except OSError:
        pass


# ---------------------------------------------------------------- pure maths
def pip_size(info):
    if info is None or not info.point:
        return None
    return info.point * (10 if info.digits in (3, 5) else 1)


def target_usd(balance):
    return max(SPEED["target_usd"], round(float(balance or 0.0) * SPEED["target_pct_balance"], 2))


def usd_per_lot_for_tp(info):
    """Dollars one lot earns over the take-profit distance. None if unknown."""
    pip = pip_size(info)
    if not pip or not info.trade_tick_size or not info.trade_tick_value:
        return None
    dist = SPEED["tp_pips"] * pip
    return dist / info.trade_tick_size * info.trade_tick_value


def pick_lot(info, balance):
    """(lot, usd_at_tp, reason). lot is None when the symbol cannot hit the target sensibly."""
    upl = usd_per_lot_for_tp(info)
    if not upl or upl <= 0:
        return None, 0.0, "no_tick_value"
    want = target_usd(balance)
    step = info.volume_step or 0.01
    lo = info.volume_min or step
    hi = info.volume_max or 100.0
    lot = round(want / upl / step) * step
    if lot * upl < 0.75 * want:
        lot += step
    lot = min(max(lot, lo), hi)
    digits = max(0, len(("%.8f" % step).rstrip("0").split(".")[1]))
    lot = round(lot, digits)
    usd = lot * upl
    if usd > want * SPEED["max_target_mult"]:
        return None, usd, "min_lot_too_big"
    return lot, usd, "ok"


def swing_risk_usd(info, atr_pips, lot):
    """Dollars a normal adverse swing (risk_atr_mult M1 ATRs) would cost at this lot."""
    upl = usd_per_lot_for_tp(info)
    if not upl or not lot:
        return None
    return SPEED["risk_atr_mult"] * atr_pips * (upl / SPEED["tp_pips"]) * lot


def risk_ok(info, atr_pips, lot, balance):
    """No stop loss exists, so a symbol whose ordinary swing could hurt the account is skipped."""
    risk = swing_risk_usd(info, atr_pips, lot)
    return risk is not None and risk <= float(balance) * SPEED["risk_pct_balance"]


def leveraged_lot(info, base_lot, atr_pips, account, margin_per_lot):
    """Largest lot up to lev_max_mult x base that still passes the swing-risk and margin caps.

    Never goes under base_lot. Returns base_lot when anything is unknown.
    """
    if not SPEED["lev_enabled"] or not base_lot or not atr_pips or not margin_per_lot or margin_per_lot <= 0:
        return base_lot
    step = info.volume_step or 0.01
    top = min(round(base_lot * SPEED["lev_max_mult"], 8), info.volume_max or 100.0)
    digits = max(0, len(("%.8f" % step).rstrip("0").split(".")[1]))
    lot = base_lot
    while True:
        nxt = round(lot + step, 8)
        if nxt > top + 1e-9:
            break
        if not risk_ok(info, atr_pips, nxt, account.balance):
            break
        ok, _why = margin_ok(account, margin_per_lot * nxt)
        if not ok:
            break
        lot = nxt
    return round(lot, digits)


def ema(values, period):
    if not values:
        return []
    k = 2.0 / (period + 1)
    out = [values[0]]
    for v in values[1:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def atr(highs, lows, closes, period):
    trs = []
    for i in range(1, len(closes)):
        trs.append(max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1])))
    if len(trs) < period:
        return None
    return sum(trs[-period:]) / period


def macd_hist(closes):
    fast, slow = ema(closes, 12), ema(closes, 26)
    line = [a - b for a, b in zip(fast, slow)]
    sig = ema(line, 9)
    return [a - b for a, b in zip(line, sig)]


def _meter_name(mt5, base):
    """Map 'EURUSD' to the broker's real name for the currency strength meter."""
    for cand in (base + "#", base):
        info = mt5.symbol_info(cand)
        if info is not None:
            if not info.visible:
                mt5.symbol_select(cand, True)
            return cand
    return None


def williams_wait(side, highs, lows, closes, price=None):
    """(ok, why): second confirmation after the meter. BUY needs oversold, SELL overbought (Williams %R)."""
    return williams_r.verdict(side, highs, lows, closes, price)


def range_wait(side, highs, lows, price, atr_price=None, closes=None):
    """(ok, why): wait for the pullback. Buy low or under the MAs, sell high or over them."""
    return range_gate.verdict(side, highs, lows, price, atr_price, closes=closes)


def scalp_signal(opens, highs, lows, closes, pip):
    """(side, atr_pips) from CLOSED bars only, or (None, atr_pips).

    Momentum continuation: fast EMA over slow EMA, slow EMA sloping the same way,
    the last closed bar in that direction, MACD histogram on that side and not fading,
    and price not stretched away from the fast EMA.
    """
    n = len(closes)
    if n < 40 or not pip:
        return None, 0.0
    a = atr(highs, lows, closes, SPEED["atr_period"])
    if not a:
        return None, 0.0
    atr_pips = a / pip
    if atr_pips < SPEED["min_atr_pips"]:
        return None, atr_pips
    fast, slow = ema(closes, SPEED["ema_fast"]), ema(closes, SPEED["ema_slow"])
    hist = macd_hist(closes)
    c, o = closes[-1], opens[-1]
    stretch = abs(c - fast[-1]) / a
    if stretch > SPEED["stretch_atr"]:
        return None, atr_pips
    slope_up = slow[-1] > slow[-6]
    slope_dn = slow[-1] < slow[-6]
    # Momentum intact: histogram on the trade's side and not fading by more than 10% from the bar before.
    if fast[-1] > slow[-1] and slope_up and c > o and c > fast[-1] and hist[-1] > 0 and hist[-1] >= 0.9 * hist[-2]:
        return "BUY", atr_pips
    if fast[-1] < slow[-1] and slope_dn and c < o and c < fast[-1] and hist[-1] < 0 and hist[-1] <= 0.9 * hist[-2]:
        return "SELL", atr_pips
    return None, atr_pips


def meter_entry(side, opens, highs, lows, closes, pip):
    """ATR in pips when a meter-backed side can enter on a plain M1 read, else None.

    Used only to keep SPEED holding one trade. The meter already picked the side, so
    this only asks that M1 is not fighting it: ATR wide enough, price not stretched,
    last closed bar and fast EMA on the trade's side of the slow EMA.
    """
    if len(closes) < 40 or not pip:
        return None
    a = atr(highs, lows, closes, SPEED["atr_period"])
    if not a or a / pip < SPEED["min_atr_pips"]:
        return None
    fast, slow = ema(closes, SPEED["ema_fast"]), ema(closes, SPEED["ema_slow"])
    c, o = closes[-1], opens[-1]
    if abs(c - fast[-1]) / a > SPEED["stretch_atr"]:
        return None
    if side == "BUY" and c > slow[-1] and c >= o and fast[-1] >= slow[-1]:
        return a / pip
    if side == "SELL" and c < slow[-1] and c <= o and fast[-1] <= slow[-1]:
        return a / pip
    return None


def vwap_series(highs, lows, closes, vols):
    """Rolling VWAP over the bars given: typical price weighted by tick volume."""
    out, pv, vv = [], 0.0, 0.0
    for h, l, c, v in zip(highs, lows, closes, vols):
        w = float(v) if v and v > 0 else 1.0
        pv += (h + l + c) / 3.0 * w
        vv += w
        out.append(pv / vv)
    return out


def zigzag_pivots(highs, lows, thr):
    """Confirmed swing points [(idx, price, 'H'|'L')]. A swing is confirmed once price
    reverses by thr. Lags by design (video rule: ZigZag confirms, it does not predict)."""
    piv = []
    if not highs:
        return piv
    d, ext_i, ext_p = 0, 0, highs[0]
    lo_i, lo_p = 0, lows[0]
    hi_i, hi_p = 0, highs[0]
    for i in range(1, len(highs)):
        if d >= 0 and highs[i] > hi_p:
            hi_i, hi_p = i, highs[i]
        if d <= 0 and lows[i] < lo_p:
            lo_i, lo_p = i, lows[i]
        if d >= 0 and hi_p - lows[i] >= thr and hi_i < i:
            piv.append((hi_i, hi_p, "H"))
            d, lo_i, lo_p = -1, i, lows[i]
        elif d <= 0 and highs[i] - lo_p >= thr and lo_i < i:
            piv.append((lo_i, lo_p, "L"))
            d, hi_i, hi_p = 1, i, highs[i]
    return piv


def video_gate(side, opens, highs, lows, closes, vols, pip, atr_pips, cfg=None):
    """Extra entry filters taken from the VWAP and ZigZag videos. (ok, why)."""
    cfg = cfg or SPEED
    c = closes[-1]
    a = atr_pips * pip
    if cfg.get("use_vwap"):
        vw = vwap_series(highs, lows, closes, vols)
        if (side == "BUY" and c <= vw[-1]) or (side == "SELL" and c >= vw[-1]):
            return False, "wrong_side_of_vwap"
        n = int(cfg.get("chop_bars", 20))
        sides = [1 if x > y else -1 for x, y in zip(closes[-n:], vw[-n:])]
        cross = sum(1 for p, q in zip(sides, sides[1:]) if p != q)
        if cross > cfg.get("chop_max_cross", 3):
            return False, "vwap_chop"
    if cfg.get("use_hold_trigger"):
        if (side == "BUY" and c <= highs[-2]) or (side == "SELL" and c >= lows[-2]):
            return False, "no_break_of_prior_bar"
    if cfg.get("use_zigzag_room"):
        piv = zigzag_pivots(highs, lows, cfg.get("zz_atr", 2.0) * a)
        need = cfg.get("room_pips", 10.0) * pip
        for _i, px, kind in reversed(piv[-4:]):
            if side == "BUY" and kind == "H" and 0 < px - c < need:
                return False, "resistance_inside_target"
            if side == "SELL" and kind == "L" and 0 < c - px < need:
                return False, "support_inside_target"
    return True, "ok"


def spread_pips(info, tick=None):
    """Spread in pips: from the live tick when given, else from the symbol's quoted spread."""
    pip = pip_size(info)
    if not pip:
        return float("inf")
    if tick is not None:
        return max(0.0, (tick.ask - tick.bid) / pip)
    return (info.spread or 0) * info.point / pip


def spread_ok(info, tick=None):
    """True only when the spread is small enough that the take-profit is realistically reachable."""
    return spread_pips(info, tick) <= SPEED["spread_frac"] * SPEED["tp_pips"]


def tp_price(info, side, bid, ask):
    """Exactly tp_pips from the fill. A buy fills at ask and exits on bid, so price must travel
    tp_pips PLUS the spread before the TP triggers. That is why only low-spread symbols are entered."""
    dist = SPEED["tp_pips"] * pip_size(info)
    px = ask + dist if side == "BUY" else bid - dist
    return round(px, info.digits)


def margin_ok(account, need):
    """(ok, why). Keeps margin share, margin level and floating loss inside the caps."""
    if need is None:
        return False, "margin_unknown"
    equity = float(account.equity)
    used = float(account.margin or 0.0)
    if need > float(account.margin_free):
        return False, "no_free_margin"
    if used + need > equity * SPEED["margin_cap_equity"]:
        return False, "margin_share"
    level = equity / (used + need) * 100.0
    if level < SPEED["min_margin_level"]:
        return False, "margin_level"
    return True, "ok"


def ccy_blocked(open_exposure, base, quote, side, cap=None):
    """open_exposure: {(currency, +1/-1): count}. A buy is long base, short quote."""
    cap = SPEED["per_ccy_max"] if cap is None else cap
    b, q = (1, -1) if side == "BUY" else (-1, 1)
    return open_exposure.get((base, b), 0) >= cap or open_exposure.get((quote, q), 0) >= cap


# ---------------------------------------------------------------- broker side
def new_state():
    return {
        "universe": [], "universe_at": 0.0, "cursor": 0, "last_bar": {},
        "known": {}, "opened_total": 0, "closed_total": 0, "banked": 0.0,
        "open_count": 0, "day": datetime.now().date().isoformat(), "note": "",
    }


def build_universe(mt5, balance, tick_age_s=None):
    """Every full-trading symbol that passes the cheap gates (spread, lot, live tick)."""
    tick_age_s = SPEED["tick_max_age_s"] if tick_age_s is None else tick_age_s
    out = []
    now = time.time()
    for s in mt5.symbols_get() or []:
        if s.trade_mode != mt5.SYMBOL_TRADE_MODE_FULL:
            continue
        if crypto_mode.is_crypto(s.name) and not crypto_mode.is_on():
            continue
        if index_floor.paused(s.name):   # indices paused 2026-12-10
            continue
        pip = pip_size(s)
        if not pip:
            continue
        lot, usd, why = pick_lot(s, balance)
        if lot is None:
            continue
        if not spread_ok(s):
            continue
        tick = mt5.symbol_info_tick(s.name)
        if tick is None or (tick_age_s and now - tick.time > tick_age_s):
            continue
        out.append(s.name)
    return out


def gold_reach_ok(mt5, symbol, fill, tp, on=None):
    """(ok, why). Gold sends only when the take-profit is within gold_reach.MAX_REACH_ATR M1 ATR20.

    Runs while SPEED or GOLD SNIPE is ON (on overrides that read). Non-gold symbols and
    unreadable data pass, so a bad feed never silently stops a trade.
    """
    import gold_reach
    import gold_snipe
    import pip_target
    if not pip_target.is_gold(symbol):
        return True, "not_gold"
    if on is None:
        on = is_on() or gold_snipe.is_on()
    if not on:
        return True, "gate_off"
    try:
        rates = mt5.copy_rates_from_pos(symbol, mt5.TIMEFRAME_M1, 1, 21)
        a = None if rates is None else atr([r["high"] for r in rates], [r["low"] for r in rates],
                                           [r["close"] for r in rates], 20)
        dist = abs(float(tp) - float(fill)) if tp and fill else None
    except Exception:
        return True, "reach_unknown"
    return gold_reach.verdict(dist, a)


def _send(mt5, symbol, side, lot, info, bid, ask, tp):
    order_type = mt5.ORDER_TYPE_BUY if side == "BUY" else mt5.ORDER_TYPE_SELL
    if index_floor.paused(symbol):   # indices paused 2026-12-10: last line of defence
        return None
    import gold_snipe   # GOLD ONLY (2026-12-11): Gold Snipe ON means nothing but gold opens
    if gold_snipe.blocks_entry(symbol):
        print(f"{datetime.now().strftime('%H:%M:%S')} | SPEED GOLD ONLY skipped {side} {symbol}")
        return None
    # GOLD FAST TARGET (2026-12-14): while SPEED or GOLD SNIPE is ON, gold sends only when its
    # take-profit is within the saved reach in M1 ATR20, same gate as hermes.py.
    _r_ok, _r_why = gold_reach_ok(mt5, symbol, ask if side == "BUY" else bid, tp)
    if not _r_ok:
        print(f"{datetime.now().strftime('%H:%M:%S')} | SPEED GOLD SLOW WAIT {side} {symbol}: {_r_why}")
        return None
    # M15 ZONE (2026-12-09): never sell the bottom / buy the top of the last 20 M15 bars.
    _z_ok, _z_why = range_gate.live_htf_zone(mt5, symbol, side, ask if side == "BUY" else bid)
    if not _z_ok:
        print(f"{datetime.now().strftime('%H:%M:%S')} | SPEED M15 ZONE skipped {side} {symbol}: {_z_why}")
        return None
    lot = lot_cap.cap(symbol, lot, getattr(info, "volume_step", 0.01), getattr(info, "volume_min", 0.01))
    if lot is None:
        return None  # broker minimum is over the lot ceiling: no order
    # INDEX GUARD (2026-12-10): same trend vote and loss stop as hermes.open_trade.
    _ig_sl = None
    if index_floor.is_index(symbol) and index_guard.ENABLED:
        try:
            _r15 = mt5.copy_rates_from_pos(symbol, mt5.TIMEFRAME_M15, 1, 110)
            _c15 = [] if _r15 is None else [float(r["close"]) for r in _r15]
            _ok, _why = index_guard.trend_verdict(side, _c15, htf_trend.htf_for(mt5, symbol)[1])
        except Exception as _err:
            _ok, _why = True, f"index guard skipped: {_err}"
        if not _ok:
            print(f"{datetime.now().strftime('%H:%M:%S')} | SPEED INDEX TREND VETO {side} {symbol}: {_why}")
            return None
        _tv = getattr(info, "trade_tick_value", 0.0) or 0.0
        _ts = getattr(info, "trade_tick_size", 0.0) or 0.0
        _dist = (index_guard.STOP_USD / (_tv * lot)) * _ts if _tv and _ts and lot else None
        _gap = getattr(info, "point", 0.0) * (getattr(info, "trade_stops_level", 0) + 1)
        _ig_sl = index_guard.stop_price(side, ask if side == "BUY" else bid, _dist, _gap)
    base = {
        "action": mt5.TRADE_ACTION_DEAL,
        "symbol": symbol,
        "volume": lot,
        "type": order_type,
        "price": ask if side == "BUY" else bid,
        "tp": tp,
        "deviation": 20,
        "magic": SPEED["magic"],
        "comment": SPEED["comment"],
        "type_time": mt5.ORDER_TIME_GTC,
    }
    if _ig_sl is not None:
        base["sl"] = round(_ig_sl, getattr(info, "digits", 2))
    result = None
    for filling in (mt5.ORDER_FILLING_IOC, mt5.ORDER_FILLING_FOK, mt5.ORDER_FILLING_RETURN):
        req = dict(base, type_filling=filling)
        result = mt5.order_send(req)
        if result is not None and result.retcode == mt5.TRADE_RETCODE_DONE:
            return result
        if result is not None and result.retcode != 10030:  # only retry on "filling mode not supported"
            break
    return result


def _track_closes(mt5, state, mine, log):
    now_tickets = {p.ticket for p in mine}
    for ticket in list(state["known"]):
        if ticket in now_tickets:
            continue
        sym = state["known"].pop(ticket)
        profit = None
        try:
            deals = mt5.history_deals_get(position=ticket) or []
            profit = sum(d.profit + d.commission + d.swap for d in deals if d.entry == mt5.DEAL_ENTRY_OUT)
        except Exception:
            pass
        state["closed_total"] += 1
        if profit is not None:
            state["banked"] += profit
        if SPEED["reentry"] and profit is not None and profit > 0:
            # Quick-trade logic: a winner frees its slot and its symbol is retried at once.
            state.setdefault("hot", {})[sym] = time.time()
            state["last_bar"].pop(sym, None)
        log(f"SPEED closed {sym} ticket {ticket} profit {'?' if profit is None else format(profit, '.2f')}")
    for p in mine:
        state["known"].setdefault(p.ticket, p.symbol)


def _ensure_tp(mt5, mine, log):
    """A SPEED leg that lost its take-profit gets one back, 10 pips from its open price."""
    for p in mine:
        if p.tp:
            continue
        info = mt5.symbol_info(p.symbol)
        if info is None or not pip_size(info):
            continue
        dist = SPEED["tp_pips"] * pip_size(info)
        px = p.price_open + dist if p.type == 0 else p.price_open - dist
        res = mt5.order_send({
            "action": mt5.TRADE_ACTION_SLTP, "symbol": p.symbol, "position": p.ticket,
            "sl": p.sl or 0.0, "tp": round(px, info.digits),
        })
        if res is not None and res.retcode == mt5.TRADE_RETCODE_DONE:
            log(f"SPEED restored 10-pip TP on {p.symbol} ticket {p.ticket}")


def cycle(mt5, state, log=print):
    """One pass: track closes, then fill every free slot (max 5) with the best setups."""
    today = datetime.now().date().isoformat()
    if state.get("day") != today:
        state.update(day=today, banked=0.0, opened_total=0, closed_total=0)
    account = mt5.account_info()
    if account is None:
        state["note"] = "no account"
        _write_status(state, {})
        return 0
    mine = [p for p in (mt5.positions_get() or []) if p.magic == SPEED["magic"]]
    _track_closes(mt5, state, mine, log)
    _ensure_tp(mt5, mine, log)
    state["open_count"] = len(mine)
    slots = SPEED["max_open"] - len(mine)
    if slots <= 0:
        state["note"] = "full"
        _write_status(state, {"equity": round(account.equity, 2)})
        return 0
    floating = float(account.equity) - float(account.balance)
    if floating < -float(account.balance) * SPEED["float_loss_pause_pct"]:
        state["note"] = f"paused: floating {floating:.2f}"
        _write_status(state, {"equity": round(account.equity, 2)})
        return 0

    if time.time() - state["universe_at"] > SPEED["universe_refresh_s"] or not state["universe"]:
        state["universe"] = build_universe(mt5, account.balance)
        state["universe_at"] = time.time()
        log(f"SPEED universe: {len(state['universe'])} symbols pass spread and lot gates")
    universe = state["universe"]
    taken = {p.symbol for p in (mt5.positions_get() or [])}
    exposure = {}
    for p in mine:
        info = mt5.symbol_info(p.symbol)
        if info is None:
            continue
        side = "BUY" if p.type == 0 else "SELL"
        b, q = (1, -1) if side == "BUY" else (-1, 1)
        exposure[(info.currency_base, b)] = exposure.get((info.currency_base, b), 0) + 1
        exposure[(info.currency_profit, q)] = exposure.get((info.currency_profit, q), 0) + 1

    # The currency strength meter reads first: it sets which side each symbol may trade.
    meter = currency_strength.current(mt5, lambda b: _meter_name(mt5, b))
    found = []
    picks = []   # meter-backed, no momentum signal: used only to stay in one trade
    start, t0 = state["cursor"], time.time()
    scanned = 0
    n_uni = len(universe)
    hot = {s: t for s, t in state.get("hot", {}).items() if t0 - t <= SPEED["reentry_window_s"]}
    state["hot"] = hot
    hot_syms = [s for s in universe if s in hot] if SPEED["reentry"] else []
    order = hot_syms + [s for s in (universe[(start + i) % n_uni] for i in range(n_uni)) if s not in hot_syms]
    for sym in order:
        if time.time() - t0 > SPEED["scan_budget_s"]:
            break
        if sym not in hot_syms:
            scanned += 1
        if sym in taken:
            continue
        info = mt5.symbol_info(sym)
        if info is None or not spread_ok(info):
            continue  # spread widened since the universe was built
        lean = None
        if currency_strength.pair_legs(sym) is not None:
            lean = currency_strength.lean(sym, meter)
            if lean is None:
                continue  # the meter backs neither side: no candles are even read
        rates = mt5.copy_rates_from_pos(sym, mt5.TIMEFRAME_M1, 1, SPEED["bars"])  # start at 1: closed bars only
        if rates is None or len(rates) < 40:
            continue
        bar_t = int(rates[-1]["time"])
        if state["last_bar"].get(sym) == bar_t:
            continue  # already traded this bar
        side, atr_pips = scalp_signal(
            [r["open"] for r in rates], [r["high"] for r in rates],
            [r["low"] for r in rates], [r["close"] for r in rates], pip_size(info),
        )
        if side and lean is not None and side != lean[0]:
            side = None  # momentum disagrees with the meter: the meter wins
        if side:
            _wh, _wl, _wc = [r["high"] for r in rates], [r["low"] for r in rates], [r["close"] for r in rates]
            _w_ok, _w_why = williams_wait(side, _wh, _wl, _wc)
            if not _w_ok:
                state.setdefault("williams_wait", {})[sym] = _w_why
                side = None  # not oversold/overbought yet: wait for the entry level
        if side:
            _rh, _rl = [r["high"] for r in rates], [r["low"] for r in rates]
            _r_ok, _r_why = range_wait(side, _rh, _rl, rates[-1]["close"], atr_pips * pip_size(info),
                                       range_gate.long_closes(mt5, sym, [r["close"] for r in rates]))
            if not _r_ok:
                state.setdefault("range_wait", {})[sym] = _r_why
                side = None  # chasing the range edge: wait for the pullback
        if side:
            lot_g, _u, _w = pick_lot(info, account.balance)
            if lot_g is None or not risk_ok(info, atr_pips, lot_g, account.balance):
                continue
            # QUOTA RANK (2026-12-07): expected dollars per minute at the capped lot, net of spread.
            _lot_r = lot_cap.cap(sym, lot_g, info.volume_step, info.volume_min) or 0.0
            _sp = (info.spread or 0) * info.point
            _dist = SPEED["tp_pips"] * pip_size(info) + _sp
            _usd = quota.usd_at_target(_lot_r, SPEED["tp_pips"] * pip_size(info), info.trade_tick_size, info.trade_tick_value)
            found.append((quota.usd_per_min(_usd, _dist, atr_pips * pip_size(info)), sym, side, bar_t))
        elif lean is not None and not mine:
            o_, h_, l_, c_ = ([r[k] for r in rates] for k in ("open", "high", "low", "close"))
            a_pips = meter_entry(lean[0], o_, h_, l_, c_, pip_size(info))
            if a_pips and not williams_wait(lean[0], h_, l_, c_)[0]:
                a_pips = None  # Williams %R is not at the oversold/overbought entry level yet
            if a_pips and not range_wait(lean[0], h_, l_, c_[-1], a_pips * pip_size(info),
                                                  range_gate.long_closes(mt5, sym, c_))[0]:
                a_pips = None  # the meter side is at the edge of the range: wait for the pullback
            if a_pips:
                lot_g, _u, _w = pick_lot(info, account.balance)
                if lot_g is not None and risk_ok(info, a_pips, lot_g, account.balance):
                    picks.append((lean[1], sym, lean[0], bar_t))
    state["cursor"] = (start + scanned) % max(1, len(universe))

    want = slots
    if not found and not mine and picks:
        # Always in a trade: nothing open and no momentum setup, so take the symbol the meter backs most.
        found, want = picks, 1
        log(f"SPEED nothing open: staying in a trade on the strongest meter lean ({len(picks)} candidates)")
    opened = 0
    for _score, sym, side, bar_t in sorted(found, reverse=True):
        if opened >= want:
            break
        info = mt5.symbol_info(sym)
        tick = mt5.symbol_info_tick(sym)
        if info is None or tick is None:
            continue
        if not spread_ok(info, tick):
            log(f"SPEED skip {sym} {side}: spread {spread_pips(info, tick):.1f} pips on live tick")
            continue
        # FIRST confirmation: the currency strength meter must back the side.
        _m_ok, _m_why = currency_strength.verdict(sym, side, currency_strength.current(mt5, lambda b: _meter_name(mt5, b)))
        if not _m_ok:
            log(f"SPEED METER VETO {sym} {side}: {_m_why}")
            continue
        # STRUCTURE SIDE (2026-12-01): H1 and H4 swing structure must both point this way.
        if not crypto_mode.is_crypto(sym):
            _s_ok, _s_why = structure_side.live_verdict(mt5, sym, side)
            if not _s_ok:
                log(f"SPEED STRUCTURE WAIT {sym} {side}: {_s_why}")
                continue
        # Re-check the range on the live tick: price may have run to the edge since the bar closed.
        _rr = mt5.copy_rates_from_pos(sym, mt5.TIMEFRAME_M1, 1, SPEED["bars"])
        if _rr is None or len(_rr) < 40:
            continue
        _live = tick.ask if side == "BUY" else tick.bid
        # SECOND confirmation, on the live tick: Williams %R must still be at the entry level.
        _w_ok, _w_why = williams_wait(
            side, [r["high"] for r in _rr], [r["low"] for r in _rr], [r["close"] for r in _rr], _live)
        if not _w_ok:
            log(f"SPEED WILLIAMS %R WAIT {sym} {side}: {_w_why}")
            continue
        _r_ok, _r_why = range_wait(side, [r["high"] for r in _rr], [r["low"] for r in _rr], _live,
                                   closes=range_gate.long_closes(mt5, sym, [r["close"] for r in _rr]))
        if not _r_ok:
            log(f"SPEED WAIT FOR PULLBACK {sym} {side}: {_r_why}")
            continue
        if ccy_blocked(exposure, info.currency_base, info.currency_profit, side):
            continue
        lot, usd, why = pick_lot(info, account.balance)
        if lot is None:
            continue
        order_type = mt5.ORDER_TYPE_BUY if side == "BUY" else mt5.ORDER_TYPE_SELL
        px = tick.ask if side == "BUY" else tick.bid
        if SPEED["lev_enabled"]:
            # 1:1000 leverage: grow the lot while swing risk and the margin caps still pass.
            _pip = pip_size(info)
            _a = atr([r["high"] for r in _rr], [r["low"] for r in _rr], [r["close"] for r in _rr], SPEED["atr_period"])
            _need1 = mt5.order_calc_margin(order_type, sym, lot, px)
            if _a and _pip and _need1:
                _lev = leveraged_lot(info, lot, _a / _pip, mt5.account_info() or account, _need1 / lot)
                if _lev > lot + 1e-9:
                    log(f"SPEED LEVERAGE {sym} {side}: lot {lot} -> {_lev}")
                    lot = _lev
                    usd = lot * (usd_per_lot_for_tp(info) or 0.0)
        _capped = lot_cap.cap(sym, lot, info.volume_step, info.volume_min)
        if _capped is None:
            log(f"SPEED skip {sym} {side}: broker minimum is over the lot ceiling")
            continue
        if _capped + 1e-9 < lot:
            log(f"SPEED LOT CAP {sym} {side}: lot {lot} -> {_capped}")
            lot = _capped
            usd = lot * (usd_per_lot_for_tp(info) or 0.0)
        need = mt5.order_calc_margin(order_type, sym, lot, px)
        account = mt5.account_info() or account
        if crypto_mode.is_crypto(sym):
            # Same rule as regular HERMES: a small lot may use free margin.
            # BTC stays out when the minimum lot does not fit.
            _atr = atr([r["high"] for r in _rr], [r["low"] for r in _rr], [r["close"] for r in _rr], SPEED["atr_period"])
            _need1 = mt5.order_calc_margin(order_type, sym, 1.0, px)
            planned, pwhy = crypto_mode.plan(
                account.equity, account.margin, _atr,
                info.trade_tick_value, info.trade_tick_size, _need1,
                vol_min=info.volume_min, vol_step=info.volume_step, vol_max=info.volume_max,
                free_margin=account.margin_free,
            )
            if planned is None:
                log(f"SPEED skip {sym} {side}: crypto {pwhy}")
                continue
            lot = planned["lot"]
            need = mt5.order_calc_margin(order_type, sym, lot, px)
            if need is None or need > float(account.margin_free):
                log(f"SPEED skip {sym} {side}: crypto margin")
                continue
        else:
            ok, why = margin_ok(account, need)
            if not ok:
                log(f"SPEED skip {sym} {side}: {why}")
                continue
        tp = tp_price(info, side, tick.bid, tick.ask)
        res = _send(mt5, sym, side, lot, info, tick.bid, tick.ask, tp)
        state["last_bar"][sym] = bar_t
        if res is not None and res.retcode == mt5.TRADE_RETCODE_DONE:
            opened += 1
            state["opened_total"] += 1
            b, q = (1, -1) if side == "BUY" else (-1, 1)
            exposure[(info.currency_base, b)] = exposure.get((info.currency_base, b), 0) + 1
            exposure[(info.currency_profit, q)] = exposure.get((info.currency_profit, q), 0) + 1
            taken.add(sym)
            again = " (re-entry after a win)" if sym in hot_syms else ""
            state.get("hot", {}).pop(sym, None)
            log(f"SPEED OPENED {side} {sym} lot {lot} TP {tp} (~${usd:.2f} at {SPEED['tp_pips']:g} pips){again}")
        else:
            comment = res.comment if res is not None else mt5.last_error()
            log(f"SPEED entry failed {sym}: {comment}")
    state["open_count"] = len(mine) + opened
    state["note"] = f"scanned {scanned}, setups {len(found)}, opened {opened}"
    _write_status(state, {"equity": round(account.equity, 2)})
    return opened
