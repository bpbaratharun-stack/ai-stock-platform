"""
NSE FACTOR SCREENER & RESEARCH TERMINAL  (backend)
==================================================
Honest factor screener — NOT a signal engine. Serves descriptive momentum/
technical factor rankings (no buy/sell, no confidence, no price targets).
Includes an optional Gemini-powered plain-English explainer with hard-locked
honesty guardrails.

Reads data/scores.parquet (written by score_universe.py).
Set GEMINI_API_KEY in the environment to enable /explain.
"""

import os
import re
import glob
import json
import uuid
import logging
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager

import numpy as np
import pandas as pd
import requests
import yfinance as yf
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

# Optional Gemini — server still runs if the package/key is absent
try:
    from google import genai
    from google.genai import types
    _GENAI_OK = True
except Exception:
    _GENAI_OK = False

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s [%(levelname)s] %(message)s",
                    handlers=[logging.StreamHandler()])
log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
DISCLAIMER = ("Factor rankings are descriptive screening metrics, not buy/sell "
              "advice or return forecasts. Independent backtesting found no "
              "return-predictive edge in these signals. Do your own research.")

# Locate data/scores.parquet whether main.py is in backend/ or backend/api/.
_HERE = os.path.dirname(os.path.abspath(__file__))
SCORES_PATH = os.environ.get("SCORES_PATH") or next(
    (p for p in (os.path.join(_HERE, "data", "scores.parquet"),
                 os.path.join(os.path.dirname(_HERE), "data", "scores.parquet"))
     if os.path.exists(p)),
    os.path.join(_HERE, "data", "scores.parquet"))

# holdings.json lives alongside scores.parquet in data/
HOLDINGS_PATH = os.environ.get("HOLDINGS_PATH") or next(
    (p for p in (os.path.join(_HERE, "data", "holdings.json"),
                 os.path.join(os.path.dirname(_HERE), "data", "holdings.json"))
     if os.path.exists(p)),
    os.path.join(_HERE, "data", "holdings.json"))

# Realized-trade ledger lives beside holdings.json.
BOOKED_PATH = os.environ.get("BOOKED_PATH") or os.path.join(
    os.path.dirname(HOLDINGS_PATH), "booked.json")

# Paper-trading (mock) book — virtual trades to test the strategy, beside holdings.
PAPER_PATH = os.environ.get("PAPER_PATH") or os.path.join(
    os.path.dirname(HOLDINGS_PATH), "paper_trades.json")

TTL_VIX, TTL_PX = 300, 300
FALLBACK_VIX = 16.0
FALLBACK_USDINR = 86.0
MIN_HISTORY_BARS = 65
_SYMBOL_RE = re.compile(r"^[A-Z0-9]{1,20}(\.(NS|BO))?$")

INDEX_MAPPINGS: dict[str, list[str]] = {
    "NIFTY50": ["RELIANCE.NS", "TCS.NS", "HDFCBANK.NS", "INFY.NS", "ICICIBANK.NS",
                "BHARTIARTL.NS", "SBIN.NS", "LTIM.NS", "ITC.NS", "HINDUNILVR.NS"],
    "BANKNIFTY": ["HDFCBANK.NS", "ICICIBANK.NS", "SBIN.NS", "KOTAKBANK.NS", "AXISBANK.NS",
                  "PNB.NS", "BANKBARODA.NS", "FEDERALBNK.NS", "INDUSINDBK.NS", "IDFCFIRSTB.NS"],
}
UNIVERSE_SCAN_LIMIT = 1500   # return the full ranked universe; the UI filters/sorts client-side

# Gemini explainer
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
_gemini = genai.Client(api_key=GEMINI_API_KEY) if (_GENAI_OK and GEMINI_API_KEY) else None
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
_explain_cache: "OrderedDict" = OrderedDict()   # (symbol, scored_date) -> text (bounded LRU)
_EXPLAIN_CACHE_MAX = 500
GEMINI_SYSTEM = (
    "You explain technical/momentum factor data for an NSE stock screener to a "
    "non-expert, in plain English. STRICT RULES: never give buy/sell/hold advice; "
    "never predict price or returns; never call a stock a good or bad investment; "
    "never imply the ranking forecasts performance. These are descriptive screening "
    "metrics with no proven predictive edge. Keep it to 3-4 short, neutral sentences. "
    "End with: 'Descriptive only - not advice.'"
)


# ---------------------------------------------------------------------------
# Tiny cache
# ---------------------------------------------------------------------------
class _SimpleCache:
    """TTL cache with a bounded LRU cap. Per-symbol/per-date keys (px:…, ohlc:…,
    high:…) would otherwise accumulate forever; the cap evicts the least-recently
    used entry once maxsize is exceeded."""
    def __init__(self, maxsize=256):
        self._s = OrderedDict()
        self._max = maxsize
    def get(self, k, ttl):
        import time
        e = self._s.get(k)
        if e and time.time() - e[0] <= ttl:
            self._s.move_to_end(k)
            return True, e[1]
        return False, None
    def set(self, k, v):
        import time
        self._s[k] = (time.time(), v)
        self._s.move_to_end(k)
        while len(self._s) > self._max:
            self._s.popitem(last=False)

CACHE = _SimpleCache()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _flatten(df):
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    return df

def safe_scalar(s):
    if isinstance(s, pd.DataFrame): return float(s.iloc[:, 0].dropna().iloc[-1])
    if isinstance(s, pd.Series):    return float(s.dropna().iloc[-1])
    return float(s)

def _validate_symbol(symbol: str) -> str:
    sym = symbol.strip().upper()
    if not _SYMBOL_RE.match(sym):
        raise HTTPException(400, f"Invalid symbol '{symbol}'.")
    return sym


def engineer_features(df: pd.DataFrame) -> pd.DataFrame:
    """Indicators for the chart overlay + display only (model runs offline)."""
    df = df.copy()
    df["Return"] = df["Close"].pct_change().fillna(0)
    delta = df["Close"].diff()
    # Wilder's RSI: exponential smoothing with alpha = 1/period (not a simple
    # rolling mean, which reacts too fast and disagrees with every charting tool).
    gain = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False, min_periods=14).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / 14, adjust=False, min_periods=14).mean()
    df["RSI"] = 100 - (100 / (1 + gain / (loss + 1e-9)))
    df["EMA20"] = df["Close"].ewm(span=20, adjust=False).mean()
    df["EMA50"] = df["Close"].ewm(span=50, adjust=False).mean()
    df.dropna(inplace=True)
    return df


# ---------------------------------------------------------------------------
# Scores store
# ---------------------------------------------------------------------------
class ScoreStore:
    REQUIRED = {"date", "symbol", "name", "sector", "exchange",
                "price", "rsi", "ret_3m", "score", "rank_pct"}

    def __init__(self, path):
        self.path = path
        self.df = None
        self.scored_date = None
        self.reload()

    def reload(self):
        if not os.path.exists(self.path):
            log.warning("Scores file not found at %s — store empty.", self.path)
            self.df, self.scored_date = None, None
            return
        try:
            df = pd.read_parquet(self.path)
            missing = self.REQUIRED - set(df.columns)
            if missing:
                raise ValueError(f"scores.parquet missing: {sorted(missing)}")
            df["date"] = pd.to_datetime(df["date"])
            latest = df["date"].max()
            df = df[df["date"] == latest].copy()
            df["symbol"] = df["symbol"].str.upper()
            self.df = df.reset_index(drop=True)
            self.scored_date = latest.strftime("%Y-%m-%d")
            log.info("Factor data loaded: %d symbols as of %s.", len(self.df), self.scored_date)
        except Exception as exc:
            log.error("Failed to load scores: %s", exc)
            self.df, self.scored_date = None, None

    @property
    def ready(self): return self.df is not None and len(self.df) > 0
    def get(self, sym):
        if not self.ready: return None
        r = self.df[self.df["symbol"] == sym.upper()]
        return None if r.empty else r.iloc[0].to_dict()
    def members(self, syms):
        if not self.ready: return pd.DataFrame()
        return self.df[self.df["symbol"].isin([s.upper() for s in syms])].copy()
    def top(self, limit):
        if not self.ready: return pd.DataFrame()
        return self.df.sort_values("rank_pct", ascending=False).head(limit).copy()
    def search(self, q, k=10):
        if not self.ready: return []
        q = q.upper()
        m = self.df[self.df["symbol"].str.contains(q, na=False)
                    | self.df["name"].str.upper().str.contains(q, na=False)]
        return [{"symbol": r["symbol"], "name": r["name"]} for _, r in m.head(k).iterrows()]

STORE: ScoreStore | None = None


# ---------------------------------------------------------------------------
# VIX / NIFTY (descriptive market context)
# ---------------------------------------------------------------------------
def fetch_vix():
    hit, v = CACHE.get("vix", TTL_VIX)
    if hit: return v
    try:
        raw = _flatten(yf.download("^INDIAVIX", period="5d", progress=False, timeout=5, auto_adjust=False))
        cur, prev = safe_scalar(raw["Close"].iloc[-1:]), safe_scalar(raw["Close"].iloc[-2:-1])
        res = {"current": round(cur, 2), "change_pct": round((cur - prev) / prev * 100, 2),
               "is_fallback": False}
    except Exception as exc:
        log.warning("VIX fetch failed (%s)", exc)
        res = {"current": FALLBACK_VIX, "change_pct": 0.0, "is_fallback": True}
    CACHE.set("vix", res)
    return res


def fetch_usdinr():
    """Live USD→INR rate for converting US holdings into the INR base."""
    hit, v = CACHE.get("usdinr", TTL_PX)
    if hit: return v
    try:
        raw = _flatten(yf.download("USDINR=X", period="5d", progress=False, timeout=5, auto_adjust=False))
        res = {"rate": round(safe_scalar(raw["Close"].iloc[-1:]), 4), "is_fallback": False}
    except Exception as exc:
        log.warning("USDINR fetch failed (%s)", exc)
        res = {"rate": FALLBACK_USDINR, "is_fallback": True}
    CACHE.set("usdinr", res)
    return res


# A holding whose "symbol" is an all-digit AMFI scheme code is an Indian mutual
# fund, priced from AMFI daily NAV (via mfapi.in) rather than yfinance.
def _is_mf_code(sym: str) -> bool:
    return str(sym).strip().isdigit()


def _fetch_one_mf_nav(code: str) -> dict | None:
    """Latest + previous NAV and a short NAV history for one AMFI scheme code,
    from the free mfapi.in mirror of AMFI's daily NAV file."""
    try:
        r = requests.get(f"https://api.mfapi.in/mf/{code}", timeout=8)
        r.raise_for_status()
        j = r.json()
        data = j.get("data") or []                       # newest-first: [{date, nav}, ...]
        if not data:
            return None
        navs = []
        for row in data:
            try:
                navs.append(float(row["nav"]))
            except (KeyError, ValueError, TypeError):
                pass
        if not navs:
            return None
        last = navs[0]
        prev = navs[1] if len(navs) >= 2 else last
        spark = [round(x, 2) for x in navs[:22][::-1]]    # oldest→newest for the sparkline
        return {"last": last, "prev": prev, "spark": spark,
                "name": (j.get("meta") or {}).get("scheme_name")}
    except Exception:
        return None


def fetch_mf_navs(codes: list[str]) -> dict:
    """{scheme_code: {"last","prev","spark","name"}} for Indian mutual funds."""
    codes = sorted({str(c).strip() for c in codes if _is_mf_code(c)})
    if not codes:
        return {}
    key = "mf:" + ",".join(codes)
    hit, v = CACHE.get(key, TTL_PX)
    if hit:
        return v
    with ThreadPoolExecutor(max_workers=6) as ex:
        out = dict(zip(codes, ex.map(_fetch_one_mf_nav, codes)))
    CACHE.set(key, out)
    return out


def _panel_recent_closes() -> dict:
    """{symbol: {last, prev, spark, date}} from our own NSE bhavcopy panel.

    Yahoo is frequently a session BEHIND on NSE names — on 2026-11-07, 56 of 57
    NSE holdings had no 06-Nov close on Yahoo while the bhavcopy did. The panel
    is the official exchange EOD, so it is the better source once it is in.
    Keyed on the panel fingerprint, so an ingest refreshes it immediately."""
    key = f"panelpx:{_panel_fingerprint()}"
    hit, v = CACHE.get(key, 86400)
    if hit:
        return v
    out: dict = {}
    try:
        path = os.path.join(os.path.dirname(SCORES_PATH), "panel.parquet")
        df = pd.read_parquet(path, columns=["date", "symbol", "close"])
        df = df.sort_values(["symbol", "date"]).groupby("symbol", observed=True).tail(22)
        for sym, g in df.groupby("symbol", observed=True):
            cl = [float(x) for x in g["close"].tolist()]
            if not cl:
                continue
            out[str(sym).upper()] = {
                "last": cl[-1], "prev": cl[-2] if len(cl) > 1 else cl[-1],
                "spark": [round(x, 2) for x in cl],
                "date": str(pd.Timestamp(g["date"].iloc[-1]).date()),
            }
    except Exception as exc:
        log.warning("panel price fallback unavailable: %s", exc)
    CACHE.set(key, out)
    return out


def fetch_last_prices(symbols: list[str]) -> dict:
    """{symbol: {"last", "prev", "spark"}} from one cached batch download.
    'spark' is up to ~22 recent daily closes for a per-holding sparkline.
    All-digit symbols are AMFI scheme codes, priced from mutual-fund NAV."""
    syms = sorted({s.upper() for s in symbols})
    if not syms: return {}
    key = "px:" + ",".join(syms)
    hit, v = CACHE.get(key, TTL_PX)
    if hit: return v

    mf_codes = [s for s in syms if _is_mf_code(s)]
    yf_syms = [s for s in syms if not _is_mf_code(s)]
    out: dict = {}
    if mf_codes:
        out.update(fetch_mf_navs(mf_codes))              # {code: {..,"name"} | None}
    if yf_syms:
        try:
            multi = len(yf_syms) > 1
            raw = yf.download(yf_syms, period="1mo", progress=False, timeout=15,
                              group_by="ticker" if multi else "column", auto_adjust=False)
            for s in yf_syms:
                try:
                    closes = (raw[s]["Close"] if multi else _flatten(raw)["Close"]).dropna()
                    last = float(closes.iloc[-1])
                    prev = float(closes.iloc[-2]) if len(closes) >= 2 else last
                    spark = [round(float(x), 2) for x in closes.iloc[-22:].tolist()]
                    out[s] = {"last": last, "prev": prev, "spark": spark,
                              "date": str(pd.Timestamp(closes.index[-1]).date()),
                              "source": "yfinance"}
                except Exception:
                    out[s] = None
        except Exception as exc:
            log.warning("Price batch fetch failed: %s", exc)
            for s in yf_syms:
                out.setdefault(s, None)
    # Our bhavcopy beats Yahoo on NSE names whenever it is further ahead. During
    # market hours Yahoo is live and the panel is yesterday's EOD, so compare
    # dates rather than always preferring one — newest wins.
    nse = [s for s in syms if s.endswith(".NS")]
    if nse:
        panel_px = _panel_recent_closes()
        for s in nse:
            pr = panel_px.get(s)
            if not pr:
                continue
            cur = out.get(s)
            if cur is None or pr["date"] > (cur.get("date") or ""):
                out[s] = {"last": pr["last"], "prev": pr["prev"], "spark": pr["spark"],
                          "date": pr["date"], "source": "bhavcopy"}

    CACHE.set(key, out)
    return out


# Mechanical post-breakout rule + live-state thresholds (all disclosed in the UI)
BREAKOUT_HORIZON_TD = 20      # fixed-horizon exit: next-day open held ~4 weeks
STATE_FAIL_PCT = -5.0         # NOW this far below the breakout close -> FAILED
STATE_EXT_PCT = 10.0          # NOW this far above the breakout close -> EXTENDED


def fetch_ohlc_since(symbols: list[str], since_date: str) -> dict:
    """Per-symbol post-breakout stats from since_date: the high, the first
    session's open (mechanical next-day entry) and the daily close path
    (for a fixed-horizon exit). One cached batch download."""
    syms = sorted({s.upper() for s in symbols})
    if not syms: return {}
    key = f"ohlc:{since_date}:" + ",".join(syms)
    hit, v = CACHE.get(key, TTL_PX)
    if hit: return v

    out: dict = {}
    try:
        multi = len(syms) > 1
        raw = yf.download(syms, start=since_date, progress=False, timeout=20,
                          group_by="ticker" if multi else "column", auto_adjust=False)
        for s in syms:
            try:
                d = raw[s] if multi else _flatten(raw)
                o, h, c = d["Open"].dropna(), d["High"].dropna(), d["Close"].dropna()
                out[s] = {
                    "high": round(float(h.max()), 2) if len(h) else None,
                    "entry_open": round(float(o.iloc[0]), 2) if len(o) else None,
                    "closes": [round(float(x), 2) for x in c.tolist()],
                }
            except Exception:
                out[s] = None
    except Exception as exc:
        log.warning("OHLC-since fetch failed: %s", exc)
        out = {s: None for s in syms}
    CACHE.set(key, out)
    return out


# ---------------------------------------------------------------------------
# Descriptive band (NO buy/sell, NO confidence)
# ---------------------------------------------------------------------------
def market_regime(vix):
    if vix <= 14.0: return "LOW_VOLATILITY"
    if vix > 17.5:  return "HIGH_VOLATILITY"
    return "NORMAL_VOLATILITY"

def derive_band(rank_pct: float) -> dict:
    pct = round(rank_pct * 100, 1)
    if   rank_pct >= 0.80: band = "TOP QUINTILE"
    elif rank_pct >= 0.60: band = "UPPER"
    elif rank_pct >= 0.40: band = "MIDDLE"
    elif rank_pct >= 0.20: band = "LOWER"
    else:                  band = "BOTTOM QUINTILE"
    return {"band": band, "percentile": pct}

def factor_trend(row: dict) -> str:
    d = row.get("rank_delta")
    if d is not None and not pd.isna(d):
        return "RISING" if float(d) >= 0 else "FALLING"
    return "RISING" if float(row.get("rank_pct", 0.5)) >= 0.5 else "FALLING"


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(app):
    global STORE
    STORE = ScoreStore(SCORES_PATH)
    yield

app = FastAPI(title="NSE Factor Screener", lifespan=lifespan)

# Explicit local origins only. allow_origins=["*"] together with
# allow_credentials=True is an invalid/insecure CORS combination (the browser
# rejects a wildcard when credentials are allowed), and an app-wide wildcard
# would also collide with an OAuth-protected MCP mount. Override via
# ALLOWED_ORIGINS (comma-separated) if the frontend runs on another port.
ALLOWED_ORIGINS = [o.strip() for o in os.environ.get(
    "ALLOWED_ORIGINS",
    "http://localhost:3000,http://127.0.0.1:3000,http://localhost:5173,http://127.0.0.1:5173",
).split(",") if o.strip()]
app.add_middleware(CORSMiddleware, allow_origins=ALLOWED_ORIGINS, allow_credentials=True,
                   allow_methods=["*"], allow_headers=["*"])


@app.post("/admin/reload")
def admin_reload():
    if STORE is None: raise HTTPException(503, "Store not initialized.")
    STORE.reload()
    return {"reloaded": True, "scored_date": STORE.scored_date,
            "symbols": 0 if STORE.df is None else len(STORE.df)}


def compute_factor_breakdown(df: pd.DataFrame) -> list[dict]:
    """Component momentum/technical readings for ONE stock, from its own price
    history. Descriptive — shows what underlies the composite. No predictions."""
    close = df["Close"]
    n = len(close)

    def chg(k):
        return None if n <= k else round((float(close.iloc[-1]) / float(close.iloc[-1 - k]) - 1) * 100, 1)

    ret_21, mom_63 = chg(21), chg(63)
    rsi = round(float(df["RSI"].iloc[-1]), 1) if "RSI" in df.columns else None
    dist_high = round((float(close.iloc[-1]) / float(close.iloc[-63:].max()) - 1) * 100, 1) if n >= 63 else None
    if "Volume" in df.columns and n >= 20:
        va = float(df["Volume"].iloc[-20:].mean())
        vol_chg = round((float(df["Volume"].iloc[-1]) / va - 1) * 100, 1) if va > 0 else None
    else:
        vol_chg = None
    px_ma50 = round((float(close.iloc[-1]) / float(close.iloc[-50:].mean()) - 1) * 100, 1) if n >= 50 else None

    sign = lambda v: "pos" if (v is not None and v >= 0) else "neg"
    rsi_tone = "neutral" if rsi is None else ("neg" if rsi > 70 else ("pos" if rsi < 30 else "neutral"))
    return [
        {"label": "1M RETURN",      "value": ret_21,   "unit": "%", "tone": sign(ret_21),  "hint": "1-month price change"},
        {"label": "3M MOMENTUM",    "value": mom_63,   "unit": "%", "tone": sign(mom_63),  "hint": "3-month price change"},
        {"label": "RSI (14)",       "value": rsi,      "unit": "",  "tone": rsi_tone,       "hint": "overbought >70 · oversold <30"},
        {"label": "BELOW 63D HIGH", "value": dist_high, "unit": "%", "tone": "neutral",     "hint": "distance from recent peak"},
        {"label": "VOLUME vs 20D",  "value": vol_chg,  "unit": "%", "tone": sign(vol_chg),  "hint": "today's volume vs 20-day average"},
        {"label": "PRICE vs 50D MA", "value": px_ma50, "unit": "%", "tone": sign(px_ma50),  "hint": "distance from 50-day moving average"},
    ]


@app.get("/profile/{symbol}", operation_id="profile")
def profile(symbol: str):
    sym = _validate_symbol(symbol)
    vix_data = fetch_vix()
    row = STORE.get(sym) if STORE else None
    in_universe = row is not None

    if in_universe:
        prof = derive_band(float(row["rank_pct"]))
        prof["composite_score"] = round(float(row["score"]), 4)
        meta_rsi, store_price = round(float(row["rsi"]), 2), float(row["price"])
        ret_3m, trend = round(float(row["ret_3m"]), 2), factor_trend(row)
    else:
        prof = {"band": "NOT RANKED", "percentile": None, "composite_score": None}
        meta_rsi, store_price, ret_3m, trend = None, None, None, "—"

    ohlc, comparison, current_close = [], [], store_price
    breakdown = []
    try:
        raw = _flatten(yf.download(sym, period="1y", progress=False, timeout=5, auto_adjust=False))
        if not raw.empty and len(raw) >= MIN_HISTORY_BARS:
            df = engineer_features(pd.DataFrame({
                "Open": raw["Open"].squeeze(), "High": raw["High"].squeeze(),
                "Low": raw["Low"].squeeze(), "Close": raw["Close"].squeeze(),
                "Volume": raw["Volume"].squeeze()}, index=raw.index))
            current_close = safe_scalar(df["Close"])
            if meta_rsi is None: meta_rsi = round(safe_scalar(df["RSI"]), 2)
            breakdown = compute_factor_breakdown(df)
            ohlc = [{"x": int(df.index[i].timestamp() * 1000),
                     "y": [round(float(df["Open"].iloc[i]), 2), round(float(df["High"].iloc[i]), 2),
                           round(float(df["Low"].iloc[i]), 2), round(float(df["Close"].iloc[i]), 2)],
                     "ema20": round(float(df["EMA20"].iloc[i]), 2),
                     "ema50": round(float(df["EMA50"].iloc[i]), 2)} for i in range(-45, 0)]
            comparison = [{"timestamp": int(df.index[i].timestamp() * 1000),
                           "close": round(float(df["Close"].iloc[i]), 2),
                           "rsi": round(float(df["RSI"].iloc[i]), 1)} for i in range(-45, 0)]
    except Exception as exc:
        log.warning("Chart fetch failed %s: %s", sym, exc)

    if current_close is None:
        if not in_universe:
            raise HTTPException(404, f"{sym} is not in the ranked universe and live data is unavailable.")
        current_close = store_price

    return {
        "symbol": sym,
        "meta": {"current_price": round(current_close, 2), "rsi": meta_rsi,
                 "market_regime": market_regime(vix_data["current"]),
                 "factor_trend": trend, "in_universe": in_universe},
        "factor_profile": {**prof, "scored_date": STORE.scored_date if STORE else None},
        "factors": {"rsi": meta_rsi, "ret_3m_pct": ret_3m},
        "factor_breakdown": breakdown,
        "vix_snapshot": vix_data,
        "analytics": {"ohlc": ohlc, "comparison": comparison},
        "disclaimer": DISCLAIMER,
    }


def _rows(df, bench_3m):
    out = []
    for _, r in df.iterrows():
        row = r.to_dict()
        b = derive_band(float(row["rank_pct"]))
        out.append({
            "symbol": str(row["symbol"]).replace(".NS", "").replace(".BO", ""),
            "sector": str(row.get("sector", "UNKNOWN")),
            "price": round(float(row["price"]), 2),
            "rsi": round(float(row["rsi"]), 1),
            "band": b["band"], "percentile": b["percentile"],
            "factor_trend": factor_trend(row),
            # 3-month excess return vs the universe-median 3m return (peer-relative).
            "relative_strength": round(float(row.get("ret_3m", 0.0)) - bench_3m, 2),
        })
    out.sort(key=lambda x: x["percentile"], reverse=True)
    return out


@app.get("/screener/{index_name}", operation_id="screening")
def screener(index_name: str, limit: int = Query(default=UNIVERSE_SCAN_LIMIT, ge=1, le=2000)):
    idx = index_name.strip().upper()
    if STORE is None or not STORE.ready:
        raise HTTPException(503, "Factor data empty. Run the scorer, then POST /admin/reload.")
    if idx == "UNIVERSE":       df = STORE.top(limit)
    elif idx in INDEX_MAPPINGS: df = STORE.members(INDEX_MAPPINGS[idx])
    else: raise HTTPException(404, f"Unknown index '{index_name}'. Use a named index or 'UNIVERSE'.")
    if df.empty: raise HTTPException(404, f"No ranked symbols for '{idx}'.")

    # Peer-relative benchmark: the UNIVERSE median 3-month return, not Nifty 50.
    # A large-cap index is the wrong yardstick for a broad, small/mid-cap-heavy
    # universe — it manufactures apparent alpha out of pure size beta.
    bench_3m = round(float(STORE.df["ret_3m"].median()), 2)
    results = _rows(df, bench_3m)
    pcts = [r["percentile"] for r in results]

    return {
        "index": idx, "scored_date": STORE.scored_date,
        "summary": {
            "names": len(results),
            "top_quintile": sum(1 for r in results if r["percentile"] >= 80),
            "median_percentile": round(float(np.median(pcts)), 1),
            "overbought_rsi": sum(1 for r in results if r["rsi"] > 70),
            "benchmark": "universe_median_3m",
            "universe_median_3m_return": bench_3m,
        },
        "results": results,
        "disclaimer": DISCLAIMER,
    }


@app.get("/sector-factors")
def sector_factors():
    if STORE is None or not STORE.ready:
        raise HTTPException(503, "Factor data empty. Run the scorer, then POST /admin/reload.")
    agg = STORE.df.groupby("sector")["rank_pct"].agg(["mean", "count"]).reset_index()
    out = []
    for _, r in agg.iterrows():
        avg = round(float(r["mean"]) * 100, 1)
        tilt = "ABOVE AVERAGE" if avg >= 58 else ("BELOW AVERAGE" if avg <= 43 else "AVERAGE")
        out.append({"sector": r["sector"], "tilt": tilt,
                    "avg_percentile": avg, "n_tickers": int(r["count"])})
    out.sort(key=lambda x: x["avg_percentile"], reverse=True)
    return {"sectors": out, "scored_date": STORE.scored_date, "disclaimer": DISCLAIMER}


def load_holdings() -> dict:
    """Read user positions from holdings.json. Raises 404 if absent/malformed."""
    if not os.path.exists(HOLDINGS_PATH):
        raise HTTPException(404, f"No holdings file at {HOLDINGS_PATH}. Create data/holdings.json.")
    try:
        with open(HOLDINGS_PATH, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
        positions = doc.get("positions", [])
        if not isinstance(positions, list):
            raise ValueError("'positions' must be a list")
        return {"base_currency": (doc.get("base_currency") or "INR").upper(),
                "positions": positions}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(500, f"Could not parse holdings.json: {exc}")


def save_holdings(doc: dict) -> None:
    """Atomically rewrite holdings.json (temp file + os.replace)."""
    tmp = HOLDINGS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=2)
    os.replace(tmp, HOLDINGS_PATH)


def load_booked() -> dict:
    """Read the realized-trade ledger (booked.json). Empty if absent."""
    if not os.path.exists(BOOKED_PATH):
        return {"trades": []}
    try:
        with open(BOOKED_PATH, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
        trades = doc.get("trades", [])
        return {"trades": trades if isinstance(trades, list) else []}
    except Exception as exc:
        raise HTTPException(500, f"Could not parse booked.json: {exc}")


def save_booked(doc: dict) -> None:
    tmp = BOOKED_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=2)
    os.replace(tmp, BOOKED_PATH)


def _normalize_holding_symbol(sym: str, exch: str) -> str:
    """NSE positions carry a .NS suffix; US positions (stocks & funds) are the
    bare ticker; Indian mutual funds (MF) are stored as their AMFI scheme code."""
    if exch == "MF":
        code = sym.strip()
        if not code.isdigit():
            raise HTTPException(400, "Indian mutual funds are added by their numeric "
                                     "AMFI scheme code (e.g. 120503).")
        return code
    s = sym.strip().upper()
    if not _SYMBOL_RE.match(s):
        raise HTTPException(400, f"Invalid symbol '{sym}'.")
    if exch in ("US", "USMF"):
        return s.replace(".NS", "").replace(".BO", "")
    return s if s.endswith((".NS", ".BO")) else s + ".NS"


class PositionIn(BaseModel):
    symbol: str
    exchange: str = "NSE"
    qty: float
    avg_price: float


@app.post("/portfolio/positions")
def add_position(pos: PositionIn):
    """Add a holding (or accumulate into an existing one at a weighted-average
    cost). Validates the ticker by requiring a live price before saving."""
    exch = pos.exchange.strip().upper()
    if exch not in ("NSE", "US", "MF", "USMF"):
        raise HTTPException(400, "exchange must be 'NSE', 'US', 'MF' (Indian fund) or 'USMF'.")
    if pos.qty <= 0 or pos.avg_price <= 0:
        raise HTTPException(400, "qty and avg_price must be positive.")
    sym = _normalize_holding_symbol(pos.symbol, exch)

    px = fetch_last_prices([sym]).get(sym)
    if px is None:
        hint = ("Check the AMFI scheme code at mfapi.in." if exch == "MF"
                else "Check the ticker (NSE uses the yfinance NSE name; US/US funds use the plain ticker).")
        raise HTTPException(422, f"No live price/NAV found for '{sym}'. {hint}")
    name = px.get("name")                               # mutual funds carry a scheme name

    doc = load_holdings()
    for p in doc["positions"]:
        if (str(p["symbol"]).upper() == sym
                and str(p.get("exchange", "NSE")).upper() == exch):
            oq, oa = float(p["qty"]), float(p["avg_price"])
            nq = oq + pos.qty
            p["avg_price"] = round((oq * oa + pos.qty * pos.avg_price) / nq, 4)
            p["qty"] = round(nq, 4)
            if name:
                p["name"] = name
            break
    else:
        new = {"symbol": sym, "exchange": exch, "qty": pos.qty, "avg_price": pos.avg_price}
        if name:
            new["name"] = name
        doc["positions"].append(new)
    save_holdings(doc)
    return {"ok": True, "symbol": sym, "positions": doc["positions"]}


@app.delete("/portfolio/positions/{symbol}")
def remove_position(symbol: str, exchange: str = Query(default=None)):
    """Remove a holding by display symbol (suffix-insensitive), optionally
    scoped to an exchange when the same ticker exists on both."""
    target = symbol.strip().upper().replace(".NS", "").replace(".BO", "")

    def matches(p):
        ps = str(p["symbol"]).upper().replace(".NS", "").replace(".BO", "")
        if ps != target:
            return False
        return not exchange or str(p.get("exchange", "NSE")).upper() == exchange.upper()

    doc = load_holdings()
    kept = [p for p in doc["positions"] if not matches(p)]
    if len(kept) == len(doc["positions"]):
        raise HTTPException(404, f"No position matching '{symbol}'.")
    doc["positions"] = kept
    save_holdings(doc)
    return {"ok": True, "removed": target, "positions": kept}


class PositionEdit(BaseModel):
    qty: float
    avg_price: float
    exchange: str | None = None


@app.put("/portfolio/positions/{symbol}")
def edit_position(symbol: str, body: PositionEdit):
    """Replace an existing holding's quantity and average buy price outright
    (unlike POST, which accumulates). Optionally scoped by exchange."""
    if body.qty <= 0 or body.avg_price <= 0:
        raise HTTPException(400, "qty and avg_price must be positive.")
    target = symbol.strip().upper().replace(".NS", "").replace(".BO", "")

    doc = load_holdings()
    updated = None
    for p in doc["positions"]:
        ps = str(p["symbol"]).upper().replace(".NS", "").replace(".BO", "")
        if ps != target:
            continue
        if body.exchange and str(p.get("exchange", "NSE")).upper() != body.exchange.upper():
            continue
        p["qty"] = round(body.qty, 4)
        p["avg_price"] = round(body.avg_price, 4)
        updated = p
        break
    if updated is None:
        raise HTTPException(404, f"No position matching '{symbol}'.")
    save_holdings(doc)
    return {"ok": True, "updated": updated, "positions": doc["positions"]}


@app.get("/portfolio")
def portfolio():
    """Live P&L across NSE + US holdings, rolled up into an INR base using USDINR.
    Descriptive reporting only — your entered cost basis vs. latest market price."""
    doc = load_holdings()
    positions = doc["positions"]
    if not positions:
        return {"holdings": [], "summary": {}, "fx": fetch_usdinr(),
                "allocation": {}, "disclaimer": DISCLAIMER}

    fx = fetch_usdinr()
    rate = float(fx["rate"])
    prices = fetch_last_prices([p["symbol"] for p in positions])

    holdings, stale = [], []
    tot_inv = tot_val = tot_day = 0.0
    alloc = {"NSE": 0.0, "US": 0.0}

    for p in positions:
        sym = str(p["symbol"]).upper()
        exch = str(p.get("exchange", "NSE")).upper()
        is_usd = exch in ("US", "USMF")
        is_fund = exch in ("MF", "USMF")
        qty = float(p.get("qty", 0))
        avg = float(p.get("avg_price", 0))
        ccy = "USD" if is_usd else "INR"
        fxm = rate if is_usd else 1.0           # native → INR multiplier

        px = prices.get(sym)
        if px is None:
            last = prev = avg                   # fall back to cost basis; flag it
            spark = []
            stale.append(sym)
        else:
            last, prev, spark = px["last"], px["prev"], px.get("spark", [])

        invested_inr = qty * avg * fxm
        value_inr = qty * last * fxm
        pnl_inr = value_inr - invested_inr
        day_inr = qty * (last - prev) * fxm

        tot_inv += invested_inr
        tot_val += value_inr
        tot_day += day_inr
        alloc["US" if is_usd else "NSE"] += value_inr

        holdings.append({
            "symbol": sym.replace(".NS", "").replace(".BO", ""),
            "name": p.get("name"), "is_fund": is_fund,
            "exchange": exch, "currency": ccy, "qty": round(qty, 4),
            "avg_price": round(avg, 4 if is_fund else 2), "last_price": round(last, 4 if is_fund else 2),
            "invested_inr": round(invested_inr, 2), "value_inr": round(value_inr, 2),
            "pnl_inr": round(pnl_inr, 2),
            "pnl_pct": round((last / avg - 1) * 100, 2) if avg else 0.0,
            "day_change_pct": round((last / prev - 1) * 100, 2) if prev else 0.0,
            "day_change_inr": round(day_inr, 2),
            "spark": spark,
            "price_date": (px or {}).get("date"),
            "price_source": (px or {}).get("source"),
            "stale": px is None,
        })

    holdings.sort(key=lambda h: h["value_inr"], reverse=True)
    winners = [h for h in holdings if h["pnl_pct"] is not None]
    best = max(winners, key=lambda h: h["pnl_pct"], default=None)
    worst = min(winners, key=lambda h: h["pnl_pct"], default=None)
    tv = tot_val or 1.0

    return {
        "holdings": holdings,
        "summary": {
            "invested_inr": round(tot_inv, 2),
            "value_inr": round(tot_val, 2),
            "pnl_inr": round(tot_val - tot_inv, 2),
            "pnl_pct": round((tot_val / tot_inv - 1) * 100, 2) if tot_inv else 0.0,
            "day_change_inr": round(tot_day, 2),
            "day_change_pct": round(tot_day / (tot_val - tot_day) * 100, 2) if (tot_val - tot_day) else 0.0,
            "n_holdings": len(holdings),
            "best": {"symbol": best["symbol"], "pnl_pct": best["pnl_pct"]} if best else None,
            "worst": {"symbol": worst["symbol"], "pnl_pct": worst["pnl_pct"]} if worst else None,
        },
        "allocation": {"NSE": round(alloc["NSE"] / tv * 100, 1),
                       "US": round(alloc["US"] / tv * 100, 1)},
        "fx": {**fx, "pair": "USDINR"},
        "stale_symbols": stale,
        "disclaimer": DISCLAIMER,
    }


TTL_DIV = 43200   # dividends change rarely — cache each symbol's figures 12h
DIV_GRACE_DAYS = 540   # an annual payer up to ~6 months late still counts as a run-rate


def _dividend_facts(sym: str) -> dict:
    """Dividend run-rate per share for one ticker (native currency), from yfinance.

    A plain trailing-12-month sum has a cliff: a once-a-year payer shows its full
    dividend for 364 days and then silently reports ZERO in the days before it
    declares again (SAIL paid Rs 1.60 on 2025-09-08 — at 370 days that is a real
    payer reading as a non-payer). So when the TTM window is empty we fall back
    to the most recent COMPLETE 12-month cycle (the 365 days ending at the last
    payment) and flag it `stale`, as long as that payment is inside the grace
    window. Beyond it the stock has genuinely stopped paying and we report 0.

    Returns {dps, stale, last_date, days_since} — dps is the annual run-rate."""
    hit, v = CACHE.get(f"div2:{sym}", TTL_DIV)       # div2: shape changed from a float
    if hit:
        return v
    out = {"dps": 0.0, "stale": False, "last_date": None, "days_since": None}
    try:
        s = yf.Ticker(sym).dividends            # Series: ex-date -> dividend/share
        if s is not None and len(s):
            now = pd.Timestamp.now(tz=s.index.tz)
            ttm = float(s[s.index >= now - pd.Timedelta(days=365)].sum())
            last_d = s.index[-1]
            days = int((now - last_d).days)
            out["last_date"] = str(last_d.date())
            out["days_since"] = days
            if ttm > 0:
                out["dps"] = round(ttm, 4)
            elif days <= DIV_GRACE_DAYS:
                cycle = s[(s.index > last_d - pd.Timedelta(days=365)) & (s.index <= last_d)].sum()
                out["dps"] = round(float(cycle), 4)
                out["stale"] = out["dps"] > 0
    except Exception as exc:
        log.warning("Dividend fetch failed %s: %s", sym, exc)
    CACHE.set(f"div2:{sym}", out)
    return out


def fetch_dividends_ttm(symbols: list[str]) -> dict:
    """{symbol: {dps, stale, last_date, days_since}}. Cold symbols in parallel."""
    syms = sorted({s.upper() for s in symbols})
    if not syms:
        return {}
    with ThreadPoolExecutor(max_workers=8) as ex:
        vals = list(ex.map(_dividend_facts, syms))
    return dict(zip(syms, vals))


@app.get("/dividends")
def dividends():
    """Automated dividend run-rate per holding: current qty × trailing-12-month
    dividend/share (yfinance), rolled into an INR base. Descriptive — a forward
    income estimate at your current holdings, not a record of cash received."""
    doc = load_holdings()
    positions = doc["positions"]
    if not positions:
        return {"holdings": [], "summary": {}, "fx": fetch_usdinr(), "disclaimer": DISCLAIMER}

    fx = fetch_usdinr()
    rate = float(fx["rate"])
    # dividend/share only applies to stocks — mutual funds don't distribute per-unit
    divmap = fetch_dividends_ttm([p["symbol"] for p in positions
                                  if str(p.get("exchange", "NSE")).upper() not in ("MF", "USMF")])
    prices = fetch_last_prices([p["symbol"] for p in positions])   # cache hit if /portfolio just ran

    rows = []
    tot_income = tot_inv = tot_val = 0.0
    for p in positions:
        sym = str(p["symbol"]).upper()
        exch = str(p.get("exchange", "NSE")).upper()
        is_us = exch in ("US", "USMF")
        fxm = rate if is_us else 1.0
        qty = float(p.get("qty", 0))
        avg = float(p.get("avg_price", 0))
        facts = divmap.get(sym) or {}
        dps = float(facts.get("dps", 0.0))                # native dividend/share, annual run-rate
        px = prices.get(sym)
        last = px["last"] if px else avg

        annual_inr = qty * dps * fxm
        invested_inr = qty * avg * fxm
        value_inr = qty * last * fxm
        tot_income += annual_inr
        tot_inv += invested_inr
        tot_val += value_inr

        rows.append({
            "symbol": sym.replace(".NS", "").replace(".BO", ""),
            "exchange": exch, "currency": "USD" if is_us else "INR",
            "qty": round(qty, 4),
            "div_per_share_ttm": round(dps, 4),           # native ₹/$ per share
            "stale": bool(facts.get("stale")),            # run-rate from the last cycle, not the last 12m
            "last_div_date": facts.get("last_date"),
            "days_since_div": facts.get("days_since"),
            "annual_income_inr": round(annual_inr, 2),
            "yield_on_cost_pct": round(dps / avg * 100, 2) if avg else 0.0,
            "current_yield_pct": round(dps / last * 100, 2) if last else 0.0,
            "payer": dps > 0,
        })

    rows.sort(key=lambda r: r["annual_income_inr"], reverse=True)
    return {
        "holdings": rows,
        "summary": {
            "annual_income_inr": round(tot_income, 2),
            "n_payers": sum(1 for r in rows if r["payer"]),
            "n_holdings": len(rows),
            "portfolio_yield_pct": round(tot_income / tot_val * 100, 2) if tot_val else 0.0,
            "yield_on_cost_pct": round(tot_income / tot_inv * 100, 2) if tot_inv else 0.0,
        },
        "fx": {**fx, "pair": "USDINR"},
        "note": "TTM run-rate: current quantity × trailing-12-month dividend/share. "
                "A forward income estimate, not cash actually received.",
        "disclaimer": DISCLAIMER,
    }


SECTOR_CACHE_PATH = os.path.join(os.path.dirname(HOLDINGS_PATH), "sector_cache.json")
_sector_cache = None   # lazy {symbol: sector|null}; sectors are static so persist to disk


def _load_sector_cache() -> dict:
    global _sector_cache
    if _sector_cache is None:
        try:
            with open(SECTOR_CACHE_PATH, encoding="utf-8") as fh:
                _sector_cache = json.load(fh)
        except Exception:
            _sector_cache = {}
    return _sector_cache


def _fetch_sec_ind(sym: str) -> dict:
    """yfinance {sector, industry}. Yahoo's 'sector' is a broad GICS-style bucket
    (autos sit under Consumer Cyclical); 'industry' is the specific one shown per
    stock (Auto Manufacturers, Banks - Regional, ...)."""
    try:
        i = yf.Ticker(sym).info
        return {"sector": i.get("sector") or None, "industry": i.get("industry") or None}
    except Exception:
        return {"sector": None, "industry": None}


def sectors_for(symbols: list[str]) -> dict:
    """{symbol: {sector, industry}} from yfinance, persistently cached (delete
    sector_cache.json to refresh). Old string-format entries auto-migrate."""
    cache = _load_sector_cache()
    missing = [s for s in dict.fromkeys(symbols) if not isinstance(cache.get(s), dict)]
    if missing:
        with ThreadPoolExecutor(max_workers=8) as ex:
            cache.update(zip(missing, ex.map(_fetch_sec_ind, missing)))
        try:
            with open(SECTOR_CACHE_PATH + ".tmp", "w", encoding="utf-8") as fh:
                json.dump(cache, fh, indent=2)
            os.replace(SECTOR_CACHE_PATH + ".tmp", SECTOR_CACHE_PATH)
        except Exception as exc:
            log.warning("sector cache save failed: %s", exc)
    return {s: (cache.get(s) if isinstance(cache.get(s), dict)
                else {"sector": cache.get(s), "industry": None}) for s in symbols}


@app.get("/allocation")
def allocation():
    """Portfolio composition by market, sector and holding, plus concentration
    metrics — all weighted by live market value in the INR base. Descriptive."""
    doc = load_holdings()
    positions = doc["positions"]
    if not positions:
        return {"total_value_inr": 0, "by_market": [], "by_sector": [],
                "by_holding": [], "concentration": {}, "fx": fetch_usdinr(),
                "disclaimer": DISCLAIMER}

    fx = fetch_usdinr()
    rate = float(fx["rate"])
    prices = fetch_last_prices([p["symbol"] for p in positions])
    # funds don't have a stock sector — only look up the equity holdings
    secmap = sectors_for([str(p["symbol"]).upper() for p in positions
                          if str(p.get("exchange", "NSE")).upper() not in ("MF", "USMF")])

    total = 0.0
    per, mkt, sec, sym_industry, sym_sector = [], {"NSE": 0.0, "US": 0.0}, {}, {}, {}
    for p in positions:
        sym = str(p["symbol"]).upper()
        exch = str(p.get("exchange", "NSE")).upper()
        is_usd = exch in ("US", "USMF")
        is_fund = exch in ("MF", "USMF")
        fxm = rate if is_usd else 1.0
        qty, avg = float(p.get("qty", 0)), float(p.get("avg_price", 0))
        px = prices.get(sym)
        last = px["last"] if px else avg
        val = qty * last * fxm
        total += val
        mkt["US" if is_usd else "NSE"] += val
        if is_fund:
            sector = "Mutual Funds"
            industry = p.get("name") or "Mutual Fund"
        else:
            d = secmap.get(sym) or {}
            sector = d.get("sector") or "ETF / Other"          # broad bucket for the donut
            industry = d.get("industry") or d.get("sector") or "ETF / Other"  # specific, per stock
        sec[sector] = sec.get(sector, 0.0) + val
        disp = sym.replace(".NS", "").replace(".BO", "")
        sym_industry[disp] = industry
        sym_sector[disp] = sector
        per.append({"symbol": disp, "exchange": exch, "value_inr": val})

    t = total or 1.0
    per.sort(key=lambda x: x["value_inr"], reverse=True)
    wpct = lambda v: round(v / t * 100, 2)

    # by-holding: top 10 named + the rest rolled into "Others"
    by_holding = [{"symbol": h["symbol"], "value_inr": round(h["value_inr"], 2),
                   "pct": wpct(h["value_inr"])} for h in per[:10]]
    if len(per) > 10:
        rest = sum(h["value_inr"] for h in per[10:])
        by_holding.append({"symbol": f"Others ({len(per) - 10})",
                           "value_inr": round(rest, 2), "pct": wpct(rest)})

    hhi = round(sum((h["value_inr"] / t * 100) ** 2 for h in per), 0)  # 0–10000
    return {
        "total_value_inr": round(total, 2),
        "by_market": [{"name": k, "value_inr": round(v, 2), "pct": wpct(v)}
                      for k, v in mkt.items() if v > 0],
        "by_sector": sorted(({"name": k, "value_inr": round(v, 2), "pct": wpct(v)}
                             for k, v in sec.items()), key=lambda x: x["value_inr"], reverse=True),
        "by_holding": by_holding,
        "industries": sym_industry,
        "sectors": sym_sector,
        "concentration": {
            "n_holdings": len(per),
            "n_sectors": len([k for k in sec if k != "ETF / Other"]),
            "top5_pct": round(sum(h["value_inr"] for h in per[:5]) / t * 100, 1),
            "top10_pct": round(sum(h["value_inr"] for h in per[:10]) / t * 100, 1),
            "largest": {"symbol": per[0]["symbol"], "pct": wpct(per[0]["value_inr"])} if per else None,
            "hhi": hhi,
            "hhi_label": ("Concentrated" if hhi >= 2500 else "Moderate" if hhi >= 1500 else "Diversified"),
        },
        "fx": {**fx, "pair": "USDINR"},
        "disclaimer": DISCLAIMER,
    }


TTL_HIST = 3600   # portfolio history reconstruction cached 1h


@app.get("/portfolio-history")
def portfolio_history(months: int = Query(default=6, ge=1, le=24)):
    """Equity curve + risk. Reconstructs the daily value of your CURRENT holdings
    at historical prices (one batched download) vs Nifty 50, and derives beta,
    annualized volatility and max drawdown. NB: this values today's book back in
    time — it is not a record of the positions you actually held then."""
    hit, cached = CACHE.get(f"pfhist:{months}", TTL_HIST)
    if hit:
        return cached

    doc = load_holdings()
    positions = doc["positions"]
    if not positions:
        return {"curve": [], "risk": {}, "disclaimer": DISCLAIMER}

    rate = float(fetch_usdinr()["rate"])
    # Indian mutual funds (AMFI codes) aren't on yfinance — leave them out of the
    # reconstructed equity curve; the stock/US-fund book still charts.
    held = sorted({str(p["symbol"]).upper() for p in positions
                   if not _is_mf_code(str(p["symbol"]))})
    if not held:
        return {"curve": [], "risk": {}, "disclaimer": DISCLAIMER,
                "note": "Only mutual-fund holdings — equity curve not available."}
    try:
        raw = yf.download(held + ["^NSEI"], period=f"{months}mo", progress=False,
                          timeout=40, group_by="ticker", auto_adjust=False)
    except Exception as exc:
        raise HTTPException(502, f"History fetch failed: {exc}")

    closes = {}
    for s in held + ["^NSEI"]:
        try:
            c = raw[s]["Close"].dropna()
            if len(c):
                closes[s] = c
        except Exception:
            pass
    if "^NSEI" not in closes or len(closes) < 2:
        raise HTTPException(502, "Insufficient history to build the curve.")

    cdf = pd.DataFrame(closes).sort_index().ffill()
    stock_cols = [s for s in held if s in cdf.columns]
    # common window where every held name has data (so an IPO doesn't fake a jump)
    common = cdf[stock_cols].dropna(how="any")
    if len(common) < 5:
        raise HTTPException(502, "Holdings lack a common price window (a very recent listing?).")

    weights = {}
    for p in positions:
        s = str(p["symbol"]).upper()
        if s in stock_cols:
            fxm = rate if str(p.get("exchange", "NSE")).upper() in ("US", "USMF") else 1.0
            weights[s] = weights.get(s, 0.0) + float(p.get("qty", 0)) * fxm
    w = pd.Series(weights)
    pv = (common[list(weights)] * w).sum(axis=1)
    nifty = cdf["^NSEI"].reindex(pv.index).ffill().bfill()

    pv0, nf0 = float(pv.iloc[0]), float(nifty.iloc[0])
    curve = [{"date": d.strftime("%Y-%m-%d"),
              "port_return_pct": round((float(v) / pv0 - 1) * 100, 2),
              "nifty_return_pct": round((float(nifty.loc[d]) / nf0 - 1) * 100, 2)}
             for d, v in pv.items()]

    pr = pv.pct_change().dropna()
    nr = nifty.pct_change().reindex(pr.index).dropna()
    pr = pr.reindex(nr.index)
    var_n = float(nr.var())
    beta = round(float(pr.cov(nr) / var_n), 2) if var_n > 0 else None
    vol = round(float(pr.std()) * (252 ** 0.5) * 100, 1)
    dd = float((pv / pv.cummax() - 1).min()) * 100

    result = {
        "months": months,
        "start": curve[0]["date"], "end": curve[-1]["date"],
        "n_points": len(curve),
        "n_priced": len(stock_cols), "n_holdings": len(positions),
        "curve": curve,
        "risk": {
            "benchmark": "Nifty 50",
            "beta": beta,
            "volatility_annual_pct": vol,
            "max_drawdown_pct": round(dd, 1),
            "total_return_pct": curve[-1]["port_return_pct"],
            "nifty_return_pct": curve[-1]["nifty_return_pct"],
        },
        "note": "Current holdings valued at historical prices (not your actual past "
                "positions). Window is where every current holding had prices.",
        "disclaimer": DISCLAIMER,
    }
    CACHE.set(f"pfhist:{months}", result)
    return result


TTL_DMA = 900   # DMA alerts cached 15 min


@app.get("/alerts")
def alerts(dma: int = Query(default=50, ge=5, le=200),
           confirm: int = Query(default=2, ge=1, le=10)):
    """Holdings whose latest close is BELOW their N-day moving average (default 50).
    A 'confirmed' sell needs `confirm` consecutive closes below (default 2) — a
    single close below is mostly whipsaw (see dma_exit_backtest.py). 'days_below'
    is the run of consecutive sessions under. Descriptive, not advice."""
    doc = load_holdings()
    positions = doc["positions"]
    if not positions:
        return {"dma": dma, "confirm": confirm, "below": [],
                "summary": {"n_below": 0, "n_confirmed": 0, "n_holdings": 0}, "disclaimer": DISCLAIMER}

    hit, cached = CACHE.get(f"alerts:{dma}:{confirm}", TTL_DMA)
    if hit:
        return cached

    rate = float(fetch_usdinr()["rate"])
    # Indian mutual funds (AMFI codes) aren't on yfinance and a DMA sell signal
    # doesn't apply to a fund NAV — exclude them from the alert scan.
    posmap = {str(p["symbol"]).upper(): p for p in positions
              if not _is_mf_code(str(p["symbol"]))}
    syms = sorted(posmap)
    if not syms:
        return {"dma": dma, "confirm": confirm, "below": [],
                "summary": {"n_below": 0, "n_confirmed": 0, "n_holdings": 0}, "disclaimer": DISCLAIMER}
    months = max(4, dma // 18 + 2)          # enough sessions for the average + buffer
    try:
        raw = yf.download(syms, period=f"{months}mo", progress=False, timeout=40,
                          group_by="ticker" if len(syms) > 1 else "column", auto_adjust=False)
    except Exception as exc:
        raise HTTPException(502, f"History fetch failed: {exc}")

    below, n_priced = [], 0
    for s in syms:
        try:
            c = (raw[s]["Close"] if len(syms) > 1 else _flatten(raw)["Close"]).dropna()
        except Exception:
            continue
        if len(c) < dma:
            continue
        n_priced += 1
        dser = c.rolling(dma).mean()
        last, d50 = float(c.iloc[-1]), float(dser.iloc[-1])
        if last >= d50:
            continue
        arr = (c < dser).to_numpy()
        db = 0
        for v in arr[::-1]:
            if bool(v):
                db += 1
            else:
                break
        p = posmap[s]
        exch = str(p.get("exchange", "NSE")).upper()
        fxm = rate if exch in ("US", "USMF") else 1.0
        below.append({
            "symbol": s.replace(".NS", "").replace(".BO", ""),
            "exchange": exch,
            "last_price": round(last, 2), "dma": round(d50, 2),
            "pct_from_dma": round((last / d50 - 1) * 100, 2),
            "days_below": db, "confirmed": db >= confirm, "fresh": db == confirm,
            "value_inr": round(float(p.get("qty", 0)) * last * fxm, 2),
        })

    below.sort(key=lambda x: x["pct_from_dma"])   # deepest below first
    conf = [b for b in below if b["confirmed"]]
    result = {
        "dma": dma, "confirm": confirm,
        "below": below,
        "summary": {
            "n_below": len(below), "n_confirmed": len(conf),
            "n_holdings": len(positions), "n_priced": n_priced,
            "value_confirmed_inr": round(sum(b["value_inr"] for b in conf), 2),
            "fresh": sum(1 for b in conf if b["fresh"]),
        },
        "note": f"'confirmed' sell = {confirm}+ consecutive closes below the {dma}-day average "
                f"(a single close below is mostly whipsaw). days_below = the run of sessions "
                f"under it. Descriptive, not advice.",
        "disclaimer": DISCLAIMER,
    }
    CACHE.set(f"alerts:{dma}:{confirm}", result)
    return result


TTL_SCAN = 3600   # strategy scorecard cached 1h (heavy compute over the full panel)
SCAN_DISK_DIR = os.path.join(os.path.dirname(SCORES_PATH), "scan_cache")


def _panel_fingerprint() -> str | None:
    """Identity of the price panel: a scan is reproducible exactly while the file
    is unchanged, so (mtime, size) is a safe cache key - it can never serve a
    result computed from older data."""
    panel = os.path.join(os.path.dirname(SCORES_PATH), "panel.parquet")
    try:
        st = os.stat(panel)
        return f"{int(st.st_mtime_ns)}-{st.st_size}"
    except OSError:
        return None


def _scan_disk_load(key: str):
    """Survive a server restart: the in-memory cache dies with the process, and
    recomputing costs ~40s per variant. Returns None on any miss/mismatch."""
    fp = _panel_fingerprint()
    if fp is None:
        return None
    path = os.path.join(SCAN_DISK_DIR, re.sub(r"[^A-Za-z0-9_.-]", "_", key) + ".json")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
        return doc["payload"] if doc.get("fingerprint") == fp else None
    except (OSError, ValueError, KeyError):
        return None


def _scan_disk_save(key: str, payload: dict) -> None:
    fp = _panel_fingerprint()
    if fp is None or not payload:          # never clobber a good file with an empty result
        return
    path = os.path.join(SCAN_DISK_DIR, re.sub(r"[^A-Za-z0-9_.-]", "_", key) + ".json")
    try:
        os.makedirs(SCAN_DISK_DIR, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"fingerprint": fp, "payload": payload}, fh)
        os.replace(tmp, path)
    except OSError as exc:
        log.warning("scan disk cache save failed: %s", exc)


def _scan_row(r, vcp_set: set | None = None) -> dict:
    def g(k, nd=2):
        v = r.get(k)
        return round(float(v), nd) if pd.notna(v) else None
    return {
        "symbol": r["symbol"], "sector": (r.get("sector") or None),
        "score": g("score", 1), "close": g("close"),
        "checklist": {
            "trend": bool(r["trend_ok"]),
            "sma_stack": int(r["align_bits"]),           # 0..4 of the stack inequalities
            "rsi": bool(r["rsi_ok"]),
            "macd": bool(r["macd_ok"]),
            "volume": bool(r["vol_ok"]),
            # "vcp" = a GENUINE VCP breakout per the weekly screen (same list as
            # the VCP tab), so the two tabs agree. The daily 10-day ATR proxy the
            # score uses is reported separately as atr_contracting.
            "vcp": (r["symbol"] in vcp_set) if vcp_set is not None else False,
            "atr_contracting": bool(r["vcp_ok"]),
            "breakout": bool(r["breakout_ok"]),
            "risk_reward": bool(r["rr_ok"]),
        },
        "rsi": g("rsi", 1), "macd": g("macd", 2), "vol_ratio": g("vol_ratio", 2),
        "sma20": g("sma20"), "sma50": g("sma50"), "sma100": g("sma100"), "sma200": g("sma200"),
        "target_near": g("target_near"), "target_r4": g("target_r4"), "stop": g("stop"),
        "risk_pct": g("risk_pct", 1), "reward_near_pct": g("reward_near_pct", 1),
        "room_to_r4_pct": g("room_to_r4_pct", 1), "rr": g("rr", 2),
        "ext_above_base_pct": g("ext_above_base_pct", 1),
        # Per-symbol recency. The scan snapshots each symbol's NEWEST bar, which for
        # a suspended or delisted scrip is years old (WELSPUNIND: 2023-12-13 while
        # the panel ran to 2026-11-13, still ranked with the best R:R on its tab).
        # as_of describes the PANEL, not the row, so the row has to say for itself.
        "last_bar": (str(r.get("last_bar")) if r.get("last_bar") is not None else None),
        "stale_days": (int(r["stale_days"]) if pd.notna(r.get("stale_days")) else None),
        "stale": bool(r.get("stale")) if pd.notna(r.get("stale")) else None,
    }


@app.get("/strategy-scan", operation_id="strategy_scan")
def strategy_scan(top: int = Query(default=25, ge=1, le=100),
                  min_rr: float = Query(default=2.0, ge=0),
                  min_turnover_cr: float = Query(default=2.0, ge=0),
                  min_price: float = Query(default=30.0, ge=0),
                  variant: str = Query(default="checklist", pattern="^(checklist|turnaround|earnings|rsi2)$"),
                  lookback: int = Query(default=2, ge=1, le=60),
                  min_react: float = Query(default=3.0, ge=0),
                  rsi2_max: float = Query(default=10.0, ge=1, le=30)):
    """Descriptive daily technical-setup scorecard over the liquid NSE universe:
    trend, 20/50/100/200 SMA stack, RSI + MACD, volume vs average, VCP contraction,
    60-day breakout, nearby resistance, room toward the monthly R4 pivot, and
    risk:reward (scored to R4). variant=rsi2 is Connors' RSI(2) swing pullback
    (close > 200-SMA, RSI(2) <= rsi2_max; exit on a close above the 5-SMA).
    A mechanical screen — NOT advice or a signal."""
    key = f"scan:{variant}:{min_rr}:{min_turnover_cr}:{min_price}:{lookback}:{min_react}:{rsi2_max}"
    hit, cached = CACHE.get(key, TTL_SCAN)
    if not hit:
        cached = _scan_disk_load(key)          # survives a restart while the panel is unchanged
        hit = cached is not None
        if hit:
            CACHE.set(key, cached)
    if not hit:
        import strategy_scan as ss
        cfg = ss.Cfg(top=100, min_price=min_price,
                     min_turnover_cr=min_turnover_cr, min_rr=min_rr)
        try:
            # "turnaround" = the Chartink EMA scan (weekly turnaround + daily trigger);
            # it returns only today's SIGNALS, ranked by the checklist score as a tiebreak.
            # "earnings" = fresh post-results reactions (the one input with a measured edge)
            res = (ss.build_turnaround(cfg) if variant == "turnaround"
                   else ss.build_earnings(cfg, lookback=lookback, min_react=min_react) if variant == "earnings"
                   else ss.build_rsi2(cfg, rsi2_max=rsi2_max) if variant == "rsi2"
                   else ss.build(cfg))
        except FileNotFoundError:
            raise HTTPException(503, "panel.parquet not found — run ingest_bhavcopy.py first.")
        asof = (str(pd.to_datetime(res["date"].max()).date()) if not res.empty
                else (STORE.scored_date if STORE is not None else None))   # empty scan: still date it
        # genuine-VCP list = the weekly screen's latest signals (what the VCP tab shows)
        vcp_set, vcp_week = set(), None
        files = _vcp_files()
        if files:
            vcp_week, vpath = files[0]
            try:
                vcp_set = {str(s).strip().upper() for s in pd.read_csv(vpath)["symbol"].tolist()}
            except Exception as exc:
                log.warning("Could not read VCP list for the scanner: %s", exc)
        def _row(r):
            d = _scan_row(r, vcp_set)
            if variant == "turnaround":
                d["trigger"] = r.get("ta_trigger")
                d["ema20"], d["ema50"], d["ema200"] = (round(float(r[k]), 2) for k in ("ema20", "ema50", "ema200"))
            if variant == "earnings":
                d["results_date"] = r.get("results_date")
                d["reaction_pct"] = r.get("reaction_pct")
                d["vol_ratio_react"] = r.get("vol_ratio_react")
                d["days_since"] = int(r.get("days_since", 0))
                d["band"] = r.get("band")
                d["trigger"] = f"results {d['band']} {d['reaction_pct']:+.1f}%"
            if variant == "rsi2":
                rnd = lambda k, nd=2: (round(float(r[k]), nd) if pd.notna(r.get(k)) else None)
                d["rsi2"] = rnd("rsi2", 1)
                d["sma5"] = rnd("sma5")
                d["exit_target"] = rnd("rsi2_exit")           # sell on a close above this
                d["reward_exit_pct"] = rnd("reward_exit_pct", 1)
                d["above200_pct"] = rnd("above200_pct", 1)
                d["down_days"] = int(r["down_days"]) if pd.notna(r.get("down_days")) else None
                d["max_hold_days"] = ss.RSI2_MAX_HOLD
                d["trigger"] = f"RSI(2) {d['rsi2']}"
            return d
        cached = {
            "as_of": asof, "variant": variant, "n_scored": int(len(res)),
            "vcp_week": vcp_week, "vcp_symbols": sorted(vcp_set),
            "candidates": [_row(r) for _, r in res.head(100).iterrows()],
            "params": {"min_rr": min_rr, "min_turnover_cr": min_turnover_cr, "min_price": min_price,
                       **({"rsi2_max": rsi2_max} if variant == "rsi2" else {})},
            "disclaimer": DISCLAIMER,
        }
        CACHE.set(key, cached)
        _scan_disk_save(key, cached)       # so the next server start is instant
    out = dict(cached)
    out["candidates"] = cached["candidates"][:top]
    return out


# ===================================================== SWING SETUPS (forward test)
@app.get("/swing-setups", operation_id="swing_setups")
def swing_setups(setup: str = Query(default="pullback", pattern="^(pullback|fib)$"),
                 min_price: float = Query(default=30.0, ge=0),
                 min_turnover_cr: float = Query(default=2.0, ge=0)):
    """Two backtested swing setups on live data (swing_setups_live.py): the
    moving-average pullback and the Fibonacci 38.2-61.8% retracement. Returns
    today's signals (buy at the next open, with stop / targets) and the
    mechanical two-week forward-test book: every signal since the start date,
    traded on the daily bars with the backtest's own stop / target / time-stop
    rules. Open trades also carry a live mark. The backtest found no edge for
    either; this is the out-of-sample check. NOT advice."""
    import swing_setups_live as sl
    key = f"swing:{setup}:{min_price}:{min_turnover_cr}:{_panel_fingerprint()}"
    hit, res = CACHE.get(key, TTL_SCAN)
    if not hit:
        try:
            res = sl.build(setup, min_price=min_price, min_turnover_cr=min_turnover_cr)
        except FileNotFoundError:
            raise HTTPException(503, "panel.parquet not found — run ingest_bhavcopy.py first.")
        CACHE.set(key, res)
    out = json.loads(json.dumps(res))                 # never mutate the cached copy
    open_rows = [t for t in out["forward"]["trades"] if t["status"] == "open"]
    if open_rows:
        try:
            live = fetch_last_prices([t["yf"] for t in open_rows])
        except Exception as exc:                      # a live-price outage must not hide the book
            log.warning("swing-setups live marks failed: %s", exc)
            live = {}
        for t in open_rows:
            px = live.get(str(t["yf"]).upper())
            if px and t.get("entry"):
                t["live"] = round(float(px["last"]), 2)
                t["live_pct"] = round((px["last"] / t["entry"] - 1) * 100, 2)
    out["disclaimer"] = DISCLAIMER
    return out


# ============================================================ PAPER TRADING
def load_paper() -> dict:
    """Read the mock-trading book (paper_trades.json). Empty if absent."""
    if not os.path.exists(PAPER_PATH):
        return {"trades": []}
    try:
        with open(PAPER_PATH, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
        trades = doc.get("trades", [])
        return {"trades": trades if isinstance(trades, list) else []}
    except Exception as exc:
        raise HTTPException(500, f"Could not parse paper_trades.json: {exc}")


def save_paper(doc: dict) -> None:
    tmp = PAPER_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=2)
    os.replace(tmp, PAPER_PATH)


class PaperIn(BaseModel):
    symbol: str
    exchange: str = "NSE"
    entry_price: float | None = None          # default: live price at open
    qty: float | None = None                  # give qty OR notional_inr
    notional_inr: float | None = None
    target: float | None = None
    stop: float | None = None
    date: str | None = None
    note: str = ""
    score: float | None = None                # setup score at entry, if from a scan
    strategy: str = "checklist"               # which paper book this trade belongs to
    trigger: str | None = None                # e.g. "pullback20" for the turnaround book


class PaperClose(BaseModel):
    exit_price: float | None = None           # default: live price at close


def _paper_row(t: dict, live: dict, rate: float) -> dict:
    """One paper trade with live mark, P&L and progress toward target/stop."""
    sym = str(t["symbol"]).upper()
    exch = str(t.get("exchange", "NSE")).upper()
    is_usd = exch in ("US", "USMF")
    fxm = rate if is_usd else 1.0
    qty = float(t.get("qty", 0))
    entry = float(t.get("entry_price", 0))
    target = t.get("target")
    stop = t.get("stop")
    closed = t.get("status") == "closed"
    px = live.get(sym)
    mark = float(t["exit_price"]) if closed else (px["last"] if px else entry)

    pnl_native = (mark - entry) * qty
    row = {
        "id": t.get("id"), "symbol": sym.replace(".NS", "").replace(".BO", ""),
        "exchange": exch, "currency": "USD" if is_usd else "INR",
        "qty": round(qty, 4), "entry_price": round(entry, 2),
        "target": round(float(target), 2) if target else None,
        "stop": round(float(stop), 2) if stop else None,
        "date": t.get("date"), "note": t.get("note", ""), "score": t.get("score"),
        "strategy": t.get("strategy", "checklist"), "trigger": t.get("trigger"),
        "status": "closed" if closed else "open",
        "mark": round(mark, 2), "stale": (not closed and px is None),
        "pnl_native": round(pnl_native, 2), "pnl_inr": round(pnl_native * fxm, 2),
        "pnl_pct": round((mark / entry - 1) * 100, 2) if entry else 0.0,
        "invested_inr": round(entry * qty * fxm, 2),
    }
    # planned risk:reward and, while open, live progress toward target/stop
    if target and stop and entry and (entry - float(stop)) != 0:
        row["rr_planned"] = round((float(target) - entry) / (entry - float(stop)), 2)
    if closed:
        row["exit_price"] = round(float(t["exit_price"]), 2)
        row["exit_date"] = t.get("exit_date")
        if stop and entry and (entry - float(stop)) != 0:
            row["r_multiple"] = round((mark - entry) / (entry - float(stop)), 2)
        row["outcome"] = "win" if pnl_native > 0 else ("loss" if pnl_native < 0 else "flat")
    else:
        if target:
            row["to_target_pct"] = round((float(target) / mark - 1) * 100, 2)
            row["hit_target"] = mark >= float(target)
        if stop:
            row["to_stop_pct"] = round((mark / float(stop) - 1) * 100, 2)
            row["hit_stop"] = mark <= float(stop)
    return row


@app.get("/paper")
def paper(strategy: str = Query(default=None)):
    """The mock-trading book with live marks: open positions (unrealized P&L,
    progress to target/stop) and closed trades (realized, R-multiple, win/loss),
    plus strategy scorecard aggregates. `strategy` filters to one paper book
    (each Mock-trading page keeps its own). Virtual only — no real orders."""
    trades = load_paper()["trades"]
    if strategy:
        trades = [t for t in trades if t.get("strategy", "checklist") == strategy]
    rate = float(fetch_usdinr()["rate"])
    live = fetch_last_prices([t["symbol"] for t in trades if t.get("status") != "closed"]) if trades else {}
    rows = [_paper_row(t, live, rate) for t in trades]
    rows.sort(key=lambda r: (r["status"] != "open", r["date"] or ""), reverse=False)

    open_r = [r for r in rows if r["status"] == "open"]
    closed_r = [r for r in rows if r["status"] == "closed"]
    wins = [r for r in closed_r if r["pnl_inr"] > 0]
    r_mults = [r["r_multiple"] for r in closed_r if r.get("r_multiple") is not None]
    return {
        "trades": rows,
        "summary": {
            "n_open": len(open_r), "n_closed": len(closed_r),
            "unrealized_inr": round(sum(r["pnl_inr"] for r in open_r), 2),
            "realized_inr": round(sum(r["pnl_inr"] for r in closed_r), 2),
            "wins": len(wins), "losses": len(closed_r) - len(wins),
            "win_rate": round(len(wins) / len(closed_r) * 100, 1) if closed_r else None,
            "avg_r": round(sum(r_mults) / len(r_mults), 2) if r_mults else None,
            "hit_target": sum(1 for r in open_r if r.get("hit_target")),
            "hit_stop": sum(1 for r in open_r if r.get("hit_stop")),
        },
        "disclaimer": DISCLAIMER,
    }


@app.post("/paper")
def add_paper(p: PaperIn):
    """Open a virtual (paper) trade to test the strategy. Entry defaults to the
    live price; size by qty or notional_inr. Captures target/stop for tracking."""
    exch = p.exchange.strip().upper()
    if exch not in ("NSE", "US", "MF", "USMF"):
        raise HTTPException(400, "exchange must be 'NSE', 'US', 'MF' or 'USMF'.")
    sym = _normalize_holding_symbol(p.symbol, exch)
    px = fetch_last_prices([sym]).get(sym)
    entry = float(p.entry_price) if p.entry_price else (px["last"] if px else None)
    if entry is None or entry <= 0:
        raise HTTPException(422, f"No live price for '{sym}' and no entry_price given.")
    if p.qty and p.qty > 0:
        qty = float(p.qty)
    elif p.notional_inr and p.notional_inr > 0:
        rate = float(fetch_usdinr()["rate"]) if exch in ("US", "USMF") else 1.0
        qty = round(p.notional_inr / (entry * rate), 4)
    else:
        raise HTTPException(400, "Provide qty or notional_inr.")
    if qty <= 0:
        raise HTTPException(400, "Computed quantity is zero — raise the notional.")
    trade = {
        "id": uuid.uuid4().hex[:12], "symbol": sym, "exchange": exch,
        "entry_price": round(entry, 4), "qty": qty,
        "target": round(float(p.target), 4) if p.target else None,
        "stop": round(float(p.stop), 4) if p.stop else None,
        "date": p.date or pd.Timestamp.now().strftime("%Y-%m-%d"),
        "note": (p.note or "").strip()[:200],
        "score": round(float(p.score), 1) if p.score is not None else None,
        "strategy": (p.strategy or "checklist").strip()[:40],
        "trigger": p.trigger or None,
        "status": "open",
    }
    doc = load_paper()
    doc["trades"].append(trade)
    save_paper(doc)
    return {"ok": True, "id": trade["id"], "entry_price": trade["entry_price"], "qty": qty}


@app.post("/paper/{trade_id}/close")
def close_paper(trade_id: str, body: PaperClose):
    """Close a paper trade at a price (default: live) — books the virtual result."""
    doc = load_paper()
    for t in doc["trades"]:
        if t.get("id") == trade_id:
            if t.get("status") == "closed":
                raise HTTPException(400, "Trade already closed.")
            px = fetch_last_prices([t["symbol"]]).get(str(t["symbol"]).upper())
            exit_px = float(body.exit_price) if body.exit_price else (px["last"] if px else None)
            if exit_px is None or exit_px <= 0:
                raise HTTPException(422, "No live price and no exit_price given.")
            t["status"] = "closed"
            t["exit_price"] = round(exit_px, 4)
            t["exit_date"] = pd.Timestamp.now().strftime("%Y-%m-%d")
            save_paper(doc)
            return {"ok": True, "id": trade_id, "exit_price": t["exit_price"]}
    raise HTTPException(404, f"No paper trade '{trade_id}'.")


@app.delete("/paper/{trade_id}")
def remove_paper(trade_id: str):
    doc = load_paper()
    kept = [t for t in doc["trades"] if t.get("id") != trade_id]
    if len(kept) == len(doc["trades"]):
        raise HTTPException(404, f"No paper trade '{trade_id}'.")
    doc["trades"] = kept
    save_paper(doc)
    return {"ok": True, "removed": trade_id}


# ======================================================== SECTOR HEAD/TAILWINDS
# NSE publishes sector indices, which beat mapping 3,000 tickers to sectors by
# hand: they are the market's own definition. Bellwethers are only used to pull
# sector news (Yahoo carries no news for an index itself).
NSE_SECTORS = [
    ("Information Technology", "^CNXIT",      ["TCS.NS", "INFY.NS", "HCLTECH.NS", "WIPRO.NS"],          ["Technology"]),
    ("Banking",                "^NSEBANK",    ["HDFCBANK.NS", "ICICIBANK.NS", "SBIN.NS", "AXISBANK.NS"], ["Financial Services"]),
    ("Automobile",             "^CNXAUTO",    ["MARUTI.NS", "TATAMOTORS.NS", "M&M.NS", "BAJAJ-AUTO.NS"], ["Consumer Cyclical"]),
    ("Pharma & Healthcare",    "^CNXPHARMA",  ["SUNPHARMA.NS", "CIPLA.NS", "DRREDDY.NS", "DIVISLAB.NS"], ["Healthcare"]),
    ("FMCG",                   "^CNXFMCG",    ["HINDUNILVR.NS", "ITC.NS", "NESTLEIND.NS", "BRITANNIA.NS"], ["Consumer Defensive"]),
    ("Metals & Mining",        "^CNXMETAL",   ["TATASTEEL.NS", "HINDALCO.NS", "JSWSTEEL.NS", "VEDL.NS"], ["Basic Materials"]),
    ("Realty",                 "^CNXREALTY",  ["DLF.NS", "GODREJPROP.NS", "OBEROIRLTY.NS", "PRESTIGE.NS"], ["Real Estate"]),
    ("Energy & Power",         "^CNXENERGY",  ["RELIANCE.NS", "NTPC.NS", "POWERGRID.NS", "ONGC.NS"],     ["Energy", "Utilities"]),
    ("Infrastructure",         "^CNXINFRA",   ["LT.NS", "ULTRACEMCO.NS", "ADANIPORTS.NS", "GRASIM.NS"],  ["Industrials"]),
    ("PSU Banks",              "^CNXPSUBANK", ["SBIN.NS", "BANKBARODA.NS", "PNB.NS", "CANBK.NS"],        []),
    ("Media",                  "^CNXMEDIA",   ["SUNTV.NS", "PVRINOX.NS", "ZEEL.NS", "NAZARA.NS"],        ["Communication Services"]),
]
BENCH_TICKER = "^NSEI"          # Nifty 50: the "market" a sector is measured against
TTL_SECTORS = 1800              # 30 min — prices move intraday, news slower
MAX_NEWS_AGE_DAYS = 45          # Yahoo's NSE coverage is patchy; a year-old story is
                                # not news, so drop it rather than show it as context
WIND_BAND = 3.0                 # |relative 1-month move| under this = neither wind.
                                # 1.5 was too tight: in a month the Nifty fell 4%, most
                                # sectors fell less, and 8 of 11 read as "tailwind".


def _news_by_ticker(tickers: list[str]) -> dict:
    """One parallel fetch for every bellwether across all sectors (tickers repeat
    between sectors, e.g. SBIN), so the page costs a single round of calls."""
    uniq = sorted(set(tickers))
    try:
        with ThreadPoolExecutor(max_workers=8) as ex:
            return dict(zip(uniq, ex.map(_one_ticker_news, uniq)))
    except Exception as exc:
        log.warning("sector news fetch failed: %s", exc)
        return {}


def _sector_news(tickers: list[str], pool: dict, limit: int = 4) -> list[dict]:
    """A sector's recent stories: its bellwethers' news pooled, de-duplicated by
    headline, stale items dropped, newest first. Yahoo serves no news for an
    index itself, hence the constituents."""
    cutoff = pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=MAX_NEWS_AGE_DAYS)
    out, seen = [], set()
    for t in tickers:
        for it in pool.get(t, []):
            key = (it.get("title") or "").strip().lower()
            if not key or key in seen:
                continue
            try:
                if pd.Timestamp(it["published"]).tz_convert("UTC") < cutoff:
                    continue
            except Exception:
                continue                       # undated: cannot vouch for it, skip
            seen.add(key)
            out.append(it)
    out.sort(key=lambda x: x.get("published") or "", reverse=True)
    return out[:limit]


def _one_ticker_news(t: str) -> list[dict]:
    try:
        raw = yf.Ticker(t).news or []
    except Exception:
        return []
    rows = []
    for n in raw:
        c = n.get("content") or n
        if c.get("contentType") not in (None, "STORY"):
            continue
        url = ((c.get("clickThroughUrl") or c.get("canonicalUrl") or {}) or {}).get("url")
        rows.append({
            "title": c.get("title"),
            "summary": (c.get("summary") or c.get("description") or "")[:280],
            "publisher": ((c.get("provider") or {}) or {}).get("displayName"),
            "published": c.get("pubDate") or c.get("displayTime"),
            "url": url,
            "source_ticker": t.replace(".NS", ""),
        })
    return [r for r in rows if r["title"]]


def _holdings_by_yf_sector() -> dict:
    """{yfinance sector: value_inr} for the current book — lets the page say which
    winds you are actually exposed to."""
    try:
        doc = load_holdings()
    except HTTPException:
        return {}
    positions = [p for p in doc["positions"]
                 if str(p.get("exchange", "NSE")).upper() not in ("MF", "USMF")]
    if not positions:
        return {}
    rate = float(fetch_usdinr()["rate"])
    prices = fetch_last_prices([p["symbol"] for p in positions])
    secmap = sectors_for([str(p["symbol"]).upper() for p in positions])
    out = {}
    for p in positions:
        sym = str(p["symbol"]).upper()
        fxm = rate if str(p.get("exchange", "NSE")).upper() == "US" else 1.0
        px = prices.get(sym)
        last = px["last"] if px else float(p.get("avg_price", 0))
        sec = (secmap.get(sym) or {}).get("sector")
        if sec:
            out[sec] = out.get(sec, 0.0) + float(p.get("qty", 0)) * last * fxm
    return out


@app.get("/sectors", operation_id="sector_winds")
def sectors(news: bool = Query(default=True)):
    """Sector tailwinds and headwinds: each NSE sector index vs the Nifty 50 over
    1 week / 1 month / 3 months, plus recent news per sector and how much of your
    own book sits in it. A sector is only a TAILWIND if it is beating the market —
    in a falling market everything is down, which says nothing about the sector.
    Descriptive; not advice."""
    hit, cached = CACHE.get(f"sectors:{news}", TTL_SECTORS)
    if hit:
        return cached

    tickers = [t for _, t, _, _ in NSE_SECTORS]
    try:
        raw = yf.download(tickers + [BENCH_TICKER], period="6mo", progress=False,
                          group_by="ticker", auto_adjust=False, timeout=45)
    except Exception as exc:
        raise HTTPException(502, f"Sector index fetch failed: {exc}")

    def series(t):
        try:
            return raw[t]["Close"].dropna()
        except Exception:
            return None

    def ret(c, n):
        return (float(c.iloc[-1]) / float(c.iloc[-1 - n]) - 1) * 100 if (c is not None and len(c) > n) else None

    bench = series(BENCH_TICKER)
    b1w, b1m, b3m = ret(bench, 5), ret(bench, 21), ret(bench, 63)
    held = _holdings_by_yf_sector()
    total_held = sum(held.values()) or 1.0

    pool = _news_by_ticker([t for _, _, bells, _ in NSE_SECTORS for t in bells]) if news else {}
    rows = []
    for name, tkr, bells, yf_secs in NSE_SECTORS:
        c = series(tkr)
        r1w, r1m, r3m = ret(c, 5), ret(c, 21), ret(c, 63)
        if r1m is None:
            continue                                   # index not resolving today
        rel1m = r1m - (b1m or 0.0)
        wind = "tailwind" if rel1m >= WIND_BAND else "headwind" if rel1m <= -WIND_BAND else "neutral"
        exposure = sum(held.get(s, 0.0) for s in yf_secs)
        rows.append({
            "sector": name, "ticker": tkr, "wind": wind,
            "ret_1w": round(r1w, 2) if r1w is not None else None,
            "ret_1m": round(r1m, 2),
            "ret_3m": round(r3m, 2) if r3m is not None else None,
            "rel_1w": round(r1w - (b1w or 0.0), 2) if r1w is not None else None,
            "rel_1m": round(rel1m, 2),
            "rel_3m": round(r3m - (b3m or 0.0), 2) if r3m is not None else None,
            "your_value_inr": round(exposure, 2),
            "your_weight_pct": round(exposure / total_held * 100, 1),
            "news": _sector_news(bells, pool) if news else [],
        })
    rows.sort(key=lambda r: r["rel_1m"], reverse=True)

    result = {
        "as_of": str(pd.Timestamp.now().date()),
        "benchmark": {"name": "Nifty 50", "ret_1w": round(b1w, 2) if b1w else None,
                      "ret_1m": round(b1m, 2) if b1m else None,
                      "ret_3m": round(b3m, 2) if b3m else None},
        "sectors": rows,
        "note": ("Wind = the sector index versus the Nifty 50 over 1 month; "
                 f"beyond +/-{WIND_BAND}% it is a tailwind or a headwind, inside that band neither. "
                 "'Your exposure' maps your holdings' yfinance sector onto the nearest NSE "
                 "sector index, so it is approximate, and mutual funds are excluded."),
        "disclaimer": DISCLAIMER,
    }
    CACHE.set(f"sectors:{news}", result)
    return result


# ============================================================ SCREEN OVERLAP
# Where the three independent screens agree. Each one on its own showed no edge
# in backtesting, so agreement is NOT evidence of one — it is a shortlist of
# names that several different rules happened to surface in the same week.
SCREEN_LABELS = {
    "weekly":   "Weekly breakouts",
    "vcp":      "VCP / Stage-2 breakouts",
    "momentum": "Momentum (Nifty200 Momentum 30 rule)",
}


@app.get("/confluence", operation_id="screen_overlap")
def confluence(top: int = Query(default=30, ge=5, le=100),
               min_screens: int = Query(default=2, ge=2, le=3)):
    """Stocks appearing in at least `min_screens` of the three screens that still
    have a tab: this week's Weekly breakouts, the VCP / Stage-2 breakouts, and the
    top `top` of the Momentum ranking.

    The three are deliberately different in kind — two are price-event triggers
    and one is a cross-sectional ranking — so a name in both camps was surfaced by
    a momentum rule AND by a breakout rule. Still descriptive: the two breakout
    screens tested flat-to-negative against their own universe, and the momentum
    rule's own edge is small (see /momentum). Overlap is a shortlist, not an edge."""
    wb = weekly_breakouts(week=None, limit=300)
    vb = vcp_breakouts(week=None, limit=300)
    mo = momentum(top=top, universe=200, min_price=30.0, min_turnover_cr=2.0)

    def key(s):
        return str(s).strip().upper().replace(".NS", "").replace(".BO", "")

    hits: dict = {}

    def note(sym, screen, payload):
        r = hits.setdefault(key(sym), {"screens": [], "weekly": None,
                                       "vcp": None, "momentum": None})
        if screen not in r["screens"]:
            r["screens"].append(screen)
        r[screen] = payload

    for b in wb.get("breakouts", []):
        note(b["symbol"], "weekly", {
            "score": b.get("score"), "week_return_pct": b.get("week_return_pct"),
            "since_pct": b.get("since_pct"), "state": b.get("state"),
            "vol_surge": b.get("vol_surge"), "breakout_close": b.get("breakout_close"),
            "current_price": b.get("current_price"),
        })
    for b in vb.get("breakouts", []):
        note(b["symbol"], "vcp", {
            "close": b.get("close"), "true_vcp": b.get("true_vcp"),
            "ext_above_pivot_pct": b.get("ext_above_pivot_pct"),
            "vol_mult": b.get("vol_mult"), "since_pct": b.get("since_pct"),
            "final_pullback_pct": b.get("final_pullback_pct"),
        })
    for m in mo.get("rows", []):
        note(m["symbol"], "momentum", {
            "rank": m.get("rank"), "nms": m.get("nms"), "close": m.get("close"),
            "r6m": m.get("r6m"), "r12m": m.get("r12m"), "sigma": m.get("sigma"),
            "action": m.get("action"), "rank_change": m.get("rank_change"),
        })

    try:
        port = {key(p["symbol"]) for p in load_holdings()["positions"]}
    except HTTPException:
        port = set()

    order = ("weekly", "vcp", "momentum")
    rows = []
    for sym, r in hits.items():
        if len(r["screens"]) < min_screens:
            continue
        w, v, m = r["weekly"], r["vcp"], r["momentum"]
        rows.append({
            "symbol": sym,
            "screens": sorted(r["screens"], key=order.index),
            "n_screens": len(r["screens"]),
            "in_portfolio": sym in port,
            "close": ((w or {}).get("current_price") or (m or {}).get("close")
                      or (v or {}).get("close")),
            "breakout_score": (w or {}).get("score"),
            "week_return_pct": (w or {}).get("week_return_pct"),
            "since_pct": (w or {}).get("since_pct"),
            "state": (w or {}).get("state"),
            "vol_surge": (w or {}).get("vol_surge"),
            "true_vcp": (v or {}).get("true_vcp"),
            "ext_above_pivot_pct": (v or {}).get("ext_above_pivot_pct"),
            "vol_mult": (v or {}).get("vol_mult"),
            "momentum_rank": (m or {}).get("rank"),
            "nms": (m or {}).get("nms"),
            "r6m": (m or {}).get("r6m"),
            "r12m": (m or {}).get("r12m"),
            "sigma": (m or {}).get("sigma"),
            "momentum_action": (m or {}).get("action"),
        })
    # most agreement first, then the best momentum rank, then the breakout score
    rows.sort(key=lambda r: (-r["n_screens"],
                             r["momentum_rank"] if r["momentum_rank"] else 9999,
                             -(r["breakout_score"] or 0)))

    return {
        "as_of": mo.get("as_of"),
        "week_ending": wb.get("week_ending"),
        "min_screens": min_screens,
        "labels": SCREEN_LABELS,
        "sources": {
            "weekly": {"label": SCREEN_LABELS["weekly"], "n": len(wb.get("breakouts", [])),
                       "note": f"week ending {wb.get('week_ending')}"},
            "vcp": {"label": SCREEN_LABELS["vcp"], "n": len(vb.get("breakouts", [])),
                    "note": f"week ending {vb.get('week_ending')}"},
            "momentum": {"label": SCREEN_LABELS["momentum"], "n": len(mo.get("rows", [])),
                         "note": f"top {top} by Normalized Momentum Score"},
        },
        "summary": {
            "n_rows": len(rows),
            "n_all_three": sum(1 for r in rows if r["n_screens"] == 3),
            "n_exactly_two": sum(1 for r in rows if r["n_screens"] == 2),
            "n_in_portfolio": sum(1 for r in rows if r["in_portfolio"]),
        },
        "rows": rows,
        "note": ("Overlap between a momentum RANKING and two breakout TRIGGERS. The "
                 "breakout screens showed no edge over their own universe and the "
                 "momentum rule's edge is small, so treat agreement as a shortlist "
                 "to look at, not a signal."),
        "disclaimer": DISCLAIMER,
    }


# ====================================================== UPCOMING RESULTS DATES
# NSE's board-meetings API only returns FUTURE meetings when queried index-wide
# with a forward window — a per-symbol query returns history only. So one call
# fetches every scheduled meeting and we filter to the book.
TTL_UPCOMING = 21600        # 6h: scheduled dates move rarely
TTL_REACT = 86400           # per-symbol historical reaction stats: 24h


def _fetch_upcoming_meetings(days: int) -> list[dict]:
    """[{symbol, date, purpose, name, industry}] of scheduled FINANCIAL-RESULTS
    board meetings in the next `days`, for the whole exchange."""
    import json as _json
    import urllib.parse, urllib.request
    import nse_results_dates as nrd
    today = pd.Timestamp.now().date()
    qs = urllib.parse.urlencode({
        "index": "equities",
        "from_date": today.strftime("%d-%m-%Y"),
        "to_date": (today + pd.Timedelta(days=days)).strftime("%d-%m-%Y"),
    })
    op = nrd._opener()                       # NSE 403s without cookies from the homepage
    raw = op.open(urllib.request.Request(nrd.API + "?" + qs), timeout=30).read().decode("utf-8", "replace")
    rows = _json.loads(raw)
    out = []
    for r in rows if isinstance(rows, list) else []:
        blob = f"{r.get('bm_purpose','')} {r.get('bm_desc','')}".lower()
        if "financial result" not in blob:
            continue                          # ignore fund-raising / other board business
        iso = nrd._parse_date(r.get("bm_date", ""))
        sym = str(r.get("bm_symbol") or "").strip().upper()
        if not iso or not sym or iso < today.isoformat():
            continue
        out.append({"symbol": sym, "date": iso, "purpose": (r.get("bm_purpose") or "").strip(),
                    "name": (r.get("sm_name") or "").strip(),
                    "industry": (r.get("sm_indusrty") or "").strip(" -")})
    return out


def _results_reaction_stats(symbols: list[str]) -> dict:
    """{symbol: {n, median_abs_pct, up_rate_pct, last_date}} — how this stock has
    historically moved on results day, from the cached past dates + the price
    panel. Context for what is at stake, not a forecast: across the whole
    universe the results reaction is UP only ~44% of the time (earnings_drift.py)."""
    from weekly_momentum import load_results_map
    want = sorted({s.upper() for s in symbols})
    missing = [s for s in want if not CACHE.get(f"react:{s}", TTL_REACT)[0]]
    if missing:
        rmap = load_results_map()
        try:
            panel = pd.read_parquet(os.path.join(os.path.dirname(SCORES_PATH), "panel.parquet"),
                                    columns=["date", "symbol", "close"])
        except Exception as exc:
            log.warning("reaction stats: panel unavailable: %s", exc)
            panel = None
        for s in missing:
            stat = {"n": 0, "median_abs_pct": None, "up_rate_pct": None, "last_date": None}
            dates = rmap.get(s) or []
            if dates:
                stat["last_date"] = str(max(dates))
            if panel is not None and dates:
                g = panel[panel["symbol"] == f"{s}.NS"].sort_values("date")
                if len(g) > 10:
                    d = g["date"].dt.date.to_numpy()
                    cl = g["close"].to_numpy()
                    moves = []
                    for D in dates:
                        b = np.searchsorted(d, D, side="left") - 1
                        a = np.searchsorted(d, D, side="right")
                        if b < 0 or a >= len(d):
                            continue
                        if (d[a] - D).days > 7 or (D - d[b]).days > 7:
                            continue          # same calendar guard as earnings_drift.py
                        moves.append((cl[a] / cl[b] - 1) * 100)
                    if moves:
                        arr = np.array(moves)
                        stat.update(n=len(arr),
                                    median_abs_pct=round(float(np.median(np.abs(arr))), 1),
                                    up_rate_pct=round(float((arr > 0).mean() * 100)))
            CACHE.set(f"react:{s}", stat)
    return {s: CACHE.get(f"react:{s}", TTL_REACT)[1] for s in want}


@app.get("/upcoming-results", operation_id="upcoming_results")
def upcoming_results(days: int = Query(default=60, ge=7, le=120)):
    """Scheduled quarterly-results dates for the stocks you hold, soonest first,
    with the position at stake and how that stock has historically moved on
    results day. NSE-listed holdings only (US stocks and mutual funds have no
    NSE board-meeting filing). Descriptive — not advice."""
    hit, cached = CACHE.get(f"upcoming:{days}", TTL_UPCOMING)
    if not hit:
        try:
            cached = _fetch_upcoming_meetings(days)
        except Exception as exc:
            raise HTTPException(502, f"Could not reach NSE's board-meeting feed: {exc}")
        CACHE.set(f"upcoming:{days}", cached)
    meetings = cached

    # earliest scheduled results date per symbol
    by_sym: dict = {}
    for m in meetings:
        cur = by_sym.get(m["symbol"])
        if cur is None or m["date"] < cur["date"]:
            by_sym[m["symbol"]] = m

    try:
        positions = load_holdings()["positions"]
    except HTTPException:
        positions = []
    nse = [p for p in positions if str(p.get("exchange", "NSE")).upper() == "NSE"]
    if not nse:
        return {"as_of": str(pd.Timestamp.now().date()), "window_days": days, "rows": [],
                "awaiting": [], "summary": {"n_holdings": 0, "n_scheduled": 0},
                "disclaimer": DISCLAIMER}

    rate = float(fetch_usdinr()["rate"])
    prices = fetch_last_prices([p["symbol"] for p in nse])
    disp = {str(p["symbol"]).upper().replace(".NS", "").replace(".BO", ""): p for p in nse}
    stats = _results_reaction_stats(list(disp))
    total = 0.0
    vals = {}
    for s, p in disp.items():
        px = prices.get(str(p["symbol"]).upper())
        last = px["last"] if px else float(p.get("avg_price", 0))
        v = float(p.get("qty", 0)) * last
        vals[s] = {"value_inr": v, "last": last, "avg": float(p.get("avg_price", 0))}
        total += v
    total = total or 1.0

    today = pd.Timestamp.now().date()
    rows, awaiting = [], []
    for s, p in disp.items():
        st = stats.get(s) or {}
        v = vals[s]
        base = {
            "symbol": s,
            "qty": round(float(p.get("qty", 0)), 4),
            "value_inr": round(v["value_inr"], 2),
            "weight_pct": round(v["value_inr"] / total * 100, 1),
            "pnl_pct": round((v["last"] / v["avg"] - 1) * 100, 2) if v["avg"] else None,
            "hist_n": st.get("n"), "hist_median_abs_pct": st.get("median_abs_pct"),
            "hist_up_rate_pct": st.get("up_rate_pct"), "last_results_date": st.get("last_date"),
        }
        m = by_sym.get(s)
        if m:
            rows.append({**base, "results_date": m["date"],
                         "days_away": (pd.Timestamp(m["date"]).date() - today).days,
                         "company": m["name"] or None, "industry": m["industry"] or None,
                         "purpose": m["purpose"]})
        else:
            awaiting.append(base)

    rows.sort(key=lambda r: (r["results_date"], -r["value_inr"]))
    awaiting.sort(key=lambda r: -r["value_inr"])
    week = [r for r in rows if r["days_away"] <= 7]
    return {
        "as_of": str(today),
        "window_days": days,
        "rows": rows,
        "awaiting": awaiting,
        "summary": {
            "n_holdings": len(disp),
            "n_scheduled": len(rows),
            "n_awaiting": len(awaiting),
            "n_next_7d": len(week),
            "value_reporting_inr": round(sum(r["value_inr"] for r in rows), 2),
            "value_next_7d_inr": round(sum(r["value_inr"] for r in week), 2),
            "pct_of_book_reporting": round(sum(r["value_inr"] for r in rows) / total * 100, 1),
        },
        "note": ("Dates are the company's own board-meeting intimation to NSE and can be "
                 "moved. 'Typical move' is the median absolute 2-session move around this "
                 "stock's past results, from your own price history — a gauge of what is at "
                 "stake, not a prediction of direction."),
        "disclaimer": DISCLAIMER,
    }


# ========================================================= DOWN-MARKET SCREEN
TTL_RESILIENT = 3600


@app.get("/resilient", operation_id="resilient_stocks")
def resilient(weeks: int = Query(default=4, ge=1, le=26),
              top: int = Query(default=30, ge=5, le=100),
              min_turnover_cr: float = Query(default=2.0, ge=0),
              min_price: float = Query(default=30.0, ge=0)):
    """Stocks holding up best while the market falls — the question a breakout
    screen cannot answer in a selloff. "The market" is the liquid universe's own
    MEDIAN stock, not a cap-weighted index (in Oct 2026 the Nifty 50 was flat
    while the median stock fell ~7%). `down_capture` < 1 means it fell less than
    the market on the market's down days; < 0 means it rose while the market fell.
    Descriptive and NOT yet backtested for forward returns."""
    key = f"resilient:{weeks}:{min_turnover_cr}:{min_price}"
    hit, cached = CACHE.get(key, TTL_RESILIENT)
    if not hit:
        cached = _scan_disk_load(key)
        hit = cached is not None
        if hit:
            CACHE.set(key, cached)
    if not hit:
        import resilience_scan as rs
        try:
            res = rs.build(rs.Cfg(weeks=weeks, min_price=min_price, min_turnover_cr=min_turnover_cr))
        except FileNotFoundError:
            raise HTTPException(503, "panel.parquet not found — run ingest_bhavcopy.py first.")
        if res.empty:
            raise HTTPException(404, "No qualifying stocks for this window.")
        m = res.attrs
        rows = []
        for sym, r in res.head(100).iterrows():
            def g(k, nd=2):
                v = r.get(k)
                return round(float(v), nd) if pd.notna(v) else None
            rows.append({"symbol": sym, "close": g("close"), "ret_pct": g("ret_pct"),
                         "rel_pct": g("rel_pct"), "down_capture": g("down_capture"),
                         "beat_down_pct": g("beat_down_pct", 0), "max_dd_pct": g("max_dd_pct", 1),
                         "from_52w_high": g("from_52w_high", 1), "adtv_cr": g("adtv_cr", 1)})
        cached = {"start": m["start"], "end": m["end"], "weeks": weeks,
                  "n_sessions": m["n_sessions"], "n_down_days": m["n_down_days"],
                  "market_ret_pct": m["market_ret_pct"], "n_universe": m["n_universe"],
                  "rows": rows,
                  "note": ("'The market' is the median liquid stock, not an index. down_capture "
                           "below 1 means it fell less than the market on down days; below 0 means "
                           "it rose while the market fell. Ranked by return relative to that median."),
                  "disclaimer": DISCLAIMER}
        CACHE.set(key, cached)
        _scan_disk_save(key, cached)
    out = dict(cached)
    out["rows"] = cached["rows"][:top]
    return out


# ================================================== MOMENTUM (NSE index rule)
TTL_MOMENTUM = 3600

MOMENTUM_METHOD = {
    "name": "Normalized Momentum Score",
    "source": ("NSE Indices Ltd — Nifty200 Momentum 30, Methodology Document "
               "November 2026, section 18 (pp. 193-196)"),
    "formula": [
        "sigma_p = annualised std. deviation of lognormal daily returns, 1 year",
        "MR12 = 12-month price return / sigma_p",
        "MR6  =  6-month price return / sigma_p",
        "Z12, Z6 = z-score of each ratio across the eligible universe",
        "WAZ = 0.50 * Z12 + 0.50 * Z6",
        "NMS = (1 + WAZ) if WAZ >= 0 else (1 - WAZ) ** -1",
        "take the top N by NMS",
    ],
    "tracked_by": ["Aditya Birla Sun Life", "HDFC", "ICICI Prudential",
                   "Kotak Mahindra", "Motilal Oswal"],
    "deviations": [
        "UNIVERSE: the index draws from the Nifty 200 and requires F&O membership. "
        "We have neither list, so we proxy with the most liquid N names by median "
        "daily turnover. That changes the mean and std of the ratios, so every "
        "z-score — and therefore every rank — differs from the index's.",
        "CADENCE: the index reconstitutes semi-annually (June and December). We "
        "recompute weekly, which is what this dashboard is for but raises turnover "
        "well above what the index incurs.",
        "ANCHOR: the index measures to the last trading day of month M-1; we measure "
        "to the as-of week's close so the ranking moves every week.",
        "WEIGHTS: the index weights by free-float market cap * NMS, capped at the "
        "lower of 5% or 5x the float-cap weight. We have no float-cap data and "
        "assign no weights — this is a ranking, not a portfolio.",
        "ETFs/money-market symbols are excluded and sigma is floored, because the "
        "score divides by volatility and a cash-like instrument would otherwise "
        "rank first on a 2% drift.",
    ],
    "validation": ("Scored on end-May-2026 data — what the June 2026 reconstitution "
                   "used — this implementation recovers 20 of the 30 live index "
                   "constituents in its top 30 and 23 in its top 45, median rank 22 "
                   "of 200 where random would be 100. The misses are the universe proxy."),
}


MOMENTUM_DISCLAIMER = (
    "Descriptive screening metric, not buy/sell advice or a return forecast. "
    "Unlike the other screens here this rule did clear its own universe in "
    "backtest, but only by +0.55% over 12 weeks (median-to-median, next-open "
    "entry, 190 weeks) — small enough that costs and the turnover of a weekly "
    "cadence could erase it. Do your own research."
)


@app.get("/momentum", operation_id="momentum_rank")
def momentum(top: int = Query(default=30, ge=5, le=100),
             universe: int = Query(default=200, ge=50, le=500),
             min_price: float = Query(default=30.0, ge=0),
             min_turnover_cr: float = Query(default=2.0, ge=0)):
    """Cross-sectional risk-adjusted momentum ranking using NSE Indices' published
    Nifty200 Momentum 30 formula — the rulebook that live AMC index funds track.

    Unlike every breakout screen here, this does not wait for a price event; it
    ranks the whole eligible universe each week and takes the top N. The scoring
    is NSE's; the universe proxy, the weekly cadence and the as-of anchor are
    ours, and `method.deviations` spells out each one. Descriptive, not advice."""
    key = f"momentum:{top}:{universe}:{min_price}:{min_turnover_cr}"
    hit, cached = CACHE.get(key, TTL_MOMENTUM)
    if not hit:
        cached = _scan_disk_load(key)
        hit = cached is not None
        if hit:
            CACHE.set(key, cached)
    if not hit:
        import momentum_screen as mom
        cfg = mom.Config(top=top, universe_size=universe, min_price=min_price,
                         min_turnover_cr=min_turnover_cr)
        try:
            M = mom.build_matrices(mom.load_panel())
        except (FileNotFoundError, SystemExit):
            raise HTTPException(503, "panel.parquet not found — run ingest_bhavcopy.py first.")
        out = mom.screen(cfg, M)
        out.pop("scored", None)                     # DataFrame — not serialisable
        if not out["rows"]:
            raise HTTPException(404, "No eligible stocks for these filters.")

        def clean(r):
            keep = ("symbol", "close", "r6m", "r12m", "sigma", "mr6", "mr12",
                    "z6", "z12", "waz", "nms", "rank", "adtv_cr", "action",
                    "prev_rank", "rank_change")
            o = {}
            for k in keep:
                v = r.get(k)
                if isinstance(v, float):
                    v = None if pd.isna(v) else round(v, 4)
                elif hasattr(v, "item"):
                    v = v.item()
                o[k] = v
            return o

        cached = {
            "as_of": out["as_of"], "prev_as_of": out.get("prev_as_of"),
            # True when THIS call rolled the saved baseline forward to a new week.
            # screen() persists on a live run, so opening the page each week is all
            # the bookkeeping there is; the disk cache means it happens once a week.
            "baseline_saved": out.get("baseline_saved", False),
            "n_universe": out["n_universe"], "universe_size": out["universe_size"],
            "top": out["top"],
            "rows": [clean(r) for r in out["rows"]],
            "method": MOMENTUM_METHOD,
            "note": ("A ranking, not a trigger. The score divides return by volatility, "
                     "so a steady riser outranks a spiky one with the same return."),
            "disclaimer": MOMENTUM_DISCLAIMER,
        }
        CACHE.set(key, cached)
        _scan_disk_save(key, cached)
    return cached


# ================================================================ QGLP + BMV
# The only FUNDAMENTAL screen here. Quality/Growth/Longevity/Price, plus the
# checklist's portfolio half: a position cap and the exit triggers, applied to
# the book. Fundamentals come from a disk cache that tops up a slice per run,
# because Yahoo rate-limits bursts and that block hits the price feed too.
TTL_QGLP = 3600
QGLP_PEG_DOUBT = {"low base", "one-off earnings?", "PEG artifact"}
QGLP_MAX_WEIGHT = 10.0        # the checklist caps any single stock at 8-10%
QGLP_MANUAL_CHECKS = [
    "Is the sector growing faster than nominal GDP, and consolidating into 2-3 players?",
    "Is the profit growth operating leverage, or one-off gains?",
    "Capital allocation: reinvested at high incremental ROIC, returned via buyback/dividend, "
    "or spent on unrelated diversification?",
    "Has the company lost market share two years running? (the checklist's exit trigger)",
]


@app.get("/qglp", operation_id="qglp_screen")
def qglp(top: int = Query(default=40, ge=5, le=200),
         min_score: int = Query(default=3, ge=0, le=3)):
    """QGLP + BMV fundamental screen, and the same yardstick applied to your book.

    Q = ROE > 18% and Debt/Equity < 0.5 · G = 3-year profit CAGR > 15%
    P = PEG < 1.5 or P/E at or below its own historical median.

    Growth off a collapsed base and one-off earnings are flagged and excluded
    rather than ranked top. Sector structure, capital allocation and market
    share are NOT checked - they stay human judgement and are returned in
    `manual_checks`. Descriptive, not advice."""
    hit, cached = CACHE.get(f"qglp:{min_score}", TTL_QGLP)
    if not hit:
        cached = _scan_disk_load(f"qglp:{min_score}")
        hit = cached is not None
        if hit:
            CACHE.set(f"qglp:{min_score}", cached)
    if not hit:
        import qglp_scan as qs
        try:
            cfg = qs.Cfg()
            cfg.limit = 0            # serve from the cache; topping up is a CLI job
            res = qs.build(cfg)
        except FileNotFoundError:
            raise HTTPException(503, "panel.parquet not found - run ingest_bhavcopy.py first.")
        if res.empty:
            raise HTTPException(503, "No fundamentals cached yet - run qglp_scan.py once.")

        def row(r):
            def g(k, nd=2):
                v = r.get(k)
                return round(float(v), nd) if pd.notna(v) and v is not None else None
            return {"symbol": r["symbol"], "sector": r.get("sector"), "industry": r.get("industry"),
                    "mcap_cr": g("mcap_cr", 0), "close": g("close"),
                    "roe": g("roe", 1), "de": g("de", 2), "cagr3": g("cagr3", 1),
                    "pe": g("pe", 1), "median_pe": g("median_pe", 1), "peg": g("peg", 2),
                    "rev_growth": g("rev_growth", 1), "base_share": g("base_share", 1),
                    "q_pass": bool(r["q_pass"]), "g_pass": bool(r["g_pass"]),
                    "p_pass": bool(r["p_pass"]), "score": int(r["score"]),
                    "cheap_by": r.get("cheap_by"), "flags": list(r.get("flags") or []),
                    "is_financial": bool(r.get("is_financial"))}

        scored = res[res["score"] >= min_score]
        by_sym = {r["symbol"]: r for _, r in res.iterrows()}

        # --- the checklist's portfolio half, on the actual book -------------
        holdings = []
        try:
            positions = [p for p in load_holdings()["positions"]
                         if str(p.get("exchange", "NSE")).upper() == "NSE"]
        except HTTPException:
            positions = []
        if positions:
            prices = fetch_last_prices([p["symbol"] for p in positions])
            vals, total = {}, 0.0
            for p in positions:
                sym = str(p["symbol"]).upper()
                px = prices.get(sym)
                last = px["last"] if px else float(p.get("avg_price", 0))
                v = float(p.get("qty", 0)) * last
                vals[sym.replace(".NS", "").replace(".BO", "")] = v
                total += v
            total = total or 1.0
            for disp, v in sorted(vals.items(), key=lambda x: -x[1]):
                f = by_sym.get(disp)
                weight = round(v / total * 100, 1)
                breaches = []
                if weight > QGLP_MAX_WEIGHT:
                    breaches.append(f"position {weight}% exceeds the {QGLP_MAX_WEIGHT:.0f}% cap")
                roe = float(f["roe"]) if f is not None and pd.notna(f.get("roe")) else None
                peg = float(f["peg"]) if f is not None and pd.notna(f.get("peg")) else None
                is_fin = bool(f.get("is_financial")) if f is not None else False
                flags = set(f.get("flags") or []) if f is not None else set()
                # Don't fire an exit trigger off arithmetic the screen itself
                # distrusts - a PEG computed on a collapsed base year says
                # nothing about the valuation either way.
                # A PEG built on a collapsed base year or one-off earnings says
                # nothing about the valuation, so it cannot fire the trigger.
                # ROE is reported directly - none of that touches it.
                peg_unreliable = bool(flags & QGLP_PEG_DOUBT)
                if peg is not None and peg > qs.EXIT_PEG and not peg_unreliable:
                    breaches.append(f"PEG {peg} above {qs.EXIT_PEG} - euphoric valuation")
                if roe is not None and roe < qs.EXIT_ROE:
                    if is_fin:
                        # The checklist's own caveat: ROE and D/E thresholds are
                        # built for operating companies, not for lenders.
                        breaches.append(f"ROE {roe}% below {qs.EXIT_ROE:.0f}% - but a lender, "
                                        f"where ROE does not stand in for ROIC")
                    else:
                        breaches.append(f"ROE {roe}% below {qs.EXIT_ROE:.0f}% (stands in for ROIC)")
                holdings.append({
                    "symbol": disp, "value_inr": round(v, 2), "weight_pct": weight,
                    "roe": roe, "de": (float(f["de"]) if f is not None and pd.notna(f.get("de")) else None),
                    "cagr3": (float(f["cagr3"]) if f is not None and pd.notna(f.get("cagr3")) else None),
                    "pe": (float(f["pe"]) if f is not None and pd.notna(f.get("pe")) else None),
                    "peg": peg,
                    "score": (int(f["score"]) if f is not None else None),
                    "has_data": f is not None,
                    "flags": sorted(flags), "is_financial": is_fin,
                    "breaches": breaches,
                })

        n_data = int((res[["roe", "cagr3", "pe"]].notna().any(axis=1)).sum())
        cached = {
            "as_of": str(pd.Timestamp.now().date()),
            "coverage": {"universe": int(len(res)), "with_data": n_data,
                         "pass_all_three": int((res["score"] == 3).sum()),
                         "pct_covered": round(n_data / max(len(res), 1) * 100, 1)},
            "thresholds": {"roe_min": qs.ROE_MIN, "de_max": qs.DE_MAX, "cagr_min": qs.CAGR_MIN,
                           "peg_max": qs.PEG_MAX, "max_weight": QGLP_MAX_WEIGHT,
                           "exit_peg": qs.EXIT_PEG, "exit_roe": qs.EXIT_ROE},
            "rows": [row(r) for _, r in scored.head(200).iterrows()],
            "holdings": holdings,
            "manual_checks": QGLP_MANUAL_CHECKS,
            "note": ("Fundamentals from yfinance, cached. Coverage is partial - Yahoo refuses "
                     "bulk requests, so the cache fills a slice at a time (run qglp_scan.py "
                     "again to widen it). A stock missing here is missing DATA, not quality."),
            "disclaimer": DISCLAIMER,
        }
        CACHE.set(f"qglp:{min_score}", cached)
        _scan_disk_save(f"qglp:{min_score}", cached)
    out = dict(cached)
    out["rows"] = cached["rows"][:top]
    return out


def _reduce_holding(sym: str, exch: str, qty: float):
    """Reduce a holding's quantity after a booked sell; remove it if fully closed."""
    try:
        doc = load_holdings()
    except HTTPException:
        return {"status": "no_holdings_file"}
    for p in doc["positions"]:
        if str(p["symbol"]).upper() == sym and str(p.get("exchange", "NSE")).upper() == exch:
            new_q = round(float(p["qty"]) - qty, 4)
            if new_q > 0:
                p["qty"] = new_q
                save_holdings(doc)
                return {"status": "reduced", "remaining_qty": new_q}
            doc["positions"] = [x for x in doc["positions"]
                                if not (str(x["symbol"]).upper() == sym
                                        and str(x.get("exchange", "NSE")).upper() == exch)]
            save_holdings(doc)
            return {"status": "closed"}
    return {"status": "not_held"}


def _booking_row(t: dict) -> dict:
    """Attach realized P&L (native + INR at the booked FX) to a stored trade."""
    qty, buy, sell = float(t.get("qty", 0)), float(t.get("buy_price", 0)), float(t.get("sell_price", 0))
    fx = float(t.get("fx_rate", 1.0))
    return {
        "id": t.get("id"),
        "symbol": str(t.get("symbol", "")).replace(".NS", "").replace(".BO", ""),
        "exchange": t.get("exchange", "NSE"),
        "currency": "USD" if str(t.get("exchange", "")).upper() in ("US", "USMF") else "INR",
        "qty": round(qty, 4), "buy_price": round(buy, 2), "sell_price": round(sell, 2),
        "date": t.get("date"), "note": t.get("note", ""), "fx_rate": round(fx, 4),
        "proceeds_inr": round(sell * qty * fx, 2),
        "realized_inr": round((sell - buy) * qty * fx, 2),
        "realized_pct": round((sell / buy - 1) * 100, 2) if buy else 0.0,
    }


class BookingIn(BaseModel):
    symbol: str
    exchange: str = "NSE"
    qty: float
    buy_price: float
    sell_price: float
    date: str | None = None
    note: str = ""
    reduce_holding: bool = False


@app.get("/booked")
def booked():
    """Realized-P&L ledger with per-trade and aggregate figures, INR base."""
    trades = [_booking_row(t) for t in load_booked()["trades"]]
    trades.sort(key=lambda x: (x["date"] or ""), reverse=True)
    real = [t["realized_inr"] for t in trades]
    best = max(trades, key=lambda x: x["realized_inr"], default=None)
    worst = min(trades, key=lambda x: x["realized_inr"], default=None)
    return {
        "trades": trades,
        "summary": {
            "n": len(trades),
            "realized_inr": round(sum(real), 2),
            "wins": sum(1 for r in real if r > 0),
            "losses": sum(1 for r in real if r < 0),
            "win_rate": round(sum(1 for r in real if r > 0) / len(real) * 100, 1) if real else None,
            "cost_inr": round(sum(t["buy_price"] * t["qty"] * t["fx_rate"] for t in trades), 2),
            "best": {"symbol": best["symbol"], "realized_inr": best["realized_inr"]} if best else None,
            "worst": {"symbol": worst["symbol"], "realized_inr": worst["realized_inr"]} if worst else None,
        },
        "disclaimer": DISCLAIMER,
    }


@app.post("/booked")
def add_booking(b: BookingIn):
    """Record a realized (booked) trade. Captures the live USDINR for US sells so
    realized INR is locked at booking. Optionally reduces the matching holding."""
    exch = b.exchange.strip().upper()
    if exch not in ("NSE", "US", "MF", "USMF"):
        raise HTTPException(400, "exchange must be 'NSE', 'US', 'MF' (Indian fund) or 'USMF'.")
    if b.qty <= 0 or b.buy_price <= 0 or b.sell_price <= 0:
        raise HTTPException(400, "qty, buy_price and sell_price must be positive.")
    sym = _normalize_holding_symbol(b.symbol, exch)
    fx = float(fetch_usdinr()["rate"]) if exch in ("US", "USMF") else 1.0
    trade = {
        "id": uuid.uuid4().hex[:12],
        "symbol": sym, "exchange": exch, "qty": b.qty,
        "buy_price": b.buy_price, "sell_price": b.sell_price,
        "date": b.date or pd.Timestamp.now().strftime("%Y-%m-%d"),
        "fx_rate": round(fx, 4), "note": (b.note or "").strip()[:200],
    }
    doc = load_booked()
    doc["trades"].append(trade)
    save_booked(doc)
    reduced = _reduce_holding(sym, exch, b.qty) if b.reduce_holding else None
    return {"ok": True, "trade": _booking_row(trade), "reduced": reduced}


@app.delete("/booked/{trade_id}")
def remove_booking(trade_id: str):
    doc = load_booked()
    kept = [t for t in doc["trades"] if t.get("id") != trade_id]
    if len(kept) == len(doc["trades"]):
        raise HTTPException(404, f"No booked trade '{trade_id}'.")
    doc["trades"] = kept
    save_booked(doc)
    return {"ok": True, "removed": trade_id}


def _weekly_files():
    """(week_ending, path) for each weekly_momentum_YYYY-MM-DD_full.csv, newest first."""
    data_dir = os.path.dirname(SCORES_PATH)
    out = []
    for f in glob.glob(os.path.join(data_dir, "weekly_momentum_*_full.csv")):
        m = re.search(r"weekly_momentum_(\d{4}-\d{2}-\d{2})_full\.csv$", os.path.basename(f))
        if m:
            out.append((m.group(1), f))
    out.sort(key=lambda x: x[0], reverse=True)
    return out


def _f(v, d=None):
    try:
        f = float(v)
        return d if pd.isna(f) else f
    except Exception:
        return d


@app.get("/weekly-breakouts", operation_id="weekly_breakouts")
def weekly_breakouts(week: str = Query(default=None),
                     limit: int = Query(default=60, ge=1, le=300)):
    """This week's momentum-breakout screen, with each name's live performance
    since its breakout (current price vs. the breakout-week close). Descriptive."""
    files = _weekly_files()
    if not files:
        raise HTTPException(404, "No weekly breakout files found (data/weekly_momentum_*_full.csv).")
    weeks = [w for w, _ in files]
    chosen = week if (week and week in weeks) else weeks[0]
    path = dict(files)[chosen]

    try:
        df = pd.read_csv(path)          # FULL file: summary is computed over all rows,
    except Exception as exc:            # only the returned `breakouts` list is display-limited.
        raise HTTPException(500, f"Could not read {os.path.basename(path)}: {exc}")
    if "Symbol" not in df.columns or "Close" not in df.columns:
        raise HTTPException(500, f"{os.path.basename(path)} missing expected columns.")

    symbols = [f"{str(s).strip().upper()}.NS" for s in df["Symbol"].tolist()]
    prices = fetch_last_prices(symbols)
    since_date = (pd.to_datetime(chosen) + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
    hist = fetch_ohlc_since(symbols, since_date)

    rows = []
    for _, r in df.iterrows():
        sym = str(r["Symbol"]).strip().upper()
        px = prices.get(f"{sym}.NS")
        bclose = _f(r.get("Close"))
        cur = px["last"] if px else None
        since = round((cur / bclose - 1) * 100, 2) if (cur and bclose) else None

        h = hist.get(f"{sym}.NS")
        peak = h["high"] if h else None

        # Mechanical rule: buy the first session's open after the breakout, hold a
        # fixed horizon; if the horizon hasn't elapsed yet, mark to the latest close.
        rule_pct, rule_open = None, None
        if h and h.get("entry_open") and h.get("closes"):
            entry, closes = h["entry_open"], h["closes"]
            if len(closes) >= BREAKOUT_HORIZON_TD:
                exit_px, rule_open = closes[BREAKOUT_HORIZON_TD - 1], False
            else:
                exit_px, rule_open = closes[-1], True
            rule_pct = round((exit_px / entry - 1) * 100, 2)

        # Live state, keyed off NOW vs the breakout close (thresholds disclosed).
        state = None
        if since is not None:
            state = ("FAILED" if since <= STATE_FAIL_PCT
                     else "EXTENDED" if since >= STATE_EXT_PCT else "ACTIVE")

        rows.append({
            "symbol": sym,
            "score": _f(r.get("Score")),
            "breakout_close": round(bclose, 2) if bclose else None,
            "week_return_pct": _f(r.get("Week Return %")),
            "vol_surge": _f(r.get("Vol Surge (x)")),
            "ret_4w": _f(r.get("4W Return %")),
            "ret_12w": _f(r.get("12W Return %")),
            "rs_4w": _f(r.get("RS vs Mkt 4W %")),
            "from_52w_high": _f(r.get("% From 52W High")),
            "adtv": _f(r.get("ADTV (Rs cr/day)")),
            "gates": str(r.get("Gates Passed", "")),
            "current_price": round(cur, 2) if cur else None,
            "since_pct": since,
            "high_since": peak,
            "state": state,
            "rule_pct": rule_pct,
            "rule_open": rule_open,
            "spark": px.get("spark", []) if px else [],
            "stale": px is None,
        })

    # Summary is computed over the FULL file (all rows); the display list is sliced after.
    tracked = [x["since_pct"] for x in rows if x["since_pct"] is not None]
    states = [x["state"] for x in rows if x["state"]]
    breakouts = rows[:limit]
    return {
        "week_ending": chosen,
        "available_weeks": weeks,
        "summary": {
            "n": len(rows),
            "shown": len(breakouts),
            "avg_since_pct": round(sum(tracked) / len(tracked), 2) if tracked else None,
            "winners": sum(1 for x in tracked if x > 0),
            "losers": sum(1 for x in tracked if x < 0),
            "active": states.count("ACTIVE"),
            "extended": states.count("EXTENDED"),
            "failed": states.count("FAILED"),
        },
        "rule": {
            "entry": "first session open after the breakout week",
            "horizon_td": BREAKOUT_HORIZON_TD,
            "state_fail_pct": STATE_FAIL_PCT,
            "state_ext_pct": STATE_EXT_PCT,
            "note": "RULE % is marked to the latest close until the horizon elapses; "
                    "SCORE and GATES are as-of the breakout scan, not re-evaluated live.",
        },
        "breakouts": breakouts,
        "disclaimer": DISCLAIMER,
    }


def _vcp_files():
    """(week_ending, path) for each breakout_vcp_YYYY-MM-DD_full.csv, newest first."""
    data_dir = os.path.dirname(SCORES_PATH)
    out = []
    for f in glob.glob(os.path.join(data_dir, "breakout_vcp_*_full.csv")):
        m = re.search(r"breakout_vcp_(\d{4}-\d{2}-\d{2})_full\.csv$", os.path.basename(f))
        if m:
            out.append((m.group(1), f))
    out.sort(key=lambda x: x[0], reverse=True)
    return out


# The VCP/Stage-2 screen was backtested and did NOT beat its own universe.
# This verdict travels with every response so the UI can never present it as a signal.
VCP_VERDICT = (
    "Backtest 2022–2026 (price-normalised contraction, clustered by week): NO edge "
    "over its own gate-passing universe — average 12-week edge about −1.5% across "
    "144 weeks, and only 44% of weeks beat the equal-weight benchmark. The flattering "
    "+3.6%/trade average collapses to +0.9%/week once same-week trades are clustered. "
    "Research/transparency only: a precisely-defined filter with no proven "
    "forward-return edge, not a buy list."
)


@app.get("/vcp-breakouts", operation_id="vcp_breakouts")
def vcp_breakouts(week: str = Query(default=None),
                  limit: int = Query(default=60, ge=1, le=300)):
    """VCP / Weinstein Stage-2 weekly breakout screen (weekly_breakout_vcp.py),
    enriched with live price since the breakout close. Research view — the
    backtest verdict (no edge) rides along in every response."""
    files = _vcp_files()
    if not files:
        raise HTTPException(404, "No VCP breakout files found (data/breakout_vcp_*_full.csv). "
                                 "Run weekly_breakout_vcp.py first.")
    weeks = [w for w, _ in files]
    chosen = week if (week and week in weeks) else weeks[0]
    path = dict(files)[chosen]

    try:
        df_full = pd.read_csv(path)
    except Exception as exc:
        raise HTTPException(500, f"Could not read {os.path.basename(path)}: {exc}")
    total_signals = len(df_full)               # build rows over the WHOLE file so the
                                                # summary is over all signals; slice later.
    rows = []
    if "symbol" in df_full.columns and not df_full.empty:
        symbols = [f"{str(s).strip().upper()}.NS" for s in df_full["symbol"].tolist()]
        prices = fetch_last_prices(symbols)
        for _, r in df_full.iterrows():
            sym = str(r["symbol"]).strip().upper()
            px = prices.get(f"{sym}.NS")
            bclose = _f(r.get("close"))
            cur = px["last"] if px else None
            since = round((cur / bclose - 1) * 100, 2) if (cur and bclose) else None
            rows.append({
                "symbol": sym,
                "breakout_close": round(bclose, 2) if bclose else None,
                "base_high": _f(r.get("base_high")),
                "ext_above_pivot_pct": _f(r.get("ext_above_pivot_pct")),
                "base_depth_pct": _f(r.get("base_depth_pct")),
                "vol_mult": _f(r.get("vol_mult")),
                "close_strength": _f(r.get("close_strength")),
                "tr_contraction": _f(r.get("tr_contraction")),
                "true_vcp": (bool(r.get("true_vcp")) if pd.notna(r.get("true_vcp")) else None),
                "pullbacks": (str(r.get("pullbacks")) if pd.notna(r.get("pullbacks")) else None),  # e.g. "12->6"
                "final_pullback_pct": _f(r.get("final_pullback_pct")),
                "adtv": _f(r.get("adtv_cr")),
                "near_results": {"True": True, "False": False}.get(
                    str(r.get("near_results")).strip()),
                "current_price": round(cur, 2) if cur else None,
                "since_pct": since,
                "spark": px.get("spark", []) if px else [],
                "stale": px is None,
            })

    tracked = [x["since_pct"] for x in rows if x["since_pct"] is not None]  # over full file
    breakouts = rows[:limit]
    return {
        "week_ending": chosen,
        "available_weeks": weeks,
        "summary": {
            "n": total_signals,
            "shown": len(breakouts),
            "avg_since_pct": round(sum(tracked) / len(tracked), 2) if tracked else None,
        },
        "verdict": VCP_VERDICT,
        "breakouts": breakouts,
        "disclaimer": DISCLAIMER,
    }


_GATE_LABELS = {
    "g_price_up": "Price up",
    "g_vol_surge": "Vol surge ≥1.5×",
    "g_close_strong": "Strong close",
    "g_uptrend": "Uptrend 10w>30w",
    "g_momentum": "4w & 12w up",
    "g_near_high": "Near 52w high",
    "g_rel_strength": "Beats market",
    "g_not_spike": "Not a spike ≤40%",
    "g_not_parabolic": "Not parabolic ≤100%",
}


class _GateCfg:
    min_vol_surge = 1.5
    min_close_strength = 0.6
    max_below_high = 25.0
    max_week_gain = 40.0
    max_4w_gain = 100.0


def _weekly_panel():
    """Cached weekly-features frame for the recent window (reuses the scanner)."""
    key = f"wkpanel:{_panel_fingerprint()}"   # refreshing panel.parquet invalidates this
    hit, v = CACHE.get(key, 3600)
    if hit:
        return v
    import weekly_momentum as wm
    if not os.path.exists(wm.PANEL):
        raise HTTPException(404, "panel.parquet not found — run ingest_bhavcopy.py first.")
    df = pd.read_parquet(wm.PANEL, columns=["date", "symbol", "open", "high",
                                            "low", "close", "volume", "turnover"])
    df = df[df["date"] >= df["date"].max() - pd.Timedelta(days=550)]
    df = df[~df["symbol"].str.contains(wm.ETF_RE, na=False)]
    wk = wm.add_features(wm.to_weekly(df))
    wk["week_end_str"] = wk["week_end"].dt.strftime("%Y-%m-%d")
    CACHE.set(key, wk)
    return wk


@app.get("/top-performers")
def top_performers(week: str = Query(default=None), limit: int = Query(default=10, ge=1, le=50)):
    """Previous week's best-performing tradeable stocks, cross-referenced with your
    portfolio and the breakout screen, plus which momentum gates each one passed."""
    import weekly_momentum as wm
    wk = _weekly_panel()
    # A finished week is one whose Friday has passed — NOT one with 5 sessions.
    # Holidays make complete weeks shorter (w/e 2026-09-18 had 4), and the old
    # `mx >= 5` test dropped them, pinning this tab to the week before.
    info = wk.groupby("week", observed=True).agg(week_end=("week_end", "max"), days=("days", "max"))
    complete = sorted((r["week_end"].strftime("%Y-%m-%d") for per, r in info.iterrows()
                       if wm.week_is_over(per, r["week_end"].date())), reverse=True)
    if not complete:
        raise HTTPException(404, "No complete weeks in the panel.")
    chosen = week if (week and week in complete) else complete[0]

    snap = wk[wk["week_end_str"] == chosen].copy()
    snap = snap[(snap["close"] >= 20) & (snap["med_turnover_cr"] >= 1.0) & (snap["n_weeks"] >= 40)]
    snap = snap.dropna(subset=["ret_1w", "ret_4w", "ret_12w", "ma_30w", "vol_surge", "high_52w"])
    if snap.empty:
        raise HTTPException(404, f"No qualifying stocks for week {chosen}.")
    snap = wm.add_relative_strength(snap)
    snap = wm.apply_gates(snap, _GateCfg())
    snap = wm.score(snap)
    top = snap.sort_values("ret_1w", ascending=False).head(limit)

    try:
        port = {str(p["symbol"]).upper().replace(".NS", "").replace(".BO", "")
                for p in load_holdings()["positions"]}
    except HTTPException:
        port = set()
    screen = None
    for wend, path in _weekly_files():
        if wend == chosen:
            try:
                screen = {str(s).strip().upper() for s in pd.read_csv(path)["Symbol"].tolist()}
            except Exception:
                screen = None
            break

    rows = []
    for _, r in top.iterrows():
        sym = str(r["symbol"]).replace(".NS", "").replace(".BO", "")
        rows.append({
            "symbol": sym,
            "week_return_pct": round(float(r["ret_1w"]), 2),
            "close": round(float(r["close"]), 2),
            "score": round(float(r["score"]), 1),
            "ret_4w": round(float(r["ret_4w"]), 2),
            "vol_surge": round(float(r["vol_surge"]), 2),
            "from_52w_high": round(float(r["pct_from_52w_high"]), 2),
            "adtv": round(float(r["med_turnover_cr"]), 1),
            "gates_passed": int(r["gates_passed"]),
            "gates_total": len(_GATE_LABELS),
            "gates": [{"label": lab, "passed": bool(r[k])} for k, lab in _GATE_LABELS.items()],
            "in_portfolio": sym.upper() in port,
            "in_screen": (sym.upper() in screen) if screen is not None else None,
        })

    return {
        "week_ending": chosen,
        "available_weeks": complete[:8],
        "n_universe": int(len(snap)),
        "screen_available": screen is not None,
        "summary": {
            "in_portfolio": sum(1 for x in rows if x["in_portfolio"]),
            "in_screen": sum(1 for x in rows if x["in_screen"]) if screen is not None else None,
        },
        "rows": rows,
        "disclaimer": DISCLAIMER,
    }


@app.get("/explain/{symbol}", operation_id="explain")
def explain(symbol: str):
    sym = _validate_symbol(symbol)
    if _gemini is None:
        raise HTTPException(503, "Gemini not configured. Install google-genai, set GEMINI_API_KEY, restart.")
    if STORE is None or not STORE.ready:
        raise HTTPException(503, "Factor data not loaded.")
    row = STORE.get(sym)
    if row is None:
        raise HTTPException(404, f"{sym} is not in the ranked universe.")

    key = (sym, STORE.scored_date)
    if key in _explain_cache:
        _explain_cache.move_to_end(key)
        return {"symbol": sym, "explanation": _explain_cache[key], "cached": True}

    # Compute the same factor breakdown /profile shows, so Gemini cites real numbers.
    breakdown = []
    try:
        raw = _flatten(yf.download(sym, period="1y", progress=False, timeout=5, auto_adjust=False))
        if not raw.empty and len(raw) >= MIN_HISTORY_BARS:
            bdf = engineer_features(pd.DataFrame({
                "Open": raw["Open"].squeeze(), "High": raw["High"].squeeze(),
                "Low": raw["Low"].squeeze(), "Close": raw["Close"].squeeze(),
                "Volume": raw["Volume"].squeeze()}, index=raw.index))
            breakdown = compute_factor_breakdown(bdf)
    except Exception as exc:
        log.warning("Explain breakdown fetch failed %s: %s", sym, exc)

    b = derive_band(float(row["rank_pct"]))
    factor_lines = "\n".join(
        f"- {f['label']}: {f['value']}{f['unit']} ({f['hint']})"
        for f in breakdown if f["value"] is not None
    ) or "- (component readings unavailable)"

    prompt = (
        f"Stock: {row.get('name', sym)} ({sym}). As of {STORE.scored_date}, on a "
        f"cross-sectional momentum/technical ranking of the NSE universe:\n"
        f"- Factor percentile: {b['percentile']} (band: {b['band']})\n"
        f"- RSI(14): {round(float(row['rsi']), 1)}\n"
        f"- Trailing 3-month return: {round(float(row['ret_3m']), 1)}%\n"
        f"Component factor readings:\n{factor_lines}\n\n"
        f"Explain in plain English what this descriptive profile means. Reference the "
        f"specific component readings that most explain where it sits (e.g. strong "
        f"momentum, fading volume, distance from its high)."
    )
    try:
        resp = _gemini.models.generate_content(
            model=GEMINI_MODEL,
            contents=prompt,
            config=types.GenerateContentConfig(
                system_instruction=GEMINI_SYSTEM, temperature=0.3, max_output_tokens=600,
                thinking_config=types.ThinkingConfig(thinking_budget=0)),
        )
        text = (resp.text or "").strip()
    except Exception as exc:
        log.error("Gemini explain failed: %s", exc)
        raise HTTPException(502, "Explanation service unavailable.")

    _explain_cache[key] = text
    _explain_cache.move_to_end(key)
    while len(_explain_cache) > _EXPLAIN_CACHE_MAX:
        _explain_cache.popitem(last=False)
    return {"symbol": sym, "explanation": text, "cached": False}


@app.get("/stocks/search")
def search_stocks(q: str = Query(default="", max_length=50)):
    if not q.strip() or STORE is None: return []
    return STORE.search(q.strip())


@app.get("/health")
def health():
    return {"status": "ok", "data_loaded": bool(STORE and STORE.ready),
            "scored_date": STORE.scored_date if STORE else None,
            "gemini_enabled": _gemini is not None,
            "universe_size": 0 if (STORE is None or STORE.df is None) else len(STORE.df)}


# ---------------------------------------------------------------------------
# Local MCP server (read-only research tools for Claude Desktop)
# ---------------------------------------------------------------------------
# Mounts an MCP server onto this same FastAPI app. Only the READ endpoints named
# below are exposed as tools (via explicit operation_ids); every state- or
# cache-writing endpoint — /admin/reload, /portfolio/*, /booked/* — is excluded
# by omission. Served on the streamable-HTTP transport at /mcp on the app, which
# uvicorn binds to 127.0.0.1 only: LOCAL ONLY, no public / no SSE exposure.
# Claude Desktop connects over stdio through a local bridge, e.g.:
#   { "mcpServers": { "nse-screener": {
#       "command": "npx",
#       "args": ["-y", "mcp-remote", "http://127.0.0.1:8000/mcp"] } } }
# Wrapped defensively: an MCP failure must never stop the core API from serving.
MCP_READ_TOOLS = ["profile", "screening", "weekly_breakouts", "vcp_breakouts", "explain"]
try:
    from fastapi_mcp import FastApiMCP

    _mcp = FastApiMCP(
        app,
        name="NSE Factor Screener (read-only)",
        description="Read-only NSE research tools: single-asset factor profile + "
                    "breakdown, universe factor screener, weekly momentum and VCP/"
                    "Stage-2 breakout screens, and the AI factor explainer.",
        include_operations=MCP_READ_TOOLS,
    )
    _mcp.mount_http()   # streamable HTTP at /mcp (local only; not the legacy SSE transport)
    log.info("MCP mounted at /mcp — read-only tools: %s", MCP_READ_TOOLS)
except Exception as exc:  # pragma: no cover - MCP is optional, core API must still boot
    log.warning("MCP mount skipped (%s) — core API unaffected.", exc)
