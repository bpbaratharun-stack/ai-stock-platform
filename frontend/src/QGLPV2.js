/**
 * QGLPV2 — the QGLP + BMV checklist: Quality, Growth, Longevity, Price, plus the
 * portfolio half (position cap and exit triggers) applied to the book.
 * The only fundamental screen in the dashboard. Shares the v2 design system.
 * Arithmetic only — sector structure, capital allocation and market share are
 * listed as manual checks because no data field can answer them.
 */
import React, { useState, useEffect, useCallback } from "react";
import axios from "axios";
import { Link } from "react-router-dom";
import { FONTS, PF2_CSS, usePfTheme } from "./PortfolioV2";
import Nav from "./Nav";
import API_BASE from "./apiBase";
const inr = (v) => "₹" + Math.round(v).toLocaleString("en-IN");
const n = (v, d = 1) => (v == null ? "—" : Number(v).toFixed(d));

export default function QGLPV2() {
  const [data, setData] = useState(null);
  const [err, setErr] = useState(null);
  const [minScore, setMinScore] = useState(3);
  const [tab, setTab] = useState("screen");
  const [theme, setTheme] = usePfTheme();

  useEffect(() => {
    const l = document.createElement("link"); l.rel = "stylesheet"; l.href = FONTS;
    document.head.appendChild(l); return () => { try { document.head.removeChild(l); } catch {} };
  }, []);

  const load = useCallback(() => {
    setData(null); setErr(null);
    axios.get(`${API_BASE}/qglp?top=80&min_score=${minScore}`)
      .then((r) => setData(r.data))
      .catch((e) => setErr(e?.response?.data?.detail ?? "Could not load the screen."));
  }, [minScore]);
  useEffect(() => { load(); }, [load]);

  const Gate = ({ ok, label, title }) => (
    <span className={`chk ${ok ? "on" : ""}`} title={title}>{label}</span>
  );

  const body = () => {
    if (err) return <div className="empty">{err}</div>;
    if (!data) return <div className="loading">Reading the fundamentals cache…</div>;
    const c = data.coverage, t = data.thresholds;
    const breached = (data.holdings ?? []).filter((h) => h.breaches.length);
    return (<>
      <div className="grid kpis">
        <div className="panel kpi"><div className="lbl">PASS ALL THREE</div>
          <div className="v num pos">{c.pass_all_three}</div><div className="m">Q, G and P</div></div>
        <div className="panel kpi"><div className="lbl">DATA COVERAGE</div>
          <div className={`v num ${c.pct_covered < 60 ? "neg" : ""}`}>{c.pct_covered}%</div>
          <div className="m">{c.with_data.toLocaleString("en-IN")} of {c.universe.toLocaleString("en-IN")} stocks</div></div>
        <div className="panel kpi"><div className="lbl">YOUR HOLDINGS CHECKED</div>
          <div className="v num">{(data.holdings ?? []).length}</div><div className="m">NSE positions</div></div>
        <div className="panel kpi"><div className="lbl">CHECKLIST BREACHES</div>
          <div className={`v num ${breached.length ? "neg" : "pos"}`}>{breached.length}</div>
          <div className="m">sizing or exit triggers</div></div>
      </div>

      {c.pct_covered < 90 && (
        <section className="panel alert" style={{ marginBottom: 16 }}>
          <div className="hd"><span className="dot" />Partial fundamentals</div>
          <div className="desc">{data.note}</div>
        </section>
      )}

      <section className="panel" style={{ marginBottom: 16 }}>
        <div className="tbl-h">
          <h3 style={{ margin: 0, fontSize: 14.5, fontWeight: 600 }}>
            {tab === "screen" ? "Candidates" : "Your holdings vs the checklist"}
          </h3>
          <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
            <div className="seg">
              {[["screen", "Screen"], ["book", "Your book"]].map(([k, lab]) => (
                <button key={k} className={tab === k ? "on" : ""} onClick={() => setTab(k)}>{lab}</button>
              ))}
            </div>
            {tab === "screen" && (
              <div className="seg">
                {[3, 2].map((v) => (
                  <button key={v} className={minScore === v ? "on" : ""} onClick={() => setMinScore(v)}>
                    {v === 3 ? "all 3" : "2 of 3"}
                  </button>
                ))}
              </div>
            )}
            <button className="btn" onClick={load}>Refresh</button>
          </div>
        </div>

        {tab === "screen" ? (
          <div style={{ overflowX: "auto" }}>
            <table className="num">
              <thead><tr>
                <th className="l">Stock</th><th className="l">Checklist</th>
                <th>ROE %</th><th>D/E</th><th>3y profit CAGR</th>
                <th>P/E</th><th>vs median</th><th>PEG</th><th className="l">Cheap by</th>
              </tr></thead>
              <tbody>
                {data.rows.map((r) => (
                  <tr key={r.symbol}>
                    <td className="l"><div className="stk">
                      <div className="s">{r.symbol}
                        {r.is_financial && <span className="badge fund" title="D/E and ROE thresholds do not suit lenders">FIN</span>}
                      </div>
                      <div className="i">{r.industry || r.sector || "—"}</div>
                    </div></td>
                    <td className="l"><div className="chks">
                      <Gate ok={r.q_pass} label="Q" title={`Quality: ROE > ${t.roe_min}% and D/E < ${t.de_max}`} />
                      <Gate ok={r.g_pass} label="G" title={`Growth: 3-year profit CAGR > ${t.cagr_min}%`} />
                      <Gate ok={r.p_pass} label="P" title={`Price: PEG < ${t.peg_max} or P/E at/below its median`} />
                      {r.flags.map((f) => <span key={f} className="chk warn" title="data quality flag">{f}</span>)}
                    </div></td>
                    <td className={r.q_pass ? "pos" : ""}>{n(r.roe)}</td>
                    <td>{n(r.de, 2)}</td>
                    <td className={r.g_pass ? "pos" : ""}>{r.cagr3 == null ? "—" : `${n(r.cagr3)}%`}</td>
                    <td>{n(r.pe)}</td>
                    <td style={{ color: "var(--muted)" }}>{n(r.median_pe)}</td>
                    <td>{n(r.peg, 2)}</td>
                    <td className="l" style={{ color: "var(--muted)" }}>{r.cheap_by || "—"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <div style={{ overflowX: "auto" }}>
            <table className="num">
              <thead><tr>
                <th className="l">Stock</th><th>Weight</th><th>Value</th>
                <th>ROE %</th><th>D/E</th><th>3y CAGR</th><th>P/E</th><th>PEG</th>
                <th className="l">Checklist breach</th>
              </tr></thead>
              <tbody>
                {(data.holdings ?? []).map((h) => (
                  <tr key={h.symbol} style={h.breaches.length ? { background: "var(--negbg)" } : undefined}>
                    <td className="l"><div className="s">{h.symbol}
                      {h.is_financial && <span className="badge fund" title="D/E and ROE thresholds do not suit lenders">FIN</span>}
                    </div></td>
                    <td className={h.weight_pct > t.max_weight ? "neg" : ""} style={{ fontWeight: 600 }}>{h.weight_pct}%</td>
                    <td>{inr(h.value_inr)}</td>
                    <td>{n(h.roe)}</td><td>{n(h.de, 2)}</td>
                    <td>{h.cagr3 == null ? "—" : `${n(h.cagr3)}%`}</td>
                    <td>{n(h.pe)}</td><td>{n(h.peg, 2)}</td>
                    <td className="l" style={{ color: h.breaches.length ? "var(--neg)" : "var(--faint)" }}>
                      {!h.has_data ? "no fundamentals cached"
                        : h.breaches.length ? h.breaches.join(" · ")
                        : (h.flags ?? []).length
                          ? <span title="The PEG trigger is not applied to a PEG built on numbers like these. ROE is still checked.">
                              {(h.flags ?? []).join(" · ")} — PEG not judged
                            </span>
                          : "within the rules"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      <section className="panel" style={{ marginBottom: 16 }}>
        <div className="cardh"><h3>The screen cannot check these — you have to</h3></div>
        <div className="cardb">
          {data.manual_checks.map((m, i) => (
            <div key={i} className="secw" style={{ cursor: "default" }}>
              <span className="nm" style={{ fontWeight: 400 }}>{m}</span>
            </div>
          ))}
          <div className="risknote" style={{ marginTop: 10 }}>
            A stock showing Q+G+P has cleared the arithmetic, not the business case.
          </div>
        </div>
      </section>
    </>);
  };

  return (
    <div className="pf" data-pf-theme={theme}>
      <style>{PF2_CSS}</style>
      <style>{`
        .pf .secw{display:block;width:100%;text-align:left;background:transparent;border:0;
          border-bottom:1px solid var(--line2);padding:9px 4px;font:inherit}
        .pf .secw:last-of-type{border-bottom:0}
        .pf .secw .nm{font-size:13px;color:var(--ink)}
      `}</style>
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
          Q = ROE &gt; 18% and Debt/Equity &lt; 0.5 · G = 3-year profit CAGR &gt; 15% · P = PEG &lt; 1.5 or P/E at/below its own median.
          Exit triggers: PEG above 3, or ROE below 14% (standing in for ROIC, which no feed provides). Position cap 10%.<br />
          Growth off a near-zero base and one-off earnings are flagged and excluded rather than ranked top.
          Banks and insurers are marked FIN — debt/equity and ROE thresholds are not meaningful for lenders.
          Fundamentals via yfinance, cached. Descriptive, not advice.
        </div>
      </div>
    </div>
  );
}
