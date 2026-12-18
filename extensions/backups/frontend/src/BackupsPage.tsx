import { CARD_BODY, CARD_CELL, CARD_CELL_PLAIN, CARD_HEAD, CARD_ROW, CARD_TABLE } from "../../../_shared/frontend/src/cardTable";
/**
 * Backups-Seite (PageSpec `component="BackupsPage"`): jeder konfigurierte VZDump-Job pro VM als eigene Zeile mit
 * strukturiertem Status, damit ein fehlschlagender Job nicht unbemerkt bleibt. `retry()` legt über das Gate einen
 * Vorschlag an und bestätigt ihn selbst, wenn der Nutzer `actions.approve:<risk>` hat.
 */
import { Fragment, useCallback, useEffect, useRef, useState } from "react";
import type { FormEvent } from "react";

import { ACTION_STATUS_LABEL, isActionRunning, RUNNING_IN_BACKGROUND, settleAction } from "../../../_shared/frontend/src/actions";
import { authedFetch, authedFetchConfirmed, errorFromBody, errorText } from "../../../_shared/frontend/src/api";
import { CertificateStatus, ConnectionCertificate } from "../../../_shared/frontend/src/certificate";
import { dropConnectionToken } from "../../../_shared/frontend/src/connectionToken";
import { useUnmountSignal } from "../../../_shared/frontend/src/lifecycle";
import { errorMessage, fetchJson, LoadError, UNREADABLE_ANSWER_TEXT } from "../../../_shared/frontend/src/loadError";
import { useUrlParams } from "../../../_shared/frontend/src/location";
import { deck } from "../../../_shared/frontend/src/deck";

import { FailureCause } from "./FailureCause";
import { RestoreCopyPanel } from "./RestoreCopy";

interface ConnectionOut {
  name: string;
  base_url: string;
  token_id: string;
  tls_insecure_skip_verify: boolean;
  /** Gemerkter Fingerabdruck des Zertifikats (`AB:CD:…`), sonst null. */
  tls_fingerprint_sha256?: string | null;
  tls_fingerprint_invalid?: boolean;
  enabled: boolean;
  has_token: boolean;
}

/** Job-ID einer Zeile; ältere Antworten ohne `job_id` tragen sie als zweiten Teil der Referenz. */
function jobIdOf(job: { job_id?: string; job_ref: string }): string {
  return job.job_id ?? job.job_ref.split("--")[1] ?? "";
}

interface JobOut {
  job_ref: string;
  read_only?: boolean;
  job_id?: string;
  connection: string;
  vmid: string;
  name: string;
  host_id: string | null;
  node: string | null;
  storage: string | null;
  schedule: string | null;
  enabled: boolean;
  last_status: string;
  coverage_note?: string | null;
  last_run_at: number | null;
  next_run_at?: number | null;
  retention?: string | null;
  /** Nur bei `last_status: "unreachable"` -- eine Verbindung, die nicht antwortet. */
  error?: string;
}

interface InventoryEntry {
  connection: string;
  vmid: string;
  read_only?: boolean;
  count: number;
  total_size: number;
  newest_at: number | null;
  oldest_at: number | null;
  storages: string[];
}

type Inventory = Map<string, InventoryEntry>;

function inventoryKey(row: Pick<InventoryEntry, "connection" | "vmid" | "read_only">): string {
  return JSON.stringify([row.connection, row.vmid, row.read_only === true]);
}

interface OrphanEntry extends InventoryEntry {
  kind: string | null;
}

function formatSize(bytes: number): string {
  if (bytes >= 1e12) return `${(bytes / 1e12).toFixed(1).replace(/\.0$/, "")} TB`;
  if (bytes >= 1e9) return `${(bytes / 1e9).toFixed(1).replace(/\.0$/, "")} GB`;
  return `${Math.round(bytes / 1e6)} MB`;
}

/** Was tatsächlich auf den Backup-Speichern liegt, einmal laden und je Gast nachschlagen. Scheitert das Lesen, bleibt
 * `inventory` leer (`null`) und `error` nennt den Grund: sonst stünde bei jedem Gast „keine Sicherung vorhanden“. */
function useInventory(): { inventory: Inventory | null; orphans: OrphanEntry[]; error: string | null; reload: () => void } {
  const [inventory, setInventory] = useState<Inventory | null>(null);
  const [orphans, setOrphans] = useState<OrphanEntry[]>([]);
  const [error, setError] = useState<string | null>(null);
  const reload = useCallback(() => {
    setError(null);
    fetchJson<{ guests: InventoryEntry[]; orphans?: OrphanEntry[] }>("/ext/backups/inventory")
      .then((body) => {
        setInventory(new Map((body.guests ?? []).map((g) => [inventoryKey(g), g])));
        setOrphans(body.orphans ?? []);
      })
      .catch((err: unknown) => setError(errorMessage(err)));
  }, []);
  useEffect(() => {
    reload();
  }, [reload]);
  return { inventory, orphans, error, reload };
}

function inventoryText(entry: InventoryEntry | undefined): string {
  if (!entry || entry.count === 0) return "keine Sicherung vorhanden";
  const newest = formatEpoch(entry.newest_at);
  return `${entry.count}× · neueste ${newest} · ${formatSize(entry.total_size)} (${entry.storages.join(", ")})`;
}

/** Gast, den kein Backup-Job erfasst (Proxmox' eigene Auswertung). */
interface UnprotectedGuest {
  connection: string;
  vmid: string;
  display_vmid?: string;
  read_only?: boolean;
  name: string;
  host_id: string | null;
  kind: string;
  acknowledged?: boolean;
  note?: string | null;
}

/** Neuer Backup-Job mit eigener Aufbewahrung für einen ungesicherten Gast. */
function NewJobForm({ guest, defaultStorage, onDone }: { guest: UnprotectedGuest; defaultStorage: string; onDone: (message: string | null) => void }): JSX.Element {
  const unmountSignal = useUnmountSignal();
  const [schedule, setSchedule] = useState("sun 02:00");
  const [storage, setStorage] = useState(defaultStorage);
  const [keepLast, setKeepLast] = useState(3);
  const [busy, setBusy] = useState(false);

  async function create() {
    const signal = unmountSignal();
    setBusy(true);
    try {
      const confirmed = await deck().confirmDialog(
        `Backup-Job für „${guest.name}“ anlegen? Nach der Aufbewahrungsregel können beim nächsten erfolgreichen Lauf ältere Sicherungen dieses Gasts auf „${storage}“ gelöscht werden, auch manuelle und die anderer Jobs.`,
        { danger: true, confirmLabel: "Anlegen" },
      );
      if (!confirmed || signal.aborted) return;
      const res = await postWithSpaceCheck(`/ext/backups/unprotected/${encodeURIComponent(guest.connection)}/${guest.vmid}/job`, {
        values: { schedule, storage, "keep-last": keepLast },
      });
      if (res === null) return;
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(errorFromBody(body, res.status));
      const { action, approved } = await settleAction(body, { signal });
      if (approved) {
        onDone(
          action.status === "succeeded" ? action.result?.output ?? "Angelegt."
            : isActionRunning(action.status) ? RUNNING_IN_BACKGROUND
            : `Fehlgeschlagen: ${action.result?.error ?? action.status}`,
        );
      } else {
        onDone(action.status === "proposed" ? `Vorgeschlagen – Freigabe durch einen Admin nötig, siehe "Aktionen".` : ACTION_STATUS_LABEL[action.status ?? ""] ?? action.status ?? "?");
      }
    } catch (err) {
      onDone(`Fehler: ${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="my-1 flex flex-wrap items-end gap-2 p-2 text-xs panel" data-testid={`new-job-${guest.connection}-${guest.vmid}`}>
      <label className="flex flex-col gap-0.5"><span className="opacity-60">Zeitplan</span>
        <input value={schedule} onChange={(e) => setSchedule(e.target.value)} className="w-32 px-2 py-1 rounded-lg border border-white/10 bg-black/25 outline-none focus:border-[var(--color-accent)]" /></label>
      <label className="flex flex-col gap-0.5"><span className="opacity-60">Speicher</span>
        <input value={storage} onChange={(e) => setStorage(e.target.value)} className="w-32 px-2 py-1 rounded-lg border border-white/10 bg-black/25 outline-none focus:border-[var(--color-accent)]" /></label>
      <label className="flex flex-col gap-0.5"><span className="opacity-60">Letzte behalten</span>
        <input type="number" min={1} value={keepLast} onChange={(e) => setKeepLast(Number(e.target.value))} className="w-16 px-2 py-1 rounded-lg border border-white/10 bg-black/25 outline-none focus:border-[var(--color-accent)]" /></label>
      <button type="button" disabled={busy || !schedule || !storage} onClick={() => void create()} className="rounded bg-emerald-500/20 px-3 py-1 text-emerald-300 hover:bg-emerald-500/30 disabled:opacity-40">
        {busy ? "…" : "Anlegen"}
      </button>
      <button type="button" onClick={() => onDone(null)} className="rounded px-2 py-1 opacity-70 hover:opacity-100">Abbrechen</button>
    </div>
  );
}

/** „Als Kopie wiederherstellen“ nur, wenn es eine Sicherung gibt und der Nutzer Aktionen auslösen darf. */
function canRestore(entry: InventoryEntry | undefined): boolean {
  return !!entry && entry.count > 0 && deck().hasPermission("hosts.execute");
}

function RestoreButton({ open, onClick }: { open: boolean; onClick: () => void }): JSX.Element {
  return (
    <button type="button" onClick={onClick} className="ml-2 px-1.5 py-0.5 text-xs border border-white/10 bg-white/[0.06] hover:bg-white/[0.12] rounded-lg transition">
      {open ? "Wiederherstellen schließen" : "Als Kopie wiederherstellen"}
    </button>
  );
}

function UnprotectedSection({ inventory, defaultStorage = "", onChanged }: { inventory: Inventory | null; defaultStorage?: string; onChanged?: () => void }): JSX.Element | null {
  const [creating, setCreating] = useState<string | null>(null);
  const [restoring, setRestoring] = useState<string | null>(null);
  const [data, setData] = useState<{ guests: UnprotectedGuest[]; errors: { connection: string; error: string }[] } | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  // Nicht ladbar: sagen statt den Abschnitt still wegzulassen, das sähe aus wie „alle Gäste haben einen Backup-Job“.
  const [loadError, setLoadError] = useState<string | null>(null);

  const load = useCallback(() => {
    setLoadError(null);
    fetchJson<{ guests: UnprotectedGuest[]; errors: { connection: string; error: string }[] }>("/ext/backups/unprotected")
      .then((body) => setData({ guests: body.guests ?? [], errors: body.errors ?? [] }))
      .catch((err: unknown) => setLoadError(errorMessage(err)));
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  // "Bewusst ohne Backup" ist eine Konfigurationsentscheidung -> settings.write.
  const canDecide = deck().hasPermission("settings.write");

  async function acknowledge(g: UnprotectedGuest) {
    const note = await deck().promptDialog(`${g.name} bewusst ohne Backup lassen? Kurze Begründung (optional):`);
    if (note === null) return;
    await setAcknowledged(g, { method: "PUT", body: JSON.stringify({ note }) });
  }

  async function setAcknowledged(g: UnprotectedGuest, init: RequestInit) {
    setMessage(null);
    const res = await authedFetch(`/ext/backups/unprotected/${encodeURIComponent(g.connection)}/${encodeURIComponent(g.vmid)}/acknowledged`, init);
    if (!res.ok) {
      setMessage(`Fehler: ${await errorText(res)}`);
      return;
    }
    load();
  }

  if (loadError && !data) {
    return (
      <section className="mb-4 rounded border border-white/10 p-3" data-testid="unprotected">
        <LoadError compact what="Die Liste der Gäste ohne Backup-Job" error={loadError} onRetry={load} />
      </section>
    );
  }
  if (!data || (data.guests.length === 0 && data.errors.length === 0)) return null;
  const open = data.guests.filter((g) => !g.acknowledged);
  const accepted = data.guests.filter((g) => g.acknowledged);
  const line = (g: UnprotectedGuest) => (
    <>
      {g.name} <span className="opacity-60">· {g.kind} {g.display_vmid ?? g.vmid} · {g.connection}</span>
      {inventory && <span className="opacity-60"> · {inventoryText(inventory.get(inventoryKey(g)))}</span>}
    </>
  );
  return (
    <section
      className={`mb-4 rounded border p-3 ${open.length > 0 ? "border-amber-500/40 bg-amber-500/5" : "border-white/10"}`}
      data-testid="unprotected"
    >
      <h3 className={`text-sm font-semibold ${open.length > 0 ? "text-amber-300" : "opacity-80"}`}>Ohne Backup-Job ({open.length})</h3>
      <p className="mb-2 text-xs opacity-70">Diese Gäste sichert kein Backup-Job in Proxmox. Geht die Disk verloren, sind sie weg.</p>
      <ul className="space-y-0.5 text-sm">
        {open.map((g) => (
          <li key={inventoryKey(g)}>
            {line(g)}
            {canDecide && !g.read_only && (
              <button type="button" onClick={() => setCreating(creating === `${g.connection}-${g.vmid}` ? null : `${g.connection}-${g.vmid}`)}
                className="ml-2 rounded bg-emerald-500/20 px-1.5 py-0.5 text-xs text-emerald-300 hover:bg-emerald-500/30">
                Job anlegen
              </button>
            )}
            {canDecide && !g.read_only && (
              <button type="button" onClick={() => void acknowledge(g)} className="ml-2 px-1.5 py-0.5 text-xs border border-white/10 bg-white/[0.06] hover:bg-white/[0.12] rounded-lg transition">
                Bewusst so lassen
              </button>
            )}
            {!g.read_only && inventory && canRestore(inventory.get(inventoryKey(g))) && (
              <RestoreButton
                open={restoring === `${g.connection}-${g.vmid}`}
                onClick={() => setRestoring(restoring === `${g.connection}-${g.vmid}` ? null : `${g.connection}-${g.vmid}`)}
              />
            )}
            {!g.read_only && restoring === `${g.connection}-${g.vmid}` && (
              <div className="my-1">
                <RestoreCopyPanel target={{ connection: g.connection, vmid: g.vmid, name: g.name }} onDone={(text) => {
                  setRestoring(null);
                  if (text) setMessage(text);
                }} />
              </div>
            )}
            {!g.read_only && creating === `${g.connection}-${g.vmid}` && (
              <NewJobForm guest={g} defaultStorage={defaultStorage} onDone={(text) => {
                setCreating(null);
                if (text) {
                  setMessage(text);
                  load();
                  onChanged?.();
                }
              }} />
            )}
          </li>
        ))}
      </ul>
      {accepted.length > 0 && (
        <div className="mt-2" data-testid="unprotected-accepted">
          <p className="text-xs font-medium opacity-60">Bewusst ohne Backup ({accepted.length}) – warnt nicht auf dem Dashboard</p>
          <ul className="space-y-0.5 text-xs opacity-70">
            {accepted.map((g) => (
              <li key={inventoryKey(g)}>
                {line(g)}
                {g.note ? <span className="italic"> · „{g.note}“</span> : null}
                {canDecide && !g.read_only && (
                  <button
                    type="button"
                    onClick={() => void setAcknowledged(g, { method: "DELETE" })}
                    className="ml-2 px-1.5 py-0.5 border border-white/10 bg-white/[0.06] hover:bg-white/[0.12] rounded-lg transition"
                  >
                    Wieder warnen
                  </button>
                )}
              </li>
            ))}
          </ul>
        </div>
      )}
      {message && <p className="mt-1 text-xs text-red-400">{message}</p>}
      {data.errors.map((e) => (
        <p key={e.connection} className="mt-1 text-xs text-red-400">
          {e.connection}: nicht prüfbar ({e.error})
        </p>
      ))}
    </section>
  );
}

interface HistoryEntry {
  coverage_note?: string | null;
  upid: string;
  node: string | null;
  status: string;
  started_at: number | null;
  finished_at: number | null;
  log_unchecked?: boolean;
  log_readable?: boolean;
  /** Geklappt, aber mit so vielen Warnungen (`status` ist dann "ok"). */
  warnings?: number;
}

const GROUP_LOG_UNREADABLE = "Das Sammelprotokoll ließ sich nicht lesen.";

function historyLabel(h: HistoryEntry): string {
  if (h.status === "ok" && h.warnings) return "OK, mit Warnungen";
  return STATUS_LABEL[h.status] ?? h.status;
}

const STATUS_LABEL: Record<string, string> = {
  ok: "OK", failed: "Fehlgeschlagen", running: "Läuft", unknown: "Unbekannt",
  job_error: "Job mit Fehlern, Gast unklar",
};

const STATUS_CLASS: Record<string, string> = {
  ok: "bg-emerald-500/15 text-emerald-300 border-emerald-500/40",
  failed: "bg-red-500/15 text-red-300 border-red-500/40",
  job_error: "bg-amber-500/15 text-amber-300 border-amber-500/40",
  running: "bg-amber-500/15 text-amber-300 border-amber-500/40",
  unknown: "bg-white/10 opacity-70",
};

function formatEpoch(seconds: number | null): string {
  if (!seconds) return "nie";
  return new Date(seconds * 1000).toLocaleString("de-DE");
}

/**
 * POST mit Platz-Prüfung (space.py): passt der Gast nicht auf den Backup-Speicher, antwortet der Server mit 409 +
 * `space_warning`; dann nachfragen und bei „trotzdem“ dieselbe Anfrage mit `ignore_space: true` wiederholen. `null` =
 * abgebrochen.
 */
async function postWithSpaceCheck(path: string, payload: Record<string, unknown>): Promise<Response | null> {
  const send = (extra: Record<string, unknown>) =>
    authedFetch(path, { method: "POST", body: JSON.stringify({ ...payload, ...extra }) });
  const res = await send({});
  if (res.status !== 409) return res;
  const body = await res.clone().json().catch(() => ({}));
  if (!body.space_warning) return res;
  const ok = await deck().confirmDialog(`Speicher reicht vermutlich nicht: ${body.detail} Trotzdem fortfahren?`, {
    danger: true,
    confirmLabel: "Trotzdem",
  });
  return ok ? send({ ignore_space: true }) : null;
}

/**
 * Verbindungsverwaltung wie `ConnectionsPanel` in `ProxmoxNodePage.tsx`; backups hält eine eigene, unabhängige
 * Verbindungsliste und dupliziert das Panel deshalb (kein Code-Sharing zwischen Extension-Frontends).
 */
function ConnectionsPanel(): JSX.Element {
  const [connections, setConnections] = useState<ConnectionOut[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [showAddForm, setShowAddForm] = useState(false);
  const [newName, setNewName] = useState("");
  const [newBaseUrl, setNewBaseUrl] = useState("");
  const [newTokenId, setNewTokenId] = useState("");
  const [newTlsInsecure, setNewTlsInsecure] = useState(false);
  const [pending, setPending] = useState<string | null>(null);
  const [certificateFor, setCertificateFor] = useState<string | null>(null);

  const load = useCallback(() => {
    setError(null);
    authedFetch("/ext/backups/connections")
      .then((res) => {
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        return res.json() as Promise<ConnectionOut[]>;
      })
      .then(setConnections)
      .catch((err: unknown) => setError(err instanceof Error ? err.message : String(err)));
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  async function addConnection(e: FormEvent) {
    e.preventDefault();
    setPending("add");
    setMessage(null);
    try {
      const res = await authedFetch("/ext/backups/connections", {
        method: "POST",
        body: JSON.stringify({
          name: newName, base_url: newBaseUrl, token_id: newTokenId, tls_insecure_skip_verify: newTlsInsecure,
        }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(errorFromBody(body, res.status));
      setMessage(`Verbindung "${newName}" angelegt – jetzt noch ein Token setzen.`);
      setNewName("");
      setNewBaseUrl("");
      setNewTokenId("");
      setNewTlsInsecure(false);
      setShowAddForm(false);
      load();
    } catch (err) {
      setMessage(`Fehler: ${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setPending(null);
    }
  }

  async function setToken(name: string, replacing: boolean) {
    const value = await deck().promptDialog(
      replacing ? `Neues API-Token für "${name}" (ersetzt das gespeicherte, Klartext, nur hier eingeben):` : `API-Token für "${name}" (Klartext, nur hier eingeben):`,
    );
    if (!value) return;
    setPending(`token:${name}`);
    setMessage(null);
    try {
      // Legt an oder ersetzt; ein gespeichertes Token ersetzt der Kern nur mit Passwort und gegebenenfalls Code (Dialog
      // des Kerns).
      const res = await authedFetchConfirmed(`/extensions/backups/secrets`, (confirmation) => ({
        method: "PUT", body: JSON.stringify({ label: `backups-token:${name}`, value, ...confirmation }),
      }));
      if (res === null) return;
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error(errorFromBody(body, res.status));
      }
      setMessage(`Token für "${name}" gesetzt.`);
      load();
    } catch (err) {
      setMessage(`Fehler: ${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setPending(null);
    }
  }

  async function toggleEnabled(conn: ConnectionOut) {
    setPending(`toggle:${conn.name}`);
    setMessage(null);
    try {
      const res = await authedFetch(`/ext/backups/connections/${encodeURIComponent(conn.name)}`, {
        method: "PUT", body: JSON.stringify({ enabled: !conn.enabled }),
      });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error(errorFromBody(body, res.status));
      }
      load();
    } catch (err) {
      setMessage(`Fehler: ${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setPending(null);
    }
  }

  async function removeConnection(name: string) {
    const ok = await deck().confirmDialog(
      `Verbindung "${name}" wirklich entfernen? Das gesetzte Token wird mit gelöscht.`,
      { danger: true, confirmLabel: "Entfernen" },
    );
    if (!ok) return;
    setPending(`remove:${name}`);
    setMessage(null);
    let tokenGone = false;
    try {
      // Das Token löscht nur der Kern, mit Passwort; erst danach geht die Verbindung.
      if (!(await dropConnectionToken("backups", `backups-token:${name}`))) return;
      tokenGone = true;
      const res = await authedFetch(`/ext/backups/connections/${encodeURIComponent(name)}`, { method: "DELETE" });
      if (!res.ok && res.status !== 204) {
        const body = await res.json().catch(() => ({}));
        throw new Error(errorFromBody(body, res.status));
      }
      load();
    } catch (err) {
      const reason = err instanceof Error ? err.message : String(err);
      setMessage(tokenGone ? `Das Token ist gelöscht, die Verbindung aber noch da: ${reason}` : `Fehler: ${reason}`);
      if (tokenGone) load();
    } finally {
      setPending(null);
    }
  }

  if (error) return <p className="mb-4 text-xs text-red-400">Verbindungen nicht ladbar: {error}</p>;

  return (
    <details className="mb-6 p-3 panel" open={connections?.length === 0}>
      <summary className="cursor-pointer text-sm font-medium">Verbindungen verwalten</summary>
      <div className="mt-3">
        {message && <p className="mb-2 text-xs opacity-80">{message}</p>}
        {connections && connections.length === 0 && (
          <p className="mb-2 text-xs opacity-60">Noch keine Verbindung konfiguriert.</p>
        )}
        {connections && connections.length > 0 && (
          <table role="table" className={`${CARD_TABLE} text-left mb-3 w-full text-xs`}>
            <thead role="rowgroup" className={CARD_HEAD}>
              <tr className="border-b border-white/10 text-left opacity-60">
                <th className="py-1">Name</th>
                <th className="py-1">Adresse</th>
                <th className="py-1">Zertifikat</th>
                <th className="py-1">Token</th>
                <th className="py-1">Aktiv</th>
                <th className="py-1">Aktionen</th>
              </tr>
            </thead>
            <tbody role="rowgroup" className={CARD_BODY}>
              {connections.map((c) => (
                <tr role="row" className={CARD_ROW} key={c.name}>
                  <td role="cell" className={`${CARD_CELL_PLAIN} min-w-0 [overflow-wrap:anywhere] py-1 sm:py-1.5`}>{c.name}</td>
                  <td data-label="Adresse" role="cell" className={`${CARD_CELL} min-w-0 [overflow-wrap:anywhere] py-1 sm:py-1.5 opacity-70`}>{c.base_url}</td>
                  <td data-label="Zertifikat" role="cell" className={`${CARD_CELL} min-w-0 [overflow-wrap:anywhere] py-1 sm:py-1.5 sm:whitespace-nowrap`}><CertificateStatus connection={c} /></td>
                  <td data-label="Token" role="cell" className={`${CARD_CELL} min-w-0 [overflow-wrap:anywhere] py-1 sm:py-1.5`}>{c.has_token ? "gesetzt" : <span className="text-amber-400">fehlt</span>}</td>
                  <td data-label="Aktiv" role="cell" className={`${CARD_CELL} min-w-0 [overflow-wrap:anywhere] py-1 sm:py-1.5`}>
                    <button
                      type="button"
                      disabled={pending === `toggle:${c.name}`}
                      onClick={() => void toggleEnabled(c)}
                      className="px-2 py-0.5 disabled:opacity-40 border border-white/10 bg-white/[0.06] hover:bg-white/[0.12] rounded-lg transition"
                    >
                      {c.enabled ? "aktiv" : "deaktiviert"}
                    </button>
                  </td>
                  <td role="cell" className={`${CARD_CELL_PLAIN} min-w-0 [overflow-wrap:anywhere] py-1 sm:py-1.5`}>
                    <div className="flex flex-wrap gap-1.5">
                      <button
                        type="button"
                        disabled={pending === `token:${c.name}`}
                        onClick={() => void setToken(c.name, c.has_token)}
                        className="px-2 py-1 disabled:opacity-40 border border-white/10 bg-white/[0.06] hover:bg-white/[0.12] rounded-lg transition"
                      >
                        {c.has_token ? "Token ersetzen" : "Token setzen"}
                      </button>
                      <button
                        type="button"
                        aria-pressed={certificateFor === c.name}
                        onClick={() => setCertificateFor(certificateFor === c.name ? null : c.name)}
                        className="px-2 py-1 whitespace-nowrap border border-white/10 bg-white/[0.06] hover:bg-white/[0.12] rounded-lg transition"
                      >
                        Zertifikat
                      </button>
                      <button
                        type="button"
                        disabled={pending === `remove:${c.name}`}
                        onClick={() => void removeConnection(c.name)}
                        className="px-2 py-1 disabled:opacity-40 border border-red-500/40 bg-red-500/15 text-red-200 hover:bg-red-500/25 rounded-lg"
                      >
                        Entfernen
                      </button>
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
        {certificateFor && connections?.some((c) => c.name === certificateFor) && (
          <ConnectionCertificate
            extId="backups" connection={certificateFor} onSaved={load}
            unchecked={connections?.find((c) => c.name === certificateFor)?.tls_insecure_skip_verify ?? false}
          />
        )}

        {!showAddForm && (
          <button
            type="button"
            onClick={() => setShowAddForm(true)}
            className="px-2 py-1 text-xs border border-white/10 bg-white/[0.06] hover:bg-white/[0.12] rounded-lg transition"
          >
            + Neue Verbindung
          </button>
        )}
        {showAddForm && (
          <form onSubmit={(e) => void addConnection(e)} className="flex flex-wrap items-end gap-2 text-xs">
            <label className="flex flex-col gap-1">
              Name
              <input required value={newName} onChange={(e) => setNewName(e.target.value)} className="px-2 py-1 rounded-lg border border-white/10 bg-black/25 outline-none focus:border-[var(--color-accent)]" />
            </label>
            <label className="flex flex-col gap-1">
              Adresse (URL)
              <input
                required value={newBaseUrl} onChange={(e) => setNewBaseUrl(e.target.value)}
                placeholder="https://192.168.2.x:8006" className="w-56 px-2 py-1 rounded-lg border border-white/10 bg-black/25 outline-none focus:border-[var(--color-accent)]"
              />
            </label>
            <label className="flex flex-col gap-1">
              Token-ID
              <input
                required value={newTokenId} onChange={(e) => setNewTokenId(e.target.value)}
                placeholder="root@pam!dashboard" className="w-40 px-2 py-1 rounded-lg border border-white/10 bg-black/25 outline-none focus:border-[var(--color-accent)]"
              />
            </label>
            <label className="flex items-center gap-1" title="Veraltet: besser nach dem Anlegen unter „Zertifikat“ den Fingerabdruck merken.">
              <input type="checkbox" checked={newTlsInsecure} onChange={(e) => setNewTlsInsecure(e.target.checked)} />
              Zertifikat nicht prüfen (veraltet)
            </label>
            <button type="submit" disabled={pending === "add"} className="px-2 py-1 disabled:opacity-40 accent-gradient text-on-accent rounded-lg hover:bg-accent-strong font-medium">
              Anlegen
            </button>
            <button type="button" onClick={() => setShowAddForm(false)} className="px-2 py-1 border border-white/10 bg-white/[0.06] hover:bg-white/[0.12] rounded-lg transition">
              Abbrechen
            </button>
          </form>
        )}
      </div>
    </details>
  );
}

const KEEPS = ["keep-last", "keep-daily", "keep-weekly", "keep-monthly", "keep-yearly"] as const;
const JOB_LABEL: Record<string, string> = {
  schedule: "Zeitplan", enabled: "Aktiv", storage: "Speicher", mode: "Modus", "keep-last": "Letzte",
  "keep-daily": "Tägliche", "keep-weekly": "Wöchentliche", "keep-monthly": "Monatliche", "keep-yearly": "Jährliche",
};
type JobConfig = Record<string, string | number | boolean>;
const NEW_RULE_WARNING = "Bisher galt die Aufbewahrung des Speichers. Mit einer eigenen Regel löscht Proxmox beim nächsten Lauf, was über der neuen Grenze liegt.";

/** Nur was sich geändert hat; der Server prüft Whitelist, Grenzen und digest. */
export function jobChanges(before: JobConfig, after: JobConfig): JobConfig {
  const changes: JobConfig = {};
  for (const key of ["schedule", "enabled", "storage", "mode", ...KEEPS]) {
    if (before[key] !== after[key]) changes[key] = after[key];
  }
  return changes;
}

/** Backup-Job über das Gate bearbeiten: gilt für alle Gäste des Jobs, weniger Aufbewahrung löscht beim nächsten Lauf
 * (hohes Risiko). */
function JobEditForm({ job, guests, onDone }: { job: JobOut; guests: string[]; onDone: (message: string | null) => void }): JSX.Element {
  const unmountSignal = useUnmountSignal();
  const [initial, setInitial] = useState<JobConfig | null>(null);
  const [values, setValues] = useState<JobConfig | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    authedFetch(`/ext/backups/jobs/${encodeURIComponent(job.job_ref)}/config`)
      .then(async (res) => {
        const body = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(errorFromBody(body, res.status));
        setInitial(body as JobConfig);
        setValues(body as JobConfig);
      })
      .catch((err: unknown) => setError(err instanceof Error ? err.message : String(err)));
  }, [job.job_ref]);

  if (error) return <p className="text-xs text-red-400">Job nicht lesbar: {error}</p>;
  if (!initial || !values) return <p className="text-xs opacity-60">Lade Job …</p>;
  const changes = jobChanges(initial, values);
  const changed = Object.keys(changes);
  const keepAll = initial["keep-all"] === true;
  const shrinks = KEEPS.some((k) => Number(initial[k]) > 0 && Number(values[k]) < Number(initial[k])) || (initial.enabled === true && values.enabled === false);
  // Ohne eigene Regel gilt die des Speichers (oft „alle behalten“); eine eigene kann weniger behalten.
  const newRule = !keepAll && KEEPS.every((k) => !Number(initial[k])) && KEEPS.some((k) => Number(values[k]) > 0);

  async function save() {
    const summary = changed.map((k) => `${JOB_LABEL[k]}: ${String(initial![k])} → ${String(values![k])}`).join(", ");
    const warning = shrinks
      ? " Weniger Aufbewahrung: Proxmox löscht beim nächsten Lauf, was über der neuen Grenze liegt."
      : newRule ? ` ${NEW_RULE_WARNING}` : "";
    const ok = await deck().confirmDialog(`Backup-Job ändern (gilt für ${guests.join(", ")}) – ${summary}?${warning}`, { danger: shrinks || newRule, confirmLabel: "Ändern" });
    if (!ok) return;
    setBusy(true);
    try {
      const res = await postWithSpaceCheck(`/ext/backups/jobs/${encodeURIComponent(job.job_ref)}/edit`, { changes });
      if (res === null) return;
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(errorFromBody(body, res.status));
      const { action, approved } = await settleAction(body, { signal: unmountSignal() });
      if (approved) {
        onDone(
          action.status === "succeeded" ? action.result?.output ?? "Geändert."
            : isActionRunning(action.status) ? RUNNING_IN_BACKGROUND
            : `Fehlgeschlagen: ${action.result?.error ?? action.status}`,
        );
      } else if (action.status === "proposed") {
        onDone(`Änderung vorgeschlagen – Freigabe durch einen Admin nötig, siehe "Aktionen".`);
      } else {
        onDone(ACTION_STATUS_LABEL[action.status ?? ""] ?? action.status ?? "?");
      }
    } catch (err) {
      onDone(`Fehler: ${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setBusy(false);
    }
  }

  const input = (key: string, props: { type?: string; width?: string; placeholder?: string } = {}) => (
    <label key={key} className="flex flex-col gap-0.5">
      <span className="opacity-60">{JOB_LABEL[key]}</span>
      <input
        type={props.type ?? "text"}
        min={props.type === "number" ? 0 : undefined}
        value={String(values[key] ?? "")}
        placeholder={props.placeholder}
        onChange={(e) => setValues({ ...values, [key]: props.type === "number" ? Number(e.target.value) : e.target.value })}
        className={`${props.width ?? "w-20"} rounded bg-white/10 px-2 py-1`}
      />
    </label>
  );

  return (
    <div className="p-2 text-xs panel" data-testid={`job-edit-${job.job_ref}`}>
      <p className="mb-2 opacity-70">Gilt für alle Gäste dieses Jobs: {guests.join(", ")}</p>
      <div className="flex flex-wrap items-end gap-3">
        {input("schedule", { width: "w-40", placeholder: "z. B. sun 03:00" })}
        {input("storage", { width: "w-32" })}
        <label className="flex flex-col gap-0.5">
          <span className="opacity-60">{JOB_LABEL.mode}</span>
          <select value={String(values.mode)} onChange={(e) => setValues({ ...values, mode: e.target.value })} className="px-2 py-1 rounded-lg border border-white/10 bg-black/25 outline-none focus:border-[var(--color-accent)]">
            <option value="snapshot">Snapshot (läuft weiter)</option>
            <option value="suspend">Anhalten</option>
            <option value="stop">Stoppen</option>
          </select>
        </label>
        <label className="flex items-center gap-1 pb-1">
          <input type="checkbox" checked={values.enabled === true} onChange={(e) => setValues({ ...values, enabled: e.target.checked })} />
          {JOB_LABEL.enabled}
        </label>
      </div>
      {keepAll ? (
        <p className="mt-2 opacity-70">Aufbewahrung: Behält alle Sicherungen. Das lässt sich nur direkt in Proxmox ändern.</p>
      ) : (
        <>
          <p className="mt-2 mb-1 opacity-60">Aufbewahrung (0 = keine eigene Regel, dann gilt die des Speichers)</p>
          <div className="flex flex-wrap items-end gap-3">{KEEPS.map((k) => input(k, { type: "number" }))}</div>
        </>
      )}
      {shrinks && <p className="mt-2 text-amber-300">Weniger Aufbewahrung: beim nächsten Lauf löscht Proxmox, was über der neuen Grenze liegt.</p>}
      {!shrinks && newRule && <p className="mt-2 text-amber-300">{NEW_RULE_WARNING}</p>}
      <div className="mt-2 flex gap-2">
        <button type="button" disabled={busy || changed.length === 0} onClick={() => void save()} className="rounded bg-white/15 px-3 py-1 hover:bg-white/25 disabled:opacity-40">
          {busy ? "…" : "Speichern"}
        </button>
        <button type="button" onClick={() => onDone(null)} className="rounded px-2 py-1 opacity-70 hover:opacity-100">Abbrechen</button>
      </div>
    </div>
  );
}

async function fetchHistory(jobRef: string, upid?: string) {
  const query = upid === undefined ? "" : `?upid=${encodeURIComponent(upid)}`;
  const response = await authedFetch(`/ext/backups/jobs/${encodeURIComponent(jobRef)}/history${query}`);
  if (!response.ok) throw new Error(await errorText(response));
  const entries = await response.json().catch(() => { throw new Error(UNREADABLE_ANSWER_TEXT); });
  return { entries: entries as HistoryEntry[], note: response.headers.get("X-Deck-Coverage") };
}

export function BackupsPage(): JSX.Element {
  const unmountSignal = useUnmountSignal();
  // Sprung von der Server-Seite des Kerns (`?host=`): nur die Jobs dieses Hosts. Der Filter
  // folgt der Adresszeile (location.ts): ein Link auf die schon offene Seite setzt ihn wieder,
  // auch nachdem man ihn hier entfernt hat.
  const [urlParams, updateUrl] = useUrlParams();
  const hostFilter = urlParams.get("host") || null;
  const [allJobs, setJobs] = useState<JobOut[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [expanded, setExpanded] = useState<string | null>(null);
  // `null`: wird geladen. Scheitert das Laden, steht der Grund da statt "Keine Läufe bekannt.".
  const [history, setHistory] = useState<HistoryEntry[] | null>([]);
  const [historyError, setHistoryError] = useState<string | null>(null);
  const [historyNote, setHistoryNote] = useState<string | null>(null);
  const expandedRef = useRef<string | null>(null);
  const [selectedRun, setSelectedRun] = useState<{ upid: string; checkGroup: boolean } | null>(null);
  const [groupLogError, setGroupLogError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [editing, setEditing] = useState<string | null>(null);
  const [restoring, setRestoring] = useState<string | null>(null);

  const load = useCallback(() => {
    setError(null);
    authedFetch("/ext/backups/jobs")
      .then(async (res) => {
        const body = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(errorFromBody(body, res.status));
        return body as JobOut[];
      })
      .then(setJobs)
      .catch((err: unknown) => setError(err instanceof Error ? err.message : String(err)));
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  useEffect(() => {
    if (!expanded || !selectedRun?.checkGroup) return;
    const { upid } = selectedRun;
    let active = true;
    fetchHistory(expanded, upid)
      .then(({ entries: [run], note }) => {
        if (!active) return;
        if (!run) throw new Error(note ?? "Der Lauf ist nicht mehr verfügbar.");
        setHistory((entries) => entries?.map((entry) => entry.upid === upid ? run : entry) ?? null);
        if (run.log_readable === false) throw new Error(GROUP_LOG_UNREADABLE);
        if (run.status === "failed") setSelectedRun({ upid, checkGroup: false });
      })
      .catch((err: unknown) => {
        if (active) setGroupLogError(errorMessage(err));
      });
    return () => { active = false; };
  }, [expanded, selectedRun]);

  async function toggleHistory(job: JobOut) {
    if (expanded === job.job_ref) {
      setExpanded(null);
      return;
    }
    setExpanded(job.job_ref);
    setSelectedRun(null);
    setGroupLogError(null);
    await loadHistory(job.job_ref);
  }

  async function loadHistory(jobRef: string) {
    expandedRef.current = jobRef;
    setHistory(null);
    setHistoryError(null);
    setHistoryNote(null);
    try {
      const { entries, note } = await fetchHistory(jobRef);
      if (expandedRef.current === jobRef) {
        setHistory(entries);
        setHistoryNote(note);
      }
    } catch (err) {
      // Inzwischen einen anderen Job aufgeklappt: diese Antwort gehört nicht mehr zur Anzeige.
      if (expandedRef.current === jobRef) {
        setHistory([]);
        setHistoryError(errorMessage(err));
      }
    }
  }

  async function retry(job: JobOut) {
    const ok = await deck().confirmDialog(`Startet sofort ein Backup von '${job.name}' mit den Einstellungen des Jobs. Hat der Job eine Aufbewahrung, können danach ältere Sicherungen dieses Gastes auf dem Speicher gelöscht werden, auch manuelle und die anderer Jobs. Ohne eigene Aufbewahrung bleibt alles erhalten. Fortfahren?`);
    if (!ok) return;
    setBusy(job.job_ref);
    setMessage(null);
    try {
      const res = await postWithSpaceCheck(`/ext/backups/jobs/${encodeURIComponent(job.job_ref)}/retry`, {});
      if (res === null) return;
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(errorFromBody(body, res.status));

      const { action, approved } = await settleAction(body, { signal: unmountSignal() });
      if (!approved && action.status === "proposed") {
        setMessage(`Backup-Retry vorgeschlagen – Freigabe durch einen Admin nötig, siehe "Aktionen".`);
      } else {
        setMessage(`Backup-Retry -> ${approved && action.status === "succeeded" ? "angenommen" : ACTION_STATUS_LABEL[action.status ?? ""] ?? action.status ?? "?"}.`);
      }
      load();
    } catch (err) {
      setMessage(`Fehler: ${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setBusy(null);
    }
  }

  // Eine nicht erreichbare Verbindung kommt als Platzhalterzeile -- als Hinweis
  // zeigen, nicht als Job (kein Verlauf, kein "Erneut versuchen").
  const unreachable = allJobs?.filter((j) => j.last_status === "unreachable") ?? [];
  const jobs = allJobs ? allJobs.filter((j) => j.last_status !== "unreachable") : null;
  const failing = jobs?.filter((j) => j.last_status === "failed" || j.last_status === "unknown" || j.last_status === "job_error").length ?? 0;
  const { inventory, orphans, error: inventoryError, reload: reloadInventory } = useInventory();
  const visibleJobs = jobs && hostFilter ? jobs.filter((j) => j.host_id === hostFilter) : jobs;

  return (
    <div className="mx-auto w-full max-w-7xl p-4 sm:p-6">
      <h2 className="mb-1 font-semibold text-xl tracking-tight">Proxmox-Backups</h2>
      <p className="mb-3 text-sm opacity-70" data-testid="backups-scope">
        Hier stehen die Backup-Jobs deiner Proxmox-Server. Ohne Proxmox brauchst du dieses Modul nicht und kannst es ausgeschaltet lassen.
        Nodvard Deck selbst sicherst du unter Einstellungen → System.
      </p>
      <ConnectionsPanel />
      {jobs && jobs.length > 0 && (
        <p className="mb-4 text-sm opacity-70">
          {jobs.length} {jobs.length === 1 ? "Sicherungsjob" : "Sicherungsjobs"}: {failing > 0 ? `${failing} ohne bestätigtes erfolgreiches Backup` : "alle zuletzt erfolgreich"}
        </p>
      )}
      {inventoryError && (
        <LoadError what="Die Übersicht der vorhandenen Sicherungen" error={inventoryError} onRetry={reloadInventory} />
      )}
      <UnprotectedSection
        inventory={inventory}
        // Beispieldaten dürfen keine Einstellungen für echte Jobs vorgeben.
        defaultStorage={Object.entries((jobs ?? []).filter((j) => !j.read_only).reduce<Record<string, number>>((acc, j) => (j.storage ? { ...acc, [j.storage]: (acc[j.storage] ?? 0) + 1 } : acc), {})).sort((a, b) => b[1] - a[1])[0]?.[0] ?? ""}
        onChanged={load}
      />
      {error && <p className="text-sm text-red-400">Fehler: {error}</p>}
      {unreachable.length > 0 && (
        <div className="mb-2 text-sm text-red-400" data-testid="unreachable">
          {unreachable.map((u) => (
            <p key={u.connection}>
              Verbindung „{u.connection}“ nicht erreichbar – ihre Backup-Jobs fehlen hier gerade. <span className="text-xs opacity-80">({u.error ?? u.storage})</span>
            </p>
          ))}
        </div>
      )}
      {message && <p className="mb-2 text-sm opacity-80">{message}</p>}
      {!jobs && !error && <p className="text-sm opacity-60">Lade …</p>}
      {jobs && jobs.length === 0 && unreachable.length === 0 && <p className="text-sm opacity-60">Keine Sicherungsjobs gefunden</p>}
      {hostFilter && jobs && (
        <div className="mb-2 flex flex-wrap items-center gap-2 text-xs">
          <span className="accent-soft flex items-center gap-1 rounded px-2 py-0.5" data-testid="host-filter">
            Nur {visibleJobs?.[0]?.name ?? "dieser Server"}
            <button type="button" onClick={() => updateUrl({ host: null })} aria-label="Filter entfernen" className="opacity-70 hover:opacity-100">
              ✕
            </button>
          </span>
          {visibleJobs?.length === 0 && (
            <span className="text-amber-300">Kein Backup-Job erfasst diesen Server – siehe „Ohne Backup“ oben.</span>
          )}
        </div>
      )}

      {visibleJobs && visibleJobs.length > 0 && (
        <table role="table" className={`${CARD_TABLE} text-left`}>
          <thead role="rowgroup" className={CARD_HEAD}>
            <tr className="border-b border-white/10 text-left text-xs opacity-60">
              <th className="py-1">VM</th>
              <th className="py-1">Storage</th>
              <th className="py-1">Zeitplan</th>
              <th className="py-1">Letzter Status</th>
              <th className="py-1">Letzter Lauf</th>
              <th className="py-1">Vorhanden</th>
              <th className="py-1">Aktionen</th>
            </tr>
          </thead>
          <tbody role="rowgroup" className={CARD_BODY}>
            {visibleJobs.map((job) => (
              <Fragment key={job.job_ref}>
                <tr role="row" className={CARD_ROW}>
                  <td role="cell" className={`${CARD_CELL_PLAIN} min-w-0 [overflow-wrap:anywhere] py-1 sm:py-1.5`}>{job.name} <span className="opacity-50">({job.vmid})</span></td>
                  <td data-label="Storage" role="cell" className={`${CARD_CELL} min-w-0 [overflow-wrap:anywhere] py-1 sm:py-1.5 opacity-70`}>{job.storage ?? "-"}</td>
                  <td data-label="Zeitplan" role="cell" className={`${CARD_CELL} min-w-0 [overflow-wrap:anywhere] py-1 sm:py-1.5 opacity-70`}>
                    {job.schedule ?? "-"}
                    {job.next_run_at ? <div className="text-xs">nächster: {formatEpoch(job.next_run_at)}</div> : null}
                    {job.retention ? <div className="text-xs">behält: {job.retention}</div> : null}
                  </td>
                  <td data-label="Letzter Status" role="cell" className={`${CARD_CELL} min-w-0 [overflow-wrap:anywhere] py-1 sm:py-1.5`}>
                    <span className={`rounded border px-1.5 py-0.5 text-xs ${STATUS_CLASS[job.last_status] ?? STATUS_CLASS.unknown}`}>
                      {STATUS_LABEL[job.last_status] ?? job.last_status}
                    </span>
                    {job.coverage_note && <div className="text-xs text-amber-300">{job.coverage_note}</div>}
                  </td>
                  <td data-label="Letzter Lauf" role="cell" className={`${CARD_CELL} min-w-0 [overflow-wrap:anywhere] py-1 sm:py-1.5 opacity-70`}>{formatEpoch(job.last_run_at)}</td>
                  <td data-label="Vorhanden" role="cell" className={`${CARD_CELL} min-w-0 [overflow-wrap:anywhere] py-1 sm:py-1.5 text-xs opacity-70`} data-testid={`inventory-${job.job_ref}`}>
                    {inventory ? inventoryText(inventory.get(inventoryKey(job))) : inventoryError ? "gerade nicht lesbar" : "…"}
                  </td>
                  <td role="cell" className={`${CARD_CELL_PLAIN} min-w-0 [overflow-wrap:anywhere] py-1 sm:py-1.5`}>
                    <div className="flex flex-wrap gap-1.5">
                      <button type="button" onClick={() => void toggleHistory(job)} className="px-2 py-1 text-xs border border-white/10 bg-white/[0.06] hover:bg-white/[0.12] rounded-lg transition">
                        {expanded === job.job_ref ? "Verlauf ausblenden" : "Verlauf"}
                      </button>
                      {/* Der Knopf startet immer ein volles Backup jetzt; „Erneut versuchen“ passt nur nach einem
                          Fehlschlag, während eines Laufs gibt es keinen. */}
                      {job.last_status !== "running" && (
                        <button
                          type="button" disabled={job.read_only || busy === job.job_ref} onClick={() => void retry(job)}
                          title={job.read_only ? "Beispieldaten können nur angesehen werden." : undefined}
                          className={job.last_status === "failed"
                            ? "rounded bg-red-500/20 px-2 py-1 text-xs hover:bg-red-500/30 disabled:opacity-40"
                            : "px-2 py-1 text-xs border border-white/10 bg-white/[0.06] hover:bg-white/[0.12] rounded-lg transition disabled:opacity-40"}
                        >
                          {job.last_status === "failed" ? "Erneut versuchen" : "Jetzt sichern"}
                        </button>
                      )}
                      {deck().hasPermission("settings.write") && (
                        <button type="button" disabled={job.read_only} onClick={() => setEditing(editing === job.job_ref ? null : job.job_ref)}
                          title={job.read_only ? "Beispieldaten können nur angesehen werden." : undefined}
                          className="px-2 py-1 text-xs border border-white/10 bg-white/[0.06] hover:bg-white/[0.12] rounded-lg transition disabled:opacity-40">
                          Job bearbeiten
                        </button>
                      )}
                      {!job.read_only && inventory && canRestore(inventory.get(inventoryKey(job))) && (
                        <button type="button" onClick={() => setRestoring(restoring === job.job_ref ? null : job.job_ref)}
                          className="px-2 py-1 text-xs border border-white/10 bg-white/[0.06] hover:bg-white/[0.12] rounded-lg transition">
                          {restoring === job.job_ref ? "Wiederherstellen schließen" : "Als Kopie wiederherstellen"}
                        </button>
                      )}
                    </div>
                  </td>
                </tr>
                {restoring === job.job_ref && (
                  <tr role="row" className={CARD_ROW}>
                    <td role="cell" colSpan={7} className={`${CARD_CELL_PLAIN} min-w-0 [overflow-wrap:anywhere] bg-black/20 sm:py-2`}>
                      <RestoreCopyPanel target={{ connection: job.connection, vmid: job.vmid, name: job.name }} onDone={(text) => {
                        setRestoring(null);
                        if (text) setMessage(text);
                      }} />
                    </td>
                  </tr>
                )}
                {editing === job.job_ref && (
                  <tr role="row" className={CARD_ROW}>
                    <td role="cell" colSpan={7} className={`${CARD_CELL_PLAIN} min-w-0 [overflow-wrap:anywhere] bg-black/20 sm:py-2`}>
                      <JobEditForm
                        job={job}
                        guests={(jobs ?? []).filter((j) => j.connection === job.connection && jobIdOf(j) === jobIdOf(job)).map((j) => j.name)}
                        onDone={(text) => {
                          setEditing(null);
                          if (text) {
                            setMessage(text);
                            load();
                          }
                        }}
                      />
                    </td>
                  </tr>
                )}
                {expanded === job.job_ref && (
                  <tr role="row" className={CARD_ROW}>
                    <td role="cell" colSpan={7} className={`${CARD_CELL_PLAIN} min-w-0 [overflow-wrap:anywhere] bg-black/20 sm:py-2`}>
                      {!selectedRun?.checkGroup && (job.last_status === "failed" || selectedRun) && (
                        <FailureCause key={selectedRun?.upid ?? "neuester"} jobRef={job.job_ref} upid={selectedRun?.upid} />
                      )}
                      {historyError && (
                        <LoadError compact what="Die Liste der Läufe" error={historyError} onRetry={() => void loadHistory(job.job_ref)} />
                      )}
                      <ul className="text-xs opacity-80">
                        {historyNote && <li className="text-amber-300">{historyNote}</li>}
                        {history === null && <li>Lade …</li>}
                        {!historyError && !historyNote && history?.length === 0 && <li>Keine Läufe bekannt.</li>}
                        {(history ?? []).map((h) => {
                          const selected = selectedRun?.upid === h.upid;
                          const groupSelected = selected && selectedRun.checkGroup;
                          const checkGroup = h.log_unchecked === true || h.log_readable === false;
                          const checking = groupSelected && checkGroup && !groupLogError;
                          const started = formatEpoch(h.started_at);
                          return (
                            <li key={h.upid}>
                              {started} – {historyLabel(h)} ({h.node ?? "?"})
                              {h.coverage_note && <span className="ml-2 text-amber-300">{h.coverage_note}</span>}
                              {(h.status === "failed" || checkGroup) && (
                                <button
                                  type="button"
                                  disabled={checking}
                                  onClick={() => {
                                    setGroupLogError(null);
                                    setSelectedRun({ upid: h.upid, checkGroup });
                                  }}
                                  aria-label={checkGroup
                                    ? `Sammelprotokoll prüfen (Lauf vom ${started})`
                                    : `Warum ist der Lauf vom ${started} fehlgeschlagen?`}
                                  aria-pressed={selected}
                                  className="ml-2 rounded bg-white/10 px-1.5 py-0.5 hover:bg-white/20"
                                >
                                  {checking ? "Prüfe …" : checkGroup ? "Sammelprotokoll prüfen" : "Warum?"}
                                </button>
                              )}
                              {groupSelected && groupLogError && <p role="alert" className="text-red-300">{groupLogError}</p>}
                              {!groupSelected && h.log_readable === false && <p>{GROUP_LOG_UNREADABLE}</p>}
                              {h.log_readable === true && h.status === "job_error" && !h.coverage_note && (
                                <p>In den gelesenen Protokollzeilen steht kein Ergebnis für diesen Gast.</p>
                              )}
                            </li>
                          );
                        })}
                      </ul>
                    </td>
                  </tr>
                )}
              </Fragment>
            ))}
          </tbody>
        </table>
      )}

      {orphans.length > 0 && (
        <section className="mt-4 text-sm" data-testid="orphans">
          <h3 className="font-semibold opacity-80">Verwaiste Sicherungen ({orphans.length})</h3>
          <p className="mb-1 text-xs opacity-60">
            Zu diesen Dateien gibt es keinen bekannten Gast mehr (gelöscht oder umgezogen). Sie belegen nur Platz – vor dem Löschen in Proxmox prüfen.
          </p>
          <ul className="text-xs opacity-80">
            {orphans.map((o) => (
              <li key={`${o.connection}-${o.vmid}-${o.kind ?? ""}`}>
                {o.kind === "lxc" ? "Container" : "VM"} {o.vmid} (gesehen über {o.connection}) · {inventoryText(o)}
                {canRestore(o) && (
                  <RestoreButton
                    open={restoring === `orphan-${o.connection}-${o.vmid}-${o.kind ?? ""}`}
                    onClick={() => setRestoring(restoring === `orphan-${o.connection}-${o.vmid}-${o.kind ?? ""}` ? null : `orphan-${o.connection}-${o.vmid}-${o.kind ?? ""}`)}
                  />
                )}
                {restoring === `orphan-${o.connection}-${o.vmid}-${o.kind ?? ""}` && (
                  <div className="my-1">
                    <RestoreCopyPanel
                      target={{ connection: o.connection, vmid: o.vmid, name: `${o.kind === "lxc" ? "Container" : "VM"} ${o.vmid}`, kind: o.kind }}
                      onDone={(text) => {
                        setRestoring(null);
                        if (text) setMessage(text);
                      }}
                    />
                  </div>
                )}
              </li>
            ))}
          </ul>
        </section>
      )}
    </div>
  );
}
