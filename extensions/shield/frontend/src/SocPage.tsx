/**
 * Nodvard Shield (Erweiterung `shield`, PageSpec `component="SocPage"`): Schutzstatus je Server, Scans (ClamAV), Quarantäne,
 * Härtung (Lynis) und Container-Wache, alles über `/ext/shield/defender/...`.
 */
import { styleRef } from "../../../_shared/frontend/src/csp";
import { useCallback, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";

import { Badge, Button, Card, EmptyState, Icon, Notice, Page, Stat, buttonClass, inputClass, type Tone } from "../../../_shared/frontend/src/ui";
import { CARD_BODY, CARD_CELL, CARD_CELL_PLAIN, CARD_HEAD, CARD_ROW, CARD_TABLE } from "../../../_shared/frontend/src/cardTable";
import { useUnmountSignal } from "../../../_shared/frontend/src/lifecycle";
import { useUrlParams } from "../../../_shared/frontend/src/location";
import { describeSchedule } from "../../../_shared/frontend/src/schedule";
import { API, HostFilter, ago, call, clock, count, PageActionsContext, proposeAndApprove, track, useActionNotices, useBusyKeys, useForHost, usePageActions, when, type ActionResult } from "./api";
import { deck } from "../../../_shared/frontend/src/deck";
import { ContainerWatch } from "./ContainerWatch";
import { EXT_ID } from "./ids";
import { GuardTab } from "./GuardTab";
import { LynisFinding, TopIssues, topIssues, type LynisHelp } from "./LynisFinding";
import { RunNotice, RunNotices, type PageNotice } from "./RunNotice";
import { SecurityChecks } from "./SecurityChecks";
import { UpdatesTab } from "./UpdatesTab";
import { WatchTemplates } from "./WatchTemplates";
import { WeeklyReports } from "./WeeklyReports";
import { folderExclusionResult, scanMessage, useScanLanguage } from "./scanMessages";

interface ScanRow {
  id: string;
  host_id: string;
  host_name: string;
  kind: string;
  kind_label: string;
  paths: string[];
  trigger: string;
  status: string;
  files_scanned: number | null;
  infected: number;
  error: string | null;
  output_tail: string | null;
  progress?: string | null;
  started_at: number;
  finished_at: number | null;
}

interface AuditSummary { status: string; hardening_index: number | null; warnings: number; created_at: number; error: string | null }

/** Laufendes Härtungs-Audit eines Servers: seit wann angefordert, seit wann es auf dem Server läuft (`started_at`
 *  fehlt, solange es noch nicht gestartet ist) und ob es auf einen freien Platz wartet. */
interface AuditRun { run_id?: string; requested_at: number; started_at: number | null; trigger?: string; waiting: boolean }

/** Antwort von `POST /defender/audits`: `running` lief schon (es startet kein zweites). */
interface AuditStart {
  hosts: number;
  started?: string[];
  running?: string[];
  audits?: (AuditRun & { host_id: string; host_name: string; already_running: boolean })[];
}

/** Lynis braucht je nach Server wenige Minuten bis weit über eine Stunde. */
const AUDIT_DURATION_HINT = "Lynis braucht je nach Server einige Minuten bis über eine Stunde.";

function auditRunText(run: AuditRun | null | undefined): string {
  if (!run) return "Audit läuft …";
  if (run.waiting) return `Audit wartet seit ${clock(run.requested_at)}`;
  return `Audit läuft seit ${clock(run.started_at ?? run.requested_at)}`;
}

function AuditRunning({ run }: { run: AuditRun | null | undefined }) {
  const title = run?.waiting
    ? "Es laufen gerade schon mehrere Audits; dieses startet, sobald eines fertig ist."
    : `${AUDIT_DURATION_HINT} Das Ergebnis erscheint hier, sobald es fertig ist.`;
  return <span title={title} data-testid="audit-running"><Badge tone="info">{auditRunText(run)}</Badge></span>;
}

/** Hinweis nach dem Klick auf „Audit“: was jetzt läuft (oder schon lief). */
function auditStartNotice(r: AuditStart): PageNotice {
  const audits = r.audits ?? [];
  const fresh = audits.filter((a) => !a.already_running);
  const running = audits.filter((a) => a.already_running);
  if (audits.length === 0) {
    return { kind: r.hosts ? "info" : "warn", text: r.hosts ? `Härtungs-Audit: ${r.hosts} Server werden geprüft. ${AUDIT_DURATION_HINT}` : "Härtungs-Audit: Kein Server verfügbar." };
  }
  const parts: string[] = [];
  if (fresh.length === 1) parts.push(`Härtungs-Audit auf „${fresh[0].host_name}“: ${auditRunText(fresh[0])}.`);
  else if (fresh.length > 1) parts.push(`Härtungs-Audit auf ${fresh.length} Servern: ${auditRunText(fresh[0])}.`);
  if (running.length === 1) {
    const r0 = running[0];
    parts.push(`Auf „${r0.host_name}“ ${r0.waiting ? "wartet" : "läuft"} schon ein Audit (seit ${clock(r0.waiting ? r0.requested_at : r0.started_at ?? r0.requested_at)}); es wurde kein zweites gestartet.`);
  } else if (running.length > 1) {
    parts.push(`Auf ${running.length} Servern lief schon ein Audit; dort wurde kein zweites gestartet.`);
  }
  if (fresh.length) parts.push(`${AUDIT_DURATION_HINT} Das Ergebnis erscheint dann unter „Härtung“.`);
  return { kind: "info", text: parts.join(" ") };
}

interface AttentionItem {
  kind: string;
  tone: "warn" | "info";
  host_id: string;
  host_name: string;
  title: string;
  hint: string;
  action_label: string;
}

const RPM_OSTREE_HINT = "unveränderliches System (rpm-ostree): Installation von Hand, dann Neustart";
const RPM_OSTREE_INSTALL = "rpm-ostree install clamav clamav-update lynis fail2ban";

interface HostRow {
  host_id: string;
  host_name: string;
  realtime_notice?: string | null;
  realtime_configured?: boolean;
  realtime_requested?: boolean;
  realtime_reset?: { changed_at: string | null } | null;
  host_status: string;
  reachable?: boolean;
  rpm_ostree?: boolean;
  error?: string;
  clamav_installed: boolean;
  clamav_version?: string | null;
  signature_version?: string | null;
  signature_date?: string | null;
  /** Dasselbe Datum als Zeitstempel (Ortszeit des Servers, als UTC gelesen); `null`, wenn es unlesbar war. */
  signature_ts?: number | null;
  freshclam_active?: boolean | null;
  init_system?: "systemd" | "openrc" | "none";
  /** Ganze Tage seit dem Bau der Signaturen; fehlt oder `null` = unbekannt. */
  signature_age_days?: number | null;
  signature_stale?: boolean | null;
  lynis_installed: boolean;
  quarantine_files?: number;
  last_scan: ScanRow | null;
  /** Offene Funde des Servers (auch vom Wächter); dieselbe Quelle wie „Bedrohungen“ oben. Fehlt bei älteren Versionen. */
  open_findings?: number;
  /** Was aus den Funden des letzten befallenen Scans wurde. */
  last_scan_outcome?: "open" | "quarantined" | "excluded" | "accepted" | "cleaned" | null;
  last_audit: AuditSummary | null;
  /** Letztes erfolgreiches Audit; bleibt sichtbar, wenn das neueste gescheitert ist. */
  last_ok_audit?: AuditSummary | null;
  scanning: boolean;
  auditing: boolean;
  /** Laufendes Audit (fehlt bei älteren Versionen). */
  audit_run?: AuditRun | null;
  os_id?: string;
  pentest_system?: boolean;
  pentest_tools_excluded?: boolean;
}

interface Overview {
  hosts: HostRow[];
  open_findings_by_host?: Record<string, number>;
  summary: {
    hosts: number; hosts_known?: number; protected: number; open_threats: number; quarantined: number; neutralized_total: number;
    findings_30d: number; avg_hardening: number | null; score: number; score_reasons?: string[]; stale_signatures?: number;
  };
  attention?: AttentionItem[];
  config: {
    auto_quarantine: boolean; realtime_enabled: boolean; watch_interval_min: number;
    quick_scan_cron: string; deep_scan_cron: string; audit_cron: string;
  };
}

interface Finding {
  id: string;
  host_id: string;
  host_name: string;
  path: string;
  signature: string;
  status: string;
  quarantine_path: string | null;
  note: string | null;
  detected_at: number;
  status_changed_at: number | null;
}

interface AuditRow {
  id: string;
  host_id: string;
  host_name: string;
  status: string;
  hardening_index: number | null;
  warnings: string[];
  suggestions: string[];
  /** Deutsche Texte zu bekannten Lynis-Kennungen (lynis_text.py im Backend). */
  help?: Record<string, LynisHelp>;
  error: string | null;
  created_at: number;
}

type Tab = "overview" | "scans" | "quarantine" | "hardening" | "updates" | "guard" | "containers" | "reports";

const TABS: { id: Tab; label: string }[] = [
  { id: "overview", label: "Übersicht" },
  { id: "scans", label: "Scans" },
  { id: "quarantine", label: "Quarantäne" },
  { id: "hardening", label: "Härtung" },
  { id: "updates", label: "Updates" },
  { id: "guard", label: "Einbruchschutz" },
  { id: "containers", label: "Container-Wache" },
  { id: "reports", label: "Wochenbericht" },
];

const SCAN_STATUS: Record<string, { label: string; tone: Tone }> = {
  running: { label: "läuft", tone: "info" },
  clean: { label: "sauber", tone: "good" },
  infected: { label: "Bedrohung gefunden", tone: "bad" },
  error: { label: "Fehler", tone: "warn" },
};

interface HeaderAction {
  id: string;
  label: string;
  title: string;
  run: () => void;
  icon?: Parameters<typeof Icon>[0]["name"];
  primary?: boolean;
  disabled?: boolean;
}

/** Knopf „Mehr“ mit den Aktionen der Kopfzeile als Liste (wie `TileMenu` im Kern). Schließt nach einer Wahl, mit
 * Escape, beim Antippen oder Klicken daneben und wenn der Fokus hinauswandert; der Fokus kehrt dabei auf „Mehr“ zurück. */
function MoreActions({ items }: { items: HeaderAction[] }): JSX.Element {
  const ref = useRef<HTMLDetailsElement>(null);
  const [open, setOpen] = useState(false);
  const close = (refocus: boolean) => {
    const details = ref.current;
    if (!details) return;
    if (refocus) details.querySelector("summary")?.focus();
    details.open = false;
  };
  useEffect(() => {
    if (!open) return;
    // `pointerdown` statt nur `mousedown`: iOS schickt beim Antippen einer leeren Fläche keine Mausereignisse.
    const outside = (e: Event) => {
      if (ref.current && !ref.current.contains(e.target as Node)) close(false);
    };
    const escape = (e: KeyboardEvent) => {
      if (e.key === "Escape") close(true);
    };
    document.addEventListener("pointerdown", outside);
    document.addEventListener("mousedown", outside);
    document.addEventListener("keydown", escape);
    return () => {
      document.removeEventListener("pointerdown", outside);
      document.removeEventListener("mousedown", outside);
      document.removeEventListener("keydown", escape);
    };
  }, [open]);
  return (
    <details
      ref={ref}
      className="relative"
      data-testid="shield-more"
      onToggle={(e) => setOpen((e.currentTarget as HTMLDetailsElement).open)}
      onBlur={(e) => {
        if (ref.current?.open && e.relatedTarget && !ref.current.contains(e.relatedTarget as Node)) close(false);
      }}
    >
      <summary title="Weitere Aktionen" className={`${buttonClass("secondary")} cursor-pointer list-none [&::-webkit-details-marker]:hidden`}>
        Mehr <Icon name="chevron-down" size={14} />
      </summary>
      {/* Links ausgerichtet wie der Knopf (am Handy sonst abgeschnitten), mit festem Hintergrund statt durchscheinend. */}
      <div className="absolute left-0 z-20 mt-1 flex w-60 max-w-[calc(100vw-2rem)] flex-col rounded-xl border border-white/10 bg-[var(--color-surface)] p-1 shadow-xl">
        {items.map((a) => (
          <button
            key={a.id}
            type="button"
            disabled={a.disabled}
            title={a.title}
            onClick={() => {
              close(true);
              a.run();
            }}
            className="flex items-center gap-2 rounded-md px-3 py-2 text-left text-sm hover:bg-white/[0.06] disabled:opacity-50"
          >
            {a.icon ? <Icon name={a.icon} size={14} /> : <span className="inline-block w-[14px]" aria-hidden />} {a.label}
          </button>
        ))}
      </div>
    </details>
  );
}

/** Unterzeile der Kachel „In Quarantäne“. */
export function findingsLast30Days(n: number): string {
  return n ? `${count(n, "Fund", "Funde")} in 30 Tagen` : "keine Funde in 30 Tagen";
}

/** Zustand eines Servers in der Spalte „Letzter Scan“: offene Funde zuerst, danach was aus den Funden des letzten Scans
 * wurde. So steht nach Quarantäne oder Löschen nicht mehr „Bedrohung gefunden“, während oben „keine Bedrohung“ steht. */
export function hostScanBadge(h: Pick<HostRow, "last_scan" | "open_findings" | "last_scan_outcome">): { label: string; tone: Tone } | null {
  const open = h.open_findings ?? 0;
  if (open > 0) return { label: count(open, "offene Bedrohung", "offene Bedrohungen"), tone: "bad" };
  if (!h.last_scan) return null;
  if (h.last_scan.status === "infected" && h.last_scan_outcome === "quarantined") return { label: "in Quarantäne", tone: "warn" };
  if (h.last_scan.status === "infected" && h.last_scan_outcome === "excluded") return { label: "Funde per Ordnerausschluss ausgeblendet", tone: "neutral" };
  if (h.last_scan.status === "infected" && h.last_scan_outcome === "accepted") return { label: "als harmlos markiert", tone: "neutral" };
  if (h.last_scan.status === "infected" && h.last_scan_outcome === "cleaned") return { label: "bereinigt", tone: "good" };
  return SCAN_STATUS[h.last_scan.status] ?? { label: h.last_scan.status, tone: "neutral" };
}

function ScanCell({ host: h }: { host: HostRow }): JSX.Element {
  if (h.scanning) return <Badge tone="info">Scan läuft …</Badge>;
  const badge = hostScanBadge(h);
  if (!badge) return <span className="text-xs text-white/40">noch nie</span>;
  return (
    <>
      <Badge tone={badge.tone}>{badge.label}</Badge>
      <p className="mt-0.5 text-xs text-white/45">
        {/* Offene Funde können vom Wächter stammen: dann nicht so tun, als kämen sie aus dem letzten Scan. */}
        {(h.open_findings ?? 0) > 0 ? "Details unter „Quarantäne“" : h.last_scan ? `${h.last_scan.kind_label} · ${ago(h.last_scan.started_at)}` : ""}
      </p>
    </>
  );
}

const FINDING_STATUS: Record<string, { label: string; tone: Tone }> = {
  detected: { label: "offen", tone: "bad" },
  quarantined: { label: "in Quarantäne", tone: "warn" },
  restored: { label: "wiederhergestellt", tone: "neutral" },
  deleted: { label: "gelöscht", tone: "good" },
  ignored: { label: "ignoriert", tone: "neutral" },
};

/** "3 Tage", "5 Wochen" -- für das Alter der Signaturen. */
function ageText(days: number): string {
  if (days >= 14) return `${Math.floor(days / 7)} Wochen`;
  return days === 1 ? "1 Tag" : `${days} Tage`;
}

/** Bauzeit der Signaturen auf Deutsch; ohne lesbaren Zeitstempel der Text von ClamAV. */
export function signatureDateText(h: Pick<HostRow, "signature_date" | "signature_ts">): string {
  if (h.signature_ts == null) return h.signature_date ?? "";
  // Der Zeitstempel ist die Uhrzeit des Servers, als UTC gelesen: in UTC formatiert steht sie wieder so da. Nennt ClamAV
  // keine Uhrzeit, steht auch keine da.
  const withTime = /\d:\d{2}/.test(h.signature_date ?? "");
  return new Date(h.signature_ts * 1000).toLocaleString("de-DE", {
    day: "2-digit", month: "2-digit", year: "numeric", timeZone: "UTC", ...(withTime ? { hour: "2-digit", minute: "2-digit" } : {}),
  });
}

/** Härtungs-Spalte: der Index des neuesten erfolgreichen Audits; ist das letzte Audit gescheitert, steht das mit
 *  Zeitangabe darunter und der eigentliche Fehler im Tooltip. */
function HardeningCell({ host: h }: { host: HostRow }) {
  const shown = h.last_audit?.hardening_index != null ? h.last_audit : h.last_ok_audit?.hardening_index != null ? h.last_ok_audit : null;
  const failed = h.last_audit && h.last_audit.status !== "ok" ? h.last_audit : null;
  return (
    <>
      {shown && shown.hardening_index != null && (
        <div className="w-28">
          <div className="flex justify-between text-xs"><span>{shown.hardening_index}</span><span className="text-white/40">{shown.warnings} Warn.</span></div>
          <div className="mt-1 h-1.5 rounded-full bg-white/10">
            <div className="h-1.5 rounded-full" ref={styleRef({ width: `${shown.hardening_index}%`, background: shown.hardening_index >= 70 ? "rgb(var(--emerald-400))" : "rgb(var(--amber-400))" })} />
          </div>
        </div>
      )}
      {failed && (
        <p className={`${shown ? "mt-1 " : ""}text-xs text-amber-300`} title={failed.error ?? undefined} data-testid="audit-failed">
          Letztes Audit fehlgeschlagen ({ago(failed.created_at)})
        </p>
      )}
      {!shown && !failed && <span className="text-xs text-white/40">–</span>}
    </>
  );
}

/** Antwort von `POST /defender/briefing`; `push` sagt ehrlich, ob die Meldung aufs Handy ging. */
interface BriefingResult {
  title: string;
  push?: "sent" | "suppressed" | "skipped" | "not_delivered" | "unknown";
}

/** Ein Reiter, dessen Liste nicht geladen werden konnte: nie den leeren Zustand zeigen („keine Funde“ wäre eine falsche
 * Entwarnung), sondern sagen, was los ist, mit „Erneut versuchen“. */
function LoadError({ what, error, onRetry }: { what: string; error: string; onRetry: () => void }) {
  return (
    <div role="alert" data-testid="load-error" className="mb-4 flex flex-wrap items-center gap-3 rounded-lg border border-red-500/30 bg-red-500/10 px-4 py-3 text-sm">
      <div className="min-w-0 flex-1">
        <p className="text-red-200">{what} ließ sich gerade nicht laden: {error}</p>
        <p className="text-xs text-white/55">Das heißt nicht, dass alles in Ordnung ist.</p>
      </div>
      <Button small onClick={onRetry}>Erneut versuchen</Button>
    </div>
  );
}

function errorText(err: unknown): string {
  return err instanceof Error ? err.message : String(err);
}

function briefingNotice(r: BriefingResult): PageNotice {
  const stored = `Briefing erstellt: „${r.title}“. Es steht unter „Meldungen“`;
  const inbox = { href: "/notifications", label: "Meldungen öffnen" };
  switch (r.push) {
    case "sent":
      return { kind: "ok", text: `${stored} und wurde auch als Push-Nachricht zugestellt.`, links: [inbox] };
    case "suppressed":
      return { kind: "warn", text: `${stored}. Als Push-Nachricht kommt es nicht an, weil gerade ein Wartungsfenster läuft.`, links: [inbox] };
    case "skipped": {
      const links = [inbox];
      if (deck().hasPermission("extensions.manage")) links.push({ href: "/settings/extensions/ntfy", label: "Mindest-Stufe ändern" });
      return {
        kind: "ok",
        text: `${stored}. Als Push-Nachricht kommt es nicht an, weil es unter der in den Push-Einstellungen gewählten Mindest-Stufe liegt.`,
        links,
      };
    }
    case "not_delivered": {
      const links = [inbox];
      if (deck().hasPermission("extensions.manage")) links.push({ href: "/settings/extensions/ntfy", label: "Push-Nachrichten einrichten" });
      return {
        kind: "warn",
        text: `${stored}. Aufs Handy kommt es erst, wenn Push-Nachrichten (ntfy) eingerichtet sind und der ntfy-Dienst erreichbar ist (nicht einer deiner Server).`,
        links,
      };
    }
    default:
      return { kind: "ok", text: `${stored}.`, links: [inbox] };
  }
}

function ScoreRing({ score, reasons = [] }: { score: number; reasons?: string[] }) {
  const r = 42;
  const c = 2 * Math.PI * r;
  const tone = score >= 80 ? "rgb(var(--emerald-400))" : score >= 50 ? "rgb(var(--amber-400))" : "rgb(var(--red-400))";
  const label = score >= 80 ? "Gut geschützt" : score >= 50 ? "Verbesserungsbedarf" : "Handlungsbedarf";
  return (
    <div className="flex min-w-0 flex-wrap items-center gap-5">
      <svg width="104" height="104" viewBox="0 0 104 104" role="img" aria-label={`Schutzwert ${score} von 100`} className="flex-none">
        <circle cx="52" cy="52" r={r} fill="none" stroke="var(--color-track)" strokeWidth="9" />
        <circle
          cx="52" cy="52" r={r} fill="none" stroke={tone} strokeWidth="9" strokeLinecap="round"
          strokeDasharray={`${(c * score) / 100} ${c}`} transform="rotate(-90 52 52)"
        />
        <text x="52" y="58" textAnchor="middle" className="fill-white text-[22px] font-semibold">{score}</text>
      </svg>
      <div className="min-w-0 flex-1 basis-48">
        <p className="text-xs text-white/45">Schutzwert</p>
        <p className="text-lg font-semibold" ref={styleRef({ color: tone })}>{label}</p>
        <p className="mt-1 max-w-[16rem] text-xs text-white/45">Berechnet aus: Virenscanner installiert (ClamAV), aktuelle Signaturen und Scans, offene Funde, wie sicher die Server eingestellt sind (Härtung), offene Sicherheitsupdates, Fail2ban, SSH-Einstellungen und offene Sicherheitsereignisse.</p>
        {reasons.length > 0 && (
          <ul className="mt-2 max-w-[20rem] space-y-0.5 text-xs text-amber-200/80" data-testid="score-reasons" aria-label="Was den Schutzwert senkt">
            {reasons.map((r) => <li key={r}>– {r}</li>)}
          </ul>
        )}
      </div>
    </div>
  );
}

function openThreatCount(overview: Overview, hostId: string | null): number {
  if (!hostId) return overview.summary.open_threats;
  const counts = overview.open_findings_by_host;
  if (counts && Object.hasOwn(counts, hostId) && typeof counts[hostId] === "number") return counts[hostId];
  return overview.hosts.find((host) => host.host_id === hostId)?.open_findings ?? 0;
}

export function SocPage(): JSX.Element {
  const unmountSignal = useUnmountSignal();
  // Reiter und Server-Filter kommen aus der Adresszeile (`?tab=`, `?host=`) und folgen ihr: ein Link auf die schon offene
  // Seite wechselt sie, ein Klick im Reiterstreifen schreibt sie zurück (replaceState), Neuladen und Lesezeichen behalten
  // den Stand.
  const [urlParams, updateUrl] = useUrlParams();
  const tabParam = urlParams.get("tab");
  const tab: Tab = TABS.find((x) => x.id === tabParam)?.id ?? "overview";
  const reportsTab = tab === "reports";
  const setTab = useCallback((t: Tab) => updateUrl({ tab: t === "overview" ? null : t }), [updateUrl]);
  const [overview, setOverview] = useState<Overview | null>(null);
  const overviewRequest = useRef(0);
  const overviewPending = useRef(false);
  const [findingsRevision, setFindingsRevision] = useState(0);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<PageNotice | null>(null);
  const [briefingBusy, setBriefingBusy] = useState(false);
  const briefingLock = useRef(false);
  const pageBusy = useBusyKeys();
  const actionNotices = useActionNotices();
  const pageActions = useMemo(
    () => ({ keys: pageBusy, signal: unmountSignal, report: actionNotices.report }),
    [pageBusy, unmountSignal, actionNotices.report],
  );
  const canManage = deck().hasPermission("soc.manage");
  const hostFilter = urlParams.get("host") || null;
  const openThreats = overview ? openThreatCount(overview, hostFilter) : 0;
  const showAllHosts = () => updateUrl({ host: null });

  const loadOverview = useCallback(async (refresh = false) => {
    const id = ++overviewRequest.current;
    overviewPending.current = true;
    try {
      const result = await call<Overview>(`${API}/overview${refresh ? "?refresh=true" : ""}`);
      if (id !== overviewRequest.current) return;
      setOverview(result);
      setError(null);
    } catch (err: unknown) {
      if (id === overviewRequest.current) setError(errorText(err));
    } finally {
      if (id === overviewRequest.current) overviewPending.current = false;
    }
  }, []);

  const refreshFindings = useCallback(() => {
    setFindingsRevision((revision) => revision + 1);
    loadOverview();
  }, [loadOverview]);

  useEffect(() => { if (!reportsTab) loadOverview(); }, [loadOverview, reportsTab]);

  // Am Handy liegt der aktive Reiter sonst außerhalb des sichtbaren Streifens.
  useEffect(() => {
    document.querySelector<HTMLElement>('[role="tab"][aria-selected="true"]')?.scrollIntoView?.({ block: "nearest", inline: "center" });
  }, [tab]);

  // Kurzlage aus Update-Zentrale und Einbruchschutz für Reiter-Zähler und Übersicht.
  const [side, setSide] = useState<SideSummary>({ updates: null, guard: null });
  useEffect(() => {
    if (reportsTab) return;
    call<{ summary: NonNullable<SideSummary["updates"]>; hosts?: { status: { unsupported?: boolean } | null }[] }>(`${API}/updates`)
      .then((u) => setSide((p) => ({ ...p, updates: { ...u.summary, unsupported: u.hosts?.filter((h) => h.status?.unsupported).length ?? 0 } })))
      .catch(() => undefined);
    call<{ summary: SideSummary["guard"] }>(`${API}/guard`).then((g) => setSide((p) => ({ ...p, guard: g.summary }))).catch(() => undefined);
  }, [tab, reportsTab]);
  // Solange ein Scan oder Audit läuft, regelmäßig nachsehen. Ein Audit kann über eine Stunde dauern: dafür reicht
  // seltener.
  const scanning = !!overview?.hosts.some((h) => h.scanning);
  const auditing = !!overview?.hosts.some((h) => h.auditing);
  useEffect(() => {
    if (reportsTab || (!scanning && !auditing)) return;
    const t = setInterval(() => {
      if (!overviewPending.current) void loadOverview();
    }, scanning ? 5000 : 15_000);
    return () => clearInterval(t);
  }, [scanning, auditing, loadOverview, reportsTab]);

  // `null`: Der Nutzer hat die Rückfrage abgelehnt, es gibt nichts zu melden.
  async function run(label: string, fn: () => Promise<ActionResult | null>) {
    setNotice(null);
    try {
      const result = await fn();
      if (!result) return;
      setNotice({ ...result, text: `${label}: ${result.text}` });
      loadOverview();
    } catch (err) {
      setNotice({ kind: "error", text: `${label}: ${err instanceof Error ? err.message : String(err)}` });
    }
  }

  const startScan = (kind: "quick" | "deep", hostIds: string[] | "all" = "all") =>
    run(kind === "quick" ? "Schnellscan" : "Tiefenscan", async () => {
      const r = await call<{ scans: string[]; auto_quarantine?: boolean; hint?: string }>(`${API}/scans`, { method: "POST", body: JSON.stringify({ kind, host_ids: hostIds }) });
      return r.scans.length ? { kind: r.auto_quarantine === false ? "warn" : "ok", text: `${r.scans.length} Server werden geprüft.${r.auto_quarantine === false ? ` ${r.hint ?? "Funde werden nicht automatisch in die Quarantäne verschoben."}` : ""}` } : { kind: "warn", text: "Läuft bereits oder kein Server verfügbar." };
    });

  // Sofort sichtbar machen, was läuft: Hinweis oben und „Audit läuft seit …“ in der Zeile des Servers (ohne auf die
  // nächste Übersicht zu warten, die bei einem nicht erreichbaren Server bis zu 20 Sekunden braucht).
  async function startAudit(hostIds: string[] | "all" = "all") {
    setNotice(null);
    try {
      const r = await call<AuditStart>(`${API}/audits`, { method: "POST", body: JSON.stringify({ host_ids: hostIds }) });
      setNotice(auditStartNotice(r));
      const runs = new Map((r.audits ?? []).map((a) => [a.host_id, a]));
      if (runs.size) {
        setOverview((o) => o && {
          ...o,
          hosts: o.hosts.map((h) => {
            const a = runs.get(h.host_id);
            return a ? { ...h, auditing: true, audit_run: { run_id: a.run_id, requested_at: a.requested_at, started_at: a.started_at, trigger: a.trigger, waiting: a.waiting } } : h;
          }),
        });
      }
      loadOverview();
    } catch (err) {
      setNotice({ kind: "error", text: `Härtungs-Audit: ${err instanceof Error ? err.message : String(err)}` });
    }
  }

  // Das Erstellen dauert bei einem Server, der nicht antwortet, ~20 Sekunden: Knopf sperren (kein zweites
  // Briefing durch Doppelklick) und sagen, dass etwas passiert. Danach ehrlich melden, ob es aufs Handy ging.
  async function sendBriefing() {
    if (briefingLock.current) return;
    briefingLock.current = true;
    setBriefingBusy(true);
    setNotice({ kind: "info", text: "Briefing wird erstellt … Das kann bis zu einer halben Minute dauern, wenn ein Server nicht antwortet." });
    try {
      setNotice(briefingNotice(await call<BriefingResult>(`${API}/briefing`, { method: "POST" })));
      loadOverview();
    } catch (err) {
      setNotice({ kind: "error", text: `Briefing: ${err instanceof Error ? err.message : String(err)}` });
    } finally {
      briefingLock.current = false;
      setBriefingBusy(false);
    }
  }

  async function confirmAll(kind: "deep" | "audit") {
    if (!(await confirmOnAllServers(kind, overview?.hosts.length ?? 0))) return;
    if (kind === "deep") await startScan("deep");
    else await startAudit();
  }

  async function install(host: HostRow, pkg: InstallPackage) {
    const ok = await deck().confirmDialog(
      pkg === "signatures" ? `Virensignaturen auf „${host.host_name}“ jetzt aktualisieren? Das automatische Signatur-Update wird dabei eingeschaltet.` : `${INSTALL_NAME[pkg]} auf „${host.host_name}“ installieren?`,
      { confirmLabel: pkg === "signatures" ? "Aktualisieren" : "Installieren" },
    );
    if (!ok) return;
    const label = pkg === "signatures" ? `Signaturen (${host.host_name})` : `${INSTALL_NAME[pkg]} installieren (${host.host_name})`;
    await track(pageActions, installKey(host.host_id, pkg), label, installProgress(pkg, host.host_name), () =>
      proposeAndApprove(`${API}/hosts/${host.host_id}/install`, { package: pkg }, pkg === "signatures" ? "low" : "medium", unmountSignal()));
    loadOverview(true);
  }

  const headerActions: HeaderAction[] = [
    { id: "briefing", label: briefingBusy ? "Briefing wird erstellt …" : "Briefing senden", disabled: briefingBusy, run: () => void sendBriefing(),
      title: "Schickt dir jetzt den Lagebericht: Server, Virenschutz, Updates und Einbruchschutz auf einen Blick." },
    { id: "audit", label: "Härtungs-Audit", icon: "clock", run: () => void confirmAll("audit"),
      title: "Lynis prüft, wie sicher deine Server eingestellt sind (dauert einige Minuten)." },
    { id: "deep", label: "Tiefenscan", icon: "search", run: () => void confirmAll("deep"),
      title: "Prüft das ganze System auf Schadsoftware – das kann Stunden dauern." },
    { id: "quick", label: "Schnellscan starten", icon: "play", primary: true, run: () => void startScan("quick"),
      title: "Prüft typische Ablageorte auf Schadsoftware – in wenigen Minuten fertig." },
  ];

  return (
    <Page
      title="Nodvard Shield"
      description="Schützt deine Server: Virenscans, Sicherheitsupdates, Einbruchschutz und eine Prüfung, wie sicher alles eingestellt ist – plus die KI-Wache (Nodvard KI) für abgestürzte Docker-Container."
      actions={canManage && !reportsTab && (
        // Die vier Knöpfe gehören zu Übersicht und Scans. Auf den anderen Reitern schoben sie am Handy den Inhalt weit
        // nach unten: dort stehen sie unter „Mehr“.
        tab === "overview" || tab === "scans" ? (
          headerActions.map((a) => (
            <Button key={a.id} variant={a.primary ? "primary" : "secondary"} onClick={a.run} disabled={a.disabled} title={a.title}>
              {a.icon && <Icon name={a.icon} size={14} />} {a.label}
            </Button>
          ))
        ) : (
          <MoreActions items={headerActions} />
        )
      )}
    >
      <nav role="tablist" aria-label="Bereiche" className="mb-5 flex gap-1 overflow-x-auto border-b border-white/[0.08] [scrollbar-width:none] [&::-webkit-scrollbar]:hidden">
        {TABS.map((t) => (
          <button
            key={t.id}
            role="tab"
            aria-selected={tab === t.id}
            onClick={() => setTab(t.id)}
            className={`-mb-px whitespace-nowrap border-b-2 px-3.5 py-2 text-sm transition ${
              tab === t.id ? "border-[var(--color-accent)] text-white" : "border-transparent text-white/55 hover:text-white"
            }`}
          >
            {t.label}
            {t.id === "quarantine" && openThreats > 0 && (
              <span className="ml-1.5 rounded-full bg-red-500/80 px-1.5 text-[10px] text-on-accent">{openThreats}</span>
            )}
            {t.id === "updates" && !!side.updates?.security && (
              <span className="ml-1.5 rounded-full bg-red-500/80 px-1.5 text-[10px] text-on-accent" title="Sicherheitsupdates">{side.updates.security}</span>
            )}
            {t.id === "guard" && !!side.guard?.open_events && (
              <span className="ml-1.5 rounded-full bg-red-500/80 px-1.5 text-[10px] text-on-accent" title="offene Ereignisse">{side.guard.open_events}</span>
            )}
          </button>
        ))}
      </nav>

      {hostFilter && (
        <div className="mb-4 flex flex-wrap items-center gap-2 rounded-lg border border-[color-mix(in_srgb,var(--color-accent)_35%,transparent)] bg-[color-mix(in_srgb,var(--color-accent)_10%,transparent)] px-3 py-2 text-sm" data-testid="host-filter">
          <span>Ansicht für <strong>{overview?.hosts.find((h) => h.host_id === hostFilter)?.host_name ?? "diesen Server"}</strong></span>
          <span className="flex-1" />
          <button type="button" onClick={showAllHosts} className="text-xs text-white/70 hover:text-white hover:underline">Alle Server anzeigen</button>
        </div>
      )}
      <HostFilter.Provider value={hostFilter}>
      <PageActionsContext.Provider value={pageActions}>
      {notice && <RunNotice notice={notice} onClose={() => setNotice(null)} />}
      <RunNotices notices={actionNotices.notices} onClose={(key) => actionNotices.report(key, null)} />
      {error && ["overview", "scans", "quarantine", "hardening"].includes(tab) && <Notice text={`Fehler: ${error}`} />}

      {tab === "overview" && overview && (
        <OverviewTab overview={overview} canManage={canManage} onRefresh={() => loadOverview(true)} onScan={(h) => void startScan("quick", [h.host_id])}
          onAudit={(h) => void startAudit([h.host_id])} onInstall={(h, p) => void install(h, p)} installing={pageBusy.busy} onOpenThreats={() => setTab("quarantine")} side={side} onOpen={setTab} />
      )}
      {tab === "overview" && !overview && !error && <p className="text-sm text-white/50">Lade …</p>}
      {tab === "scans" && <ScansTab hosts={overview?.hosts ?? []} canManage={canManage} onStarted={() => loadOverview()} />}
      {tab === "quarantine" && <QuarantineTab canManage={canManage} hosts={overview?.hosts ?? []} revision={findingsRevision} onRefresh={refreshFindings} />}
      {tab === "hardening" && <HardeningTab canManage={canManage} hosts={overview?.hosts ?? []} onAudit={(ids) => void (ids === "all" ? confirmAll("audit") : startAudit(ids))} />}
      {tab === "updates" && <UpdatesTab canManage={canManage} />}
      {tab === "guard" && <GuardTab canManage={canManage} />}
      {tab === "containers" && <ContainerWatch />}
      {tab === "reports" && <WeeklyReports />}
      </PageActionsContext.Provider>
      </HostFilter.Provider>
    </Page>
  );
}

interface SideSummary {
  updates: { hosts: number; checked: number; up_to_date: number; packages: number; security: number; reboot: number; errors?: number; unsupported?: number } | null;
  guard: { failed_24h: number; ssh_window_status?: "complete" | "partial" | "unavailable"; banned: number; open_events: number; fail2ban_running: number; hosts: number } | null;
}

function SideLink({ title, text, tone, onClick }: { title: string; text: string; tone: "good" | "warn" | "bad" | "neutral"; onClick: () => void }) {
  const dot = tone === "good" ? "bg-emerald-400" : tone === "warn" ? "bg-amber-400" : tone === "bad" ? "bg-red-400" : "bg-white/40";
  return (
    <button type="button" onClick={onClick} className="panel flex w-full min-w-0 items-center gap-3 px-4 py-3 text-left transition hover:bg-white/[0.04]">
      <span className={`h-2.5 w-2.5 flex-none rounded-full ${dot}`} />
      <span className="min-w-0 flex-1">
        <span className="block text-xs text-white/50">{title}</span>
        <span className="block truncate text-sm" title={text}>{text}</span>
      </span>
      <span className="flex-none text-white/35">→</span>
    </button>
  );
}

type InstallPackage = "clamav" | "lynis" | "signatures";

const INSTALL_NAME: Record<InstallPackage, string> = { clamav: "ClamAV", lynis: "Lynis", signatures: "Signaturen" };
const MANUAL_SIGNATURE_HINT = <>Virensignaturen bei Bedarf auf dem Server mit <code>sudo freshclam</code> aktualisieren.</>;

function signatureUpdateHint(initSystem: "systemd" | "openrc" | "none" | undefined) {
  if (initSystem === "systemd") return null;
  return initSystem ? MANUAL_SIGNATURE_HINT : "Systemdienst für Signaturupdates unbekannt.";
}

const installKey = (hostId: string, pkg: InstallPackage) => `${hostId}:${pkg}`;

const installRunningLabel = (pkg: InstallPackage) => (pkg === "signatures" ? "Aktualisiere …" : "Installiere …");

function installProgress(pkg: InstallPackage, hostName: string): string {
  const what = pkg === "signatures" ? `Die Virensignaturen auf „${hostName}“ werden aktualisiert` : `${INSTALL_NAME[pkg]} wird auf „${hostName}“ installiert`;
  return `${what}. Das kann einige Minuten dauern.`;
}

/** Was als Erstes zu tun ist, für jemanden, der die Begriffe noch nicht kennt. `null`: nichts Dringendes. */
interface NextStep {
  text: string;
  /** `busyKey`: Schlüssel der Installation, die der Knopf auslöst; läuft sie, ist er gesperrt. */
  action?: { label: string; run: () => void; busyKey?: string };
  link?: { href: string; label: string };
}

function nextStep(
  hosts: HostRow[], openThreats: number, canManage: boolean,
  on: { threats: () => void; install: (h: HostRow, pkg: "clamav" | "lynis") => void; scan: (h: HostRow) => void },
): NextStep | null {
  if (openThreats > 0) {
    return { text: `${openThreats === 1 ? "Es wurde eine Bedrohung gefunden" : `Es wurden ${openThreats} Bedrohungen gefunden`}. Schau sie dir an und entscheide, was damit passiert.`,
      action: { label: "Funde ansehen", run: on.threats } };
  }
  if (hosts.length === 0) return null;
  if (hosts.every((h) => h.reachable === false)) {
    return {
      text: hosts.length === 1 ? `„${hosts[0].host_name}“ antwortet nicht. Prüfe, ob der Server läuft und ob Adresse und Zugang stimmen.`
        : "Kein Server antwortet. Prüfe, ob die Server laufen und ob Adresse und Zugang stimmen.",
      link: deck().hasPermission("hosts.write") ? { href: "/settings/hosts", label: "Server & Zugänge öffnen" } : undefined,
    };
  }
  const reachable = hosts.filter((h) => h.reachable !== false);
  const noClam = reachable.find((h) => !h.clamav_installed);
  if (noClam) {
    if (noClam.rpm_ostree) return { text: `„${noClam.host_name}“: ${RPM_OSTREE_HINT}. Auf dem Server ausführen: ${RPM_OSTREE_INSTALL}. Danach neu starten.` };
    const more = reachable.filter((h) => !h.clamav_installed).length - 1;
    return { text: `Installiere ClamAV (den Virenscanner) auf „${noClam.host_name}“${more > 0 ? ` und ${more} weiteren Server${more > 1 ? "n" : ""}` : ""}. Ohne ihn wird dort nichts geprüft.`,
      action: canManage ? { label: "ClamAV installieren", run: () => on.install(noClam, "clamav"), busyKey: installKey(noClam.host_id, "clamav") } : undefined };
  }
  const neverScanned = reachable.find((h) => h.clamav_installed && !h.last_scan && !h.scanning);
  if (neverScanned) {
    return { text: `„${neverScanned.host_name}“ wurde noch nie geprüft. Starte den ersten Schnellscan.`,
      action: canManage ? { label: "Schnellscan starten", run: () => on.scan(neverScanned) } : undefined };
  }
  const noLynis = reachable.find((h) => !h.lynis_installed);
  if (noLynis) {
    if (noLynis.rpm_ostree) return { text: `„${noLynis.host_name}“: ${RPM_OSTREE_HINT}. Auf dem Server ausführen: ${RPM_OSTREE_INSTALL}. Danach neu starten.` };
    return { text: `Installiere Lynis auf „${noLynis.host_name}“. Es prüft, wie sicher der Server eingestellt ist (Härtung).`,
      action: canManage ? { label: "Lynis installieren", run: () => on.install(noLynis, "lynis"), busyKey: installKey(noLynis.host_id, "lynis") } : undefined };
  }
  return null;
}

/** Abzeichen „Echtzeit-Wächter“ und „Automatische Quarantäne“: grün nur, wenn es auch wirkt; ohne ClamAV auf einem Server
 * gibt es dort nichts, was wacht oder wegsperrt. */
function coverageBadge(on: boolean, name: string, onWord: string, covered: number, total: number, interval?: string): { tone: Tone; text: string } {
  if (!on) return { tone: "warn", text: `${name} aus` };
  if (covered === 0) return { tone: "warn", text: `${name}: an, aber noch auf keinem Server aktiv` };
  if (covered < total) return { tone: "warn", text: `${name}: ${onWord} auf ${covered} von ${total} Servern${interval ?? ""}` };
  return { tone: "good", text: `${name} ${onWord}${interval ?? ""}` };
}

const GLOSSARY: [string, string][] = [
  ["ClamAV", "der Virenscanner. Er läuft kostenlos auf deinen Servern und sucht nach bekannten Schadprogrammen."],
  ["Signaturen", "die Liste bekannter Schadprogramme, mit der ClamAV vergleicht. Sie sollte täglich aktualisiert werden."],
  ["Schnellscan / Tiefenscan", "der Schnellscan prüft typische Ablageorte und ist in Minuten fertig; der Tiefenscan prüft das ganze System und kann Stunden dauern."],
  ["Echtzeit-Wächter", "prüft alle paar Minuten neue und geänderte Dateien."],
  ["Quarantäne", "gefundene Schadsoftware wird weggesperrt statt gelöscht. Du kannst sie zurückholen oder endgültig löschen."],
  ["Lynis, Härtung, Härtungs-Audit", "Lynis prüft, wie sicher ein Server eingestellt ist – das ist das Härtungs-Audit. „Härtung“ heißt: den Server sicherer einstellen. Der Wert geht von 0 (unsicher) bis 100."],
  ["Fail2ban", "sperrt Adressen, die zu oft ein falsches Passwort probieren (Reiter „Einbruchschutz“)."],
];

function Glossary() {
  return (
    <details className="mb-5 rounded-lg border border-white/[0.06] px-3 py-2 text-xs text-white/55" data-testid="glossary">
      <summary className="cursor-pointer select-none text-white/70 hover:text-white">Was bedeuten die Begriffe?</summary>
      <dl className="mt-2 space-y-1.5">
        {GLOSSARY.map(([term, text]) => (
          <div key={term}><dt className="inline font-medium text-white/80">{term}</dt>{" "}<dd className="inline">– {text}</dd></div>
        ))}
      </dl>
    </details>
  );
}

function OverviewTab({
  overview, canManage, onRefresh, onScan, onAudit, onInstall, installing, onOpenThreats, side, onOpen,
}: {
  side: SideSummary;
  onOpen: (tab: Tab) => void;
  overview: Overview;
  canManage: boolean;
  onRefresh: () => void;
  onScan: (h: HostRow) => void;
  onAudit: (h: HostRow) => void;
  onInstall: (h: HostRow, pkg: InstallPackage) => void;
  /** Schlüssel (`installKey`) der Installationen, die gerade laufen. */
  installing: ReadonlySet<string>;
  onOpenThreats: () => void;
}) {
  const s = overview.summary;
  const c = overview.config;
  const hosts = useForHost(overview.hosts);
  const selectedHost = useContext(HostFilter);
  const openThreats = openThreatCount(overview, selectedHost);
  const attention = useForHost(overview.attention ?? []);
  const noServers = s.hosts === 0;
  const step = nextStep(hosts, openThreats, canManage, {
    threats: onOpenThreats, install: onInstall, scan: onScan,
  });
  const realtime = coverageBadge(c.realtime_enabled, "Echtzeit-Wächter", "aktiv", s.protected, s.hosts, ` (alle ${c.watch_interval_min} Min.)`);
  const quarantine = coverageBadge(c.auto_quarantine, "Automatische Quarantäne", "an", s.protected, s.hosts);
  const stepBusy = !!step?.action?.busyKey && installing.has(step.action.busyKey);
  const installRunning = (hostId: string, pkg: InstallPackage) => installing.has(installKey(hostId, pkg));
  return (
    <>
      {step && (
        <div className="mb-5 flex flex-wrap items-center gap-x-4 gap-y-2 rounded-lg border border-[color-mix(in_srgb,var(--color-accent)_35%,transparent)] bg-[color-mix(in_srgb,var(--color-accent)_10%,transparent)] px-4 py-3 text-sm" data-testid="next-step">
          <p className="min-w-0 flex-1"><strong className="font-semibold">Nächster Schritt:</strong> {step.text}</p>
          {step.action && <Button variant="primary" small disabled={stepBusy} onClick={step.action.run}>{stepBusy ? "Installiere …" : step.action.label}</Button>}
          {step.link && <a href={step.link.href} className="text-xs underline underline-offset-2 hover:text-white">{step.link.label}</a>}
        </div>
      )}

      <div className="mb-5 grid grid-cols-1 gap-4 lg:grid-cols-[auto_1fr]">
        {noServers ? (
          <div className="panel px-6 py-4" data-testid="no-servers">
            <p className="text-xs text-white/45">Schutzwert</p>
            {(s.hosts_known ?? 0) > 0 ? (
              <>
                <p className="text-lg font-semibold">Noch kein Server prüfbar – nichts zu bewerten</p>
                <p className="mt-1 max-w-xs text-xs text-white/55">
                  Du hast {s.hosts_known === 1 ? "einen Server" : `${s.hosts_known} Server`} angelegt, aber Nodvard Shield kann noch keinen prüfen.
                  Dafür braucht er einen Linux-Server mit SSH-Zugang (und, falls eingestellt, der passenden Markierung).
                  {deck().hasPermission("hosts.write") && <> <a href="/settings/hosts" className="underline underline-offset-2 hover:text-white">Zugang einrichten</a></>}
                </p>
              </>
            ) : (
              <>
                <p className="text-lg font-semibold">Noch kein Server – nichts zu bewerten</p>
                <p className="mt-1 max-w-xs text-xs text-white/55">
                  Füge zuerst einen Server hinzu.
                  {deck().hasPermission("hosts.write") && <> <a href="/settings/hosts" className="underline underline-offset-2 hover:text-white">Server hinzufügen</a></>}
                </p>
              </>
            )}
          </div>
        ) : (
          <div className="panel flex min-w-0 items-center px-6 py-4"><ScoreRing score={s.score} reasons={s.score_reasons} /></div>
        )}
        <div className="grid grid-cols-2 gap-3 md:grid-cols-4">
          <Stat label="Geschützte Server" value={`${s.protected} / ${s.hosts}`} hint="mit Virenscanner (ClamAV)" tone={noServers ? undefined : s.protected < s.hosts ? "warn" : "good"} />
          <button type="button" onClick={onOpenThreats} className="text-left [&>div]:h-full">
            <Stat label="Offene Bedrohungen" value={openThreats} hint={openThreats ? "Jetzt prüfen →" : "keine"} tone={openThreats ? "bad" : "good"} />
          </button>
          {/* Eine Zahl je Kachel: Quarantäne und Gelöschtes werden nicht zusammengezählt. */}
          <Stat label={selectedHost ? "In Quarantäne (alle Server)" : "In Quarantäne"} value={s.quarantined} hint={findingsLast30Days(s.findings_30d)} />
          <Stat label="Härtung (Ø)" value={s.avg_hardening ?? "–"} hint="von 100 · wie sicher die Server eingestellt sind (Lynis)" tone={s.avg_hardening == null ? undefined : s.avg_hardening >= 70 ? "good" : "warn"} />
        </div>
      </div>

      {attention.length > 0 && (
        <div className="mb-5" data-testid="shield-attention">
          <Card title="Braucht Aufmerksamkeit" padded={false}>
            <ul className="divide-y divide-white/[0.06]">
              {attention.map((a) => {
                const host = overview.hosts.find((h) => h.host_id === a.host_id);
                const hint = a.kind === "signatures" ? signatureUpdateHint(host?.init_system) : null;
                return (
                  <li key={`${a.kind}-${a.host_id}`} className="flex flex-wrap items-center gap-3 px-5 py-3 text-sm">
                    <span aria-hidden="true" className={`h-2 w-2 flex-none rounded-full ${a.tone === "warn" ? "bg-amber-300" : "bg-white/40"}`} />
                    {/* `flex-1` hätte Grundbreite 0: Der Knopf bliebe am Handy daneben und quetschte den Text. */}
                    <div className="min-w-0 flex-[1_1_14rem]" data-testid={`attention-text-${a.kind}-${a.host_id}`}>
                      <p className="break-words font-medium">{a.title}</p>
                      <p className="text-xs text-white/50">{hint ?? a.hint}</p>
                    </div>
                    {canManage && host?.init_system === "systemd" && a.kind === "signatures" && (
                      <Button small disabled={installRunning(host.host_id, "signatures")} onClick={() => onInstall(host, "signatures")}>
                        {installRunning(host.host_id, "signatures") ? installRunningLabel("signatures") : a.action_label}
                      </Button>
                    )}
                  </li>
                );
              })}
            </ul>
          </Card>
        </div>
      )}

      {(side.updates?.hosts || side.guard) && (
        <div className="mb-5 grid grid-cols-1 gap-3 md:grid-cols-2" data-testid="side-summary">
          {!!side.updates?.hosts && (
            <SideLink
              title="Updates"
              tone={side.updates.security ? "bad" : side.updates.errors || side.updates.checked + (side.updates.unsupported ?? 0) < side.updates.hosts || side.updates.packages || side.updates.reboot ? "warn" : side.updates.unsupported ? "neutral" : "good"}
              text={side.updates.errors
                ? `${side.updates.security ? `${count(side.updates.security, "Sicherheitsupdate", "Sicherheitsupdates")} offen. ` : side.updates.packages ? `${count(side.updates.packages, "Update", "Updates")} offen. ` : ""}${count(side.updates.errors, "Update-Prüfung", "Update-Prüfungen")} fehlgeschlagen. Unter „Updates“ den Grund prüfen und erneut versuchen.`
                : side.updates.security
                ? `${count(side.updates.security, "Sicherheitsupdate", "Sicherheitsupdates")} offen`
                : side.updates.packages ? `${count(side.updates.packages, "Update", "Updates")} offen`
                : side.updates.checked + (side.updates.unsupported ?? 0) < side.updates.hosts ? "Update-Stand noch nicht für alle Server bekannt. Unter „Updates“ prüfen."
                : side.updates.unsupported ? side.updates.up_to_date
                  ? `${count(side.updates.up_to_date, "Server", "Server")} aktuell, ${side.updates.unsupported} nicht unterstützt`
                  : `${count(side.updates.unsupported, "Server", "Server")} nicht unterstützt`
                : `Alle ${side.updates.hosts} Server aktuell`}
              onClick={() => onOpen("updates")}
            />
          )}
          {side.guard && (
            <SideLink
              title="Einbruchschutz"
              tone={side.guard.open_events ? "bad" : side.guard.fail2ban_running < side.guard.hosts || (side.guard.ssh_window_status ?? "complete") !== "complete" ? "warn" : "good"}
              text={side.guard.open_events
                ? count(side.guard.open_events, "offenes Ereignis", "offene Ereignisse")
                : side.guard.ssh_window_status === "unavailable"
                  ? `Anzahl der SSH-Fehlversuche unbekannt · ${side.guard.banned} gesperrt`
                  : `${side.guard.ssh_window_status === "partial" ? "mindestens" : "ruhig ·"} ${side.guard.failed_24h} SSH-Fehlversuche in 24 Std., ${side.guard.banned} gesperrt`}
              onClick={() => onOpen("guard")}
            />
          )}
        </div>
      )}

      <div className="mb-5 flex flex-wrap gap-2 text-xs">
        <span className="max-w-full [&>span]:whitespace-normal"><Badge tone={realtime.tone}>{realtime.text}</Badge></span>
        <span className="max-w-full [&>span]:whitespace-normal"><Badge tone={quarantine.tone}>{quarantine.text}</Badge></span>
        <Badge>Schnellscan: {describeSchedule(c.quick_scan_cron, "aus")}</Badge>
        <Badge>Tiefenscan: {describeSchedule(c.deep_scan_cron, "aus")}</Badge>
        <Badge>Härtungs-Audit: {describeSchedule(c.audit_cron, "aus")}</Badge>
        <a href={`/settings/extensions/${EXT_ID}`} className="text-white/50 underline-offset-2 hover:text-white hover:underline">Einstellungen ändern</a>
      </div>
      {!c.auto_quarantine && (
        <p className="-mt-3 mb-5 text-xs text-white/55" data-testid="quarantine-off-hint">
          Automatische Quarantäne ist aus: Ein Fund bleibt offen, du bekommst eine Meldung und verschiebst ihn unter „Quarantäne“ per Knopf. Einschalten kannst du sie in den Einstellungen.
        </p>
      )}

      <Glossary />

      <Card title="Server" padded={false} actions={<Button small variant="ghost" onClick={onRefresh}><Icon name="refresh" size={12} /> Status neu prüfen</Button>}>
        {hosts.length === 0 ? (
          <p className="px-5 py-6 text-sm text-white/50">
            Keine Linux-Server mit SSH-Zugang gefunden. Einrichten unter{" "}
            {deck().hasPermission("hosts.write") ? (
              <a href="/settings/hosts" className="underline underline-offset-2 hover:text-white">Einstellungen → Server &amp; Zugänge</a>
            ) : (
              "Einstellungen → Server & Zugänge"
            )}
            .
          </p>
        ) : (
          <div className="overflow-x-auto p-3 sm:p-0">
            <table role="table" className={`${CARD_TABLE} text-left`}>
              <thead role="rowgroup" className={`${CARD_HEAD} text-xs text-white/40`}>
                <tr role="row" className="border-b border-white/[0.06]">
                  <th role="columnheader" className="px-5 py-2.5 font-medium">Server</th>
                  <th role="columnheader" className="px-3 py-2.5 font-medium" title="ClamAV ist der Virenscanner auf dem Server">Virenschutz</th>
                  <th role="columnheader" className="px-3 py-2.5 font-medium">Letzter Scan</th>
                  <th role="columnheader" className="px-3 py-2.5 font-medium" title="Wie sicher der Server eingestellt ist (geprüft von Lynis), 0 bis 100">Härtung</th>
                  <th role="columnheader" className="px-3 py-2.5 font-medium"><span className="sr-only">Aktionen</span></th>
                </tr>
              </thead>
              <tbody role="rowgroup" className={CARD_BODY}>
                {hosts.map((h) => (
                  <tr role="row" key={h.host_id} data-testid={`host-${h.host_id}`} className={CARD_ROW}>
                    <td role="cell" className={`${CARD_CELL_PLAIN} pb-1 sm:px-5 sm:py-3`}>
                      <p className="font-medium">{h.host_name}</p>
                      {h.rpm_ostree && h.reachable !== false && (!h.clamav_installed || !h.lynis_installed) && (
                        <div className="mt-1 text-xs text-amber-300">
                          <p>{RPM_OSTREE_HINT}</p>
                          <p>Auf dem Server ausführen: <code className="break-all">{RPM_OSTREE_INSTALL}</code>. Danach neu starten.</p>
                        </div>
                      )}
                      {h.reachable === false && <p className="text-xs text-amber-300">nicht erreichbar{h.error ? ` – ${h.error}` : ""}</p>}
                    </td>
                    <td role="cell" data-label="Virenschutz" className={`${CARD_CELL} py-1 sm:px-3 sm:py-3`}>
                      {h.clamav_installed ? (
                        <>
                          <Badge tone="good">ClamAV {h.clamav_version}</Badge>
                          <p className="mt-0.5 text-xs text-white/45">
                            Signaturen {h.signature_version ?? "?"}{signatureDateText(h) ? ` · ${signatureDateText(h)}` : ""}
                            {h.signature_stale === true && <span className="text-amber-300"> · {ageText(h.signature_age_days ?? 0)} alt</span>}
                            {h.signature_stale == null && <span className="text-amber-300"> · Alter unbekannt</span>}
                            {h.freshclam_active === false && <span className="text-amber-300"> · Auto-Update aus</span>}
                            {h.freshclam_active === true && h.init_system === "openrc" && <span> · Auto-Update läuft</span>}
                            {h.freshclam_active == null && h.init_system === "openrc" && (
                              <span className="text-amber-300"> · Status der Auto-Updates unbekannt</span>
                            )}
                            {h.freshclam_active == null && h.init_system === "none" && (
                              <span className="text-amber-300"> · installiert, kein unterstützter Systemdienst</span>
                            )}
                          </p>
                          {h.init_system !== "systemd" && (
                            <p className="mt-0.5 text-xs text-white/50">{signatureUpdateHint(h.init_system)}</p>
                          )}
                        </>
                      ) : h.reachable === false ? <Badge>unbekannt</Badge> : <Badge tone="bad">nicht installiert</Badge>}
                    </td>
                    <td role="cell" data-label="Letzter Scan" className={`${CARD_CELL} py-1 sm:px-3 sm:py-3`}>
                      <ScanCell host={h} />
                    </td>
                    <td role="cell" data-label="Härtung" className={`${CARD_CELL} py-1 sm:px-3 sm:py-3`}>
                      {h.auditing ? <AuditRunning run={h.audit_run} /> : <HardeningCell host={h} />}
                    </td>
                    <td role="cell" className={`${CARD_CELL_PLAIN} sm:px-3 sm:py-3`}>
                      {canManage && (
                        <div className="mt-2 flex flex-wrap gap-1 sm:mt-0 sm:justify-end">
                          {h.clamav_installed && <Button small onClick={() => onScan(h)} disabled={h.scanning}>Scannen</Button>}
                          {h.clamav_installed && h.init_system === "systemd" && (
                            <Button small variant="ghost" title="Die Liste bekannter Schadprogramme jetzt aktualisieren" disabled={installRunning(h.host_id, "signatures")} onClick={() => onInstall(h, "signatures")}>
                              {installRunning(h.host_id, "signatures") ? installRunningLabel("signatures") : "Signaturen"}
                            </Button>
                          )}
                          {!h.clamav_installed && !h.rpm_ostree && h.reachable !== false && (
                            <Button small variant="primary" title="ClamAV ist ein kostenloser Virenscanner. Er wird auf dem Server installiert." disabled={installRunning(h.host_id, "clamav")} onClick={() => onInstall(h, "clamav")}>
                              {installRunning(h.host_id, "clamav") ? installRunningLabel("clamav") : "ClamAV installieren"}
                            </Button>
                          )}
                          {!h.lynis_installed && !h.rpm_ostree && h.reachable !== false && (
                            <Button small title="Lynis prüft, wie sicher der Server eingestellt ist." disabled={installRunning(h.host_id, "lynis")} onClick={() => onInstall(h, "lynis")}>
                              {installRunning(h.host_id, "lynis") ? installRunningLabel("lynis") : "Lynis installieren"}
                            </Button>
                          )}
                          {h.lynis_installed && (
                            <Button small variant="ghost" onClick={() => onAudit(h)}
                              title={h.auditing ? "Das Audit läuft schon – ein Klick zeigt, seit wann." : "Prüft, wie sicher der Server eingestellt ist (Härtung)"}>
                              Audit
                            </Button>
                          )}
                        </div>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Card>
      {hosts.length > 0 && <SecurityChecks canManage={canManage} />}
    </>
  );
}

/** Blendet die technischen Marker-Zeilen aus der Scan-Ausgabe aus: den Rückgabecode `@@scan-rc-…=0` und die feste Marke
 *  aus bereits gespeicherten Läufen. */
function visibleScanOutput(tail: string): string {
  return tail.split("\n").filter((line) => !line.startsWith("@@")).join("\n").trim();
}

// Tiefenscan und Audit auf allen Servern: Ein Fehlklick würde alle stundenlang auslasten, deshalb erst fragen.
function confirmOnAllServers(kind: "deep" | "audit", n: number): Promise<boolean> {
  const where = n === 1 ? "dem Server" : n > 1 ? `allen ${n} Servern` : "allen Servern";
  return deck().confirmDialog(
    kind === "deep"
      ? `Tiefenscan auf ${where} starten? Er prüft das ganze System und kann Stunden dauern. Die Server sind in der Zeit spürbar ausgelastet.`
      : `Härtungs-Audit auf ${where} starten? Lynis braucht je Server einige Minuten, auf großen Servern auch länger.`,
    { confirmLabel: kind === "deep" ? "Tiefenscan starten" : "Audit starten" },
  );
}

function ScansTab({ hosts, canManage, onStarted }: { hosts: HostRow[]; canManage: boolean; onStarted: () => void }) {
  const language = useScanLanguage();
  const [scans, setScans] = useState<ScanRow[] | null>(null);
  const [showWatch, setShowWatch] = useState(false);
  const [open, setOpen] = useState<string | null>(null);
  const [kind, setKind] = useState<"quick" | "deep" | "custom">("quick");
  const [target, setTarget] = useState("all");
  const [paths, setPaths] = useState("");
  const [msg, setMsg] = useState<PageNotice | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const hostFilter = useContext(HostFilter);
  useEffect(() => { setTarget(hostFilter ?? "all"); }, [hostFilter]);

  const load = useCallback(() => {
    call<ScanRow[]>(`${API}/scans?include_watch=${showWatch}${hostFilter ? `&host=${encodeURIComponent(hostFilter)}` : ""}`)
      .then((rows) => { setScans(rows); setLoadError(null); })
      .catch((err: unknown) => setLoadError(errorText(err)));
  }, [showWatch, hostFilter]);
  useEffect(() => { load(); }, [load]);
  const scanning = scans?.some((s) => s.status === "running") ?? false;
  useEffect(() => {
    const t = setInterval(load, scanning ? 4000 : 15_000);
    return () => clearInterval(t);
  }, [scanning, load]);

  async function start() {
    setMsg(null);
    if (kind === "deep" && target === "all" && !(await confirmOnAllServers("deep", hosts.length))) return;
    try {
      const body = { kind, host_ids: target === "all" ? "all" : [target], paths: kind === "custom" ? paths.split(/[\n,]/).map((p) => p.trim()).filter(Boolean) : null };
      const r = await call<{ scans: string[]; auto_quarantine?: boolean; hint?: string }>(`${API}/scans`, { method: "POST", body: JSON.stringify(body) });
      setMsg(r.scans.length ? { kind: r.auto_quarantine === false ? "warn" : "ok", text: `${count(r.scans.length, "Scan", "Scans")} gestartet.${r.auto_quarantine === false ? ` ${r.hint ?? "Funde werden nicht automatisch in die Quarantäne verschoben."}` : ""}` } : { kind: "warn", text: "Läuft bereits oder kein Server verfügbar." });
      load();
      onStarted();
    } catch (err) {
      setMsg({ kind: "error", text: err instanceof Error ? err.message : String(err) });
    }
  }

  return (
    <div className="space-y-5">
      {canManage && (
        <Card title="Scan starten" description="Schnellscan prüft typische Ablageorte (tmp, home, root), der Tiefenscan das ganze System – das kann Stunden dauern.">
          {msg && <RunNotice notice={msg} onClose={() => setMsg(null)} />}
          <div className="flex flex-wrap items-end gap-3">
            <label className="text-sm">
              <span className="mb-1.5 block text-white/70">Art</span>
              <select aria-label="Scan-Art" value={kind} onChange={(e) => setKind(e.target.value as typeof kind)} className={`${inputClass} w-44`}>
                <option value="quick">Schnellscan</option>
                <option value="deep">Tiefenscan</option>
                <option value="custom">Bestimmte Ordner</option>
              </select>
            </label>
            <label className="text-sm">
              <span className="mb-1.5 block text-white/70">Server</span>
              <select aria-label="Scan-Ziel" value={target} onChange={(e) => setTarget(e.target.value)} className={`${inputClass} w-52`}>
                <option value="all">Alle Server</option>
                {hosts.map((h) => <option key={h.host_id} value={h.host_id}>{h.host_name}</option>)}
              </select>
            </label>
            {kind === "custom" && (
              <label className="min-w-[16rem] flex-1 text-sm">
                <span className="mb-1.5 block text-white/70">Ordner (Komma-getrennt)</span>
                <input aria-label="Ordner" value={paths} placeholder="/var/www, /srv/uploads" onChange={(e) => setPaths(e.target.value)} className={`${inputClass} font-mono`} />
              </label>
            )}
            <Button variant="primary" onClick={() => void start()}><Icon name="play" size={13} /> Starten</Button>
          </div>
        </Card>
      )}
      {canManage && <WatchTemplates />}

      <Card
        title="Verlauf"
        padded={false}
        actions={
          <label className="flex items-center gap-2 text-xs text-white/55">
            <input type="checkbox" checked={showWatch} onChange={(e) => setShowWatch(e.target.checked)} /> saubere Wächter-Läufe zeigen
          </label>
        }
      >
        {loadError && <div className="px-5 pt-4"><LoadError what="Der Verlauf" error={loadError} onRetry={load} /></div>}
        {!scans ? (!loadError && <p className="px-5 py-4 text-sm text-white/50">Lade …</p>) : scans.length === 0 ? (
          <p className="px-5 py-6 text-sm text-white/50">Noch keine Scans.</p>
        ) : (
          <ul className="divide-y divide-white/[0.05]" data-testid="scan-list">
            {scans.map((s) => {
              const st = SCAN_STATUS[s.status] ?? { label: s.status, tone: "neutral" as Tone };
              const isOpen = open === s.id;
              const output = s.output_tail ? visibleScanOutput(s.output_tail) : "";
              return (
                <li key={s.id} className="px-5 py-3 text-sm">
                  <button type="button" onClick={() => setOpen(isOpen ? null : s.id)} className="flex w-full flex-wrap items-center gap-2 text-left">
                    <Icon name={isOpen ? "chevron-down" : "chevron-right"} size={14} className="text-white/40" />
                    <Badge tone={st.tone}>{st.label}</Badge>
                    <span className="font-medium">{s.host_name}</span>
                    <span className="text-white/50">{s.kind_label}</span>
                    {s.infected > 0 && <span className="text-red-300">{count(s.infected, "Fund", "Funde")}</span>}
                    {s.files_scanned != null && <span className="text-xs text-white/40">{s.files_scanned.toLocaleString("de-DE")} Dateien</span>}
                    <span className="ml-auto text-xs text-white/40">{when(s.started_at)} · {s.trigger === "schedule" ? "Zeitplan" : "manuell"}</span>
                  </button>
                  {s.status === "running" && s.progress && <p role="status" className="ml-6 mt-1 text-xs text-white/60">{s.progress}</p>}
                  {s.error && <p className="ml-6 mt-1 text-xs text-amber-300">{scanMessage(s.error, language)}</p>}
                  {isOpen && (
                    <div className="ml-6 mt-2 space-y-2">
                      <p className="text-xs text-white/45">Ordner: <span className="font-mono">{s.paths.join(", ")}</span>{s.finished_at ? ` · Dauer ${Math.max(1, Math.round((s.finished_at - s.started_at) / 60))} Min.` : ""}</p>
                      {output && <pre className="max-h-64 overflow-auto whitespace-pre-wrap rounded-md bg-black/40 p-2.5 font-mono text-[11px] text-white/75">{output}</pre>}
                    </div>
                  )}
                </li>
              );
            })}
          </ul>
        )}
      </Card>
    </div>
  );
}

type FindingAction = "quarantine" | "ignore" | "reopen" | "restore" | "delete";

const FINDING_ACTIONS: FindingAction[] = ["quarantine", "ignore", "reopen", "restore", "delete"];

const FINDING_PROGRESS: Record<FindingAction, string> = {
  quarantine: "in Quarantäne verschoben", ignore: "ignoriert", reopen: "wieder beachtet", restore: "wiederhergestellt", delete: "gelöscht",
};

const FINDING_RUNNING_LABEL: Record<FindingAction, string> = {
  quarantine: "Verschiebe …", ignore: "Ignoriere …", reopen: "Beachte wieder …", restore: "Stelle wieder her …", delete: "Lösche …",
};

const FINDING_CONFIRM_LABEL: Record<FindingAction, string> = {
  quarantine: "Verschieben", ignore: "Ignorieren", reopen: "Wieder beachten", restore: "Wiederherstellen", delete: "Löschen",
};

const KEPT_FOR_GOOD = "Findet ein Scan dieselbe Datei mit demselben Fund wieder, meldet Shield sie nicht mehr. Rückgängig geht das unter „Alle, inkl. erledigt“ mit „Wieder beachten“.";

const findingKey = (id: string, action: FindingAction) => `${id}:${action}`;

// Ab so vielen offenen Funden in einem Ordner liegt eher Archivmaterial als ein Befall nahe (zum Beispiel die
// Exploit-Sammlung von Kali Linux).
const MANY_IN_FOLDER = 10;

// So viele Funde liefert die Liste höchstens (Vorgabe im Backend); danach sind alle Zahlen hier nur Untergrenzen.
const FINDINGS_LIST_LIMIT = 200;

interface FindingsPage {
  items: Finding[];
  total: number;
  next_cursor?: string | null;
  revision?: string;
}

interface CrowdedFolder { host_id: string; host_name: string; folder: string; n: number; atLeast: boolean }

const folderCount = (g: CrowdedFolder, one: string, many: string) => `${g.atLeast ? "mindestens " : ""}${count(g.n, one, many)}`;

const PROTECTED_FOLDERS = new Set([
  "/tmp", "/var/tmp", "/dev/shm", "/run", "/etc", "/root", "/home", "/boot", "/bin", "/sbin", "/usr",
  "/usr/bin", "/usr/sbin", "/usr/local/bin", "/var/www", "/srv",
  "/var", "/var/lib", "/var/log", "/var/spool", "/var/mail", "/opt", "/mnt", "/media", "/snap",
  "/usr/local/sbin", "/proc", "/sys",
]);
const PROTECTED_LIB = /^(\/usr)?\/lib(32|64|x32)?$/;

/** Systemordner und ihre direkten Unterordner nimmt Shield nie per Klick aus (gleiche Liste wie im Backend). */
const isProtectedFolder = (folder: string) =>
  [folder, folder.slice(0, folder.lastIndexOf("/")) || "/"].some((p) => PROTECTED_FOLDERS.has(p) || PROTECTED_LIB.test(p));

/** Nur Pfade in Normalform ohne Sternchen lassen sich ausnehmen, sonst gälte beim Scan ein anderer Ordner. */
const isExcludableFolder = (folder: string) =>
  folder.startsWith("/") && !folder.includes("*") && !folder.endsWith("/") && !folder.includes("//") && !folder.split("/").some((p) => p === "." || p === "..")
  && !isProtectedFolder(folder);

const EXCLUDED_NOTE = /^Der Ordner (.+) ist auf allen Servern von den Scans ausgenommen\.$/;

function excludedFolder(f: { note?: string | null }): string | null {
  return f.note?.split("\n").pop()?.match(EXCLUDED_NOTE)?.[1] ?? null;
}

/** Ordner, in denen je Server viele Funde offen sind, der größte zuerst. */
function crowdedFolders(findings: Finding[], listed: number = findings.length): CrowdedFolder[] {
  const atLeast = listed >= FINDINGS_LIST_LIMIT;
  const groups = new Map<string, CrowdedFolder>();
  for (const f of findings) {
    const cut = f.path.lastIndexOf("/");
    if (f.status !== "detected" || cut <= 0) continue;
    const folder = f.path.slice(0, cut);
    if (!isExcludableFolder(folder)) continue;
    const key = `${f.host_id}\n${folder}`;
    const group = groups.get(key) ?? { host_id: f.host_id, host_name: f.host_name, folder, n: 0, atLeast };
    group.n += 1;
    groups.set(key, group);
  }
  const crowded = [...groups.values()].filter((g) => g.n >= MANY_IN_FOLDER);
  // Geschlossen wird alles darunter, Unterordner eingeschlossen: Die Zahl in der Rückfrage zählt es mit.
  for (const g of crowded) {
    g.n = findings.filter((f) => f.status === "detected" && f.host_id === g.host_id && f.path.startsWith(`${g.folder}/`)).length;
  }
  return crowded.sort((a, b) => b.n - a.n);
}

function QuarantineTab({ canManage, hosts, revision, onRefresh }: { canManage: boolean; hosts: HostRow[]; revision: number; onRefresh: () => void }) {
  const language = useScanLanguage();
  const page = usePageActions();
  const { keys: { busy }, signal: unmountSignal } = page;
  const [items, setItems] = useState<Finding[] | null>(null);
  const [filter, setFilter] = useState<"active" | "all">("active");
  const [total, setTotal] = useState(0);
  const [nextOffset, setNextOffset] = useState(0);
  const [nextCursor, setNextCursor] = useState<string | null>(null);
  const [hasMore, setHasMore] = useState(false);
  const [loading, setLoading] = useState(false);
  const [stale, setStale] = useState(false);
  const loadedRevision = useRef<string>();
  const pendingPage = useRef(false);
  const requestedPages = useRef(1);
  const request = useRef(0);
  const [loadError, setLoadError] = useState<{ message: string; offset: number; cursor: string | null } | null>(null);
  const host = useContext(HostFilter);

  const load = useCallback(async (offset = 0, cursor: string | null = null, retry = false) => {
    if (offset && pendingPage.current) return;
    const id = ++request.current;
    pendingPage.current = true;
    setLoading(true);
    // Nach Änderungen kann sich die Seitengrenze verschieben. Deshalb folgen wir den neuen Seitenmarken.
    const append = offset > 0;
    if (append && !retry) requestedPages.current += 1;
    const pagesToLoad = append ? 1 : requestedPages.current;
    const findings: Finding[] = [];
    let pageOffset = offset;
    let pageCursor = cursor;
    let pageTotal = 0;
    let firstRevision = loadedRevision.current;
    let changed = false;
    let more = true;
    let pages = 0;
    try {
      for (; pages < pagesToLoad && more; pages++) {
        const query = new URLSearchParams({ active: String(filter === "active"), offset: String(pageOffset), limit: String(FINDINGS_LIST_LIMIT) });
        if (pageCursor) query.set("cursor", pageCursor);
        if (host) query.set("host", host);
        const result = await call<FindingsPage | Finding[]>(`${API}/findings-page?${query}`);
        if (id !== request.current) return;
        const page: FindingsPage = Array.isArray(result) ? { items: result, total: result.length } : result;
        if (!append && pages === 0) firstRevision = page.revision;
        if (page.revision !== firstRevision) changed = true;
        findings.push(...page.items);
        pageOffset += page.items.length;
        pageCursor = page.next_cursor ?? null;
        pageTotal = page.total;
        more = page.next_cursor === undefined ? pageOffset < pageTotal : pageCursor !== null;
      }
      if (!append) requestedPages.current = pages;
      loadedRevision.current = firstRevision;
      setStale((previous) => changed || (append && previous));
      setItems((old) => [...new Map([...(append ? old ?? [] : []), ...findings].map((f) => [f.id, f])).values()]);
      setNextOffset(pageOffset);
      setNextCursor(pageCursor);
      setHasMore(more);
      setTotal(pageTotal);
      setLoadError(null);
    } catch (err: unknown) {
      if (id === request.current) setLoadError({ message: errorText(err), offset, cursor });
    } finally {
      if (id === request.current) {
        pendingPage.current = false;
        setLoading(false);
      }
    }
  }, [filter, host]);
  const previousLoad = useRef<typeof load>();
  useLayoutEffect(() => {
    if (previousLoad.current !== load) {
      // Bei einer neuen Auswahl gehören Fundzeilen und Seitenmarken zum alten Filter.
      previousLoad.current = load;
      requestedPages.current = 1;
      setItems(null);
      setTotal(0);
      setNextOffset(0);
      setNextCursor(null);
      setHasMore(false);
      setStale(false);
      setLoadError(null);
    }
    load();
    return () => { ++request.current; pendingPage.current = false; };
  }, [load, revision]);

  const hostItems = items ?? [];
  const hostRows = useForHost(hosts);
  const visible = useMemo(
    () => hostItems.filter((f) => filter === "all" || f.status === "detected" || f.status === "quarantined"),
    [hostItems, filter],
  );

  async function act(f: Finding, action: FindingAction) {
    const questions: Record<FindingAction, string> = {
      quarantine: `„${f.path}“ in Quarantäne verschieben?`,
      ignore: `Fund „${f.path}“ ignorieren? Die Datei bleibt, wo sie ist. ${KEPT_FOR_GOOD}`,
      reopen: `„${f.path}“ wieder als Fund beachten? Er steht dann wieder offen. Der nächste Scan meldet die Datei wieder und verschiebt sie, wenn die automatische Quarantäne an ist.`,
      restore: `Die Datei zurücklegen? Laut Fund lag sie in „${f.path}“; zurückgelegt wird an den Ort, den Shield beim Verschieben auf dem Server hinterlegt hat. Nur tun, wenn sicher ist, dass es ein Fehlalarm war. ${KEPT_FOR_GOOD}`,
      delete: `„${f.path}“ endgültig löschen?`,
    };
    const ok = await deck().confirmDialog(questions[action], { danger: action !== "quarantine" && action !== "reopen", confirmLabel: FINDING_CONFIRM_LABEL[action] });
    if (!ok) return;
    const progress = `„${f.path}“ wird ${FINDING_PROGRESS[action]} …`;
    await track(page, findingKey(f.id, action), `„${f.path}“`, progress, async (): Promise<ActionResult> => {
      if (action === "quarantine" || action === "ignore" || action === "reopen") {
        await call(`${API}/findings/${f.id}/${action}`, { method: "POST" });
        return { kind: "ok", text: action === "reopen" ? "Der Fund ist wieder offen. Der nächste Scan meldet die Datei wieder." : "Erledigt." };
      }
      return proposeAndApprove(`${API}/findings/${f.id}/${action}`, {}, "medium", unmountSignal());
    });
    onRefresh();
  }

  async function excludeFolder(g: CrowdedFolder) {
    const folder = await deck().promptDialog(
      "Welchen Ordner samt Unterordnern ausnehmen? Du kannst auch einen übergeordneten Ordner wählen.",
      g.folder,
      { preserveWhitespace: true },
    );
    if (folder === null) return;
    if (!isExcludableFolder(folder) || !(folder === g.folder || g.folder.startsWith(`${folder}/`))) {
      page.report(`exclude:${g.host_id}:${g.folder}`, { kind: "error", text: "Wähle den vorgeschlagenen Ordner oder einen übergeordneten Ordner außerhalb der Systemordner." });
      return;
    }
    g = { ...g, folder, n: hostItems.filter((f) => f.status === "detected" && f.host_id === g.host_id && f.path.startsWith(`${folder}/`)).length };
    const ok = await deck().confirmDialog(
      `Den Ordner „${g.folder}“ samt Unterordnern auf ALLEN Servern von den Scans ausnehmen? Auf ${g.host_name} gibt es darin ${folderCount(g, "offenen Fund", "offenen Funde")}. `
      + "Der Ordner wird dann nirgends mehr geprüft, auch nicht vom Echtzeit-Wächter (der übernimmt es erst, wenn er neu eingeschaltet wird). "
      + "Funde mit bestätigten Pfaden werden geschlossen. Ungeprüfte Funde bleiben offen. "
      + "Entfernst du den Ausschluss unter Einstellungen, „Ausgenommene Ordner“, werden dadurch geschlossene Funde wieder geöffnet, sofern keine andere Ausnahme greift.",
      { danger: true, confirmLabel: "Ordner ausnehmen" },
    );
    if (!ok) return;
    const sure = await deck().confirmDialog(
      `Letzte Frage: Die Ausnahme für „${g.folder}“ samt Unterordnern gilt auf allen Servern, nicht nur auf ${g.host_name}. Shield prüft die Rechte des Ordners nur auf ${g.host_name}. Dort prüft Shield auch die Eigentümer und Schreibrechte der Unterordner und regulären Dateien. Auch in Ordner von root können fremde Dateien gelangen, etwa durch Container. Auf den anderen Servern wird nicht geprüft, ob dort andere Konten in den Ordner schreiben dürfen. Wirklich für alle Server ausnehmen?`,
      { danger: true, confirmLabel: "Ja, für alle Server" },
    );
    if (!sure) return;
    await track(page, `exclude:${g.host_id}:${g.folder}`, `„${g.folder}“`, "Der Ordner wird ausgenommen …", async (): Promise<ActionResult> => {
      const done = await call<{ closed: number; unchecked: number }>(`${API}/findings/exclude-folder`, { method: "POST", body: JSON.stringify({ host_id: g.host_id, folder: g.folder, all_servers: true }) });
      return folderExclusionResult(done.closed, done.unchecked);
    });
    onRefresh();
  }

  async function reopenFolder(folder: string, hostId: string, hostName: string) {
    const ok = await deck().confirmDialog(
      `Alle Funde in „${folder}“ samt Unterordnern auf ${hostName}, die beim Ausnehmen des Ordners geschlossen wurden, wieder als offen beachten? `
      + "Die Ausnahme selbst bleibt bestehen, bis du sie unter Einstellungen, „Ausgenommene Ordner“ löschst. Bis dahin wird der Ordner weiter nicht gescannt.",
      { confirmLabel: "Funde wieder beachten" },
    );
    if (!ok) return;
    await track(page, `reopen-folder:${hostId}:${folder}`, `„${folder}“`, "Die Funde werden wieder geöffnet …", async (): Promise<ActionResult> => {
      const done = await call<{ reopened: number }>(`${API}/findings/reopen-folder`, { method: "POST", body: JSON.stringify({ host_id: hostId, folder }) });
      return { kind: "ok", text: `${count(done.reopened, "Fund", "Funde")} wieder offen.` };
    });
    onRefresh();
  }

  async function setPentestFolders(host: HostRow, enabled: boolean) {
    const question = enabled
      ? `Die fest hinterlegten Werkzeug-Ordner auf ${host.host_name} von Scans ausnehmen und alle offenen Funde darin schließen? Die Ausnahme gilt nur für diesen Server und lässt sich hier wieder rückgängig machen.`
      : `Die Werkzeug-Ordner auf ${host.host_name} wieder prüfen und die dadurch geschlossenen Funde wieder öffnen?`;
    const ok = await deck().confirmDialog(question, { danger: enabled, confirmLabel: enabled ? "Werkzeug-Ordner ausnehmen" : "Wieder prüfen" });
    if (!ok) return;
    await track(page, `pentest:${host.host_id}`, host.host_name, enabled ? "Die Werkzeug-Ordner werden ausgenommen …" : "Die Werkzeug-Ordner werden wieder geprüft …", async (): Promise<ActionResult> => {
      const done = await call<{ changed: number }>(`${API}/findings/pentest-folders`, { method: "POST", body: JSON.stringify({ host_id: host.host_id, os_id: host.os_id ?? "", enabled }) });
      return { kind: "ok", text: `${count(done.changed, "Fund", "Funde")} ${enabled ? "geschlossen" : "wieder geöffnet"}.` };
    });
    onRefresh();
  }

  async function switchRealtime(host: HostRow, enable: boolean) {
    const label = enable ? "Echtzeit einschalten" : "Auf Intervall umstellen";
    const question = enable
      ? `Den Viren-Wächter auf ${host.host_name} in Echtzeit einschalten?`
      : `Den Viren-Wächter auf ${host.host_name} von Echtzeit auf Intervall umstellen?`;
    if (!await deck().confirmDialog(question, { confirmLabel: label })) return;
    await track(page, `realtime:${host.host_id}`, host.host_name, "Der Viren-Wächter wird umgestellt …", () =>
      proposeAndApprove(`${API}/realtime/${encodeURIComponent(host.host_id)}`, { enable }, "medium", unmountSignal()),
    );
    onRefresh();
  }

  async function resetRealtimeBinding(host: HostRow, changedAt: string | null) {
    const confirmed = await deck().confirmDialog(
      `Bestätigst du, dass der bisherige Echtzeit-Wächter für ${host.host_name} auf dem ursprünglichen Server außer Betrieb ist? `
      + "Deck löst nur die gespeicherte Bindung. Einen noch laufenden Wächter musst du auf dem Server ausschalten.",
      { danger: true, confirmLabel: "Wächter-Bindung lösen" },
    );
    if (!confirmed) return;
    await track(page, `realtime:${host.host_id}`, host.host_name, "Die Wächter-Bindung wird gelöst …", async (): Promise<ActionResult> => {
      await call(`${API}/realtime/${encodeURIComponent(host.host_id)}/reset-binding`, {
        method: "POST", body: JSON.stringify({ confirm_stopped: true, changed_at: changedAt }),
      });
      return { kind: "ok", text: "Die Wächter-Bindung wurde gelöst." };
    });
    onRefresh();
  }

  const mayExecute = canManage && deck().hasPermission("hosts.execute");
  const maySwitchRealtime = mayExecute;
  const mayExclude = maySwitchRealtime && deck().hasPermission("extensions.manage");
  const crowded = mayExclude && items && !loadError ? crowdedFolders(items, total) : [];
  const reopenShown = new Set<string>();
  const findingFolder = (f: Finding) => f.path.slice(0, f.path.lastIndexOf("/"));
  // Der Sammel-Knopf steht nur beim ersten sichtbaren Fund je Ordner und Server.
  const reopenFolderOffer = (f: Finding): boolean => {
    const folder = f.status === "ignored" ? excludedFolder(f) : null;
    if (!mayExclude || !folder) return false;
    const key = `${f.host_id}\n${folder}`;
    if (reopenShown.has(key)) return false;
    reopenShown.add(key);
    return true;
  };
  return (
    <>
      {hostRows.filter((h) => h.pentest_system || h.pentest_tools_excluded || h.realtime_configured).map((host) => {
        const changing = busy.has(`pentest:${host.host_id}`) || busy.has(`realtime:${host.host_id}`);
        const reset = host.realtime_reset;
        const hasToolFolders = host.pentest_system || host.pentest_tools_excluded;
        const title = host.pentest_system ? "Pentest-System erkannt"
          : hasToolFolders ? "Werkzeug-Ausnahmen gespeichert" : "Viren-Wächter";
        return (
          <Card key={host.host_id} title={title} className="mb-4">
            <p className="mb-1 text-sm font-medium">{host.host_name}</p>
            {hasToolFolders && <p className="text-sm text-amber-200/90">{host.pentest_system
              ? "Dieser Server ist ein Pentest-System. Die Funde unter /usr/share stammen meist aus mitgelieferten Werkzeugen."
              : "Gespeicherte Werkzeug-Ausnahmen gelten nur für das geprüfte SSH-Ziel. Du kannst sie hier zurücknehmen."}</p>}
            {host.realtime_notice && <p className="mt-2 text-sm text-amber-200/90" role="status">{host.realtime_notice}</p>}
            {reset && <p className="mt-2 text-sm text-amber-200/90" role="status">Die gespeicherte Wächter-Bindung passt nicht zum bestätigten SSH-Ziel. Ein Admin kann sie nach der Außerbetriebnahme lösen.</p>}
            {mayExclude && hasToolFolders && host.realtime_requested && !reset && <p className="mt-2 text-sm text-white/70">Stelle den Viren-Wächter auf Intervall, um die Werkzeug-Ausnahmen zu ändern.</p>}
            <div className="mt-2 flex flex-wrap gap-2">
              {mayExclude && hasToolFolders && !host.realtime_requested && <Button small disabled={changing} onClick={() => void setPentestFolders(host, !host.pentest_tools_excluded)}>
                {host.pentest_tools_excluded ? "Werkzeug-Ordner wieder prüfen" : "Werkzeug-Ordner dieses Systems ausnehmen"}
              </Button>}
              {mayExclude && reset && <Button small disabled={changing} onClick={() => void resetRealtimeBinding(host, reset.changed_at)}>
                Wächter-Bindung lösen
              </Button>}
              {maySwitchRealtime && !reset && host.realtime_requested !== undefined && <Button small disabled={changing} onClick={() => void switchRealtime(host, !host.realtime_requested)}>
                {host.realtime_requested ? "Auf Intervall umstellen" : "Echtzeit einschalten"}
              </Button>}
            </div>
          </Card>
        );
      })}
      {crowded.map((g) => (
        <Card key={`${g.host_id}${g.folder}`} title={`${folderCount(g, "Fund", "Funde")} in einem Ordner`} className="mb-4">
          <p className="text-sm text-amber-200/90" data-testid="crowded-folder">
            Auf {g.host_name} sind {g.atLeast ? "mindestens " : ""}{g.n.toLocaleString("de-DE")} Funde in „{g.folder}“ samt Unterordnern offen. Liegt dort Archivmaterial, etwa eine
            Sammlung von Testdateien oder Exploits, kannst du den Ordner unter „Ausgenommene Ordner“ eintragen. Dann wird er auf allen Servern nicht mehr gescannt.
            Prüfe vorher, ob die Dateien wirklich harmlos sind: Auch ein echter Befall kann viele Funde in einem Ordner haben.
          </p>
          <div className="mt-2">
            <Button small disabled={busy.has(`exclude:${g.host_id}:${g.folder}`)} onClick={() => void excludeFolder(g)}>Diesen Ordner ausnehmen</Button>
          </div>
        </Card>
      ))}
      <Card
        title="Funde & Quarantäne"
        description="Dateien in Quarantäne sind unlesbar und nicht ausführbar (Rechte 000) im Tresor auf dem Server, auf dem sie gefunden wurden."
        padded={false}
        actions={
          <div className="flex flex-wrap items-center gap-2">
            <select aria-label="Filter" value={filter} onChange={(e) => setFilter(e.target.value as typeof filter)} className={`${inputClass} w-auto py-1 text-xs`}>
              <option value="active">Offen &amp; in Quarantäne</option>
              <option value="all">Alle, inkl. erledigt</option>
            </select>
            <Button small disabled={loading} onClick={onRefresh}>Liste aktualisieren</Button>
          </div>
        }
      >
        {loadError && (
          <div className="px-5 py-4">
            <LoadError what="Die Liste der Funde" error={loadError.message} onRetry={() => load(loadError.offset, loadError.cursor, true)} />
            {loadError.offset === 0 && !!items?.length && <p className="text-xs text-white/45">Zuletzt geladener Stand: {count(items.length, "Eintrag", "Einträge")}.</p>}
          </div>
        )}
        {!items && !loadError && <p className="px-5 py-4 text-sm text-white/50">Lade …</p>}
        {items && (!loadError || loadError.offset > 0) && (
          <>
            <p className="px-5 py-2 text-xs text-white/50">{stale || items.length > total
              ? `${items.length.toLocaleString("de-DE")} geladen · aktuell ${total.toLocaleString("de-DE")} Funde`
              : `${items.length.toLocaleString("de-DE")} von ${total.toLocaleString("de-DE")} angezeigt`}</p>
            <ul className="divide-y divide-white/[0.05]" data-testid="findings">
              {visible.length === 0 && <li className="px-5 py-6 text-sm text-white/50">
                {total > 0 ? "Es sind Funde vorhanden, aber diese Seite konnte keinen davon anzeigen. Lade die Liste erneut."
                  : filter === "active" ? "Keine offenen Funde und keine Dateien in Quarantäne. Erledigte Funde findest du unter „Alle, inkl. erledigt“."
                  : "Keine Funde vorhanden."}
              </li>}
              {visible.map((f) => {
                const st = FINDING_STATUS[f.status] ?? { label: f.status, tone: "neutral" as Tone };
                const running = FINDING_ACTIONS.find((a) => busy.has(findingKey(f.id, a)));
                const label = (action: FindingAction, text: string) => (running === action ? FINDING_RUNNING_LABEL[action] : text);
                return (
                  <li key={f.id} className="flex flex-wrap items-center gap-3 px-5 py-3 text-sm">
                    <div className="min-w-0 flex-[1_1_14rem]" data-testid={`finding-text-${f.id}`}>
                      <p className="flex flex-wrap items-center gap-2">
                        <Badge tone={st.tone}>{st.label}</Badge>
                        <span className="font-medium text-red-200">{f.signature}</span>
                      </p>
                      <p className="mt-0.5 truncate font-mono text-xs text-white/70">{f.host_name}: {f.path}</p>
                      <p className="text-xs text-white/40">gefunden {when(f.detected_at)}{f.status_changed_at ? ` · geändert ${when(f.status_changed_at)}` : ""}</p>
                      {f.note && <p className="break-words text-xs text-amber-300">{scanMessage(f.note, language)}</p>}
                      {reopenFolderOffer(f) && (
                        <p className="mt-1"><Button small disabled={busy.has(`reopen-folder:${f.host_id}:${excludedFolder(f)}`)} onClick={() => void reopenFolder(excludedFolder(f)!, f.host_id, f.host_name)}>Alle Funde dieses Ordners wieder beachten</Button></p>
                      )}
                    </div>
                    {canManage && (
                      <div className="flex gap-1">
                        {f.status === "detected" && mayExclude && isExcludableFolder(findingFolder(f)) && (
                          <Button small disabled={busy.has(`exclude:${f.host_id}:${findingFolder(f)}`)} onClick={() => void excludeFolder({
                            host_id: f.host_id,
                            host_name: f.host_name,
                            folder: findingFolder(f),
                            n: hostItems.filter((item) => item.status === "detected" && item.host_id === f.host_id && item.path.startsWith(`${findingFolder(f)}/`)).length,
                            atLeast: items.length >= FINDINGS_LIST_LIMIT,
                          })}>Ordner ausnehmen</Button>
                        )}
                        {f.status === "detected" && mayExecute && <Button small variant="primary" disabled={!!running} onClick={() => void act(f, "quarantine")}>{label("quarantine", "In Quarantäne")}</Button>}
                        {f.status === "detected" && <Button small variant="ghost" disabled={!!running} onClick={() => void act(f, "ignore")}>{label("ignore", "Ignorieren")}</Button>}
                        {f.status === "quarantined" && mayExecute && <Button small disabled={!!running} onClick={() => void act(f, "restore")}>{label("restore", "Wiederherstellen")}</Button>}
                        {f.status === "quarantined" && mayExecute && <Button small variant="danger" disabled={!!running} onClick={() => void act(f, "delete")}>{label("delete", "Endgültig löschen")}</Button>}
                        {(f.status === "ignored" || f.status === "restored") && <Button small variant="ghost" disabled={!!running} onClick={() => void act(f, "reopen")}>{label("reopen", "Wieder beachten")}</Button>}
                      </div>
                    )}
                  </li>
                );
              })}
            </ul>
            {hasMore && !loadError && <div className="px-5 py-3"><Button small disabled={loading} onClick={() => load(nextOffset, nextCursor)}>Ältere anzeigen</Button></div>}
            {(stale || (!hasMore && items.length < total)) && (
              <div className="flex flex-wrap items-center gap-2 px-5 py-3">
                <p className="text-sm text-white/55" role="status">{stale ? "Die Liste kann veraltet sein." : "Die Liste ist unvollständig."}</p>
                <Button small disabled={loading} onClick={onRefresh}>Liste aktualisieren</Button>
              </div>
            )}
          </>
        )}
      </Card>
    </>
  );
}

function HardeningTab({ canManage, hosts, onAudit }: { canManage: boolean; hosts: HostRow[]; onAudit: (hostIds: string[] | "all") => void }) {
  const hostFilter = useContext(HostFilter);
  const [audits, setAudits] = useState<AuditRow[] | null>(null);
  const [open, setOpen] = useState<string | null>(null);
  // Laufende Audits kommen aus der Übersicht (die Seite fragt sie nach, solange eines läuft). Wird eines fertig,
  // ändert sich diese Liste: dann die Ergebnisse neu laden.
  const runningHosts = useForHost(hosts.filter((h) => h.auditing));
  const runningKey = hosts.filter((h) => h.auditing).map((h) => h.host_id).sort().join(",");
  const [loadError, setLoadError] = useState<string | null>(null);
  const [reload, setReload] = useState(0);
  useEffect(() => {
    call<AuditRow[]>(`${API}/audits`)
      .then((a) => { setAudits(a.sort((x, y) => (x.hardening_index ?? 0) - (y.hardening_index ?? 0))); setLoadError(null); })
      .catch((err: unknown) => setLoadError(errorText(err)));
  }, [runningKey, reload]);

  const shown = useForHost(audits ?? []);
  const runningBox = runningHosts.length > 0 && (
    <Card title="Läuft gerade" className="mb-4">
      <ul className="space-y-1.5 text-sm" data-testid="audits-running">
        {runningHosts.map((h) => (
          <li key={h.host_id} className="flex flex-wrap items-center gap-2">
            <span className="font-medium">{h.host_name}</span>
            <AuditRunning run={h.audit_run} />
          </li>
        ))}
      </ul>
      <p className="mt-2 text-xs text-white/45">{AUDIT_DURATION_HINT} Das Ergebnis erscheint hier, sobald es fertig ist.</p>
    </Card>
  );
  const failed = loadError ? <LoadError what="Die Liste der Härtungs-Audits" error={loadError} onRetry={() => setReload((n) => n + 1)} /> : null;
  if (!audits) return <>{runningBox}{failed ?? <p className="text-sm text-white/50">Lade …</p>}</>;
  if (failed) return <>{runningBox}{failed}</>;
  if (shown.length === 0) {
    return (
      <>
        {runningBox}
        {!runningBox && (
          <EmptyState icon="clock" title="Noch kein Härtungs-Audit" text="Lynis ist ein kostenloses Prüfprogramm. Es sucht auf jedem Server nach unsicheren Einstellungen (SSH, Passwortregeln, offene Dienste …) und vergibt einen Härtungswert von 0 bis 100 – je höher, desto sicherer."
            action={canManage && <Button variant="primary" onClick={() => onAudit(hostFilter ? [hostFilter] : "all")}>Audit jetzt starten</Button>} />
        )}
      </>
    );
  }
  const top = topIssues(shown);
  return (
    <>
    {runningBox}
    {top.length > 0 && (
      <Card title="Deine wichtigsten Baustellen" description="Die Hinweise mit der größten Wirkung auf den angezeigten Servern." className="mb-4">
        <TopIssues issues={top} />
      </Card>
    )}
    <div className="grid gap-4 lg:grid-cols-2">
      {shown.map((a) => (
        <Card key={a.id} title={a.host_name} description={`${a.status === "ok" ? "Geprüft" : "Versucht"} ${when(a.created_at)}`}
          actions={a.hardening_index != null && <span className={`text-2xl font-semibold ${a.hardening_index >= 70 ? "text-emerald-300" : "text-amber-300"}`}>{a.hardening_index}</span>}>
          {a.status !== "ok" ? (
            <>
              <p className="text-sm text-amber-300">Letztes Audit fehlgeschlagen ({ago(a.created_at)})</p>
              {a.error && <p className="mt-1 break-words text-xs text-white/50">{a.error}</p>}
            </>
          ) : (
            <>
              <p className="mb-2 text-xs text-white/40">Warnungen ({a.warnings.length})</p>
              {a.warnings.length === 0 ? <p className="mb-3 text-sm text-emerald-300">Keine Warnungen.</p> : (
                <ul className="mb-3 space-y-1 text-sm">{a.warnings.map((w, i) => <LynisFinding key={`${i}:${w}`} entry={w} help={a.help} tone="warning" />)}</ul>
              )}
              <button type="button" onClick={() => setOpen(open === a.id ? null : a.id)} className="flex items-center gap-1 text-xs text-white/55 hover:text-white">
                <Icon name={open === a.id ? "chevron-down" : "chevron-right"} size={12} /> {a.suggestions.length} Verbesserungsvorschläge
              </button>
              {open === a.id && <ul className="mt-2 max-h-72 space-y-1 overflow-auto text-xs text-white/70">{a.suggestions.map((s, i) => <LynisFinding key={`${i}:${s}`} entry={s} help={a.help} tone="suggestion" />)}</ul>}
            </>
          )}
        </Card>
      ))}
    </div>
    </>
  );
}
