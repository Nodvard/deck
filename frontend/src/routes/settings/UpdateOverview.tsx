import { useEffect, useState } from "react";

import { api } from "../../lib/api";
import { formatWhen } from "../../lib/backups";
import { useAuthStore } from "../../state/auth";
import { useEdition } from "../../state/edition";
import type { UpdateStatus } from "./UpdatesCard";

interface ExtensionInfo {
  id: string;
  state: string;
  unavailable?: boolean;
  manifest_id?: string | null;
}

interface PackageOverview {
  hosts: { status: { checked_at: number | null; error: string | null; unsupported?: boolean } | null }[];
  summary: { packages: number; errors: number };
}

interface ContainerOverview {
  data: Record<string, { status: "current" | "update" | "local" | "unknown"; stale?: boolean }>;
  hosts: Record<string, { checked_at: string | null; error: string | null }>;
}

interface ContainerHosts {
  hosts: { id: string; mode: "full" | "operate" }[];
}

type SourceState = { text: string; checkedAt: string | null; error?: boolean };

function packageState(data: PackageOverview): SourceState {
  const checked = data.hosts
    .map((host) => host.status?.checked_at)
    .filter((value): value is number => typeof value === "number")
    .sort((a, b) => b - a)[0];
  const failed = data.summary.errors > 0 || data.hosts.some((host) => host.status?.error && !host.status.unsupported);
  if (failed) return { text: "Prüfung fehlgeschlagen. Details öffnen", checkedAt: checked ? new Date(checked * 1000).toISOString() : null, error: true };
  if (!checked) return { text: "Noch nicht geprüft", checkedAt: null };
  const unsupported = data.hosts.filter((host) => host.status?.unsupported).length;
  const unsupportedHint = unsupported > 0 ? `${unsupported} Server nicht unterstützt` : "";
  const unchecked = data.hosts.filter((host) => !host.status?.unsupported && typeof host.status?.checked_at !== "number").length;
  if (unchecked > 0) return {
    text: [`Prüfung unvollständig: ${unchecked} Server noch nicht geprüft${data.summary.packages > 0 ? ` · ${data.summary.packages} Paket-Updates bekannt` : ""}`, unsupportedHint].filter(Boolean).join(" · "),
    checkedAt: new Date(checked * 1000).toISOString(),
    error: true,
  };
  const updates = data.summary.packages > 0 ? `${data.summary.packages} Paket-Updates` : unsupported === data.hosts.length ? "" : "Keine Paket-Updates";
  return { text: [updates, unsupportedHint].filter(Boolean).join(" · "), checkedAt: new Date(checked * 1000).toISOString() };
}

function containerState(data: ContainerOverview, inventory: ContainerHosts): SourceState {
  const hosts = inventory.hosts.filter((host) => host.mode !== "operate").map((host) => data.hosts?.[host.id]);
  const checked = hosts.map((host) => host?.checked_at).filter((value): value is string => Boolean(value)).sort().pop() ?? null;
  if (hosts.some((host) => Boolean(host?.error))) return { text: "Prüfung fehlgeschlagen. Details öffnen", checkedAt: checked, error: true };
  if (!checked) return { text: "Noch nicht geprüft", checkedAt: null };
  const results = Object.values(data.data ?? {});
  const updates = results.filter((result) => result.status === "update").length;
  const updateText = `${updates} Container-Update${updates === 1 ? "" : "s"}`;
  const unknown = results.filter((result) => result.status === "unknown").length;
  const stale = results.filter((result) => result.stale).length;
  const unchecked = hosts.filter((host) => !host?.checked_at).length;
  const hints = [
    ...(unchecked > 0 ? [`${unchecked} Server noch nicht geprüft`] : []),
    ...(unknown > 0 ? [`${unknown} Container nicht prüfbar`] : []),
    ...(stale > 0 ? [`${stale} Container-Ergebnis${stale === 1 ? "" : "se"} veraltet`] : []),
  ];
  if (hints.length > 0) return {
    text: `Prüfung unvollständig: ${hints.join(" · ")}${updates > 0 ? ` · ${updateText} bekannt` : ""}`,
    checkedAt: checked,
    error: true,
  };
  return { text: updates > 0 ? updateText : "Keine Container-Updates", checkedAt: checked };
}

function UpdateRow({ label, href, state }: { label: string; href: string; state: SourceState }) {
  return (
    <li className="grid gap-1 border-t border-white/[0.06] py-3 sm:grid-cols-[9rem_1fr_auto] sm:items-center sm:gap-3">
      <span className="font-medium">{label}</span>
      <span className={state.error ? "text-amber-200" : "text-white/70"}>
        {state.text} · {state.checkedAt ? `geprüft ${formatWhen(state.checkedAt)}` : "kein Prüfzeitpunkt"}
      </span>
      <a className="w-fit rounded text-sm font-medium text-sky-300 underline underline-offset-2 focus-visible:outline focus-visible:outline-2" href={href}>
        Details öffnen
      </a>
    </li>
  );
}

export function UpdateOverview({ deck }: { deck: UpdateStatus }) {
  const edition = useEdition();
  const hasPermission = useAuthStore((state) => state.hasPermission);
  const [packages, setPackages] = useState<SourceState>({ text: "Lade …", checkedAt: null });
  const [containers, setContainers] = useState<SourceState>({ text: "Lade …", checkedAt: null });

  useEffect(() => {
    let alive = true;
    api.get<ExtensionInfo[]>("/extensions")
      .then(async (extensions) => {
        const load = async <T,>(id: string, permission: string, path: string, convert: (data: T) => SourceState | Promise<SourceState>) => {
          if (!hasPermission(permission)) return { text: "Keine Leserechte", checkedAt: null };
          const extension = extensions.find((item) => item.id === id)
            ?? extensions.find((item) => item.unavailable && item.manifest_id === id);
          if (extension?.unavailable) return { text: "Modul ist nicht verfügbar", checkedAt: null };
          if (extension?.state !== "enabled") return { text: "Modul ist deaktiviert", checkedAt: null };
          try {
            return await convert(await api.get<T>(path));
          } catch {
            return { text: "Status konnte nicht geladen werden", checkedAt: null, error: true };
          }
        };
        const [packageResult, containerResult] = await Promise.all([
          edition.choose_modules
            ? load<PackageOverview>("shield", "soc.read", "/ext/shield/defender/updates", packageState)
            : Promise.resolve<SourceState>({ text: "", checkedAt: null }),
          load<ContainerOverview>("docker", "hosts.read", "/ext/docker/image-updates", async (data) =>
            containerState(data, await api.get<ContainerHosts>("/ext/docker/hosts"))),
        ]);
        if (alive) {
          setPackages(packageResult);
          setContainers(containerResult);
        }
      })
      .catch(() => {
        if (alive) {
          const failed = { text: "Modulstatus konnte nicht geladen werden", checkedAt: null, error: true };
          setPackages(failed);
          setContainers(failed);
        }
      });
    return () => { alive = false; };
  }, [edition.choose_modules, hasPermission]);

  const shortName = edition.product_name.replace(/^Nodvard\s+/, "");
  const deckState: SourceState = deck.error
    ? { text: "Prüfung fehlgeschlagen", checkedAt: deck.checked_at, error: true }
    : !deck.checked_at
      ? { text: "Noch nicht geprüft", checkedAt: null }
      : { text: deck.available && deck.latest ? `Version ${deck.latest} verfügbar` : `Keine ${shortName}-Updates`, checkedAt: deck.checked_at };

  return (
    <section className="mt-5" aria-labelledby="update-overview-title">
      <h3 id="update-overview-title" className="text-sm font-semibold">Alle Updates</h3>
      <ul className="mt-2">
        <UpdateRow label={shortName} href="/settings/system" state={deckState} />
        {edition.choose_modules && <UpdateRow label="Pakete" href="/ext/shield/soc?tab=updates" state={packages} />}
        <UpdateRow label="Container" href="/ext/docker/matrix" state={containers} />
      </ul>
    </section>
  );
}
