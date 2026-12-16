"""Trainer for the HERMES market regime model (hmm_regime.py). numpy only. Places no orders.

Baum-Welch (EM) for a Gaussian Hidden Markov Model with full 2x2 covariances, run on many
equal-length sequences at once. The forward and backward passes are scaled at every step, so
long sequences do not underflow.

The live bot never imports this file. It reads the saved JSON through hmm_regime.py.
"""
import json
import math
import os
import time

import numpy as np

import hmm_regime as hr

MIN_VAR = 1e-3          # added to every variance, so a state cannot collapse onto one point
TRANS_FLOOR = 1e-4      # no transition is ever exactly impossible


# ------------------------------------------------------------------ features
def features_np(high, low, close, block, prior):
    """[n, 2] array of (drift, squeeze) for the block ending at each bar. NaN where the block
    cannot be measured. Must match hmm_regime.block_at bar for bar."""
    h, l, c = (np.asarray(x, float) for x in (high, low, close))
    n = len(c)
    out = np.full((n, 2), np.nan)
    if n <= block + prior:
        return out
    pc = c[:-1]
    with np.errstate(divide="ignore", invalid="ignore"):
        tr = np.maximum.reduce([h[1:] - l[1:], np.abs(h[1:] - pc), np.abs(l[1:] - pc)]) / pc
    tr = np.where(pc > 0, tr, np.nan)
    tr = np.concatenate([[np.nan], tr])                 # tr[i] belongs to bar i
    cs = np.cumsum(np.nan_to_num(tr, nan=0.0))
    bad = np.cumsum(np.isnan(tr).astype(int))

    def win_sum(lo, hi):                                # sum of tr[lo..hi] inclusive, per bar index
        return cs[hi] - cs[lo - 1]

    idx = np.arange(block + prior, n)
    start = idx - block - prior + 1
    mid = idx - block                                   # last bar of the prior window
    n_bad = bad[idx] - bad[start - 1]
    before = win_sum(start, mid) / prior
    inside = win_sum(mid + 1, idx) / block
    ref = win_sum(start, idx) / (prior + block)
    c1, c0 = c[idx], c[idx - block]
    ok = (n_bad == 0) & (before > 0) & (inside > 0) & (c0 > 0) & (c1 > 0)
    with np.errstate(divide="ignore", invalid="ignore"):
        drift = np.log(c1 / c0) / (ref * math.sqrt(block))
        squeeze = np.log(inside / before)
    drift = np.clip(drift, -hr.DRIFT_CLIP, hr.DRIFT_CLIP)
    squeeze = np.clip(squeeze, -hr.SQUEEZE_CLIP, hr.SQUEEZE_CLIP)
    out[idx[ok], 0] = drift[ok]
    out[idx[ok], 1] = squeeze[ok]
    return out


def grid(feat, block, phase=0):
    """Rows of feat on one non-overlapping grid: bars phase, phase+block, ..."""
    return feat[phase::block]


def chunks(seqs, length):
    """Cut sequences ([T_i, 2] arrays that may hold NaN rows) into [N, length, 2] with no NaN.
    A NaN row ends the run it sits in. A run shorter than length is dropped."""
    out = []
    for s in seqs:
        good = ~np.isnan(s).any(axis=1)
        i, n = 0, len(s)
        while i < n:
            if not good[i]:
                i += 1
                continue
            j = i
            while j < n and good[j]:
                j += 1
            for a in range(i, j - length + 1, length):
                out.append(s[a:a + length])
            i = j
    if not out:
        return np.empty((0, length, 2))
    return np.stack(out)


# ----------------------------------------------------------------------- hmm
def log_gauss(X, means, covs):
    """log N(x | mean_k, cov_k) for X [..., D] -> [..., K]."""
    X = np.asarray(X, float)
    K, D = means.shape
    out = np.empty(X.shape[:-1] + (K,))
    for k in range(K):
        d = X - means[k]
        inv = np.linalg.inv(covs[k])
        sign, logdet = np.linalg.slogdet(covs[k])
        if sign <= 0:
            raise ValueError("covariance is not positive definite")
        q = np.einsum("...d,de,...e->...", d, inv, d)
        out[..., k] = -0.5 * (q + logdet + D * math.log(2.0 * math.pi))
    return out


def forward_backward(X, p):
    """Scaled forward-backward on X [N, T, D]. Returns (gamma [N,T,K], xi_sum [K,K], loglik)."""
    means, covs, trans, start = p["means"], p["covs"], p["trans"], p["start"]
    N, T, _ = X.shape
    K = len(start)
    logB = log_gauss(X, means, covs)
    top = logB.max(axis=2, keepdims=True)
    B = np.exp(logB - top)
    alpha = np.empty((N, T, K))
    scale = np.empty((N, T))
    a = start[None, :] * B[:, 0, :]
    scale[:, 0] = a.sum(axis=1)
    alpha[:, 0, :] = a / scale[:, 0, None]
    for t in range(1, T):
        a = (alpha[:, t - 1, :] @ trans) * B[:, t, :]
        scale[:, t] = a.sum(axis=1)
        alpha[:, t, :] = a / scale[:, t, None]
    loglik = float((np.log(scale) + top[:, :, 0]).sum())
    beta = np.empty((N, T, K))
    beta[:, T - 1, :] = 1.0
    xi = np.zeros((K, K))
    for t in range(T - 2, -1, -1):
        w = beta[:, t + 1, :] * B[:, t + 1, :] / scale[:, t + 1, None]
        beta[:, t, :] = w @ trans.T
        xi += alpha[:, t, :].T @ w
    xi *= trans
    return alpha * beta, xi, loglik


def stationary(trans):
    """The long-run share of time in each state: the left eigenvector of trans for eigenvalue 1."""
    p = np.full(len(trans), 1.0 / len(trans))
    for _ in range(5000):
        q = p @ trans
        if np.abs(q - p).max() < 1e-13:
            p = q
            break
        p = q
    return p / p.sum()


def tie_means(means, w):
    """Parameter tying for the regime model (STATES order: up, down, sideways, breakout).
    The two trend states get mirror-image drift (+d, -d), the two flat states get zero drift.
    Squeeze means stay free. Without this, EM on crypto splits the market by bar size and the
    'uptrend' ends up a wide-bar state that barely climbs."""
    m = np.array(means, float)
    tot = w[0] + w[1]
    d = (w[0] * m[0, 0] - w[1] * m[1, 0]) / tot if tot > 0 else 0.0
    d = max(d, 0.0)
    m[0, 0], m[1, 0] = d, -d
    m[2, 0] = m[3, 0] = 0.0
    return m


def fit(X, init, iters=300, tol=1e-7, log=None, tie=False):
    """Baum-Welch on X [N, T, D]. init holds means, covs, trans, start as arrays.
    Returns (params, loglik_history). Stops when the gain per observation is under tol.
    tie=True applies tie_means() in every M-step (generalised EM, state order is kept)."""
    p = {k: np.array(v, float) for k, v in init.items()}
    N, T, D = X.shape
    K = len(p["start"])
    flat = X.reshape(-1, D)
    hist = []
    for it in range(iters):
        gamma, xi, ll = forward_backward(X, p)
        hist.append(ll)
        if log and (it % 10 == 0):
            log(f"iter {it} loglik/obs {ll / (N * T):.6f}")
        if it and (ll - hist[-2]) / (N * T) < tol:
            break
        g = gamma.reshape(-1, K)
        w = g.sum(axis=0)
        means = (g.T @ flat) / w[:, None]
        if tie:
            means = tie_means(means, w)
        covs = np.empty((K, D, D))
        for k in range(K):
            d = flat - means[k]
            covs[k] = (d * g[:, k, None]).T @ d / w[k] + MIN_VAR * np.eye(D)
        trans = xi / xi.sum(axis=1, keepdims=True)
        trans = np.maximum(trans, TRANS_FLOOR)
        trans /= trans.sum(axis=1, keepdims=True)
        start = gamma[:, 0, :].sum(axis=0)
        start = np.maximum(start / start.sum(), 1e-6)
        p = {"means": means, "covs": covs, "trans": trans, "start": start / start.sum()}
    return p, hist


def rule_init(flat):
    """A starting point from plain rules, so EM starts from the four ideas and not from noise.
    Top quarter of drift = up, bottom quarter = down. Of the flat middle, the tightest 30% by
    squeeze = potential breakout, the rest = sideways. EM then moves everything freely."""
    d, s = flat[:, 0], flat[:, 1]
    lo, hi = np.quantile(d, [0.25, 0.75])
    mid = (d > lo) & (d < hi)
    cut = np.quantile(s[mid], 0.30)
    groups = [d >= hi, d <= lo, mid & (s > cut), mid & (s <= cut)]     # STATES order
    means = np.array([flat[g].mean(axis=0) for g in groups])
    covs = np.array([np.cov(flat[g].T) + MIN_VAR * np.eye(2) for g in groups])
    K = 4
    trans = np.full((K, K), 0.15 / (K - 1))
    np.fill_diagonal(trans, 0.85)
    return {"means": means, "covs": covs, "trans": trans, "start": np.full(K, 1.0 / K)}


def name_states(p):
    """Reorder fitted states into hmm_regime.STATES order by their means.
    Highest drift = uptrend, lowest = downtrend, and of the other two the lower squeeze mean is
    the potential breakout. Returns (params, order)."""
    m = p["means"]
    up = int(np.argmax(m[:, 0]))
    down = int(np.argmin(m[:, 0]))
    rest = [k for k in range(len(m)) if k not in (up, down)]
    rest.sort(key=lambda k: m[k, 1])
    order = [up, down, rest[1], rest[0]]
    out = {"means": m[order], "covs": p["covs"][order],
           "trans": p["trans"][np.ix_(order, order)], "start": p["start"][order]}
    return out, order


def signature(p):
    """(ok, problems). Do the named states actually look like their names?"""
    m = p["means"]
    sd = np.sqrt(np.array([c[0, 0] for c in p["covs"]]))
    up, down, side, brk = m[0], m[1], m[2], m[3]
    problems = []
    if not up[0] > 0.3:
        problems.append(f"uptrend drift mean {up[0]:.2f} is not clearly positive")
    if not down[0] < -0.3:
        problems.append(f"downtrend drift mean {down[0]:.2f} is not clearly negative")
    flat_cap = 0.5 * min(up[0], -down[0])
    if abs(side[0]) > flat_cap:
        problems.append(f"sideways drift mean {side[0]:.2f} is not flat")
    if abs(brk[0]) > flat_cap:
        problems.append(f"breakout drift mean {brk[0]:.2f} is not flat")
    if not brk[1] < side[1] - 0.15:
        problems.append(f"breakout squeeze {brk[1]:.2f} is not tighter than sideways {side[1]:.2f}")
    if not brk[1] < 0:
        problems.append(f"breakout squeeze mean {brk[1]:.2f} is not a contraction")
    return (not problems), problems, {"drift_sd": [round(float(x), 3) for x in sd]}


# ---------------------------------------------------------------- evaluation
def posterior(X, p):
    """Smoothed state probabilities [N, T, K]: the hindsight view that uses the whole sequence."""
    return forward_backward(X, p)[0]


def window_filter(seq, p, window, temper=1.0):
    """Filtered probabilities exactly as the live bot computes them: for every position t, start
    from p['start'] and run the forward algorithm over the last `window` observations only.
    seq is [T, D] with no NaN. Returns [T, K] with NaN rows where t < window - 1."""
    T = len(seq)
    K = len(p["start"])
    out = np.full((T, K), np.nan)
    if T < window:
        return out
    logB = log_gauss(seq, p["means"], p["covs"]) * temper
    ends = np.arange(window - 1, T)
    alpha = None
    for step in range(window):
        lb = logB[ends - (window - 1) + step]
        b = np.exp(lb - lb.max(axis=1, keepdims=True))
        alpha = p["start"][None, :] * b if alpha is None else (alpha @ p["trans"]) * b
        alpha = alpha / alpha.sum(axis=1, keepdims=True)
    out[ends] = alpha
    return out


def live_probs_np(feat, p, block, prior, window, min_blocks=None, temper=1.0, lo=None):
    """For EVERY bar i: the probabilities hmm_regime.read() returns when bar i is the newest
    closed bar. This is the replay's regime, so it must equal the live reading.

    feat is features_np() over the whole history. lo[i] is the index of the oldest bar the live
    bot would hold at bar i (0 = it holds everything). Returns [n, K], NaN rows where the live
    bot would have no reading."""
    need = hr.MIN_BLOCKS if min_blocks is None else int(min_blocks)
    n = len(feat)
    start, trans = p["start"], p["trans"]
    lo = np.zeros(n, int) if lo is None else np.asarray(lo, int)
    good = ~np.isnan(feat).any(axis=1)
    logb = log_gauss(np.nan_to_num(feat), p["means"], p["covs"]) * temper
    b_all = np.exp(logb - logb.max(axis=1, keepdims=True))
    alpha = np.tile(start, (n, 1))
    started = np.zeros(n, bool)
    seen = np.zeros(n, int)
    ok = np.zeros(n, bool)
    ends = np.arange(n)
    for w in range(window):
        j = ends - (window - 1 - w) * block
        exists = j - block - prior >= lo            # the block is on the live grid
        jj = np.clip(j, 0, n - 1)
        ok = exists & good[jj]
        alpha = np.where(started[:, None], alpha @ trans, alpha)   # no move before the first block
        started |= exists
        upd = alpha * b_all[jj]
        upd = upd / upd.sum(axis=1, keepdims=True)
        alpha = np.where(ok[:, None], upd, alpha)
        seen += ok
    return np.where((ok & (seen >= need))[:, None], alpha, np.nan)


def to_model(market, p, meta=None, block=None, prior=None, window=None):
    """A JSON-ready model dict in hmm_regime.STATES order. start is the stationary distribution,
    because the live filter starts cold on a short window."""
    spec = hr.SPECS[market]
    start = stationary(p["trans"])
    m = {"market": market, "version": 1, "bar": spec["bar"],
         "block": int(block or spec["block"]), "prior": int(prior or spec["prior"]),
         "window": int(window or spec["window"]), "states": list(hr.STATES), "temper": 1.0,
         "means": [[float(v) for v in row] for row in p["means"]],
         "covs": [[[float(v) for v in r] for r in c] for c in p["covs"]],
         "trans": [[float(v) for v in row] for row in p["trans"]],
         "start": [float(v) for v in start],
         "trained_at": time.strftime("%Y-%m-%dT%H:%M:%S")}
    # exact row sums after the float round trip
    m["trans"] = [[v / sum(row) for v in row] for row in m["trans"]]
    m["start"] = [v / sum(m["start"]) for v in m["start"]]
    if meta:
        m.update(meta)
    hr.check_model(m)
    return m


def save_model(model, path):
    body = {k: v for k, v in model.items() if not k.startswith("_")}
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(body, handle, indent=1)
    os.replace(tmp, path)
    return path


def arrays(model):
    """The numpy view of a saved model dict."""
    return {"means": np.array(model["means"], float), "covs": np.array(model["covs"], float),
            "trans": np.array(model["trans"], float), "start": np.array(model["start"], float)}
