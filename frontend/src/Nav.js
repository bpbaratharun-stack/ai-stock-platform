/**
 * Nav — the dashboard's tab bar, defined ONCE.
 *
 * This list used to be copy-pasted into seven screens, which is why adding or
 * retiring a tab meant seven edits and the copies had already drifted apart.
 * Edit TABS below and every screen follows.
 *
 * Mock trading, Mock trading 2 and Holding up were retired from the nav, and in
 * Dec 2026 Sectors, Common picks and Results followed (too many screens). Their
 * routes and backend endpoints still work, so an old link or bookmark resolves;
 * they are simply no longer presented as part of the dashboard. To bring one
 * back, uncomment its line in RETIRED and move it into TABS.
 */
import React from "react";
import { Link, useLocation } from "react-router-dom";

// Portfolio + Booking, then four screens by holding horizon:
//   Momentum   (weeks-months) the only screen with a measured edge vs its universe
//   Swing RSI-2 (days)        Connors' published RSI(2) mean-reversion rule
//   MA Pullback, Fibonacci (days-weeks) bracket swing setups on a live forward test
//   VCP        (weeks)        Stage-2 breakout watchlist (backtest: no edge; shown anyway)
//   QGLP       (years)        the only fundamental screen, also checks the book
export const TABS = [
  { to: "/", label: "Overview" },
  { to: "/v2/booked", label: "Booking" },
  { to: "/v2/momentum", label: "Momentum" },
  { to: "/v2/swing", label: "Swing RSI-2" },
  { to: "/v2/ma-pullback", label: "MA Pullback" },   // 2-week live forward test (Dec 2026)
  { to: "/v2/fib", label: "Fibonacci" },             // 2-week live forward test (Dec 2026)
  { to: "/v2/vcp", label: "VCP" },
  { to: "/v2/qglp", label: "QGLP" },
];

// Still routable, deliberately not shown:
export const RETIRED = [
  { to: "/v2/sectors", label: "Sectors" },
  { to: "/v2/common", label: "Common picks" },
  { to: "/v2/results", label: "Results" },
  { to: "/v2/mock", label: "Mock trading" },
  { to: "/v2/mock2", label: "Mock trading 2" },
  { to: "/v2/holding-up", label: "Holding up" },
];

export default function Nav() {
  const { pathname } = useLocation();
  return (
    <nav className="nav">
      {TABS.map((t) => (
        <Link key={t.to} to={t.to} className={pathname === t.to ? "on" : ""}>
          {t.label}
        </Link>
      ))}
    </nav>
  );
}
