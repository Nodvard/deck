/** Docker-Ereignisse eines Servers: was gestartet, beendet, abgestürzt, geholt oder verbunden wurde; nur lesen. */
import { useEffect, useState, type ReactNode } from "react";

import { LoadError, errorMessage, fetchJson } from "../../../_shared/frontend/src/loadError";
import { Badge, Button } from "../../../_shared/frontend/src/ui";

import { CARD_ITEM, CARD_LIST } from "./cardList";
import { HostSection } from "./Resources";

export interface DockerEvent {
  time: number;
  type: "container" | "image" | "network" | "volume";
  action: string;
  name: string | null;
  image?: string | null;
  stack?: string | null;
  exit_code?: number | null;
  signal?: string | null;
  health?: string | null;
  network?: string | null;
}

const HOURS: { value: number; label: string }[] = [
  { value: 1, label: "letzte Stunde" }, { value: 24, label: "letzte 24 Stunden" }, { value: 168, label: "letzte 7 Tage" },
];
const TYPES: { value: string; label: string }[] = [
  { value: "", label: "alle Arten" }, { value: "container", label: "Container" }, { value: "image", label: "Images" },
  { value: "network", label: "Netze" }, { value: "volume", label: "Volumes" },
];
const CONTAINER: Record<string, string> = {
  create: "angelegt", start: "gestartet", stop: "gestoppt", restart: "neu gestartet", destroy: "gelöscht", pause: "angehalten",
  unpause: "fortgesetzt", rename: "umbenannt", update: "Einstellungen geändert",
};
const OTHER: Record<string, string> = {
  "image:pull": "Image geholt", "image:delete": "Image gelöscht", "image:tag": "Image-Name vergeben", "image:untag": "Image-Name entfernt",
  "image:load": "Image geladen", "image:import": "Image eingelesen", "network:create": "Netz angelegt", "network:destroy": "Netz gelöscht",
  "volume:create": "Volume angelegt", "volume:destroy": "Volume gelöscht",
};
// 143 ist das normale Ende nach `docker stop` (SIGTERM), 0 ein sauberes Ende.
const CLEAN_EXIT = new Set([0, 143]);
const SIGNAL: Record<string, string> = {
  "15": "Beenden-Bitte (SIGTERM)", SIGTERM: "Beenden-Bitte (SIGTERM)", "9": "hartes Abbrechen (SIGKILL)", SIGKILL: "hartes Abbrechen (SIGKILL)",
  "2": "Unterbrechen (SIGINT)", SIGINT: "Unterbrechen (SIGINT)", "1": "Neu laden (SIGHUP)", SIGHUP: "Neu laden (SIGHUP)",
};
/** Verbinden und Trennen löst schon jeder Start und Stopp aus, deshalb nur unter der Art „Netze“. */
const AUTOMATIC = new Set(["connect", "disconnect"]);

/** Ein Ereignis als kurzer Satz; `problem` markiert, was jemand ansehen sollte. */
export function describeEvent(e: DockerEvent): { text: string; problem: boolean } {
  if (e.type === "container") {
    if (e.action === "die") {
      if (e.exit_code == null) return { text: "beendet", problem: false };
      if (e.exit_code === 143) return { text: "beendet (Exit 143, normal nach „docker stop“)", problem: false };
      if (CLEAN_EXIT.has(e.exit_code)) return { text: `beendet (Exit ${e.exit_code})`, problem: false };
      const killed = e.exit_code === 137 ? ", hart abgebrochen: er ließ sich beim Stoppen nicht beenden, oder der Speicher war voll" : "";
      return { text: `mit Fehler beendet (Exit ${e.exit_code}${killed})`, problem: true };
    }
    if (e.action === "oom") return { text: "Speicher voll: Das System hat einen Prozess im Container beendet", problem: true };
    if (e.action === "kill") return { text: `Signal geschickt: ${SIGNAL[e.signal ?? ""] ?? e.signal ?? "?"}`, problem: false };
    if (e.action === "health_status") {
      if (e.health === "unhealthy") return { text: "ungesund (Healthcheck schlägt fehl)", problem: true };
      return { text: e.health === "healthy" ? "gesund" : `Healthcheck: ${e.health ?? "?"}`, problem: false };
    }
    return { text: CONTAINER[e.action] ?? e.action, problem: false };
  }
  if (e.type === "network" && AUTOMATIC.has(e.action)) {
    const net = `„${e.network ?? "?"}“`;
    return { text: e.action === "connect" ? `mit dem Netz ${net} verbunden` : `vom Netz ${net} getrennt`, problem: false };
  }
  return { text: OTHER[`${e.type}:${e.action}`] ?? e.action, problem: false };
}

function EventList({ hostId }: { hostId: string }): JSX.Element {
  const [events, setEvents] = useState<DockerEvent[] | null>(null);
  const [oldest, setOldest] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [hours, setHours] = useState(24);
  const [type, setType] = useState("");
  const [search, setSearch] = useState("");
  const [onlyProblems, setOnlyProblems] = useState(false);
  const [reload, setReload] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    setEvents(null);
    setError(null);
    fetchJson<{ events: DockerEvent[]; oldest: number | null }>(`/ext/docker/hosts/${encodeURIComponent(hostId)}/events?hours=${hours}`,
      { signal: controller.signal })
      .then((body) => {
        if (controller.signal.aborted) return;
        setEvents(body.events ?? []);
        setOldest(body.oldest ?? null);
      })
      .catch((err: unknown) => { if (!controller.signal.aborted) setError(errorMessage(err)); });
    return () => controller.abort();
  }, [hostId, hours, reload]);

  const needle = search.trim().toLowerCase();
  const shown = (events ?? []).filter((e) => (type ? e.type === type : !(e.type === "network" && AUTOMATIC.has(e.action)))
    && (!needle || [e.name, e.image, e.stack, e.network].some((v) => v?.toLowerCase().includes(needle)))
    && (!onlyProblems || describeEvent(e).problem));
  const field = "rounded-lg border border-white/10 bg-black/25 px-2 py-1 text-sm outline-none focus:border-[var(--color-accent)]";
  // Fünf Minuten Spielraum, weil Dockers Uhr und die des Browsers nicht genau gleich gehen.
  const truncated = oldest != null && oldest > Date.now() / 1000 - hours * 3600 + 300;
  let content: ReactNode;
  if (error) content = <LoadError what="Die Ereignisse" error={error} onRetry={() => setReload((n) => n + 1)} />;
  else if (!events) content = <p className="text-sm opacity-60">Lade die Ereignisse …</p>;
  else if (oldest == null) {
    content = <p className="text-sm opacity-70">Docker kennt für diesen Zeitraum keine Ereignisse. Nach einem Neustart von Docker beginnt die Liste leer.</p>;
  } else if (shown.length === 0) content = <p className="text-sm opacity-70">Keines der Ereignisse, die Docker noch kennt, passt zu diesem Filter.</p>;
  else {
    content = (
      <ul className={CARD_LIST}>
        {shown.map((e, i) => {
          const { text, problem } = describeEvent(e);
          return (
            <li key={`${e.time}-${i}`} className={`${CARD_ITEM} flex flex-col gap-0.5 sm:flex-row sm:items-baseline sm:gap-3`} data-testid={`event-${i}`}>
              <span className="shrink-0 text-xs opacity-60 sm:w-36">{new Date(e.time * 1000).toLocaleString("de-DE")}</span>
              <span className="min-w-0 flex-1 break-words">
                <span className="font-medium">{e.name ?? "?"}</span>{" "}
                <span className={problem ? "text-amber-300" : "opacity-80"}>{text}</span>
              </span>
              {e.stack && <span className="shrink-0"><Badge>Stack {e.stack}</Badge></span>}
            </li>
          );
        })}
      </ul>
    );
  }

  return (
    <div data-testid="events">
      <p className="mb-2 text-xs opacity-60">
        Was Docker auf diesem Server zuletzt getan hat. Docker merkt sich nur die letzten paar hundert Ereignisse, die Aufrufe von
        Healthchecks zählen mit, und vergisst alle, wenn Docker selbst neu startet. Verbinden und Trennen von Netzen steht unter der
        Art „Netze“, weil das jeder Start und Stopp auslöst.
      </p>
      <div className="mb-3 flex flex-wrap items-center gap-2">
        <select aria-label="Zeitraum" value={hours} onChange={(e) => setHours(Number(e.target.value))} className={field}>
          {HOURS.map((h) => <option key={h.value} value={h.value}>{h.label}</option>)}
        </select>
        <select aria-label="Art" value={type} onChange={(e) => setType(e.target.value)} className={field}>
          {TYPES.map((t) => <option key={t.value} value={t.value}>{t.label}</option>)}
        </select>
        <input aria-label="Suche" value={search} onChange={(e) => setSearch(e.target.value)} placeholder="Name, Image oder Stack"
          className={`${field} w-full min-w-0 sm:w-auto sm:max-w-xs sm:flex-1`} />
        <label className="flex items-center gap-1.5 text-sm">
          <input type="checkbox" checked={onlyProblems} onChange={(e) => setOnlyProblems(e.target.checked)} />
          nur Probleme
        </label>
        <Button small onClick={() => setReload((n) => n + 1)}>Neu laden</Button>
      </div>
      {truncated && (
        <p className="mb-2 text-xs text-amber-300">
          Docker erinnert sich nur bis {new Date(oldest! * 1000).toLocaleString("de-DE")}. Ältere Ereignisse hat es schon vergessen.
        </p>
      )}
      {content}
    </div>
  );
}

export function EventsSection({ hostId, onHost, empty }: { hostId: string | null; onHost: (id: string) => void; empty: ReactNode }): JSX.Element {
  return (
    <HostSection hostId={hostId} onHost={onHost} empty={empty}>
      {(id) => <EventList key={id} hostId={id} />}
    </HostSection>
  );
}
