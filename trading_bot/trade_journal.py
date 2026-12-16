"""HERMES trade journal.

MT5's own deal history is the source of truth. Every closed position on the
account is written once to trades_journal.jsonl, tagged by who placed it:

    HERMES   magic 234006-234013 (hermes.py)
    MANUAL   magic 0, opened from the desktop terminal, mobile app or web
    SCRIPT   any other magic (tests, older bots)

Each newly closed trade is also fed to GBrain so the learning covers manual
trades as well as bot trades. Safe to call repeatedly: positions already in the
journal are skipped. The caller must hold any MT5 lock and have MT5 initialized.
"""
import json
import os
from collections import defaultdict
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
JOURNAL = os.path.join(HERE, "trades_journal.jsonl")
if os.environ.get("HERMES1_JOURNAL", "").strip():
    JOURNAL = os.environ["HERMES1_JOURNAL"]

# hermes.py hands out one magic per symbol (234006 and up) and speed mode uses 235001.
# The old set stopped at 234013, so every trade on the newer symbols was tagged SCRIPT.
# HERMES1 chart instances use 241000-241799, one magic per symbol, on that terminal's account.
HERMES_MAGICS = set(range(234006, 234031)) | {235001} | set(range(241000, 241800))
BOT_COMMENT_TAGS = ("HERMES|", "HERMES_SPEED", "HERMES1")
OPEN_REASON = {0: "desktop", 1: "mobile", 2: "web", 3: "expert"}
CLOSE_REASON = {0: "manual_desktop", 1: "manual_mobile", 2: "manual_web", 3: "bot_exit",
                4: "stop_loss", 5: "take_profit", 6: "stop_out", 7: "rollover"}


def classify(magic, reason, comment=""):
    if magic in HERMES_MAGICS:
        return "HERMES"
    comment = comment or ""
    if comment == "HERMES" or comment.startswith(BOT_COMMENT_TAGS):
        return "HERMES"
    if magic == 0 and reason in (0, 1, 2):
        return "MANUAL"
    return "SCRIPT"


def entry_type_from_comment(comment):
    """hermes.py stamps 'HERMES|<entry_type>' on entries; older entries say just 'HERMES'."""
    if comment and (comment.startswith("HERMES|") or comment.startswith("HERMES1|")):
        return comment.split("|", 1)[1] or "unknown"
    return None


def _logged_ids():
    ids = set()
    if os.path.exists(JOURNAL):
        with open(JOURNAL, encoding="utf-8") as f:
            for line in f:
                try:
                    ids.add(int(json.loads(line)["position"]))
                except (ValueError, KeyError, TypeError):
                    pass
    return ids


def read_journal(limit=None):
    rows = []
    if os.path.exists(JOURNAL):
        with open(JOURNAL, encoding="utf-8") as f:
            for line in f:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    pass
    rows.sort(key=lambda r: r.get("closed_at", ""), reverse=True)
    return rows[:limit] if limit else rows


def build_closed_trades(deals):
    """Group MT5 deals by position into one record per fully closed position."""
    by_pos = defaultdict(list)
    for d in deals:
        if d.position_id:
            by_pos[d.position_id].append(d)
    out = []
    for pos_id, ds in by_pos.items():
        ds.sort(key=lambda x: x.time)
        ins = [d for d in ds if d.entry == 0]
        outs = [d for d in ds if d.entry in (1, 3)]
        if not ins or not outs:
            continue
        vol_in = sum(d.volume for d in ins)
        vol_out = sum(d.volume for d in outs)
        if vol_out + 1e-9 < vol_in:
            continue  # still partly open
        first, last = ins[0], outs[-1]
        net = sum(d.profit + d.commission + d.swap + getattr(d, "fee", 0.0) for d in ds)
        gross = sum(d.profit for d in ds)
        opened = datetime.fromtimestamp(first.time)
        closed = datetime.fromtimestamp(last.time)
        out.append({
            "position": int(pos_id),
            "source": classify(first.magic, first.reason, first.comment),
            "opened_via": OPEN_REASON.get(first.reason, f"reason_{first.reason}"),
            "magic": int(first.magic),
            "symbol": first.symbol,
            "side": "BUY" if first.type == 0 else "SELL",
            "volume": round(vol_in, 2),
            "open_price": round(sum(d.price * d.volume for d in ins) / vol_in, 5),
            "close_price": round(sum(d.price * d.volume for d in outs) / vol_out, 5),
            "opened_at": opened.isoformat(timespec="seconds"),
            "closed_at": closed.isoformat(timespec="seconds"),
            "hold_minutes": round((closed - opened).total_seconds() / 60, 1),
            "open_hour": opened.hour,
            "close_reason": CLOSE_REASON.get(last.reason, f"reason_{last.reason}"),
            "entry_type": entry_type_from_comment(first.comment)
                          or ("manual" if first.magic == 0 else (first.comment or "unknown")),
            "gross": round(gross, 2),
            "profit": round(net, 2),
            "comment": first.comment,
        })
    out.sort(key=lambda r: r["closed_at"])
    return out


def sync(mt5, brain=None, days=None):
    """Append newly closed positions to the journal and teach GBrain. Returns new rows."""
    start = datetime(2020, 1, 1) if days is None else datetime.now() - timedelta(days=days)
    deals = mt5.history_deals_get(start, datetime.now() + timedelta(days=1)) or []
    known = _logged_ids()
    new = [t for t in build_closed_trades(deals) if t["position"] not in known]
    if new:
        with open(JOURNAL, "a", encoding="utf-8") as f:
            for t in new:
                f.write(json.dumps(t) + "\n")
    if brain is not None:
        for t in new:
            brain.learn_from_journal(t)
    return new


def open_positions(mt5):
    rows = []
    for p in mt5.positions_get() or []:
        rows.append({
            "position": int(p.ticket), "source": classify(p.magic, p.reason, p.comment),
            "symbol": p.symbol, "side": "BUY" if p.type == 0 else "SELL",
            "volume": p.volume, "open_price": p.price_open, "current": p.price_current,
            "opened_at": datetime.fromtimestamp(p.time).isoformat(timespec="seconds"),
            "profit": round(p.profit, 2), "status": "OPEN",
        })
    return rows
