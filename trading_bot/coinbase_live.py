"""HERMES Coinbase LIVE orders.

This is the only file that can send a Coinbase order. It is off until
coinbase_live_mode.json says {"enabled": true}. The paper book is never read
or sold. Cash is USDC, so every order uses the USDC pair.

Rules match the paper engine, with the corrections the fee tier and the
account force. Coinbase Intro taker fee is 0.9% per side, not the 0.4% paper
estimate. A live close must add at least $1 after that fee when the seat can
make a dollar on a 20% move. A seat that cannot reach $1 is not sold for
$0.06; it has to clear the dollars a 15% move would actually pay.
Scalps are not bought. A coin whose last hour is down is not bought. A coin
whose own swing cannot net $1 on the stake is not bought. The target on a
new buy is the price that nets $1, or the runner goal, whichever is higher.
Runners use the paper arm (+15%) and a tighter give-back of 8% of the peak
gain. The trail sells a runner only in profit, after the real fee, 2R, and
the dollar floor.
One runner may buy when the five regular slots are already full.
Live size is equity divided by those six seats, and a dip or scalp
cannot spend the last seat. That cash stays for the runner.
When those seats cannot turn a 20% move into $5, the deployable cash
goes into one coin that has already moved $5 or more.
The exception is a penny coin under $1 already up 20% or more. That lane
is the run from near 0 past 100%, not a $5 price swing. It is not sold at
the first dollar. The trail arms at +100%, and the sale still has to clear $1.
Nothing is sold at a loss. Nothing is sold unless this book recorded the fill
and Coinbase still holds the coins.
"""
import json
import os
import time
from decimal import Decimal, ROUND_CEILING

import coinbase_client
import coinbase_engine as ce
import dex_launches
import manual_close

HERE = os.path.dirname(os.path.abspath(__file__))
MODE_FILE = os.path.join(HERE, "coinbase_live_mode.json")
SCRIPT_FLAG = os.path.join(HERE, "coinbase_script_off.flag")
STATE_FILE = os.path.join(HERE, "coinbase_live.json")
LOCK_FILE = os.path.join(HERE, "coinbase_live.lock")
BRAIN_FILE = os.path.join(HERE, "crypto_brain_live.json")
CASH_BUFFER = 0.25
SCALP_NET = 0.007
LIVE_RUNNER_GIVE = 0.08  # live trail only. Paper keeps coinbase_engine.RUNNER_GIVE.
MAKER_EXITS = True       # target sells rest as post-only limits (maker 0.5%) instead of market (taker 0.9%)

_LOCK = {"fh": None}


def enabled():
    try:
        with open(MODE_FILE, "r", encoding="utf-8") as f:
            return bool(json.load(f).get("enabled"))
    except (OSError, ValueError):
        return False


def script_on():
    """False only after the desk button stops the script. Missing flag means on."""
    return not os.path.exists(SCRIPT_FLAG)


def set_script(on, note=""):
    """Sticky desk switch. Off survives a logon restart until they press start."""
    if on:
        try:
            os.remove(SCRIPT_FLAG)
        except FileNotFoundError:
            pass
        except OSError:
            return False
        return True
    try:
        with open(SCRIPT_FLAG, "w", encoding="utf-8") as f:
            f.write(note or "coinbase script off\n")
        return True
    except OSError:
        return False


def scalp_gross(fee):
    """Gross move that nets about +0.7% after the taker fee on both sides."""
    fee = min(0.05, max(0.0, float(fee)))
    return (1 + SCALP_NET) / ((1 - fee) ** 2) - 1


def _net(entry, px, usd, fee):
    qty = (usd * (1 - fee)) / entry
    return qty * px * (1 - fee) - usd


def live_seat_usd(equity):
    """One seat when the book can hold the five regular slots plus one runner."""
    seats = ce.MAX_OPEN + ce.RUNNER_THROUGH
    return round(max(0.0, float(equity or 0)) / seats, 2)


def live_runner_stop(entry, peak):
    """Trailing sell for a live runner. None until the paper arm is reached. Give-back is 8%."""
    if not entry or peak < entry * (1 + ce.RUNNER_ARM):
        return None
    return max(entry * (1 + ce.RUNNER_MIN_LOCK), entry + (peak - entry) * (1 - LIVE_RUNNER_GIVE))


def close_reason(pos, px, m, fee):
    """'target', 'peak', 'trail', or None. Never a reason unless the fill would be up after the real fee."""
    if not pos.get("entry") or not px or not pos.get("usd"):
        return None
    if pos.get("tier") == "penny":
        # Held for the run past 100%. The first dollar, while it is still running, is not a sale.
        return ce.penny_exit(pos, px, fee)
    pnl = _net(pos["entry"], px, pos["usd"], fee)
    if pnl <= 0:
        return None
    # Dollars, not cents. A seat that can make $1 is not sold for $0.06.
    if pnl + 1e-9 < ce.bank_floor(pos["usd"], fee):
        return None
    r = pos.get("r")
    if r and pnl < ce.R_MULT * r * pos["usd"]:
        return None     # 2R rule: no exit until the net profit after the real fee is at least 2R
    if pos.get("tier") == "runner":
        peak = max(pos.get("peak") or pos["entry"], px)
        stop = live_runner_stop(pos["entry"], peak)
        if stop is not None and px <= stop:
            return "trail"
        return None     # a runner is held for the trail, not sold at the first peak
    target = pos.get("target") or pos["entry"] * (1 + ce.TARGET)
    if px >= target:
        return "target"
    if m and m.get("wr") is not None and m["wr"] >= ce.OVERBOUGHT \
            and pnl >= ce.PEAK_MIN_NET * pos["usd"]:
        return "peak"
    return None


def _fresh(start):
    return {"live": True, "paper_on": False, "start_balance": start, "cash": start,
            "positions": [], "trades": [], "last_tick": None, "last_note": "live book ready"}


def _ceil_inc(x, inc):
    """Round a price UP to the quote increment, so a resting sell never lands under its target."""
    inc_d = Decimal(str(inc or "0.01"))
    if inc_d <= 0:
        return str(x)
    steps = (Decimal(str(x)) / inc_d).to_integral_value(rounding=ROUND_CEILING)
    return format((steps * inc_d).normalize(), "f")


def _record_close(st, pos, why, filled, value, avg, fees, oid, px):
    """Book a (possibly partial) close from real fill numbers. Returns the trade row."""
    base = float(pos.get("base") or 0)
    part = (filled / base) if base > 0 else 1.0
    part = min(1.0, max(0.0, part))
    usd_part = float(pos["usd"]) * part
    pnl = round(value - fees - usd_part, 4)
    hold_s = int(time.time()) - int(pos.get("opened") or time.time())
    trade = {
        "coin": pos["coin"], "entry": pos["entry"], "exit": avg or px,
        "usd": round(usd_part, 4), "pnl": pnl,
        "pnl_pct": round(pnl / usd_part * 100, 2) if usd_part else None,
        "tier": pos.get("tier", "dip"), "reason": why, "setup": pos.get("setup"),
        "order_id": oid, "ctx": pos.get("ctx"),
        "max_dd_pct": round(pos.get("dd", 0.0) * 100, 2), "hold_s": hold_s,
        "maker": True, "opened": pos.get("opened"), "closed": int(time.time())}
    st["trades"].append(trade)
    ce.journal_write("close", "live", trade)
    if pos.get("setup") and pos["setup"] != "adopted":
        br = ce.brain_load(BRAIN_FILE)
        ce.brain_record_close(br, pos["setup"], hold_s, pnl, pos["coin"])
        ce.brain_save(br, BRAIN_FILE)
    return trade


def _settle_resting(st, pos, notes, status_fn, cancel_fn, px, why_now):
    """Follow one resting maker sell. 'closed' = filled and booked, 'keep' = still resting,
    'release' = gone from the book with coins still held, so the normal path runs again."""
    oid = pos.get("limit_oid")
    try:
        o = status_fn(oid) or {}
        o = o.get("order") or o
    except Exception as e:
        notes.append(f"{pos['coin']} resting sell status error {type(e).__name__}; keeping it")
        return "keep"
    status = (o.get("status") or "").upper()
    filled, value, avg, fees = _fill_numbers(o)
    if status in ("FILLED", "CANCELLED", "EXPIRED", "FAILED"):
        left = float(pos.get("base") or 0) - filled
        if filled > 0:
            trade = _record_close(st, pos, "target", filled, value, avg, fees, oid, px)
            notes.append(f"maker sold {pos['coin']} at the target {trade['pnl']:+.2f}")
            if left * px >= 1.0:
                pos["usd"] = round(float(pos["usd"]) * (left / float(pos["base"])), 4)
                pos["base"] = left
            else:
                return "closed"
        for k in ("limit_oid", "limit_px", "limit_cancel"):
            pos.pop(k, None)
        return "release"
    # Still resting. Pull it only when the profit that justified it is gone.
    if why_now is None and not pos.get("limit_cancel"):
        try:
            cancel_fn([oid])
            pos["limit_cancel"] = True
            notes.append(f"{pos['coin']} resting sell cancelled; price left the target")
        except Exception as e:
            notes.append(f"{pos['coin']} cancel failed {type(e).__name__}; still resting")
    return "keep"


def load():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError):
        st = _fresh(None)
    st["live"] = True
    st["paper_on"] = False
    st.setdefault("positions", [])
    st.setdefault("trades", [])
    return st


def save(st):
    st["live"] = True
    st["paper_on"] = False
    st["position"] = st["positions"][0] if st.get("positions") else None
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, indent=1)
    for attempt in range(5):
        try:
            os.replace(tmp, STATE_FILE)
            return
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.2)


def hold_lock():
    """One live engine only. A second process skips instead of double-ordering."""
    if _LOCK["fh"] is not None:
        return True
    import msvcrt
    fh = open(LOCK_FILE, "a+b")
    fh.seek(0)
    try:
        # The holder has this byte locked. On Windows that read raises, it does not return empty.
        if not fh.read(1):
            fh.write(b"1")
            fh.flush()
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        fh.close()
        return False
    _LOCK["fh"] = fh
    return True


def _cash(balance_fn):
    b = balance_fn(force=True)
    if not b.get("ok"):
        raise RuntimeError(b.get("error") or "balance read failed")
    cash = 0.0
    held = {}
    for row in b.get("balances") or []:
        cur = row.get("currency")
        avail = float(row.get("available") or 0)
        if cur in ("USDC", "USD"):
            cash += avail
        elif avail > 0:
            held[cur] = avail
    return round(cash, 8), held, b


def _preview_ok(prev):
    if not isinstance(prev, dict):
        return False, "empty preview"
    if prev.get("success") is False:
        err = prev.get("error_response") or {}
        return False, err.get("message") or err.get("error") or "preview rejected"
    errs = prev.get("errs") or prev.get("errors") or []
    if errs:
        return False, str(errs[0])[:180]
    return True, "ok"


def _fill_numbers(order):
    filled = float(order.get("filled_size") or 0)
    value = float(order.get("filled_value") or 0)
    avg = float(order.get("average_filled_price") or 0)
    fees = float(order.get("total_fees") or 0)
    return filled, value, avg, fees


def tick(market=None, news=None, price_fn=None, hour_fn=None, bias_fn=None,
         order_fn=None, fill_fn=None, balance_fn=None, product_fn=None, fee=None,
         now=None, limit_fn=None, cancel_fn=None, status_fn=None):
    """One live pass. Places a Coinbase order only after a preview succeeds."""
    if not script_on():
        return {"ok": True, "script_off": True}
    if not hold_lock():
        # Do not open the book. On Windows a second reader makes the holder's save fail.
        return {"ok": False, "locked_out": True}
    now = now or time.time()
    maker_on = MAKER_EXITS and (limit_fn is not None or order_fn is None)
    price_fn = price_fn or (lambda c: float(coinbase_client.product_details(
        f"{c}-USDC").get("price") or 0))
    order_fn = order_fn or coinbase_client.place_market
    limit_fn = limit_fn or coinbase_client.place_limit
    cancel_fn = cancel_fn or coinbase_client.cancel_orders
    status_fn = status_fn or coinbase_client.order_status
    fill_fn = fill_fn or coinbase_client.wait_fill
    balance_fn = balance_fn or coinbase_client.balances
    product_fn = product_fn or (lambda c: coinbase_client.live_product(c, "USDC"))
    fee = coinbase_client.taker_fee() if fee is None else float(fee)
    notes, skipped = [], []
    st = load()
    st["last_tick"] = int(now)
    st["fee"] = fee
    try:
        cash, held, bal = _cash(balance_fn)
    except Exception as e:
        st["last_note"] = f"balance error: {type(e).__name__}: {e}"
        save(st)
        return st
    if st.get("start_balance") is None:
        st["start_balance"] = float(bal.get("total_usd") or cash)
    st["cash"] = round(cash, 4)

    # A coin already on the account, and not dust, is managed. Never ignored, never double-bought.
    known = {p["coin"] for p in st["positions"]}
    for cur, avail in held.items():
        if cur in known or avail < 1e-8:
            continue
        try:
            px = float(price_fn(cur) or 0)
        except Exception:
            continue
        if px <= 0 or avail * px < 1.0:
            continue
        prod = product_fn(cur) or {"product_id": f"{cur}-USDC", "base_increment": "0.00000001"}
        base = float(coinbase_client._floor_inc(avail, prod.get("base_increment")))
        if base <= 0:
            continue
        st["positions"].append({
            "coin": cur, "product_id": prod.get("product_id") or f"{cur}-USDC",
            "entry": px, "usd": round(base * px, 4), "base": base, "tier": "dip",
            "opened": int(now), "target": round(px * (1 + ce.TARGET), 8),
            "setup": "adopted", "bias": "mixed", "fee": fee,
            "note": "found on the account; not from the paper book"})
        notes.append(f"adopted {cur} already held")
        known.add(cur)

    # The Commander can close a loser on Coinbase. The book must not keep that ghost,
    # or the five slots stay full and a FIGHT-like runner never gets a regular seat.
    still = []
    for pos in st["positions"]:
        avail = float(held.get(pos["coin"]) or 0)
        px = float(pos.get("last_px") or pos.get("entry") or 0)
        age = int(now) - int(pos.get("opened") or 0)
        if avail * max(px, 0.0) >= 1.0 or age < 90 or pos.get("limit_oid"):
            still.append(pos)
            continue
        done = manual_close.find(pos["coin"], pos.get("opened"))
        if done:
            notes.append(f"{pos['coin']} closed by hand from the dashboard {done['trade'].get('pnl'):+}")
            st.setdefault("trades", []).append(done["trade"])   # already in the journal
            known.discard(pos["coin"])
            continue
        notes.append(f"{pos['coin']} closed outside the bot; Coinbase no longer holds it")
        trade = {
            "coin": pos["coin"], "entry": pos.get("entry"), "exit": None,
            "usd": pos.get("usd"), "pnl": 0.0, "pnl_pct": 0.0,
            "tier": pos.get("tier", "dip"), "reason": "closed outside",
            "setup": pos.get("setup"), "order_id": pos.get("order_id"),
            "note": "Coinbase no longer holds this coin. The bot did not sell it.",
            "opened": pos.get("opened"), "closed": int(now)}
        st.setdefault("trades", []).append(trade)
        try:
            ce.journal_write("close", "live", trade)
        except Exception:
            pass
        known.discard(pos["coin"])
    st["positions"] = still

    if market is None:
        try:
            ce.refresh_market()
            market = ce._market_copy()
        except Exception as e:
            market = {}
            notes.append(f"scan error {type(e).__name__}")
    news = ce.load_news(now) if news is None else news
    mk = market or {}

    keep = []
    for pos in list(st["positions"]):
        try:
            px = float(price_fn(pos["coin"]) or 0)
        except Exception as e:
            notes.append(f"price error {pos['coin']} {type(e).__name__}; holding")
            keep.append(pos)
            continue
        if px <= 0:
            keep.append(pos)
            continue
        pos["last_px"] = px
        if pos.get("tier") in ("runner", "penny"):
            pos["peak"] = max(float(pos.get("peak") or pos["entry"]), px)
        fee_pos = pos.get("fee") or fee
        if pos.get("entry") and pos.get("usd") and pos.get("tier") not in ("runner", "penny"):
            floor = ce.bank_floor(pos["usd"], fee_pos)
            need = pos["entry"] * (1 + ce.gross_for_dollars(pos["usd"], fee_pos, floor))
            if not pos.get("target") or float(pos["target"]) < need:
                pos["target"] = round(need, 8)
        ce.note_drawdown(pos, px, BRAIN_FILE, m=mk.get(pos["coin"]))
        why = close_reason(pos, px, mk.get(pos["coin"]), fee_pos)
        if pos.get("limit_oid"):
            res = _settle_resting(st, pos, notes, status_fn, cancel_fn, px, why)
            if res == "closed":
                continue
            if res == "keep":
                keep.append(pos)
                continue
        if not why:
            keep.append(pos)
            continue
        prod = product_fn(pos["coin"]) or {}
        avail = float(held.get(pos["coin"]) or 0)
        base = min(float(pos.get("base") or 0), avail)
        base_s = coinbase_client._floor_inc(base, (prod.get("base_increment") or "0.00000001"))
        if float(base_s or 0) <= 0:
            notes.append(f"cannot sell {pos['coin']}: no coin balance")
            keep.append(pos)
            continue
        pid = pos.get("product_id") or prod.get("product_id")
        if maker_on and why == "target":
            # Rest a post-only sell at the target. It can only fill at or above it, so it fits
            # close-only-in-profit. Any rejection falls through to the market sell below.
            try:
                lpx = _ceil_inc(max(px, float(pos.get("target") or px)),
                                prod.get("quote_increment") or "0.01")
                prev = limit_fn(pid, "SELL", base_s, lpx, post_only=True, preview=True)
                ok, why_prev = _preview_ok(prev)
                placed = limit_fn(pid, "SELL", base_s, lpx, post_only=True, preview=False) if ok else {}
                if ok and placed.get("success"):
                    pos["limit_oid"] = (placed.get("success_response") or {}).get("order_id")
                    pos["limit_px"] = lpx
                    if pos["limit_oid"]:
                        notes.append(f"maker sell {pos['coin']} resting at {lpx}")
                        keep.append(pos)
                        continue
                notes.append(f"maker sell {pos['coin']} not placed ({why_prev if not ok else 'rejected'}); using market")
            except Exception as e:
                notes.append(f"maker sell {pos['coin']} failed {type(e).__name__}; using market")
        try:
            prev = order_fn(pid, "SELL", base_size=base_s, preview=True)
            ok, why_prev = _preview_ok(prev)
            if not ok:
                notes.append(f"sell preview {pos['coin']} blocked: {why_prev}")
                keep.append(pos)
                continue
            placed = order_fn(pid, "SELL", base_size=base_s, preview=False)
        except Exception as e:
            notes.append(f"sell {pos['coin']} failed: {type(e).__name__}: {e}")
            keep.append(pos)
            continue
        if not placed.get("success"):
            err = (placed.get("error_response") or {}).get("message") or "rejected"
            notes.append(f"sell {pos['coin']} rejected: {err}")
            keep.append(pos)
            continue
        oid = (placed.get("success_response") or {}).get("order_id")
        fill = fill_fn(oid) if oid else {}
        filled, value, avg, fees = _fill_numbers(fill)
        status = (fill.get("status") or "").upper()
        if filled <= 0 or status not in ("FILLED", "CANCELLED"):
            notes.append(f"sell {pos['coin']} not filled ({status or 'unknown'}); still holding")
            keep.append(pos)
            continue
        proceeds = value - fees
        pnl = round(proceeds - float(pos["usd"]), 4)
        if pnl <= 0:
            # A fill below the estimate is still a real sale. Record it. Do not pretend it is open.
            notes.append(f"sold {pos['coin']} fill came back {pnl:+.2f} after fees")
        else:
            notes.append(f"sold {pos['coin']} at the {why} {pnl:+.2f}")
        hold_s = int(time.time()) - int(pos.get("opened") or now)
        trade = {
            "coin": pos["coin"], "entry": pos["entry"], "exit": avg or px,
            "usd": pos["usd"], "pnl": pnl,
            "pnl_pct": round(pnl / float(pos["usd"]) * 100, 2) if pos.get("usd") else None,
            "tier": pos.get("tier", "dip"),
            "reason": why, "setup": pos.get("setup"), "order_id": oid, "ctx": pos.get("ctx"),
            "max_dd_pct": round(pos.get("dd", 0.0) * 100, 2),
            "hold_s": hold_s,
            "opened": pos.get("opened"), "closed": int(time.time())}
        st["trades"].append(trade)
        ce.journal_write("close", "live", trade)
        if pos.get("setup") and pos["setup"] != "adopted":
            br = ce.brain_load(BRAIN_FILE)
            ce.brain_record_close(br, pos["setup"], hold_s, pnl, pos["coin"])
            ce.brain_save(br, BRAIN_FILE)
        # A partial fill leaves the rest open.
        left = float(pos.get("base") or 0) - filled
        if left * px >= 1.0 and status != "FILLED":
            pos["base"] = left
            pos["usd"] = round(float(pos["usd"]) * (left / (left + filled)), 4)
            keep.append(pos)
    st["positions"] = keep

    try:
        cash, held, _bal = _cash(balance_fn)
        st["cash"] = round(cash, 4)
    except Exception:
        pass

    n_open = len(st["positions"])
    slots = ce.MAX_OPEN - n_open
    held_coins = {p["coin"] for p in st["positions"]}
    dips_open = sum(1 for p in st["positions"] if p.get("tier", "dip") == "dip")
    early_open = sum(1 for p in st["positions"] if p.get("tier") == "early")
    runner_open = sum(1 for p in st["positions"] if p.get("tier") == "runner")
    penny_open = sum(1 for p in st["positions"] if p.get("tier") == "penny")
    through = 1 if slots <= 0 and (
        ce.entry_room(n_open, "runner", runner_open)
        or ce.entry_room(n_open, "penny", 0, penny_open)) else 0
    buy_budget = max(0, slots) + through
    bought = 0
    equity = cash + sum(float(p.get("base") or 0) * float(p.get("last_px") or p.get("entry") or 0)
                        for p in st["positions"])
    concentrate = ce.should_concentrate(equity, fee)
    prog = ce.daily_progress(st.get("trades") or [], equity, now)
    st["daily"] = prog
    if prog["realized_today"] >= ce.DAILY_TARGET:
        buy_budget = 0
        notes.append(f"daily target ${ce.DAILY_TARGET:.0f} booked (${prog['realized_today']:.2f})")
    if buy_budget > 0 and mk:
        brain = ce.brain_load(BRAIN_FILE)
        for coin, tier in ce.pick_entries(mk, held_coins, news, max(buy_budget, 1) * 4, now,
                                           dip_slots=(ce.MAX_DIP - dips_open) * 4, brain=brain,
                                           allow_runner=True):
            if concentrate and bought >= 1:
                break
            n_open = len(st["positions"])
            if tier not in ("runner", "penny") and n_open >= ce.MAX_OPEN:
                skipped.append(f"{coin} book full; the open seat is for a runner")
                continue
            if tier == "runner" and not ce.entry_room(n_open, "runner", runner_open):
                skipped.append(f"{coin} runner cap {ce.RUNNER_MAX_OPEN} reached"
                               if runner_open >= ce.RUNNER_MAX_OPEN
                               else f"{coin} runner seat already taken")
                continue
            if tier == "penny" and not ce.entry_room(n_open, "penny", 0, penny_open):
                skipped.append(f"{coin} penny cap {ce.PENNY_MAX_OPEN} reached"
                               if penny_open >= ce.PENNY_MAX_OPEN
                               else f"{coin} penny seat already taken")
                continue
            if tier == "dip" and dips_open >= ce.MAX_DIP:
                skipped.append(f"{coin} dip cap {ce.MAX_DIP} reached; slot kept for scalps")
                continue
            if tier == "early" and early_open >= ce.EARLY_MAX_OPEN:
                skipped.append(f"{coin} early cap {ce.EARLY_MAX_OPEN} reached")
                continue
            if tier == "runner":
                # A breakout is at the top of its range. The volume and extension checks already
                # decided it is not a chase, so the pullback gate does not apply.
                if runner_open >= ce.RUNNER_MAX_OPEN:
                    skipped.append(f"{coin} runner cap {ce.RUNNER_MAX_OPEN} reached")
                    continue
                last_run = max((t.get("closed", 0) for t in st["trades"]
                                if t.get("coin") == coin and t.get("tier") == "runner"), default=0)
                if now - last_run < ce.RUNNER_COOLDOWN:
                    skipped.append(f"{coin} runner cooling off")
                    continue
                b = None
            elif tier == "penny":
                if penny_open >= ce.PENNY_MAX_OPEN:
                    skipped.append(f"{coin} penny cap {ce.PENNY_MAX_OPEN} reached")
                    continue
                last_pen = max((t.get("closed", 0) for t in st["trades"]
                                if t.get("coin") == coin and t.get("tier") == "penny"), default=0)
                if now - last_pen < ce.RUNNER_COOLDOWN:
                    skipped.append(f"{coin} penny cooling off")
                    continue
                b = None
            else:
                if bias_fn:
                    b = bias_fn(coin)
                else:
                    try:
                        b = ce.bias_view((hour_fn or ce._hourly)(coin))
                    except Exception:
                        b = None
                ok, why = ce.gate_entry(tier, b)
                if not ok:
                    skipped.append(f"{coin} {why}")
                    continue
            key = ce.brain_key(tier, b["bias"] if b else "any")
            # The chooser keeps a setup HERMES's own live closes prove pays, so a winner is not
            # skipped to wait for the one tuned cell.
            good, fast = ce.payer_flags(brain, key, coin, mk.get(coin))
            if tier != "penny":
                r_ok, r_why = ce.regime_gate(tier, mk.get(coin), good=good, fast=fast)
                if not r_ok:
                    skipped.append(f"{coin} {r_why}")
                    continue
            if not ce.brain_allows(brain, key):
                skipped.append(f"{coin} GBrain paused {key}")
                continue
            if tier == "penny":
                if not ce.penny_ok(mk.get(coin)):
                    skipped.append(f"{coin} penny runner no longer qualifies")
                    continue
            elif not ce.move_ok(mk.get(coin)):
                mv = ce.dollar_move(mk.get(coin))
                skipped.append(f"{coin} moved ${0 if mv is None else mv:.2f}, need ${ce.MIN_MOVE_USD:.0f}")
                continue
            if tier == "scalp":
                skipped.append(f"{coin} scalp banks cents, not a dollar")
                continue
            if tier != "penny" and ce.falling(mk.get(coin)):
                skipped.append(f"{coin} last hour is down")
                continue
            prod = product_fn(coin)
            if not prod:
                skipped.append(f"{coin} no USDC market")
                continue
            seat = live_seat_usd(equity)
            # A dip or scalp must leave a full runner seat. Otherwise the through
            # seat is only a rule, and the cash is already gone.
            # A small account skips that reserve: splitting it cannot pay $5.
            if not concentrate and tier not in ("runner", "penny") and cash - CASH_BUFFER < seat * 2:
                skipped.append(f"{coin} cash reserved for a runner")
                continue
            usd = (cash - CASH_BUFFER) if concentrate else min(seat, cash - CASH_BUFFER)
            usd_s = coinbase_client._floor_inc(usd, prod.get("quote_increment") or "0.01")
            qmin = float(prod.get("quote_min_size") or 1)
            if float(usd_s or 0) < max(ce.MIN_TRADE_USD, qmin):
                notes.append(f"{coin} cash too small for a ${ce.MIN_TRADE_USD:.0f} seat")
                break
            if tier == "penny":
                # The hunt is a 100% run, not a 20% scalp. A seat that cannot net $1
                # even on that run is not opened.
                if ce.capture_on(float(usd_s), ce.PENNY_GOAL, fee) < ce.MIN_BANK_USD:
                    skipped.append(f"{coin} ${float(usd_s):.2f} cannot net ${ce.MIN_BANK_USD:.0f} even on a 100% run")
                    break
            elif ce.capture_on(float(usd_s), 0.20, fee) < ce.MIN_BANK_USD:
                skipped.append(f"{coin} ${float(usd_s):.2f} cannot net ${ce.MIN_BANK_USD:.0f}")
                break
            if tier != "penny" and not ce.pays_dollar(mk.get(coin), float(usd_s), fee):
                skipped.append(f"{coin} swing cannot net ${ce.MIN_BANK_USD:.0f} on ${float(usd_s):.2f}")
                continue
            pid = prod["product_id"]
            try:
                prev = order_fn(pid, "BUY", quote_size=usd_s, preview=True)
                ok, why_prev = _preview_ok(prev)
                if not ok:
                    skipped.append(f"{coin} preview blocked: {why_prev}")
                    continue
                placed = order_fn(pid, "BUY", quote_size=usd_s, preview=False)
            except Exception as e:
                notes.append(f"BUY {coin} failed: {type(e).__name__}: {e}")
                break
            if not placed.get("success"):
                err = (placed.get("error_response") or {}).get("message") or "rejected"
                notes.append(f"BUY {coin} rejected: {err}")
                break
            oid = (placed.get("success_response") or {}).get("order_id")
            fill = fill_fn(oid) if oid else {}
            filled, value, avg, _fees = _fill_numbers(fill)
            status = (fill.get("status") or "").upper()
            if filled <= 0:
                notes.append(f"BUY {coin} not filled ({status or 'unknown'})")
                break
            try:
                cash, held, _bal = _cash(balance_fn)
            except Exception:
                held = {}
            base = min(filled, float(held.get(coin) or filled))
            base_s = coinbase_client._floor_inc(base, prod.get("base_increment") or "0.00000001")
            base = float(base_s or 0)
            if base <= 0 or not avg:
                notes.append(f"BUY {coin} filled but size could not be recorded; check Coinbase")
                break
            r_fr = ce.risk_r(mk.get(coin))
            if tier == "penny":
                # Milestone is +100%. The sale is the trail, not the first dollar.
                gross = ce.PENNY_GOAL
            else:
                gross = (scalp_gross(fee) if tier == "scalp"
                         else ce.RUNNER_GOAL if tier == "runner" else ce.TARGET)
                gross = max(gross, (1 + ce.R_MULT * r_fr) / ((1 - fee) ** 2) - 1)   # target nets at least 2R
                gross = max(gross, ce.gross_for_dollars(float(usd_s), fee))          # and at least $1 after fees
            ctx = ce.entry_context(coin, mk.get(coin), news, b, tier)
            row = {
                "coin": coin, "product_id": pid, "entry": avg, "usd": round(value or float(usd_s), 4),
                "base": base, "tier": tier, "r": r_fr, "opened": int(time.time()),
                "target": round(avg * (1 + gross), 8), "setup": key, "bias": b["bias"] if b else None,
                "order_id": oid, "fee": fee, "ctx": ctx}
            if tier in ("runner", "penny"):
                row["peak"] = avg
            st["positions"].append(row)
            ce.journal_write("open", "live", {
                "coin": coin, "tier": tier, "entry": avg, "usd": round(value or float(usd_s), 4),
                "target": round(avg * (1 + gross), 8), "setup": key, "order_id": oid, "ctx": ctx})
            ce.brain_record_open(brain, key, coin)
            notes.append(f"LIVE BUY {coin} ({tier}) ${float(usd_s):.2f} at {avg}")
            bought += 1
            held_coins.add(coin)
            if tier == "dip":
                dips_open += 1
            if tier == "early":
                early_open += 1
            if tier == "runner":
                runner_open += 1
            if tier == "penny":
                penny_open += 1
            st["cash"] = round(cash, 4)
        ce.brain_save(brain, BRAIN_FILE)

    if not notes:
        held_n = len(st["positions"])
        extra = " +1 runner" if held_n > ce.MAX_OPEN else ""
        n5 = sum(1 for m in mk.values() if ce.move_ok(m) and ce.dollar_move(m) is not None)
        npen = sum(1 for m in mk.values() if ce.penny_ok(m))
        notes.append(f"holding {held_n} of {ce.MAX_OPEN}{extra}; "
                     f"{npen} penny runners up {ce.PENNY_MIN_CHG:.0f}%+; live, closes only in profit"
                     if held_n else
                     f"waiting: {n5} coins moved ${ce.MIN_MOVE_USD:.0f}+, "
                     f"{npen} penny runners up {ce.PENNY_MIN_CHG:.0f}%+, no setup yet")
    if not any(n.startswith("LIVE BUY") or n.startswith("sold ") for n in notes) and any(
            isinstance(m, dict) and m.get("coiling") and not m.get("early") for m in mk.values()):
        notes.append("coils watched, none have started")
    st["skipped"] = skipped[:10]
    st["last_note"] = "; ".join(notes) + (
        f" | skipped {len(skipped)}: " + "; ".join(skipped[:3]) if skipped else "")
    st["universe"] = len(mk)
    save(st)
    return st


def snapshot():
    try:
        st = load()
        st["ok"] = True
        st["equity"] = round(float(st.get("cash") or 0) + sum(
            float(p.get("base") or 0) * float(p.get("last_px") or p.get("entry") or 0)
            for p in st.get("positions") or []), 2)
        st["wins"] = sum(1 for t in st.get("trades") or [] if t.get("pnl", 0) > 0)
        st["brain"] = ce.brain_view(BRAIN_FILE)
        st["config"] = {
            "fraction": ce.FRACTION, "fee_per_side": st.get("fee") or 0.009,
            "target": ce.TARGET, "scalp_target": round(scalp_gross(st.get("fee") or 0.009), 4),
            "max_open": ce.MAX_OPEN, "runner_through": ce.RUNNER_THROUGH, "max_dip": ce.MAX_DIP,
            "close_only_in_profit": True, "paper_only": False, "live_orders": True,
            "quote": "USDC", "runner_arm": ce.RUNNER_ARM, "runner_give": LIVE_RUNNER_GIVE,
            "runner_trail": True, "live_seats": ce.MAX_OPEN + ce.RUNNER_THROUGH,
            "seat_usd": live_seat_usd(st["equity"]), "top_n": st.get("universe") or ce.TOP_N,
            "min_move_usd": ce.MIN_MOVE_USD, "min_capture_usd": ce.MIN_CAPTURE_USD,
            "penny_max_px": ce.PENNY_MAX_PX, "penny_min_chg": ce.PENNY_MIN_CHG,
            "penny_arm": ce.PENNY_ARM, "penny_chase": ce.PENNY_CHASE,
            "daily_target": ce.DAILY_TARGET,
            "payer_min_closed": ce.PAYER_MIN_CLOSED, "min_trade_usd": ce.MIN_TRADE_USD,
            "dex": dex_launches.view()}
        return st
    except Exception as e:
        return {"ok": False, "live": True, "paper_only": False,
                "error": f"{type(e).__name__}: {e}"}


def _sleep_until(seconds):
    """Wait out the pass, but notice a desk STOP within about a second."""
    slept = 0.0
    while slept < seconds and script_on():
        time.sleep(1)
        slept += 1


def engine_loop(every=20):
    while script_on():
        if enabled():
            try:
                result = tick()
                if isinstance(result, dict) and result.get("locked_out"):
                    _sleep_until(every)
                    continue
            except Exception as e:
                try:
                    import traceback
                    with open(os.path.join(HERE, "live_tick_error.txt"), "w", encoding="utf-8") as fh:
                        fh.write(traceback.format_exc())
                    st = load()
                    st["last_note"] = f"live tick error: {type(e).__name__}: {e}"
                    st["last_tick"] = int(time.time())
                    save(st)
                except Exception:
                    pass
        _sleep_until(every)
    print("Coinbase script off. No orders. Exiting.", flush=True)
