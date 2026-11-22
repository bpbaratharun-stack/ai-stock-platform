"""
ingest_bhavcopy.py — build the local panel from NSE bhavcopy (old + UDiFF).

Handles BOTH formats automatically by date:
    >= 2024-07-08 : UDiFF zip (new format)
    <  2024-07-08 : old historical-archive zip (still served by NSE)
Both are normalized to the same canonical per-day Parquet in data/daily/, so
consolidate() merges old + new seamlessly.

CAUTION — NSE rate-limits / blacklists aggressive crawlers. Backfill in CHUNKS
(a quarter or half-year at a time), not one giant sweep, and let the built-in
throttle do its job. The per-day cache means chunks accumulate safely and
re-runs only fetch missing days.

Install:
    pip install requests pandas pyarrow

Step-by-step (the cautious way):
    1) python ingest_bhavcopy.py probe 2022-06-15        # test ONE old date
    2) python ingest_bhavcopy.py backfill 2024-01-01 2024-07-05   # one chunk
    3) python ingest_bhavcopy.py consolidate              # rebuild panel
    4) ... repeat step 2 for earlier chunks, then consolidate again
    python ingest_bhavcopy.py daily                       # nightly (UDiFF)

NSE also trades the odd WEEKEND session (Diwali Muhurat: 2023-11-12, 2026-11-08).
backfill skips Sat/Sun by default to keep long sweeps cheap — add --weekends to
catch them. `daily` already does, so nightly runs pick one up on their own:
    python ingest_bhavcopy.py backfill 2026-11-07 2026-11-09 --weekends
"""

from __future__ import annotations
import os
import io
import sys
import glob
import time
import zipfile
from datetime import date, timedelta

import requests
import pandas as pd

DAILY_DIR     = "data/daily"
PANEL_PATH    = "data/panel.parquet"
UDIFF_CUTOVER = date(2024, 7, 8)
SLEEP         = 0.6            # seconds between requests — be gentle with NSE

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
_URL_UDIFF = ("https://nsearchives.nseindia.com/content/cm/"
              "BhavCopy_NSE_CM_0_0_0_{ymd}_F_0000.csv.zip")
_URL_OLD   = ("https://nsearchives.nseindia.com/content/historical/EQUITIES/"
              "{yyyy}/{mon}/cm{dd}{mon}{yyyy}bhav.csv.zip")

# Both formats' column names -> our canonical schema. No key collisions.
_RENAME = {
    # UDiFF (>= 2024-07-08)
    "TckrSymb": "symbol", "SctySrs": "series", "OpnPric": "open", "HghPric": "high",
    "LwPric": "low", "ClsPric": "close", "TtlTradgVol": "volume", "TtlTrfVal": "turnover",
    # old historical (< 2024-07-08)
    "SYMBOL": "symbol", "SERIES": "series", "OPEN": "open", "HIGH": "high",
    "LOW": "low", "CLOSE": "close", "TOTTRDQTY": "volume", "TOTTRDVAL": "turnover",
}
_CANON = ["symbol", "series", "open", "high", "low", "close", "volume", "turnover"]


def _session() -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "User-Agent": _UA, "Accept": "*/*", "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://www.nseindia.com/all-reports",
    })
    try:
        s.get("https://www.nseindia.com/", timeout=10)
    except Exception:
        pass
    return s


def _normalize(df: pd.DataFrame, d: date, debug: bool = False):
    df.columns = [c.strip() for c in df.columns]
    if debug:
        print(f"[probe] {d} raw columns: {df.columns.tolist()}")
    df = df.rename(columns={k: v for k, v in _RENAME.items() if k in df.columns})
    if not set(_CANON).issubset(df.columns):
        if debug:
            print("[probe] rename map didn't match — see columns above.")
        return None
    df = df[df["series"].astype(str).str.strip() == "EQ"].copy()
    df["symbol"] = df["symbol"].astype(str).str.strip() + ".NS"
    df["date"] = pd.Timestamp(d)                        # date is known — no parsing
    for c in ["open", "high", "low", "close", "volume", "turnover"]:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df.dropna(subset=["close"])
    df["exchange"]    = "NSE"
    df["sector"]      = "UNKNOWN"
    df["mcap_bucket"] = "UNKNOWN"
    return df[["date", "symbol", "exchange", "sector", "mcap_bucket",
               "open", "high", "low", "close", "volume", "turnover"]]


def _fetch(s, url, d, debug=False):
    try:
        r = s.get(url, timeout=20)
    except Exception:
        return None
    if r.status_code != 200 or r.content[:4] != b"PK\x03\x04":
        return None                                      # holiday / not served / blocked
    try:
        zf = zipfile.ZipFile(io.BytesIO(r.content))
        df = pd.read_csv(zf.open(zf.namelist()[0]))
    except Exception:
        return None
    return _normalize(df, d, debug)


def download(s, d: date, debug: bool = False):
    """Pick the right format for the date and fetch one day."""
    if d >= UDIFF_CUTOVER:
        url = _URL_UDIFF.format(ymd=d.strftime("%Y%m%d"))
    else:
        url = _URL_OLD.format(yyyy=d.year, mon=d.strftime("%b").upper(), dd=d.strftime("%d"))
    return _fetch(s, url, d, debug)


def backfill(start: date, end: date | None = None, weekends: bool = False) -> None:
    """Fetch each missing session in [start, end] into DAILY_DIR.

    NSE serves a bhavcopy only for days it actually traded, so walking weekdays
    is the cheap default for a long backfill. But it does hold the occasional
    WEEKEND session — the Diwali Muhurat hour falls on a Saturday or Sunday
    every few years (2023-11-12, 2026-11-08) — and a weekday-only walk can never
    see those, so they stay missing from the panel for good and quietly skew
    every weekly volume average that spans them.

    Pass weekends=True to try Saturdays and Sundays as well. A weekend with no
    session just fails the zip check like any holiday, so the cost is one cheap
    request per extra day and such a miss is NOT counted as a gap.
    daily_update() always passes it; for a manual run use --weekends.
    """
    os.makedirs(DAILY_DIR, exist_ok=True)
    end = end or date.today()
    s = _session()
    d, got, have, skip, extra, tried = start, 0, 0, 0, 0, 0
    while d <= end:
        is_weekend = d.weekday() >= 5
        if weekends or not is_weekend:
            out = os.path.join(DAILY_DIR, f"{d:%Y%m%d}.parquet")
            if os.path.exists(out):
                have += 1
            else:
                tried += 1 if not is_weekend else 0
                df = download(s, d)
                if df is not None and not df.empty:
                    df.to_parquet(out, index=False); got += 1
                    if is_weekend:
                        extra += 1
                        print(f"  [backfill] weekend session found: {d} "
                              f"({len(df):,} EQ rows) - special session, kept.")
                    time.sleep(SLEEP)
                else:
                    if not is_weekend:
                        skip += 1          # a quiet weekend is normal, not a gap
                    time.sleep(SLEEP / 2)
        d += timedelta(days=1)
    tail = f", incl. {extra} weekend session(s)" if extra else ""
    print(f"[backfill {start}..{end}] new {got}, had {have}, "
          f"skipped {skip} (holiday/blocked){tail}.")
    if got == 0 and have == 0 and tried:
        print("  Nothing downloaded - NSE may be blocking. Wait a few minutes, "
              "use a smaller range, or raise SLEEP.")


def consolidate() -> None:
    files = glob.glob(os.path.join(DAILY_DIR, "*.parquet"))
    if not files:
        raise SystemExit("No daily files in data/daily/ — run backfill first.")
    panel = pd.concat((pd.read_parquet(f) for f in files), ignore_index=True)
    panel = panel.drop_duplicates(["date", "symbol"]).sort_values(["symbol", "date"])
    os.makedirs(os.path.dirname(PANEL_PATH), exist_ok=True)
    panel.to_parquet(PANEL_PATH, index=False)
    med = panel.groupby("symbol")["date"].count().median()
    print(f"[consolidate] {PANEL_PATH}: {len(panel):,} rows, {panel['symbol'].nunique():,} "
          f"symbols, {panel['date'].min().date()} -> {panel['date'].max().date()}, "
          f"median {med:.0f} bars/symbol.")


def daily_update() -> None:
    # weekends=True so a Muhurat session is picked up the same night it trades;
    # the window is only 6 days, so this costs at most two extra requests.
    backfill(date.today() - timedelta(days=6), weekends=True)
    consolidate()


def probe(d: date) -> None:
    s = _session()
    df = download(s, d, debug=True)
    if df is not None and not df.empty:
        print(f"[probe] OK {d}: {len(df):,} EQ rows. Sample:")
        print(df.head(3).to_string())
    else:
        print(f"[probe] FAILED for {d} — see columns above, or it's a holiday/blocked. "
              "Try another ordinary weekday.")


if __name__ == "__main__":
    a = sys.argv[1:]
    cmd = a[0] if a else "consolidate"
    _d = lambda x: date.fromisoformat(x)
    if cmd == "probe":
        probe(_d(a[1]))
    elif cmd == "backfill":
        pos = [x for x in a[1:] if not x.startswith("--")]
        backfill(_d(pos[0]) if pos else UDIFF_CUTOVER,
                 _d(pos[1]) if len(pos) > 1 else None,
                 weekends="--weekends" in a)
    elif cmd == "consolidate":
        consolidate()
    elif cmd == "daily":
        daily_update()
    else:
        print("commands: probe <date> | backfill <start> [end] [--weekends] "
              "| consolidate | daily")
