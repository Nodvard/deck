import { useState } from "react";

import { describeActionOutcome, runAction } from "../../../_shared/frontend/src/actions";
import { authedFetch, errorText } from "../../../_shared/frontend/src/api";
import { deck } from "../../../_shared/frontend/src/deck";
import { useUnmountSignal } from "../../../_shared/frontend/src/lifecycle";
import { errorMessage, fetchJson } from "../../../_shared/frontend/src/loadError";
import { BotConsole } from "./BotConsole";

export interface Bot {
  name: string;
  host_id: string;
  host_name: string | null;
  template: string;
  state: string;
  desired: { memory_mb?: number; cpus?: number; autostart?: boolean };
  pending?: boolean;
  drifted?: boolean;
  secrets_missing?: boolean;
  secrets_unconfirmed?: boolean;
  secrets_changed?: boolean;
  status?: {
    state: string; error?: string | null; restart_count?: number; started_at?: string;
    cpu?: string; memory?: string; data_bytes?: number; metrics_error?: string;
  };
}

export function filesHref(hostId: string, bot: string): string {
  return `/files?${new URLSearchParams({ source: `gs-bots:${hostId}`, path: `/${bot}/code` }).toString()}`;
}

const LABELS: Record<string, string> = { running: "Läuft", stopped: "Gestoppt", missing: "Container fehlt", unknown: "Status unbekannt" };

export function BotCard({ bot, label, onChange }: { bot: Bot; label: string; onChange: () => void }): JSX.Element {
  const [memory, setMemory] = useState(bot.desired.memory_mb ?? 512);
  const [cpus, setCpus] = useState(bot.desired.cpus ?? 1);
  const [autostart, setAutostart] = useState(bot.desired.autostart ?? true);
  const [deletion, setDeletion] = useState<string[] | null>(null);
  const [removeData, setRemoveData] = useState(false);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<string | null>(null);
  const [consoleOpen, setConsoleOpen] = useState(false);
  const signal = useUnmountSignal();
  const canExecute = deck().hasPermission("hosts.execute");
  const canUseVault = deck().hasPermission("secrets.read") && deck().hasPermission("secrets.write");
  const base = `/ext/gameserver/bots/${encodeURIComponent(bot.name)}`;
  const status = bot.status;
  const missing = status?.state === "missing";

  async function act(action: string) {
    if (action === "stop" && !await deck().confirmDialog(`Bot „${bot.name}“ stoppen?`, { danger: true, confirmLabel: "Stoppen" })) return;
    setBusy(true);
    setMessage(null);
    try {
      const { action: result } = await runAction(`${base}/${action}`, {
        method: "POST", ...(action === "delete" ? {
          headers: { "Content-Type": "application/json" }, body: JSON.stringify({ remove_data: removeData }),
        } : {}),
      }, { signal: signal() });
      setMessage(describeActionOutcome(result).text);
      setDeletion(null);
      onChange();
    } catch (err) {
      setMessage(errorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  async function save() {
    setBusy(true);
    try {
      const res = await authedFetch(`${base}/config`, {
        method: "PUT", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ memory_mb: memory, cpus, autostart }),
      });
      if (!res.ok) throw new Error(await errorText(res));
      setMessage("Einstellungen gespeichert, wirkt nach Anwenden.");
      onChange();
    } catch (err) {
      setMessage(errorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  async function prepareDelete() {
    setBusy(true);
    try {
      const details = await fetchJson<{ secret_names: string[] }>(`${base}/deletion`);
      setRemoveData(false);
      setDeletion(details.secret_names);
    } catch (err) {
      setMessage(errorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="panel mb-3 space-y-3 p-4" data-testid={`bot-${bot.name}`}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="font-medium">{bot.name}</p>
        <span className={status?.state === "running" ? "text-sm text-emerald-300" : "text-sm text-white/55"}>
          {LABELS[status?.state ?? "unknown"] ?? "Status unbekannt"}
        </span>
      </div>
      <p className="text-sm text-white/55">
        {label} auf {bot.host_name ?? "einem nicht mehr markierten Server"}
        {bot.desired.memory_mb ? ` · ${bot.desired.memory_mb} MB` : ""}
      </p>
      {status?.error && <p role="alert" className="text-sm text-amber-300">{status.error}</p>}
      {status?.restart_count != null && <p className="text-sm text-white/55">
        Neustarts: {status.restart_count}{status.cpu ? ` · CPU: ${status.cpu}` : ""}{status.memory ? ` · RAM: ${status.memory}` : ""}
        {status.data_bytes != null ? ` · Daten: ${(status.data_bytes / 1024 / 1024).toFixed(1)} MB` : ""}
      </p>}
      {status?.started_at && status.state === "running" && <p className="text-sm text-white/55">Läuft seit {new Date(status.started_at).toLocaleString("de-DE")}.</p>}
      {status?.metrics_error && <p className="text-sm text-white/55">{status.metrics_error}</p>}
      {bot.pending && !bot.secrets_unconfirmed && !bot.secrets_changed && <p className="text-sm text-amber-300">Einstellungen geändert, wirkt nach Anwenden.</p>}
      {bot.secrets_unconfirmed && <p className="text-sm text-amber-300">
        Deck weiß nicht, ob der Bot die Geheimnisse aus dem Tresor kennt. Wähle „Anwenden“, dann gibt es auch wieder einen Live-Log.
      </p>}
      {bot.secrets_changed && !bot.secrets_unconfirmed && <p className="text-sm text-amber-300">
        Die Geheimnisse im Tresor wurden geändert, der Bot kennt noch die alten. Wähle „Anwenden“, dann gibt es auch wieder einen Live-Log.
      </p>}
      {bot.drifted && <p className="text-sm text-amber-300">Weicht vom Stand in Deck ab. Wähle „Reparieren“.</p>}
      {bot.secrets_missing && <p className="text-sm text-amber-300">Die Geheimnisse wurden nicht wiederhergestellt und müssen erneut gesetzt werden.</p>}
      {bot.template.startsWith("discord-") && <p className="text-sm text-white/55">
        Lege im Tresor den Eintrag <code>bot-secret:{bot.name}:DISCORD_TOKEN</code> an und wähle danach „Anwenden“.
        {canUseVault && <> <a className="link" href="/settings/vault">Zum Tresor</a></>}
      </p>}
      {canExecute && <>
        <div className="flex flex-wrap gap-2">
          {!missing && <>
            <button type="button" className="btn-secondary" disabled={busy} onClick={() => void act("start")}>Starten</button>
            <button type="button" className="btn-secondary" disabled={busy} onClick={() => void act("stop")}>Stoppen</button>
            <button type="button" className="btn-secondary" disabled={busy} onClick={() => void act("restart")}>Neustarten</button>
          </>}
          {(missing || bot.pending || bot.drifted || bot.secrets_unconfirmed || bot.secrets_changed) && <button type="button" className="btn-primary" disabled={busy} onClick={() => void act("apply")}>
            {missing || bot.drifted ? "Reparieren" : "Anwenden"}
          </button>}
          <button type="button" className="btn-secondary" disabled={busy} onClick={() => void prepareDelete()}>Löschen</button>
          {!missing && bot.host_name && <button type="button" className="btn-secondary" aria-expanded={consoleOpen} onClick={() => setConsoleOpen(!consoleOpen)}>
            Konsole
          </button>}
          {bot.host_name && <a className="btn-secondary" href={filesHref(bot.host_id, bot.name)}>Dateien</a>}
        </div>
        {consoleOpen && !missing && bot.host_name && <BotConsole hostId={bot.host_id} bot={bot.name} running={status?.state === "running"} />}
        <div className="flex flex-wrap items-end gap-3">
          <label className="text-sm">Speicher (MB)
            <input type="number" min={128} max={4096} className="input ml-2 w-24" value={memory} onChange={(e) => setMemory(Number(e.target.value))} />
          </label>
          <label className="text-sm">CPU-Grenze
            <input type="number" min={0.25} max={4} step={0.25} className="input ml-2 w-20" value={cpus} onChange={(e) => setCpus(Number(e.target.value))} />
          </label>
          <label className="text-sm"><input type="checkbox" className="mr-2" checked={autostart} onChange={(e) => setAutostart(e.target.checked)} />Mit dem Server starten</label>
          <button type="button" className="btn-secondary" disabled={busy || memory < 128 || memory > 4096 || cpus < 0.25 || cpus > 4} onClick={() => void save()}>Einstellungen speichern</button>
        </div>
        {deletion && <div role="dialog" aria-label={`Bot „${bot.name}“ löschen`} className="space-y-3 rounded-lg border border-red-400/30 p-3">
          <p className="text-sm">Bot „{bot.name}“, sein Container und sein Netz werden gelöscht. Geheimnisse: {deletion.join(", ") || "keine"}.</p>
          <p className="text-sm text-white/55">Eigene Bot-Geheimnisse werden gelöscht. Manuell angelegte Tresor-Einträge bleiben erhalten.</p>
          <label className="block text-sm"><input type="checkbox" className="mr-2" checked={removeData} onChange={(e) => setRemoveData(e.target.checked)} />Code und Daten ebenfalls löschen</label>
          <p className="text-sm text-white/55">Ohne Auswahl bleiben Code und Daten auf dem Server erhalten.</p>
          <button type="button" className="btn-secondary mr-2" disabled={busy} onClick={() => void act("delete")}>Bot endgültig löschen</button>
          <button type="button" className="btn-secondary" disabled={busy} onClick={() => setDeletion(null)}>Abbrechen</button>
        </div>}
      </>}
      {message && <p role="status" className="text-sm">{message}</p>}
    </div>
  );
}
