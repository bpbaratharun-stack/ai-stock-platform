#!/usr/bin/env python3
"""volume_thrust_backtest.py — does BUYING the volume thrust actually pay?

The 2026-11-13 week's 15%+ gainers shared two traits, and only two: weekly
volume several times normal, and a close in the top of the week's range (75% of
winners vs 0% of the week's worst stocks). Both are visible only once the move
is underway. This asks the follow-up: if you buy that signal AFTER you see it,
do you make money?

Honest by construction (same standard as the other backtests here):
  - SIGNAL on a completed weekly bar: volume >= N x its trailing 20-week average
    AND close in the top (1 - cs) of the week's range, optionally also a minimum
    weekly gain (the "chase the 15% jump" variant).
  - ENTRY at the NEXT week's OPEN — never the signal bar's close.
  - EXIT at the +H week close (H = 1 / 4 / 12 weeks).
  - BENCHMARK: the same-horizon next-open return of EVERY liquid stock that same
    week, equal weighted. The edge is signal minus universe, like for like.
  - CLUSTERED by week: many signals in one week are one correlated bet, so the
    week is the unit of evidence, not the trade.

    ./venv/Scripts/python.exe volume_thrust_backtest.py
    ./venv/Scripts/python.exe volume_thrust_backtest.py --amount 50000

Survivorship: panel.parquet holds currently-listed names, so absolute returns are
optimistic; the EDGE is roughly unbiased. NOT ADVICE.
"""
from __future__ import annotations

import argparse

import numpy as np
import pandas as pd

from weekly_breakout_vcp import PANEL, RS_CR, add_features
from weekly_momentum import ETF_RE, to_weekly

HORIZONS = (1, 4, 12)          # weeks held


def prepare(cfg) -> pd.DataFrame:
    print(f"Loading {PANEL.name} ...")
    df = pd.read_parquet(PANEL, columns=["date", "symbol", "open", "high", "low",
                                         "close", "volume", "turnover"])
    df = df[~df["symbol"].str.contains(ETF_RE, na=False)]
    wk = add_features(to_weekly(df))
    g = wk.groupby("symbol", observed=True)

    wk["vol_x"] = wk["volume"] / wk["volavg20"].replace(0, np.nan)
    wk["week_ret"] = (wk["close"] / g["close"].shift(1) - 1) * 100
    wk["entry"] = g["open"].shift(-1)                        # next week's open
    for h in HORIZONS:
        wk[f"ret{h}"] = (g["close"].shift(-h) / wk["entry"] - 1) * 100

    wk["universe"] = ((wk["med_turnover"] >= cfg.min_turnover_cr * RS_CR)
                      & (wk["close"] >= cfg.min_price)
                      & (wk["n_weeks"] >= 40)).fillna(False)
    print(f"  {wk['symbol'].nunique():,} symbols, {wk['week'].nunique():,} weeks, "
          f"through {wk['week_end'].max().date()}")
    return wk


def evaluate(wk: pd.DataFrame, mask: pd.Series, label: str, cfg):
    sig = wk[wk["universe"] & mask & wk["entry"].notna()]
    n_weeks = sig["week"].nunique()
    print(f"\n  {label}")
    print(f"    {len(sig):,} signals across {n_weeks:,} weeks "
          f"({len(sig)/max(n_weeks,1):.1f} per signalling week)")
    if sig.empty:
        return
    print(f"    {'hold':>5} {'trades':>8} {'weeks':>6} {'avg%':>7} {'med%':>7} {'win%':>5} "
          f"{'Rs on ' + f'{cfg.amount/1000:.0f}k':>11} {'univ%':>7} {'EDGE%':>7} {'wks+':>5}  read")
    for h in HORIZONS:
        col = f"ret{h}"
        s = sig.dropna(subset=[col])
        if s.empty:
            continue
        bench = (wk[wk["universe"]].dropna(subset=[col])
                 .groupby("week", observed=True)[col].mean())
        s = s.assign(bench=s["week"].map(bench)).dropna(subset=["bench"])
        if s.empty:
            continue
        grp = s.groupby("week", observed=True).agg(ret=(col, "mean"), bench=("bench", "mean"))
        avg, edge = grp["ret"].mean(), (grp["ret"] - grp["bench"]).mean()
        read = ("EDGE" if edge > 1.0 else "no edge" if edge < 0.25 else "marginal")
        if edge < -1.0:
            read = "NEG edge"
        print(f"    {h:>4}w {len(s):>8,} {len(grp):>6,} {avg:>+7.2f} {s[col].median():>+7.2f} "
              f"{(s[col] > 0).mean()*100:>4.0f}% {cfg.amount*avg/100:>+11,.0f} "
              f"{grp['bench'].mean():>+7.2f} {edge:>+7.2f} {(grp['ret'] > grp['bench']).mean()*100:>4.0f}%  {read}")


def main():
    p = argparse.ArgumentParser(description="Backtest the volume-thrust + strong-close signal.")
    p.add_argument("--amount", type=float, default=50000, help="Rupees per pick (default 50000).")
    p.add_argument("--min-price", type=float, default=20.0)
    p.add_argument("--min-turnover-cr", type=float, default=1.0)
    cfg = p.parse_args()

    wk = prepare(cfg)
    strong = wk["close_strength"] >= 0.8          # closed in the top 20% of the week's range
    print("\n" + "=" * 78)
    print(f"VOLUME THRUST — Rs {cfg.amount:,.0f} per signal, entry at the NEXT week's open")
    print("=" * 78)

    evaluate(wk, (wk["vol_x"] >= 2) & strong, "A. volume >= 2x, closed strong", cfg)
    evaluate(wk, (wk["vol_x"] >= 5) & strong, "B. volume >= 5x, closed strong", cfg)
    evaluate(wk, (wk["vol_x"] >= 2) & strong & (wk["week_ret"] >= 15),
             "C. volume >= 2x, closed strong, week already +15%  (chasing the jump)", cfg)
    evaluate(wk, (wk["vol_x"] >= 5) & strong & (wk["week_ret"] >= 15),
             "D. volume >= 5x, closed strong, week already +15%", cfg)
    evaluate(wk, (wk["vol_x"] >= 2) & strong & (wk["week_ret"].between(0, 5)),
             "E. volume >= 2x, closed strong, week only +0-5%  (thrust WITHOUT the pop)", cfg)

    print("\n  avg% / Rs = week-clustered mean return of the signals.")
    print("  univ% = the same-horizon return of EVERY liquid stock that week, same entry.")
    print("  EDGE  = avg% - univ%: what the signal adds over simply being in the market.")
    print("\n  Before costs; survivorship-optimistic in absolute terms. NOT ADVICE.")


if __name__ == "__main__":
    main()
