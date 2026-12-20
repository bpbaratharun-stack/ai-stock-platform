#!/usr/bin/env python3
"""swing_setups_backtest.py — five classic daily swing setups, each traded with its
OWN stop and target (a bracket), over the whole NSE panel.

    1. pullback  Moving-average pullback (trend continuation)
    2. retest    Breakout and retest (tight base / Darvas box)
    3. flag      Bull flag / pennant continuation
    4. fib       Fibonacci 38.2-61.8% retracement in a strong leg
    5. range     Support & resistance range bounce

    ./venv/Scripts/python.exe swing_setups_backtest.py                  # all five
    ./venv/Scripts/python.exe swing_setups_backtest.py --only flag fib  # a subset
    ./venv/Scripts/python.exe swing_setups_backtest.py --since 2018-01-01 --max-hold 40

The chart rules are discretionary, so each one is pinned down as a mechanical
rule below (the numbers are CLI-free constants on purpose: one honest pass, not a
parameter search). Read the RULES block before reading the results.

Honest by construction, same standard as strategy_backtest.py:
  - SIGNAL on a daily close; ENTRY at the NEXT session's OPEN (never the close
    you scanned on). Stop and target are fixed from the signal bar; R is measured
    from the real entry. A gap open beyond the stop or target cancels the trade.
  - EXITS are intraday against the fixed levels: low <= stop -> out at the stop
    (or at the open if it gaps through); high >= target -> out at the target.
    If one bar touches both, the STOP is assumed first (conservative).
  - TIME STOP after --max-hold sessions (default 30): out at that close.
  - Swing highs / lows are only used once CONFIRMED (5 bars later) - no peeking.
  - ONE open trade per stock per setup: no stacking the same move.
  - EDGE = trade return minus the average gate-passing stock's return over the
    same sessions from the same open (the market you would have had anyway).
  - Costs: 0.25% round trip deducted in the "net" figures.

Survivorship: panel.parquet holds currently-listed names, so absolute returns are
optimistic; the EDGE is roughly unbiased. NOT ADVICE.
"""
from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).parent
PANEL = HERE / "data" / "panel.parquet"
RS_CR = 1e7
ETF_RE = r"(?:BEES|ETF|IETF|LIQUID|GOLD|SILVER|NIFTY|SENSEX|GSEC|SDL|GILT|BOND|MAFANG)"
# Index funds the name filter above misses (seen in the live scan, Dec 2026:
# HDFCSML250, MOCAPITAL, ALPHA): symbols ending in an index size, and known fund names.
ETF_RE = (ETF_RE[:-1] + r"|\d{2,3}(?:\.NS)?$|SML\d|SMALLCAP|MID150|MIDCAP|^ALPHA(?:\.NS)?$|MOCAPITAL|MOMENTUM"
          r"|LOWVOL|MOVALUE|MON100|MONQ|CPSE|HNGSNG|PSUBNK|MASPTOP|ABSLPSE)")
# Real companies the name filter would wrongly drop (checked on the panel, Dec 2026).
NOT_FUNDS = {"NETWORK18", "BONDADA", "CHEMBOND", "CHEMBONDCH", "EUROBOND", "GOLDENTOBC",
             "GOLDIAM", "GOLDTECH", "JETFREIGHT", "PNBGILTS", "SHANTIGOLD", "SILVERTUC", "SKYGOLD"}


def drop_funds(df: pd.DataFrame) -> pd.DataFrame:
    """Remove ETFs / index funds by name, keeping the known real companies."""
    sym = df["symbol"].astype(str)
    fund = sym.str.contains(ETF_RE, na=False) & ~sym.str.replace(r"\.(NS|BO)$", "", regex=True).isin(NOT_FUNDS)
    return df[~fund]

COST_PCT = 0.25        # round-trip brokerage + STT + slippage, % of position
PIVOT_K = 5            # a swing high/low = highest/lowest bar of 5 either side
BUF = 0.005            # 0.5% buffer under a stop level

SETUPS = ("pullback", "retest", "flag", "fib", "range")
NAMES = {
    "pullback": "1. Moving-average pullback",
    "retest": "2. Breakout and retest",
    "flag": "3. Bull flag / pennant",
    "fib": "4. Fibonacci retracement",
    "range": "5. Range bounce",
}
RULES = {
    "pullback": [
        "Trend : last confirmed swing high > the one before AND swing low > the one before;",
        "        close > rising 50-EMA, 20-EMA > 50-EMA and rising.",
        "Dip   : in the last 5 bars the low tagged the 20-EMA (within 1%) or the 50-EMA,",
        "        on light volume (avg of those bars < 50-day avg), close stayed >= 97% of 50-EMA.",
        "Entry : first green candle that CLOSES above the prior day's high -> next open.",
        "Stop  : lowest low of the last 5 bars - 0.5%.",
        "Target: prior swing high or 2R, whichever is closer.",
    ],
    "retest": [
        "Base  : 20 bars under resistance R = their highest high, depth <= 15%,",
        "        volume drying (last 10 bars avg < first 10 bars avg).",
        "Break : close > R on volume >= 1.5x the 50-day avg.",
        "Retest: within 10 bars, low comes back to R (+-2%) and the bar closes green above",
        "        R with its close in the top half of its range (rejection). Cancelled if any",
        "        close < 97% of R first.",
        "Stop  : lowest low since the breakout - 0.5% (back inside the range).",
        "Target: measured move = R + base height.",
    ],
    "flag": [
        "Pole  : >= 15% rise in <= 10 bars to a 15-bar high, pole volume >= 1.3x 50-day avg.",
        "Flag  : 3-12 bars after the top, holds above 50% of the pole, lighter volume than",
        "        the pole, upper trendline (least-squares on the flag highs) flat or falling.",
        "Entry : close above that trendline and above yesterday's high, volume > 50-day avg.",
        "Stop  : flag low - 0.5%.",
        "Target: pole length added to the breakout close, or 2R if closer.",
    ],
    "fib": [
        "Leg   : confirmed swing low -> next confirmed swing high, >= 20% in <= 60 bars,",
        "        high above the 200-SMA.",
        "Entry : after the high is confirmed and before a new high, a bullish rejection",
        "        candle (green, close in top half, lower wick >= body) whose low is inside",
        "        the 38.2-61.8% zone and close above 61.8%. One trade per leg.",
        "Stop  : 78.6% retracement - 0.5%.",
        "Target: half at the prior swing high, rest at the 1.272 extension; stop moves to",
        "        breakeven after the first half. 'confluence' row = 50-EMA inside the zone.",
    ],
    "range": [
        "Range : last 60 bars, support S = lowest low, resistance R = highest high, width",
        "        8-30%, >= 2 confirmed pivot touches within 2% of BOTH S and R, 50-SMA flat",
        "        (moved < 3% over 20 bars).",
        "Entry : low within 2% of S, RSI(14) <= 40 in the last 3 bars, and a hammer or",
        "        bullish engulfing candle that closes >= S.",
        "Stop  : 1% below support (or below the candle low if it undercut S).",
        "Target: half at the range midpoint, rest at R; stop to breakeven after the first half.",
    ],
}


# ----------------------------------------------------------------- indicators

def _rsi(c: np.ndarray, n: int = 14) -> np.ndarray:
    s = pd.Series(c)
    d = s.diff()
    au = d.clip(lower=0).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    ad = (-d).clip(lower=0).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    return (100 - 100 / (1 + au / ad.replace(0, np.nan))).to_numpy()


def _ema(c: np.ndarray, n: int) -> np.ndarray:
    return pd.Series(c).ewm(span=n, adjust=False, min_periods=n).mean().to_numpy()


def _roll(a: np.ndarray, n: int, fn: str, shift: int = 0, minp: int | None = None) -> np.ndarray:
    s = pd.Series(a)
    if shift:
        s = s.shift(shift)
    return getattr(s.rolling(n, min_periods=minp or n), fn)().to_numpy()


def pivots(h: np.ndarray, l: np.ndarray, k: int = PIVOT_K):
    """Pivot highs/lows (strict centre of a 2k+1 window). Returns the pivot bar
    indices; a pivot at t is only KNOWN at t+k."""
    n = len(h)
    if n < 2 * k + 1:
        return np.array([], int), np.array([], int)
    hm = pd.Series(h).rolling(2 * k + 1, center=True).max().to_numpy()
    lm = pd.Series(l).rolling(2 * k + 1, center=True).min().to_numpy()
    ph = np.flatnonzero(h == hm)
    pl = np.flatnonzero(l == lm)
    # collapse equal-high plateaus to their first bar
    ph = ph[np.r_[True, np.diff(ph) > 1]] if len(ph) else ph
    pl = pl[np.r_[True, np.diff(pl) > 1]] if len(pl) else pl
    return ph, pl


def last_known(piv: np.ndarray, vals: np.ndarray, n: int, k: int = PIVOT_K, back: int = 0):
    """For every bar i: index and value of the `back`-th most recent pivot that is
    confirmed by bar i (pivot t confirmed at t+k). NaN / -1 where none."""
    idx = np.full(n, -1)
    if len(piv) > back:
        conf = piv + k
        src = piv[: len(piv) - back] if back else piv
        at = conf[back:]
        ok = at < n
        idx[at[ok]] = src[ok]
        idx = pd.Series(np.where(idx >= 0, idx, np.nan)).ffill().fillna(-1).to_numpy().astype(int)
    val = np.where(idx >= 0, vals[np.clip(idx, 0, None)], np.nan)
    return idx, val


# ---------------------------------------------------------------- exit engine

def simulate(o, h, l, c, i, stop, legs, max_hold, breakeven, allow_open=False):
    """Trade a signal at bar i: enter at o[i+1]; legs = [(fraction, target), ...]
    ascending. Returns dict or None (unresolved / cancelled). With allow_open
    (the live forward test) an unresolved trade comes back as outcome 'open'
    (or 'pending' before its entry bar exists) and a gap through a level as
    'cancelled', instead of None."""
    N = len(c)
    e = i + 1
    if e >= N:
        return dict(outcome="pending", entry_i=None, exit_i=None, stop=stop) if allow_open else None
    entry = o[e]
    if not (np.isfinite(entry) and np.isfinite(stop)) or entry <= stop or entry >= legs[0][1]:
        return (dict(outcome="cancelled", entry_i=e, exit_i=e, entry=entry, stop=stop)
                if allow_open else None)                        # gapped through a level
    risk = entry - stop
    remaining = list(legs)
    filled = []                                                # (fraction, price)
    st = stop
    outcome = None
    last = e + max_hold - 1
    if last > N - 1:
        last = None                                            # may run out of data
    k = e
    while remaining:
        if k > N - 1:                                          # unresolved at the data end
            if not allow_open:
                return None
            done = sum(f for f, _ in filled)
            real = sum(f * (p / entry - 1) for f, p in filled) * 100
            return dict(entry_i=e, exit_i=None, entry=entry, stop=stop, stop_now=st,
                        legs_left=remaining, filled_frac=done, realized_part=real,
                        risk_pct=risk / entry * 100, days=N - e, outcome="open")
        if k > e and o[k] <= st:                               # gap through the stop
            filled += [(f, o[k]) for f, _ in remaining]
            remaining, outcome = [], "stop"
            break
        if l[k] <= st:                                         # stop first if both touch
            filled += [(f, st) for f, _ in remaining]
            remaining, outcome = [], "stop"
            break
        hit_any = False
        while remaining and h[k] >= remaining[0][1]:
            f, t = remaining.pop(0)
            px = o[k] if (k > e and o[k] >= t) else t
            filled.append((f, px))
            hit_any = True
        if not remaining:
            outcome = "target"
            break
        if hit_any and breakeven:
            st = max(st, entry)
        if last is not None and k >= last:
            filled += [(f, c[k]) for f, _ in remaining]
            remaining, outcome = [], "time"
            break
        k += 1
    if outcome == "stop" and len(filled) > 1 and filled[0][1] > entry and st >= entry:
        outcome = "partial"                                    # T1 then breakeven stop
    px = sum(f * p for f, p in filled) / sum(f for f, _ in filled)
    return dict(entry_i=e, exit_i=k, entry=entry, stop=stop, exit=px,
                ret=(px / entry - 1) * 100, R=(px - entry) / risk,
                risk_pct=risk / entry * 100, days=k - e + 1, outcome=outcome)


# ------------------------------------------------------------------- detectors
# Each returns a list of (signal_bar, stop, legs, extra_dict). The caller trades
# them in order, skipping any that start while a trade in that stock is open.

def det_pullback(a):
    c, h, l, o, v = a["c"], a["h"], a["l"], a["o"], a["v"]
    n = len(c)
    e20, e50, va = a["ema20"], a["ema50"], a["volavg50"]
    shi, shv = a["sh_i"], a["sh_v"]
    trend = ((a["sh_v"] > a["sh2_v"]) & (a["sl_v"] > a["sl2_v"])
             & (c > e50) & (e20 > e50)
             & (e20 > np.roll(e20, 5)) & (e50 > np.roll(e50, 5)))
    touch = (l <= e20 * 1.01) | (l <= e50 * 1.01)
    touch5 = _roll(touch.astype(float), 5, "max", shift=1) > 0
    vol5 = _roll(v, 5, "mean", shift=1)
    low5 = _roll(l, 5, "min", shift=0)                          # includes today
    held = _roll(c / e50, 5, "min", shift=1) >= 0.97
    trig = (c > o) & (c > np.r_[np.nan, h[:-1]])
    prev_not = ~np.r_[False, trig[:-1]]                         # FIRST such candle
    sig = trend & touch5 & (vol5 < va) & held & trig & prev_not & a["uni"]
    sig[:60] = False
    out = []
    for i in np.flatnonzero(sig):
        stop = low5[i] * (1 - BUF)
        if not (shv[i] > c[i]):
            tgt = np.inf                                        # no overhead swing high -> 2R
        else:
            tgt = shv[i]
        out.append((i, stop, None, dict(swing_target=tgt)))     # legs resolved at entry
    return out


def det_retest(a):
    c, h, l, o, v = a["c"], a["h"], a["l"], a["o"], a["v"]
    n = len(c)
    R = _roll(h, 20, "max", shift=1)
    L = _roll(l, 20, "min", shift=1)
    v_first = _roll(v, 10, "mean", shift=11)
    v_last = _roll(v, 10, "mean", shift=1)
    brk = ((c > R) & ((R - L) / R <= 0.15) & (v_last < v_first)
           & (v >= 1.5 * a["volavg50"]) & a["uni"])
    brk[:60] = False
    out = []
    busy_until = -1
    for b in np.flatnonzero(brk):
        if b <= busy_until:
            continue
        r, base_low = R[b], L[b]
        for t in range(b + 1, min(b + 11, n)):
            if c[t] < r * 0.97:
                break                                           # failed breakout
            rng = h[t] - l[t]
            if (abs(l[t] / r - 1) <= 0.02 and c[t] > o[t] and c[t] > r
                    and rng > 0 and (c[t] - l[t]) >= 0.5 * rng):
                stop = l[b + 1:t + 1].min() * (1 - BUF)
                out.append((t, stop, [(1.0, r + (r - base_low))], dict(level=r)))
                busy_until = t
                break
    return out


def det_flag(a):
    c, h, l, o, v = a["c"], a["h"], a["l"], a["o"], a["v"]
    n = len(c)
    va = a["volavg50"]
    # top = bar of the highest high in the 15 bars before today (most recent if tied)
    top_off = np.full(n, np.nan)                                # bars back from i-1 to the top
    if n > 16:
        win = np.lib.stride_tricks.sliding_window_view(h, 15)  # win[j] = h[j..j+14]
        top_off[15:] = np.argmax(win[:-1, ::-1], axis=1)        # window ending at i-1
    out = []
    prev_c_h = np.r_[np.nan, h[:-1]]
    cand = (c > prev_c_h) & (v > va) & a["uni"]
    cand[:60] = False
    for i in np.flatnonzero(cand):
        if not np.isfinite(top_off[i]):
            continue
        top = int(i - 1 - top_off[i])
        L = i - 1 - top                                         # flag length in bars
        if L < 3 or L > 12 or top < 11:
            continue
        p0 = top - 10 + int(np.argmin(l[top - 10:top + 1]))     # pole start = lowest low before
        if p0 >= top:
            continue
        pole_lo, pole_hi = l[p0], h[top]
        if pole_hi / pole_lo - 1 < 0.15:
            continue
        pv = v[p0:top + 1].mean()
        if not (pv >= 1.3 * va[top]):
            continue
        fl = slice(top + 1, i)
        flag_lo = l[fl].min()
        if flag_lo < pole_hi - 0.5 * (pole_hi - pole_lo):
            continue
        if not (v[fl].mean() < pv):
            continue
        xs = np.arange(top, i)                                  # trendline through top + flag highs
        slope, icpt = np.polyfit(xs, h[top:i], 1)
        if slope > 0:
            continue
        line_today = slope * i + icpt
        if not (c[i] > line_today):
            continue
        stop = flag_lo * (1 - BUF)
        out.append((i, stop, None, dict(pole=pole_hi - pole_lo, brk=c[i])))
    return out


def det_fib(a):
    c, h, l, o = a["c"], a["h"], a["l"], a["o"]
    n = len(c)
    ph, pl = a["ph"], a["pl"]
    out = []
    for hi in ph:                                               # each swing high
        lows_before = pl[pl < hi]
        if not len(lows_before):
            continue
        lo = lows_before[-1]                                    # the swing low that started the leg
        if hi - lo > 60:
            continue
        SL, SH = l[lo], h[hi]
        if not (SH / SL - 1 >= 0.20) or not (SH > a["sma200"][hi]):
            continue
        leg = SH - SL
        z_top, z_bot = SH - 0.382 * leg, SH - 0.618 * leg
        f786 = SH - 0.786 * leg
        for t in range(hi + PIVOT_K, min(hi + PIVOT_K + 60, n)):  # from confirmation on
            if h[t] > SH or l[t] < f786:
                break                                           # new high or leg broken
            body = c[t] - o[t]
            rng = h[t] - l[t]
            if (body > 0 and rng > 0 and (c[t] - l[t]) >= 0.5 * rng
                    and (min(o[t], c[t]) - l[t]) >= body
                    and z_bot <= l[t] <= z_top and c[t] > z_bot and a["uni"][t]):
                conf = bool(z_bot <= a["ema50"][t] <= z_top)
                legs = [(0.5, SH), (0.5, SL + 1.272 * leg)]
                out.append((t, f786 * (1 - BUF), legs, dict(confluence=conf)))
                break
    return out


def det_range(a):
    c, h, l, o = a["c"], a["h"], a["l"], a["o"]
    n = len(c)
    S = _roll(l, 60, "min", shift=1)
    R = _roll(h, 60, "max", shift=1)
    width = R / S - 1
    flat = np.abs(a["sma50"] / np.r_[np.full(20, np.nan), a["sma50"][:-20]] - 1) < 0.03
    rsi_lo = _roll(a["rsi"], 3, "min") <= 40
    po, pc = np.r_[np.nan, o[:-1]], np.r_[np.nan, c[:-1]]
    body = np.abs(c - o)
    lower_wick = np.minimum(o, c) - l
    rng = h - l
    hammer = (lower_wick >= 2 * body) & ((c - l) >= 0.66 * rng) & (rng > 0)
    engulf = (pc < po) & (c > o) & (o <= pc) & (c >= po)
    cand = ((l <= S * 1.02) & (c >= S) & (width >= 0.08) & (width <= 0.30)
            & flat & rsi_lo & (hammer | engulf) & a["uni"])
    cand[:80] = False
    ph, pl = a["ph"], a["pl"]
    out = []
    for i in np.flatnonzero(cand):
        lo_win, hi_win = i - 60, i - PIVOT_K                    # pivots confirmed by bar i
        hs = ph[(ph >= lo_win) & (ph < hi_win)]
        ls = pl[(pl >= lo_win) & (pl < hi_win)]
        if (h[hs] >= R[i] * 0.98).sum() < 2 or (l[ls] <= S[i] * 1.02).sum() < 2:
            continue
        stop = min(S[i], l[i]) * 0.99
        mid = (S[i] + R[i]) / 2
        out.append((i, stop, [(0.5, mid), (0.5, R[i])], dict()))
    return out


DETECTORS = dict(pullback=det_pullback, retest=det_retest, flag=det_flag,
                 fib=det_fib, range=det_range)


# ------------------------------------------------------------------------ run

def resolve_legs(name, stop, legs, extra, entry):
    """Targets capped at 2R depend on the real entry (next open), so the pullback
    and flag detectors leave legs=None and they are fixed here."""
    if legs is not None:
        return legs
    two_r = entry + 2 * (entry - stop)
    cap = extra["brk"] + extra["pole"] if name == "flag" else extra.get("swing_target", np.inf)
    return [(1.0, min(cap, two_r))]


BREAKEVEN = ("fib", "range")       # setups that bank half at T1 and move the stop to entry


def symbol_arrays(g: pd.DataFrame, cfg) -> dict:
    c = g["close"].to_numpy(float)
    h = g["high"].to_numpy(float)
    l = g["low"].to_numpy(float)
    a = dict(c=c, h=h, l=l, o=g["open"].to_numpy(float), v=g["volume"].to_numpy(float))
    a["ema20"], a["ema50"] = _ema(c, 20), _ema(c, 50)
    a["sma50"], a["sma200"] = _roll(c, 50, "mean"), _roll(c, 200, "mean")
    a["volavg50"] = _roll(a["v"], 50, "mean", shift=1, minp=20)
    a["rsi"] = _rsi(c)
    medt = _roll(g["turnover"].to_numpy(float), 20, "median", minp=10)
    a["uni"] = ((c >= cfg.min_price) & (medt >= cfg.min_turnover_cr * RS_CR)
                & np.isfinite(a["sma200"]))
    ph, pl = pivots(h, l)
    a["ph"], a["pl"] = ph, pl
    n = len(c)
    a["sh_i"], a["sh_v"] = last_known(ph, h, n)
    _, a["sh2_v"] = last_known(ph, h, n, back=1)
    _, a["sl_v"] = last_known(pl, l, n)
    _, a["sl2_v"] = last_known(pl, l, n, back=1)
    return a


def run(cfg):
    print(f"Loading {PANEL.name} ...")
    df = pd.read_parquet(PANEL, columns=["date", "symbol", "open", "high", "low",
                                         "close", "volume", "turnover"])
    df = drop_funds(df)
    df = df.dropna(subset=["open", "high", "low", "close"])
    df = df.sort_values(["symbol", "date"]).reset_index(drop=True)
    print(f"  {len(df):,} rows, {df['symbol'].nunique():,} stocks, "
          f"{df['date'].min().date()} -> {df['date'].max().date()}")

    # Universe benchmark: mean return of gate-passing stocks from next open to +h close.
    g = df.groupby("symbol", observed=True)
    df["_entry"] = g["open"].shift(-1)
    medt = g["turnover"].transform(lambda s: s.rolling(20, min_periods=10).median())
    sma200 = g["close"].transform(lambda s: s.rolling(200, min_periods=200).mean())
    uni = (df["close"] >= cfg.min_price) & (medt >= cfg.min_turnover_cr * RS_CR) & sma200.notna()
    bench = {}
    for hd in range(1, cfg.max_hold + 1):
        r = (g["close"].shift(-hd) / df["_entry"] - 1) * 100
        bench[hd] = r[uni].groupby(df.loc[uni, "date"]).mean()

    since = pd.Timestamp(cfg.since) if cfg.since else None
    trades = []
    nsym = df["symbol"].nunique()
    for k, (sym, gs) in enumerate(df.groupby("symbol", observed=True, sort=False)):
        if len(gs) < 260:
            continue
        if k % 250 == 0:
            print(f"  scanning {k:,}/{nsym:,} ...", flush=True)
        a = symbol_arrays(gs, cfg)
        dates = gs["date"].to_numpy()
        for name in cfg.only:
            busy = -1
            for i, stop, legs, extra in DETECTORS[name](a):
                if i <= busy or (since is not None and dates[i] < since):
                    continue
                if i + 1 >= len(a["c"]):
                    continue
                legs = resolve_legs(name, stop, legs, extra, a["o"][i + 1])
                t = simulate(a["o"], a["h"], a["l"], a["c"], i, stop, legs, cfg.max_hold,
                             name in BREAKEVEN)
                if t is None:
                    continue
                busy = t["exit_i"]
                t.update(setup=name, symbol=sym, date=pd.Timestamp(dates[i]),
                         confluence=extra.get("confluence"))
                trades.append(t)
    if not trades:
        print("No trades.")
        return pd.DataFrame()
    tr = pd.DataFrame(trades)
    tr["bench"] = [bench[int(min(d, cfg.max_hold))].get(dt, np.nan)
                   for d, dt in zip(tr["days"], tr["date"])]
    tr["week"] = tr["date"].dt.to_period("W-FRI")
    return tr


# --------------------------------------------------------------------- report

def stats(t: pd.DataFrame) -> dict:
    wk = t.dropna(subset=["bench"]).groupby("week").agg(ret=("ret", "mean"), bench=("bench", "mean"))
    win, loss = t.loc[t["ret"] > 0, "ret"].sum(), -t.loc[t["ret"] <= 0, "ret"].sum()
    netr = t["ret"] - COST_PCT
    return dict(
        trades=len(t), weeks=len(wk), per_yr=len(t) / max(t["date"].dt.year.nunique(), 1),
        win=(t["ret"] > 0).mean() * 100, avgR=t["R"].mean(), medR=t["R"].median(),
        netR=(netr / t["risk_pct"]).mean(), avg=t["ret"].mean(), net=netr.mean(),
        wk_avg=wk["ret"].mean(), univ=wk["bench"].mean(), edge=(wk["ret"] - wk["bench"]).mean(),
        t=((wk["ret"] - wk["bench"]).mean() / ((wk["ret"] - wk["bench"]).std() / np.sqrt(len(wk)))
           if len(wk) > 2 else np.nan),
        pf=win / loss if loss > 0 else np.inf, days=t["days"].mean(), risk=t["risk_pct"].median(),
        tgt=(t["outcome"] == "target").mean() * 100, part=(t["outcome"] == "partial").mean() * 100,
        stp=(t["outcome"] == "stop").mean() * 100, tim=(t["outcome"] == "time").mean() * 100,
        worst=t["ret"].min(),
    )


def verdict(s):
    if s["trades"] < 30:
        return "too few trades to judge"
    if s["netR"] > 0.15 and s["edge"] > 0.5 and s["t"] >= 2:
        return "EDGE"
    if s["netR"] > 0.0 and s["edge"] > 0.0:
        return "marginal"
    return "no edge"


def report(tr: pd.DataFrame, cfg):
    amt = cfg.amount
    print(f"\n{'=' * 100}\nFIVE SWING SETUPS — bracket exits, entry next open, max hold "
          f"{cfg.max_hold} sessions, Rs {amt:,.0f} per trade\n{'=' * 100}")
    hdr = (f"  {'setup':<28}{'trades':>7}{'/yr':>6}{'win%':>6}{'avgR':>7}{'netR':>7}{'avg%':>7}"
           f"{'net%':>7}{'univ%':>7}{'EDGE%':>7}{'PF':>6}{'days':>6}{'risk%':>6}"
           f"{'t':>5}{'tgt%':>6}{'T1+BE%':>7}{'stop%':>6}{'time%':>6}  verdict")
    print(hdr)
    rows = []
    for name in cfg.only:
        t = tr[tr["setup"] == name]
        groups = [(NAMES[name], t)]
        if name == "fib":
            groups.append(("   with 50-EMA confluence", t[t["confluence"] == True]))  # noqa: E712
        for lab, tt in groups:
            if tt.empty:
                print(f"  {lab:<28}  no trades")
                continue
            s = stats(tt)
            rows.append(dict(setup=lab.strip(), **s, verdict=verdict(s)))
            print(f"  {lab:<28}{s['trades']:>7,}{s['per_yr']:>6.0f}{s['win']:>5.0f}%{s['avgR']:>+7.2f}"
                  f"{s['netR']:>+7.2f}{s['avg']:>+7.2f}{s['net']:>+7.2f}{s['univ']:>+7.2f}{s['edge']:>+7.2f}"
                  f"{s['pf']:>6.2f}{s['days']:>6.1f}{s['risk']:>6.1f}{s['t']:>5.1f}{s['tgt']:>5.0f}%{s['part']:>6.0f}%"
                  f"{s['stp']:>5.0f}%{s['tim']:>5.0f}%  {verdict(s)}")
    print("\n  avgR  = mean result in R (1R = entry minus stop): the sizing-neutral number. netR after costs.")
    print(f"  avg%  = mean trade return; net% after {COST_PCT}% round-trip costs; Rs per trade = Rs {amt:,.0f} x net%.")
    print("  univ% = average gate-passing stock over the SAME sessions from the same open; EDGE = avg - univ")
    print("          (week-clustered, so a crowded week counts once). PF = gross wins / gross losses.")
    print("  tgt% / T1+BE% / stop% / time% = how trades ended (full target / first half then breakeven /")
    print("          stopped / time stop).")

    print(f"\n  --- by year: trades and avg R (net) ---")
    tr = tr.assign(year=tr["date"].dt.year, netR=(tr["ret"] - COST_PCT) / tr["risk_pct"])
    piv = tr.pivot_table(index="year", columns="setup", values="netR", aggfunc=["count", "mean"])
    cols = [s for s in cfg.only if s in tr["setup"].unique()]
    print("  year " + "".join(f"{s:>18}" for s in cols))
    for y in piv.index:
        cells = []
        for s in cols:
            n = piv[("count", s)].get(y, np.nan)
            m = piv[("mean", s)].get(y, np.nan)
            cells.append(f"{int(n) if n == n else 0:>7} {m:>+7.2f}R " if n == n else f"{'-':>17} ")
        print(f"  {y} " + "".join(cells))
    print("\n  Before taxes; survivorship-optimistic in absolute terms. NOT advice.")
    return pd.DataFrame(rows)


def main():
    p = argparse.ArgumentParser(description="Backtest five discretionary swing setups as mechanical rules.")
    p.add_argument("--only", nargs="+", choices=SETUPS, default=list(SETUPS))
    p.add_argument("--max-hold", type=int, default=30, help="Time stop in sessions (default 30).")
    p.add_argument("--since", type=str, default=None, help="Only signals on/after this date.")
    p.add_argument("--amount", type=float, default=50000)
    p.add_argument("--min-price", type=float, default=30.0)
    p.add_argument("--min-turnover-cr", type=float, default=2.0)
    p.add_argument("--panel", type=str, default=None, help="Path to a panel parquet (default data/panel.parquet).")
    p.add_argument("--out", type=str, default=str(HERE / "data" / "swing_setups"),
                   help="Folder for trades.csv and summary.csv.")
    p.add_argument("--rules", action="store_true", help="Print the mechanical rules and exit.")
    cfg = p.parse_args()
    if cfg.rules:
        for s in SETUPS:
            print(f"\n{NAMES[s]}")
            for line in RULES[s]:
                print(f"  {line}")
        return
    global PANEL
    if cfg.panel:
        PANEL = Path(cfg.panel)
    tr = run(cfg)
    if tr.empty:
        return
    summary = report(tr, cfg)
    out = Path(cfg.out)
    out.mkdir(parents=True, exist_ok=True)
    tr.drop(columns=["week"]).to_csv(out / "trades.csv", index=False)
    summary.to_csv(out / "summary.csv", index=False)
    print(f"\n  wrote {out / 'trades.csv'} ({len(tr):,} trades) and {out / 'summary.csv'}")


if __name__ == "__main__":
    main()
