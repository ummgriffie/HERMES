import MetaTrader5 as mt5
import pandas as pd
import time
from datetime import datetime, timedelta
import json
import os
import sys

# Never crash on a log line: when output goes to a file or pipe (Task Scheduler,
# a log redirect) Windows uses cp1252, which cannot print some banner characters.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from gbrain import GBrain
from fibonacci import calculate_retracement_levels, is_at_fib_confluence, detect_recent_swing_high_low, get_fib_entry_signal, format_fib_levels
from candlestick_mastery import get_candlestick_signal, get_pattern_description, get_latest_pattern_summary
from keltner_side import entry_side
import fast_window  # CADCHF/USDCHF: Sunday 17:00 reopen hour, close by 4 hours in profit
from placement import MAX_ADVERSE_USD, closed_bar_rejected, loss_cap_hit, placement_ok
from pullback import pullback_side
import hmm_regime  # chooses fade or pullback from the market; does not drop a good or fast setup
import news_gate
import htf_trend
import currency_strength
import williams_r  # second confirmation after the meter: oversold for BUY, overbought for SELL
import ma_cross  # 50/100 M15 trend veto: no entry against the trend
import range_gate  # waits for the pullback: no buy at the top, no sell at the bottom of the range
import max_hold  # 60-minute limit on HERMES trades (Commander, 2026-12-09)
import manual_shield  # cuts the worst manual loser near a stop-out, never a winner (2026-12-10)
import pullback_lane  # pullbacks (not XAUUSD) skip the range gate and H1+H4 structure: replay 2026-12-04
import structure_gate  # fast setups only: with the hour's move, not chasing the last few bars
import structure_side  # H1+H4 swing structure side filter + structure stop for sizing (2026-12-01)
import batch_edge  # cheap spread + a started impulse, then a ranked set of 3 (2026-12-01)
import book_plan  # flat book waits for a favorable basket; an open book can take individuals
import trade_role  # runner = rising profit; lagger = a long stall. Time is not a runner.
import margin_gate
import gold_target
import pip_target  # 50 pip profit target on every trade (2026-12-01)
import gold_reach  # gold only when its take-profit is within a few M1 ATR, for fast wins (2026-12-13)
import early_lock
import profit_trail  # 1% giveback from the profit peak when the take-profit is not hit
import index_floor  # indices: take-profit $25 or more, trail never under $5 (2026-12-04)
import gold_snipe  # dashboard GOLD SNIPE switch: banks fast gold winners while ON
from profit_stop import STOP_LOCK_USD, profit_stop, take_profit_price
from compound_targets import DAILY_CEILING_USD, compounding_targets, day_banked_from_deals
from telegram_notify import leg_why, notify_basket, notify_started, notify_trade
import quick_bank
import speed_mode  # SPEED flag + the idle fill that keeps a trade on
import speed_target  # SPEED button: 20+ gap, range gate + structure off, min lot, $0.82 target (2026-12-04)
import pace  # SPEED = normal HERMES with its clock sped up 5x
import quota  # SPEED: rank by expected $/min and pace toward $15 per 15 minutes (2026-12-07)
import lot_cap  # max lot: forex 0.03, indices 0.10, gold 0.02 (2026-12-07)
import index_first  # market open: index setups first, forex only when no index setup (2026-12-09)
import index_guard  # indices: 2-of-3 trend veto and a loss stop on entry (2026-12-10)
import map_gate  # MARKET MAP veto: no entry against the map's structure or into an opposing order block (2026-12-11)
import sweep_gate  # SWEEP veto: no forex/oil entry right in front of an untaken 2h liquidity pool (2026-12-15)
import trend_pool_gate  # TREND-POOL veto: no counter-trend forex entry under/over an untaken daily pool (2026-12-15)
import crypto_mode  # SOLUSD live path; new entries only while the dashboard CRYPTO switch is ON
import forward_test  # paper book; records a setup, never sends an order

# === SPREAD FILTER RESTORED ===
# This guard was silently removed during the shift to the independent bot.
# It prevents entries when spread is too wide (common cause of losses on XAU and GBPJPY).
MAX_SPREAD = 25.0  # points (~2.5 pips on XAUUSD#, reasonable for GBPJPY#)

# === ORB + SAFE TREND TRAILING (new per request) ===
# ORB: Catch Opening Range Breakout setups (break of recent 15-bar range + MACD confirmation)
# Trend riding: Hold trades longer using safe ATR-based trailing stop (1.5x ATR) once in profit
ORB_BARS = 15
SAFE_TRAIL_ATR_MULT = 1.5

# === ALL ORIGINAL GUARDS RESTORED ===
# These protections were in place in the approved versions before the independent bot drifted:
# - Strict one trade per symbol at a time (magic number check)
# - Primary: manual close only (bot does NOT close on opposite signal alone)
# - Auto-reopen a new trade immediately after any manual close
# - $2+ profit filter (only consider exits when profit >= $2)
# - Clear real-time logging of every state and decision
# - Range Guard (no entries inside Keltner Channel)
# - Spread filter (now restored)
# - 45-second cooldown between entries
# - Balance printed on startup and every 60 seconds
# - Trailing once +$2, auto-close at $5+
# + NEW: ORB breakout entries + safe ATR trailing for trend rides

HERE = os.path.dirname(os.path.abspath(__file__))
BALANCE_FILE = os.path.join(HERE, "latest_balance.json")
LOG_FILE = os.path.join(HERE, "hermes_live.log")
PEAK_FILE = os.path.join(HERE, "profit_peaks.json")

def log_to_file(message):
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"{datetime.now().strftime('%H:%M:%S')} | {message}\n")
    except:
        pass


def _forward_exit_fields(symbol, lot, info, tp_usd=None):
    """The live exits for a paper trade: target pips (50, $25+ indices, $0.82 in SPEED),
    or a crypto dollar target, plus the trail floor and the 10-pip minimum room."""
    pip = pip_target.pip_price(info, symbol)
    room = None
    if info is not None and pip and lot and info.trade_tick_size and info.trade_tick_value:
        room = round((pip * profit_trail.MIN_GIVEBACK_PIPS / info.trade_tick_size) * info.trade_tick_value * lot, 2)
    return {
        "pip": pip,
        "target_pips": None if tp_usd else speed_target.target_pips(info, symbol, lot),
        "target_usd": tp_usd,
        "min_room_usd": room,
        "trail_floor": index_floor.trail_floor(symbol, profit_trail.MATURE_USD),
    }


def _forward_mark(symbol):
    """Mark the open paper trade for this symbol with the live exits. Never sends an order."""
    try:
        if not forward_test.has_open(symbol):
            return
        if forward_test.needs_backfill(symbol):
            _old = next((t for t in forward_test.open_trades() if t.get("symbol") == symbol), {})
            if forward_test.backfill(symbol, _forward_exit_fields(symbol, _old.get("lot"), mt5.symbol_info(symbol))):
                log_to_file(f"FORWARD {symbol} older paper trade given the live exits")
        tick = mt5.symbol_info_tick(symbol)
        if tick is None:
            return
        _acct = mt5.account_info()
        closed = forward_test.mark(symbol, tick.bid, tick.ask, balance=_acct.balance if _acct else None)
        if closed:
            msg = f"FORWARD {closed.get('reason')} {symbol} ${float(closed.get('profit') or 0):.2f} (paper, no order)"
            print(f"{datetime.now().strftime('%H:%M:%S')} | {msg}")
            log_to_file(msg)
    except Exception as err:
        log_to_file(f"FORWARD mark error {symbol} {err}")


def _forward_consider(symbol, signal, entry_type, lot, info, tp_usd=None):
    """Record a paper trade from a setup that already passed the live gates.

    The paper trade carries the live exits: the same take-profit pips (50, $25+ on
    indices, $0.82 in SPEED), the profit trail floor and its 10-pip minimum room.
    """
    try:
        if not forward_test.is_on():
            return
        tick = mt5.symbol_info_tick(symbol)
        if tick is None or info is None:
            return
        _acct = mt5.account_info()
        result = forward_test.consider(dict({
            "symbol": symbol,
            "signal": signal,
            "entry_type": entry_type,
            "lot": lot,
            "bid": tick.bid,
            "ask": tick.ask,
            "tick_size": getattr(info, "trade_tick_size", None),
            "tick_value": getattr(info, "trade_tick_value", None),
            "balance": _acct.balance if _acct else None,
            "speed": speed_target.active(),
        }, **_forward_exit_fields(symbol, lot, info, tp_usd)), max_open=MAX_OPEN_TRADES)
        if result.get("opened"):
            trade = result["trade"]
            _tgt = (f"${trade['target_usd']:.2f}" if trade.get("target_usd")
                    else f"{trade['target_pips']:.1f} pips" if trade.get("target_pips") else "no target")
            msg = (
                f"FORWARD paper {trade['direction']} {symbol} @ {trade['entry']} "
                f"lot {trade['lot']} target {_tgt} (no broker order)"
            )
            print(f"{datetime.now().strftime('%H:%M:%S')} | {msg}")
            log_to_file(msg)
    except Exception as err:
        log_to_file(f"FORWARD consider error {symbol} {err}")

# Configuration
# MT5 login is local: see mt5_login.py / mt5_credentials.json (never committed)
COMMENT = "HERMES"

# Live symbols only. No paper log: a signal either sends an order or the margin
# guard skips it. Gold's broker point is 0.001, so a normal $0.20 spread is 200
# points. The shared 25-point cap was blocking every gold entry. 400 points = $0.40.
# Index minimum lot is 0.1 (NDX ~$131 margin, SPX ~$36 on 2026-11-24).
# Majors added 2026-11-25 at the broker minimum 0.01. On this account that is
# about $1 margin each. The $0.90 stop is then ~9 pips (USD pairs) or ~14 pips
# (USDJPY), wide enough that a 1-pip spread does not eat the stop. A 3-pip
# spike is blocked (max_spread 30 points).
SYMBOLS = {
    "XAUUSD#": {"lot": 0.01, "magic": 234006, "max_spread": 400},
    "GBPJPY#": {"lot": 0.05, "magic": 234007, "max_spread": 40},
    "NDXUSD#": {"lot": 0.1, "magic": 234008, "max_spread": 350},
    "SPXUSD#": {"lot": 0.1, "magic": 234009, "max_spread": 300},
    # Dow added 2026-12-04. Broker minimum 0.1. The 2026-12-04 read: 160 point
    # spread, about $255 margin at 0.1, so the margin guard skips it until the
    # account can carry it and still leave the forex reserve.
    "DJIUSD#": {"lot": 0.1, "magic": 234026, "max_spread": 400},
    # Oil added 2026-12-10 (broker names probed from MT5: Brent BRNUSD#, US crude WTIUSD#).
    # Broker minimum 0.1 lot. Normal spread read 21-23 points, so the cap sits at 80.
    "BRNUSD#": {"lot": 0.1, "magic": 234027, "max_spread": 80},
    "WTIUSD#": {"lot": 0.1, "magic": 234028, "max_spread": 80},
    "USDJPY#": {"lot": 0.05, "magic": 234010, "max_spread": 30},
    "EURUSD#": {"lot": 0.05, "magic": 234011, "max_spread": 30},
    "GBPUSD#": {"lot": 0.05, "magic": 234012, "max_spread": 30},
    "AUDUSD#": {"lot": 0.05, "magic": 234013, "max_spread": 30},
    # AUDCHF# and CHFJPY# removed 2026-11-25. Not tradeable.
    "CADCHF#": {"lot": 0.05, "magic": 234015, "max_spread": 30},
    "EURCHF#": {"lot": 0.05, "magic": 234016, "max_spread": 30},
    "GBPCHF#": {"lot": 0.05, "magic": 234017, "max_spread": 30},
    "NZDCHF#": {"lot": 0.05, "magic": 234018, "max_spread": 30},
    "USDCHF#": {"lot": 0.05, "magic": 234020, "max_spread": 30},
    # SOLUSD has no # on this broker. Lot 0.50 is the cap. crypto_mode.plan()
    # prefers a lot that keeps a 400% margin level. When that gate has no room,
    # a small lot may use free margin if the broker minimum fits. BTC does not
    # fit a couple of dollars of free margin. The CRYPTO switch defaults off.
    "SOLUSD": {"lot": 0.50, "magic": 234021, "max_spread": 50},
    # Same book, no # on this broker. Spreads below are points from the
    # 2026-11-27 read (BTC 1375-2305, ETH 580, BNB 14, BCH 599). The cap
    # sits above a normal widen. plan() still refuses a lot free margin
    # cannot hold. BTC at 0.01 needs about $60, so it stays out.
    "BTCUSD": {"lot": 0.50, "magic": 234022, "max_spread": 8000},
    "ETHUSD": {"lot": 0.50, "magic": 234023, "max_spread": 2000},
    "BNBUSD": {"lot": 0.50, "magic": 234024, "max_spread": 150},
    "BCHUSD": {"lot": 0.50, "magic": 234025, "max_spread": 2000},
}
# Forex pairs are 0.05. Gold stays 0.02. Indexes stay at the broker minimum 0.1.
# Up to 3 trades may be open. They close together only at the compounding
# take-profit or basket, never at the $0.80 lock. A red leg holds the set.
# The daily ceiling is $1100 booked. Targets scale in compound_targets.py and
# never fall under these floors, so a small account is not asked to hold for $1100.
MAX_OPEN_TRADES = 5
TAKE_PROFIT_USD = 5.0
BASKET_TAKE_PROFIT_USD = 50.0
SESSION_TARGET_USD = DAILY_CEILING_USD

# Per-symbol MACD threshold (2026-11-23): |histogram| must be >= MACD_K x ATR(20).
# K is calibrated so gold keeps its old 0.08 behaviour at its median ATR (1.6165);
# GBPJPY goes from 0% of bars passing the old fixed 0.08 to ~81% (m1_scalp_results.json).
MACD_K = 0.08 / 1.6165

# STOP RULE (2026-11-25). The $0.90 loss stop and the $0.12 "profit" lock both
# closed red: gold ticket stop at 3530.280 lost $0.63, and two scratch stops
# filled a few points through and printed -$0.03. A stop is placed only once
# it locks STOP_LOCK_USD ($0.80). That is the cushion so the fill still clears
# $0.50 after the slip we just saw. Until price gets there, there is no stop.
# A red close is refused. The trail follows price and never gives that floor back.
TRAIL_BUFFER_USD = 0.20
# 2026-11-25: only positive closers, every winner above $5. Closes under the
# 5 dollar bar are refused, the broker stop only exists once it locks $6.50
# (the 0.80 lock booked +$0.44), and the -$1.50 adverse cut no longer closes.
MIN_WINNER_USD = 5.0
MIN_CLOSE_PROFIT = MIN_WINNER_USD
STOP_LOCK_USD = max(STOP_LOCK_USD, 6.50)
ADVERSE_CAP_CLOSES = False
# 1 = independent entries (2026-11-30): up to MAX_OPEN_TRADES at once, each setup opens as
# soon as it is ready and each winner is banked on its own. Above 1, setups wait for a full set.
BASKET_SIZE = 1

# === DASHBOARD SETTINGS ===
# hermes_settings.json is written by the dashboard settings page. It is read once
# at startup, so a saved change applies when the bot restarts. A missing or bad
# value falls back to the default for that key (hermes_settings.load never raises).
import hermes_settings
import compound_targets as _ct
import keltner_side as _ks
import placement as _pl
import pullback as _pb

SETTINGS = hermes_settings.load()
DAILY_CEILING_USD = SETTINGS["daily_ceiling_usd"]
SESSION_TARGET_USD = DAILY_CEILING_USD
_ct.DAILY_CEILING_USD = DAILY_CEILING_USD
_ct.COMPOUND_RATE = SETTINGS["compound_rate"]
_ct.BASKET_FLOOR_USD = SETTINGS["basket_floor_usd"]
_ct.TAKE_PROFIT_FLOOR_USD = SETTINGS["take_profit_floor_usd"]
MIN_WINNER_USD = SETTINGS["min_winner_usd"]
MIN_CLOSE_PROFIT = MIN_WINNER_USD
QUICK_BANK_ENABLED = SETTINGS["quick_bank_enabled"]
QUICK_BANK_USD = SETTINGS["quick_bank_usd"]
QUICK_BANK_WINDOW_MIN = SETTINGS["quick_bank_window_min"]
MAX_ADVERSE_USD = SETTINGS["max_adverse_usd"]
_pl.ZONE_FRAC = _ks.ZONE_FRAC = SETTINGS["band_zone_pct"]
_ks.CHASE_TOUCHES = SETTINGS["chase_touches"]
ADVERSE_CAP_CLOSES = SETTINGS["adverse_cap_closes"]
MAX_OPEN_TRADES = SETTINGS["max_open_trades"]
BASKET_SIZE = SETTINGS["basket_size"]
INDEX_MARGIN_RESERVE_USD = SETTINGS["index_margin_reserve_usd"]
index_first.ENABLED = SETTINGS["index_first_enabled"]
PULLBACK_ENABLED = SETTINGS["pullback_enabled"]
_pb.SLOPE_BARS = SETTINGS["pullback_slope_bars"]
_pb.LOOKBACK = SETTINGS["pullback_lookback"]
_pb.MIN_SLOPE_ATR = SETTINGS["pullback_min_slope_atr"]
_pb.EXTENSION_ATR = SETTINGS["pullback_extension_atr"]
_pb.TOUCH_ATR = SETTINGS["pullback_touch_atr"]
STOP_LOCK_USD = SETTINGS["stop_lock_usd"]
profit_trail.GIVEBACK_PCT = SETTINGS["giveback_pct"]
TRAIL_BUFFER_USD = SETTINGS["trail_buffer_usd"]
SAFE_TRAIL_ATR_MULT = SETTINGS["safe_trail_atr_mult"]
ENTRY_COOLDOWN_S = SETTINGS["entry_cooldown_s"]
SCAN_INTERVAL_S = SETTINGS["scan_interval_s"]
# Small-account mode (2026-11-25). The saved values above are the BASE. Each scan pass,
# small_account.profile(balance, _BASE) returns what to run with: a winner bar that scales
# with the balance (about $1 at $15), one trade at a time, and a lot ladder. From the
# graduation balance up the profile returns the saved values untouched.
import small_account
SMALL_ACCOUNT_ENABLED = SETTINGS["small_account_enabled"]
small_account.ENABLED = SMALL_ACCOUNT_ENABLED
small_account.GRADUATE_BALANCE = SETTINGS["graduate_balance_usd"]
small_account.REACH_MAX_ATR = SETTINGS["small_reach_max_atr"]
small_account.MICRO_BAR = SETTINGS["micro_bar_usd"]
small_account.MICRO_BELOW = SETTINGS["micro_below_usd"]
small_account.MICRO_REACH_ATR = SETTINGS["micro_reach_max_atr"]
gold_reach.MAX_REACH_ATR = SETTINGS["gold_tp_reach_max_atr"]
small_account.LADDER_USD_PER_STEP = SETTINGS["ladder_usd_per_step"]
small_account.LADDER_MAX_LOT = SETTINGS["ladder_max_lot"]
_BASE = {
    "min_winner": MIN_WINNER_USD, "bank_usd": QUICK_BANK_USD, "bank_window_min": QUICK_BANK_WINDOW_MIN,
    "max_open": MAX_OPEN_TRADES, "basket_size": BASKET_SIZE, "stop_lock": STOP_LOCK_USD,
    "adverse_cap": MAX_ADVERSE_USD, "take_floor": _ct.TAKE_PROFIT_FLOOR_USD,
    "basket_floor": _ct.BASKET_FLOOR_USD,
}
PROFILE = small_account.apply_climb(small_account.profile(None, _BASE), None, _BASE)
_last_tier = None
STALE_S = 180
for _name, _cfg in SYMBOLS.items():
    _s = SETTINGS["symbols"].get(_name)
    if _s:
        _cfg["lot"] = _s["lot"]
        _cfg["max_spread"] = _s["max_spread"]
        _cfg["enabled"] = _s["enabled"]
print(
    f"Settings loaded: ceiling ${DAILY_CEILING_USD:.0f} | cap ${MAX_ADVERSE_USD:.2f} | "
    f"{BASKET_SIZE} of {MAX_OPEN_TRADES} legs | pullback {'on' if PULLBACK_ENABLED else 'off'} | "
    f"{sum(1 for c in SYMBOLS.values() if c.get('enabled', True))} symbols on"
)
if os.environ.get("HERMES1_LOCAL") == "1":
    import hermes1
    SYMBOLS = hermes1.narrow_symbols(SYMBOLS, os.environ.get("HERMES1_SYMBOL", ""))
    COMMENT = "HERMES1"
    _h1_cfg = next(iter(SYMBOLS.values()))
    print(f"HERMES1 {next(iter(SYMBOLS))} magic {_h1_cfg['magic']} — this terminal's account only")


def runner_buffer_usd(profit):
    """Room behind price. A $0.20 trail fills on one tick and gives up the rest."""
    return max(1.50, 0.25 * max(float(profit or 0.0), 0.0))

print("=== HERMES — BATCH OF " + str(BASKET_SIZE) + " · MAX " + str(MAX_OPEN_TRADES) + " · 100 PIP FOREX / 50 PIP GOLD+OIL TARGET · PROFIT ONLY ===")
print("• Setup first: Keltner or pullback. Then meter, Williams, range, M15 trend, H1 and H4 structure, no chase, cheap spread, highly favorable.")
print("• Batch: a flat book waits for " + str(BASKET_SIZE) + " highly favorable symbols. An open book can take an individual until " + str(MAX_OPEN_TRADES) + ".")
print("• Runner: profit that keeps rising, fast or slow. A long stall is a lagger. Time does not make a runner.")
print("• Broker target: 100 pips on forex pairs, 50 pips on gold and oil ($" + format(index_floor.TAKE_PROFIT_USD, ".0f") + "+ on indices, $" + format(speed_target.TARGET_USD, ".2f") + " while SPEED is on). If that target is not hit, the profit trail locks the winner.")
print("• A software close at $" + str(MIN_WINNER_USD) + " or less is refused, except the profit trail. A red close is refused.")
print("• Profit trail: HERMES trades only. Kicks in at $" + format(profit_trail.MATURE_USD, ".0f") + "+ ($" + format(index_floor.TRAIL_FLOOR_USD, ".0f") + " indices). Gives back the larger of " + str(int(profit_trail.GIVEBACK_PCT * 100)) + "% of balance and " + format(profit_trail.MIN_GIVEBACK_PIPS, ".0f") + " pips from the peak. Never a loss stop.")
print("• Manual trades: your TP and SL decide the exit. HERMES does not move your TP and does not trail them.")
print("• Up to " + str(MAX_OPEN_TRADES) + " open at once, one trade per symbol (magic protected). No one-at-a-time rule.")
print("• MANUAL CLOSE is available. The bot does not close a trade just because the signal flipped.")
print("• Spread filter on (max " + str(MAX_SPREAD) + " points) and a " + str(ENTRY_COOLDOWN_S) + "-second cooldown between entries")
print("• LOT CEILINGS: forex " + format(lot_cap.FOREX_MAX, ".2f") + ", gold " + format(lot_cap.GOLD_MAX, ".2f") + ", indices " + format(lot_cap.INDEX_MAX, ".2f") + ". The sizer picks the lot under that; SPEED uses the broker minimum.")
print("• LIVE symbols: XAUUSD# BRNUSD# WTIUSD# GBPJPY# USDJPY# EURUSD# GBPUSD# AUDUSD# CADCHF# EURCHF# GBPCHF# NZDCHF# USDCHF#")
print("• INDICES PAUSED: " + ("NDXUSD# SPXUSD# DJIUSD# send no new orders until the Commander turns index_floor.INDICES_PAUSED off." if index_floor.INDICES_PAUSED else "off."))
print("• INDEX METER: NDX, SPX and DJI are their own bars. Buy needs 10+ above neutral and a firm hour. A strong dollar is not an index signal.")
print("• INDEX PROFIT: take-profit $" + format(index_floor.TAKE_PROFIT_USD, ".0f") + " or more, trail never locks or closes under $" + format(index_floor.TRAIL_FLOOR_USD, ".0f") + ".")
print("• INDEX FIRST: " + ("ON. While the index market is open, a ready index setup is sent and forex waits. Forex trades only when no index setup is ready. Gold and crypto are not held back." if index_first.ENABLED else "OFF. Forex and indices compete equally."))
print("• LIVE orders: SOLUSD BTCUSD ETHUSD BNBUSD BCHUSD only while the dashboard CRYPTO switch is ON")
print("• FORWARD test (paper): " + ("ON" if forward_test.is_on() else "OFF") + ". Paper trades use the live exits and never send an order.")
print("• Margin guard: skips any entry the account cannot afford (logged, not sent)")
print("• Keltner side is final: sell the upper band, buy a fresh lower band. No hard buy.")
print("• REGIME: a confident reading picks fade or pullback. A good or fast setup is not dropped for a different winner. An unsure reading does not skip.")
print("• FAST WINDOW: CADCHF and USDCHF lower-band buy only in the first hour after Sunday 17:00. Close by 4 hours, and only in profit.")
print("• Risky place blocked: no entry on an unrejected extreme, no add while a leg is red, no second USD/JPY/gold/index bet.")
print("• A retest of that extreme, and one ATR, must cost $" + format(MAX_ADVERSE_USD, ".2f") + " or less. That is the drawdown cap.")
print("• Max " + str(MAX_OPEN_TRADES) + " open trades. The close target is 100 pips on forex and 50 on gold and oil, not the $0.80 lock.")
print("• A software close at $" + str(MIN_WINNER_USD) + " or less is refused. The adverse cap does not close a leg.")
print("• Red legs are held for profit. Drawdown is kept down by the entry guard, not by a red close.")
print("• Daily ceiling $" + str(SESSION_TARGET_USD) + ".")
print("• MACD threshold scaled to each symbol's ATR")
print("• Runs fully independent of StarNet")
print("• GBrain integrated — every close feeds fast, smooth learning (rich patterns + real-time stats)")
print("\nBot launching now...\n")
log_to_file("HERMES bot starting - all guards, ORB, safe ATR trail, risky-place block, adverse-cap cut active, fast window on CADCHF USDCHF")

gbrain = GBrain()
gbrain.remember_lesson({
    "position": 1044979,
    "symbol": "CHFJPY#",
    "side": "SELL",
    "entry_type": "keltner_upper_sell",
    "opened_at": "2026-11-25T07:05:34",
    "closed_at": "2026-11-25T09:08:02",
    "profit": -13.16,
    "rule": "adverse_cap",
    "cap_usd": MAX_ADVERSE_USD,
    "lesson": (
        "CHFJPY# 1044979 sold the upper band at 07:05 and was -$1.51 "
        "forty-four seconds later. Hermes held it for a $50 basket. "
        "It was closed on the phone at 09:08 for -$13.16. Superseded 2026-11-25: "
        "the Commander wants only positive closers, every winner above $5. "
        "Prevent this at entry (tight rejection, no add while red, full set only). "
        "Never auto-close red, and never close a leg at $5 or less."
    ),
})
print("• Lesson 1044979 trained: prevent at entry, never close red, every winner above $5")
stats = gbrain.get_stats()
print(f"• GBrain loaded: {stats.get('total_trades', 0)} trades | Win rate: {stats.get('win_rate', 0)*100:.1f}% | Recent WR: {gbrain.get_recent_win_rate(5)*100:.1f}%")
log_to_file("GBrain initialized for faster and smoother learning")
print("� NEW: Candlestick Mastery from The Candlestick Trading Bible (Audiobook) - strong patterns now enable faster, more accurate M1 scalps with confluence")

# Initialize MT5
from mt5_login import authorize as mt5_connect
# Never open a closed terminal from here. The dashboard Start button does that.
if os.environ.get("HERMES1_LOCAL") == "1":
    from mt5_login import attach_local
    if not attach_local(terminal=os.environ.get("HERMES1_TERMINAL") or None):
        print("HERMES1 did not attach. It will not log into another account.")
        quit()
elif not mt5_connect(launch=False):
    print("MT5 initialize failed:", mt5.last_error())
    quit()

account = mt5.account_info()
if account:
    for _sym in SYMBOLS:
        if not mt5.symbol_select(_sym, True):
            print(f"WARNING: {_sym} could not be added to Market Watch: {mt5.last_error()}")
    print(f"Connected successfully. Balance: ${account.balance:.2f} | Equity: ${account.equity:.2f}")
    log_to_file(f"Connected to MT5. Balance: ${account.balance:.2f}")
    SESSION_START_BALANCE = account.balance
    _targets = compounding_targets(account.balance)
    print(
        f"• Compounding now: take-profit ${_targets['take_profit']:.2f} | "
        f"basket ${_targets['basket']:.2f} | ceiling ${DAILY_CEILING_USD:.0f} | "
        f"{_targets['baskets_to_ceiling']} baskets to the ceiling at this size"
    )
    log_to_file(
        f"CEILING ${DAILY_CEILING_USD:.0f} TP ${_targets['take_profit']:.2f} "
        f"BASKET ${_targets['basket']:.2f}"
    )
    _open_now = []
    for _pos in mt5.positions_get() or []:
        _open_now.append({
            "symbol": _pos.symbol,
            "direction": "BUY" if _pos.type == 0 else "SELL",
            "ticket": _pos.ticket,
            "profit": round(_pos.profit, 2),
            "why": leg_why(_pos.comment),
        })
    notify_started({
        "balance": account.balance,
        "equity": account.equity,
        "positions": _open_now,
    })
    with open(BALANCE_FILE, "w") as f:
        json.dump({
            "balance": round(account.balance, 2),
            "equity": round(account.equity, 2),
            "timestamp": datetime.now().isoformat()
        }, f, indent=2)
else:
    print("Connected but cannot read account info.")
    mt5.shutdown()
    quit()

def calculate_keltner(df, period=20, atr_mult=2.0):
    df['typical_price'] = (df['high'] + df['low'] + df['close']) / 3
    # FIX: 'atr' was the mean typical PRICE, which made the bands ~2x price wide,
    # so the Range Guard rejected every bar. Use a real Average True Range.
    prev_close = df['close'].shift(1)
    true_range = pd.concat([
        df['high'] - df['low'],
        (df['high'] - prev_close).abs(),
        (df['low'] - prev_close).abs(),
    ], axis=1).max(axis=1)
    df['atr'] = true_range.rolling(period).mean()
    df['midline'] = df['typical_price'].rolling(period).mean()
    df['upper'] = df['midline'] + (df['atr'] * atr_mult)
    df['lower'] = df['midline'] - (df['atr'] * atr_mult)
    return df

def calculate_macd_histogram(close, fast=12, slow=26, signal=9):
    ema_fast = close.ewm(span=fast, adjust=False).mean()
    ema_slow = close.ewm(span=slow, adjust=False).mean()
    macd_line = ema_fast - ema_slow
    signal_line = macd_line.ewm(span=signal, adjust=False).mean()
    histogram = macd_line - signal_line
    return histogram

def get_data(symbol, bars=100):
    rates = mt5.copy_rates_from_pos(symbol, mt5.TIMEFRAME_M1, 0, bars)
    if rates is None or len(rates) < 50:
        return None
    df = pd.DataFrame(rates)
    df = calculate_keltner(df)
    df['macd_hist'] = calculate_macd_histogram(df['close'])
    return df

def get_orb(df):
    """ORB detection: breakout from the 'opening' range of the first ORB_BARS in the data window."""
    if len(df) < ORB_BARS + 5:
        return None, None
    orb_high = df['high'].iloc[:ORB_BARS].max()
    orb_low = df['low'].iloc[:ORB_BARS].min()
    return orb_high, orb_low

def is_spread_ok(symbol, max_spread=MAX_SPREAD):
    """Spread Filter — restored as requested."""
    info = mt5.symbol_info(symbol)
    if info is None or info.spread is None:
        print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — Cannot read spread")
        return False
    if info.spread > max_spread:
        print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — SPREAD TOO WIDE ({info.spread} points) — Spread Guard blocking entry")
        return False
    return True

def has_open_position(symbol, magic):
    positions = mt5.positions_get(symbol=symbol)
    if not positions:
        return False, None, 0.0, 0
    for pos in positions:
        if pos.magic == magic:
            return True, pos.type, pos.profit, pos.ticket
    return False, None, 0.0, 0

def close_position(symbol, ticket, magic, reason="auto", allow_loss=False):
    positions = mt5.positions_get(symbol=symbol)
    if not positions:
        return False
    for pos in positions:
        if pos.ticket == ticket:
            # PROFIT-ONLY GUARD: final check on the live position before any close.
            # Indices (2026-12-04): a take-profit close needs $25, any other close
            # needs $5. Small index wins give the money back after the spread.
            _ifloor = None if allow_loss else index_floor.close_floor(symbol, reason)
            if _ifloor is not None and pos.profit < _ifloor:
                print(
                    f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — NO CLOSE: {reason} refused at "
                    f"${pos.profit:.2f}, an index close must clear ${_ifloor:.2f}"
                )
                return False
            # MANUAL FLOOR (2026-12-08): a trade the Commander opened by hand is never
            # banked by HERMES under $5, by any closer.
            if not allow_loss and speed_target.is_manual(pos) and pos.profit < speed_target.MANUAL_MIN_USD:
                print(
                    f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — NO CLOSE: {reason} refused at "
                    f"${pos.profit:.2f}, a manual trade must clear ${speed_target.MANUAL_MIN_USD:.2f}"
                )
                return False
            # A 50 pip target is allowed when it is green, even under the dollar floor.
            if reason in ("max_hold", "manual_shield") and allow_loss:
                # 60-MINUTE LIMIT (2026-12-09): the Commander's rule, a HERMES trade is not
                # held past an hour. This close may be red; manual trades never reach here.
                pass
            elif reason == "pip_target":
                if pos.profit <= 0:
                    print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — NO CLOSE: 50 pip target is not green (${pos.profit:.2f})")
                    return False
            elif reason == "profit_trail":
                # Let the trade mature. Do not cut it until it is still $3 or more.
                # A red close, and a close under that floor, are refused.
                if pos.profit < profit_trail.MATURE_USD:
                    print(
                        f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — NO CLOSE: "
                        f"profit trail refused at ${pos.profit:.2f}, under the ${profit_trail.MATURE_USD:.2f} maturity floor"
                    )
                    return False
            elif pos.profit <= MIN_WINNER_USD:
                print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — NO CLOSE: {reason} refused at ${pos.profit:.2f}, a close must clear ${MIN_WINNER_USD:.2f}")
                return False
            tick = mt5.symbol_info_tick(symbol)
            price = tick.bid if pos.type == 0 else tick.ask
            order_type = mt5.ORDER_TYPE_SELL if pos.type == 0 else mt5.ORDER_TYPE_BUY
            request = {
                "action": mt5.TRADE_ACTION_DEAL,
                "symbol": symbol,
                "volume": pos.volume,
                "type": order_type,
                "position": pos.ticket,
                "price": price,
                "deviation": 30,
                "magic": magic,
                "comment": COMMENT + "_EXIT_" + reason.upper(),
                "type_time": mt5.ORDER_TIME_GTC,
                "type_filling": mt5.ORDER_FILLING_IOC,
            }
            result = mt5.order_send(request)
            if result.retcode == mt5.TRADE_RETCODE_DONE:
                print(f"{datetime.now().strftime('%H:%M:%S')} | CLOSED {symbol} | {reason} | Profit: ${pos.profit:.2f}")
                return True
    return False

def usd_to_price(symbol, lot, usd):
    """Price distance that is worth about `usd` at this lot. None if unknown."""
    info = mt5.symbol_info(symbol)
    if info is None or not lot or not info.trade_tick_size or not info.trade_tick_value:
        return None
    per_tick = info.trade_tick_value * lot
    if per_tick <= 0:
        return None
    return (usd / per_tick) * info.trade_tick_size


def _round_price(symbol, price):
    info = mt5.symbol_info(symbol)
    digits = info.digits if info is not None else 5
    return round(price, digits)


def stop_profit_usd(symbol, direction, entry, sl, lot):
    """Dollars the stop would lock if filled at its price. None if unknown."""
    if not sl:
        return None
    info = mt5.symbol_info(symbol)
    if info is None or not lot or not info.trade_tick_size or not info.trade_tick_value:
        return None
    dist = (sl - entry) if direction == "BUY" else (entry - sl)
    return (dist / info.trade_tick_size) * info.trade_tick_value * lot


def protective_prices(symbol, direction, entry, lot, profit):
    """A broker stop that locks more than $0.50, or (None, None).

    None means price has not reached the lock yet. Do not invent a loss stop.
    profit is unused: the lock is a price distance, not the floating P/L.
    """
    info = mt5.symbol_info(symbol)
    tick = mt5.symbol_info_tick(symbol)
    if info is None or tick is None:
        return None, None
    lock = usd_to_price(symbol, lot, STOP_LOCK_USD)
    buffer = usd_to_price(symbol, lot, runner_buffer_usd(profit))
    if not lock:
        return None, None
    gap = max(info.point * 5, info.point * (info.trade_stops_level + 1))
    sl = profit_stop(direction, entry, tick.bid, tick.ask, lock, buffer or 0.0, gap)
    if sl is None:
        return None, None
    return _round_price(symbol, sl), None


def _send_sltp(symbol, pos, sl):
    # GOLD NO STOP (2026-12-11): gold gets no broker stop. The $0.50 lock was too small and
    # closed gold trades too fast. Removing a stop (sl == 0) is still allowed.
    if GOLD_NO_STOP and gold_target.is_gold(symbol) and sl:
        return False
    # NET FLOOR (Commander 2026-12-15): no stop that banks under $2 after fees, on any
    # trade. Index entry loss stops are left to index_guard. Removing a stop still works.
    if sl:
        direction = "BUY" if pos.type == 0 else "SELL"
        locked = stop_profit_usd(symbol, direction, pos.price_open, sl, pos.volume)
        index_loss = index_floor.is_index(symbol) and locked is not None and locked < 0
        if not index_loss:
            fees = _trade_fees_usd(pos)
            need = profit_trail.net_floor(fees)
            if locked is None or locked + 1e-9 < need:
                notes = _send_sltp.refused
                if notes.get(pos.ticket) != round(sl, 6):
                    notes[pos.ticket] = round(sl, 6)
                    shown = "?" if locked is None else f"{locked:.2f}"
                    log_to_file(
                        f"NET FLOOR refused stop {symbol} ticket {pos.ticket} lock ${shown} "
                        f"fees ${fees:.2f} needs ${need:.2f} gross"
                    )
                return False
    result = mt5.order_send({
        "action": mt5.TRADE_ACTION_SLTP,
        "symbol": symbol,
        "position": pos.ticket,
        "sl": sl,
        "tp": pos.tp or 0.0,
    })
    if result is None or result.retcode != mt5.TRADE_RETCODE_DONE:
        comment = result.comment if result is not None else mt5.last_error()
        print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — protection not applied: {comment}")
        return False
    print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — SL {sl} | P/L ${pos.profit:.2f}")
    log_to_file(f"PROTECT {symbol} ticket {pos.ticket} SL {sl} pnl {pos.profit:.2f}")
    return True


_send_sltp.refused = {}


def _trade_fees_usd(pos):
    """Round-trip commission plus swap cost for this position, as a positive number.

    The exit is charged the same commission as the entry deal (as in max_hold).
    """
    entry_comm = 0.0
    try:
        for d in mt5.history_deals_get(position=pos.ticket) or []:
            if d.entry == mt5.DEAL_ENTRY_IN:
                entry_comm += float(getattr(d, "commission", 0.0) or 0.0)
    except Exception:
        entry_comm = 0.0
    try:
        cost = float(pos.profit) - max_hold.net_profit(pos, entry_comm)
    except (TypeError, ValueError):
        return 0.0
    return round(max(cost, 0.0), 2)


def set_entry_take_profit(symbol, magic, direction, tp_usd=None):
    """Park a broker take-profit 50 pips past entry on every trade.

    The scan loop only looks every few seconds, so a spike to the target and back
    can fall between two passes. The resting take-profit sits on the profit side
    of entry only. It never creates a loss stop.
    """
    try:
        pos = None
        for _ in range(5):
            mine = [p for p in (mt5.positions_get(symbol=symbol) or [])
                    if int(p.magic) == int(magic) and not p.tp]
            if mine:
                pos = max(mine, key=lambda p: p.time)
                break
            time.sleep(0.2)
        info = mt5.symbol_info(symbol)
        tick = mt5.symbol_info_tick(symbol)
        if pos is None or info is None or tick is None:
            return False
        # Every trade, gold included, targets 50 pips. The dollar bar is not the target.
        # Indices target the larger of 50 pips and $25 at this lot (index_floor.py).
        # SPEED on: the target is $0.82 of net profit (speed_target.py).
        _pips = speed_target.target_pips(info, symbol, pos.volume)
        dist = pip_target.distance(info, symbol, _pips) if _pips else None
        _per_usd = usd_to_price(symbol, pos.volume, 1.0)
        tp_usd = round(dist / _per_usd, 2) if dist and _per_usd else 0.0
        gap = max(info.point * 5, info.point * (info.trade_stops_level + 1))
        tp = take_profit_price(direction, pos.price_open, dist, tick.bid, tick.ask, gap) if dist else None
        if tp is None:
            return False
        tp = _round_price(symbol, tp)
        result = mt5.order_send({
            "action": mt5.TRADE_ACTION_SLTP,
            "symbol": symbol,
            "position": pos.ticket,
            "sl": pos.sl or 0.0,
            "tp": tp,
        })
        if result is None or result.retcode != mt5.TRADE_RETCODE_DONE:
            why = result.comment if result is not None else mt5.last_error()
            print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — take-profit not placed: {why}")
            return False
        print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — TAKE-PROFIT {tp} ({_pips:.0f} pips, about ${tp_usd:.2f})")
        log_to_file(f"ENTRY TP {symbol} ticket {pos.ticket} TP {tp} {_pips:.0f} pips about ${tp_usd:.2f}")
        return True
    except Exception as err:
        print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — take-profit step skipped: {err}")
        return False


def park_pip_target(symbol, pos):
    """Move an open trade's broker target to 50 pips if it is missing or short of that."""
    info = mt5.symbol_info(symbol)
    tick = mt5.symbol_info_tick(symbol)
    if info is None or tick is None or pos is None:
        return False
    # MANUAL TP (2026-12-08): a hand-opened trade gets the default target once, only if
    # it has none. After that its take-profit belongs to the Commander: HERMES never
    # moves it back, and never re-adds one he deleted.
    if speed_target.is_manual(pos) and (pos.tp or pos.ticket in _manual_tp_parked):
        return False
    direction = "BUY" if pos.type == 0 else "SELL"
    _pips = speed_target.position_target_pips(info, symbol, pos)
    dist = pip_target.distance(info, symbol, _pips) if _pips else None
    pip = pip_target.pip_price(info, symbol)
    if not dist or not pip:
        return False
    gap = max(info.point * 5, info.point * (info.trade_stops_level + 1))
    tp = take_profit_price(direction, pos.price_open, dist, tick.bid, tick.ask, gap)
    if tp is None:
        return False
    tp = _round_price(symbol, tp)
    if pos.tp and abs(float(pos.tp) - tp) <= pip:
        return False
    result = mt5.order_send({
        "action": mt5.TRADE_ACTION_SLTP,
        "symbol": symbol,
        "position": pos.ticket,
        "sl": pos.sl or 0.0,
        "tp": tp,
    })
    if result is None or result.retcode != mt5.TRADE_RETCODE_DONE:
        why = result.comment if result is not None else mt5.last_error()
        print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — 50 pip target not placed: {why}")
        return False
    if speed_target.is_manual(pos):
        _manual_tp_parked.add(pos.ticket)
    print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — 50 PIP TARGET at {tp}")
    log_to_file(f"PIP TARGET {symbol} ticket {pos.ticket} TP {tp}")
    return True


def close_if_pip_target(symbol, pos):
    """Close one trade that has reached 50 pips and is green. Never closes a red trade."""
    info = mt5.symbol_info(symbol)
    tick = mt5.symbol_info_tick(symbol)
    if info is None or tick is None or pos is None or pos.profit <= 0:
        return False
    # MANUAL TP: a manual trade closes at the take-profit the Commander set (the broker
    # fills it), not at HERMES's own target.
    if speed_target.is_manual(pos):
        return False
    direction = "BUY" if pos.type == 0 else "SELL"
    _pips = speed_target.position_target_pips(info, symbol, pos)
    if not _pips or not pip_target.reached(direction, pos.price_open, tick.bid, tick.ask, info, symbol, _pips):
        return False
    pips = pip_target.profit_pips(direction, pos.price_open, tick.bid, tick.ask, info, symbol)
    print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — 50 PIP TARGET hit ({pips:.1f} pips, ${pos.profit:.2f})")
    if not close_position(symbol, pos.ticket, pos.magic, "pip_target"):
        return False
    log_to_file(f"PIP TARGET CLOSE {symbol} ticket {pos.ticket} {pips:.1f} pips ${pos.profit:.2f}")
    gbrain.record_trade({
        "timestamp": datetime.now().isoformat(),
        "symbol": symbol,
        "direction": "LONG" if pos.type == 0 else "SHORT",
        "entry_type": entry_reasons.get(symbol, "keltner"),
        "candle_pattern": entry_reasons.get(symbol, "none"),
        "position": pos.ticket,
        "profit": pos.profit,
        "close_reason": "pip_target",
    })
    return True


def _at_pip_target(pos):
    info = mt5.symbol_info(pos.symbol)
    tick = mt5.symbol_info_tick(pos.symbol)
    if info is None or tick is None:
        return False
    direction = "BUY" if pos.type == 0 else "SELL"
    _pips = speed_target.target_pips(info, pos.symbol, pos.volume)
    if not _pips:
        return False
    return pip_target.reached(direction, pos.price_open, tick.bid, tick.ask, info, pos.symbol, _pips)


def apply_protection(symbol, pos):
    """Move the stop up to a lock above $0.50. Never place or keep a red stop."""
    if GOLD_NO_STOP and gold_target.is_gold(symbol):
        if pos.sl:
            print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — GOLD NO STOP: removing stop")
            return _send_sltp(symbol, pos, 0.0)
        return False
    direction = "BUY" if pos.type == 0 else "SELL"
    sl, _tp = protective_prices(symbol, direction, pos.price_open, pos.volume, pos.profit)
    info = mt5.symbol_info(symbol)
    point = info.point if info is not None else 0.0
    if sl is None:
        handled, sent = _early_protection(symbol, pos, direction, point)
        if handled:
            return sent
        locked = stop_profit_usd(symbol, direction, pos.price_open, pos.sl, pos.volume)
        # INDEX LOSS STOP (2026-12-10): an index entry carries a protective stop on purpose.
        # Keep it until a profit lock replaces it. Forex and gold stops are still cleaned up.
        if index_floor.is_index(symbol) and index_guard.is_loss_stop(direction, pos.price_open, pos.sl):
            return False
        if pos.sl and (locked is None or locked <= _STOP_KEEP_FLOOR):
            print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — removing stop that would not clear $0.50")
            return _send_sltp(symbol, pos, 0.0)
        return False
    locked_new = stop_profit_usd(symbol, direction, pos.price_open, sl, pos.volume)
    if locked_new is None or locked_new <= MIN_CLOSE_PROFIT:
        return False
    too_tight = False
    if pos.sl:
        locked_old = stop_profit_usd(symbol, direction, pos.price_open, pos.sl, pos.volume)
        if locked_old is not None and locked_old > MIN_CLOSE_PROFIT:
            # A stop inside the trail buffer was the $0.20 clip. Widen it.
            # Still has to clear $0.50. Never widen into a loss.
            if locked_new + 0.50 < locked_old:
                too_tight = True
            elif direction == "BUY" and sl < pos.sl - point:
                sl = pos.sl
            elif direction == "SELL" and sl > pos.sl + point:
                sl = pos.sl
    if pos.sl and abs(sl - pos.sl) <= point:
        return False
    if too_tight:
        print(
            f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — trail widened, "
            f"the old stop was close enough to clip the runner"
        )
    return _send_sltp(symbol, pos, sl)


def _tp_reached(pos):
    """True when this trade's own take-profit is already hit.

    A HERMES trade's target is 50 pips. A manual trade's target is the broker
    take-profit it was given. No take-profit means it has not been hit, so the
    trail may lock the profit.
    """
    magics = {c["magic"] for c in SYMBOLS.values()}
    if int(pos.magic) in magics and _at_pip_target(pos):
        return True
    if not pos.tp:
        return False
    tick = mt5.symbol_info_tick(pos.symbol)
    if tick is None:
        return False
    if pos.type == 0:
        return tick.bid + 1e-12 >= float(pos.tp)
    return tick.ask - 1e-12 <= float(pos.tp)


def _raise_trail_stop(pos, lock_dollars, floor_usd=None):
    """Move the broker stop up to the lock. Never down, and never onto the loss side.

    floor_usd lowers the minimum lock for one call (the breakeven stop). None keeps the
    normal maturity floor.
    """
    direction = "BUY" if pos.type == 0 else "SELL"
    info = mt5.symbol_info(pos.symbol)
    tick = mt5.symbol_info_tick(pos.symbol)
    dist = usd_to_price(pos.symbol, pos.volume, lock_dollars)
    if info is None or tick is None or not dist:
        return False
    gap = max(info.point * 5, info.point * (info.trade_stops_level + 1))
    sl = profit_stop(direction, pos.price_open, tick.bid, tick.ask, dist, 0.0, gap)
    if sl is None:
        # The 1% stop is inside the broker's minimum distance. Place the tightest
        # profit stop the broker will accept, so a spike between scans still banks
        # a winner. It is still not a loss stop.
        sl = (tick.bid - gap) if direction == "BUY" else (tick.ask + gap)
        if direction == "BUY" and sl <= pos.price_open:
            return False
        if direction == "SELL" and sl >= pos.price_open:
            return False
    sl = _round_price(pos.symbol, sl)
    locked = stop_profit_usd(pos.symbol, direction, pos.price_open, sl, pos.volume)
    min_lock = index_floor.trail_floor(pos.symbol, profit_trail.MATURE_USD) if floor_usd is None else floor_usd
    # NET FLOOR (2026-12-15): never under $2 after fees. Checked here so the log stays honest.
    min_lock = max(min_lock, profit_trail.net_floor(_trade_fees_usd(pos)))
    if locked is None or locked < min_lock:
        return False
    point = info.point or 0.0
    if pos.sl:
        old = stop_profit_usd(pos.symbol, direction, pos.price_open, pos.sl, pos.volume)
        if old is not None and old + 0.01 >= locked:
            return False
        if abs(sl - float(pos.sl)) <= point:
            return False
    who = "manual" if int(pos.magic) == 0 else "HERMES"
    print(
        f"{datetime.now().strftime('%H:%M:%S')} | {pos.symbol} — PROFIT TRAIL stop "
        f"locks ${locked:.2f} on ticket {pos.ticket} ({who})"
    )
    log_to_file(
        f"PROFIT TRAIL STOP {pos.symbol} ticket {pos.ticket} {who} "
        f"lock ${locked:.2f} pnl {pos.profit:.2f}"
    )
    return _send_sltp(pos.symbol, pos, sl)


def _min_giveback_usd(pos):
    """Dollar value of the 10-pip minimum giveback for this trade's symbol and lot.

    None when the symbol spec is unreadable; the 1% giveback then stands alone.
    """
    info = mt5.symbol_info(pos.symbol)
    pip = pip_target.pip_price(info, pos.symbol)
    if info is None or not pip or not pos.volume or not info.trade_tick_size or not info.trade_tick_value:
        return None
    return round(
        (pip * profit_trail.MIN_GIVEBACK_PIPS / info.trade_tick_size) * info.trade_tick_value * pos.volume, 2
    )


def protect_all_open(account):
    """Trail every open HERMES trade. Does not place a loss stop.

    MANUAL HANDS-OFF (2026-12-08): a trade the Commander opened by hand is never
    trailed or trail-closed. Its own take-profit and stop decide the exit. The 1%
    giveback ($0.40 on a $40 balance) is 0.4 pip at a 0.1 lot, which parked the
    stop on manual EURUSD 1137551 three pips under price and cut it at $2.60.

    10-PIP ROOM (2026-12-08): a HERMES trade's giveback is never tighter than 10
    pips at its lot (profit_trail.MIN_GIVEBACK_PIPS). The larger of that and 1% wins.

    Runs outside the symbol loop, so a `continue` that holds for 50 pips cannot
    skip it. The open USDCHF sell is left alone while it is red.
    """
    balance = None if account is None else account.balance
    if not balance:
        return
    notes = protect_all_open.notes
    try:
        peaks = profit_trail.load(PEAK_FILE)
    except Exception as exc:
        log_to_file(f"PROFIT TRAIL peak load skipped: {exc}")
        peaks = {}
    live = []
    for pos in mt5.positions_get() or []:
        live.append(int(pos.ticket))
        key = str(int(pos.ticket))
        peak = profit_trail.update_peak(peaks.get(key), pos.profit)
        peaks[key] = peak
        if speed_target.is_manual(pos):
            # MANUAL RUNNERS (2026-12-11): HERMES manages hand-placed winners with a wide,
            # stop-only lock. No market close, the Commander's TP is kept, and nothing
            # happens until the peak is $8 (a small winner is left alone, as on 12-08).
            if notes.get(pos.ticket) != "manual":
                notes[pos.ticket] = "manual"
                log_to_file(
                    f"PROFIT TRAIL manual {pos.symbol} ticket {pos.ticket}: "
                    f"runs free until ${profit_trail.MANUAL_ARM_USD:.0f} peak, then a wide stop"
                )
            if pos.profit > 0 and not _tp_reached(pos):
                m_lock = profit_trail.manual_lock(
                    peak, index_floor.trail_floor(pos.symbol, profit_trail.MATURE_USD), _min_giveback_usd(pos)
                )
                if m_lock is not None and pos.profit >= m_lock:
                    _raise_trail_stop(pos, m_lock)
                elif m_lock is None:
                    # BREAKEVEN (2026-12-15): $2 net of fees, only once the trade has matured
                    # for its lot (peak clears the lock plus 10 pips / 40% of room).
                    be_lock = profit_trail.breakeven_lock(peak, _trade_fees_usd(pos), _min_giveback_usd(pos))
                    if be_lock is not None and pos.profit > be_lock:
                        _raise_trail_stop(pos, be_lock, be_lock)
                elif m_lock is not None and pos.profit < m_lock:
                    # HOLD WHAT IT EARNED (2026-12-11): the runner already slid past its lock,
                    # so a broker stop cannot be placed on the profit side. Bank it now
                    # rather than watch it give the rest back. close_position still refuses
                    # a manual close under the $5 manual floor.
                    print(
                        f"{datetime.now().strftime('%H:%M:%S')} | {pos.symbol} — PROFIT TRAIL close "
                        f"ticket {pos.ticket} (manual runner). Peak ${peak:.2f}, now ${pos.profit:.2f}, "
                        f"fell through the ${m_lock:.2f} lock."
                    )
                    log_to_file(
                        f"PROFIT TRAIL CLOSE {pos.symbol} ticket {pos.ticket} manual runner "
                        f"peak {peak:.2f} pnl {pos.profit:.2f} lock {m_lock:.2f}"
                    )
                    if close_position(pos.symbol, pos.ticket, pos.magic, "profit_trail"):
                        gbrain.record_trade({
                            "timestamp": datetime.now().isoformat(),
                            "symbol": pos.symbol,
                            "direction": "LONG" if pos.type == 0 else "SHORT",
                            "entry_type": "manual",
                            "candle_pattern": "manual",
                            "position": pos.ticket,
                            "profit": pos.profit,
                            "close_reason": "profit_trail",
                        })
            continue
        if pos.profit <= 0 and not pos.sl:
            if notes.get(pos.ticket) != "red":
                notes[pos.ticket] = "red"
                print(
                    f"{datetime.now().strftime('%H:%M:%S')} | {pos.symbol} ticket {pos.ticket} "
                    f"has no stop and is ${pos.profit:.2f}. Profit trail does not place a loss stop."
                )
                log_to_file(
                    f"PROFIT TRAIL hold {pos.symbol} ticket {pos.ticket} "
                    f"red ${pos.profit:.2f} no loss stop"
                )
            continue
        at_tp = _tp_reached(pos)
        _floor = index_floor.trail_floor(pos.symbol, profit_trail.MATURE_USD)
        _room = _min_giveback_usd(pos)
        decision = profit_trail.trail_decision(peak, pos.profit, at_tp, balance, _floor, _room)
        lock = profit_trail.lock_usd(peak, balance, _floor, _room)
        if lock is not None and pos.profit >= _floor:
            _raise_trail_stop(pos, lock)
        if decision != "close":
            continue
        who = "manual" if int(pos.magic) == 0 else "HERMES"
        room = profit_trail.giveback_usd(balance, _room, peak)
        print(
            f"{datetime.now().strftime('%H:%M:%S')} | {pos.symbol} — PROFIT TRAIL close "
            f"ticket {pos.ticket} ({who}). Peak ${peak:.2f}, now ${pos.profit:.2f}, "
            f"gave back more than ${room:.2f}. Take-profit was not hit."
        )
        log_to_file(
            f"PROFIT TRAIL CLOSE {pos.symbol} ticket {pos.ticket} {who} "
            f"peak {peak:.2f} pnl {pos.profit:.2f}"
        )
        if not close_position(pos.symbol, pos.ticket, pos.magic, "profit_trail"):
            continue
        entry = "manual" if int(pos.magic) == 0 else (
            str(pos.comment or "").split("|")[-1] or entry_reasons.get(pos.symbol, "keltner")
        )
        gbrain.record_trade({
            "timestamp": datetime.now().isoformat(),
            "symbol": pos.symbol,
            "direction": "LONG" if pos.type == 0 else "SHORT",
            "entry_type": entry,
            "candle_pattern": entry,
            "position": pos.ticket,
            "profit": pos.profit,
            "close_reason": "profit_trail",
        })
    try:
        profit_trail.save(PEAK_FILE, {k: v for k, v in peaks.items() if int(k) in set(live)})
    except Exception as exc:
        log_to_file(f"PROFIT TRAIL peak save skipped: {exc}")


protect_all_open.notes = {}


def close_overdue():
    """60-MINUTE LIMIT (2026-12-09): close every HERMES trade open an hour or more.

    Manual trades are skipped. The close may be red: the Commander's rule is that a
    HERMES trade is not held past an hour. Age uses the broker's own clock (tick time).
    """
    if not max_hold.ENABLED:
        return 0
    closed = 0
    try:
        peaks = profit_trail.load(PEAK_FILE)
    except Exception:
        peaks = {}
    for pos in mt5.positions_get() or []:
        manual = speed_target.is_manual(pos)
        tick = mt5.symbol_info_tick(pos.symbol)
        if tick is None:
            continue
        age_now = max_hold.age_minutes(pos.time, tick.time)
        if manual or age_now is None or age_now < max_hold.MAX_MINUTES:
            continue
        entry_comm = 0.0
        try:
            for d in mt5.history_deals_get(position=pos.ticket) or []:
                if d.entry == mt5.DEAL_ENTRY_IN:
                    entry_comm += float(getattr(d, "commission", 0.0) or 0.0)
        except Exception:
            entry_comm = 0.0
        if not max_hold.due(pos, tick.time, manual, peaks.get(str(int(pos.ticket))), entry_comm):
            continue
        age = max_hold.age_minutes(pos.time, tick.time)
        net = max_hold.net_profit(pos, entry_comm)
        print(
            f"{datetime.now().strftime('%H:%M:%S')} | {pos.symbol} — 60-MIN LIMIT: closing "
            f"ticket {pos.ticket} after {age:.0f} min at ${pos.profit:.2f} (net ${net:.2f})"
        )
        log_to_file(f"MAX HOLD CLOSE {pos.symbol} ticket {pos.ticket} age {age:.0f} min pnl {pos.profit:.2f} net {net:.2f}")
        if not close_position(pos.symbol, pos.ticket, pos.magic, "max_hold", allow_loss=True):
            log_to_file(f"MAX HOLD close failed {pos.symbol} ticket {pos.ticket}")
            continue
        closed += 1
        gbrain.record_trade({
            "timestamp": datetime.now().isoformat(),
            "symbol": pos.symbol,
            "direction": "LONG" if pos.type == 0 else "SHORT",
            "entry_type": str(pos.comment or "").split("|")[-1] or "hermes",
            "candle_pattern": str(pos.comment or "").split("|")[-1] or "hermes",
            "position": pos.ticket,
            "profit": pos.profit,
            "close_reason": "max_hold",
        })
    return closed


_shield_last = 0.0


def shield_manual():
    """MANUAL SHIELD (2026-12-10): cap a hand-placed loser before the broker's stop-out does.

    Wakes only when the account margin level is low or manual losses are large, and then
    closes the single worst LOSING manual position. Winners and HERMES trades are never touched.
    """
    global _shield_last
    if not manual_shield.ENABLED:
        return 0
    now = time.time()
    if now - _shield_last < manual_shield.COOLDOWN_SEC:
        return 0
    acct = mt5.account_info()
    if acct is None:
        return 0
    manual = [(p.ticket, p.symbol, p.profit) for p in (mt5.positions_get() or []) if speed_target.is_manual(p)]
    verdict = manual_shield.pick(acct.equity, acct.margin, acct.balance, manual)
    if verdict is None:
        return 0
    ticket, symbol, profit, why = verdict
    pos = next((p for p in (mt5.positions_get(symbol=symbol) or []) if p.ticket == ticket), None)
    if pos is None:
        return 0
    _shield_last = now
    print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — MANUAL SHIELD: closing ticket {ticket} at ${profit:.2f} ({why})")
    log_to_file(f"MANUAL SHIELD {symbol} ticket {ticket} pnl {profit:.2f} {why}")
    if not close_position(symbol, ticket, pos.magic, "manual_shield", allow_loss=True):
        log_to_file(f"MANUAL SHIELD close failed {symbol} ticket {ticket}")
        return 0
    gbrain.record_trade({
        "timestamp": datetime.now().isoformat(),
        "symbol": symbol,
        "direction": "LONG" if pos.type == 0 else "SHORT",
        "entry_type": "manual",
        "candle_pattern": "manual",
        "position": ticket,
        "profit": profit,
        "close_reason": "manual_shield",
    })
    return 1


# An early-lock stop locks less than the $5 bar, so the old "remove any stop under the bar"
# rule would delete it. Stops that lock more than $0.50 stay; a stop at or under that is still removed.
_STOP_KEEP_FLOOR = 0.50 if early_lock.ENABLED else MIN_CLOSE_PROFIT
GOLD_NO_STOP = True  # gold carries no broker stop at all (2026-12-11)


def _early_protection(symbol, pos, direction, point):
    """Early profit lock below the $6.50 stage. Returns (handled, sent).

    handled=True means the caller must not remove or replace the stop. The stop only
    moves toward profit and sits above break-even, so it can never book a red close.
    """
    if not early_lock.ENABLED:
        return False, False
    locked_old = stop_profit_usd(symbol, direction, pos.price_open, pos.sl, pos.volume) if pos.sl else None
    # 10-PIP ROOM (2026-12-08): same minimum giveback as the profit trail.
    target = early_lock.target_lock_usd(pos.profit, locked_old or 0.0, _min_giveback_usd(pos))
    keep = bool(pos.sl and locked_old is not None and locked_old > _STOP_KEEP_FLOOR)
    if target is None:
        return keep, False
    info = mt5.symbol_info(symbol)
    tick = mt5.symbol_info_tick(symbol)
    dist = usd_to_price(symbol, pos.volume, target)
    if info is None or tick is None or not dist:
        return keep, False
    gap = max(info.point * 5, info.point * (info.trade_stops_level + 1))
    sl = profit_stop(direction, pos.price_open, tick.bid, tick.ask, dist, 0.0, gap)
    if sl is None:
        return keep, False
    sl = _round_price(symbol, sl)
    locked_new = stop_profit_usd(symbol, direction, pos.price_open, sl, pos.volume)
    # An index early lock never sits under $5 (2026-12-04).
    if locked_new is None or locked_new <= _STOP_KEEP_FLOOR or locked_new < index_floor.trail_floor(symbol, 0.0):
        return keep, False
    # NET FLOOR (2026-12-15): no early lock under $2 after fees.
    if locked_new + 1e-9 < profit_trail.net_floor(_trade_fees_usd(pos)):
        return keep, False
    if pos.sl and abs(sl - pos.sl) <= point:
        return True, False
    print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — EARLY LOCK: stop to lock ${locked_new:.2f} "
          f"(trade is ${pos.profit:.2f} up)")
    log_to_file(f"EARLY LOCK {symbol} ticket {pos.ticket} lock ${locked_new:.2f} pnl {pos.profit:.2f}")
    return True, _send_sltp(symbol, pos, sl)


def entry_closer(existing, proposed, entry):
    return abs(existing - entry) + 1e-9 < abs(proposed - entry)


def band_touches(df, band, lookback=30):
    window = df.iloc[-(lookback + 1):-1]
    if window.empty or band not in window.columns:
        return 0
    if band == "upper":
        return int((window["high"] >= window["upper"]).sum())
    return int((window["low"] <= window["lower"]).sum())


def open_trade(symbol, direction, lot, magic, atr=None, entry_type=None, tp_usd=None):
    tick = mt5.symbol_info_tick(symbol)
    if tick is None:
        print(f"Entry failed for {symbol}: no tick")
        return False
    price = tick.ask if direction == "BUY" else tick.bid
    order_type = mt5.ORDER_TYPE_BUY if direction == "BUY" else mt5.ORDER_TYPE_SELL
    # INDICES PAUSED (2026-12-10): every open path comes through here, so no index order can leave.
    if index_floor.paused(symbol):
        print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — INDICES PAUSED: {direction} not sent")
        return False
    # GOLD ONLY (2026-12-11): with the GOLD SNIPE switch ON nothing but gold opens.
    if gold_snipe.blocks_entry(symbol):
        print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — GOLD ONLY: Gold Snipe is ON, {direction} not sent")
        log_to_file(f"GOLD ONLY skipped {direction} {symbol}")
        return False
    # M15 ZONE (2026-12-09): AUDUSD 1139107 sold the bottom of the M15/H1 range because a
    # one-minute bounce over the M1 EMAs counted as "selling high". Every path that opens a
    # HERMES trade (regular, BOOK/BASKET) comes through here, so the check cannot be skipped.
    _z_ok, _z_why = range_gate.live_htf_zone(mt5, symbol, direction, price)
    if not _z_ok:
        print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — M15 ZONE: {direction} refused, {_z_why}")
        log_to_file(f"M15 ZONE skipped {direction} {symbol}: {_z_why}")
        return False
    # MARKET MAP (2026-12-11): GBPCHF showed "structure says BUY, gates only allow SELL" on the map
    # while HERMES opened SHORT GBPCHF#. Every open path comes through here, so the map is checked
    # for all of them. Veto only; a missing map passes.
    _mg_ok, _mg_why = map_gate.live_verdict(mt5, symbol, direction, price)
    if not _mg_ok:
        print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — MARKET MAP: {direction} refused, {_mg_why}")
        log_to_file(f"MARKET MAP skipped {direction} {symbol}: {_mg_why}")
        return False
    # SWEEP GATE (2026-12-15): don't BUY just above an untaken 2-hour low (or SELL under an untaken
    # high); price tends to raid it first. Replay _replay_sweep_side.py. Veto only; missing data passes.
    _sw_ok, _sw_why = sweep_gate.live_verdict(mt5, symbol, direction, price)
    if not _sw_ok:
        print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — SWEEP WAIT: {direction} refused, {_sw_why}")
        log_to_file(f"SWEEP WAIT skipped {direction} {symbol}: {_sw_why}")
        return False
    # TREND-POOL GATE (2026-12-15): no SELL against an H1 up trend while today's or yesterday's high is
    # still untaken above (mirror for BUY). The 12-15 EURCHF/GBPCHF sells. Replay _replay_trend_pool.py
    # --atr: forex only. Veto only; missing data passes.
    _tp_ok, _tp_why = trend_pool_gate.live_verdict(mt5, symbol, direction, price)
    if not _tp_ok:
        print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — TREND POOL WAIT: {direction} refused, {_tp_why}")
        log_to_file(f"TREND POOL WAIT skipped {direction} {symbol}: {_tp_why}")
        return False
    # INDEX TREND VOTE (2026-12-10): SPXUSD# 1156215 sold a rising index with every gate passed.
    # Every open path comes through here. Veto only; missing data passes.
    if index_floor.is_index(symbol) and index_guard.ENABLED:
        try:
            _ig_m15 = mt5.copy_rates_from_pos(symbol, mt5.TIMEFRAME_M15, 1, 110)
            _ig_close = [] if _ig_m15 is None else [float(r["close"]) for r in _ig_m15]
            _ig_h1 = htf_trend.htf_for(mt5, symbol)[1]
            _ig_ok, _ig_why = index_guard.trend_verdict(direction, _ig_close, _ig_h1)
        except Exception as _ig_err:
            _ig_ok, _ig_why = True, f"index guard skipped: {_ig_err}"
        if not _ig_ok:
            print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — INDEX TREND VETO {direction} ({_ig_why})")
            log_to_file(f"INDEX TREND VETO {symbol} {direction}: {_ig_why}")
            return False
    # LOT CAP (2026-12-07): forex 0.03, indices 0.10, gold 0.02. Only ever lowers the lot.
    _ci = mt5.symbol_info(symbol)
    _capped = lot_cap.cap(symbol, lot, getattr(_ci, "volume_step", 0.01), getattr(_ci, "volume_min", 0.01))
    if _capped is None:
        print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — LOT CAP: broker minimum is over the {lot_cap.ceiling(symbol)} ceiling — entry skipped")
        log_to_file(f"LOT CAP skipped {symbol}: minimum over ceiling")
        return False
    if _capped + 1e-9 < float(lot):
        log_to_file(f"LOT CAP {symbol} {lot} -> {_capped}")
        lot = _capped
    acct = mt5.account_info()
    need = mt5.order_calc_margin(order_type, symbol, lot, price)
    if acct is not None and need is not None and need > acct.margin_free:
        print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — MARGIN GUARD: {lot} lot needs ${need:.2f}, free margin ${acct.margin_free:.2f} — entry skipped")
        log_to_file(f"MARGIN GUARD skipped {symbol} {lot} lot: need ${need:.2f}, free ${acct.margin_free:.2f}")
        return False
    # Margin-level gate: counts every open position, manual ones included.
    gate_ok, gate_why = margin_gate.entry_verdict(acct, need, [symbol])
    if not gate_ok:
        print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — MARGIN LEVEL GATE ({gate_why}) — entry skipped")
        log_to_file(f"MARGIN LEVEL GATE skipped {symbol} {lot} lot: {gate_why}")
        return False
    # No stop on the entry. A stop that clears $0.50 does not exist until
    # price moves. apply_protection adds it then. A loss stop is not sent.
    request = {
        "action": mt5.TRADE_ACTION_DEAL,
        "symbol": symbol,
        "volume": lot,
        "type": order_type,
        "price": price,
        "deviation": 30,
        "magic": magic,
        "comment": (f"{COMMENT}|{entry_type}" if entry_type else COMMENT)[:31],
        "type_time": mt5.ORDER_TIME_GTC,
        "type_filling": mt5.ORDER_FILLING_IOC,
    }
    # INDEX LOSS STOP (2026-12-10): indices only. The stop rides on the order so there is no
    # gap between the fill and the stop. Forex and gold still send no loss stop.
    _ig_sl = None
    if index_floor.is_index(symbol) and index_guard.ENABLED:
        _ig_info = mt5.symbol_info(symbol)
        _ig_dist = usd_to_price(symbol, lot, index_guard.STOP_USD)
        _ig_gap = 0.0 if _ig_info is None else _ig_info.point * (_ig_info.trade_stops_level + 1)
        _ig_sl = index_guard.stop_price(direction, price, _ig_dist, _ig_gap)
        if _ig_sl is not None:
            request["sl"] = _round_price(symbol, _ig_sl)
        else:
            log_to_file(f"INDEX STOP unavailable {symbol}: spec unreadable, entry sent without a loss stop")
    result = mt5.order_send(request)
    if result is not None and result.retcode == mt5.TRADE_RETCODE_DONE:
        side = "LONG" if direction == "BUY" else "SHORT"
        if _ig_sl is not None:
            print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — INDEX STOP at {request['sl']} (about ${index_guard.STOP_USD:.0f} at {lot} lot)")
            log_to_file(f"INDEX STOP {symbol} {direction} SL {request['sl']} about ${index_guard.STOP_USD:.0f}")
        print(f"{datetime.now().strftime('%H:%M:%S')} | OPENED {side} {symbol} @ ~{price:.5f} | stop waits until it can lock ${STOP_LOCK_USD:.2f} | {entry_type}")
        log_to_file(f"OPENED {side} {symbol} @ {price} no loss stop {entry_type}")
        set_entry_take_profit(symbol, magic, direction, tp_usd)
        return True
    comment = result.comment if result is not None else mt5.last_error()
    print(f"Entry failed for {symbol}: {comment}")
    return False


def pip_size(info):
    if info is None or not info.point:
        return None
    return info.point * (10 if info.digits in (3, 5) else 1)


def two_pip_slip_usd(symbol, lot):
    """What two pips of slip cost at this lot. A bigger lot slips more dollars."""
    info = mt5.symbol_info(symbol)
    size = pip_size(info)
    if (
        info is None
        or not size
        or not lot
        or not info.trade_tick_size
        or not info.trade_tick_value
    ):
        return 0.0
    return (size / info.trade_tick_size) * info.trade_tick_value * lot * 2.0


def rule_profit_usd(symbol, lot):
    """Dollars that still clear $0.50 after two pips of slip, and at least $0.80."""
    return max(STOP_LOCK_USD, MIN_CLOSE_PROFIT + two_pip_slip_usd(symbol, lot))


def basket_is_ready(positions):
    """True when every open trade can be closed in profit, together.

    A red or scratch leg holds the whole set. The set is ready when each trade
    has reached its compounding take-profit, or the combined profit has reached
    the compounding basket, and none is at $0.50 or less. The $0.80 lock is a
    stop floor, not a reason to bank a scratch and give up the basket.
    """
    if not positions:
        return False
    if any(pos.profit <= MIN_CLOSE_PROFIT for pos in positions):
        return False
    account = mt5.account_info()
    targets = compounding_targets(account.balance if account else 0.0)
    all_tp = all(pos.profit + 1e-9 >= targets["take_profit"] for pos in positions)
    basket_tp = sum(pos.profit for pos in positions) + 1e-9 >= targets["basket"]
    return all_tp or basket_tp


def today_banked():
    """Closed-trade profit since local midnight. Not the process-start balance."""
    start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    deals = mt5.history_deals_get(start, datetime.now() + timedelta(minutes=1)) or []
    banked, _closes = day_banked_from_deals(
        deals, mt5.DEAL_ENTRY_OUT, getattr(mt5, "DEAL_ENTRY_INOUT", 2), getattr(mt5, "DEAL_ENTRY_OUT_BY", 3)
    )
    return banked


def quota_banked():
    """Closed-trade profit in the last 15 minutes, measured on the broker's clock (deal times are server time)."""
    server_now = None
    for _s in ("EURUSD#", "EURUSD", "XAUUSD#"):
        _t = mt5.symbol_info_tick(_s)
        if _t is not None and _t.time:
            server_now = max(server_now or 0, int(_t.time))
    server_now = server_now or time.time()
    deals = mt5.history_deals_get(datetime.now() - timedelta(days=1), datetime.now() + timedelta(days=1)) or []
    return quota.window_banked(
        deals, server_now,
        (mt5.DEAL_ENTRY_OUT, getattr(mt5, "DEAL_ENTRY_INOUT", 2), getattr(mt5, "DEAL_ENTRY_OUT_BY", 3)),
    )


def _basket_defers_to_trail(positions):
    """True when any leg is a manual trade or a runner (peak at/over RUNNER_START_USD).

    Those are managed by the profit trail so they can mature (2026-12-11). Without this,
    SPEED's $0.82 pip target let the basket bank two rising CADCHF runners at $17 each.
    """
    try:
        peaks = profit_trail.load(PEAK_FILE)
    except Exception:
        peaks = {}
    for pos in positions:
        if speed_target.is_manual(pos):
            return True
        peak = peaks.get(str(int(pos.ticket)))
        try:
            if peak is not None and float(peak) >= profit_trail.RUNNER_START_USD:
                return True
        except (TypeError, ValueError):
            pass
    return False


def close_basket_if_ready():
    positions = list(mt5.positions_get() or [])
    if not positions or _basket_defers_to_trail(positions):
        return False
    if not all(_at_pip_target(pos) for pos in positions):
        return False
    if not basket_is_ready(positions):
        return False
    fresh = []
    for pos in positions:
        live = mt5.positions_get(ticket=pos.ticket)
        if not live:
            print(f"{datetime.now().strftime('%H:%M:%S')} | basket close held — a trade disappeared, will recheck")
            return False
        if live[0].profit <= MIN_CLOSE_PROFIT:
            print(
                f"{datetime.now().strftime('%H:%M:%S')} | basket close held — "
                f"{live[0].symbol} is ${live[0].profit:.2f}, not in profit"
            )
            return False
        fresh.append(live[0])
    if len(fresh) != len(positions) or not basket_is_ready(fresh):
        return False
    total = sum(pos.profit for pos in fresh)
    account = mt5.account_info()
    targets = compounding_targets(account.balance if account else 0.0)
    all_tp = all(pos.profit + 1e-9 >= targets["take_profit"] for pos in fresh)
    if all_tp and total + 1e-9 >= targets["basket"]:
        basket_why = (
            f"Every leg reached its ${targets['take_profit']:.2f} take-profit, "
            f"and the combined profit also reached the ${targets['basket']:.2f} basket."
        )
    elif all_tp:
        basket_why = (
            f"Every leg reached its ${targets['take_profit']:.2f} take-profit. "
            "That is enough to close the set. The combined basket was not required."
        )
    else:
        basket_why = (
            f"Combined profit reached the ${targets['basket']:.2f} basket, "
            f"and every leg was above ${MIN_WINNER_USD:.2f}. Not every leg had reached "
            f"${targets['take_profit']:.2f} on its own."
        )
    basket_legs = []
    for pos in fresh:
        basket_legs.append({
            "symbol": pos.symbol,
            "direction": "BUY" if pos.type == 0 else "SELL",
            "ticket": pos.ticket,
            "profit": round(pos.profit, 2),
            "why": leg_why(pos.comment),
        })
    print(
        f"{datetime.now().strftime('%H:%M:%S')} | BASKET CLOSE {len(fresh)} trades together | "
        f"combined ${total:.2f}"
    )
    log_to_file(f"BASKET CLOSE {len(fresh)} trades combined ${total:.2f}")
    closed = 0
    for pos in fresh:
        direction = "LONG" if pos.type == 0 else "SHORT"
        if close_position(pos.symbol, pos.ticket, pos.magic, "basket"):
            closed += 1
            gbrain.record_trade({
                "timestamp": datetime.now().isoformat(),
                "symbol": pos.symbol,
                "direction": direction,
                "entry_type": "basket",
                "candle_pattern": "none",
                "position": pos.ticket,
                "profit": pos.profit,
                "close_reason": "basket",
            })
        else:
            print(f"{datetime.now().strftime('%H:%M:%S')} | basket close incomplete at {pos.symbol}")
            log_to_file(f"BASKET CLOSE incomplete at {pos.symbol} ticket {pos.ticket}")
            return False
    print(f"{datetime.now().strftime('%H:%M:%S')} | BASKET CLOSED {closed} trades")
    log_to_file(f"BASKET CLOSED {closed}")
    if closed == len(fresh):
        notify_basket({
            "legs": basket_legs,
            "total": round(total, 2),
            "why": basket_why,
            "take_profit": targets["take_profit"],
            "basket": targets["basket"],
            "day_banked": today_banked(),
            "ceiling": DAILY_CEILING_USD,
            "balance": account.balance if account else 0.0,
        })
    return closed == len(fresh)


def open_basket(pending, account, targets, day_banked, need=None):
    """Open the setups that fit. Returns how many legs were sent.

    A basket still waits until enough setups are ready. Once they are, a leg
    that does not fit free margin is skipped. It does not hold the rest.
    need overrides that count. A crypto-only pass passes 1, so one fresh crypto
    quote can open when forex is closed and no other setup is ready.
    """
    open_now = len(mt5.positions_get() or [])
    if need is None and BASKET_SIZE <= 1:
        # Independent entries: send every ready setup that fits under the cap, no set to wait for.
        need = min(len(pending), max(MAX_OPEN_TRADES - open_now, 0))
    elif need is None:
        need = BASKET_SIZE - open_now
    else:
        need = min(int(need), max(MAX_OPEN_TRADES - open_now, 0))
    if need <= 0 or not pending:
        return 0
    if len(pending) < need:
        print(
            f"{datetime.now().strftime('%H:%M:%S')} | BASKET waits: {len(pending)} of {need} "
            "setups ready, nothing is sent until the set is complete"
        )
        return 0
    # Send what fits. One expensive leg must not hold a setup the account can carry.
    fitting = []
    spent = 0.0
    free = account.margin_free if account is not None else 0.0
    acct = mt5.account_info() or account
    for c in pending[:need]:
        tick = mt5.symbol_info_tick(c["symbol"])
        px = None if tick is None else (tick.ask if c["signal"] == "BUY" else tick.bid)
        order_type = mt5.ORDER_TYPE_BUY if c["signal"] == "BUY" else mt5.ORDER_TYPE_SELL
        margin = None if px is None else mt5.order_calc_margin(order_type, c["symbol"], c["lot"], px)
        if margin is None:
            print(f"{datetime.now().strftime('%H:%M:%S')} | BASKET skip {c['symbol']}: margin unknown")
            log_to_file(f"BASKET skip {c['symbol']} margin unknown")
            continue
        gate_ok, gate_why = margin_gate.entry_verdict(
            acct, spent + margin, [x["symbol"] for x in fitting] + [c["symbol"]],
        )
        if not gate_ok or spent + margin > free:
            print(
                f"{datetime.now().strftime('%H:%M:%S')} | BASKET skip {c['symbol']}: "
                f"needs ${margin:.2f}, free ${max(free - spent, 0):.2f}"
            )
            log_to_file(f"BASKET skip {c['symbol']} need {margin:.2f} free {free - spent:.2f} {gate_why}")
            continue
        c["margin"] = margin
        fitting.append(c)
        spent += margin
    if not fitting:
        print(f"{datetime.now().strftime('%H:%M:%S')} | BASKET held: nothing in the set fits free margin")
        log_to_file("BASKET held nothing fits")
        return 0
    chosen = fitting
    names = ", ".join(f"{c['signal']} {c['symbol']}" for c in chosen)
    print(f"{datetime.now().strftime('%H:%M:%S')} | BASKET OPEN {len(chosen)} together: {names}")
    log_to_file(f"BASKET OPEN {len(chosen)} together: {names}")
    sent = 0
    for c in chosen:
        symbol = c["symbol"]
        if not open_trade(symbol, c["signal"], c["lot"], c["magic"], c["atr"], c["entry_type"], c.get("tp_usd")):
            print(f"{datetime.now().strftime('%H:%M:%S')} | BASKET leg {symbol} failed to open")
            continue
        sent += 1
        last_signal[symbol] = datetime.now()
        entry_prices[symbol] = c["price"]
        trail_levels[symbol] = 0.0
        entry_reasons[symbol] = c["entry_type"]
        filled = mt5.positions_get(symbol=symbol) or []
        ours = [p for p in filled if int(p.magic) == int(c["magic"])] or list(filled)
        opened = max(ours, key=lambda p: p.time) if ours else None
        notify_trade({
            "symbol": symbol,
            "direction": c["signal"],
            "lot": c["lot"],
            "entry_type": c["entry_type"],
            "price": c["price"],
            "upper": c["upper"],
            "lower": c["lower"],
            "upper_touches": c["upper_touches"],
            "lower_touches": c["lower_touches"],
            "candle_dir": c["candle_dir"],
            "candle_pattern": c["candle_pattern"],
            "ticket": opened.ticket if opened is not None else "?",
            "fill_price": opened.price_open if opened is not None else c["price"],
            "take_profit": targets["take_profit"],
            "basket": targets["basket"],
            "day_banked": day_banked,
            "ceiling": DAILY_CEILING_USD,
            "balance": account.balance if account else 0.0,
        })
    if sent != len(chosen):
        print(f"{datetime.now().strftime('%H:%M:%S')} | BASKET incomplete: {sent} of {len(chosen)} legs opened")
        log_to_file(f"BASKET incomplete {sent} of {len(chosen)}")
    return sent


# Main loop
# STOP flag written by the dashboard's STOP button (via hermes_feed.py /api/bot/stop).
# The bot checks it between scans, so it never stops halfway through sending an order.
# Open trades are left alone; they simply stop being managed until START is pressed.
STOP_FLAG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bot_disabled.flag")
if os.environ.get("HERMES1_LOCAL") == "1" and os.environ.get("HERMES1_STOP_FILE"):
    STOP_FLAG = os.environ["HERMES1_STOP_FILE"]
_H1_STARTED = time.time()
if os.environ.get("HERMES1_LOCAL") != "1" and os.path.exists(STOP_FLAG):
    print("HERMES is switched OFF from the dashboard. Press START there to run it.")
    mt5.shutdown()
    sys.exit(0)

print("Scanning all " + str(len(SYMBOLS)) + " symbols every ~8 seconds. Live orders only. Spread filter active.")
for _sym, _cfg in SYMBOLS.items():
    mt5.symbol_select(_sym, True)
    _tick = mt5.symbol_info_tick(_sym)
    _need = None
    if _tick is not None:
        _need = mt5.order_calc_margin(mt5.ORDER_TYPE_BUY, _sym, _cfg["lot"], _tick.ask)
    _free = account.margin_free if account else 0
    if _need is None:
        print(f"• {_sym} lot {_cfg['lot']}: margin unknown")
    elif _need > _free:
        print(f"• {_sym} lot {_cfg['lot']} needs ${_need:.2f}, free ${_free:.2f} — waiting on margin, not removed")
    else:
        print(f"• {_sym} lot {_cfg['lot']} needs ${_need:.2f}, free ${_free:.2f} — can enter when the side is there")
last_signal = {sym: datetime.now() - timedelta(minutes=10) for sym in SYMBOLS}
_stale_seen = set()

# Trend riding trail state (safe ATR trail)
trail_levels = {sym: 0.0 for sym in SYMBOLS}
entry_prices = {sym: 0.0 for sym in SYMBOLS}
entry_reasons = {sym: "" for sym in SYMBOLS}
_manual_tp_parked = set()  # manual tickets that already got their one default take-profit
SPEED_STATE = speed_mode.new_state()
gold_snipe.mark_loaded()  # tells the dashboard this bot process has the GOLD SNIPE code
speed_was_on = False
_flat_since = None
_last_entry_t = None   # when the book last grew: drives the 2-minute entry pace (pace.ENTRY_EVERY_S)
_prev_npos = None
_pace = 1
_crypto_note = {}
_meter_note = {}
_range_note = {}
_trend_note = {}
_struct_note = {}
_gold_reach_note = {}
_structure_note = {}
_edge_note = {}
_williams_note = {}
_fast_note = {}
_regime_note = {}
_fast_held = set()
_size_note = {}
_role_note = {}
ROLE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "trade_roles.json")
_role_samples = trade_role.load_samples(ROLE_FILE)


_LEV_REF_SYMBOLS = ("EURUSD#", "GBPUSD#", "AUDUSD#", "USDJPY#")
_LEV_MULT = 1


def _leverage_ref_margin():
    """Largest margin one minimum lot needs across the liquid majors, or None if unreadable."""
    worst = None
    for _s in _LEV_REF_SYMBOLS:
        _i = mt5.symbol_info(_s)
        _t = mt5.symbol_info_tick(_s)
        if _i is None or _t is None:
            continue
        _m = mt5.order_calc_margin(mt5.ORDER_TYPE_BUY, _s, _i.volume_min, _t.ask)
        if _m:
            worst = max(worst or 0.0, float(_m))
    return worst


def _meter_sym_name(base):
    """Map 'EURUSD' to the broker's real name (e.g. 'EURUSD#') for the strength meter."""
    for cand in (base + "#", base):
        info = mt5.symbol_info(cand)
        if info is not None:
            if not info.visible:
                mt5.symbol_select(cand, True)
            return cand
    return None


while True:
    try:
        if os.environ.get("HERMES1_LOCAL") == "1":
            import hermes1 as _h1_stop
            if _h1_stop.should_stop(_H1_STARTED):
                print(f"{datetime.now().strftime('%H:%M:%S')} | HERMES1 chart detached. Open trades stay. Shutting down.")
                log_to_file("HERMES1 detached")
                break
            _h1_stop.write_status("running " + next(iter(SYMBOLS)) + " on this terminal's account")
        elif os.path.exists(STOP_FLAG):
            print(f"{datetime.now().strftime('%H:%M:%S')} | STOP pressed on the dashboard. Shutting down cleanly.")
            break
        # SPEED mode (dashboard slider) is normal HERMES with the clock sped up: same strategy,
        # filters, dollar bar and 5-trade book, but scan, cooldown, bank window and reach run 5x faster.
        _pace = pace.factor()
        if _pace > 1 and not speed_was_on:
            speed_was_on = True
            print(f"{datetime.now().strftime('%H:%M:%S')} | SPEED MODE ON: same HERMES rules, {_pace}x faster clock")
            log_to_file(f"SPEED MODE ON {_pace}x")
        elif _pace == 1 and speed_was_on:
            speed_was_on = False
            print(f"{datetime.now().strftime('%H:%M:%S')} | SPEED MODE OFF: normal pace")
            log_to_file("SPEED MODE OFF")
        account = mt5.account_info()
        if account is None and os.environ.get("HERMES1_LOCAL") != "1":
            import mt5_keep
            if mt5_keep.reattach():
                account = mt5.account_info()
            if account is None:
                print(
                    f"{datetime.now().strftime('%H:%M:%S')} | MT5 window closed. "
                    "Waiting for the hidden terminal. Open trades stay at the broker."
                )
                log_to_file("MT5 WINDOW CLOSED waiting for hidden terminal")
                time.sleep(3)
                continue
        balance_now = account.balance if account else None
        PROFILE = small_account.profile(balance_now, _BASE)
        PROFILE = small_account.apply_climb(PROFILE, balance_now, _BASE)
        # Leverage sizing (1:1000): recompute only while flat, so an open trade keeps the bar it was sized for.
        if account is not None and not (mt5.positions_get() or []):
            _ref_margin = _leverage_ref_margin()
            # The calculated lot sizes every symbol from the bar, so the old margin multiple stays at 1
            # and the dollar bar is not scaled a second time.
            _LEV_MULT = 1 if small_account.SIZER_ENABLED else small_account.leverage_mult(
                account.balance, account.equity, account.margin, _ref_margin, PROFILE["max_open"],
            )
        PROFILE = small_account.leverage_scale(PROFILE, _LEV_MULT)
        PROFILE = pace.scaled_profile(PROFILE, _pace, ENTRY_COOLDOWN_S)
        MIN_WINNER_USD = PROFILE["min_winner"]
        MIN_CLOSE_PROFIT = MIN_WINNER_USD
        QUICK_BANK_USD = PROFILE["bank_usd"]
        QUICK_BANK_WINDOW_MIN = PROFILE["bank_window_min"]
        # One-trade cap removed (2026-12-04). Margin is the real limit. 30 is only a bug ceiling.
        MAX_OPEN_TRADES = max(int(PROFILE["max_open"] or 1), 30)
        BASKET_SIZE = PROFILE["basket_size"]
        STOP_LOCK_USD = PROFILE["stop_lock"]
        MAX_ADVERSE_USD = PROFILE["adverse_cap"]
        _ct.TAKE_PROFIT_FLOOR_USD = PROFILE["take_floor"]
        _ct.BASKET_FLOOR_USD = PROFILE["basket_floor"]
        if PROFILE["tier"] != _last_tier:
            _last_tier = PROFILE["tier"]
            if PROFILE["tier"] == "climb":
                _msg = (
                    f"CLIMB to ${small_account.CLIMB_UNTIL:.0f} at ${PROFILE['balance']:.2f}: "
                    f"dollar bar ${PROFILE['bar']:.2f} for sizing only, close target {pip_target.TARGET_PIPS} pips, "
                    f"batch of {PROFILE['basket_size']} (max {PROFILE['max_open']})."
                )
            else:
                _msg = (
                    f"SMALL ACCOUNT tier {PROFILE['tier']} at ${PROFILE['balance']:.2f}: dollar bar ${PROFILE['bar']:.2f} for sizing, "
                    f"close target {pip_target.TARGET_PIPS} pips, batch of {PROFILE['basket_size']}, cap ${PROFILE['adverse_cap']:.2f}"
                )
            print(f"{datetime.now().strftime('%H:%M:%S')} | {_msg}")
            log_to_file(_msg)
        day_banked = today_banked()
        targets = compounding_targets(account.balance if account else 0.0)
        # SPEED QUOTA (2026-12-07): $15 per rolling 15 minutes. Read only in SPEED.
        _quota_banked = None
        if _pace > 1:
            try:
                _quota_banked = quota_banked()
                _qs = quota.write_status(_quota_banked)
                if int(time.time()) % 60 == 0:
                    print(
                        f"{datetime.now().strftime('%H:%M:%S')} | QUOTA ${_qs['banked']:.2f} / ${quota.QUOTA_USD:.0f} "
                        f"last 15 min | {'MET' if _qs['met'] else 'behind, entry checks ' + str(quota.BEHIND_BOOST) + 'x more often'}"
                    )
                    log_to_file(f"QUOTA ${_qs['banked']:.2f} / ${quota.QUOTA_USD:.0f} last 15 min")
            except Exception as _qerr:
                log_to_file(f"QUOTA read skipped: {_qerr}")
        if account and int(time.time()) % 60 == 0:
            print(f"{datetime.now().strftime('%H:%M:%S')} | BALANCE: ${account.balance:.2f} | EQUITY: ${account.equity:.2f}")
            print(
                f"{datetime.now().strftime('%H:%M:%S')} | DAY ${day_banked:.2f} / ${DAILY_CEILING_USD:.0f} | "
                f"BOOK {BASKET_SIZE} | TARGET {pip_target.TARGET_PIPS} PIPS"
            )
            log_to_file(
                f"BALANCE: ${account.balance:.2f} | EQUITY: ${account.equity:.2f} | "
                f"DAY ${day_banked:.2f} / ${DAILY_CEILING_USD:.0f} | "
                f"BOOK {BASKET_SIZE} | TARGET {pip_target.TARGET_PIPS} PIPS"
            )
            with open(BALANCE_FILE, "w") as f:
                json.dump({
                    "balance": round(account.balance, 2),
                    "equity": round(account.equity, 2),
                    "timestamp": datetime.now().isoformat()
                }, f, indent=2)

        # One pass for the whole set. Never peel a winner off while another leg is still open.
        _freed_slot = False
        # The symbol loop holds for 50 pips and never reaches apply_protection.
        # This pass covers every open ticket, manual ones included, before that skip.
        try:
            protect_all_open(account)
        except Exception as _trail_err:
            log_to_file(f"PROFIT TRAIL skipped: {_trail_err}")
        try:
            if close_overdue():
                _freed_slot = True
        except Exception as _hold_err:
            log_to_file(f"MAX HOLD skipped: {_hold_err}")
        try:
            if shield_manual():
                _freed_slot = True
        except Exception as _shield_err:
            log_to_file(f"MANUAL SHIELD skipped: {_shield_err}")
        if close_basket_if_ready():
            _freed_slot = True

        pending = []  # setups found this scan; opened together after the scan
        _role_book = []
        for symbol, config in SYMBOLS.items():
            if os.environ.get("HERMES1_LOCAL") != "1":
                _claim_acc = mt5.account_info()
                if _claim_acc is not None:
                    try:
                        import hermes1 as _h1_claim
                        if _h1_claim.symbol_claimed(_claim_acc.login, symbol):
                            continue
                    except Exception as _claim_err:
                        log_to_file(f"HERMES1 claim check skipped: {_claim_err}")
            _forward_mark(symbol)
            _vis = mt5.symbol_info(symbol)
            if _vis is not None and not _vis.visible:
                mt5.symbol_select(symbol, True)
            if SMALL_ACCOUNT_ENABLED:
                _linfo = mt5.symbol_info(symbol)
                lot = small_account.lot_for(
                    config["lot"], balance_now or 0.0,
                    getattr(_linfo, "volume_min", 0.01), getattr(_linfo, "volume_step", 0.01),
                    getattr(_linfo, "volume_max", 0.0), PROFILE["small"],
                )
            else:
                lot = config["lot"]
            _base_lot = lot
            if (_LEV_MULT > 1 and not crypto_mode.is_crypto(symbol)
                    and not symbol.upper().replace("#", "").startswith(small_account.INDEX_PREFIXES)):
                _li = mt5.symbol_info(symbol)
                _lstep = getattr(_li, "volume_step", 0.01) or 0.01
                _lmin = getattr(_li, "volume_min", 0.01) or 0.01
                _lev = round(int(round(_lmin * _LEV_MULT / _lstep, 6)) * _lstep, 2)
                # Small tiers stay inside the saved lot; the standard tier inside the ladder maximum.
                _lev = min(_lev, config["lot"]) if PROFILE["small"] else min(_lev, small_account.LADDER_MAX_LOT)
                lot = max(lot, _lev)
            magic = config["magic"]
            has_pos, pos_type, current_profit, ticket = has_open_position(symbol, magic)
            if not has_pos:
                _open = mt5.positions_get(symbol=symbol) or []
                if _open:
                    has_pos, pos_type, current_profit, ticket = True, _open[0].type, _open[0].profit, _open[0].ticket
                    magic = _open[0].magic
            
            df = get_data(symbol)
            if df is None:
                continue
                
            current_hist = df['macd_hist'].iloc[-1]
            prev_hist = df['macd_hist'].iloc[-2]
            midline = df['midline'].iloc[-1]
            price = (df['close'].iloc[-1] + df['open'].iloc[-1]) / 2
            atr = df['atr'].iloc[-1] if 'atr' in df.columns and not pd.isna(df['atr'].iloc[-1]) else 0.5
            
            if has_pos:
                # GBrain keeps score of how long each open trade sits red, so a slow bleeder is
                # remembered and the same symbol and side is avoided afterwards.
                try:
                    for _dp in mt5.positions_get(symbol=symbol) or []:
                        if int(_dp.magic) not in {c["magic"] for c in SYMBOLS.values()}:
                            continue
                        _dty = str(_dp.comment or "").split("|")[-1] or entry_reasons.get(symbol, "keltner")
                        gbrain.note_open(
                            _dp.ticket, symbol, "BUY" if _dp.type == 0 else "SELL", _dty, _dp.profit,
                        )
                except Exception as _dde:
                    log_to_file(f"GBrain note_open skipped {symbol}: {_dde}")
                # Runner vs lagger. Profit that keeps rising is a runner, fast or slow.
                # A long stall is a lagger. Time alone never makes a runner.
                try:
                    _now_role = time.time()
                    _rtick = mt5.symbol_info_tick(symbol)
                    for _rp in mt5.positions_get(symbol=symbol) or []:
                        _rage = (_rtick.time - _rp.time) if _rtick is not None else max(0.0, _now_role - _rp.time)
                        _role_samples, _decision = trade_role.observe(
                            _role_samples, _rp.ticket, _rp.profit, _rage, _now_role,
                        )
                        _role_key = (_decision["role"], _decision["hold"])
                        if _role_note.get(_rp.ticket) != _role_key:
                            _role_note[_rp.ticket] = _role_key
                            _rmsg = (
                                f"{symbol} ticket {_rp.ticket} {_decision['role'].upper()}: "
                                f"{_decision['why']} {_decision['hold_why']}"
                            )
                            print(f"{datetime.now().strftime('%H:%M:%S')} | {_rmsg}")
                            log_to_file(f"ROLE {_rmsg}")
                        _role_book.append({
                            "ticket": _rp.ticket,
                            "symbol": symbol,
                            "role": _decision["role"],
                            "profit": _rp.profit,
                            "age_sec": _rage,
                            "at_target": _at_pip_target(_rp),
                        })
                except Exception as _rerr:
                    log_to_file(f"ROLE skipped {symbol}: {_rerr}")
                # Ticket 1044979 was held from -$1.51 to a -$13.16 phone close.
                # Once the drawdown cap is broken, do not wait for the basket.
                if ADVERSE_CAP_CLOSES and loss_cap_hit(current_profit):
                    print(
                        f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — ADVERSE CAP "
                        f"${current_profit:.2f} broke -${MAX_ADVERSE_USD:.2f}. Cutting the hold."
                    )
                    log_to_file(
                        f"ADVERSE CAP cut {symbol} ticket {ticket} ${current_profit:.2f}"
                    )
                    if close_position(symbol, ticket, magic, "adverse_cap", allow_loss=True):
                        gbrain.record_trade({
                            "timestamp": datetime.now().isoformat(),
                            "symbol": symbol,
                            "direction": "LONG" if pos_type == 0 else "SHORT",
                            "entry_type": entry_reasons.get(symbol, "keltner"),
                            "candle_pattern": entry_reasons.get(symbol, "none"),
                            "position": ticket,
                            "profit": current_profit,
                            "close_reason": "adverse_cap",
                        })
                        print(
                            f"GBrain learned: {symbol} adverse_cap (${current_profit:.2f}) | "
                            f"WR: {gbrain.memory.get('win_rate', 0)*100:.1f}%"
                        )
                    continue
                # GOLD SNIPE (2026-11-30, moved ahead of the 50 pip close 2026-12-07): while the
                # dashboard switch is ON, a gold leg that clears $5.10 inside 10 minutes is booked
                # now, buy or sell, without waiting for 50 pips. A leg that misses the window runs
                # on to the 50 pip target. Profit-only: close_position still refuses anything at
                # or under MIN_WINNER_USD.
                if gold_target.is_gold(symbol) and gold_snipe.is_on():
                    _stick = mt5.symbol_info_tick(symbol)
                    _sniped = False
                    for _spos in mt5.positions_get(symbol=symbol) or []:
                        _sage = (_stick.time - _spos.time) if _stick is not None else None
                        _sgo, _swhy = gold_snipe.should_snipe(symbol, _spos.profit, _sage, MIN_WINNER_USD)
                        if not _sgo:
                            continue
                        print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — GOLD SNIPE {_swhy}")
                        _sprofit = _spos.profit
                        if close_position(symbol, _spos.ticket, _spos.magic, "gold_snipe"):
                            log_to_file(f"GOLD SNIPE {symbol} ticket {_spos.ticket} {_swhy}")
                            gold_snipe.record(_sprofit, _sage, _swhy)
                            gbrain.record_trade({
                                "timestamp": datetime.now().isoformat(),
                                "symbol": symbol,
                                "direction": "LONG" if _spos.type == 0 else "SHORT",
                                "entry_type": entry_reasons.get(symbol, "keltner"),
                                "candle_pattern": entry_reasons.get(symbol, "none"),
                                "position": _spos.ticket,
                                "profit": _sprofit,
                                "close_reason": "gold_snipe",
                            })
                            _sniped = True
                    if _sniped:
                        entry_reasons[symbol] = ""
                        _freed_slot = True
                        continue
                # 50 pip target on every open trade. Dollar bars do not close it first.
                _pip_closed = False
                for _ppos in mt5.positions_get(symbol=symbol) or []:
                    park_pip_target(symbol, _ppos)
                    if close_if_pip_target(symbol, _ppos):
                        _pip_closed = True
                        _freed_slot = True
                if _pip_closed:
                    entry_reasons[symbol] = ""
                    continue
                # QUICK BANK (2026-11-25): gold spikes and reverses inside minutes. A leg
                # that clears the bar inside the window is booked now, buy or sell.
                # Profit-only: close_position still refuses anything at or under MIN_WINNER_USD.
                _bank_each = PROFILE["bank_all"] or BASKET_SIZE <= 1
                if QUICK_BANK_ENABLED and (_bank_each or symbol in quick_bank.QUICK_BANK_SYMBOLS):
                    _qtick = mt5.symbol_info_tick(symbol)
                    _banked = False
                    for _qpos in mt5.positions_get(symbol=symbol) or []:
                        if not _at_pip_target(_qpos):
                            continue  # nothing banks before 50 pips
                        # Small-account banking touches only this bot's own trade, never a manual one.
                        if _bank_each and int(_qpos.magic) != int(config["magic"]):
                            continue
                        _age = (_qtick.time - _qpos.time) if _qtick is not None else None
                        _go, _why = quick_bank.should_bank(
                            symbol, _qpos.profit, _age, QUICK_BANK_USD,
                            QUICK_BANK_WINDOW_MIN, MIN_WINNER_USD, any_symbol=_bank_each,
                        )
                        if not _go:
                            if _bank_each and _age is not None and _age > STALE_S and _qpos.ticket not in _stale_seen:
                                _stale_seen.add(_qpos.ticket)
                                print(
                                    f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — STALE: ticket {_qpos.ticket} is past "
                                    f"{STALE_S // 60} min at ${_qpos.profit:.2f}, under the ${QUICK_BANK_USD:.2f} bar. "
                                    "Profit-only: it is held, not closed red."
                                )
                                log_to_file(f"STALE {symbol} ticket {_qpos.ticket} ${_qpos.profit:.2f} age {_age:.0f}s")
                            continue
                        print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — QUICK BANK {_why}")
                        if close_position(symbol, _qpos.ticket, _qpos.magic, "quick_bank"):
                            log_to_file(f"QUICK BANK {symbol} ticket {_qpos.ticket} {_why}")
                            gbrain.record_trade({
                                "timestamp": datetime.now().isoformat(),
                                "symbol": symbol,
                                "direction": "LONG" if _qpos.type == 0 else "SHORT",
                                "entry_type": entry_reasons.get(symbol, "keltner"),
                                "candle_pattern": entry_reasons.get(symbol, "none"),
                                "position": _qpos.ticket,
                                "profit": _qpos.profit,
                                "close_reason": "quick_bank",
                            })
                            _banked = True
                    if _banked:
                        entry_reasons[symbol] = ""
                        _freed_slot = True
                        continue
                # Sunday window: bank CADCHF/USDCHF by 4 hours. A red close is still refused.
                if fast_window.is_fast_symbol(symbol):
                    _ftick = mt5.symbol_info_tick(symbol)
                    _fw_closed = False
                    for _fpos in mt5.positions_get(symbol=symbol) or []:
                        _fage = (_ftick.time - _fpos.time) if _ftick is not None else None
                        _fgo, _fwhy = fast_window.exit_due(
                            symbol, _fage, _fpos.profit, MIN_WINNER_USD,
                        )
                        if (
                            _fwhy == "not_in_profit"
                            and _fage is not None
                            and _fage >= fast_window.HOLD_SECONDS
                            and _fpos.ticket not in _fast_held
                        ):
                            _fast_held.add(_fpos.ticket)
                            print(
                                f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — FAST WINDOW held: "
                                f"ticket {_fpos.ticket} is past 4h at ${_fpos.profit:.2f}. "
                                "Profit-only: it is not closed red."
                            )
                            log_to_file(
                                f"FAST WINDOW held {symbol} ticket {_fpos.ticket} ${_fpos.profit:.2f}"
                            )
                        if not _fgo or not _at_pip_target(_fpos):
                            continue
                        print(
                            f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — FAST WINDOW close {_fwhy}"
                        )
                        if close_position(symbol, _fpos.ticket, _fpos.magic, "fast_window"):
                            log_to_file(f"FAST WINDOW {symbol} ticket {_fpos.ticket} {_fwhy}")
                            gbrain.record_trade({
                                "timestamp": datetime.now().isoformat(),
                                "symbol": symbol,
                                "direction": "LONG" if _fpos.type == 0 else "SHORT",
                                "entry_type": entry_reasons.get(symbol, "keltner"),
                                "candle_pattern": entry_reasons.get(symbol, "none"),
                                "position": _fpos.ticket,
                                "profit": _fpos.profit,
                                "close_reason": "fast_window",
                            })
                            _fw_closed = True
                    if _fw_closed:
                        entry_reasons[symbol] = ""
                        _freed_slot = True
                        continue
                # A dollar lock would close the trade before 50 pips. The broker target is the exit.
                _hold = "50 pip target"
                print(
                    f"{datetime.now().strftime('%H:%M:%S')} | {symbol} "
                    f"{'LONG' if pos_type==0 else 'SHORT'} | P/L: ${current_profit:.2f} | "
                    f"holding for {_hold}"
                )
                continue
                # === SAFE ATR TRAIL FOR TREND RIDING ===
                if current_profit >= 2.0:
                    if pos_type == 0:  # LONG
                        new_trail = price - (atr * SAFE_TRAIL_ATR_MULT)
                        if new_trail > trail_levels.get(symbol, 0):
                            trail_levels[symbol] = new_trail
                        if price <= trail_levels[symbol]:
                            if not close_position(symbol, ticket, magic, "safe_atr_trail"):
                                continue  # profit-only: refused, keep holding
                            gbrain.record_trade({
                                "timestamp": datetime.now().isoformat(),
                                "symbol": symbol,
                                "direction": "LONG" if pos_type == 0 else "SHORT",
                                "entry_type": entry_reasons.get(symbol, "keltner"),
                        "candle_pattern": entry_reasons.get(symbol, "none"),
                                "position": ticket,
                        "profit": current_profit,
                                "close_reason": "safe_atr_trail"
                            })
                            print(f"GBrain learned: {symbol} safe_atr_trail (${current_profit:.2f}) | WR: {gbrain.memory.get('win_rate',0)*100:.1f}%")
                            trail_levels[symbol] = 0.0
                            entry_reasons[symbol] = ""
                            continue
                    else:  # SHORT
                        new_trail = price + (atr * SAFE_TRAIL_ATR_MULT)
                        if trail_levels.get(symbol, 0) == 0 or new_trail < trail_levels[symbol]:
                            trail_levels[symbol] = new_trail
                        if price >= trail_levels[symbol]:
                            if not close_position(symbol, ticket, magic, "safe_atr_trail"):
                                continue  # profit-only: refused, keep holding
                            gbrain.record_trade({
                                "timestamp": datetime.now().isoformat(),
                                "symbol": symbol,
                                "direction": "LONG" if pos_type == 0 else "SHORT",
                                "entry_type": entry_reasons.get(symbol, "keltner"),
                        "candle_pattern": entry_reasons.get(symbol, "none"),
                                "position": ticket,
                        "profit": current_profit,
                                "close_reason": "safe_atr_trail"
                            })
                            print(f"GBrain learned: {symbol} safe_atr_trail (${current_profit:.2f}) | WR: {gbrain.memory.get('win_rate',0)*100:.1f}%")
                            trail_levels[symbol] = 0.0
                            entry_reasons[symbol] = ""
                            continue
                
                # Hard profit target
                if current_profit >= 5.0:
                    if not close_position(symbol, ticket, magic, "profit_target_5"):
                        continue
                    gbrain.record_trade({
                        "timestamp": datetime.now().isoformat(),
                        "symbol": symbol,
                        "direction": "LONG" if pos_type == 0 else "SHORT",
                        "entry_type": entry_reasons.get(symbol, "keltner"),
                        "candle_pattern": entry_reasons.get(symbol, "none"),
                        "position": ticket,
                        "profit": current_profit,
                        "close_reason": "profit_target_5"
                    })
                    print(f"GBrain learned: {symbol} profit_target_5 (${current_profit:.2f}) | WR: {gbrain.memory.get('win_rate',0)*100:.1f}%")
                    trail_levels[symbol] = 0.0
                    entry_reasons[symbol] = ""
                    continue
                
                if current_profit >= 2.0:
                    print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} IN PROFIT ${current_profit:.2f} — SAFE ATR TRAIL ACTIVE | MANUAL CLOSE still available")
                
                # Opposite signal close only while profit already clears $0.50.
                should_exit = False
                reason = "opposite_signal"
                if current_profit > MIN_CLOSE_PROFIT and current_profit < 2.0:
                    if pos_type == 0 and current_hist < 0 and prev_hist >= 0 and price < midline:
                        should_exit = True
                    elif pos_type == 1 and current_hist > 0 and prev_hist <= 0 and price > midline:
                        should_exit = True
                
                if should_exit and close_position(symbol, ticket, magic, reason):
                    gbrain.record_trade({
                        "timestamp": datetime.now().isoformat(),
                        "symbol": symbol,
                        "direction": "LONG" if pos_type == 0 else "SHORT",
                        "entry_type": entry_reasons.get(symbol, "keltner"),
                        "candle_pattern": entry_reasons.get(symbol, "none"),
                        "position": ticket,
                        "profit": current_profit,
                        "close_reason": reason
                    })
                    print(f"GBrain learned: {symbol} {reason} (${current_profit:.2f}) | WR: {gbrain.memory.get('win_rate',0)*100:.1f}%")
                    trail_levels[symbol] = 0.0
                    entry_reasons[symbol] = ""
                else:
                    print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} {'LONG' if pos_type==0 else 'SHORT'} | P/L: ${current_profit:.2f} | Safe trail active — hold for trend")
            else:
                if not config.get("enabled", True):
                    continue
                if not crypto_mode.allows_entry(symbol):
                    continue
                _qt = mt5.symbol_info_tick(symbol)
                if _qt is None or not crypto_mode.quote_fresh(_qt.time, time.time()):
                    # Forex goes quiet for hours. Crypto keeps ticking. A dead quote
                    # must not take the only slot, and it must not block a fresh one.
                    if crypto_mode.is_crypto(symbol) and _crypto_note.get(symbol) != "stale":
                        print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — CRYPTO skipped (quote stale)")
                        log_to_file(f"CRYPTO skipped {symbol} quote stale")
                        _crypto_note[symbol] = "stale"
                    continue
                crypto_bar = None
                if crypto_mode.is_crypto(symbol):
                    _cinfo = mt5.symbol_info(symbol)
                    _ctick = mt5.symbol_info_tick(symbol)
                    _cneed = None
                    if _cinfo is not None and _ctick is not None and _ctick.ask:
                        _cneed = mt5.order_calc_margin(mt5.ORDER_TYPE_BUY, symbol, 1.0, _ctick.ask)
                    _cplan, _cwhy = crypto_mode.plan(
                        None if account is None else account.equity,
                        None if account is None else account.margin,
                        atr,
                        None if _cinfo is None else _cinfo.trade_tick_value,
                        None if _cinfo is None else _cinfo.trade_tick_size,
                        _cneed,
                        vol_min=getattr(_cinfo, "volume_min", 0.01),
                        vol_step=getattr(_cinfo, "volume_step", 0.01),
                        vol_max=getattr(_cinfo, "volume_max", 0.0),
                        max_lot=min(crypto_mode.MAX_LOT, config.get("lot") or crypto_mode.MAX_LOT),
                        reach_atr=PROFILE.get("reach_atr") or crypto_mode.REACH_ATR,
                        free_margin=None if account is None else account.margin_free,
                    )
                    if _cplan is None:
                        if _crypto_note.get(symbol) != _cwhy:
                            print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — CRYPTO skipped ({_cwhy})")
                            log_to_file(f"CRYPTO skipped {symbol} {_cwhy}")
                            _crypto_note[symbol] = _cwhy
                        crypto_mode.write_status(f"{symbol} skipped: {_cwhy}", {"symbol": symbol})
                        continue
                    lot = _cplan["lot"]
                    crypto_bar = _cplan["bar"]
                    crypto_mode.write_status(
                        f"{symbol} ready {lot:.2f} lot, winner about ${crypto_bar:.2f}",
                        {"lot": lot, "bar": crypto_bar, "symbol": symbol},
                    )
                    _crypto_note[symbol] = "ok"
                if day_banked >= DAILY_CEILING_USD:
                    continue
                if len(mt5.positions_get() or []) + len(pending) >= MAX_OPEN_TRADES:
                    continue
                # Strategy choice: read the band fade and the pullback, then pick.
                # A good or fast setup is not dropped so a different winner can take the slot.
                # A candle cannot flip the side.
                upper = df['upper'].iloc[-1]
                lower = df['lower'].iloc[-1]
                if pd.isna(upper) or pd.isna(lower):
                    continue
                upper_touches = band_touches(df, "upper")
                lower_touches = band_touches(df, "lower")
                k_signal, k_type = entry_side(
                    price, upper, lower, upper_touches, lower_touches,
                )
                pb_dir, pb_type, pb_extreme = None, None, None
                if PULLBACK_ENABLED:
                    pb_dir, pb_type, pb_extreme = pullback_side(
                        df["open"].tolist(), df["high"].tolist(), df["low"].tolist(),
                        df["close"].tolist(), df["midline"].tolist(), df["atr"].tolist(),
                        df["macd_hist"].tolist(),
                    )
                _cands = []
                if k_signal is not None:
                    _cands.append({"side": k_signal, "entry_type": k_type, "extreme": None})
                if pb_dir is not None:
                    _cands.append({"side": pb_dir, "entry_type": pb_type, "extreme": pb_extreme})
                if not _cands:
                    continue
                _reg_cfg = hmm_regime.settings()
                _use_regime = _reg_cfg["forex_on"] and not crypto_mode.is_crypto(symbol)
                if _use_regime:
                    _closed = df.iloc[:-1]
                    _ch = [float(x) for x in _closed["high"].tolist()]
                    _cl = [float(x) for x in _closed["low"].tolist()]
                    _cc = [float(x) for x in _closed["close"].tolist()]
                    _times = df["time"].tolist() if "time" in df.columns else []
                    _be = mt5.symbol_info(symbol)
                    _be_spread = None if _be is None else float(_be.spread) * float(_be.point)
                    try:
                        _be_m15 = mt5.copy_rates_from_pos(symbol, mt5.TIMEFRAME_M15, 1, 20)
                    except Exception:
                        _be_m15 = None
                    _m15h = [] if _be_m15 is None else [float(r["high"]) for r in _be_m15]
                    _m15l = [] if _be_m15 is None else [float(r["low"]) for r in _be_m15]
                    _m15c = [] if _be_m15 is None else [float(r["close"]) for r in _be_m15]
                    _reading = None
                    try:
                        _model = hmm_regime.load_model("forex")
                        if _model is not None:
                            _need = hmm_regime.bars_needed(_model)
                            _rb = mt5.copy_rates_from_pos(symbol, mt5.TIMEFRAME_M15, 1, _need)
                            if _rb is not None and len(_rb) >= _need:
                                _reading = hmm_regime.read(
                                    [float(r["high"]) for r in _rb],
                                    [float(r["low"]) for r in _rb],
                                    [float(r["close"]) for r in _rb],
                                    _model,
                                )
                    except Exception:
                        _reading = None
                    for _c in _cands:
                        _fw_ok, _fw_why = fast_window.entry_allowed(
                            symbol, _c["side"], _c["entry_type"], _times,
                        )
                        _c["sticky"] = bool(fast_window.is_fast_symbol(symbol) and _fw_ok)
                        _sg_ok, _sg_why = structure_gate.verdict(_c["side"], _ch, _cl, _cc)
                        _fav_ok, _fav_why = batch_edge.favor_ok(
                            _c["side"], _be_spread, _m15h, _m15l, _m15c, _cc, _ch, _cl,
                        )
                        _c["fast"] = _c["sticky"] or bool(_sg_ok)
                        _c["good"] = bool(_fav_ok)
                    signal_c, _reg_why = hmm_regime.choose_forex(
                        _cands, _reading, _reg_cfg["min_conf"],
                    )
                else:
                    signal_c, _reg_why = _cands[0], ""
                if signal_c is None:
                    if _regime_note.get(symbol) != _reg_why:
                        print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — REGIME {_reg_why}")
                        log_to_file(f"REGIME skip {symbol} {_reg_why}")
                        _regime_note[symbol] = _reg_why
                    continue
                if _use_regime and _regime_note.get(symbol) != _reg_why:
                    print(
                        f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — REGIME "
                        f"{signal_c['side']} {signal_c['entry_type']} ({_reg_why})"
                    )
                    log_to_file(
                        f"REGIME {symbol} {signal_c['side']} {signal_c['entry_type']} {_reg_why}"
                    )
                    _regime_note[symbol] = _reg_why
                signal = signal_c["side"]
                entry_type = signal_c["entry_type"]
                pullback_extreme = signal_c.get("extreme")
                # CADCHF and USDCHF only enter the lower-band buy in the Sunday reopen hour.
                if fast_window.is_fast_symbol(symbol):
                    _fw_ok, _fw_why = fast_window.entry_allowed(
                        symbol, signal, entry_type, df["time"].tolist() if "time" in df.columns else [],
                    )
                    if not _fw_ok:
                        if _fast_note.get(symbol) != _fw_why:
                            print(
                                f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — FAST WINDOW skip "
                                f"{signal} ({_fw_why})"
                            )
                            log_to_file(f"FAST WINDOW skip {symbol} {signal} {entry_type} {_fw_why}")
                            _fast_note[symbol] = _fw_why
                        continue
                    _fast_note[symbol] = ""
                # FIRST confirmation: the meter must agree with the chosen side.
                # A 20-point lead is no longer required (2026-12-04). That floor was
                # skipping chosen setups. A meter pointing the other way still refuses.
                _meter = currency_strength.current(mt5, _meter_sym_name)
                _meter_ok, _meter_why = currency_strength.verdict(
                    symbol, signal, _meter, min_gap=currency_strength.CADENCE_GAP,
                )
                if not _meter_ok:
                    if _meter_note.get(symbol) != _meter_why:
                        print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — METER VETO {signal} ({_meter_why})")
                        log_to_file(f"METER VETO {symbol} {signal} {entry_type} {_meter_why}")
                        _meter_note[symbol] = _meter_why
                    continue
                _meter_note[symbol] = ""
                print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — METER OK {signal} ({_meter_why})")
                # SECOND confirmation: Williams %R must be oversold for a BUY, overbought for a SELL.
                # Trend pullbacks are exempt (williams_r.PULLBACK_EXEMPT): replayed, the gate kept the weaker ones.
                _wr_closed = df.iloc[:-1]
                # Williams %R no longer skips a chosen setup (2026-12-04).
                if False and williams_r.applies(entry_type):
                    _wr_ok, _wr_why = williams_r.verdict(
                        signal, _wr_closed["high"].tolist(), _wr_closed["low"].tolist(),
                        _wr_closed["close"].tolist(), price,
                    )
                else:
                    _wr_ok, _wr_why = True, "williams_pullback_exempt"
                if not _wr_ok:
                    if _williams_note.get(symbol) != _wr_why:
                        print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — WILLIAMS %R WAIT {signal} ({_wr_why})")
                        log_to_file(f"WILLIAMS WAIT {symbol} {signal} {entry_type} {_wr_why}")
                        _williams_note[symbol] = _wr_why
                    continue
                _williams_note[symbol] = ""
                _speed_on = speed_target.gates_off()  # SPEED button: range gate and H1+H4 structure are off
                # Pullback lane (2026-12-04): pullbacks, gold USD excepted, skip both gates in normal mode too.
                _lane_off = pullback_lane.skips_gates(symbol, entry_type, _speed_on)
                # Wait for the pullback: never buy the top or sell the bottom of the recent range.
                _rg_closed = df.iloc[:-1]
                _rg_atr = None if pd.isna(df["atr"].iloc[-2]) else float(df["atr"].iloc[-2])
                # MA lines are EMA 50/200 (2026-12-11): read 260 closed M1 bars, the bot's frame is only 100.
                _rg_ma = range_gate.long_closes(mt5, symbol, _rg_closed["close"].tolist())
                if _lane_off:
                    # Pullback lane / SPEED skip the full range gate, but never the location
                    # check (2026-12-08): buy low or under the MAs, sell high or over them.
                    _rg_ok, _rg_why = range_gate.location(
                        signal, _rg_closed["high"].tolist(), _rg_closed["low"].tolist(), price,
                        _rg_ma, _rg_atr,
                    )
                else:
                    _rg_ok, _rg_why = range_gate.verdict(
                        signal, _rg_closed["high"].tolist(), _rg_closed["low"].tolist(), price,
                        _rg_atr, closes=_rg_ma,
                    )
                if not _rg_ok:
                    if _range_note.get(symbol) != _rg_why:
                        print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — WAIT FOR PULLBACK {signal} ({_rg_why})")
                        log_to_file(f"RANGE WAIT {symbol} {signal} {entry_type} {_rg_why}")
                        _range_note[symbol] = _rg_why
                    continue
                _range_note[symbol] = ""
                # 50/100 MA TREND VETO (2026-12-01): never enter against the M15 trend. Veto only, fails open.
                if not crypto_mode.is_crypto(symbol):
                    try:
                        _tv_rates = mt5.copy_rates_from_pos(symbol, mt5.TIMEFRAME_M15, 1, 110)
                        _tv_close = [] if _tv_rates is None else [float(r["close"]) for r in _tv_rates]
                    except Exception:
                        _tv_close = []
                    _tv_ok, _tv_why = ma_cross.trend_veto(signal, _tv_close)
                    if not _tv_ok:
                        if _trend_note.get(symbol) != _tv_why:
                            print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — TREND VETO {signal} ({_tv_why})")
                            log_to_file(f"TREND VETO {symbol} {signal} {entry_type} {_tv_why}")
                            _trend_note[symbol] = _tv_why
                        continue
                    _trend_note[symbol] = ""
                # STRUCTURE SIDE was a skip (2026-12-04). A chosen forex setup is no longer
                # dropped because H1 and H4 are ranging. The level still sizes the lot when
                # structure agrees. It is never sent as a loss stop.
                _ss_stop = None
                if False and not crypto_mode.is_crypto(symbol) and not _lane_off:
                    _ss_ok, _ss_why = structure_side.live_verdict(mt5, symbol, signal)
                    if _ss_ok:
                        _ss_ok, _ss_info = structure_side.live_stop(mt5, symbol, signal, price)
                        if _ss_ok:
                            _ss_stop = _ss_info
                        else:
                            _ss_why = f"stop {_ss_info}"
                    if not _ss_ok:
                        if _structure_note.get(symbol) != _ss_why:
                            print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — STRUCTURE WAIT {signal} ({_ss_why})")
                            log_to_file(f"STRUCTURE WAIT {symbol} {signal} {entry_type} {_ss_why}")
                            _structure_note[symbol] = _ss_why
                        continue
                    _structure_note[symbol] = ""
                # FAST SETUP was a skip (2026-12-04). A chosen forex setup is not dropped
                # because the last hour has not moved enough. Crypto still has its own engine.
                if False and not crypto_mode.is_crypto(symbol) and not fast_window.is_fast_symbol(symbol):
                    _sg_ok, _sg_why = structure_gate.verdict(
                        signal, _rg_closed["high"].tolist(), _rg_closed["low"].tolist(),
                        _rg_closed["close"].tolist(),
                    )
                    if not _sg_ok:
                        if _struct_note.get(symbol) != _sg_why:
                            print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — FAST SETUP WAIT {signal} ({_sg_why})")
                            log_to_file(f"FAST SETUP WAIT {symbol} {signal} {entry_type} {_sg_why}")
                            _struct_note[symbol] = _sg_why
                        continue
                    _struct_note[symbol] = ""
                # GOLD FAST TARGET (2026-12-13): the 2-minute gold win had its take-profit 2.2 M1 ATR
                # away. Gold only sends when the target is within the saved reach, so it is moving fast
                # enough to pay in minutes. Study: gold_fast_tp_study_2026-12-13.md.
                # Part of GOLD SNIPE (2026-12-14): the gate runs only while the switch is ON.
                # SPEED (2026-12-14): the same gate runs while the SPEED switch is ON as well.
                if pip_target.is_gold(symbol) and (gold_snipe.is_on() or _speed_on):
                    _gr_info = mt5.symbol_info(symbol)
                    _gr_pips = speed_target.target_pips(_gr_info, symbol, config["lot"]) if _gr_info is not None else None
                    _gr_dist = pip_target.distance(_gr_info, symbol, _gr_pips) if _gr_pips else None
                    _gr_ok, _gr_why = gold_reach.verdict(_gr_dist, atr)
                    if not _gr_ok:
                        if _gold_reach_note.get(symbol) != _gr_why[:16]:
                            print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — GOLD SLOW WAIT {signal} ({_gr_why})")
                            log_to_file(f"GOLD SLOW WAIT {symbol} {signal} {entry_type} {_gr_why}")
                            _gold_reach_note[symbol] = _gr_why[:16]
                        continue
                    _gold_reach_note[symbol] = ""
                # EDGE (2026-12-01): a fill starts red by the spread. Send it only when the
                # spread is cheap against the 15-minute candle and the last closed bar has
                # already moved one spread our way. Replay: htf_setup_replay_2026-12-01.md.
                _edge_score = 0.0
                _favorable = False
                if not crypto_mode.is_crypto(symbol):
                    _be = mt5.symbol_info(symbol)
                    _be_spread = None if _be is None else float(_be.spread) * float(_be.point)
                    try:
                        _be_m15 = mt5.copy_rates_from_pos(symbol, mt5.TIMEFRAME_M15, 1, 20)
                    except Exception:
                        _be_m15 = None
                    _be_ok, _be_why, _edge_score = batch_edge.verdict(
                        signal,
                        _be_spread,
                        [] if _be_m15 is None else [float(r["high"]) for r in _be_m15],
                        [] if _be_m15 is None else [float(r["low"]) for r in _be_m15],
                        [] if _be_m15 is None else [float(r["close"]) for r in _be_m15],
                        [float(x) for x in _rg_closed["close"].tolist()],
                        [float(x) for x in _rg_closed["high"].tolist()],
                        [float(x) for x in _rg_closed["low"].tolist()],
                        datetime.utcnow().hour,
                    )
                    # EDGE is no longer a skip (2026-12-04). The score still marks a
                    # favorable setup. A chosen setup is not dropped for a wide spread.
                    if not _be_ok and _edge_note.get(symbol) != _be_why:
                        print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — EDGE NOTE {signal} ({_be_why}) — kept")
                        log_to_file(f"EDGE NOTE kept {symbol} {signal} {entry_type} {_be_why}")
                        _edge_note[symbol] = _be_why
                    _fav_ok, _fav_why = batch_edge.favor_ok(
                        signal,
                        _be_spread,
                        [] if _be_m15 is None else [float(r["high"]) for r in _be_m15],
                        [] if _be_m15 is None else [float(r["low"]) for r in _be_m15],
                        [] if _be_m15 is None else [float(r["close"]) for r in _be_m15],
                        [float(x) for x in _rg_closed["close"].tolist()],
                        [float(x) for x in _rg_closed["high"].tolist()],
                        [float(x) for x in _rg_closed["low"].tolist()],
                    )
                    # A chosen setup is favorable enough to send (2026-12-04).
                    # The old bar was skipping meter-backed trades for spread size.
                    if not _fav_ok and _edge_note.get(symbol) != _fav_why:
                        print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — FAVOR NOTE {signal} ({_fav_why}) — kept")
                        log_to_file(f"FAVOR NOTE kept {symbol} {signal} {entry_type} {_fav_why}")
                        _edge_note[symbol] = _fav_why
                    _favorable = True
                    _edge_note[symbol] = ""
                candle_dir, candle_pattern, candle_strength = get_candlestick_signal(df)
                if candle_dir == "LONG" and signal == "SELL":
                    print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — candle {candle_pattern} wanted BUY, Keltner side is SELL")
                elif candle_dir == "SHORT" and signal == "BUY":
                    print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — candle {candle_pattern} wanted SELL, Keltner side is BUY")
                elif candle_pattern and candle_pattern != "none":
                    entry_type = (entry_type + "|" + candle_pattern.lower())[:24]
                # CALCULATED LOT (2026-11-30): size this symbol so the winner bar is about 1.5 M1 ATR away,
                # inside the saved lot, the drawdown cap, the spread, the margin headroom and the broker max.
                _lot_margin = 0.0
                if small_account.SIZER_ENABLED and account is not None and not crypto_mode.is_crypto(symbol):
                    _sinfo = mt5.symbol_info(symbol)
                    _stick = mt5.symbol_info_tick(symbol)
                    if _sinfo is not None and _stick is not None and _stick.ask:
                        _smin = getattr(_sinfo, "volume_min", 0.01) or 0.01
                        _smargin = mt5.order_calc_margin(mt5.ORDER_TYPE_BUY, symbol, _smin, _stick.ask)
                        _spent = sum(float(q.get("margin") or 0.0) for q in pending)
                        _sroom = small_account.leg_margin_budget(
                            account.equity, account.margin + _spent, 1
                        ) / max(small_account.SIZER_MARGIN_SLOTS, 1)
                        _sized = small_account.sized_lot(
                            PROFILE["bar"], atr, _sinfo.trade_tick_size, _sinfo.trade_tick_value,
                            float(_sinfo.spread) * float(_sinfo.point), _smin,
                            getattr(_sinfo, "volume_step", 0.01), getattr(_sinfo, "volume_max", 0.0),
                            config["lot"], MAX_ADVERSE_USD, _smargin or 0.0, _sroom,
                            risk_dist=None if _ss_stop is None else _ss_stop["risk"],
                        )
                        if _sized is not None:
                            lot = _base_lot = _sized["lot"]
                            _lot_margin = (_smargin or 0.0) * lot / _smin
                            _sk = (lot, _sized["limit"])
                            if _size_note.get(symbol) != _sk:
                                _size_note[symbol] = _sk
                                _smsg = (
                                    f"{symbol} LOT {lot:.2f} for the ${PROFILE['bar']:.2f} bar "
                                    f"({_sized['dist_atr']:.1f} ATR away, held by {_sized['limit']}, "
                                    f"saved max {config['lot']})"
                                )
                                print(f"{datetime.now().strftime('%H:%M:%S')} | {_smsg}")
                                log_to_file(f"SIZED {_smsg}")
                if lot > _base_lot + 1e-9 and account is not None:
                    # A leveraged lot must still leave margin level at or above the floor with every leg open.
                    _lt = mt5.symbol_info_tick(symbol)
                    _lpx = None if _lt is None else (_lt.ask if signal == "BUY" else _lt.bid)
                    _lneed = None if _lpx is None else mt5.order_calc_margin(
                        mt5.ORDER_TYPE_BUY if signal == "BUY" else mt5.ORDER_TYPE_SELL, symbol, lot, _lpx)
                    _lbud = small_account.leg_margin_budget(account.equity, account.margin, max(BASKET_SIZE, MAX_OPEN_TRADES))
                    if _lneed is None or _lneed > _lbud:
                        if PROFILE["small"]:
                            print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — LEVERAGE skipped (lot {lot} needs ${(_lneed or 0):.2f} margin, budget ${_lbud:.2f})")
                            log_to_file(f"LEVERAGE skipped {symbol} {signal} lot {lot} margin budget")
                            continue
                        lot = _base_lot
                if _speed_on and not crypto_mode.is_crypto(symbol):
                    # SPEED button: the broker minimum lot, the size the $0.82 replay tested.
                    _spd_lot = speed_target.lot(mt5.symbol_info(symbol), lot, symbol)
                    if _spd_lot != lot:
                        lot = _base_lot = _spd_lot
                        _spt = mt5.symbol_info_tick(symbol)
                        _lot_margin = (mt5.order_calc_margin(mt5.ORDER_TYPE_BUY, symbol, lot, _spt.ask)
                                       if _spt is not None and _spt.ask else None) or 0.0
                if PROFILE["small"] and small_account.index_blocked(symbol, PROFILE["balance"]):
                    print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — INDEX skipped (balance ${PROFILE['balance']:.2f} is under ${small_account.INDEX_MIN_BALANCE:.0f})")
                    log_to_file(f"INDEX skipped {symbol} {signal} balance {PROFILE['balance']:.2f}")
                    continue
                if PROFILE["reach_filter"] and not crypto_mode.is_crypto(symbol) and not _speed_on:
                    # Small account: only entries whose bar is about one M1 ATR away and not eaten by the spread.
                    _rinfo = mt5.symbol_info(symbol)
                    _rdist = usd_to_price(symbol, lot, PROFILE["bar"])
                    _rspread = None if _rinfo is None else float(_rinfo.spread) * float(_rinfo.point)
                    _r_ok, _r_why = small_account.reach_ok(_rdist, atr, _rspread, PROFILE.get("reach_atr"))
                    if not _r_ok:
                        print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — REACH skipped ({_r_why}) for the ${PROFILE['bar']:.2f} bar")
                        log_to_file(f"REACH skipped {symbol} {signal} {_r_why}")
                        continue
                closed = df.iloc[-2]
                info = mt5.symbol_info(symbol)
                hermes_open = [
                    p for p in (mt5.positions_get() or [])
                    if int(p.magic) in {c["magic"] for c in SYMBOLS.values()}
                ]
                extreme = float(closed["high"] if signal == "SELL" else closed["low"])
                tagged = closed_bar_rejected(
                    signal,
                    float(closed["high"]),
                    float(closed["low"]),
                    float(closed["close"]),
                    float(closed["open"]),
                    float(closed["upper"]),
                    float(closed["lower"]),
                )
                if pullback_extreme is not None:
                    # The pullback bar already rejected the midline; it must hold that extreme.
                    extreme = pullback_extreme
                    tagged = True
                if _ss_stop is not None:
                    # Drawdown room is measured to the structure level, not the last M1 bar.
                    extreme = _ss_stop["stop"]
                atr_closed = closed["atr"] if "atr" in closed.index else None
                atr_value = None if atr_closed is None or pd.isna(atr_closed) else float(atr_closed)
                ok, why = placement_ok(
                    signal,
                    price,
                    extreme,
                    tagged,
                    None if info is None else info.trade_tick_size,
                    None if info is None else info.trade_tick_value,
                    lot,
                    atr_value,
                    [p.profit for p in hermes_open],
                    [(p.symbol, "BUY" if p.type == 0 else "SELL") for p in hermes_open]
                    + [(q["symbol"], q["signal"]) for q in pending],
                    symbol,
                    cap=MAX_ADVERSE_USD,
                    red_floor=(-MAX_ADVERSE_USD if BASKET_SIZE <= 1 else None),
                )
                if not ok:
                    print(
                        f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — RISKY PLACE skipped "
                        f"({why}). Drawdown stays near 0."
                    )
                    log_to_file(f"RISKY PLACE skipped {symbol} {signal} {why}")
                    continue
                # Learning brain and news/sentiment can only refuse an entry, never create one.
                brain_ok, brain_why = gbrain.entry_verdict(entry_type, symbol, signal)
                if not brain_ok:
                    print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — BRAIN VETO ({brain_why})")
                    log_to_file(f"BRAIN VETO {symbol} {signal} {entry_type} {brain_why}")
                    continue
                if not entry_type.startswith("pullback"):
                    _m15, _h1 = htf_trend.htf_for(mt5, symbol)
                    htf_ok, htf_why = htf_trend.htf_verdict(signal, _m15, _h1)
                    if not htf_ok:
                        print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — TREND VETO ({htf_why}, M15 {_m15}, H1 {_h1})")
                        log_to_file(f"TREND VETO {symbol} {signal} {entry_type} {htf_why} M15 {_m15} H1 {_h1}")
                        continue
                news_ok, news_why = news_gate.verdict(symbol, signal, news_gate.load_context())
                if not news_ok:
                    print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — NEWS VETO ({news_why})")
                    log_to_file(f"NEWS VETO {symbol} {signal} {news_why}")
                    continue
                cooldown = PROFILE.get("cooldown_s", ENTRY_COOLDOWN_S)
                if gold_snipe.blocks_entry(symbol):
                    continue  # GOLD ONLY (2026-12-11): Gold Snipe is ON, so no setup is queued on this symbol
                if is_spread_ok(symbol, config.get("max_spread", MAX_SPREAD)) and (datetime.now() - last_signal[symbol]).total_seconds() > cooldown:
                    # A 0.1 index fits this balance alone and then blocks every 0.05 forex trade.
                    # Leave at least $8 free so one forex slot can still be used.
                    if index_floor.is_index(symbol) and account is not None:
                        _tick = mt5.symbol_info_tick(symbol)
                        _px = None if _tick is None else (_tick.ask if signal == "BUY" else _tick.bid)
                        _need = None
                        if _px is not None:
                            _need = mt5.order_calc_margin(
                                mt5.ORDER_TYPE_BUY if signal == "BUY" else mt5.ORDER_TYPE_SELL,
                                symbol, lot, _px,
                            )
                        if _need is None or account.margin_free - _need < INDEX_MARGIN_RESERVE_USD:
                            print(f"{datetime.now().strftime('%H:%M:%S')} | {symbol} — index skipped, margin would block a 0.05 forex trade")
                            last_signal[symbol] = datetime.now()
                            continue
                    _open_now = len(mt5.positions_get() or [])
                    _wait = (
                        "crypto book, opens without waiting for forex"
                        if crypto_mode.is_crypto(symbol)
                        else (
                            f"individual seat, up to {MAX_OPEN_TRADES}" if _open_now and BASKET_SIZE > 1
                            else (f"held until {BASKET_SIZE} highly favorable open together" if BASKET_SIZE > 1
                                  else f"opens now, up to {MAX_OPEN_TRADES} at once")
                        )
                    )
                    print(
                        f"{datetime.now().strftime('%H:%M:%S')} | SETUP: {signal} on {symbol} | {entry_type} | "
                        f"Price ~{price:.5f} | {_wait}"
                    )
                    pending.append({
                        "symbol": symbol,
                        "signal": signal,
                        "entry_type": entry_type,
                        "lot": lot,
                        "margin": _lot_margin,
                        "magic": magic,
                        "atr": atr,
                        "price": price,
                        "upper": float(upper),
                        "lower": float(lower),
                        "upper_touches": upper_touches,
                        "lower_touches": lower_touches,
                        "candle_dir": candle_dir,
                        "candle_pattern": candle_pattern,
                        "tp_usd": None if crypto_bar is None else round(crypto_bar + 0.02, 2),
                        "edge_score": _edge_score,
                        "favorable": _favorable,
                    })
                    _forward_consider(
                        symbol, signal, entry_type, lot, info,
                        None if crypto_bar is None else round(crypto_bar + 0.02, 2),
                    )

        # Crypto still opens alone. Forex: a flat book waits for a highly favorable
        # basket. An open book can take individual highly favorable setups until the cap.
        try:
            trade_role.save(ROLE_FILE, _role_samples, [r["ticket"] for r in _role_book])
        except Exception as _rsave:
            log_to_file(f"ROLE save skipped: {_rsave}")
        if pending:
            crypto_pending = [c for c in pending if crypto_mode.is_crypto(c["symbol"])]
            forex_pending = [c for c in pending if not crypto_mode.is_crypto(c["symbol"])]
            if crypto_pending:
                open_basket(crypto_pending, account, targets, day_banked, need=1)
            if forex_pending:
                _open_pos = list(mt5.positions_get() or [])
                # INDEX FIRST (Commander, 2026-12-09): while the index market is open, a sendable
                # index setup takes the seat and forex waits for this scan. Gold and crypto stay.
                try:
                    _live_idx = set()
                    _bnow = max((getattr(mt5.symbol_info_tick(s), "time", 0) or 0) for s in SYMBOLS)
                    for _c in forex_pending:
                        if not index_first.is_index(_c["symbol"]):
                            continue
                        _it = mt5.symbol_info_tick(_c["symbol"])
                        _ii = mt5.symbol_info(_c["symbol"])
                        _allowed = _ii is not None and getattr(_ii, "trade_mode", 0) != mt5.SYMBOL_TRADE_MODE_DISABLED
                        if _it is not None and index_first.market_open(_it.time, _bnow, _allowed):
                            _live_idx.add(_c["symbol"])
                    _before = len(forex_pending)
                    forex_pending, _if_why = index_first.choose(
                        forex_pending, {p.symbol for p in _open_pos}, _live_idx,
                        is_crypto=crypto_mode.is_crypto,
                    )
                    if len(forex_pending) < _before:
                        print(f"{datetime.now().strftime('%H:%M:%S')} | INDEX FIRST: {_if_why}")
                        log_to_file(f"INDEX FIRST {_if_why}")
                except Exception as _iferr:
                    log_to_file(f"INDEX FIRST skipped: {_iferr}")
                if _pace > 1:
                    # QUOTA RANK (2026-12-07): in SPEED, the best setup is the one expected to bank
                    # the most dollars per minute at its capped lot. book_plan sorts by edge_score.
                    for _c in forex_pending:
                        try:
                            _qi = mt5.symbol_info(_c["symbol"])
                            _qd = pip_target.distance(_qi, _c["symbol"])
                            _ql = lot_cap.cap(_c["symbol"], _c["lot"], _qi.volume_step, _qi.volume_min) or 0.0
                            _qu = quota.usd_at_target(_ql, _qd, _qi.trade_tick_size, _qi.trade_tick_value)
                            _c["edge_score_raw"] = _c.get("edge_score", 0.0)
                            _c["edge_score"] = round(quota.usd_per_min(_qu, _qd, _c.get("atr")) * 100.0, 2)  # cents/min
                        except Exception as _rerr:
                            log_to_file(f"QUOTA RANK skipped {_c.get('symbol')}: {_rerr}")
                    log_to_file("QUOTA RANK cents/min: " + ", ".join(
                        f"{_c['symbol']} {_c.get('edge_score', 0):.2f}"
                        for _c in sorted(forex_pending, key=lambda x: x.get("edge_score", 0), reverse=True)[:6]
                    ))
                chosen, _book_why = book_plan.choose(
                    len(_open_pos), {p.symbol for p in _open_pos},
                    forex_pending, BASKET_SIZE, MAX_OPEN_TRADES, same_side_cap=12,
                )
                if chosen:
                    names = ", ".join(
                        f"{c['signal']} {c['symbol']} ({c.get('edge_score', 0):.1f})" for c in chosen
                    )
                    print(f"{datetime.now().strftime('%H:%M:%S')} | BOOK SEND {_book_why}: {names}")
                    log_to_file(f"BOOK SEND {_book_why}: {names}")
                    open_basket(chosen, account, targets, day_banked, need=len(chosen))
                else:
                    print(f"{datetime.now().strftime('%H:%M:%S')} | BOOK waits: {_book_why}")
                    log_to_file(f"BOOK waits {_book_why}")
                    if len(_open_pos) >= MAX_OPEN_TRADES and any(c.get("favorable") for c in forex_pending):
                        _seat = trade_role.seat_ticket(_role_book, max(MIN_WINNER_USD, trade_role.RUNNER_USD))
                        _spos = None if _seat is None else mt5.positions_get(ticket=_seat)
                        if _spos and _at_pip_target(_spos[0]) and close_position(
                            _spos[0].symbol, _spos[0].ticket, _spos[0].magic, "lagger_seat",
                        ):
                            _freed_slot = True
                            print(
                                f"{datetime.now().strftime('%H:%M:%S')} | LAGGER SEAT {_spos[0].symbol} "
                                f"ticket {_spos[0].ticket} banked to free a seat. A runner was not closed."
                            )
                            log_to_file(f"LAGGER SEAT {_spos[0].symbol} ticket {_spos[0].ticket}")
                            gbrain.record_trade({
                                "timestamp": datetime.now().isoformat(),
                                "symbol": _spos[0].symbol,
                                "direction": "LONG" if _spos[0].type == 0 else "SHORT",
                                "entry_type": entry_reasons.get(_spos[0].symbol, "keltner"),
                                "candle_pattern": entry_reasons.get(_spos[0].symbol, "none"),
                                "position": _spos[0].ticket,
                                "profit": _spos[0].profit,
                                "close_reason": "lagger_seat",
                            })
                        elif _seat is None:
                            print(
                                f"{datetime.now().strftime('%H:%M:%S')} | BOOK full. "
                                "Holding runners. No lagger is at 50 pips in profit, so nothing is closed to free a seat."
                            )
        
        # Idle fill is off while a batch is required. A single meter trade is how weak
        # setups used to get in. It stays available only when basket size is 1.
        try:
            _now_t = time.time()
            _all_pos = list(mt5.positions_get() or [])
            if _prev_npos is not None and len(_all_pos) > _prev_npos:
                _last_entry_t = _now_t
            elif _last_entry_t is None:
                _last_entry_t = _now_t   # first pass: start the 2-minute clock from launch
            _prev_npos = len(_all_pos)
            if _all_pos:
                _flat_since = None
            else:
                _flat_since = _now_t if _flat_since is None else _flat_since
            # 2-MINUTE PACE (2026-12-04): a new favorable setup can open while the last
            # trade is still open. The old seat cap no longer blocks this. Margin still does.
            _fill_due = (_flat_since is not None and pace.idle_due(_flat_since, _now_t, _pace)) or \
                pace.entry_due(_last_entry_t, _now_t, quota.entry_factor(_pace, _quota_banked), 0, 1)
            if BASKET_SIZE <= 1 and _fill_due and not pending and day_banked < DAILY_CEILING_USD:
                _mine_n = sum(1 for p in _all_pos if p.magic == speed_mode.SPEED["magic"])
                _old_max = speed_mode.SPEED["max_open"]
                speed_mode.SPEED["max_open"] = _mine_n + 1
                try:
                    _filled = speed_mode.cycle(mt5, SPEED_STATE, lambda m: (print(f"{datetime.now().strftime('%H:%M:%S')} | PACE FILL {m}"), log_to_file(f"PACE FILL {m}")))
                finally:
                    speed_mode.SPEED["max_open"] = _old_max
                if _filled:
                    _last_entry_t = _now_t
                    _prev_npos = len(mt5.positions_get() or [])
        except Exception as _idle_err:
            log_to_file(f"IDLE FILL skipped: {_idle_err}")
        # A close just freed a slot: look again quickly so the next setup fills it.
        time.sleep(pace.sleep_s(1 if _freed_slot else SCAN_INTERVAL_S, _pace))
        
    except KeyboardInterrupt:
        print("\nBot stopped by user.")
        break
    except Exception as e:
        print(f"Error: {e}")
        time.sleep(15)

mt5.shutdown()
print("Bot shutdown complete.")
