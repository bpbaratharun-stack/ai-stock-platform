#!/usr/bin/env python3
"""strategy_backtest.py — "If I put Rs 50k into the scanner's picks on their signal
day, what would the reward have been N days later?"  Scores ALL of history with
the exact same formula as strategy_scan.py, then measures forward returns.

Honest by construction (same standard as the other backtests here):
  - a SIGNAL is the first day a stock's setup score crosses the threshold (a
    fresh trigger, not every day it stays high — avoids counting one move 20x)
  - ENTRY at the NEXT session's OPEN, never the signal-day close you scanned on
  - REWARD = fixed-horizon buy-and-hold to the +H close (H = 10 / 20 / 40 td)
  - BENCHMARK = every universe-gate-passing stock's same-horizon return that
    same day (equal weight): the edge is signal minus universe, like-for-like
  - CLUSTERED by week: many signals in one week are one correlated bet, so we
    average within the week first, then across weeks (the honest sample size)

    ./venv/Scripts/python.exe strategy_backtest.py                 # full history
    ./venv/Scripts/python.exe strategy_backtest.py --amount 50000 --min-score 80
    ./venv/Scripts/python.exe strategy_backtest.py --top-per-day 5 # only the day's top-5
    ./venv/Scripts/python.exe strategy_backtest.py --date 2026-07-15  # that day's picks
    ./venv/Scripts/python.exe strategy_backtest.py --variant rsi2 --exit sma5   # Connors RSI-2

Survivorship: panel.parquet holds currently-listed names, so absolute returns are
optimistic; the EDGE (signal minus universe) is roughly unbiased. NOT ADVICE.
"""
from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import pandas as pd

from strategy_scan import PANEL, ETF_RE, RS_CR, compute, monthly_pivots, add_scores

HORIZONS = (10, 20, 40)       # trading days ≈ 2 weeks / 1 month / 2 months


def prepare(cfg) -> pd.DataFrame:
    print(f"Loading {PANEL.name} ...")
    df = pd.read_parquet(PANEL, columns=["date", "symbol", "open", "high", "low",
                                         "close", "volume", "turnover"])
    df = df[~df["symbol"].str.contains(ETF_RE, na=False)]
    print(f"  {len(df):,} rows, {df['symbol'].nunique():,} stocks, through "
          f"{df['date'].max().date()}. Computing indicators on all history ...")
    df = compute(df)
    df = monthly_pivots(df)
    df = add_scores(df, cfg.min_rr)

    g = df.groupby("symbol", observed=True)
    df["entry"] = g["open"].shift(-1)                       # next-open fill
    for h in HORIZONS:
        df[f"ret{h}"] = (g["close"].shift(-h) / df["entry"] - 1) * 100

    df["universe"] = (df["sma200"].notna() & (df["close"] >= cfg.min_price)
                      & (df["med_turnover"] >= cfg.min_turnover_cr * RS_CR))

    # --- variant A: BREAKOUT — the live scanner's checklist score -------------
    hot = df["universe"] & (df["score"] >= cfg.min_score)
    df["signal_breakout"] = hot & ~g["score"].shift(1).ge(cfg.min_score).fillna(False)

    # --- variant B: PULLBACK — buy the dip inside an intact uptrend ------------
    # The breakout checklist buys names that have already moved (extended); this
    # keeps the same trend context but enters on a quiet dip to the 20-DMA.
    df["hi20"] = g["close"].transform(lambda s: s.rolling(20, min_periods=10).max())
    df["prev_close"] = g["close"].shift(1)
    stack = ((df["sma20"] > df["sma50"]) & (df["sma50"] > df["sma100"])
             & (df["sma100"] > df["sma200"]) & (df["sma50"] > df["sma50_prev"]))
    pb = (stack
          & (df["close"] > df["sma50"])                             # trend still intact
          & (df["close"] / df["hi20"]).between(0.90, 0.97)          # 3-10% off the 20d high
          & (df["close"] <= df["sma20"] * 1.03)                     # at / near the 20-DMA
          & df["rsi"].between(40, 62)                               # cooled, not broken
          & (df["vol_ratio"] < 1.0)                                 # quiet, light-volume dip
          & (df["close"] > df["prev_close"]))                       # the dip is being bought
    raw = df["universe"] & pb.fillna(False)
    df["signal_pullback"] = raw & ~raw.groupby(df["symbol"], observed=True).shift(1).fillna(False)  # fresh trigger

    # --- variant C: TURNAROUND — the Chartink EMA scan (weekly turnaround + daily trigger)
    if cfg.variant == "turnaround":
        from strategy_scan import add_turnaround
        df = add_turnaround(df)                       # keeps row order; adds ta_* columns
        raw = df["universe"] & df["ta_raw"]
        df["signal_turnaround"] = raw & ~raw.groupby(df["symbol"], observed=True).shift(1).fillna(False)

    # --- variant D: RSI2 — Connors' RSI(2) dip in a long-term uptrend ---------
    if cfg.variant == "rsi2":
        from strategy_scan import add_rsi2
        df = add_rsi2(df, cfg.rsi2_max)
        raw = df["universe"] & df["rsi2_raw"]
        df["signal_rsi2"] = raw & ~raw.groupby(df["symbol"], observed=True).shift(1).fillna(False)

    df["signal"] = {"pullback": df.get("signal_pullback"),
                    "turnaround": df.get("signal_turnaround"),
                    "rsi2": df.get("signal_rsi2")}.get(cfg.variant, df["signal_breakout"])
    df["week"] = df["date"].dt.to_period("W-FRI")
    df["pos"] = df.groupby("symbol", observed=True).cumcount()   # row index within its symbol
    return df


def pick_signals(df: pd.DataFrame, cfg) -> pd.DataFrame:
    sig = df[df["signal"] & df["entry"].notna()].copy()
    if cfg.top_per_day > 0:                  # realistic: you'd act on the day's best few
        sig = (sig.sort_values(["date", "score"], ascending=[True, False])
                  .groupby("date", observed=True).head(cfg.top_per_day))
    return sig


def simulate_exits(df: pd.DataFrame, sig: pd.DataFrame, cfg) -> pd.DataFrame:
    """Path-dependent exit for each signal, same entry as the hold test.
    Sell at the NEXT session's OPEN after the first CLOSE below the stop (you see
    the close, you sell next morning - no same-day fills); otherwise exit at the
    +H close exactly like the hold test. Stop = the scanner's structure stop
    (20-day swing low, else 50-DMA) for --exit stop, or entry*(1-pct) for --exit pct."""
    if cfg.exit == "sma5":
        return simulate_sma5_exit(df, sig, cfg)
    by_sym = {sym: (g["open"].to_numpy(), g["close"].to_numpy())
              for sym, g in df.groupby("symbol", observed=True)}
    pos, syms, entry = sig["pos"].to_numpy(), sig["symbol"].to_numpy(), sig["entry"].to_numpy()
    stop = sig["stop"].to_numpy() if cfg.exit == "stop" else entry * (1 - cfg.stop_pct / 100)
    sret = {h: np.full(len(sig), np.nan) for h in HORIZONS}
    stopped = {h: np.zeros(len(sig), dtype=bool) for h in HORIZONS}
    H = max(HORIZONS)
    for n, (sym, i, e, st) in enumerate(zip(syms, pos, entry, stop)):
        op, cl = by_sym[sym]
        N = len(cl)
        if i + 1 >= N or not np.isfinite(e) or not np.isfinite(st):
            continue
        hit = None
        for k in range(i + 1, min(i + H, N - 1) + 1):      # from the entry day onward
            if cl[k] < st:
                hit = k
                break
        for h in HORIZONS:
            end = i + h
            if end > N - 1:
                continue                                   # unresolved: not enough forward data
            if hit is not None and hit <= end and hit + 1 <= N - 1:
                sret[h][n] = (op[hit + 1] / e - 1) * 100   # next-open fill after the stop close
                stopped[h][n] = True
            else:
                sret[h][n] = (cl[end] / e - 1) * 100
    for h in HORIZONS:
        sig[f"sret{h}"] = sret[h]
        sig[f"stopped{h}"] = stopped[h]
    return sig


def simulate_sma5_exit(df: pd.DataFrame, sig: pd.DataFrame, cfg) -> pd.DataFrame:
    """Connors' exit for the RSI(2) rule: sell at the NEXT session's OPEN after the
    first CLOSE above the 5-day SMA (same no-same-day-fill convention as the stop
    test). A trade still open after --max-hold sessions is sold at that close.
    Every horizon column gets the same rule-exit return (the rule decides when to
    leave), so the EDGE column compares it with the universe's fixed-H buy-hold;
    the 'days' figure in the report shows how long the money was actually tied up."""
    if "sma5" not in df.columns:
        from strategy_scan import add_rsi2
        df = add_rsi2(df, getattr(cfg, "rsi2_max", 10.0))
    by_sym = {sym: (g["open"].to_numpy(), g["close"].to_numpy(), g["sma5"].to_numpy())
              for sym, g in df.groupby("symbol", observed=True)}
    pos, syms, entry = sig["pos"].to_numpy(), sig["symbol"].to_numpy(), sig["entry"].to_numpy()
    ret = np.full(len(sig), np.nan)
    days = np.full(len(sig), np.nan)
    hb = np.full(len(sig), np.nan)          # close offset used for the same-days benchmark
    timed = np.zeros(len(sig), dtype=bool)
    for n, (sym, i, e) in enumerate(zip(syms, pos, entry)):
        op, cl, s5 = by_sym[sym]
        N = len(cl)
        if i + 1 >= N or not np.isfinite(e):
            continue
        for k in range(i + 1, min(i + cfg.max_hold, N - 1) + 1):
            if np.isfinite(s5[k]) and cl[k] > s5[k] and k + 1 <= N - 1:
                ret[n], days[n], hb[n] = (op[k + 1] / e - 1) * 100, k + 1 - (i + 1), k - i
                break
        else:
            end = i + cfg.max_hold
            if end <= N - 1:
                ret[n], days[n], timed[n] = (cl[end] / e - 1) * 100, cfg.max_hold - 1, True
                hb[n] = cfg.max_hold
    for h in HORIZONS:
        sig[f"sret{h}"] = ret
        sig[f"stopped{h}"] = timed
    sig["hold_days"] = days
    # Fair benchmark: what the average gate-passing stock did over the SAME number
    # of sessions from the same next-open entry (not a 10-day hold the rule never takes).
    g = df.groupby("symbol", observed=True)
    bench = {}
    for h in range(1, cfg.max_hold + 1):
        r = (g["close"].shift(-h) / df["entry"] - 1) * 100
        bench[h] = r[df["universe"]].groupby(df.loc[df["universe"], "date"], observed=True).mean()
    sig["bench_same"] = [bench[int(h)].get(d, np.nan) if np.isfinite(h) else np.nan
                         for d, h in zip(sig["date"], hb)]
    return sig


def _stats(df: pd.DataFrame, sig: pd.DataFrame, col: str, bench_col: str):
    """Week-clustered stats for one return column vs the universe's fixed-horizon
    buy-hold return that same week (the market you could have had instead)."""
    s = sig.dropna(subset=[col])
    if s.empty:
        return None
    bench = df[df["universe"]].dropna(subset=[bench_col]).groupby("date", observed=True)[bench_col].mean()
    s = s.assign(bench=s["date"].map(bench)).dropna(subset=["bench"])
    wk = s.groupby("week", observed=True).agg(ret=(col, "mean"), bench=("bench", "mean"))
    return dict(n=len(s), weeks=len(wk), avg=wk["ret"].mean(), med=s[col].median(),
                win=(s[col] > 0).mean() * 100, univ=wk["bench"].mean(),
                edge=(wk["ret"] - wk["bench"]).mean(), wks=(wk["ret"] > wk["bench"]).mean() * 100,
                p10=s[col].quantile(.10), p90=s[col].quantile(.90), worst=s[col].min(),
                bad=(s[col] < -10).mean() * 100)


def report(df: pd.DataFrame, sig: pd.DataFrame, cfg):
    amt = cfg.amount
    rule = {"pullback": "PULLBACK (quiet dip to the 20-DMA in an intact uptrend)",
            "rsi2": f"RSI2 (Connors: close > 200-SMA and RSI(2) <= {getattr(cfg, 'rsi2_max', 10):g})",
            "turnaround": "TURNAROUND (Chartink EMA scan: weekly EMA20/50/200 all rising 25w, "
                          "EMA20<EMA200 30w ago; daily trigger = 20/50 cross | pullback to EMA20 | 50/200 cross)",
            }.get(cfg.variant, f"BREAKOUT checklist (score >= {cfg.min_score})")
    print(f"\n{'='*74}\nSTRATEGY BACKTEST — Rs {amt:,.0f} into each fresh setup, entry next open"
          f"\n  rule: {rule}\n{'='*74}")
    print(f"  signals: {len(sig):,} across {sig['week'].nunique():,} weeks  "
          f"({'top ' + str(cfg.top_per_day) + ' per day' if cfg.top_per_day else 'all fresh triggers'})")
    print(f"  universe gate: price >= Rs {cfg.min_price}, median turnover >= Rs {cfg.min_turnover_cr} cr\n")
    print(f"  {'hold':>6} {'trades':>7} {'weeks':>6} {'avg%':>7} {'med%':>7} {'win%':>5} "
          f"{'Rs on ' + f'{amt/1000:.0f}k':>12} {'univ%':>7} {'EDGE%':>7} {'wks+':>5}  "
          f"{'p10%':>6} {'p90%':>6} {'worst%':>7} {'<-10%':>6}  read")

    for h in HORIZONS:
        col = f"ret{h}"
        s = sig.dropna(subset=[col])
        if s.empty:
            print(f"  {h:>5}d  (no resolved trades yet)")
            continue
        # universe benchmark: equal-weight same-horizon return per day, then
        # attached to each signal's day and clustered by week alongside it
        bench = df[df["universe"]].dropna(subset=[col]).groupby("date", observed=True)[col].mean()
        s = s.assign(bench=s["date"].map(bench)).dropna(subset=["bench"])
        wk = s.groupby("week", observed=True).agg(ret=(col, "mean"), bench=("bench", "mean"))
        avg, med = wk["ret"].mean(), s[col].median()
        edge = (wk["ret"] - wk["bench"]).mean()
        win = (s[col] > 0).mean() * 100
        wks_pos = (wk["ret"] > wk["bench"]).mean() * 100
        rupees = amt * avg / 100
        read = ("edge" if edge > 1.0 else "no edge" if edge < 0.25 else "marginal")
        p10, p90, worst = s[col].quantile(.10), s[col].quantile(.90), s[col].min()
        bad = (s[col] < -10).mean() * 100                  # share of trades losing >10%
        print(f"  {h:>5}d {len(s):>7,} {len(wk):>6,} {avg:>+7.2f} {med:>+7.2f} {win:>4.0f}% "
              f"{rupees:>+12,.0f} {wk['bench'].mean():>+7.2f} {edge:>+7.2f} {wks_pos:>4.0f}%  "
              f"{p10:>+6.1f} {p90:>+6.1f} {worst:>+7.1f} {bad:>5.0f}%  {read}")

    if cfg.exit == "sma5":
        st = _stats(df, sig, "sret10", "ret10")
        if st is None:
            print("\n  (no resolved RSI-2 rule exits yet)")
        else:
            hd = sig["hold_days"].dropna()
            timed = sig.dropna(subset=["sret10"])["stopped10"].mean() * 100
            print(f"\n  --- RULE EXIT: sell next open after the first close above the 5-SMA "
                  f"(max {cfg.max_hold} sessions) ---")
            print(f"  trades {st['n']:,} over {st['weeks']:,} weeks · avg hold {hd.mean():.1f} sessions "
                  f"(median {hd.median():.0f}) · timed out {timed:.0f}%")
            print(f"  avg {st['avg']:+.2f}%  med {st['med']:+.2f}%  win {st['win']:.0f}%  "
                  f"Rs {amt*st['avg']/100:+,.0f} on {amt/1000:.0f}k  ·  p10 {st['p10']:+.1f}  "
                  f"p90 {st['p90']:+.1f}  worst {st['worst']:+.1f}  <-10% {st['bad']:.0f}%")
            s2 = sig.dropna(subset=["sret10", "bench_same"])
            wk = s2.groupby("week", observed=True).agg(ret=("sret10", "mean"), bench=("bench_same", "mean"))
            edge = (wk["ret"] - wk["bench"]).mean()
            read = "edge" if edge > 0.5 else "no edge" if edge < 0.1 else "marginal"
            print(f"  universe over the SAME sessions {wk['bench'].mean():+.2f}%  ->  EDGE {edge:+.2f}% per trade "
                  f"({(wk['ret'] > wk['bench']).mean()*100:.0f}% of weeks beat it)  {read}")
            print("  EDGE here = rule-exit return minus what the average gate-passing stock did over the")
            print("  same number of sessions from the same entry. Costs (~0.25% round trip) not deducted:")
            print("  with ~4-day trades they matter, so want EDGE comfortably above 0.3%.")
    elif cfg.exit != "hold":
        lab = ("structure stop = 20d swing low / 50-DMA at signal" if cfg.exit == "stop"
               else f"fixed stop = entry - {cfg.stop_pct:g}%")
        print()
        print(f"  --- SAME trades with a STOP exit ({lab}); sell next open after a close below it ---")
        print(f"  {'hold':>6} {'trades':>7} {'stop%':>6} {'avg%':>7} {'med%':>7} {'win%':>5} "
              f"{'Rs on ' + f'{amt/1000:.0f}k':>12} {'EDGE%':>7} {'wks+':>5}  "
              f"{'p10%':>6} {'p90%':>6} {'worst%':>7} {'<-10%':>6}  {'vs hold':>8}")
        for h in HORIZONS:
            st = _stats(df, sig, f"sret{h}", f"ret{h}")
            ho = _stats(df, sig, f"ret{h}", f"ret{h}")
            if st is None:
                print(f"  {h:>5}d  (no resolved trades yet)")
                continue
            stopped = sig.dropna(subset=[f"sret{h}"])[f"stopped{h}"].mean() * 100
            delta = st["avg"] - ho["avg"]
            print(f"  {h:>5}d {st['n']:>7,} {stopped:>5.0f}% {st['avg']:>+7.2f} {st['med']:>+7.2f} {st['win']:>4.0f}% "
                  f"{amt*st['avg']/100:>+12,.0f} {st['edge']:>+7.2f} {st['wks']:>4.0f}%  "
                  f"{st['p10']:>+6.1f} {st['p90']:>+6.1f} {st['worst']:>+7.1f} {st['bad']:>5.0f}%  {delta:>+8.2f}")
        print("  stop% = share of trades that hit the stop before the horizon; vs hold = avg% minus the hold avg% above.")

    print(f"\n  avg% / Rs = week-clustered mean return of the signals (what Rs {amt:,.0f} earns).")
    print("  univ% = the same-horizon return of EVERY gate-passing stock that week.")
    print("  EDGE  = avg% - univ%: the part you can credit to the checklist, not the market.")
    print("  med%  = median trade — expect it below the mean; setups pay through a few big winners.")
    print("  p10/p90 = the 10th/90th percentile trade; worst = single worst trade; <-10% = share of trades down >10%.")
    print("\n  Before costs/taxes; survivorship-optimistic in absolute terms. NOT advice.")


def report_date(df: pd.DataFrame, cfg):
    d = pd.Timestamp(cfg.date)
    day = df[(df["date"] == d) & df["signal"] & df["entry"].notna()].copy()
    if day.empty:
        avail = df.loc[df["signal"], "date"].drop_duplicates().sort_values()
        near = avail[(avail - d).abs().argsort()[:5]] if len(avail) else []
        print(f"\nNo fresh setups on {d.date()}. Nearby signal dates: "
              f"{', '.join(str(x.date()) for x in near)}")
        return
    if cfg.top_per_day > 0:
        day = day.sort_values("score", ascending=False).head(cfg.top_per_day)
    amt = cfg.amount
    print(f"\n{'='*74}\nPICKS ON {d.date()}  —  Rs {amt:,.0f} each at the next open\n{'='*74}")
    cols = ["symbol", "score", "close", "entry"] + [f"ret{h}" for h in HORIZONS]
    show = day.sort_values("score", ascending=False)[cols].copy()
    show["symbol"] = show["symbol"].str.replace(".NS", "", regex=False)
    for h in HORIZONS:
        show[f"Rs@{h}d"] = (amt * show[f"ret{h}"] / 100).round(0)
    print(show.round(2).to_string(index=False))
    for h in HORIZONS:
        r = day[f"ret{h}"].dropna()
        if len(r):
            print(f"  {h:>3}d: {len(r)} resolved, avg {r.mean():+.2f}%  ->  Rs {amt*r.mean()/100:+,.0f} "
                  f"per pick, total {amt*r.sum()/100:+,.0f} on Rs {amt*len(r):,.0f}")
    print("  (blank = not enough forward days yet)")


def main():
    p = argparse.ArgumentParser(description="Backtest the strategy-scan setups: Rs X per pick, forward reward.")
    p.add_argument("--amount", type=float, default=50000, help="Rupees per pick (default 50000).")
    p.add_argument("--min-score", type=float, default=80, help="Setup score to count as a signal (default 80).")
    p.add_argument("--top-per-day", type=int, default=0, help="Only the day's top-N by score (0 = all).")
    p.add_argument("--min-rr", type=float, default=2.0)
    p.add_argument("--min-price", type=float, default=30.0)
    p.add_argument("--min-turnover-cr", type=float, default=2.0)
    p.add_argument("--date", type=str, default=None, help="Show one day's picks and their realized reward.")
    p.add_argument("--exit", choices=["hold", "stop", "pct", "sma5"], default="hold",
                   help="hold = fixed horizon (default); stop = the scanner's structure stop "
                        "(20d swing low / 50-DMA); pct = fixed percentage stop (--stop-pct); "
                        "sma5 = Connors' RSI-2 exit (next open after a close above the 5-SMA).")
    p.add_argument("--max-hold", type=int, default=10, help="Time stop for --exit sma5, sessions (default 10).")
    p.add_argument("--rsi2-max", type=float, default=10.0, help="RSI(2) trigger for --variant rsi2 (default 10).")
    p.add_argument("--stop-pct", type=float, default=8.0, help="Stop distance for --exit pct (default 8).")
    p.add_argument("--variant", choices=["breakout", "pullback", "turnaround", "rsi2"], default="breakout",
                   help="breakout = the live scanner's checklist score; pullback = buy a quiet dip "
                        "to the 20-DMA inside an intact uptrend; rsi2 = Connors' RSI(2) dip above "
                        "the 200-SMA (pair with --exit sma5) (default: breakout).")
    cfg = p.parse_args()
    df = prepare(cfg)
    if cfg.date:
        report_date(df, cfg)
    else:
        sig = pick_signals(df, cfg)
        if cfg.exit != "hold":
            sig = simulate_exits(df, sig, cfg)
        report(df, sig, cfg)


if __name__ == "__main__":
    main()
