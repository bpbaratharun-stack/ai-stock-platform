/**
 * SwingSetupsV2 — the two-week live forward test of two backtested swing setups
 * (swing_setups_live.py via /swing-setups): the moving-average pullback and the
 * Fibonacci retracement. Shows today's signals and the mechanical forward book
 * (every signal since the start date, traded on the daily bars with the
 * backtest's own stop / target / time-stop rules), next to the backtest numbers
 * it is being checked against. Shares the v2 design (PF2_CSS). Not advice.
 */
import React, { useState, useEffect, useCallback } from "react";
import axios from "axios";
import { Link } from "react-router-dom";
import Nav from "./Nav";
import { FONTS, PF2_CSS, usePfTheme } from "./PortfolioV2";

const API_BASE = import.meta.env.VITE_API_BASE ?? "http://127.0.0.1:8000";
const pct = (v, d = 2) => (v == null ? "—" : `${v >= 0 ? "+" : ""}${Number(v).toFixed(d)}%`);
const rs = (v) => (v == null ? "—" : `₹${v}`);
const cls = (v) => (v == null ? "" : v >= 0 ? "pos" : "neg");
const STATUS = {
  target: ["Target", "nse"], partial: ["T1 + breakeven", "nse"], stop: ["Stopped", "us"],
  time: ["Time stop", "us"], open: ["Open", "nse"], pending: ["Buy next open", "nse"],
  cancelled: ["Gapped, skipped", "us"],
};

export default function SwingSetupsV2({ setup = "pullback" }) {
  const isFib = setup === "fib";
  const [data, setData] = useState(null);
  const [err, setErr] = useState(null);
  const [msg, setMsg] = useState(null);
  const [size, setSize] = useState("50000");
  const [busy, setBusy] = useState(null);
  const [theme, setTheme] = usePfTheme();

  useEffect(() => {
    const l = document.createElement("link"); l.rel = "stylesheet"; l.href = FONTS;
    document.head.appendChild(l); return () => { try { document.head.removeChild(l); } catch {} };
  }, []);

  const load = useCallback(() => {
    setData(null); setErr(null);
    axios.get(`${API_BASE}/swing-setups?setup=${setup}`)
      .then((r) => setData(r.data))
      .catch((e) => setErr(e?.response?.data?.detail ?? "Could not load the forward test."));
  }, [setup]);
  useEffect(() => { load(); }, [load]);

  // Your own paper trades from this tab (separate from the automatic forward test).
  const [book, setBook] = useState(null);
  const loadBook = useCallback(() => {
    axios.get(`${API_BASE}/paper?strategy=swing_${setup}`).then((r) => setBook(r.data))
      .catch(() => setBook({ trades: [], summary: null, failed: true }));
  }, [setup]);
  useEffect(() => { loadBook(); }, [loadBook]);
  const closeTrade = async (t) => {
    setBusy(t.id);
    try { await axios.post(`${API_BASE}/paper/${t.id}/close`, {}); loadBook(); }
    catch (e) { setMsg({ err: true, text: e?.response?.data?.detail ?? "Could not close the paper trade." }); }
    finally { setBusy(null); }
  };
  const delTrade = async (t) => {
    setBusy(t.id);
    try { await axios.delete(`${API_BASE}/paper/${t.id}`); loadBook(); }
    catch (e) { setMsg({ err: true, text: e?.response?.data?.detail ?? "Could not delete the paper trade." }); }
    finally { setBusy(null); }
  };
  const held = new Set((book?.trades ?? []).filter((t) => t.status === "open").map((t) => t.symbol));

  const paperBuy = async (c) => {
    setBusy(c.symbol); setMsg(null);
    try {
      await axios.post(`${API_BASE}/paper`, {
        symbol: c.symbol, exchange: "NSE", notional_inr: Number(size),
        target: c.target1, stop: c.stop, strategy: `swing_${setup}`, trigger: data?.name ?? setup,
      });
      setMsg({ err: false, text: `Paper bought ${c.symbol}: ${rs(size)} at the live price, stop ${rs(c.stop)}, target ${rs(c.target1)}. See "Your paper trades" below.` });
      loadBook();
    } catch (e) { setMsg({ err: true, text: e?.response?.data?.detail ?? "Could not open paper trade." }); }
    finally { setBusy(null); }
  };

  const body = () => {
    if (err) return <div className="empty">{err}</div>;
    if (!data) return <div className="loading">Scanning the panel… (first load takes a few seconds)</div>;
    const f = data.forward, s = f.summary, bt = data.backtest;
    return (<>
      <div className="grid kpis">
        <div className="panel kpi"><div className="lbl">FORWARD SIGNALS</div><div className="v num">{s.n_signals}</div>
          <div className="m">{s.n_open} open · {s.n_pending} buy next open · {s.n_closed} closed</div></div>
        <div className="panel kpi"><div className="lbl">CLOSED: WIN RATE</div><div className="v num">{s.win_rate != null ? `${s.win_rate}%` : "—"}</div>
          <div className="m">backtest {bt.win}%</div></div>
        <div className="panel kpi"><div className="lbl">CLOSED: AVG R</div><div className={`v num ${cls(s.avg_r)}`}>{s.avg_r != null ? `${s.avg_r}R` : "—"}</div>
          <div className="m">net {pct(s.avg_net_pct)} / trade · backtest {pct(bt.net_pct)}</div></div>
        <div className="panel kpi"><div className="lbl">OPEN TRADES NOW</div><div className={`v num ${cls(s.open_mark_pct)}`}>{pct(s.open_mark_pct)}</div>
          <div className="m">avg vs entry, at the last close</div></div>
      </div>

      <section className="panel" style={{ marginBottom: 16 }}>
        <div className="tbl-h">
          <h3 style={{ margin: 0, fontSize: 14.5, fontWeight: 600 }}>Today's signals: buy at the next open</h3>
          <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
            <label className="check" style={{ gap: 5 }}>size ₹
              <input value={size} onChange={(e) => setSize(e.target.value)} style={{ width: 90 }} inputMode="numeric" /></label>
            <button className="btn" onClick={load}>Rescan</button>
          </div>
        </div>
        <div className="msg" style={{ paddingTop: 0, fontWeight: 400, color: "var(--muted)" }}>
          Data as of {data.as_of}. Signals fire on the daily close, so run refresh_data.bat after the market closes to see the day's setups.
        </div>
        {msg && <div className="msg" style={{ color: msg.err ? "var(--neg)" : "var(--pos)" }}>{msg.text}</div>}
        {data.today.length === 0 ? <div className="empty">No {data.name.toLowerCase()} signals on {data.as_of}.</div> : (
          <div style={{ overflowX: "auto" }}>
            <table className="num">
              <thead><tr>
                <th className="l">Stock</th><th>Close</th><th>Stop</th><th>Risk</th>
                <th>{isFib ? "T1 (swing high)" : "Target"}</th>{isFib && <th>T2 (1.272)</th>}<th>To T1</th><th>R:R</th>
                {isFib ? <th title="50-EMA inside the 38.2-61.8% zone">Confluence</th> : <th>Vol ×</th>}<th>RSI</th><th></th>
              </tr></thead>
              <tbody>
                {data.today.map((c) => (
                  <tr key={c.symbol}>
                    <td className="l"><div className="stk"><div className="s">{c.symbol}</div><div className="i">{c.sector || "—"}</div></div></td>
                    <td>{rs(c.close)}</td>
                    <td style={{ color: "var(--neg)" }}>{rs(c.stop)}</td>
                    <td>{c.risk_pct}%</td>
                    <td>{rs(c.target1)}</td>
                    {isFib && <td>{rs(c.target2)}</td>}
                    <td className="pos">{pct(c.reward1_pct, 1)}</td>
                    <td>{c.rr1}</td>
                    {isFib ? <td>{c.confluence ? <span className="chk on">50-EMA</span> : "—"}</td> : <td>{c.vol_ratio ?? "—"}</td>}
                    <td>{c.rsi ?? "—"}</td>
                    <td>{held.has(c.symbol) ? <span className="badge nse">In paper book</span>
                      : <button className="btn primary" disabled={busy === c.symbol} onClick={() => paperBuy(c)}>{busy === c.symbol ? "…" : "Paper buy"}</button>}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      <section className="panel" style={{ marginBottom: 16 }}>
        <div className="tbl-h">
          <h3 style={{ margin: 0, fontSize: 14.5, fontWeight: 600 }}>Your paper trades</h3>
          <span className="eyebrow">{book?.summary ? `${book.summary.n_open} open · ${book.summary.n_closed} closed${book.summary.avg_r != null ? ` · avg ${book.summary.avg_r}R` : ""}` : ""}</span>
        </div>
        {!book ? <div className="loading">Loading paper trades…</div>
          : book.failed ? <div className="empty">Could not load your paper trades.</div>
          : book.trades.length === 0 ? <div className="empty">No paper trades yet. Use "Paper buy" on a signal above. Close them yourself when the stop or target is hit.</div> : (
          <div style={{ overflowX: "auto" }}>
            <table className="num">
              <thead><tr><th className="l">Stock</th><th className="l">Status</th><th>Bought</th><th>Entry</th><th>Now / exit</th><th>Stop</th><th>Target</th><th>P&amp;L</th><th>R</th><th></th></tr></thead>
              <tbody>
                {book.trades.map((t) => (
                  <tr key={t.id}>
                    <td className="l"><div className="s">{t.symbol}{t.hit_target && <span className="badge nse">TARGET HIT</span>}{t.hit_stop && <span className="badge us">STOP HIT</span>}</div></td>
                    <td className="l"><span className={`badge ${t.status === "open" ? "nse" : t.outcome === "win" ? "nse" : "us"}`}>{t.status === "open" ? "Open" : t.outcome}</span></td>
                    <td>{t.date}</td>
                    <td>{rs(t.entry_price)}</td>
                    <td>{rs(t.status === "open" ? t.mark : t.exit_price)}{t.status === "open" && t.stale && <div className="i">no live price</div>}</td>
                    <td style={{ color: "var(--neg)" }}>{rs(t.stop)}</td>
                    <td>{rs(t.target)}</td>
                    <td className={cls(t.pnl_inr)}>{t.pnl_inr >= 0 ? "+" : "−"}₹{Math.abs(Math.round(t.pnl_inr)).toLocaleString("en-IN")}<div className={`i ${cls(t.pnl_pct)}`}>{pct(t.pnl_pct)}</div></td>
                    <td className={cls(t.r_multiple)}>{t.r_multiple != null ? `${t.r_multiple}R` : "—"}</td>
                    <td>{t.status === "open"
                      ? <button className="btn" disabled={busy === t.id} onClick={() => closeTrade(t)}>Close</button>
                      : <button className="del" title="Delete" disabled={busy === t.id} onClick={() => delTrade(t)}>✕</button>}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      <section className="panel" style={{ marginBottom: 16 }}>
        <div className="tbl-h">
          <h3 style={{ margin: 0, fontSize: 14.5, fontWeight: 600 }}>Forward test: signals {f.start} to {f.end}</h3>
        </div>
        <div className="msg" style={{ paddingTop: 0, fontWeight: 400, color: "var(--muted)" }}>
          Every signal is taken automatically, with no picking: buy at the next open, the stop and target fill intraday (stop first if both are hit the same day), out after {f.max_hold} sessions, {f.cost_pct}% costs per trade. One trade per stock at a time.
          Signals are frozen the day they are first seen.
        </div>
        {f.trades.length === 0 ? <div className="empty">No signals yet. The test starts on {f.start}.</div> : (
          <div style={{ overflowX: "auto" }}>
            <table className="num">
              <thead><tr>
                <th className="l">Stock</th><th className="l">Status</th><th>Signal</th><th>Entry</th><th>Stop</th>
                <th>{isFib ? "T1 / T2" : "Target"}</th><th>Exit / now</th><th>Return</th><th>R</th><th>Days</th>
              </tr></thead>
              <tbody>
                {f.trades.map((t) => {
                  const [lab, b] = STATUS[t.status] ?? [t.status, "nse"];
                  const nowPct = t.live_pct ?? t.mark_pct;
                  return (
                    <tr key={`${t.symbol}-${t.signal_date}`}>
                      <td className="l"><div className="s">{t.symbol}{isFib && t.confluence && <span className="badge nse" title="50-EMA inside the zone">EMA</span>}</div></td>
                      <td className="l"><span className={`badge ${b}`}>{lab}</span>
                        {t.status === "open" && t.banked_frac > 0 && <div className="i">half banked, stop at entry</div>}</td>
                      <td>{t.signal_date}</td>
                      <td>{t.entry != null ? <>{rs(t.entry)}<div className="i">{t.entry_date}</div></> : "—"}</td>
                      <td style={{ color: "var(--neg)" }}>{rs(t.stop_now ?? t.stop)}</td>
                      <td>{rs(t.target1)}{isFib && t.target2 ? <div className="i">{rs(t.target2)}</div> : null}</td>
                      <td>{t.exit != null ? <>{rs(t.exit)}<div className="i">{t.exit_date}</div></>
                        : t.live != null ? <>{rs(t.live)}<div className="i">live</div></>
                        : t.last_close != null ? <>{rs(t.last_close)}<div className="i">last close</div></> : "—"}</td>
                      <td className={cls(t.net_pct ?? nowPct)}>{t.net_pct != null ? pct(t.net_pct) : nowPct != null ? pct(nowPct) : "—"}
                        {t.net_pct != null && <div className="i">net</div>}</td>
                      <td className={cls(t.r)}>{t.r != null ? `${t.r}R` : "—"}</td>
                      <td>{t.days ?? "—"}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>

      <section className="panel" style={{ marginBottom: 16 }}>
        <div className="tbl-h"><h3 style={{ margin: 0, fontSize: 14.5, fontWeight: 600 }}>The rule, and what the backtest said</h3></div>
        <pre style={{ margin: "0 16px 12px", whiteSpace: "pre-wrap", fontSize: 12.5, color: "var(--muted)" }}>{data.rules.join("\n")}</pre>
        <div className="msg" style={{ paddingTop: 0, fontWeight: 400 }}>
          Backtest, 2022 to 2026 on NSE: {bt.trades.toLocaleString("en-IN")} trades, {bt.win}% winners, {pct(bt.net_pct)} per trade after costs,
          {" "}{pct(bt.edge)} against the average liquid stock over the same days, held {bt.days} days on average. Verdict: <b>{bt.verdict}</b>.
          Two weeks is a small sample, so read this test as a check that the live signals behave like the backtest, not as proof either way.
        </div>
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
          {data?.name ?? "Swing setup"}: live forward test from swing_setups_live.py, using the same rules as swing_setups_backtest.py. A mechanical test, not advice.
        </div>
      </div>
    </div>
  );
}
