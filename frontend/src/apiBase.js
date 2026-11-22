/**
 * apiBase — where the dashboard looks for the backend.
 *
 * The other screens each inline:
 *     import.meta.env.VITE_API_BASE ?? "http://127.0.0.1:8000"
 * which is a Vite idiom. This app is built with react-scripts (CRA/webpack), so
 * that override silently never fires — VITE_API_BASE is not injected and the
 * default is always used. Harmless day to day, but it means you cannot point the
 * dev server at a second backend without editing source.
 *
 * This keeps the Vite path (in case the build ever moves) and adds the override
 * CRA does honour, REACT_APP_API_BASE. The default is unchanged, so nothing
 * behaves differently unless you set the variable:
 *
 *     REACT_APP_API_BASE=http://127.0.0.1:8001 npm start
 *
 * The remaining screens can adopt this import whenever it's convenient.
 */
const viteBase = (() => {
  try {
    return typeof import.meta !== "undefined" ? import.meta.env?.VITE_API_BASE : undefined;
  } catch {
    return undefined;
  }
})();

const craBase = (() => {
  try {
    // `process.env.REACT_APP_API_BASE` must appear EXACTLY like this: CRA's
    // webpack DefinePlugin rewrites that literal member expression into a string
    // at BUILD time, so nothing named `process` has to exist when this runs.
    //
    // Do NOT "make this safe" by guarding with `typeof process !== "undefined"`
    // or by writing `process.env?.REACT_APP_API_BASE`. The browser has no
    // `process` object (webpack 5 dropped the Node polyfills), so such a guard
    // is false at runtime and the override silently never fires — it reads as
    // defensive and is in fact the bug. The try/catch below is the safe form:
    // it costs nothing under CRA and still swallows a ReferenceError if this
    // file is ever bundled by a toolchain that leaves `process` alone.
    return process.env.REACT_APP_API_BASE;
  } catch {
    return undefined;
  }
})();

const API_BASE = viteBase || craBase || "http://127.0.0.1:8000";

export default API_BASE;
