/** Neustart-Regel eines Containers ändern; läuft über die Freigabe. */
import { useState } from "react";

import { deck } from "../../../_shared/frontend/src/deck";
import { useUnmountSignal } from "../../../_shared/frontend/src/lifecycle";
import { errorMessage } from "../../../_shared/frontend/src/loadError";
import { Button } from "../../../_shared/frontend/src/ui";

import { hostAction } from "./hostAction";

export const RESTART_LABEL: Record<string, string> = {
  no: "nie", always: "immer", "unless-stopped": "außer manuell gestoppt", "on-failure": "bei Fehler",
};
const MEANING: Record<string, string> = {
  no: "Docker startet ihn nie von selbst, auch nicht nach einem Neustart des Servers.",
  always: "Docker startet ihn wieder, sobald er sich beendet, auch ohne Fehler, und nach jedem Neustart des Servers, auch wenn du ihn vorher gestoppt hattest.",
  "unless-stopped": "Docker startet ihn wieder, sobald er sich beendet, und nach einem Neustart des Servers, außer du hast ihn selbst gestoppt. Für die meisten Dienste die richtige Wahl.",
  "on-failure": "Docker startet ihn nur neu, wenn er mit einem Fehler endet.",
};

export function RestartPolicyPanel({ hostId, container, current, stack, onDone, onClose }: {
  hostId: string;
  container: string;
  current: string;
  stack: string | null;
  onDone: (message: string) => void;
  onClose: () => void;
}): JSX.Element {
  const unmountSignal = useUnmountSignal();
  const [policy, setPolicy] = useState(current in RESTART_LABEL ? current : "unless-stopped");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const stackNote = stack
    ? ` Er gehört zum Stack „${stack}“: Erstellt Compose ihn neu, etwa nach einer Änderung an der Datei oder einem Update, gilt wieder die Regel aus der Compose-Datei (steht dort keine, gilt „nie“).`
    : "";

  async function apply() {
    const ok = await deck().confirmDialog(
      `Neustart-Regel von „${container}“ auf „${RESTART_LABEL[policy]}“ setzen? ${MEANING[policy]}${stackNote}`,
      { title: "Neustart-Regel ändern", confirmLabel: "Ändern" },
    );
    if (!ok) return;
    setBusy(true);
    setError(null);
    try {
      const result = await hostAction(hostId, "docker.container_restart_policy", "Neustart-Regel über die Docker-Seite ändern.",
        unmountSignal(), { container, policy });
      if (result.failed) setError(result.text);
      else onDone(result.waiting ? `Neustart-Regel: ${result.text}` : result.text);
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="mt-2 flex flex-col gap-2 bg-black/20 p-2 panel" data-testid="restart-policy">
      <label className="flex flex-col gap-1">
        <span>Neue Neustart-Regel</span>
        <select aria-label="Neustart-Regel" value={policy} onChange={(e) => setPolicy(e.target.value)} disabled={busy}
          className="rounded border border-white/10 bg-black/25 px-2 py-1 outline-none focus:border-[var(--color-accent)] sm:max-w-xs">
          {Object.entries(RESTART_LABEL).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
        </select>
      </label>
      <p className="opacity-70">{MEANING[policy]}</p>
      {stack && <p className="text-amber-300">{stackNote.trim()} Dauerhaft gehört die Regel dort hinein (restart:).</p>}
      {error && <p role="alert" className="text-red-400">{error}</p>}
      <div className="flex flex-wrap gap-1.5">
        <Button small variant="primary" disabled={busy || policy === current} onClick={() => void apply()}>{busy ? "…" : "Übernehmen"}</Button>
        <Button small disabled={busy} onClick={onClose}>Abbrechen</Button>
      </div>
    </div>
  );
}
