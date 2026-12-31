/**
 * Einstellungen → Erweiterungen → <Erweiterung>: Formular aus dem Schema der Erweiterung, darunter die
 * Verbindungskarte: Zugangsdaten (Tokens, Passwörter), die nur gesetzt, ersetzt oder entfernt, nie wieder angezeigt
 * werden, und der Verbindungstest.
 */
import { AlertTriangle, ArrowLeft, CheckCircle2, KeyRound, Lock, RotateCcw, Send, XCircle, Zap } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { Link, useLocation, useNavigate, useParams } from "react-router-dom";

import { GuideLink } from "../../components/GuideLink";
import { Icon } from "../../components/Icon";
import { LoadError } from "../../components/LoadError";
import { api, ApiError } from "../../lib/api";
import { CANCELLED, withConfirmation } from "../../lib/confirmation";
import { EXTENSION_GUIDE } from "../../lib/docs";
import { confirmExtensionPermissions, extensionEnablePayload } from "../../lib/extensionPermissions";
import { sameTarget } from "../../lib/targetAddress";
import { confirmDialog, useDialogsStore } from "../../state/dialogs";
import { useAuthStore } from "../../state/auth";
import { useEdition } from "../../state/edition";
import { QrLinkCard } from "./QrLinkCard";
import { SchemaFields, schemaVisible, validateValues, type JsonSchema } from "./SchemaForm";
import { Badge, Button, Card, ExtensionStateBadge, NoticeLine, errorText, inputClass, type Notice } from "./ui";

interface SecretSlot {
  label: string;
  title: string;
  description: string | null;
  item: string | null;
  is_set: boolean;
  optional?: boolean;
  target_revision?: string | null;
}

type RemoveError = { label: string; message: string };

interface TestResultData {
  ok: boolean;
  message: string;
  details?: { name: string; ok: boolean; message: string }[] | null;
  latency_ms?: number;
  model?: string;
  models?: { value: string; label: string }[];
  models_error?: string | null;
}

interface ExtSettings {
  schema: (JsonSchema & { "x-secrets"?: unknown }) | null;
  values: Record<string, unknown>;
  secrets: SecretSlot[];
  /** Nur nach dem Speichern: Geheimnisse, die wegen einer geänderten Adresse gelöscht wurden. */
  secrets_cleared?: string[];
}

interface ExtInfo {
  id: string;
  name: string | null;
  description: string | null;
  icon: string | null;
  state: string;
  pending_permissions?: string[];
  unavailable?: boolean;
  version: string;
  needs_setup?: boolean;
  setup_reasons?: string[];
  last_test?: { ok: boolean; message: string; at?: string } | null;
}

/**
 * Nur das, was in diesem Formular geändert wurde: Gespeichertes, das hier unverändert blieb (auch in einem anderen
 * Tab oder von jemand anderem inzwischen geändert), wird nicht überschrieben. Ein entferntes Feld geht als `null`
 * (der Server nimmt den Wert dann heraus).
 */
function changedValues(schema: JsonSchema | null, saved: Record<string, unknown>, current: Record<string, unknown>) {
  const out: Record<string, unknown> = {};
  for (const key of new Set([...Object.keys(saved), ...Object.keys(current)])) {
    const field = schema?.properties?.[key];
    if (field?.["x-hidden"] || schema && !schemaVisible(field?.["x-visible-when"], schema, current)) continue;
    if (JSON.stringify(saved[key]) === JSON.stringify(current[key])) continue;
    out[key] = current[key] === undefined ? null : current[key];
  }
  return out;
}

/** Labels eines Listeneintrags wie im Kern: mit dem Namen, wie er gespeichert ist, und ohne Leerzeichen am Rand. */
function itemSecretLabels(template: string, item: Record<string, unknown>): string[] {
  const name = String(item.name ?? "");
  return [...new Set([name, name.trim()])].filter(Boolean).map((n) => template.replace("{name}", n));
}

function slotOfTemplate(template: string, slot: { label: string; item?: string | null }): boolean {
  const [before, after = ""] = template.split("{name}");
  const { label } = slot;
  if (!slot.item || label.length < before.length + after.length || !label.startsWith(before) || !label.endsWith(after)) return false;
  return label.slice(before.length, label.length - after.length).trim() === slot.item;
}

interface SecretSpec {
  label: string;
  per_item?: string;
  "x-secret-bound-to"?: string[];
  "x-visible-when"?: Record<string, unknown>;
}

function pathValue(values: unknown, path: string): unknown {
  let cur = values;
  for (const part of path.split(".")) {
    if (cur === null || typeof cur !== "object" || Array.isArray(cur)) return undefined;
    cur = (cur as Record<string, unknown>)[part];
  }
  return cur;
}

function pathDefault(node: JsonSchema | undefined, path: string): unknown {
  let cur = node;
  for (const part of path.split(".")) cur = cur?.properties?.[part];
  return cur?.default;
}

function isEmptyTarget(value: unknown): boolean {
  return value === undefined || value === null || value === "" || (typeof value === "object" && Object.keys(value as object).length === 0);
}

/** Das Ziel hinter einem Pfad: der Wert, sonst der Standardwert aus dem Schema; leer ist immer `""`. */
function targetAt(node: JsonSchema | undefined, values: unknown, path: string): unknown {
  const value = pathValue(values, path) ?? pathDefault(node, path);
  return isEmptyTarget(value) ? "" : value;
}

/** Jede Änderung eines gebundenen Felds zählt, auch eine erste Adresse (leer -> Wert), wie im Backend. */
function targetMoved(node: JsonSchema | undefined, path: string, before: unknown, after: unknown): boolean {
  return !sameTarget(targetAt(node, before, path), targetAt(node, after, path));
}

/** Warum der Server ein Geheimnis beim Speichern löscht: Das Ziel zog um oder fiel weg, oder der Name ist doppelt. */
type ClearReason = "moved" | "twice";

/**
 * Welche Zugangsdaten der Server beim Speichern dieses Formulars löschen würde (gleiche Regel wie im Backend): weil sich
 * die Adresse geändert hat, zu der sie gehören, der Eintrag wegfiel oder sein Name doppelt vorkommt. Wer in diesem
 * Zustand erst das neue Token einträgt und dann speichert, verlöre es sofort wieder.
 */
function pendingSecretClears(schema: (JsonSchema & { "x-secrets"?: unknown }) | null, saved: Record<string, unknown>, current: Record<string, unknown>): Map<string, ClearReason> {
  const out = new Map<string, ClearReason>();
  const specs = Array.isArray(schema?.["x-secrets"]) ? (schema["x-secrets"] as SecretSpec[]) : [];
  for (const spec of specs) {
    if (schema && !schemaVisible(spec["x-visible-when"], schema, current)) continue;
    const bound = (spec["x-secret-bound-to"] ?? []).filter((p) => typeof p === "string" && p);
    if (bound.length === 0) continue;
    if (spec.per_item) {
      const itemSchema = schema?.properties?.[spec.per_item]?.items;
      const items = (v: unknown) => (Array.isArray(v) ? (v as Record<string, unknown>[]) : []).filter((i) => i && typeof i === "object");
      const nameOf = (i: Record<string, unknown>) => String(i.name ?? "").trim();
      const names = items(current[spec.per_item]).map(nameOf);
      const now = new Map(items(current[spec.per_item]).map((i) => [nameOf(i), i] as const));
      for (const item of items(saved[spec.per_item])) {
        const name = nameOf(item);
        if (!name) continue;
        const labels = itemSecretLabels(spec.label, item);
        if (names.indexOf(name) !== names.lastIndexOf(name)) {
          for (const label of labels) out.set(label, "twice");
          continue;
        }
        const after = now.get(name);
        if (after === undefined || bound.some((p) => targetMoved(itemSchema, p, item, after))) {
          for (const label of labels) out.set(label, "moved");
        }
      }
    } else if (bound.some((p) => targetMoved(schema ?? undefined, p, saved, current))) {
      out.set(spec.label, "moved");
    }
  }
  return out;
}

/**
 * Zugangsdaten, die an Felder gebunden sind, die gespeichert noch alle leer sind: Sie gehören zu keinem Server, der
 * Server nimmt sie erst an, wenn die Adresse gespeichert ist (409).
 */
function secretsWithoutTarget(schema: (JsonSchema & { "x-secrets"?: unknown }) | null, saved: Record<string, unknown>): Set<string> {
  const out = new Set<string>();
  const specs = Array.isArray(schema?.["x-secrets"]) ? (schema["x-secrets"] as SecretSpec[]) : [];
  for (const spec of specs) {
    const bound = (spec["x-secret-bound-to"] ?? []).filter((p) => typeof p === "string" && p);
    if (bound.length === 0) continue;
    const missing = (node: JsonSchema | undefined, values: unknown) => bound.every((p) => sameTarget(targetAt(node, values, p), ""));
    if (spec.per_item) {
      const itemSchema = schema?.properties?.[spec.per_item]?.items;
      const list = saved[spec.per_item];
      for (const item of Array.isArray(list) ? (list as Record<string, unknown>[]) : []) {
        const name = item && typeof item === "object" ? String(item.name ?? "").trim() : "";
        if (name && missing(itemSchema, item)) for (const label of itemSecretLabels(spec.label, item)) out.add(label);
      }
    } else if (missing(schema ?? undefined, saved)) {
      out.add(spec.label);
    }
  }
  return out;
}

export function ExtensionConfigPage(): JSX.Element {
  const { extId = "" } = useParams();
  return <ExtensionConfig key={extId} extId={extId} />;
}

function ExtensionConfig({ extId }: { extId: string }) {
  const edition = useEdition();
  const canManage = useAuthStore((s) => s.hasPermission("extensions.manage"));
  const navigate = useNavigate();
  const location = useLocation();
  const [loadedInfo, setInfo] = useState<ExtInfo | null>(null);
  const info = loadedInfo?.id === extId ? loadedInfo : null;
  const [infoError, setInfoError] = useState<string | null>(null);
  const infoRequest = useRef(0);
  const [data, setData] = useState<ExtSettings | null>(null);
  const [values, setValues] = useState<Record<string, unknown>>({});
  const [busy, setBusy] = useState(false);
  const [enabling, setEnabling] = useState(false);
  const [notice, setNotice] = useState<Notice>(null);
  const [removeError, setRemoveError] = useState<RemoveError | null>(null);
  // Zählt die gespeicherten Stände: danach rechnet die Erweiterung den QR-Code (`x-qr-url`) neu.
  const [saves, setSaves] = useState(0);
  // Die Erweiterung, deren Seite gerade offen ist (`null`: Seite verlassen). Eine Antwort, die erst nach dem Verlassen
  // oder nach dem Wechsel auf eine andere Erweiterung ankommt, ändert nichts mehr und leitet vor allem nicht mehr um.
  const openExt = useRef<string | null>(null);
  const enableDialog = useRef<ReturnType<typeof useDialogsStore.getState>["confirmPending"]>(null);
  const pendingSecretChanges = useRef<Map<string, { slot: SecretSlot; isSet: boolean }> | null>(null);
  const stillOpen = (id: string) => openExt.current === id;
  // Die Adresse von jetzt, nicht die vom Zeitpunkt der Anfrage (Abfrage und Anker für die Weiterleitung).
  const here = useRef(location);
  here.current = location;

  const refreshInfo = () => {
    const request = ++infoRequest.current;
    setInfoError(null);
    return api.get<ExtInfo>(`/extensions/${extId}`)
      .then((loaded) => {
        if (!stillOpen(extId) || request !== infoRequest.current) return;
        // Die Adresse nennt eine alte Kennung der Erweiterung (Lesezeichen, alter Link): die Seite lebt unter der
        // heutigen. Ersetzend, damit „Zurück“ nicht wieder auf die alte Adresse führt; alle Aufrufe darunter laufen
        // dann mit der heutigen Kennung.
        if (loaded.id && loaded.id !== extId) {
          const { search, hash } = here.current;
          navigate({ pathname: `/settings/extensions/${encodeURIComponent(loaded.id)}`, search, hash }, { replace: true });
        } else {
          setInfo(loaded);
        }
      })
      .catch((err: unknown) => {
        if (!stillOpen(extId) || request !== infoRequest.current) return;
        setInfo(null);
        setInfoError(errorText(err));
      });
  };

  useEffect(() => {
    openExt.current = extId;
    setRemoveError(null);
    refreshInfo();
    api.get<ExtSettings>(`/extensions/${extId}/settings`)
      .then((d) => { if (stillOpen(extId)) { setData(d); setValues(d.values); } })
      .catch((err: unknown) => { if (stillOpen(extId)) setNotice({ kind: "error", text: errorText(err) }); });
    return () => {
      openExt.current = null;
      const dialogs = useDialogsStore.getState();
      if (enableDialog.current && dialogs.confirmPending === enableDialog.current) dialogs.settleConfirm(false);
    };
  }, [extId]);

  const dirty = data !== null && JSON.stringify(values) !== JSON.stringify(data.values);
  const formErrors = data?.schema?.properties ? validateValues(data.schema, values) : [];
  const pendingClears = data ? pendingSecretClears(data.schema, data.values, values) : new Map<string, ClearReason>();
  const noTarget = data ? secretsWithoutTarget(data.schema, data.values) : new Set<string>();
  const pendingTitles = (reason: ClearReason) => uniqueSlots(data?.secrets ?? [])
    .filter((slot) => pendingClears.get(slot.label) === reason && slot.is_set)
    .map(slotTitle);
  const pendingMoved = pendingTitles("moved");
  const pendingTwice = pendingTitles("twice");

  async function save() {
    const secretChanges: NonNullable<typeof pendingSecretChanges.current> = new Map();
    pendingSecretChanges.current = secretChanges;
    setBusy(true);
    setNotice(null);
    try {
      const changed = changedValues(data?.schema ?? null, data?.values ?? {}, values);
      // Löscht die Änderung hinterlegte Zugangsdaten, fragt der Server nach Passwort und gegebenenfalls Code.
      const d = await withConfirmation((confirmation) =>
        api.put<ExtSettings>(`/extensions/${extId}/settings`, { values: changed, ...confirmation }),
      );
      if (!stillOpen(extId) || d === CANCELLED) return;
      // Ein Fehler, der erst während des Speicherns auftritt, bleibt sichtbar.
      setRemoveError((current) => current === removeError ? null : current);
      setData({
        ...d,
        secrets: d.secrets.map((slot) => {
          const change = secretChanges.get(slot.label);
          if (!change || (change.slot.target_revision ?? null) !== (slot.target_revision ?? null)
            || d.secrets_cleared?.includes(slot.label)) return slot;
          return { ...slot, is_set: change.isSet };
        }),
      });
      setValues(d.values);
      setSaves((n) => n + 1);
      const clearedBy = (reason: ClearReason) => (d.secrets_cleared ?? [])
        .filter((label) => (pendingClears.get(label) ?? "moved") === reason)
        .map((label) => {
          const slot = d.secrets.find((x) => x.label === label);
          return slot ? slotTitle(slot) : label;
        });
      const moved = clearedBy("moved");
      const twice = clearedBy("twice");
      setNotice({
        kind: "ok",
        text: [
          "Einstellungen gespeichert.",
          moved.length > 0 && `Weil sich eine Adresse oder ein Name geändert hat oder ein Eintrag wegfiel, wurden diese Zugangsdaten gelöscht: ${moved.join(", ")}. Bitte neu eintragen.`,
          twice.length > 0 && `Weil ein Name mehrfach vorkommt, wurden diese Zugangsdaten gelöscht: ${twice.join(", ")}. Erst jedem Eintrag einen eigenen Namen geben, danach neu eintragen.`,
        ].filter(Boolean).join(" "),
      });
      refreshInfo();
    } catch (err) {
      if (stillOpen(extId)) setNotice({ kind: "error", text: errorText(err) });
    } finally {
      if (pendingSecretChanges.current === secretChanges) pendingSecretChanges.current = null;
      setBusy(false);
    }
  }

  async function enableModule() {
    if (!info) return;
    const confirmation = confirmExtensionPermissions(name, info.pending_permissions);
    if (info.pending_permissions?.length) enableDialog.current = useDialogsStore.getState().confirmPending;
    const confirmed = await confirmation;
    enableDialog.current = null;
    if (!confirmed || !stillOpen(extId)) return;
    setEnabling(true);
    setNotice(null);
    try {
      const updated = await api.post<ExtInfo>(
        `/extensions/${encodeURIComponent(extId)}/enable`, extensionEnablePayload(info.pending_permissions),
      );
      if (!stillOpen(extId)) return;
      if (updated?.state) setInfo((current) => (current ? { ...current, ...updated } : updated));
      if (updated?.state === "enabled") {
        setNotice({ kind: "ok", text: `„${info?.name ?? extId}“ eingeschaltet.` });
      } else {
        setNotice({ kind: "error", text: `„${info?.name ?? extId}“ ließ sich nicht einschalten.` });
      }
      refreshInfo();
    } catch (err) {
      if (!stillOpen(extId)) return;
      setNotice({ kind: "error", text: errorText(err) });
      if (err instanceof ApiError && err.status === 409) await refreshInfo();
    } finally {
      setEnabling(false);
    }
  }

  const name = info?.name ?? extId;
  const canEnableHere = !edition.choose_modules && canManage && info !== null && !info.unavailable && (info.state === "disabled" || info.state === "error");

  return (
    <div>
      {edition.choose_modules && <Link to="/settings/extensions" className="mb-4 inline-flex items-center gap-1.5 text-xs text-white/50 hover:text-white">
        <ArrowLeft size={13} /> Alle Erweiterungen
      </Link>}
      <div className="mb-6 flex flex-wrap items-start justify-between gap-3">
        <div className="flex items-start gap-3">
          <span className="grid h-11 w-11 flex-none place-items-center rounded-xl bg-white/[0.06] text-[var(--color-accent)]">
            <Icon name={info?.icon} size={20} />
          </span>
          <div>
            <h2 className="flex items-center gap-2 text-xl font-semibold tracking-tight">
              {name}
              {info && <ExtensionStateBadge state={info.state} unavailable={info.unavailable} />}
            </h2>
            {info?.description && <p className="mt-1 max-w-2xl text-sm text-white/55">{info.description}</p>}
            {extId && EXTENSION_GUIDE[extId] && (
              <p className="mt-1 text-xs text-white/55">
                <GuideLink section={EXTENSION_GUIDE[extId]} testId="extension-guide">Anleitung zu „{name}“</GuideLink>
              </p>
            )}
          </div>
        </div>
        <div className="flex gap-2">
          {canEnableHere && (
            <Button variant="primary" busy={enabling} disabled={busy} onClick={() => void enableModule()}>Einschalten</Button>
          )}
          <Button variant="ghost" disabled={!dirty || busy} onClick={() => data && setValues(data.values)}><RotateCcw size={14} /> Verwerfen</Button>
          <Button variant="primary" busy={busy} disabled={!dirty || formErrors.length > 0} title={formErrors.length > 0 ? "Erst die markierten Felder korrigieren." : undefined} onClick={() => void save()}>Speichern</Button>
        </div>
      </div>
      <NoticeLine notice={notice} />
      {infoError !== null && <LoadError what="Der Modulstatus" error={infoError} onRetry={refreshInfo} />}
      {info?.needs_setup && info.state === "enabled" && <SetupBanner reasons={info.setup_reasons ?? []} />}
      {pendingMoved.length > 0 && (
        <p role="status" className="mb-4 flex items-start gap-2 rounded-lg border border-amber-500/30 bg-amber-500/10 px-3 py-2 text-sm text-amber-100">
          <AlertTriangle size={16} className="mt-0.5 flex-none" />
          <span>Du hast eine Adresse oder einen Namen geändert oder einen Eintrag entfernt. Beim Speichern werden diese Zugangsdaten gelöscht, danach trägst du sie neu ein: {pendingMoved.join(", ")}.</span>
        </p>
      )}
      {pendingTwice.length > 0 && (
        <p role="status" className="mb-4 flex items-start gap-2 rounded-lg border border-amber-500/30 bg-amber-500/10 px-3 py-2 text-sm text-amber-100">
          <AlertTriangle size={16} className="mt-0.5 flex-none" />
          <span>Ein Name kommt mehrfach vor. Beim Speichern werden diese Zugangsdaten gelöscht: {pendingTwice.join(", ")}. Gib jedem Eintrag einen eigenen Namen und trage sie danach neu ein.</span>
        </p>
      )}
      {formErrors.length > 0 && (
        <p role="alert" className="mb-4 flex items-start gap-2 rounded-lg border border-red-500/30 bg-red-500/10 px-3 py-2 text-sm text-red-200">
          <AlertTriangle size={16} className="mt-0.5 flex-none" />
          <span>Zum Speichern bitte korrigieren: {formErrors.join(" · ")}</span>
        </p>
      )}

      {!data ? (
        !notice && <p className="text-sm text-white/50">Lade …</p>
      ) : !data.schema?.properties ? (
        <Card><p className="text-sm text-white/55">Diese Erweiterung hat keine Einstellungen.</p></Card>
      ) : (
        <>
          <Card title="Einstellungen">
            <SchemaFields schema={data.schema} values={values} onChange={setValues} />
          </Card>
          {info?.state && data.schema["x-qr-url"] && (
            <QrLinkCard path={data.schema["x-qr-url"]} enabled={info.state === "enabled"} reloadKey={saves} unsaved={dirty} />
          )}
          <ConnectionCard
            extId={extId}
            slots={data.secrets}
            schema={data.schema}
            values={values}
            state={info?.state}
            dirty={dirty}
            pendingClears={pendingClears}
            noTarget={noTarget}
            lastTest={info?.last_test ?? null}
            removeError={removeError}
            onSecretChanged={(slot, isSet) => {
              if (!stillOpen(extId)) return;
              pendingSecretChanges.current?.set(slot.label, { slot, isSet });
              const matchesSlot = (candidate: SecretSlot) => candidate.label === slot.label
                && (candidate.target_revision ?? null) === (slot.target_revision ?? null);
              setData((current) => {
                if (!current?.secrets.some(matchesSlot)) return current;
                return {
                  ...current,
                  secrets: current.secrets.map((s) => (matchesSlot(s) ? { ...s, is_set: isSet } : s)),
                };
              });
              refreshInfo();
            }}
            onRemoveError={(error) => { if (stillOpen(extId)) setRemoveError(error); }}
            onTested={refreshInfo}
          />
          {dirty && (data.schema as { "x-secrets"?: { per_item?: string }[] })["x-secrets"]?.some((s) => s.per_item) && (
            <p className="text-xs text-white/45">Neue Einträge zuerst speichern, danach kann das zugehörige Geheimnis hinterlegt werden.</p>
          )}
        </>
      )}
    </div>
  );
}

function SetupBanner({ reasons }: { reasons: string[] }) {
  return (
    <div role="status" className="mb-5 rounded-lg border border-amber-500/30 bg-amber-500/10 px-4 py-3 text-sm text-amber-100">
      <p className="flex items-center gap-2 font-medium"><AlertTriangle size={16} /> Einrichtung nötig</p>
      {reasons.length > 0 && (
        <ul className="mt-1.5 list-disc space-y-0.5 pl-6 text-amber-100/85">
          {reasons.map((r) => <li key={r}>{r}</li>)}
        </ul>
      )}
    </div>
  );
}

function ConnectionCard({
  extId, slots, schema, values, state, dirty, pendingClears, noTarget, lastTest, removeError, onSecretChanged, onRemoveError, onTested,
}: {
  extId: string;
  slots: SecretSlot[];
  schema: JsonSchema;
  values: Record<string, unknown>;
  state: string | undefined;
  dirty: boolean;
  pendingClears: Map<string, ClearReason>;
  noTarget: Set<string>;
  lastTest: { ok: boolean; message: string } | null;
  removeError: RemoveError | null;
  onSecretChanged: (slot: SecretSlot, isSet: boolean) => void;
  onRemoveError: (error: RemoveError | null) => void;
  onTested: () => void;
}) {
  const canSendMessage = schema["x-test-message"] === true;
  const [running, setRunning] = useState<"connection" | "message" | null>(null);
  const [result, setResult] = useState<TestResultData | null>(null);
  const [failure, setFailure] = useState<string | null>(null);
  const [target, setTarget] = useState("primary");
  const testUrl = schema["x-connection-test-url"];
  const targets = schema["x-connection-test-targets"] ?? [];
  const validTestUrl = !testUrl || (testUrl.startsWith(`/ext/${encodeURIComponent(extId)}/`) && !/[\\%?#\s\u0000-\u001f\u007f]/.test(testUrl) && !testUrl.split("/").some((part) => part === "." || part === ".."));
  const specs = (schema as JsonSchema & { "x-secrets"?: SecretSpec[] })["x-secrets"] ?? [];
  const visibleSlots = uniqueSlots(slots).filter((slot) => {
    const spec = specs.find((entry) => (entry.per_item ? slotOfTemplate(entry.label, slot) : entry.label === slot.label));
    return schemaVisible(spec?.["x-visible-when"], schema, values);
  });
  useEffect(() => { setResult(null); setFailure(null); }, [values, slots]);
  const shown = dirty ? null : result ?? (lastTest && !failure ? { ok: lastTest.ok, message: lastTest.message, details: null, earlier: true } : null);
  const blocked = !state ? null : state !== "enabled" ? "Erst die Erweiterung einschalten, dann lässt sich testen." : dirty ? "Erst speichern, dann testen: Getestet wird der gespeicherte Stand." : !validTestUrl ? "Die Testadresse der Erweiterung ist ungültig." : null;
  const disabled = !state || blocked !== null || running !== null;

  async function run(mode: "connection" | "message") {
    setRunning(mode);
    setResult(null);
    setFailure(null);
    try {
      if (!validTestUrl) return;
      const path = mode === "connection" && testUrl ? `${testUrl}?which=${encodeURIComponent(target)}` : `/extensions/${extId}/test`;
      setResult(await api.post<TestResultData>(path, testUrl && mode === "connection" ? undefined : { mode }));
      onTested();
    } catch (err) {
      setFailure(errorText(err));
    } finally {
      setRunning(null);
    }
  }

  return (
    <Card
      title="Verbindung"
      description={visibleSlots.length > 0 ? "Zugangsdaten werden verschlüsselt gespeichert und nie wieder angezeigt. Zum Ändern einfach ersetzen." : "Prüft, ob die gespeicherten Einstellungen funktionieren."}
    >
      {removeError && !visibleSlots.some((slot) => slot.label === removeError.label) && (
        <NoticeLine notice={{ kind: "error", text: removeError.message }} />
      )}
      {visibleSlots.length > 0 && (
        <div className="divide-y divide-white/[0.06]">
          {visibleSlots.map((slot) => (
            <SecretRow
              key={`${slot.label}:${slot.target_revision ?? ""}`}
              extId={extId}
              slot={slot}
              lockedHint={lockedHintFor(pendingClears.get(slot.label)) ?? (noTarget.has(slot.label) ? NO_TARGET_HINT : null)}
              removeError={removeError?.label === slot.label ? removeError.message : null}
              onChanged={onSecretChanged}
              onRemoveError={(message) => onRemoveError(message === null ? null : { label: slot.label, message })}
            />
          ))}
        </div>
      )}
      <div className={visibleSlots.length > 0 ? "mt-4 border-t border-white/[0.06] pt-4" : ""}>
        {testUrl && <p className="mb-2 text-xs text-white/50">Der Test sendet eine kurze Anfrage mit den gespeicherten Einstellungen. Die Modellliste wird separat geladen.</p>}
        <div className="flex flex-wrap items-center gap-2">
          {testUrl && targets.length > 0 && (
            <label className="text-xs text-white/60">
              <span className="mr-2">Server für den Test</span>
              <select className={`${inputClass} w-auto`} value={target} disabled={running !== null} onChange={(e) => { setTarget(e.target.value); setResult(null); setFailure(null); }}>
                {targets.map((item) => <option key={item.value} value={item.value}>{item.label}</option>)}
              </select>
            </label>
          )}
          <Button variant="primary" busy={running === "connection"} disabled={disabled} onClick={() => void run("connection")}>
            <Zap size={14} /> Verbindung testen
          </Button>
          {canSendMessage && (
            <Button busy={running === "message"} disabled={disabled} onClick={() => void run("message")}>
              <Send size={14} /> Testnachricht senden
            </Button>
          )}
          {blocked && <span className="text-xs text-white/50">{blocked}</span>}
        </div>
        {failure && <TestResultBox ok={false} message={failure} />}
        {shown && !failure && (
          <TestResultBox {...shown} details={shown.details ?? undefined} earlier={"earlier" in shown} />
        )}
      </div>
    </Card>
  );
}

function TestResultBox({ ok, message, details, earlier, latency_ms, model, models, models_error }: Omit<TestResultData, "details"> & { details?: TestResultData["details"]; earlier?: boolean }) {
  return (
    <div
      role={ok ? "status" : "alert"}
      data-testid="test-result"
      className={`mt-3 rounded-lg border px-3 py-2.5 text-sm ${ok ? "border-emerald-500/30 bg-emerald-500/10 text-emerald-100" : "border-red-500/30 bg-red-500/10 text-red-100"}`}
    >
      <p className="flex items-start gap-2">
        {ok ? <CheckCircle2 size={16} className="mt-0.5 flex-none" /> : <XCircle size={16} className="mt-0.5 flex-none" />}
        <span>{earlier && <span className="mr-1 text-xs opacity-70">Letzter Test:</span>}{message}</span>
      </p>
      {latency_ms !== undefined && <p className="mt-1 text-xs">Antwortzeit: {Math.round(latency_ms)} ms{model ? ` · Modell: ${model}` : ""}</p>}
      {models && models.length > 0 && <p className="mt-2 text-xs">Verfügbare Modelle: {models.map((item) => item.label).join(", ")}</p>}
      {models_error && <p className="mt-2 text-xs">Modellliste nicht verfügbar: {models_error}</p>}
      {details && details.length > 0 && (
        <ul className="mt-2 space-y-1 border-t border-white/10 pt-2 text-[13px]">
          {details.map((d) => (
            <li key={d.name} className="flex items-start gap-2">
              {d.ok ? <CheckCircle2 size={13} className="mt-0.5 flex-none text-emerald-300" /> : <XCircle size={13} className="mt-0.5 flex-none text-red-300" />}
              <span><span className="font-medium">{d.name}:</span> {d.message}</span>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

const LOCKED_HINT = "Erst die Einstellungen mit der neuen Adresse speichern, dann hier eintragen. Sonst wird der Wert beim Speichern gleich wieder gelöscht.";
const TWICE_HINT = "Dieser Name kommt mehrfach vor. Erst einen der Einträge umbenennen und die Einstellungen speichern, dann hier eintragen.";
const NO_TARGET_HINT = "Erst die Adresse eintragen und die Einstellungen speichern, dann hier die Zugangsdaten hinterlegen.";

function lockedHintFor(reason: ClearReason | undefined): string | null {
  return reason === "twice" ? TWICE_HINT : reason === "moved" ? LOCKED_HINT : null;
}

/** Bei einem doppelten Namen liefert der Server dasselbe Label mehrfach; es gibt nur ein Geheimnis dafür. */
function uniqueSlots(slots: SecretSlot[]): SecretSlot[] {
  return slots.filter((slot, index) => slots.findIndex((other) => other.label === slot.label) === index);
}

function slotTitle(slot: SecretSlot): string {
  return slot.title + (slot.item ? ` (${slot.item})` : "");
}

function SecretRow({ extId, slot, lockedHint, removeError, onChanged, onRemoveError }: {
  extId: string;
  slot: SecretSlot;
  lockedHint: string | null;
  removeError: string | null;
  onChanged: (slot: SecretSlot, isSet: boolean) => void;
  onRemoveError: (message: string | null) => void;
}) {
  const [value, setValue] = useState("");
  const [editing, setEditing] = useState(!slot.is_set);
  const [busy, setBusy] = useState<"save" | "remove" | null>(null);
  const [notice, setNotice] = useState<Notice>(null);
  const title = slot.item ? `${slot.title} – ${slot.item}` : slot.title;

  async function save() {
    const replacing = slot.is_set;
    setBusy("save");
    setNotice(null);
    try {
      // Ein gespeicherter Wert wird nur mit Passwort und gegebenenfalls Code ersetzt (wie auf der Seite Tresor).
      const done = await withConfirmation((confirmation) =>
        api.put(`/extensions/${extId}/secrets`, {
          label: slot.label, value, target_revision: slot.target_revision ?? undefined, ...confirmation,
        }),
      );
      if (done === CANCELLED) return;
      setValue("");
      setEditing(false);
      onChanged(slot, true);
      setNotice({ kind: "ok", text: replacing ? "Ersetzt." : "Gespeichert." });
    } catch (err) {
      setNotice({ kind: "error", text: errorText(err) });
    } finally {
      setBusy(null);
    }
  }

  async function remove() {
    const ok = await confirmDialog(
      `„${title}“ wirklich entfernen? Die Erweiterung kann sich danach nicht mehr damit anmelden, bis ein neuer Wert eingetragen ist.`,
      { danger: true, confirmLabel: "Entfernen" },
    );
    if (!ok) return;
    setBusy("remove");
    setNotice(null);
    onRemoveError(null);
    try {
      const query = new URLSearchParams({ label: slot.label });
      if (slot.target_revision) query.set("target_revision", slot.target_revision);
      const done = await withConfirmation((confirmation) =>
        api.delete(`/extensions/${extId}/secrets?${query}`, confirmation),
      );
      if (done === CANCELLED) return;
      setValue("");
      setEditing(true);
      onChanged(slot, false);
      setNotice({ kind: "ok", text: "Entfernt." });
    } catch (err) {
      onRemoveError(errorText(err));
    } finally {
      setBusy(null);
    }
  }

  return (
    <div className="py-3 first:pt-0 last:pb-0" data-testid={`secret-${slot.label}`}>
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="flex min-w-[14rem] flex-1 items-start gap-2.5">
          <Lock size={15} className="mt-0.5 text-white/40" />
          <div>
            <p className="text-sm">{title}</p>
            {slot.description && <p className="text-xs text-white/45">{slot.description}</p>}
          </div>
        </div>
        <div className="flex items-center gap-2">
          {slot.is_set ? <Badge tone="good">Hinterlegt</Badge> : slot.optional ? <Badge>Nicht gesetzt (optional)</Badge> : <Badge tone="warn">Fehlt</Badge>}
          {slot.is_set && !editing && (
            <>
              <Button onClick={() => setEditing(true)}>Ersetzen</Button>
              <Button variant="danger" busy={busy === "remove"} onClick={() => void remove()}>Entfernen</Button>
            </>
          )}
        </div>
      </div>
      <NoticeLine notice={notice} />
      <NoticeLine notice={removeError ? { kind: "error", text: removeError } : null} />
      {editing && lockedHint && <p className="mt-2 pl-6 text-xs text-amber-200/80">{lockedHint}</p>}
      {editing && (
        <div className="mt-2 flex gap-2 pl-6">
          <input
            type="password"
            autoComplete="new-password"
            aria-label={title}
            value={value}
            placeholder={slot.is_set ? "Neuer Wert" : "Wert eingeben"}
            onChange={(e) => setValue(e.target.value)}
            className={inputClass}
          />
          <Button
            variant="primary"
            busy={busy === "save"}
            disabled={!value || lockedHint !== null}
            title={lockedHint ?? undefined}
            onClick={() => void save()}
          ><KeyRound size={14} /> {slot.is_set ? "Ersetzen" : "Speichern"}</Button>
          {slot.is_set && <Button variant="ghost" onClick={() => { setEditing(false); setValue(""); }}>Abbrechen</Button>}
        </div>
      )}
    </div>
  );
}
