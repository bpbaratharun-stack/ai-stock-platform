/**
 * MomentumV2 — risk-adjusted momentum ranking, NSE Nifty200 Momentum 30 rule.
 *
 * The one screen on this dashboard whose rule is not ours. The Normalized
 * Momentum Score below is NSE Indices' published methodology (Methodology
 * Document, Nov 2026, section 18) — the rulebook that live index funds and ETFs
 * from Aditya Birla Sun Life, HDFC, ICICI Prudential, Kotak and Motilal Oswal
 * are run against.
 *
 * It is also the only screen here that beat its own universe in backtest, and
 * only narrowly: +0.55% median-to-median over 12 weeks, 61% of weeks, before
 * costs. The UI says so out loud rather than burying it, because a screen that
 * looks authoritative and is barely better than its universe is the easiest way
 * to lose money on this dashboard.
 */
import React, { useState, useEffect, useCallback, useMemo } from "react";
import axios from "axios";
import { Link } from "react-router-dom";
import { FONTS, PF2_CSS, usePfTheme } from "./PortfolioV2";
import Nav from "./Nav";
import API_BASE from "./apiBase";

const pct = (v, d = 1) => (v == null ? "—" : `${v >= 0 ? "+" : ""}${v.toFixed(d)}%`);
const num = (v, d = 2) => (v == null ? "—" : v.toFixed(d));
const signed = (v) => (v == null ? "" : v > 0 ? `▲${v}` : v < 0 ? `▼${Math.abs(v)}` : "—");

// Plain-English gloss for each action, so the badge is never a mystery.
const ACTION_HELP = {
  ENTER: "New this week and ranked inside the top half — the index would add it.",
  HOLD: "Already on last week's list and still ranked well enough to keep.",
  EXIT: "Was on last week's list and has now fallen past the buffer — the index would drop it.",
  WATCH: "New in the top N but outside the compulsory-add band; the buffer says wait.",
  NEW: "No saved list to compare with yet, so nothing can be called an entry or an exit.",
  BASELINE: "This view has no earlier week saved yet, so nothing can be called an entry or an exit. Opening it next week will show the turnover.",
};
const ACTION_CLASS = { ENTER: "nse", HOLD: "fund", EXIT: "us", WATCH: "us", NEW: "fund", BASELINE: "fund" };

export default function MomentumV2() {
  const [data, setData] = useState(null);
  const [err, setErr] = useState(null);
  const [top, setTop] = useState(30);
  const [universe, setUniverse] = useState(200);
  const [filter, setFilter] = useState("all");
  const [showHow, setShowHow] = useState(false);
  const [theme, setTheme] = usePfTheme();

  useEffect(() => {
    const l = document.createElement("link");
    l.rel = "stylesheet";
    l.href = FONTS;
    document.head.appendChild(l);
    return () => { try { document.head.removeChild(l); } catch {} };
  }, []);

  const load = useCallback(() => {
    setData(null); setErr(null);
    axios.get(`${API_BASE}/momentum?top=${top}&universe=${universe}`)
      .then((r) => setData(r.data))
      .catch((e) => setErr(e?.response?.data?.detail ?? "Could not load the ranking."));
  }, [top, universe]);
  useEffect(() => { load(); }, [load]);

  const rows = useMemo(() => {
    const all = data?.rows ?? [];
    if (filter === "entries") return all.filter((r) => r.action === "ENTER" || r.action === "NEW");
    if (filter === "exits") return all.filter((r) => r.action === "EXIT");
    return all;
  }, [data, filter]);

  const counts = useMemo(() => {
    const all = data?.rows ?? [];
    const n = (a) => all.filter((r) => r.action === a).length;
    return { enter: n("ENTER"), exit: n("EXIT"), hold: n("HOLD"), fresh: n("NEW") };
  }, [data]);

  const body = () => {
    if (err) return <div className="empty">{err}</div>;
    if (!data) return <div className="loading">Scoring the universe…</div>;
    const m = data.method ?? {};
    // The backend keeps two weeks of ranks and compares against the EARLIER one,
    // so a baseline normally exists and prev_as_of is a genuinely earlier week.
    // It can still be missing the very first time a (top, universe) combination
    // is opened. In that case "0 entries / 0 exits" would read as a calm week
    // rather than as no information, so say so instead of showing zeros.
    // sameWeek should now be unreachable; it stays as a guard against a state
    // file written by an older build.
    const sameWeek = data.prev_as_of === data.as_of;
    const firstRun = counts.fresh > 0 || !data.prev_as_of || sameWeek;

    return (<>
      <div className="grid kpis">
        <div className="panel kpi">
          <div className="lbl">AS OF</div>
          <div className="v num">{data.as_of}</div>
          <div className="m">
            {!data.prev_as_of ? "no earlier week saved yet"
              : sameWeek ? "baseline saved this week"
              : `vs the week of ${data.prev_as_of}`}
          </div>
        </div>
        <div className="panel kpi">
          <div className="lbl">ELIGIBLE UNIVERSE</div>
          <div className="v num">{data.n_universe}</div>
          <div className="m">most liquid names, Nifty-200 proxy</div>
        </div>
        <div className="panel kpi">
          <div className="lbl">{firstRun ? "RANKED" : "ENTRIES"}</div>
          <div className={`v num ${firstRun ? "" : "pos"}`}>{firstRun ? data.rows.length : counts.enter}</div>
          <div className="m">
            {firstRun ? "no earlier week to compare" : `${counts.hold} held over`}
          </div>
        </div>
        <div className="panel kpi">
          <div className="lbl">EXITS</div>
          <div className={`v num ${!firstRun && counts.exit ? "neg" : ""}`}>{firstRun ? "—" : counts.exit}</div>
          <div className="m">
            {firstRun ? "turnover shows once a second week is saved"
              : `fell past the rank-${top + Math.max(1, Math.floor(top / 2))} buffer`}
          </div>
        </div>
      </div>

      {/* ---- the honest headline, not buried in a footnote ---- */}
      <section className="panel" style={{ marginBottom: 16, padding: "14px 20px" }}>
        <div style={{ display: "flex", gap: 18, alignItems: "baseline", flexWrap: "wrap" }}>
          <div>
            <div className="eyebrow">MEASURED EDGE</div>
            <div style={{ fontSize: 15, fontWeight: 600, marginTop: 2 }}>
              <span className="pos">+0.55%</span> over 12 weeks vs the same universe
              <span style={{ color: "var(--muted)", fontWeight: 400 }}>
                {" "}· 61% of weeks · 190 weeks tested
              </span>
            </div>
            <div style={{ fontSize: 12, color: "var(--muted)", marginTop: 4, maxWidth: 760 }}>
              Median-to-median, entered at the next session's open. Small but positive — the only
              screen here that cleared its own universe. Before costs, and before the turnover a
              weekly cadence creates. A 4-week hold gave only +0.28%.
            </div>
          </div>
          <button className="btn" style={{ marginLeft: "auto" }} onClick={() => setShowHow((s) => !s)}>
            {showHow ? "Hide the rule" : "How this works"}
          </button>
        </div>

        {showHow && (
          <div style={{ marginTop: 14, borderTop: "1px solid var(--line)", paddingTop: 14 }}>
            <div style={{ fontSize: 13, fontWeight: 600, marginBottom: 6 }}>{m.name}</div>
            <div style={{ fontSize: 12, color: "var(--muted)", marginBottom: 10 }}>{m.source}</div>
            <pre style={{
              margin: 0, padding: "10px 12px", borderRadius: 8, background: "var(--panel2)",
              fontSize: 11.5, lineHeight: 1.65, overflowX: "auto", fontFamily: "ui-monospace, monospace",
            }}>{(m.formula ?? []).join("\n")}</pre>
            <div style={{ fontSize: 12, marginTop: 12 }}>
              <b>Tracked by</b>{" "}
              <span style={{ color: "var(--muted)" }}>{(m.tracked_by ?? []).join(" · ")}</span>
            </div>
            {m.validation && (
              <div style={{ fontSize: 12, marginTop: 10, lineHeight: 1.6 }}>
                <b>Checked against the real index.</b>{" "}
                <span style={{ color: "var(--muted)" }}>{m.validation}</span>
              </div>
            )}
            <div style={{ fontSize: 12, marginTop: 12, lineHeight: 1.6 }}>
              <b>Where we differ from the index</b>
              <ul style={{ margin: "6px 0 0", paddingLeft: 18, color: "var(--muted)" }}>
                {(m.deviations ?? []).map((d, i) => <li key={i} style={{ marginBottom: 4 }}>{d}</li>)}
              </ul>
            </div>
          </div>
        )}
      </section>

      <section className="panel" style={{ marginBottom: 16 }}>
        <div className="tbl-h">
          <h3 style={{ margin: 0, fontSize: 14.5, fontWeight: 600 }}>
            Normalized Momentum Score — top {data.top}
          </h3>
          <div style={{ display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap" }}>
            <div className="seg" title="How many names to hold">
              {[10, 30, 50].map((n) => (
                <button key={n} className={top === n ? "on" : ""} onClick={() => setTop(n)}>top {n}</button>
              ))}
            </div>
            <div className="seg" title="Size of the liquid universe the z-scores are measured across">
              {[100, 200, 500].map((n) => (
                <button key={n} className={universe === n ? "on" : ""} onClick={() => setUniverse(n)}>u{n}</button>
              ))}
            </div>
            <div className="seg">
              {[["all", "All"], ["entries", "Entries"], ["exits", "Exits"]].map(([k, l]) => (
                <button key={k} className={filter === k ? "on" : ""} onClick={() => setFilter(k)}>{l}</button>
              ))}
            </div>
          </div>
        </div>

        {rows.length === 0 ? (
          <div className="empty">Nothing in this view. {filter !== "all" && "Try “All”."}</div>
        ) : (
          <div style={{ overflowX: "auto" }}>
            <table>
              <thead>
                <tr>
                  <th className="l">#</th>
                  <th className="l" title="Change in rank since the saved list">Δ</th>
                  <th className="l">Stock</th>
                  <th style={{ textAlign: "right" }}>Close</th>
                  <th style={{ textAlign: "right" }} title="Normalized Momentum Score — the ranking number">NMS</th>
                  <th style={{ textAlign: "right" }} title="6-month price return">6m</th>
                  <th style={{ textAlign: "right" }} title="12-month price return">12m</th>
                  <th style={{ textAlign: "right" }} title="Annualised volatility — the score's denominator">Vol</th>
                  <th style={{ textAlign: "right" }} title="Z-score of the 6-month momentum ratio">z6</th>
                  <th style={{ textAlign: "right" }} title="Z-score of the 12-month momentum ratio">z12</th>
                  <th style={{ textAlign: "right" }} title="Median daily turnover, Rs crore">Liquidity</th>
                  <th style={{ textAlign: "right" }}>Action</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((r) => (
                  <tr key={r.symbol}>
                    <td style={{ color: "var(--muted)", fontWeight: 600 }}>{r.rank}</td>
                    <td className={r.rank_change > 0 ? "pos" : r.rank_change < 0 ? "neg" : ""}
                        style={{ fontSize: 11.5, fontWeight: 600 }}>
                      {signed(r.rank_change)}
                    </td>
                    <td>
                      <Link to={`/profile?symbol=${r.symbol}`} style={{ fontWeight: 600, color: "inherit" }}>
                        {r.symbol}
                      </Link>
                    </td>
                    <td className="num" style={{ textAlign: "right" }}>{num(r.close)}</td>
                    <td className="num" style={{ textAlign: "right", fontWeight: 700 }}>{num(r.nms)}</td>
                    <td className={`num ${r.r6m >= 0 ? "pos" : "neg"}`} style={{ textAlign: "right" }}>{pct(r.r6m)}</td>
                    <td className={`num ${r.r12m >= 0 ? "pos" : "neg"}`} style={{ textAlign: "right" }}>{pct(r.r12m)}</td>
                    <td className="num" style={{ textAlign: "right", color: "var(--muted)" }}>
                      {r.sigma == null ? "—" : `${(r.sigma * 100).toFixed(0)}%`}
                    </td>
                    <td className="num" style={{ textAlign: "right", color: "var(--muted)" }}>{num(r.z6)}</td>
                    <td className="num" style={{ textAlign: "right", color: "var(--muted)" }}>{num(r.z12)}</td>
                    <td className="num" style={{ textAlign: "right", color: "var(--muted)" }}>{num(r.adtv_cr, 0)}</td>
                    <td style={{ textAlign: "right" }}>
                      {(() => {
                        const act = firstRun ? "BASELINE" : r.action;
                        return (
                          <span className={`badge ${ACTION_CLASS[act] ?? "fund"}`} title={ACTION_HELP[act]}>
                            {act}
                          </span>
                        );
                      })()}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </>);
  };

  return (
    <div className="pf" data-pf-theme={theme}>
      <style>{PF2_CSS}</style>
      <div className="wrap">
        <header className="top">
          <div className="brand">
            <h1>Momentum</h1>
            <Nav />
          </div>
          <div className="controls">
            <button className="icon" onClick={() => setTheme((t) => (t === "dark" ? "light" : "dark"))} title="Toggle theme">{theme === "dark" ? "☀ Light" : "☾ Dark"}</button>
            <Link className="icon" to="/profile" title="Research terminal">Research</Link>
          </div>
        </header>
        {body()}
        <div className="foot">
          {data?.note}<br />
          The scoring is NSE Indices' published Nifty200 Momentum 30 formula. The universe proxy,
          the weekly cadence and the as-of anchor are ours — open <b>How this works</b> for each
          deviation. This is a <b>ranking, not a trigger</b>: a name here has not necessarily done
          anything this week, it has simply out-ranked its peers on return per unit of volatility.
          The index itself reconstitutes twice a year, so running it weekly means far more turnover
          than the rule was designed for. The ENTER/HOLD/EXIT column compares this week against the
          previous saved week; the baseline rolls forward on its own the first time you open the
          screen in a new week, so there is nothing to run by hand. {data?.disclaimer}
        </div>
      </div>
    </div>
  );
}
