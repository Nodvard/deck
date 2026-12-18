import { useEffect, useState } from "react";

import { deck } from "../../../_shared/frontend/src/deck";
import { errorMessage, fetchJson } from "../../../_shared/frontend/src/loadError";
import { Button, Field, inputClass, Notice } from "../../../_shared/frontend/src/ui";

interface ServiceWatchOut { units: string[]; enabled: boolean; interval_min: number; excluded?: boolean }

export function ServiceWatch({ hostId, units }: { hostId: string; units: string[] }): JSX.Element {
  const [config, setConfig] = useState<ServiceWatchOut | null>(null);
  const [selected, setSelected] = useState<string[]>([]);
  const [extra, setExtra] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);
  const [reload, setReload] = useState(0);
  const canChange = deck().hasPermission("settings.write");
  const url = `/ext/system/hosts/${encodeURIComponent(hostId)}/service-watch`;

  useEffect(() => {
    let current = true;
    setConfig(null);
    setError(null);
    setSaved(false);
    setExtra("");
    fetchJson<ServiceWatchOut>(url).then((out) => {
      if (current) { setConfig(out); setSelected(out.units); }
    }).catch((err: unknown) => { if (current) setError(errorMessage(err)); });
    return () => { current = false; };
  }, [url, reload]);

  async function save() {
    setBusy(true);
    setError(null);
    setSaved(false);
    try {
      const out = await fetchJson<ServiceWatchOut>(url, {
        method: "PUT", body: JSON.stringify({ units: selected }),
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

  const available = [...new Set([...units.filter((u) => u.endsWith(".service")), ...selected])].sort();
  const validExtra = /^[A-Za-z0-9][A-Za-z0-9_.@:\\-]{0,246}\.service$/.test(extra.trim());
  return (
    <div className="mt-4 text-sm" data-testid="service-watch">
      <h4 className="font-semibold">Dienste überwachen</h4>
      <p className="mt-1 text-xs opacity-70">Wähle nur Dienste aus, die immer laufen müssen. Deck meldet Ausfall und Rückkehr. Auch ein bereits ausgefallener Dienst wird bei der ersten Prüfung gemeldet.</p>
      {config && <p className="mt-1 text-xs opacity-70">
        {config.excluded && "Dieser Server ist in den Moduleinstellungen unter „Server ohne Warnungen“ ausgeschlossen."}
        {!config.excluded && !config.enabled && "Die Dienstprüfung ist in den Moduleinstellungen ausgeschaltet."}
        {!config.excluded && config.enabled && `Prüfung alle ${config.interval_min} Minute(n). Im Wartungsfenster gibt es keinen Push. Bleibt ein Ausfall bestehen, meldet Deck ihn danach.`}
      </p>}
      {error && <Notice kind="error" text={error} onClose={() => setError(null)} />}
      {saved && <Notice kind="ok" text="Auswahl gespeichert." onClose={() => setSaved(false)} />}
      {!config && !error && <p className="mt-2 opacity-60">Lade die Dienstauswahl …</p>}
      {!config && error && <Button onClick={() => setReload((n) => n + 1)}>Erneut versuchen</Button>}
      {config && <>
        <div className="my-2 max-h-60 overflow-y-auto">
          {available.map((unit) => <label key={unit} className="flex items-center gap-2 py-1">
            <input type="checkbox" checked={selected.includes(unit)} disabled={!canChange || busy}
              onChange={(e) => { setSelected((value) => e.target.checked ? [...value, unit] : value.filter((u) => u !== unit)); setSaved(false); }} />
            <span className="break-all">{unit}</span>
          </label>)}
          {available.length === 0 && <p className="opacity-60">Noch keine Dienste ausgewählt.</p>}
        </div>
        {canChange && <>
          <div className="flex flex-wrap items-end gap-2">
            <Field label="Weiterer Dienst" className="min-w-0 flex-1">
              <input value={extra} disabled={busy} placeholder="nginx.service" className={inputClass}
                onChange={(e) => setExtra(e.target.value)} />
            </Field>
            <Button disabled={busy || !validExtra || selected.length >= 50} onClick={() => {
              setSelected((value) => [...new Set([...value, extra.trim()])]); setExtra(""); setSaved(false);
            }}>Hinzufügen</Button>
          </div>
          <p className="my-2 text-xs opacity-60">Ein gestoppter Dienst fehlt vielleicht in der Liste. Trage dann seinen Namen mit .service ein. Höchstens 50 Dienste je Server.</p>
          <Button variant="primary" disabled={busy || selected.length > 50} onClick={() => void save()}>{busy ? "Speichert …" : "Auswahl speichern"}</Button>
        </>}
      </>}
    </div>
  );
}
