"""momentum_screen.py — NSE Nifty200 Momentum 30 scoring, run weekly.

WHY THIS SCREEN EXISTS
----------------------
Every other screen in this repo is a BREAKOUT TRIGGER: it waits for a price
event (a 60-day high, a VCP pivot, a volume thrust) and fires. All of them were
backtested here and none beat its own universe. This screen is a different
animal: a CROSS-SECTIONAL RANKING. It does not care whether a stock broke out
this week; it ranks the whole eligible universe on risk-adjusted momentum and
takes the top N. That is the form of momentum with the most published
out-of-sample evidence behind it, and — unlike anything else here — it is the
published rulebook of a live index that real fund houses track.

THE RULE IS NOT MINE
--------------------
The scoring below is NSE Indices' own "Normalized Momentum Score" from the
Nifty200 Momentum 30 methodology (Methodology Document, November 2026, section
18, pp. 193-196), transcribed as published:

    sigma_p  = annualised std. deviation of LOGNORMAL daily returns, 1 year
    MR12     = 12-month price return / sigma_p
    MR6      =  6-month price return / sigma_p
    Z12      = (MR12 - mean(MR12)) / std(MR12)     across the eligible universe
    Z6       = (MR6  - mean(MR6))  / std(MR6)      across the eligible universe
    WAZ      = 0.50 * Z12 + 0.50 * Z6
    NMS      = (1 + WAZ)        if WAZ >= 0
             = (1 - WAZ) ** -1  if WAZ <  0
    -> take the top 30 by NMS

As of November 2026 that index is tracked by ETFs from Aditya Birla Sun Life,
HDFC, ICICI Prudential, Kotak Mahindra and Motilal Oswal, plus domestic index
funds. So the scoring is not a backtest artefact someone invented; it is a
mandate that real money is run against.

WHERE WE DEVIATE — READ THIS BEFORE TRUSTING A RANK
---------------------------------------------------
1. UNIVERSE. The index draws from the Nifty 200 and additionally requires F&O
   membership. We have neither index membership nor the F&O list in the panel,
   so we proxy it with the most liquid `universe_size` stocks by median daily
   turnover. A proxy universe changes the mean and std of the momentum ratios,
   and therefore every z-score. Our ranks are NOT the index's ranks.
2. CADENCE. The index reconstitutes SEMI-ANNUALLY, in June and December. We
   recompute weekly because that is what this dashboard is for. Running a
   semi-annual rule weekly raises turnover sharply and is not what the index
   does — the scoring maths is theirs, the review cadence is ours.
3. ANCHOR. The index measures returns to the last trading day of month M-1.
   We measure to the as-of week's close so the screen moves every week.
4. WEIGHTS. The index weights by free-float market cap * NMS, capped at the
   lower of 5% or 5x the stock's float-cap weight. We have no float-cap data,
   so we rank only and assign no weights.
5. BUFFER. The index's turnover buffer (top 15 always in, existing holdings
   ranked past 45 always out) applies to maintaining a portfolio. We surface it
   as ENTER/HOLD/EXIT against last week's list when one is on disk.

Descriptive. Ranks are not advice, and see --backtest for what this actually
did on our own data.
"""
from __future__ import annotations

import argparse
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
PANEL = HERE / "data" / "panel.parquet"
STATE_DIR = HERE / "data" / "momentum"

TRADING_DAYS = 252

# ETFs, index funds and money-market instruments move on fund flows, not company
# momentum. They matter more here than in a breakout screen: this score DIVIDES
# by volatility, so a cash-like instrument (LIQUIDCASE: sigma ~0.001) turns a
# 2% drift into an enormous momentum ratio and takes rank 1. The index dodges
# this with its Nifty-200 + F&O eligibility rules, which we cannot reproduce, so
# we exclude by symbol pattern and floor sigma instead. Same list the weekly
# momentum screen uses — imported so the two screens cannot drift apart.
try:
    from weekly_momentum import ETF_RE
except Exception:                                     # pragma: no cover
    ETF_RE = re.compile(
        r"(?:BEES|ETF|IETF|LIQUID|GOLD|SILVER|NIFTY|SENSEX|BSE500|MOM100|MOMENTUM|"
        r"GILT|SDL|GSEC|BOND|CPSE|PSUBNK|MAFANG|HNGSNG|MID150|SML250|ALPHA|LOWVOL|"
        r"VALUE|QUAL|EQUAL|TOP10|TOP20|DIVOPP|CONSUM|INFRA|PHARMABEES)",
        re.I,
    )


@dataclass
class Config:
    top: int = 30
    universe_size: int = 200      # Nifty-200 proxy, by median daily turnover
    min_price: float = 30.0
    min_turnover_cr: float = 2.0
    min_history_days: int = TRADING_DAYS   # index wants >= 1 year listed
    hold_weeks: int = 4
    # Sigma is the DENOMINATOR of the momentum ratio, so anything with
    # near-zero volatility scores absurdly well. No real equity annualises
    # under ~15%; 10% is a floor that only catches cash-like instruments.
    min_sigma: float = 0.10
    exclude_etfs: bool = True


# ----------------------------------------------------------------- data loading
def load_panel(path: Path = PANEL) -> pd.DataFrame:
    if not path.exists():
        raise SystemExit(f"panel not found: {path} — run ingest_bhavcopy.py first")
    df = pd.read_parquet(path, columns=["date", "symbol", "open", "high", "low",
                                        "close", "volume", "turnover"])
    df["date"] = pd.to_datetime(df["date"])
    df["symbol"] = df["symbol"].astype(str).str.replace(".NS", "", regex=False)
    return df.sort_values(["symbol", "date"])


def _pivot(df: pd.DataFrame, col: str) -> pd.DataFrame:
    return df.pivot_table(index="date", columns="symbol", values=col, aggfunc="last")


def build_matrices(df: pd.DataFrame) -> dict:
    """Date x symbol matrices. Everything downstream is vectorised over these."""
    close = _pivot(df, "close").sort_index()
    opn = _pivot(df, "open").sort_index()
    tover = _pivot(df, "turnover").sort_index() / 1e7     # Rs crore
    logret = np.log(close / close.shift(1))
    return {"close": close, "open": opn, "turnover_cr": tover, "logret": logret}


# -------------------------------------------------------------- the NSE scoring
def _asof_row(close: pd.DataFrame, when: pd.Timestamp) -> pd.Series:
    """Closes as of the last trading day at or before `when`."""
    idx = close.index[close.index <= when]
    if len(idx) == 0:
        return pd.Series(dtype=float)
    return close.loc[idx[-1]]


def score_asof(M: dict, as_of: pd.Timestamp, cfg: Config) -> pd.DataFrame:
    """The Normalized Momentum Score for every eligible stock, as of `as_of`.

    Faithful to the published formula; the universe is our liquidity proxy.
    """
    close, tover, logret = M["close"], M["turnover_cr"], M["logret"]
    if as_of not in close.index:
        prior = close.index[close.index <= as_of]
        if len(prior) == 0:
            return pd.DataFrame()
        as_of = prior[-1]

    hist = close.loc[:as_of]
    px = hist.loc[as_of]

    # sigma_p: annualised std of lognormal daily returns over 1 year
    lr = logret.loc[:as_of].tail(TRADING_DAYS)
    sigma = lr.std(ddof=1) * np.sqrt(TRADING_DAYS)

    # 6m / 12m price returns, calendar-month offsets from the as-of close
    p6 = _asof_row(hist, as_of - pd.DateOffset(months=6))
    p12 = _asof_row(hist, as_of - pd.DateOffset(months=12))
    r6 = px / p6 - 1.0
    r12 = px / p12 - 1.0

    bars = hist.notna().sum()
    adtv = tover.loc[:as_of].tail(TRADING_DAYS).median()

    d = pd.DataFrame({"close": px, "sigma": sigma, "r6m": r6 * 100, "r12m": r12 * 100,
                      "bars": bars, "adtv_cr": adtv})
    d = d.dropna(subset=["close", "sigma", "r6m", "r12m"])
    d = d[(d["sigma"] >= cfg.min_sigma) & (d["close"] >= cfg.min_price)
          & (d["bars"] >= cfg.min_history_days)
          & (d["adtv_cr"] >= cfg.min_turnover_cr)]
    if cfg.exclude_etfs and not d.empty:
        d = d[~d.index.astype(str).str.contains(ETF_RE, na=False)]
    if d.empty:
        return d

    # Nifty-200 proxy: the most liquid `universe_size` names
    d = d.nlargest(min(cfg.universe_size, len(d)), "adtv_cr").copy()

    d["mr12"] = (d["r12m"] / 100) / d["sigma"]
    d["mr6"] = (d["r6m"] / 100) / d["sigma"]
    for src, z in (("mr12", "z12"), ("mr6", "z6")):
        sd = d[src].std(ddof=1)
        d[z] = 0.0 if (sd == 0 or not np.isfinite(sd)) else (d[src] - d[src].mean()) / sd

    d["waz"] = 0.5 * d["z12"] + 0.5 * d["z6"]
    d["nms"] = np.where(d["waz"] >= 0, 1 + d["waz"], 1.0 / (1.0 - d["waz"]))
    d = d.sort_values("nms", ascending=False)
    d["rank"] = np.arange(1, len(d) + 1)
    d.index.name = "symbol"
    return d.reset_index()


# ------------------------------------------------------------- weekly bookkeeping
def week_ends(close: pd.DataFrame) -> list[pd.Timestamp]:
    """Last trading day of each week present in the panel."""
    s = pd.Series(close.index, index=close.index)
    return list(s.resample("W-FRI").last().dropna())


# ---------------------------------------------------------------- saved baseline
#
# ENTER / EXIT / HOLD only mean anything against LAST week's list, so the state
# file keeps two slots: the week we last scored, and the week before it.
#
#     {"version": 2,
#      "as_of":      "2026-11-27", "ranks":      {...},   # latest scored week
#      "prev_as_of": "2026-11-20", "prev_ranks": {...}}   # the week before
#
# One slot cannot work here. The dashboard re-scores the same week on every page
# load, and a single-slot file would be overwritten by the first of those calls;
# from then on the week would be comparing against itself and every row would
# read HOLD, which is exactly the bug this shape fixes. With two slots the
# comparison is stable for the whole week and rolls forward only when a
# genuinely newer week is scored, so repeat calls are idempotent.

STATE_VERSION = 2


def _state_path(cfg: Config) -> Path:
    return STATE_DIR / f"top{cfg.top}_u{cfg.universe_size}.json"


def load_state(cfg: Config) -> dict:
    """Read the saved baseline. A v1 single-slot file is upgraded in memory."""
    p = _state_path(cfg)
    if not p.exists():
        return {}
    try:
        st = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(st, dict) or not st.get("as_of"):
        return {}
    if "prev_ranks" not in st:              # v1: one slot, nothing behind it
        st = {"version": STATE_VERSION, "as_of": st.get("as_of"),
              "ranks": st.get("ranks") or {}, "prev_as_of": None, "prev_ranks": {}}
    return st


def baseline_of(st: dict, as_of: str) -> tuple[str | None, dict]:
    """The list `as_of` should be compared against, and the week it came from.

    Re-scoring the week already stored reuses the week-BEFORE slot, so the
    answer does not drift as the week goes on. Scoring a newer week compares
    against the stored snapshot. A week older than what is stored (an explicit
    --as-of, a replay) has no baseline we can honestly use, so it gets none.
    """
    if not st:
        return None, {}
    stored = st.get("as_of")
    if as_of == stored:
        return st.get("prev_as_of"), (st.get("prev_ranks") or {})
    if as_of > stored:
        return stored, (st.get("ranks") or {})
    return None, {}


def save_state(cfg: Config, as_of: str, ranks: dict, st: dict | None = None) -> bool:
    """Roll the baseline forward to `as_of`; a no-op unless that is a newer week.

    Returns True only when the file was written. The write is atomic: the API
    saves on a cache miss, so two requests can land on this at once.
    """
    st = load_state(cfg) if st is None else st
    stored = (st or {}).get("as_of")
    if stored is not None and as_of <= stored:
        return False                        # same week or older: nothing to roll
    doc = {"version": STATE_VERSION, "as_of": as_of, "ranks": ranks,
           "prev_as_of": stored, "prev_ranks": (st or {}).get("ranks") or {}}
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    path = _state_path(cfg)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(doc, indent=1), encoding="utf-8")
    os.replace(tmp, path)
    return True


def apply_buffer(d: pd.DataFrame, prev: dict, cfg: Config) -> pd.DataFrame:
    """The index's own turnover buffer, surfaced as a per-row action.

    Top 15 are compulsory entries; an existing holding stays until its rank
    passes 45. With no prior list on disk every row is simply NEW.
    """
    prev_ranks = (prev or {}).get("ranks") or {}
    held = set(prev_ranks)
    always_in = max(1, cfg.top // 2)     # 15 when top is 30, as published
    drop_past = cfg.top + always_in      # 45 when top is 30

    def action(row):
        s, r = row["symbol"], row["rank"]
        if not prev_ranks:
            return "NEW"
        if s in held:
            return "HOLD" if r <= drop_past else "EXIT"
        return "ENTER" if r <= always_in else "WATCH"

    d = d.copy()
    d["action"] = d.apply(action, axis=1)
    # Keep this column as plain objects (int or None). Letting pandas infer it
    # turns a mix of ints and missing values into float64 with NaN, and NaN is
    # not None - the rank_change below would then try int(NaN) and blow up. That
    # only bites once a baseline exists, i.e. exactly when the feature works.
    d["prev_rank"] = pd.Series(
        [prev_ranks.get(sym) for sym in d["symbol"]], index=d.index, dtype=object)

    def rank_change(row):
        pr = row["prev_rank"]
        if pr is None or pd.isna(pr):
            return None
        return int(pr) - int(row["rank"])

    d["rank_change"] = pd.Series(
        [rank_change(r) for _, r in d.iterrows()], index=d.index, dtype=object)
    return d


def screen(cfg: Config, M: dict, as_of: pd.Timestamp | None = None,
           persist: bool | None = None) -> dict:
    """Score the universe and label each row against the saved baseline.

    A LIVE run (no explicit as_of) also rolls the baseline forward, so simply
    opening the screen each week is enough to keep ENTER/EXIT working — there is
    no separate bookkeeping step to forget. save_state ignores a week it has
    already stored, so the repeated calls a dashboard makes cost one comparison
    and no write. Pass persist=False to score without touching the file.
    """
    close = M["close"]
    if persist is None:
        persist = as_of is None             # only a live run may write
    if as_of is None:
        as_of = close.index.max()
    as_of_str = str(pd.Timestamp(as_of).date())
    scored = score_asof(M, pd.Timestamp(as_of), cfg)
    if scored.empty:
        return {"as_of": as_of_str, "rows": [], "n_universe": 0}

    st = load_state(cfg)
    base_as_of, base_ranks = baseline_of(st, as_of_str)
    top = scored.head(cfg.top).copy()
    # EXIT rows: previously held, now ranked past the buffer (or out of the universe)
    tail = scored[scored["symbol"].isin(set(base_ranks) - set(top["symbol"]))]
    table = apply_buffer(pd.concat([top, tail], ignore_index=True),
                         {"ranks": base_ranks}, cfg)
    table = table[(table["rank"] <= cfg.top) | (table["action"] == "EXIT")]

    saved = False
    if persist:
        saved = save_state(
            cfg, as_of_str,
            {str(sym): int(rk) for sym, rk in zip(top["symbol"], top["rank"])}, st)

    return {
        "as_of": as_of_str,
        "prev_as_of": base_as_of,           # the week we COMPARED against
        "baseline_saved": saved,            # True only when this call rolled it forward
        "n_universe": int(len(scored)),
        "universe_size": cfg.universe_size,
        "top": cfg.top,
        "rows": table.to_dict("records"),
        "scored": scored,
    }


# ----------------------------------------------------------------------- backtest
def backtest(cfg: Config, M: dict, min_universe: int = 100) -> pd.DataFrame | None:
    """Did the top-N momentum rank beat the universe it was drawn from?

    Same honesty rules the rest of this repo uses:
      - ENTRY at NEXT week's OPEN. You cannot fill at a close you are still
        computing the score from.
      - MEDIAN-to-MEDIAN. The screen's median pick against the median of the
        same eligible universe that week. Comparing a mean to a median flatters
        a right-skewed screen for free.
      - One observation per WEEK, so a single hot week cannot vote N times.
    """
    close, opn = M["close"], M["open"]
    wends = week_ends(close)
    if len(wends) < cfg.hold_weeks + 60:
        print("Not enough history to backtest.")
        return None

    rows = []
    for i, w in enumerate(wends):
        j = i + cfg.hold_weeks
        if j >= len(wends) - 1:
            break
        d = score_asof(M, w, cfg)
        if len(d) < min_universe:
            continue

        # entry: open of the first session after the signal week
        after = close.index[close.index > w]
        if len(after) == 0:
            break
        entry_day = after[0]
        exit_day = wends[j]

        ent = opn.loc[entry_day]
        ext = close.loc[exit_day]
        fwd = (ext / ent - 1.0) * 100

        d = d.assign(fwd=d["symbol"].map(fwd)).dropna(subset=["fwd"])
        if len(d) < min_universe:
            continue
        sel = d.head(cfg.top)
        if len(sel) < 5:
            continue
        rows.append((str(w.date()), len(sel), sel["fwd"].median(),
                     sel["fwd"].mean(), d["fwd"].median()))

    if not rows:
        print("Not enough history to backtest.")
        return None

    r = pd.DataFrame(rows, columns=["week", "n", "screen_med", "screen_mean", "universe_med"])
    r["excess"] = r["screen_med"] - r["universe_med"]

    print("\n" + "=" * 68)
    print(f"BACKTEST — Nifty200-Momentum-30 scoring, top {cfg.top} of a "
          f"{cfg.universe_size}-name liquid universe")
    print(f"           fwd {cfg.hold_weeks}w return, next-open entry, median-vs-median")
    print("=" * 68)
    print(f"  weeks tested             : {len(r)}  (avg {r['n'].mean():.0f} picks/week)")
    print(f"  screen MEDIAN pick       : {r['screen_med'].mean():+.2f}%   <-- headline")
    print(f"  universe MEDIAN          : {r['universe_med'].mean():+.2f}%")
    print(f"  average EDGE (med-med)   : {r['excess'].mean():+.2f}%")
    print(f"  weeks beating universe   : {(r['excess'] > 0).mean() * 100:.0f}%")
    print(f"  worst / best week edge   : {r['excess'].min():+.2f}% / {r['excess'].max():+.2f}%")
    print(f"  (screen MEAN pick, ref   : {r['screen_mean'].mean():+.2f}%  — skew gap "
          f"{r['screen_mean'].mean() - r['screen_med'].mean():+.2f}%)")
    print(f"\n  Period: {r['week'].iloc[0]} .. {r['week'].iloc[-1]}. Before costs and")
    print("  before the turnover a weekly cadence creates. Momentum's known failure")
    print(f"  mode is a sharp reversal, which a {cfg.hold_weeks}-week hold does not dodge.")
    return r


# --------------------------------------------------------------------------- CLI
def main() -> None:
    p = argparse.ArgumentParser(
        description="NSE Nifty200 Momentum 30 scoring (published rulebook), run weekly.")
    p.add_argument("--top", type=int, default=30, help="How many names to hold (default 30).")
    p.add_argument("--universe", type=int, default=200,
                   help="Nifty-200 proxy size, by median daily turnover (default 200).")
    p.add_argument("--min-price", type=float, default=30.0)
    p.add_argument("--min-turnover", type=float, default=2.0,
                   help="Min median daily turnover, Rs crore (default 2).")
    p.add_argument("--hold-weeks", type=int, default=4, help="Backtest hold, weeks (default 4).")
    p.add_argument("--min-sigma", type=float, default=0.10,
                   help="Min annualised vol; floors the ratio's denominator (default 0.10).")
    p.add_argument("--include-etfs", action="store_true",
                   help="Do not exclude ETFs/index/money-market symbols (they will win).")
    p.add_argument("--as-of", type=str, default=None, help="Score as of this date (YYYY-MM-DD).")
    p.add_argument("--backtest", action="store_true", help="Validate on history and exit.")
    p.add_argument("--no-save", action="store_true",
                   help="Score without rolling the saved baseline forward. A live run "
                        "saves by default; that is what makes next week show ENTER/EXIT.")
    a = p.parse_args()

    cfg = Config(top=a.top, universe_size=a.universe, min_price=a.min_price,
                 min_turnover_cr=a.min_turnover, hold_weeks=a.hold_weeks,
                 min_sigma=a.min_sigma, exclude_etfs=not a.include_etfs)

    print("Loading panel.parquet ...")
    M = build_matrices(load_panel())
    print(f"  {M['close'].shape[1]:,} symbols, {M['close'].shape[0]:,} sessions "
          f"through {M['close'].index.max().date()}")

    if a.backtest:
        backtest(cfg, M)
        return

    out = screen(cfg, M, pd.Timestamp(a.as_of) if a.as_of else None,
                 persist=False if (a.no_save or a.as_of) else None)
    if not out["rows"]:
        print("No eligible stocks.")
        return

    print(f"\nNormalized Momentum Score — as of {out['as_of']} "
          f"(eligible universe {out['n_universe']})")
    if out.get("prev_as_of"):
        print(f"  compared with the saved list from {out['prev_as_of']}")
    print(f"\n{'#':>3} {'symbol':12s} {'close':>9} {'r6m%':>7} {'r12m%':>7} {'sigma':>6} "
          f"{'z6':>6} {'z12':>6} {'NMS':>6} {'adtv':>7} {'action':>6} {'chg':>5}")
    for r in out["rows"]:
        chg = "" if r.get("rank_change") is None else f"{r['rank_change']:+d}"
        print(f"{r['rank']:>3} {r['symbol']:12s} {r['close']:>9.2f} {r['r6m']:>7.1f} "
              f"{r['r12m']:>7.1f} {r['sigma']:>6.2f} {r['z6']:>6.2f} {r['z12']:>6.2f} "
              f"{r['nms']:>6.2f} {r['adtv_cr']:>7.1f} {r.get('action',''):>6} {chg:>5}")

    print()
    if out.get("baseline_saved"):
        print(f"Baseline rolled forward to {out['as_of']} -> {_state_path(cfg)}")
        print("  Next week's run compares against it and shows ENTER/HOLD/EXIT.")
    elif a.no_save or a.as_of:
        print("Baseline left untouched (--no-save / --as-of).")
    else:
        print(f"Baseline already at {out['as_of']}; nothing to roll forward.")

    print("\nScoring is NSE Indices' published Nifty200 Momentum 30 formula; the universe,")
    print("the weekly cadence and the as-of anchor are ours. See the module docstring for")
    print("every deviation. Descriptive ranking, NOT advice. Run --backtest before trusting it.")


if __name__ == "__main__":
    main()
