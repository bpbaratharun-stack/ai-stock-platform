"""
score_universe.py — the glue between the trained model and the live server.

Closes the loop:
    panel.parquet  --(features + model)-->  scores.parquet  --(read by)-->  main.py

It imports the trainer's EXACT feature functions (build_features,
cross_sectional_normalize, filter_universe) so the features used at scoring
time are identical to training time — no train/serve skew.

Two commands, reflecting the right cadence:
    python score_universe.py fit     # refit the final model on ALL history (weekly)
    python score_universe.py score   # score the latest day -> scores.parquet (daily)
    python score_universe.py all      # both

Why two steps: cross-validated training (in universal_trainer.py) ESTIMATES
performance. For deployment you refit one final model on all data, then score
each new day from that saved model. You don't retrain every day.

Install:
    pip install xgboost pandas pyarrow

Prereqs:
    - data/panel.parquet exists (run ingest_bhavcopy.py first)
    - universal_trainer.py is importable (same folder) with load_panel() wired
      to read data/panel.parquet
"""

from __future__ import annotations
import os
import sys

import numpy as np
import pandas as pd

import universal_trainer as ut   # reuse the trainer's feature pipeline verbatim

PANEL_PATH  = "data/panel.parquet"
MODEL_PATH  = "models/xgb_universal.json"
SCORES_PATH = "data/scores.parquet"

CAT_COLS = ["sector", "mcap_bucket", "exchange"]


def _load_panel() -> pd.DataFrame:
    if not os.path.exists(PANEL_PATH):
        raise SystemExit(f"{PANEL_PATH} not found — run ingest_bhavcopy.py first.")
    return pd.read_parquet(PANEL_PATH)


# ---------------------------------------------------------------------------
# FIT — refit one final model on ALL history, save it (run weekly)
# ---------------------------------------------------------------------------
def fit_final_model() -> None:
    import xgboost as xgb

    panel = _load_panel()
    df = ut.filter_universe(panel)
    df = ut.build_features(df)                       # populates ut.FEATURE_COLS
    df = ut.cross_sectional_normalize(df, ut.FEATURE_COLS)
    df = ut.add_labels(df)                           # gives fwd_rank, drops tail/NaN

    df = df.sort_values("date")

    # lambdarank needs INTEGER relevance grades, not a continuous percentile.
    # Bucket each day's forward return into 8 ordinal grades (0..7).
    N_GRADES = 8
    df["relevance"] = (df.groupby("date")["fwd_rank"]
                         .transform(lambda s: (s * N_GRADES).clip(upper=N_GRADES - 1e-9))
                         .astype(int))

    X_cols = ut.FEATURE_COLS + CAT_COLS
    for c in CAT_COLS:
        df[c] = df[c].astype("category")

    dtrain = xgb.DMatrix(df[X_cols], label=df["relevance"], enable_categorical=True)
    dtrain.set_group(df.groupby("date").size().values)   # one ranking group per day

    params = dict(objective="rank:ndcg", tree_method="hist", eta=0.03,
                  max_depth=6, subsample=0.8, colsample_bytree=0.8, eval_metric="ndcg")
    booster = xgb.train(params, dtrain, num_boost_round=400)

    os.makedirs(os.path.dirname(MODEL_PATH), exist_ok=True)
    booster.save_model(MODEL_PATH)
    print(f"[fit] final model trained on {len(df):,} rows, saved to {MODEL_PATH}.")


# ---------------------------------------------------------------------------
# SCORE — score the latest day(s) from the saved model (run daily)
# ---------------------------------------------------------------------------
def score_latest(n_dates: int = 2) -> None:
    import xgboost as xgb

    if not os.path.exists(MODEL_PATH):
        raise SystemExit(f"{MODEL_PATH} not found — run `python score_universe.py fit` first.")

    booster = xgb.Booster()
    booster.load_model(MODEL_PATH)

    panel = _load_panel()
    df = ut.filter_universe(panel)
    raw = ut.build_features(df)                      # RAW features (for display values)
    norm = ut.cross_sectional_normalize(raw, ut.FEATURE_COLS)  # ranked (for the model)

    # restrict to the last n_dates scored dates (need 2 to get rank_delta)
    dates = sorted(norm["date"].unique())[-n_dates:]
    norm = norm[norm["date"].isin(dates)].copy()
    raw  = raw[raw["date"].isin(dates)].copy()

    norm = norm.dropna(subset=ut.FEATURE_COLS)
    for c in CAT_COLS:
        norm[c] = norm[c].astype("category")

    dm = xgb.DMatrix(norm[ut.FEATURE_COLS + CAT_COLS], enable_categorical=True)
    norm["score"] = booster.predict(dm)
    norm["rank_pct"] = norm.groupby("date")["score"].rank(pct=True)

    # rank_delta: change in percentile vs the previous scored day
    piv = norm.pivot_table(index="symbol", columns="date", values="rank_pct")
    if len(dates) >= 2:
        delta = (piv[dates[-1]] - piv[dates[-2]]).rename("rank_delta")
    else:
        delta = pd.Series(np.nan, index=piv.index, name="rank_delta")

    latest = dates[-1]
    cur = norm[norm["date"] == latest][["symbol", "date", "score", "rank_pct"]]
    disp = raw[raw["date"] == latest][
        ["symbol", "sector", "exchange", "close", "rsi_14", "mom_63"]
    ]

    out = (cur.merge(disp, on="symbol", how="left")
              .merge(delta, on="symbol", how="left"))

    scores = pd.DataFrame({
        "date":      out["date"],
        "symbol":    out["symbol"],
        "name":      out["symbol"].str.replace(".NS", "", regex=False),  # TODO: real names
        "sector":    out["sector"],
        "exchange":  out["exchange"],
        "price":     out["close"].round(2),
        "rsi":       out["rsi_14"].round(2),
        "ret_3m":    (out["mom_63"] * 100).round(2),     # percent, to match server's alpha calc
        "score":     out["score"].round(6),
        "rank_pct":  out["rank_pct"].round(6),
        "rank_delta": out["rank_delta"].round(6),
        # "ret_pred": optional — fill from the LSTM regressor if you score it too
    }).dropna(subset=["price", "rank_pct"])

    os.makedirs(os.path.dirname(SCORES_PATH), exist_ok=True)
    scores.to_parquet(SCORES_PATH, index=False)
    d = pd.to_datetime(latest).date()
    print(f"[score] wrote {SCORES_PATH}: {len(scores):,} symbols scored as of {d}.")
    print("        -> POST /admin/reload on the server to pick it up.")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "all"
    if cmd in ("fit", "all"):
        fit_final_model()
    if cmd in ("score", "all"):
        score_latest()
