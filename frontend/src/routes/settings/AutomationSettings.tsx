/**
 * Automatik & Sicherheit: wie selbstständig Aktionen ausgeführt werden (PUT /settings/autonomy, nur der Inhaber),
 * zusätzliche gesperrte Befehle und Wartungsfenster (GET/PUT /settings/{key}).
 */
import { Plus, Trash2 } from "lucide-react";
import { useCallback, useEffect, useState } from "react";

import { SchedulePicker } from "../../../../extensions/_shared/frontend/src/SchedulePicker";
import { LoadError } from "../../components/LoadError";
import { api } from "../../lib/api";
import { useAuthStore } from "../../state/auth";
import { useEdition } from "../../state/edition";
import { OWNER_ONLY_HINT, OwnerConfirm, type OwnerProof } from "./OwnerConfirm";
import { Button, Card, Field, NoticeLine, PageHeader, errorText, inputClass, type Notice } from "./ui";

interface MaintenanceWindow {
  cron: string;
  duration_minutes: number;
  host_ids: "all" | string[];
}

interface HostRow {
  id: string;
  display_name: string;
  name: string;
}

const MODES = [
  { value: "propose", title: "Nur vorschlagen", text: "Jede Aktion wartet auf eine Freigabe unter „Aktionen“. Empfohlen für den Anfang." },
  { value: "full", title: "Selbstständig handeln", text: "Aktionen bis zur gewählten Risikostufe laufen ohne Rückfrage; alles darüber wartet auf Freigabe." },
];

const RISKS = [
  { value: "low", label: "Niedrig", text: "z. B. Status abfragen, Logs lesen" },
  { value: "medium", label: "Mittel", text: "z. B. Dienst neu starten" },
  { value: "high", label: "Hoch", text: "z. B. Updates einspielen, Container ersetzen, Gäste aus Sicherungen wiederherstellen" },
  { value: "critical", label: "Kritisch", text: "z. B. Server neu starten, Daten löschen" },
];

const DOCK_RISKS = [
  { value: "low", label: "Niedrig", text: "z. B. Status abfragen, Logs lesen" },
  { value: "medium", label: "Mittel", text: "z. B. Container neu starten, Images herunterladen" },
  { value: "high", label: "Hoch", text: "z. B. Container und Volumes löschen, Stacks löschen" },
  { value: "critical", label: "Kritisch", text: "Derzeit keine Docker-Aktion dieser Stufe" },
];

const DURATIONS = [
  { minutes: 30, label: "30 Minuten" },
  { minutes: 60, label: "1 Stunde" },
  { minutes: 120, label: "2 Stunden" },
  { minutes: 240, label: "4 Stunden" },
  { minutes: 480, label: "8 Stunden" },
];

export function AutomationSettings(): JSX.Element {
  const [values, setValues] = useState<Record<string, unknown> | null>(null);
  const [hosts, setHosts] = useState<HostRow[]>([]);
  // Serverliste nicht ladbar: im Wartungsfenster nicht "Keine Server bekannt." zeigen, sondern den Grund.
  const [hostsError, setHostsError] = useState<unknown>(null);
  const [loadError, setLoadError] = useState<string | null>(null);

  const loadHosts = useCallback(() => {
    setHostsError(null);
    api.get<HostRow[]>("/hosts").then(setHosts).catch((err: unknown) => setHostsError(err));
  }, []);

  useEffect(() => {
    api.get<{ key: string; value: unknown }[]>("/settings")
      .then((rows) => setValues(Object.fromEntries(rows.map((r) => [r.key, r.value]))))
      .catch((err: unknown) => setLoadError(errorText(err)));
    loadHosts();
  }, [loadHosts]);

  if (loadError) return <NoticeLine notice={{ kind: "error", text: loadError }} />;
  if (!values) return <p className="text-sm text-white/50">Lade …</p>;

  return (
    <div>
      <PageHeader title="Automatik & Sicherheit" description="Lege fest, was das System selbst tun darf und wann Wartung erlaubt ist." />
      <AutonomyCard mode={String(values["autonomy.mode"])} maxRisk={String(values["autonomy.max_risk"])} />
      <DenyPatternsCard initial={(values["security.deny_patterns"] as string[]) ?? []} />
      <MaintenanceCard
        initial={(values["maintenance.windows"] as MaintenanceWindow[]) ?? []}
        hosts={hosts}
        hostsError={hostsError}
        onRetryHosts={loadHosts}
      />
    </div>
  );
}

async function putSetting(key: string, value: unknown) {
  await api.put(`/settings/${key}`, { value });
}

/**
 * Selbstständigkeit: Modus und Risikostufe. Ändern darf sie nur der Inhaber, mit Passwort und, wenn Zwei-Faktor an ist,
 * dem Code aus der App. Gespeichert wird beides in einem Schritt (`PUT /settings/autonomy`), so gibt es keinen
 * Zwischenstand, und ein Code reicht für beide Werte.
 */
function AutonomyCard({ mode: initialMode, maxRisk: initialRisk }: { mode: string; maxRisk: string }) {
  const edition = useEdition();
  const isOwner = useAuthStore((s) => Boolean(s.user?.is_owner));
  const [mode, setMode] = useState(initialMode);
  const [maxRisk, setMaxRisk] = useState(initialRisk);
  const [saved, setSaved] = useState({ mode: initialMode, maxRisk: initialRisk });
  const [confirming, setConfirming] = useState(false);
  const [notice, setNotice] = useState<Notice>(null);
  const dirty = mode !== saved.mode || maxRisk !== saved.maxRisk;
  const locked = !isOwner || confirming;

  async function send(proof: OwnerProof) {
    await api.put("/settings/autonomy", { mode, max_risk: maxRisk, ...proof });
  }

  function done() {
    setSaved({ mode, maxRisk });
    setConfirming(false);
    setNotice({ kind: "ok", text: "Gespeichert." });
  }

  return (
    <Card
      title="Selbstständigkeit"
      description="Gilt für Aktionen, die von Regeln, Skripten oder Nodvard KI vorgeschlagen werden."
      {...(edition.choose_modules ? {} : { description: "Gilt für Änderungen an Containern und Stacks." })}
      footer={isOwner && !confirming ? (
        <Button variant="primary" disabled={!dirty} onClick={() => { setNotice(null); setConfirming(true); }}>Speichern</Button>
      ) : undefined}
    >
      <NoticeLine notice={notice} />
      {!isOwner && <p className="mb-3 text-sm text-white/55">{OWNER_ONLY_HINT}</p>}
      <div role="radiogroup" aria-label="Modus" className="grid gap-3 sm:grid-cols-2">
        {MODES.map((m) => (
          <button
            key={m.value}
            type="button"
            role="radio"
            aria-checked={mode === m.value}
            disabled={locked}
            onClick={() => setMode(m.value)}
            className={`rounded-lg border p-3 text-left transition disabled:cursor-not-allowed ${
              mode === m.value ? "border-[var(--color-accent)] bg-white/[0.06]" : "border-white/10 hover:border-white/25"
            }`}
          >
            <span className="flex items-center gap-2 text-sm font-medium">
              <span className={`h-3.5 w-3.5 rounded-full border-2 ${mode === m.value ? "border-[var(--color-accent)] bg-[var(--color-accent)]" : "border-white/30"}`} />
              {m.title}
            </span>
            <span className="mt-1 block pl-5 text-xs text-white/55">{m.text}</span>
          </button>
        ))}
      </div>
      <div className={`mt-5 ${mode === "full" ? "" : "opacity-50"}`}>
        <p className="mb-2 text-sm text-white/70">Ohne Rückfrage erlaubt bis Risikostufe</p>
        <div className="grid grid-cols-2 gap-2 lg:grid-cols-4">
          {(edition.choose_modules ? RISKS : DOCK_RISKS).map((r) => (
            <button
              key={r.value}
              type="button"
              disabled={mode !== "full" || locked}
              aria-pressed={maxRisk === r.value}
              onClick={() => setMaxRisk(r.value)}
              className={`rounded-lg border px-3 py-2 text-left transition disabled:cursor-not-allowed ${
                maxRisk === r.value ? "border-[var(--color-accent)] bg-white/[0.06]" : "border-white/10 hover:border-white/25"
              }`}
            >
              <span className="block text-sm font-medium">{r.label}</span>
              <span className="block text-[11px] text-white/45">{r.text}</span>
            </button>
          ))}
        </div>
      </div>
      {confirming && <OwnerConfirm send={send} onDone={done} onCancel={() => setConfirming(false)} />}
    </Card>
  );
}

function DenyPatternsCard({ initial }: { initial: string[] }) {
  const isOwner = useAuthStore((s) => Boolean(s.user?.is_owner));
  const [patterns, setPatterns] = useState(initial);
  const [draft, setDraft] = useState("");
  const [pending, setPending] = useState<{ patterns: string[]; text: string } | null>(null);
  const [notice, setNotice] = useState<Notice>(null);
  const locked = !isOwner || pending !== null;

  async function store(proof: OwnerProof) {
    if (!pending) return;
    await api.put("/settings/security.deny_patterns", { value: pending.patterns, ...proof });
  }

  function done() {
    if (!pending) return;
    setPatterns(pending.patterns);
    setNotice({ kind: "ok", text: pending.text });
    setDraft("");
    setPending(null);
  }

  function add() {
    if (locked) return;
    const value = draft.trim();
    if (!value) return setNotice({ kind: "error", text: "Bitte ein Muster eingeben." });
    try {
      new RegExp(value);
    } catch {
      setNotice({ kind: "error", text: "Das ist kein gültiger regulärer Ausdruck." });
      return;
    }
    if (patterns.includes(value)) return setNotice({ kind: "error", text: "Dieses Muster steht schon in der Liste." });
    setNotice(null);
    setPending({ patterns: [...patterns, value], text: "Muster hinzugefügt." });
  }

  return (
    <Card
      title="Gesperrte Befehle"
      description="Befehle, die niemals automatisch ausgeführt werden – auch nicht mit Freigabe. Gefährliche Standardfälle (z. B. rm -rf /, Festplatte formatieren, SSH-Zugang kappen) sind immer gesperrt; hier ergänzt du eigene Muster (reguläre Ausdrücke)."
    >
      <div id="deny-pattern-notice"><NoticeLine notice={notice} /></div>
      {!isOwner && <p className="mb-3 text-xs text-white/50">{OWNER_ONLY_HINT}</p>}
      {patterns.length === 0 ? (
        <p className="mb-3 text-sm text-white/45">Keine eigenen Muster – es gelten nur die eingebauten Sperren.</p>
      ) : (
        <ul className="mb-3 divide-y divide-white/[0.06] rounded-lg border border-white/10">
          {patterns.map((p) => (
            <li key={p} className="flex items-center justify-between gap-2 px-3 py-2">
              <code className="truncate font-mono text-xs">{p}</code>
              <Button variant="ghost" disabled={locked} onClick={() => {
                setNotice(null);
                setPending({ patterns: patterns.filter((x) => x !== p), text: "Muster entfernt." });
              }}>
                <Trash2 size={14} /> <span className="sr-only">Entfernen</span>
              </Button>
            </li>
          ))}
        </ul>
      )}
      <div className="flex gap-2">
        <input
          aria-label="Neues Muster"
          aria-describedby={notice ? "deny-pattern-notice" : undefined}
          aria-invalid={notice?.kind === "error"}
          value={draft}
          disabled={locked}
          placeholder="z. B. docker\s+volume\s+rm"
          onChange={(e) => { setDraft(e.target.value); setNotice(null); }}
          onKeyDown={(e) => { if (e.key === "Enter") add(); }}
          className={`${inputClass} font-mono`}
        />
        <Button disabled={locked} onClick={add}><Plus size={14} /> Hinzufügen</Button>
      </div>
      {pending && <OwnerConfirm send={store} onDone={done} onCancel={() => setPending(null)} />}
    </Card>
  );
}

function MaintenanceCard({ initial, hosts, hostsError, onRetryHosts }: {
  initial: MaintenanceWindow[]; hosts: HostRow[]; hostsError: unknown; onRetryHosts: () => void;
}) {
  const [windows, setWindows] = useState<MaintenanceWindow[]>(initial);
  const [saved, setSaved] = useState(JSON.stringify(initial));
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<Notice>(null);
  const dirty = JSON.stringify(windows) !== saved;

  function update(index: number, patch: Partial<MaintenanceWindow>) {
    setWindows(windows.map((w, i) => (i === index ? { ...w, ...patch } : w)));
  }

  async function save() {
    setBusy(true);
    setNotice(null);
    try {
      await putSetting("maintenance.windows", windows);
      setSaved(JSON.stringify(windows));
      setNotice({ kind: "ok", text: "Wartungsfenster gespeichert." });
    } catch (err) {
      setNotice({ kind: "error", text: errorText(err) });
    } finally {
      setBusy(false);
    }
  }

  return (
    <Card
      title="Wartungsfenster"
      description="Zeiträume für geplante Arbeiten (z. B. nächtliche Updates und Neustarts): Meldungen zu den betroffenen Servern werden währenddessen stummgeschaltet."
      footer={
        <>
          <Button onClick={() => setWindows([...windows, { cron: "0 3 * * *", duration_minutes: 60, host_ids: "all" }])}>
            <Plus size={14} /> Fenster hinzufügen
          </Button>
          <Button variant="primary" busy={busy} disabled={!dirty} onClick={() => void save()}>Speichern</Button>
        </>
      }
    >
      <NoticeLine notice={notice} />
      {windows.length === 0 && <p className="text-sm text-white/45">Kein Wartungsfenster festgelegt.</p>}
      <div className="space-y-3">
        {windows.map((w, i) => (
          <div key={i} data-testid="maintenance-window" className="rounded-lg border border-white/10 p-3">
            <div className="mb-3 flex items-center justify-between">
              <p className="text-sm font-medium">Wartungsfenster {i + 1}</p>
              <Button variant="ghost" onClick={() => setWindows(windows.filter((_, j) => j !== i))}>
                <Trash2 size={14} /> <span className="sr-only">Fenster entfernen</span>
              </Button>
            </div>
            <p className="mb-1.5 text-sm text-white/70">Beginn</p>
            <SchedulePicker label={`Beginn Wartungsfenster ${i + 1}`} value={w.cron} onChange={(cron) => update(i, { cron: cron || "0 3 * * *" })} />
            <div className="mt-3 grid gap-3 sm:grid-cols-2">
              <Field label="Dauer">
                <select
                  value={DURATIONS.some((d) => d.minutes === w.duration_minutes) ? w.duration_minutes : "custom"}
                  onChange={(e) => e.target.value !== "custom" && update(i, { duration_minutes: Number(e.target.value) })}
                  className={inputClass}
                >
                  {DURATIONS.map((d) => <option key={d.minutes} value={d.minutes}>{d.label}</option>)}
                  {!DURATIONS.some((d) => d.minutes === w.duration_minutes) && <option value="custom">{w.duration_minutes} Minuten</option>}
                </select>
              </Field>
              <Field label="Gilt für">
                <select
                  value={w.host_ids === "all" ? "all" : "some"}
                  onChange={(e) => update(i, { host_ids: e.target.value === "all" ? "all" : [] })}
                  className={inputClass}
                >
                  <option value="all">Alle Server</option>
                  <option value="some">Ausgewählte Server</option>
                </select>
              </Field>
            </div>
            {w.host_ids !== "all" && (
              <div className="mt-3 flex flex-wrap gap-x-4 gap-y-1.5 text-sm">
                {hostsError ? (
                  <LoadError compact what="Die Server-Liste" error={hostsError} onRetry={onRetryHosts} />
                ) : hosts.length === 0 && <span className="text-xs text-white/45">Keine Server bekannt.</span>}
                {hosts.map((h) => {
                  const ids = w.host_ids as string[];
                  return (
                    <label key={h.id} className="flex items-center gap-1.5">
                      <input
                        type="checkbox"
                        checked={ids.includes(h.id)}
                        onChange={() => update(i, { host_ids: ids.includes(h.id) ? ids.filter((x) => x !== h.id) : [...ids, h.id] })}
                      />
                      {h.display_name || h.name}
                    </label>
                  );
                })}
              </div>
            )}
          </div>
        ))}
      </div>
    </Card>
  );
}
