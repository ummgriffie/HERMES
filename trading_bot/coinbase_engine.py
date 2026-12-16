"""HERMES Coinbase engine: PAPER ONLY.

Rules (the Commander's):
  - universe: the TOP_N most liquid Coinbase coins (coinbase_client.coins(), biggest 24h
    USD volume first), scanned in rotating batches into a market cache. Fresh Coinbase
    listings and DEX launches that already have a USDC book are forced onto every pass.
    A buy is allowed only when the coin has moved at least MIN_MOVE_USD dollars
    (5-hour range or 24h dollar change, whichever is larger). The exception is a
    penny coin under $1 that is already up PENNY_MIN_CHG percent or more. Those
    runs go from near 0 past 100%, and the ones that keep going have reached 1100%.
  - BUY THE DIP, SELL THE PEAK:
      * DIP tier: a coin that was oversold (Williams %R <= -80) and just turned up, and moves
        enough to matter. Target +5% gross.
      * SCALP tier: when no dip setup exists, a coin that is down in its range (%R <= -60) and
        ticking up takes the open slot with a smaller +1.5% target, so capital is working
        almost all the time.
      * EARLY tier: a coin that coiled (recent range much tighter than the prior window)
        and whose first up-bars are just expanding. Bought before the 12-bar move is
        already large, one early position at a time, same +5% target, sold only in profit.
        A coil that has not started is watched, not bought.
      * PEAK sell: any position that is up after fees by PEAK_MIN_NET and has reached the
        overbought zone (%R >= -20) is sold there, before it can roll over.
  - up to MAX_OPEN positions at once, each 20% of equity, one position per coin. One open
    trade no longer blocks the book. One runner may still buy when those slots are full.
  - close ONLY in profit (net of fees); no stop loss ever closes a trade
  - NEWS EDGE: crypto_news.json ranks the picks. A coin on the "moon" list gets priority,
    a coin on "avoid" or with a strongly negative score is skipped, and a bearish market
    mood turns the scalp tier off. News older than NEWS_MAX_AGE is ignored. week_plan.json
    beside it keeps the hunt and avoid lists for 12 days when that file goes stale.
    Plan scores are used for 36 hours only. A headline never creates an entry by itself.
  - DAILY TARGET: realized profit is tracked against DAILY_TARGET ($200). The live
    book stops new buys once today's realized profit reaches it. When one live
    seat cannot turn a 20% move into $1, the deployable cash goes into one
    $5-mover instead of being split into seats that pay cents.
  - DOLLAR BANK: helpers below are what the live book uses so a close adds at
    least $1 when the seat can make it. A 6-cent scalp is not a win.

The same market cache feeds the dashboard's coin strength meter, trend signals and hints.
No order is ever sent to Coinbase from this file. There is no live path here.
State lives in coinbase_paper.json next to the bot.
"""
import json
import os
import statistics
import threading
import time
import urllib.error
from concurrent.futures import ThreadPoolExecutor

import coinbase_client
import dex_launches
import hmm_regime
import rug_guard

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(HERE, "coinbase_paper.json")
NEWS_FILE = os.path.join(HERE, "crypto_news.json")
LOCK = threading.Lock()
MARKET_LOCK = threading.Lock()

FRACTION = 0.20          # of equity per position
MAX_OPEN = 5             # positions open at once
MAX_DIP = 3              # dip positions allowed at once; the rest of MAX_OPEN is kept for scalps
MIN_DRIFT = 0.0012       # mean close-to-close move per 5-minute bar a coin needs (0.12%)
MIN_MOVE_USD = 5.0       # recent dollar swing a coin must show before it can be bought
MIN_CAPTURE_USD = 5.0    # a 20% move on one seat must be worth this, or the book concentrates
MIN_BANK_USD = 1.0       # a live close must add at least a dollar when the seat can make one
CENTS_FLOOR = 0.07       # more than $0.06; only a seat that cannot reach $1 uses this
BULL_RUN_SCORE = 0.3     # a news score at or above this lets a slow coin through anyway
FEE = 0.004              # per side, taker estimate, charged in paper too
TARGET = 0.05            # dip tier: gross move; nets about +4.2% after both fees
SCALP_TARGET = 0.015     # scalp tier: nets about +0.7% after both fees
SCALP_MIN_RANGE = 0.0025 # mean 5-minute range a coin needs for a scalp
SCALP_WR = -60.0         # scalp entries must be at or below this and ticking up
PEAK_MIN_NET = 0.006     # a peak sell must net at least this fraction of the stake
DAILY_TARGET = 200.0     # the Commander's daily goal, tracked not guaranteed
NEWS_MAX_AGE = 6 * 3600  # seconds before news is considered stale
BRAIN_FILE = os.path.join(HERE, "crypto_brain.json")
EARLY_FILE = os.path.join(HERE, "crypto_early.json")
MARKET_FILE = os.path.join(HERE, "crypto_market.json")
MARKET_FILE_MAX_AGE = 180  # seconds; older readings are not shown as signals
BIAS_POS_MAX = {"bull": 0.60, "mixed": 0.40, "bear": 0.20}  # highest allowed spot in the 24h range
HOURS_NEEDED = 80        # hourly bars read to build the daily and 4-hour candles
BRAIN_MIN_OPENED = 4     # GBrain judges a setup after this many entries
BRAIN_MIN_CLOSE_RATE = 0.4  # and vetoes it when fewer than this share has closed in profit
BRAIN_COIN_MIN_CLOSED = 2   # a coin needs this many closed trades before its history reorders picks
BRAIN_FAST_HOLD_S = 6 * 3600   # a coin that closes in profit this fast is picked first
BRAIN_SLOW_HOLD_S = 24 * 3600  # a coin that ties money up this long is picked last
JOURNAL_FILE = os.environ.get("HERMES_JOURNAL_FILE") or os.path.join(HERE, "crypto_journal.jsonl")
JOURNAL_LOCK = threading.Lock()
NEWS_BLOCK = -0.5        # a news score at or below this blocks an entry
MOOD_NO_SCALP = -0.85    # market mood at or below this turns the scalp tier off (loosened from -0.6)
SOCIAL_NAME = "crypto_social.json"  # X/Twitter bull-run signals, kept beside the news file
PLAN_NAME = "week_plan.json"        # standing week hunt/avoid, kept beside the news file
PLAN_LIST_AGE = 12 * 24 * 3600      # moon and avoid lists survive a missed refresh
PLAN_SCORE_AGE = 36 * 3600          # numeric scores do not
# SNIPER entries: buy only after the bounce is proven, so a trade starts near its low, not mid-fall.
SNIPER = True
SNIPER_BARS = 12            # 5-minute bars (1 hour) the recent low is measured over
SNIPER_LOW_AGE = 2          # the 1-hour low must be at least this many bars old (not still sinking)
SNIPER_MIN_OFF_LOW = 0.002  # price must already be this far above that low (a real bounce)
SNIPER_MAX_OFF_LOW = 0.025  # ...but not further: past this it is chasing, not sniping
SNIPER_MAX_FALL = 0.03      # a coin down more than this over the last hour is a falling knife
SNIPER_COIN_DD = 0.08       # a coin that sank this far under a past entry is shelved...
SNIPER_DD_COOLDOWN = 3 * 86400  # ...for this long
SNIPER_DD_NOTE = 0.01       # drawdown must grow by this much before the brain is rewritten
WR_LEN = 14
OVERSOLD = -80.0
OVERBOUGHT = -20.0
MIN_TRADE_USD = 1.0
GRANULARITY = "FIVE_MINUTE"
CANDLE_BARS = 60         # 5-minute bars kept per coin (5 hours)
TOP_N = 250              # liquid coins tracked: every tradable USDC coin (223 on 2026-12-03)
MIN_RANGE = 0.004        # mean 5-minute high-low range a coin needs for a dip entry
COIL_QUIET = 15          # bars of the tight window
COIL_PRIOR = 18          # bars it is compared with
COIL_TIP = 3             # last bars, where the expansion has to start
COIL_RATIO = 0.55        # quiet range must be at most this fraction of the prior range
IGNITE_RATIO = 1.35      # tip range versus the quiet range, the first expansion
EARLY_MAX_CHG = 0.025    # a 12-bar move already this large was missed
EARLY_MIN_PRIOR = 0.0025 # the prior window must prove the coin can actually move
EARLY_MAX_OPEN = 1       # one before-the-move position, so it does not fill the book
# RUNNER tier: a coin that is already breaking out on heavy volume (the +50% / +100% movers).
# It is bought on the breakout bar, not on a dip, and it is held with a profit-only trailing exit.
RUNNER_BARS = 48         # 5-minute bars (4 hours) the breakout has to clear and the volume is compared with
RUNNER_BODY = 0.015      # the breakout bar must close at least this far above its open
RUNNER_VOL_X = 3.0       # breakout bar volume versus the median bar before it
RUNNER_MAX_PRIOR = 0.10  # the hour before the breakout bar may not already be up this much
RUNNER_MAX_EXT = 0.25    # nor may price be this far off its 1-hour low (that is chasing)
RUNNER_MAX_OPEN = 2      # runners held at once
RUNNER_THROUGH = 1       # one runner may buy when the regular MAX_OPEN slots are already full
RUNNER_ARM = 0.15        # the trailing exit arms once the trade is up this much, gross
RUNNER_GIVE = 0.35       # ...and sells when this share of the peak gain has been given back
RUNNER_MIN_LOCK = 0.015  # the trail never sits below entry + this, so a trail exit is always a net win
RUNNER_GOAL = 0.50       # the move the dashboard shows as the goal; the exit itself is the trail
RUNNER_COOLDOWN = 1800   # seconds before the same coin can be bought as a runner again
HOT_N = 8                # fastest 24h movers scanned on EVERY pass, even outside the top-volume pool
HOT_MIN_CHG = 5.0        # percent 24h change a coin needs to make the hot list
# PENNY lane: a coin under $1 that is already up 20% or more. A $5 price swing
# cannot happen here, and that is not the move. These are the runs that go from
# near 0 past 100%, and the ones that keep going have reached 1100%.
PENNY_MAX_PX = 1.0       # under $1. A coin at $1 or more still needs the $5 dollar swing.
PENNY_MIN_CHG = 20.0     # 24h percent. This is the ignition, not a 5% wiggle.
PENNY_CHASE = 300.0      # already up this much in 24h is the move, not the entry
PENNY_GOAL = 1.00        # milestone from our entry: +100%. The sale is the trail, not this price.
PENNY_ARM = 1.00         # trail arms only after +100%, so a small bounce is not a sale
PENNY_GIVE = 0.45        # share of the peak gain a penny runner may give back
PENNY_MIN_LOCK = 0.40    # trail never sits below entry + this
PENNY_MAX_OPEN = 1       # one penny runner. The cash goes to the strongest, not five dead seats.
PENNY_SCAN = 12          # penny runners forced onto every pass
# 2R rule: R is the distance from entry down to the 1-hour structural low (where a stop would sit).
# HERMES has no stop loss, so R is a planned risk measure. No trade is closed until the profit,
# after both fees, is at least R_MULT times R, and every target is raised to that level.
R_MULT = 2.0
R_MIN = 0.005            # R is never smaller than this fraction of the entry price
R_MAX = 0.04             # ...nor larger, so a wide-range breakout does not need a 50% exit
BATCH = 250              # coins scanned per pass. Closed bars are cached, so most passes refetch nothing.
FRESH_SECONDS = 600      # a reading older than this is not used for an entry
LIVE = False             # paper only. Nothing here can place a real order.
SECONDS = {"FIVE_MINUTE": 300, "FIFTEEN_MINUTE": 900, "ONE_HOUR": 3600}

MARKET = {}              # coin -> latest metrics (with "ts")
_CURSOR = {"i": 0}


# ------------------------------------------------------------ pure decisions
def williams_r(highs, lows, closes, length=WR_LEN):
    """Williams %R of the last bar, 0 to -100. None if not enough bars."""
    if len(closes) < length:
        return None
    hh = max(highs[-length:])
    ll = min(lows[-length:])
    if hh == ll:
        return None
    return -100.0 * (hh - closes[-1]) / (hh - ll)


def ema_series(vals, n):
    k = 2.0 / (n + 1)
    out, e = [], None
    for v in vals:
        e = v if e is None else v * k + e * (1 - k)
        out.append(e)
    return out


def metrics(candles_oldest_first):
    """Everything the engine and the dashboard read from a coin's recent 5-minute bars."""
    c = candles_oldest_first
    if len(c) < WR_LEN + 2:
        return None
    highs = [x["high"] for x in c]
    lows = [x["low"] for x in c]
    closes = [x["close"] for x in c]
    prev = williams_r(highs[:-1], lows[:-1], closes[:-1])
    now = williams_r(highs, lows, closes)
    if now is None:
        return None
    up = closes[-1] > closes[-2]
    turned = prev is not None and prev <= OVERSOLD and up
    recent = c[-24:]
    rng = statistics.mean((x["high"] - x["low"]) / x["close"] for x in recent)
    rc = [x["close"] for x in recent]
    drift = statistics.mean(abs(b / a - 1) for a, b in zip(rc[:-1], rc[1:]) if a) if len(rc) > 1 else 0.0
    e9, e21 = ema_series(closes, 9)[-1], ema_series(closes, 21)[-1]
    gap = (e9 - e21) / e21 if e21 else 0.0
    trend = "UP" if gap > 0.0005 else "DOWN" if gap < -0.0005 else "FLAT"
    chg_1h = closes[-1] / closes[-13] - 1 if len(closes) > 13 and closes[-13] else None
    last = c[-1]
    span = last["high"] - last["low"]
    wick = min(last["open"], last["close"]) - last["low"]
    spring = bool(span > 0 and wick / span >= 0.4 and up)   # liquidity grab: long lower wick, closes up
    em = early_move(c) or {}
    rn = runner_move(c) or {}
    lm = dex_launches.launch_move(c) or {}
    # Sniper facts: where the 1-hour low is, how far price has bounced, and whether the
    # bounce has two higher closes. A dip is "confirmed" when %R was oversold in the last
    # few bars and price has since closed up twice, not just on the first up-tick.
    win = lows[-SNIPER_BARS:]
    low_px = min(win)
    low_age = len(win) - 1 - win.index(low_px)
    off_low = closes[-1] / low_px - 1 if low_px else 0.0
    up2 = len(closes) >= 3 and closes[-1] > closes[-2] > closes[-3]
    back = [williams_r(highs[:k], lows[:k], closes[:k]) for k in range(len(closes) - 4, len(closes))]
    back = [w for w in back if w is not None]
    was_oversold = bool(back) and min(back) <= OVERSOLD
    snipe_turn = bool(was_oversold and up2)
    rg = rug_guard.scan(c)
    move_usd = max(x["high"] for x in c) - min(x["low"] for x in c)
    # Market regime (4-state HMM): closed bars only. None = no reading = the 80% rule skips it.
    try:
        regime = hmm_regime.read_candles(c, hmm_regime.load_model("crypto"))
    except Exception:
        regime = None
    return {"regime": regime, "rug": rg["rug"], "rug_why": rg["why"], "wr": now, "prev_wr": prev, "turned": turned, "up": up, "range_pct": rng,
            "up2": up2, "low_age": low_age, "off_low": off_low, "snipe_turn": snipe_turn,
            "trend": trend, "ema_gap": gap, "chg_1h": chg_1h, "price": closes[-1],
            "move_usd": round(move_usd, 4),
            "spring": spring, "drift": drift, "coiling": bool(em.get("coiling")),
            "early": bool(em.get("early")), "squeeze": em.get("squeeze"),
            "early_score": em.get("score") or 0.0, "room": em.get("room"),
            "runner": bool(rn.get("runner")), "runner_score": rn.get("score") or 0.0,
            "run_vol_x": rn.get("vol_x"), "run_body": rn.get("body"),
            "launch_break": bool(lm.get("ok")), "launch_score": lm.get("score") or 0.0}


def _mean_range(bars):
    vals = [(x["high"] - x["low"]) / x["close"] for x in bars if x.get("close")]
    return statistics.mean(vals) if vals else 0.0


def early_move(candles):
    """A coil before the expansion, or None when there is not one.

    coiling means the recent range is tight versus the window before it, and the
    last 12 bars have not already made the move. early means those last bars have
    started expanding up. A dead coil is watched. It is not an entry.
    """
    c = candles or []
    need = COIL_PRIOR + COIL_QUIET + COIL_TIP
    if len(c) < need:
        return None
    prior = c[-(COIL_PRIOR + COIL_QUIET + COIL_TIP):-(COIL_QUIET + COIL_TIP)]
    quiet = c[-(COIL_QUIET + COIL_TIP):-COIL_TIP]
    tip = c[-COIL_TIP:]
    prior_rng = _mean_range(prior)
    quiet_rng = _mean_range(quiet)
    if prior_rng < EARLY_MIN_PRIOR or quiet_rng <= 0 or quiet_rng / prior_rng > COIL_RATIO:
        return None
    base = c[-13]["close"] if len(c) >= 13 and c[-13].get("close") else None
    chg = (c[-1]["close"] / base - 1) if base else 0.0
    if chg >= EARLY_MAX_CHG:
        return None
    squeeze = quiet_rng / prior_rng
    up = c[-1]["close"] > c[-2]["close"]
    ignite = up and _mean_range(tip) >= quiet_rng * IGNITE_RATIO
    broke = up and c[-1]["close"] > max(x["high"] for x in quiet)
    room = max(0.0, EARLY_MAX_CHG - max(0.0, chg))
    return {"coiling": True, "early": bool(ignite or broke), "squeeze": round(squeeze, 3),
            "score": round((1 - squeeze) * (room / EARLY_MAX_CHG), 3),
            "chg_12": round(chg, 4), "room": round(room, 4)}


def early_why(row):
    if row.get("early"):
        return ("Coiled tight, and the first up-bars just started. This is the entry "
                "before the move. Target +5%. Sold only in profit.")
    return "Range is tight versus the prior window. Watched, not bought, until it starts to expand."


def runner_move(candles):
    """A breakout on heavy volume, or None. This is the big-mover signature.

    The last closed bar must body-up by RUNNER_BODY, close above every high of the previous
    RUNNER_BARS bars, and trade at least RUNNER_VOL_X times the median volume of those bars.
    It is skipped when the coin was already up RUNNER_MAX_PRIOR in the hour before that bar, or
    sits RUNNER_MAX_EXT above its 1-hour low: those are late. Bars with no volume never qualify.
    """
    c = candles or []
    if len(c) < RUNNER_BARS + 2:
        return None
    last = c[-1]
    prev = c[-(RUNNER_BARS + 1):-1]
    med = statistics.median([x.get("volume") or 0.0 for x in prev])
    vol = last.get("volume") or 0.0
    if med <= 0 or vol <= 0 or not last.get("open"):
        return None
    body = last["close"] / last["open"] - 1
    vol_x = vol / med
    if body < RUNNER_BODY or vol_x < RUNNER_VOL_X or last["close"] <= max(x["high"] for x in prev):
        return None
    ref = c[-14].get("close")
    prior = (c[-2]["close"] / ref - 1) if ref else 0.0
    low12 = min(x["low"] for x in c[-13:])
    ext = (last["close"] / low12 - 1) if low12 else 0.0
    if prior > RUNNER_MAX_PRIOR or ext > RUNNER_MAX_EXT:
        return None
    score = min(vol_x, 20.0) / 20.0 + min(body, 0.2) / 0.2
    return {"runner": True, "score": round(score, 3), "vol_x": round(vol_x, 1),
            "body": round(body, 4), "prior": round(prior, 4), "ext": round(ext, 4)}


def runner_why(row, give=None):
    give = RUNNER_GIVE if give is None else give
    return (f"Breaking out on {row.get('run_vol_x') or '?'}x normal volume. HERMES buys the "
            f"breakout, then trails it: it arms at +{RUNNER_ARM * 100:.0f}% and sells only in profit "
            f"after giving back {give * 100:.0f}% of the peak gain. Goal +{RUNNER_GOAL * 100:.0f}% or more.")


def runner_stop(entry, peak):
    """The trailing sell level for a runner, or None while it has not armed yet."""
    if not entry or peak < entry * (1 + RUNNER_ARM):
        return None
    return max(entry * (1 + RUNNER_MIN_LOCK), entry + (peak - entry) * (1 - RUNNER_GIVE))


def runner_exit(pos, px):
    """'trail' once an armed runner has given back its share of the peak. Never in a loss."""
    peak = max(pos.get("peak") or pos["entry"], px)
    stop = runner_stop(pos["entry"], peak)
    if stop is not None and px <= stop and may_close(pos["entry"], px, pos["usd"]):
        return "trail"
    return None


def runner_blocked(m, shelf_why):
    """A fresh runner is the move. A 1-day scan shelf must not hide it.

    A collapse from the 5-hour high, or a coin that already sank under an entry, still blocks.
    """
    why = f"{shelf_why or ''} {((m or {}).get('rug_why') or '')}"
    if "under entry" in why or "held coin sank" in why:
        return True
    return bool((m or {}).get("rug")) and "collapsed" in ((m or {}).get("rug_why") or "")


def entry_room(n_open, tier, runner_open=0, penny_open=0):
    """True when this tier may open another position.

    Dip, scalp and early stop at MAX_OPEN. One runner or one penny runner may buy
    through a full book, so the book can sit at MAX_OPEN + RUNNER_THROUGH. A second
    through-seat is refused. RUNNER_MAX_OPEN and PENNY_MAX_OPEN still apply.
    """
    n_open = int(n_open or 0)
    runner_open = int(runner_open or 0)
    penny_open = int(penny_open or 0)
    if tier == "runner":
        if runner_open >= RUNNER_MAX_OPEN:
            return False
        return n_open < MAX_OPEN + RUNNER_THROUGH
    if tier == "penny":
        if penny_open >= PENNY_MAX_OPEN:
            return False
        return n_open < MAX_OPEN + RUNNER_THROUGH
    return n_open < MAX_OPEN


def publish_early(market=None):
    """Write the coil list the dashboard reads. The live loop and the feed are different processes."""
    market = _market_copy() if market is None else market
    rows = []
    for coin, m in market.items():
        if not m or not (m.get("coiling") or m.get("early")):
            continue
        rows.append({"coin": coin, "early": bool(m.get("early")), "coiling": True,
                     "squeeze": m.get("squeeze"), "early_score": m.get("early_score") or 0.0,
                     "room": m.get("room"), "price": m.get("price"),
                     "why": early_why(m)})
    rows.sort(key=lambda r: (0 if r["early"] else 1, -(r["early_score"] or 0)))
    body = {"ts": int(time.time()), "rows": rows[:8]}
    tmp = EARLY_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(body, handle)
        os.replace(tmp, EARLY_FILE)
    except OSError:
        pass
    return body


def load_early(max_age=900):
    try:
        with open(EARLY_FILE, "r", encoding="utf-8") as handle:
            body = json.load(handle)
        if time.time() - float(body.get("ts") or 0) > max_age:
            return []
        rows = body.get("rows") or []
        return rows if isinstance(rows, list) else []
    except (OSError, ValueError, TypeError):
        return []


def publish_market(market):
    """Write every coin's readings for the feed. In live mode the scan runs in another process."""
    body = {"ts": int(time.time()), "market": market}
    tmp = MARKET_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(body, handle, default=str)
        os.replace(tmp, MARKET_FILE)
    except (OSError, TypeError, ValueError):
        pass


def load_market(max_age=MARKET_FILE_MAX_AGE):
    """The live loop's last published readings, or {} if missing or stale."""
    try:
        with open(MARKET_FILE, "r", encoding="utf-8") as handle:
            body = json.load(handle)
        if time.time() - float(body.get("ts") or 0) > max_age:
            return {}
        mk = body.get("market") or {}
        return mk if isinstance(mk, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


# ---------------------------------------------------------------------- news
def load_news(now=None, path=None):
    """Royal Research's crypto news, or {} when missing, unreadable or older than NEWS_MAX_AGE.
    Fresh X/Twitter signals from crypto_social.json (same folder) are merged in: they can only
    ADD coins to the "bull_run" list, never lift a coin off the avoid list.
    week_plan.json in the same folder fills hunt and avoid lists when the 6-hour file is stale."""
    path = path or NEWS_FILE
    now = now or time.time()
    news = _read_fresh(path, now)
    news = _merge_plan(news, _read_plan(os.path.join(os.path.dirname(path), PLAN_NAME), now))
    social = _read_fresh(os.path.join(os.path.dirname(path), SOCIAL_NAME), now)
    if social:
        avoid = set(news.get("avoid") or [])
        extra = [c for c in (social.get("bull_run") or []) if isinstance(c, str) and c not in avoid]
        news = dict(news)
        news["bull_run"] = sorted(set(news.get("bull_run") or []) | set(extra))
        news["social"] = {"bull_run": extra, "updated_at": social.get("updated_at"),
                          "summary": social.get("summary")}
    return news


def _read_plan(path, now):
    """Week plan dict, or None when missing, unreadable, or older than PLAN_LIST_AGE."""
    try:
        age = now - os.path.getmtime(path)
        if age > PLAN_LIST_AGE or age < -120:
            return None
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        if not isinstance(d, dict):
            return None
        d["_age"] = age
        return d
    except (OSError, ValueError):
        return None


def _merge_plan(news, plan):
    """Standing hunt and avoid from the week plan. A fresh news file still wins on avoid."""
    if not plan:
        return news
    young = plan.get("_age", PLAN_LIST_AGE) <= PLAN_SCORE_AGE
    if not news:
        return {
            "market_mood": plan.get("crypto_mood", 0.0) if young else 0.0,
            "avoid": list(plan.get("avoid") or []),
            "moon": list(plan.get("moon") or []),
            "bull_run": list(plan.get("bull_run") or []),
            "coins": plan.get("coins") if young else {},
            "summary": plan.get("summary"),
            "from_week_plan": True,
        }
    avoid = set(news.get("avoid") or [])
    news = dict(news)
    news["moon"] = sorted(set(news.get("moon") or []) | {
        c for c in (plan.get("moon") or []) if isinstance(c, str) and c not in avoid})
    news["bull_run"] = sorted(set(news.get("bull_run") or []) | {
        c for c in (plan.get("bull_run") or []) if isinstance(c, str) and c not in avoid})
    return news


def _read_fresh(path, now):
    """A JSON dict from path, or {} when missing, unreadable or older than NEWS_MAX_AGE."""
    try:
        if now - os.path.getmtime(path) > NEWS_MAX_AGE:
            return {}
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def news_score(coin, news):
    """-1 to +1 for one coin. Coins on the avoid list are -1."""
    if not news:
        return 0.0
    if coin in (news.get("avoid") or []):
        return -1.0
    try:
        s = float(((news.get("coins") or {}).get(coin) or {}).get("score", 0.0))
    except (TypeError, ValueError):
        s = 0.0
    return max(-1.0, min(1.0, s))


def bull_run(coin, news):
    """True when the news (or a social/X signal Royal Research writes into the news file)
    points to a bull run on this coin: its score is BULL_RUN_SCORE or better, or it is on
    the news file's "bull_run" list."""
    if not news:
        return False
    return coin in (news.get("bull_run") or []) or news_score(coin, news) >= BULL_RUN_SCORE


def moves_enough(coin, m, news):
    """Skip coins that barely move, unless a bull-run signal says otherwise."""
    return m.get("drift", 0.0) >= MIN_DRIFT or bull_run(coin, news)


def dollar_move(m):
    """Dollars the coin has already moved, or None when this reading has no dollar swing."""
    if not m or m.get("move_usd") is None:
        return None
    try:
        return float(m["move_usd"])
    except (TypeError, ValueError):
        return None


def move_ok(m):
    """True when the coin moved at least MIN_MOVE_USD, or the reading predates that field."""
    mv = dollar_move(m)
    if mv is None:
        return True
    return mv >= MIN_MOVE_USD


def should_concentrate(equity, fee=None):
    """True when one normal seat cannot turn a 20% move into $1.

    A tiny account split six ways makes a $5 price swing worth cents. The live
    book then puts the deployable cash into one $5-mover. A book that can still
    pay $1 on a seat keeps the runner reserve.
    """
    fee = FEE if fee is None else float(fee)
    seats = MAX_OPEN + RUNNER_THROUGH
    if seats <= 0:
        return True
    seat = max(0.0, float(equity or 0)) / seats
    return seat * 0.20 * ((1.0 - min(max(fee, 0.0), 0.05)) ** 2) < 1.0


def _fee(fee):
    return min(0.05, max(0.0, float(0 if fee is None else fee)))


def capture_on(usd, move_frac, fee):
    """Net USD if this stake catches move_frac after the fee on both sides."""
    fee = _fee(fee)
    move_frac = max(0.0, float(move_frac or 0))
    return float(usd or 0) * (((1.0 - fee) ** 2) * (1.0 + move_frac) - 1.0)


def bank_floor(usd, fee):
    """Dollars a live close must clear.

    A seat that can turn a 20% move into $1 is not sold for cents. A legacy
    seat that cannot reach $1 still has to clear more than $0.06, and at least
    what a 15% move would actually pay, so the cash can come back.
    """
    if capture_on(usd, 0.20, fee) >= MIN_BANK_USD:
        return MIN_BANK_USD
    return round(max(CENTS_FLOOR, capture_on(usd, 0.15, fee)), 2)


def speed_frac(m):
    """How far this coin has already swung, as a fraction of price. None if unknown."""
    if not m:
        return None
    try:
        px = float(m.get("price") or 0)
    except (TypeError, ValueError):
        return None
    mv = dollar_move(m)
    if not px or mv is None:
        return None
    return mv / px


def pays_dollar(m, usd, fee):
    """True when this coin's own swing, on this stake, nets at least $1.

    A reading with no dollar swing is left to the older gates. Live candles
    always have the swing, so a slow $5 wiggle on an expensive coin does not pass.
    """
    frac = speed_frac(m)
    if frac is None:
        return True
    return capture_on(usd, frac, fee) >= MIN_BANK_USD


def falling(m):
    """True when the last hour is down. A missing hour is not treated as a fall."""
    if not m or m.get("chg_1h") is None:
        return False
    try:
        return float(m["chg_1h"]) < 0
    except (TypeError, ValueError):
        return False


def gross_for_dollars(usd, fee, dollars=None):
    """Gross move that nets `dollars` after both fees."""
    dollars = MIN_BANK_USD if dollars is None else float(dollars)
    fee = _fee(fee)
    stake = max(float(usd or 0), 0.01)
    keep = (1.0 - fee) ** 2
    if keep <= 0:
        return 1.0
    return (stake + dollars) / (stake * keep) - 1.0


def stamp_dollar_move(m, row=None):
    """Keep the larger of the candle-window swing and the 24h dollar change."""
    out = dict(m or {})
    px = 0.0
    try:
        px = float(out.get("price") or (row or {}).get("price") or 0)
    except (TypeError, ValueError):
        px = 0.0
    day = None
    chg = (row or {}).get("change_24h") if row else out.get("change_24h")
    if chg is not None:
        try:
            out["change_24h"] = float(chg)
        except (TypeError, ValueError):
            pass
    if px and chg is not None:
        try:
            day = abs(px * float(chg) / 100.0)
        except (TypeError, ValueError):
            day = None
    window = None
    if out.get("move_usd") is not None:
        try:
            window = float(out["move_usd"])
        except (TypeError, ValueError):
            window = None
    if window is None and day is None:
        return out
    out["move_usd"] = round(max(window or 0.0, day or 0.0), 4)
    if day is not None:
        out["move_usd_day"] = round(day, 4)
    return out


def dollar_mover_coins(rows=None):
    """Coins whose 24h dollar change is at least MIN_MOVE_USD, biggest swing first."""
    if rows is None:
        try:
            rows = coinbase_client.universe()
        except Exception:
            return []
    ranked = []
    for r in rows or []:
        px = r.get("price") or 0
        chg = r.get("change_24h")
        if not px or chg is None:
            continue
        try:
            dollar = abs(float(px) * float(chg) / 100.0)
        except (TypeError, ValueError):
            continue
        if dollar >= MIN_MOVE_USD:
            ranked.append((dollar, r["coin"]))
    ranked.sort(reverse=True)
    return [c for _, c in ranked]


def penny_change(m):
    """24h percent change on a reading, or None when this pass has no day move."""
    if not m or m.get("change_24h") is None:
        return None
    try:
        return float(m["change_24h"])
    except (TypeError, ValueError):
        return None


def penny_ok(m):
    """A coin under $1 already up 20% or more, last bar up, and not a finished moonshot.

    The $5 dollar gate does not apply here. A penny coin cannot make a $5 price
    swing, and that is not the move the Commander asked for. The move is the
    percent run that goes from near 0 past 100%.
    """
    if not m or not m.get("up"):
        return False
    try:
        px = float(m.get("price") or 0)
    except (TypeError, ValueError):
        return False
    chg = penny_change(m)
    if px <= 0 or px >= PENNY_MAX_PX or chg is None:
        return False
    return PENNY_MIN_CHG <= chg <= PENNY_CHASE


def penny_blocked(m, shelf_why):
    """A collapse or a coin that already sank under an entry is not a runner."""
    return runner_blocked(m, shelf_why)


def penny_why(m):
    chg = penny_change(m) or 0.0
    px = float((m or {}).get("price") or 0)
    return (f"Penny coin at ${px:.4f}, up {chg:.0f}% in 24h. These runs go from near 0 "
            f"past 100%, and the ones that keep going have reached 1100%. Held for that "
            f"run: the trail arms at +{PENNY_ARM * 100:.0f}% and sells only in profit, "
            f"for at least ${MIN_BANK_USD:.0f}.")


def penny_bank_floor(usd, fee):
    """Dollars a penny-runner sale must clear. A 100% run that can make $1 is not sold for cents."""
    if capture_on(usd, PENNY_GOAL, fee) >= MIN_BANK_USD:
        return MIN_BANK_USD
    return round(max(CENTS_FLOOR, capture_on(usd, PENNY_MIN_LOCK, fee)), 2)


def penny_stop(entry, peak):
    """Trailing sell for a penny runner, or None until it has passed +100%."""
    if not entry or peak < entry * (1 + PENNY_ARM):
        return None
    return max(entry * (1 + PENNY_MIN_LOCK), entry + (peak - entry) * (1 - PENNY_GIVE))


def penny_exit(pos, px, fee=None):
    """'trail' once an armed penny runner has given back its share, and the sale clears $1.

    Hitting $1 while the coin is still running is not a sale. The trail has to
    fire, and the fill still has to be up after fees by at least the dollar floor.
    """
    fee = FEE if fee is None else fee
    entry = (pos or {}).get("entry")
    usd = (pos or {}).get("usd")
    if not entry or not px or not usd:
        return None
    peak = max(pos.get("peak") or entry, px)
    stop = penny_stop(entry, peak)
    if stop is None or px > stop:
        return None
    qty = (float(usd) * (1 - _fee(fee))) / float(entry)
    pnl = qty * float(px) * (1 - _fee(fee)) - float(usd)
    if pnl <= 0 or pnl + 1e-9 < penny_bank_floor(usd, fee):
        return None
    return "trail"


def penny_coins(rows=None):
    """Penny coins up 20% or more today, strongest percent first. Scanned every pass."""
    if rows is None:
        try:
            rows = coinbase_client.universe()
        except Exception:
            return []
    ranked = []
    for r in rows or []:
        px = r.get("price") or 0
        chg = r.get("change_24h")
        if not px or chg is None:
            continue
        try:
            px = float(px)
            chg = float(chg)
        except (TypeError, ValueError):
            continue
        if 0 < px < PENNY_MAX_PX and PENNY_MIN_CHG <= chg <= PENNY_CHASE:
            ranked.append((chg, r["coin"]))
    ranked.sort(reverse=True)
    return [c for _, c in ranked[:PENNY_SCAN]]


def _block(rows, secs):
    """Group hourly rows into UTC blocks of `secs`: {block: [open, close]}."""
    out = {}
    for r in rows:
        k = r["t"] // secs
        if k not in out:
            out[k] = [r["open"], r["close"]]
        else:
            out[k][1] = r["close"]
    return out


def bias_view(hourly):
    """The two-candle bias: the last closed daily candle and the last closed 4-hour candle.
    Both up = bull, both down = bear, otherwise mixed. Also where price sits in the last
    24 hours' range (0 = bottom, 1 = top). None when there is not enough data."""
    if not hourly or len(hourly) < 30:
        return None
    cur = hourly[-1]["t"]

    def prev_dir(secs):
        b = _block(hourly, secs)
        k = cur // secs - 1
        if k not in b:
            return 0
        o, c = b[k]
        return 1 if c > o else -1 if c < o else 0
    d, h4 = prev_dir(86400), prev_dir(14400)
    bias = "bull" if d + h4 == 2 else "bear" if d + h4 == -2 else "mixed"
    last24 = hourly[-24:]
    hi = max(r["high"] for r in last24)
    lo = min(r["low"] for r in last24)
    pos = (hourly[-1]["close"] - lo) / (hi - lo) if hi > lo else 0.5
    return {"bias": bias, "pos": pos, "daily": d, "h4": h4}


def sniper_ok(m, tier="dip"):
    """Is this a sniper entry: bounce proven, not falling, not chasing. Returns (ok, reason).
    A reading without the sniper facts (an older cache) passes, so nothing breaks mid-upgrade."""
    if not SNIPER or not m or "off_low" not in m:
        return True, "ok"
    chg = m.get("chg_1h")
    if chg is not None and chg < -SNIPER_MAX_FALL:
        return False, f"falling knife: down {abs(chg) * 100:.1f}% in the last hour"
    if tier == "early":
        return True, "ok"
    if m.get("low_age", 99) < SNIPER_LOW_AGE:
        return False, "still making new lows; no base yet"
    off = m.get("off_low", 0.0)
    if off < SNIPER_MIN_OFF_LOW:
        return False, "no bounce off the low yet"
    if off > SNIPER_MAX_OFF_LOW:
        return False, f"already {off * 100:.1f}% off the low; that is chasing"
    spring = bool(m.get("spring"))
    if not m.get("up2") and not spring:
        return False, "needs two higher closes before the buy"
    return True, "ok"


def note_drawdown(pos, px, brain_path=None, now=None, m=None):
    """Track the lowest price a held position has seen. A coin that sinks SNIPER_COIN_DD or more
    under its entry is written to the brain so it is shelved for a few days. Never raises."""
    try:
        entry = float(pos.get("entry") or 0)
        if entry <= 0 or px <= 0:
            return 0.0
        low = min(float(pos.get("low") or entry), px)
        pos["low"] = low
        dd = max(0.0, 1.0 - low / entry)
        pos["dd"] = round(dd, 4)
        rug_guard.watch_held(pos, px, m, now)    # labels a sinking position, shelves the coin; never sells
        if dd >= pos.get("dd_noted", 0.0) + SNIPER_DD_NOTE and dd >= SNIPER_COIN_DD / 2:
            brain = brain_load(brain_path)
            s = _stat(brain.setdefault("coins", {}), pos["coin"])
            if dd > s.get("worst_dd", 0.0):
                s["worst_dd"] = round(dd, 4)
                s["dd_ts"] = int(now or time.time())
                brain_save(brain, brain_path)
            pos["dd_noted"] = dd
        return dd
    except Exception:
        return 0.0


def brain_dd_block(brain, coin, now=None):
    """True when this coin sank SNIPER_COIN_DD or more under one of our entries recently."""
    s = ((brain or {}).get("coins") or {}).get(coin) or {}
    if s.get("worst_dd", 0.0) < SNIPER_COIN_DD:
        return False
    return (now or time.time()) - s.get("dd_ts", 0) < SNIPER_DD_COOLDOWN


def regime_gate(tier, m, good=False, fast=False):
    """(ok, why). A confident breakout uses the dip. A cell that lost after fees is not taken
    unless this setup is marked good or fast, so a fast payer is not dropped to wait for a
    different tier. The dashboard switch can turn the chooser off."""
    cfg = hmm_regime.settings()
    if not cfg["crypto_on"]:
        return True, "regime gate off"
    chosen, why = hmm_regime.choose_crypto(
        [{"tier": tier, "good": good, "fast": fast}],
        (m or {}).get("regime") if m else None,
        cfg["min_conf"],
    )
    return chosen is not None, why


PAYER_MIN_CLOSED = 2     # live closes a setup needs before its record marks it a good payer


def payer_flags(brain, key, coin, m):
    """(good, fast) for the regime chooser, from HERMES's own closed live trades only.

    good: this setup (tier|bias) has closed PAYER_MIN_CLOSED or more trades for a net profit
          and GBrain has not paused it.
    fast: this coin has closed in profit fast before (brain_edge +1).
    Neither is set in a confident downtrend: spot cannot short, and dips there lost on training.
    """
    r = (m or {}).get("regime") or {}
    if r.get("regime") == "downtrend" and hmm_regime.confident(r, hmm_regime.settings()["min_conf"])[0]:
        return False, False
    s = ((brain or {}).get("setups") or {}).get(key) or {}
    good = (s.get("closed", 0) >= PAYER_MIN_CLOSED and s.get("net", 0.0) > 0
            and brain_allows(brain, key))
    fast = brain_edge(brain, coin) > 0
    return bool(good), bool(fast)


def gate_entry(tier, b):
    """Buy pullbacks, never the top of the range. Returns (allowed, reason)."""

    if not b:
        return False, "no hourly data"
    if b["bias"] == "bear" and tier == "scalp":
        return False, "bearish daily and 4h candles: no scalps"
    mx = BIAS_POS_MAX[b["bias"]]
    if b["pos"] > mx:
        return False, (f"{b['pos'] * 100:.0f}% up its 24h range; {b['bias']} bias allows "
                       f"up to {mx * 100:.0f}%")
    return True, "ok"


# ------------------------------------------------------------------- gbrain
def brain_load(path=None):
    try:
        with open(path or BRAIN_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict) and isinstance(d.get("setups"), dict):
            return d
    except (OSError, ValueError):
        pass
    return {"setups": {}}


def brain_save(brain, path=None):
    path = path or BRAIN_FILE
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(brain, f, indent=1)
    os.replace(tmp, path)


def brain_key(tier, bias):
    return f"{tier}|{bias}"


def brain_allows(brain, key):
    """No stop loss ever closes a trade, so the lesson is which setups get stuck open.
    A setup that has opened enough times but rarely closes in profit is paused. It un-pauses
    itself as its open trades close."""
    s = brain["setups"].get(key) or {}
    o, c = s.get("opened", 0), s.get("closed", 0)
    return not (o >= BRAIN_MIN_OPENED and c / o < BRAIN_MIN_CLOSE_RATE)


def _stat(table, key):
    return table.setdefault(key, {"opened": 0, "closed": 0, "net": 0.0, "hold_s": 0})


def brain_record_open(brain, key, coin=None):
    _stat(brain["setups"], key)["opened"] += 1
    if coin:
        _stat(brain.setdefault("coins", {}), coin)["opened"] += 1


def brain_record_close(brain, key, hold_s, pnl, coin=None):
    for table, k in ((brain["setups"], key), (brain.setdefault("coins", {}), coin)):
        if not k:
            continue
        s = _stat(table, k)
        s["closed"] += 1
        s["net"] = round(s["net"] + pnl, 4)
        s["hold_s"] += max(0, int(hold_s))


def brain_edge(brain, coin):
    """What HERMES has learned about one coin: +1 it closes fast and pays, -1 it ties capital up
    for a day or more, 0 not enough evidence yet. It only reorders picks. It never blocks one."""
    c = ((brain or {}).get("coins") or {}).get(coin)
    if not c or c.get("closed", 0) < BRAIN_COIN_MIN_CLOSED:
        return 0
    avg = c["hold_s"] / c["closed"]
    if c.get("net", 0) > 0 and avg <= BRAIN_FAST_HOLD_S:
        return 1
    if avg >= BRAIN_SLOW_HOLD_S:
        return -1
    return 0


# ----------------------------------------------------------- trade journal
def journal_write(event, mode, row, path=None):
    """One line per open or close, kept forever, so every trade can be studied. Never raises."""
    try:
        rec = {"event": event, "mode": mode, "ts": int(time.time())}
        rec.update(row)
        with JOURNAL_LOCK:
            with open(path or JOURNAL_FILE, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec) + "\n")
        return True
    except Exception:
        return False


def journal_read(limit=200, path=None):
    rows = []
    try:
        with open(path or JOURNAL_FILE, "r", encoding="utf-8") as f:
            for line in f:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        pass
    return rows[-limit:] if limit else rows


def entry_context(coin, m, news, b, tier):
    """What HERMES saw when it bought, so a win or a stuck trade can be explained later."""
    m = m or {}
    b = b or {}
    try:
        ns = news_score(coin, news or {})
    except Exception:
        ns = 0.0
    return {"tier": tier, "bias": b.get("bias"), "pos24": round(b["pos"], 2) if b.get("pos") is not None else None,
            "wr": round(m["wr"], 1) if m.get("wr") is not None else None,
            "range_pct": round(m.get("range_pct", 0) * 100, 3), "trend": m.get("trend"),
            "chg_1h": round(m["chg_1h"] * 100, 2) if m.get("chg_1h") is not None else None,
            "spring": bool(m.get("spring")), "early_score": round(m.get("early_score") or 0, 2),
            "news": round(ns, 2), "mood": (news or {}).get("market_mood"),
            "moon": coin in set((news or {}).get("moon") or [])}


def brain_view(path=None):
    """What HERMES has learned, for the dashboard. Never raises."""
    try:
        brain = brain_load(path)
        setups = []
        for key, s in sorted(brain["setups"].items()):
            o, c = s.get("opened", 0), s.get("closed", 0)
            tier, _, bias = key.partition("|")
            status = ("PAUSED" if not brain_allows(brain, key)
                      else "LEARNING" if o < BRAIN_MIN_OPENED else "TRUSTED")
            setups.append({"key": key, "tier": tier, "bias": bias, "opened": o, "closed": c,
                           "open_now": max(0, o - c), "close_rate": round(c / o, 2) if o else None,
                           "net": round(s.get("net", 0.0), 2),
                           "avg_hold_h": round(s["hold_s"] / c / 3600, 1) if c else None,
                           "status": status})
        coins = []
        for coin, s in (brain.get("coins") or {}).items():
            c = s.get("closed", 0)
            coins.append({"coin": coin, "opened": s.get("opened", 0), "closed": c,
                          "net": round(s.get("net", 0.0), 2),
                          "avg_hold_h": round(s["hold_s"] / c / 3600, 1) if c else None,
                          "edge": brain_edge(brain, coin)})
        coins.sort(key=lambda r: -r["net"])
        lessons = []
        done = [s for s in setups if s["closed"] and s["key"] != "adopted"]
        if not done:
            lessons.append("No closed trades yet. HERMES is still collecting evidence, so every setup is treated the same.")
        else:
            best = max(done, key=lambda s: s["net"])
            lessons.append(f"Best setup so far: {best['key']} has closed {best['closed']} of {best['opened']} entries for {best['net']:+.2f} USD.")
        for s in setups:
            if s["status"] == "PAUSED":
                lessons.append(f"Paused: {s['key']}. Only {s['closed']} of {s['opened']} entries closed in profit, so no new buys of that setup until its open trades close.")
        for r in coins:
            if r["edge"] > 0:
                lessons.append(f"{r['coin']} pays and closes fast ({r['avg_hold_h']}h average), so it is picked ahead of similar coins.")
            elif r["edge"] < 0:
                lessons.append(f"{r['coin']} ties money up ({r['avg_hold_h']}h average), so it is picked behind similar coins.")
        return {"setups": setups, "coins": coins[:20], "lessons": lessons[:8],
                "journal_entries": len(journal_read(0)),
                "rules": {"min_opened": BRAIN_MIN_OPENED, "min_close_rate": BRAIN_MIN_CLOSE_RATE,
                          "coin_min_closed": BRAIN_COIN_MIN_CLOSED}}
    except Exception as e:
        return {"setups": [], "coins": [], "lessons": [f"brain unreadable: {type(e).__name__}"],
                "journal_entries": 0, "rules": {}}


def pick_entries(market, held, news=None, slots=1, now=None, dip_slots=None, brain=None,
                 allow_runner=False, allow_penny=True):
    """Up to `slots` (coin, tier) entries. A penny runner leads, then a breakout, then dips.
    News breaks ties and vetoes.
    At most `dip_slots` dips are returned, so scalps always get a chance at the rest.
    `brain` is what HERMES learned from its own closed trades: a coin that closes fast and pays
    is ranked up, a coin that ties money up is ranked down. It only reorders, it never blocks."""
    now = now or time.time()
    news = news or {}
    dip_slots = slots if dip_slots is None else max(0, dip_slots)
    try:
        mood = float(news.get("market_mood", 0.0))
    except (TypeError, ValueError):
        mood = 0.0
    moon = set(news.get("moon") or [])
    cands = []
    shelf = rug_guard.load_shelf()
    for coin, m in market.items():
        if coin in held or now - m.get("ts", now) > FRESH_SECONDS:
            continue
        shelf_why = rug_guard.shelved(shelf, coin, now)
        ns = news_score(coin, news)
        if ns <= NEWS_BLOCK:
            continue
        if brain_dd_block(brain, coin, now):
            continue    # sank hard under a past entry: shelved for a few days
        if allow_penny and penny_ok(m) and not penny_blocked(m, shelf_why):
            chg = penny_change(m) or 0.0
            # 20-120% is the run from near 0 toward 100%. A later move still under the chase cap ranks behind.
            score = chg if chg <= 120 else chg - 1000
            cands.append((-3, -score, coin, "penny"))
            continue
        if not move_ok(m):
            continue
        px = m.get("price") or 0
        mv = dollar_move(m) or 0.0
        frac = (mv / px) if px else 0.0
        if allow_runner and m.get("runner") and not runner_blocked(m, shelf_why):
            # A breakout on heavy volume is bought on the breakout, ahead of every other tier.
            # A 1-day cliff shelf must not hide it: that is how a FIGHT-like run was missed.
            # Paper asks for it. The live book opts in and trails with its own give-back.
            cands.append((-2, -((m.get("runner_score") or 0) + ns * 0.3
                                + frac + (0.05 if coin in moon else 0.0)), coin, "runner"))
            continue
        if m.get("rug") or shelf_why:
            continue    # collapsed, cliffed, bleeding or dead: a rug, never bought as a dip or scalp
        if m.get("early"):
            # A coil is quiet on purpose. The prior window already proved it can move.
            if not sniper_ok(m, "early")[0]:
                continue
            rank = frac + (m.get("early_score") or 0) + ns * 0.3 + (0.05 if coin in moon else 0.0)
            cands.append((-1, -rank, coin, "early"))
            continue
        if not moves_enough(coin, m, news):
            continue
        rng = m.get("range_pct", 0)
        rank = (frac + rng + ns * 0.003 + (0.002 if coin in moon else 0.0) + (0.002 if m.get("spring") else 0.0)
                + brain_edge(brain, coin) * 0.002)
        sniped = "snipe_turn" in m                      # new-style reading with the sniper facts
        clear = sniper_ok(m, "dip")[0]
        dip_signal = (m.get("snipe_turn") and clear) if sniped and SNIPER else m.get("turned")
        if dip_signal and rng >= MIN_RANGE and dip_slots > 0:
            cands.append((0, -rank, coin, "dip"))
        elif (mood > MOOD_NO_SCALP and m.get("wr", 0) <= SCALP_WR and m.get("up")
              and rng >= SCALP_MIN_RANGE and clear):
            cands.append((1, -rank, coin, "scalp"))
    cands.sort()
    out, dips = [], 0
    for _, _, c, t in cands:
        if len(out) >= max(0, slots):
            break
        if t == "dip":
            if dips >= dip_slots:
                continue
            dips += 1
        out.append((c, t))
    return out


def pick_entry(market, now=None):
    """The single best dip entry, else None (kept for older callers)."""
    e = [x for x in pick_entries(market, set(), None, 99, now) if x[1] == "dip"]
    return e[0][0] if e else None


def primary_picks(market, limit=10, news=None):
    """Penny runners first, then coins that moved at least $5. Moon-listed still lead the dollar list."""
    moon = set((news or {}).get("moon") or [])
    fast = []
    for c, m in market.items():
        if news_score(c, news) <= NEWS_BLOCK:
            continue
        if penny_ok(m):
            fast.append((True, 1000 + (penny_change(m) or 0), m.get("range_pct") or 0, c))
            continue
        if not move_ok(m):
            continue
        if (dollar_move(m) or 0) < MIN_MOVE_USD and m.get("range_pct", 0) < MIN_RANGE:
            continue
        fast.append(((c in moon), m.get("move_usd") or 0, m.get("range_pct") or 0, c))
    return [c for _, _, _, c in sorted(fast, reverse=True)[:limit]]


def trade_size_usd(equity):
    return round(equity * FRACTION, 2)


def net_pnl(entry_px, px, usd):
    """Profit in USD after paying the fee on the buy and on the sell."""
    qty = (usd * (1 - FEE)) / entry_px
    return qty * px * (1 - FEE) - usd


def risk_r(m):
    """R as a fraction of the entry price: entry down to the 1-hour low, clamped to R_MIN..R_MAX."""
    try:
        off = float((m or {}).get("off_low") or 0.0)
    except (TypeError, ValueError):
        off = 0.0
    return round(min(R_MAX, max(R_MIN, off / (1.0 + off))), 5)


def r_target_px(entry, r):
    """The price where the net profit after both fees equals R_MULT * r of the stake."""
    return entry * (1.0 + R_MULT * r) / ((1.0 - FEE) ** 2)


def two_r_met(pos, px):
    """True when the position is up R_MULT * R net of fees. A position without an R (opened before
    this rule) keeps the old behaviour."""
    r = pos.get("r")
    if not r:
        return True
    return net_pnl(pos["entry"], px, pos["usd"]) >= R_MULT * r * pos["usd"]


def may_close(entry_px, px, usd):
    """The only close rule: the trade must be up after fees."""
    return net_pnl(entry_px, px, usd) > 0


def target_hit(entry_px, px, target_px=None):
    return px >= (target_px if target_px else entry_px * (1 + TARGET))


def close_reason(pos, px, m):
    """'target', 'peak', 'trail' or None. Never returns a reason unless the trade is up after fees
    by at least R_MULT times its R."""
    if not two_r_met(pos, px):
        return None
    if not may_close(pos["entry"], px, pos["usd"]):
        return None
    if pos.get("tier") == "runner":
        return runner_exit(pos, px)     # a runner is held for the trail, not sold at the first peak
    if pos.get("tier") == "penny":
        return penny_exit(pos, px)      # held for the run past 100%, not sold at the first dollar
    if target_hit(pos["entry"], px, pos.get("target")):
        return "target"
    if m and m.get("wr") is not None and m["wr"] >= OVERBOUGHT \
            and net_pnl(pos["entry"], px, pos["usd"]) >= PEAK_MIN_NET * pos["usd"]:
        return "peak"
    return None


def day_start(now=None):
    t = time.localtime(now or time.time())
    return int(time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1)))


def daily_progress(trades, equity, now=None):
    """Realized profit today against the daily target, and what the target needs."""
    start = day_start(now)
    today = [t for t in trades if t.get("closed", 0) >= start]
    realized = round(sum(t["pnl"] for t in today), 2)
    eq = max(equity, 0.01)
    return {"target": DAILY_TARGET, "realized_today": realized, "trades_today": len(today),
            "progress_pct": round(max(0.0, realized) / DAILY_TARGET * 100, 1),
            "needed_return_pct": round(DAILY_TARGET / eq * 100, 1)}


def strength_table(rows, market):
    """Coin strength meter, -100 to +100. Each coin's last-hour and 24-hour move compared
    with the median of the tracked coins, so it shows who is leading the market, not just
    who is up."""
    items = []
    for r in rows[:TOP_N]:
        m = market.get(r["coin"])
        if not m or m.get("chg_1h") is None or r.get("change_24h") is None:
            continue
        items.append((r["coin"], m["chg_1h"] * 100.0, float(r["change_24h"])))
    if len(items) < 5:
        return []

    def z(vals):
        med = statistics.median(vals)
        sd = statistics.pstdev(vals) or 1.0
        return [max(-2.0, min(2.0, (v - med) / sd)) for v in vals]
    z1, z24 = z([i[1] for i in items]), z([i[2] for i in items])
    out = [{"coin": c, "strength": round(50 * (0.5 * a + 0.5 * b)), "chg_1h": round(h, 2),
            "chg_24h": round(d, 2)} for (c, h, d), a, b in zip(items, z1, z24)]
    out.sort(key=lambda s: -s["strength"])
    return out


def signal_for(coin, m, strength=None, news=None, runner_give=None):
    """The hint for one coin. Spot is buy-only, so the only entries are buys."""
    px = m["price"]
    fast = m["range_pct"] >= MIN_RANGE
    mv = round(m["range_pct"] * 100, 2)
    ns = news_score(coin, news)
    if ns <= NEWS_BLOCK:
        act = "AVOID"
        why = "Bad news on this coin. HERMES will not buy it."
    elif penny_ok(m):
        act = "PENNY"
        why = penny_why(m)
    elif m.get("runner"):
        act = "RUNNER"
        why = runner_why(m, runner_give)
    elif m.get("early"):
        act = "EARLY"
        why = early_why(m)
    elif m.get("coiling"):
        act = "COILING"
        why = early_why(m)
    elif (m.get("snipe_turn") if "snipe_turn" in m and SNIPER else m["turned"]) and fast \
            and sniper_ok(m)[0]:
        act = "BUY"
        why = (f"Dip: %R was oversold and has just turned up. It moves about {mv}% per 5 minutes, "
               f"fast enough to reach +{TARGET * 100:.0f}% in hours.")
    elif m["wr"] <= SCALP_WR and m.get("up") and m["range_pct"] >= SCALP_MIN_RANGE \
            and sniper_ok(m)[0]:
        act = "SCALP"
        why = (f"Down in its range and ticking up. A quick +{SCALP_TARGET * 100:.1f}% scalp, "
               "sold at the peak or the target, only in profit.")
    elif m["turned"] and not sniper_ok(m)[0]:
        act = "WATCH"
        why = f"%R turned up from oversold, but the sniper filter is not satisfied: {sniper_ok(m)[1]}."
    elif m["turned"]:
        act = "WATCH"
        why = (f"%R turned up from oversold, but it moves only about {mv}% per 5 minutes. "
               "It would take days to reach the target.")
    elif m["wr"] <= OVERSOLD:
        act = "GET READY"
        why = "Oversold. Wait for the first up-close before buying; do not catch the fall."
    elif m["wr"] >= OVERBOUGHT:
        act = "TAKE PROFIT ZONE"
        why = "Overbought. This is the peak zone: HERMES sells held coins here when they are up after fees."
    else:
        act = "WAIT"
        why = "No oversold turn yet."
    mv = dollar_move(m)
    if act in ("BUY", "SCALP", "EARLY", "RUNNER", "GET READY", "WATCH") and mv is not None and mv < MIN_MOVE_USD:
        act = "WAIT"
        why = (f"Moved ${mv:.2f}. HERMES only buys a coin that has moved "
               f"${MIN_MOVE_USD:.0f} or more.")
    elif act in ("BUY", "SCALP", "EARLY") and mv is not None and px and not pays_dollar(m, 10.0, 0.009):
        act = "WAIT"
        why = (f"Moved ${mv:.2f}. On a live seat that swing does not net "
               f"${MIN_BANK_USD:.0f} after fees.")
    goal = PENNY_GOAL if act == "PENNY" else TARGET
    return {"coin": coin, "action": act, "why": why, "price": px,
            "target": px * (1 + goal),
            "net_per_100": round(net_pnl(px, px * (1 + goal), 100.0), 2),
            "wr": round(m["wr"], 1), "trend": m["trend"], "strength": strength,
            "range_pct": mv, "news": ns}


_ORDER = {"PENNY": -2, "RUNNER": -1, "EARLY": 0, "BUY": 1, "SCALP": 2, "COILING": 3, "GET READY": 4, "WATCH": 5,
          "TAKE PROFIT ZONE": 6}


def hints(rows, market, news=None, runner_give=None):
    """Signals worth acting on now, best first."""
    sm = {s["coin"]: s["strength"] for s in strength_table(rows, market)}
    out = []
    for r in rows[:TOP_N]:
        m = market.get(r["coin"])
        if not m:
            continue
        s = signal_for(r["coin"], m, sm.get(r["coin"]), news, runner_give=runner_give)
        if s["action"] in _ORDER:
            out.append(s)
    out.sort(key=lambda s: (_ORDER[s["action"]], -s["range_pct"] if s["action"] != "GET READY" else s["wr"]))
    return out[:40]


# ------------------------------------------------------------------- state
def _fresh():
    start = 50.0
    try:
        b = coinbase_client.balances()
        if b.get("ok") and b.get("total_usd"):
            start = float(b["total_usd"])
    except Exception:
        pass
    return {"live": False, "paper_on": True, "start_balance": start, "cash": start,
            "position": None, "positions": [], "trades": [], "last_tick": None,
            "last_note": "new paper book"}


def _migrate(st):
    """Older books held one 'position'. Fold it into the 'positions' list."""
    if "positions" not in st:
        st["positions"] = [st["position"]] if st.get("position") else []
    for p in st["positions"]:
        p.setdefault("tier", "dip")
    st["position"] = st["positions"][0] if st["positions"] else None
    return st


def load():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            st = json.load(f)
        st["live"] = False
        return _migrate(st)
    except (OSError, ValueError):
        return _migrate(_fresh())


def save(st):
    st["position"] = st["positions"][0] if st.get("positions") else None
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, indent=1)
    os.replace(tmp, STATE_FILE)


# ------------------------------------------------------------------ market
_BARS = {}               # (coin, gran, n) -> (bucket, closed bars). Closed bars cannot change inside a bucket.
_BARS_LOCK = threading.Lock()


def _candles_n(coin, gran, n):
    sec = SECONDS[gran]
    end = int(time.time())
    bucket = end // sec
    key = (coin, gran, n)
    with _BARS_LOCK:
        hit = _BARS.get(key)
    if hit and hit[0] == bucket:
        return [dict(r) for r in hit[1]]
    start = end - sec * (n + 2)
    pid = coinbase_client.product_id(coin)
    q = f"/candles?start={start}&end={end}&granularity={gran}"
    try:
        # Signed endpoint: 30/s per key instead of 10/s per IP. Same bars.
        d = coinbase_client._get(f"/api/v3/brokerage/products/{pid}{q}", signed=True)
    except (RuntimeError, urllib.error.HTTPError) as e:
        if isinstance(e, urllib.error.HTTPError) and e.code not in (401, 403):
            raise
        d = coinbase_client._get(f"/api/v3/brokerage/market/products/{pid}{q}", signed=False)
    rows = [{"t": int(x["start"]), "open": float(x["open"]), "high": float(x["high"]),
             "low": float(x["low"]), "close": float(x["close"]),
             "volume": float(x.get("volume") or 0)} for x in d.get("candles", [])]
    rows.sort(key=lambda r: r["t"])
    forming = bool(rows) and rows[-1]["t"] >= bucket * sec
    out = rows[:-1] if len(rows) > 1 else rows   # drop the still-forming bar
    if forming and out:
        # Cache only when the forming bar is present, so a late-publishing bar is never frozen out.
        with _BARS_LOCK:
            _BARS[key] = (bucket, out)
        out = [dict(r) for r in out]
    return out


def _candles(coin):
    return _candles_n(coin, GRANULARITY, CANDLE_BARS)


def _price(coin):
    d = coinbase_client._get(
        f"/api/v3/brokerage/market/products/{coinbase_client.product_id(coin)}", signed=False)
    return float(d.get("price") or 0)


def _hourly(coin):
    return _candles_n(coin, "ONE_HOUR", HOURS_NEEDED)


def chart_data(coin, tf="FIVE_MINUTE", n=120):
    """Candles plus the 9/21 EMAs and Williams %R for the dashboard chart. Never raises."""
    try:
        if tf not in SECONDS:
            tf = "FIVE_MINUTE"
        n = max(30, min(280, int(n)))
        c = _candles_n(coin, tf, n)
        closes = [x["close"] for x in c]
        highs = [x["high"] for x in c]
        lows = [x["low"] for x in c]
        wr = [None if i < WR_LEN - 1 else
              (None if williams_r(highs[:i + 1], lows[:i + 1], closes[:i + 1]) is None
               else round(williams_r(highs[:i + 1], lows[:i + 1], closes[:i + 1]), 1))
              for i in range(len(c))]
        m = metrics(c) if tf == "FIVE_MINUTE" else None
        return {"ok": True, "coin": coin, "tf": tf, "t": [x["t"] for x in c], "close": closes,
                "ema9": [round(v, 8) for v in ema_series(closes, 9)],
                "ema21": [round(v, 8) for v in ema_series(closes, 21)], "wr": wr,
                "trend": m["trend"] if m else None}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def equity(st, price_fn=None):
    price_fn = price_fn or _price
    total = st["cash"]
    for p in st.get("positions", []):
        try:
            px = price_fn(p["coin"])
        except Exception:
            px = p.get("last_px") or p["entry"]
        total += (p["usd"] * (1 - FEE) / p["entry"]) * px
    return total


# --------------------------------------------------------------------- tick
def next_batch(all_coins, cursor):
    """The next BATCH coins in rotation, and the cursor to resume from."""
    n = len(all_coins)
    if n == 0:
        return [], 0
    cursor = cursor % n
    take = min(BATCH, n)
    batch = [all_coins[(cursor + i) % n] for i in range(take)]
    return batch, (cursor + take) % n


def scan(batch, candle_fn):
    """{coin: metrics or None} for the batch, fetched in parallel. One bad coin never stops the rest."""
    def one(coin):
        try:
            return coin, metrics(candle_fn(coin))
        except Exception:
            return coin, None
    if not batch:
        return {}
    with ThreadPoolExecutor(max_workers=8) as ex:     # coinbase_client paces calls under the cap
        return dict(ex.map(one, batch))


def hot_coins():
    """Fast 24h movers, plus fresh listings and DEX launches that have a USDC book.

    The big runners are not always top by volume, and a rotation of 25 per pass is too
    slow for a coin doubling in an hour. A new listing under the $100k floor would
    otherwise never be scanned.
    """
    try:
        rows = coinbase_client.universe()
        dex_launches.refresh()
        ranked = sorted((r for r in rows if (r.get("change_24h") or 0) >= HOT_MIN_CHG),
                        key=lambda r: -(r.get("change_24h") or 0))
        hot = [r["coin"] for r in ranked[:HOT_N]]
        extra = dex_launches.scan_symbols(rows)
        out = []
        for coin in extra + hot:
            if coin not in out:
                out.append(coin)
        return out
    except Exception:
        return []


def refresh_market(candle_fn=None, coin_list_fn=None):
    """Scan the next batch of the top coins into MARKET. Runs whether or not a trade is open,
    so the dashboard stays current."""
    candle_fn = candle_fn or _candles
    all_coins = coin_list_fn() if coin_list_fn else coinbase_client.coins()
    pool = all_coins[:TOP_N]
    batch, _CURSOR["i"] = next_batch(pool, _CURSOR["i"])
    hot = [] if coin_list_fn else hot_coins()      # an injected coin list (tests) has no hot list
    movers = [] if coin_list_fn else dollar_mover_coins()
    pennies = [] if coin_list_fn else penny_coins()
    batch = batch + [c for c in hot + movers + pennies if c not in batch]
    keep_set = set(pool) | set(hot) | set(movers) | set(pennies)
    by_coin = {}
    if not coin_list_fn:
        try:
            by_coin = {r["coin"]: r for r in coinbase_client.universe()}
        except Exception:
            by_coin = {}
    launch_set = set(dex_launches.scan_symbols(coinbase_client.universe())) if not coin_list_fn else set()
    out = scan(batch, candle_fn)
    now = int(time.time())
    with MARKET_LOCK:
        for coin, m in out.items():
            if m is None and coin in launch_set:
                try:
                    m = dex_launches.launch_metrics(candle_fn(coin))
                except Exception:
                    m = None
            if m and coin in launch_set:
                m = dex_launches.promote(m)
            if m:
                m = stamp_dollar_move(m, by_coin.get(coin))
                MARKET[coin] = dict(m, ts=now)
                if m.get("rug"):
                    rug_guard.shelve(coin, m.get("rug_why") or "rug pattern", now=now)
        for c in [c for c in MARKET if c not in keep_set]:
            del MARKET[c]
        published = {c: dict(m) for c, m in MARKET.items()}
    publish_early(published)
    publish_market(published)
    return all_coins, pool, batch


def _market_copy():
    with MARKET_LOCK:
        return {c: dict(m) for c, m in MARKET.items()}


def tick(candle_fn=None, price_fn=None, coin_list_fn=None, news=None, hour_fn=None):
    """One decision pass. Paper only. Sells peaks and targets in profit, then fills open slots
    with dips, then scalps. Returns the state."""
    price_fn = price_fn or _price
    hour_fn = hour_fn or _hourly
    with LOCK:
        try:
            all_coins, pool, batch = refresh_market(candle_fn, coin_list_fn)
        except Exception:
            all_coins, pool, batch = [], [], []
        st = load()
        st["last_tick"] = int(time.time())
        if not st.get("paper_on", True):
            st["last_note"] = "paper engine is off"
            save(st)
            return st
        mk = _market_copy()
        news = load_news() if news is None else news
        notes = []

        # 1. sell: target or peak, only ever in profit
        keep = []
        for pos in st["positions"]:
            try:
                px = price_fn(pos["coin"])
            except Exception as e:
                notes.append(f"price error {pos['coin']} {type(e).__name__}; holding")
                keep.append(pos)
                continue
            pos["last_px"] = px
            note_drawdown(pos, px, m=mk.get(pos["coin"]))
            if pos.get("tier") in ("runner", "penny"):
                pos["peak"] = max(pos.get("peak") or pos["entry"], px)
            why = close_reason(pos, px, mk.get(pos["coin"]))
            if why:
                pnl = net_pnl(pos["entry"], px, pos["usd"])
                st["cash"] = round(st["cash"] + pos["usd"] + pnl, 4)
                trade = {"coin": pos["coin"], "entry": pos["entry"], "exit": px,
                         "usd": pos["usd"], "pnl": round(pnl, 4),
                         "pnl_pct": round(pnl / pos["usd"] * 100, 2) if pos["usd"] else None,
                         "tier": pos.get("tier", "dip"), "reason": why,
                         "setup": pos.get("setup"), "ctx": pos.get("ctx"),
                         "max_dd_pct": round(pos.get("dd", 0.0) * 100, 2),
                         "hold_s": int(time.time()) - pos["opened"],
                         "opened": pos["opened"], "closed": int(time.time())}
                st["trades"].append(trade)
                journal_write("close", "paper", trade)
                notes.append(f"sold {pos['coin']} at the {why} +${pnl:.2f}")
                if pos.get("setup"):
                    br = brain_load()
                    brain_record_close(br, pos["setup"], int(time.time()) - pos["opened"], pnl, pos["coin"])
                    brain_save(br)
            else:
                keep.append(pos)
        st["positions"] = keep

        # 2. buy: fill open slots, dips first, then scalps
        st["signals"] = dict(sorted(((c, round(m["wr"], 1)) for c, m in mk.items()),
                                    key=lambda kv: kv[1])[:12])
        st["universe"] = len(all_coins)
        st["tracked"] = len(pool)
        st["scanned_last"] = len(batch)
        n_open = len(st["positions"])
        slots = MAX_OPEN - n_open
        held = {p["coin"] for p in st["positions"]}
        dips_open = sum(1 for p in st["positions"] if p.get("tier", "dip") == "dip")
        early_open = sum(1 for p in st["positions"] if p.get("tier") == "early")
        runner_open = sum(1 for p in st["positions"] if p.get("tier") == "runner")
        penny_open = sum(1 for p in st["positions"] if p.get("tier") == "penny")
        through = 1 if slots <= 0 and (
            entry_room(n_open, "runner", runner_open)
            or entry_room(n_open, "penny", 0, penny_open)) else 0
        buy_budget = max(0, slots) + through
        bought = 0
        skipped = []
        if buy_budget > 0:
            basis = st["cash"] + sum(p["usd"] for p in st["positions"])
            brain = brain_load()
            for coin, tier in pick_entries(mk, held, news, max(buy_budget, 1) * 4,
                                           dip_slots=(MAX_DIP - dips_open) * 4, brain=brain,
                                           allow_runner=True):
                n_open = len(st["positions"])
                if tier not in ("runner", "penny") and n_open >= MAX_OPEN:
                    skipped.append(f"{coin} book full; the open seat is for a runner")
                    continue
                if tier == "runner" and not entry_room(n_open, "runner", runner_open):
                    skipped.append(f"{coin} runner cap {RUNNER_MAX_OPEN} reached"
                                   if runner_open >= RUNNER_MAX_OPEN
                                   else f"{coin} runner seat already taken")
                    continue
                if tier == "penny" and not entry_room(n_open, "penny", 0, penny_open):
                    skipped.append(f"{coin} penny cap {PENNY_MAX_OPEN} reached"
                                   if penny_open >= PENNY_MAX_OPEN
                                   else f"{coin} penny seat already taken")
                    continue
                if tier == "dip" and dips_open >= MAX_DIP:
                    skipped.append(f"{coin} dip cap {MAX_DIP} reached; slot kept for scalps")
                    continue
                if tier == "early" and early_open >= EARLY_MAX_OPEN:
                    skipped.append(f"{coin} early cap {EARLY_MAX_OPEN} reached")
                    continue
                if tier == "runner":
                    # A breakout is at the top of its range by definition, so the pullback gate
                    # does not apply to it. The volume and extension checks did that job.
                    if runner_open >= RUNNER_MAX_OPEN:
                        skipped.append(f"{coin} runner cap {RUNNER_MAX_OPEN} reached")
                        continue
                    last_run = max((t.get("closed", 0) for t in st["trades"]
                                    if t.get("coin") == coin and t.get("tier") == "runner"), default=0)
                    if time.time() - last_run < RUNNER_COOLDOWN:
                        skipped.append(f"{coin} runner cooling off")
                        continue
                    b = None
                elif tier == "penny":
                    # The percent run is the entry. The hourly pullback gate would refuse it
                    # for sitting high in its range, which is exactly where a 20% runner is.
                    if penny_open >= PENNY_MAX_OPEN:
                        skipped.append(f"{coin} penny cap {PENNY_MAX_OPEN} reached")
                        continue
                    last_pen = max((t.get("closed", 0) for t in st["trades"]
                                    if t.get("coin") == coin and t.get("tier") == "penny"), default=0)
                    if time.time() - last_pen < RUNNER_COOLDOWN:
                        skipped.append(f"{coin} penny cooling off")
                        continue
                    b = None
                else:
                    try:
                        b = bias_view(hour_fn(coin))
                    except Exception:
                        b = None
                    ok, why = gate_entry(tier, b)
                    if not ok:
                        skipped.append(f"{coin} {why}")
                        continue
                key = brain_key(tier, b["bias"] if b else "any")
                good, fast = payer_flags(brain, key, coin, mk.get(coin))
                if tier != "penny":
                    # A penny runner is the Commander's percent rule, not a regime cell.
                    # The trained plan buys only a dip in a breakout, which would drop this lane.
                    r_ok, r_why = regime_gate(tier, mk.get(coin), good=good, fast=fast)
                    if not r_ok:
                        skipped.append(f"{coin} {r_why}")
                        continue
                if not brain_allows(brain, key):
                    skipped.append(f"{coin} GBrain paused {key}: too many still open")
                    continue
                usd = min(trade_size_usd(basis), st["cash"])
                if usd < MIN_TRADE_USD:
                    notes.append("cash too small for another position")
                    break
                try:
                    px = price_fn(coin)
                except Exception:
                    continue
                tgt = (PENNY_GOAL if tier == "penny" else SCALP_TARGET if tier == "scalp"
                       else RUNNER_GOAL if tier == "runner" else TARGET)
                r_fr = risk_r(mk.get(coin))
                tgt_px = max(px * (1 + tgt), r_target_px(px, r_fr))
                st["cash"] = round(st["cash"] - usd, 4)
                ctx = entry_context(coin, mk.get(coin), news, b, tier)
                st["positions"].append({"coin": coin, "entry": px, "usd": usd, "tier": tier, "r": r_fr,
                                        "opened": int(time.time()),
                                        "target": round(tgt_px, 8),
                                        "setup": key, "bias": b["bias"] if b else None,
                                        "pos24": round(b["pos"], 2) if b else None, "ctx": ctx})
                journal_write("open", "paper", {"coin": coin, "tier": tier, "entry": px, "usd": usd,
                                                "target": round(tgt_px, 8),
                                                "setup": key, "ctx": ctx})
                brain_record_open(brain, key, coin)
                notes.append(f"paper BUY {coin} ({tier}) ${usd:.2f} at {px}")
                bought += 1
                if tier == "dip":
                    dips_open += 1
                if tier == "early":
                    early_open += 1
                if tier == "runner":
                    runner_open += 1
                if tier == "penny":
                    penny_open += 1
                    st["positions"][-1]["peak"] = px
            brain_save(brain)
        if not notes:
            held_n = len(st["positions"])
            extra = " +1 runner" if held_n > MAX_OPEN else ""
            n5 = sum(1 for m in mk.values() if move_ok(m) and dollar_move(m) is not None)
            npen = sum(1 for m in mk.values() if penny_ok(m))
            notes.append(f"holding {held_n} of {MAX_OPEN}{extra}; {npen} penny runners up "
                         f"{PENNY_MIN_CHG:.0f}%+; closes only in profit"
                         if st["positions"] else
                         f"waiting: {n5} coins moved ${MIN_MOVE_USD:.0f}+, "
                         f"{npen} penny runners up {PENNY_MIN_CHG:.0f}%+, no setup yet")
        if not any("BUY" in n or "sold" in n for n in notes) and any(
                m.get("coiling") and not m.get("early") for m in mk.values()):
            notes.append("coils watched, none have started")
        st["skipped"] = skipped[:10]
        st["last_note"] = "; ".join(notes) + (
            f" | skipped {len(skipped)}: " + "; ".join(skipped[:3]) if skipped else "")
        save(st)
        return st


def market_view(runner_give=None):
    """Everything the Coins, Charts and Hints pages read. Never raises."""
    try:
        rows = coinbase_client.universe()
        mk = _market_copy() or load_market()
        news = load_news()
        sl = strength_table(rows, mk)
        sm = {s["coin"]: s["strength"] for s in sl}
        picks = primary_picks(mk, news=news)
        now = int(time.time())
        coins = []
        for i, r in enumerate(rows):
            row = {"coin": r["coin"], "product_id": r["product_id"], "price": r["price"],
                   "change_24h": r["change_24h"], "volume_usd": r["volume_usd"],
                   "rank": i + 1, "tracked": i < TOP_N}
            m = mk.get(r["coin"])
            if m:
                s = signal_for(r["coin"], m, sm.get(r["coin"]), news, runner_give=runner_give)
                row.update(wr=s["wr"], trend=s["trend"], range_pct=s["range_pct"],
                           strength=s["strength"], action=s["action"], why=s["why"],
                           target=s["target"], net_per_100=s["net_per_100"],
                           news=s["news"], pick=r["coin"] in picks, age=now - m["ts"])
                row.update(coiling=bool(m.get("coiling")), early=bool(m.get("early")),
                           squeeze=m.get("squeeze"), early_score=m.get("early_score") or 0.0,
                           room=m.get("room"))
            coins.append(row)
        early = [c for c in coins if c.get("coiling") or c.get("early")]
        if not early:
            for row in load_early():
                if not isinstance(row, dict) or not row.get("coin"):
                    continue
                row = dict(row)
                row["why"] = row.get("why") or early_why(row)
                early.append(row)
        early.sort(key=lambda c: (0 if c.get("early") else 1, -(c.get("early_score") or 0)))
        return {"ok": True, "coins": coins, "strength": sl, "picks": picks, "early": early[:8],
                "hints": hints(rows, mk, news, runner_give=runner_give), "scanned": len(mk),
                "tracked": min(TOP_N, len(rows)), "ts": now,
                "news": {"fresh": news.get("market_mood") is not None, "mood": news.get("market_mood"),
                         "bull_run": news.get("bull_run", []), "social": news.get("social"),
                         "moon": news.get("moon", []), "avoid": news.get("avoid", []),
                         "summary": news.get("summary")},
                "config": {"target": TARGET, "scalp_target": SCALP_TARGET,
                           "fraction": FRACTION, "max_open": MAX_OPEN,
                           "min_range_pct": MIN_RANGE * 100, "fee_per_side": FEE,
                           "runner_arm": RUNNER_ARM,
                           "runner_give": RUNNER_GIVE if runner_give is None else runner_give,
                           "penny_min_chg": PENNY_MIN_CHG, "penny_max_px": PENNY_MAX_PX,
                           "dex": dex_launches.view(rows)}}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def snapshot():
    """For the dashboard. Never raises."""
    try:
        with LOCK:
            st = load()
        st["equity"] = round(equity(st), 2)
        st["wins"] = sum(1 for t in st["trades"] if t["pnl"] > 0)
        st["daily"] = daily_progress(st["trades"], st["equity"])
        st["brain"] = brain_view(BRAIN_FILE)
        news = load_news()
        st["news"] = {"fresh": news.get("market_mood") is not None,
                      "mood": news.get("market_mood"),
                      "bull_run": news.get("bull_run", []),
                      "social": news.get("social"),
                      "moon": news.get("moon", []),
                      "avoid": news.get("avoid", [])}
        st["config"] = {"fraction": FRACTION, "fee_per_side": FEE, "target": TARGET,
                        "scalp_target": SCALP_TARGET, "top_n": TOP_N,
                        "min_range_pct": MIN_RANGE * 100, "max_open": MAX_OPEN,
                        "runner_through": RUNNER_THROUGH,
                        "max_dip": MAX_DIP, "min_drift_pct": MIN_DRIFT * 100,
                        "bull_run_score": BULL_RUN_SCORE, "mood_no_scalp": MOOD_NO_SCALP,
                        "social_feed": True,
                        "min_move_usd": MIN_MOVE_USD, "min_capture_usd": MIN_CAPTURE_USD,
                        "penny_max_px": PENNY_MAX_PX, "penny_min_chg": PENNY_MIN_CHG,
                        "penny_arm": PENNY_ARM,
                        "close_only_in_profit": True, "paper_only": True,
                        "daily_target": DAILY_TARGET}
        return {"ok": True, **st}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def engine_loop(every=15):
    while True:
        try:
            tick()
        except Exception:
            pass
        time.sleep(every)
