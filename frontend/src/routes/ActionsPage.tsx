/** Kernweite Vorschläge über /actions bestätigen, ablehnen oder verwerfen. */
import { useCallback, useEffect, useRef, useState } from "react";
import { Link, useInRouterContext, useLocation } from "react-router-dom";

import { LoadError } from "../components/LoadError";
import { SAVE_ACTION_TYPE, SaveProposalView } from "../components/SaveProposalView";
import { CARD_BODY, CARD_CELL, CARD_CELL_PLAIN, CARD_HEAD, CARD_ROW, CARD_TABLE } from "../components/cardTable";
import { actionReason, describeActionOutcome, OUTCOME_TEXT_CLASS, OUTPUT_HIDDEN_HINT, type ActionOutcome, type ActionOutcomeSource } from "../lib/actionOutcome";
import {
  ACTION_POLL_INTERVAL_MS,
  ACTION_POLL_MAX_MS,
  ActionWaitTimeout,
  approveAction,
  GAVE_UP_WAITING_TEXT,
  isAbortError,
  isActionRunning,
  isOverdue,
  loadActions,
  RUNNING_IN_BACKGROUND_TEXT,
  waitForAction,
} from "../lib/actions";
import { actionLabel, actionTitle, rawActionTitle } from "../lib/actionNames";
import { api, ApiError, apiFetch } from "../lib/api";
import { hasVisibleText, visibleCommand } from "../lib/visibleCommand";
import { useWsSubscription } from "../lib/ws";
import { confirmDialog, promptDialog } from "../state/dialogs";
import { currentSessionGuard, useAuthStore } from "../state/auth";
import { useEdition } from "../state/edition";

interface ActionOut {
  id: string;
  ext_id: string;
  action_type: string;
  /** Lesbarer Name der Aktionsart. Fehlt, wenn die Erweiterung nicht geladen ist (oder bei einem älteren Backend): dann gilt `action_type`. */
  action_label?: string | null;
  /** Name der Erweiterung zu `ext_id`. Fehlt, wenn es sie nicht (mehr) gibt: dann gilt `ext_id`. */
  ext_name?: string | null;
  host_id: string | null;
  /** Befehl (Feld laut `gate_decision.command_field`) und weitere Einzelheiten; ohne Server-Rechte nur Kennungen, siehe `payload_hidden`. */
  payload: Record<string, unknown>;
  /** Befehl und Parameter fehlen, weil dem Nutzer die Server-Rechte fehlen. */
  payload_hidden?: boolean;
  risk: string;
  status: string;
  proposed_by_type: string;
  proposed_by_id: string;
  /** Name statt "user/<uuid>". Fehlt bei einem älteren Backend -> roher Wert. */
  proposed_by_label?: string;
  /** Wer entschieden hat: Benutzername, für Betrachter die nackte Kennung; null solange offen. */
  approved_by_user_id?: string | null;
  approved_by_label?: string | null;
  reason: string;
  // Ergebnis der Ausführung und Gate-Entscheidung (api/v1/actions.py ActionOut) --
  // ohne diese Felder könnte die Seite keinen Fehlergrund zeigen.
  gate_decision: NonNullable<ActionOutcomeSource["gate_decision"]>;
  result: { success?: boolean; error?: string | null; exit_code?: number | null };
  /** Ausgabe und Fehlertext fehlen, weil dem Nutzer die Server-Rechte fehlen. */
  output_hidden?: boolean;
  finished_at: string | null;
  created_at: string;
  /** Bis wann ein Vorschlag bestätigt werden kann (danach „Abgelaufen“); null bei sofort ausgeführten Aktionen. */
  expires_at?: string | null;
}

interface HostOut {
  id: string;
  name: string;
  display_name: string;
}

const STATUS_FILTERS = [
  { value: "proposed", label: "Wartet auf Bestätigung" },
  { value: "", label: "Alle" },
  { value: "executing", label: "Läuft" },
  { value: "succeeded", label: "Erfolgreich" },
  { value: "failed", label: "Fehlgeschlagen" },
  { value: "denied", label: "Abgelehnt" },
  { value: "dismissed", label: "Verworfen" },
  { value: "expired", label: "Abgelaufen" },
];

const STATUS_LABEL: Record<string, string> = {
  proposed: "Wartet", approved: "Genehmigt", executing: "Läuft …", succeeded: "Erfolgreich",
  failed: "Fehlgeschlagen", denied: "Abgelehnt", expired: "Abgelaufen", dismissed: "Verworfen",
};

const STATUS_CLASS: Record<string, string> = {
  proposed: "bg-amber-500/15 text-amber-300 border-amber-500/40",
  approved: "bg-sky-500/15 text-sky-300 border-sky-500/40",
  executing: "bg-sky-500/15 text-sky-300 border-sky-500/40",
  succeeded: "bg-emerald-500/15 text-emerald-300 border-emerald-500/40",
  failed: "bg-red-500/15 text-red-300 border-red-500/40",
  denied: "bg-red-500/15 text-red-300 border-red-500/40",
  dismissed: "bg-white/10 opacity-70",
  expired: "bg-white/10 opacity-70",
};

const GIT_APPLY_ACTION_TYPE = "docker.stack_git_apply";

/** Aktionen mit diesem Risiko lassen sich nicht in der Sammel-Freigabe bestätigen, nur einzeln. */
const SINGLE_APPROVAL_RISKS = ["high", "critical"];

/** Der Befehl, den die Aktion ausführen würde: nur aus dem Feld, das die Aktionsart selbst als Befehl nennt. */
function commandOf(a: ActionOut): string | null {
  const field = a.gate_decision?.command_field;
  const command = field ? a.payload?.[field] : null;
  return typeof command === "string" && command.trim() !== "" ? command : null;
}

/** Kennzeichnet Zahlen, die beim Lesen der Antwort gerundet wurden. */
function markRounded(_key: string, value: unknown): unknown {
  if (typeof value !== "number" || Number.isSafeInteger(value) || (Number.isFinite(value) && !Number.isInteger(value))) {
    return value;
  }
  return `${String(value).replace("Infinity", "∞")} (gerundet, genauer Wert nicht darstellbar)`;
}

/** Einzeiliger Text; ein Zeilenumbruch darf keinen weiteren Eintrag vortäuschen. */
function visibleValue(value: unknown): string {
  const shown = markRounded("", value);
  return visibleCommand(typeof shown === "string" && !shown.includes("\n") ? shown : JSON.stringify(shown, markRounded));
}

/** Bei gleichen Beschriftungen ergänzt die Seite den Kurznamen und bei Bedarf die Host-ID. */
function hostLabels(hosts: HostOut[]): Record<string, string> {
  const shown = hosts.map((h) => visibleValue(hasVisibleText(h.display_name) ? h.display_name : h.name));
  // Nur beim Vergleich unsichtbare Zeichen auslassen, Umlaute vereinheitlichen und Leerraum zusammenfassen.
  const keyOf = (label: string) =>
    label.replace(/\p{Default_Ignorable_Code_Point}/gu, "").normalize("NFC").trim().replace(/\s+/g, " ");
  const keys = shown.map(keyOf);
  const groups = new Map<string, number[]>();
  const duplicates = new Set<string>();
  keys.forEach((key, i) => {
    const group = groups.get(key) ?? [];
    group.push(i);
    groups.set(key, group);
    if (group.length === 2) duplicates.add(key);
  });

  for (const key of duplicates) {
    for (const i of groups.get(key)!) {
      const suffix = ` (${visibleValue(hosts[i]!.name)})`;
      shown[i] += suffix;
      const label = keyOf(shown[i]!);
      if (groups.has(label)) duplicates.add(label);
    }
  }
  // Auch eine sichtbare Marke kann wörtlich im Kurznamen stehen.
  const used = new Set<string>();
  const collisions = new Set<string>();
  for (const label of shown.map(keyOf)) {
    if (used.has(label)) collisions.add(label);
    used.add(label);
  }
  shown.forEach((label, i) => {
    if (!collisions.has(keyOf(label))) return;
    const suffix = ` [${hosts[i]!.id}]`;
    do {
      shown[i] += suffix;
    } while (used.has(keyOf(shown[i]!)));
    used.add(keyOf(shown[i]!));
  });
  return Object.fromEntries(hosts.map((h, i) => [h.id, shown[i]!]));
}

/** Alle Angaben der Aktion außer dem Befehl. `skip` nennt ein Feld, das schon anders dargestellt ist. */
function payloadEntries(a: ActionOut, skip?: string): { field: string; name: string; value: string }[] {
  if (a.payload_hidden) return [];
  const command = commandOf(a) !== null ? a.gate_decision.command_field : undefined;
  return Object.entries(a.payload ?? {})
    .filter(([field]) => field !== command && field !== skip)
    .map(([field, value]) => ({ field, name: visibleValue(field), value: visibleValue(value) }));
}

function gitSourceOf(a: ActionOut): { url: string; ref: string; path: string } | null {
  const source = a.payload?.source;
  if (a.action_type !== GIT_APPLY_ACTION_TYPE || a.payload_hidden || !source || typeof source !== "object") return null;
  const { url, ref, path } = source as Record<string, unknown>;
  return typeof url === "string" && typeof ref === "string" && typeof path === "string" ? { url, ref, path } : null;
}

const COMMAND_HIDDEN_HINT = "Befehl nur für Nutzer mit Server-Rechten sichtbar";

const EXPIRY_TICK_MS = 30_000;
const CORRECTION_POLL_MAX_MS = 10_000;

/** `?action=<id>` aus dem Link einer Meldung (etwa der Container-Wache): diese Aktion hervorheben. Nur eine Kennung,
 * kein Geheimnis; angemeldet sein muss man trotzdem. Alles andere als eine schlichte Kennung wird ignoriert. */
export function focusedActionId(search: string): string | null {
  const id = new URLSearchParams(search).get("action");
  return id && /^[A-Za-z0-9-]{1,64}$/.test(id) ? id : null;
}

export const RISK_LABEL: Record<string, string> = { low: "niedrig", medium: "mittel", high: "hoch", critical: "kritisch" };

/** Wie lange ein Vorschlag noch bestätigt werden kann, als kurzer Text. `null` ohne Frist oder wenn sie nicht lesbar ist. */
export function expiryText(expiresAt: string | null | undefined, nowMs: number): { text: string; soon: boolean } | null {
  if (!expiresAt) return null;
  const at = Date.parse(expiresAt);
  if (Number.isNaN(at)) return null;
  // Der Ablauf-Job räumt nur stündlich auf: bis dahin steht ein abgelaufener Vorschlag noch als offen da,
  // bestätigen lehnt der Kern aber schon ab.
  if (at <= nowMs) return { text: "abgelaufen, kann nicht mehr bestätigt werden", soon: true };
  const minutes = Math.floor((at - nowMs) / 60000);
  if (minutes < 1) return { text: "läuft gleich ab", soon: true };
  if (minutes < 60) return { text: `läuft ab in ${minutes} Min.`, soon: true };
  const hours = Math.floor(minutes / 60);
  if (hours < 48) return { text: `läuft ab in ${hours} Std.`, soon: false };
  return { text: `läuft ab in ${Math.floor(hours / 24)} Tagen`, soon: false };
}

/** „Vorgeschlagen von“: der Name, den das Backend aufgelöst hat; sonst der rohe Wert. */
function proposedByText(a: ActionOut): string {
  return a.proposed_by_label || `${a.proposed_by_type}/${a.proposed_by_id}`;
}

/** „Bestätigt von anna“ / „Abgelehnt von anna“ / „Verworfen von anna“ bzw. bei „Selbstständig
 * handeln“ (autonomy:full, keine Person) „Automatisch freigegeben“. Nichts, solange offen. Nur
 * Nutzer setzen `approved_by_user_id`: Gate-Sperren (Sperrliste, Wiederholungsbremse) und
 * Abläufe haben keinen Entscheider und zeigen deshalb auch nichts. */
function decidedByText(a: ActionOut): { text: string; title?: string } | null {
  const who = a.approved_by_label || a.approved_by_user_id;
  if (who) {
    const verb = a.status === "denied" ? "Abgelehnt" : a.status === "dismissed" ? "Verworfen" : "Bestätigt";
    return { text: `${verb} von ${who}`, title: a.approved_by_user_id ? `user/${a.approved_by_user_id}` : undefined };
  }
  if (a.gate_decision?.rule === "autonomy:full") return { text: "Automatisch freigegeben" };
  return null;
}

function errorMessage(err: unknown): ActionOutcome {
  return { tone: "error", text: `Fehler: ${err instanceof ApiError ? err.message : String(err)}` };
}

function isUncertainRequestError(err: unknown): boolean {
  return !(err instanceof ApiError) || err.status >= 500;
}

type FeedbackAction = ActionOut & { waitTimedOut?: boolean };

type Feedback = ActionOutcome | {
  actions: FeedbackAction[];
  describe: (actions: FeedbackAction[]) => ActionOutcome;
};

function feedbackOutcome(feedback: Feedback, corrected?: ReadonlyMap<string, FeedbackAction>): ActionOutcome {
  if (!("actions" in feedback)) return feedback;
  return feedback.describe(feedback.actions.map((action) => corrected?.get(action.id) ?? action));
}

function feedbackKey(feedback: Feedback): string {
  return ("actions" in feedback && feedback.actions.map((action) => action.id).join(",")) || feedbackOutcome(feedback).text;
}

/** Sammel-Freigabe: Ergebnis je Aktion, gesammelt für die Zusammenfassung. */
interface BulkTally {
  /** Läuft noch im Hintergrund (202 bzw. schon von woanders bestätigt) -- wird nachgefragt. */
  running: ActionOut[];
  /** Schon fertig gemeldet und erfolgreich. */
  done: number;
  failed: (ActionOut | string)[];
  unconfirmed: { action: ActionOut; reason: string }[];
  blocked: string[];
  /** Nicht mehr offen (abgelaufen, schon entschieden) oder unbekannt. */
  stale: number;
}

function emptyTally(): BulkTally {
  return { running: [], done: 0, failed: [], unconfirmed: [], blocked: [], stale: 0 };
}

function withReasons(count: number, word: string, reasons: string[]): string {
  const distinct = [...new Set(reasons.map((r) => r.trim()).filter(Boolean))];
  return distinct.length > 0 ? `${count} ${word}: ${distinct.join("; ")}` : `${count} ${word}`;
}

/** „3 gestartet, 1 gesperrt: Grund“ -- Fehlgeschlagene und Gesperrte mit Grund. */
function summarizeTally(t: BulkTally, recoveredStarts: number): string {
  const parts: string[] = [];
  const started = t.running.length + t.done + recoveredStarts;
  if (started > 0) parts.push(`${started} gestartet`);
  if (t.failed.length > 0) {
    parts.push(withReasons(t.failed.length, "fehlgeschlagen", t.failed.map((item) =>
      typeof item === "string" ? item : actionReason(item) ?? describeActionOutcome(item).text,
    )));
  }
  if (t.blocked.length > 0) parts.push(withReasons(t.blocked.length, "gesperrt", t.blocked));
  if (t.stale > 0) parts.push(`${t.stale} nicht mehr offen`);
  return parts.join(", ");
}

/** Endstand der im Hintergrund laufenden Aktionen: „2 ausgeführt, 1 fehlgeschlagen: Grund“. */
function summarizeFinished(finished: ActionOut[]): { text: string; failed: boolean } {
  const failed = finished.filter((a) => a.status !== "succeeded");
  const ok = finished.length - failed.length;
  const parts: string[] = [];
  if (ok > 0) parts.push(`${ok} ausgeführt`);
  if (failed.length > 0) {
    parts.push(withReasons(failed.length, "fehlgeschlagen", failed.map((a) => actionReason(a) ?? describeActionOutcome(a).text)));
  }
  return { text: parts.join(", "), failed: failed.length > 0 };
}

function batchFeedback(tally: BulkTally, outcomes?: ActionOut[]): Feedback {
  return {
    actions: [...tally.failed.filter((item) => typeof item !== "string"), ...tally.unconfirmed.map(({ action }) => action), ...(outcomes ?? [])],
    describe(actions) {
      const byId = new Map(actions.map((action) => [action.id, action]));
      const failed = tally.failed
        .map((item) => typeof item === "string" ? item : byId.get(item.id) ?? item)
        .filter((item) => typeof item === "string" || item.status !== "succeeded");
      const done = tally.done + tally.failed.length - failed.length;
      let stale = tally.stale;
      const unconfirmed: string[] = [];
      const recovered: FeedbackAction[] = [];
      for (const { action, reason } of tally.unconfirmed) {
        const latest = byId.get(action.id) ?? action;
        if (latest.status === "proposed") unconfirmed.push(reason);
        else if (["expired", "denied", "dismissed"].includes(latest.status)) stale += 1;
        else recovered.push(latest);
      }
      const recoveredRunning = recovered.filter((action) => isActionRunning(action.status));
      const head = summarizeTally({ ...tally, done, failed, stale }, recovered.length);
      const latest = outcomes?.map((action) => byId.get(action.id) ?? action) ?? [];
      const finished = latest.filter((action) => !isActionRunning(action.status));
      const gaveUp = latest.length - finished.length + recoveredRunning.filter((action) => action.waitTimedOut).length;
      const result = summarizeFinished([...finished, ...recovered.filter((action) => !isActionRunning(action.status))]);
      const tail = [result.text, gaveUp > 0 ? `${gaveUp} laufen noch, ${GAVE_UP_WAITING_TEXT}` : ""].filter(Boolean).join(", ");
      const pending = (!outcomes && tally.running.length > 0) || recoveredRunning.some((action) => !action.waitTimedOut);
      const problem = failed.length + tally.blocked.length + stale + unconfirmed.length > 0;
      const text = [
        head,
        tail && `Ergebnis: ${tail}`,
        unconfirmed.length > 0 && withReasons(unconfirmed.length, "Freigaben unbestätigt", unconfirmed),
        pending && RUNNING_IN_BACKGROUND_TEXT,
      ].filter(Boolean).join(". ");
      const tone = pending ? "pending" : problem || result.failed || gaveUp > 0 ? "error" : "success";
      return { tone, text };
    },
  };
}

/** So viele späte Fehlschläge älterer Freigaben stehen höchstens da. */
const MAX_LATE_ERRORS = 5;

/** Die Seite folgt der Adresse (`?action=`), auch wenn sich die Abfrage bei offener Seite ändert (Klick auf eine
 * Meldung). Ohne Router (Tests, Vorschau) liest sie die Adresse des Fensters. */
export function ActionsPage(): JSX.Element {
  return useInRouterContext() ? <RoutedActionsPage /> : <ActionsContent />;
}

function RoutedActionsPage(): JSX.Element {
  const { search } = useLocation();
  return <ActionsContent search={search} />;
}

function ActionsContent({ search }: { search?: string }): JSX.Element {
  const edition = useEdition();
  const inRouter = useInRouterContext();
  const hasPermission = useAuthStore((s) => s.hasPermission);
  const me = useAuthStore((s) => s.user);
  const [statusFilter, setStatusFilter] = useState("proposed");
  const [actions, setActions] = useState<ActionOut[] | null>(null);
  // Die Restzeit offener Vorschläge läuft mit, auch wenn die Seite lange offen bleibt.
  const [nowMs, setNowMs] = useState(() => Date.now());
  useEffect(() => {
    const timer = setInterval(() => setNowMs(Date.now()), EXPIRY_TICK_MS);
    return () => clearInterval(timer);
  }, []);
  const [hostNames, setHostNames] = useState<Record<string, string>>({});
  const [error, setError] = useState<string | null>(null);
  // Mehrere Freigaben können gleichzeitig laufen (die Antwort dauert bis zu 20 s) --
  // jede Zeile ist nur solange gesperrt, wie ihre eigene Anfrage läuft.
  const [busyIds, setBusyIds] = useState<ReadonlySet<string>>(new Set());
  const [message, setMessage] = useState<Feedback | null>(null);
  // Fehlschläge älterer Freigaben, die erst nach dem Start einer neueren ankamen: sie
  // dürfen die neuere Meldung nicht ersetzen, aber auch nicht verschwinden -- im
  // Standardfilter ist die fehlgeschlagene Zeile nach dem Neuladen schon weg.
  const [lateErrors, setLateErrors] = useState<Feedback[]>([]);
  const [corrected, setCorrected] = useState<ReadonlyMap<string, FeedbackAction>>(() => new Map());
  const recoveredExecutions = useRef(new Map<string, { action: FeedbackAction; deadline: number }>());
  const [feedbackRevision, setFeedbackRevision] = useState(0);
  // Sammel-Freigabe. `bulkRunning` (Ref) sperrt einen zweiten Klick sofort,
  // noch bevor React `bulkBusy` neu gezeichnet hat.
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [bulkBusy, setBulkBusy] = useState(false);
  const bulkRunning = useRef(false);
  // Zählt jede neue Meldungs-Runde: ein spät eintreffendes Ergebnis einer älteren
  // Freigabe darf die neuere Meldung nicht überschreiben.
  const messageSeq = useRef(0);
  // Laufende Nachfragen zu Aktionen im Hintergrund enden mit der Seite.
  const pollAbort = useRef<AbortController | null>(null);

  // Die Aktion aus dem Link einer Meldung: auch zeigen, wenn sie nicht (mehr) im Filter steht, etwa schon erledigt ist.
  // `search` kommt vom Router (`RoutedActionsPage`), damit ein Klick auf eine Meldung auch dann wirkt, wenn die Seite
  // schon offen ist.
  const focusId = focusedActionId(search ?? window.location.search);
  const [focused, setFocused] = useState<ActionOut | null>(null);
  const [focusMissing, setFocusMissing] = useState(false);
  const [focusError, setFocusError] = useState<string | null>(null);
  const focusScrolled = useRef(false);
  const activeLoad = useRef<AbortController | null>(null);
  useEffect(() => {
    setFocused(null);
    setFocusMissing(false);
    setFocusError(null);
    focusScrolled.current = false;
  }, [focusId]);

  const load = useCallback(() => {
    activeLoad.current?.abort();
    const controller = new AbortController();
    activeLoad.current = controller;
    const { signal } = controller;
    setError(null);
    const query = statusFilter ? `?status_=${encodeURIComponent(statusFilter)}` : "";
    const listRequest = loadActions<ActionOut[]>(`/actions${query}`, signal)
      .then((list) => {
        if (!signal.aborted) setActions(list);
      })
      .catch((err: unknown) => {
        if (!signal.aborted) setError(err instanceof Error ? err.message : String(err));
      });
    const detailRequest = focusId
      ? loadActions<ActionOut>(`/actions/${encodeURIComponent(focusId)}`, signal)
        .then((a) => {
          if (signal.aborted) return;
          setFocused(a);
          setFocusMissing(false);
          setFocusError(null);
        })
        .catch((err: unknown) => {
          if (signal.aborted) return;
          // Nur "gibt es nicht" oder "darfst du nicht sehen" heisst: die Aktion ist weg. Ein Netz- oder Serverfehler
          // lässt die zuletzt geladene Zeile stehen und sagt, was los ist.
          if (err instanceof ApiError && (err.status === 404 || err.status === 403)) {
            setFocused(null);
            setFocusMissing(true);
            setFocusError(null);
          } else {
            setFocusError(err instanceof Error ? err.message : String(err));
          }
        })
      : undefined;
    void Promise.all([listRequest, detailRequest]).finally(() => {
      if (activeLoad.current === controller) activeLoad.current = null;
    });
  }, [statusFilter, focusId]);

  const loadCurrent = useRef(load);
  loadCurrent.current = load;
  const reload = useCallback(() => {
    loadCurrent.current();
  }, []);

  function refresh() {
    reload();
    setFeedbackRevision((revision) => revision + 1);
  }

  const feedbackActions = [message, ...lateErrors].flatMap((feedback) => feedback && "actions" in feedback ? feedback.actions : []);
  useWsSubscription("events", (payload) => {
    const event = payload as { name?: string; data?: { action_id?: string } } | null;
    if (event?.name === "action.corrected"
      || (event?.name === "action.executed" && feedbackActions.some((action) => action.id === event.data?.action_id))) {
      refresh();
    }
  }, refresh);

  const unconfirmedQuery = [...new Set(feedbackActions.filter((action) => action.status === "proposed").map((action) => action.id))].sort().join(",");
  const feedbackQuery = [...new Set(feedbackActions
    .filter((action) => isActionRunning(action.status) || (action.status === "failed" && action.result?.exit_code == null))
    .map((action) => action.id))].sort().join(",");
  useEffect(() => {
    const unconfirmed = new Set(unconfirmedQuery ? unconfirmedQuery.split(",") : []);
    const followUp = feedbackRevision > 0 && feedbackQuery ? feedbackQuery.split(",") : [];
    if (!unconfirmed.size && !followUp.length) return;
    const controller = new AbortController();
    const { signal } = controller;
    const executions = recoveredExecutions.current;
    function save(action: FeedbackAction) {
      if (signal.aborted) return;
      setCorrected((previous) => new Map(previous).set(action.id, action));
      reload();
    }
    function getStatus(id: string) {
      return waitForAction<ActionOut>(id, { signal, phase: "status", maxMs: CORRECTION_POLL_MAX_MS });
    }
    async function recoverApproval(id: string) {
      const previous = executions.get(id);
      let execution = previous;
      if (!execution) {
        const action = await waitForAction<ActionOut>(id, { signal, phase: "approval" });
        if (signal.aborted || action?.id !== id) return;
        save(action);
        if (!isActionRunning(action.status)) return;
        execution = { action, deadline: Date.now() + ACTION_POLL_MAX_MS };
        executions.set(id, execution);
      }
      // Bei erneutem Abo gilt die Frist der schon erkannten Ausführung auch ohne neue Statusantwort.
      const remaining = execution.deadline - Date.now();
      const timedOut = { ...execution.action, waitTimedOut: true };
      if (remaining <= 0) save(timedOut);
      try {
        const result = remaining <= 0
          ? await getStatus(id)
          : await waitForAction<ActionOut>(id, { signal, maxMs: remaining, startImmediately: previous !== undefined });
        if (signal.aborted || result?.id !== id || result.status === "proposed" || isActionRunning(result.status)) return;
        executions.delete(id);
        save(result);
      } catch (err) {
        if (!(err instanceof ActionWaitTimeout)) throw err;
        if (remaining > 0) save(timedOut);
      }
    }
    // Abgeschlossene Aktionen stehen oft nicht mehr im gewählten Filter.
    for (const id of new Set([...unconfirmed, ...followUp])) {
      const status = unconfirmed.has(id) ? recoverApproval(id) : getStatus(id).then((action) => {
        if (action?.id === id && (action.status === "succeeded" || action.status === "failed")) save(action);
      });
      void status.catch(() => { /* Bis zum nächsten Abgleich bleibt die bisherige Rückmeldung sichtbar. */ });
    }
    return () => controller.abort();
  }, [feedbackQuery, feedbackRevision, reload, unconfirmedQuery]);

  useEffect(() => {
    load();
    return () => activeLoad.current?.abort();
  }, [load]);

  useEffect(() => {
    const controller = new AbortController();
    pollAbort.current = controller;
    return () => controller.abort();
  }, []);

  // Die Aktion aus dem Link steht oben, wenn der Filter sie nicht zeigt (sonst an ihrer Stelle in der Liste).
  const rows = actions && focused && !actions.some((a) => a.id === focused.id) ? [focused, ...actions] : actions;
  const listedIds = new Set((actions ?? []).map((a) => a.id));

  // Solange eine Zeile noch läuft (auch aus einem anderen Tab gestartet),
  // die Liste regelmäßig neu laden, damit „Läuft …“ von selbst zum Ergebnis wird.
  const hasRunning = (rows ?? []).some((a) => isActionRunning(a.status));
  useEffect(() => {
    if (!hasRunning) return;
    const timer = setInterval(() => {
      if (!activeLoad.current) load();
    }, ACTION_POLL_INTERVAL_MS);
    return () => clearInterval(timer);
  }, [hasRunning, load]);

  useEffect(() => {
    api
      .get<HostOut[]>("/hosts")
      .then((hosts) => setHostNames(hostLabels(hosts)))
      .catch(() => {
        // Host-Namen sind nur eine Anzeige-Annehmlichkeit -- schlaegt das fehl, zeigt
        // die Tabelle einfach die rohe host_id weiter (siehe hostLabel() unten).
      });
  }, []);

  // Auswahl nur behalten, solange die Zeile noch auf Freigabe wartet.
  useEffect(() => {
    if (!actions) return;
    const open = new Set(actions.filter((a) => a.status === "proposed").map((a) => a.id));
    setSelected((prev) => {
      const kept = [...prev].filter((id) => open.has(id));
      return kept.length === prev.size ? prev : new Set(kept);
    });
  }, [actions]);

  const selectable = (actions ?? []).filter((a) => a.status === "proposed" && hasPermission(`actions.approve:${a.risk}`));
  const hasSingleOnly = selectable.some((a) => SINGLE_APPROVAL_RISKS.includes(a.risk));
  const selectedActions = selectable.filter((a) => selected.has(a.id));
  // Hohe und kritische Risiken gibt es nur einzeln: so steht der Befehl vor jeder Freigabe vor Augen.
  const approvable = selectedActions.filter((a) => !SINGLE_APPROVAL_RISKS.includes(a.risk) && !isOverdue(a, nowMs));
  const allSelected = selectable.length > 0 && selectedActions.length === selectable.length;
  const anyBusy = busyIds.size > 0 || bulkBusy;

  function markBusy(id: string, busy: boolean) {
    setBusyIds((prev) => {
      if (prev.has(id) === busy) return prev;
      const next = new Set(prev);
      if (busy) next.add(id);
      else next.delete(id);
      return next;
    });
  }

  function toggleSelected(id: string) {
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }

  function toggleAll() {
    setSelected(allSelected ? new Set() : new Set(selectable.map((a) => a.id)));
  }

  function hostLabel(hostId: string | null): string {
    if (!hostId) return "–";
    return hostNames[hostId] ?? hostId;
  }

  /** Beginnt eine neue Meldungs-Runde und liefert ihre Nummer für `showMessage`. */
  function clearMessage(): number {
    messageSeq.current += 1;
    setMessage(null);
    setLateErrors([]);
    setCorrected(new Map());
    recoveredExecutions.current = new Map();
    return messageSeq.current;
  }

  /** Zeigt die Meldung nur, wenn seit `seq` keine neuere Runde begonnen hat -- die
   * Antwort einer älteren Freigabe kommt oft erst nach der einer neueren an. Ein
   * Fehlschlag einer älteren Runde wird trotzdem gezeigt (zusätzlich, mit dem Namen der
   * Aktion); nur Erfolge und Zwischenstände einer älteren Runde fallen still weg. */
  function showMessage(seq: number, next: Feedback, action?: ActionOut) {
    if (seq === messageSeq.current) {
      setMessage(next);
      return;
    }
    if (feedbackOutcome(next).tone !== "error") return;
    const late = action && !("actions" in next) ? { ...next, text: `${actionLabel(action)}: ${next.text}` } : next;
    const key = feedbackKey(late);
    setLateErrors((prev) => (prev.some((item) => feedbackKey(item) === key) ? prev : [...prev, late].slice(-MAX_LATE_ERRORS)));
  }

  /** Ein Eintrag je Aktion, damit die Rückfrage zeigt, was wirklich auf welchem Server läuft. */
  function describeDetails(batch: ActionOut[]): string {
    const entries = batch.map((a) => {
      const command = commandOf(a);
      // Ungekürzt: wer freigibt, soll genau lesen, was läuft (der Dialog scrollt).
      const details = [
        ...(command === null ? [] : [visibleCommand(command)]),
        ...payloadEntries(a).map(({ name, value }) => `• ${name}: ${value}`),
      ];
      if (details.length === 0) details.push(a.payload_hidden ? COMMAND_HIDDEN_HINT : "Keine weiteren Angaben");
      return `${actionLabel(a)} auf ${hostLabel(a.host_id)}:\n${details.join("\n")}`;
    });
    return `\n\nAktionen im Einzelnen:\n${entries.join("\n\n")}`;
  }

  /** Kurze Aufzählung für die Rückfrage: Typ x Anzahl und betroffene Server. */
  function describeBatch(batch: ActionOut[]): string {
    const types = new Map<string, number>();
    const hosts = new Set<string>();
    for (const a of batch) {
      const label = actionTitle(a);
      types.set(label, (types.get(label) ?? 0) + 1);
      if (a.host_id) hosts.add(hostLabel(a.host_id));
    }
    const typeText = [...types].map(([type, n]) => `${type} ×${n}`).join(", ");
    const names = [...hosts];
    const hostText = names.length > 5 ? `${names.slice(0, 5).join(", ")} und ${names.length - 5} weitere` : names.join(", ");
    return hostText ? `${typeText}; Server: ${hostText}` : typeText;
  }

  function report(seq: number, action: ActionOut, res: ActionOut, unconfirmed?: ActionOutcome) {
    showMessage(seq, {
      actions: [res],
      describe([result]) {
        if (unconfirmed && result.status === "proposed") {
          return { ...unconfirmed, text: `${actionLabel(action)}: ${unconfirmed.text}` };
        }
        const outcome: ActionOutcome = isActionRunning(result.status)
          ? { tone: "pending", text: unconfirmed && !result.waitTimedOut ? RUNNING_IN_BACKGROUND_TEXT : GAVE_UP_WAITING_TEXT }
          : describeActionOutcome(result);
        return { ...outcome, text: `${actionLabel(action)}: ${outcome.text}` };
      },
    });
  }

  /** Die Aktion läuft noch im Hintergrund -- nachfragen, bis sie fertig
   * ist, dann das Ergebnis melden. Die Knöpfe sind in der Zeit schon wieder frei. */
  async function follow(seq: number, action: ActionOut) {
    try {
      const res = await waitForAction<ActionOut>(action.id, { signal: pollAbort.current?.signal });
      report(seq, action, res);
    } catch (err) {
      if (isAbortError(err)) return;
      if (err instanceof ActionWaitTimeout) report(seq, action, { ...action, status: "executing" });
      else showMessage(seq, errorMessage(err), action);
    }
    reload();
  }

  async function approve(action: ActionOut) {
    const isCurrentSession = currentSessionGuard();
    markBusy(action.id, true);
    const seq = clearMessage();
    try {
      const res = await approveAction<ActionOut>(action.id, isCurrentSession);
      if (!isCurrentSession()) return;
      if (isActionRunning(res.status)) {
        showMessage(seq, { tone: "pending", text: `${actionLabel(action)}: ${RUNNING_IN_BACKGROUND_TEXT}` });
        void follow(seq, action);
      } else {
        report(seq, action, res);
      }
    } catch (err) {
      if (!isCurrentSession()) return;
      if (err instanceof ApiError && err.status === 409 && /jetzt: '(approved|executing)'/.test(err.message)) {
        // Schon anderswo bestätigt (zweiter Klick, anderer Tab) und läuft noch --
        // kein Fehler, sondern dasselbe wie ein 202: nachfragen bis zum Ergebnis.
        showMessage(seq, { tone: "pending", text: `${actionLabel(action)}: Wurde schon bestätigt. ${RUNNING_IN_BACKGROUND_TEXT}` });
        void follow(seq, action);
      } else if (isUncertainRequestError(err)) {
        report(seq, action, action, errorMessage(err));
      } else {
        showMessage(seq, errorMessage(err), action);
      }
    } finally {
      // Auch nach einem Fehler neu laden: bei 409 (inzwischen abgelaufen/entschieden)
      // blieb sonst die veraltete Zeile mit aktiven Knöpfen stehen.
      if (isCurrentSession()) reload();
      markBusy(action.id, false);
    }
  }

  async function reject(action: ActionOut) {
    const isCurrentSession = currentSessionGuard();
    const reason = await promptDialog(`Ablehnen von "${actionLabel(action)}", Begründung:`);
    if (!reason || !isCurrentSession()) return;
    markBusy(action.id, true);
    const seq = clearMessage();
    try {
      await apiFetch(`/actions/${encodeURIComponent(action.id)}/reject`, {
        method: "POST", body: JSON.stringify({ reason }), isCurrentSession,
      });
      if (isCurrentSession()) showMessage(seq, { tone: "neutral", text: `Abgelehnt: ${actionLabel(action)}.` }, action);
    } catch (err) {
      if (isCurrentSession()) showMessage(seq, errorMessage(err), action);
    } finally {
      if (isCurrentSession()) reload();
      markBusy(action.id, false);
    }
  }

  async function dismiss(action: ActionOut) {
    const isCurrentSession = currentSessionGuard();
    const ok = await confirmDialog(`"${actionLabel(action)}" verwerfen, ohne sie auszuführen?`);
    if (!ok || !isCurrentSession()) return;
    markBusy(action.id, true);
    const seq = clearMessage();
    try {
      await apiFetch(`/actions/${encodeURIComponent(action.id)}/dismiss`, { method: "POST", isCurrentSession });
      if (isCurrentSession()) showMessage(seq, { tone: "neutral", text: `Verworfen: ${actionLabel(action)}.` });
    } catch (err) {
      if (isCurrentSession()) showMessage(seq, errorMessage(err));
    } finally {
      if (isCurrentSession()) reload();
      markBusy(action.id, false);
    }
  }

  /** Jede ausgewählte Aktion einzeln freigeben -- jede geht durch das Gate
   * und ihre eigene Rechteprüfung. `?wait=0`: die API wartet nicht auf das Ergebnis,
   * sonst hängt der Sammelklick bis zu 20 s pro Aktion. */
  async function approveSelected() {
    if (bulkRunning.current || approvable.length === 0) return;
    const isCurrentSession = currentSessionGuard();
    const batch = approvable;
    bulkRunning.current = true;
    setBulkBusy(true);
    try {
      const ok = await confirmDialog(
        `${batch.length} ausgewählte ${batch.length === 1 ? "Aktion" : "Aktionen"} bestätigen und jetzt ausführen? (${describeBatch(batch)})${describeDetails(batch)}`,
        { confirmLabel: "Freigeben" },
      );
      if (!ok || !isCurrentSession()) return;
      clearMessage();
      const tally = emptyTally();
      for (const action of batch) {
        if (!isCurrentSession()) return;
        try {
          const res = await approveAction<ActionOut>(action.id, isCurrentSession, true);
          if (isActionRunning(res.status)) tally.running.push(res);
          else if (res.status === "succeeded") tally.done += 1;
          else if (res.status === "denied") tally.blocked.push(actionReason(res) ?? "von einer Sicherheitsregel gesperrt");
          else tally.failed.push(res);
        } catch (err) {
          if (err instanceof ApiError && err.status === 409 && /jetzt: '(approved|executing)'/.test(err.message)) {
            tally.running.push({ ...action, status: "executing" });
          } else if (err instanceof ApiError && err.status === 409) {
            const reason = /jetzt: 'denied'\)\. Grund: ([\s\S]+)$/.exec(err.message)?.[1];
            if (reason) tally.blocked.push(reason);
            else tally.stale += 1;
          } else if (err instanceof ApiError && err.status === 403) {
            tally.blocked.push(`${actionTitle(action)}: ${err.message}`);
          } else if (isUncertainRequestError(err)) {
            tally.unconfirmed.push({ action, reason: err instanceof Error ? err.message : String(err) });
          } else {
            tally.failed.push(err instanceof ApiError ? err.message : String(err));
          }
        }
      }
      if (!isCurrentSession()) return;
      setMessage(batchFeedback(tally));
      if (tally.running.length > 0) void followBatch(tally);
      setSelected(new Set());
    } finally {
      if (isCurrentSession()) reload();
      bulkRunning.current = false;
      setBulkBusy(false);
    }
  }

  /** Wie `follow()`, nur für mehrere: erst wenn alle fertig sind, steht das Ergebnis da. */
  async function followBatch(tally: BulkTally) {
    const signal = pollAbort.current?.signal;
    const seq = messageSeq.current;
    const settled = await Promise.allSettled(tally.running.map((a) => waitForAction<ActionOut>(a.id, { signal })));
    if (signal?.aborted) return;
    reload();
    const outcomes = settled.map((result, index) => result.status === "fulfilled" ? result.value : tally.running[index]!);
    // Eine neuere Meldung gibt es schon: ein Erfolg fällt still weg, ein Fehlschlag kommt dazu.
    showMessage(seq, batchFeedback(tally, outcomes));
  }

  async function dismissSelected() {
    if (bulkRunning.current || selectedActions.length === 0) return;
    const isCurrentSession = currentSessionGuard();
    const batch = selectedActions;
    bulkRunning.current = true;
    setBulkBusy(true);
    try {
      const ok = await confirmDialog(
        `${batch.length} ausgewählte ${batch.length === 1 ? "Aktion" : "Aktionen"} verwerfen, ohne sie auszuführen? (${describeBatch(batch)})`,
      );
      if (!ok || !isCurrentSession()) return;
      clearMessage();
      let dismissed = 0;
      let stale = 0;
      const failed: string[] = [];
      for (const action of batch) {
        if (!isCurrentSession()) return;
        try {
          await apiFetch(`/actions/${encodeURIComponent(action.id)}/dismiss`, { method: "POST", isCurrentSession });
          dismissed += 1;
        } catch (err) {
          if (err instanceof ApiError && err.status === 409) stale += 1;
          else failed.push(err instanceof ApiError ? err.message : String(err));
        }
      }
      if (!isCurrentSession()) return;
      const parts: string[] = [];
      if (dismissed > 0) parts.push(`${dismissed} verworfen`);
      if (failed.length > 0) parts.push(withReasons(failed.length, "fehlgeschlagen", failed));
      if (stale > 0) parts.push(`${stale} nicht mehr offen`);
      setMessage({ tone: failed.length + stale > 0 ? "error" : "neutral", text: parts.join(", ") });
      setSelected(new Set());
    } finally {
      if (isCurrentSession()) reload();
      bulkRunning.current = false;
      setBulkBusy(false);
    }
  }

  const messages = message ? [message, ...lateErrors] : lateErrors;
  return (
    <div className="p-4 sm:p-6">
      <h2 className="mb-1 text-lg font-semibold">Aktionen</h2>
      <p className="mb-4 text-sm opacity-70">
        {edition.choose_modules
          ? "Vorschläge aus Modulen (z. B. Updates, Docker-Dienste, Skripte) und Nodvard KI (Container-Wache in Nodvard Shield). Jede Aktion läuft über dieselbe Bestätigung, egal wer sie vorgeschlagen hat."
          : "Vorschläge für Änderungen an Containern, Stacks und Images. Jede Aktion läuft über dieselbe Bestätigung."}
      </p>

      <div className="mb-3 flex flex-wrap items-center gap-2">
        <label className="text-sm">
          Status:{" "}
          <select
            value={statusFilter}
            onChange={(e) => setStatusFilter(e.target.value)}
            className="rounded bg-white/10 px-2 py-1 text-sm"
          >
            {STATUS_FILTERS.map((f) => (
              <option key={f.value} value={f.value}>
                {f.label}
              </option>
            ))}
          </select>
        </label>
      </div>

      {/* Sammel-Freigabe -- nur fuer Zeilen, die der Nutzer entscheiden darf. */}
      {selectable.length > 0 && (
        <div className="mb-3 flex flex-wrap items-center gap-2 rounded border border-white/10 bg-white/5 px-3 py-2 text-sm">
          <label className="flex items-center gap-2">
            <input
              type="checkbox"
              checked={allSelected}
              disabled={anyBusy}
              onChange={toggleAll}
              className="h-4 w-4"
            />
            Alle auswählen
          </label>
          <button
            type="button"
            disabled={anyBusy || approvable.length === 0}
            onClick={() => void approveSelected()}
            className="rounded bg-emerald-500/20 px-3 py-1.5 text-xs hover:bg-emerald-500/30 disabled:opacity-40"
          >
            Ausgewählte freigeben ({approvable.length})
          </button>
          <button
            type="button"
            disabled={anyBusy || selectedActions.length === 0}
            onClick={() => void dismissSelected()}
            className="rounded bg-white/10 px-3 py-1.5 text-xs hover:bg-white/20 disabled:opacity-40"
          >
            Ausgewählte verwerfen ({selectedActions.length})
          </button>
        </div>
      )}

      {hasSingleOnly && (
        <p className="mb-3 text-xs opacity-70">
          Aktionen mit hohem oder kritischem Risiko gibt „Ausgewählte freigeben“ nicht mit frei. Bestätige sie einzeln, so siehst du Ziel, Angaben und jeden Befehl, bevor etwas läuft.
        </p>
      )}

      {error && <LoadError what="Die Liste der Aktionen" error={error} onRetry={load} />}
      {messages.map((feedback) => {
        const outcome = feedbackOutcome(feedback, corrected);
        return <p key={feedbackKey(feedback)} className={`mb-2 text-sm ${OUTCOME_TEXT_CLASS[outcome.tone]}`}>{outcome.text}</p>;
      })}
      {!actions && !error && <p className="text-sm opacity-60">Lade …</p>}
      {focusMissing && (
        <p className="mb-2 text-sm text-amber-300" role="status">Die Aktion aus dem Link gibt es nicht (mehr) oder du darfst sie nicht sehen.</p>
      )}
      {focusError && (
        <p className="mb-2 text-sm text-amber-300" role="status">Die Aktion aus dem Link ließ sich gerade nicht laden: {focusError}</p>
      )}
      {rows && rows.length === 0 && (
        <div className="space-y-1.5 text-sm opacity-70" data-testid="actions-empty">
          <p className="opacity-85">Keine Aktionen in diesem Filter.</p>
          <p className="text-xs">
            {edition.choose_modules
              ? "Einträge entstehen, sobald Module oder Regeln eine Änderung vorschlagen, die auf Freigabe wartet."
              : "Einträge entstehen, sobald Änderungen an Containern, Stacks oder Images eine Freigabe brauchen."}
          </p>
          {inRouter && (
            <p className="text-xs">
              {edition.choose_modules ? (
                <Link to={hasPermission("settings.write") ? "/settings/automation" : "/"} className="underline underline-offset-2">
                  {hasPermission("settings.write") ? "Automatik & Sicherheit öffnen" : "Zur Übersicht"}
                </Link>
              ) : (
                <Link to="/ext/docker/matrix" className="underline underline-offset-2">
                  Docker öffnen
                </Link>
              )}
            </p>
          )}
        </div>
      )}

      {/* Handy: Karten statt Tabelle (components/cardTable.ts); die Rollen erhalten die Tabelle für Vorlese-Programme. */}
      {rows && rows.length > 0 && (
        <div className="overflow-x-auto">
          <table role="table" className={CARD_TABLE}>
            <thead role="rowgroup" className={CARD_HEAD}>
              <tr role="row" className="border-b border-white/10 text-left text-xs opacity-60">
                <th role="columnheader" className="w-8 py-1">
                  <span className="sr-only">Auswahl</span>
                </th>
                <th role="columnheader" className="py-1">Zeit</th>
                <th role="columnheader" className="py-1">Aktion</th>
                <th role="columnheader" className="py-1">Server</th>
                <th role="columnheader" className="py-1">Risiko</th>
                <th role="columnheader" className="py-1">Status</th>
                <th role="columnheader" className="py-1">Vorgeschlagen von</th>
                <th role="columnheader" className="py-1">Begründung des Vorschlagenden</th>
                <th role="columnheader" className="py-1">Aktionen</th>
              </tr>
            </thead>
            <tbody role="rowgroup" className={CARD_BODY}>
              {rows.map((a) => {
                const canDecide = hasPermission(`actions.approve:${a.risk}`);
                const source = canDecide && a.status === "proposed" ? gitSourceOf(a) : null;
                // Die Git-Quelle steht im eigenen Block oder ist nur für Personen mit Freigaberecht gedacht.
                const skipSource = a.action_type === GIT_APPLY_ACTION_TYPE && (source !== null || !canDecide);
                const entries = payloadEntries(a, skipSource ? "source" : undefined);
                const why = actionReason(a);
                const decided = a.status === "proposed" ? null : decidedByText(a);
                const overdue = isOverdue(a, nowMs);
                const shownStatus = overdue ? "expired" : a.status;
                const isFocus = a.id === focusId;
                return (
                  <tr role="row"
                    key={a.id}
                    data-testid={isFocus ? "focused-action" : undefined}
                    className={`${CARD_ROW} ${isFocus ? "bg-sky-500/10 outline outline-1 outline-sky-400/50" : "bg-white/5 sm:bg-transparent"}`}
                    ref={isFocus ? (el) => {
                      if (el && !focusScrolled.current) {
                        focusScrolled.current = true;
                        el.scrollIntoView?.({ block: "center" });
                      }
                    } : undefined}
                  >
                    <td role="cell" className="absolute right-0 top-0 sm:static sm:py-1.5 sm:pr-2">
                      {/* Nur Zeilen aus der Liste: die angeheftete Aktion aus dem Link zählt die Sammel-Freigabe nicht mit. */}
                      {a.status === "proposed" && canDecide && listedIds.has(a.id) && (
                        <label className="inline-flex items-center justify-center">
                          <input
                            type="checkbox"
                            checked={selected.has(a.id)}
                            disabled={anyBusy}
                            onChange={() => toggleSelected(a.id)}
                            aria-label={`Auswählen: ${actionTitle(a)} auf ${hostLabel(a.host_id)}`}
                            className="h-4 w-4"
                          />
                        </label>
                      )}
                    </td>
                    <td role="cell" data-label="Zeit" className={`${CARD_CELL} py-1.5 opacity-70`}>{new Date(a.created_at).toLocaleString("de-DE")}</td>
                    <td role="cell" className={`${CARD_CELL_PLAIN} order-first py-1.5 pr-10 sm:pr-0`}>
                      {/* Die rohen Kennungen bleiben als Tooltip erreichbar, sobald Namen dastehen. */}
                      <span className="font-medium sm:font-normal" title={actionTitle(a) !== rawActionTitle(a) ? rawActionTitle(a) : undefined}>{actionTitle(a)}</span>
                      {commandOf(a) !== null ? (
                        <pre
                          data-testid={`command-${a.id}`}
                          className="mt-1 max-h-40 max-w-md overflow-auto whitespace-pre-wrap break-all rounded bg-black/30 p-1.5 font-mono text-xs"
                        >
                          {visibleCommand(commandOf(a) ?? "")}
                        </pre>
                      ) : (
                        a.payload_hidden && <p className="mt-1 max-w-xs break-words text-xs opacity-70">{COMMAND_HIDDEN_HINT}</p>
                      )}
                      {entries.length > 0 && (
                        <dl data-testid={`payload-${a.id}`} className="mt-1 max-w-md space-y-1 text-xs">
                          {entries.map(({ field, name, value }) => (
                            <div key={field}>
                              <dt className="max-h-40 overflow-auto break-all opacity-70">{name}</dt>
                              <dd className="max-h-40 overflow-auto whitespace-pre-wrap break-all">{value}</dd>
                            </div>
                          ))}
                        </dl>
                      )}
                      {source && (
                        <dl className="mt-1 max-w-md space-y-1 text-xs">
                          <div><dt className="opacity-70">Git-Repository</dt><dd className="break-all">{source.url}</dd></div>
                          <div><dt className="opacity-70">Branch oder Tag</dt><dd className="break-all">{source.ref}</dd></div>
                          <div><dt className="opacity-70">Compose-Datei</dt><dd className="whitespace-pre-wrap break-all">{source.path}</dd></div>
                        </dl>
                      )}
                      {a.action_type === SAVE_ACTION_TYPE && a.status === "proposed" && a.host_id && typeof a.payload?.project === "string"
                        && (canDecide || (a.proposed_by_type === "user" && a.proposed_by_id === me?.id)) && (
                        <SaveProposalView hostId={a.host_id} project={a.payload.project} actionId={a.id} />
                      )}
                    </td>
                    <td role="cell" data-label="Server" className={`${CARD_CELL} py-1.5`}>{hostLabel(a.host_id)}</td>
                    <td role="cell" data-label="Risiko" className={`${CARD_CELL} py-1.5 opacity-70`} title={a.risk}>{RISK_LABEL[a.risk] ?? a.risk}</td>
                    <td role="cell" data-label="Status" className={`${CARD_CELL} py-1.5`}>
                      <span className={`rounded border px-1.5 py-0.5 text-xs ${STATUS_CLASS[shownStatus] ?? "bg-white/10 opacity-70"}`}>
                        {STATUS_LABEL[shownStatus] ?? shownStatus}
                      </span>
                      {why && (
                        <p className={`mt-1 max-w-xs break-words text-xs ${describeActionOutcome(a).tone === "error" ? "text-red-300" : "opacity-70"}`}>
                          {why}
                        </p>
                      )}
                      {a.output_hidden && (
                        <p className="mt-1 max-w-xs break-words text-xs opacity-70">{OUTPUT_HIDDEN_HINT}</p>
                      )}
                      {decided && (
                        <p className="mt-1 max-w-xs break-words text-xs opacity-70" title={decided.title}>
                          {decided.text}
                        </p>
                      )}
                      {a.status === "proposed" && (() => {
                        const expiry = expiryText(a.expires_at, nowMs);
                        return expiry && (
                          <p
                            className={`mt-1 text-xs ${expiry.soon ? "text-amber-300" : "opacity-60"}`}
                            title={a.expires_at ? `Danach kann der Vorschlag nicht mehr bestätigt werden (${new Date(a.expires_at).toLocaleString("de-DE")}).` : undefined}
                            data-testid={`expires-${a.id}`}
                          >
                            {expiry.text}
                          </p>
                        );
                      })()}
                    </td>
                    <td role="cell" data-label="Vorgeschlagen von" className={`${CARD_CELL} py-1.5 opacity-70`}>
                      {/* Die rohe Kennung bleibt als Tooltip erreichbar (z. B. zum Nachschlagen im Protokoll). */}
                      <span className="break-words" title={`${a.proposed_by_type}/${a.proposed_by_id}`}>
                        {proposedByText(a)}
                      </span>
                    </td>
                    <td role="cell" data-label="Begründung des Vorschlagenden" className={`${CARD_CELL} py-1.5 opacity-70`}>{visibleCommand(a.reason)}</td>
                    <td role="cell" className={`${CARD_CELL_PLAIN} py-1.5`}>
                      {a.status === "proposed" && (
                        <div className="flex flex-wrap gap-1.5">
                          {!overdue && (
                            <>
                              <button
                                type="button"
                                disabled={busyIds.has(a.id) || bulkBusy || !canDecide}
                                title={canDecide ? undefined : `Berechtigung 'actions.approve:${a.risk}' fehlt.`}
                                onClick={() => void approve(a)}
                                className="rounded bg-emerald-500/20 px-2 py-1 text-xs hover:bg-emerald-500/30 disabled:opacity-40"
                              >
                                Bestätigen
                              </button>
                              <button
                                type="button"
                                disabled={busyIds.has(a.id) || bulkBusy || !canDecide}
                                onClick={() => void reject(a)}
                                className="rounded bg-red-500/20 px-2 py-1 text-xs hover:bg-red-500/30 disabled:opacity-40"
                              >
                                Ablehnen
                              </button>
                            </>
                          )}
                          <button
                            type="button"
                            disabled={busyIds.has(a.id) || bulkBusy || !canDecide}
                            onClick={() => void dismiss(a)}
                            className="rounded bg-white/10 px-2 py-1 text-xs hover:bg-white/20 disabled:opacity-40"
                          >
                            Verwerfen
                          </button>
                        </div>
                      )}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
