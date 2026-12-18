/** Metrik-Verlauf aus /hosts/{id}/metrics/history; nur Diagramme mit Messwerten des Servers werden angezeigt. */
import { useQuery } from "@tanstack/react-query";
import { useState } from "react";

import { type ChartSeries, TimeSeriesChart } from "../components/TimeSeriesChart";
import { api } from "../lib/api";
import { findExtension } from "../lib/extensionNames";
import { useExtensions } from "../lib/firstSteps";
import { loginUnproven, neverAnswered } from "../lib/hosts";
import { formatBytes, hostHealthOf, type HostOut } from "../lib/overview";

interface HistoryOut {
  range: string;
  source: "provider" | "lattice";
  step_s: number;
  timestamps: number[];
  series: Record<string, (number | null)[]>;
  max: Record<string, (number | null)[]>;
  ping_available_latest?: number | null;
  ping_error_latest?: keyof typeof PING_ERRORS | null;
  unavailable_sources?: HistoryOut["source"][];
  includes_provider_history?: boolean;
}

const PING_ERRORS = {
  unresolved: "Die Adresse für die Ping-Prüfung konnte nicht aufgelöst werden.",
  timeout: "Die Ping-Prüfung hat zu lange gedauert.",
};

const HISTORY_SOURCE_ERRORS = {
  provider: "Der Verlauf vom Anbieter ist nicht abrufbar.",
  "lattice": "Der Verlauf der eigenen Messungen ist nicht abrufbar.",
};

const RANGES = [
  { value: "1h", label: "1 Std.", seconds: 3600 },
  { value: "6h", label: "6 Std.", seconds: 6 * 3600 },
  { value: "24h", label: "24 Std.", seconds: 86400 },
  { value: "7d", label: "7 Tage", seconds: 7 * 86400 },
  { value: "30d", label: "30 Tage", seconds: 30 * 86400 },
];

// Kategoriale Farben für dunkle Flächen (validierte Reihenfolge: Blau, Orange, Türkis).
const C1 = "#3987e5";
const C2 = "#d95926";
const C3 = "#199e70";

const pct = (v: number) => `${v.toFixed(v < 10 ? 1 : 0)} %`;
const rate = (v: number) => (v < 1024 ? `${Math.round(v)} B/s` : `${formatBytes(v)}/s`);
const bytes = (v: number) => (v <= 0 ? "0" : formatBytes(v));
const load = (v: number) => v.toFixed(2);
const temp = (v: number) => `${v.toFixed(1)} °C`;

interface Panel {
  title: string;
  keys: { key: string; label: string; color: string }[];
  format: (v: number) => string;
  yMaxKey?: string;
  yMax?: number;
}

const PANELS: Panel[] = [
  { title: "Paketverlust (Ping)", keys: [{ key: "ping_loss_percent", label: "verlorene Pakete", color: C2 }], format: pct, yMax: 100 },
  { title: "Ausfall", keys: [{ key: "ping_down_percent", label: "Ping ausgefallen", color: C2 }, { key: "port_down_percent", label: "Port ausgefallen", color: C1 }], format: pct, yMax: 100 },
  { title: "CPU", keys: [{ key: "cpu_percent", label: "Auslastung", color: C1 }, { key: "cpu_iowait_percent", label: "Warten auf I/O", color: C2 }], format: pct, yMax: 100 },
  { title: "Arbeitsspeicher", keys: [{ key: "mem_used_bytes", label: "belegt", color: C1 }], format: bytes, yMaxKey: "mem_total_bytes" },
  { title: "Auslagerung (Swap)", keys: [{ key: "swap_used_bytes", label: "belegt", color: C2 }], format: bytes, yMaxKey: "swap_total_bytes" },
  { title: "Last", keys: [{ key: "load_1", label: "1 min", color: C1 }, { key: "load_5", label: "5 min", color: C2 }, { key: "load_15", label: "15 min", color: C3 }], format: load },
  { title: "Netzwerk", keys: [{ key: "net_in_bps", label: "empfangen", color: C1 }, { key: "net_out_bps", label: "gesendet", color: C2 }], format: rate },
  { title: "Datenträger", keys: [{ key: "disk_read_bps", label: "lesen", color: C1 }, { key: "disk_write_bps", label: "schreiben", color: C2 }], format: rate },
  { title: "Datenträger aktiv", keys: [{ key: "disk_busy_percent", label: "aktive Zeit", color: C1 }], format: pct, yMax: 100 },
  { title: "Temperatur", keys: [{ key: "temp_c", label: "höchster Sensor", color: C2 }], format: temp },
  { title: "Systemplatte", keys: [{ key: "root_used_bytes", label: "belegt", color: C1 }], format: bytes, yMaxKey: "root_total_bytes" },
];

function lastValue(values: (number | null)[] | undefined): number | undefined {
  if (!values) return undefined;
  for (let i = values.length - 1; i >= 0; i--) if (values[i] !== null) return values[i] as number;
  return undefined;
}

type HistoryHost = Pick<HostOut, "status" | "last_seen_at"> & Partial<Pick<HostOut, "login_ok_at" | "credential" | "provider_ext_id" | "power_state" | "gone_since">>;

/** Was statt der Kurven steht, solange es keine Messwerte gibt. Ohne Angaben zum Server: der allgemeine Satz. */
function EmptyHistory({ source, host, canCheck }: { source: HistoryOut["source"]; host?: HistoryHost; canCheck: boolean }) {
  const health = host ? hostHealthOf(host) : "online";
  if (host && health !== "online" && source !== "provider") {
    // Der Server hat (noch) nicht geantwortet: „in ein paar Minuten“ wäre falsch, es wird so nichts kommen.
    const never = neverAnswered(host);
    return (
      <p className="text-sm text-white/60" data-testid="history-no-connection">
        {never
          ? canCheck ? "Noch keine Verbindung, prüfe zuerst den Zugang." : "Noch keine Verbindung zu diesem Server. Sobald er antwortet, erscheinen hier die Kurven."
          : "Noch keine Messwerte, und der Server antwortet gerade nicht. Sobald er wieder da ist, erscheinen hier die Kurven."}
        {never && canCheck && (
          <>
            {" "}
            <a href="#zugang" className="underline underline-offset-2 hover:text-white">Zum Zugang</a>
          </>
        )}
      </p>
    );
  }
  if (host && source !== "provider" && loginUnproven(host)) {
    // Der SSH-Port antwortet, angemeldet hat sich Nodvard Deck aber nie: so kommen keine Kurven.
    return (
      <p className="text-sm text-white/60" data-testid="history-login-unproven">
        Noch keine Messwerte. Der Server antwortet, aber die Anmeldung ist noch nicht bestätigt, prüfe zuerst den Zugang.
        {canCheck && (
          <>
            {" "}
            <a href="#zugang" className="underline underline-offset-2 hover:text-white">Zum Zugang</a>
          </>
        )}
      </p>
    );
  }
  return (
    <p className="text-sm text-white/50">
      Noch keine Messwerte. {source === "lattice" ? "Nodvard Deck misst diesen Server alle 30 Sekunden, in ein paar Minuten erscheinen die ersten Kurven." : ""}
    </p>
  );
}

export function HostHistory({ hostId, host, canCheck = false }: {
  hostId: string;
  /** Zustand des Servers: ohne Antwort steht statt „in ein paar Minuten“ ein klarer Hinweis. */
  host?: HistoryHost;
  /** Darf die Person die Verbindung prüfen (Zugangs-Karte vorhanden)? Dann führt der Hinweis dorthin. */
  canCheck?: boolean;
}): JSX.Element | null {
  const [range, setRange] = useState("1h");
  const selected = RANGES.find((r) => r.value === range) ?? RANGES[0];
  const { data, isLoading, error } = useQuery({
    queryKey: ["hosts", hostId, "history", range],
    queryFn: () => api.get<HistoryOut>(`/hosts/${hostId}/metrics/history?range=${range}&include_partial=true`),
    refetchInterval: range === "1h" ? 30_000 : 120_000,
    retry: false,
  });

  // Bei Verlauf vom Anbieter steht dessen Name da (das Modul, das den Server eingelesen hat), nicht fest „Proxmox“.
  const providerId = data?.source === "provider" || data?.includes_provider_history ? host?.provider_ext_id ?? null : null;
  const { data: extensions } = useExtensions(Boolean(providerId));
  const providerName = providerId ? findExtension(extensions, providerId)?.name : undefined;
  let sourceLabel = "Eigene Messung";
  if (data?.source === "provider") sourceLabel = providerName ?? "eingelesen";
  if (data?.includes_provider_history) sourceLabel += ` und ${providerName ?? "eingelesene Werte"}`;

  if (error && (error as { status?: number }).status === 404) return null; // kein Anbieter für diesen Host

  const panels = data
    ? [...PANELS, ...Object.keys(data.series).filter((key) => key.startsWith("fs_used_percent:/")).sort().map((key): Panel => ({
        title: `Dateisystem ${key.slice("fs_used_percent:".length)}`,
        keys: [{ key, label: "belegt", color: C1 }], format: pct, yMax: 100,
      }))].map((panel) => {
        const series: ChartSeries[] = panel.keys
          .filter((k) => data.series[k.key]?.some((v) => v !== null))
          .map((k) => ({ ...k, values: data.series[k.key] }));
        const yMax = panel.yMax ?? (panel.yMaxKey ? lastValue(data.series[panel.yMaxKey]) : undefined);
        return { panel, series, yMax };
      }).filter((p) => p.series.length > 0)
    : [];

  return (
    <section className="mt-6" data-testid="host-history">
      <div className="mb-3 flex flex-wrap items-center gap-3">
        <h2 className="text-sm font-semibold">Verlauf</h2>
        <div className="flex overflow-hidden rounded-lg border border-white/10" role="group" aria-label="Zeitraum">
          {RANGES.map((r) => (
            <button
              key={r.value}
              type="button"
              aria-pressed={r.value === range}
              onClick={() => setRange(r.value)}
              className={`px-2.5 py-1 text-xs ${r.value === range ? "bg-white/15 text-white" : "text-white/60 hover:bg-white/5"}`}
            >
              {r.label}
            </button>
          ))}
        </div>
        {data && (
          <span className="text-[11px] text-white/40">
            Quelle: {sourceLabel} · Auflösung {data.step_s < 120 ? `${data.step_s} s` : `${Math.round(data.step_s / 60)} min`}
          </span>
        )}
      </div>
      {isLoading && <p className="text-sm text-white/50">Lade Verlauf …</p>}
      {error && (error as { status?: number }).status !== 404 && <p className="text-sm text-red-400">Verlauf nicht abrufbar: {(error as Error).message}</p>}
      {data?.unavailable_sources?.map((source) => (
        <p key={source} role="status" className="mb-3 text-sm text-red-400">{HISTORY_SOURCE_ERRORS[source]}</p>
      ))}
      {data && panels.length === 0 && <EmptyHistory source={data.source} host={host} canCheck={canCheck} />}
      {data?.ping_available_latest === 0 && (
        <p className="mb-3 text-xs text-white/60">
          {data.ping_error_latest ? PING_ERRORS[data.ping_error_latest] : "Ping ist hier nicht möglich oder wurde blockiert."}
          {" Paketverlust kann dabei nicht gemessen werden."}
        </p>
      )}
      {data?.ping_available_latest === -1 && (
        <p className="mb-3 text-xs text-white/60">Ping ist ausgeschaltet.</p>
      )}
      {data?.series.ping_loss_percent && (
        <p className="mb-3 text-xs text-white/60">100 % Ausfall bedeutet, dass keine Antwort kam. Paketverlust zeigt den Anteil fehlender Ping-Antworten.</p>
      )}
      {panels.some(({ panel }) => panel.title.startsWith("Dateisystem ")) && (
        <p className="mb-3 text-xs text-white/60">Die Belegung der wichtigen Dateisysteme wird regelmäßig gespeichert. Wähle „7 Tage“ für den Wochenverlauf. Fehlende Messungen bleiben als Lücken sichtbar.</p>
      )}
      <div className="grid grid-cols-1 gap-3 xl:grid-cols-2">
        {panels.map(({ panel, series, yMax }) => (
          <TimeSeriesChart
            key={panel.title}
            title={panel.title}
            timestamps={data!.timestamps}
            series={series}
            format={panel.format}
            yMax={yMax}
            rangeSeconds={selected.seconds}
          />
        ))}
      </div>
    </section>
  );
}
