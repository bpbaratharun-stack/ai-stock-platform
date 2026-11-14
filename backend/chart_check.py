#!/usr/bin/env python3
"""
chart_check.py — the numbers behind one stock's chart, in one shot.

Built for the "I pasted a chart screenshot, tell me what it is" workflow: the
screenshot gives the picture, this gives the measurements. Everything price- and
volume-related is computed from our OWN bhavcopy panel (data/panel.parquet) with
the SAME gate definitions as weekly_breakout_vcp.py, so a verdict here and a row
in the weekly VCP screen can never disagree. Fundamentals and news come from the
network and are best-effort: they degrade to "unavailable", never to a guess.

    ./venv/Scripts/python.exe chart_check.py TITAN
    ./venv/Scripts/python.exe chart_check.py BEL --json
    ./venv/Scripts/python.exe chart_check.py CDSL --offline      # no net calls
    ./venv/Scripts/python.exe chart_check.py KPITTECH --weeks 12 # longer vol table

WHAT IT REPORTS
  1. where the stock is   : last close (with the bhavcopy date), 52w position,
                            liquidity
  2. VCP / Stage-2 status : every gate of the screen, pass/fail, measured
  3. the trade plan       : pivot, entry zone, stop (structural + ATR), targets,
                            R:R per target, exit rules
  4. weekly closing volume: last N weekly bars, volume vs 20-week average
  5. fundamentals brief   : valuation, quality, growth, leverage
  6. news + earnings      : last 3 weeks of headlines, last results date

HONEST CALIBRATION
This rule was backtested in this repo (weekly_breakout_vcp.py --backtest) and the
verdict was: NO reliable edge over the gate-passing universe. The plan below is a
DISCIPLINE (defined entry, defined stop, defined exit), not an expectancy claim.
Section 3 prints the rule's own closed-trade distribution, so the targets are
sized against what it actually did rather than against hope.

NOT INVESTMENT ADVICE.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from weekly_momentum import load_results_map, to_weekly, week_is_over
from weekly_breakout_vcp import (HORIZON_W, RS_CR, STRICT_NEAR_FRAC,
                                 STRICT_TOUCHES, _pullbacks, add_features)

HERE = Path(__file__).parent
PANEL = HERE / "data" / "panel.parquet"
TRADES = HERE / "data" / "breakout_vcp_trades.csv"

NEWS_DAYS = 21          # older than this is not "any news about the stock"
NEWS_MAX = 6
NET_TIMEOUT = 12


# --------------------------------------------------------------------------- #
# Data
# --------------------------------------------------------------------------- #
def _norm(sym: str) -> str:
    return f"{sym.strip().upper().replace('.NS', '')}.NS"


def _yf_daily(sym: str) -> pd.DataFrame | None:
    """Fallback history for a symbol our bhavcopy does not carry (BSE-only, newly
    listed, or a foreign ticker off a screenshot). auto_adjust=False to match the
    project's convention: the gates are defined on unadjusted traded prices."""
    try:
        import yfinance as yf
    except Exception:
        return None
    raw_sym = sym.strip().upper()
    for cand in ([raw_sym, _norm(raw_sym)] if "." not in raw_sym else [raw_sym]):
        try:
            raw = yf.download(cand, period="6y", interval="1d", progress=False,
                              auto_adjust=False, timeout=25)
        except Exception:
            continue
        if raw is None or raw.empty:
            continue
        if isinstance(raw.columns, pd.MultiIndex):
            raw.columns = raw.columns.get_level_values(0)
        d = pd.DataFrame({
            "date": pd.to_datetime(raw.index).tz_localize(None),
            "symbol": cand,
            "open": raw["Open"].astype(float).to_numpy(),
            "high": raw["High"].astype(float).to_numpy(),
            "low": raw["Low"].astype(float).to_numpy(),
            "close": raw["Close"].astype(float).to_numpy(),
            "volume": raw["Volume"].fillna(0).astype("int64").to_numpy(),
        }).dropna(subset=["close"])
        # No traded-value field from Yahoo: close x volume is the stand-in, which
        # is why the report labels this source's liquidity figure approximate.
        d["turnover"] = d["close"] * d["volume"]
        return d.sort_values("date").reset_index(drop=True)
    return None


def load_symbol(sym: str, offline: bool = False):
    """(daily, weekly_with_features, source) for one symbol, oldest first."""
    if not PANEL.exists():
        sys.exit(f"{PANEL} not found — run ingest_bhavcopy.py first.")
    full = _norm(sym)
    daily = pd.read_parquet(
        PANEL,
        columns=["date", "symbol", "open", "high", "low", "close", "volume", "turnover"],
        filters=[("symbol", "==", full)],
    )
    source = "bhavcopy"
    if daily.empty:
        daily = None if offline else _yf_daily(sym)
        source = "yfinance"
        if daily is None or len(daily) < 60:
            allsym = pd.read_parquet(PANEL, columns=["symbol"])["symbol"].unique()
            stem = full.replace(".NS", "")
            near = sorted(s.replace(".NS", "") for s in allsym if stem[:4] in s)[:12]
            hint = f"\n  closest in the panel: {', '.join(near)}" if near else ""
            sys.exit(f"{stem}: not in data/panel.parquet (NSE EQ bhavcopy universe) and no "
                     f"usable Yahoo history either. Check the symbol off the chart.{hint}")
    daily = daily.sort_values("date").reset_index(drop=True)
    wk = add_features(to_weekly(daily.copy()))
    return daily, wk.reset_index(drop=True), source


def atr14(daily: pd.DataFrame) -> float:
    """Wilder ATR(14) on daily bars — the width of the discretionary stop."""
    d = daily.tail(60)
    pc = d["close"].shift(1)
    tr = np.maximum.reduce([
        (d["high"] - d["low"]).to_numpy(),
        (d["high"] - pc).abs().to_numpy(),
        (d["low"] - pc).abs().to_numpy(),
    ])
    s = pd.Series(tr).dropna()
    return float(s.ewm(alpha=1 / 14, adjust=False).mean().iloc[-1]) if len(s) >= 14 else float("nan")


def backtest_calibration() -> dict | None:
    """What this exact rule did on its own closed trades (week-clustered, per the
    project's evaluation standard). None when the trade file is absent."""
    if not TRADES.exists():
        return None
    t = pd.read_csv(TRADES)
    c = t[t["closed"].astype(bool)]
    if c.empty:
        return None
    return {
        "n_trades": int(len(c)),
        "n_weeks": int(c["week"].nunique()),
        "avg_rule_pct_by_week": round(float(c.groupby("week")["rule_pct"].mean().mean()), 2),
        "median_rule_pct": round(float(c["rule_pct"].median()), 2),
        "stopped_pct": round(float(c["stopped"].astype(bool).mean() * 100), 0),
        "median_mfe_pct": round(float(c["mfe_pct"].median()), 1),
        "p90_mfe_pct": round(float(c["mfe_pct"].quantile(0.90)), 1),
        "median_mae_pct": round(float(c["mae_pct"].median()), 1),
        "p10_mae_pct": round(float(c["mae_pct"].quantile(0.10)), 1),
        "avg_weeks_held": round(float(c["weeks_held"].mean()), 1),
    }


# --------------------------------------------------------------------------- #
# VCP / Stage-2 gate evaluation — the same definitions as weekly_breakout_vcp.py,
# but REPORTING every gate instead of `continue`-ing on the first failure.
# --------------------------------------------------------------------------- #
def evaluate(wk: pd.DataFrame, t: int, cfg) -> dict:
    L = cfg.base_len
    g = {c: wk[c].to_numpy() for c in
         ("open", "high", "low", "close", "volume", "turnover", "trn",
          "close_strength", "volavg20", "sma30", "sma30_prev4", "med_turnover",
          "n_weeks", "days")}
    cl, hi, lo = g["close"], g["high"], g["low"]
    week_end = pd.Timestamp(wk["week_end"].iloc[t]).date()

    out: dict = {
        "week": str(wk["week"].iloc[t]),
        "week_end": str(week_end),
        "week_days": int(g["days"][t]),
        "week_complete": bool(week_is_over(wk["week"].iloc[t], week_end)),
        "close": round(float(cl[t]), 2),
        "gates": [],
    }

    def gate(section, name, ok, detail):
        out["gates"].append({"section": section, "name": name,
                             "pass": bool(ok), "detail": detail})
        return bool(ok)

    # ---- universe / stage ------------------------------------------------- #
    adtv = float(g["med_turnover"][t]) / RS_CR if np.isfinite(g["med_turnover"][t]) else float("nan")
    sma, sma4 = float(g["sma30"][t]), float(g["sma30_prev4"][t])
    liq = gate("universe", "liquidity", np.isfinite(adtv) and adtv >= cfg.min_turnover_cr,
               f"median weekly turnover Rs {adtv:,.1f} cr (need >= {cfg.min_turnover_cr})")
    prc = gate("universe", "price", cl[t] >= cfg.min_price,
               f"close Rs {cl[t]:,.2f} (need >= {cfg.min_price})")
    hist = gate("universe", "history", g["n_weeks"][t] >= cfg.min_weeks,
                f"{int(g['n_weeks'][t])} weeks of data (need >= {cfg.min_weeks})")
    s2a = gate("stage", "close above 30-week SMA", np.isfinite(sma) and cl[t] > sma,
               f"close {cl[t]:,.2f} vs 30w SMA {sma:,.2f}"
               + (f" ({(cl[t] / sma - 1) * 100:+.1f}%)" if np.isfinite(sma) and sma else ""))
    s2b = gate("stage", "30-week SMA rising (vs 4 weeks ago)",
               np.isfinite(sma) and np.isfinite(sma4) and sma > sma4,
               f"30w SMA {sma:,.2f} vs {sma4:,.2f} four weeks ago"
               + (f" ({(sma / sma4 - 1) * 100:+.2f}%)" if np.isfinite(sma4) and sma4 else ""))
    out["adtv_cr"] = None if not np.isfinite(adtv) else round(adtv, 2)
    out["sma30"] = None if not np.isfinite(sma) else round(sma, 2)
    out["stage2"] = bool(s2a and s2b)
    out["universe_pass"] = bool(all([liq, prc, hist, s2a, s2b]))

    # ---- the base --------------------------------------------------------- #
    if t < L:
        out.update({"base": None, "true_vcp": False, "base_shape_ok": False,
                    "trigger_pass": False,
                    "verdict": f"NO BASE — fewer than {L} weeks of prior history"})
        return out

    win_hi, win_lo = hi[t - L:t], lo[t - L:t]
    bh, bl = float(win_hi.max()), float(win_lo.min())
    depth = (bh - bl) / bh if bh > 0 else float("nan")
    tr_last4 = float(g["trn"][t - 4:t].mean())
    tr_first4 = float(g["trn"][t - L:t - L + 4].mean())
    contraction = tr_last4 / tr_first4 if tr_first4 else float("nan")
    touches = int((win_hi >= cfg.near_high_frac * bh).sum())
    strict_touches = int((win_hi >= STRICT_NEAR_FRAC * bh).sum())
    pulls = _pullbacks(cl[t - L:t])

    d_ok = gate("base", "base not broken (depth)", depth <= cfg.max_base_depth,
                f"depth {depth * 100:.1f}% — Rs {bh:,.2f} high to Rs {bl:,.2f} low "
                f"(need <= {cfg.max_base_depth * 100:.0f}%)")
    c_ok = gate("base", "volatility contracting", np.isfinite(contraction) and contraction < 1,
                f"last 4w ATR% / first 4w ATR% = {contraction:.2f} (need < 1.00)")
    t_ok = gate("base", "flat-topped ceiling", touches >= cfg.min_ceiling_touches,
                f"{touches} base weeks with a high within {(1 - cfg.near_high_frac) * 100:.0f}% of "
                f"Rs {bh:,.2f} (need >= {cfg.min_ceiling_touches})")
    shallower = bool(len(pulls) >= cfg.min_pullbacks
                     and all(pulls[i] > pulls[i + 1] for i in range(len(pulls) - 1))
                     and pulls and pulls[-1] <= cfg.max_final_pullback)
    gate("vcp", "successive shallower pullbacks", shallower,
         ("pullbacks " + " -> ".join(f"{p:.0f}%" for p in pulls)
          if pulls else "no pullback >= 3% inside the base")
         + f" (need >= {cfg.min_pullbacks}, each shallower than the last, final "
           f"<= {cfg.max_final_pullback:.0f}%)")
    tight = strict_touches >= STRICT_TOUCHES
    gate("vcp", "tight ceiling (strict test)", tight,
         f"{strict_touches} base weeks within 10% of the pivot (need >= {STRICT_TOUCHES})")
    true_vcp = bool(shallower and tight)

    out["base"] = {
        "len_weeks": L,
        "base_high_pivot": round(bh, 2),
        "base_low": round(bl, 2),
        "depth_pct": round(depth * 100, 1),
        "contraction_ratio": None if not np.isfinite(contraction) else round(contraction, 2),
        "ceiling_touches": touches,
        "strict_ceiling_touches": strict_touches,
        "pullbacks_pct": [round(float(p), 1) for p in pulls],
        "dist_to_pivot_pct": round((cl[t] / bh - 1) * 100, 2),
    }
    out["true_vcp"] = true_vcp
    out["base_shape_ok"] = bool(d_ok and c_ok and t_ok)

    # ---- the trigger (this week's close) ---------------------------------- #
    va = float(g["volavg20"][t])
    vmult = float(g["volume"][t]) / va if np.isfinite(va) and va > 0 else float("nan")
    cs = float(g["close_strength"][t])
    br = gate("trigger", "weekly close above the pivot", cl[t] > bh,
              f"close Rs {cl[t]:,.2f} vs pivot Rs {bh:,.2f} ({(cl[t] / bh - 1) * 100:+.1f}%)")
    vo = gate("trigger", "volume confirmation", np.isfinite(vmult) and vmult >= cfg.min_vol_mult,
              f"week volume {vmult:.2f}x the 20-week average (need >= {cfg.min_vol_mult})")
    st = gate("trigger", "close held into the week's end",
              np.isfinite(cs) and cs >= cfg.min_close_strength,
              f"close sat {cs * 100:.0f}% of the way up the weekly range "
              f"(need >= {cfg.min_close_strength * 100:.0f}%)")
    ex = gate("trigger", "not already blown off the pivot", cl[t] <= cfg.max_ext_mult * bh,
              f"close sits {abs(cl[t] / bh - 1) * 100:.1f}% "
              f"{'above' if cl[t] >= bh else 'below'} the pivot "
              f"(chase cap: +{(cfg.max_ext_mult - 1) * 100:.0f}%)")
    out["vol_mult"] = None if not np.isfinite(vmult) else round(vmult, 2)
    out["close_strength"] = None if not np.isfinite(cs) else round(cs, 2)
    out["trigger_pass"] = bool(all([br, vo, st, ex]))

    # ---- verdict ---------------------------------------------------------- #
    fails = [x["name"] for x in out["gates"] if not x["pass"]]
    loose = [f for f in fails if f in ("successive shallower pullbacks",
                                       "tight ceiling (strict test)")]
    if not out["universe_pass"]:
        why = ("not in Stage 2 (below or flat 30-week SMA)" if not out["stage2"]
               else "fails a universe gate")
        out["verdict"] = f"NOT A CANDIDATE — {why}: {', '.join(fails)}"
    elif out["trigger_pass"] and true_vcp:
        out["verdict"] = "CONFIRMED VCP BREAKOUT — genuine contraction, pivot taken on volume"
    elif out["trigger_pass"]:
        out["verdict"] = ("BREAKOUT BUT NOT A TRUE VCP — pivot taken on volume, base shape is "
                          f"loose ({', '.join(loose) or 'strict pattern test failed'})")
    elif out["base_shape_ok"] and out["base"]["dist_to_pivot_pct"] > -12:
        tag = "TRUE VCP BASE" if true_vcp else "BASE (loose — not a textbook VCP)"
        out["verdict"] = (f"{tag} — COILING, PIVOT NOT YET TAKEN "
                          f"({out['base']['dist_to_pivot_pct']:+.1f}% from the pivot)")
    else:
        out["verdict"] = f"NO VCP SETUP — {', '.join(fails) or 'base is not contracting'}"
    return out


def last_trigger(wk: pd.DataFrame, cfg, lookback: int = 13) -> dict | None:
    """The most recent week in the last `lookback` that fired the full trigger, so
    a breakout three weeks ago is not reported as 'no setup' today."""
    n = len(wk)
    for t in range(n - 1, max(n - 1 - lookback, cfg.base_len), -1):
        ev = evaluate(wk, t, cfg)
        if ev["universe_pass"] and ev["trigger_pass"]:
            return ev
    return None


# --------------------------------------------------------------------------- #
# The trade plan: entry, stop, targets, R:R, exits
# --------------------------------------------------------------------------- #
def build_plan(ev: dict, wk: pd.DataFrame, daily: pd.DataFrame, cfg, bt: dict | None) -> dict | None:
    if not ev.get("base"):
        return None
    b = ev["base"]
    pivot, depth = b["base_high_pivot"], b["depth_pct"] / 100
    last_close = ev["close"]
    atr = atr14(daily)
    t = len(wk) - 1
    lows3 = float(wk["low"].iloc[max(t - 2, 0):t + 1].min())      # the final contraction's floor
    triggered = ev["trigger_pass"]

    if triggered:
        # The backtested entry is the NEXT week's open. Until that bar exists the
        # last close is the honest stand-in, and the breakout week's low is the stop.
        entry = last_close
        entry_note = ("breakout already fired — the rule's entry is NEXT week's open; "
                      f"Rs {last_close:,.2f} (last close) stands in for it here")
        entry_zone = (pivot, round(pivot * 1.05, 2))
        stop_struct = round(float(wk["low"].iloc[t]), 2)
        stop_note = "low of the breakout week (the rule's own failed-breakout stop)"
    else:
        entry = round(pivot * 1.002, 2)
        entry_note = ("not triggered yet — this is a buy-stop just above the pivot, valid only on "
                      f"a WEEKLY close above it with volume >= {cfg.min_vol_mult}x the 20-week average")
        entry_zone = (pivot, round(pivot * 1.03, 2))
        stop_struct = round(lows3, 2)
        stop_note = "low of the last 3 weeks (the floor of the final contraction)"

    stop_atr = round(entry - 2 * atr, 2) if np.isfinite(atr) else None
    risk = (entry - stop_struct) / entry * 100
    targets = []

    def add(label, price, basis):
        price = round(float(price), 2)
        up = (price / entry - 1) * 100
        rr = up / risk if risk > 0 else float("nan")
        targets.append({"label": label, "price": price, "upside_pct": round(up, 1),
                        "rr": None if not np.isfinite(rr) else round(rr, 2), "basis": basis})

    add("measured move", pivot * (1 + depth),
        f"base depth {depth * 100:.1f}% projected off the pivot")
    if bt:
        add("typical best excursion", entry * (1 + bt["median_mfe_pct"] / 100),
            f"median MFE of this rule's {bt['n_trades']} closed trades ({bt['median_mfe_pct']:+.1f}%)")
        add("stretch", entry * (1 + bt["p90_mfe_pct"] / 100),
            f"p90 MFE of the same trades ({bt['p90_mfe_pct']:+.1f}%) - 1 trade in 10 gets there")
    add("2R", entry + 2 * (entry - stop_struct), "twice the structural risk")

    # Nearest first, then number them, so T1 is always the first target hit and
    # "book a third at T1" cannot mean a level above T2.
    targets.sort(key=lambda x: x["price"])
    for i, tg in enumerate(targets, 1):
        tg["label"] = f"T{i} {tg['label']}"

    return {
        "triggered": triggered,
        "pivot": pivot,
        "entry": entry,
        "entry_zone": [round(entry_zone[0], 2), entry_zone[1]],
        "entry_note": entry_note,
        "no_chase_above": round(pivot * cfg.max_ext_mult, 2),
        "stop_structural": stop_struct,
        "stop_structural_note": stop_note,
        "stop_structural_risk_pct": round(risk, 2),
        "stop_atr": stop_atr,
        "stop_atr_risk_pct": None if stop_atr is None else round((entry - stop_atr) / entry * 100, 2),
        "atr14_daily": None if not np.isfinite(atr) else round(atr, 2),
        "targets": targets,
        "time_stop_weeks": HORIZON_W,
        "trail_level_30w_sma": ev.get("sma30"),
    }


# --------------------------------------------------------------------------- #
# Fundamentals + news (best-effort, network)
# --------------------------------------------------------------------------- #
def fundamentals(ticker: str) -> dict:
    """`ticker` is the resolved Yahoo symbol (TITAN.NS, NVDA), not a bare stem."""
    try:
        import yfinance as yf
        tk = yf.Ticker(ticker)
        i = tk.info or {}
    except Exception as exc:
        return {"available": False, "error": f"{type(exc).__name__}: {exc}"}
    if not (i.get("longName") or i.get("shortName")):
        return {"available": False, "error": "no profile returned by yfinance"}

    def num(k, mult=1.0, nd=2):
        try:
            return round(float(i.get(k)) * mult, nd)
        except (TypeError, ValueError):
            return None

    out = {
        "available": True,
        "name": i.get("longName") or i.get("shortName"),
        "sector": i.get("sector"), "industry": i.get("industry"),
        "mcap_cr": num("marketCap", 1 / 1e7, 0),
        "pe_trailing": num("trailingPE"), "pe_forward": num("forwardPE"),
        "pb": num("priceToBook"), "eps_trailing": num("trailingEps"),
        "roe_pct": num("returnOnEquity", 100, 1),
        "net_margin_pct": num("profitMargins", 100, 1),
        "rev_growth_yoy_pct": num("revenueGrowth", 100, 1),
        "eps_growth_yoy_pct": num("earningsQuarterlyGrowth", 100, 1),
        "debt_to_equity": num("debtToEquity"),
        "div_yield_pct": num("dividendYield"),
        "beta": num("beta"),
        "high_52w": num("fiftyTwoWeekHigh"), "low_52w": num("fiftyTwoWeekLow"),
        "quarters": [],
    }
    try:
        q = tk.quarterly_income_stmt
        if q is not None and not q.empty:
            def pick(row, col):
                try:
                    v = float(q.loc[row, col])
                    return None if pd.isna(v) else round(v / 1e7, 0)
                except Exception:
                    return None
            for col in list(q.columns)[:4]:
                out["quarters"].append({
                    "period": pd.Timestamp(col).date().isoformat(),
                    "revenue_cr": pick("Total Revenue", col),
                    "op_profit_cr": pick("Operating Income", col),
                    "net_profit_cr": pick("Net Income", col),
                })
    except Exception:
        pass
    return out


# Aggregator quote pages and auto-generated "price target" filler are not news.
BOILERPLATE_RE = re.compile(
    r"(stock price|quote & history|quote and history|seasonal returns|"
    r"price and chart|stock forecast)", re.I)


def _news_keys(stem: str, name: str | None) -> list[str]:
    """Strings that make a headline genuinely about THIS company. Google News
    honours a quoted query loosely and returns neighbours (a Gufic query brought
    back Themis Medicare), so every item is re-checked against these."""
    keys = [stem.lower()]
    if name:
        toks = [t for t in name.replace(",", " ").split()
                if t.lower() not in {"limited", "ltd", "ltd.", "company", "co",
                                     "the", "india", "indian", "&", "and"}]
        if toks:
            if len(toks[0]) >= 5:
                keys.append(toks[0].lower())
            if len(toks) >= 2:
                keys.append(f"{toks[0]} {toks[1]}".lower())
    return keys


def news(ticker: str, name: str | None) -> dict:
    """Recent headlines. Google News RSS, because yfinance's news endpoint has been
    unreliable; both are headline feeds, and neither is a fact-checker."""
    stem = ticker.split(".")[0]
    query = f'"{name}" stock' if name else f"{stem} share price"
    keys = _news_keys(stem, name)
    items, err, dropped = [], None, 0
    try:
        import requests
        url = ("https://news.google.com/rss/search?q="
               + urllib.parse.quote(f"{query} when:{NEWS_DAYS}d")
               + "&hl=en-IN&gl=IN&ceid=IN:en")
        r = requests.get(url, timeout=NET_TIMEOUT, headers={"User-Agent": "Mozilla/5.0"})
        r.raise_for_status()
        root = ET.fromstring(r.content)
        cutoff = pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=NEWS_DAYS)
        seen = set()
        for it in root.iter("item"):
            title = " ".join((it.findtext("title") or "").split())
            if not title:
                continue
            low = title.lower()
            if not any(k in low for k in keys) or BOILERPLATE_RE.search(title):
                dropped += 1
                continue
            key = low[:70]
            if key in seen:
                continue
            try:
                pub = pd.Timestamp(it.findtext("pubDate"))
                if pub.tz is None:
                    pub = pub.tz_localize("UTC")
                if pub.tz_convert("UTC") < cutoff:
                    continue
                pub_s = pub.tz_convert("Asia/Kolkata").strftime("%Y-%m-%d")
            except Exception:
                continue
            seen.add(key)
            items.append({"date": pub_s, "title": title,
                          "source": it.findtext("source") or "",
                          "url": it.findtext("link")})
            if len(items) >= NEWS_MAX:
                break
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
    items.sort(key=lambda x: x["date"], reverse=True)
    return {"query": query, "items": items, "error": err, "window_days": NEWS_DAYS,
            "off_topic_dropped": dropped}


def earnings_context(sym: str, week_end: str) -> dict:
    stem = _norm(sym).replace(".NS", "")
    dates = load_results_map().get(stem)
    if not dates:
        return {"known": False}
    we = date.fromisoformat(week_end)
    past = [d for d in sorted(dates) if d <= we]
    last = past[-1] if past else None
    weeks_since = round((we - last).days / 7, 1) if last else None
    return {
        "known": True,
        "last_results": last.isoformat() if last else None,
        "weeks_since_results": weeks_since,
        "results_in_breakout_window": bool(any(we - timedelta(days=7) <= d <= we + timedelta(days=7)
                                               for d in dates)),
        # Quarterly filers report every ~13 weeks. A longer gap means the cache
        # is stale, NOT that the company went quiet — say so rather than let a
        # missing quarter read as "no earnings event near this breakout".
        "cache_may_be_stale": bool(weeks_since is not None and weeks_since > 20),
    }


# --------------------------------------------------------------------------- #
# Weekly volume table
# --------------------------------------------------------------------------- #
def volume_table(wk: pd.DataFrame, n: int) -> list[dict]:
    rows = []
    for i, r in wk.tail(n).iterrows():
        prev = wk["close"].iloc[i - 1] if i > 0 else np.nan
        va = r["volavg20"]
        rows.append({
            "week_end": pd.Timestamp(r["week_end"]).date().isoformat(),
            "days": int(r["days"]),
            "complete": bool(week_is_over(r["week"], pd.Timestamp(r["week_end"]).date())),
            "close": round(float(r["close"]), 2),
            "chg_pct": None if not np.isfinite(prev) else round((r["close"] / prev - 1) * 100, 2),
            "volume": int(r["volume"]),
            "vol_x_20w": None if not (np.isfinite(va) and va > 0) else round(float(r["volume"] / va), 2),
            "turnover_cr": round(float(r["turnover"]) / RS_CR, 1),
            "close_strength": None if not np.isfinite(r["close_strength"]) else round(float(r["close_strength"]), 2),
        })
    return rows


# --------------------------------------------------------------------------- #
# Assemble + render
# --------------------------------------------------------------------------- #
def build(symbol: str, cfg) -> dict:
    daily, wk, source = load_symbol(symbol, offline=cfg.offline)
    stem = _norm(symbol).replace(".NS", "")
    # The ticker the price history actually came back under (NVDA, not NVDA.NS):
    # fundamentals and news must query THAT, or Yahoo 404s on a foreign symbol.
    resolved = str(daily["symbol"].iloc[-1])
    t = len(wk) - 1
    ev = evaluate(wk, t, cfg)
    ev_prev = evaluate(wk, t - 1, cfg) if (not ev["week_complete"] and t >= 1) else None
    recent = last_trigger(wk, cfg)
    bt = backtest_calibration()

    px = daily.iloc[-1]
    hi52 = float(daily["high"].tail(252).max())
    lo52 = float(daily["low"].tail(252).min())

    fund = ({"available": False, "error": "skipped (--offline)"} if cfg.offline
            else fundamentals(resolved))
    nw = ({"items": [], "error": "skipped (--offline)", "window_days": NEWS_DAYS, "query": None}
          if cfg.offline else news(resolved, fund.get("name")))

    return {
        "symbol": stem,
        "price_source": source,
        "as_of_bhavcopy": pd.Timestamp(px["date"]).date().isoformat(),
        "price": {
            "close": round(float(px["close"]), 2),
            "day_chg_pct": (round((float(px["close"]) / float(daily["close"].iloc[-2]) - 1) * 100, 2)
                            if len(daily) > 1 else None),
            "high_52w": round(hi52, 2), "low_52w": round(lo52, 2),
            "below_52w_high_pct": round((float(px["close"]) / hi52 - 1) * 100, 1),
            "above_52w_low_pct": round((float(px["close"]) / lo52 - 1) * 100, 1),
        },
        "vcp": ev,
        "vcp_last_complete_week": ev_prev,
        "recent_trigger": recent,
        "plan": build_plan(ev, wk, daily, cfg, bt),
        "weekly_volume": volume_table(wk, cfg.weeks),
        "fundamentals": fund,
        "news": nw,
        "earnings": earnings_context(stem, ev["week_end"]),
        "rule_calibration": bt,
        "disclaimer": ("Mechanical read of our own bhavcopy data plus best-effort public "
                       "fundamentals/news. NOT investment advice."),
    }


def _fmt(v, nd=2, dash="n/a"):
    if v is None or (isinstance(v, float) and not np.isfinite(v)):
        return dash
    if isinstance(v, bool):
        return "yes" if v else "no"
    return f"{v:,.{nd}f}" if isinstance(v, (int, float)) else str(v)


def render(r: dict) -> str:
    out, ev = [], r["vcp"]
    b = ev.get("base")
    put = out.append
    put("=" * 78)
    src = ("our bhavcopy" if r.get("price_source") == "bhavcopy" else "Yahoo daily history")
    put(f"{r['symbol']}  —  chart dossier   ({src} through {r['as_of_bhavcopy']})")
    put("=" * 78)
    if r.get("price_source") != "bhavcopy":
        put("   NOTE: not in our NSE bhavcopy panel, so prices come from Yahoo. Read every")
        put("   'Rs' below as the quote currency, and the turnover figure as close x volume")
        put("   (Yahoo serves no traded value), so the liquidity gate is indicative only.")

    p = r["price"]
    put("\n1. WHERE IT IS")
    put(f"   last close        Rs {_fmt(p['close'])}  ({_fmt(p['day_chg_pct'])}% on the day)")
    put(f"   52-week range     Rs {_fmt(p['low_52w'])} .. Rs {_fmt(p['high_52w'])}   "
        f"({_fmt(p['below_52w_high_pct'], 1)}% from the high, "
        f"{_fmt(p['above_52w_low_pct'], 1)}% off the low)")
    put(f"   liquidity         median weekly turnover Rs {_fmt(ev.get('adtv_cr'), 1)} cr")
    if not ev["week_complete"]:
        put(f"   ** the latest weekly bar is PARTIAL ({ev['week_days']} sessions, week ending "
            f"{ev['week_end']}) — its close/high/low are provisional **")

    put(f"\n2. VCP / STAGE-2 STATUS   (week ending {ev['week_end']}, {ev['week_days']} sessions)")
    put(f"   VERDICT: {ev['verdict']}")
    put(f"   strict pattern test (true VCP): {'YES' if ev['true_vcp'] else 'no'}")
    for sec in ("universe", "stage", "base", "vcp", "trigger"):
        rows = [g for g in ev["gates"] if g["section"] == sec]
        if not rows:
            continue
        put(f"   [{sec}]")
        for g in rows:
            put(f"     {'PASS' if g['pass'] else 'FAIL'}  {g['name']:<38} {g['detail']}")
    if b:
        put(f"   base              {b['len_weeks']}w window | pivot Rs {_fmt(b['base_high_pivot'])} | "
            f"low Rs {_fmt(b['base_low'])} | depth {_fmt(b['depth_pct'], 1)}%")
        put(f"   contractions      {' -> '.join(f'{x}%' for x in b['pullbacks_pct']) or 'none >= 3%'}"
            f"   (ATR% contraction ratio {_fmt(b['contraction_ratio'])})")
        put(f"   price vs pivot    {_fmt(b['dist_to_pivot_pct'], 2)}%")
    if r.get("vcp_last_complete_week"):
        pw = r["vcp_last_complete_week"]
        put(f"   last COMPLETE week ({pw['week_end']}): {pw['verdict']}")
    rt = r.get("recent_trigger")
    if rt and rt["week_end"] != ev["week_end"]:
        put(f"   NOTE: the trigger already fired in the week ending {rt['week_end']} "
            f"(close Rs {_fmt(rt['close'])}, pivot Rs {_fmt(rt['base']['base_high_pivot'])}, "
            f"volume {_fmt(rt['vol_mult'])}x) — this is an extended breakout, not a fresh one.")

    pl = r.get("plan")
    put("\n3. THE PLAN   (mechanical, from the rule's own definitions)")
    if not pl:
        put("   no base -> no pivot -> no plan. Nothing for this rule to trade here.")
    else:
        put(f"   pivot             Rs {_fmt(pl['pivot'])}")
        put(f"   entry             Rs {_fmt(pl['entry'])}   zone Rs {_fmt(pl['entry_zone'][0])} .. "
            f"Rs {_fmt(pl['entry_zone'][1])}")
        put(f"                     {pl['entry_note']}")
        put(f"   do NOT chase      above Rs {_fmt(pl['no_chase_above'])} (pivot +25%) — wait for a "
            f"pullback to the pivot instead")
        put(f"   stop (primary)    Rs {_fmt(pl['stop_structural'])}   risk "
            f"{_fmt(pl['stop_structural_risk_pct'], 1)}%")
        put(f"                     {pl['stop_structural_note']}; exit on a WEEKLY CLOSE below it, "
            f"not an intraday poke")
        put(f"   stop (tight alt)  Rs {_fmt(pl['stop_atr'])}   risk "
            f"{_fmt(pl['stop_atr_risk_pct'], 1)}%   = 2x daily ATR14 (Rs {_fmt(pl['atr14_daily'])})")
        put("   targets")
        for tg in pl["targets"]:
            put(f"     {tg['label']:<26} Rs {_fmt(tg['price']):>11}  {_fmt(tg['upside_pct'], 1):>7}%  "
                f"R:R {_fmt(tg['rr']):>5}  [{tg['basis']}]")
        put("   exit rules")
        put(f"     1. hard stop : a weekly close below Rs {_fmt(pl['stop_structural'])} — out, no "
            f"second guess")
        put(f"     2. time stop : {pl['time_stop_weeks']} weeks without reaching T1 — out (the rule's "
            f"own horizon; dead money is a loss)")
        put(f"     3. trail     : past T1, trail under the 30-week SMA (now Rs "
            f"{_fmt(pl['trail_level_30w_sma'])}) — a weekly close below it ends Stage 2")
        put("     4. trim      : a third at T1, a third at T2, let the rest ride the trail")

    bt = r.get("rule_calibration")
    if bt:
        put(f"\n   WHAT THIS RULE ACTUALLY DID ({bt['n_trades']} closed trades over "
            f"{bt['n_weeks']} signal weeks, week-clustered):")
        put(f"     avg {bt['avg_rule_pct_by_week']:+.2f}%   median {bt['median_rule_pct']:+.2f}%   "
            f"stopped out {bt['stopped_pct']:.0f}%   avg hold {bt['avg_weeks_held']} weeks")
        put(f"     MFE median {bt['median_mfe_pct']:+.1f}% / p90 {bt['p90_mfe_pct']:+.1f}%   "
            f"MAE median {bt['median_mae_pct']:+.1f}% / p10 {bt['p10_mae_pct']:+.1f}%")
        put("     This screen showed NO reliable edge over the gate-passing universe. The plan is "
            "risk discipline, not expectancy.")

    put(f"\n4. WEEKLY CLOSING VOLUME   (last {len(r['weekly_volume'])} weekly bars)")
    put(f"   {'week end':<12}{'days':>5}{'close':>11}{'chg%':>8}{'volume':>14}{'x20w':>7}"
        f"{'Rs cr':>8}{'close pos':>11}")
    for w in r["weekly_volume"]:
        put(f"   {w['week_end']:<12}{w['days']:>5}{w['close']:>11,.2f}{_fmt(w['chg_pct'], 1):>8}"
            f"{w['volume']:>14,}{_fmt(w['vol_x_20w']):>7}{w['turnover_cr']:>8,.0f}"
            f"{_fmt(w['close_strength']):>11}" + ("   ** partial **" if not w["complete"] else ""))
    put("   x20w = that week's volume / its trailing 20-week average. close pos = where the close sat")
    put("   in the week's range (1.00 = at the high). Confirmation wants x20w >= 1.5 WITH close pos")
    put("   >= 0.6; heavy volume on a weak close is distribution, not accumulation.")

    f = r["fundamentals"]
    put("\n5. FUNDAMENTALS (brief)")
    if not f.get("available"):
        put(f"   unavailable — {f.get('error')}")
    else:
        put(f"   {f.get('name')}  |  {f.get('sector')} / {f.get('industry')}  |  "
            f"mcap Rs {_fmt(f.get('mcap_cr'), 0)} cr")
        put(f"   valuation       PE {_fmt(f.get('pe_trailing'), 1)} trailing / "
            f"{_fmt(f.get('pe_forward'), 1)} forward   PB {_fmt(f.get('pb'), 1)}   "
            f"EPS {_fmt(f.get('eps_trailing'))}")
        put(f"   quality         ROE {_fmt(f.get('roe_pct'), 1)}%   net margin "
            f"{_fmt(f.get('net_margin_pct'), 1)}%   D/E {_fmt(f.get('debt_to_equity'), 1)}   "
            f"div yield {_fmt(f.get('div_yield_pct'), 2)}%")
        put(f"   growth (YoY)    revenue {_fmt(f.get('rev_growth_yoy_pct'), 1)}%   "
            f"quarterly earnings {_fmt(f.get('eps_growth_yoy_pct'), 1)}%   "
            f"beta {_fmt(f.get('beta'), 2)}")
        if f.get("quarters"):
            put(f"   quarters (Rs cr)  {'period':<12}{'revenue':>10}{'op profit':>11}{'net profit':>12}")
            for q in f["quarters"]:
                put(f"                     {q['period']:<12}{_fmt(q['revenue_cr'], 0):>10}"
                    f"{_fmt(q['op_profit_cr'], 0):>11}{_fmt(q['net_profit_cr'], 0):>12}")

    e, n = r["earnings"], r["news"]
    put("\n6. NEWS & EARNINGS")
    if e.get("known"):
        put(f"   last results    {e.get('last_results')}  "
            f"({_fmt(e.get('weeks_since_results'), 1)} weeks ago)"
            + ("   ** results fell inside the breakout window **"
               if e.get("results_in_breakout_window") else ""))
        if e.get("cache_may_be_stale"):
            put("                   ** that is more than 20 weeks, so a quarter is probably "
                "missing from nse_results_dates.json — re-run nse_results_dates.py before "
                "trusting the earnings flag **")
    else:
        put("   last results    unknown (no entry in nse_results_dates.json)")
    if n.get("error"):
        put(f"   headlines       unavailable — {n['error']}")
    elif not n.get("items"):
        put(f"   headlines       nothing in the last {n['window_days']} days for {n.get('query')}")
    else:
        put(f"   headlines (last {n['window_days']} days, newest first)")
        for it in n["items"]:
            put(f"     {it['date']}  {it['title'][:98]}")
    put(f"\n   {r['disclaimer']}")
    return "\n".join(out)


def main():
    p = argparse.ArgumentParser(
        description="One-stock VCP dossier: status, plan, weekly volume, fundamentals, news.")
    p.add_argument("symbol", help="NSE symbol, e.g. TITAN (with or without .NS)")
    p.add_argument("--weeks", type=int, default=8, help="Weekly volume rows to print (default 8).")
    p.add_argument("--json", action="store_true", help="Emit the whole dossier as JSON.")
    p.add_argument("--offline", action="store_true", help="Skip the fundamentals/news network calls.")
    # gate parameters — defaults MUST mirror weekly_breakout_vcp.py
    p.add_argument("--min-turnover-cr", type=float, default=2.0)
    p.add_argument("--min-price", type=float, default=30.0)
    p.add_argument("--min-weeks", type=int, default=60)
    p.add_argument("--base-len", type=int, default=20)
    p.add_argument("--max-base-depth", type=float, default=0.35)
    p.add_argument("--near-high-frac", type=float, default=0.75)
    p.add_argument("--min-ceiling-touches", type=int, default=2)
    p.add_argument("--min-pullbacks", type=int, default=2)
    p.add_argument("--max-final-pullback", type=float, default=10.0)
    p.add_argument("--min-vol-mult", type=float, default=1.5)
    p.add_argument("--min-close-strength", type=float, default=0.6)
    p.add_argument("--max-ext-mult", type=float, default=1.25)
    cfg = p.parse_args()

    # The report carries rupee amounts and dashes; a cp1252 console would mangle
    # them into '?' and make the numbers hard to read.
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    r = build(cfg.symbol, cfg)
    print(json.dumps(r, indent=2, default=str) if cfg.json else render(r))


if __name__ == "__main__":
    main()
