"""GBrain - Central learning brain for HERMES trading bot.

Learns from EVERY closed trade on the account (HERMES bot, manual trades placed
from the terminal or phone, and other scripts), using MT5's real net P/L from
trades_journal.jsonl. The live feed calls learn_from_journal() as trades close,
so learning keeps happening even when the bot did not close the trade itself
(take-profit hits, stop-loss hits, manual closes).

Two processes (bot and feed) share learning_memory.json, so every write reloads
the file first and saves atomically; positions are de-duplicated by id.
"""

import json
import os
from datetime import datetime

BUCKETS = ("by_source", "by_symbol", "by_side", "by_hour", "by_entry_type", "by_close_reason", "by_setup", "by_hold")


def hold_bucket(minutes):
    """How long the trade was open. Quick winners and slow bleeders learn separately."""
    try:
        m = float(minutes)
    except (TypeError, ValueError):
        return "unknown"
    if m <= 2:
        return "0-2m"
    if m <= 10:
        return "2-10m"
    if m <= 60:
        return "10-60m"
    return "60m+"

# Entry veto: a setup (entry type + symbol + side) is refused only after it has
# a real record of losing. Until then the brain stays out of the way.
SETUP_MIN_TRADES = 4
SETUP_MAX_WIN_RATE = 0.5
SETUP_HARD_LOSS_USD = -5.0

# Entry-type memory (2026-12-01): the setup veto above is per symbol, so a bad entry type that lost on
# three different symbols was never refused (candle_morning_star: 5 trades, -$79.86, spread over three
# symbols). An entry type that has lost across ALL symbols is now refused everywhere. Manual and test
# tags are not bot entry types and never trigger it.
TYPE_MIN_TRADES = 4
TYPE_MAX_WIN_RATE = 0.5
NOT_BOT_TYPES = ("manual", "StarNet", "HERMES_TEST", "ICT_TEST")
# Any close this red (any source) keeps that symbol and side out of the bot for a while, the same
# cooldown a slow bleeder gets. Only the trades that actually hurt: small losers do not trigger it.
HARD_LOSS_USD = -15.0

# MANUAL LOSSES (2026-12-11, Commander): a manual loss is a test of how to read the indicators, not a
# lesson for the bot. With this False, a manual trade that closes red is left out of every statistic,
# bleed cooldown, setup veto and entry-type veto. Manual WINS still count: they confirm the indicators.
# Set True to bring the old behaviour back.
MANUAL_LOSS_LOGIC = False


def is_manual_trade(t):
    """True for a hand-placed trade: magic 0, source MANUAL, or the manual entry tag.

    A broker stop-out of a manual trade is tagged SCRIPT by the journal but keeps magic 0.
    """
    try:
        if t.get("magic") is not None and int(t.get("magic")) == 0:
            return True
    except (TypeError, ValueError):
        pass
    if str(t.get("source", "")).upper() == "MANUAL":
        return True
    return str(t.get("entry_type") or "").split("|")[0] == "manual"


def is_manual_loss(t):
    """A manual trade that closed red."""
    try:
        return is_manual_trade(t) and float(t.get("profit", 0.0)) < 0
    except (TypeError, ValueError):
        return False


# Slow-bleed memory (2026-11-30): a trade that spends SLOW_RED_MIN minutes or more in the red is
# remembered by symbol and side. The same symbol and side is refused for SLOW_COOLDOWN_H hours, and for
# REPEAT_COOLDOWN_H hours once it has bled REPEAT_N times inside REPEAT_WINDOW_D days. Profit-only
# closing is unchanged: this only keeps the bot out of the next one.
SLOW_RED_MIN = 20.0
SLOW_COOLDOWN_H = 4.0
REPEAT_COOLDOWN_H = 24.0
REPEAT_N = 2
REPEAT_WINDOW_D = 7.0
DD_FLUSH_S = 60.0
DD_MAX_STEP_S = 120.0


def _ts(x):
    """Epoch seconds from a number or an ISO string, else None."""
    if isinstance(x, (int, float)):
        return float(x)
    try:
        return datetime.fromisoformat(str(x)).timestamp()
    except (TypeError, ValueError):
        return None


def setup_key(entry_type, symbol, side):
    """Stable key. Candle suffixes after '|' are not part of the setup."""
    base = str(entry_type or "unknown").split("|")[0]
    return f"{base}|{symbol}|{str(side or '?').upper()}"


def _empty():
    return {
        "total_trades": 0, "wins": 0, "losses": 0, "win_rate": 0.0,
        "avg_win": 0.0, "avg_loss": 0.0, "net_profit": 0.0, "profit_factor": None,
        "big_wins": 0, "top_patterns": [], "last_updated": None,
        "recent_trades": [], "learned_positions": [], "bot_context": {},
        "hard_lessons": [], "slow_bleeds": [], "open_dd": {},
        "manual_losses_ignored": {"n": 0, "net": 0.0},
        **{b: {} for b in BUCKETS}, "insights": [],
    }


class GBrain:
    def __init__(self):
        self.here = os.path.dirname(os.path.abspath(__file__))
        override = os.environ.get("HERMES1_MEMORY", "").strip()
        self.memory_file = override or os.path.join(self.here, "learning_memory.json")
        self.memory = self._load_memory()
        self.recent_trades = self.memory.get("recent_trades", [])[-50:]

    # ---------- storage ----------
    def _load_memory(self):
        default = _empty()
        if os.path.exists(self.memory_file):
            try:
                with open(self.memory_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                for k, v in default.items():
                    data.setdefault(k, v)
                return data
            except Exception:
                return default
        return default

    def _reload(self):
        self.memory = self._load_memory()
        self.recent_trades = self.memory.get("recent_trades", [])[-50:]

    def _save(self):
        try:
            self.memory["last_updated"] = datetime.now().isoformat()
            self.memory["recent_trades"] = self.recent_trades[-50:]
            tmp = self.memory_file + f".{os.getpid()}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.memory, f, indent=2)
            os.replace(tmp, self.memory_file)
        except Exception as e:
            print(f"GBrain save warning: {e}")

    # ---------- learning ----------
    def _apply(self, t):
        m = self.memory
        profit = float(t.get("profit", 0.0))
        m["total_trades"] = int(m["total_trades"]) + 1
        if profit > 0:
            m["wins"] = int(m["wins"]) + 1
            m["avg_win"] = (m["avg_win"] * (m["wins"] - 1) + profit) / m["wins"]
            if profit >= 5.0:
                m["big_wins"] = int(m["big_wins"]) + 1
        else:
            m["losses"] = int(m["losses"]) + 1
            m["avg_loss"] = (m["avg_loss"] * (m["losses"] - 1) + profit) / m["losses"]
        m["win_rate"] = m["wins"] / m["total_trades"]
        m["net_profit"] = round(float(m.get("net_profit", 0.0)) + profit, 2)
        gw = m["avg_win"] * m["wins"]
        gl = -m["avg_loss"] * m["losses"]
        m["profit_factor"] = round(gw / gl, 2) if gl > 0 else None

        keys = {"by_source": t.get("source", "HERMES"), "by_symbol": t.get("symbol", "?"),
                "by_side": t.get("side", "?"), "by_hour": f"{int(t.get('open_hour', 0)):02d}",
                "by_entry_type": t.get("entry_type", "unknown"),
                "by_close_reason": t.get("close_reason", "unknown"),
                "by_setup": setup_key(t.get("entry_type"), t.get("symbol", "?"), t.get("side")),
                "by_hold": hold_bucket(t.get("hold_minutes"))}
        for bucket, key in keys.items():
            s = m[bucket].setdefault(str(key), {"trades": 0, "wins": 0, "net": 0.0})
            s["trades"] += 1
            s["wins"] += 1 if profit > 0 else 0
            s["net"] = round(s["net"] + profit, 2)
            s["win_rate"] = round(s["wins"] / s["trades"], 3)
            s["avg"] = round(s["net"] / s["trades"], 2)
            s["worst"] = round(min(s.get("worst", 0.0), profit), 2)

        pattern = f"{t.get('entry_type', 'unknown')} + {t.get('close_reason', 'unknown')}"
        if profit > 0 and pattern not in m["top_patterns"]:
            m["top_patterns"].append(pattern)
            m["top_patterns"] = m["top_patterns"][-5:]
        self.recent_trades.append(t)
        self._insights()

    def _insights(self):
        """Plain-language lessons from buckets with enough trades to mean something."""
        m, out = self.memory, []
        for bucket, label in (("by_source", "source"), ("by_symbol", "symbol"),
                              ("by_side", "side"), ("by_hour", "open hour"), ("by_hold", "hold time"),
                              ("by_entry_type", "entry type")):
            rows = [(k, v) for k, v in m[bucket].items() if v["trades"] >= 3]
            if len(rows) < 2:
                continue
            best = max(rows, key=lambda kv: kv[1]["avg"])
            worst = min(rows, key=lambda kv: kv[1]["avg"])
            if best[0] != worst[0]:
                out.append(f"Best {label}: {best[0]} (avg ${best[1]['avg']}, "
                           f"{best[1]['win_rate']*100:.0f}% WR, {best[1]['trades']} trades); "
                           f"weakest: {worst[0]} (avg ${worst[1]['avg']}, {worst[1]['trades']} trades)")
        m["insights"] = out

    def learn_from_journal(self, t):
        """Learn from one real closed trade (from trade_journal). Skips duplicates."""
        self._reload()
        pos = int(t["position"])
        if pos in self.memory["learned_positions"]:
            return False
        ctx = self.memory["bot_context"].pop(str(pos), None)
        if ctx:
            t = {**t, **{k: v for k, v in ctx.items() if k not in t or t[k] in (None, "unknown", "HERMES")}}
        if not MANUAL_LOSS_LOGIC and is_manual_loss(t):
            self._ignore_manual_loss(t)
            self.memory.setdefault("open_dd", {}).pop(str(pos), None)
            self.memory["learned_positions"].append(pos)
            self._save()
            return False
        self._apply(t)
        dd = self.memory.setdefault("open_dd", {}).pop(str(pos), None)
        if dd and float(dd.get("red_s", 0.0)) / 60.0 >= SLOW_RED_MIN:
            self._add_bleed(t.get("symbol") or dd.get("symbol"), t.get("side") or dd.get("side"),
                            t.get("entry_type") or dd.get("entry_type"), float(dd["red_s"]) / 60.0,
                            float(dd.get("worst", 0.0)), pos, t.get("closed_at"))
        elif float(t.get("profit", 0.0)) <= HARD_LOSS_USD:
            self._add_bleed(t.get("symbol"), t.get("side"), t.get("entry_type"),
                            float(t.get("hold_minutes") or 0.0), float(t["profit"]), pos, t.get("closed_at"))
        self.memory["learned_positions"].append(pos)
        self._save()
        return True

    def _ignore_manual_loss(self, t):
        """Count a skipped manual loss so the dashboard can show what was left out."""
        row = self.memory.setdefault("manual_losses_ignored", {"n": 0, "net": 0.0})
        row["n"] = int(row.get("n", 0)) + 1
        row["net"] = round(float(row.get("net", 0.0)) + float(t.get("profit", 0.0)), 2)

    def retrain(self, trades):
        """Relearn every statistic from the journal, keeping the bleed memory and open-trade tracking.

        rebuild_from_journal wipes slow_bleeds, hard_lessons and open_dd; this keeps them, then adds one
        bleed for each close at or under HARD_LOSS_USD so those symbol/side pairs are remembered.
        Returns a small summary dict.
        """
        old = self._load_memory()
        keep = {k: old.get(k) for k in ("slow_bleeds", "hard_lessons", "open_dd") if old.get(k)}
        self.rebuild_from_journal(trades)
        self._reload()
        for k, v in keep.items():
            self.memory[k] = v
        added = 0
        for t in sorted(trades, key=lambda r: r.get("closed_at", "")):
            if not MANUAL_LOSS_LOGIC and is_manual_loss(t):
                continue
            if float(t.get("profit", 0.0)) <= HARD_LOSS_USD:
                if self._add_bleed(t.get("symbol"), t.get("side"), t.get("entry_type"),
                                   float(t.get("hold_minutes") or 0.0), float(t["profit"]),
                                   int(t["position"]), t.get("closed_at")):
                    added += 1
        self._save()
        return {"trades": self.memory["total_trades"], "net": self.memory["net_profit"],
                "bleeds": len(self.memory.get("slow_bleeds", [])), "added_hard_loss_bleeds": added}

    def rebuild_from_journal(self, trades):
        """Reset stats and relearn from the full journal (keeps unlearned bot context)."""
        ctx = self._load_memory().get("bot_context", {})
        self.memory = _empty()
        self.memory["bot_context"] = ctx
        self.recent_trades = []
        for t in sorted(trades, key=lambda r: r.get("closed_at", "")):
            c = self.memory["bot_context"].pop(str(t["position"]), None)
            if c:
                t = {**t, **{k: v for k, v in c.items() if k not in t or t[k] in (None, "unknown", "HERMES")}}
            if not MANUAL_LOSS_LOGIC and is_manual_loss(t):
                self._ignore_manual_loss(t)
            else:
                self._apply(t)
            self.memory["learned_positions"].append(int(t["position"]))
        self._save()

    def record_trade(self, trade: dict):
        """Called by hermes.py when it closes a trade.

        With a 'position' id it only saves the bot's context (entry type, candle
        pattern); the real result is learned from MT5 by the journal, so nothing
        is counted twice. Without a position id it counts directly (old callers).
        """
        self._reload()
        if trade.get("position"):
            pos = str(int(trade["position"]))
            if int(pos) not in self.memory["learned_positions"]:
                self.memory["bot_context"][pos] = {k: trade[k] for k in ("entry_type", "candle_pattern")
                                                    if trade.get(k)}
                self._save()
            return round(self.memory["win_rate"] * 100, 1)
        self._apply(trade)
        self._save()
        return round(self.memory["win_rate"] * 100, 1)

    def remember_lesson(self, lesson):
        """Store one hard lesson. A repeated position id is not written twice."""
        self._reload()
        lessons = self.memory.setdefault("hard_lessons", [])
        pos = lesson.get("position")
        if any(item.get("position") == pos for item in lessons):
            return False
        lessons.append(dict(lesson))
        note = lesson.get("lesson")
        if note and note not in self.memory.get("insights", []):
            self.memory.setdefault("insights", []).append(note)
        self._save()
        return True

    # ---------- slow-bleed memory ----------
    def _add_bleed(self, symbol, side, entry_type, red_min, worst_usd, position=None, at=None):
        """Append one slow bleeder (caller saves). A repeated position id is not written twice."""
        bleeds = self.memory.setdefault("slow_bleeds", [])
        if position is not None and any(b.get("position") == position for b in bleeds):
            return False
        when = _ts(at) or datetime.now().timestamp()
        bleeds.append({"symbol": symbol, "side": str(side or "?").upper(),
                       "entry_type": str(entry_type or "unknown").split("|")[0],
                       "red_min": round(float(red_min), 1), "worst_usd": round(float(worst_usd), 2),
                       "position": position, "at": when})
        del bleeds[:-50]
        note = (f"Slow bleeder: {symbol} {str(side or '?').upper()} sat red {red_min:.0f} min "
                f"(worst ${worst_usd:.2f}). Avoid that symbol and side for a while.")
        ins = self.memory.setdefault("insights", [])
        if note not in ins:
            ins.append(note)
            del ins[:-30]
        return True

    def remember_slow_bleed(self, symbol, side, entry_type, red_min, worst_usd, position=None, at=None):
        """Store one slow bleeder right now (also used to seed lessons from trades still open)."""
        self._reload()
        added = self._add_bleed(symbol, side, entry_type, red_min, worst_usd, position, at)
        if added:
            self._save()
        return added

    def note_open(self, ticket, symbol, side, entry_type, profit, now=None):
        """Called every bot cycle for each open trade: adds up the time spent red and the worst P/L.

        Kept in memory and flushed to learning_memory.json at most every DD_FLUSH_S seconds."""
        try:
            now = float(now) if now is not None else datetime.now().timestamp()
            cache = getattr(self, "_dd", None)
            if cache is None:
                self._dd, self._dd_flushed = {}, 0.0
                self._reload()
                for k, v in self.memory.get("open_dd", {}).items():
                    self._dd[k] = dict(v)
                cache = self._dd
            key = str(int(ticket))
            row = cache.get(key)
            if row is None:
                row = cache[key] = {"symbol": symbol, "side": str(side).upper(),
                                    "entry_type": str(entry_type or "unknown").split("|")[0],
                                    "worst": 0.0, "red_s": 0.0, "last": now}
            step = max(0.0, min(now - float(row.get("last", now)), DD_MAX_STEP_S))
            if float(profit) < 0:
                row["red_s"] = float(row.get("red_s", 0.0)) + step
            row["worst"] = min(float(row.get("worst", 0.0)), float(profit))
            row["last"] = now
            if now - self._dd_flushed >= DD_FLUSH_S:
                self.flush_open(now)
        except Exception as e:
            print(f"GBrain note_open warning: {e}")

    def flush_open(self, now=None):
        """Write the tracked open trades to learning_memory.json (drops trades no longer tracked)."""
        cache = getattr(self, "_dd", None)
        if cache is None:
            return
        self._dd_flushed = float(now) if now is not None else datetime.now().timestamp()
        # A trade not updated for 5 minutes has closed: stop tracking it.
        for k in [k for k, v in cache.items() if self._dd_flushed - float(v.get("last", 0.0)) > 300.0]:
            cache.pop(k, None)
        self._reload()
        learned = set(self.memory.get("learned_positions", []))
        self.memory["open_dd"] = {k: dict(v) for k, v in cache.items() if int(k) not in learned}
        self._save()

    def forget_open(self, ticket):
        """Stop tracking a closed trade (the journal learning turns it into a bleed if it was slow)."""
        cache = getattr(self, "_dd", None)
        if cache is not None:
            cache.pop(str(int(ticket)), None)

    def drawdown_verdict(self, symbol, side, now=None):
        """(allowed, reason). Refuses a symbol and side that recently bled slowly. Fails open."""
        try:
            self._reload()
            now = float(now) if now is not None else datetime.now().timestamp()
            side = str(side or "?").upper()
            rows = [b for b in self.memory.get("slow_bleeds", [])
                    if b.get("symbol") == symbol and b.get("side") == side and _ts(b.get("at")) is not None]
            if not rows:
                return True, "dd_clear"
            recent = [b for b in rows if now - _ts(b["at"]) <= REPEAT_WINDOW_D * 86400.0]
            hours = REPEAT_COOLDOWN_H if len(recent) >= REPEAT_N else SLOW_COOLDOWN_H
            last = max(_ts(b["at"]) for b in rows)
            left = hours * 3600.0 - (now - last)
            if left > 0:
                return False, (f"slow_bleed_cooldown ({len(recent)} bleed(s) in {REPEAT_WINDOW_D:.0f}d, "
                               f"{left / 3600.0:.1f}h left)")
            return True, "dd_clear"
        except Exception as e:
            return True, f"dd_error:{e}"

    def type_verdict(self, entry_type):
        """(allowed, reason). Refuses a bot entry type that has lost across all symbols. Fails open."""
        try:
            base = str(entry_type or "unknown").split("|")[0]
            if base.startswith(NOT_BOT_TYPES):
                return True, "type_not_bot"
            self._reload()
            n = w = 0
            net = 0.0
            for k, v in self.memory.get("by_entry_type", {}).items():
                if str(k).split("|")[0] == base:
                    n += int(v.get("trades", 0))
                    w += int(v.get("wins", 0))
                    net += float(v.get("net", 0.0))
            if n < TYPE_MIN_TRADES:
                return True, f"type_learning:{n}"
            if net < 0 and w / n < TYPE_MAX_WIN_RATE:
                return False, f"type_veto:{base} {n}t {w / n * 100:.0f}%WR net ${net:.2f}"
            return True, f"type_ok:{n}t net ${net:.2f}"
        except Exception as e:
            return True, f"type_error:{e}"

    def entry_verdict(self, entry_type, symbol, side):
        """Return (allowed, reason). Refuses only a setup with a proven losing record.

        Fails open: unknown setups, thin history or any error allow the entry,
        so a learning bug can never freeze the bot.
        """
        try:
            dd_ok, dd_why = self.drawdown_verdict(symbol, side)
            if not dd_ok:
                return False, dd_why
            ty_ok, ty_why = self.type_verdict(entry_type)
            if not ty_ok:
                return False, ty_why
            self._reload()
            row = self.memory.get("by_setup", {}).get(setup_key(entry_type, symbol, side))
            if not row or row.get("trades", 0) < SETUP_MIN_TRADES:
                n = 0 if not row else row.get("trades", 0)
                return True, f"brain_learning:{n}"
            if row["net"] < 0 and row["win_rate"] < SETUP_MAX_WIN_RATE:
                return False, (f"brain_veto:{row['trades']}t {row['win_rate']*100:.0f}%WR "
                               f"net ${row['net']:.2f}")
            if row.get("worst", 0.0) <= SETUP_HARD_LOSS_USD and row["avg"] < 0:
                return False, f"brain_veto_hard_loss:{row['worst']:.2f}"
            return True, f"brain_ok:{row['trades']}t net ${row['net']:.2f}"
        except Exception as e:
            return True, f"brain_error:{e}"

    def get_stats(self):
        return self.memory.copy()

    def get_recent_win_rate(self, n=5):
        if not self.recent_trades:
            return 0.0
        recent = self.recent_trades[-n:]
        return sum(1 for t in recent if float(t.get("profit", 0)) > 0) / len(recent)
