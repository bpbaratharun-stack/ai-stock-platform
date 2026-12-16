/**
 * VCPV2 — the VCP / Weinstein Stage-2 weekly breakout screen (weekly_breakout_vcp.py)
 * in the v2 design, with live price since each breakout. Same /vcp-breakouts data
 * as the research terminal's VCP view. The backtest verdict (no edge vs its own
 * universe) rides along in every response and is shown, not hidden. Not advice.
 */
import React, { useState, useEffect, useCallback, useMemo } from "react";
import axios from "axios";
import { Link } from "react-router-dom";
import Nav from "./Nav";
import { FONTS, PF2_CSS, usePfTheme } from "./PortfolioV2";

const API_BASE = import.meta.env.VITE_API_BASE ?? "http://127.0.0.1:8000";
const pct = (v, d = 1) => (v == null ? "—" : `${v >= 0 ? "+" : ""}${Number(v).toFixed(d)}%`);
const rs = (v) => (v == null ? "—" : `₹${v}`);

export default function VCPV2() {
  const [data, setData] = useState(null);
  const [err, setErr] = useState(null);
  const [week, setWeek] = useState(null);
  const [onlyTrue, setOnlyTrue] = useState(false);
  const [theme, setTheme] = usePfTheme();

  useEffect(() => {
    const l = document.createElement("link"); l.rel = "stylesheet"; l.href = FONTS;
    document.head.appendChild(l); return () => { try { document.head.removeChild(l); } catch {} };
  }, []);

  const load = useCallback(() => {
    setData(null); setErr(null);
    axios.get(`${API_BASE}/vcp-breakouts?limit=300${week ? `&week=${week}` : ""}`)
      .then((r) => setData(r.data))
      .catch((e) => setErr(e?.response?.data?.detail ?? "Could not load the VCP screen."));
  }, [week]);
  useEffect(() => { load(); }, [load]);

  const rows = useMemo(() => (data?.breakouts ?? []).filter((b) => !onlyTrue || b.true_vcp), [data, onlyTrue]);

  const body = () => {
    if (err) return <div className="empty">{err}</div>;
    if (!data) return <div className="loading">Loading VCP breakouts…</div>;
    const s = data.summary;
    const nTrue = (data.breakouts ?? []).filter((b) => b.true_vcp).length;
    return (<>
      <div className="grid kpis">
        <div className="panel kpi"><div className="lbl">BREAKOUTS</div><div className="v num">{s.n}</div>
          <div className="m">week ending {data.week_ending}</div></div>
        <div className="panel kpi"><div className="lbl">TRUE VCP</div><div className="v num pos">{nTrue}</div>
          <div className="m">each pullback shallower, final ≤10%</div></div>
        <div className="panel kpi"><div className="lbl">AVG SINCE BREAKOUT</div>
          <div className={`v num ${s.avg_since_pct >= 0 ? "pos" : "neg"}`}>{pct(s.avg_since_pct, 2)}</div>
          <div className="m">live price vs breakout close</div></div>
        <div className="panel kpi"><div className="lbl">BACKTEST</div><div className="v num neg">No edge</div>
          <div className="m">−1.5% vs its universe over 12w</div></div>
      </div>

      <section className="panel" style={{ marginBottom: 16 }}>
        <div className="tbl-h">
          <h3 style={{ margin: 0, fontSize: 14.5, fontWeight: 600 }}>VCP / Stage-2 weekly breakouts</h3>
          <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
            <label className="check" style={{ gap: 5 }}>
              <input type="checkbox" checked={onlyTrue} onChange={(e) => setOnlyTrue(e.target.checked)} /> true VCP only</label>
            <select value={data.week_ending} onChange={(e) => setWeek(e.target.value)}>
              {data.available_weeks.map((w) => <option key={w} value={w}>{w}</option>)}
            </select>
            <button className="btn" onClick={load}>Refresh</button>
          </div>
        </div>
        <div className="msg" style={{ paddingTop: 0, fontWeight: 400, color: "var(--muted)" }}>{data.verdict}</div>
        {rows.length === 0 ? <div className="empty">No breakouts this week — the screen correctly goes empty when nothing is making new highs.</div> : (
          <div style={{ overflowX: "auto" }}>
            <table className="num">
              <thead><tr>
                <th className="l">Stock</th><th className="l">Pattern</th><th>Breakout</th><th>Now</th><th>Since</th>
                <th title="Base high = the breakout level">Pivot</th><th title="Close above the pivot at breakout">Ext</th>
                <th>Base depth</th><th>Vol ×</th><th title="10-day true range vs prior; below 1 = contracting">TR contr</th><th>₹ cr/wk</th>
              </tr></thead>
              <tbody>
                {rows.map((b) => (
                  <tr key={b.symbol}>
                    <td className="l"><div className="s">{b.symbol}{b.near_results && <span className="badge us" title="Breakout within ±1 week of a results date: likely earnings-driven">EARN</span>}</div></td>
                    <td className="l">
                      {b.true_vcp ? <span className="chk on" title={`pullbacks ${b.pullbacks ?? "—"}`}>True VCP</span>
                        : <span className="chk warn" title={`pullbacks ${b.pullbacks ?? "—"}`}>Loose base</span>}
                      {b.pullbacks && <div className="i">{b.pullbacks}</div>}
                    </td>
                    <td>{rs(b.breakout_close)}</td>
                    <td>{b.stale ? "—" : rs(b.current_price)}</td>
                    <td className={b.since_pct >= 0 ? "pos" : "neg"}>{pct(b.since_pct, 2)}</td>
                    <td>{rs(b.base_high)}</td>
                    <td>{pct(b.ext_above_pivot_pct)}</td>
                    <td>{b.base_depth_pct == null ? "—" : `${b.base_depth_pct}%`}</td>
                    <td>{b.vol_mult ?? "—"}</td>
                    <td className={b.tr_contraction != null && b.tr_contraction < 1 ? "pos" : ""}>{b.tr_contraction ?? "—"}</td>
                    <td style={{ color: "var(--muted)" }}>{b.adtv ?? "—"}</td>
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
          Weekly screen from weekly_breakout_vcp.py: close above a rising 30-week SMA, volume ≥ 1.5× the 20-week average, close in the top 40% of the range, breaking a base of up to 35% depth.
          It was backtested and did <b>not</b> beat its own universe, so treat it as a watchlist to study with a chart, not a buy list.
        </div>
      </div>
    </div>
  );
}
