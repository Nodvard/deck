/**
 * Assistent, Schritt „Was willst du nutzen?“: die installierten Module als Kacheln mit Schalter.
 * Ein Klick schaltet das Modul ein oder aus (`POST /extensions/{id}/enable|disable`, dieselben
 * Endpunkte wie Einstellungen → Erweiterungen).
 *
 * Gruppe und Reihenfolge kommen aus dem Manifest der Module (`category`, `sort_order`, siehe
 * `lib/moduleGroups.ts`). Die Angaben, die ein Modul braucht
 * (Adressen, Zugangsdaten), kommen erst danach unter Einstellungen -> Erweiterungen -- die Kachel sagt es.
 */
import { AlertTriangle } from "lucide-react";
import { useEffect, useMemo, useState } from "react";

import { BetaBadge, BetaExplainer, isBeta } from "../../components/BetaBadge";
import { Icon } from "../../components/Icon";
import { api } from "../../lib/api";
import { extensionErrorText } from "../../lib/extensionError";
import { confirmExtensionPermissions, extensionEnablePayload } from "../../lib/extensionPermissions";
import { forEveryone, groupModules } from "../../lib/moduleGroups";
import { Button, NoticeLine, Toggle, errorText, type Notice } from "../settings/ui";
import { StepNav } from "./StepNav";

// Gruppen und Auswahl liegen in `lib/moduleGroups.ts` (dieselben unter Einstellungen → Erweiterungen).
export { forEveryone, groupModules };

interface ExtensionRow {
  id: string;
  state: string;
  name: string | null;
  description: string | null;
  icon: string | null;
  last_error: string | null;
  category?: string | null;
  sort_order?: number;
  /** `beta`: Abzeichen „Beta“; `stable` oder fehlend: nichts. */
  stage?: string;
  /** Nur bei eingeschalteten Modulen: Pflichtangaben fehlen. */
  needs_setup?: boolean;
  pending_permissions?: string[];
}

/**
 * Kurzfassung der Beschreibung für die Kachel: der erste Satz, und steht darin ein Doppelpunkt
 * („Virenschutz für alle Server: ClamAV-Scans, ...“), nur das davor. Abkürzungen wie „z. B.“ oder
 * „d. h.“ (Punkt nach einem Einzelbuchstaben) beenden keinen Satz. Der volle Text bleibt im Tooltip.
 */
export function shortDescription(text: string | null): string {
  if (!text) return "";
  let first = text;
  const ends = /[.!?](?=\s|$)/g;
  for (let m = ends.exec(text); m; m = ends.exec(text)) {
    const letterBefore = /\p{L}/u.test(text.charAt(m.index - 1));
    const singleLetter = m[0] === "." && letterBefore && !/\p{L}/u.test(text.charAt(m.index - 2));
    if (!singleLetter) {
      first = text.slice(0, m.index + 1);
      break;
    }
  }
  const colon = first.indexOf(": ");
  return colon >= 20 ? `${first.slice(0, colon)}.` : first;
}

/**
 * Für eine Ausgabe mit festen Modulen (Nodvard Dock): schaltet jedes installierte Modul ein, das aus ist. `false`, wenn
 * Rechte offen sind, die Liste nicht lädt oder ein Modul nicht startet.
 */
export async function switchOnAllModules(requiredModule: string): Promise<boolean> {
  try {
    const rows = forEveryone(await api.get<ExtensionRow[]>("/extensions"));
    const required = rows.find((r) => r.id === requiredModule);
    if (required?.state !== "enabled" && required?.state !== "disabled") return false;
    if (rows.some((r) => r.state === "error" || r.pending_permissions?.length)) return false;
    for (const ext of rows.filter((r) => r.state === "disabled")) {
      const result = await api.post<ExtensionRow>(`/extensions/${ext.id}/enable`);
      if (result?.state !== "enabled") return false;
    }
    return true;
  } catch {
    return false;
  }
}

export function ModulesStep({ onBack, onNext, requiredModule }: {
  onBack: () => void;
  onNext: () => void;
  requiredModule?: string;
}) {
  const [rows, setRows] = useState<ExtensionRow[] | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [notice, setNotice] = useState<Notice>(null);

  async function load() {
    setLoadError(null);
    try {
      setRows(await api.get<ExtensionRow[]>("/extensions"));
    } catch (err) {
      setRows(null);
      setLoadError(`Die Module konnten nicht geladen werden: ${errorText(err)}`);
    }
  }
  useEffect(() => { void load(); }, []);

  async function toggle(ext: ExtensionRow, enable: boolean) {
    const label = ext.name ?? ext.id;
    setBusyId(ext.id);
    setNotice(null);
    if (enable && !(await confirmExtensionPermissions(label, ext.pending_permissions))) {
      setBusyId(null);
      return;
    }
    try {
      const result = await api.post<Partial<ExtensionRow> | undefined>(
        `/extensions/${ext.id}/${enable ? "enable" : "disable"}`,
        enable ? extensionEnablePayload(ext.pending_permissions) : undefined,
      );
      // Der Server antwortet auch dann mit 200, wenn das Modul beim Starten scheitert (state "error").
      if (enable && result?.state && result.state !== "enabled") {
        setNotice({ kind: "error", text: `„${label}“ ließ sich nicht einschalten${result.last_error ? `: ${extensionErrorText(result.last_error)}` : "."}` });
      }
    } catch (err) {
      setNotice({ kind: "error", text: errorText(err) });
    }
    // Neu laden: erst die Liste weiß, ob das Modul noch Angaben braucht (needs_setup).
    await load();
    setBusyId(null);
  }

  const groups = useMemo(() => groupModules(forEveryone(rows ?? [])), [rows]);
  const enabledCount = (rows ?? []).filter((r) => r.state === "enabled").length;
  const needSetup = (rows ?? []).filter((r) => r.state === "enabled" && r.needs_setup).length;
  const canContinue = !requiredModule || (busyId === null && rows?.some(
    (r) => r.id === requiredModule && r.state === "enabled" && !r.pending_permissions?.length,
  ));

  return (
    <div data-testid="setup-modules">
      <p className="mb-4 text-sm text-white/70">
        {requiredModule
          ? "Schalte Docker ein, um mit der Einrichtung von Nodvard Dock fortzufahren."
          : "Wähle die Module, die du nutzen möchtest, mit einem Klick auf den Schalter. Kein Modul ist Pflicht, und alles lässt sich später unter Einstellungen → Erweiterungen ändern. Ausgeschaltete Module verschwinden aus dem Menü."}
      </p>
      <NoticeLine notice={notice} />
      {loadError ? (
        <>
          <NoticeLine notice={{ kind: "error", text: loadError }} />
          <Button onClick={() => void load()}>Erneut versuchen</Button>
        </>
      ) : rows === null ? (
        <p className="text-sm text-white/50">Lade …</p>
      ) : rows.length === 0 ? (
        <p className="rounded-lg border border-white/10 p-3 text-sm text-white/60">Es sind keine Module installiert.</p>
      ) : (
        <div className="space-y-5">
          {groups.map((group) => (
            <section key={group.id} aria-label={group.title}>
              <h2 className="text-xs font-semibold text-white/45">{group.title}</h2>
              <ul className="mt-2 grid gap-2 sm:grid-cols-2">
                {group.rows.map((ext) => {
                  const enabled = ext.state === "enabled";
                  const label = ext.name ?? ext.id;
                  const unusable = ext.state === "incompatible" || ext.state === "uninstalling";
                  return (
                    <li key={ext.id} data-testid={`module-${ext.id}`}>
                      <label
                        className={`flex h-full cursor-pointer items-start gap-3 rounded-lg border p-3 transition ${
                          enabled
                            ? "border-[color-mix(in_srgb,var(--color-accent)_55%,transparent)] bg-[color-mix(in_srgb,var(--color-accent)_8%,transparent)]"
                            : "border-white/10 bg-black/20 hover:border-white/20"
                        }`}
                      >
                        <span className="grid h-9 w-9 flex-none place-items-center rounded-lg bg-white/[0.06] text-[var(--color-accent)]">
                          <Icon name={ext.icon} size={17} />
                        </span>
                        <span className="min-w-0 flex-1">
                          <span className="flex flex-wrap items-center gap-1.5 text-sm font-medium">
                            {label}
                            {isBeta(ext.stage) && <BetaBadge />}
                          </span>
                          {ext.description && (
                            <span title={ext.description} className="mt-0.5 block break-words text-xs text-white/55">
                              {shortDescription(ext.description)}
                            </span>
                          )}
                          {enabled && ext.needs_setup && (
                            <span data-testid={`needs-setup-${ext.id}`} className="mt-1.5 flex items-start gap-1.5 text-xs text-amber-200/90">
                              <AlertTriangle size={12} className="mt-0.5 flex-none" /> Braucht danach noch Angaben
                            </span>
                          )}
                          {ext.state === "error" && ext.last_error && <span className="mt-1 block text-xs text-red-300">{extensionErrorText(ext.last_error)}</span>}
                          {ext.state === "incompatible" && <span className="mt-1 block text-xs text-amber-200/90">Passt nicht zu dieser Version.</span>}
                        </span>
                        <Toggle
                          checked={enabled}
                          disabled={busyId !== null || unusable || (enabled && ext.id === requiredModule)}
                          label={`${label} ${enabled ? "ausschalten" : "einschalten"}`}
                          onChange={(v) => void toggle(ext, v)}
                        />
                      </label>
                    </li>
                  );
                })}
              </ul>
            </section>
          ))}
          {groups.some((g) => g.rows.some((r) => isBeta(r.stage))) && <BetaExplainer />}
        </div>
      )}

      <p className="mt-5 rounded-lg border border-white/10 bg-black/20 p-3 text-xs text-white/60" data-testid="modules-hint">
        {enabledCount > 0 ? `${enabledCount} ${enabledCount === 1 ? "Modul" : "Module"} eingeschaltet. ` : ""}
        {needSetup > 0
          ? `${needSetup} ${needSetup === 1 ? "braucht" : "brauchen"} danach noch Angaben. `
          : ""}
        Angaben wie Adressen, Zugangsdaten oder Tokens trägst du danach unter Einstellungen → Erweiterungen ein. Die Karte „Erste Schritte“
        im Cockpit erinnert dich daran.
      </p>

      <StepNav onBack={onBack}>
        <Button variant="primary" disabled={!canContinue} onClick={onNext}>
          {requiredModule || enabledCount > 0 ? "Weiter" : "Überspringen"}
        </Button>
      </StepNav>
    </div>
  );
}
