/** Laufende Aktionen nach einer 202-Antwort über /actions/{id} abfragen, bis das Ergebnis vorliegt. */
import { ApiError, apiFetch } from "./api";

/** Abstand zwischen zwei Nachfragen. */
export const ACTION_POLL_INTERVAL_MS = 3000;
/** So lange wird höchstens nachgefragt (ein Update darf bis zu 45 min dauern). */
export const ACTION_POLL_MAX_MS = 60 * 60 * 1000;
/** Höchstdauer einer Statusabfrage oder Freigabe samt Antwortkörper. */
export const ACTION_REQUEST_TIMEOUT_MS = 30_000;
/** Die Aktionsliste darf länger brauchen als eine Einzelabfrage. */
const ACTION_LIST_TIMEOUT_MS = 60_000;
/** Bei erreichbarem Server so lange auf die Freigabe eines offenen Vorschlags warten. */
const APPROVAL_POLL_MAX_MS = 30_000;

export const RUNNING_IN_BACKGROUND_TEXT = "Läuft im Hintergrund, das Ergebnis erscheint hier und unter „Aktionen“.";
export const GAVE_UP_WAITING_TEXT = "Läuft seit über einer Stunde, das Ergebnis steht später unter „Aktionen“.";

/** Status, in denen eine Aktion noch nicht fertig ist. */
export function isActionRunning(status: string | null | undefined): boolean {
  return status === "approved" || status === "executing";
}

/** Die Frist kann schon abgelaufen sein, bevor das Backend den Status ändert. */
export function isOverdue(action: { status?: string | null; expires_at?: string | null }, nowMs: number): boolean {
  return action.status === "proposed" && !!action.expires_at && Date.parse(action.expires_at) <= nowMs;
}

/** Nach ACTION_POLL_MAX_MS immer noch nicht fertig. */
export class ActionWaitTimeout extends Error {
  constructor() {
    super(GAVE_UP_WAITING_TEXT);
    this.name = "ActionWaitTimeout";
  }
}

export function isAbortError(err: unknown): boolean {
  return err instanceof DOMException && err.name === "AbortError";
}

function abortError(): DOMException {
  return new DOMException("Abgebrochen", "AbortError");
}

/** Wirft einen AbortError, wenn `signal` schon abgebrochen ist (Seite verlassen). */
export function throwIfAborted(signal?: AbortSignal): void {
  if (signal?.aborted) throw abortError();
}

async function actionRequest<T>(
  path: string,
  method: "GET" | "POST",
  timeoutMs: number,
  { signal, isCurrentSession }: { signal?: AbortSignal; isCurrentSession?: () => boolean } = {},
): Promise<T> {
  throwIfAborted(signal);
  const request = new AbortController();
  const stop = () => request.abort();
  const timer = setTimeout(stop, timeoutMs);
  signal?.addEventListener("abort", stop, { once: true });
  const stopped = new Promise<never>((_, reject) => {
    request.signal.addEventListener("abort", () => reject(abortError()), { once: true });
  });
  try {
    return await Promise.race([apiFetch<T>(path, { method, signal: request.signal, isCurrentSession }), stopped]);
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener("abort", stop);
  }
}

export async function approveAction<T>(actionId: string, isCurrentSession: () => boolean, background = false): Promise<T> {
  const path = `/actions/${encodeURIComponent(actionId)}/approve${background ? "?wait=0" : ""}`;
  try {
    return await actionRequest<T>(path, "POST", ACTION_REQUEST_TIMEOUT_MS, { isCurrentSession });
  } catch (err) {
    if (isAbortError(err)) throw new ApiError(504, "Keine rechtzeitige Antwort auf die Freigabe.");
    throw err;
  }
}

export async function loadActions<T>(path: string, signal: AbortSignal): Promise<T> {
  try {
    return await actionRequest<T>(path, "GET", ACTION_LIST_TIMEOUT_MS, { signal });
  } catch (err) {
    if (!signal.aborted && isAbortError(err)) throw new ApiError(504, "Keine rechtzeitige Antwort beim Laden der Aktionen.");
    throw err;
  }
}

function sleep(ms: number, signal?: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(abortError());
      return;
    }
    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", onAbort);
      resolve();
    }, ms);
    function onAbort() {
      clearTimeout(timer);
      reject(abortError());
    }
    signal?.addEventListener("abort", onAbort, { once: true });
  });
}

export interface WaitOptions {
  /** Beim Verlassen der Seite abbrechen (wirft dann einen AbortError). */
  signal?: AbortSignal;
  intervalMs?: number;
  maxMs?: number;
  startImmediately?: boolean;
  /** „approval“ wartet auf eine Entscheidung des Servers, „status“ liefert die erste erfolgreiche Antwort. */
  phase?: "approval" | "execution" | "status";
}

/**
 * Fragt `GET /actions/{id}` bis zum Ende der gewählten Phase ab. Kurze Aussetzer (Neustart des Dashboards, WLAN weg,
 * 5xx) zählen nicht als Ergebnis. Wirft `ActionWaitTimeout` nach `maxMs` und einen AbortError bei `signal`.
 */
export async function waitForAction<T extends { status?: string | null; expires_at?: string | null }>(
  actionId: string,
  { signal, intervalMs = ACTION_POLL_INTERVAL_MS, maxMs = ACTION_POLL_MAX_MS, startImmediately = false, phase = "execution" }: WaitOptions = {},
): Promise<T> {
  const deadline = Date.now() + maxMs;
  let proposedSince: number | undefined;
  if (phase === "execution" && !startImmediately) await sleep(intervalMs, signal);
  else throwIfAborted(signal);
  for (;;) {
    // Beim Statusabgleich begrenzt die Frist weitere Versuche. Eine begonnene Abfrage hat ihre eigene Frist.
    const requestTimeout = phase === "status"
      ? ACTION_REQUEST_TIMEOUT_MS : Math.max(0, Math.min(ACTION_REQUEST_TIMEOUT_MS, deadline - Date.now()));
    try {
      const action = await actionRequest<T>(`/actions/${encodeURIComponent(actionId)}`, "GET", requestTimeout, { signal });
      if (signal?.aborted) throw abortError();
      const pending = phase === "approval" ? action?.status === "proposed"
        : phase === "execution" && isActionRunning(action?.status);
      if (!pending) return action;
      if (phase === "approval") {
        proposedSince ??= Date.now();
        if (Date.now() - proposedSince >= APPROVAL_POLL_MAX_MS) throw new ActionWaitTimeout();
      }
    } catch (err) {
      if (signal?.aborted) throw abortError();
      if (err instanceof ActionWaitTimeout) throw err;
      // Ein Abbruch hier war die Frist dieser einen Nachfrage: weiter wie bei einem Aussetzer.
      // 4xx (z. B. Aktion gelöscht, keine Rechte mehr) ändert sich durch Warten nicht.
      if (!isAbortError(err) && err instanceof ApiError && err.status < 500) throw err;
    }
    const remaining = deadline - Date.now();
    if (remaining <= 0) throw new ActionWaitTimeout();
    if (phase === "status" && remaining <= intervalMs) throw new ActionWaitTimeout();
    await sleep(Math.min(intervalMs, remaining), signal);
  }
}
