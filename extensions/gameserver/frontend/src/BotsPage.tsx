/**
 * Seite „Bots“: eigene Bots (Discord und mehr) auf einem Linux-Server mit Docker. Anlegen läuft über das Aktions-Gate,
 * wer `actions.approve:<risk>` hat, gibt den Vorschlag gleich frei.
 */
import { useCallback, useEffect, useState } from "react";

import { runAction } from "../../../_shared/frontend/src/actions";
import { authedFetch, errorText } from "../../../_shared/frontend/src/api";
import { deck } from "../../../_shared/frontend/src/deck";
import { useUnmountSignal } from "../../../_shared/frontend/src/lifecycle";
import { errorMessage, fetchJson, LoadError } from "../../../_shared/frontend/src/loadError";
import { SettingsLink } from "../../../_shared/frontend/src/links";
import { EmptyState } from "../../../_shared/frontend/src/ui";
import { BotCard, type Bot } from "./BotCard";

interface BotsData {
  bots: Bot[];
  hosts: { host_id: string; name: string }[];
  templates: { id: string; label: string; description: string }[];
  tag: string;
  limits: { memory_mb: [number, number]; cpus: [number, number] };
}

type Check = { state: "idle" } | { state: "busy" } | { state: "ok"; version: string } | { state: "bad"; reason: string };

const NAME_RE = /^[a-z0-9][a-z0-9-]{0,30}$/;

function NewBot({ data, onDone }: { data: BotsData; onDone: (message: string) => void }): JSX.Element {
  const unmountSignal = useUnmountSignal();
  const [template, setTemplate] = useState(data.templates[0]?.id ?? "");
  const [name, setName] = useState("");
  const [hostId, setHostId] = useState(data.hosts[0]?.host_id ?? "");
  const [check, setCheck] = useState<Check>({ state: "idle" });
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function checkHost(id: string) {
    setHostId(id);
    setCheck({ state: "busy" });
    try {
      const res = await authedFetch(`/ext/gameserver/bots/hosts/${id}/check`, { method: "POST" });
      if (!res.ok) throw new Error(await errorText(res));
      const body = (await res.json()) as { ok: boolean; reason?: string; docker_version?: string };
      setCheck(body.ok ? { state: "ok", version: body.docker_version ?? "" } : { state: "bad", reason: body.reason ?? "Der Server taugt nicht für Bots." });
    } catch (err) {
      setCheck({ state: "bad", reason: errorMessage(err) });
    }
  }

  useEffect(() => {
    if (hostId) void checkHost(hostId);
    // Nur beim Öffnen prüfen; danach wählt man den Server selbst.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const nameOk = NAME_RE.test(name) && !data.bots.some((b) => b.name === name);

  async function create() {
    setBusy(true);
    setError(null);
    try {
      const { action, approved } = await runAction(
        "/ext/gameserver/bots",
        { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ name, template, host_id: hostId }) },
        { signal: unmountSignal() },
      );
      if (!approved && action.status === "proposed") onDone(`Bot „${name}“ vorgeschlagen. Ein Admin muss ihn unter „Aktionen“ freigeben.`);
      else if (action.status === "succeeded") onDone(`Bot „${name}“ ist angelegt und läuft.`);
      else setError(action.result?.error || `Das Anlegen ist nicht gelungen (${action.status ?? "unbekannt"}).`);
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="panel mb-6 space-y-4 p-4" data-testid="new-bot">
      <h3 className="text-lg font-medium">Neuer Bot</h3>
      <div className="grid gap-2 sm:grid-cols-2">
        {data.templates.map((t) => (
          <button
            key={t.id} type="button" aria-pressed={template === t.id} onClick={() => setTemplate(t.id)}
            className={`rounded-xl border px-3 py-2 text-left text-sm ${template === t.id ? "border-[var(--color-accent)] bg-white/10" : "border-white/10"}`}
          >
            <span className="font-medium">{t.label}</span>
            <span className="block text-white/55">{t.description}</span>
          </button>
        ))}
      </div>
      <label className="block text-sm">
        Name
        <input
          className="input mt-1 w-full" value={name} onChange={(e) => setName(e.target.value.toLowerCase())} placeholder="mein-bot"
          aria-invalid={name !== "" && !nameOk}
        />
        {name !== "" && !nameOk && (
          <span className="text-amber-300">Kleinbuchstaben, Ziffern und -, höchstens 31 Zeichen, und es darf noch keinen Bot mit diesem Namen geben.</span>
        )}
      </label>
      <label className="block text-sm">
        Server
        <select className="input mt-1 w-full" value={hostId} onChange={(e) => void checkHost(e.target.value)}>
          {data.hosts.map((h) => <option key={h.host_id} value={h.host_id}>{h.name}</option>)}
        </select>
      </label>
      {check.state === "busy" && <p className="text-sm text-white/55">Prüfe den Server …</p>}
      {check.state === "ok" && <p className="text-sm text-emerald-300">Docker {check.version} ist erreichbar.</p>}
      {check.state === "bad" && <p role="alert" className="text-sm text-amber-300">{check.reason}</p>}
      <p className="text-sm text-white/55">
        Dieser Bot kann Geräte in deinem Heimnetz erreichen. Die Härtung schützt gegen Fehler, nicht gegen bösartigen
        eigenen Code. Der Docker-Zugang gibt Nodvard Deck praktisch Root-Rechte auf diesem Server.
      </p>
      {error && <p role="alert" className="text-sm text-red-300">{error}</p>}
      <div className="flex gap-2">
        <button type="button" className="btn-primary" disabled={busy || !nameOk || check.state !== "ok"} onClick={() => void create()}>
          {busy ? "Lege an …" : "Anlegen"}
        </button>
        <button type="button" className="btn-secondary" disabled={busy} onClick={() => onDone("")}>Abbrechen</button>
      </div>
    </div>
  );
}

export function BotsPage(): JSX.Element {
  const [data, setData] = useState<BotsData | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [creating, setCreating] = useState(false);
  const [message, setMessage] = useState<string | null>(null);
  const [found, setFound] = useState<{ hostId: string; bots: { name: string; complete: boolean }[] } | null>(null);
  const canExecute = deck().hasPermission("hosts.execute");

  const load = useCallback(async () => {
    try {
      setData(await fetchJson<BotsData>("/ext/gameserver/bots"));
      setError(null);
    } catch (err) {
      setError(errorMessage(err));
    }
  }, []);

  useEffect(() => {
    void load();
    const timer = window.setInterval(() => { if (!document.hidden) void load(); }, 20000);
    return () => window.clearInterval(timer);
  }, [load]);

  async function search(hostId: string) {
    setFound(null);
    try {
      const res = await authedFetch(`/ext/gameserver/bots/hosts/${hostId}/search`, { method: "POST" });
      if (!res.ok) throw new Error(await errorText(res));
      setFound({ hostId, bots: (await res.json()).found });
    } catch (err) {
      setMessage(errorMessage(err));
    }
  }

  async function importBot(name: string) {
    if (!found || !await deck().confirmDialog(`Bot „${name}“ in Deck eintragen? Geheimnisse müssen erneut gesetzt werden.`)) return;
    try {
      const res = await authedFetch(`/ext/gameserver/bots/hosts/${found.hostId}/import`, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ names: [name] }),
      });
      if (!res.ok) throw new Error(await errorText(res));
      setFound(null);
      await load();
      setMessage(`Bot „${name}“ eingetragen. Setze seine Geheimnisse erneut.`);
    } catch (err) {
      setMessage(errorMessage(err));
    }
  }

  if (!data && !error) return <div className="p-6 text-sm opacity-60">Lade …</div>;

  return (
    <div className="p-4 sm:p-6">
      <div className="mb-6 flex flex-wrap items-start justify-between gap-3">
        <div>
          <h2 className="text-2xl font-semibold tracking-tight">Bots</h2>
          <p className="text-sm text-white/55">Eigene Bots, etwa für Discord, auf einem deiner Linux-Server mit Docker.</p>
        </div>
        {data && canExecute && data.hosts.length > 0 && !creating && (
          <button type="button" className="btn-primary" onClick={() => { setCreating(true); setMessage(null); }}>Neuer Bot</button>
        )}
      </div>
      {error && <LoadError what="Die Liste der Bots" error={error} onRetry={() => void load()} />}
      {message && <p className="panel mb-4 px-4 py-2 text-sm">{message}</p>}
      {canExecute && data && data.hosts.length > 0 && <div className="mb-4 flex flex-wrap gap-2">
        {data.hosts.map((h) => <button key={h.host_id} type="button" className="btn-secondary" onClick={() => void search(h.host_id)}>Bots auf {h.name} suchen</button>)}
      </div>}
      {found && <div className="panel mb-4 space-y-2 p-4">
        {found.bots.length === 0 && <p>Keine weiteren Bot-Ordner gefunden.</p>}
        {found.bots.map((bot) => <div key={bot.name} className="flex flex-wrap items-center gap-2">
          <span>{bot.name}{bot.complete ? "" : ": unvollständig. Prüfe den Ordner auf dem Server."}</span>
          {bot.complete && <button type="button" className="btn-secondary" onClick={() => void importBot(bot.name)}>Bot {bot.name} eintragen</button>}
        </div>)}
      </div>}
      {data && creating && <NewBot data={data} onDone={(text) => { setCreating(false); if (text) setMessage(text); void load(); }} />}
      {data && data.hosts.length === 0 && (
        <EmptyState
          icon="tag"
          title="Noch kein Server für Bots"
          text={`Gib einem Linux-Server mit Docker die Markierung „${data.tag}“, dann kannst du hier Bots anlegen.`}
          action={<SettingsLink to="/settings/hosts" permission="hosts.write">Server &amp; Zugänge öffnen</SettingsLink>}
        />
      )}
      {data && data.hosts.length > 0 && data.bots.length === 0 && !creating && (
        <EmptyState icon="code" title="Noch kein Bot angelegt" text="Mit „Neuer Bot“ startest du aus einer Vorlage." />
      )}
      {data?.bots.map((bot) => (
        <BotCard key={bot.name} bot={bot} label={data.templates.find((t) => t.id === bot.template)?.label ?? bot.template} onChange={() => void load()} />
      ))}
    </div>
  );
}
