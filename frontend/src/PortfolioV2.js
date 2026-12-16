/**
 * PortfolioV2 — Snowball-inspired clean reskin of the portfolio view.
 * "Midnight" look: dark-default (light toggle), violet/cyan accent, Space Grotesk numerals.
 * Consumes the existing endpoints; the classic dark dashboard is untouched.
 */
import React, { useState, useEffect } from "react";
import axios from "axios";
import { Link } from "react-router-dom";

import Nav from "./Nav";
const API_BASE = import.meta.env.VITE_API_BASE ?? "http://127.0.0.1:8000";
export const FONTS = "https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700;800&family=Space+Grotesk:wght@500;600;700&display=swap";

// Theme shared by every v2 page: dark by default, remembered across tabs and reloads.
const THEME_KEY = "pfTheme";
export function usePfTheme() {
  const [theme, setThemeRaw] = useState(() => {
    try { return localStorage.getItem(THEME_KEY) || "dark"; } catch { return "dark"; }
  });
  const setTheme = (v) => setThemeRaw((prev) => {
    const next = typeof v === "function" ? v(prev) : v;
    try { localStorage.setItem(THEME_KEY, next); } catch {}
    return next;
  });
  return [theme, setTheme];
}

const SECTOR_COLORS = ["#7C6CF2", "#22B8D8", "#F2A93B", "#2BC48A", "#E2607A", "#5B8DEF",
  "#B57BE8", "#14A3A3", "#D9824A", "#8B95A7", "#4FB06D", "#C85FB0"];

// ---- tiny chart maths ------------------------------------------------------
function arc(cx, cy, r, rin, a1, a2) {
  const lg = a2 - a1 > Math.PI ? 1 : 0;
  const p = [cx + r * Math.cos(a1), cy + r * Math.sin(a1), cx + r * Math.cos(a2), cy + r * Math.sin(a2),
             cx + rin * Math.cos(a2), cy + rin * Math.sin(a2), cx + rin * Math.cos(a1), cy + rin * Math.sin(a1)];
  return `M${p[0]} ${p[1]}A${r} ${r} 0 ${lg} 1 ${p[2]} ${p[3]}L${p[4]} ${p[5]}A${rin} ${rin} 0 ${lg} 0 ${p[6]} ${p[7]}Z`;
}
function worst(row, side) {
  if (!row.length) return Infinity;
  const s = row.reduce((a, b) => a + b.area, 0);
  const mx = Math.max(...row.map((r) => r.area)), mn = Math.min(...row.map((r) => r.area));
  return Math.max((side * side * mx) / (s * s), (s * s) / (side * side * mn));
}
function squarify(items, W, H) {
  const data = items.filter((i) => i.value > 0).map((i) => ({ ...i }));
  const total = data.reduce((s, n) => s + n.value, 0) || 1;
  const scale = (W * H) / total;
  data.forEach((n) => { n.area = n.value * scale; });
  const out = [];
  let rect = { x: 0, y: 0, w: W, h: H }, i = 0;
  while (i < data.length) {
    let row = [data[i]]; i++;
    let side = Math.min(rect.w, rect.h);
    while (i < data.length && worst(row, side) >= worst([...row, data[i]], side)) { row.push(data[i]); i++; }
    const rowArea = row.reduce((s, n) => s + n.area, 0);
    if (rect.w >= rect.h) {
      const thick = rowArea / rect.h; let off = 0;
      row.forEach((n) => { const len = n.area / thick; out.push({ ...n, x: rect.x, y: rect.y + off, w: thick, h: len }); off += len; });
      rect = { x: rect.x + thick, y: rect.y, w: rect.w - thick, h: rect.h };
    } else {
      const thick = rowArea / rect.w; let off = 0;
      row.forEach((n) => { const len = n.area / thick; out.push({ ...n, x: rect.x + off, y: rect.y, w: len, h: thick }); off += len; });
      rect = { x: rect.x, y: rect.y + thick, w: rect.w, h: rect.h - thick };
    }
  }
  return out;
}
function linePts(vals, W, H, pad) {
  const mn = Math.min(...vals), mx = Math.max(...vals), rng = (mx - mn) || 1;
  const X = (idx) => pad.l + (idx / (vals.length - 1)) * (W - pad.l - pad.r);
  const Y = (v) => pad.t + (1 - (v - mn) / rng) * (H - pad.t - pad.b);
  const pts = vals.map((v, idx) => `${X(idx).toFixed(1)},${Y(v).toFixed(1)}`).join(" ");
  return { pts, X, Y, zero: mn < 0 && mx > 0 ? Y(0) : null, base: Y(mn < 0 ? 0 : mn) };
}

export const PF2_CSS = `
/* "Midnight" look (Dec 2026): dark by default, violet/cyan accent, Plus Jakarta Sans +
   Space Grotesk numerals, glass sticky header. Class names are unchanged from v2, so
   every page that uses PF2_CSS picks this up. Theme choice persists (usePfTheme). */
.pf{--bg:#F3F4F8;--panel:#FFFFFF;--panel2:#F7F8FB;--line:#E2E5EE;--line2:#ECEEF4;
  --ink:#121522;--muted:#5D6475;--faint:#979DAC;--brand:#5B4BE0;--brand2:#0EA5C6;--brandbg:#ECEAFD;
  --pos:#0E9F6E;--posbg:#E3F6EE;--neg:#E33B52;--negbg:#FDE9EC;--warn:#B7791F;--warnbg:#FBF0DC;
  --glow:rgba(91,75,224,.10);--glow2:rgba(14,165,198,.08);
  --sh:0 1px 2px rgba(18,21,34,.04),0 10px 30px rgba(18,21,34,.06);
  --ser:"Space Grotesk","Plus Jakarta Sans",system-ui,sans-serif;--sans:"Plus Jakarta Sans",system-ui,sans-serif;
  background-color:var(--bg);color:var(--ink);font-family:var(--sans);min-height:100vh;font-size:14px;line-height:1.5;
  background-image:radial-gradient(1100px 520px at 8% -12%,var(--glow),transparent 62%),radial-gradient(900px 460px at 100% -8%,var(--glow2),transparent 60%);
  background-attachment:fixed;-webkit-font-smoothing:antialiased}
.pf[data-pf-theme="dark"]{--bg:#090B10;--panel:#11141B;--panel2:#161A23;--line:#232937;--line2:#1B202B;
  --ink:#ECEFF6;--muted:#9299AB;--faint:#606879;--brand:#8F80FF;--brand2:#4CC9F0;--brandbg:rgba(143,128,255,.15);
  --pos:#2BD99F;--posbg:rgba(43,217,159,.12);--neg:#FF5D73;--negbg:rgba(255,93,115,.13);--warn:#FFB547;--warnbg:rgba(255,181,71,.13);
  --glow:rgba(143,128,255,.16);--glow2:rgba(76,201,240,.09);
  --sh:0 1px 0 rgba(255,255,255,.03) inset,0 12px 32px rgba(0,0,0,.35)}
.pf *{box-sizing:border-box}
.pf ::selection{background:var(--brandbg)}
.pf .wrap{max-width:1180px;margin:0 auto;padding:18px 24px 64px}
.pf .num{font-variant-numeric:tabular-nums}
.pf .pos{color:var(--pos)}.pf .neg{color:var(--neg)}
.pf .eyebrow{font-size:11px;letter-spacing:.1em;text-transform:uppercase;color:var(--faint);font-weight:700}
.pf .top{position:sticky;top:12px;z-index:30;display:flex;align-items:center;justify-content:space-between;gap:14px;margin-bottom:22px;flex-wrap:wrap;
  padding:9px 10px 9px 14px;border:1px solid var(--line);border-radius:16px;box-shadow:var(--sh);
  background:color-mix(in srgb,var(--panel) 74%,transparent);backdrop-filter:blur(14px) saturate(1.5);-webkit-backdrop-filter:blur(14px) saturate(1.5)}
.pf .brand{display:flex;align-items:center;gap:14px;flex-wrap:wrap;min-width:0}
.pf .brand::before{content:"";flex:none;width:30px;height:30px;border-radius:9px;
  background:conic-gradient(from 220deg,var(--brand),var(--brand2),var(--brand));
  box-shadow:0 0 0 1px color-mix(in srgb,var(--brand) 40%,transparent),0 6px 18px color-mix(in srgb,var(--brand) 40%,transparent);
  -webkit-mask:linear-gradient(#000 0 0);mask:linear-gradient(#000 0 0)}
.pf .brand h1{font-family:var(--ser);font-weight:700;font-size:18px;margin:0;letter-spacing:-.02em;white-space:nowrap}
.pf .brand .as{color:var(--muted);font-size:12.5px}
.pf .controls{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.pf .seg{display:inline-flex;background:var(--panel2);border:1px solid var(--line);border-radius:11px;padding:3px}
.pf .seg button{border:0;background:transparent;color:var(--muted);font:inherit;font-weight:600;font-size:12px;padding:5px 12px;border-radius:8px;cursor:pointer;transition:color .15s,background .15s}
.pf .seg button.on{background:var(--panel);color:var(--ink);box-shadow:0 1px 3px rgba(0,0,0,.12)}
.pf .icon{height:34px;min-width:34px;padding:0 11px;border-radius:10px;border:1px solid var(--line);background:var(--panel2);color:var(--muted);cursor:pointer;display:inline-grid;place-items:center;font:inherit;font-size:12.5px;font-weight:600;text-decoration:none;transition:color .15s,border-color .15s,background .15s}
.pf .icon:hover{color:var(--ink);border-color:color-mix(in srgb,var(--brand) 45%,var(--line))}
.pf .panel{background:var(--panel);border:1px solid var(--line);border-radius:18px;box-shadow:var(--sh);transition:border-color .2s}
.pf .panel:hover{border-color:color-mix(in srgb,var(--brand) 22%,var(--line))}
.pf .grid{display:grid;gap:16px}
.pf .hero{display:grid;grid-template-columns:1.05fr 1fr;gap:8px;padding:24px 26px;margin-bottom:16px;position:relative;overflow:hidden;
  background:linear-gradient(135deg,color-mix(in srgb,var(--brand) 13%,var(--panel)) 0%,var(--panel) 55%,color-mix(in srgb,var(--brand2) 8%,var(--panel)) 100%)}
.pf .hero .lbl{color:var(--muted);font-size:12px;font-weight:600;letter-spacing:.04em;text-transform:uppercase;margin-bottom:8px}
.pf .hero .big{font-family:var(--ser);font-weight:600;font-size:50px;line-height:1;letter-spacing:-.035em;font-variant-numeric:tabular-nums}
.pf .hero .ret{display:flex;align-items:center;gap:10px;margin-top:14px;flex-wrap:wrap}
.pf .pill{display:inline-flex;align-items:center;gap:6px;font-weight:700;font-size:12.5px;padding:4px 10px;border-radius:999px}
.pf .pill.up{background:var(--posbg);color:var(--pos)}.pf .pill.down{background:var(--negbg);color:var(--neg)}
.pf .hero .sub{color:var(--muted);font-size:12.5px;margin-top:16px;display:flex;gap:20px;flex-wrap:wrap}
.pf .hero .sub b{color:var(--ink);font-weight:700}
.pf .chartwrap{align-self:stretch;display:flex;flex-direction:column;justify-content:flex-end;min-width:0}
.pf .legend{display:flex;gap:16px;justify-content:flex-end;font-size:11.5px;color:var(--muted);margin-bottom:4px}
.pf .legend i{display:inline-block;width:9px;height:9px;border-radius:3px;margin-right:6px}
.pf .kpis{grid-template-columns:repeat(4,1fr);margin-bottom:16px}
.pf .kpi{padding:16px 18px;position:relative;overflow:hidden}
.pf .kpi::before{content:"";position:absolute;left:18px;right:18px;top:0;height:2px;border-radius:0 0 2px 2px;background:linear-gradient(90deg,var(--brand),var(--brand2));opacity:.55}
.pf .kpi .lbl{color:var(--muted);font-size:11px;font-weight:700;letter-spacing:.05em;text-transform:uppercase}
.pf .kpi .v{font-family:var(--ser);font-size:24px;font-weight:600;margin-top:8px;letter-spacing:-.02em;font-variant-numeric:tabular-nums}
.pf .kpi .m{font-size:12px;color:var(--muted);margin-top:4px}
.pf .alert{display:flex;align-items:center;gap:16px;flex-wrap:wrap;padding:14px 18px;margin-bottom:16px;border-color:color-mix(in srgb,var(--neg) 34%,var(--line));background:linear-gradient(90deg,var(--negbg),var(--panel) 45%)}
.pf .alert .hd{display:flex;align-items:center;gap:9px;font-weight:700;color:var(--neg)}
.pf .alert .dot{width:8px;height:8px;border-radius:50%;background:var(--neg);box-shadow:0 0 0 4px var(--negbg)}
.pf .alert .desc{color:var(--muted);font-size:13px}
.pf .chips{display:flex;gap:6px;flex-wrap:wrap;margin-left:auto}
.pf .chip{font-size:11.5px;font-weight:700;padding:3px 9px;border-radius:8px;background:var(--negbg);color:var(--neg)}
.pf .chip.more{background:var(--panel2);color:var(--muted)}
.pf .two{grid-template-columns:1fr 1fr;margin-bottom:16px}
.pf .cardh{display:flex;align-items:center;justify-content:space-between;padding:16px 20px 12px}
.pf .cardh h3,.pf .tbl-h h3{margin:0;font-family:var(--ser);font-size:15px;font-weight:600;letter-spacing:-.01em}
.pf .cardb{padding:4px 20px 20px}
.pf .alloc{display:grid;grid-template-columns:150px 1fr;gap:18px;align-items:center}
.pf .donutc{position:relative;display:grid;place-items:center}
.pf .donutc .ctr{position:absolute;text-align:center}
.pf .donutc .ctr .n{font-family:var(--ser);font-size:22px;font-weight:600;line-height:1}
.pf .donutc .ctr .t{font-size:10.5px;color:var(--muted);margin-top:2px}
.pf .seclist{display:flex;flex-direction:column;gap:9px}
.pf .secrow{display:grid;grid-template-columns:10px 1fr auto;gap:9px;align-items:center;font-size:12.5px}
.pf .secrow i{width:9px;height:9px;border-radius:3px}
.pf .secrow .pc{color:var(--muted);font-weight:600}
.pf .mvlist{display:flex;flex-direction:column}
.pf .mvrow{display:grid;grid-template-columns:1fr auto auto;gap:14px;align-items:center;padding:9px 0;border-bottom:1px solid var(--line2)}
.pf .mvrow:last-child{border-bottom:0}
.pf .mvrow .mvs{font-weight:600;font-size:13px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.pf .mvrow .mvp{font-weight:700;font-size:12.5px;min-width:64px;text-align:right}
.pf .mvrow .mvv{font-weight:600;font-size:13px;min-width:88px;text-align:right}
.pf .risk{display:grid;grid-template-columns:repeat(3,1fr);gap:14px;margin-top:6px}
.pf .risk .k{font-size:11px;color:var(--muted);font-weight:700;text-transform:uppercase;letter-spacing:.04em}
.pf .risk .val{font-family:var(--ser);font-size:20px;font-weight:600;margin-top:4px}
.pf .risknote{font-size:11.5px;color:var(--faint);margin-top:14px}
.pf .tm rect{stroke:var(--panel);stroke-width:1.5;cursor:default}
.pf .tm text{fill:#fff;font-weight:600}
.pf .tbl-h{display:flex;align-items:center;justify-content:space-between;padding:16px 20px 8px}
.pf table{width:100%;border-collapse:collapse}
.pf th{font-size:10.5px;text-transform:uppercase;letter-spacing:.07em;color:var(--faint);font-weight:700;text-align:right;padding:10px 14px;border-bottom:1px solid var(--line);background:var(--panel2)}
.pf th.l{text-align:left}
.pf td{padding:12px 14px;border-bottom:1px solid var(--line2);text-align:right;font-size:13px;font-variant-numeric:tabular-nums}
.pf tbody tr{transition:background .12s}
.pf tbody tr:hover td{background:color-mix(in srgb,var(--brand) 5%,transparent)}
.pf tr:last-child td{border-bottom:0}.pf td.l{text-align:left}
.pf .stk .s{font-weight:700;display:flex;align-items:center;gap:7px}
.pf .stk .i{font-size:11px;color:var(--muted)}
.pf .wcell{display:flex;align-items:center;gap:9px;justify-content:flex-end}
.pf .wbar{width:52px;height:6px;border-radius:4px;background:var(--line);overflow:hidden}
.pf .wbar span{display:block;height:100%;background:linear-gradient(90deg,var(--brand),var(--brand2));border-radius:4px}
.pf .dma{font-size:9.5px;font-weight:700;padding:1px 6px;border-radius:5px;background:var(--negbg);color:var(--neg)}
.pf .dma.f{background:var(--warnbg);color:var(--warn)}
.pf .foot{color:var(--faint);font-size:11.5px;margin-top:22px;text-align:center;line-height:1.7;max-width:820px;margin-left:auto;margin-right:auto}
.pf .loading{padding:80px;text-align:center;color:var(--muted)}
.pf .nav{display:flex;gap:2px;flex-wrap:wrap;background:var(--panel2);border:1px solid var(--line);border-radius:12px;padding:3px}
.pf .nav a{text-decoration:none;color:var(--muted);font-weight:600;font-size:12.5px;padding:6px 12px;border-radius:9px;white-space:nowrap;transition:color .15s,background .15s}
.pf .nav a:hover{color:var(--ink)}
.pf .nav a.on{background:linear-gradient(135deg,var(--brand),color-mix(in srgb,var(--brand) 70%,var(--brand2)));color:#fff;box-shadow:0 4px 14px color-mix(in srgb,var(--brand) 38%,transparent)}
.pf .form{display:flex;gap:12px;flex-wrap:wrap;align-items:flex-end;padding:16px 20px}
.pf .field label{display:block;font-size:10px;color:var(--muted);font-weight:700;text-transform:uppercase;letter-spacing:.06em;margin-bottom:5px}
.pf input,.pf select{height:36px;padding:0 11px;border:1px solid var(--line);background:var(--panel2);color:var(--ink);border-radius:10px;font:inherit;font-size:13px}
.pf input:focus,.pf select:focus{outline:none;border-color:var(--brand);box-shadow:0 0 0 3px var(--brandbg)}
.pf .btn{height:36px;padding:0 16px;border-radius:10px;border:1px solid var(--line);background:var(--panel2);color:var(--ink);font:inherit;font-weight:600;font-size:13px;cursor:pointer;transition:filter .15s,border-color .15s}
.pf .btn:hover{border-color:color-mix(in srgb,var(--brand) 45%,var(--line))}
.pf .btn.primary{background:linear-gradient(135deg,var(--brand),color-mix(in srgb,var(--brand) 70%,var(--brand2)));border-color:transparent;color:#fff;box-shadow:0 4px 14px color-mix(in srgb,var(--brand) 30%,transparent)}
.pf .btn.primary:hover{filter:brightness(1.08)}
.pf .btn:disabled{opacity:.5;cursor:default}
.pf .check{display:inline-flex;align-items:center;gap:7px;font-size:12px;color:var(--muted);cursor:pointer}
.pf .empty{padding:52px;text-align:center;color:var(--muted)}
.pf .msg{font-size:12.5px;font-weight:600;padding:2px 20px 12px}
.pf .del{background:transparent;border:0;color:var(--faint);cursor:pointer;font-size:14px}
.pf .del:hover{color:var(--neg)}
.pf .badge{display:inline-flex;align-items:center;gap:5px;font-size:9.5px;font-weight:700;padding:2px 7px;border-radius:6px;text-transform:uppercase;letter-spacing:.04em}
.pf .badge.nse{background:var(--brandbg);color:var(--brand)}
.pf .badge.us{background:var(--warnbg);color:var(--warn)}
.pf .badge.fund{background:var(--panel2);color:var(--muted);border:1px solid var(--line)}
.pf .chk{display:inline-flex;align-items:center;font-size:9.5px;font-weight:700;padding:2px 6px;border-radius:6px;background:var(--panel2);color:var(--faint);border:1px solid var(--line);white-space:nowrap}
.pf .chk.on{background:var(--posbg);color:var(--pos);border-color:transparent}
.pf .chk.warn{background:var(--warnbg);color:var(--warn);border-color:transparent}
.pf .chks{display:flex;gap:4px;flex-wrap:wrap}
.pf .score{display:inline-grid;place-items:center;width:38px;height:38px;border-radius:11px;font-weight:700;font-size:15px;font-family:var(--ser)}
.pf .score.hi{background:var(--posbg);color:var(--pos)}.pf .score.mid{background:var(--warnbg);color:var(--warn)}.pf .score.lo{background:var(--panel2);color:var(--muted)}
.pf ::-webkit-scrollbar{height:10px;width:10px}.pf ::-webkit-scrollbar-thumb{background:var(--line);border-radius:8px;border:2px solid var(--panel)}
@media(max-width:820px){.pf .hero,.pf .two{grid-template-columns:1fr}.pf .kpis{grid-template-columns:repeat(2,1fr)}.pf .alloc{grid-template-columns:1fr}.pf .top{position:static}}
`;

// Passcode lock. Only a SHA-256 of the PIN is stored (crypto.subtle works on localhost,
// a secure context), under the same keys the classic portfolio view used — so a PIN set
// there still unlocks this page. Unlocking lasts for the browser session.
// It is a privacy screen for this browser, not server security: the API itself is
// unauthenticated and only reachable from this machine (127.0.0.1).
const PIN_KEY = "pfPinHash", UNLOCK_KEY = "pfUnlocked";
const safeGet = (store, k) => { try { return store.getItem(k); } catch { return null; } };
async function sha256(str) {
  const buf = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(str));
  return [...new Uint8Array(buf)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

export default function PortfolioV2() {
  const [data, setData] = useState(null);
  const [alloc, setAlloc] = useState(null);
  const [div, setDiv] = useState(null);
  const [hist, setHist] = useState(null);
  const [alerts, setAlerts] = useState(null);
  const [booked, setBooked] = useState(null);
  const [disp, setDisp] = useState("INR");
  const [theme, setTheme] = usePfTheme();
  const [showAllH, setShowAllH] = useState(false);
  const [query, setQuery] = useState("");
  // holdings editing
  const [showAdd, setShowAdd] = useState(false);
  const [form, setForm] = useState({ symbol: "", exchange: "NSE", qty: "", avg_price: "" });
  const [editKey, setEditKey] = useState(null);            // `${symbol}|${exchange}` being edited
  const [editVals, setEditVals] = useState({ qty: "", avg_price: "" });
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState(null);
  // passcode lock
  const [pinHash, setPinHash] = useState(() => safeGet(localStorage, PIN_KEY));
  const [unlocked, setUnlocked] = useState(() => !safeGet(localStorage, PIN_KEY) || safeGet(sessionStorage, UNLOCK_KEY) === "1");
  const [pin, setPin] = useState("");
  const [pin2, setPin2] = useState("");
  const [pinSetup, setPinSetup] = useState(false);
  const [lockMsg, setLockMsg] = useState(null);

  const doUnlock = async () => {
    if (pin && (await sha256(pin)) === pinHash) {
      try { sessionStorage.setItem(UNLOCK_KEY, "1"); } catch {}
      setUnlocked(true); setPin(""); setLockMsg(null);
    } else { setPin(""); setLockMsg("Wrong PIN."); }
  };
  const doSetup = async () => {
    if (!/^\d{4,8}$/.test(pin)) { setLockMsg("PIN must be 4–8 digits."); return; }
    if (pin !== pin2) { setLockMsg("The two PINs don't match."); return; }
    const h = await sha256(pin);
    try { localStorage.setItem(PIN_KEY, h); sessionStorage.setItem(UNLOCK_KEY, "1"); } catch {}
    setPinHash(h); setUnlocked(true); setPinSetup(false); setPin(""); setPin2("");
    setLockMsg("Lock enabled — this page will ask for the PIN in each new browser session.");
  };
  const lockNow = () => {
    try { sessionStorage.removeItem(UNLOCK_KEY); } catch {}
    // drop the loaded figures so nothing sensitive stays rendered behind the lock
    setData(null); setAlloc(null); setDiv(null); setHist(null); setAlerts(null); setBooked(null);
    setUnlocked(false); setPin(""); setLockMsg(null); setShowAdd(false); setEditKey(null);
  };
  const removeLock = () => {
    if (!window.confirm("Remove the portfolio PIN? Anyone using this browser will be able to see your holdings.")) return;
    try { localStorage.removeItem(PIN_KEY); sessionStorage.removeItem(UNLOCK_KEY); } catch {}
    setPinHash(null); setUnlocked(true); setLockMsg("Lock removed.");
  };

  useEffect(() => {
    const l = document.createElement("link"); l.rel = "stylesheet"; l.href = FONTS;
    document.head.appendChild(l); return () => { try { document.head.removeChild(l); } catch {} };
  }, []);
  const loadAll = React.useCallback(() => {
    const g = (u, set) => axios.get(`${API_BASE}${u}`).then((r) => set(r.data)).catch(() => {});
    g("/portfolio", setData); g("/allocation", setAlloc); g("/dividends", setDiv);
    g("/portfolio-history?months=6", setHist); g("/alerts?dma=50&confirm=2", setAlerts); g("/booked", setBooked);
  }, []);
  useEffect(() => { if (unlocked) loadAll(); }, [loadAll, unlocked]);   // nothing is fetched while locked

  const addShares = async (e) => {
    e?.preventDefault();
    const qty = parseFloat(form.qty), avg = parseFloat(form.avg_price);
    if (!form.symbol.trim() || !(qty > 0) || !(avg > 0)) { setMsg({ err: true, text: "Enter a symbol and positive quantity and average price." }); return; }
    setBusy(true); setMsg(null);
    try {
      const { data: res } = await axios.post(`${API_BASE}/portfolio/positions`, { symbol: form.symbol.trim(), exchange: form.exchange, qty, avg_price: avg });
      const added = (res.positions || []).find((p) => String(p.symbol).toUpperCase() === String(res.symbol).toUpperCase());
      setForm((f) => ({ symbol: "", exchange: f.exchange, qty: "", avg_price: "" }));
      setMsg({ err: false, text: `Added ${added?.name || res.symbol.replace(/\.NS$/, "")} to your portfolio.` });
      loadAll();
    } catch (err) { setMsg({ err: true, text: err?.response?.data?.detail ?? "Could not add the position." }); }
    finally { setBusy(false); }
  };

  const saveEdit = async (h) => {
    const qty = parseFloat(editVals.qty), avg = parseFloat(editVals.avg_price);
    if (!(qty > 0) || !(avg > 0)) { setMsg({ err: true, text: "Quantity and average price must be positive." }); return; }
    setBusy(true); setMsg(null);
    try {
      await axios.put(`${API_BASE}/portfolio/positions/${h.symbol}`, { qty, avg_price: avg, exchange: h.exchange });
      setEditKey(null);
      setMsg({ err: false, text: `Updated ${h.symbol}.` });
      loadAll();
    } catch (err) { setMsg({ err: true, text: err?.response?.data?.detail ?? "Could not update." }); }
    finally { setBusy(false); }
  };

  const removePos = async (h) => {
    if (!window.confirm(`Remove ${h.symbol} (${h.exchange}) from your portfolio? This deletes the position — booked history is unaffected.`)) return;
    setBusy(true); setMsg(null);
    try {
      await axios.delete(`${API_BASE}/portfolio/positions/${h.symbol}`, { params: { exchange: h.exchange } });
      setMsg({ err: false, text: `Removed ${h.symbol}.` });
      loadAll();
    } catch (err) { setMsg({ err: true, text: err?.response?.data?.detail ?? "Could not remove." }); }
    finally { setBusy(false); }
  };

  const fx = data?.fx?.rate ?? 1;
  const base = (inr) => disp === "INR"
    ? "₹" + Math.round(inr).toLocaleString("en-IN")
    : "$" + Math.round(inr / fx).toLocaleString("en-US");
  const signed = (inr) => (inr >= 0 ? "+" : "−") + base(Math.abs(inr));

  if (pinHash && !unlocked) {
    return (
      <div className="pf" data-pf-theme={theme}><style>{PF2_CSS}</style>
        <div className="wrap">
          {/* only Overview is locked — keep the menu so the other pages stay reachable */}
          <header className="top">
            <div className="brand">
              <h1>Portfolio</h1>
              <Nav />
            </div>
            <div className="controls">
              <button className="icon" onClick={() => setTheme((t) => (t === "dark" ? "light" : "dark"))} title="Toggle theme">{theme === "dark" ? "☀ Light" : "☾ Dark"}</button>
            </div>
          </header>
          <div className="panel" style={{ maxWidth: 360, margin: "50px auto 0", padding: "30px 28px", textAlign: "center" }}>
            <div style={{ fontSize: 30 }}>🔒</div>
            <h2 style={{ fontFamily: "var(--ser)", fontWeight: 500, margin: "8px 0 4px" }}>Portfolio locked</h2>
            <div style={{ color: "var(--muted)", fontSize: 13, marginBottom: 18 }}>Enter your PIN to view your holdings. The other pages in the menu stay open.</div>
            <input type="password" value={pin} autoFocus inputMode="numeric" placeholder="••••" maxLength={8}
              onChange={(e) => { setPin(e.target.value.replace(/\D/g, "")); setLockMsg(null); }}
              onKeyDown={(e) => e.key === "Enter" && doUnlock()}
              style={{ width: 170, textAlign: "center", letterSpacing: ".35em", fontSize: 18 }} />
            <div style={{ marginTop: 14 }}><button className="btn primary" onClick={doUnlock} disabled={!pin}>Unlock</button></div>
            {lockMsg && <div className="msg neg" style={{ padding: "12px 0 0" }}>{lockMsg}</div>}
            <div style={{ color: "var(--faint)", fontSize: 11, marginTop: 18 }}>Forgot it? Clearing this site's data in your browser removes the lock.</div>
          </div>
        </div>
      </div>
    );
  }
  if (!data?.summary) {
    return <div className="pf" data-pf-theme={theme}><style>{PF2_CSS}</style>
      <div className="wrap"><div className="loading">Loading your portfolio…</div></div></div>;
  }
  const s = data.summary;
  const realized = booked?.summary?.realized_inr ?? 0;
  const divInc = div?.summary?.annual_income_inr ?? 0;
  const totRet = s.pnl_inr + realized + divInc;
  const totRetPct = s.invested_inr ? (totRet / s.invested_inr) * 100 : 0;

  // charts data
  const curve = hist?.curve ?? [];
  const port = curve.map((p) => p.port_return_pct);
  const nifty = curve.map((p) => p.nifty_return_pct);
  const sectors = (alloc?.by_sector ?? []).map((x, i) => [x.name, x.pct, SECTOR_COLORS[i % SECTOR_COLORS.length]]);
  const tmData = (data.holdings ?? []).slice(0, 24).map((h) => ({ value: h.value_inr, sym: h.symbol, day: h.day_change_pct }));
  const alertBy = {}; (alerts?.below ?? []).forEach((a) => { alertBy[a.symbol] = a; });
  // the freshest price date in the book — rows older than this are flagged, so a
  // lagging feed is visible instead of silently showing an out-of-date LTP
  const freshest = (data.holdings ?? []).reduce((m, h) => (h.price_date && h.price_date > m ? h.price_date : m), "");
  const dayTag = (iso) => { const [, m, d] = iso.split("-"); return `${+d}/${+m}`; };

  // today's biggest rupee movers among current holdings
  const moving = (data.holdings ?? []).filter((h) => !h.stale && h.day_change_inr);
  const gainers = [...moving].filter((h) => h.day_change_inr > 0).sort((a, b) => b.day_change_inr - a.day_change_inr).slice(0, 5);
  const losers = [...moving].filter((h) => h.day_change_inr < 0).sort((a, b) => a.day_change_inr - b.day_change_inr).slice(0, 5);
  const moverLabel = (h) => (h.is_fund && h.name ? (h.name.length > 22 ? h.name.slice(0, 22) + "…" : h.name) : h.symbol);
  const moverList = (rows, empty) => (
    <div className="mvlist">
      {rows.length === 0 ? <div className="risknote">{empty}</div> : rows.map((h) => (
        <div className="mvrow" key={h.symbol + h.exchange} title={h.name || h.symbol}>
          <span className="mvs">{moverLabel(h)}</span>
          <span className={`mvp num ${h.day_change_pct >= 0 ? "pos" : "neg"}`}>{h.day_change_pct >= 0 ? "+" : ""}{h.day_change_pct}%</span>
          <span className={`mvv num ${h.day_change_inr >= 0 ? "pos" : "neg"}`}>{signed(h.day_change_inr)}</span>
        </div>
      ))}
    </div>
  );

  const dayColor = (d) => d >= 0
    ? `rgba(16,185,129,${Math.min(0.35 + Math.abs(d) / 6, 0.95)})`
    : `rgba(244,63,94,${Math.min(0.35 + Math.abs(d) / 6, 0.95)})`;

  const donut = () => {
    const cx = 75, cy = 75, r = 58, rin = 40, tot = sectors.reduce((a, b) => a + b[1], 0) || 1;
    let a = -Math.PI / 2;
    return sectors.map(([, pc, col], i) => {
      const a2 = a + (pc / tot) * 2 * Math.PI; const d = arc(cx, cy, r, rin, a, a2); a = a2;
      return <path key={i} d={d} fill={col} stroke="var(--panel)" strokeWidth="2" />;
    });
  };

  const Line = ({ w, h }) => {
    if (curve.length < 2) return <div className="risknote">building history…</div>;
    const P = linePts(port, w, h, { l: 6, r: 8, t: 10, b: 12 });
    const N = linePts(nifty, w, h, { l: 6, r: 8, t: 10, b: 12 });
    // share a common scale by concatenating both
    const all = [...port, ...nifty], mn = Math.min(...all), mx = Math.max(...all), rng = (mx - mn) || 1;
    const X = (i) => 6 + (i / (curve.length - 1)) * (w - 14);
    const Y = (v) => 10 + (1 - (v - mn) / rng) * (h - 22);
    const pp = port.map((v, i) => `${X(i).toFixed(1)},${Y(v).toFixed(1)}`).join(" ");
    const np = nifty.map((v, i) => `${X(i).toFixed(1)},${Y(v).toFixed(1)}`).join(" ");
    const zy = mn < 0 && mx > 0 ? Y(0) : null;
    return (
      <svg viewBox={`0 0 ${w} ${h}`} width="100%" height={h} preserveAspectRatio="none">
        {zy != null && <line x1="6" y1={zy} x2={w - 8} y2={zy} stroke="var(--line)" strokeDasharray="3 4" />}
        <polygon points={`6,${Y(mn < 0 ? 0 : mn)} ${pp} ${w - 8},${Y(mn < 0 ? 0 : mn)}`} fill="var(--brand)" opacity="0.1" />
        <polyline points={np} fill="none" stroke="var(--faint)" strokeWidth="1.5" opacity="0.85" strokeLinejoin="round" />
        <polyline points={pp} fill="none" stroke="var(--brand)" strokeWidth="2.4" strokeLinejoin="round" strokeLinecap="round" />
        <circle cx={X(port.length - 1)} cy={Y(port[port.length - 1])} r="3" fill="var(--brand)" />
      </svg>
    );
  };

  const c = alloc?.concentration;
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
            <div className="seg">
              {["INR", "USD"].map((x) => <button key={x} className={disp === x ? "on" : ""} onClick={() => setDisp(x)}>{x === "INR" ? "₹ INR" : "$ USD"}</button>)}
            </div>
            {pinHash
              ? <button className="icon" onClick={lockNow} title="Lock the portfolio now">🔒 Lock</button>
              : <button className="icon" onClick={() => { setPinSetup((v) => !v); setLockMsg(null); setPin(""); setPin2(""); }} title="Set a PIN to lock this page">🔒 Set PIN</button>}
            <button className="icon" onClick={() => setTheme((t) => (t === "dark" ? "light" : "dark"))} title="Toggle theme">{theme === "dark" ? "☀ Light" : "☾ Dark"}</button>
            <Link className="icon" to="/profile" title="Research terminal">Research</Link>
          </div>
        </header>
        {pinSetup && !pinHash && (
          <section className="panel" style={{ marginBottom: 16 }}>
            <form className="form" onSubmit={(e) => { e.preventDefault(); doSetup(); }}>
              <div className="field"><label>New PIN (4–8 digits)</label>
                <input type="password" value={pin} inputMode="numeric" maxLength={8} autoFocus
                  onChange={(e) => setPin(e.target.value.replace(/\D/g, ""))} style={{ width: 140, letterSpacing: ".25em" }} /></div>
              <div className="field"><label>Confirm PIN</label>
                <input type="password" value={pin2} inputMode="numeric" maxLength={8}
                  onChange={(e) => setPin2(e.target.value.replace(/\D/g, ""))} style={{ width: 140, letterSpacing: ".25em" }} /></div>
              <button className="btn primary" type="submit">Enable lock</button>
              <button className="btn" type="button" onClick={() => { setPinSetup(false); setPin(""); setPin2(""); setLockMsg(null); }}>Cancel</button>
            </form>
            {lockMsg && <div className="msg neg">{lockMsg}</div>}
          </section>
        )}
        {lockMsg && !pinSetup && <div className="msg pos" style={{ padding: "0 0 12px" }}>{lockMsg}</div>}

        <section className="panel hero">
          <div>
            <div className="lbl">Total value</div>
            <div className="big num">{base(s.value_inr)}</div>
            <div className="ret">
              <span className={`pill ${totRet >= 0 ? "up" : "down"}`}>{totRet >= 0 ? "▲" : "▼"} {signed(totRet)} · {totRetPct >= 0 ? "+" : ""}{totRetPct.toFixed(1)}%</span>
              <span className="num" style={{ color: "var(--muted)", fontSize: 12.5 }}>today <b className={s.day_change_inr >= 0 ? "pos" : "neg"}>{signed(s.day_change_inr)} ({s.day_change_pct >= 0 ? "+" : ""}{s.day_change_pct}%)</b></span>
            </div>
            <div className="sub num">
              <span>Invested <b>{base(s.invested_inr)}</b></span>
              <span>Unrealised <b className={s.pnl_inr >= 0 ? "pos" : "neg"}>{signed(s.pnl_inr)}</b></span>
              <span>Realised <b className={realized >= 0 ? "pos" : "neg"}>{signed(realized)}</b></span>
              <span>Dividends <b className="pos">{signed(divInc)}</b></span>
            </div>
          </div>
          <div className="chartwrap">
            <div className="legend"><span><i style={{ background: "var(--brand)" }} />Portfolio</span><span><i style={{ background: "var(--faint)" }} />Nifty 50</span></div>
            <Line w={520} h={150} />
          </div>
        </section>

        <section className="grid kpis">
          <div className="panel kpi"><div className="lbl">TOTAL RETURN</div><div className={`v num ${totRet >= 0 ? "pos" : "neg"}`}>{totRetPct >= 0 ? "+" : ""}{totRetPct.toFixed(1)}%</div><div className="m">unrealised + realised + dividends</div></div>
          <div className="panel kpi"><div className="lbl">EST. ANNUAL DIVIDEND</div><div className="v num">{base(divInc)}</div><div className="m">{div?.summary ? `${div.summary.portfolio_yield_pct}% yield · ${div.summary.n_payers} payers` : "…"}</div></div>
          <div className="panel kpi"><div className="lbl">RETURN vs NIFTY</div><div className={`v num ${(hist?.risk?.total_return_pct ?? 0) >= 0 ? "pos" : "neg"}`}>{hist?.risk ? `${hist.risk.total_return_pct >= 0 ? "+" : ""}${hist.risk.total_return_pct}%` : "…"}</div><div className="m">{hist?.risk ? `Nifty ${hist.risk.nifty_return_pct}% · β ${hist.risk.beta} · vol ${hist.risk.volatility_annual_pct}%` : ""}</div></div>
          <div className="panel kpi"><div className="lbl">DIVERSIFICATION</div><div className="v">{c ? c.hhi_label : "…"}</div><div className="m">{c ? `${c.n_holdings} holdings · top-5 ${c.top5_pct}% · HHI ${c.hhi}` : ""}</div></div>
        </section>

        {alerts?.summary?.n_confirmed > 0 && (
          <section className="panel alert">
            <div className="hd"><span className="dot" />50-DMA sell signals</div>
            <div className="desc num"><b style={{ color: "var(--ink)" }}>{alerts.summary.n_confirmed} confirmed</b> (2+ closes below) · {base(alerts.summary.value_confirmed_inr)} at risk</div>
            <div className="chips num">
              {alerts.below.filter((a) => a.confirmed).slice(0, 5).map((a) => <span key={a.symbol} className="chip">{a.symbol} {a.pct_from_dma}%</span>)}
              {alerts.summary.n_confirmed > 5 && <span className="chip more">+{alerts.summary.n_confirmed - 5} more</span>}
            </div>
          </section>
        )}

        {moving.length > 0 && (
          <section className="grid two">
            <div className="panel">
              <div className="cardh"><h3>Today's top gainers</h3><span className="eyebrow">by ₹ change</span></div>
              <div className="cardb">{moverList(gainers, "No holdings are up today.")}</div>
            </div>
            <div className="panel">
              <div className="cardh"><h3>Today's top losers</h3><span className="eyebrow">by ₹ change</span></div>
              <div className="cardb">{moverList(losers, "No holdings are down today.")}</div>
            </div>
          </section>
        )}

        <section className="grid two">
          <div className="panel">
            <div className="cardh"><h3>Allocation by sector</h3><span className="eyebrow">by market value</span></div>
            <div className="cardb">
              <div className="alloc">
                <div className="donutc">
                  <svg viewBox="0 0 150 150" width="150" height="150">{donut()}</svg>
                  <div className="ctr"><div className="n num">{c ? c.n_sectors : ""}</div><div className="t">sectors</div></div>
                </div>
                <div className="seclist">
                  {sectors.slice(0, 7).map(([nm, pc, col], i) => (
                    <div className="secrow" key={i}><i style={{ background: col }} /><span>{nm}</span><span className="pc num">{pc.toFixed(1)}%</span></div>
                  ))}
                </div>
              </div>
            </div>
          </div>
          <div className="panel">
            <div className="cardh"><h3>Performance &amp; risk</h3><span className="eyebrow num">{hist ? `${hist.start} → ${hist.end}` : ""}</span></div>
            <div className="cardb">
              <div className="risk">
                <div><div className="k">BETA vs NIFTY</div><div className="val num">{hist?.risk?.beta ?? "—"}</div></div>
                <div><div className="k">VOLATILITY (ANN.)</div><div className="val num">{hist?.risk ? hist.risk.volatility_annual_pct + "%" : "—"}</div></div>
                <div><div className="k">MAX DRAWDOWN</div><div className="val num neg">{hist?.risk ? hist.risk.max_drawdown_pct + "%" : "—"}</div></div>
              </div>
              <div style={{ marginTop: 14 }}><Line w={480} h={126} /></div>
              <div className="risknote">Current holdings valued at historical prices — a reconstruction, not your actual past positions.</div>
            </div>
          </div>
        </section>

        <section className="panel" style={{ marginBottom: 16 }}>
          <div className="cardh"><h3>Holdings map</h3><span className="eyebrow">box = weight · colour = today's move</span></div>
          <div className="cardb">
            <svg className="tm" viewBox="0 0 1000 320" width="100%" height="320" preserveAspectRatio="none">
              {squarify(tmData, 1000, 320).map((n, i) => {
                const big = n.w > 62 && n.h > 30;
                return (
                  <g key={i}>
                    <rect x={n.x} y={n.y} width={n.w} height={n.h} fill={dayColor(n.day)} rx="2" />
                    {big && <text x={n.x + 7} y={n.y + 18} fontSize="12">{n.sym}</text>}
                    {big && n.h > 46 && <text x={n.x + 7} y={n.y + 33} fontSize="10.5" opacity="0.9">{n.day >= 0 ? "+" : ""}{n.day}%</text>}
                  </g>
                );
              })}
            </svg>
          </div>
        </section>

        <section className="panel">
          <div className="tbl-h">
            <h3 style={{ margin: 0, fontSize: 14.5, fontWeight: 600 }}>Holdings</h3>
            <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
              <input value={query} onChange={(e) => setQuery(e.target.value)} placeholder="Search stock…" style={{ width: 150 }} />
              <span className="eyebrow">{s.n_holdings} positions · by value</span>
              <button className="btn primary" onClick={() => { setShowAdd((v) => !v); setMsg(null); }}>{showAdd ? "Close" : "+ Add shares"}</button>
            </div>
          </div>
          {showAdd && (() => {
            const isMF = form.exchange === "MF";
            const isFund = isMF || form.exchange === "USMF";
            return (
            <form className="form" onSubmit={addShares} style={{ borderBottom: "1px solid var(--line)" }}>
              <div className="field"><label>{isMF ? "AMFI code" : "Symbol"}</label>
                <input value={form.symbol} onChange={(e) => setForm((f) => ({ ...f, symbol: isMF ? e.target.value.replace(/\D/g, "") : e.target.value.toUpperCase() }))} placeholder={isMF ? "e.g. 120503" : "e.g. TMCV"} style={{ width: 130 }} inputMode={isMF ? "numeric" : "text"} />
              </div>
              <div className="field"><label>Type</label>
                <select value={form.exchange} onChange={(e) => setForm((f) => ({ ...f, exchange: e.target.value }))}>
                  <option value="NSE">NSE stock</option>
                  <option value="US">US stock</option>
                  <option value="MF">India fund</option>
                  <option value="USMF">US fund</option>
                </select>
              </div>
              <div className="field"><label>{isFund ? "Units" : "Quantity"}</label>
                <input value={form.qty} onChange={(e) => setForm((f) => ({ ...f, qty: e.target.value }))} placeholder="0" style={{ width: 90 }} inputMode="decimal" />
              </div>
              <div className="field"><label>{isFund ? "Avg NAV" : "Avg buy price"}</label>
                <input value={form.avg_price} onChange={(e) => setForm((f) => ({ ...f, avg_price: e.target.value }))} placeholder="0" style={{ width: 110 }} inputMode="decimal" />
              </div>
              <button className="btn primary" type="submit" disabled={busy}>{busy ? "Adding…" : "Add"}</button>
              <span className="eyebrow" style={{ textTransform: "none", letterSpacing: 0 }}>{isMF ? "Find a fund's AMFI scheme code at mfapi.in." : "Adding an existing holding averages into it."}</span>
            </form>
            );
          })()}
          {msg && <div className={`msg ${msg.err ? "neg" : "pos"}`}>{msg.text}</div>}
          <div style={{ overflowX: "auto" }}>
            <table className="num">
              <thead><tr><th className="l">Stock</th><th>Qty</th><th>Avg</th><th>LTP</th><th>Value</th><th>Weight</th><th>Day</th><th>P&amp;L</th><th>Div/yr</th><th></th></tr></thead>
              <tbody>
                {(() => {
                  const all = data.holdings ?? [];
                  const q = query.trim().toLowerCase();
                  const matched = q
                    ? all.filter((h) => h.symbol.toLowerCase().includes(q) || (h.name || "").toLowerCase().includes(q) || (alloc?.industries?.[h.symbol] || "").toLowerCase().includes(q))
                    : all;
                  const rows = q ? matched : (showAllH ? matched : matched.slice(0, 12));
                  if (rows.length === 0) {
                    return <tr><td className="l" colSpan={10} style={{ color: "var(--muted)", padding: "24px 14px" }}>No holdings match “{query}”.</td></tr>;
                  }
                  return rows.map((h) => {
                  const ind = alloc?.industries?.[h.symbol] || "—";
                  const wt = alloc?.total_value_inr ? (h.value_inr / alloc.total_value_inr) * 100 : 0;
                  const dv = div?.holdings?.find((x) => x.symbol === h.symbol);
                  const al = alertBy[h.symbol];
                  const key = `${h.symbol}|${h.exchange}`;
                  const cur = h.currency === "USD" ? "$" : "₹";
                  const primaryLabel = h.is_fund && h.name ? (h.name.length > 30 ? h.name.slice(0, 30) + "…" : h.name) : h.symbol;
                  const subLabel = h.is_fund ? (h.name ? `AMFI ${h.symbol}` : "Mutual fund") : ind;
                  if (editKey === key) {
                    return (
                      <tr key={key}>
                        <td className="l"><div className="stk"><div className="s">{h.symbol}<span className={`badge ${h.exchange === "US" ? "us" : "nse"}`}>{h.exchange}</span></div></div></td>
                        <td colSpan={8}>
                          <div className="wcell" style={{ justifyContent: "flex-start", gap: 12 }}>
                            <span className="field" style={{ display: "flex", alignItems: "center", gap: 6 }}><label style={{ margin: 0 }}>Qty</label>
                              <input value={editVals.qty} onChange={(e) => setEditVals((v) => ({ ...v, qty: e.target.value }))} style={{ width: 90 }} inputMode="decimal" /></span>
                            <span className="field" style={{ display: "flex", alignItems: "center", gap: 6 }}><label style={{ margin: 0 }}>Avg {cur}</label>
                              <input value={editVals.avg_price} onChange={(e) => setEditVals((v) => ({ ...v, avg_price: e.target.value }))} style={{ width: 100 }} inputMode="decimal" /></span>
                          </div>
                        </td>
                        <td><div className="wcell" style={{ gap: 6 }}>
                          <button className="btn primary" onClick={() => saveEdit(h)} disabled={busy}>Save</button>
                          <button className="btn" onClick={() => setEditKey(null)}>Cancel</button>
                        </div></td>
                      </tr>
                    );
                  }
                  return (
                    <tr key={key}>
                      <td className="l"><div className="stk"><div className="s" title={h.name || h.symbol}>{primaryLabel}{h.is_fund && <span className="badge fund">FUND</span>}{al?.confirmed && <span className={`dma${al.fresh ? " f" : ""}`}>▼50D</span>}</div><div className="i">{subLabel}</div></div></td>
                      <td>{h.qty}</td>
                      <td style={{ color: "var(--muted)" }}>{cur}{h.avg_price}</td>
                      <td title={h.stale
                        ? "No price available — showing your cost basis, so P&L reads flat."
                        : `${cur}${h.last_price} as of ${h.price_date || "unknown"}${h.price_source ? ` · from ${h.price_source === "bhavcopy" ? "NSE bhavcopy" : h.price_source}` : ""}`}>
                        {cur}{h.last_price}
                        {h.stale
                          ? <span className="dma" style={{ marginLeft: 5 }}>no price</span>
                          : (h.price_date && freshest && h.price_date < freshest
                              ? <span className="dma f" style={{ marginLeft: 5 }} title={`This feed has not updated since ${h.price_date}; the rest of the book is at ${freshest}.`}>{dayTag(h.price_date)}</span>
                              : null)}
                      </td>
                      <td>{base(h.value_inr)}</td>
                      <td><div className="wcell"><div className="wbar"><span style={{ width: `${Math.min(wt / (c?.largest?.pct || 10) * 100, 100)}%` }} /></div>{wt.toFixed(1)}%</div></td>
                      <td className={h.day_change_pct >= 0 ? "pos" : "neg"}>{h.day_change_pct >= 0 ? "+" : ""}{h.day_change_pct}%</td>
                      <td className={h.pnl_inr >= 0 ? "pos" : "neg"}>{signed(h.pnl_inr)}<div className={`i ${h.pnl_pct >= 0 ? "pos" : "neg"}`}>{h.pnl_pct >= 0 ? "+" : ""}{h.pnl_pct}%</div></td>
                      <td style={{ color: "var(--muted)" }} title={dv && dv.last_div_date ? `${dv.div_per_share_ttm}/share over 12 months · most recent ex-date ${dv.last_div_date} (${dv.days_since_div} days ago)` : ""}>{dv && dv.annual_income_inr > 0 ? <>{base(dv.annual_income_inr)}{dv.stale && <span className="dma f" style={{ marginLeft: 5 }} title={`No declaration in the past 12 months. Shown is the last complete 12-month payout (${dv.div_per_share_ttm}/share, ending at the ex-date ${dv.last_div_date}, ${dv.days_since_div} days ago), used as the run-rate until the next dividend is declared.`}>OLD</span>}</> : "—"}</td>
                      <td><div className="wcell" style={{ gap: 4 }}>
                        <button className="del" title="Edit qty / avg price" onClick={() => { setEditKey(key); setEditVals({ qty: String(h.qty), avg_price: String(h.avg_price) }); setMsg(null); }}>✎</button>
                        <button className="del" title="Remove position" onClick={() => removePos(h)}>✕</button>
                      </div></td>
                    </tr>
                  );
                  });
                })()}
              </tbody>
            </table>
          </div>
          {!query.trim() && (data.holdings ?? []).length > 12 && (
            <div style={{ padding: "12px 20px 18px", textAlign: "center" }}>
              <button className="btn" onClick={() => setShowAllH((v) => !v)}>
                {showAllH ? "Show top 12" : `Show all ${data.holdings.length} holdings`}
              </button>
            </div>
          )}
        </section>

        <div className="foot">Snowball-inspired reskin · live data · descriptive reporting only — not investment advice.
          {pinHash && <> · <button className="del" style={{ fontSize: 11.5 }} onClick={removeLock}>remove PIN lock</button></>}</div>
      </div>
    </div>
  );
}
