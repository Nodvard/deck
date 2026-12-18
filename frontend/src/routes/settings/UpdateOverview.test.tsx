import { render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { useAuthStore } from "../../state/auth";
import { DECK_EDITION, useEditionStore } from "../../state/edition";
import { UpdateOverview } from "./UpdateOverview";
import type { UpdateStatus } from "./UpdatesCard";

const DECK: UpdateStatus = {
  current: "0.14.0", latest: "1.0.0", available: true, channel: "stable", enabled: true,
  checked_at: "2026-11-26T10:00:00Z", source: "cache", official_image: true,
  official_image_name: "ghcr.io/nodvard/deck", helper: false,
};

const json = (value: unknown, status = 200) => new Response(JSON.stringify(value), { status });

function user(permissions: string[]) {
  useAuthStore.setState({
    accessToken: "tok", status: "authenticated", mfaToken: null,
    user: { id: "u1", username: "nico", display_name: "Nico", email: null, is_owner: false, locale: "de", permissions },
  });
}

function backend(options: {
  extensions?: { id: string; state: string; unavailable?: boolean; manifest_id?: string }[];
  packages?: unknown;
  containers?: unknown;
  containerHosts?: { id: string; mode: "full" | "operate" }[];
  fail?: string;
} = {}) {
  const calls: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const path = String(input).replace(/^\/api\/v1/, "");
    calls.push(path);
    if (path === options.fail) return json({ detail: "kaputt" }, 500);
    if (path === "/extensions") return json(options.extensions ?? [{ id: "shield", state: "enabled" }, { id: "docker", state: "enabled" }]);
    if (path === "/ext/shield/defender/updates") return json(options.packages ?? {
      hosts: [{ status: { checked_at: 1_795_689_600, error: null } }], summary: { packages: 4, errors: 0 },
    });
    if (path === "/ext/docker/image-updates") return json(options.containers ?? {
      data: { "h1:web": { status: "update" }, "h1:db": { status: "current" } },
      hosts: { h1: { checked_at: "2026-11-26T09:00:00Z", error: null } },
    });
    if (path === "/ext/docker/hosts") return json({ hosts: options.containerHosts ?? [{ id: "h1", mode: "full" }] });
    throw new Error(`Unerwarteter Aufruf: ${path}`);
  }));
  return calls;
}

beforeEach(() => user(["system.read", "soc.read", "hosts.read"]));
afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("Gemeinsame Update-Übersicht", () => {
  it("zeigt belastbare Werte, Prüfzeiten und die drei bestehenden Ziele", async () => {
    backend();
    render(<UpdateOverview deck={DECK} />);

    expect(await screen.findByText("4 Paket-Updates", { exact: false })).toBeInTheDocument();
    expect(screen.getByText("1 Container-Update", { exact: false })).toBeInTheDocument();
    expect(screen.getByText("Version 1.0.0 verfügbar", { exact: false })).toBeInTheDocument();
    const links = screen.getAllByRole("link", { name: "Details öffnen" });
    expect(links.map((link) => link.getAttribute("href"))).toEqual([
      "/settings/system", "/ext/shield/soc?tab=updates", "/ext/docker/matrix",
    ]);
    for (const link of links) expect(link).toHaveAttribute("href");
    expect(screen.getAllByText(/geprüft/)).toHaveLength(3);
  });

  it("unterscheidet ungeprüfte Quellen und erfindet keine Zähler", async () => {
    backend({
      packages: { hosts: [{ status: null }], summary: { packages: 0, errors: 0 } },
      containers: { data: {}, hosts: { h1: { checked_at: null, error: null } } },
    });
    render(<UpdateOverview deck={{ ...DECK, latest: null, available: false, checked_at: null }} />);

    await waitFor(() => expect(screen.getAllByText("Noch nicht geprüft", { exact: false })).toHaveLength(3));
    expect(screen.queryByText(/0 (Paket|Container)-Updates/)).not.toBeInTheDocument();
  });

  it.each([
    { status: "unknown", stale: false, hint: "1 Container nicht prüfbar", updates: 0 },
    { status: "unknown", stale: false, hint: "1 Container nicht prüfbar", updates: 1 },
    { status: "current", stale: true, hint: "1 Container-Ergebnis veraltet", updates: 0 },
    { status: "current", stale: true, hint: "1 Container-Ergebnis veraltet", updates: 1 },
    { status: "update", stale: true, hint: "1 Container-Ergebnis veraltet", updates: 2 },
  ])("kennzeichnet Container-Ergebnisse mit $status und stale=$stale", async ({ status, stale, hint, updates }) => {
    backend({
      containers: {
        data: { "h1:web": { status, stale }, "h1:db": { status: updates > 0 ? "update" : "current", stale: false } },
        hosts: { h1: { checked_at: "2026-11-26T09:00:00Z", error: null } },
      },
    });
    render(<UpdateOverview deck={DECK} />);

    const row = (await screen.findByText(hint, { exact: false })).closest("li")!;
    expect(row).toHaveTextContent("Prüfung unvollständig");
    if (updates > 0) expect(row).toHaveTextContent(`${updates} Container-Update${updates === 1 ? "" : "s"}`);
    expect(row).toHaveTextContent("geprüft");
    expect(row).not.toHaveTextContent("Keine Container-Updates");
  });

  it.each([0, 4])("kennzeichnet ungeprüfte Server neben %i bekannten Paket-Updates", async (packages) => {
    backend({
      packages: {
        hosts: [{ status: { checked_at: 1_795_689_600, error: null } }, { status: null }],
        summary: { packages, errors: 0 },
      },
    });
    render(<UpdateOverview deck={DECK} />);

    const row = (await screen.findByText("1 Server noch nicht geprüft", { exact: false })).closest("li")!;
    expect(row).toHaveTextContent("Prüfung unvollständig");
    expect(row).toHaveTextContent("geprüft");
    expect(row).not.toHaveTextContent("Keine Paket-Updates");
    if (packages > 0) expect(row).toHaveTextContent(`${packages} Paket-Updates`);
  });

  it.each([
    { state: "fehlend", status: undefined, updates: 0 },
    { state: "fehlend", status: undefined, updates: 1 },
    { state: "ohne Prüfzeitpunkt", status: { checked_at: null, error: null }, updates: 0 },
    { state: "ohne Prüfzeitpunkt", status: { checked_at: null, error: null }, updates: 1 },
  ])("kennzeichnet einen Docker-Server mit Prüfstand $state neben $updates Updates", async ({ status, updates }) => {
    backend({
      containerHosts: [{ id: "h1", mode: "full" }, { id: "h2", mode: "full" }],
      containers: {
        data: { "h1:web": { status: updates > 0 ? "update" : "current" } },
        hosts: { h1: { checked_at: "2026-11-26T09:00:00Z", error: null }, ...(status ? { h2: status } : {}) },
      },
    });
    render(<UpdateOverview deck={DECK} />);

    const row = (await screen.findByText("1 Server noch nicht geprüft", { exact: false })).closest("li")!;
    expect(row).toHaveTextContent("Prüfung unvollständig");
    expect(row).toHaveTextContent("geprüft 26.11.2026");
    expect(row).not.toHaveTextContent("Keine Container-Updates");
    if (updates > 0) expect(row).toHaveTextContent("1 Container-Update bekannt");
  });

  it("zählt Docker-Server im Modus Nur bedienen nicht als ungeprüft", async () => {
    backend({
      containerHosts: [{ id: "h1", mode: "full" }, { id: "h2", mode: "operate" }],
      containers: {
        data: { "h1:web": { status: "current" } },
        hosts: { h1: { checked_at: "2026-11-26T09:00:00Z", error: null } },
      },
    });
    render(<UpdateOverview deck={DECK} />);

    const row = (await screen.findByText("Keine Container-Updates", { exact: false })).closest("li")!;
    expect(row).not.toHaveTextContent("Prüfung unvollständig");
  });

  it.each([0, 4])("zeigt nicht unterstützte Paketmanager neben %i Paket-Updates", async (packages) => {
    backend({
      packages: {
        hosts: [
          { status: { checked_at: 1_795_689_600, error: null } },
          { status: { checked_at: 1_795_689_600, error: "Kein unterstützter Paketmanager (apt, dnf, apk) gefunden.", unsupported: true } },
        ],
        summary: { packages, errors: 0 },
      },
    });
    render(<UpdateOverview deck={DECK} />);

    const row = (await screen.findByText("1 Server nicht unterstützt", { exact: false })).closest("li")!;
    expect(row).toHaveTextContent(packages > 0 ? `${packages} Paket-Updates` : "Keine Paket-Updates");
    expect(row).toHaveTextContent("geprüft 26.11.2026");
    expect(row).not.toHaveTextContent("Prüfung fehlgeschlagen");
  });

  it("zeigt ausschließlich nicht unterstützte Paketmanager ohne Entwarnung", async () => {
    backend({
      packages: {
        hosts: [{ status: { checked_at: 1_795_689_600, error: "Kein unterstützter Paketmanager (apt, dnf, apk) gefunden.", unsupported: true } }],
        summary: { packages: 0, errors: 0 },
      },
    });
    render(<UpdateOverview deck={DECK} />);

    const row = (await screen.findByText("1 Server nicht unterstützt", { exact: false })).closest("li")!;
    expect(row).not.toHaveTextContent("Keine Paket-Updates");
    expect(row).not.toHaveTextContent("Prüfung fehlgeschlagen");
  });

  it("zählt auch Paketstände ohne Prüfzeitpunkt als ungeprüft", async () => {
    backend({
      packages: {
        hosts: [{ status: { checked_at: 1_795_689_600, error: null } }, { status: { checked_at: null, error: null } }],
        summary: { packages: 0, errors: 0 },
      },
    });
    render(<UpdateOverview deck={DECK} />);

    expect(await screen.findByText("1 Server noch nicht geprüft", { exact: false })).toHaveTextContent("Prüfung unvollständig");
    expect(screen.queryByText("Keine Paket-Updates", { exact: false })).not.toBeInTheDocument();
  });

  it("gibt bei vollständigen aktuellen Ergebnissen Entwarnung", async () => {
    backend({
      packages: { hosts: [{ status: { checked_at: 1_795_689_600, error: null } }], summary: { packages: 0, errors: 0 } },
      containers: {
        data: { "h1:web": { status: "current", stale: false }, "h1:local": { status: "local", stale: false } },
        hosts: { h1: { checked_at: "2026-11-26T09:00:00Z", error: null } },
      },
    });
    render(<UpdateOverview deck={DECK} />);

    expect(await screen.findByText("Keine Paket-Updates", { exact: false })).toBeInTheDocument();
    expect(screen.getByText("Keine Container-Updates", { exact: false })).toBeInTheDocument();
    expect(screen.queryByText("Prüfung unvollständig", { exact: false })).not.toBeInTheDocument();
  });

  it("stellt Fehler nie als fehlende Updates dar", async () => {
    backend({
      packages: { hosts: [{ status: { checked_at: 1_795_689_600, error: "apt kaputt" } }], summary: { packages: 0, errors: 1 } },
      containers: { data: {}, hosts: { h1: { checked_at: null, error: "Registry kaputt" } } },
    });
    render(<UpdateOverview deck={{ ...DECK, latest: null, available: false, error: "GitHub nicht erreichbar" }} />);

    await waitFor(() => expect(screen.getAllByText(/Prüfung fehlgeschlagen/)).toHaveLength(3));
    expect(screen.queryByText(/Keine (Deck|Paket|Container)-Updates/)).not.toBeInTheDocument();
  });

  it("zeigt deaktivierte Module und ruft ihre Statusquellen nicht auf", async () => {
    const calls = backend({ extensions: [{ id: "shield", state: "disabled" }, { id: "docker", state: "disabled" }] });
    render(<UpdateOverview deck={DECK} />);

    expect(await screen.findAllByText("Modul ist deaktiviert", { exact: false })).toHaveLength(2);
    expect(calls).toEqual(["/extensions"]);
  });

  it.each([
    { id: "docker", state: "enabled", unavailable: true },
    { id: "service-matrix", state: "enabled", unavailable: true, manifest_id: "docker" },
  ])("überspringt die Statusquellen des entfallenen Moduls $id", async (extension) => {
    const calls = backend({
      extensions: [{ id: "shield", state: "enabled" }, extension],
      fail: "/ext/docker/image-updates",
    });
    render(<UpdateOverview deck={DECK} />);

    expect(await screen.findByText("Modul ist nicht verfügbar", { exact: false })).toBeInTheDocument();
    expect(screen.getByText("4 Paket-Updates", { exact: false })).toBeInTheDocument();
    expect(calls).toEqual(["/extensions", "/ext/shield/defender/updates"]);
  });

  it("zeigt fehlende Leserechte und ruft die nicht erlaubten Module nicht auf", async () => {
    user(["system.read"]);
    const calls = backend();
    render(<UpdateOverview deck={DECK} />);

    const list = await screen.findByRole("list");
    expect(within(list).getAllByText("Keine Leserechte", { exact: false })).toHaveLength(2);
    expect(calls).toEqual(["/extensions"]);
  });

  it.each(["/ext/docker/image-updates", "/ext/docker/hosts"])("unterscheidet einen Ladefehler von %s", async (fail) => {
    backend({ fail });
    render(<UpdateOverview deck={DECK} />);
    expect(await screen.findByText("Status konnte nicht geladen werden", { exact: false })).toBeInTheDocument();
    expect(screen.queryByText("Keine Container-Updates", { exact: false })).not.toBeInTheDocument();
    expect(screen.getByText("4 Paket-Updates", { exact: false })).toBeInTheDocument();
  });

  it("zeigt in Dock nur Dock und Container ohne Pakete-Zeile", async () => {
    const previous = useEditionStore.getState();
    useEditionStore.setState({
      edition: { ...DECK_EDITION, id: "dock", product_name: "Nodvard Dock", choose_modules: false, repo_tools: false },
      loaded: true,
    });
    try {
      const calls = backend({ extensions: [{ id: "docker", state: "enabled" }] });
      render(<UpdateOverview deck={{ ...DECK, available: false, latest: null }} />);
      expect(await screen.findByText("1 Container-Update", { exact: false })).toBeInTheDocument();
      expect(screen.getByText("Keine Dock-Updates", { exact: false })).toBeInTheDocument();
      expect(screen.queryByText("Pakete")).toBeNull();
      expect(document.body.textContent).not.toContain("Deck");
      expect(calls).not.toContain("/ext/shield/defender/updates");
    } finally {
      useEditionStore.setState(previous);
    }
  });
});
