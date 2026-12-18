import type { OsUpdateState as State } from "../lib/overview";

const RESULT = new Map([
  ["success", "Erfolgreich"],
  ["failed", "Fehlgeschlagen"],
  ["cancelled", "Abgebrochen"],
  ["rolled_back", "Vorherige Version wiederhergestellt"],
  ["rollback_failed", "Rückweg fehlgeschlagen"],
]);

function attemptResult(attempt: NonNullable<State["last_update_attempt"]>): string {
  const result = RESULT.get(attempt.result) ?? attempt.result;
  if (!attempt.version) return result;
  if (attempt.result === "rolled_back" || attempt.result === "rollback_failed") return `${result} (Ziel ${attempt.version})`;
  return `${result} auf ${attempt.version}`;
}

function attemptText(attempt: State["last_update_attempt"]): string {
  if (!attempt) return "Noch kein Update-Versuch gemeldet";
  return `${new Intl.DateTimeFormat("de-DE", { dateStyle: "medium", timeStyle: "short" }).format(new Date(attempt.at))}: ${attemptResult(attempt)}${attempt.message ? `, ${attempt.message}` : ""}`;
}

export function OsUpdateState({ state, compact = false }: { state: State; compact?: boolean }) {
  const available = state.available_update?.version;
  const attempt = state.last_update_attempt;
  if (compact) {
    return (
      <span data-testid="os-update-compact">
        <span className={available ? "text-amber-300" : "text-white/45"}>
          Nodvard OS {state.current_version}{available ? ` · Update ${available} verfügbar` : ""}
        </span>
        {attempt && <span className="block text-white/55">Letzter Update-Versuch: {attemptResult(attempt)}</span>}
      </span>
    );
  }
  return (
    <section className="panel p-4" aria-labelledby="os-update-title">
      <h2 id="os-update-title" className="text-sm font-medium">Nodvard OS</h2>
      <dl className="mt-3 grid gap-3 text-sm sm:grid-cols-3">
        <div><dt className="text-xs text-white/45">Aktuelle Version</dt><dd className="mt-0.5">{state.current_version}</dd></div>
        <div><dt className="text-xs text-white/45">Verfügbares Update</dt><dd className={`mt-0.5 ${available ? "text-amber-300" : ""}`}>{available ?? "Keines gemeldet"}</dd></div>
        <div><dt className="text-xs text-white/45">Letzter Update-Versuch</dt><dd className="mt-0.5">{attemptText(attempt)}</dd></div>
      </dl>
    </section>
  );
}
