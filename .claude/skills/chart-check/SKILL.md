---
name: chart-check
description: Read a stock chart screenshot (or a bare ticker) and report VCP/Stage-2 status, the pivot and entry, stop-loss, targets with risk:reward, the exit plan, a brief fundamental, recent news, and weekly closing volume. Use whenever the user pastes a chart image, a TradingView/Chartink/broker screenshot, or asks "is this a VCP", "where do I enter", "what's the target/SL/R:R" for a stock.
---

# Chart check — one stock, screenshot in, dossier out

The screenshot gives the picture. `backend/chart_check.py` gives the measurements.
Never eyeball a number that the script can compute: the chart is for reading the
ticker and what the user has drawn on it, not for estimating pivots.

## 1. Read the screenshot

Pull out, and say what you read:

- **symbol** — usually top-left of a TradingView/broker chart, e.g. `NSE:TITAN`,
  `TITAN`, `TITAN 1W`. Keep the NSE stem (`TITAN`), drop the exchange prefix.
- **exchange / timeframe** — note if it is BSE, a US ticker, or an intraday/daily
  chart. The VCP verdict is defined on **weekly** bars whatever the screenshot shows.
- **price on the chart** vs our last close — a live chart is ahead of our bhavcopy
  panel (which ends at the last ingested session). If they differ by more than
  ~1%, say so and treat the chart price as the newer one.
- **anything the user drew** — trendlines, a pivot, their own entry/SL. Address
  those levels explicitly in the answer; do not silently replace them.

If the symbol is not legible, **ask** for it instead of guessing. A wrong ticker
produces a confident, entirely wrong dossier.

## 2. Run the engine

From `C:\Barath_Dashboard\ai-stock-platform\backend`:

```bash
./venv/Scripts/python.exe chart_check.py TITAN
```

- add `--weeks 12` when the user cares about a longer volume history
- add `--offline` if the network calls hang (drops fundamentals + news only)
- add `--json` if you need to compute something extra from the output
- allow up to ~5 minutes: the fundamentals/news calls are the slow part
- symbols outside our NSE bhavcopy panel fall back to Yahoo daily history
  automatically, and the header says so — repeat that caveat to the user

Everything numeric in your answer comes from this output. If the script exits
because the symbol is unknown, report that and ask for the right ticker.

## 3. Report, in this order

Use the user's own order, one short block each, numbers from the script:

1. **VCP status** — the verdict line, plus which gates failed in plain words
   (e.g. "the pullbacks go 4% → 6% → 12%, so they widen instead of tightening:
   a base, not a true VCP"). Say explicitly whether the strict pattern test
   passed, and whether the pivot has already been taken.
2. **Entry** — the pivot, the entry zone, and the condition (a weekly close above
   the pivot on ≥1.5x average volume). Name the no-chase level.
3. **Upside and targets** — each target with its price, % upside and basis.
4. **Risk:reward** — per target, against the primary stop.
5. **Stop-loss** — the structural stop (weekly close basis) and the tighter ATR
   alternative, each with the % risk.
6. **Exit plan** — the hard stop, the 12-week time stop, the 30-week SMA trail,
   and where to trim.
7. **Brief fundamental** — size, valuation, quality, growth, and the last four
   quarters' trend in one or two sentences.
8. **News** — the recent headlines with dates, and the last results date. Say
   when nothing relevant came back, and flag the stale-earnings-cache warning if
   the script printed one.
9. **Weekly closing volume** — the table as-is (it is the clearest part of the
   output), then one line on whether the volume confirms: `x20w ≥ 1.5` **with**
   `close pos ≥ 0.6` is accumulation; heavy volume on a weak close is distribution.

## 4. Non-negotiables

- **No invented numbers.** Every price, percentage and ratio is traceable to the
  script output or the screenshot. No "likely", no round-number targets.
- **Say the edge is unproven.** This repo backtested the rule: 1455 closed trades,
  median −3.6%, 59% stopped out, no reliable edge over the gate-passing universe.
  Report the plan as risk discipline, not as a prediction. One sentence, every time.
- **Flag a partial week.** If the latest weekly bar is incomplete, its close,
  high, low and volume are provisional, so the trigger is provisional too.
- **Flag the data date.** Our panel ends at the last ingested bhavcopy session;
  refresh with `python ingest_bhavcopy.py` if the user needs today.
- **No position sizing, no "should I buy".** Give the levels and the odds as
  measured; the decision is the user's. End with: not investment advice.
