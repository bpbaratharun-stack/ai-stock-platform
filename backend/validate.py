"""
validate.py — does the signal survive as a TRADEABLE strategy?

v2: the orientation diagnostic (IC) showed the model is strongly BACKWARDS in
this universe (reversal, not momentum). This version tests whether trading the
INVERTED signal actually makes money after the things that kill reversal
strategies: high turnover and real costs.

What it does:
    1. Generates out-of-sample predictions (purged walk-forward, as before).
    2. Reports IC orientation (and the inverted IC you'd actually trade).
    3. Simulates the inverted strategy with three turnover brakes:
         - EWMA smoothing of the score (stop churning on daily noise)
         - wide quintile buckets + a hysteresis hold-band (enter top 20%,
           only exit when a name drops out of the top 35%)
         - long-only by default (shorting NSE is hard/expensive)
       ...and charges a realistic round-trip cost per leg.
    4. For long-only, benchmarks against the equal-weight universe so you see
       ALPHA, not just market drift.

Run:  python validate.py
Out:  printed summary + validation_report.png

Flip the knobs below to explore (LONG_ONLY, costs, smoothing, hold-band).
"""

from __future__ import annotations
import numpy as np
import pandas as pd

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

import universal_trainer as ut

# ---------------------------------------------------------------------------
# Model / OOS config
# ---------------------------------------------------------------------------
N_FOLDS    = 5
N_GRADES   = 8
CAT_COLS   = ["sector", "mcap_bucket", "exchange"]
PARAMS = dict(objective="rank:ndcg", tree_method="hist", eta=0.05, max_depth=6,
              subsample=0.8, colsample_bytree=0.8, eval_metric="ndcg")
NUM_ROUNDS     = 300
PERIODS_PER_YR = 252 / ut.HORIZON

# ---------------------------------------------------------------------------
# Strategy config  (these are the knobs to experiment with)
# ---------------------------------------------------------------------------
INVERT         = True     # model is backwards -> trade against its ranking
LONG_ONLY      = True     # shorting NSE is impractical; long the reversal winners
ROUND_TRIP_BPS = 55       # realistic per-leg round trip (STT+brokerage+stamp+GST+impact)
SMOOTH_DAYS    = 5        # EWMA span on the score per symbol -> less churn
ENTRY_PCT      = 0.20     # enter the book if in the top 20% of the (inverted) score
EXIT_PCT       = 0.35     # only exit when it falls out of the top 35% (hysteresis band)


# ---------------------------------------------------------------------------
# Prep + OOS predictions (unchanged)
# ---------------------------------------------------------------------------
def prepare() -> pd.DataFrame:
    panel = pd.read_parquet("data/panel.parquet")
    df = ut.filter_universe(panel)
    df = ut.build_features(df)
    df = ut.cross_sectional_normalize(df, ut.FEATURE_COLS)
    df = ut.add_labels(df)
    df["relevance"] = (df.groupby("date")["fwd_rank"]
                         .transform(lambda s: (s * N_GRADES).clip(upper=N_GRADES - 1e-9))
                         .astype(int))
    for c in CAT_COLS:
        df[c] = df[c].astype("category")
    return df.sort_values("date").reset_index(drop=True)


def _train_predict(tr: pd.DataFrame, val: pd.DataFrame) -> np.ndarray:
    import xgboost as xgb
    cols = ut.FEATURE_COLS + CAT_COLS
    dtr = xgb.DMatrix(tr[cols], label=tr["relevance"], enable_categorical=True)
    dtr.set_group(tr.groupby("date").size().values)
    booster = xgb.train(PARAMS, dtr, num_boost_round=NUM_ROUNDS)
    return booster.predict(xgb.DMatrix(val[cols], enable_categorical=True))


def oos_predictions(df: pd.DataFrame) -> pd.DataFrame:
    parts = []
    for k, (tr_dates, val_dates) in enumerate(ut.walk_forward_dates(df["date"].values, N_FOLDS), 1):
        tr  = df[df["date"].isin(tr_dates)].sort_values("date")
        val = df[df["date"].isin(val_dates)].sort_values("date")
        if tr.empty or val.empty:
            continue
        print(f"  fold {k}: train {len(tr):,} -> predict {len(val):,}")
        part = val[["date", "symbol", "fwd_ret"]].copy()
        part["pred"] = _train_predict(tr, val)
        parts.append(part)
    if not parts:
        raise SystemExit("No out-of-sample folds produced.")
    return pd.concat(parts, ignore_index=True)


# ---------------------------------------------------------------------------
# IC orientation
# ---------------------------------------------------------------------------
def ic_orientation(oos: pd.DataFrame) -> dict:
    ic = oos.groupby("date").apply(
        lambda g: g["pred"].corr(g["fwd_ret"], method="spearman")).dropna()
    return {"mean_ic": ic.mean(), "icir_ann": (ic.mean() / ic.std() * np.sqrt(PERIODS_PER_YR))
            if ic.std() else float("nan"), "n": len(ic)}


# ---------------------------------------------------------------------------
# Realistic strategy simulation (inverted, smoothed, hysteresis, costed)
# ---------------------------------------------------------------------------
def simulate(oos: pd.DataFrame) -> pd.DataFrame:
    oos = oos.sort_values(["symbol", "date"]).copy()
    oos["sig"] = -oos["pred"] if INVERT else oos["pred"]
    # smooth the score per symbol so we don't churn on daily noise
    oos["sig_s"] = oos.groupby("symbol")["sig"].transform(
        lambda s: s.ewm(span=SMOOTH_DAYS, adjust=False).mean())
    oos["rank_pct"] = oos.groupby("date")["sig_s"].rank(pct=True)

    dates = sorted(oos["date"].unique())[::ut.HORIZON]   # non-overlapping holds
    long_b: set = set()
    short_b: set = set()
    rows = []
    for d in dates:
        snap = oos[oos["date"] == d]
        if snap.empty:
            continue
        # LONG book with hysteresis (enter top ENTRY_PCT, hold until out of EXIT_PCT)
        enter_l = set(snap[snap["rank_pct"] >= 1 - ENTRY_PCT]["symbol"])
        keep_l  = set(snap[snap["rank_pct"] >= 1 - EXIT_PCT]["symbol"])
        new_l = (long_b & keep_l) | enter_l
        l_ret = snap[snap["symbol"].isin(new_l)]["fwd_ret"].mean() if new_l else 0.0
        to_l  = len(new_l - long_b) / max(len(new_l), 1)

        if LONG_ONLY:
            gross, cost, turn = l_ret, to_l * (ROUND_TRIP_BPS / 1e4), to_l
        else:
            enter_s = set(snap[snap["rank_pct"] <= ENTRY_PCT]["symbol"])
            keep_s  = set(snap[snap["rank_pct"] <= EXIT_PCT]["symbol"])
            new_s = (short_b & keep_s) | enter_s
            s_ret = snap[snap["symbol"].isin(new_s)]["fwd_ret"].mean() if new_s else 0.0
            to_s  = len(new_s - short_b) / max(len(new_s), 1)
            gross = l_ret - s_ret
            cost  = (to_l + to_s) * (ROUND_TRIP_BPS / 1e4)
            turn  = (to_l + to_s) / 2
            short_b = new_s

        rows.append({"date": d, "gross": gross, "cost": cost, "net": gross - cost,
                     "bench": snap["fwd_ret"].mean(), "turnover": turn,
                     "n_long": len(new_l)})
        long_b = new_l
    return pd.DataFrame(rows).set_index("date")


def annualize(s: pd.Series) -> dict:
    return {"ret": s.mean() * PERIODS_PER_YR,
            "sharpe": (s.mean() / s.std() * np.sqrt(PERIODS_PER_YR)) if s.std() else float("nan")}


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------
def main():
    print("Preparing features + labels...")
    df = prepare()
    print(f"Generating out-of-sample predictions ({N_FOLDS} folds)...")
    oos = oos_predictions(df)

    ico = ic_orientation(oos)
    sim = simulate(oos)

    g, n, b = annualize(sim["gross"]), annualize(sim["net"]), annualize(sim["bench"])
    mode = "LONG-ONLY" if LONG_ONLY else "LONG-SHORT"

    print("\n" + "=" * 60)
    print("  SIGNAL ORIENTATION")
    print("=" * 60)
    print(f"  Raw model IC     : {ico['mean_ic']:+.4f}  (negative = backwards)")
    print(f"  INVERTED IC      : {-ico['mean_ic']:+.4f}  (what you'd actually trade)")
    print(f"  Inverted ICIR ann: {-ico['icir_ann']:+.2f}")
    print(f"  Trading signal   : {'INVERTED' if INVERT else 'AS-IS'}")

    print("\n" + "=" * 60)
    print(f"  REALISTIC STRATEGY  ({mode})")
    print("=" * 60)
    print(f"  Smoothing {SMOOTH_DAYS}d | enter top {ENTRY_PCT:.0%} / exit {EXIT_PCT:.0%} | "
          f"cost {ROUND_TRIP_BPS}bps/leg")
    print(f"  Avg turnover/rebalance : {sim['turnover'].mean():.1%}   "
          f"(was ~65% before brakes)")
    print(f"  Avg names held         : {sim['n_long'].mean():.0f}")
    print(f"  Gross  ann return {g['ret']*100:+.1f}%   Sharpe {g['sharpe']:+.2f}")
    print(f"  Net    ann return {n['ret']*100:+.1f}%   Sharpe {n['sharpe']:+.2f}")
    if LONG_ONLY:
        alpha = sim["net"] - sim["bench"]
        a = annualize(alpha)
        print(f"  Benchmark (eq-wt universe) ann: {b['ret']*100:+.1f}%")
        print(f"  NET ALPHA vs universe     ann: {a['ret']*100:+.1f}%   Sharpe {a['sharpe']:+.2f}")
        print("  ^ this is the number that matters: are you beating just holding everything?")

    print("\n  VERDICT GUIDE:")
    print("  - Net Sharpe (or net alpha Sharpe) > ~1 with this turnover -> tradeable signal.")
    print("  - Net positive but alpha ~0 -> you're just capturing market beta, not skill.")
    print("  - Gross strong but net/alpha dead -> reversal too costly to trade here.")

    # plot
    fig, ax = plt.subplots(figsize=(11, 5))
    cn = (1 + sim["net"]).cumprod()
    ax.plot(cn.index, cn.values, label=f"strategy net ({mode})", color="#00b386", lw=2)
    if LONG_ONLY:
        cb = (1 + sim["bench"]).cumprod()
        ax.plot(cb.index, cb.values, label="equal-weight universe", color="#888", lw=1.4, ls="--")
    ax.axhline(1, color="#aaa", lw=0.7)
    ax.set_title(f"Inverted strategy, net of {ROUND_TRIP_BPS}bps — growth of 1")
    ax.legend(); ax.set_ylabel("growth of 1")
    fig.tight_layout(); fig.savefig("validation_report.png", dpi=120)
    print("\nChart written to validation_report.png")


if __name__ == "__main__":
    main()
