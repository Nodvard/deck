import { productText } from "./product";
/**
 * Image-Updates einspielen: der Knopf in der Spalte „Image-Update“ und die Übersicht davor (`GET .../image-update/plan`,
 * nur lesend). Erst „Jetzt einspielen“ legt die Gate-Aktion `container.image_update` an (`POST .../image-update`); wer
 * `actions.approve:<risk>` hat, gibt selbst frei. Die Übersicht ersetzt den Dialog, der den Befehl nicht zeigen könnte.
 */
import { useEffect, useState } from "react";

import { describeActionOutcome, runAction, settleAction, waitForAction, type OutcomeTone } from "../../../_shared/frontend/src/actions";
import { authedFetch, errorFromBody, errorText } from "../../../_shared/frontend/src/api";
import { useUnmountSignal } from "../../../_shared/frontend/src/lifecycle";
import { deck } from "../../../_shared/frontend/src/deck";

/** Was die Prüfung über die Einspielbarkeit weiß (nur aus Etiketten; endgültig entscheidet die Übersicht). */
export interface ImageApply {
  mode: "compose" | "none";
  kind?: string;
  why?: string | null;
  project?: string;
  service?: string;
}

export type ApplyPhase = "start" | "pull" | "up" | "verify" | "rollback";
export interface ApplyingState {
  phase: ApplyPhase;
  started_at: string;
  run_id: string;
}
export interface AppliedState {
  ok: boolean;
  summary: string;
  finished_at: string;
}

export interface UpdatePlan {
  ok: true;
  plan_id: string;
  host_id: string;
  container: string;
  image: string;
  current_short: string;
  remote_short: string;
  registry_at: string | null;
  stale: boolean;
  project: string;
  service: string;
  affected: string[];
  command: string;
  rollback: string;
  risk: "low" | "medium" | "high";
  warnings: string[];
  /** Startet die neue Version nicht sauber, geht es automatisch zurück (fehlt bei älteren Servern). */
  auto_rollback?: boolean;
}
type PlanReply = UpdatePlan | { ok: false; kind: string; reason: string };

export const PHASE_TEXT: Record<ApplyPhase, string> = {
  start: "startet …",
  pull: "lädt Image …",
  up: "erstellt Container neu …",
  verify: "prüft Start …",
  rollback: "neue Version startet nicht – zurück zur alten …",
};
const DOWNTIME_TEXT = "Der Container wird neu erstellt und ist dabei kurz nicht erreichbar (meist unter einer Minute; das Herunterladen vorher kann dauern).";
const COMPOSE_STATUS_TIMEOUT_MS = 60_000;
const COMPOSE_STATUS_HINT = "Die Installation ist noch nicht abgeschlossen. Den aktuellen Stand findest du unter „Aktionen“. Lade die Übersicht danach neu, statt erneut zu installieren.";

function timeOf(iso: string): string {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? "" : d.toLocaleTimeString("de-DE", { hour: "2-digit", minute: "2-digit" });
}

const BUTTON = "px-2 py-1 text-xs border border-white/10 bg-white/[0.06] hover:bg-white/[0.12] rounded-lg transition disabled:opacity-40";

/** Unter dem Badge: "Einspielen", der Grund, warum es nicht geht, oder der Stand eines laufenden/beendeten Updates. */
export function ImageUpdateAction({
  entryId, offer, apply, applying, applied, open, onToggle,
}: {
  entryId: string;
  /** Darf hier überhaupt angeboten werden (verwaltbar, läuft, nicht Nodvard Deck selbst, Status „Update“, hosts.execute). */
  offer: boolean;
  apply?: ImageApply;
  applying?: ApplyingState;
  applied?: AppliedState;
  open: boolean;
  onToggle: () => void;
}): JSX.Element | null {
  const parts: JSX.Element[] = [];
  if (applying) {
    parts.push(<span key="run" className="block text-amber-300" role="status">Update läuft – {PHASE_TEXT[applying.phase] ?? PHASE_TEXT.start}</span>);
  } else {
    if (applied) {
      const at = timeOf(applied.finished_at);
      parts.push(
        applied.ok
          ? <span key="done" className="block text-emerald-300" title={applied.summary}>✓ eingespielt {at}</span>
          : <span key="failed" className="block text-red-300" title={applied.summary}>Update fehlgeschlagen {at}</span>,
      );
    }
    if (offer && apply?.mode === "none") {
      parts.push(<span key="why" className="mt-0.5 block max-w-[15rem] whitespace-normal break-words text-[11px] opacity-60" title={apply.why ?? undefined}>{apply.why}</span>);
    } else if (offer) {
      parts.push(
        <button key="btn" type="button" aria-expanded={open} onClick={onToggle}
          title="Neues Image laden und Container neu erstellen – vorher kommt eine Übersicht"
          className={`mt-1 ${BUTTON} ${open ? "bg-white/20" : ""}`}>
          Einspielen
        </button>,
      );
    }
  }
  if (parts.length === 0) return null;
  return <div className="mt-1" data-testid={`image-action-${entryId}`}>{parts}</div>;
}

type Run =
  | { state: "idle" }
  | { state: "posting" }
  | { state: "proposed" }
  | { state: "done"; tone: OutcomeTone; text: string; output: string | null }
  | { state: "error"; message: string; conflict: boolean };

const OUTCOME_CLASS: Record<OutcomeTone, string> = {
  success: "text-emerald-300",
  error: "text-red-300",
  pending: "text-amber-300",
  neutral: "opacity-70",
};

/** Die Übersicht vor dem Einspielen und, nach dem Klick, der Verlauf bis zum Ergebnis. */
export function UpdatePanel({
  hostId, container, applying, onStarted, onFinished, onClose,
}: {
  hostId: string;
  container: string;
  applying?: ApplyingState;
  /** Der Vorschlag ist angelegt bzw. freigegeben: den Stand der Image-Updates sofort neu laden, damit
   * „Update läuft“ erscheint und der Knopf in der Zeile verschwindet (nicht erst nach dem nächsten Takt). */
  onStarted: () => void;
  /** Nach einem Ergebnis (Erfolg oder Fehler): Seite und Image-Stand neu laden. */
  onFinished: () => void;
  onClose: () => void;
}): JSX.Element {
  const unmountSignal = useUnmountSignal();
  const [plan, setPlan] = useState<PlanReply | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [run, setRun] = useState<Run>({ state: "idle" });
  const [reload, setReload] = useState(0);
  const [installing, setInstalling] = useState(false);
  // Die Abfrage endete vor dem Ergebnis: bis die Übersicht neu geladen ist, kein zweiter Vorschlag.
  const [installOpen, setInstallOpen] = useState(false);
  const [installResult, setInstallResult] = useState<{ text: string; ok: boolean } | null>(null);
  // Solange die Freigabe/der Start noch wartet (bis zu 20 s), weiter nachfragen.
  useEffect(() => {
    if (run.state !== "posting") return;
    const interval = setInterval(onStarted, 2000);
    return () => clearInterval(interval);
  }, [run.state, onStarted]);
  const base = `/ext/docker/containers/${hostId}/${encodeURIComponent(container)}/image-update`;

  useEffect(() => {
    let cancelled = false;
    setPlan(null);
    setError(null);
    setRun({ state: "idle" });
    setInstallResult(null);
    setInstallOpen(false);
    authedFetch(`${base}/plan`)
      .then(async (res) => {
        if (!res.ok) throw new Error(await errorText(res));
        return res.json() as Promise<PlanReply>;
      })
      .then((body) => { if (!cancelled) setPlan(body); })
      .catch((err: unknown) => { if (!cancelled) setError(err instanceof Error ? err.message : String(err)); });
    return () => { cancelled = true; };
  }, [base, reload]);

  async function installCompose() {
    const signal = unmountSignal();
    const polling = new AbortController();
    const abortPolling = () => polling.abort();
    const stillOpen = () => {
      setInstallOpen(true);
      setInstallResult({ ok: false, text: COMPOSE_STATUS_HINT });
    };
    let timeout: ReturnType<typeof setTimeout> | undefined;
    setInstalling(true);
    try {
      const confirmed = await deck().confirmDialog(
        "Compose v2 über den Paketmanager aus den Paketquellen deines Servers installieren?",
        { title: "Compose installieren", confirmLabel: "Installieren", danger: true },
      );
      if (!confirmed || signal.aborted) return;
      setInstallResult(null);
      const result = await runAction(`/ext/docker/hosts/${hostId}/compose-install`,
        { method: "POST", signal }, { risk: "high", signal, poll: false });
      if (signal.aborted) return;
      signal.addEventListener("abort", abortPolling, { once: true });
      timeout = setTimeout(abortPolling, COMPOSE_STATUS_TIMEOUT_MS);
      let action = result.action;
      let outcome = describeActionOutcome(action);
      const id = action.id ?? action.action_id;
      while (id && outcome.tone === "pending" && !polling.signal.aborted) {
        setInstallResult({ ok: false, text: outcome.text });
        // Ein Poll pro Runde, damit auch der Wechsel von vorgeschlagen zu laufend sichtbar wird.
        action = await waitForAction(id, action, { signal: polling.signal, maxMs: 0 });
        outcome = describeActionOutcome(action);
      }
      if (signal.aborted) return;
      if (outcome.tone === "pending") {
        stillOpen();
        return;
      }
      const ok = action.status === "succeeded";
      setInstallResult({ ok, text: ok ? "Compose ist installiert. Du kannst das Update erneut starten." : outcome.text });
      if (ok) onFinished();
    } catch (err) {
      if (signal.aborted) return;
      if (err instanceof DOMException && err.name === "AbortError") {
        if (polling.signal.aborted) stillOpen();
        return;
      }
      setInstallResult({ ok: false, text: err instanceof Error ? err.message : String(err) });
    } finally {
      clearTimeout(timeout);
      signal.removeEventListener("abort", abortPolling);
      if (!signal.aborted) setInstalling(false);
    }
  }

  async function start(p: UpdatePlan) {
    setRun({ state: "posting" });
    try {
      const res = await authedFetch(base, { method: "POST", body: JSON.stringify({ plan_id: p.plan_id }), signal: unmountSignal() });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) {
        setRun({ state: "error", message: errorFromBody(body, res.status), conflict: res.status === 409 });
        return;
      }
      onStarted();
      const outcome = await settleAction(body, { risk: p.risk, signal: unmountSignal(), onApproved: onStarted });
      const status = outcome.action.status;
      if (!outcome.approved && status === "proposed") {
        setRun({ state: "proposed" });
        return;
      }
      if (status === "succeeded") {
        const output = outcome.action.result?.output ?? null;
        setRun({ state: "done", tone: "success", text: `Fertig: ${(output ?? "").split("\n")[0] || "eingespielt"}`, output });
      } else if (status === "failed") {
        setRun({ state: "done", tone: "error", text: `Fehlgeschlagen: ${outcome.action.result?.error ?? "unbekannter Fehler"}`, output: outcome.action.result?.output ?? null });
      } else {
        setRun({ state: "done", tone: outcome.tone, text: outcome.text, output: null });
      }
      onFinished();
    } catch (err) {
      if (err instanceof DOMException && err.name === "AbortError") return;
      setRun({ state: "error", message: err instanceof Error ? err.message : String(err), conflict: false });
    }
  }

  return (
    <div className="sticky left-0 max-w-[calc(100vw-3rem)] text-xs sm:max-w-none" data-testid={`update-panel-${hostId}:${container}`}>
      {error && <p className="text-red-400">Übersicht nicht abrufbar: {error}</p>}
      {!plan && !error && <p className="opacity-60">Lade Übersicht …</p>}
      {plan && !plan.ok && (
        <div>
          <p className="opacity-90">{plan.reason}</p>
          <button type="button" onClick={onClose} className={`mt-2 ${BUTTON}`}>Schließen</button>
          {plan.kind === "compose_missing" && deck().hasPermission("hosts.execute") && !installResult?.ok && (
            <button type="button" disabled={installing || installOpen} onClick={() => void installCompose()} className={`ml-2 mt-2 ${BUTTON}`}>
              {installOpen ? "Bereits vorgeschlagen" : installing ? "Installiert …" : "Compose installieren"}
            </button>
          )}
          {installOpen && (
            <button type="button" onClick={() => setReload((n) => n + 1)} className={`ml-2 mt-2 ${BUTTON}`}>Neu laden</button>
          )}
          {installResult && <p role="status" className="mt-2">{installResult.text}</p>}
          {installResult?.ok && (
            <button type="button" onClick={() => setReload((n) => n + 1)} className={`ml-2 mt-2 ${BUTTON}`}>Update erneut starten</button>
          )}
        </div>
      )}
      {plan?.ok && (
        <div className="flex flex-col gap-2">
          <p className="text-sm font-medium">Update für „{plan.container}“ einspielen</p>
          <dl className="grid gap-x-6 gap-y-1 opacity-85 sm:grid-cols-2">
            <div><dt className="opacity-60">Image</dt><dd className="break-words">{plan.image}</dd></div>
            <div>
              <dt className="opacity-60">Version</dt>
              <dd>
                Image-ID {plan.current_short} · neue Version bei der Registry (Prüfsumme {plan.remote_short || "?"})
                {plan.registry_at ? `, Stand ${new Date(plan.registry_at).toLocaleString("de-DE")}` : ""}
              </dd>
            </div>
            <div><dt className="opacity-60">Compose</dt><dd className="break-words">{plan.project}/{plan.service}</dd></div>
            {plan.affected.length > 1 && <div><dt className="opacity-60">Betrifft</dt><dd className="break-words">{plan.affected.join(", ")}</dd></div>}
          </dl>
          <div className="rounded border border-amber-500/40 bg-amber-500/10 p-2 text-amber-200">
            <p>{DOWNTIME_TEXT}</p>
            {plan.auto_rollback && (
              <p className="mt-1">
                Stürzt die neue Version beim Start ab oder lässt sich der Container nicht erstellen, geht {productText("Nodvard Deck")} in der
                Regel automatisch auf die alte zurück.
              </p>
            )}
            {plan.warnings.length > 0 && (
              <ul className="mt-1 list-disc space-y-0.5 pl-4">
                {plan.warnings.map((w) => <li key={w} className={w.startsWith("Datenbank") ? "font-medium text-red-300" : undefined}>{w}</li>)}
              </ul>
            )}
          </div>
          <details open>
            <summary className="cursor-pointer opacity-70">Befehl auf dem Server</summary>
            <pre className="mt-1 max-h-48 overflow-auto whitespace-pre-wrap break-all rounded bg-black/60 p-2 font-mono text-[11px]">{plan.command}</pre>
          </details>
          <details>
            <summary className="cursor-pointer opacity-70">Zurück zur alten Version</summary>
            <pre className="mt-1 max-h-48 overflow-auto whitespace-pre-wrap break-all rounded bg-black/60 p-2 font-mono text-[11px]">{plan.rollback}</pre>
          </details>

          {run.state === "idle" && (
            <div className="flex flex-col gap-2 sm:flex-row sm:items-center">
              {deck().hasPermission(`actions.approve:${plan.risk}`) ? (
                <button type="button" onClick={() => void start(plan)}
                  className={`rounded px-3 py-1.5 text-xs font-medium ${plan.risk === "high" ? "bg-red-500/80 hover:bg-red-500" : "bg-[var(--color-accent)] hover:opacity-90"}`}>
                  Jetzt einspielen
                </button>
              ) : (
                <>
                  <button type="button" onClick={() => void start(plan)} className={BUTTON}>Vorschlagen</button>
                  <span className="opacity-70">Ein Admin muss unter „Aktionen“ freigeben.</span>
                </>
              )}
              <button type="button" onClick={onClose} className={BUTTON}>Abbrechen</button>
            </div>
          )}
          {run.state === "posting" && (
            <p className="text-amber-300" role="status">Läuft … {applying ? PHASE_TEXT[applying.phase] : "wird gestartet …"}</p>
          )}
          {run.state === "proposed" && (
            <p role="status">Vorgeschlagen – Freigabe durch einen Admin nötig, siehe „Aktionen“.</p>
          )}
          {run.state === "done" && (
            <div role="status">
              <p className={OUTCOME_CLASS[run.tone]}>{run.text}</p>
              {run.output && (
                run.tone === "success" ? (
                  <details className="mt-1">
                    <summary className="cursor-pointer opacity-70">Protokoll und Rückweg</summary>
                    <pre className="mt-1 max-h-48 overflow-auto whitespace-pre-wrap break-all rounded bg-black/60 p-2 font-mono text-[11px]">{run.output}</pre>
                  </details>
                ) : (
                  <pre className="mt-1 max-h-48 overflow-auto whitespace-pre-wrap break-all rounded bg-black/60 p-2 font-mono text-[11px]">{run.output}</pre>
                )
              )}
            </div>
          )}
          {run.state === "error" && (
            <div role="alert">
              <p className="text-red-300">{run.message}</p>
              {run.conflict && <button type="button" onClick={() => setReload((n) => n + 1)} className={`mt-2 ${BUTTON}`}>Neu laden</button>}
            </div>
          )}
          {(run.state === "proposed" || run.state === "done" || run.state === "error") && (
            <div><button type="button" onClick={onClose} className={BUTTON}>Schließen</button></div>
          )}
        </div>
      )}
    </div>
  );
}
