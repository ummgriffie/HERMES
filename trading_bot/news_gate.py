"""News and sentiment gate for HERMES entries.

ROYAL RESEARCH writes news_context.json; this module only reads it. It is a
veto, never a signal: it can refuse an entry, it cannot create one.

File shape (UTC times):
{
  "updated_at": "2026-11-25T16:00:00Z",
  "events": [{"time": "2026-11-25T18:00:00Z", "currency": "USD",
              "impact": "high", "title": "FOMC minutes"}],
  "sentiment": {"USD": -0.2, "EUR": 0.1, "XAU": 0.4, "RISK": -0.5},
  "sources": ["https://..."]
}
Sentiment is bullishness per currency, -1 to +1.

Missing or stale data fails OPEN with a reason, so a dead research feed never
freezes the bot. The reason lets the caller log it.
"""

import json
import os
from datetime import datetime, timedelta, timezone

from placement import currency_signs

BLACKOUT_BEFORE_MIN = 30
BLACKOUT_AFTER_MIN = 30
STALE_HOURS = 8
NET_BLOCK = 0.8  # net sentiment against the trade at or beyond this refuses it

HERE = os.path.dirname(os.path.abspath(__file__))
CONTEXT_FILE = os.path.join(HERE, "news_context.json")
PLAN_FILE = os.path.join(HERE, "week_plan.json")
PLAN_EVENT_HOURS = 12 * 24   # a dated calendar does not rot in 8 hours
PLAN_MOOD_HOURS = 36         # sentiment does


def _parse(ts):
    try:
        s = str(ts).strip().replace("Z", "+00:00")
        d = datetime.fromisoformat(s)
    except (TypeError, ValueError):
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def load_context(path=CONTEXT_FILE):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def load_plan(path=PLAN_FILE):
    """The week plan, or None. Dated events in it stay usable for PLAN_EVENT_HOURS."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _fresh_doc(doc, now, hours):
    if not doc:
        return False
    updated = _parse(doc.get("updated_at"))
    if updated is None:
        return False
    return timedelta(0) <= now - updated <= timedelta(hours=hours)


def _blackout(events, keys, now):
    for ev in events or []:
        if str(ev.get("impact", "")).lower() != "high":
            continue
        if str(ev.get("currency", "")).upper() not in keys:
            continue
        t = _parse(ev.get("time"))
        if t is None:
            continue
        if t - timedelta(minutes=BLACKOUT_BEFORE_MIN) <= now <= t + timedelta(minutes=BLACKOUT_AFTER_MIN):
            return f"news_blackout:{ev.get('currency')}:{str(ev.get('title', ''))[:30]}"
    return ""


def _relevant(symbol, direction):
    """Currencies whose news moves this trade. Gold and indexes also feel USD."""
    signs = currency_signs(symbol, direction)
    keys = set(signs)
    if "XAU" in keys or "RISK" in keys:
        keys.add("USD")
    return signs, keys


def verdict(symbol, direction, ctx, now=None):
    """Return (allowed, reason). reason is always a short plain tag.

    A fresh news_context.json still wins. When that file is stale, week_plan.json
    still blackouts dated high-impact events for PLAN_EVENT_HOURS, and still
    applies sentiment for PLAN_MOOD_HOURS. Missing data fails open.
    """
    now = now or datetime.now(timezone.utc)
    plan = load_plan()
    ctx_fresh = _fresh_doc(ctx, now, STALE_HOURS)
    plan_events = _fresh_doc(plan, now, PLAN_EVENT_HOURS)
    plan_mood = _fresh_doc(plan, now, PLAN_MOOD_HOURS)
    if not ctx_fresh and not plan_events and not plan_mood:
        if not ctx and not plan:
            return True, "news_unavailable"
        return True, "news_stale"
    signs, keys = _relevant(symbol, direction)
    if not keys:
        return True, "news_not_applicable"

    events = []
    if ctx_fresh:
        events.extend(ctx.get("events") or [])
    if plan_events:
        events.extend((plan or {}).get("events") or [])
    why = _blackout(events, keys, now)
    if why:
        return False, why

    if ctx_fresh:
        sent = (ctx or {}).get("sentiment") or {}
        tag = "news_ok"
    elif plan_mood:
        sent = (plan or {}).get("sentiment") or {}
        tag = "plan_ok"
    else:
        sent = {}
        tag = "calendar_ok"
    score = 0.0
    for ccy, sign in signs.items():
        try:
            score += sign * float(sent.get(ccy, 0.0))
        except (TypeError, ValueError):
            pass
    if score <= -NET_BLOCK:
        return False, f"sentiment_against:{score:+.2f}"
    return True, f"{tag}:{score:+.2f}"
