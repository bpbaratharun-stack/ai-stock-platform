#!/usr/bin/env python3
"""swing_setups_live.py — the live side of swing_setups_backtest.py for the two
setups put on the dashboard for a forward test: the moving-average pullback and
the Fibonacci retracement.

Same detectors, same stop / target / exit engine as the backtest, so the live
book measures exactly what was backtested:

  - TODAY    signals that fired on the panel's newest bar (buy at the next open)
  - FORWARD  every signal since FORWARD_START, traded mechanically on the daily
             bars as they arrive: entry next open, stop / target intraday, time
             stop after MAX_HOLD sessions, 0.25% costs. No clicks, no picking.

Signals are FROZEN the first time they are seen (data/swing_forward.json), so a
later data correction can't quietly rewrite the forward record. The book only
moves when the panel moves: run refresh_data.bat after each close.

    ./venv/Scripts/python.exe swing_setups_live.py pullback
    ./venv/Scripts/python.exe swing_setups_live.py fib
NOT advice: the backtest found no edge for either; this is the out-of-sample check.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import numpy as np
import pandas as pd

import swing_setups_backtest as sb

HERE = Path(__file__).parent
FROZEN = HERE / "data" / "swing_forward.json"
FORWARD_START = "2026-12-21"        # first signal day of the two-week live test
FORWARD_END = "2027-01-01"          # last signal day; trades opened by then run to their exit
MAX_HOLD = 30
LIVE_SETUPS = ("pullback", "fib")
WINDOW_DAYS = 760                   # ~500 sessions: enough for the 200-SMA and swing pivots

# The full-panel backtest (2022-01 -> 2026-12, run 2026-12-20) the forward test is checked against.
BACKTEST = {
    "pullback": dict(trades=9305, win=55.5, avg_r=-0.01, net_r=-0.06, net_pct=-0.25, edge=-0.14,
                     days=8.2, verdict="no edge"),
    "fib": dict(trades=3985, win=52.7, avg_r=0.00, net_r=-0.02, net_pct=-0.16, edge=-0.29,
                days=17.4, verdict="no edge (about break-even once unadjusted splits are removed)"),
}


class _Cfg:
    def __init__(self, min_price=30.0, min_turnover_cr=2.0):
        self.min_price, self.min_turnover_cr = min_price, min_turnover_cr


def _load_frozen() -> dict:
    try:
        with open(FROZEN, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
        return doc if isinstance(doc.get("signals"), list) else {"signals": []}
    except (OSError, ValueError):
        return {"signals": []}


def _save_frozen(doc: dict) -> None:
    FROZEN.parent.mkdir(parents=True, exist_ok=True)
    tmp = str(FROZEN) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=1)
    os.replace(tmp, FROZEN)


def _r(x, nd=2):
    return None if x is None or not np.isfinite(x) else round(float(x), nd)


def build(setup: str, min_price: float = 30.0, min_turnover_cr: float = 2.0, panel: Path | None = None) -> dict:
    if setup not in LIVE_SETUPS:
        raise ValueError(f"setup must be one of {LIVE_SETUPS}")
    cfg = _Cfg(min_price, min_turnover_cr)
    path = panel or sb.PANEL
    cols = ["date", "symbol", "open", "high", "low", "close", "volume", "turnover"]
    df = pd.read_parquet(path, columns=cols + (["sector"] if "sector" in _cols(path) else []))
    df = df[~df["symbol"].str.contains(sb.ETF_RE, na=False)]
    df = df.dropna(subset=["open", "high", "low", "close"])
    asof = df["date"].max()
    df = df[df["date"] >= asof - pd.Timedelta(days=WINDOW_DAYS)]
    df = df.sort_values(["symbol", "date"]).reset_index(drop=True)
    start, end = pd.Timestamp(FORWARD_START), pd.Timestamp(FORWARD_END)

    frozen = _load_frozen()
    seen = {(s["setup"], s["symbol"], s["date"]) for s in frozen["signals"]}
    fresh = []
    today, book = [], []
    by_sym = {s: g for s, g in df.groupby("symbol", observed=True, sort=False)}
    frozen_by_sym: dict[str, list] = {}
    for s in frozen["signals"]:
        if s["setup"] == setup:
            frozen_by_sym.setdefault(s["symbol"], []).append(s)

    for sym, gs in by_sym.items():
        if len(gs) < 260:
            continue
        a = sb.symbol_arrays(gs, cfg)
        dates = gs["date"].dt.strftime("%Y-%m-%d").to_numpy()
        pos = {d: k for k, d in enumerate(dates)}
        sector = gs["sector"].iloc[-1] if "sector" in gs.columns else None
        sigs = {}
        for i, stop, legs, extra in sb.DETECTORS[setup](a):
            d = pd.Timestamp(dates[i])
            if i == len(dates) - 1 and d == asof:
                est = a["c"][i]                                  # entry unknown until tomorrow's open
                lg = sb.resolve_legs(setup, stop, legs, extra, est)
                today.append(dict(
                    symbol=sym.replace(".NS", "").replace(".BO", ""), sector=sector or None,
                    close=_r(est), stop=_r(stop), risk_pct=_r((est - stop) / est * 100, 1),
                    target1=_r(lg[0][1]), target2=_r(lg[1][1]) if len(lg) > 1 else None,
                    reward1_pct=_r((lg[0][1] / est - 1) * 100, 1),
                    rr1=_r((lg[0][1] - est) / (est - stop)),
                    confluence=extra.get("confluence"),
                    ema20=_r(a["ema20"][i]), ema50=_r(a["ema50"][i]), rsi=_r(a["rsi"][i], 1),
                    vol_ratio=_r(a["v"][i] / a["volavg50"][i]),
                ))
            if start <= d <= end:
                sigs[dates[i]] = (i, stop, legs, extra)
                key = (setup, sym, dates[i])
                if key not in seen:
                    seen.add(key)
                    fresh.append(dict(setup=setup, symbol=sym, date=dates[i], stop=float(stop),
                                      legs=[list(x) for x in legs] if legs else None,
                                      extra={k: (float(v) if isinstance(v, (int, float, np.floating)) and not isinstance(v, bool) else v)
                                             for k, v in extra.items()},
                                      first_seen=str(asof.date())))
        # frozen signals win over a re-detection (they are what we saw at the time)
        for fz in frozen_by_sym.get(sym, []) + [f for f in fresh if f["symbol"] == sym]:
            if fz["date"] in pos:
                sigs[fz["date"]] = (pos[fz["date"]], fz["stop"],
                                    [tuple(x) for x in fz["legs"]] if fz["legs"] else None, fz["extra"])
        busy = -1
        for d in sorted(sigs):
            i, stop, legs, extra = sigs[d]
            if i <= busy:
                continue
            if i + 1 < len(a["c"]):
                lg = sb.resolve_legs(setup, stop, legs, extra, a["o"][i + 1])
            else:
                lg = sb.resolve_legs(setup, stop, legs, extra, a["c"][i])
            t = sb.simulate(a["o"], a["h"], a["l"], a["c"], i, stop, lg, MAX_HOLD,
                            setup in sb.BREAKEVEN, allow_open=True)
            if t["outcome"] in ("open", "pending"):
                busy = 10 ** 9
            elif t.get("exit_i") is not None:
                busy = t["exit_i"]
            row = dict(symbol=sym.replace(".NS", "").replace(".BO", ""), yf=sym, signal_date=d,
                       status=t["outcome"], stop=_r(stop), target1=_r(lg[0][1]),
                       target2=_r(lg[1][1]) if len(lg) > 1 else None,
                       confluence=extra.get("confluence"))
            if t.get("entry_i") is not None:
                row.update(entry_date=dates[t["entry_i"]], entry=_r(t["entry"]))
            if t["outcome"] in ("target", "stop", "partial", "time"):
                row.update(exit_date=dates[t["exit_i"]], exit=_r(t["exit"]), ret_pct=_r(t["ret"]),
                           net_pct=_r(t["ret"] - sb.COST_PCT), r=_r(t["R"]), days=int(t["days"]))
            elif t["outcome"] == "open":
                row.update(days=int(t["days"]), stop_now=_r(t["stop_now"]),
                           banked_frac=_r(t["filled_frac"]), last_close=_r(a["c"][-1]),
                           mark_pct=_r((a["c"][-1] / t["entry"] - 1) * 100))
            book.append(row)

    if fresh:
        frozen["signals"].extend(fresh)
        _save_frozen(frozen)

    closed = [b for b in book if b["status"] in ("target", "stop", "partial", "time")]
    summary = dict(
        n_signals=len(book), n_open=sum(b["status"] == "open" for b in book),
        n_pending=sum(b["status"] == "pending" for b in book),
        n_cancelled=sum(b["status"] == "cancelled" for b in book), n_closed=len(closed),
        win_rate=_r(np.mean([b["ret_pct"] > 0 for b in closed]) * 100, 1) if closed else None,
        avg_r=_r(np.mean([b["r"] for b in closed])) if closed else None,
        avg_net_pct=_r(np.mean([b["net_pct"] for b in closed])) if closed else None,
        open_mark_pct=_r(np.mean([b["mark_pct"] for b in book if b["status"] == "open"]))
        if any(b["status"] == "open" for b in book) else None,
    )
    book.sort(key=lambda b: (b["status"] not in ("open", "pending"), b["signal_date"]), reverse=False)
    today.sort(key=lambda r: (r["rr1"] or 0), reverse=True)
    return dict(setup=setup, name=sb.NAMES[setup].split(". ", 1)[1], as_of=str(asof.date()),
                rules=sb.RULES[setup], forward=dict(start=FORWARD_START, end=FORWARD_END,
                                                     max_hold=MAX_HOLD, cost_pct=sb.COST_PCT,
                                                     summary=summary, trades=book),
                today=today, backtest=BACKTEST[setup])


def _cols(path) -> list:
    import pyarrow.parquet as pq
    return pq.ParquetFile(path).schema_arrow.names


if __name__ == "__main__":
    s = sys.argv[1] if len(sys.argv) > 1 else "pullback"
    res = build(s, panel=Path(sys.argv[2]) if len(sys.argv) > 2 else None)
    print(f"{res['name']} — data as of {res['as_of']}")
    print(f"\nTODAY: {len(res['today'])} signals (buy at the next open)")
    for r in res["today"][:25]:
        print(f"  {r['symbol']:<14} close {r['close']:>9}  stop {r['stop']:>9}  T1 {r['target1']:>9}  "
              f"R:R {r['rr1']}")
    f = res["forward"]
    print(f"\nFORWARD TEST {f['start']} -> {f['end']}: {f['summary']}")
    for b in f["trades"][:40]:
        print("  ", b)
