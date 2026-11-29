/**
 * Abschnitt „Proxmox-Gäste“ im Reiter Updates: welche Container und VMs es gibt, wie Deck sie erreichen würde und
 * welche in der Vorauswahl stehen. Gäste mit direktem Zugang lassen sich mit Snapshot vorher aktualisieren und auf diesen
 * Snapshot zurücksetzen. Daten: GET /ext/shield/defender/guests und /guests/runs.
 */
import { useCallback, useEffect, useRef, useState } from "react";

import { useUnmountSignal } from "../../../_shared/frontend/src/lifecycle";
import { LoadError } from "../../../_shared/frontend/src/loadError";
import { deck } from "../../../_shared/frontend/src/deck";
import { Badge, Button, Card, type Tone } from "../../../_shared/frontend/src/ui";
import { API, call, proposeAndApprove, type ActionResult } from "./api";
import { RunNotice } from "./RunNotice";

export interface GuestRow {
  host_id: string;
  name: string;
  node: string | null;
  kind: "lxc" | "qemu";
  vmid: string;
  power: "running" | "stopped" | "paused" | "unknown";
  locked: string | null;
  way: "ssh" | "pct" | "none";
  way_label: string;
  selected: boolean;
  /** Offene Updates, wenn Deck den Gast direkt prüft und es einen Stand gibt. */
  updates: number | null;
  /** Deck erreicht den Gast direkt, hat ihn aber noch nie erfolgreich geprüft. */
  updates_unchecked?: boolean;
  note: string | null;
}

export interface GuestsOverview {
  available: boolean;
  guests: GuestRow[];
  summary: { guests: number; reachable: number; no_access: number; selected: number };
}

export interface GuestRun {
  id: string;
  host_id: string;
  status: "queued" | "snapshotting" | "starting" | "updating" | "checking" | "stopping" | "ok" | "error" | "rolled_back";
  snapshot: string | null;
  summary: string | null;
  can_rollback: boolean;
  /** Der Lauf ist fehlgeschlagen und sein Snapshot steht noch: erst zurücksetzen oder verwerfen. */
  can_discard?: boolean;
}

const RUN_STATUS: Record<GuestRun["status"], { label: string; tone: Tone }> = {
  queued: { label: "wartet", tone: "info" },
  snapshotting: { label: "Snapshot wird angelegt", tone: "info" },
  starting: { label: "startet", tone: "info" },
  updating: { label: "Updates laufen", tone: "info" },
  checking: { label: "wird geprüft", tone: "info" },
  stopping: { label: "fährt herunter", tone: "info" },
  ok: { label: "letztes Update fertig", tone: "good" },
  error: { label: "letztes Update fehlgeschlagen", tone: "bad" },
  rolled_back: { label: "zurückgesetzt", tone: "warn" },
};

const RUNNING: ReadonlySet<GuestRun["status"]> = new Set(["queued", "snapshotting", "starting", "updating", "checking", "stopping"]);
// Solange ein Lauf aktiv ist, wird nachgeladen; ein Update kann Stunden dauern und endet auch ohne diese Seite.
const POLL_MS = 5000;

const POWER: Record<GuestRow["power"], { label: string; tone: Tone }> = {
  running: { label: "läuft", tone: "good" },
  stopped: { label: "ausgeschaltet", tone: "neutral" },
  paused: { label: "pausiert", tone: "warn" },
  unknown: { label: "unbekannt", tone: "warn" },
};

function firstPerGuest(runs: GuestRun[], keep: (run: GuestRun) => boolean): Map<string, GuestRun> {
  const out = new Map<string, GuestRun>();
  for (const run of runs) if (keep(run) && !out.has(run.host_id)) out.set(run.host_id, run);
  return out;
}

export function GuestUpdates() {
  const signal = useUnmountSignal();
  const [data, setData] = useState<GuestsOverview | null>(null);
  const [runs, setRuns] = useState<GuestRun[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [notice, setNotice] = useState<ActionResult | null>(null);
  const loading = useRef(false);
  const load = useCallback(async () => {
    // Antwortet Proxmox langsam, stapeln sich sonst die Abfragen des Nachladens.
    if (loading.current) return;
    loading.current = true;
    try {
      const guests = await call<GuestsOverview>(`${API}/guests`, { signal: signal() });
      // Ohne Gäste bleibt der Abschnitt leer, dann braucht es auch die Läufe nicht.
      const any = Array.isArray(guests.guests) && guests.guests.length > 0;
      const history = any ? await call<{ runs: GuestRun[] }>(`${API}/guests/runs`, { signal: signal() }) : { runs: [] };
      setData(guests);
      setRuns(Array.isArray(history.runs) ? history.runs : []);
      setError(null);
    } catch (e) {
      if (!signal().aborted) setError(e instanceof Error ? e.message : String(e));
    } finally {
      loading.current = false;
    }
  }, [signal]);
  useEffect(() => { void load(); }, [load]);
  const active = runs.some((run) => RUNNING.has(run.status));
  useEffect(() => {
    if (!active) return;
    const timer = setInterval(() => void load(), POLL_MS);
    return () => clearInterval(timer);
  }, [active, load]);

  async function act(g: GuestRow, path: string, body: unknown, risk: "medium" | "high", question: string, confirmLabel: string) {
    if (busy) return;
    if (!(await deck().confirmDialog(question, { confirmLabel, danger: risk === "high" }))) return;
    setBusy(g.host_id);
    setNotice({ kind: "info", text: `${g.name}: läuft, du kannst die Seite offen lassen oder weiterarbeiten.` });
    try {
      const result = await proposeAndApprove(path, body, risk, signal());
      setNotice({ ...result, text: `${g.name}: ${result.text}` });
    } catch (e) {
      if (!signal().aborted) setNotice({ kind: "error", text: `${g.name}: ${e instanceof Error ? e.message : String(e)}` });
    } finally {
      setBusy(null);
      void load();
    }
  }

  const upgrade = (g: GuestRow) => act(
    g, `${API}/guests/${encodeURIComponent(g.host_id)}/upgrade`, { mode: "all" }, "medium",
    `„${g.name}“ jetzt aktualisieren? Deck legt zuerst bei Proxmox einen Snapshot an und spielt danach die Updates ein. ` +
    "Schlägt etwas fehl, wird der Gast nicht von selbst zurückgesetzt.",
    "Mit Snapshot aktualisieren",
  );
  const rollback = (g: GuestRow, run: GuestRun) => act(
    g, `${API}/guests/runs/${encodeURIComponent(run.id)}/rollback`, {}, "high",
    `„${g.name}“ auf den Stand vor dem Update zurücksetzen (Snapshot ${run.snapshot})? ` +
    "Alles, was seitdem im Gast gespeichert wurde, geht verloren. " +
    "Läuft Deck selbst in diesem Gast, wird sein eigener Stand mit zurückgesetzt.",
    "Zurücksetzen",
  );
  const discard = (g: GuestRow, run: GuestRun) => act(
    g, `${API}/guests/runs/${encodeURIComponent(run.id)}/discard`, {}, "medium",
    `Snapshot ${run.snapshot} von „${g.name}“ löschen? Danach kann Deck den Gast nicht mehr auf den Stand vor dem ` +
    "fehlgeschlagenen Update zurücksetzen.",
    "Snapshot verwerfen",
  );

  if (error) {
    return (
      <Card title="Proxmox-Gäste" className="mt-5">
        <LoadError compact what="Die Liste der Proxmox-Gäste" error={error} onRetry={() => void load()} />
      </Card>
    );
  }
  if (!data || !Array.isArray(data.guests) || data.guests.length === 0) return null;
  const { summary: s } = data;
  const mayManage = deck().hasPermission("soc.manage");
  // Die Anzeige folgt dem jüngsten Lauf; ein folgenlos abgebrochener verdeckt aber nicht den Rückweg eines älteren.
  const lastRun = firstPerGuest(runs, () => true);
  const rollbackRun = firstPerGuest(runs, (run) => run.can_rollback);
  const discardRun = firstPerGuest(runs, (run) => run.can_discard === true);
  return (
    <Card
      title="Proxmox-Gäste"
      description={`${s.guests} Gäste, ${s.reachable} erreichbar, ${s.no_access} ohne Zugang. Gäste mit direktem Zugang aktualisiert Deck mit einem Snapshot vorher.`}
      className="mt-5"
      padded={false}
    >
      {!data.available && (
        <p className="px-5 py-3 text-sm text-amber-200" data-testid="guests-no-proxmox">
          Das Modul Proxmox ist nicht aktiv. Deck kann den Zustand der Gäste deshalb nicht lesen.
        </p>
      )}
      {notice && <div className="px-5 pt-3"><RunNotice notice={notice} onClose={() => setNotice(null)} /></div>}
      <ul className="divide-y divide-white/[0.05]" data-testid="guest-list">
        {data.guests.map((g) => {
          const power = POWER[g.power] ?? POWER.unknown;
          const run = lastRun.get(g.host_id);
          const back = rollbackRun.get(g.host_id);
          const pending = discardRun.get(g.host_id);
          const state = run ? RUN_STATUS[run.status] : undefined;
          const canUpgrade = mayManage && g.way === "ssh" && g.power === "running" && g.updates !== 0
            && !(run && RUNNING.has(run.status)) && !pending;
          return (
            <li key={g.host_id} className="px-5 py-2.5 text-sm" data-testid={`guest-${g.vmid}`}>
              <div className="flex flex-wrap items-center gap-2">
                <span className="font-medium">{g.name}</span>
                <span className="text-xs text-white/40">{g.kind === "lxc" ? "LXC" : "VM"} {g.vmid}{g.node ? ` auf ${g.node}` : ""}</span>
                <Badge tone={power.tone}>{power.label}</Badge>
                <Badge tone={g.way === "none" ? "warn" : "info"}>{g.way_label}</Badge>
                {g.updates != null && <Badge tone={g.updates ? "warn" : "good"}>{g.updates ? `${g.updates} offen` : "aktuell"}</Badge>}
                {g.updates_unchecked && <Badge tone="warn">noch nicht geprüft</Badge>}
                {g.selected && <Badge tone="good">in der Vorauswahl</Badge>}
                {state && <Badge tone={state.tone}>{state.label}</Badge>}
                <span className="ml-auto flex flex-wrap gap-2">
                  {canUpgrade && (
                    <Button small disabled={busy !== null} onClick={() => void upgrade(g)}>Mit Snapshot aktualisieren</Button>
                  )}
                  {mayManage && back && !(run && RUNNING.has(run.status)) && (
                    <Button small variant="danger" disabled={busy !== null} onClick={() => void rollback(g, back)}>Zurücksetzen</Button>
                  )}
                  {mayManage && pending && !(run && RUNNING.has(run.status)) && (
                    <Button small disabled={busy !== null} onClick={() => void discard(g, pending)}>Snapshot verwerfen</Button>
                  )}
                </span>
              </div>
              {g.note && <p className="mt-1 break-words text-xs text-white/55">{g.note}</p>}
              {run?.summary && <p className="mt-1 break-words text-xs text-white/55" data-testid={`guest-run-${g.vmid}`}>{run.summary}</p>}
            </li>
          );
        })}
      </ul>
    </Card>
  );
}
