"""Manual close from the dashboard, for Coinbase and for MT5 forex.

The Commander picks trades (or presses CLOSE ALL PROFITABLE) and this module
sells or closes them at once. A manual close is the Commander's own choice, so
a selected trade closes even when it is red. CLOSE ALL PROFITABLE only touches
trades that are green at click time, after the real fee on Coinbase.

Coinbase: this module never writes the live book file (coinbase_live.json).
The engine owns that file. Each sale is written to coinbase_manual_closes.json,
and the engine picks it up on its next pass, so the book drops the position
and keeps the real result instead of a zero.
"""
import json
import os
import threading
import time

import coinbase_client
import coinbase_engine as ce

HERE = os.path.dirname(os.path.abspath(__file__))
MANUAL_FILE = os.path.join(HERE, "coinbase_manual_closes.json")
_BUSY = threading.Lock()
KEEP = 100


def _load():
    try:
        with open(MANUAL_FILE, "r", encoding="utf-8") as f:
            rows = json.load(f)
        return rows if isinstance(rows, list) else []
    except (OSError, ValueError):
        return []


def _save(rows):
    tmp = MANUAL_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(rows[-KEEP:], f, indent=1)
    os.replace(tmp, MANUAL_FILE)


def find(coin, opened):
    """The full manual close for this position, or None. A partial fill does not count."""
    for r in reversed(_load()):
        if r.get("partial"):
            continue
        if r.get("coin") == coin and int(r.get("closed") or 0) >= int(opened or 0):
            return r
    return None


def hide_closed(snap):
    """Drop positions the Commander already sold, until the engine catches up."""
    if not isinstance(snap, dict) or not snap.get("positions"):
        return snap
    snap["positions"] = [p for p in snap["positions"] if not find(p.get("coin"), p.get("opened"))]
    return snap


def coinbase_close(coins=None, profitable=False, order_fn=None, fill_fn=None,
                   balance_fn=None, product_fn=None, price_fn=None, fee=None, now=None):
    """Sell the named coins (or every coin that is green) at market. Returns a result per coin."""
    import coinbase_live as cl
    if not _BUSY.acquire(blocking=False):
        return {"ok": False, "error": "a close is already running. Wait for it."}
    try:
        now = int(now or time.time())
        order_fn = order_fn or coinbase_client.place_market
        fill_fn = fill_fn or coinbase_client.wait_fill
        balance_fn = balance_fn or coinbase_client.balances
        product_fn = product_fn or (lambda c: coinbase_client.live_product(c, "USDC"))
        price_fn = price_fn or (lambda c: float(coinbase_client.product_details(
            f"{c}-USDC").get("price") or 0))
        fee = coinbase_client.taker_fee() if fee is None else float(fee)
        wanted = {str(c).upper() for c in (coins or [])}
        if not profitable and not wanted:
            return {"ok": False, "error": "no trades selected"}
        st = hide_closed(cl.load())
        try:
            _cash, held, _bal = cl._cash(balance_fn)
        except Exception as e:
            return {"ok": False, "error": f"balance read failed: {type(e).__name__}: {e}"}
        results = []
        for pos in st.get("positions") or []:
            coin = pos["coin"]
            if not profitable and coin not in wanted:
                continue
            row = {"coin": coin}
            results.append(row)
            try:
                px = float(price_fn(coin) or 0)
            except Exception as e:
                row.update(status="error", detail=f"price read failed: {type(e).__name__}")
                continue
            if px <= 0:
                row.update(status="error", detail="no price")
                continue
            est = cl._net(pos["entry"], px, pos["usd"], pos.get("fee") or fee)
            row["est"] = round(est, 4)
            if profitable and est <= 0:
                row.update(status="skipped", detail="not in profit after fees")
                continue
            prod = product_fn(coin) or {}
            base = min(float(pos.get("base") or 0), float(held.get(coin) or 0))
            base_s = coinbase_client._floor_inc(base, prod.get("base_increment") or "0.00000001")
            if float(base_s or 0) <= 0:
                row.update(status="error", detail="no coin balance to sell")
                continue
            pid = pos.get("product_id") or prod.get("product_id") or f"{coin}-USDC"
            try:
                prev = order_fn(pid, "SELL", base_size=base_s, preview=True)
                ok, why = cl._preview_ok(prev)
                if not ok:
                    row.update(status="error", detail=f"Coinbase refused the preview: {why}")
                    continue
                placed = order_fn(pid, "SELL", base_size=base_s, preview=False)
            except Exception as e:
                row.update(status="error", detail=f"{type(e).__name__}: {e}")
                continue
            if not placed.get("success"):
                err = (placed.get("error_response") or {}).get("message") or "rejected"
                row.update(status="error", detail=f"Coinbase rejected the sale: {err}")
                continue
            oid = (placed.get("success_response") or {}).get("order_id")
            fill = fill_fn(oid) if oid else {}
            fill = fill.get("order") or fill
            filled, value, avg, fees = cl._fill_numbers(fill)
            status = (fill.get("status") or "").upper()
            if filled <= 0:
                row.update(status="error", detail=f"order not filled ({status or 'unknown'}); still holding")
                continue
            part = min(1.0, filled / float(base_s))
            usd_part = float(pos["usd"]) * part
            pnl = round(value - fees - usd_part, 4)
            full = part >= 0.999
            trade = {"coin": coin, "entry": pos["entry"], "exit": avg or px,
                     "usd": round(usd_part, 4), "pnl": pnl,
                     "pnl_pct": round(pnl / usd_part * 100, 2) if usd_part else None,
                     "tier": pos.get("tier", "dip"), "reason": "manual",
                     "setup": pos.get("setup"), "order_id": oid, "ctx": pos.get("ctx"),
                     "hold_s": now - int(pos.get("opened") or now),
                     "opened": pos.get("opened"), "closed": int(time.time())}
            try:
                ce.journal_write("close", "live", trade)
            except Exception:
                pass
            rows = _load()
            rows.append({"coin": coin, "opened": pos.get("opened"), "closed": trade["closed"],
                         "partial": not full, "trade": trade})
            _save(rows)
            row.update(status="closed" if full else "partial", pnl=pnl, order_id=oid,
                       detail="sold" if full else "partly filled; the rest is still held")
        return _summary(results)
    finally:
        _BUSY.release()


def forex_close(mt5, tickets=None, profitable=False):
    """Close the named MT5 tickets (or every one that is green). Verified by reading them back."""
    want = set()
    for t in tickets or []:
        try:
            want.add(int(t))
        except (TypeError, ValueError):
            pass
    if not profitable and not want:
        return {"ok": False, "error": "no trades selected"}
    results = []
    for p in mt5.positions_get() or []:
        if not profitable and p.ticket not in want:
            continue
        row = {"ticket": p.ticket, "symbol": p.symbol}
        results.append(row)
        net = float(p.profit) + float(getattr(p, "swap", 0.0) or 0.0)
        row["est"] = round(net, 2)
        if profitable and net <= 0:
            row.update(status="skipped", detail="not in profit")
            continue
        tick = mt5.symbol_info_tick(p.symbol)
        if tick is None:
            row.update(status="error", detail="no price for this symbol right now")
            continue
        price = tick.bid if p.type == 0 else tick.ask
        otype = mt5.ORDER_TYPE_SELL if p.type == 0 else mt5.ORDER_TYPE_BUY
        last = None
        for fill_mode in (mt5.ORDER_FILLING_IOC, mt5.ORDER_FILLING_FOK, mt5.ORDER_FILLING_RETURN):
            res = mt5.order_send({
                "action": mt5.TRADE_ACTION_DEAL, "symbol": p.symbol, "volume": p.volume,
                "type": otype, "position": p.ticket, "price": price, "deviation": 30,
                "magic": p.magic, "comment": "MANUAL_CLOSE", "type_time": mt5.ORDER_TIME_GTC,
                "type_filling": fill_mode})
            last = res
            if res is not None and res.retcode == mt5.TRADE_RETCODE_DONE:
                break
            if res is not None and res.retcode != getattr(mt5, "TRADE_RETCODE_INVALID_FILL", 10030):
                break
        if last is None or last.retcode != mt5.TRADE_RETCODE_DONE:
            code = None if last is None else last.retcode
            row.update(status="error", detail=f"MT5 refused the close (code {code}): "
                       f"{getattr(last, 'comment', '') or mt5.last_error()}")
            continue
        still = mt5.positions_get(ticket=p.ticket)
        if still:
            row.update(status="error", detail="order accepted but the position is still open")
        else:
            row.update(status="closed", pnl=round(net, 2), detail="closed")
    return _summary(results)


def _summary(results):
    closed = sum(1 for r in results if r.get("status") in ("closed", "partial"))
    errors = sum(1 for r in results if r.get("status") == "error")
    skipped = sum(1 for r in results if r.get("status") == "skipped")
    total = round(sum(r.get("pnl") or 0 for r in results if r.get("status") in ("closed", "partial")), 2)
    if not results:
        msg = "nothing matched. Those trades may already be closed."
    else:
        msg = f"{closed} closed" + (f", {skipped} skipped (not in profit)" if skipped else "") \
              + (f", {errors} failed" if errors else "") + (f". Net {total:+.2f}" if closed else "")
    return {"ok": errors == 0, "closed": closed, "errors": errors, "skipped": skipped,
            "net": total, "results": results, "message": msg}
