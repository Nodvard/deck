import { CARD_BODY, CARD_CELL, CARD_CELL_PLAIN, CARD_HEAD, CARD_ROW, CARD_TABLE } from "../../../_shared/frontend/src/cardTable";
/**
 * Seite „Server-Zustand“ (Modul-Kennung `system`): Zustand eines Linux-Servers mit Betriebssystem, Auslastung, Platten,
 * fehlgeschlagenen Diensten und Updates. Erreichbar über die Kachel „Server-Zustand“ auf der Server-Seite (`?host=`)
 * oder direkt mit Host-Auswahl.
 */
import { styleRef } from "../../../_shared/frontend/src/csp";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { isActionRunning, runAction, RUNNING_IN_BACKGROUND } from "../../../_shared/frontend/src/actions";
import { authedFetch } from "../../../_shared/frontend/src/api";
import { useUnmountSignal } from "../../../_shared/frontend/src/lifecycle";
import { SettingsLink } from "../../../_shared/frontend/src/SettingsLink";
import { HostPicker, tileFromHost, type HostTile } from "../../../_shared/frontend/src/HostPicker";
import { errorMessage, fetchJson, LoadError } from "../../../_shared/frontend/src/loadError";
import { useUrlParams } from "../../../_shared/frontend/src/location";
import { Button, EmptyState, Notice } from "../../../_shared/frontend/src/ui";
import { deck } from "../../../_shared/frontend/src/deck";
import { dfFailedText, formatBytes, formatUptime } from "./format";
import { type LiveData, LiveView } from "./LiveView";
import { TempLimit } from "./TempLimit";
import { ServiceWatch } from "./ServiceWatch";
import { AlarmRules } from "./AlarmRules";
import { fetchSystem, SystemQueryError } from "./systemQuery";

const HOST_ID = /^[A-Za-z0-9][A-Za-z0-9_-]*$/;

interface HostOut {
  id: string;
  name: string;
  display_name: string;
  address: string;
  os_family: string;
  status: string;
  /** Art und An/Aus für Gruppen und Plaketten der Auswahl (siehe `hostKind.tsx`); fehlen bei älteren Servern. */
  kind?: string | null;
  category?: string;
  parent_label?: string | null;
  power_state?: string | null;
  /** Standard-Zugang, `null` ohne SSH-Zugang (ohne den es nichts zu messen gibt). */
  credential?: unknown;
}

/** Eine Zeile des Widgets "Server-Zustand" (`/ext/system/widgets/health`). */
interface HealthRow {
  host_id: string;
  reachable?: boolean;
  summary: string;
  tone: string;
  cpu_percent?: number | null;
  mem_percent?: number | null;
}

/** Was eine Kachel aus dem Zustand zeigt: die Auslastung als Zusatz, einen Befund (gelb/rot) als Hinweis. */
export function tileState(row: HealthRow | undefined): { extra: string | null; hint: string | null } {
  // Ausgeschaltet (neutral): die Kachel sagt es selbst, ein Zusatz wäre doppelt.
  if (!row || row.tone === "neutral") return { extra: null, hint: null };
  const load = [
    typeof row.cpu_percent === "number" ? `CPU ${Math.round(row.cpu_percent)} %` : null,
    typeof row.mem_percent === "number" ? `RAM ${Math.round(row.mem_percent)} %` : null,
  ].filter(Boolean).join(" · ");
  const problem = row.tone === "warn" || row.tone === "danger" ? row.summary : null;
  return { extra: load || (problem ? null : row.summary), hint: problem };
}

interface Disk { device: string; fstype: string; mount: string; size: number; used: number; available: number; percent: number; tone: string }
interface Finding { tone: string; text: string }

export interface SystemInfo {
  host: { id: string; name: string; address: string };
  os: string | null;
  kernel: string | null;
  arch: string | null;
  hostname: string | null;
  uptime_s: number | null;
  load: number[];
  cpus: number | null;
  cpu_percent: number | null;
  mem_total: number | null;
  mem_available: number | null;
  swap_total: number | null;
  swap_used: number | null;
  disks: Disk[];
  network_mounts?: { fstype: string; mount: string; device: string }[];
  df_status?: string | null;
  df_failed?: boolean;
  failed_units: string[];
  running_units?: string[];
  /** Dienste, für die "Neu starten" überhaupt in Frage kommt (ohne gesperrte wie ssh, dbus, systemd-…). */
  restartable_units?: string[];
  updates: { package: string; security: boolean }[] | null;
  updates_error?: string;
  updates_source?: "ssh";
  ssh_security_updates?: string[];
  reboot_required: boolean;
  temperature_c: number | null;
  temperature_tone?: string;
  findings: Finding[];
}

export { formatBytes, formatUptime } from "./format";

const TONE_TEXT: Record<string, string> = { good: "text-emerald-300", warn: "text-amber-300", danger: "text-red-300" };
const TONE_BAR: Record<string, string> = { good: "bg-emerald-400/70", warn: "bg-amber-400/80", danger: "bg-red-400/80" };

function Bar({ percent, tone }: { percent: number; tone: string }): JSX.Element {
  return (
    <div className="h-1.5 w-full overflow-hidden rounded bg-white/10">
      <div className={`h-full ${TONE_BAR[tone] ?? TONE_BAR.good}`} ref={styleRef({ width: `${Math.min(100, Math.max(0, percent))}%` })} />
    </div>
  );
}

function Stat({ label, value, sub, tone }: { label: string; value: string; sub?: string; tone?: string }): JSX.Element {
  return (
    <div className="panel p-3">
      <p className="text-xs opacity-50">{label}</p>
      <p className={`text-lg font-semibold tabular-nums ${tone && tone !== "good" ? TONE_TEXT[tone] ?? "" : ""}`}>{value}</p>
      {sub && <p className="text-xs opacity-60">{sub}</p>}
    </div>
  );
}

interface Message { kind: "ok" | "error"; text: string }

/** Ein Dienst mit "Neu starten" daneben (nur für Nutzer, die Aktionen vorschlagen dürfen). */
function UnitRow({ unit, tone, canRestart, busy, onRestart }: {
  unit: string;
  tone?: string;
  canRestart: boolean;
  busy: string | null;
  onRestart: (unit: string) => void;
}): JSX.Element {
  return (
    <li className="flex items-center justify-between gap-2 py-0.5">
      <span className={`break-words ${tone ?? ""}`}>{unit}</span>
      {canRestart && (
        <Button small ariaLabel={`${unit} neu starten`} disabled={busy !== null} onClick={() => onRestart(unit)}>
          {busy === unit ? "Startet neu …" : "Neu starten"}
        </Button>
      )}
    </li>
  );
}

function InfoView({ info, canRestart, busyUnit, onRestart, onTempLimitChanged }: {
  info: SystemInfo;
  canRestart: boolean;
  busyUnit: string | null;
  onRestart: (unit: string) => void;
  /** Nach einer neuen Temperaturgrenze: die Farbe der Temperatur hängt von ihr ab. */
  onTempLimitChanged: () => void;
}): JSX.Element {
  const memUsed = info.mem_total != null && info.mem_available != null ? info.mem_total - info.mem_available : null;
  const memPct = memUsed != null && info.mem_total ? (100 * memUsed) / info.mem_total : null;
  const swapPct = info.swap_total ? (100 * (info.swap_used ?? 0)) / info.swap_total : null;
  const security = (info.updates ?? []).filter((u) => u.security).length;
  const sshSecurity = info.ssh_security_updates ?? [];
  const load = info.load.map((l) => l.toFixed(2)).join(" / ");
  // Knöpfe nur, wo der Server den Neustart auch zulässt -- sonst käme die Rückfrage und danach eine Absage.
  const restartable = new Set(info.restartable_units ?? []);
  return (
    <div data-testid="system-info">
      <p className="mb-4 text-sm opacity-70">
        {info.os ?? "Linux"} · Kernel {info.kernel ?? "?"} · {info.arch ?? "?"} · Hostname {info.hostname ?? "?"}
      </p>

      {info.findings.length > 0 ? (
        <ul className="panel mb-4 divide-y divide-white/5 text-sm" data-testid="findings">
          {info.findings.map((f) => (
            <li key={f.text} className={`px-3 py-2 ${TONE_TEXT[f.tone] ?? ""}`}>{f.text}</li>
          ))}
        </ul>
      ) : (
        <p className="panel mb-4 px-3 py-2 text-sm text-emerald-300" data-testid="findings">Alles in Ordnung – nichts braucht Aufmerksamkeit.</p>
      )}

      <div className="mb-6 grid grid-cols-2 gap-3 lg:grid-cols-5">
        <Stat label="Läuft seit" value={formatUptime(info.uptime_s)} />
        <Stat
          label="CPU"
          value={info.cpu_percent != null ? `${info.cpu_percent.toFixed(0)} %` : "Messung nicht verfügbar"}
          sub={`${info.cpus ?? "?"} Kerne${load ? ` · Last ${load}` : ""}`}
        />
        <Stat label="RAM" value={memPct != null ? `${memPct.toFixed(0)} %` : "?"} sub={`${formatBytes(memUsed)} von ${formatBytes(info.mem_total)}`} />
        <Stat label="Swap" value={swapPct != null ? `${swapPct.toFixed(0)} %` : "keiner"} sub={info.swap_total ? `${formatBytes(info.swap_used)} von ${formatBytes(info.swap_total)}` : undefined} />
        <Stat label="Temperatur" value={info.temperature_c != null ? `${info.temperature_c.toFixed(0)} °C` : "–"} tone={info.temperature_tone} />
      </div>
      {info.temperature_c != null && (
        <div className="panel mb-6 p-3"><TempLimit hostId={info.host.id} onChanged={onTempLimitChanged} /></div>
      )}

      <h3 className="mb-2 text-sm font-semibold opacity-70">Dateisysteme</h3>
      <table role="table" className={`${CARD_TABLE} text-left mb-6 w-full text-sm`} data-testid="disks">
        <thead role="rowgroup" className={CARD_HEAD}>
          <tr className="border-b border-white/10 text-left text-xs opacity-60">
            <th className="py-1">Einhängepunkt</th><th className="py-1">Gerät</th><th className="py-1 w-1/3">Belegung</th><th className="py-1">Frei</th>
          </tr>
        </thead>
        <tbody role="rowgroup" className={CARD_BODY}>
          {info.disks.map((d) => (
            <tr role="row" className={CARD_ROW} key={`${d.device}${d.mount}`}>
              <td role="cell" className={`${CARD_CELL_PLAIN} min-w-0 [overflow-wrap:anywhere] py-1 sm:py-1.5 break-words`}>{d.mount}</td>
              <td data-label="Gerät" role="cell" className={`${CARD_CELL} min-w-0 [overflow-wrap:anywhere] py-1 sm:py-1.5 break-words opacity-70`}>{d.device} · {d.fstype}</td>
              <td data-label="Belegung" role="cell" className={`${CARD_CELL} min-w-0 [overflow-wrap:anywhere] py-1 sm:py-1.5 sm:pr-4`}>
                <div className={`mb-0.5 text-xs ${TONE_TEXT[d.tone] ?? ""}`}>{d.percent.toFixed(0)} % von {formatBytes(d.size)}</div>
                <Bar percent={d.percent} tone={d.tone} />
              </td>
              <td data-label="Frei" role="cell" className={`${CARD_CELL} min-w-0 [overflow-wrap:anywhere] py-1 sm:py-1.5 sm:whitespace-nowrap opacity-80`}>{formatBytes(d.available)}</td>
            </tr>
          ))}
        </tbody>
      </table>
      {info.df_failed && (
        <p className="-mt-4 mb-6 text-sm text-amber-300" data-testid="df-timeout">{dfFailedText(info.df_status)}</p>
      )}
      {(info.network_mounts?.length ?? 0) > 0 && (
        <ul className="-mt-4 mb-6 text-sm opacity-80" data-testid="network-mounts">
          {info.network_mounts?.map((m) => <li key={m.mount}>{m.mount} · {m.device} · {m.fstype}: Netzlaufwerk, Belegung nicht gemessen</li>)}
        </ul>
      )}

      <div className="grid gap-6 lg:grid-cols-2">
        <div>
          <h3 className="mb-2 text-sm font-semibold opacity-70">Dienste</h3>
          <ServiceWatch key={info.host.id} hostId={info.host.id} units={[...info.failed_units, ...(info.running_units ?? [])]} />
          {info.failed_units.length === 0 ? (
            <p className="text-sm opacity-70">Keine fehlgeschlagenen systemd-Dienste.</p>
          ) : (
            <ul className="text-sm" data-testid="failed-units">
              {info.failed_units.map((u) => <UnitRow key={u} unit={u} tone="text-red-300" canRestart={canRestart && restartable.has(u)} busy={busyUnit} onRestart={onRestart} />)}
            </ul>
          )}
          {(info.running_units?.length ?? 0) > 0 && (
            <details className="mt-3" data-testid="running-units">
              <summary className="cursor-pointer text-sm">{info.running_units?.length} laufende Dienste</summary>
              <ul className="mt-1 max-h-72 overflow-y-auto text-xs opacity-90">
                {info.running_units?.map((u) => <UnitRow key={u} unit={u} canRestart={canRestart && restartable.has(u)} busy={busyUnit} onRestart={onRestart} />)}
              </ul>
            </details>
          )}
        </div>
        <div>
          <h3 className="mb-2 text-sm font-semibold opacity-70">Updates</h3>
          {info.updates_error && <p className="text-sm text-amber-300">{info.updates_error}</p>}
          {info.updates_error && !info.updates?.length ? null : info.updates == null ? (
            <p className="text-sm opacity-70">Paketverwaltung nicht unterstützt (nur apt).</p>
          ) : info.updates.length === 0 ? (
            <p className="text-sm opacity-70">
              {sshSecurity.length > 0
                ? "Proxmox meldet keine offenen Updates."
                : "Auf dem neuesten Stand (laut letzter Paketlisten-Aktualisierung)."}
            </p>
          ) : (
            <details data-testid="updates">
              <summary className="cursor-pointer text-sm">
                {info.updates.length} Update(s) ausstehend{security ? `, davon ${security} Sicherheits-Update(s)` : ""}
              </summary>
              <ul className="mt-1 columns-2 text-xs opacity-80">
                {info.updates.map((u) => (
                  <li key={u.package} className={`break-words ${u.security ? "text-amber-300" : ""}`}>{u.package}</li>
                ))}
              </ul>
            </details>
          )}
          {info.updates_source === "ssh" && <p className="mt-1 text-xs opacity-70">Quelle: SSH</p>}
          {sshSecurity.length > 0 && (
            <details className="mt-2 text-sm text-amber-300">
              <summary className="cursor-pointer">Sicherheits-Updates laut SSH</summary>
              <ul className="mt-1 columns-2 break-words text-xs">
                {sshSecurity.map((name) => <li key={name}>{name}</li>)}
              </ul>
            </details>
          )}
          {info.reboot_required && <p className="mt-2 text-sm text-amber-300">Neustart nötig, damit installierte Updates greifen.</p>}
        </div>
      </div>
    </div>
  );
}

export function SystemPage(): JSX.Element {
  // Der gewählte Server steht in der Adresszeile (`?host=`) und folgt ihr (location.ts): ein Link von der Server-Seite
  // wirkt auch auf die schon offene Seite, nachdem man hier umgeschaltet hat.
  const [urlParams, updateUrl] = useUrlParams();
  const hostId = urlParams.get("host");
  if (hostId !== null && !HOST_ID.test(hostId)) {
    return <EmptyState icon="search" title="Seite nicht gefunden" />;
  }
  return <SystemView hostId={hostId} onSelect={(id) => updateUrl({ host: id })} />;
}

function SystemView({ hostId, onSelect }: { hostId: string | null; onSelect: (id: string) => void }): JSX.Element {
  // `null`: noch nicht geladen, sonst gäbe es kurz den Leerzustand „kein Server“.
  const [hosts, setHosts] = useState<HostOut[] | null>(null);
  // Serverliste nicht abrufbar: nicht "Noch kein Linux-Server" zeigen, sondern den Grund.
  const [hostsError, setHostsError] = useState<string | null>(null);
  // Zustand je Server für die Kacheln der Auswahl (Widget „Server-Zustand“, 5 min zwischengespeichert): Auslastung
  // und der wichtigste Befund. Nicht zwingend, die Auswahl geht auch ohne.
  const [health, setHealth] = useState<Record<string, HealthRow>>({});
  const [connections, setConnections] = useState<Record<string, boolean>>({});
  const [info, setInfo] = useState<SystemInfo | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [tab, setTab] = useState<"live" | "info">("live");
  const [showRules, setShowRules] = useState(false);
  // Der Server gehört zur Aktion: wechselt man währenddessen den Server, gehört sie nicht mehr zur Ansicht.
  const [busy, setBusy] = useState<{ hostId: string; unit: string } | null>(null);
  const [message, setMessage] = useState<Message | null>(null);
  const unmountSignal = useUnmountSignal();
  const canRestart = deck().hasPermission("hosts.execute");
  const requests = useRef<Record<string, number>>({});
  const hostIdRef = useRef(hostId);
  const tabRef = useRef(tab);
  hostIdRef.current = hostId;
  tabRef.current = tab;
  const busyUnit = busy && busy.hostId === hostId ? busy.unit : null;

  const query = useCallback(async <T,>(id: string, view: "live" | "info"): Promise<T> => {
    const request = (requests.current[id] ?? 0) + 1;
    requests.current[id] = request;
    try {
      const body = await fetchSystem<T>(id, view);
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

  const fetchLive = useCallback((id: string) => query<LiveData>(id, "live"), [query]);

  const loadHosts = useCallback(() => {
    setHosts(null);
    setHostsError(null);
    fetchJson<HostOut[]>("/hosts")
      .then((list) => setHosts(list.filter((h) => h.os_family === "linux")))
      .catch((err: unknown) => {
        setHosts([]);
        setHostsError(errorMessage(err));
      });
  }, []);

  useEffect(() => {
    loadHosts();
    authedFetch("/ext/system/widgets/health")
      .then((res) => (res.ok ? (res.json() as Promise<{ data?: HealthRow[] }>) : null))
      .then((body) => {
        if (body && Array.isArray(body.data)) setHealth(Object.fromEntries(body.data.map((r) => [r.host_id, r])));
      })
      .catch(() => undefined);
  }, [loadHosts]);

  const load = useCallback(async (id: string) => {
    setLoading(true);
    setError(null);
    try {
      const body = await query<SystemInfo>(id, "info");
      // Antwort eines Servers, den man inzwischen verlassen hat: verwerfen.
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

  useEffect(() => {
    setInfo(null);
    if (hostId && tab === "info") void load(hostId);
  }, [hostId, tab, load]);

  const hostName = info?.host.name ?? (hosts ?? []).find((h) => h.id === hostId)?.display_name;
  // Ein Befund kann kritisch sein, obwohl die SSH-Abfrage erfolgreich war.
  const tiles = useMemo<HostTile[] | null>(
    () => hosts === null ? null : hosts.map((h) => {
      const row = health[h.id];
      const reachable = connections[h.id] ?? row?.reachable;
      return {
        ...tileFromHost(h),
        ...tileState(row),
        ...(connections[h.id] === false ? { extra: null, hint: "SSH-Abfrage fehlgeschlagen" } : {}),
        status: h.credential === null ? "no_access" : reachable === undefined ? "unknown" : reachable ? "up" : "down",
        ...(h.credential === null ? { hint: "ohne SSH-Zugang", extra: null } : {}),
      };
    }),
    [hosts, health, connections],
  );

  useEffect(() => { setMessage(null); }, [hostId]);

  /** Vorschlagen und, wer freigeben darf, gleich bestätigen (runAction fragt bei längerer Dauer alle 3 s nach). */
  async function restartUnit(unit: string) {
    if (!hostId) return;
    const ok = await deck().confirmDialog(
      `Dienst ${unit} auf ${hostName ?? "diesem Server"} neu starten? Er ist dabei kurz nicht erreichbar.`,
      { title: "Dienst neu starten", confirmLabel: "Neu starten" },
    );
    if (!ok) return;
    setBusy({ hostId, unit });
    setMessage(null);
    // Ergebnis nur zeigen, wenn man noch beim selben Server ist.
    const show = (m: Message) => { if (hostIdRef.current === hostId) setMessage(m); };
    try {
      const run = await runAction(
        `/ext/system/hosts/${encodeURIComponent(hostId)}/services/restart`,
        { method: "POST", body: JSON.stringify({ unit }) },
        { signal: unmountSignal() },
      );
      const status = run.action.status ?? "";
      if (status === "succeeded") show({ kind: "ok", text: run.action.result?.output || `${unit} neu gestartet.` });
      else if (status === "proposed") show({ kind: "ok", text: "Vorgeschlagen – wartet auf Freigabe unter „Aktionen“." });
      else if (isActionRunning(status)) show({ kind: "ok", text: RUNNING_IN_BACKGROUND });
      else show({ kind: "error", text: run.text });
    } catch (err) {
      show({ kind: "error", text: err instanceof Error ? err.message : String(err) });
    } finally {
      setBusy((b) => (b && b.hostId === hostId && b.unit === unit ? null : b));
      if (hostIdRef.current === hostId && tabRef.current === "info") void load(hostId);
    }
  }

  return (
    <div className="p-4 sm:p-6">
      <div className="mb-4 flex flex-wrap items-center gap-3">
        <h2 className="text-2xl font-semibold tracking-tight">Server-Zustand{hostName ? `: ${hostName}` : ""}</h2>
        {hostId && (
          <div className="flex overflow-hidden rounded-lg border border-white/10 text-xs" role="tablist" aria-label="Ansicht">
            {([["live", "Live"], ["info", "Zustand & Updates"]] as const).map(([key, label]) => (
              <button key={key} type="button" role="tab" aria-selected={tab === key} onClick={() => setTab(key)}
                className={`px-3 py-1 ${tab === key ? "bg-white/15" : "opacity-60 hover:bg-white/5"}`}>
                {label}
              </button>
            ))}
          </div>
        )}
        {hostId && tab === "info" && (
          <button type="button" onClick={() => void load(hostId)} disabled={loading} className="rounded bg-white/10 px-2 py-1 text-xs hover:bg-white/20 disabled:opacity-40">
            {loading ? "Frage ab …" : "Aktualisieren"}
          </button>
        )}
      </div>
      {hostsError && <LoadError what="Die Server-Liste" error={hostsError} onRetry={loadHosts} />}
      {!hostId && hosts !== null && hosts.length > 0 && (
        <p className="mb-2 text-sm opacity-60">Einen Linux-Server wählen – oder auf dessen Server-Seite die Kachel „Server-Zustand“ öffnen.</p>
      )}
      {(hosts === null || hosts.length > 0) && (
        <div className="mb-4">
          <HostPicker hosts={tiles} value={hostId} onChange={onSelect} storageKey="system" />
        </div>
      )}
      {!hostId && hosts !== null && hosts.length === 0 && !hostsError && (
        <EmptyState
          icon="eye"
          title="Noch kein Linux-Server"
          text="Lege unter Server & Zugänge einen Linux-Server mit SSH-Zugang an. Dann siehst du hier seine Auslastung, Dienste und Updates."
          action={<SettingsLink to="/settings/hosts" permission="hosts.write">Server &amp; Zugänge öffnen</SettingsLink>}
        />
      )}
      {hostId && tab === "live" && <LiveView hostId={hostId} fetchLive={fetchLive} />}
      {hostId && <div className="my-3">
        <button type="button" className="rounded bg-white/10 px-3 py-2 text-sm" aria-expanded={showRules} onClick={() => setShowRules((shown) => !shown)}>Alarm-Regeln</button>
        {showRules && <AlarmRules key={hostId} hostId={hostId} />}
      </div>}
      {tab === "info" && error && <p className="text-sm text-red-400">Fehler: {error}</p>}
      {hostId && tab === "info" && loading && !info && <p className="text-sm opacity-60">Frage den Server ab … (dauert gut eine Sekunde, die CPU-Last wird über 1 s gemessen)</p>}
      {tab === "info" && message && <Notice kind={message.kind} text={message.text} onClose={() => setMessage(null)} />}
      {tab === "info" && info && <InfoView info={info} canRestart={canRestart} busyUnit={busyUnit} onRestart={(u) => void restartUnit(u)} onTempLimitChanged={() => void load(info.host.id)} />}
    </div>
  );
}
