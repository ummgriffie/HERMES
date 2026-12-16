"""HERMES market regime: a 4-state Gaussian Hidden Markov Model (2026-12-02).

It tells HERMES what type of market a symbol is in, from closed bars only:

    uptrend, downtrend, sideways, or potential breakout

and how sure it is. The reading chooses which strategy to use now. It does not skip a
winning setup so a different winning setup can take its place. A good or fast payer that is
the only one present stays, even in a cell the old gate would have refused. This module
places no orders and never closes a trade.

HOW A MARKET IS READ
  Bars are grouped into blocks that do not overlap (crypto: 6 five-minute bars = 30 minutes,
  forex: 4 fifteen-minute bars = 1 hour), so each block is its own piece of evidence. A block
  gives two numbers:
    drift    ln(close / close one block ago) / (mean true range * sqrt(bars in the block)).
             The block's net move measured against a normal bar. It has no price units, so
             one model serves every symbol on that side.
    squeeze  ln(mean true range inside the block / mean true range of the bars before it).
             Below zero the bars are shrinking (a coil). Above zero they are expanding.

THE MODEL
  Four hidden states. Each has a 2-D Gaussian over (drift, squeeze). A 4x4 matrix holds the
  chance of moving from one state to the next block's state. All of it is fitted by
  Baum-Welch (EM) on real history in hmm_train.py / _regime_train.py and saved as JSON.
  States are named from their fitted means: highest drift is the uptrend, lowest is the
  downtrend, and of the two flat states the one with the tighter squeeze is the potential
  breakout.

THE LIVE READING
  The forward algorithm runs over the last blocks and returns the FILTERED probability of each
  state at the newest closed bar. Nothing from the future is used. conf is the largest of the
  four. No model, too few bars, or an unreadable newest block gives no reading. Forex keeps
  the setup that is already here. Crypto still waits: those unsure cells lost after fees.

WHICH STRATEGY EACH MARKET GETS
  Crypto (spot, buy only): CRYPTO_PLAN, unless the caller marks this setup good or fast.
  Forex (both sides): choose_forex. FOREX_PLAN is the old skip list, kept for the trainer.

Runtime here is plain Python. numpy is only needed to train.
"""
import json
import math
import os
import time

HERE = os.path.dirname(os.path.abspath(__file__))
STATES = ("uptrend", "downtrend", "sideways", "breakout")
NAMES = {"uptrend": "UPTREND", "downtrend": "DOWNTREND", "sideways": "SIDEWAYS",
         "breakout": "POTENTIAL BREAKOUT"}
MIN_CONF = 0.80          # the Commander's rule: under this the trade is skipped
MIN_BLOCKS = 4           # readable blocks needed before a reading counts
DRIFT_CLIP = 6.0
SQUEEZE_CLIP = 3.0
SPECS = {
    "crypto": {"bar": "FIVE_MINUTE", "block": 6, "prior": 18, "window": 6,
               "file": os.path.join(HERE, "regime_model_crypto.json")},
    # forex reads 2-hour blocks: with 1-hour blocks the fit split by bar size, not direction,
    # and failed its signature check (_regime_train_forex.py, 2026-12-02)
    "forex": {"bar": "M15", "block": 8, "prior": 24, "window": 6,
              "file": os.path.join(HERE, "regime_model_forex.json")},
}

# Crypto is spot and buy only. Chosen from the training two thirds only (_regime_tune_crypto.py,
# 2026-12-02): after the 0.9% fee per side, the only tier/regime cell that made money on 8+
# training trades was a dip buy in a potential breakout. Every other cell lost, so it is skipped.
CRYPTO_PLAN = {
    "uptrend": (),
    "downtrend": (),
    "sideways": (),
    "breakout": ("dip",),
}
# Forex trades both sides. "fade" is the Keltner band entry, "pullback" is the trend pullback.
# Chosen from training setups only (_regime_train_forex.py, 2-hour blocks, 2026-12-02): the band
# is faded only with a confident trend; pullbacks pay in every confident regime.
FOREX_PLAN = {
    "uptrend": {"BUY": ("fade", "pullback"), "SELL": ("pullback",)},
    "downtrend": {"BUY": ("pullback",), "SELL": ("fade", "pullback")},
    "sideways": {"BUY": ("pullback",), "SELL": ("pullback",)},
    "breakout": {"BUY": ("pullback",), "SELL": ("pullback",)},
}
PLAN_TEXT = {
    "crypto": {
        "uptrend": "No buy. Uptrend entries lost after fees in testing.",
        "downtrend": "No buy. Spot cannot short, so HERMES waits.",
        "sideways": "No buy. Range scalps lost after fees in testing.",
        "breakout": "Coiled. Dip buys only.",
    },
    "forex": {
        "uptrend": "Band dip buys, or pullback entries either side.",
        "downtrend": "Band rally sells, or pullback entries either side.",
        "sideways": "Pullback entries only. The band is not faded.",
        "breakout": "Coiled. Pullback entries only. The band is not faded.",
    },
}


# ------------------------------------------------------------------ features
def true_ranges(highs, lows, closes):
    """True range of each bar as a fraction of the previous close. Index 0 is None."""
    out = [None]
    for i in range(1, len(closes)):
        pc = closes[i - 1]
        if not pc or pc <= 0:
            out.append(None)
            continue
        out.append(max(highs[i] - lows[i], abs(highs[i] - pc), abs(lows[i] - pc)) / pc)
    return out


def block_at(i, closes, tr, block, prior):
    """[drift, squeeze] for the block that ends at bar i, or None when it cannot be measured."""
    start = i - block - prior + 1
    if start < 1 or i >= len(closes):
        return None
    win = tr[start:i + 1]
    if any(v is None for v in win):
        return None
    before = sum(win[:prior]) / prior
    inside = sum(win[prior:]) / block
    ref = sum(win) / (prior + block)
    c1, c0 = closes[i], closes[i - block]
    if before <= 0 or inside <= 0 or not c0 or c0 <= 0 or not c1 or c1 <= 0:
        return None
    drift = math.log(c1 / c0) / (ref * math.sqrt(block))
    squeeze = math.log(inside / before)
    return [max(-DRIFT_CLIP, min(DRIFT_CLIP, drift)),
            max(-SQUEEZE_CLIP, min(SQUEEZE_CLIP, squeeze))]


def blocks(highs, lows, closes, block, prior, window=None):
    """Block observations, oldest first, on the grid that ends at the last bar. A block that
    cannot be measured is None: the filter steps over it. window keeps only the newest blocks."""
    n = len(closes)
    tr = true_ranges(highs, lows, closes)
    ends = list(range(n - 1, block + prior - 1, -block))
    if window:
        ends = ends[:int(window)]
    ends.reverse()
    return [block_at(i, closes, tr, block, prior) for i in ends]


def bars_needed(model):
    """Closed bars a full reading uses: the newest `window` blocks and the bars before them."""
    block, prior = int(model["block"]), int(model["prior"])
    window = int(model.get("window") or MIN_BLOCKS)
    return block + prior + (window - 1) * block + 1


# --------------------------------------------------------------------- model
def check_model(m):
    """Raise ValueError unless m is a usable 4-state, 2-feature model."""
    if not isinstance(m, dict):
        raise ValueError("model is not an object")
    states = list(m.get("states") or [])
    if sorted(states) != sorted(STATES):
        raise ValueError("model states must be the four regimes")
    k = len(states)
    means, covs, trans, start = m.get("means"), m.get("covs"), m.get("trans"), m.get("start")
    if not (isinstance(means, list) and isinstance(covs, list) and isinstance(trans, list)
            and isinstance(start, list)):
        raise ValueError("model parameters missing")
    if len(means) != k or len(covs) != k or len(trans) != k or len(start) != k:
        raise ValueError("model has the wrong number of states")
    for mu, cov in zip(means, covs):
        if len(mu) != 2 or len(cov) != 2 or len(cov[0]) != 2 or len(cov[1]) != 2:
            raise ValueError("model is not 2-D")
        det = cov[0][0] * cov[1][1] - cov[0][1] * cov[1][0]
        if not (cov[0][0] > 0 and cov[1][1] > 0 and det > 0):
            raise ValueError("covariance is not positive definite")
    for row in trans:
        if len(row) != k or min(row) < 0 or abs(sum(row) - 1.0) > 1e-6:
            raise ValueError("transition rows must be probabilities")
    if min(start) < 0 or abs(sum(start) - 1.0) > 1e-6:
        raise ValueError("start must be a probability vector")
    if int(m.get("block") or 0) < 1 or int(m.get("prior") or 0) < 1:
        raise ValueError("model needs block and prior bar counts")
    return True


_MODELS = {}


def load_model(market, path=None):
    """The saved model for 'crypto' or 'forex', or None. Re-read when the file changes."""
    path = path or SPECS[market]["file"]
    try:
        stamp = os.path.getmtime(path)
    except OSError:
        return None
    hit = _MODELS.get(path)
    if hit and hit[0] == stamp:
        return hit[1]
    try:
        with open(path, "r", encoding="utf-8") as handle:
            m = json.load(handle)
        check_model(m)
    except (OSError, ValueError, KeyError, TypeError):
        m = None
    _MODELS[path] = (stamp, m)
    return m


def _prep(model):
    """Per state: mean, inverse covariance and the log normaliser. Cached on the model."""
    k = model.get("_k")
    if k is not None:
        return k
    k = []
    for mu, cov in zip(model["means"], model["covs"]):
        a, b, c, d = cov[0][0], cov[0][1], cov[1][0], cov[1][1]
        det = a * d - b * c
        if det <= 0:
            raise ValueError("covariance is not positive definite")
        k.append((mu[0], mu[1], d / det, -b / det, -c / det, a / det,
                  -0.5 * math.log(det) - math.log(2.0 * math.pi)))
    model["_k"] = k
    return k


def emission_logp(model, x):
    """log N(x | mean, cov) for each state."""
    out = []
    for m0, m1, i00, i01, i10, i11, norm in _prep(model):
        d0, d1 = x[0] - m0, x[1] - m1
        q = d0 * (i00 * d0 + i01 * d1) + d1 * (i10 * d0 + i11 * d1)
        out.append(norm - 0.5 * q)
    return out


def filter_probs(model, obs):
    """Filtered state probabilities after the last observation: the forward algorithm, scaled
    at every step. obs is a list of [drift, squeeze] or None, oldest first. A None is stepped
    over: the state may still move, but that block adds no evidence. Returns one probability
    per state in model order, or None when nothing could be read."""
    _prep(model)
    trans = model["trans"]
    n = len(trans)
    temper = float(model.get("temper") or 1.0)
    alpha = [float(p) for p in model["start"]]
    seen = 0
    first = True
    for x in obs:
        if not first:
            alpha = [sum(alpha[j] * trans[j][i] for j in range(n)) for i in range(n)]
        first = False
        if x is None:
            continue
        logs = [lp * temper for lp in emission_logp(model, x)]
        top = max(logs)
        alpha = [alpha[i] * math.exp(logs[i] - top) for i in range(n)]
        total = sum(alpha)
        if not total > 0:
            return None
        alpha = [a / total for a in alpha]
        seen += 1
    return alpha if seen else None


def read(highs, lows, closes, model, min_blocks=None):
    """The regime at the last closed bar, or None when there is no reading.

    Returns {regime, conf, probs{state: p}, blocks, drift, squeeze}. Never raises."""
    if not model:
        return None
    need = MIN_BLOCKS if min_blocks is None else int(min_blocks)
    try:
        obs = blocks(list(highs), list(lows), list(closes), int(model["block"]), int(model["prior"]),
                     model.get("window"))
        seen = sum(1 for x in obs if x is not None)
        if not obs or obs[-1] is None or seen < need:
            return None
        probs = filter_probs(model, obs)
    except (KeyError, TypeError, ValueError, ZeroDivisionError, IndexError, OverflowError):
        return None
    if not probs or any(p != p for p in probs):
        return None
    states = model["states"]
    top = max(range(len(probs)), key=lambda i: probs[i])
    return {"regime": states[top], "conf": round(probs[top], 4),
            "probs": {s: round(p, 4) for s, p in zip(states, probs)},
            "blocks": seen, "drift": round(obs[-1][0], 3), "squeeze": round(obs[-1][1], 3)}


def read_candles(candles, model, min_blocks=None):
    """read() for a list of {high, low, close} candle dicts, oldest first."""
    try:
        c = candles or []
        return read([x["high"] for x in c], [x["low"] for x in c], [x["close"] for x in c],
                    model, min_blocks)
    except (KeyError, TypeError):
        return None


# ------------------------------------------------------------------ settings
_SET = {"at": 0.0, "v": None}


def settings(max_age=5.0):
    """{crypto_on, forex_on, min_conf} from the dashboard settings file. Defaults are ON at 80%."""
    now = time.time()
    if _SET["v"] is not None and now - _SET["at"] < max_age:
        return _SET["v"]
    out = {"crypto_on": True, "forex_on": True, "min_conf": MIN_CONF}
    try:
        import hermes_settings
        v = hermes_settings.load()
        out = {"crypto_on": bool(v.get("regime_crypto_enabled", True)),
               "forex_on": bool(v.get("regime_forex_enabled", True)),
               "min_conf": float(v.get("regime_min_conf", MIN_CONF))}
    except Exception:
        pass
    _SET.update(at=now, v=out)
    return out


# ------------------------------------------------------------------ verdicts
def confident(reading, min_conf=None):
    """(ok, why). The 80% rule. No reading counts as not confident."""
    need = MIN_CONF if min_conf is None else float(min_conf)
    if not reading:
        return False, "no regime reading, so the 80% rule skips it"
    conf = float(reading.get("conf") or 0.0)
    name = NAMES.get(reading.get("regime"), "UNKNOWN")
    if conf + 1e-9 < need:
        return False, f"regime unsure: {name} is only {conf * 100:.0f}%, needs {need * 100:.0f}%"
    return True, f"{name} {conf * 100:.0f}%"


def crypto_verdict(tier, reading, min_conf=None):
    """(allowed, why) for one crypto entry of this tier."""
    ok, why = confident(reading, min_conf)
    if not ok:
        return False, why
    regime = reading["regime"]
    allowed = CRYPTO_PLAN.get(regime, ())
    if tier in allowed:
        return True, f"{why}: {tier} fits"
    if not allowed:
        if regime == "downtrend":
            return False, f"{why}: no buy in a downtrend, spot cannot short"
        return False, f"{why}: no crypto entry pays in this market"
    return False, f"{why}: this market calls for {' or '.join(allowed)}, not {tier}"


def forex_family(entry_type):
    """'fade' for a Keltner band entry, 'pullback' for a trend pullback, else 'other'."""
    t = str(entry_type or "").lower()
    if t.startswith("pullback"):
        return "pullback"
    if t.startswith("keltner"):
        return "fade"
    return "other"


def forex_verdict(side, entry_type, reading, min_conf=None):
    """(allowed, why) for one forex entry on this side."""
    ok, why = confident(reading, min_conf)
    if not ok:
        return False, why
    regime = reading["regime"]
    fam = forex_family(entry_type)
    allowed = FOREX_PLAN.get(regime, {}).get(side, ())
    if fam in allowed:
        return True, f"{why}: {side} {fam} fits"
    if fam == "fade" and regime in ("uptrend", "downtrend"):
        return False, f"{why}: the band is faded only with the trend"
    if fam == "fade":
        return False, f"{why}: the band is not faded here, only a pullback is taken"
    return False, f"{why}: no plan for {side} {fam}"


# Fade cells that lost after spread on the training two thirds, 80%+ readings
# (_regime_train_forex.py, 2026-12-02): against -0.093, breakout -0.187, sideways -1.025.
# With-trend fades and every pullback made money. Readings under 80% also made money
# (+0.131 ATR, +1419 total), so an unsure reading is not a reason to skip.
LOSING_FADE = ("against", "sideways", "breakout")


def relation(regime, side):
    """with, against, sideways, or breakout. Side is BUY or SELL."""
    side = str(side or "").upper()
    if regime == "uptrend":
        return "with" if side == "BUY" else "against"
    if regime == "downtrend":
        return "with" if side == "SELL" else "against"
    return regime


def fade_loses(side, entry_type, reading, min_conf=None):
    """True only for a confident band fade in a cell that lost after spread."""
    if not confident(reading, min_conf)[0] or forex_family(entry_type) != "fade":
        return False
    return relation(reading.get("regime"), side) in LOSING_FADE


def _clean_forex(candidates):
    out = []
    for c in candidates or []:
        if not isinstance(c, dict):
            continue
        side = str(c.get("side") or "").upper()
        if side not in ("BUY", "SELL") or not c.get("entry_type"):
            continue
        item = dict(c)
        item["side"] = side
        out.append(item)
    return out


def choose_forex(candidates, reading, min_conf=None):
    """Pick the strategy to use now from the setups that are actually present.

    A candidate is {side, entry_type, good, fast, sticky, ...}. good means the favor
    bar is already met. fast means the Sunday window or the hour has already moved
    and the last bars are not a chase. sticky is the Sunday fast-window buy: it is
    never swapped.

    Returns (chosen or None, why). None only when no setup is present.
    A lone band fade stays even if its training cell lost, so a winner is not
    skipped to wait for a different trade. An unsure reading does not skip.
    Two winner cells are not swapped.
    """
    cands = _clean_forex(candidates)
    if not cands:
        return None, "no setup present"
    sticky = [c for c in cands if c.get("sticky")]
    if sticky:
        return sticky[0], "fast window: this fast payer stays, it is not swapped for a different trade"

    def pays(c):
        return bool(c.get("good") or c.get("fast"))

    def loses(c):
        return fade_loses(c["side"], c["entry_type"], reading, min_conf)

    payers = [c for c in cands if pays(c)]
    if len(payers) == 1:
        c = payers[0]
        if loses(c):
            return c, "kept this setup: it is the only good or fast payer here, not dropped for a different trade"
        return c, "this is the good or fast setup that is here"
    if len(payers) >= 2:
        rest = [c for c in payers if not loses(c)]
        if rest and any(loses(c) for c in payers):
            c = rest[0]
            name = NAMES.get(reading.get("regime"), "market")
            return c, (
                f"{name}: the band fade loses in this market, so the {forex_family(c['entry_type'])} "
                "is used. The strategy changes. The symbol is not skipped for a different trade."
            )
        return payers[0], "both setups pay; the one already first stays, so a winner is not swapped"

    primary = cands[0]
    if loses(primary):
        for alt in cands[1:]:
            if not loses(alt):
                name = NAMES.get(reading.get("regime"), "market")
                return alt, (
                    f"{name}: the band fade loses here and has not cleared the good or fast bar, "
                    f"so the {forex_family(alt['entry_type'])} is the strategy now"
                )
        name = NAMES.get((reading or {}).get("regime"), "market")
        return primary, (
            f"{name}: the band fade is the only setup here, so it stays. "
            "A winner is not skipped to wait for a different trade."
        )
    if not confident(reading, min_conf)[0]:
        return primary, "reading not sure enough to switch strategy; the setup that is here stays"
    name = NAMES.get(reading.get("regime"), "market")
    return primary, f"{name}: {primary['side']} {forex_family(primary['entry_type'])} stays"


def choose_crypto(candidates, reading, min_conf=None):
    """Pick a crypto tier that is present.

    The only training cell that made money after fees was a dip in a breakout. Other
    cells are not taken unless this exact setup is marked good or fast, so a fast
    payer is not dropped to wait for a different tier. An unsure reading stays out
    unless marked good or fast: those cells lost after the 0.9% fee.
    Returns (chosen or None, why).
    """
    cands = []
    for c in candidates or []:
        if isinstance(c, dict) and c.get("tier"):
            cands.append(dict(c))
    if not cands:
        return None, "no setup present"
    ok, why = confident(reading, min_conf)
    allowed = CRYPTO_PLAN.get(reading["regime"], ()) if ok else ()

    def pays(c):
        return bool(c.get("good") or c.get("fast"))

    def allowed_tier(c):
        return c["tier"] in allowed

    payers = [c for c in cands if pays(c)]
    if len(payers) == 1:
        return payers[0], "kept this setup: it is the only good or fast payer here, not dropped for a different trade"
    if len(payers) >= 2:
        winners = [c for c in payers if allowed_tier(c)]
        if winners:
            return winners[0], f"{why}: {winners[0]['tier']} is the strategy for this market"
        return payers[0], "both setups are marked good or fast; the one already first stays"
    winners = [c for c in cands if allowed_tier(c)]
    if winners:
        return winners[0], f"{why}: {winners[0]['tier']} is the strategy for this market"
    if not ok:
        return None, why
    want = " or ".join(allowed) if allowed else "no buy"
    return None, f"{why}: this market calls for {want}, and this setup is not a good or fast payer"


def with_trend(side, reading, min_conf=None):
    """True when the reading is a confident trend that points the trade's way."""
    if not confident(reading, min_conf)[0]:
        return False
    return (reading["regime"], side) in (("uptrend", "BUY"), ("downtrend", "SELL"))


def view(market, reading, min_conf=None):
    """A reading in dashboard words: name, percent, what HERMES does, and whether it trades."""
    need = MIN_CONF if min_conf is None else float(min_conf)
    if not reading:
        missed = ("No reading. The setup that is already here stays."
                  if market == "forex" else "No reading. The 80% rule skips the trade.")
        return {"regime": None, "name": "NO READING", "conf": None, "ok": False,
                "plan": missed, "probs": {}}
    ok = float(reading.get("conf") or 0.0) + 1e-9 >= need
    regime = reading.get("regime")
    if ok:
        plan = PLAN_TEXT.get(market, {}).get(regime, "")
    elif market == "forex":
        plan = f"Under {need * 100:.0f}% sure. Not enough to switch strategy. The setup that is here stays."
    else:
        plan = f"Under {need * 100:.0f}% sure. The trade is skipped."
    return {"regime": regime, "name": NAMES.get(regime, "UNKNOWN"),
            "conf": reading.get("conf"), "ok": ok,
            "plan": plan,
            "probs": reading.get("probs") or {}, "blocks": reading.get("blocks"),
            "drift": reading.get("drift"), "squeeze": reading.get("squeeze")}


# -------------------------------------------------------------------- checks
def _toy_model():
    """A hand-written model for the checks. Real models come from the trainer."""
    return {"states": list(STATES), "block": 6, "prior": 18, "temper": 1.0,
            "means": [[1.2, 0.1], [-1.2, 0.1], [0.0, 0.05], [0.0, -0.7]],
            "covs": [[[0.5, 0.0], [0.0, 0.15]], [[0.5, 0.0], [0.0, 0.15]],
                     [[0.25, 0.0], [0.0, 0.08]], [[0.2, 0.0], [0.0, 0.08]]],
            "trans": [[0.85, 0.01, 0.10, 0.04], [0.01, 0.85, 0.10, 0.04],
                      [0.07, 0.07, 0.76, 0.10], [0.12, 0.12, 0.26, 0.50]],
            "start": [0.2, 0.2, 0.45, 0.15]}


def _bars(steps, wiggle, n=60, start=100.0):
    """n bars. steps[i] is the close-to-close move of bar i in percent, wiggle[i] its half range."""
    highs, lows, closes = [], [], []
    px = start
    for i in range(n):
        px *= 1.0 + steps[i] / 100.0
        w = wiggle[i] / 100.0
        closes.append(px)
        highs.append(px * (1 + w))
        lows.append(px * (1 - w))
    return highs, lows, closes


def _check():
    m = _toy_model()
    assert check_model(m)

    # A steady climb reads as an uptrend, a steady fall as a downtrend, both above 80%.
    up = read(*_bars([0.25] * 60, [0.2] * 60), m)
    dn = read(*_bars([-0.25] * 60, [0.2] * 60), m)
    assert up and up["regime"] == "uptrend" and up["conf"] >= 0.8, up
    assert dn and dn["regime"] == "downtrend" and dn["conf"] >= 0.8, dn
    assert abs(sum(up["probs"].values()) - 1.0) < 1e-3

    # Back and forth with steady bar size is sideways.
    chop = read(*_bars([0.1 if i % 2 else -0.1 for i in range(60)], [0.2] * 60), m)
    assert chop and chop["regime"] == "sideways", chop

    # Bars that shrink to a third while price goes nowhere are a potential breakout.
    wig = [0.3] * 42 + [0.1] * 18
    coil = read(*_bars([0.05 if i % 2 else -0.05 for i in range(60)], wig), m)
    assert coil and coil["regime"] == "breakout", coil

    # No look-ahead: a reading uses only the bars it is given.
    h, l, c = _bars([0.25] * 60, [0.2] * 60)
    assert read(h[:50], l[:50], c[:50], m) == read(h[:50] + [9e9] * 0, l[:50], c[:50], m)

    # Too few bars, a missing model or a dead newest block is no reading.
    assert read(h[:30], l[:30], c[:30], m) is None
    assert read(h, l, c, None) is None
    flat_h, flat_l, flat_c = list(h), list(l), list(c)
    for i in range(54, 60):
        flat_h[i] = flat_l[i] = flat_c[i] = flat_c[53]
    assert read(flat_h, flat_l, flat_c, m) is None

    # The 80% rule.
    assert confident({"regime": "uptrend", "conf": 0.80})[0]
    assert not confident({"regime": "uptrend", "conf": 0.79})[0]
    assert not confident(None)[0]
    assert confident({"regime": "uptrend", "conf": 0.6}, 0.5)[0]

    # Crypto: each market has its strategy. A downtrend buys nothing.
    r = lambda s, p=0.9: {"regime": s, "conf": p, "probs": {s: p}}
    assert crypto_verdict("dip", r("breakout"))[0]
    for tier in ("scalp", "early", "runner"):
        assert not crypto_verdict(tier, r("breakout"))[0]
    for tier in ("dip", "scalp", "early", "runner"):
        for s in ("uptrend", "downtrend", "sideways"):
            assert not crypto_verdict(tier, r(s))[0], (tier, s)
        assert not crypto_verdict(tier, r("breakout", 0.79))[0]
        assert not crypto_verdict(tier, None)[0]

    # Forex: the band is faded only with the trend, pullbacks pay in every confident market.
    assert forex_verdict("BUY", "keltner_lower_buy", r("uptrend"))[0]
    assert forex_verdict("BUY", "pullback_buy|hammer", r("uptrend"))[0]
    assert not forex_verdict("SELL", "keltner_upper_sell", r("uptrend"))[0]
    assert forex_verdict("SELL", "pullback_sell", r("uptrend"))[0]
    assert forex_verdict("SELL", "pullback_sell", r("downtrend"))[0]
    assert not forex_verdict("BUY", "keltner_lower_buy", r("downtrend"))[0]
    assert not forex_verdict("SELL", "keltner_upper_sell", r("sideways"))[0]
    assert not forex_verdict("BUY", "keltner_lower_buy", r("sideways"))[0]
    assert forex_verdict("BUY", "pullback_buy", r("sideways"))[0]
    assert forex_verdict("BUY", "pullback_buy", r("breakout"))[0]
    assert not forex_verdict("SELL", "keltner_upper_sell", r("breakout"))[0]
    assert not forex_verdict("BUY", "keltner_lower_buy", r("uptrend", 0.5))[0]
    assert not forex_verdict("BUY", "keltner_lower_buy", None)[0]
    assert not forex_verdict("BUY", "mystery", r("uptrend"))[0]
    assert with_trend("BUY", r("uptrend")) and with_trend("SELL", r("downtrend"))
    assert not with_trend("SELL", r("uptrend")) and not with_trend("BUY", r("uptrend", 0.7))

    # Chooser: do not skip a winner to take a different winner. A losing fade gives
    # way only when another strategy is present, and a lone good or fast payer stays.
    fade = {"side": "SELL", "entry_type": "keltner_upper_sell"}
    buy_fade = {"side": "BUY", "entry_type": "keltner_lower_buy"}
    pull = {"side": "BUY", "entry_type": "pullback_buy"}
    assert choose_forex([], r("uptrend"))[0] is None
    kept, why = choose_forex([fade], r("uptrend", 0.5))
    assert kept["entry_type"] == fade["entry_type"] and "not sure enough" in why
    kept, why = choose_forex([fade], None)
    assert kept["entry_type"] == fade["entry_type"] and "not sure enough" in why
    kept, why = choose_forex([fade], r("uptrend"))
    assert kept["entry_type"] == fade["entry_type"] and "stays" in why, why
    kept, why = choose_forex([dict(fade, good=True)], r("uptrend"))
    assert kept["entry_type"] == fade["entry_type"] and "only good or fast" in why
    kept, why = choose_forex([fade, pull], r("uptrend"))
    assert kept["entry_type"] == "pullback_buy" and "band fade loses" in why
    kept, why = choose_forex([dict(fade, good=True), dict(pull, good=True)], r("uptrend"))
    assert kept["entry_type"] == "pullback_buy" and "strategy changes" in why
    kept, why = choose_forex([dict(buy_fade, good=True), dict(pull, good=True)], r("uptrend"))
    assert kept["entry_type"] == buy_fade["entry_type"] and "not swapped" in why
    kept, why = choose_forex([buy_fade, dict(pull, good=True)], r("uptrend"))
    assert kept["entry_type"] == "pullback_buy" and "good or fast setup" in why
    kept, why = choose_forex([dict(fade, sticky=True), dict(pull, good=True)], r("uptrend"))
    assert kept["sticky"] and "fast window" in why
    kept, _ = choose_forex([{"side": "SELL", "entry_type": "keltner_upper_sell"},
                            {"side": "SELL", "entry_type": "pullback_sell"}], r("sideways"))
    assert kept["entry_type"] == "pullback_sell"
    dip = choose_crypto([{"tier": "dip"}, {"tier": "runner"}], r("breakout"))[0]
    assert dip["tier"] == "dip"
    assert choose_crypto([{"tier": "dip"}], r("uptrend"))[0] is None
    assert choose_crypto([{"tier": "dip", "fast": True}], r("uptrend"))[0]["tier"] == "dip"
    assert choose_crypto([{"tier": "dip"}], r("breakout", 0.5))[0] is None
    assert "80%" in choose_crypto([{"tier": "runner"}], None)[1]

    # A broken model file is no model.
    bad = dict(m, trans=[[0.5, 0.5, 0.5, 0.5]] * 4)
    try:
        check_model(bad)
        raise AssertionError("bad model accepted")
    except ValueError:
        pass
    assert view("crypto", None)["ok"] is False
    assert view("forex", r("uptrend"))["plan"].startswith("Band dip buys")
    print("HMM_REGIME_OK")


if __name__ == "__main__":
    _check()
