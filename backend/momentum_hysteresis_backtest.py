#!/usr/bin/env python3
"""
momentum_hysteresis_backtest.py — does a rank buffer actually pay?

The NMS screen ranks well but rebalancing it weekly churns the book, and a
+0.55% 12-week gross edge does not survive churn. Two separate remedies get
proposed together and are usually confused with each other:

  1. CADENCE    — rebalance monthly instead of weekly.
  2. HYSTERESIS — enter at rank <= 20, hold until rank > 40 (the index's own
                  buffer rule) instead of rebalancing to exactly the top 20.

They are tested as a 2x2 here, because either one alone cuts turnover and
whichever is tested first gets the credit for both.

Mechanics kept to the house standard:
  * next-open fills (score on the week's close, trade the following open)
  * costs charged on traded notional, not per trade: 0.25% one way, so a
    complete replacement of the book is the usual 0.50% Indian round trip
  * the benchmark is the same eligible universe, equal-weighted, paying its
    own rebalancing costs - not an index, and not a cost-free abstraction
  * drawdown and turnover reported, because a return number alone cannot
    say whether a rule is worth running

NOT INVESTMENT ADVICE.
"""

from __future__ import annotations

import argparse
import numpy as np
import pandas as pd

from momentum_screen import Config, build_matrices, load_panel, score_asof

ONE_WAY_COST = 0.0025          # 0.25% each way => 0.50% round trip
WEEKS_PER_YEAR = 52.0


# --------------------------------------------------------------------------- #
# Portfolio construction
# --------------------------------------------------------------------------- #
def select(prev: list[str], ranks: dict[str, int], target_n: int,
           entry_rank: int, exit_rank: int) -> list[str]:
    """The book after this rebalance.

    With exit_rank == entry_rank == target_n this is a plain "hold exactly the
    top N" rebalance. Widening exit_rank is the buffer: a name already owned
    keeps its place until it falls past exit_rank, so ordinary jostling just
    below the entry line stops generating a round trip.
    """
    keep = [s for s in prev if ranks.get(s, 10**9) <= exit_rank]
    keep = sorted(keep, key=lambda s: ranks[s])[:target_n]
    if len(keep) < target_n:
        held = set(keep)
        for s, r in sorted(ranks.items(), key=lambda kv: kv[1]):
            if r > entry_rank:
                break
            if s not in held:
                keep.append(s)
                held.add(s)
                if len(keep) == target_n:
                    break
    return keep


def run_strategy(M, dates, exec_px, label, target_n, entry_rank, exit_rank,
                 every, rank_cache):
    """Simulate one configuration. `every` = rebalance each N-th week end."""
    equity, prev, w_prev = 1.0, [], {}
    curve, turns, costs = [], [], 0.0

    for i in range(len(dates) - 1):
        e0, e1 = exec_px[i], exec_px[i + 1]
        if e0 is None or e1 is None:
            continue

        rebalancing = (i % every == 0)
        if rebalancing:
            ranks = rank_cache[dates[i]]
            book = select(prev, ranks, target_n, entry_rank, exit_rank) if ranks else prev
        else:
            book = prev                              # no decision this week

        # price the book over [e0, e1]; drop names without both prices
        o0, o1 = M["open"].loc[e0], M["open"].loc[e1]
        live = [s for s in book if s in o0.index and s in o1.index
                and np.isfinite(o0[s]) and np.isfinite(o1[s]) and o0[s] > 0]
        if not live:
            curve.append(equity)
            continue

        # Only a rebalance resets to equal weight. In between, positions are
        # left to drift - re-levelling them weekly would charge the monthly
        # configurations for trades they never make.
        if rebalancing:
            w_new = {s: 1.0 / len(live) for s in live}
        else:
            held = sum(w_prev.get(s, 0.0) for s in live)
            w_new = ({s: w_prev.get(s, 0.0) / held for s in live} if held > 0
                     else {s: 1.0 / len(live) for s in live})

        traded = sum(abs(w_new.get(s, 0.0) - w_prev.get(s, 0.0))
                     for s in set(w_new) | set(w_prev))
        cost = traded * ONE_WAY_COST
        costs += cost * equity
        if rebalancing:
            turns.append(traded / 2.0)               # one-sided, per rebalance

        rets = {s: o1[s] / o0[s] - 1.0 for s in live}
        gross = sum(w_new[s] * rets[s] for s in live)
        equity *= (1.0 + gross) * (1.0 - cost)

        tot = sum(w_new[s] * (1.0 + rets[s]) for s in live)
        w_prev = {s: w_new[s] * (1.0 + rets[s]) / tot for s in live} if tot > 0 else {}
        prev = live
        curve.append(equity)

    return {"label": label, "curve": pd.Series(curve), "equity": equity,
            "turnover": float(np.mean(turns)) if turns else 0.0,
            "costs_pct": costs * 100.0, "n_reb": len(turns),
            "every": every}


def run_benchmark(M, dates, exec_px, rank_cache, every=4):
    """Equal-weight the whole eligible universe, monthly, paying its own costs.

    Held to the same rules as the strategies: it drifts between rebalances
    and is charged for the trades it actually makes."""
    equity, w_prev, book = 1.0, {}, []
    curve = []
    for i in range(len(dates) - 1):
        e0, e1 = exec_px[i], exec_px[i + 1]
        if e0 is None or e1 is None:
            continue
        rebalancing = (i % every == 0)
        if rebalancing:
            book = list(rank_cache[dates[i]])
        o0, o1 = M["open"].loc[e0], M["open"].loc[e1]
        live = [s for s in book if s in o0.index and s in o1.index
                and np.isfinite(o0[s]) and np.isfinite(o1[s]) and o0[s] > 0]
        if not live:
            curve.append(equity)
            continue
        if rebalancing:
            w_new = {s: 1.0 / len(live) for s in live}
        else:
            held = sum(w_prev.get(s, 0.0) for s in live)
            w_new = ({s: w_prev.get(s, 0.0) / held for s in live} if held > 0
                     else {s: 1.0 / len(live) for s in live})
        traded = sum(abs(w_new.get(s, 0.0) - w_prev.get(s, 0.0))
                     for s in set(w_new) | set(w_prev))
        rets = {s: o1[s] / o0[s] - 1.0 for s in live}
        gross = sum(w_new[s] * rets[s] for s in live)
        equity *= (1.0 + gross) * (1.0 - traded * ONE_WAY_COST)
        tot = sum(w_new[s] * (1.0 + rets[s]) for s in live)
        w_prev = {s: w_new[s] * (1.0 + rets[s]) / tot for s in live} if tot > 0 else {}
        book = live
        curve.append(equity)
    return pd.Series(curve)


# --------------------------------------------------------------------------- #
# Reporting
# --------------------------------------------------------------------------- #
def stats(curve: pd.Series, n_years: float) -> dict:
    r = curve.pct_change().dropna()
    peak = curve.cummax()
    dd = (curve / peak - 1.0).min() * 100.0
    cagr = (curve.iloc[-1] ** (1.0 / n_years) - 1.0) * 100.0 if n_years > 0 else np.nan
    vol = r.std() * np.sqrt(WEEKS_PER_YEAR) * 100.0
    return {"cagr": cagr, "vol": vol, "sharpe": cagr / vol if vol else np.nan,
            "mdd": dd, "total": (curve.iloc[-1] - 1.0) * 100.0}


def main():
    p = argparse.ArgumentParser(description="Rank-hysteresis vs weekly rebalance.")
    p.add_argument("--top", type=int, default=20, help="Positions held (default 20).")
    p.add_argument("--entry-rank", type=int, default=20, help="Buy at rank <= this.")
    p.add_argument("--exit-rank", type=int, default=40, help="Sell once rank > this.")
    p.add_argument("--min-turnover-cr", type=float, default=5.0,
                   help="Min median DAILY turnover, Rs cr (default 5).")
    p.add_argument("--universe-size", type=int, default=200, help="Liquidity proxy size.")
    cfg_a = p.parse_args()

    cfg = Config(top=cfg_a.top, universe_size=cfg_a.universe_size,
                 min_turnover_cr=cfg_a.min_turnover_cr)

    print("Loading panel ...")
    M = build_matrices(load_panel())
    close = M["close"]

    # week ends, and the execution bar = first session strictly after each
    idx = close.index
    wk = pd.Series(idx, index=idx).groupby(idx.to_period("W")).max().tolist()
    wk = [d for d in wk if d >= idx[0] + pd.DateOffset(months=13)]
    exec_px = []
    for d in wk:
        nxt = idx[idx > d]
        exec_px.append(nxt[0] if len(nxt) else None)

    print(f"  {len(wk)} week ends, {wk[0].date()} -> {wk[-1].date()}")
    print(f"  universe: {cfg.universe_size} most liquid, >= Rs {cfg.min_turnover_cr} cr/day")
    print("Scoring every week (this is the slow part) ...")
    rank_cache = {}
    for d in wk:
        s = score_asof(M, d, cfg)
        rank_cache[d] = dict(zip(s["symbol"], s["rank"])) if not s.empty else {}

    n_years = (wk[-1] - wk[0]).days / 365.25
    bench = run_benchmark(M, wk, exec_px, rank_cache)
    bs = stats(bench, n_years)

    runs = [
        # label                       entry  exit  cadence
        ("weekly,  no buffer",        cfg_a.top,        cfg_a.top,        1),
        ("weekly,  buffer 20/40",     cfg_a.entry_rank, cfg_a.exit_rank,  1),
        ("monthly, no buffer",        cfg_a.top,        cfg_a.top,        4),
        ("monthly, buffer 20/40",     cfg_a.entry_rank, cfg_a.exit_rank,  4),
    ]
    out = []
    for label, ent, ext, every in runs:
        out.append(run_strategy(M, wk, exec_px, label, cfg_a.top, ent, ext,
                                every, rank_cache))

    print("\n" + "=" * 92)
    print(f"RANK HYSTERESIS vs WEEKLY REBALANCE — top {cfg_a.top}, "
          f"net of {ONE_WAY_COST*2*100:.2f}% round trip, {n_years:.1f} years")
    print("=" * 92)
    hdr = (f"{'configuration':<24}{'CAGR':>8}{'vol':>8}{'Sharpe':>8}{'maxDD':>9}"
           f"{'turnover/reb':>14}{'turnover/yr':>13}{'costs':>8}")
    print(hdr); print("-" * 92)
    for r in out:
        st = stats(r["curve"], n_years)
        per_yr = r["turnover"] * (WEEKS_PER_YEAR / r["every"]) * 100.0
        print(f"{r['label']:<24}{st['cagr']:>7.2f}%{st['vol']:>7.1f}%"
              f"{st['sharpe']:>8.2f}{st['mdd']:>8.1f}%"
              f"{r['turnover']*100:>13.1f}%{per_yr:>12.0f}%{r['costs_pct']:>7.1f}%")
    print("-" * 92)
    print(f"{'universe (equal weight)':<24}{bs['cagr']:>7.2f}%{bs['vol']:>7.1f}%"
          f"{bs['sharpe']:>8.2f}{bs['mdd']:>8.1f}%")

    # ---- is the buffer effect real, or one lucky exit_rank? --------------
    print("\n  --- exit-rank sweep, weekly cadence (entry stays at "
          f"{cfg_a.entry_rank}) ---")
    print(f"  {'exit rank':<12}{'CAGR':>8}{'Sharpe':>9}{'maxDD':>9}{'turnover/yr':>14}")
    for ex in [cfg_a.top, 25, 30, 40, 50, 60, 80]:
        r = run_strategy(M, wk, exec_px, "", cfg_a.top, cfg_a.entry_rank, ex, 1,
                         rank_cache)
        st = stats(r["curve"], n_years)
        tag = "  <- no buffer" if ex == cfg_a.top else ""
        print(f"  {ex:<12}{st['cagr']:>7.2f}%{st['sharpe']:>9.2f}{st['mdd']:>8.1f}%"
              f"{r['turnover']*WEEKS_PER_YEAR*100:>13.0f}%{tag}")

    # ---- does it hold in both halves of the sample? ----------------------
    print("\n  --- split-half stability (weekly) ---")
    half = len(wk) // 2
    print(f"  {'half':<22}{'no buffer':>12}{'buffer 20/40':>15}{'universe':>11}")
    for name, lo, hi in (("first  " + str(wk[0].date()), 0, half),
                         ("second " + str(wk[half].date()), half, len(wk))):
        sub_wk, sub_px = wk[lo:hi], exec_px[lo:hi]
        yrs = (sub_wk[-1] - sub_wk[0]).days / 365.25
        a = run_strategy(M, sub_wk, sub_px, "", cfg_a.top, cfg_a.top, cfg_a.top,
                         1, rank_cache)
        b = run_strategy(M, sub_wk, sub_px, "", cfg_a.top, cfg_a.entry_rank,
                         cfg_a.exit_rank, 1, rank_cache)
        u = run_benchmark(M, sub_wk, sub_px, rank_cache)
        print(f"  {name:<22}{stats(a['curve'], yrs)['cagr']:>11.2f}%"
              f"{stats(b['curve'], yrs)['cagr']:>14.2f}%"
              f"{stats(u, yrs)['cagr']:>10.2f}%")

    print("\n  --- the two effects, separated ---")
    by = {r["label"]: stats(r["curve"], n_years)["cagr"] for r in out}
    print(f"  buffer alone  (weekly  no-buffer -> weekly  buffer) : "
          f"{by['weekly,  buffer 20/40'] - by['weekly,  no buffer']:+.2f}% CAGR")
    print(f"  cadence alone (weekly  no-buffer -> monthly no-buffer): "
          f"{by['monthly, no buffer'] - by['weekly,  no buffer']:+.2f}% CAGR")
    print(f"  both together                                       : "
          f"{by['monthly, buffer 20/40'] - by['weekly,  no buffer']:+.2f}% CAGR")
    print(f"\n  best configuration vs universe: "
          f"{max(by.values()) - bs['cagr']:+.2f}% CAGR")


if __name__ == "__main__":
    main()
