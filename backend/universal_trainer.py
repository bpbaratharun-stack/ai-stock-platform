"""
Universal NSE+BSE trainer — POOLED (global) models for XGBoost and LSTM.

Core idea: ONE model for the whole universe, not one model per stock.
Stock identity is handled via categorical features (XGBoost) and a learned
embedding (LSTM). Features are normalized CROSS-SECTIONALLY (within each date)
so a value means the same thing across a Rs.50 and a Rs.5000 stock.

This is a reference architecture, not a turnkey script. Wire your own data
source into `load_panel()`. Designed for ~1,000-2,000 liquid names after
filtering, daily bars.

Pipeline:
    raw bhavcopy panel -> adjust -> liquidity filter -> features
    -> cross-sectional normalization -> labels -> purged walk-forward CV
    -> train XGBoost (ranking) and/or LSTM (embedding) -> evaluate by IC
"""

from __future__ import annotations
import numpy as np
import pandas as pd

# ----------------------------------------------------------------------------
# 0. CONFIG
# ----------------------------------------------------------------------------
HORIZON = 21                # forward-return label horizon (trading days)
SEQ_LEN = 60               # LSTM lookback window
EMBARGO = HORIZON          # gap (days) between train and validation folds
MIN_TURNOVER = 1e7         # ~Rs.1cr avg daily turnover liquidity floor
MIN_PRICE = 10.0
MIN_HISTORY = 250          # require ~1y of bars

FEATURE_COLS: list[str] = []   # filled in by build_features()


# ----------------------------------------------------------------------------
# 1. DATA LOADING  (PLUG YOUR SOURCE HERE)
# ----------------------------------------------------------------------------
def load_panel() -> pd.DataFrame:
    """
    Return a long panel with columns:
        ['date', 'symbol', 'exchange', 'sector', 'mcap_bucket',
         'open','high','low','close','volume','turnover']
    'close' must already be adjusted for splits/bonuses/dividends.

    Recommended: accumulate NSE + BSE bhavcopy into partitioned parquet and
    read with polars/duckdb, then hand a pandas frame to this trainer.
    Libraries: jugaad-data, nsepython, bsedata.
    """
    raise NotImplementedError("Wire your bhavcopy/parquet store here.")


# ----------------------------------------------------------------------------
# 2. UNIVERSE FILTERING
# ----------------------------------------------------------------------------
def filter_universe(df: pd.DataFrame) -> pd.DataFrame:
    df = df.sort_values(["symbol", "date"])
    adv = df.groupby("symbol")["turnover"].transform(
        lambda s: s.rolling(20, min_periods=20).mean()
    )
    hist = df.groupby("symbol")["close"].transform("count")
    keep = (adv >= MIN_TURNOVER) & (df["close"] >= MIN_PRICE) & (hist >= MIN_HISTORY)
    return df[keep].copy()


# ----------------------------------------------------------------------------
# 3. FEATURES (point-in-time, lagged — NO lookahead)
# ----------------------------------------------------------------------------
def build_features(df: pd.DataFrame) -> pd.DataFrame:
    g = df.groupby("symbol", group_keys=False)
    out = df.copy()

    out["ret_1"]  = g["close"].pct_change(1)
    out["ret_5"]  = g["close"].pct_change(5)
    out["ret_21"] = g["close"].pct_change(21)
    out["mom_63"] = g["close"].pct_change(63)
    out["vol_21"] = out.groupby("symbol")["ret_1"].transform(lambda s: s.rolling(21).std())
    ma20 = g["close"].transform(lambda s: s.rolling(20).mean())
    ma50 = g["close"].transform(lambda s: s.rolling(50).mean())
    out["px_ma20"] = out["close"] / ma20 - 1.0
    out["px_ma50"] = out["close"] / ma50 - 1.0
    out["vol_chg"] = g["volume"].transform(lambda s: s / s.rolling(20).mean() - 1.0)

    # RSI(14)
    delta = g["close"].diff()
    up = delta.clip(lower=0).groupby(df["symbol"]).transform(lambda s: s.rolling(14).mean())
    dn = (-delta.clip(upper=0)).groupby(df["symbol"]).transform(lambda s: s.rolling(14).mean())
    out["rsi_14"] = 100 - 100 / (1 + up / (dn + 1e-9))

    # extension/reversal: distance below the 63-day high (<= 0). ~0 means pinned
    # at its high (blow-off, reversal-prone); more negative = already pulled back.
    out["dist_high_63"] = (
        out["close"]
        / out.groupby("symbol")["close"].transform(lambda s: s.rolling(63, min_periods=20).max())
        - 1.0
    )

    global FEATURE_COLS
    FEATURE_COLS = ["ret_1", "ret_5", "ret_21", "mom_63", "vol_21",
                    "px_ma20", "px_ma50", "vol_chg", "rsi_14", "dist_high_63"]
    return out


def cross_sectional_normalize(df: pd.DataFrame, cols: list[str]) -> pd.DataFrame:
    """Rank-normalize each feature WITHIN each date -> [-0.5, 0.5]-ish.
    This is what makes one pooled model valid across the whole universe."""
    out = df.copy()
    for c in cols:
        r = out.groupby("date")[c].rank(pct=True)
        out[c] = r - 0.5
    return out


# ----------------------------------------------------------------------------
# 4. LABELS
# ----------------------------------------------------------------------------
def add_labels(df: pd.DataFrame) -> pd.DataFrame:
    out = df.sort_values(["symbol", "date"]).copy()
    fwd = out.groupby("symbol")["close"].transform(
        lambda s: s.shift(-HORIZON) / s - 1.0
    )
    out["fwd_ret"] = fwd
    # cross-sectional rank label: what you actually trade
    out["fwd_rank"] = out.groupby("date")["fwd_ret"].rank(pct=True)
    return out.dropna(subset=FEATURE_COLS + ["fwd_ret"])


# ----------------------------------------------------------------------------
# 5. PURGED + EMBARGOED WALK-FORWARD SPLITS
# ----------------------------------------------------------------------------
def walk_forward_dates(dates: np.ndarray, n_folds: int = 5):
    """Yield (train_dates, val_dates) with an embargo gap so the HORIZON-day
    label windows don't leak from train into validation."""
    udates = np.sort(np.unique(dates))
    fold = len(udates) // (n_folds + 1)
    for k in range(1, n_folds + 1):
        tr_end = k * fold
        val_beg = tr_end + EMBARGO
        val_end = val_beg + fold
        if val_end > len(udates):
            break
        yield udates[:tr_end], udates[val_beg:val_end]


def information_coefficient(pred: np.ndarray, actual: np.ndarray,
                            dates: np.ndarray) -> float:
    """Mean daily rank-correlation between prediction and realized return.
    This is the metric that predicts whether the model makes money."""
    dfx = pd.DataFrame({"p": pred, "a": actual, "d": dates})
    ic = dfx.groupby("d").apply(lambda x: x["p"].corr(x["a"], method="spearman"))
    return float(ic.mean())


# ----------------------------------------------------------------------------
# 6. XGBOOST  (pooled, ranking objective, date = query group)
# ----------------------------------------------------------------------------
def train_xgboost(df: pd.DataFrame):
    import xgboost as xgb

    cat_cols = ["sector", "mcap_bucket", "exchange"]
    X_cols = FEATURE_COLS + cat_cols
    df = df.copy()
    for c in cat_cols:
        df[c] = df[c].astype("category")

    ic_scores = []
    booster = None
    for tr_dates, val_dates in walk_forward_dates(df["date"].values):
        tr = df[df["date"].isin(tr_dates)].sort_values("date")
        val = df[df["date"].isin(val_dates)].sort_values("date")

        dtr = xgb.DMatrix(tr[X_cols], label=tr["fwd_rank"],
                          enable_categorical=True)
        dtr.set_group(tr.groupby("date").size().values)        # one query per day
        dval = xgb.DMatrix(val[X_cols], label=val["fwd_rank"],
                           enable_categorical=True)

        params = dict(objective="rank:ndcg", tree_method="hist",
                      eta=0.03, max_depth=6, subsample=0.8,
                      colsample_bytree=0.8, eval_metric="ndcg")
        booster = xgb.train(params, dtr, num_boost_round=400,
                            evals=[(dval, "val")], verbose_eval=False)

        pred = booster.predict(dval)
        ic_scores.append(information_coefficient(
            pred, val["fwd_ret"].values, val["date"].values))

    print(f"[XGBoost] mean IC across folds: {np.mean(ic_scores):.4f}")
    return booster, ic_scores


# ----------------------------------------------------------------------------
# 7. LSTM  (pooled, with learned stock + sector embeddings)
# ----------------------------------------------------------------------------
def make_sequences(df: pd.DataFrame, sym_to_id: dict, sec_to_id: dict):
    """Build (seq_features, stock_id, sector_id, label) windows across ALL
    stocks. For large universes precompute and cache to .npy/memmap."""
    Xs, sids, secs, ys = [], [], [], []
    for sym, grp in df.sort_values("date").groupby("symbol"):
        feats = grp[FEATURE_COLS].values
        labels = grp["fwd_rank"].values
        sid = sym_to_id[sym]
        sec = sec_to_id[grp["sector"].iloc[0]]
        for i in range(SEQ_LEN, len(grp)):
            if np.isnan(labels[i]):
                continue
            Xs.append(feats[i - SEQ_LEN:i])
            sids.append(sid); secs.append(sec); ys.append(labels[i])
    return (np.asarray(Xs, np.float32), np.asarray(sids),
            np.asarray(secs), np.asarray(ys, np.float32))


def train_lstm(df: pd.DataFrame, epochs: int = 10):
    import torch
    import torch.nn as nn
    from torch.utils.data import DataLoader, TensorDataset

    syms = df["symbol"].unique();  secs = df["sector"].unique()
    sym_to_id = {s: i for i, s in enumerate(syms)}
    sec_to_id = {s: i for i, s in enumerate(secs)}

    class GlobalLSTM(nn.Module):
        def __init__(self, n_feat, n_sym, n_sec, hid=64,
                     sym_dim=16, sec_dim=8):
            super().__init__()
            self.sym_emb = nn.Embedding(n_sym, sym_dim)
            self.sec_emb = nn.Embedding(n_sec, sec_dim)
            self.lstm = nn.LSTM(n_feat, hid, num_layers=2,
                                batch_first=True, bidirectional=True,
                                dropout=0.2)
            self.head = nn.Sequential(
                nn.Linear(hid * 2 + sym_dim + sec_dim, 64),
                nn.ReLU(), nn.Dropout(0.2), nn.Linear(64, 1))

        def forward(self, x, sid, sec):
            _, (h, _) = self.lstm(x)
            h = torch.cat([h[-2], h[-1]], dim=1)          # both directions
            z = torch.cat([h, self.sym_emb(sid), self.sec_emb(sec)], dim=1)
            return self.head(z).squeeze(-1)

    dev = "cuda" if torch.cuda.is_available() else "cpu"
    model = GlobalLSTM(len(FEATURE_COLS), len(syms), len(secs)).to(dev)
    opt = torch.optim.Adam(model.parameters(), lr=1e-3)

    folds = list(walk_forward_dates(df["date"].values))
    ic_scores = []
    for tr_dates, val_dates in folds:
        tr = df[df["date"].isin(tr_dates)]
        val = df[df["date"].isin(val_dates)]
        Xtr, str_, sectr, ytr = make_sequences(tr, sym_to_id, sec_to_id)
        Xv, sv, secv, yv = make_sequences(val, sym_to_id, sec_to_id)
        if len(Xtr) == 0 or len(Xv) == 0:
            continue

        dl = DataLoader(TensorDataset(
            torch.tensor(Xtr), torch.tensor(str_), torch.tensor(sectr),
            torch.tensor(ytr)), batch_size=512, shuffle=True)

        model.train()
        for _ in range(epochs):
            for xb, sb, scb, yb in dl:
                xb, sb, scb, yb = (t.to(dev) for t in (xb, sb, scb, yb))
                opt.zero_grad()
                pred = model(xb, sb, scb)
                # correlation-oriented loss aligns with trading (IC) better
                loss = -_pearson(pred, yb) + 0.1 * nn.functional.mse_loss(pred, yb)
                loss.backward(); opt.step()

        model.eval()
        with torch.no_grad():
            pv = model(torch.tensor(Xv).to(dev),
                       torch.tensor(sv).to(dev),
                       torch.tensor(secv).to(dev)).cpu().numpy()
        # IC needs date alignment; rebuild val date vector per sequence:
        # (left as exercise — store dates alongside make_sequences in practice)
        ic_scores.append(np.corrcoef(pv, yv)[0, 1])

    print(f"[LSTM] mean rank-corr across folds: {np.nanmean(ic_scores):.4f}")
    return model, ic_scores


def _pearson(a, b):
    import torch
    a = a - a.mean(); b = b - b.mean()
    return (a * b).sum() / (a.norm() * b.norm() + 1e-8)


# ----------------------------------------------------------------------------
# 8. DRIVER
# ----------------------------------------------------------------------------
def main():
    panel = load_panel()
    panel = filter_universe(panel)
    panel = build_features(panel)
    panel = cross_sectional_normalize(panel, FEATURE_COLS)
    panel = add_labels(panel)

    train_xgboost(panel)
    train_lstm(panel)


if __name__ == "__main__":
    main()
