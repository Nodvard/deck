// ../../_shared/frontend/src/cardTable.ts
var CARD_TABLE = "block w-full text-sm min-[900px]:table";
var CARD_HEAD = "hidden min-[900px]:table-header-group";
var CARD_BODY = "block min-[900px]:table-row-group min-[900px]:divide-y min-[900px]:divide-white/5";
var CARD_ROW = "relative mb-3 flex flex-col rounded-lg border border-white/10 p-3 min-[900px]:static min-[900px]:mb-0 min-[900px]:table-row min-[900px]:rounded-none min-[900px]:border-0 min-[900px]:p-0";
var CARD_CELL_PLAIN = "block empty:hidden min-[900px]:table-cell min-[900px]:empty:table-cell";
var CARD_CELL = `${CARD_CELL_PLAIN} before:mb-0.5 before:block before:text-xs before:opacity-60 before:content-[attr(data-label)] min-[900px]:before:hidden`;

// ../../_shared/frontend/src/csp.ts
function cspNonce() {
  return document.querySelector('meta[name="csp-nonce"]')?.content ?? "";
}
function createStyle() {
  const element = document.createElement("style");
  element.nonce = cspNonce();
  return element;
}
var UNITLESS = /* @__PURE__ */ new Set([
  "animationIterationCount",
  "aspectRatio",
  "columnCount",
  "fillOpacity",
  "flex",
  "flexGrow",
  "flexShrink",
  "fontWeight",
  "gridArea",
  "gridColumn",
  "gridColumnEnd",
  "gridColumnStart",
  "gridRow",
  "gridRowEnd",
  "gridRowStart",
  "lineHeight",
  "opacity",
  "order",
  "orphans",
  "scale",
  "strokeDasharray",
  "strokeDashoffset",
  "strokeMiterlimit",
  "strokeOpacity",
  "strokeWidth",
  "tabSize",
  "widows",
  "zIndex",
  "zoom"
]);
function styleOnlyRef(values) {
  let style;
  return (node) => {
    style?.remove();
    style = void 0;
    if (node && values) {
      const id = Array.from(crypto.getRandomValues(new Uint32Array(4))).join("-");
      node.setAttribute("data-deck-style", id);
      style = createStyle();
      document.head.appendChild(style);
      const sheet = style.sheet;
      const selector = `${node === document.documentElement ? ":root" : ""}[data-deck-style="${id}"]`;
      sheet.insertRule(`${selector} {}`);
      const declaration = sheet.cssRules[0].style;
      for (const [key, value] of Object.entries(values)) {
        if (value == null || typeof value === "boolean") continue;
        const name = key.startsWith("--") ? key : key.replace(/[A-Z]/g, (letter) => `-${letter.toLowerCase()}`).replace(/^ms-/, "-ms-");
        const unit = typeof value === "number" && value !== 0 && !key.startsWith("--") && !UNITLESS.has(key) ? "px" : "";
        declaration.setProperty(name, `${value}${unit}`);
      }
    }
  };
}
function styleRef(values, ref) {
  const apply = styleOnlyRef(values);
  if (!ref) return apply;
  return (node) => {
    apply(node);
    if (typeof ref === "function") ref(node);
    else ref.current = node;
  };
}

// src/SystemPage.tsx
import { useCallback as useCallback3, useEffect as useEffect8, useMemo as useMemo3, useRef as useRef3, useState as useState7 } from "react";

// ../../../frontend/src/lib/deckGlobal.ts
var EVENT_PREFIX = "nodvard-deck:";
function findDeck() {
  if (typeof window === "undefined") return void 0;
  return window.__nodvardDeck;
}
function deck() {
  return findDeck();
}
function deckEventName(event) {
  return EVENT_PREFIX + event;
}

// ../../_shared/frontend/src/api.ts
var SERVER_UNAVAILABLE_TEXT = "Server gerade nicht erreichbar, bitte gleich noch einmal versuchen.";
var ServerUnavailableError = class extends Error {
  status;
  constructor(answer) {
    super(answer ? `Server meldet: ${answer.message}` : SERVER_UNAVAILABLE_TEXT);
    this.name = "ServerUnavailableError";
    this.status = answer?.status;
  }
};
var SERVER_DOWN_STATUS = /* @__PURE__ */ new Set([502, 503, 504]);
async function authedFetch(path, init = {}) {
  const send = async (token2) => {
    const headers = new Headers(init.headers);
    if (token2) headers.set("Authorization", `Bearer ${token2}`);
    if (typeof init.body === "string" && !headers.has("Content-Type")) headers.set("Content-Type", "application/json");
    let res2;
    try {
      res2 = await fetch(`/api/v1${path}`, { ...init, headers });
    } catch (err) {
      if (err instanceof TypeError) throw new ServerUnavailableError();
      throw err;
    }
    if (SERVER_DOWN_STATUS.has(res2.status) && bodyDetail(await res2.clone().json().catch(() => null)) === null) {
      throw new ServerUnavailableError();
    }
    return res2;
  };
  const shell = deck();
  const sent = shell.getAccessToken();
  const res = await send(sent);
  if (res.status !== 401 || !shell.refreshAccessTokenResult && !shell.refreshAccessToken) return res;
  let token = shell.getAccessToken();
  if (!token || token === sent) token = await renewToken();
  if (!token) return res;
  return send(token);
}
async function renewToken() {
  const shell = deck();
  if (shell.refreshAccessTokenResult) {
    const result = await shell.refreshAccessTokenResult().catch(() => ({ status: "unavailable" }));
    if (result.status === "unavailable") {
      const reason = typeof result.message === "string" && result.message.trim() !== "" ? result.message : void 0;
      if (typeof result.httpStatus === "number" && reason !== void 0) {
        throw new ServerUnavailableError({ status: result.httpStatus, message: reason });
      }
      throw new ServerUnavailableError();
    }
    return result.status === "ok" ? result.token : null;
  }
  return shell.refreshAccessToken ? shell.refreshAccessToken().catch(() => null) : null;
}
function bodyDetail(body) {
  const b = typeof body === "object" && body !== null ? body : {};
  if (typeof b.detail === "string" && b.detail) return b.detail;
  if (Array.isArray(b.detail)) {
    const parts = b.detail.map((item) => typeof item === "string" ? item : item?.msg).filter((part) => typeof part === "string" && part !== "");
    if (parts.length > 0) return parts.join("; ");
  }
  const gate = b.gate_decision?.detail;
  if (typeof gate === "string" && gate) return gate;
  return null;
}
function errorFromBody(body, status) {
  return bodyDetail(body) ?? (SERVER_DOWN_STATUS.has(status) ? SERVER_UNAVAILABLE_TEXT : `HTTP ${status}`);
}

// ../../_shared/frontend/src/actions.ts
var RUNNING_IN_BACKGROUND = "L\xE4uft im Hintergrund \u2013 das Ergebnis steht unter \u201EAktionen\u201C.";
function isActionRunning(status) {
  return status === "approved" || status === "executing";
}
var ACTION_POLL_INTERVAL_MS = 3e3;
var ACTION_POLL_MAX_MS = 60 * 60 * 1e3;
var OUTPUT_HIDDEN_HINT = "Ausgabe nur f\xFCr Nutzer mit Server-Rechten sichtbar";
function nonEmpty(value) {
  return typeof value === "string" && value.trim() ? value.trim() : null;
}
function actionReason(a) {
  if (a.status === "failed") return nonEmpty(a.result?.error);
  if (a.status === "denied") return nonEmpty(a.gate_decision?.detail) ?? nonEmpty(a.gate_decision?.user_reason) ?? nonEmpty(a.detail);
  return null;
}
function describeActionOutcome(a) {
  const reason = actionReason(a);
  switch (a.status) {
    case "succeeded":
      return { tone: "success", text: "Ausgef\xFChrt" };
    case "failed":
      if (!reason && a.output_hidden) return { tone: "error", text: `Fehlgeschlagen \u2013 ${OUTPUT_HIDDEN_HINT}` };
      return { tone: "error", text: `Fehlgeschlagen: ${reason ?? "unbekannter Fehler"}` };
    case "denied":
      if (a.gate_decision?.rule === "user:reject") return { tone: "neutral", text: reason ? `Abgelehnt: ${reason}` : "Abgelehnt" };
      return { tone: "error", text: reason ? `Gesperrt: ${reason}` : "Von einer Sicherheitsregel gesperrt" };
    case "approved":
    case "executing":
      return { tone: "pending", text: "L\xE4uft noch \u2026" };
    case "proposed":
      return { tone: "pending", text: "Wartet auf Freigabe" };
    case "expired":
      return { tone: "neutral", text: "Abgelaufen" };
    case "dismissed":
      return { tone: "neutral", text: "Verworfen" };
    default:
      return { tone: "neutral", text: a.status ? `Unbekannter Zustand (${a.status})` : "Unbekannter Zustand" };
  }
}
function sleep(ms, signal) {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(new DOMException("Abgebrochen", "AbortError"));
      return;
    }
    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", onAbort);
      resolve();
    }, ms);
    function onAbort() {
      clearTimeout(timer);
      reject(new DOMException("Abgebrochen", "AbortError"));
    }
    signal?.addEventListener("abort", onAbort, { once: true });
  });
}
async function waitForAction(actionId, last = {}, { signal, intervalMs = ACTION_POLL_INTERVAL_MS, maxMs = ACTION_POLL_MAX_MS } = {}) {
  const deadline = Date.now() + maxMs;
  let state = last;
  for (; ; ) {
    await sleep(intervalMs, signal);
    if (typeof document !== "undefined" && document.hidden) {
      if (Date.now() >= deadline) return state;
      continue;
    }
    try {
      const res = await authedFetch(`/actions/${encodeURIComponent(actionId)}`, { signal });
      const body = await res.json().catch(() => ({}));
      if (res.ok) {
        state = { ...state, ...body };
        if (!isActionRunning(state.status)) return state;
      } else if (res.status < 500) {
        throw new Error(errorFromBody(body, res.status));
      }
    } catch (err) {
      if (err instanceof DOMException && err.name === "AbortError") throw err;
      if (!(err instanceof ServerUnavailableError)) throw err;
    }
    if (Date.now() >= deadline) return state;
  }
}
async function readJson(res) {
  return res.json().catch(() => ({}));
}
async function settleAction(proposal, options = {}) {
  let action = proposal;
  const id = action.id ?? action.action_id;
  let approved = false;
  if (action.status === "proposed" && id && options.approve !== false) {
    const risk = action.risk ?? options.risk;
    if (risk && deck().hasPermission(`actions.approve:${risk}`)) {
      const path = `/actions/${encodeURIComponent(id)}`;
      const approveRes = await authedFetch(`${path}/approve`, { method: "POST", signal: options.signal });
      const approveBody = await readJson(approveRes);
      if (approveRes.ok) {
        action = { ...action, ...approveBody };
        approved = true;
        options.onApproved?.();
      } else {
        const current = approveRes.status === 409 ? await authedFetch(path, { signal: options.signal }) : null;
        const state = current?.ok ? await readJson(current) : null;
        if (!state?.status || state.status === "proposed") {
          throw new Error(errorFromBody(approveBody, approveRes.status));
        }
        action = { ...action, ...state };
      }
    }
  }
  if (id && options.poll !== false && isActionRunning(action.status)) {
    try {
      action = await waitForAction(id, action, {
        signal: options.signal,
        intervalMs: options.pollIntervalMs,
        maxMs: options.pollMaxMs
      });
    } catch (err) {
      if (!(err instanceof DOMException && err.name === "AbortError")) throw err;
      return { tone: "pending", text: RUNNING_IN_BACKGROUND, action, approved };
    }
  }
  return { ...describeActionOutcome(action), action, approved };
}
async function runAction(path, init = {}, options = {}) {
  const res = await authedFetch(path, init);
  const body = await readJson(res);
  if (!res.ok) throw new Error(errorFromBody(body, res.status));
  return settleAction(body, options);
}

// ../../_shared/frontend/src/lifecycle.ts
import { useEffect, useRef } from "react";
function useUnmountSignal() {
  const ref = useRef(null);
  if (!ref.current) ref.current = new AbortController();
  useEffect(() => {
    if (ref.current?.signal.aborted) ref.current = new AbortController();
    return () => ref.current?.abort();
  }, []);
  return useRef(() => ref.current.signal).current;
}

// ../../_shared/frontend/src/ui.tsx
import { Fragment, jsx, jsxs } from "react/jsx-runtime";
var inputClass = "w-full rounded-lg border border-white/10 bg-black/25 px-3 py-2 text-sm text-white placeholder:text-white/30 outline-none transition focus:border-[var(--color-accent)] focus:ring-2 focus:ring-[color-mix(in_srgb,var(--color-accent)_30%,transparent)] disabled:opacity-50";
var PATHS = {
  plus: /* @__PURE__ */ jsx("path", { d: "M12 5v14M5 12h14" }),
  search: /* @__PURE__ */ jsxs(Fragment, { children: [
    /* @__PURE__ */ jsx("circle", { cx: "11", cy: "11", r: "7" }),
    /* @__PURE__ */ jsx("path", { d: "m20 20-3.5-3.5" })
  ] }),
  trash: /* @__PURE__ */ jsxs(Fragment, { children: [
    /* @__PURE__ */ jsx("path", { d: "M3 6h18M8 6V4h8v2M19 6l-1 14H6L5 6" }),
    /* @__PURE__ */ jsx("path", { d: "M10 11v6M14 11v6" })
  ] }),
  edit: /* @__PURE__ */ jsx("path", { d: "M4 20h4L19 9l-4-4L4 16v4zM14 6l4 4" }),
  download: /* @__PURE__ */ jsx("path", { d: "M12 4v11m0 0-4-4m4 4 4-4M5 20h14" }),
  upload: /* @__PURE__ */ jsx("path", { d: "M12 20V9m0 0-4 4m4-4 4 4M5 4h14" }),
  "chevron-right": /* @__PURE__ */ jsx("path", { d: "m9 6 6 6-6 6" }),
  "chevron-down": /* @__PURE__ */ jsx("path", { d: "m6 9 6 6 6-6" }),
  play: /* @__PURE__ */ jsx("path", { d: "M7 4v16l13-8z" }),
  x: /* @__PURE__ */ jsx("path", { d: "M6 6l12 12M18 6 6 18" }),
  tag: /* @__PURE__ */ jsxs(Fragment, { children: [
    /* @__PURE__ */ jsx("path", { d: "M3 12V3h9l9 9-9 9z" }),
    /* @__PURE__ */ jsx("circle", { cx: "7.5", cy: "7.5", r: "1.5" })
  ] }),
  folder: /* @__PURE__ */ jsx("path", { d: "M3 6h6l2 2h10v11H3z" }),
  package: /* @__PURE__ */ jsxs(Fragment, { children: [
    /* @__PURE__ */ jsx("path", { d: "m12 3 9 5v8l-9 5-9-5V8z" }),
    /* @__PURE__ */ jsx("path", { d: "m3 8 9 5 9-5M12 13v8" })
  ] }),
  file: /* @__PURE__ */ jsxs(Fragment, { children: [
    /* @__PURE__ */ jsx("path", { d: "M6 3h8l4 4v14H6z" }),
    /* @__PURE__ */ jsx("path", { d: "M14 3v4h4M9 13h6M9 17h6" })
  ] }),
  copy: /* @__PURE__ */ jsxs(Fragment, { children: [
    /* @__PURE__ */ jsx("rect", { x: "8", y: "8", width: "12", height: "12", rx: "2" }),
    /* @__PURE__ */ jsx("path", { d: "M16 8V4H4v12h4" })
  ] }),
  eye: /* @__PURE__ */ jsxs(Fragment, { children: [
    /* @__PURE__ */ jsx("path", { d: "M2 12s4-7 10-7 10 7 10 7-4 7-10 7S2 12 2 12z" }),
    /* @__PURE__ */ jsx("circle", { cx: "12", cy: "12", r: "3" })
  ] }),
  refresh: /* @__PURE__ */ jsx("path", { d: "M20 11a8 8 0 1 0-2.3 5.7M20 4v7h-7" }),
  clock: /* @__PURE__ */ jsxs(Fragment, { children: [
    /* @__PURE__ */ jsx("circle", { cx: "12", cy: "12", r: "9" }),
    /* @__PURE__ */ jsx("path", { d: "M12 7v5l3 2" })
  ] }),
  code: /* @__PURE__ */ jsx("path", { d: "m8 7-5 5 5 5M16 7l5 5-5 5" }),
  "map-pin": /* @__PURE__ */ jsxs(Fragment, { children: [
    /* @__PURE__ */ jsx("path", { d: "M12 21s-7-6.5-7-12a7 7 0 0 1 14 0c0 5.5-7 12-7 12z" }),
    /* @__PURE__ */ jsx("circle", { cx: "12", cy: "9", r: "2.5" })
  ] })
};
function Icon({ name, size = 16, className = "" }) {
  return /* @__PURE__ */ jsx(
    "svg",
    {
      width: size,
      height: size,
      viewBox: "0 0 24 24",
      fill: "none",
      stroke: "currentColor",
      strokeWidth: 1.8,
      strokeLinecap: "round",
      strokeLinejoin: "round",
      "aria-hidden": "true",
      className: `flex-none ${className}`,
      children: PATHS[name]
    }
  );
}
var BUTTON_STYLES = {
  primary: "border border-transparent accent-gradient text-on-accent hover:bg-accent-strong",
  secondary: "border border-white/10 bg-white/[0.06] text-white hover:bg-white/[0.12]",
  danger: "border border-red-500/40 bg-red-500/15 text-red-200 hover:bg-red-500/25",
  ghost: "text-white/60 hover:bg-white/[0.06] hover:text-white"
};
var buttonClass = (variant = "secondary", small = false) => `inline-flex items-center justify-center gap-1.5 rounded-lg font-medium transition disabled:cursor-not-allowed disabled:opacity-50 ${small ? "px-2.5 py-1 text-xs" : "px-3 py-1.5 text-sm"} ${BUTTON_STYLES[variant]}`;
function Button({
  children,
  onClick,
  variant = "secondary",
  type = "button",
  disabled,
  small,
  title,
  ariaLabel,
  pressed
}) {
  return /* @__PURE__ */ jsx("button", { type, onClick, disabled, title, "aria-label": ariaLabel, "aria-pressed": pressed, className: buttonClass(variant, small), children });
}
function EmptyState({ icon, title, text, action }) {
  return /* @__PURE__ */ jsxs("div", { className: "panel flex flex-col items-center px-6 py-14 text-center", children: [
    /* @__PURE__ */ jsx("span", { className: "mb-4 grid h-12 w-12 place-items-center rounded-2xl bg-white/[0.06] text-[var(--color-accent)]", children: /* @__PURE__ */ jsx(Icon, { name: icon, size: 22 }) }),
    /* @__PURE__ */ jsx("p", { className: "text-sm font-medium", children: title }),
    text && /* @__PURE__ */ jsx("p", { className: "mt-1 max-w-md text-sm text-white/50", children: text }),
    action && /* @__PURE__ */ jsx("div", { className: "mt-5", children: action })
  ] });
}
function Notice({ text, kind = "error", onClose }) {
  const cls = kind === "ok" ? "border-emerald-500/30 bg-emerald-500/10 text-emerald-200" : "border-red-500/30 bg-red-500/10 text-red-200";
  return /* @__PURE__ */ jsxs("div", { role: kind === "ok" ? "status" : "alert", className: `mb-4 flex items-start justify-between gap-3 rounded-lg border px-3 py-2 text-sm ${cls}`, children: [
    /* @__PURE__ */ jsx("span", { children: text }),
    onClose && /* @__PURE__ */ jsx("button", { type: "button", "aria-label": "Hinweis schlie\xDFen", onClick: onClose, className: "opacity-60 hover:opacity-100", children: /* @__PURE__ */ jsx(Icon, { name: "x", size: 14 }) })
  ] });
}
function SearchInput({ value, onChange, placeholder, label }) {
  return /* @__PURE__ */ jsxs("span", { className: "relative block min-w-[14rem] flex-1", children: [
    /* @__PURE__ */ jsx(Icon, { name: "search", size: 15, className: "pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-white/35" }),
    /* @__PURE__ */ jsx("input", { "aria-label": label, value, placeholder, onChange: (e) => onChange(e.target.value), className: `${inputClass} pl-9` })
  ] });
}
function Field({ label, children, className = "" }) {
  return /* @__PURE__ */ jsxs("label", { className: `block text-sm ${className}`, children: [
    /* @__PURE__ */ jsx("span", { className: "mb-1.5 block text-white/70", children: label }),
    children
  ] });
}

// ../../_shared/frontend/src/SettingsLink.tsx
import { jsx as jsx2 } from "react/jsx-runtime";
function SettingsLink({
  to,
  permission,
  variant = "primary",
  children
}) {
  if (!deck().hasPermission(permission)) return null;
  return /* @__PURE__ */ jsx2("a", { href: to, className: buttonClass(variant), children });
}

// ../../_shared/frontend/src/HostPicker.tsx
import { useEffect as useEffect2, useMemo, useRef as useRef2, useState } from "react";

// ../../_shared/frontend/src/hostKind.tsx
import { Fragment as Fragment2, jsx as jsx3, jsxs as jsxs2 } from "react/jsx-runtime";
var CATEGORY_ORDER = ["server", "vm", "lxc"];
var CATEGORY_TITLE = {
  server: "Physische Server",
  vm: "Virtuelle Maschinen",
  lxc: "LXC"
};
var WORD = { server: "Server", vm: "VM", lxc: "LXC" };
function hostCategory(host) {
  const value = host.category ?? host.kind;
  return value === "vm" || value === "lxc" ? value : "server";
}
function kindLabel(host) {
  const category = hostCategory(host);
  if (category === "server") return host.kind === "hypervisor" || host.kind === "node" ? "Knoten" : WORD.server;
  return host.parent_label ? `${WORD[category]} auf ${host.parent_label}` : WORD[category];
}
function isGone(host) {
  return Boolean(host.gone_since);
}
function isSwitchedOff(host) {
  return host.power_state === "stopped" || host.power_state === "paused";
}
function groupHosts(hosts) {
  return CATEGORY_ORDER.map((category) => ({ category, title: CATEGORY_TITLE[category], hosts: hosts.filter((h) => hostCategory(h) === category) })).filter((group) => group.hosts.length > 0);
}
var ICON_PATHS = {
  server: /* @__PURE__ */ jsxs2(Fragment2, { children: [
    /* @__PURE__ */ jsx3("rect", { x: "2", y: "2", width: "20", height: "8", rx: "2" }),
    /* @__PURE__ */ jsx3("rect", { x: "2", y: "14", width: "20", height: "8", rx: "2" }),
    /* @__PURE__ */ jsx3("path", { d: "M6 6h.01M6 18h.01" })
  ] }),
  vm: /* @__PURE__ */ jsxs2(Fragment2, { children: [
    /* @__PURE__ */ jsx3("rect", { x: "2", y: "3", width: "20", height: "14", rx: "2" }),
    /* @__PURE__ */ jsx3("path", { d: "M8 21h8M12 17v4" })
  ] }),
  lxc: /* @__PURE__ */ jsxs2(Fragment2, { children: [
    /* @__PURE__ */ jsx3("path", { d: "M21 8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16Z" }),
    /* @__PURE__ */ jsx3("path", { d: "m3.3 7 8.7 5 8.7-5M12 22V12" })
  ] })
};
function KindIcon({ category, size = 12 }) {
  return /* @__PURE__ */ jsx3(
    "svg",
    {
      width: size,
      height: size,
      viewBox: "0 0 24 24",
      fill: "none",
      stroke: "currentColor",
      strokeWidth: 2,
      strokeLinecap: "round",
      strokeLinejoin: "round",
      "aria-hidden": "true",
      className: "flex-none",
      children: ICON_PATHS[category]
    }
  );
}
function KindBadge({ host, className = "" }) {
  const label = kindLabel(host);
  return /* @__PURE__ */ jsxs2(
    "span",
    {
      className: `inline-flex max-w-full items-center gap-1 whitespace-nowrap rounded bg-white/[0.07] px-1.5 py-0.5 text-[11px] text-white/60 ${className}`,
      "data-testid": "kind-badge",
      children: [
        /* @__PURE__ */ jsx3(KindIcon, { category: hostCategory(host) }),
        /* @__PURE__ */ jsx3("span", { className: "truncate", children: label })
      ]
    }
  );
}
function GroupHeading({ group, className = "" }) {
  return /* @__PURE__ */ jsxs2("h3", { className: `flex items-center gap-1.5 text-xs font-medium text-white/55 ${className}`, "data-testid": `group-${group.category}`, children: [
    /* @__PURE__ */ jsx3(KindIcon, { category: group.category }),
    group.title,
    /* @__PURE__ */ jsx3("span", { className: "text-white/35", children: group.hosts.length })
  ] });
}

// ../../_shared/frontend/src/HostPicker.tsx
import { Fragment as Fragment3, jsx as jsx4, jsxs as jsxs3 } from "react/jsx-runtime";
function tileFromHost(host) {
  return {
    id: host.id,
    name: host.display_name || host.name,
    address: host.address,
    os: host.os_family,
    status: host.status,
    kind: host.kind,
    category: host.category,
    parent_label: host.parent_label,
    power_state: host.power_state,
    gone_since: host.gone_since,
    ...host.gone_since ? { hint: "nicht mehr vorhanden" } : {}
  };
}
var STORAGE_PREFIX = "nodvard.host-picker.";
var DEFAULT_SEARCH_FROM = 6;
function rememberedHost(storageKey) {
  try {
    return window.localStorage.getItem(STORAGE_PREFIX + storageKey);
  } catch {
    return null;
  }
}
function rememberHost(storageKey, id) {
  try {
    if (id) window.localStorage.setItem(STORAGE_PREFIX + storageKey, id);
    else window.localStorage.removeItem(STORAGE_PREFIX + storageKey);
  } catch {
  }
}
var OS_LABELS = { linux: "Linux", windows: "Windows", proxmox: "Proxmox", macos: "macOS", bsd: "BSD" };
function osLabel(os) {
  if (!os) return "";
  return OS_LABELS[os.toLowerCase()] ?? os.charAt(0).toUpperCase() + os.slice(1);
}
function statusTone(status, powerState, goneSince) {
  if (isGone({ gone_since: goneSince })) return { tone: "off", label: "nicht mehr vorhanden" };
  if (isSwitchedOff({ power_state: powerState })) return { tone: "off", label: "aus" };
  const s = (status ?? "").toLowerCase();
  if (s === "no_access") return { tone: "unknown", label: "kein Zugang" };
  if (["up", "online", "running", "ok", "reachable"].includes(s)) return { tone: "ok", label: "erreichbar" };
  if (["down", "offline", "stopped", "unreachable", "error"].includes(s)) return { tone: "bad", label: "nicht erreichbar" };
  return { tone: "unknown", label: "Status unbekannt" };
}
var DOT = { ok: "bg-emerald-400", bad: "bg-red-400", unknown: "bg-white/30", off: "bg-white/20" };
function StatusDot({ status, powerState, goneSince }) {
  const { tone, label } = statusTone(status, powerState, goneSince);
  return /* @__PURE__ */ jsx4("span", { className: `inline-block h-2 w-2 flex-none rounded-full ${DOT[tone]}`, title: label, "aria-label": label, role: "img" });
}
function TileBody({ host, active }) {
  return /* @__PURE__ */ jsxs3(Fragment3, { children: [
    /* @__PURE__ */ jsxs3("span", { className: "flex items-center gap-2", children: [
      /* @__PURE__ */ jsx4(StatusDot, { status: host.status, powerState: host.power_state, goneSince: host.gone_since }),
      /* @__PURE__ */ jsx4("span", { className: "truncate font-medium", children: host.name }),
      active && /* @__PURE__ */ jsx4("span", { className: "ml-auto flex-none text-xs text-sky-300", "aria-hidden": "true", children: "\u2713" })
    ] }),
    /* @__PURE__ */ jsxs3("span", { className: "flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-white/50", children: [
      hasKind(host) && /* @__PURE__ */ jsx4(KindBadge, { host }),
      isSwitchedOff(host) && !isGone(host) && /* @__PURE__ */ jsx4("span", { children: "aus" }),
      host.address && /* @__PURE__ */ jsx4("span", { children: host.address }),
      host.os && /* @__PURE__ */ jsx4("span", { children: osLabel(host.os) }),
      host.extra && /* @__PURE__ */ jsx4("span", { children: host.extra })
    ] }),
    host.hint && /* @__PURE__ */ jsx4("span", { className: "text-xs text-amber-300/80", children: host.hint })
  ] });
}
function hasKind(host) {
  return host.category != null || host.kind != null;
}
function matches(host, query) {
  const q = query.trim().toLowerCase();
  if (!q) return true;
  const kind = hasKind(host) ? kindLabel(host) : "";
  return [host.name, host.address, osLabel(host.os), host.hint, kind].some((v) => (v ?? "").toLowerCase().includes(q));
}
function HostPicker({ hosts, value, onChange, storageKey, label = "Server w\xE4hlen", searchFrom = DEFAULT_SEARCH_FROM, actions, gridClass, groupByKind = true }) {
  const [query, setQuery] = useState("");
  const [open, setOpen] = useState(false);
  const preselected = useRef2(false);
  useEffect2(() => {
    if (preselected.current || hosts === null || actions) return;
    preselected.current = true;
    if (value) return;
    const remembered = rememberedHost(storageKey);
    if (remembered && hosts.some((h) => h.id === remembered)) onChange(remembered);
  }, [hosts, value, storageKey, onChange, actions]);
  const selected = useMemo(() => (hosts ?? []).find((h) => h.id === value) ?? null, [hosts, value]);
  const shown = useMemo(() => (hosts ?? []).filter((h) => matches(h, query)), [hosts, query]);
  const groups = useMemo(() => groupByKind ? groupHosts(shown) : [], [shown, groupByKind]);
  function choose(id) {
    rememberHost(storageKey, id);
    setOpen(false);
    setQuery("");
    onChange(id);
  }
  if (hosts === null) return /* @__PURE__ */ jsx4("p", { className: "text-sm text-white/50", "aria-label": label, children: "Lade Server \u2026" });
  if (hosts.length === 0) return /* @__PURE__ */ jsx4(Fragment3, {});
  if (selected && !open && !actions) {
    return /* @__PURE__ */ jsxs3("div", { className: "flex flex-wrap items-center gap-3 rounded-lg border border-white/10 bg-white/[0.04] px-3 py-2 text-sm", "aria-label": label, "data-testid": "host-picker-selected", children: [
      /* @__PURE__ */ jsx4(StatusDot, { status: selected.status, powerState: selected.power_state, goneSince: selected.gone_since }),
      /* @__PURE__ */ jsx4("span", { className: "font-medium", children: selected.name }),
      hasKind(selected) && /* @__PURE__ */ jsx4(KindBadge, { host: selected }),
      selected.address && /* @__PURE__ */ jsx4("span", { className: "text-white/50", children: selected.address }),
      selected.os && /* @__PURE__ */ jsx4("span", { className: "text-white/50", children: osLabel(selected.os) }),
      selected.extra && /* @__PURE__ */ jsx4("span", { className: "text-white/50", children: selected.extra }),
      selected.hint && /* @__PURE__ */ jsx4("span", { className: "text-amber-300/80", children: selected.hint }),
      hosts.length > 1 && /* @__PURE__ */ jsx4("button", { type: "button", onClick: () => setOpen(true), className: "ml-auto rounded bg-white/10 px-2 py-1 text-xs hover:bg-white/20", children: "Server wechseln" })
    ] });
  }
  return /* @__PURE__ */ jsxs3("div", { "aria-label": label, "data-testid": "host-picker", children: [
    hosts.length >= searchFrom && /* @__PURE__ */ jsx4("div", { className: "mb-3 flex max-w-sm", children: /* @__PURE__ */ jsx4(SearchInput, { value: query, onChange: setQuery, placeholder: "Server suchen \u2026", label: "Server suchen" }) }),
    shown.length === 0 && /* @__PURE__ */ jsxs3("p", { className: "text-sm text-white/50", children: [
      "Kein Server passt zu \u201E",
      query.trim(),
      "\u201C."
    ] }),
    (groups.length > 1 ? groups : [{ category: "server", title: "", hosts: shown }]).map((group) => /* @__PURE__ */ jsxs3("div", { className: groups.length > 1 ? "mb-3 last:mb-0" : void 0, children: [
      groups.length > 1 && /* @__PURE__ */ jsx4(GroupHeading, { group, className: "mb-1.5" }),
      /* @__PURE__ */ jsx4("div", { className: `grid gap-2 ${gridClass ?? "sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-4"}`, children: group.hosts.map((h) => {
        if (actions) {
          return /* @__PURE__ */ jsxs3("div", { role: "group", "aria-label": h.name, className: "flex flex-col gap-1 rounded-lg border border-white/10 bg-white/[0.04] px-3 py-2 text-sm", children: [
            /* @__PURE__ */ jsx4(TileBody, { host: h, active: false }),
            /* @__PURE__ */ jsx4("div", { className: "mt-1 flex flex-wrap gap-1.5", children: actions(h) })
          ] }, h.id);
        }
        const active = h.id === value;
        return /* @__PURE__ */ jsx4(
          "button",
          {
            type: "button",
            "aria-pressed": active,
            onClick: () => choose(h.id),
            className: `flex flex-col gap-1 rounded-lg border px-3 py-2 text-left text-sm transition ${active ? "border-sky-400/60 bg-sky-400/10" : "border-white/10 bg-white/[0.04] hover:border-white/25 hover:bg-white/[0.07]"}`,
            children: /* @__PURE__ */ jsx4(TileBody, { host: h, active })
          },
          h.id
        );
      }) })
    ] }, group.category)),
    selected && !actions && /* @__PURE__ */ jsxs3("button", { type: "button", onClick: () => {
      setOpen(false);
      setQuery("");
    }, className: "mt-2 text-xs text-white/50 hover:text-white/80", children: [
      "Abbrechen, bei \u201E",
      selected.name,
      "\u201C bleiben"
    ] })
  ] });
}

// ../../_shared/frontend/src/loadError.tsx
import { jsx as jsx5, jsxs as jsxs4 } from "react/jsx-runtime";
var UNREADABLE_ANSWER_TEXT = "Die Antwort des Servers lie\xDF sich nicht lesen.";
async function fetchJson(path, init) {
  const res = await authedFetch(path, init);
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new Error(errorFromBody(body, res.status));
  }
  try {
    return await res.json();
  } catch {
    throw new Error(UNREADABLE_ANSWER_TEXT);
  }
}
function errorMessage(err) {
  return err instanceof Error ? err.message : String(err);
}
function LoadError({ what, error, onRetry, hint, compact = false }) {
  if (compact) {
    return /* @__PURE__ */ jsxs4("div", { role: "alert", "data-testid": "load-error", className: "text-sm", children: [
      /* @__PURE__ */ jsxs4("p", { className: "text-red-300", children: [
        what,
        " lie\xDF sich gerade nicht laden: ",
        error
      ] }),
      hint && /* @__PURE__ */ jsx5("p", { className: "text-xs text-white/50", children: hint }),
      onRetry && /* @__PURE__ */ jsx5("button", { type: "button", onClick: onRetry, className: "mt-1 text-xs text-white/70 underline underline-offset-2 hover:text-white", children: "Erneut versuchen" })
    ] });
  }
  return /* @__PURE__ */ jsxs4("div", { role: "alert", "data-testid": "load-error", className: "mb-4 flex flex-wrap items-center gap-3 rounded-lg border border-red-500/30 bg-red-500/10 px-4 py-3 text-sm", children: [
    /* @__PURE__ */ jsxs4("div", { className: "min-w-0 flex-1", children: [
      /* @__PURE__ */ jsxs4("p", { className: "text-red-200", children: [
        what,
        " lie\xDF sich gerade nicht laden: ",
        error
      ] }),
      hint && /* @__PURE__ */ jsx5("p", { className: "text-xs text-white/55", children: hint })
    ] }),
    onRetry && /* @__PURE__ */ jsx5(Button, { small: true, onClick: onRetry, children: "Erneut versuchen" })
  ] });
}

// ../../_shared/frontend/src/location.ts
import { useCallback, useEffect as useEffect3, useMemo as useMemo2, useState as useState2 } from "react";
function useUrlParams() {
  const [search, setSearch] = useState2(() => window.location.search);
  const [visits, setVisits] = useState2(0);
  useEffect3(() => {
    const sync = () => setSearch(window.location.search);
    const visit = () => {
      sync();
      setVisits((n) => n + 1);
    };
    const onPopState = () => {
      if (!findDeck()?.navigateEvents) visit();
    };
    sync();
    const navigateEvent = deckEventName("navigate");
    window.addEventListener("popstate", onPopState);
    window.addEventListener(navigateEvent, visit);
    return () => {
      window.removeEventListener("popstate", onPopState);
      window.removeEventListener(navigateEvent, visit);
    };
  }, []);
  const params = useMemo2(() => new URLSearchParams(search), [search]);
  const update = useCallback((changes) => {
    const url = new URL(window.location.href);
    for (const [key, value] of Object.entries(changes)) {
      if (value === null) url.searchParams.delete(key);
      else url.searchParams.set(key, value);
    }
    window.history.replaceState(window.history.state, "", url.pathname + url.search + url.hash);
    setSearch(window.location.search);
  }, []);
  return [params, update, visits];
}

// ../../_shared/frontend/src/format.ts
function formatBytes(n, options = {}) {
  if (n == null) return "?";
  const units = ["B", "KB", "MB", "GB", "TB"];
  if (options.fixed) {
    if (n <= 0) return "0 B";
    const i2 = Math.min(units.length - 1, Math.floor(Math.log(n) / Math.log(1024)));
    return `${(n / 1024 ** i2).toFixed(1).replace(/\.0$/, "")} ${units[i2]}`;
  }
  let value = n;
  let i = 0;
  while (value >= 1024 && i < units.length - 1) {
    value /= 1024;
    i += 1;
  }
  const text = value.toFixed(value < 10 && i > 0 ? 1 : 0);
  return `${i >= 3 ? text.replace(/\.0$/, "") : text} ${units[i]}`;
}

// src/format.ts
function formatUptime(seconds) {
  if (seconds == null) return "?";
  const days = Math.floor(seconds / 86400);
  const hours = Math.floor(seconds % 86400 / 3600);
  const minutes = Math.floor(seconds % 3600 / 60);
  return days > 0 ? `${days} d ${hours} h` : hours > 0 ? `${hours} h ${minutes} min` : `${minutes} min`;
}
function dfFailedText(status) {
  if (status === "timeout") return "Die Plattenbelegung konnte nicht gelesen werden: Der Server hat nicht rechtzeitig geantwortet, wahrscheinlich h\xE4ngt ein Laufwerk.";
  if (status === "unavailable") return "Die Plattenbelegung konnte auf dem Server nicht gemessen werden.";
  return "Die Plattenbelegung konnte nicht gelesen werden.";
}

// src/LiveView.tsx
import { useEffect as useEffect5, useState as useState4 } from "react";

// src/TempLimit.tsx
import { useCallback as useCallback2, useEffect as useEffect4, useState as useState3 } from "react";
import { jsx as jsx6, jsxs as jsxs5 } from "react/jsx-runtime";
var TEMP_LIMIT_MIN = 40;
var TEMP_LIMIT_MAX = 110;
function parseLimit(text) {
  const trimmed = text.trim();
  if (!/^\d{1,3}$/.test(trimmed)) return null;
  const value = Number(trimmed);
  return value >= TEMP_LIMIT_MIN && value <= TEMP_LIMIT_MAX ? value : null;
}
function draftOf(limit) {
  return limit.own_c === null ? "" : String(limit.own_c);
}
function TempLimit({ hostId, onChanged }) {
  const [limit, setLimit] = useState3(null);
  const [loadError, setLoadError] = useState3(null);
  const [draft, setDraft] = useState3("");
  const [busy, setBusy] = useState3(false);
  const [message, setMessage] = useState3(null);
  const canChange = deck().hasPermission("settings.write");
  const url = `/ext/system/hosts/${encodeURIComponent(hostId)}/temp-limit`;
  const load = useCallback2((isCurrent = () => true) => {
    setLoadError(null);
    fetchJson(url).then((out) => {
      if (!isCurrent()) return;
      setLimit(out);
      setDraft(draftOf(out));
    }).catch((err) => {
      if (isCurrent()) setLoadError(errorMessage(err));
    });
  }, [url]);
  useEffect4(() => {
    let current = true;
    setLimit(null);
    setMessage(null);
    load(() => current);
    return () => {
      current = false;
    };
  }, [load]);
  async function save(ownC) {
    setBusy(true);
    setMessage(null);
    try {
      const out = await fetchJson(url, { method: "PUT", body: JSON.stringify({ own_c: ownC }) });
      setLimit(out);
      setDraft(draftOf(out));
      setMessage({
        kind: "ok",
        text: out.own_c === null ? `Gespeichert. Dieser Server warnt wieder ab ${out.global_c} \xB0C, wie alle anderen.` : `Gespeichert. Dieser Server warnt jetzt ab ${out.own_c} \xB0C.`
      });
      onChanged?.();
    } catch (err) {
      setMessage({ kind: "error", text: errorMessage(err) });
    } finally {
      setBusy(false);
    }
  }
  if (loadError !== null) return /* @__PURE__ */ jsx6(LoadError, { compact: true, what: "Die Temperaturgrenze", error: loadError, onRetry: () => load() });
  if (limit === null) return /* @__PURE__ */ jsx6("p", { className: "text-sm opacity-60", children: "Lade die Temperaturgrenze \u2026" });
  const typed = parseLimit(draft);
  const invalid = draft.trim() !== "" && typed === null;
  return /* @__PURE__ */ jsxs5("div", { className: "text-sm", "data-testid": "temp-limit", children: [
    /* @__PURE__ */ jsx6("p", { "data-testid": "temp-limit-current", children: limit.own_c !== null ? `Dieser Server warnt ab ${limit.effective_c} \xB0C (eigene Grenze). F\xFCr die anderen Server gilt ${limit.global_c} \xB0C.` : `Dieser Server warnt ab ${limit.effective_c} \xB0C (die Grenze f\xFCr alle Server).` }),
    /* @__PURE__ */ jsx6("p", { className: "mt-1 text-xs opacity-60", children: "Die Meldung kommt erst, wenn die Temperatur bei zwei Pr\xFCfungen hintereinander dar\xFCber liegt." }),
    message && /* @__PURE__ */ jsx6("div", { className: "mt-2", children: /* @__PURE__ */ jsx6(Notice, { kind: message.kind, text: message.text, onClose: () => setMessage(null) }) }),
    canChange ? /* @__PURE__ */ jsxs5("div", { className: "mt-2 flex flex-wrap items-end gap-2", children: [
      /* @__PURE__ */ jsx6(Field, { label: "Warnen ab (\xB0C)", className: "w-32", children: /* @__PURE__ */ jsx6(
        "input",
        {
          type: "number",
          inputMode: "numeric",
          min: TEMP_LIMIT_MIN,
          max: TEMP_LIMIT_MAX,
          step: 1,
          value: draft,
          placeholder: String(limit.global_c),
          disabled: busy,
          "aria-invalid": invalid,
          "aria-describedby": invalid ? "temp-limit-hint" : void 0,
          onChange: (e) => setDraft(e.target.value),
          className: inputClass
        }
      ) }),
      /* @__PURE__ */ jsx6(Button, { variant: "primary", disabled: busy || typed === null || typed === limit.own_c, onClick: () => void save(typed), children: busy ? "Speichert \u2026" : "Speichern" }),
      limit.own_c !== null && /* @__PURE__ */ jsx6(Button, { disabled: busy, onClick: () => void save(null), children: "Allgemeine Grenze nutzen" }),
      invalid && /* @__PURE__ */ jsxs5("p", { id: "temp-limit-hint", role: "alert", className: "basis-full text-xs text-red-300", children: [
        "Bitte eine ganze Zahl von ",
        TEMP_LIMIT_MIN,
        " bis ",
        TEMP_LIMIT_MAX,
        " eingeben."
      ] })
    ] }) : /* @__PURE__ */ jsx6("p", { className: "mt-1 text-xs opacity-60", children: "\xC4ndern d\xFCrfen nur Benutzer, die Einstellungen \xE4ndern d\xFCrfen." })
  ] });
}

// src/systemQuery.ts
var SystemQueryError = class extends Error {
  constructor(message, status) {
    super(message);
    this.status = status;
  }
  status;
};
async function fetchSystem(id, view) {
  const res = await authedFetch(`/ext/system/hosts/${encodeURIComponent(id)}/${view}`);
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new SystemQueryError(errorFromBody(body, res.status), res.status);
  }
  try {
    return await res.json();
  } catch {
    throw new Error(UNREADABLE_ANSWER_TEXT);
  }
}

// src/LiveView.tsx
import { Fragment as Fragment4, jsx as jsx7, jsxs as jsxs6 } from "react/jsx-runtime";
var POLL_MS = 3e3;
var HISTORY = 60;
var BLUE = "#3987e5";
var ORANGE = "#d95926";
var rate = (v) => v < 1024 ? `${Math.round(v)} B/s` : `${formatBytes(v)}/s`;
var pct = (v) => v == null ? "\u2013" : `${v.toFixed(v < 10 ? 1 : 0)} %`;
function tempTone(c) {
  return c >= 80 ? "text-red-300" : c >= 70 ? "text-amber-300" : "text-white";
}
function barColor(percent) {
  return percent >= 90 ? "#e66767" : percent >= 75 ? "#c98500" : BLUE;
}
function Spark({ values, max, color = BLUE }) {
  const w = 160;
  const h = 36;
  const top = max ?? Math.max(1, ...values) * 1.15;
  const offset = HISTORY - values.length;
  const shifted = values.map((v, i) => `${(i + offset) / Math.max(1, HISTORY - 1) * w},${h - Math.min(v, top) / top * h}`);
  return /* @__PURE__ */ jsxs6("svg", { viewBox: `0 0 ${w} ${h}`, preserveAspectRatio: "none", className: "mt-1 h-9 w-full", "aria-hidden": "true", children: [
    /* @__PURE__ */ jsx7("line", { x1: 0, x2: w, y1: h - 0.5, y2: h - 0.5, stroke: "var(--color-line-strong)" }),
    shifted.length > 1 && /* @__PURE__ */ jsxs6(Fragment4, { children: [
      /* @__PURE__ */ jsx7("polygon", { points: `${shifted[0].split(",")[0]},${h} ${shifted.join(" ")} ${w},${h}`, fill: color, opacity: 0.15 }),
      /* @__PURE__ */ jsx7("polyline", { points: shifted.join(" "), fill: "none", stroke: color, strokeWidth: 1.5, vectorEffect: "non-scaling-stroke" })
    ] })
  ] });
}
function Tile({ label, value, sub, spark, children }) {
  return /* @__PURE__ */ jsxs6("div", { className: "panel p-3", children: [
    /* @__PURE__ */ jsx7("p", { className: "text-xs opacity-50", children: label }),
    /* @__PURE__ */ jsx7("p", { className: "text-xl font-semibold tabular-nums", children: value }),
    sub && /* @__PURE__ */ jsx7("p", { className: "truncate text-[11px] opacity-60", children: sub }),
    children,
    spark
  ] });
}
function Meter({ percent }) {
  return /* @__PURE__ */ jsx7("div", { className: "h-1.5 w-full overflow-hidden rounded bg-white/10", children: /* @__PURE__ */ jsx7("div", { className: "h-full rounded", ref: styleRef({ width: `${Math.min(100, Math.max(0, percent))}%`, background: barColor(percent) }) }) });
}
function Section({ title, children, extra }) {
  return /* @__PURE__ */ jsxs6("section", { className: "panel p-4", children: [
    /* @__PURE__ */ jsxs6("div", { className: "mb-2 flex items-center gap-2", children: [
      /* @__PURE__ */ jsx7("h3", { className: "text-xs font-semibold opacity-70", children: title }),
      extra
    ] }),
    children
  ] });
}
var EMPTY_HISTORY = { cpu: [], mem: [], disk: [], netIn: [], netOut: [], temp: [] };
function push(list, value) {
  if (value === void 0) return list;
  const next = [...list, value];
  return next.length > HISTORY ? next.slice(next.length - HISTORY) : next;
}
function LiveView({ hostId, fetchLive }) {
  const [data, setData] = useState4(null);
  const [error, setError] = useState4(null);
  const [paused, setPaused] = useState4(false);
  const [updatedAt, setUpdatedAt] = useState4(null);
  const [history, setHistory] = useState4(EMPTY_HISTORY);
  const [procSort, setProcSort] = useState4("cpu");
  const [showVirtual, setShowVirtual] = useState4(false);
  useEffect5(() => {
    setData(null);
    setError(null);
    setHistory(EMPTY_HISTORY);
    setUpdatedAt(null);
    setPaused(false);
  }, [hostId]);
  useEffect5(() => {
    if (paused) return;
    let cancelled = false;
    let busy = false;
    let failed = false;
    async function tick() {
      if (busy || failed || typeof document !== "undefined" && document.hidden) return;
      busy = true;
      try {
        const live = await fetchLive(hostId);
        if (cancelled) return;
        setData(live);
        setError(null);
        setUpdatedAt(/* @__PURE__ */ new Date());
        const physical2 = live.network.filter((n) => !n.virtual);
        setHistory((h) => ({
          cpu: push(h.cpu, live.cpu.total?.percent),
          mem: push(h.mem, live.memory ? 100 * live.memory.used / live.memory.total : void 0),
          disk: push(h.disk, live.disks.length ? Math.max(...live.disks.map((d) => d.busy_percent)) : void 0),
          netIn: push(h.netIn, physical2.reduce((a, n) => a + n.rx_bps, 0)),
          netOut: push(h.netOut, physical2.reduce((a, n) => a + n.tx_bps, 0)),
          temp: push(h.temp, live.temperatures.length ? Math.max(...live.temperatures.map((t) => t.celsius)) : void 0)
        }));
      } catch (err) {
        if (!cancelled) {
          failed = true;
          setError(err instanceof Error ? err : new Error(String(err)));
          setPaused(true);
        }
      } finally {
        busy = false;
      }
    }
    void tick();
    const timer = setInterval(() => void tick(), POLL_MS);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [hostId, paused, fetchLive]);
  const controls = /* @__PURE__ */ jsxs6("div", { className: "mb-3 flex flex-wrap items-center gap-3 text-xs", children: [
    /* @__PURE__ */ jsx7("button", { type: "button", onClick: () => {
      setError(null);
      setPaused((p) => !p);
    }, className: "rounded bg-white/10 px-2 py-1 hover:bg-white/20", children: error ? "Erneut versuchen" : paused ? "Fortsetzen" : "Pausieren" }),
    /* @__PURE__ */ jsxs6("span", { className: "opacity-50", children: [
      paused ? "angehalten" : "aktualisiert alle 3 s",
      updatedAt ? ` \xB7 Stand ${updatedAt.toLocaleTimeString("de-DE")}` : ""
    ] }),
    error && /* @__PURE__ */ jsxs6("div", { role: "alert", className: "w-full space-y-2 text-red-400", children: [
      /* @__PURE__ */ jsxs6("p", { children: [
        "Live-Abfrage angehalten: ",
        error.message
      ] }),
      error instanceof SystemQueryError && (error.status === 409 || error.status === 502) ? /* @__PURE__ */ jsxs6(Fragment4, { children: [
        /* @__PURE__ */ jsx7("p", { children: "Pr\xFCfe den SSH-Zugang unter Einstellungen \u2192 Server & Zug\xE4nge und versuche es danach erneut." }),
        /* @__PURE__ */ jsx7(SettingsLink, { to: "/settings/hosts", permission: "hosts.write", variant: "secondary", children: "Server & Zug\xE4nge \xF6ffnen" })
      ] }) : /* @__PURE__ */ jsx7("p", { children: "Versuche die Abfrage erneut." })
    ] })
  ] });
  if (!data) {
    return /* @__PURE__ */ jsxs6("div", { "data-testid": "live-view", children: [
      controls,
      !error && /* @__PURE__ */ jsx7("p", { className: "text-sm opacity-60", children: "Messe \u2026 (die Raten brauchen eine Sekunde Messzeit)" })
    ] });
  }
  const { cpu, memory } = data;
  const physical = data.network.filter((n) => !n.virtual);
  const nics = showVirtual ? data.network : physical;
  const netIn = physical.reduce((a, n) => a + n.rx_bps, 0);
  const netOut = physical.reduce((a, n) => a + n.tx_bps, 0);
  const diskBusy = data.disks.length ? Math.max(...data.disks.map((d) => d.busy_percent)) : null;
  const hottest = data.temperatures.length ? Math.max(...data.temperatures.map((t) => t.celsius)) : null;
  const procs = [...data.processes].sort((a, b) => procSort === "cpu" ? b.cpu_percent - a.cpu_percent || b.mem_bytes - a.mem_bytes : b.mem_bytes - a.mem_bytes);
  const freqs = cpu.per_core.map((c) => c.freq_mhz).filter((f) => f != null);
  const frequencySummary = freqs.length ? `Takt: Durchschnitt ${Math.round(freqs.reduce((sum, f) => sum + f, 0) / freqs.length)} MHz, min ${Math.round(Math.min(...freqs))}, max ${Math.round(Math.max(...freqs))}` : "Takt nicht verf\xFCgbar";
  return /* @__PURE__ */ jsxs6("div", { className: "space-y-4", "data-testid": "live-view", children: [
    controls,
    data.throttled && data.throttled.flags.length > 0 && /* @__PURE__ */ jsxs6("p", { className: "panel px-3 py-2 text-sm text-amber-300", "data-testid": "throttled", children: [
      "Raspberry Pi meldet: ",
      data.throttled.flags.join(", "),
      " (",
      data.throttled.raw,
      ") \u2013 meist ein zu schwaches Netzteil oder Hitze."
    ] }),
    /* @__PURE__ */ jsxs6("div", { className: "grid grid-cols-2 gap-3 lg:grid-cols-5", children: [
      /* @__PURE__ */ jsx7(Tile, { label: "CPU", value: cpu.total ? pct(cpu.total.percent) : "Messung nicht verf\xFCgbar", sub: `${cpu.cores} Kerne`, spark: /* @__PURE__ */ jsx7(Spark, { values: history.cpu, max: 100 }), children: /* @__PURE__ */ jsx7("p", { className: "mt-1 text-sm tabular-nums", children: frequencySummary }) }),
      /* @__PURE__ */ jsx7(Tile, { label: "Arbeitsspeicher", value: memory ? pct(100 * memory.used / memory.total) : "\u2013", sub: memory ? `${formatBytes(memory.used)} von ${formatBytes(memory.total)}` : void 0, spark: /* @__PURE__ */ jsx7(Spark, { values: history.mem, max: 100 }) }),
      /* @__PURE__ */ jsx7(Tile, { label: "Datentr\xE4ger aktiv", value: pct(diskBusy), sub: data.disks.map((d) => d.name).join(", ") || "keine", spark: /* @__PURE__ */ jsx7(Spark, { values: history.disk, max: 100 }) }),
      /* @__PURE__ */ jsx7(Tile, { label: "Netzwerk", value: rate(netIn + netOut), sub: `\u2193 ${rate(netIn)} \xB7 \u2191 ${rate(netOut)}`, spark: /* @__PURE__ */ jsx7(Spark, { values: history.netIn, color: BLUE }) }),
      /* @__PURE__ */ jsx7(Tile, { label: "Temperatur", value: hottest != null ? `${hottest.toFixed(1)} \xB0C` : "\u2013", sub: hottest != null ? "h\xF6chster Sensor" : "keine Sensoren", spark: /* @__PURE__ */ jsx7(Spark, { values: history.temp, color: ORANGE }) })
    ] }),
    /* @__PURE__ */ jsxs6("div", { className: "grid gap-4 xl:grid-cols-2", children: [
      /* @__PURE__ */ jsxs6(Section, { title: "Prozessor", extra: /* @__PURE__ */ jsx7("span", { className: "text-[11px] opacity-50", children: cpu.model ?? "" }), children: [
        cpu.total && /* @__PURE__ */ jsxs6("p", { className: "mb-3 text-xs opacity-80", "data-testid": "cpu-breakdown", children: [
          "Benutzer ",
          pct(cpu.total.user),
          " \xB7 System ",
          pct(cpu.total.system),
          " \xB7 Warten auf I/O ",
          pct(cpu.total.iowait),
          cpu.total.steal > 0 ? ` \xB7 Steal ${pct(cpu.total.steal)}` : "",
          " \xB7 Last ",
          cpu.load.length ? cpu.load.map((l) => l.toFixed(2)).join(" / ") : "nicht verf\xFCgbar",
          " \xB7 l\xE4uft seit ",
          formatUptime(data.uptime_s)
        ] }),
        /* @__PURE__ */ jsx7("div", { className: "grid grid-cols-2 gap-2 sm:grid-cols-4", "data-testid": "cores", children: cpu.per_core.map((core) => /* @__PURE__ */ jsxs6("div", { className: "rounded-lg bg-white/[0.04] p-2", children: [
          /* @__PURE__ */ jsxs6("div", { className: "flex items-baseline justify-between text-[11px]", children: [
            /* @__PURE__ */ jsxs6("span", { className: "opacity-60", children: [
              "Kern ",
              core.id
            ] }),
            /* @__PURE__ */ jsx7("span", { className: "font-semibold tabular-nums", children: core.percent != null ? pct(core.percent) : "Messung nicht verf\xFCgbar" })
          ] }),
          /* @__PURE__ */ jsx7(Meter, { percent: core.percent ?? 0 }),
          core.freq_mhz != null && /* @__PURE__ */ jsxs6("p", { className: "mt-1 text-sm tabular-nums", children: [
            core.freq_mhz,
            " MHz"
          ] })
        ] }, core.id)) })
      ] }),
      /* @__PURE__ */ jsx7(Section, { title: "Arbeitsspeicher", children: memory ? /* @__PURE__ */ jsxs6(Fragment4, { children: [
        /* @__PURE__ */ jsxs6("div", { className: "mb-2 flex h-3 w-full overflow-hidden rounded bg-white/10", "data-testid": "mem-bar", "aria-label": "Aufteilung des Arbeitsspeichers", children: [
          /* @__PURE__ */ jsx7("div", { ref: styleRef({ width: `${100 * memory.used / memory.total}%`, background: BLUE }), title: "belegt" }),
          /* @__PURE__ */ jsx7("div", { ref: styleRef({ width: `${100 * (memory.cached ?? 0) / memory.total}%`, background: "#199e70" }), title: "Cache" }),
          /* @__PURE__ */ jsx7("div", { ref: styleRef({ width: `${100 * (memory.buffers ?? 0) / memory.total}%`, background: "#c98500" }), title: "Puffer" })
        ] }),
        /* @__PURE__ */ jsxs6("dl", { className: "grid grid-cols-2 gap-x-4 gap-y-1 text-xs sm:grid-cols-3", children: [
          /* @__PURE__ */ jsxs6("div", { children: [
            /* @__PURE__ */ jsxs6("dt", { className: "opacity-50", children: [
              /* @__PURE__ */ jsx7("span", { className: "mr-1 inline-block h-2 w-2 rounded-sm", ref: styleRef({ background: BLUE }) }),
              "belegt"
            ] }),
            /* @__PURE__ */ jsx7("dd", { className: "tabular-nums", children: formatBytes(memory.used) })
          ] }),
          /* @__PURE__ */ jsxs6("div", { children: [
            /* @__PURE__ */ jsxs6("dt", { className: "opacity-50", children: [
              /* @__PURE__ */ jsx7("span", { className: "mr-1 inline-block h-2 w-2 rounded-sm", ref: styleRef({ background: "#199e70" }) }),
              "Cache"
            ] }),
            /* @__PURE__ */ jsx7("dd", { className: "tabular-nums", children: formatBytes(memory.cached) })
          ] }),
          /* @__PURE__ */ jsxs6("div", { children: [
            /* @__PURE__ */ jsxs6("dt", { className: "opacity-50", children: [
              /* @__PURE__ */ jsx7("span", { className: "mr-1 inline-block h-2 w-2 rounded-sm", ref: styleRef({ background: "#c98500" }) }),
              "Puffer"
            ] }),
            /* @__PURE__ */ jsx7("dd", { className: "tabular-nums", children: formatBytes(memory.buffers) })
          ] }),
          /* @__PURE__ */ jsxs6("div", { children: [
            /* @__PURE__ */ jsx7("dt", { className: "opacity-50", children: "verf\xFCgbar" }),
            /* @__PURE__ */ jsx7("dd", { className: "tabular-nums", children: formatBytes(memory.available) })
          ] }),
          /* @__PURE__ */ jsxs6("div", { children: [
            /* @__PURE__ */ jsx7("dt", { className: "opacity-50", children: "gemeinsam" }),
            /* @__PURE__ */ jsx7("dd", { className: "tabular-nums", children: formatBytes(memory.shared) })
          ] }),
          /* @__PURE__ */ jsxs6("div", { children: [
            /* @__PURE__ */ jsx7("dt", { className: "opacity-50", children: "gesamt" }),
            /* @__PURE__ */ jsx7("dd", { className: "tabular-nums", children: formatBytes(memory.total) })
          ] })
        ] }),
        memory.swap_total ? /* @__PURE__ */ jsxs6("div", { className: "mt-3 text-xs", children: [
          /* @__PURE__ */ jsxs6("div", { className: "mb-1 flex justify-between", children: [
            /* @__PURE__ */ jsx7("span", { className: "opacity-60", children: "Swap" }),
            /* @__PURE__ */ jsxs6("span", { className: "tabular-nums", children: [
              formatBytes(memory.swap_used),
              " von ",
              formatBytes(memory.swap_total)
            ] })
          ] }),
          /* @__PURE__ */ jsx7(Meter, { percent: 100 * (memory.swap_used ?? 0) / memory.swap_total })
        ] }) : /* @__PURE__ */ jsx7("p", { className: "mt-3 text-xs opacity-50", children: "Kein Swap eingerichtet." })
      ] }) : /* @__PURE__ */ jsx7("p", { className: "text-sm opacity-50", children: "Keine Angaben." }) }),
      /* @__PURE__ */ jsxs6(Section, { title: "Sensoren", children: [
        data.temperatures.length === 0 && data.fans.length === 0 ? /* @__PURE__ */ jsx7("p", { className: "text-sm opacity-50", children: "Dieser Server meldet keine Sensoren (bei VMs normal)." }) : /* @__PURE__ */ jsx7("table", { role: "table", className: `${CARD_TABLE} text-left`, "data-testid": "sensors", children: /* @__PURE__ */ jsxs6("tbody", { role: "rowgroup", className: CARD_BODY, children: [
          data.temperatures.map((t) => /* @__PURE__ */ jsxs6("tr", { role: "row", className: CARD_ROW, children: [
            /* @__PURE__ */ jsx7("td", { role: "cell", className: `${CARD_CELL_PLAIN} min-w-0 [overflow-wrap:anywhere] py-1 sm:py-1 opacity-70`, children: t.label }),
            /* @__PURE__ */ jsx7("td", { "data-label": "Quelle", role: "cell", className: `${CARD_CELL} min-w-0 [overflow-wrap:anywhere] py-1 sm:py-1 text-xs opacity-40`, children: t.source }),
            /* @__PURE__ */ jsxs6("td", { "data-label": "Wert", role: "cell", className: `${CARD_CELL} min-w-0 [overflow-wrap:anywhere] py-1 sm:py-1 sm:text-right font-semibold tabular-nums ${tempTone(t.celsius)}`, children: [
              t.celsius.toFixed(1),
              " \xB0C"
            ] })
          ] }, `${t.source}-${t.label}`)),
          data.fans.map((f) => /* @__PURE__ */ jsxs6("tr", { role: "row", className: CARD_ROW, children: [
            /* @__PURE__ */ jsx7("td", { role: "cell", className: `${CARD_CELL_PLAIN} min-w-0 [overflow-wrap:anywhere] py-1 sm:py-1 opacity-70`, children: f.label }),
            /* @__PURE__ */ jsx7("td", { "data-label": "Quelle", role: "cell", className: `${CARD_CELL} min-w-0 [overflow-wrap:anywhere] py-1 sm:py-1 text-xs opacity-40`, children: "L\xFCfter" }),
            /* @__PURE__ */ jsxs6("td", { "data-label": "Wert", role: "cell", className: `${CARD_CELL} min-w-0 [overflow-wrap:anywhere] py-1 sm:py-1 sm:text-right font-semibold tabular-nums`, children: [
              f.rpm,
              " U/min"
            ] })
          ] }, f.label))
        ] }) }),
        data.temperatures.length > 0 && /* @__PURE__ */ jsx7("div", { className: "mt-3 border-t border-white/5 pt-3", children: /* @__PURE__ */ jsx7(TempLimit, { hostId }) })
      ] }),
      /* @__PURE__ */ jsx7(Section, { title: "Datentr\xE4ger", children: data.disks.length === 0 ? /* @__PURE__ */ jsx7("p", { className: "text-sm opacity-50", children: "Keine physischen Datentr\xE4ger erkannt." }) : /* @__PURE__ */ jsxs6("table", { role: "table", className: `${CARD_TABLE} text-left`, "data-testid": "live-disks", children: [
        /* @__PURE__ */ jsx7("thead", { role: "rowgroup", className: CARD_HEAD, children: /* @__PURE__ */ jsxs6("tr", { className: "text-left text-xs opacity-50", children: [
          /* @__PURE__ */ jsx7("th", { className: "py-1 font-normal", children: "Ger\xE4t" }),
          /* @__PURE__ */ jsx7("th", { className: "py-1 text-right font-normal", children: "Lesen" }),
          /* @__PURE__ */ jsx7("th", { className: "py-1 text-right font-normal", children: "Schreiben" }),
          /* @__PURE__ */ jsx7("th", { className: "py-1 text-right font-normal", children: "IOPS l/s" }),
          /* @__PURE__ */ jsx7("th", { className: "w-28 py-1 pl-3 font-normal", children: "Aktiv" })
        ] }) }),
        /* @__PURE__ */ jsx7("tbody", { role: "rowgroup", className: CARD_BODY, children: data.disks.map((d) => /* @__PURE__ */ jsxs6("tr", { role: "row", className: CARD_ROW, children: [
          /* @__PURE__ */ jsx7("td", { role: "cell", className: `${CARD_CELL_PLAIN} min-w-0 [overflow-wrap:anywhere] py-1 sm:py-1 font-mono text-xs`, children: d.name }),
          /* @__PURE__ */ jsx7("td", { "data-label": "Lesen", role: "cell", className: `${CARD_CELL} min-w-0 [overflow-wrap:anywhere] py-1 sm:py-1 sm:text-right tabular-nums`, children: rate(d.read_bps) }),
          /* @__PURE__ */ jsx7("td", { "data-label": "Schreiben", role: "cell", className: `${CARD_CELL} min-w-0 [overflow-wrap:anywhere] py-1 sm:py-1 sm:text-right tabular-nums`, children: rate(d.write_bps) }),
          /* @__PURE__ */ jsxs6("td", { "data-label": "IOPS l/s", role: "cell", className: `${CARD_CELL} min-w-0 [overflow-wrap:anywhere] py-1 sm:py-1 sm:text-right tabular-nums`, children: [
            d.read_iops.toFixed(0),
            " / ",
            d.write_iops.toFixed(0)
          ] }),
          /* @__PURE__ */ jsx7("td", { "data-label": "Aktiv", role: "cell", className: `${CARD_CELL} min-w-0 [overflow-wrap:anywhere] py-1 sm:py-1 sm:pl-3`, children: /* @__PURE__ */ jsxs6("div", { className: "flex items-center gap-2", children: [
            /* @__PURE__ */ jsx7(Meter, { percent: d.busy_percent }),
            /* @__PURE__ */ jsx7("span", { className: "w-14 whitespace-nowrap text-right text-xs tabular-nums", children: pct(d.busy_percent) })
          ] }) })
        ] }, d.name)) })
      ] }) })
    ] }),
    /* @__PURE__ */ jsx7(
      Section,
      {
        title: "Netzwerk",
        extra: data.network.some((n) => n.virtual) ? /* @__PURE__ */ jsxs6("label", { className: "ml-auto flex items-center gap-1 text-[11px] opacity-70", children: [
          /* @__PURE__ */ jsx7("input", { type: "checkbox", checked: showVirtual, onChange: (e) => setShowVirtual(e.target.checked) }),
          " virtuelle Schnittstellen zeigen"
        ] }) : void 0,
        children: /* @__PURE__ */ jsxs6("table", { role: "table", className: `${CARD_TABLE} text-left`, "data-testid": "live-network", children: [
          /* @__PURE__ */ jsx7("thead", { role: "rowgroup", className: CARD_HEAD, children: /* @__PURE__ */ jsxs6("tr", { className: "text-left text-xs opacity-50", children: [
            /* @__PURE__ */ jsx7("th", { className: "py-1 font-normal", children: "Schnittstelle" }),
            /* @__PURE__ */ jsx7("th", { className: "py-1 font-normal", children: "Status" }),
            /* @__PURE__ */ jsx7("th", { className: "py-1 text-right font-normal", children: "Empfangen" }),
            /* @__PURE__ */ jsx7("th", { className: "py-1 text-right font-normal", children: "Gesendet" }),
            /* @__PURE__ */ jsx7("th", { className: "py-1 text-right font-normal", children: "Gesamt \u2193 / \u2191" }),
            /* @__PURE__ */ jsx7("th", { className: "py-1 text-right font-normal", title: "\xDCbertragungsfehler / vom System verworfene Pakete", children: "Fehler / verworfen" })
          ] }) }),
          /* @__PURE__ */ jsx7("tbody", { role: "rowgroup", className: CARD_BODY, children: nics.map((n) => /* @__PURE__ */ jsxs6("tr", { role: "row", className: `${CARD_ROW} ${n.virtual ? "opacity-60" : ""}`, children: [
            /* @__PURE__ */ jsx7("td", { role: "cell", className: `${CARD_CELL_PLAIN} min-w-0 [overflow-wrap:anywhere] py-1 sm:py-1 font-mono text-xs`, children: n.name }),
            /* @__PURE__ */ jsxs6("td", { "data-label": "Status", role: "cell", className: `${CARD_CELL} min-w-0 [overflow-wrap:anywhere] py-1 sm:py-1 text-xs`, children: [
              n.state === "up" ? "verbunden" : n.state ?? "?",
              n.speed_mbps ? ` \xB7 ${n.speed_mbps >= 1e3 ? `${n.speed_mbps / 1e3} Gbit/s` : `${n.speed_mbps} Mbit/s`}` : ""
            ] }),
            /* @__PURE__ */ jsx7("td", { "data-label": "Empfangen", role: "cell", className: `${CARD_CELL} min-w-0 [overflow-wrap:anywhere] py-1 sm:py-1 sm:text-right tabular-nums`, children: rate(n.rx_bps) }),
            /* @__PURE__ */ jsx7("td", { "data-label": "Gesendet", role: "cell", className: `${CARD_CELL} min-w-0 [overflow-wrap:anywhere] py-1 sm:py-1 sm:text-right tabular-nums`, children: rate(n.tx_bps) }),
            /* @__PURE__ */ jsxs6("td", { "data-label": "Gesamt \u2193 / \u2191", role: "cell", className: `${CARD_CELL} min-w-0 [overflow-wrap:anywhere] py-1 sm:py-1 sm:text-right text-xs tabular-nums opacity-70`, children: [
              formatBytes(n.rx_total),
              " / ",
              formatBytes(n.tx_total)
            ] }),
            /* @__PURE__ */ jsxs6("td", { "data-label": "Fehler / verworfen", role: "cell", className: `${CARD_CELL} min-w-0 [overflow-wrap:anywhere] py-1 sm:py-1 sm:text-right text-xs tabular-nums`, children: [
              /* @__PURE__ */ jsx7("span", { className: n.errors > 0 ? "text-amber-300" : "opacity-50", children: n.errors }),
              /* @__PURE__ */ jsxs6("span", { className: "opacity-40", children: [
                " / ",
                n.drops
              ] })
            ] })
          ] }, n.name)) })
        ] })
      }
    ),
    /* @__PURE__ */ jsxs6(Section, { title: "Dateisysteme", children: [
      /* @__PURE__ */ jsx7("table", { role: "table", className: `${CARD_TABLE} text-left`, "data-testid": "live-filesystems", children: /* @__PURE__ */ jsx7("tbody", { role: "rowgroup", className: CARD_BODY, children: data.filesystems.map((f) => /* @__PURE__ */ jsxs6("tr", { role: "row", className: CARD_ROW, children: [
        /* @__PURE__ */ jsx7("td", { role: "cell", className: `${CARD_CELL_PLAIN} min-w-0 [overflow-wrap:anywhere] py-1 sm:py-1 font-mono text-xs`, children: f.mount }),
        /* @__PURE__ */ jsxs6("td", { "data-label": "Ger\xE4t", role: "cell", className: `${CARD_CELL} min-w-0 [overflow-wrap:anywhere] py-1 sm:py-1 text-xs opacity-50`, children: [
          f.device,
          " \xB7 ",
          f.fstype
        ] }),
        /* @__PURE__ */ jsx7("td", { "data-label": "Belegung", role: "cell", className: `${CARD_CELL} min-w-0 [overflow-wrap:anywhere] w-full sm:w-48 sm:py-1`, children: /* @__PURE__ */ jsx7(Meter, { percent: f.percent }) }),
        /* @__PURE__ */ jsxs6("td", { "data-label": "Verwendet", role: "cell", className: `${CARD_CELL} min-w-0 [overflow-wrap:anywhere] py-1 sm:py-1 sm:pl-3 sm:text-right text-xs tabular-nums`, children: [
          formatBytes(f.used),
          " / ",
          formatBytes(f.size),
          " (",
          f.percent.toFixed(0),
          " %)"
        ] })
      ] }, `${f.device}-${f.mount}`)) }) }),
      data.df_failed && /* @__PURE__ */ jsx7("p", { className: "mt-2 text-sm text-amber-300", "data-testid": "live-df-timeout", children: dfFailedText(data.df_status) }),
      (data.network_mounts?.length ?? 0) > 0 && /* @__PURE__ */ jsx7("ul", { className: "mt-2 text-xs opacity-70", "data-testid": "live-network-mounts", children: data.network_mounts?.map((m) => /* @__PURE__ */ jsxs6("li", { children: [
        m.mount,
        " \xB7 ",
        m.device,
        " \xB7 ",
        m.fstype,
        ": Netzlaufwerk, Belegung nicht gemessen"
      ] }, m.mount)) })
    ] }),
    /* @__PURE__ */ jsxs6(
      Section,
      {
        title: `Prozesse (${data.process_count})`,
        extra: /* @__PURE__ */ jsxs6("div", { className: "ml-auto flex gap-1 text-[11px]", role: "group", "aria-label": "Sortierung", children: [
          /* @__PURE__ */ jsx7("button", { type: "button", "aria-pressed": procSort === "cpu", onClick: () => setProcSort("cpu"), className: `rounded px-2 py-0.5 ${procSort === "cpu" ? "bg-white/15" : "opacity-60 hover:opacity-100"}`, children: "nach CPU" }),
          /* @__PURE__ */ jsx7("button", { type: "button", "aria-pressed": procSort === "mem", onClick: () => setProcSort("mem"), className: `rounded px-2 py-0.5 ${procSort === "mem" ? "bg-white/15" : "opacity-60 hover:opacity-100"}`, children: "nach RAM" })
        ] }),
        children: [
          /* @__PURE__ */ jsxs6("table", { role: "table", className: `${CARD_TABLE} text-left`, "data-testid": "processes", children: [
            /* @__PURE__ */ jsx7("thead", { role: "rowgroup", className: CARD_HEAD, children: /* @__PURE__ */ jsxs6("tr", { className: "text-left text-xs opacity-50", children: [
              /* @__PURE__ */ jsx7("th", { className: "py-1 font-normal", children: "PID" }),
              /* @__PURE__ */ jsx7("th", { className: "py-1 font-normal", children: "Name" }),
              /* @__PURE__ */ jsx7("th", { className: "py-1 font-normal", children: "Benutzer" }),
              /* @__PURE__ */ jsx7("th", { className: "py-1 text-right font-normal", children: "CPU" }),
              /* @__PURE__ */ jsx7("th", { className: "py-1 text-right font-normal", children: "RAM" })
            ] }) }),
            /* @__PURE__ */ jsx7("tbody", { role: "rowgroup", className: CARD_BODY, children: procs.slice(0, 15).map((p) => /* @__PURE__ */ jsxs6("tr", { role: "row", className: CARD_ROW, children: [
              /* @__PURE__ */ jsx7("td", { role: "cell", className: `${CARD_CELL_PLAIN} min-w-0 [overflow-wrap:anywhere] py-1 sm:py-1 font-mono text-xs opacity-60`, children: p.pid }),
              /* @__PURE__ */ jsx7("td", { "data-label": "Name", role: "cell", className: `${CARD_CELL} min-w-0 [overflow-wrap:anywhere] py-1 sm:py-1`, children: p.name }),
              /* @__PURE__ */ jsx7("td", { "data-label": "Benutzer", role: "cell", className: `${CARD_CELL} min-w-0 [overflow-wrap:anywhere] py-1 sm:py-1 text-xs opacity-60`, children: p.user ?? "?" }),
              /* @__PURE__ */ jsxs6("td", { "data-label": "CPU", role: "cell", className: `${CARD_CELL} min-w-0 [overflow-wrap:anywhere] py-1 sm:py-1 sm:text-right tabular-nums`, children: [
                p.cpu_percent.toFixed(1),
                " %"
              ] }),
              /* @__PURE__ */ jsx7("td", { "data-label": "RAM", role: "cell", className: `${CARD_CELL} min-w-0 [overflow-wrap:anywhere] py-1 sm:py-1 sm:text-right tabular-nums`, children: formatBytes(p.mem_bytes) })
            ] }, p.pid)) })
          ] }),
          /* @__PURE__ */ jsxs6("p", { className: "mt-2 text-[11px] opacity-40", children: [
            "CPU wie im Task-Manager: Anteil an allen ",
            cpu.cores,
            " Kernen, gemessen \xFCber ",
            data.interval_s.toFixed(1),
            " s."
          ] })
        ]
      }
    )
  ] });
}

// src/ServiceWatch.tsx
import { useEffect as useEffect6, useState as useState5 } from "react";
import { Fragment as Fragment5, jsx as jsx8, jsxs as jsxs7 } from "react/jsx-runtime";
function ServiceWatch({ hostId, units }) {
  const [config, setConfig] = useState5(null);
  const [selected, setSelected] = useState5([]);
  const [extra, setExtra] = useState5("");
  const [busy, setBusy] = useState5(false);
  const [error, setError] = useState5(null);
  const [saved, setSaved] = useState5(false);
  const [reload, setReload] = useState5(0);
  const canChange = deck().hasPermission("settings.write");
  const url = `/ext/system/hosts/${encodeURIComponent(hostId)}/service-watch`;
  useEffect6(() => {
    let current = true;
    setConfig(null);
    setError(null);
    setSaved(false);
    setExtra("");
    fetchJson(url).then((out) => {
      if (current) {
        setConfig(out);
        setSelected(out.units);
      }
    }).catch((err) => {
      if (current) setError(errorMessage(err));
    });
    return () => {
      current = false;
    };
  }, [url, reload]);
  async function save() {
    setBusy(true);
    setError(null);
    setSaved(false);
    try {
      const out = await fetchJson(url, {
        method: "PUT",
        body: JSON.stringify({ units: selected })
      });
      setConfig(out);
      setSelected(out.units);
      setSaved(true);
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  }
  const available = [.../* @__PURE__ */ new Set([...units.filter((u) => u.endsWith(".service")), ...selected])].sort();
  const validExtra = /^[A-Za-z0-9][A-Za-z0-9_.@:\\-]{0,246}\.service$/.test(extra.trim());
  return /* @__PURE__ */ jsxs7("div", { className: "mt-4 text-sm", "data-testid": "service-watch", children: [
    /* @__PURE__ */ jsx8("h4", { className: "font-semibold", children: "Dienste \xFCberwachen" }),
    /* @__PURE__ */ jsx8("p", { className: "mt-1 text-xs opacity-70", children: "W\xE4hle nur Dienste aus, die immer laufen m\xFCssen. Deck meldet Ausfall und R\xFCckkehr. Auch ein bereits ausgefallener Dienst wird bei der ersten Pr\xFCfung gemeldet." }),
    config && /* @__PURE__ */ jsxs7("p", { className: "mt-1 text-xs opacity-70", children: [
      config.excluded && "Dieser Server ist in den Moduleinstellungen unter \u201EServer ohne Warnungen\u201C ausgeschlossen.",
      !config.excluded && !config.enabled && "Die Dienstpr\xFCfung ist in den Moduleinstellungen ausgeschaltet.",
      !config.excluded && config.enabled && `Pr\xFCfung alle ${config.interval_min} Minute(n). Im Wartungsfenster gibt es keinen Push. Bleibt ein Ausfall bestehen, meldet Deck ihn danach.`
    ] }),
    error && /* @__PURE__ */ jsx8(Notice, { kind: "error", text: error, onClose: () => setError(null) }),
    saved && /* @__PURE__ */ jsx8(Notice, { kind: "ok", text: "Auswahl gespeichert.", onClose: () => setSaved(false) }),
    !config && !error && /* @__PURE__ */ jsx8("p", { className: "mt-2 opacity-60", children: "Lade die Dienstauswahl \u2026" }),
    !config && error && /* @__PURE__ */ jsx8(Button, { onClick: () => setReload((n) => n + 1), children: "Erneut versuchen" }),
    config && /* @__PURE__ */ jsxs7(Fragment5, { children: [
      /* @__PURE__ */ jsxs7("div", { className: "my-2 max-h-60 overflow-y-auto", children: [
        available.map((unit) => /* @__PURE__ */ jsxs7("label", { className: "flex items-center gap-2 py-1", children: [
          /* @__PURE__ */ jsx8(
            "input",
            {
              type: "checkbox",
              checked: selected.includes(unit),
              disabled: !canChange || busy,
              onChange: (e) => {
                setSelected((value) => e.target.checked ? [...value, unit] : value.filter((u) => u !== unit));
                setSaved(false);
              }
            }
          ),
          /* @__PURE__ */ jsx8("span", { className: "break-all", children: unit })
        ] }, unit)),
        available.length === 0 && /* @__PURE__ */ jsx8("p", { className: "opacity-60", children: "Noch keine Dienste ausgew\xE4hlt." })
      ] }),
      canChange && /* @__PURE__ */ jsxs7(Fragment5, { children: [
        /* @__PURE__ */ jsxs7("div", { className: "flex flex-wrap items-end gap-2", children: [
          /* @__PURE__ */ jsx8(Field, { label: "Weiterer Dienst", className: "min-w-0 flex-1", children: /* @__PURE__ */ jsx8(
            "input",
            {
              value: extra,
              disabled: busy,
              placeholder: "nginx.service",
              className: inputClass,
              onChange: (e) => setExtra(e.target.value)
            }
          ) }),
          /* @__PURE__ */ jsx8(Button, { disabled: busy || !validExtra || selected.length >= 50, onClick: () => {
            setSelected((value) => [.../* @__PURE__ */ new Set([...value, extra.trim()])]);
            setExtra("");
            setSaved(false);
          }, children: "Hinzuf\xFCgen" })
        ] }),
        /* @__PURE__ */ jsx8("p", { className: "my-2 text-xs opacity-60", children: "Ein gestoppter Dienst fehlt vielleicht in der Liste. Trage dann seinen Namen mit .service ein. H\xF6chstens 50 Dienste je Server." }),
        /* @__PURE__ */ jsx8(Button, { variant: "primary", disabled: busy || selected.length > 50, onClick: () => void save(), children: busy ? "Speichert \u2026" : "Auswahl speichern" })
      ] })
    ] })
  ] });
}

// src/AlarmRules.tsx
import { useEffect as useEffect7, useState as useState6 } from "react";
import { Fragment as Fragment6, jsx as jsx9, jsxs as jsxs8 } from "react/jsx-runtime";
var labels = { cpu: "CPU", load: "Last je Kern", ram: "RAM", swap: "Swap" };
function AlarmRules({ hostId }) {
  const [scope, setScope] = useState6("host");
  const [out, setOut] = useState6(null);
  const [draft, setDraft] = useState6(null);
  const [error, setError] = useState6(null);
  const [message, setMessage] = useState6(null);
  const [busy, setBusy] = useState6(false);
  const [retry, setRetry] = useState6(0);
  const canChange = deck().hasPermission("settings.write");
  const url = scope === "all" ? "/ext/system/alarm-rules" : `/ext/system/hosts/${encodeURIComponent(hostId)}/alarm-rules`;
  useEffect7(() => {
    let current = true;
    setOut(null);
    setDraft(null);
    setError(null);
    setMessage(null);
    fetchJson(url).then((value) => {
      if (current) {
        setOut(value);
        setDraft(value.rules);
      }
    }).catch((err) => {
      if (current) setError(errorMessage(err));
    });
    return () => {
      current = false;
    };
  }, [url, retry]);
  function change(metric, patch) {
    setDraft((rules) => rules && { ...rules, [metric]: { ...rules[metric], ...patch } });
    setMessage(null);
  }
  async function save(rules) {
    setBusy(true);
    setError(null);
    setMessage(null);
    try {
      const value = await fetchJson(url, { method: "PUT", body: JSON.stringify({ rules }) });
      setOut(value);
      setDraft(value.rules);
      setMessage("Alarm-Regeln gespeichert.");
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  }
  const invalid = draft && Object.entries(draft).some(([metric, rule]) => !Number.isInteger(rule.threshold) || rule.threshold < 1 || rule.threshold > (metric === "load" ? 1e3 : 100) || !Number.isInteger(rule.duration_min) || rule.duration_min < 1 || rule.duration_min > 1440 || !Number.isInteger(rule.recovery) || rule.recovery < 0 || rule.recovery >= rule.threshold);
  return /* @__PURE__ */ jsxs8("div", { className: "panel mb-6 p-3 text-sm", children: [
    /* @__PURE__ */ jsx9(Field, { label: "Regeln bearbeiten f\xFCr", children: /* @__PURE__ */ jsxs8("select", { className: inputClass, value: scope, disabled: busy, onChange: (e) => setScope(e.target.value), children: [
      /* @__PURE__ */ jsx9("option", { value: "host", children: "Diesen Server" }),
      /* @__PURE__ */ jsx9("option", { value: "all", children: "Alle Server (Linux-Vorlage)" })
    ] }) }),
    /* @__PURE__ */ jsx9("p", { className: "my-2 text-xs opacity-70", children: "Die Grenze muss bei jeder Pr\xFCfung mindestens so lange erreicht sein wie angegeben. Fehlende Messwerte unterbrechen die Wartezeit. Last je Kern: 100 % bedeutet eine Last von 4 auf einem Server mit 4 Kernen. RAM z\xE4hlt ohne frei verf\xFCgbaren Zwischenspeicher. Ohne Swap entf\xE4llt die Swap-Regel. Bei Linux-Containern sind CPU und Last nicht verf\xFCgbar. Entwarnung kommt bei oder unter der Entwarnungsgrenze. Wartungsfenster halten Push-Meldungen zur\xFCck, der Verlauf bleibt sichtbar." }),
    error && (out ? /* @__PURE__ */ jsx9(Notice, { kind: "error", text: error }) : /* @__PURE__ */ jsx9(LoadError, { compact: true, what: "Die Alarm-Regeln", error, onRetry: () => setRetry((n) => n + 1) })),
    !out && !error && /* @__PURE__ */ jsx9("p", { children: "Lade die Alarm-Regeln \u2026" }),
    out && draft && /* @__PURE__ */ jsxs8(Fragment6, { children: [
      !out.enabled && /* @__PURE__ */ jsx9("p", { role: "status", children: "Die Alarm-Regeln sind in den Einstellungen von Server-Zustand ausgeschaltet." }),
      /* @__PURE__ */ jsx9("p", { className: "mb-2", children: scope === "all" ? "Diese Vorlage gilt f\xFCr Server ohne eigene Regeln." : out.own ? "Dieser Server nutzt eigene Regeln." : "Dieser Server nutzt die Linux-Vorlage." }),
      /* @__PURE__ */ jsx9("fieldset", { disabled: busy || !canChange, children: Object.keys(labels).map((metric) => {
        const rule = draft[metric];
        return /* @__PURE__ */ jsxs8("div", { className: "mb-3 flex flex-wrap items-end gap-2", children: [
          /* @__PURE__ */ jsxs8("label", { className: "w-32", children: [
            /* @__PURE__ */ jsx9("input", { type: "checkbox", checked: rule.enabled, onChange: (e) => change(metric, { enabled: e.target.checked }) }),
            " ",
            labels[metric]
          ] }),
          /* @__PURE__ */ jsx9(Field, { label: `${labels[metric]} Grenze (%)`, className: "w-36", children: /* @__PURE__ */ jsx9("input", { className: inputClass, type: "number", min: 1, max: metric === "load" ? 1e3 : 100, step: 1, value: Number.isNaN(rule.threshold) ? "" : rule.threshold, onChange: (e) => change(metric, { threshold: e.target.valueAsNumber }) }) }),
          /* @__PURE__ */ jsx9(Field, { label: `${labels[metric]} Mindestdauer (Minuten)`, className: "w-44", children: /* @__PURE__ */ jsx9("input", { className: inputClass, type: "number", min: 1, max: 1440, step: 1, value: Number.isNaN(rule.duration_min) ? "" : rule.duration_min, onChange: (e) => change(metric, { duration_min: e.target.valueAsNumber }) }) }),
          /* @__PURE__ */ jsx9(Field, { label: `${labels[metric]} Meldestufe`, className: "w-36", children: /* @__PURE__ */ jsxs8("select", { className: inputClass, value: rule.severity, onChange: (e) => change(metric, { severity: e.target.value }), children: [
            /* @__PURE__ */ jsx9("option", { value: "info", children: "Info" }),
            /* @__PURE__ */ jsx9("option", { value: "warning", children: "Warnung" }),
            /* @__PURE__ */ jsx9("option", { value: "critical", children: "Kritisch" })
          ] }) }),
          /* @__PURE__ */ jsx9(Field, { label: `${labels[metric]} Entwarnung bis (%)`, className: "w-44", children: /* @__PURE__ */ jsx9("input", { className: inputClass, type: "number", min: 0, max: rule.threshold - 1, step: 1, value: Number.isNaN(rule.recovery) ? "" : rule.recovery, onChange: (e) => change(metric, { recovery: e.target.valueAsNumber }) }) })
        ] }, metric);
      }) }),
      invalid && /* @__PURE__ */ jsx9("p", { role: "alert", children: "Bitte ganze Zahlen eingeben. Entwarnung muss unter der Alarmgrenze liegen. Mindestdauer: 1 bis 1440 Minuten." }),
      canChange && /* @__PURE__ */ jsxs8("div", { className: "flex flex-wrap gap-2", children: [
        /* @__PURE__ */ jsx9(Button, { variant: "primary", disabled: busy || !!invalid || JSON.stringify(draft) === JSON.stringify(out.rules), onClick: () => void save(draft), children: busy ? "Speichert \u2026" : "Alarm-Regeln speichern" }),
        /* @__PURE__ */ jsx9(Button, { disabled: busy || scope === "host" && !out.own, onClick: () => void save(null), children: scope === "all" ? "Linux-Vorlage zur\xFCcksetzen" : "Linux-Vorlage nutzen" })
      ] }),
      message && /* @__PURE__ */ jsx9(Notice, { kind: "ok", text: message })
    ] })
  ] });
}

// src/SystemPage.tsx
import { jsx as jsx10, jsxs as jsxs9 } from "react/jsx-runtime";
var HOST_ID = /^[A-Za-z0-9][A-Za-z0-9_-]*$/;
function tileState(row) {
  if (!row || row.tone === "neutral") return { extra: null, hint: null };
  const load = [
    typeof row.cpu_percent === "number" ? `CPU ${Math.round(row.cpu_percent)} %` : null,
    typeof row.mem_percent === "number" ? `RAM ${Math.round(row.mem_percent)} %` : null
  ].filter(Boolean).join(" \xB7 ");
  const problem = row.tone === "warn" || row.tone === "danger" ? row.summary : null;
  return { extra: load || (problem ? null : row.summary), hint: problem };
}
var TONE_TEXT = { good: "text-emerald-300", warn: "text-amber-300", danger: "text-red-300" };
var TONE_BAR = { good: "bg-emerald-400/70", warn: "bg-amber-400/80", danger: "bg-red-400/80" };
function Bar({ percent, tone }) {
  return /* @__PURE__ */ jsx10("div", { className: "h-1.5 w-full overflow-hidden rounded bg-white/10", children: /* @__PURE__ */ jsx10("div", { className: `h-full ${TONE_BAR[tone] ?? TONE_BAR.good}`, ref: styleRef({ width: `${Math.min(100, Math.max(0, percent))}%` }) }) });
}
function Stat({ label, value, sub, tone }) {
  return /* @__PURE__ */ jsxs9("div", { className: "panel p-3", children: [
    /* @__PURE__ */ jsx10("p", { className: "text-xs opacity-50", children: label }),
    /* @__PURE__ */ jsx10("p", { className: `text-lg font-semibold tabular-nums ${tone && tone !== "good" ? TONE_TEXT[tone] ?? "" : ""}`, children: value }),
    sub && /* @__PURE__ */ jsx10("p", { className: "text-xs opacity-60", children: sub })
  ] });
}
function UnitRow({ unit, tone, canRestart, busy, onRestart }) {
  return /* @__PURE__ */ jsxs9("li", { className: "flex items-center justify-between gap-2 py-0.5", children: [
    /* @__PURE__ */ jsx10("span", { className: `break-words ${tone ?? ""}`, children: unit }),
    canRestart && /* @__PURE__ */ jsx10(Button, { small: true, ariaLabel: `${unit} neu starten`, disabled: busy !== null, onClick: () => onRestart(unit), children: busy === unit ? "Startet neu \u2026" : "Neu starten" })
  ] });
}
function InfoView({ info, canRestart, busyUnit, onRestart, onTempLimitChanged }) {
  const memUsed = info.mem_total != null && info.mem_available != null ? info.mem_total - info.mem_available : null;
  const memPct = memUsed != null && info.mem_total ? 100 * memUsed / info.mem_total : null;
  const swapPct = info.swap_total ? 100 * (info.swap_used ?? 0) / info.swap_total : null;
  const security = (info.updates ?? []).filter((u) => u.security).length;
  const sshSecurity = info.ssh_security_updates ?? [];
  const load = info.load.map((l) => l.toFixed(2)).join(" / ");
  const restartable = new Set(info.restartable_units ?? []);
  return /* @__PURE__ */ jsxs9("div", { "data-testid": "system-info", children: [
    /* @__PURE__ */ jsxs9("p", { className: "mb-4 text-sm opacity-70", children: [
      info.os ?? "Linux",
      " \xB7 Kernel ",
      info.kernel ?? "?",
      " \xB7 ",
      info.arch ?? "?",
      " \xB7 Hostname ",
      info.hostname ?? "?"
    ] }),
    info.findings.length > 0 ? /* @__PURE__ */ jsx10("ul", { className: "panel mb-4 divide-y divide-white/5 text-sm", "data-testid": "findings", children: info.findings.map((f) => /* @__PURE__ */ jsx10("li", { className: `px-3 py-2 ${TONE_TEXT[f.tone] ?? ""}`, children: f.text }, f.text)) }) : /* @__PURE__ */ jsx10("p", { className: "panel mb-4 px-3 py-2 text-sm text-emerald-300", "data-testid": "findings", children: "Alles in Ordnung \u2013 nichts braucht Aufmerksamkeit." }),
    /* @__PURE__ */ jsxs9("div", { className: "mb-6 grid grid-cols-2 gap-3 lg:grid-cols-5", children: [
      /* @__PURE__ */ jsx10(Stat, { label: "L\xE4uft seit", value: formatUptime(info.uptime_s) }),
      /* @__PURE__ */ jsx10(
        Stat,
        {
          label: "CPU",
          value: info.cpu_percent != null ? `${info.cpu_percent.toFixed(0)} %` : "Messung nicht verf\xFCgbar",
          sub: `${info.cpus ?? "?"} Kerne${load ? ` \xB7 Last ${load}` : ""}`
        }
      ),
      /* @__PURE__ */ jsx10(Stat, { label: "RAM", value: memPct != null ? `${memPct.toFixed(0)} %` : "?", sub: `${formatBytes(memUsed)} von ${formatBytes(info.mem_total)}` }),
      /* @__PURE__ */ jsx10(Stat, { label: "Swap", value: swapPct != null ? `${swapPct.toFixed(0)} %` : "keiner", sub: info.swap_total ? `${formatBytes(info.swap_used)} von ${formatBytes(info.swap_total)}` : void 0 }),
      /* @__PURE__ */ jsx10(Stat, { label: "Temperatur", value: info.temperature_c != null ? `${info.temperature_c.toFixed(0)} \xB0C` : "\u2013", tone: info.temperature_tone })
    ] }),
    info.temperature_c != null && /* @__PURE__ */ jsx10("div", { className: "panel mb-6 p-3", children: /* @__PURE__ */ jsx10(TempLimit, { hostId: info.host.id, onChanged: onTempLimitChanged }) }),
    /* @__PURE__ */ jsx10("h3", { className: "mb-2 text-sm font-semibold opacity-70", children: "Dateisysteme" }),
    /* @__PURE__ */ jsxs9("table", { role: "table", className: `${CARD_TABLE} text-left mb-6 w-full text-sm`, "data-testid": "disks", children: [
      /* @__PURE__ */ jsx10("thead", { role: "rowgroup", className: CARD_HEAD, children: /* @__PURE__ */ jsxs9("tr", { className: "border-b border-white/10 text-left text-xs opacity-60", children: [
        /* @__PURE__ */ jsx10("th", { className: "py-1", children: "Einh\xE4ngepunkt" }),
        /* @__PURE__ */ jsx10("th", { className: "py-1", children: "Ger\xE4t" }),
        /* @__PURE__ */ jsx10("th", { className: "py-1 w-1/3", children: "Belegung" }),
        /* @__PURE__ */ jsx10("th", { className: "py-1", children: "Frei" })
      ] }) }),
      /* @__PURE__ */ jsx10("tbody", { role: "rowgroup", className: CARD_BODY, children: info.disks.map((d) => /* @__PURE__ */ jsxs9("tr", { role: "row", className: CARD_ROW, children: [
        /* @__PURE__ */ jsx10("td", { role: "cell", className: `${CARD_CELL_PLAIN} min-w-0 [overflow-wrap:anywhere] py-1 sm:py-1.5 break-words`, children: d.mount }),
        /* @__PURE__ */ jsxs9("td", { "data-label": "Ger\xE4t", role: "cell", className: `${CARD_CELL} min-w-0 [overflow-wrap:anywhere] py-1 sm:py-1.5 break-words opacity-70`, children: [
          d.device,
          " \xB7 ",
          d.fstype
        ] }),
        /* @__PURE__ */ jsxs9("td", { "data-label": "Belegung", role: "cell", className: `${CARD_CELL} min-w-0 [overflow-wrap:anywhere] py-1 sm:py-1.5 sm:pr-4`, children: [
          /* @__PURE__ */ jsxs9("div", { className: `mb-0.5 text-xs ${TONE_TEXT[d.tone] ?? ""}`, children: [
            d.percent.toFixed(0),
            " % von ",
            formatBytes(d.size)
          ] }),
          /* @__PURE__ */ jsx10(Bar, { percent: d.percent, tone: d.tone })
        ] }),
        /* @__PURE__ */ jsx10("td", { "data-label": "Frei", role: "cell", className: `${CARD_CELL} min-w-0 [overflow-wrap:anywhere] py-1 sm:py-1.5 sm:whitespace-nowrap opacity-80`, children: formatBytes(d.available) })
      ] }, `${d.device}${d.mount}`)) })
    ] }),
    info.df_failed && /* @__PURE__ */ jsx10("p", { className: "-mt-4 mb-6 text-sm text-amber-300", "data-testid": "df-timeout", children: dfFailedText(info.df_status) }),
    (info.network_mounts?.length ?? 0) > 0 && /* @__PURE__ */ jsx10("ul", { className: "-mt-4 mb-6 text-sm opacity-80", "data-testid": "network-mounts", children: info.network_mounts?.map((m) => /* @__PURE__ */ jsxs9("li", { children: [
      m.mount,
      " \xB7 ",
      m.device,
      " \xB7 ",
      m.fstype,
      ": Netzlaufwerk, Belegung nicht gemessen"
    ] }, m.mount)) }),
    /* @__PURE__ */ jsxs9("div", { className: "grid gap-6 lg:grid-cols-2", children: [
      /* @__PURE__ */ jsxs9("div", { children: [
        /* @__PURE__ */ jsx10("h3", { className: "mb-2 text-sm font-semibold opacity-70", children: "Dienste" }),
        /* @__PURE__ */ jsx10(ServiceWatch, { hostId: info.host.id, units: [...info.failed_units, ...info.running_units ?? []] }, info.host.id),
        info.failed_units.length === 0 ? /* @__PURE__ */ jsx10("p", { className: "text-sm opacity-70", children: "Keine fehlgeschlagenen systemd-Dienste." }) : /* @__PURE__ */ jsx10("ul", { className: "text-sm", "data-testid": "failed-units", children: info.failed_units.map((u) => /* @__PURE__ */ jsx10(UnitRow, { unit: u, tone: "text-red-300", canRestart: canRestart && restartable.has(u), busy: busyUnit, onRestart }, u)) }),
        (info.running_units?.length ?? 0) > 0 && /* @__PURE__ */ jsxs9("details", { className: "mt-3", "data-testid": "running-units", children: [
          /* @__PURE__ */ jsxs9("summary", { className: "cursor-pointer text-sm", children: [
            info.running_units?.length,
            " laufende Dienste"
          ] }),
          /* @__PURE__ */ jsx10("ul", { className: "mt-1 max-h-72 overflow-y-auto text-xs opacity-90", children: info.running_units?.map((u) => /* @__PURE__ */ jsx10(UnitRow, { unit: u, canRestart: canRestart && restartable.has(u), busy: busyUnit, onRestart }, u)) })
        ] })
      ] }),
      /* @__PURE__ */ jsxs9("div", { children: [
        /* @__PURE__ */ jsx10("h3", { className: "mb-2 text-sm font-semibold opacity-70", children: "Updates" }),
        info.updates_error && /* @__PURE__ */ jsx10("p", { className: "text-sm text-amber-300", children: info.updates_error }),
        info.updates_error && !info.updates?.length ? null : info.updates == null ? /* @__PURE__ */ jsx10("p", { className: "text-sm opacity-70", children: "Paketverwaltung nicht unterst\xFCtzt (nur apt)." }) : info.updates.length === 0 ? /* @__PURE__ */ jsx10("p", { className: "text-sm opacity-70", children: sshSecurity.length > 0 ? "Proxmox meldet keine offenen Updates." : "Auf dem neuesten Stand (laut letzter Paketlisten-Aktualisierung)." }) : /* @__PURE__ */ jsxs9("details", { "data-testid": "updates", children: [
          /* @__PURE__ */ jsxs9("summary", { className: "cursor-pointer text-sm", children: [
            info.updates.length,
            " Update(s) ausstehend",
            security ? `, davon ${security} Sicherheits-Update(s)` : ""
          ] }),
          /* @__PURE__ */ jsx10("ul", { className: "mt-1 columns-2 text-xs opacity-80", children: info.updates.map((u) => /* @__PURE__ */ jsx10("li", { className: `break-words ${u.security ? "text-amber-300" : ""}`, children: u.package }, u.package)) })
        ] }),
        info.updates_source === "ssh" && /* @__PURE__ */ jsx10("p", { className: "mt-1 text-xs opacity-70", children: "Quelle: SSH" }),
        sshSecurity.length > 0 && /* @__PURE__ */ jsxs9("details", { className: "mt-2 text-sm text-amber-300", children: [
          /* @__PURE__ */ jsx10("summary", { className: "cursor-pointer", children: "Sicherheits-Updates laut SSH" }),
          /* @__PURE__ */ jsx10("ul", { className: "mt-1 columns-2 break-words text-xs", children: sshSecurity.map((name) => /* @__PURE__ */ jsx10("li", { children: name }, name)) })
        ] }),
        info.reboot_required && /* @__PURE__ */ jsx10("p", { className: "mt-2 text-sm text-amber-300", children: "Neustart n\xF6tig, damit installierte Updates greifen." })
      ] })
    ] })
  ] });
}
function SystemPage() {
  const [urlParams, updateUrl] = useUrlParams();
  const hostId = urlParams.get("host");
  if (hostId !== null && !HOST_ID.test(hostId)) {
    return /* @__PURE__ */ jsx10(EmptyState, { icon: "search", title: "Seite nicht gefunden" });
  }
  return /* @__PURE__ */ jsx10(SystemView, { hostId, onSelect: (id) => updateUrl({ host: id }) });
}
function SystemView({ hostId, onSelect }) {
  const [hosts, setHosts] = useState7(null);
  const [hostsError, setHostsError] = useState7(null);
  const [health, setHealth] = useState7({});
  const [connections, setConnections] = useState7({});
  const [info, setInfo] = useState7(null);
  const [error, setError] = useState7(null);
  const [loading, setLoading] = useState7(false);
  const [tab, setTab] = useState7("live");
  const [showRules, setShowRules] = useState7(false);
  const [busy, setBusy] = useState7(null);
  const [message, setMessage] = useState7(null);
  const unmountSignal = useUnmountSignal();
  const canRestart = deck().hasPermission("hosts.execute");
  const requests = useRef3({});
  const hostIdRef = useRef3(hostId);
  const tabRef = useRef3(tab);
  hostIdRef.current = hostId;
  tabRef.current = tab;
  const busyUnit = busy && busy.hostId === hostId ? busy.unit : null;
  const query = useCallback3(async (id, view) => {
    const request = (requests.current[id] ?? 0) + 1;
    requests.current[id] = request;
    try {
      const body = await fetchSystem(id, view);
      if (requests.current[id] === request) {
        setConnections((current) => current[id] === true ? current : { ...current, [id]: true });
      }
      return body;
    } catch (err) {
      if (requests.current[id] === request && err instanceof SystemQueryError && err.status === 502) {
        setConnections((current) => current[id] === false ? current : { ...current, [id]: false });
      }
      throw err;
    }
  }, []);
  const fetchLive = useCallback3((id) => query(id, "live"), [query]);
  const loadHosts = useCallback3(() => {
    setHosts(null);
    setHostsError(null);
    fetchJson("/hosts").then((list) => setHosts(list.filter((h) => h.os_family === "linux"))).catch((err) => {
      setHosts([]);
      setHostsError(errorMessage(err));
    });
  }, []);
  useEffect8(() => {
    loadHosts();
    authedFetch("/ext/system/widgets/health").then((res) => res.ok ? res.json() : null).then((body) => {
      if (body && Array.isArray(body.data)) setHealth(Object.fromEntries(body.data.map((r) => [r.host_id, r])));
    }).catch(() => void 0);
  }, [loadHosts]);
  const load = useCallback3(async (id) => {
    setLoading(true);
    setError(null);
    try {
      const body = await query(id, "info");
      if (hostIdRef.current === id) setInfo(body);
    } catch (err) {
      if (hostIdRef.current === id) {
        setInfo(null);
        setError(err instanceof Error ? err.message : String(err));
      }
    } finally {
      setLoading(false);
    }
  }, [query]);
  useEffect8(() => {
    setInfo(null);
    if (hostId && tab === "info") void load(hostId);
  }, [hostId, tab, load]);
  const hostName = info?.host.name ?? (hosts ?? []).find((h) => h.id === hostId)?.display_name;
  const tiles = useMemo3(
    () => hosts === null ? null : hosts.map((h) => {
      const row = health[h.id];
      const reachable = connections[h.id] ?? row?.reachable;
      return {
        ...tileFromHost(h),
        ...tileState(row),
        ...connections[h.id] === false ? { extra: null, hint: "SSH-Abfrage fehlgeschlagen" } : {},
        status: h.credential === null ? "no_access" : reachable === void 0 ? "unknown" : reachable ? "up" : "down",
        ...h.credential === null ? { hint: "ohne SSH-Zugang", extra: null } : {}
      };
    }),
    [hosts, health, connections]
  );
  useEffect8(() => {
    setMessage(null);
  }, [hostId]);
  async function restartUnit(unit) {
    if (!hostId) return;
    const ok = await deck().confirmDialog(
      `Dienst ${unit} auf ${hostName ?? "diesem Server"} neu starten? Er ist dabei kurz nicht erreichbar.`,
      { title: "Dienst neu starten", confirmLabel: "Neu starten" }
    );
    if (!ok) return;
    setBusy({ hostId, unit });
    setMessage(null);
    const show = (m) => {
      if (hostIdRef.current === hostId) setMessage(m);
    };
    try {
      const run = await runAction(
        `/ext/system/hosts/${encodeURIComponent(hostId)}/services/restart`,
        { method: "POST", body: JSON.stringify({ unit }) },
        { signal: unmountSignal() }
      );
      const status = run.action.status ?? "";
      if (status === "succeeded") show({ kind: "ok", text: run.action.result?.output || `${unit} neu gestartet.` });
      else if (status === "proposed") show({ kind: "ok", text: "Vorgeschlagen \u2013 wartet auf Freigabe unter \u201EAktionen\u201C." });
      else if (isActionRunning(status)) show({ kind: "ok", text: RUNNING_IN_BACKGROUND });
      else show({ kind: "error", text: run.text });
    } catch (err) {
      show({ kind: "error", text: err instanceof Error ? err.message : String(err) });
    } finally {
      setBusy((b) => b && b.hostId === hostId && b.unit === unit ? null : b);
      if (hostIdRef.current === hostId && tabRef.current === "info") void load(hostId);
    }
  }
  return /* @__PURE__ */ jsxs9("div", { className: "p-4 sm:p-6", children: [
    /* @__PURE__ */ jsxs9("div", { className: "mb-4 flex flex-wrap items-center gap-3", children: [
      /* @__PURE__ */ jsxs9("h2", { className: "text-2xl font-semibold tracking-tight", children: [
        "Server-Zustand",
        hostName ? `: ${hostName}` : ""
      ] }),
      hostId && /* @__PURE__ */ jsx10("div", { className: "flex overflow-hidden rounded-lg border border-white/10 text-xs", role: "tablist", "aria-label": "Ansicht", children: [["live", "Live"], ["info", "Zustand & Updates"]].map(([key, label]) => /* @__PURE__ */ jsx10(
        "button",
        {
          type: "button",
          role: "tab",
          "aria-selected": tab === key,
          onClick: () => setTab(key),
          className: `px-3 py-1 ${tab === key ? "bg-white/15" : "opacity-60 hover:bg-white/5"}`,
          children: label
        },
        key
      )) }),
      hostId && tab === "info" && /* @__PURE__ */ jsx10("button", { type: "button", onClick: () => void load(hostId), disabled: loading, className: "rounded bg-white/10 px-2 py-1 text-xs hover:bg-white/20 disabled:opacity-40", children: loading ? "Frage ab \u2026" : "Aktualisieren" })
    ] }),
    hostsError && /* @__PURE__ */ jsx10(LoadError, { what: "Die Server-Liste", error: hostsError, onRetry: loadHosts }),
    !hostId && hosts !== null && hosts.length > 0 && /* @__PURE__ */ jsx10("p", { className: "mb-2 text-sm opacity-60", children: "Einen Linux-Server w\xE4hlen \u2013 oder auf dessen Server-Seite die Kachel \u201EServer-Zustand\u201C \xF6ffnen." }),
    (hosts === null || hosts.length > 0) && /* @__PURE__ */ jsx10("div", { className: "mb-4", children: /* @__PURE__ */ jsx10(HostPicker, { hosts: tiles, value: hostId, onChange: onSelect, storageKey: "system" }) }),
    !hostId && hosts !== null && hosts.length === 0 && !hostsError && /* @__PURE__ */ jsx10(
      EmptyState,
      {
        icon: "eye",
        title: "Noch kein Linux-Server",
        text: "Lege unter Server & Zug\xE4nge einen Linux-Server mit SSH-Zugang an. Dann siehst du hier seine Auslastung, Dienste und Updates.",
        action: /* @__PURE__ */ jsx10(SettingsLink, { to: "/settings/hosts", permission: "hosts.write", children: "Server & Zug\xE4nge \xF6ffnen" })
      }
    ),
    hostId && tab === "live" && /* @__PURE__ */ jsx10(LiveView, { hostId, fetchLive }),
    hostId && /* @__PURE__ */ jsxs9("div", { className: "my-3", children: [
      /* @__PURE__ */ jsx10("button", { type: "button", className: "rounded bg-white/10 px-3 py-2 text-sm", "aria-expanded": showRules, onClick: () => setShowRules((shown) => !shown), children: "Alarm-Regeln" }),
      showRules && /* @__PURE__ */ jsx10(AlarmRules, { hostId }, hostId)
    ] }),
    tab === "info" && error && /* @__PURE__ */ jsxs9("p", { className: "text-sm text-red-400", children: [
      "Fehler: ",
      error
    ] }),
    hostId && tab === "info" && loading && !info && /* @__PURE__ */ jsx10("p", { className: "text-sm opacity-60", children: "Frage den Server ab \u2026 (dauert gut eine Sekunde, die CPU-Last wird \xFCber 1 s gemessen)" }),
    tab === "info" && message && /* @__PURE__ */ jsx10(Notice, { kind: message.kind, text: message.text, onClose: () => setMessage(null) }),
    tab === "info" && info && /* @__PURE__ */ jsx10(InfoView, { info, canRestart, busyUnit, onRestart: (u) => void restartUnit(u), onTempLimitChanged: () => void load(info.host.id) })
  ] });
}
export {
  SystemPage,
  formatBytes,
  formatUptime,
  tileState
};
