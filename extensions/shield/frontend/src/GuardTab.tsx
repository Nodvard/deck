/**
 * Einbruchschutz & Datei-Wächter (Reiter „Einbruchschutz“): Sicherheitsereignisse (Brute-Force, Anmeldung von neuer
 * Adresse, neuer Port, geänderte Systemdatei), je Server SSH-Angriffe, Fail2ban, letzte Anmeldungen, offene Ports und
 * der Stand des Datei-Wächters. Daten: GET /ext/shield/defender/guard und /events.
 */
import { useCallback, useContext, useEffect, useRef, useState } from "react";

import { Badge, Button, Card, EmptyState, Icon, Notice, Stat, inputClass, type Tone } from "../../../_shared/frontend/src/ui";
import { API, HostFilter, ago, call, proposeAndApprove, track, useForHost, usePageActions, useReloadWhenSettled, when, type ActionResult } from "./api";
import { deck } from "../../../_shared/frontend/src/deck";
import { RunNotice, RunNotices, type PageNotice } from "./RunNotice";
import { RootAccessHint, ROOT_ACCESS_MESSAGE, ServerSetupLink } from "./ServerSetupLink";
import { SshHardening } from "./SshHardening";
import { Fail2banSettings } from "./Fail2banSettings";

interface Attacker { ip: string; count: number; users: string[]; last_ts: number | null; banned: boolean }
interface LoginRow { user: string; ip: string; method: string; ts: number | null }
interface PortRow {
  key: string; proto: string; address: string; port: number; process: string | null; public: boolean; new: boolean;
  dynamic?: boolean; count?: number; container?: string | null;
  /** Ohne root zeigt der Server keinen Programmnamen (fehlt bei älteren Ständen). */
  unreadable?: boolean;
  /** Eigener Bereich aus den Einstellungen (von, bis), in den die Ports fallen. */
  span?: [number, number] | null;
}

/** Was bei einem Port ohne Programmnamen dahintersteht: ohne root nicht lesbar, sonst ein Kernel-Dienst. */
function noProcessText(p: PortRow): string {
  if (p.unreadable) return "Programm nicht lesbar (kein root)";
  return p.dynamic ? "ohne Programm (Kernel)" : "unbekanntes Programm";
}

/** Programme mit wechselnden Ports (NFS-Server) und eigene Bereiche erscheinen als ein Eintrag statt mit jedem Port. */
function portName(p: PortRow): string {
  const count = p.count && p.count > 1 ? ` (${p.count})` : "";
  if (p.container) return `Container „${p.container}“ · wechselnde Ports/${p.proto}${count}`;
  if (p.span) return `${p.span[0] === p.span[1] ? `Port ${p.span[0]}` : `Ports ${p.span[0]}–${p.span[1]}`}/${p.proto}${count}`;
  if (p.dynamic) return `wechselnde Ports/${p.proto}${count}`;
  return `${p.port}/${p.proto}`;
}

const SPAN_NOTE = "Ports in eigenen Bereichen meldet der Einbruchschutz nicht einzeln. Den Programmnamen kann sich jedes Programm selbst geben, auch eine Schadsoftware.";

function portTitle(p: PortRow): string {
  if (p.container) return `Container „${p.container}“ · alle ${p.public ? "" : "lokalen "}hohen ${p.proto.toUpperCase()}-Ports werden gemeinsam bestätigt · ${p.process ?? "?"}`;
  if (p.span) return `Eigener Bereich aus den Einstellungen · ${p.process ?? "?"} · ${SPAN_NOTE}`;
  if (p.dynamic) return `Zufällige Ports, ändern sich nach jedem Neustart · ${p.process ?? (p.unreadable ? "Programm nicht lesbar (kein root)" : "ohne Programm")}`;
  return `${p.address}:${p.port} · ${p.process ?? "?"}${p.public ? "" : " · nur lokal"}`;
}

interface GuardView {
  error?: string;
  is_root: boolean;
  ssh_log_found: boolean;
  ssh_log_readable?: boolean | null;
  ssh_journal_short?: boolean;
  ssh_window_uncertain?: boolean;
  ssh_window_error?: string | null;
  ssh_window_error_code?: "log_unavailable" | "clock_unavailable" | null;
  failed_24h: number;
  attackers: Attacker[];
  attacker_count: number;
  logins: LoginRow[];
  /** noaccess = ohne root nicht lesbar – weder „läuft“ noch „gestoppt“. */
  fail2ban: "none" | "stopped" | "running" | "noaccess";
  jails: Record<string, { banned: string[]; total_failed?: number; total_banned?: number }>;
  banned_count: number;
  ports: PortRow[];
  ports_unavailable?: boolean;
  files_watched: number;
  files_pending: string[];
  checked_at: number;
  ssh_port?: string | null;
  ssh_error?: string | null;
  /** null bedeutet, dass die SSH-Einstellungen nicht gelesen werden konnten. */
  ssh_findings?: { key: string; value: string; severity: "info" | "warning" | "critical"; text: string; advice: string }[] | null;
}

interface GuardHost { host_id: string; host_name: string; host_status: string; view: GuardView | null; checking: boolean; open_events: number }

export interface GuardOverview {
  open_events_by_host?: Record<string, number>;
  hosts: GuardHost[];
  summary: { failed_24h: number; ssh_window_status?: "complete" | "partial" | "unavailable"; attackers: number; banned: number; open_events: number; fail2ban_running: number; fail2ban_unreadable?: number; hosts: number; new_ports: number; files_pending: number };
  config: { enabled: boolean; interval_min: number; threshold: number; file_watch: boolean };
}

export interface SecurityEvent {
  id: string;
  host_id: string;
  host_name: string;
  kind: string;
  kind_label: string;
  severity: "info" | "warning" | "critical";
  title: string;
  detail: Record<string, unknown>;
  acknowledged: boolean;
  created_at: number;
}

const SEVERITY: Record<string, { label: string; tone: Tone }> = {
  critical: { label: "kritisch", tone: "bad" },
  warning: { label: "Warnung", tone: "warn" },
  info: { label: "Hinweis", tone: "info" },
};

/** Neuer Port und geänderte Datei: „Ist in Ordnung“ übernimmt den neuen Stand. Bei Angriff, Fail2ban oder neuer
 * Anmelde-Adresse wird nichts übernommen, das Ereignis nur abgehakt: dort bleibt es bei „Zur Kenntnis genommen“
 * (ein „in Ordnung“ für einen Angriff wäre falsch). */
const ACK_TAKES_OVER: Record<string, string> = {
  new_port: "Der Port gilt danach als bekannt und meldet sich nicht wieder.",
  file_changed: "Der neue Stand der Datei gilt danach als richtig.",
};
const ACK_HINT_OTHER = "Das Ereignis wird abgehakt. Gesperrt oder geändert wird dadurch nichts.";
// Wer einen neuen Stand übernimmt, sieht vorher, was das heißt, auch am Handy ohne Tooltip.
const ACK_ONLY_IF: Record<string, string> = {
  new_port: "Nur bestätigen, wenn du den Dienst dahinter kennst.",
  file_changed: "Spätere Änderungen werden mit diesem Stand verglichen. Nur bestätigen, wenn du die Änderung selbst gemacht hast oder kennst.",
};

const SSH_ROOT_ERROR = /\b(?:permission denied|operation not permitted|must be root|keine berechtigung|zugriff verweigert)\b/i;
const SSH_NO_HOSTKEYS = /\bno hostkeys available\b/i;
const SSH_NOT_FOUND = /\bsshd\b.*\bnot found\b/i;

function uniqueSshError(raw: string): string {
  const seen = new Set<string>();
  const kept: string[] = [];
  const sentences = raw.trim().split(/\.\s+/);
  for (const [index, sentence] of sentences.entries()) {
    const part = index < sentences.length - 1 ? `${sentence}.` : sentence;
    const key = part.replace(/\.+$/, "").trim().toLowerCase();
    if (!key || seen.has(key)) continue;
    seen.add(key);
    kept.push(part);
  }
  return kept.join(" ") || raw.trim();
}

function sshLogReadable(view: GuardView): boolean | null {
  if (view.ssh_log_readable !== undefined) return view.ssh_log_readable;
  if (view.ssh_window_error_code === "log_unavailable") return false;
  return view.ssh_log_found ? true : null;
}

function SshLogNotice({ view }: { view: GuardView }) {
  const unavailable = "Keine SSH-Protokollquelle lesbar (journald/auth.log).";
  const readable = sshLogReadable(view);
  const error = readable === false ? unavailable : view.ssh_window_error;
  if (error) return <p className="mb-2 text-xs text-amber-300">{error}</p>;
  if (readable === null) return <p className="mb-2 text-xs text-amber-300">Lesbarkeit der SSH-Protokolle unbekannt. Erneut prüfen.</p>;
  const short = view.ssh_journal_short;
  return <>
    {view.ssh_window_uncertain && (
      <p className="mb-2 text-xs text-amber-300">{short ? "Das SSH-Journal deckt nur einen Teil der letzten 24 Stunden ab." : "Einige SSH-Einträge konnten nicht ausgewertet werden."}</p>
    )}
    {(!view.ssh_window_uncertain || short) && !view.failed_24h && !view.logins.length && (
      <p className="mb-2 text-xs text-white/50">Keine SSH-Anmeldungen {short ? "im verfügbaren Zeitraum" : "in den letzten 24 Stunden"}</p>
    )}
  </>;
}

function SshErrorNotice({ error, isRoot }: { error?: string | null; isRoot: boolean }) {
  const raw = error ? uniqueSshError(error) : "";
  const noHostKeys = SSH_NO_HOSTKEYS.test(raw);
  const needsRoot = !isRoot && (noHostKeys || SSH_ROOT_ERROR.test(raw));
  let explanation = null;
  if (noHostKeys) {
    explanation = isRoot
      ? "Der SSH-Dienst konnte keinen Host-Schlüssel laden."
      : "Die Host-Schlüssel fehlen oder Nodvard Deck darf sie nicht lesen.";
  } else if (SSH_NOT_FOUND.test(raw)) {
    explanation = "Der SSH-Dienst wurde auf dem Server nicht gefunden.";
  }
  return (
    <>
      <p className="text-xs text-white/50">SSH-Einstellungen konnten nicht gelesen werden.</p>
      {explanation && <p className="mt-1 text-xs text-white/50">{explanation}</p>}
      {needsRoot && (
        <>
          <p className="mt-1 text-xs text-white/50">Dafür braucht Nodvard Deck root oder sudo ohne Passwort.</p>
          <p className="mt-1 text-xs text-white/50">{ROOT_ACCESS_MESSAGE}<RootAccessHint text={ROOT_ACCESS_MESSAGE} /></p>
        </>
      )}
      {raw && (
        <blockquote className="mt-1.5 border-l-2 border-white/15 pl-2 text-xs text-white/45">
          <span>Meldung:</span>{" "}
          <code className="font-mono text-white/70">{raw}</code>
        </blockquote>
      )}
    </>
  );
}

const banKey = (hostId: string, ip: string) => `${hostId}:${ip}`;
const fail2banKey = (hostId: string) => `${hostId}:fail2ban`;

type Jails = GuardView["jails"];

/** Der Jail für SSH-Angreifer: `sshd`, sonst ein anderer SSH-Jail; `undefined`, wenn keiner bekannt ist. */
function sshJail(jails: Jails): string | undefined {
  const names = Object.keys(jails).sort();
  return names.includes("sshd") ? "sshd" : names.find((n) => n.includes("ssh"));
}

const defaultJail = (jails: Jails) => sshJail(jails) ?? Object.keys(jails).sort()[0];

const jailOf = (jails: Jails, ip: string) => Object.keys(jails).sort().find((n) => jails[n].banned.includes(ip));

const BANNED_SEARCH_FROM = 20;
const BANNED_SHOWN_MAX = 200;
const IP_LIKE = /^(?=.*[.:])[0-9A-Fa-f:.]{2,45}$/;

function BannedList({ hostId, jails, canManage, busy, onUnban }: {
  hostId: string; jails: Jails; canManage: boolean; busy: (ip: string) => boolean; onUnban: (ip: string, jail: string) => void;
}) {
  const [query, setQuery] = useState("");
  const names = Object.keys(jails).sort();
  const total = names.reduce((n, name) => n + jails[name].banned.length, 0);
  // Fail2ban schreibt Adressen klein. Ohne sichtbares Suchfeld filtert auch kein alter Suchtext mehr.
  const q = total >= BANNED_SEARCH_FROM ? query.trim().toLowerCase() : "";
  // Auf großen Servern sperrt Fail2ban Tausende Adressen; gezeigt wird nur ein Ausschnitt, der Rest über die Suche.
  let left = BANNED_SHOWN_MAX;
  let hidden = 0;
  const groups: { name: string; shown: string[]; count: number }[] = [];
  for (const name of names) {
    const hits = jails[name].banned.filter((ip) => ip.includes(q));
    const shown = hits.slice(0, left);
    left -= shown.length;
    hidden += hits.length - shown.length;
    if (hits.length) groups.push({ name, shown, count: hits.length });
  }
  return (
    <details data-testid={`banned-${hostId}`}>
      <summary className="cursor-pointer text-xs text-white/55 hover:text-white">Gesperrte Adressen ({total})</summary>
      <div className="mt-2 space-y-2 text-xs">
        {total === 0 && <p className="text-white/50">Fail2ban sperrt gerade keine Adresse.</p>}
        {total >= BANNED_SEARCH_FROM && (
          <input type="search" value={query} onChange={(e) => setQuery(e.target.value)} aria-label="Gesperrte Adresse suchen" placeholder="Adresse suchen" className={`${inputClass} w-56`} />
        )}
        {total > 0 && groups.length === 0 && <p className="text-white/50">Keine gesperrte Adresse passt zur Suche.</p>}
        {groups.map((g) => (
          <div key={g.name}>
            <p className="mb-1 text-white/40">Jail {g.name} · {g.count}</p>
            <ul className="space-y-1">
              {g.shown.map((ip) => {
                const label = busy(ip) ? "Entsperre …" : "Entsperren";
                return (
                  <li key={ip} className="flex flex-wrap items-center gap-2">
                    <span className="w-56 font-mono">{ip}</span>
                    {canManage && (
                      <button
                        type="button" disabled={busy(ip)} onClick={() => onUnban(ip, g.name)} aria-label={`${ip} ${label}`}
                        className="text-white/45 hover:text-white disabled:opacity-50"
                      >
                        {label}
                      </button>
                    )}
                  </li>
                );
              })}
            </ul>
          </div>
        ))}
        {hidden > 0 && <p className="text-white/50">… und {hidden} weitere, bitte über die Suche eingrenzen.</p>}
      </div>
    </details>
  );
}

function BanForm({ hostId, jails, busy, onBan }: {
  hostId: string; jails: Jails; busy: (ip: string) => boolean; onBan: (ip: string, jail: string) => Promise<boolean>;
}) {
  const names = Object.keys(jails).sort();
  const [ip, setIp] = useState("");
  const [jail, setJail] = useState(() => defaultJail(jails));
  const value = ip.trim();
  const valid = IP_LIKE.test(value);
  const notAnAddress = /[^0-9A-Fa-f:.]/.test(value);
  const submit = async () => {
    if (valid && await onBan(value, names.includes(jail) ? jail : defaultJail(jails))) setIp("");
  };
  return (
    <form data-testid={`ban-form-${hostId}`} className="mt-2 flex flex-wrap items-center gap-2" onSubmit={(e) => { e.preventDefault(); void submit(); }}>
      <input
        value={ip} onChange={(e) => setIp(e.target.value)} aria-label="Adresse von Hand sperren" placeholder="Adresse, z. B. 203.0.113.9"
        autoCapitalize="off" spellCheck={false} className={`${inputClass} w-56`}
      />
      {names.length > 1 && (
        <select value={jail} onChange={(e) => setJail(e.target.value)} aria-label="Jail" className={`${inputClass} w-36`}>
          {names.map((n) => <option key={n} value={n}>{n}</option>)}
        </select>
      )}
      <Button small type="submit" ariaLabel="Eingegebene Adresse sperren" disabled={!valid || busy(value)}>Sperren</Button>
      {notAnAddress && (
        <p className="w-full text-xs text-white/50">Nur eine einzelne IP-Adresse, keine Bereiche wie /24 und keine Namen.</p>
      )}
      <p className="w-full text-xs text-white/40">
        Die Adresse, von der aus du Deck gerade nutzt, sperrt Shield nicht. Steht Deck hinter einem Reverse-Proxy, trag ihn
        unter „Vertrauenswürdiger Proxy“ ein, damit Shield sie sicher erkennt.
      </p>
    </form>
  );
}

function EventDetail({ ev, onBan, banning }: {
  ev: SecurityEvent; onBan?: (ip: string) => void; banning: (ip: string) => boolean;
}) {
  const d = ev.detail as {
    changes?: { path: string; change: string; severity: string; note: string }[];
    attackers?: { ip: string; count: number; users: string[] }[];
    logins?: LoginRow[];
    ports?: PortRow[];
  };
  return (
    <div className="mt-2 rounded-lg bg-black/25 p-3 text-xs">
      {d.changes && (
        <ul className="space-y-1">
          {d.changes.map((c) => (
            <li key={c.path} className="flex flex-wrap items-center gap-2">
              <Badge tone={SEVERITY[c.severity]?.tone ?? "neutral"}>{c.change === "added" ? "neu" : c.change === "removed" ? "gelöscht" : "geändert"}</Badge>
              <span className="font-mono">{c.path}</span>
              <span className="text-white/50">{c.note}</span>
            </li>
          ))}
        </ul>
      )}
      {d.attackers && (
        <ul className="space-y-1">
          {d.attackers.map((a) => (
            <li key={a.ip} className="flex flex-wrap items-center gap-2">
              <span className="font-mono">{a.ip}</span>
              <span className="text-white/50">{a.count}× · Benutzer: {a.users.join(", ") || "–"}</span>
              {onBan && (
                <button
                  type="button" disabled={banning(a.ip)} onClick={() => onBan(a.ip)}
                  aria-label={`${a.ip} ${banning(a.ip) ? "Sperre …" : "Sperren"}`}
                  className="text-[var(--color-accent)] hover:underline disabled:opacity-50 disabled:no-underline"
                >
                  {banning(a.ip) ? "Sperre …" : "Sperren"}
                </button>
              )}
            </li>
          ))}
        </ul>
      )}
      {d.logins && (
        <ul className="space-y-1">
          {d.logins.map((l) => <li key={l.ip}><span className="font-mono">{l.user}@{l.ip}</span> <span className="text-white/50">· {l.method} · {when(l.ts)}</span></li>)}
        </ul>
      )}
      {d.ports && (
        <ul className="space-y-1">
          {d.ports.map((p) => (
            <li key={p.key}><span className="font-mono">{portName(p)}</span> <span className="text-white/50">· {p.process ?? noProcessText(p)} · {p.public ? `offen auf ${p.address}` : "nur lokal"}</span></li>
          ))}
        </ul>
      )}
    </div>
  );
}

function hostSshSummary(view: GuardView | null): { status: "complete" | "partial" | "unavailable"; failed_24h: number; attackers: number } {
  if (!view || view.error || view.ssh_window_error || sshLogReadable(view) !== true) {
    return { status: "unavailable", failed_24h: 0, attackers: 0 };
  }
  return {
    status: view.ssh_window_uncertain ? "partial" : "complete",
    failed_24h: view.failed_24h,
    attackers: view.attacker_count,
  };
}

export function GuardTab({ canManage }: { canManage: boolean }) {
  const page = usePageActions();
  const { keys: { busy: acting }, signal: unmountSignal } = page;
  const [data, setData] = useState<GuardOverview | null>(null);
  const [events, setEvents] = useState<SecurityEvent[] | null>(null);
  const [showAll, setShowAll] = useState(false);
  const hostFilter = useContext(HostFilter);
  const [eventPage, setEventPage] = useState<{ hostId: string | null; event: SecurityEvent } | null>(null);
  const before = eventPage?.hostId === hostFilter ? eventPage.event : null;
  const [open, setOpen] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<PageNotice | null>(null);
  const [checking, setChecking] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const latestLoad = useRef(0);
  const pendingLoad = useRef<Promise<boolean> | null>(null);

  const load = useCallback(() => {
    const request = ++latestLoad.current;
    const query = new URLSearchParams();
    if (showAll) query.set("all", "true");
    if (hostFilter) query.set("host", hostFilter);
    if (before) {
      query.set("before", String(before.created_at));
      query.set("before_id", before.id);
    }
    const pending = Promise.allSettled([
      call<GuardOverview>(`${API}/guard`), call<SecurityEvent[]>(`${API}/events${query.size ? `?${query}` : ""}`),
    ]).then(([g, e]) => {
      if (request !== latestLoad.current) return false;
      if (g.status === "rejected" || e.status === "rejected") {
        const err: unknown = g.status === "rejected" ? g.reason : e.status === "rejected" ? e.reason : null;
        setError(err instanceof Error ? err.message : String(err));
        return false;
      }
      setData(g.value);
      setEvents(e.value);
      setError(null);
      return true;
    });
    pendingLoad.current = pending;
    return pending;
  }, [showAll, hostFilter, before]);

  useEffect(() => { load(); }, [load, refresh]);
  useReloadWhenSettled(acting, load);
  const busy = checking || !!data?.hosts.some((h) => h.checking);
  useEffect(() => {
    if (!busy) return;
    let active = true;
    let timer: ReturnType<typeof setTimeout>;
    async function schedule() {
      const request = latestLoad.current;
      await pendingLoad.current;
      if (!active) return;
      if (request !== latestLoad.current) {
        void schedule();
        return;
      }
      timer = setTimeout(async () => {
        if (request === latestLoad.current && await load() && active) setChecking(false);
        if (active) void schedule();
      }, 4000);
    }
    void schedule();
    return () => { active = false; clearTimeout(timer); };
  }, [busy, load]);

  // `null`: Der Nutzer hat die Rückfrage abgelehnt, es gibt nichts zu melden.
  async function run(label: string, fn: () => Promise<ActionResult | null>) {
    setNotice(null);
    try {
      const result = await fn();
      if (result) setNotice({ ...result, text: `${label}: ${result.text}` });
    } catch (err) {
      setNotice({ kind: "error", text: `${label}: ${err instanceof Error ? err.message : String(err)}` });
    }
    setRefresh((n) => n + 1);
  }

  const checkNow = (hostIds: string[] | "all" = "all") =>
    run("Prüfung", async () => {
      const r = await call<{ hosts: number }>(`${API}/guard/check`, { method: "POST", body: JSON.stringify({ host_ids: hostIds }) });
      setChecking(true);
      return { kind: "ok", text: r.hosts ? `${r.hosts} Server werden geprüft …` : "läuft bereits." };
    });

  // Stößt nach einer Aktion eine Prüfung an, ohne den Hinweis anzufassen: Das Ergebnis der Aktion soll stehen bleiben.
  const recheck = (hostId: string) =>
    void call(`${API}/guard/check`, { method: "POST", body: JSON.stringify({ host_ids: [hostId] }) }).then(() => setChecking(true)).catch(() => undefined);

  const acknowledge = (ev: SecurityEvent) =>
    run(ev.kind_label, async () => {
      if (ev.kind in ACK_TAKES_OVER) {
        const ports = ev.kind === "new_port" ? (ev.detail as { ports?: PortRow[] }).ports ?? [] : [];
        const scope = [...new Set(ports.filter((p) => p.container).map((p) =>
          `Alle ${p.public ? "" : "lokalen "}hohen ${p.proto.toUpperCase()}-Ports dieser Instanz von „${p.container}“ gelten danach als bekannt, auch künftig geöffnete.`,
        ))].join(" ");
        const ok = await deck().confirmDialog(
          `„${ev.title}“ auf „${ev.host_name}“ als in Ordnung markieren? ${ACK_TAKES_OVER[ev.kind]} ${scope ? `${scope} ` : ""}${ACK_ONLY_IF[ev.kind]}`,
          { confirmLabel: "Ist in Ordnung" },
        );
        if (!ok) return null;
      }
      await call(`${API}/events/${ev.id}/acknowledge`, { method: "POST" });
      return { kind: "ok", text: ev.kind in ACK_TAKES_OVER ? "als in Ordnung markiert." : "zur Kenntnis genommen." };
    });

  // In der Ansicht eines Servers nur dessen Ereignisse: Die anderen hat hier niemand gesehen.
  const acknowledgeAll = (host: { id: string; name: string } | null) =>
    run("Ereignisse", async () => {
      const { through } = await call<{ through: string }>(`${API}/events/acknowledge-all/snapshot`);
      const ok = await deck().confirmDialog(
        `Alle offenen Ereignisse${host ? ` von „${host.name}“` : ""} abhaken, auch ältere außerhalb der angezeigten Liste? Neue Ports und geänderte Dateien gelten danach als bekannt. Ereignisse zu Containerports bleiben offen und müssen einzeln bestätigt werden.`,
        { confirmLabel: "Alle abhaken" },
      );
      if (!ok) return null;
      const query = new URLSearchParams();
      if (host) query.set("host", host.id);
      query.set("through", through);
      const r = await call<{ acknowledged: number; kept_open?: number }>(`${API}/events/acknowledge-all?${query}`, {
        method: "POST",
      });
      const kept = r.kept_open ?? 0;
      if (!kept) return { kind: "ok", text: `${r.acknowledged} abgehakt.` };
      // Als Fehler anzeigen: Was offen bleibt, braucht noch einen Klick.
      throw new Error(
        `${r.acknowledged} abgehakt, ${kept} ${kept === 1 ? "bleibt" : "bleiben"} offen. `
          + "Bestätige die offenen Ereignisse einzeln, um den Grund zu sehen.",
      );
    });

  const jailsOf = (hostId: string): Jails => data?.hosts.find((x) => x.host_id === hostId)?.view?.jails ?? {};

  // Ohne angegebenen Jail: zum Entsperren der, in dem die Adresse steht, zum Sperren der SSH-Jail. Gibt zurück, ob der
  // Vorschlag angenommen wurde.
  async function ban(hostId: string, hostName: string, ip: string, unban = false, jail?: string): Promise<boolean> {
    const jails = jailsOf(hostId);
    const target = jail ?? (unban ? jailOf(jails, ip) ?? defaultJail(jails) : sshJail(jails));
    if (!target) return false;
    const inJail = target === "sshd" ? "" : ` (Jail „${target}“)`;
    const blocked = target === "sshd"
      ? "Von dieser Adresse ist dann keine SSH-Verbindung mehr möglich."
      : `Diese Adresse erreicht dann nichts mehr, was der Jail „${target}“ schützt.`;
    const ok = await deck().confirmDialog(
      unban
        ? `${ip} auf „${hostName}“ wieder freigeben${inJail}?`
        : `${ip} auf „${hostName}“ per Fail2ban sperren${inJail}? ${blocked} Die Sperre endet meist nach der Sperrzeit des `
          + "Jails von selbst; früher zurück geht es hier unter „Gesperrte Adressen“ mit „Entsperren“.",
      { confirmLabel: unban ? "Entsperren" : "Sperren", danger: !unban },
    );
    if (!ok) return false;
    const progress = unban ? `${ip} wird auf „${hostName}“ entsperrt …` : `${ip} wird auf „${hostName}“ gesperrt …`;
    const kind = await track(page, banKey(hostId, ip), `${ip} ${unban ? "entsperren" : "sperren"}`, progress, async () => {
      const result = await proposeAndApprove(`${API}/hosts/${hostId}/ban`, { ip, jail: target, unban }, "low", unmountSignal());
      recheck(hostId);
      return result;
    });
    setRefresh((n) => n + 1);
    return kind !== null && kind !== "error";
  }

  async function installFail2ban(h: GuardHost) {
    const ok = await deck().confirmDialog(
      `Fail2ban auf „${h.host_name}“ installieren? Es sperrt Adressen automatisch, die zu oft ein falsches SSH-Passwort versuchen.`,
      { confirmLabel: "Installieren" },
    );
    if (!ok) return;
    const progress = `Fail2ban wird auf „${h.host_name}“ installiert. Das kann einige Minuten dauern.`;
    await track(page, fail2banKey(h.host_id), `Fail2ban (${h.host_name})`, progress, async () => {
      const result = await proposeAndApprove(`${API}/hosts/${h.host_id}/install`, { package: "fail2ban" }, "medium", unmountSignal());
      recheck(h.host_id);
      return result;
    });
    setRefresh((n) => n + 1);
  }

  const hosts = useForHost(data?.hosts ?? []);
  const shownEvents = useForHost(events ?? []);
  const shownHost = hostFilter ? { id: hostFilter, name: hosts[0]?.host_name ?? shownEvents[0]?.host_name ?? hostFilter } : null;
  if (error) return <Notice text={`Fehler: ${error}`} />;
  if (!data || !events) return <p className="text-sm text-white/50">Lade …</p>;
  const sm = data.summary;
  const openEvents = hostFilter ? data.open_events_by_host?.[hostFilter] ?? hosts[0]?.open_events ?? 0 : sm.open_events;

  if (hosts.length === 0 && shownEvents.length === 0 && openEvents === 0 && !before && !showAll) {
    return <EmptyState icon="eye" title="Keine Server" text="Sobald Linux-Server mit SSH-Zugang angelegt sind, überwacht der Einbruchschutz ihre SSH-Anmeldungen, Ports und wichtigen Dateien." action={<ServerSetupLink className="text-sm" />} />;
  }

  const ssh = hostFilter
    ? hostSshSummary(hosts[0]?.view ?? null)
    : { status: sm.ssh_window_status ?? "complete", failed_24h: sm.failed_24h, attackers: sm.attackers };
  const sshUnavailable = ssh.status === "unavailable";
  const sshPartial = ssh.status === "partial";
  const sshFailures = sshUnavailable ? "unbekannt" : sshPartial ? `mindestens ${ssh.failed_24h}` : ssh.failed_24h;

  return (
    <>
      {page.notices && <RunNotices notices={page.notices} onClose={(key) => page.report(key, null)} />}
      {notice && <RunNotice notice={notice} onClose={() => setNotice(null)} />}

      <p className="mb-4 text-sm text-white/55" data-testid="guard-intro">
        Der Einbruchschutz zeigt, wer sich von außen auf deinen Servern anzumelden versucht (per SSH, dem Fernzugang) und was sich auf ihnen verändert.
        Fail2ban ist ein kleines Programm, das Adressen sperrt, die zu oft ein falsches Passwort probieren.
      </p>

      <div className="mb-4 grid grid-cols-2 gap-3 lg:grid-cols-4">
        <Stat label="Fehlgeschlagene SSH-Anmeldungen" value={sshFailures} hint="letzte 24 Stunden" tone={sshUnavailable || sshPartial || ssh.failed_24h > 100 ? "warn" : undefined} />
        <Stat label="Angreifende Adressen" value={sshUnavailable ? "–" : ssh.attackers} hint={sshPartial ? "bestätigte Adressen" : undefined} />
        <Stat label="Von Fail2ban gesperrt" value={sm.banned} hint={`Fail2ban läuft auf ${sm.fail2ban_running}/${sm.hosts} Servern${sm.fail2ban_unreadable ? ` · bei ${sm.fail2ban_unreadable} nicht lesbar` : ""}`} tone={sm.fail2ban_running < sm.hosts ? "warn" : "good"} />
        <Stat label="Offene Ereignisse" value={openEvents} tone={openEvents ? "bad" : "good"} />
      </div>

      <div className="mb-4 flex flex-wrap items-center gap-2">
        <Badge tone={data.config.enabled ? "info" : "neutral"}><Icon name="clock" size={11} /> {data.config.enabled ? `Prüfung alle ${data.config.interval_min} Min.` : "Automatische Prüfung aus"}</Badge>
        <Badge>Warnung ab {data.config.threshold} Fehlversuchen</Badge>
        <Badge tone={data.config.file_watch ? "good" : "neutral"}>Datei-Wächter {data.config.file_watch ? "an" : "aus"}</Badge>
        <span className="flex-1" />
        {canManage && hosts.length > 0 && <Button onClick={() => void checkNow()}><Icon name="refresh" size={14} /> Alle jetzt prüfen</Button>}
      </div>

      <Card
        title="Sicherheitsereignisse"
        description="Was seit der letzten Bestätigung aufgefallen ist. Jede Auffälligkeit wird genau einmal gemeldet."
        padded={false}
        className="mb-5"
        actions={
          <div className="flex items-center gap-2">
            <label className="flex items-center gap-1.5 text-xs text-white/55">
              <input type="checkbox" checked={showAll} onChange={(e) => { setEventPage(null); setShowAll(e.target.checked); }} /> auch erledigte
            </label>
            {canManage && openEvents > 0 && <Button small onClick={() => void acknowledgeAll(shownHost)}>Alle abhaken</Button>}
          </div>
        }
      >
        <ul className="divide-y divide-white/[0.05]" data-testid="events">
          {shownEvents.length === 0 && <li className="px-5 py-6 text-sm text-emerald-300/80">
            {before ? "Keine älteren Ereignisse." : "Keine offenen Ereignisse – alles ruhig."}
          </li>}
          {shownEvents.map((ev) => {
            const sev = SEVERITY[ev.severity] ?? SEVERITY.info;
            return (
              <li key={ev.id} className={`px-5 py-3 text-sm ${ev.acknowledged ? "opacity-55" : ""}`} data-testid={`event-${ev.id}`}>
                <div className="flex flex-wrap items-center gap-2">
                  <Badge tone={sev.tone}>{sev.label}</Badge>
                  <span className="text-white/60">{ev.host_name}</span>
                  <span className="font-medium">{ev.title}</span>
                  <span className="text-xs text-white/40">{when(ev.created_at)}</span>
                  <span className="flex-1" />
                  <button type="button" onClick={() => setOpen(open === ev.id ? null : ev.id)} className="text-xs text-white/50 hover:text-white">
                    {open === ev.id ? "weniger" : "Details"}
                  </button>
                  {canManage && !ev.acknowledged && <Button small onClick={() => void acknowledge(ev)} title={ACK_TAKES_OVER[ev.kind] ?? ACK_HINT_OTHER}>{ev.kind in ACK_TAKES_OVER ? "Ist in Ordnung" : "Zur Kenntnis genommen"}</Button>}
                </div>
                {open === ev.id && (
                  <EventDetail
                    ev={ev} banning={(ip) => acting.has(banKey(ev.host_id, ip))}
                    onBan={canManage && sshJail(jailsOf(ev.host_id)) ? (ip) => void ban(ev.host_id, ev.host_name, ip) : undefined}
                  />
                )}
              </li>
            );
          })}
        </ul>
        {(before || shownEvents.length === 200) && (
          <div className="flex flex-wrap gap-2 px-5 py-3">
            {before && <Button small onClick={() => { setEvents(null); setEventPage(null); }}>Neueste Ereignisse</Button>}
            {shownEvents.length === 200 && <Button small onClick={() => {
              setEvents(null);
              setEventPage({ hostId: hostFilter, event: shownEvents[shownEvents.length - 1] });
            }}>Ältere Ereignisse</Button>}
          </div>
        )}
      </Card>

      <div className="grid gap-4 xl:grid-cols-2">
        {hosts.map((h) => {
          const v = h.view;
          const f2b = v?.fail2ban;
          return (
            <Card
              key={h.host_id}
              title={h.host_name}
              description={v?.checked_at ? `geprüft ${ago(v.checked_at)}` : "noch nicht geprüft"}
              actions={
                <div className="flex flex-wrap items-center gap-1.5">
                  {h.checking && <Badge tone="info">prüft …</Badge>}
                  {f2b === "running" && <Badge tone="good">Fail2ban aktiv</Badge>}
                  {f2b === "stopped" && <Badge tone="warn">Fail2ban gestoppt</Badge>}
                  {f2b === "none" && <Badge tone="warn">ohne Fail2ban</Badge>}
                  {f2b === "noaccess" && <Badge tone="neutral">Fail2ban: Zustand nicht lesbar (root nötig)</Badge>}
                  {h.open_events > 0 && <Badge tone="bad">{h.open_events} offen</Badge>}
                  {canManage && <Button small variant="ghost" ariaLabel={`${h.host_name} prüfen`} disabled={h.checking} onClick={() => void checkNow([h.host_id])}><Icon name="refresh" size={12} /></Button>}
                </div>
              }
            >
              <div data-testid={`guard-${h.host_id}`}>
                <SshHardening hostId={h.host_id} canManage={canManage} />
                {!v && <p className="text-sm text-white/50">Noch keine Daten – „Alle jetzt prüfen“ startet den ersten Blick.</p>}
                {v?.error && <p className="text-sm text-amber-300">{v.error}<RootAccessHint text={v.error} /></p>}
                {v && !v.error && (
                  <div className="space-y-4 text-sm">
                    {!v.is_root && (
                      <p className="rounded-lg bg-amber-500/10 px-3 py-2 text-xs text-amber-200">
                        Ohne root-Rechte sind SSH-Protokoll, Fail2ban und Programmnamen der Ports nur eingeschränkt lesbar. Zufällige UDP-Ports ohne Programmnamen zählen dann zusammen als ein Eintrag. Ein neues Programm darunter fällt nicht auf.
                        <RootAccessHint text="root-Rechte" />
                      </p>
                    )}

                    <section>
                      <p className="mb-1.5 text-xs text-white/40">SSH – letzte 24 Stunden</p>
                      <SshLogNotice view={v} />
                      <p className="mb-2">
                        {hostSshSummary(v).status === "unavailable" ? (
                          <span className="text-amber-300">Anzahl der Fehlversuche unbekannt</span>
                        ) : (
                          <>
                            <span className={v.failed_24h || v.ssh_window_uncertain ? "text-amber-300" : "text-emerald-300"}>{v.ssh_window_uncertain ? "mindestens " : ""}{v.failed_24h} Fehlversuch{v.failed_24h === 1 ? "" : "e"}</span>
                            <span className="text-white/50"> von {v.attacker_count} Adresse{v.attacker_count === 1 ? "" : "n"}</span>
                          </>
                        )}
                        {v.banned_count > 0 && <span className="text-white/50"> · {v.banned_count} gesperrt</span>}
                      </p>
                      {v.attackers.length > 0 && (
                        <ul className="space-y-1 text-xs">
                          {v.attackers.slice(0, 6).map((a) => (
                            <li key={a.ip} className="flex flex-wrap items-center gap-2">
                              <span className="w-36 font-mono">{a.ip}</span>
                              <span className="tabular-nums text-white/70">{a.count}×</span>
                              <span className="min-w-0 flex-1 truncate text-white/45">{a.users.join(", ")}</span>
                              {a.banned ? (
                                <>
                                  <Badge tone="good">gesperrt</Badge>
                                  {canManage && (
                                    <button
                                      type="button" disabled={acting.has(banKey(h.host_id, a.ip))} onClick={() => void ban(h.host_id, h.host_name, a.ip, true)}
                                      aria-label={`${a.ip} ${acting.has(banKey(h.host_id, a.ip)) ? "Entsperre …" : "entsperren"}`}
                                      className="text-white/45 hover:text-white disabled:opacity-50"
                                    >
                                      {acting.has(banKey(h.host_id, a.ip)) ? "Entsperre …" : "entsperren"}
                                    </button>
                                  )}
                                </>
                              ) : canManage && f2b === "running" && sshJail(v.jails) ? (
                                <button
                                  type="button" disabled={acting.has(banKey(h.host_id, a.ip))} onClick={() => void ban(h.host_id, h.host_name, a.ip)}
                                  aria-label={`${a.ip} ${acting.has(banKey(h.host_id, a.ip)) ? "Sperre …" : "Sperren"}`}
                                  className="text-[var(--color-accent)] hover:underline disabled:opacity-50 disabled:no-underline"
                                >
                                  {acting.has(banKey(h.host_id, a.ip)) ? "Sperre …" : "Sperren"}
                                </button>
                              ) : null}
                            </li>
                          ))}
                        </ul>
                      )}
                      {canManage && f2b === "running" && !sshJail(v.jails) && v.attackers.some((a) => !a.banned) && (
                        <p className="mt-2 text-xs text-white/50">
                          Sperren lässt sich ein Angreifer hier erst, wenn Fail2ban einen Jail für SSH (meist „sshd“) eingeschaltet hat.
                        </p>
                      )}
                      {canManage && f2b === "none" && (
                        <div className="mt-2">
                          <Button small disabled={acting.has(fail2banKey(h.host_id))} onClick={() => void installFail2ban(h)}>
                            {acting.has(fail2banKey(h.host_id)) ? "Installiere …" : "Fail2ban installieren"}
                          </Button>
                        </div>
                      )}
                    </section>

                    {f2b === "running" && (
                      <section data-testid={`fail2ban-${h.host_id}`}>
                        <p className="mb-1.5 text-xs text-white/40">Fail2ban</p>
                        {Object.keys(v.jails).length > 0 && (
                          <p className="mb-2 text-xs text-white/45">
                            Ein Jail ist eine Schutzregel von Fail2ban für einen Dienst, etwa „sshd“ für SSH. Eine Sperre gilt meist
                            nur für die Sperrzeit dieses Jails.
                          </p>
                        )}
                        {Object.keys(v.jails).length === 0 ? (
                          <p className="text-xs text-white/50">Fail2ban läuft, hat aber keinen Jail eingeschaltet und sperrt deshalb nichts.</p>
                        ) : (
                          <>
                            <BannedList
                              hostId={h.host_id} jails={v.jails} canManage={canManage}
                              busy={(ip) => acting.has(banKey(h.host_id, ip))}
                              onUnban={(ip, jail) => void ban(h.host_id, h.host_name, ip, true, jail)}
                            />
                            {canManage && (
                              <BanForm
                                hostId={h.host_id} jails={v.jails}
                                busy={(ip) => acting.has(banKey(h.host_id, ip))}
                                onBan={(ip, jail) => ban(h.host_id, h.host_name, ip, false, jail)}
                              />
                            )}
                          </>
                        )}
                      </section>
                    )}

                    {(f2b === "running" || f2b === "stopped") && (
                      <Fail2banSettings hostId={h.host_id} canManage={canManage} onSaved={() => { recheck(h.host_id); load(); }} />
                    )}

                    {v.ssh_findings === null && (
                      <section data-testid={`sshd-${h.host_id}`}>
                        <p className="mb-1.5 text-xs text-white/40">SSH-Einstellungen</p>
                        <SshErrorNotice error={v.ssh_error} isRoot={v.is_root} />
                      </section>
                    )}
                    {v.ssh_findings && (
                      <section data-testid={`sshd-${h.host_id}`}>
                        <p className="mb-1.5 text-xs text-white/40">SSH-Einstellungen{v.ssh_port ? ` · Port ${v.ssh_port}` : ""}</p>
                        {v.ssh_findings.length === 0 ? (
                          <p className="text-xs text-emerald-300/80">Sicher eingestellt – nur Schlüssel, kein root mit Passwort.</p>
                        ) : (
                          <ul className="space-y-1 text-xs">
                            {v.ssh_findings.map((f) => (
                              <li key={f.key} className="flex flex-wrap items-center gap-2">
                                <Badge tone={SEVERITY[f.severity]?.tone ?? "neutral"}>{SEVERITY[f.severity]?.label ?? f.severity}</Badge>
                                <span>{f.text}</span>
                                <span className="text-white/45">→ besser: <code className="font-mono text-white/70">{f.advice}</code></span>
                              </li>
                            ))}
                          </ul>
                        )}
                      </section>
                    )}

                    {v.logins.length > 0 && (
                      <section>
                        <p className="mb-1.5 text-xs text-white/40">Letzte Anmeldungen</p>
                        <ul className="space-y-0.5 text-xs">
                          {v.logins.slice(0, 5).map((l, i) => (
                            <li key={`${l.ip}-${i}`}><span className="font-mono">{l.user}@{l.ip}</span> <span className="text-white/45">· {l.method === "publickey" ? "Schlüssel" : l.method === "password" ? "Passwort" : l.method} · {l.ts ? when(l.ts) : "–"}</span></li>
                          ))}
                        </ul>
                      </section>
                    )}

                    <section>
                      <p className="mb-1.5 text-xs text-white/40">Offene Ports{!v.ports_unavailable && ` (${v.ports.length})`}</p>
                      <div className="flex flex-wrap gap-1.5">
                        {v.ports.map((p) => (
                          <span
                            key={p.key}
                            title={portTitle(p)}
                            className={`rounded-md px-2 py-0.5 font-mono text-[11px] ${p.new ? "bg-red-500/20 text-red-200" : p.public ? "bg-white/[0.08] text-white/80" : "bg-white/[0.04] text-white/40"}`}
                          >
                            {portName(p)}{p.process ? ` ${p.process}` : ""}{p.new ? " · neu" : ""}
                          </span>
                        ))}
                        {v.ports_unavailable ? (
                          <span className="text-xs text-amber-200">Offene Ports konnten nicht geprüft werden.</span>
                        ) : v.ports.length === 0 && <span className="text-xs text-white/45">keine gefunden</span>}
                      </div>
                      {v.ports.some((p) => p.span) && <p className="mt-1.5 text-xs text-white/45">{SPAN_NOTE}</p>}
                    </section>

                    <section>
                      <p className="mb-1.5 text-xs text-white/40">Datei-Wächter</p>
                      {data.config.file_watch && !v.is_root && (
                        <p className="mb-1.5 text-xs text-amber-200">
                          Ohne Root-Rechte sind manche Dateien nicht lesbar. Fehlende Dateien werden erst mit Root-Rechten geprüft.
                        </p>
                      )}
                      {v.files_pending.length === 0 ? (
                        <p className="text-xs text-emerald-300/80">{v.files_watched} Dateien überwacht – keine offenen Änderungen.</p>
                      ) : (
                        <ul className="space-y-0.5 text-xs">
                          {v.files_pending.map((p) => <li key={p} className="font-mono text-amber-200">{p}</li>)}
                        </ul>
                      )}
                    </section>
                  </div>
                )}
              </div>
            </Card>
          );
        })}
      </div>
    </>
  );
}
