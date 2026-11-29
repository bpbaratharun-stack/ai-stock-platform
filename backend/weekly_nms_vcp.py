#!/usr/bin/env python3
"""
weekly_nms_vcp.py — Unified Two-Stage Quantitative Screen & Backtest:
  Stage 1: NSE-style Normalized Momentum Score (NMS) Top-Decile/Quintile Filter
  Stage 2: Weinstein Stage-2 / Minervini VCP Weekly Breakout Trigger

Key upgrades over standalone scripts:
  1. Cross-sectional NMS ranking (12m & 6m volatility-adjusted return Z-scores)
     eliminates low-RS laggards before pattern detection.
  2. Peak-to-trough High/Low VCP pullback tracking captures intra-week shakeouts.
  3. Pre-breakout 3-week volume dry-up confirms seller exhaustion before pivot surge.
  4. Tighter pivot chase limit (+8% max extension) prevents buying exhausted spikes.
  5. Broad market breadth regime gate pauses new entries during market corrections.
  6. Trailing 10-week SMA exit (after +15% gain) lets right-tail leaders run,
     evaluated net of Indian statutory transaction costs & slippage.

Usage:
    ./venv/Scripts/python.exe weekly_nms_vcp.py            # Current week signals
    ./venv/Scripts/python.exe weekly_nms_vcp.py --backtest # Full historical backtest

NOT INVESTMENT ADVICE.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np
import pandas as pd

from weekly_momentum import ETF_RE, load_results_map, near_results, to_weekly, week_is_over

HERE = Path(__file__).parent
PANEL = HERE / "data" / "panel.parquet"

RS_CR = 1e7
STRICT_NEAR_FRAC = 0.90
STRICT_TOUCHES = 3
BENCH_HORIZON_W = 12


# --------------------------------------------------------------------------- #
# 1. Weekly Feature Engineering (Trend, Volatility, Volume, NMS Inputs)
# --------------------------------------------------------------------------- #
def add_features(wk: pd.DataFrame) -> pd.DataFrame:
    g = wk.groupby("symbol", observed=True)

    wk["n_weeks"] = g.cumcount() + 1

    # Weekly Wilder True Range & unitless ATR% (trn)
    prev_close = g["close"].shift(1)
    wk["tr"] = np.maximum.reduce([
        (wk["high"] - wk["low"]).to_numpy(),
        (wk["high"] - prev_close).abs().to_numpy(),
        (wk["low"] - prev_close).abs().to_numpy(),
    ])
    wk["trn"] = wk["tr"] / wk["close"].replace(0, np.nan)

    rng = (wk["high"] - wk["low"]).replace(0, np.nan)
    wk["close_strength"] = ((wk["close"] - wk["low"]) / rng).clip(0, 1)

    # Moving averages for Stage-2 trend & trailing winner exits
    wk["sma10"] = g["close"].transform(lambda s: s.rolling(10, min_periods=10).mean())
    wk["sma30"] = g["close"].transform(lambda s: s.rolling(30, min_periods=30).mean())
    wk["sma30_prev4"] = g["sma30"].shift(4)

    # Liquidity & Volume contraction metrics (excluding current bar to avoid lookahead)
    wk["med_turnover"] = g["turnover"].transform(
        lambda s: s.rolling(12, min_periods=8).median()
    )
    wk["volavg20"] = g["volume"].transform(
        lambda s: s.shift(1).rolling(20, min_periods=10).mean()
    )
    wk["vol_dry3"] = g["volume"].transform(
        lambda s: s.shift(1).rolling(3, min_periods=3).mean()
    )

    # Normalized Momentum Score (NMS) raw inputs
    log_ret = np.log(wk["close"] / prev_close)
    wk["sigma_p"] = (
        log_ret.groupby(wk["symbol"], observed=True)
        .transform(lambda s: s.rolling(52, min_periods=40).std() * np.sqrt(52))
        .clip(lower=0.10)  # Floor volatility to prevent cash-like anomalies
    )
    ret_12m = wk["close"] / g["close"].shift(52) - 1.0
    ret_6m = wk["close"] / g["close"].shift(26) - 1.0

    wk["mr12"] = ret_12m / wk["sigma_p"]
    wk["mr6"] = ret_6m / wk["sigma_p"]

    # Benchmark 12-week forward return (next week open -> +12w close)
    nxt_open = g["open"].shift(-1)
    fwd_close = g["close"].shift(-BENCH_HORIZON_W)
    wk["fwd_hold"] = (fwd_close / nxt_open - 1.0) * 100.0

    return wk


# --------------------------------------------------------------------------- #
# 2. Cross-Sectional NMS Ranking & Broad Market Breadth Regime
# --------------------------------------------------------------------------- #
def add_nms_and_regime(wk: pd.DataFrame, cfg) -> pd.DataFrame:
    """Computes weekly cross-sectional NMS scores across liquid stocks and
    measures market breadth (% of liquid universe above 30-week SMA)."""
    liq = (
        (wk["med_turnover"] >= cfg.min_turnover_cr * RS_CR)
        & (wk["close"] >= cfg.min_price)
        & (wk["n_weeks"] >= cfg.min_weeks)
    )

    # Market breadth regime: fraction of liquid stocks in an uptrend (> 30w SMA)
    above_sma30 = (wk["close"] > wk["sma30"]) & liq
    wk["mkt_breadth"] = (
        above_sma30.groupby(wk["week"]).transform("sum")
        / liq.groupby(wk["week"]).transform("sum").replace(0, np.nan)
    ).fillna(0.0)

    # Cross-sectional NMS calculation strictly within the liquid universe
    wk["nms"] = np.nan
    wk["nms_pct"] = np.nan
    valid = liq & wk["mr12"].notna() & wk["mr6"].notna()
    sub = wk.loc[valid, ["week", "mr12", "mr6"]].copy()

    def _zscore(s: pd.Series) -> pd.Series:
        std = s.std(ddof=0)
        return (s - s.mean()) / std if std > 0 else 0.0

    z12 = sub.groupby("week")["mr12"].transform(_zscore)
    z6 = sub.groupby("week")["mr6"].transform(_zscore)
    waz = 0.50 * z12 + 0.50 * z6

    nms = np.where(waz >= 0.0, 1.0 + waz, 1.0 / (1.0 - waz))
    wk.loc[valid, "nms"] = nms
    wk.loc[valid, "nms_pct"] = (
        pd.Series(nms, index=sub.index)
        .groupby(sub["week"])
        .rank(pct=True)
    )
    return wk


def universe_mask(wk: pd.DataFrame, cfg) -> pd.Series:
    """Eligible Stage-2 Momentum Leaders."""
    m = (
        (wk["med_turnover"] >= cfg.min_turnover_cr * RS_CR)
        & (wk["close"] >= cfg.min_price)
        & (wk["n_weeks"] >= cfg.min_weeks)
        & (wk["close"] > wk["sma30"])
        & (wk["sma30"] > wk["sma30_prev4"])
        & (wk["nms_pct"] >= cfg.min_nms_pct)
    )
    return m.fillna(False)


# --------------------------------------------------------------------------- #
# 3. High-Low VCP Contraction Detection & Trade Simulation
# --------------------------------------------------------------------------- #
def _pullbacks_hl(highs: np.ndarray, lows: np.ndarray, min_depth: float = 3.0) -> list[float]:
    """Successive peak-to-trough pullback depths (%) using weekly highs and lows."""
    out, run_max, trough = [], highs[0], lows[0]
    for h, l in zip(highs[1:], lows[1:]):
        if h >= run_max:
            if trough < run_max:
                depth = (run_max - trough) / run_max * 100.0
                if depth >= min_depth:
                    out.append(depth)
            run_max, trough = h, l
        else:
            trough = min(trough, l)
    if trough < run_max:
        depth = (run_max - trough) / run_max * 100.0
        if depth >= min_depth:
            out.append(depth)
    return out


def scan_symbol(arr, cfg, results_dates=None):
    wk = arr["week"]
    wend = arr["week_end"]
    hi, lo, cl, op = arr["high"], arr["low"], arr["close"], arr["open"]
    vol, trn, cs = arr["volume"], arr["trn"], arr["close_strength"]
    volavg20, vol_dry3 = arr["volavg20"], arr["vol_dry3"]
    upass, breadth = arr["universe_pass"], arr["mkt_breadth"]
    sma10, nms, nms_pct, sigma_p = arr["sma10"], arr["nms"], arr["nms_pct"], arr["sigma_p"]

    n = len(cl)
    L = cfg.base_len
    signals, trades = [], []

    for t in range(n):
        if not upass[t] or t < L:
            continue
        if breadth[t] < cfg.min_mkt_breadth:
            continue

        win_hi = hi[t - L:t]
        win_lo = lo[t - L:t]
        bh = win_hi.max()
        bl = win_lo.min()
        if not np.isfinite(bh) or bh <= 0:
            continue

        # Base geometry checks
        depth = (bh - bl) / bh
        if depth > cfg.max_base_depth:
            continue

        tr_last4 = trn[t - 4:t].mean()
        tr_first4 = trn[t - L:t - L + 4].mean()
        if not (tr_last4 < tr_first4):
            continue

        touches = int((win_hi >= cfg.near_high_frac * bh).sum())
        if touches < cfg.min_ceiling_touches:
            continue

        # Genuine VCP check using High/Low intra-week ranges
        pulls = _pullbacks_hl(win_hi, win_lo)
        true_vcp = bool(
            len(pulls) >= cfg.min_pullbacks
            and all(pulls[i] > pulls[i + 1] for i in range(len(pulls) - 1))
            and pulls and pulls[-1] <= cfg.max_final_pullback
            and int((win_hi >= STRICT_NEAR_FRAC * bh).sum()) >= STRICT_TOUCHES
        )
        if cfg.strict and not true_vcp:
            continue

        # Trigger: Pivot breakout + Volume Dry-Up + Breakout Surge + Anti-Chase Cap
        va = volavg20[t]
        vdry = vol_dry3[t]
        if not (
            cl[t] > bh
            and np.isfinite(va) and va > 0
            and vol[t] >= cfg.min_vol_mult * va
            and np.isfinite(vdry) and vdry <= cfg.max_dry_vol_mult * va
            and np.isfinite(cs[t]) and cs[t] >= cfg.min_close_strength
            and cl[t] <= cfg.max_ext_mult * bh
        ):
            continue

        nr = near_results(results_dates, wend[t])
        inv_vol_wt = round(float(1.0 / sigma_p[t]), 2) if np.isfinite(sigma_p[t]) else 1.0

        row = {
            "symbol": arr["symbol"],
            "week": str(wk[t]),
            "close": round(float(cl[t]), 2),
            "base_high": round(float(bh), 2),
            "ext_above_pivot_pct": round((cl[t] / bh - 1.0) * 100.0, 1),
            "nms_score": round(float(nms[t]), 2),
            "nms_pct": round(float(nms_pct[t]) * 100.0, 1),
            "inv_vol_score": inv_vol_wt,
            "true_vcp": true_vcp,
            "pullbacks": "->".join(f"{p:.0f}" for p in pulls),
            "final_pullback_pct": round(float(pulls[-1]), 1) if pulls else None,
            "dry_vol_mult": round(float(vdry / va), 2),
            "brk_vol_mult": round(float(vol[t] / va), 2),
            "close_strength": round(float(cs[t]), 2),
            "adtv_cr": round(float(arr["med_turnover"][t] / RS_CR), 2),
            "near_results": nr,
        }
        signals.append(row)

        # ---- Forward Trade Simulation (Next Week Open Entry) ---------------
        if t + 1 >= n:
            continue
        entry = op[t + 1]
        entry_low = lo[t + 1]
        if not np.isfinite(entry) or entry <= 0:
            continue

        max_w = cfg.max_hold_weeks
        last_possible = min(t + max_w, n - 1)
        exit_idx, exit_reason = None, "max_horizon"
        peak_high = hi[t + 1]

        for k in range(t + 2, last_possible + 1):
            peak_high = max(peak_high, hi[k])
            max_gain = (peak_high / entry - 1.0) * 100.0

            # 1. Failed-breakout stop
            if cl[k] < entry_low:
                exit_idx, exit_reason = k, "initial_stop"
                break

            # 2. Trailing 10-week SMA exit once trade proves itself (+15% MFE)
            if max_gain >= 15.0 and np.isfinite(sma10[k]) and cl[k] < sma10[k]:
                exit_idx, exit_reason = k, "trailing_sma10"
                break

        if exit_idx is None:
            reached_horizon = (t + max_w) <= (n - 1)
            exit_idx = t + max_w if reached_horizon else n - 1
            closed = reached_horizon
        else:
            closed = True

        held_hi = hi[t + 1:exit_idx + 1]
        held_lo = lo[t + 1:exit_idx + 1]

        gross_pct = (cl[exit_idx] / entry - 1.0) * 100.0
        net_pct = gross_pct - cfg.roundtrip_cost_pct
        mfe = (held_hi.max() / entry - 1.0) * 100.0
        mae = (held_lo.min() / entry - 1.0) * 100.0
        hold12 = (
            ((cl[t + BENCH_HORIZON_W] / entry - 1.0) * 100.0 - cfg.roundtrip_cost_pct)
            if (t + BENCH_HORIZON_W) <= (n - 1) else np.nan
        )

        trades.append({
            "symbol": arr["symbol"],
            "week": str(wk[t]),
            "closed": closed,
            "exit_reason": exit_reason,
            "weeks_held": int(exit_idx - t),
            "gross_pct": round(float(gross_pct), 2),
            "net_pct": round(float(net_pct), 2),
            "inv_vol_wt": inv_vol_wt,
            "mfe_pct": round(float(mfe), 2),
            "mae_pct": round(float(mae), 2),
            "hold12_net_pct": round(float(hold12), 2) if np.isfinite(hold12) else np.nan,
            "near_results": nr,
        })

    return signals, trades


def scan_all(wk: pd.DataFrame, cfg, results_map=None):
    results_map = results_map or {}
    cols = [
        "high", "low", "close", "open", "volume", "trn", "close_strength",
        "volavg20", "vol_dry3", "universe_pass", "mkt_breadth",
        "med_turnover", "sma10", "nms", "nms_pct", "sigma_p",
    ]
    all_sig, all_trd = [], []
    for sym, grp in wk.groupby("symbol", observed=True):
        arr = {c: grp[c].to_numpy() for c in cols}
        arr["week"] = grp["week"].to_numpy()
        arr["week_end"] = [pd.Timestamp(x).date() for x in grp["week_end"].to_numpy()]
        clean = sym.replace(".NS", "")
        arr["symbol"] = clean
        s, t = scan_symbol(arr, cfg, results_map.get(clean))
        all_sig.extend(s)
        all_trd.extend(t)
    return pd.DataFrame(all_sig), pd.DataFrame(all_trd)


# --------------------------------------------------------------------------- #
# 4. Backtest Reporting (Week-Clustered, Net of Costs, Inverse-Vol Weighted)
# --------------------------------------------------------------------------- #
def print_backtest(trades: pd.DataFrame, benchmark_by_week: pd.Series, cfg):
    closed = trades[trades["closed"]].copy()
    print("\n" + "=" * 70)
    print("BACKTEST — Unified NMS Momentum + VCP Breakout (Net of Costs)")
    print("=" * 70)
    n_weeks = closed["week"].nunique()
    print(f"  Total signals          : {len(trades)}")
    print(f"  Closed trades          : {len(closed)} (open: {len(trades) - len(closed)})")
    print(f"  Distinct signal weeks  : {n_weeks}")
    print(f"  Round-trip friction    : {cfg.roundtrip_cost_pct:.2f}% (STT + stamp + slippage)")
    if closed.empty:
        print("  No closed trades to evaluate.")
        return

    # Week-clustered equal-weight & inverse-volatility weighted returns
    wk_ew = closed.groupby("week")["net_pct"].mean()

    def _iv_mean(df_w: pd.DataFrame) -> float:
        w = df_w["inv_vol_wt"].to_numpy()
        r = df_w["net_pct"].to_numpy()
        return float(np.sum(w * r) / np.sum(w)) if np.sum(w) > 0 else float(np.mean(r))

    wk_iv = closed.groupby("week").apply(_iv_mean)
    rp = closed["net_pct"]

    print(f"\n  Net Return (by week, EW)      : {wk_ew.mean():+.2f}%")
    print(f"  Net Return (by week, Inv-Vol) : {wk_iv.mean():+.2f}%  <-- volatility-sized")
    print(f"  Median trade net_pct          : {rp.median():+.2f}%")
    print(f"  Win rate (net > 0)            : {(rp > 0).mean() * 100:.0f}%")
    print(f"  Avg weeks held                : {closed['weeks_held'].mean():.1f}")
    print(f"  Best / Worst trade            : {rp.max():+.1f}% / {rp.min():+.1f}%")

    # Exit breakdown
    exits = closed["exit_reason"].value_counts(normalize=True) * 100
    exit_str = " | ".join(f"{k}: {v:.0f}%" for k, v in exits.items())
    print(f"  Exit breakdown                : {exit_str}")

    print(f"\n  MFE (max favourable)          : mean {closed['mfe_pct'].mean():+.1f}% | "
          f"p90 {closed['mfe_pct'].quantile(.9):+.1f}%")
    print(f"  MAE (max adverse)             : mean {closed['mae_pct'].mean():+.1f}% | "
          f"p10 {closed['mae_pct'].quantile(.1):+.1f}%")

    # Benchmark vs Top-20% NMS Stage-2 Universe (12w hold)
    bh = closed.dropna(subset=["hold12_net_pct"]).copy()
    bh["bench"] = bh["week"].map(benchmark_by_week)
    bh = bh.dropna(subset=["bench"])
    if not bh.empty:
        bh["excess"] = bh["hold12_net_pct"] - bh["bench"]
        wk = bh.groupby("week").agg(
            sig=("hold12_net_pct", "mean"),
            bench=("bench", "mean"),
            exc=("excess", "mean"),
        )
        print(f"\n  --- vs Top-20% NMS Stage-2 Universe (12w buy-hold, week-clustered) ---")
        print(f"  VCP signal 12w net return     : {wk['sig'].mean():+.2f}%")
        print(f"  NMS leader universe benchmark : {wk['bench'].mean():+.2f}%")
        print(f"  VCP Timing EDGE over NMS      : {wk['exc'].mean():+.2f}% over {len(wk)} weeks")
        print(f"  Weeks beating NMS universe    : {(wk['exc'] > 0).mean() * 100:.0f}%")


# --------------------------------------------------------------------------- #
# 5. CLI Driver
# --------------------------------------------------------------------------- #
def run(cfg):
    if not PANEL.exists():
        sys.exit(f"{PANEL} not found — run ingest_bhavcopy.py first.")

    print(f"Loading {PANEL.name} ...")
    df = pd.read_parquet(
        PANEL,
        columns=["date", "symbol", "open", "high", "low", "close", "volume", "turnover"],
    )
    if not cfg.include_etfs:
        df = df[~df["symbol"].str.contains(ETF_RE, na=False)]

    wk = to_weekly(df)
    wk = add_features(wk)
    wk = add_nms_and_regime(wk, cfg)
    wk["universe_pass"] = universe_mask(wk, cfg)

    results_map = load_results_map()

    weeks = wk["week"].drop_duplicates().sort_values()
    target = weeks.iloc[-1]
    tsnap = wk[wk["week"] == target]
    days = int(tsnap["days"].max())
    if (
        cfg.complete_weeks_only
        and len(weeks) > 1
        and not week_is_over(target, tsnap["week_end"].max().date())
    ):
        target = weeks.iloc[-2]
        tsnap = wk[wk["week"] == target]
        days = int(tsnap["days"].max())

    wk_end = tsnap["week_end"].max().date()
    partial = not week_is_over(target, wk_end)
    cur_breadth = float(tsnap["mkt_breadth"].iloc[0]) * 100.0

    print(f"  {df['symbol'].nunique():,} symbols, weekly through {wk_end} ({days} days)")
    print(f"  Market Breadth (>30w SMA) : {cur_breadth:.1f}% "
          f"(min required: {cfg.min_mkt_breadth * 100:.0f}%)")
    print(f"  NMS Top-Quintile Universe : {int(tsnap['universe_pass'].sum())} Stage-2 leaders")

    signals, trades = scan_all(wk, cfg, results_map)

    cfg.outdir.mkdir(parents=True, exist_ok=True)
    this_week = (
        signals[signals["week"] == str(target)].copy()
        if not signals.empty else pd.DataFrame()
    )
    tag = "partial" if partial else "full"
    out_path = cfg.outdir / f"nms_vcp_signals_{wk_end}_{tag}.csv"

    if not this_week.empty:
        this_week = this_week.sort_values(["nms_score", "adtv_cr"], ascending=[False, False])
        this_week.insert(2, "week_ending", str(wk_end))
        this_week["near_results"] = [
            "unknown" if v is None or pd.isna(v) else bool(v)
            for v in this_week["near_results"]
        ]
        this_week.to_csv(out_path, index=False)
    else:
        pd.DataFrame(columns=["symbol", "week", "close"]).to_csv(out_path, index=False)

    print(f"\nThis week ({wk_end}): {len(this_week)} Unified NMS + VCP Breakout Signals")
    print(f"-> {out_path}")
    if not this_week.empty:
        show = this_week[[
            "symbol", "close", "base_high", "ext_above_pivot_pct",
            "nms_score", "nms_pct", "inv_vol_score", "true_vcp",
            "pullbacks", "dry_vol_mult", "brk_vol_mult", "adtv_cr", "near_results",
        ]]
        print(show.to_string(index=False))

    if cfg.backtest:
        if trades.empty:
            print("\nNo simulated trades in history — loosen the gates.")
            return
        bench = (
            wk[wk["universe_pass"]]
            .assign(week=lambda d: d["week"].astype(str))
            .groupby("week")["fwd_hold"]
            .mean()
        )
        print_backtest(trades, bench, cfg)
        tr_path = cfg.outdir / "nms_vcp_trades.csv"
        trades.sort_values("week").to_csv(tr_path, index=False)
        print(f"\n  All {len(trades)} simulated trades -> {tr_path}")


def main():
    p = argparse.ArgumentParser(description="Merged NMS Momentum + VCP Breakout Screen.")
    p.add_argument("--backtest", action="store_true", help="Run historical backtest.")
    # Liquidity & Universe
    p.add_argument("--min-turnover-cr", type=float, default=2.0, help="Min median weekly turnover in Rs Cr (default 2.0).")
    p.add_argument("--min-price", type=float, default=30.0, help="Min close price (default 30).")
    p.add_argument("--min-weeks", type=int, default=60, help="Min weeks listed (default 60).")
    p.add_argument("--min-nms-pct", type=float, default=0.80, help="Min NMS percentile rank (0.80 = top 20%%).")
    p.add_argument("--min-mkt-breadth", type=float, default=0.35, help="Min fraction of universe > 30w SMA (default 0.35).")
    # VCP Geometry & Volume
    p.add_argument("--base-len", type=int, default=20, help="Base lookback window in weeks (default 20).")
    p.add_argument("--max-base-depth", type=float, default=0.35, help="Max base depth fraction (default 0.35).")
    p.add_argument("--strict", action="store_true", help="Enforce strict shallower high-low pullbacks & flat top.")
    p.add_argument("--near-high-frac", type=float, default=0.90, help="Ceiling touch threshold vs base high (default 0.90).")
    p.add_argument("--min-ceiling-touches", type=int, default=2, help="Min weeks near base high (default 2).")
    p.add_argument("--min-pullbacks", type=int, default=2, help="Min successive pullbacks >=3%% (default 2).")
    p.add_argument("--max-final-pullback", type=float, default=10.0, help="Max final pullback depth %% (default 10.0).")
    p.add_argument("--max-dry-vol-mult", type=float, default=0.80, help="Max pre-breakout 3w avg vol vs 20w avg (default 0.80).")
    p.add_argument("--min-vol-mult", type=float, default=1.5, help="Min breakout week volume vs 20w avg (default 1.5).")
    p.add_argument("--min-close-strength", type=float, default=0.60, help="Min close position in weekly range (default 0.60).")
    p.add_argument("--max-ext-mult", type=float, default=1.08, help="Max close multiple above base high (default 1.08 = +8%%).")
    # Exits & Friction
    p.add_argument("--max-hold-weeks", type=int, default=36, help="Max holding weeks for trailing winners (default 36).")
    p.add_argument("--roundtrip-cost-pct", type=float, default=0.50, help="Indian STT + stamp + slippage %% (default 0.50).")
    p.add_argument("--complete-weeks-only", action="store_true", help="Skip incomplete current week.")
    p.add_argument("--include-etfs", action="store_true", help="Include ETFs.")
    p.add_argument("--outdir", type=Path, default=HERE / "data", help="Output directory.")
    run(p.parse_args())


if __name__ == "__main__":
    main()
