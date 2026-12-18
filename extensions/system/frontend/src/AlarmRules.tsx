import { useEffect, useState } from "react";

import { deck } from "../../../_shared/frontend/src/deck";
import { errorMessage, fetchJson, LoadError } from "../../../_shared/frontend/src/loadError";
import { Button, Field, inputClass, Notice } from "../../../_shared/frontend/src/ui";

type Metric = "cpu" | "load" | "ram" | "swap";
interface Rule {
  enabled: boolean;
  threshold: number;
  duration_min: number;
  severity: "info" | "warning" | "critical";
  recovery: number;
}
type Rules = Record<Metric, Rule>;
interface RulesOut { rules: Rules; own: boolean; enabled: boolean }
const labels: Record<Metric, string> = { cpu: "CPU", load: "Last je Kern", ram: "RAM", swap: "Swap" };

export function AlarmRules({ hostId }: { hostId: string }): JSX.Element {
  const [scope, setScope] = useState("host");
  const [out, setOut] = useState<RulesOut | null>(null);
  const [draft, setDraft] = useState<Rules | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [retry, setRetry] = useState(0);
  const canChange = deck().hasPermission("settings.write");
  const url = scope === "all" ? "/ext/system/alarm-rules" : `/ext/system/hosts/${encodeURIComponent(hostId)}/alarm-rules`;

  useEffect(() => {
    let current = true;
    setOut(null);
    setDraft(null);
    setError(null);
    setMessage(null);
    fetchJson<RulesOut>(url).then((value) => {
      if (current) { setOut(value); setDraft(value.rules); }
    }).catch((err: unknown) => { if (current) setError(errorMessage(err)); });
    return () => { current = false; };
  }, [url, retry]);

  function change(metric: Metric, patch: Partial<Rule>) {
    setDraft((rules) => rules && ({ ...rules, [metric]: { ...rules[metric], ...patch } }));
    setMessage(null);
  }

  async function save(rules: Rules | null) {
    setBusy(true);
    setError(null);
    setMessage(null);
    try {
      const value = await fetchJson<RulesOut>(url, { method: "PUT", body: JSON.stringify({ rules }) });
      setOut(value);
      setDraft(value.rules);
      setMessage("Alarm-Regeln gespeichert.");
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  const invalid = draft && Object.entries(draft).some(([metric, rule]) => (
    !Number.isInteger(rule.threshold) || rule.threshold < 1 || rule.threshold > (metric === "load" ? 1000 : 100)
    || !Number.isInteger(rule.duration_min) || rule.duration_min < 1 || rule.duration_min > 1440
    || !Number.isInteger(rule.recovery) || rule.recovery < 0 || rule.recovery >= rule.threshold
  ));
  return (
    <div className="panel mb-6 p-3 text-sm">
      <Field label="Regeln bearbeiten für">
        <select className={inputClass} value={scope} disabled={busy} onChange={(e) => setScope(e.target.value)}>
          <option value="host">Diesen Server</option>
          <option value="all">Alle Server (Linux-Vorlage)</option>
        </select>
      </Field>
      <p className="my-2 text-xs opacity-70">
        Die Grenze muss bei jeder Prüfung mindestens so lange erreicht sein wie angegeben. Fehlende Messwerte unterbrechen die Wartezeit.
        Last je Kern: 100 % bedeutet eine Last von 4 auf einem Server mit 4 Kernen. RAM zählt ohne frei verfügbaren Zwischenspeicher.
        Ohne Swap entfällt die Swap-Regel. Bei Linux-Containern sind CPU und Last nicht verfügbar.
        Entwarnung kommt bei oder unter der Entwarnungsgrenze. Wartungsfenster halten Push-Meldungen zurück, der Verlauf bleibt sichtbar.
      </p>
      {error && (out ? <Notice kind="error" text={error} /> : <LoadError compact what="Die Alarm-Regeln" error={error} onRetry={() => setRetry((n) => n + 1)} />)}
      {!out && !error && <p>Lade die Alarm-Regeln …</p>}
      {out && draft && <>
        {!out.enabled && <p role="status">Die Alarm-Regeln sind in den Einstellungen von Server-Zustand ausgeschaltet.</p>}
        <p className="mb-2">{scope === "all" ? "Diese Vorlage gilt für Server ohne eigene Regeln." : out.own ? "Dieser Server nutzt eigene Regeln." : "Dieser Server nutzt die Linux-Vorlage."}</p>
        <fieldset disabled={busy || !canChange}>
          {(Object.keys(labels) as Metric[]).map((metric) => {
            const rule = draft[metric];
            return <div key={metric} className="mb-3 flex flex-wrap items-end gap-2">
              <label className="w-32"><input type="checkbox" checked={rule.enabled} onChange={(e) => change(metric, { enabled: e.target.checked })} /> {labels[metric]}</label>
              <Field label={`${labels[metric]} Grenze (%)`} className="w-36">
                <input className={inputClass} type="number" min={1} max={metric === "load" ? 1000 : 100} step={1} value={Number.isNaN(rule.threshold) ? "" : rule.threshold} onChange={(e) => change(metric, { threshold: e.target.valueAsNumber })} />
              </Field>
              <Field label={`${labels[metric]} Mindestdauer (Minuten)`} className="w-44">
                <input className={inputClass} type="number" min={1} max={1440} step={1} value={Number.isNaN(rule.duration_min) ? "" : rule.duration_min} onChange={(e) => change(metric, { duration_min: e.target.valueAsNumber })} />
              </Field>
              <Field label={`${labels[metric]} Meldestufe`} className="w-36">
                <select className={inputClass} value={rule.severity} onChange={(e) => change(metric, { severity: e.target.value as Rule["severity"] })}>
                  <option value="info">Info</option><option value="warning">Warnung</option><option value="critical">Kritisch</option>
                </select>
              </Field>
              <Field label={`${labels[metric]} Entwarnung bis (%)`} className="w-44">
                <input className={inputClass} type="number" min={0} max={rule.threshold - 1} step={1} value={Number.isNaN(rule.recovery) ? "" : rule.recovery} onChange={(e) => change(metric, { recovery: e.target.valueAsNumber })} />
              </Field>
            </div>;
          })}
        </fieldset>
        {invalid && <p role="alert">Bitte ganze Zahlen eingeben. Entwarnung muss unter der Alarmgrenze liegen. Mindestdauer: 1 bis 1440 Minuten.</p>}
        {canChange && <div className="flex flex-wrap gap-2">
          <Button variant="primary" disabled={busy || !!invalid || JSON.stringify(draft) === JSON.stringify(out.rules)} onClick={() => void save(draft)}>{busy ? "Speichert …" : "Alarm-Regeln speichern"}</Button>
          <Button disabled={busy || (scope === "host" && !out.own)} onClick={() => void save(null)}>{scope === "all" ? "Linux-Vorlage zurücksetzen" : "Linux-Vorlage nutzen"}</Button>
        </div>}
        {message && <Notice kind="ok" text={message} />}
      </>}
    </div>
  );
}
