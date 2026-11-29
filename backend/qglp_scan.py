#!/usr/bin/env python3
"""qglp_scan.py — the QGLP + BMV checklist (Motilal Oswal / ICICI Pru style).

Quality, Growth, Longevity, Price. Unlike every other screen in this project
this one is FUNDAMENTAL, so it needs data the price panel does not carry: ROE,
debt/equity, multi-year profit growth and valuation history. Those come from
yfinance's .info and .income_stmt, cached to data/fundamentals_cache.json
because they change quarterly, not daily.

WHAT THE SCREEN CHECKS (the quantitative subset of the checklist)
  Q  quality .... ROE > 18%  and  Debt/Equity < 0.5   (self-funded growth)
  G  growth ..... 3-year net-profit CAGR > 15%        (from the income statement)
  P  price ...... PEG < 1.5  OR  P/E at or below its own historical median P/E

WHAT IT CANNOT CHECK — these stay human judgement, and the UI says so:
  - "sector growing faster than nominal GDP, consolidating into 2-3 players"
  - "capital allocation: reinvested at high incremental ROIC, no unrelated
    diversification"
  - "loses market share two years running" (the exit trigger)
  There is no field for any of these. A stock passing 3/3 here has cleared the
  arithmetic, not the business case.

CAVEATS THAT MATTER
  - yfinance reports debtToEquity as a PERCENT (9.83 means 0.098x), so the
    0.5 threshold is applied as 50 in its units.
  - ROIC is not available; the checklist's "ROIC below 14%" exit trigger is
    approximated with ROE, which flatters leveraged companies.
  - The median P/E is built from the annual EPS the statements provide (usually
    4 years) applied to this project's own daily closes, with a reporting lag,
    so it is a ~4-year median, not strictly 5.
  - Banks and financials: D/E is meaningless for them and they will fail Q on
    structure alone. They are flagged, not silently dropped.

    ./venv/Scripts/python.exe qglp_scan.py
    ./venv/Scripts/python.exe qglp_scan.py --refresh --top 40
"""
from __future__ import annotations

import argparse
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd
import yfinance as yf

from strategy_scan import PANEL, ETF_RE, RS_CR

HERE = Path(__file__).parent
CACHE = HERE / "data" / "fundamentals_cache.json"
REPORT_LAG_DAYS = 60          # results land ~2 months after the fiscal year ends
FIN_SECTORS = {"Financial Services", "Financials"}

# the checklist's thresholds
MIN_BASE_SHARE = 10.0         # base-year profit must be >=10% of the latest year
MIN_SANE_PE = 3.0             # below this the earnings are almost certainly one-off
MIN_SANE_PEG = 0.1            # below this PEG is an artifact of a silly growth rate
ROE_MIN = 18.0
DE_MAX = 0.5                  # in ratio terms; yfinance reports percent
CAGR_MIN = 15.0
PEG_MAX = 1.5
EXIT_PEG = 3.0
EXIT_ROE = 14.0               # stands in for the checklist's ROIC floor


class RateLimited(Exception):
    """Yahoo has started refusing us. Raised so a scan STOPS rather than burning
    the universe into 401s: a burst of 1,428 symbols got this IP blocked on every
    Yahoo endpoint, price downloads for the dashboard included."""


def _fetch_one(sym: str) -> dict:
    """Fundamentals for one NSE symbol. Never raises except on rate limiting — a
    flaky ticker returns nulls so it cannot abort a universe-wide scan."""
    out = {"symbol": sym, "fetched": pd.Timestamp.now().strftime("%Y-%m-%d"),
           "roe": None, "de": None, "pe": None, "peg": None, "cagr3": None,
           "sector": None, "industry": None, "mcap_cr": None, "rev_growth": None,
           "eps_by_year": {}, "ni_by_year": {}, "base_share": None, "error": None}
    try:
        tk = yf.Ticker(f"{sym}.NS")
        i = tk.info or {}
        roe, de = i.get("returnOnEquity"), i.get("debtToEquity")
        out["roe"] = round(roe * 100, 2) if roe is not None else None
        out["de"] = round(de / 100, 3) if de is not None else None     # percent -> ratio
        out["pe"] = round(i["trailingPE"], 2) if i.get("trailingPE") else None
        peg = i.get("pegRatio") or i.get("trailingPegRatio")
        out["peg"] = round(float(peg), 2) if peg else None
        out["sector"], out["industry"] = i.get("sector"), i.get("industry")
        out["mcap_cr"] = round(i["marketCap"] / 1e7, 0) if i.get("marketCap") else None
        rg = i.get("revenueGrowth")
        out["rev_growth"] = round(rg * 100, 1) if rg is not None else None

        inc = tk.income_stmt
        if inc is not None and not inc.empty:
            if "Net Income" in inc.index:
                ni = inc.loc["Net Income"].dropna()
                out["ni_by_year"] = {str(pd.Timestamp(c).date()): float(v) for c, v in ni.items()}
                if len(ni) >= 4 and float(ni.iloc[3]) > 0 and float(ni.iloc[0]) > 0:
                    new, old = float(ni.iloc[0]), float(ni.iloc[3])
                    out["cagr3"] = round(((new / old) ** (1 / 3) - 1) * 100, 1)
                    # growth off a collapsed base is arithmetic, not operating
                    # leverage: EMMVEE ran EPS 0.13 -> 17.17 for a "+394%" CAGR
                    out["base_share"] = round(old / new * 100, 1)
            for row in ("Diluted EPS", "Basic EPS"):
                if row in inc.index:
                    eps = inc.loc[row].dropna()
                    out["eps_by_year"] = {str(pd.Timestamp(c).date()): float(v)
                                          for c, v in eps.items() if pd.notna(v)}
                    break
    except Exception as exc:
        name = type(exc).__name__
        if "RateLimit" in name or "Too Many Requests" in str(exc):
            raise RateLimited(sym) from exc
        out["error"] = name
    return out


def load_cache() -> dict:
    if CACHE.exists():
        try:
            return json.loads(CACHE.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def save_cache(c: dict) -> None:
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    tmp = str(CACHE) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(c, fh)
    os.replace(tmp, CACHE)


def fetch_fundamentals(symbols: list[str], max_age_days: int = 30,
                       refresh: bool = False, workers: int = 2,
                       limit: int = 150) -> dict:
    """Top up the cache a slice at a time.

    Fundamentals change quarterly, so a long cache is right anyway — and Yahoo
    rate-limits an IP that asks for a thousand symbols at once, which then
    blocks the price feed the whole dashboard runs on. Hence: few workers, a
    per-run budget, and an immediate stop when refused. Run it again tomorrow
    to widen coverage; nothing already cached is lost."""
    cache = load_cache()
    cutoff = (pd.Timestamp.now() - pd.Timedelta(days=max_age_days)).strftime("%Y-%m-%d")
    stale = [s for s in symbols
             if refresh or s not in cache or (cache[s].get("fetched") or "") < cutoff]
    stale.sort(key=lambda s: bool((cache.get(s) or {}).get("error")))   # first-time coverage first
    todo = stale[:limit]
    if todo:
        print(f"  {len(symbols) - len(stale):,} cached, {len(stale):,} to refresh; "
              f"fetching {len(todo):,} this run (workers={workers}) ...")
        t0, done, limited = time.time(), 0, False
        try:
            with ThreadPoolExecutor(max_workers=workers) as ex:
                for r in ex.map(_fetch_one, todo):
                    cache[r["symbol"]] = r
                    done += 1
        except RateLimited:
            limited = True
        save_cache(cache)
        msg = "  ** RATE LIMITED - stopped early, re-run later **" if limited else ""
        print(f"  fetched {done:,} in {time.time() - t0:.0f}s{msg}")
        if limited:
            print("  (Yahoo blocks the whole IP when pushed, price feeds included.)")
    return {s: cache[s] for s in symbols if s in cache}


def median_pe(closes: pd.Series, eps_by_year: dict, years: int = 5) -> float | None:
    """Historical median P/E: each day's close over the EPS that was PUBLISHED by
    then (fiscal year end + a reporting lag), so it never uses figures the market
    had not seen."""
    if not eps_by_year or closes.empty:
        return None
    pts = sorted(((pd.Timestamp(d) + pd.Timedelta(days=REPORT_LAG_DAYS), e)
                  for d, e in eps_by_year.items() if e and e > 0), key=lambda x: x[0])
    if not pts:
        return None
    closes = closes[closes.index >= closes.index.max() - pd.Timedelta(days=365 * years)]
    eps_dates = [p[0] for p in pts]
    vals = [p[1] for p in pts]
    idx = np.searchsorted(eps_dates, closes.index.to_numpy(), side="right") - 1
    ok = idx >= 0
    if not ok.any():
        return None
    pe = closes.to_numpy()[ok] / np.array([vals[j] for j in idx[ok]])
    pe = pe[(pe > 0) & (pe < 300)]                   # drop nonsense from tiny EPS
    return round(float(np.median(pe)), 1) if len(pe) > 20 else None


def build(cfg) -> pd.DataFrame:
    df = pd.read_parquet(PANEL, columns=["date", "symbol", "close", "turnover"])
    df = df[~df["symbol"].str.contains(ETF_RE, na=False)]
    g = df.groupby("symbol", observed=True)
    last = g.tail(1).set_index("symbol")
    adtv = g["turnover"].apply(lambda s: s.tail(20).median()) / RS_CR
    live = last[(last["close"] >= cfg.min_price) & (adtv.reindex(last.index) >= cfg.min_turnover_cr)]
    syms = [s.replace(".NS", "") for s in live.index]
    print(f"  liquid universe: {len(syms):,} stocks")

    fund = fetch_fundamentals(syms, max_age_days=cfg.max_age_days, refresh=cfg.refresh,
                              workers=getattr(cfg, "workers", 2), limit=getattr(cfg, "limit", 150))
    closes = {s: grp.set_index("date")["close"] for s, grp in df.groupby("symbol", observed=True)}

    rows = []
    for s in syms:
        f = fund.get(s)
        if not f:
            continue
        cl = closes.get(f"{s}.NS")
        med = median_pe(cl, f.get("eps_by_year") or {}) if cl is not None else None
        pe, peg, roe, de, cagr = f["pe"], f["peg"], f["roe"], f["de"], f["cagr3"]
        is_fin = (f.get("sector") or "") in FIN_SECTORS
        base_share = f.get("base_share")
        if base_share is None:
            # Rows cached before the guard existed carry no net-income history,
            # but EPS works just as well for spotting a collapsed base year.
            eps = [v for _, v in sorted((f.get("eps_by_year") or {}).items())]
            if len(eps) >= 4 and eps[0] > 0 and eps[-1] > 0:
                base_share = round(eps[0] / eps[-1] * 100, 1)
        flags = []
        low_base = base_share is not None and base_share < MIN_BASE_SHARE
        if low_base:
            flags.append("low base")
        suspect_pe = pe is not None and pe < MIN_SANE_PE
        if suspect_pe:
            flags.append("one-off earnings?")
        if peg is not None and peg < MIN_SANE_PEG:
            flags.append("PEG artifact")

        q = (roe is not None and roe > ROE_MIN) and (de is not None and de < DE_MAX)
        grow = cagr is not None and cagr > CAGR_MIN and not low_base
        cheap_peg = peg is not None and MIN_SANE_PEG <= peg < PEG_MAX and not low_base
        cheap_pe = pe is not None and med is not None and pe <= med and not suspect_pe
        # A stock the checklist's own exit trigger would sell cannot also pass
        # as attractively priced. P/E at or below its median still means dear
        # when growth has stalled - that is exactly what a PEG above 3 says.
        too_dear = peg is not None and peg > EXIT_PEG
        price_ok = (cheap_peg or cheap_pe) and not too_dear
        rows.append({
            "symbol": s, "sector": f.get("sector"), "industry": f.get("industry"),
            "mcap_cr": f.get("mcap_cr"), "close": round(float(live.loc[f'{s}.NS', 'close']), 2),
            "roe": roe, "de": de, "cagr3": cagr, "pe": pe, "median_pe": med, "peg": peg,
            "rev_growth": f.get("rev_growth"),
            "base_share": base_share, "flags": flags,
            "q_pass": bool(q), "g_pass": bool(grow), "p_pass": bool(price_ok),
            "cheap_by": ("PEG" if cheap_peg else "P/E vs median" if cheap_pe else None),
            "score": int(q) + int(grow) + int(price_ok),
            "is_financial": bool(is_fin),
        })
    out = pd.DataFrame(rows)
    if out.empty:
        return out
    return out.sort_values(["score", "cagr3"], ascending=[False, False])


class Cfg:
    def __init__(self, min_price=30.0, min_turnover_cr=2.0, max_age_days=30, refresh=False):
        self.min_price, self.min_turnover_cr = min_price, min_turnover_cr
        self.max_age_days, self.refresh = max_age_days, refresh
        self.limit, self.workers = 150, 2


def main():
    p = argparse.ArgumentParser(description="QGLP + BMV fundamental screen.")
    p.add_argument("--top", type=int, default=30)
    p.add_argument("--min-price", type=float, default=30.0)
    p.add_argument("--min-turnover-cr", type=float, default=2.0)
    p.add_argument("--max-age-days", type=int, default=30, help="Re-fetch fundamentals older than this (they change quarterly).")
    p.add_argument("--limit", type=int, default=150, help="Max symbols to fetch per run (Yahoo rate-limits bursts).")
    p.add_argument("--workers", type=int, default=2)
    p.add_argument("--refresh", action="store_true", help="Re-fetch everything.")
    a = p.parse_args()
    cfg = Cfg(a.min_price, a.min_turnover_cr, a.max_age_days, a.refresh)
    cfg.limit, cfg.workers = a.limit, a.workers
    res = build(cfg)
    if res.empty:
        print("No data."); return
    full = res[res["score"] == 3]
    print(f"\n  {len(res):,} scored | {len(full)} pass all three (Q, G and P)\n")
    print(f"  {'symbol':<13}{'ROE%':>7}{'D/E':>6}{'3yCAGR%':>9}{'P/E':>7}{'medPE':>7}{'PEG':>6}"
          f"  {'Q':<2}{'G':<2}{'P':<2} {'cheap by':<14}sector")
    for _, r in res.head(a.top).iterrows():
        f = lambda v, d=1: ("—" if v is None or (isinstance(v, float) and np.isnan(v)) else f"{v:.{d}f}")
        print(f"  {r['symbol']:<13}{f(r['roe']):>7}{f(r['de'],2):>6}{f(r['cagr3']):>9}"
              f"{f(r['pe']):>7}{f(r['median_pe']):>7}{f(r['peg'],2):>6}  "
              f"{'Y' if r['q_pass'] else '.':<2}{'Y' if r['g_pass'] else '.':<2}"
              f"{'Y' if r['p_pass'] else '.':<2} {(r['cheap_by'] or '—'):<14}"
              f"{(', '.join(r['flags']) or (r['sector'] or '—'))}")
    print("\n  Q = ROE>18% and D/E<0.5 | G = 3y profit CAGR>15% | P = PEG<1.5 or P/E <= its median")
    print("  The screen checks arithmetic only. Sector structure, capital allocation and")
    print("  market share are NOT checked and remain your judgement. NOT ADVICE.")


if __name__ == "__main__":
    main()
