/**
 * ConfluenceV2 — where the screens agree: stocks surfaced by at least two of
 * Weekly breakouts, the VCP / Stage-2 screen and the Momentum ranking.
 *
 * Re-based when Mock trading 1 and 2 left the nav, so every input here is a tab
 * you can still open. The three are deliberately different in kind: two are
 * price-event TRIGGERS, one is a cross-sectional RANKING. A name in both camps
 * was picked out by a momentum rule and by a breakout rule independently.
 *
 * Still a shortlist, not an edge — the two breakout screens backtested
 * flat-to-negative against their own universe, and the momentum rule's measured
 * edge is small (+0.55% over 12 weeks).
 */
import React, { useState, useEffect, useCallback } from "react";
import axios from "axios";
import { Link } from "react-router-dom";
import Nav from "./Nav";
import API_BASE from "./apiBase";
import { FONTS, PF2_CSS, usePfTheme } from "./PortfolioV2";

const SHORT = { weekly: "Weekly", vcp: "VCP", momentum: "Momentum" };
const KEYS = ["weekly", "vcp", "momentum"];
const pct = (v) => (v == null ? "—" : `${v >= 0 ? "+" : ""}${v}%`);
const num = (v) => (v == null ? "—" : v);

export default function ConfluenceV2() {
  const [data, setData] = useState(null);
  const [err, setErr] = useState(null);
  const [minScreens, setMinScreens] = useState(2);
  const [theme, setTheme] = usePfTheme();

  useEffect(() => {
    const l = document.createElement("link"); l.rel = "stylesheet"; l.href = FONTS;
    document.head.appendChild(l); return () => { try { document.head.removeChild(l); } catch {} };
  }, []);

  const load = useCallback(() => {
    setData(null); setErr(null);
    axios.get(`${API_BASE}/confluence?min_screens=${minScreens}`)
      .then((r) => setData(r.data))
      .catch((e) => setErr(e?.response?.data?.detail ?? "Could not load the overlap."));
  }, [minScreens]);
  useEffect(() => { load(); }, [load]);

  const rows = data?.rows ?? [];
  const s = data?.summary;

  const body = () => {
    if (err) return <div className="empty">{err}</div>;
    if (!data) return <div className="loading">Comparing the screens…</div>;
    return (<>
      <div className="grid kpis">
        <div className="panel kpi"><div className="lbl">IN 2 OR MORE SCREENS</div>
          <div className="v num">{s.n_rows}</div><div className="m">of the three screens</div></div>
        <div className="panel kpi"><div className="lbl">IN ALL THREE</div>
          <div className={`v num ${s.n_all_three ? "pos" : ""}`}>{s.n_all_three}</div>
          <div className="m">full agreement</div></div>
        <div className="panel kpi"><div className="lbl">IN EXACTLY TWO</div>
          <div className="v num">{s.n_exactly_two}</div><div className="m">partial agreement</div></div>
        <div className="panel kpi"><div className="lbl">ALREADY HELD</div>
          <div className="v num">{s.n_in_portfolio}</div><div className="m">in your portfolio</div></div>
      </div>

      <section className="panel" style={{ marginBottom: 16 }}>
        <div className="tbl-h">
          <h3 style={{ margin: 0, fontSize: 14.5, fontWeight: 600 }}>Where the screens agree</h3>
          <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
            <div className="seg">
              {[2, 3].map((n) => (
                <button key={n} className={minScreens === n ? "on" : ""} onClick={() => setMinScreens(n)}>
                  {n === 2 ? "2+ screens" : "all 3"}
                </button>
              ))}
            </div>
            <button className="btn" onClick={load}>Refresh</button>
          </div>
        </div>
        <div className="msg" style={{ paddingTop: 0, fontWeight: 400, color: "var(--muted)" }}>
          {Object.entries(data.sources).map(([k, v]) => `${SHORT[k]}: ${v.n} (${v.note})`).join(" · ")}
          {` · scanned ${data.as_of}`}
        </div>
        {rows.length === 0 ? (
          <div className="empty">
            {minScreens === 3
              ? "No stock is in all three screens right now. Try “2+ screens”."
              : "No overlap between the screens today. They look for different things, so empty stretches are normal."}
          </div>
        ) : (
          <div style={{ overflowX: "auto" }}>
            <table className="num">
              <thead><tr>
                <th className="l">Stock</th><th className="l">In screens</th>
                <th>Close</th>
                <th title="Rank in the Momentum screen">Mom #</th>
                <th title="Normalized Momentum Score">NMS</th>
                <th title="Weekly breakout score">Breakout</th>
                <th>Week</th>
                <th title="6-month price return">6m</th>
                <th title="12-month price return">12m</th>
                <th title="% extended above the VCP pivot">VCP ext</th>
                <th className="l">State</th>
              </tr></thead>
              <tbody>
                {rows.map((r) => (
                  <tr key={r.symbol}>
                    <td className="l"><div className="stk">
                      <div className="s">{r.symbol}
                        {r.in_portfolio && <span className="badge nse" title="already in your portfolio">HELD</span>}
                        {r.n_screens === 3 && <span className="badge fund">ALL 3</span>}
                      </div>
                      <div className="i">
                        {r.momentum_action ? `momentum: ${r.momentum_action.toLowerCase()}` : "breakout only"}
                      </div>
                    </div></td>
                    <td className="l"><div className="chks">
                      {KEYS.map((k) => (
                        <span key={k} className={`chk ${r.screens.includes(k) ? "on" : ""}`}
                              title={data.labels[k]}>{SHORT[k]}</span>
                      ))}
                    </div></td>
                    <td>{r.close != null ? `₹${r.close}` : "—"}</td>
                    <td>{num(r.momentum_rank)}</td>
                    <td>{r.nms != null ? r.nms.toFixed(2) : "—"}</td>
                    <td>{num(r.breakout_score)}</td>
                    <td className={r.week_return_pct >= 0 ? "pos" : "neg"}>{pct(r.week_return_pct)}</td>
                    <td className={r.r6m >= 0 ? "pos" : "neg"}>{r.r6m != null ? pct(Math.round(r.r6m * 10) / 10) : "—"}</td>
                    <td className={r.r12m >= 0 ? "pos" : "neg"}>{r.r12m != null ? pct(Math.round(r.r12m * 10) / 10) : "—"}</td>
                    <td style={{ color: "var(--muted)" }}>
                      {r.ext_above_pivot_pct != null ? `+${r.ext_above_pivot_pct}%` : "—"}
                    </td>
                    <td className="l" style={{ color: "var(--muted)" }}>
                      {r.true_vcp === true && <span className="badge nse" title="passed the strict VCP pattern test">TRUE VCP</span>}
                      {r.state || (r.true_vcp === false ? "vcp: loose base" : "—")}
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
            <h1>Portfolio</h1>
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
          Weekly = the momentum breakout screen · VCP = the Weinstein Stage-2 / VCP pattern screen
          {data?.week_ending ? ` (both week ending ${data.week_ending})` : ""} · Momentum = the
          Normalized Momentum Score ranking, NSE's Nifty200 Momentum 30 rule. Two triggers and one
          ranking: a name in both camps was found by a breakout rule <i>and</i> by a momentum rule.
          A name with “breakout only” beneath it is not in the momentum top N at all.
        </div>
      </div>
    </div>
  );
}
