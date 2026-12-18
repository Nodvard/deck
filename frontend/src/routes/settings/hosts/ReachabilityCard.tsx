/** Einstellungen für Port- und Ping-Prüfung. */
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";

import { api } from "../../../lib/api";
import { useAuthStore } from "../../../state/auth";
import { Button, Card, Field, NoticeLine, Toggle, errorText, inputClass, type Notice } from "../ui";
import { productText, useEdition } from "../../../state/edition";

export const KEY_ENABLED = "hosts.reachability.enabled";
export const KEY_REBOOTS = "hosts.reboots.enabled";
export const KEY_REBOOT_SEVERITY = "hosts.reboots.severity";
export const KEY_INTERVAL = "hosts.reachability.interval_minutes";
export const KEY_PING = "hosts.reachability.ping_enabled";
export const KEY_LOSS = "hosts.reachability.loss_percent";
export const KEY_METRICS_ENABLED = "hosts.metrics_alerts.enabled";
export const KEY_METRICS_MINUTES = "hosts.metrics_alerts.timeout_minutes";
export const DEFAULT_INTERVAL_MINUTES = 2;
export const INTERVAL_CHOICES = [1, 2, 3, 5, 10, 15, 30, 60];

interface SettingRow {
  key: string;
  value: unknown;
}

export function intervalLabel(minutes: number): string {
  if (minutes === 60) return "Jede Stunde";
  return minutes === 1 ? "Jede Minute" : `Alle ${minutes} Minuten`;
}

function ReachabilityForm({ settings }: { settings: SettingRow[] }) {
  const edition = useEdition();
  const hasMetrics = edition.id !== "dock";
  const queryClient = useQueryClient();
  // Nodvard Dock hat kein Proxmox-Modul, dort entfallen die Hinweise zu Proxmox-Gästen.
  const withProxmox = edition.choose_modules;
  const stored = Object.fromEntries(settings.map((r) => [r.key, r.value]));
  const savedEnabled = typeof stored[KEY_ENABLED] === "boolean" ? (stored[KEY_ENABLED] as boolean) : true;
  const savedInterval = typeof stored[KEY_INTERVAL] === "number" ? (stored[KEY_INTERVAL] as number) : DEFAULT_INTERVAL_MINUTES;
  const savedPing = typeof stored[KEY_PING] === "boolean" ? stored[KEY_PING] as boolean : true;
  const savedLoss = typeof stored[KEY_LOSS] === "number" ? stored[KEY_LOSS] as number : 25;
  const savedMetricsEnabled = stored[KEY_METRICS_ENABLED] !== false;
  const savedMetricsMinutes = typeof stored[KEY_METRICS_MINUTES] === "number" ? (stored[KEY_METRICS_MINUTES] as number) : 5;

  const savedReboots = stored[KEY_REBOOTS] !== false;
  const savedSeverity = String(stored[KEY_REBOOT_SEVERITY] ?? "warning");
  const [reboots, setReboots] = useState(savedReboots);
  const [severity, setSeverity] = useState(savedSeverity);

  const [saved, setSaved] = useState({
    enabled: savedEnabled, interval: savedInterval, ping: savedPing, loss: savedLoss, reboots: savedReboots, severity: savedSeverity,
    metricsEnabled: savedMetricsEnabled, metricsMinutes: savedMetricsMinutes,
  });
  const [enabled, setEnabled] = useState(savedEnabled);
  const [interval, setIntervalMinutes] = useState(savedInterval);
  const [ping, setPing] = useState(savedPing);
  const [loss, setLoss] = useState(savedLoss);
  const [metricsEnabled, setMetricsEnabled] = useState(savedMetricsEnabled);
  const [metricsMinutes, setMetricsMinutes] = useState(savedMetricsMinutes);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<Notice>(null);

  const choices = INTERVAL_CHOICES.includes(interval) ? INTERVAL_CHOICES : [...INTERVAL_CHOICES, interval].sort((a, b) => a - b);
  const dirty = enabled !== saved.enabled || interval !== saved.interval
    || ping !== saved.ping || loss !== saved.loss || (hasMetrics && (
    reboots !== saved.reboots || severity !== saved.severity
    || metricsEnabled !== saved.metricsEnabled || metricsMinutes !== saved.metricsMinutes
  ));
  const validLoss = Number.isInteger(loss) && loss >= 1 && loss <= 99;
  const validMinutes = !hasMetrics || (Number.isInteger(metricsMinutes) && metricsMinutes >= 1 && metricsMinutes <= 60);

  async function save() {
    setBusy(true);
    setNotice(null);
    const next = { ...saved };
    try {
      if (enabled !== saved.enabled) {
        await api.put(`/settings/${KEY_ENABLED}`, { value: enabled });
        next.enabled = enabled;
      }
      if (interval !== saved.interval) {
        await api.put(`/settings/${KEY_INTERVAL}`, { value: interval });
        next.interval = interval;
      }
      if (ping !== saved.ping) {
        await api.put(`/settings/${KEY_PING}`, { value: ping });
        next.ping = ping;
      }
      if (loss !== saved.loss) {
        await api.put(`/settings/${KEY_LOSS}`, { value: loss });
        next.loss = loss;
      }
      if (hasMetrics && reboots !== saved.reboots) {
        await api.put(`/settings/${KEY_REBOOTS}`, { value: reboots });
        next.reboots = reboots;
      }
      if (hasMetrics && severity !== saved.severity) {
        await api.put(`/settings/${KEY_REBOOT_SEVERITY}`, { value: severity });
        next.severity = severity;
      }
      if (hasMetrics && metricsEnabled !== saved.metricsEnabled) {
        await api.put(`/settings/${KEY_METRICS_ENABLED}`, { value: metricsEnabled });
        next.metricsEnabled = metricsEnabled;
      }
      if (hasMetrics && metricsMinutes !== saved.metricsMinutes) {
        await api.put(`/settings/${KEY_METRICS_MINUTES}`, { value: metricsMinutes });
        next.metricsMinutes = metricsMinutes;
      }
      setSaved(next);
      setNotice({ kind: "ok", text: "Gespeichert." });
      void queryClient.invalidateQueries({ queryKey: ["settings"] });
    } catch (err) {
      // Was schon gespeichert ist, als gespeichert merken.
      setSaved(next);
      setNotice({ kind: "error", text: errorText(err) });
    } finally {
      setBusy(false);
    }
  }

  return (
    <Card
      title="Erreichbarkeit prüfen"
      description={productText(withProxmox
        ? "Nodvard Deck prüft regelmäßig deine Server und Proxmox-Gäste mit eigener Adresse und meldet Ausfälle und Entwarnungen."
        : "Nodvard Deck prüft regelmäßig deine Server und meldet Ausfälle und Entwarnungen.")}
      footer={<Button variant="primary" busy={busy} disabled={!dirty || !validLoss || !validMinutes} onClick={() => void save()}>Speichern</Button>}
    >
      <NoticeLine notice={notice} />

      <div className="space-y-5">
        <div className="flex items-center justify-between gap-4">
          <span className="text-sm text-white/80">Erreichbarkeit regelmäßig prüfen</span>
          <Toggle
            checked={enabled}
            onChange={(checked) => {
              setEnabled(checked);
              if (!checked && !validLoss) setLoss(saved.loss);
            }}
            label="Erreichbarkeit regelmäßig prüfen"
            disabled={busy}
          />
        </div>

        <Field label="Wie oft" className="max-w-xs">
          <select
            aria-label="Wie oft prüfen"
            className={inputClass}
            value={interval}
            disabled={!enabled || busy}
            onChange={(e) => setIntervalMinutes(Number(e.target.value))}
          >
            {choices.map((m) => <option key={m} value={m}>{intervalLabel(m)}</option>)}
          </select>
        </Field>

        <div className="flex items-center justify-between gap-4">
          <span className="text-sm text-white/80">Zusätzlich Ping prüfen</span>
          <Toggle
            checked={ping}
            onChange={(checked) => {
              setPing(checked);
              if (!checked && !validLoss) setLoss(saved.loss);
            }}
            label="Zusätzlich Ping prüfen"
            disabled={!enabled || busy}
          />
        </div>
        <Field label="Warnung ab Paketverlust (%)" className="max-w-xs">
          <input type="number" aria-label="Warnung ab Paketverlust (%)" className={inputClass}
            min={1} max={99} step={1} value={loss} disabled={!enabled || !ping || busy}
            onChange={(e) => setLoss(Number(e.target.value))} />
        </Field>
        <p className="text-xs text-white/40">
          {productText([
            "Ping schickt drei kurze Anfragen. Fehlt ein Teil der Antworten, warnt Deck ab der eingestellten Grenze nach zwei Prüfungen hintereinander.",
            "Bei eigenen Servern meldet die Port-Prüfung einen Ausfall.",
            withProxmox && "Bei Proxmox meldet Deck einen vollständigen Ping-Ausfall kritisch. Auch dafür müssen zwei Prüfungen hintereinander fehlschlagen.",
            "Bei ausgeschaltetem Ping oder fehlender Messung bleiben offene Ping-Alarme bestehen.",
            "Eine neue Messung gibt Entwarnung, sobald das Problem behoben ist. Der Verlauf zeigt Paketverlust und Ausfall getrennt.",
            "Deck prüft den SSH-Port ohne Anmeldung.",
            withProxmox && "Bei Proxmox prüft Deck den Port nur mit eingerichtetem Standard-SSH-Zugang.",
            "Wenn Ping ausfällt, kann diese Port-Prüfung als Ersatz dienen.",
            "Im Wartungsfenster bleiben Meldungen im Verlauf, ohne Push. Beispiele und Gäste ohne eigene Adresse werden ausgelassen.",
          ].filter(Boolean).join(" "))}
        </p>
        {hasMetrics && (
          <>
            <div className="flex items-center justify-between gap-4">
              <span className="text-sm text-white/80">Ungeplante Neustarts melden</span>
              <Toggle checked={reboots} onChange={setReboots} label="Ungeplante Neustarts melden" disabled={busy} />
            </div>
            <Field label="Meldestufe bei Neustart" className="max-w-xs">
              <select aria-label="Meldestufe bei Neustart" className={inputClass} value={severity}
                disabled={!reboots || busy} onChange={(e) => setSeverity(e.target.value)}>
                <option value="info">Info</option>
                <option value="warning">Warnung</option>
                <option value="critical">Kritisch</option>
              </select>
            </Field>
            <p className="text-xs text-white/40">
              Die Startzeit wird bei den regelmäßigen Laufzeit-Messungen von Linux-Servern und Gästen verglichen.
              Dafür braucht Deck einen SSH-Zugang mit eingeschaltetem Server-Zustand-Modul oder Messwerte vom Anbieter,
              etwa Proxmox. Für Neustarts innerhalb einer VM braucht Deck einen SSH-Zugang zum Gast.
              Ohne Messwerte ist keine Prüfung möglich. Die erste Messung meldet noch nichts.
              Neustarts im Wartungsfenster oder durch eine passende Deck-Aktion bleiben still.
              Nach mindestens zwei Minuten ohne weiteren Neustart kommt eine Entwarnung als Info.
              Push-Kanäle stellst du unter Meldungen ein.
            </p>
            <div className="flex items-center justify-between gap-4">
              <span className="text-sm text-white/80">Bei fehlenden Messwerten warnen</span>
              <Toggle
                checked={metricsEnabled}
                onChange={(checked) => {
                  setMetricsEnabled(checked);
                  if (!checked && !validMinutes) setMetricsMinutes(saved.metricsMinutes);
                }}
                label="Bei fehlenden Messwerten warnen"
                disabled={busy}
              />
            </div>
            <Field label="Zeit ohne Messwerte (Minuten)" className="max-w-xs">
              <input
                aria-label="Zeit ohne Messwerte (Minuten)"
                type="number" min={1} max={60} step={1}
                className={inputClass} value={metricsMinutes}
                disabled={!metricsEnabled || busy}
                onChange={(e) => setMetricsMinutes(Number(e.target.value))}
              />
            </Field>
            <p className="text-xs text-white/40">
              Bleiben Messwerte länger als diese Zeit aus, kommt die Warnung „keine Messwerte“.
              Das gilt auch, wenn der SSH-Port noch antwortet, aber die Anmeldung oder die Messung hängt.
              Sobald wieder Werte kommen, gibt es eine Entwarnung. Geprüft werden Server mit eingerichtetem
              Messwertanbieter, auch aus Modulen. Nach dem Einrichten wartet Deck zunächst diese Zeit ab.
              Ausgeschaltete Gäste und Beispielserver werden ausgelassen. Im Wartungsfenster bleiben Meldungen
              nur im Verlauf. Besteht das Problem danach noch, wird die Warnung nachgeholt.
              Die Prüfung läuft mit der regelmäßigen Messung, unabhängig vom Prüfabstand oben.
            </p>
          </>
        )}
      </div>
    </Card>
  );
}

export function ReachabilityCard() {
  const allowed = useAuthStore((s) => s.hasPermission)("settings.write");
  useAuthStore((s) => s.user);
  const settings = useQuery({
    queryKey: ["settings"],
    queryFn: () => api.get<SettingRow[]>("/settings"),
    enabled: allowed,
    retry: false,
  });

  if (!allowed) return null;
  if (settings.isError) {
    return (
      <Card title="Erreichbarkeit prüfen">
        <NoticeLine notice={{ kind: "error", text: "Die Einstellung konnte nicht geladen werden." }} />
      </Card>
    );
  }
  if (!settings.data) return null;
  return <ReachabilityForm settings={settings.data} />;
}
