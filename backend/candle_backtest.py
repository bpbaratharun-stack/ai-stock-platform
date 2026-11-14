#!/usr/bin/env python3
"""candle_backtest.py — does the CANDLE pay? (bullish marubozu, strong close)

Looking at the 20 stocks up 15%+ in the week to 2026-11-13, the daily candles
of their best session were strikingly uniform, and nothing like the week's worst
stocks:

    body >= 70% of the day's range   65% of winners vs   0% of losers (22% mkt)
    closed in the top 25% of the day 70%            vs  20%           (40% mkt)
    tiny upper wick (<10%)           30%            vs   5%           (17% mkt)
    every session of the week up     50%            vs   0%           ( 9% mkt)

The CHART BEFORE the move said nothing at all: 95% of winners were below their
20-day high, same as the market's 94%, and they came from WIDER prior ranges
than average (tight 20-day range: 15% of winners vs 32% of the market) — the
opposite of a coiled base.

So the pattern is real but descriptive. This script asks the only question that
matters: buy the candle at the NEXT session's open and does it beat the market?

  - SIGNAL on a completed daily bar; only the FIRST day of a run counts, so one
    move is not counted five times.
  - ENTRY at the next session's OPEN, never the signal close.
  - BENCHMARK: the same-horizon next-open return of every liquid stock that day.
  - CLUSTERED by week, so correlated same-week signals do not inflate confidence.

Result across 2022-2026 (67k signals): no edge at any horizon, and tightening
the volume filter makes it worse. See the module docstring of
volume_thrust_backtest.py for the weekly version of the same null result.

    ./venv/Scripts/python.exe candle_backtest.py

Survivorship: currently-listed names only; the EDGE is roughly unbiased. NOT ADVICE.
"""
from __future__ import annotations

import argparse

import numpy as np
import pandas as pd

from strategy_scan import PANEL, ETF_RE, RS_CR

HORIZONS = (5, 20, 60)          # trading days held


def prepare(cfg) -> pd.DataFrame:
    print(f"Loading {PANEL.name} ...")
    df = pd.read_parquet(PANEL, columns=["date", "symbol", "open", "high", "low",
                                         "close", "volume", "turnover"])
    df = df[~df["symbol"].str.contains(ETF_RE, na=False)]
    df = df.sort_values(["symbol", "date"]).reset_index(drop=True)
    g = df.groupby("symbol", observed=True)

    df["day_ret"] = (df["close"] / g["close"].shift(1) - 1) * 100
    rng = (df["high"] - df["low"]).replace(0, np.nan)
    df["body"] = (df["close"] - df["open"]).abs() / rng          # 1.0 = no wicks at all
    df["cid"] = ((df["close"] - df["low"]) / rng).clip(0, 1)     # where it closed in the day
    df["upper_wick"] = (df["high"] - df[["close", "open"]].max(axis=1)) / rng
    df["volx"] = df["volume"] / g["volume"].transform(
        lambda s: s.shift(1).rolling(50, min_periods=20).mean())
    df["adtv"] = g["turnover"].transform(lambda s: s.rolling(20, min_periods=10).median()) / RS_CR
    df["n"] = g.cumcount() + 1
    df["entry"] = g["open"].shift(-1)
    for h in HORIZONS:
        df[f"r{h}"] = (g["close"].shift(-h) / df["entry"] - 1) * 100
    df["universe"] = ((df["close"] >= cfg.min_price) & (df["adtv"] >= cfg.min_turnover_cr)
                      & (df["n"] >= 200))
    df["week"] = df["date"].dt.to_period("W-FRI")
    print(f"  {df['symbol'].nunique():,} symbols, {df['date'].min().date()} -> {df['date'].max().date()}")
    return df


def evaluate(df: pd.DataFrame, mask: pd.Series, label: str):
    raw = df["universe"] & mask.fillna(False)
    fresh = raw & ~raw.groupby(df["symbol"], observed=True).shift(1).fillna(False)
    sig = df[fresh & df["entry"].notna()]
    print(f"\n  {label}\n    {len(sig):,} signals / {sig['week'].nunique():,} weeks")
    if sig.empty:
        return
    print(f"    {'hold':>5} {'trades':>8} {'weeks':>6} {'avg%':>7} {'med%':>7} {'win%':>5} "
          f"{'univ%':>7} {'EDGE%':>7} {'wks+':>5}  read")
    for h in HORIZONS:
        c = f"r{h}"
        s = sig.dropna(subset=[c])
        if s.empty:
            continue
        bench = df[df["universe"]].dropna(subset=[c]).groupby("date", observed=True)[c].mean()
        s = s.assign(b=s["date"].map(bench)).dropna(subset=["b"])
        k = s.groupby("week", observed=True).agg(r=(c, "mean"), b=("b", "mean"))
        edge = (k["r"] - k["b"]).mean()
        read = ("EDGE" if edge > 1.0 else "NEG edge" if edge < -1.0
                else "no edge" if edge < 0.25 else "marginal")
        print(f"    {h:>4}d {len(s):>8,} {len(k):>6,} {k['r'].mean():>+7.2f} {s[c].median():>+7.2f} "
              f"{(s[c] > 0).mean()*100:>4.0f}% {k['b'].mean():>+7.2f} {edge:>+7.2f} "
              f"{(k['r'] > k['b']).mean()*100:>4.0f}%  {read}")


def main():
    p = argparse.ArgumentParser(description="Backtest the bullish-marubozu candle signal.")
    p.add_argument("--min-price", type=float, default=20.0)
    p.add_argument("--min-turnover-cr", type=float, default=1.0)
    p.add_argument("--body", type=float, default=0.70, help="Min body as a share of the day's range.")
    p.add_argument("--close-in-day", type=float, default=0.75, help="Min close position in the day's range.")
    cfg = p.parse_args()

    df = prepare(cfg)
    core = (df["day_ret"] > 0) & (df["body"] >= cfg.body) & (df["cid"] >= cfg.close_in_day)
    print("\n" + "=" * 78)
    print("BULLISH MARUBOZU — entry at the NEXT session's open")
    print("=" * 78)
    evaluate(df, core, "A. marubozu up candle")
    evaluate(df, core & (df["volx"] >= 2), "B. + volume >= 2x the 50-day average")
    evaluate(df, core & (df["volx"] >= 5), "C. + volume >= 5x")
    evaluate(df, core & (df["volx"] >= 2) & (df["upper_wick"] < 0.10), "D. + tiny upper wick (<10%)")
    evaluate(df, core & (df["volx"] >= 2) & (df["day_ret"] >= 5), "E. + the day itself was >= +5%")

    print("\n  EDGE = the signal's week-clustered return minus every liquid stock's, same horizon.")
    print("  Read the MEDIAN too: a positive mean with a negative median means a few")
    print("  winners carry it while the typical signal loses.")
    print("\n  Before costs; survivorship-optimistic in absolute terms. NOT ADVICE.")


if __name__ == "__main__":
    main()
