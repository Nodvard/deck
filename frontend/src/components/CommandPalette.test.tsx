import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useState } from "react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { OverviewOut, ServiceOut } from "../lib/overview";
import { respond } from "../preview/fixtures";
import { useAuthStore } from "../state/auth";
import { CommandPalette, matches, useCommandPaletteHotkey } from "./CommandPalette";

function Where() {
  const location = useLocation();
  return <p data-testid="where">{location.pathname + location.search}</p>;
}

function Harness() {
  const [open, setOpen] = useState(false);
  useCommandPaletteHotkey(setOpen);
  return (
    <>
      <Where />
      <CommandPalette open={open} onOpenChange={setOpen} />
    </>
  );
}

function renderHarness() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <Routes>
          <Route path="*" element={<Harness />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return client;
}

function mockApi(
  hosts?: unknown[],
  { hostsReady, overviewReady, services }: {
    hostsReady?: Promise<void>; overviewReady?: Promise<void>; services?: ServiceOut[];
  } = {},
) {
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input).replace(/^https?:\/\/[^/]+/, "");
    if (path === "/api/v1/hosts" && hostsReady) await hostsReady;
    if (path === "/api/v1/overview" && overviewReady) await overviewReady;
    let response = path === "/api/v1/hosts" && hosts ? hosts : respond(path, init?.method ?? "GET");
    if (path === "/api/v1/overview" && services) response = { ...(response as OverviewOut), services };
    return new Response(JSON.stringify(response ?? {}), { status: 200 });
  }));
}

beforeEach(() => {
  useAuthStore.setState({
    accessToken: "tok",
    user: { id: "u1", username: "nico", display_name: "Nico", email: null, is_owner: true, locale: "de", permissions: ["*"] },
    status: "authenticated",
    mfaToken: null,
  });
  mockApi();
});

afterEach(() => vi.restoreAllMocks());

describe("matches", () => {
  it("alle Suchwörter müssen vorkommen, Reihenfolge egal", () => {
    const item = { title: "game-win: Konsole", subtitle: "192.168.1.92", keywords: "vm bildschirm" };
    expect(matches(item, "kons game")).toBe(true);
    expect(matches(item, "game terminal")).toBe(false);
    expect(matches(item, "1.92")).toBe(true);
  });
});

describe("CommandPalette: Anleitung", () => {
  it.each(["hilfe", "anleitung", "doku"])("„%s“ findet die Anleitung und Enter öffnet sie in einem neuen Tab", async (word) => {
    const open = vi.spyOn(window, "open").mockImplementation(() => null);
    renderHarness();
    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    const input = await screen.findByLabelText("Suchen");
    fireEvent.change(input, { target: { value: word } });
    await screen.findByRole("option", { name: /Anleitung/ });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(open).toHaveBeenCalledWith("https://github.com/nodvard/deck/blob/main/docs/11-ERST-EINRICHTUNG.md", "_blank", "noopener,noreferrer");
    // bleibt auf der Seite: die Palette navigiert nicht
    expect(screen.getByTestId("where").textContent).toBe("/");
  });

  it("steht auch ohne Suchwort in der Liste der Seiten, mit dem Hinweis auf den neuen Tab", async () => {
    renderHarness();
    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    const option = await screen.findByRole("option", { name: /Anleitung/ });
    expect(option.textContent).toContain("öffnet in neuem Tab");
  });
});

describe("CommandPalette", () => {
  const nasGuests = Array.from({ length: 20 }, (_, i) => {
    const vmid = 100 + i;
    return {
      id: `guest-${vmid}`, name: `proxmox-pve1-vm-${vmid}`, display_name: `NAS Worker ${vmid}`,
      kind: "vm", provider_ext_id: "proxmox", provider_ref: `zuhause/qemu/pve1/${vmid}`,
    };
  });

  it("Strg+K öffnet, Suche findet die Konsole eines Gasts, Enter springt hin", async () => {
    renderHarness();
    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    const input = await screen.findByLabelText("Suchen");
    fireEvent.change(input, { target: { value: "game kons" } });
    await screen.findByRole("option", { name: /game-win: Konsole/ });
    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() => expect(screen.getByTestId("where").textContent).toBe("/console/g-valheim"));
    expect(screen.queryByLabelText("Suchen")).toBeNull();
  });

  it("bietet das Terminal eines Hosts an (Liste von IDs)", async () => {
    renderHarness();
    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    const input = await screen.findByLabelText("Suchen");
    fireEvent.change(input, { target: { value: "game ssh" } });
    fireEvent.click(await screen.findByRole("option", { name: /game-win: Terminal/ }));
    await waitFor(() => expect(screen.getByTestId("where").textContent).toBe("/terminal?host=g-valheim"));
  });

  it.each(["NAS", " NAS "])("zeigt den exakten Servertreffer „%s“ auch bei mehr als 40 Treffern zuerst", async (displayName) => {
    let finishHosts!: () => void;
    const hostsReady = new Promise<void>((resolve) => { finishHosts = resolve; });
    mockApi([...nasGuests, { id: "h-nas", name: "speicher", display_name: displayName }], { hostsReady });
    renderHarness();
    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    const input = await screen.findByLabelText("Suchen");
    fireEvent.change(input, { target: { value: "speicher" } });
    finishHosts();
    const exact = await screen.findByRole("option", { name: "NAS" });
    fireEvent.change(input, { target: { value: " nas " } });

    const options = screen.getAllByRole("option");
    expect(options).toHaveLength(40);
    expect(options[0]).toBe(exact);
    expect(exact).toHaveAttribute("aria-selected", "true");
    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() => expect(screen.getByTestId("where").textContent).toBe("/hosts/h-nas"));
  });

  it("behält die Serverreihenfolge bei mehr als 40 Teiltreffern bei", async () => {
    mockApi([{ id: "h-nas", name: "nas", display_name: "NAS Hauptserver" }, ...nasGuests]);
    renderHarness();
    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    const input = await screen.findByLabelText("Suchen");
    fireEvent.change(input, { target: { value: "nas" } });
    const guest = await screen.findByRole("option", { name: "NAS Worker 100" });

    const options = screen.getAllByRole("option");
    expect(options).toHaveLength(40);
    const server = screen.queryByRole("option", { name: "NAS Hauptserver" });
    expect(options.slice(0, options.indexOf(guest))).toContain(server);
  });

  it("zeigt exakte Treffer aus verschiedenen Gruppen vor Teiltreffern", async () => {
    mockApi([
      { id: "h-grafana-partial", name: "grafana-server", display_name: "Grafana-Server" },
      { id: "h-grafana", name: "grafana", display_name: "Grafana" },
    ]);
    renderHarness();
    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    const input = await screen.findByLabelText("Suchen");
    fireEvent.change(input, { target: { value: "Grafana" } });

    const server = await screen.findByRole("option", { name: "Grafana" });
    const app = await screen.findByRole("option", { name: /^grafana/ });
    const partial = screen.getByRole("option", { name: "Grafana-Server" });
    const options = screen.getAllByRole("option");
    expect([server, app, partial].map((option) => options.indexOf(option))).toEqual([0, 1, 2]);
  });

  it("behält den ausgewählten Server, wenn eine exakte App nachgeladen wird", async () => {
    let finishOverview!: () => void;
    const overviewReady = new Promise<void>((resolve) => { finishOverview = resolve; });
    mockApi([{ id: "h-grafana", name: "grafana", display_name: "Grafana-Server" }], { overviewReady });
    const open = vi.spyOn(window, "open").mockImplementation(() => null);
    renderHarness();
    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    const input = await screen.findByLabelText("Suchen");
    fireEvent.change(input, { target: { value: "grafana" } });
    const server = await screen.findByRole("option", { name: "Grafana-Server" });
    expect(server).toHaveAttribute("aria-selected", "true");

    finishOverview();
    const app = await screen.findByRole("option", { name: /^grafana/ });
    expect(screen.getAllByRole("option")[0]).toBe(app);
    fireEvent.keyDown(input, { key: "Enter" });
    expect(open).not.toHaveBeenCalled();
    expect(screen.getByTestId("where").textContent).toBe("/hosts/h-grafana");
  });

  it("findet Extension-Seiten und springt mit Pfeiltasten", async () => {
    renderHarness();
    fireEvent.keyDown(window, { key: "k", metaKey: true });
    const input = await screen.findByLabelText("Suchen");
    fireEvent.change(input, { target: { value: "proxmox" } });
    const backups = await screen.findByRole("option", { name: /^Proxmox-Backups/ });
    const proxmox = screen.getByRole("option", { name: /^Proxmox\s*Infrastruktur$/ });
    expect(screen.getByRole("option", { selected: true })).toBe(proxmox);

    fireEvent.keyDown(input, { key: "ArrowDown" });
    expect(screen.getByRole("option", { selected: true })).toBe(backups);
    fireEvent.keyDown(input, { key: "ArrowUp" });
    expect(screen.getByRole("option", { selected: true })).toBe(proxmox);
    fireEvent.keyDown(input, { key: "ArrowDown" });
    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() => expect(screen.getByTestId("where").textContent).toBe("/ext/backups/backups"));
  });

  it("„Benutzer“ steht nur einmal in der Liste, keine doppelten Einträge", async () => {
    const errors = vi.spyOn(console, "error").mockImplementation(() => {});
    renderHarness();
    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    const input = await screen.findByLabelText("Suchen");
    const names = (await screen.findAllByRole("option")).map((o) => o.textContent);
    expect(new Set(names).size).toBe(names.length);
    fireEvent.change(input, { target: { value: "benutzer" } });
    expect(await screen.findAllByRole("option")).toHaveLength(1);
    fireEvent.change(input, { target: { value: "accounts" } });
    expect((await screen.findAllByRole("option")).map((o) => o.textContent)).toEqual(["Einstellungen: Benutzer"]);
    expect(errors.mock.calls.some((c) => String(c[0]).includes("same key"))).toBe(false);
    errors.mockRestore();
  });

  it.each([true, false])("zeigt Nutzungsdaten nur für den Inhaber (Inhaber: %s)", async (owner) => {
    useAuthStore.setState({ user: { ...useAuthStore.getState().user!, is_owner: owner } });
    renderHarness();
    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    const input = await screen.findByLabelText("Suchen");
    fireEvent.change(input, { target: { value: "Nutzungsdaten" } });
    if (owner) {
      fireEvent.click(await screen.findByRole("option", { name: "Einstellungen: Nutzungsdaten" }));
      await waitFor(() => expect(screen.getByTestId("where").textContent).toBe("/settings/telemetry"));
    } else {
      expect(await screen.findByText("Nichts gefunden.")).toBeInTheDocument();
    }
  });

  it("Betrachter sehen weder Terminal noch Einstellungen ohne Berechtigung", async () => {
    useAuthStore.setState({
      user: {
        id: "u2", username: "gast", display_name: null, email: null, is_owner: false, locale: "de",
        permissions: ["hosts.read", "jobs.read", "audit.read", "files.read", "notifications.read"],
      },
    });
    renderHarness();
    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    const input = await screen.findByLabelText("Suchen");
    const names = (await screen.findAllByRole("option")).map((o) => o.textContent);
    expect(names).not.toContain("Terminal");
    expect(names.filter((n) => n?.startsWith("Einstellungen:"))).toEqual([
      "Einstellungen: Mein Konto", "Einstellungen: Darstellung", "Einstellungen: Protokoll",
      "Einstellungen: Über Nodvard Deck", // Konto, Darstellung und „Über“ ohne Berechtigung für jeden da
    ]);
    expect(names).toContain("Meldungen");
    fireEvent.change(input, { target: { value: "ssh" } });
    expect(await screen.findByText("Nichts gefunden.")).toBeInTheDocument();
  });

  it("Apps öffnen ihre Adresse in einem neuen Tab", async () => {
    const open = vi.spyOn(window, "open").mockImplementation(() => null);
    renderHarness();
    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    const input = await screen.findByLabelText("Suchen");
    fireEvent.change(input, { target: { value: "grafana" } });
    fireEvent.click(await screen.findByRole("option", { name: /grafana/ }));
    expect(open).toHaveBeenCalledWith("http://192.168.2.21:3000", "_blank", "noopener,noreferrer");
  });

  it("öffnet mit Pfeil-ab und Enter die zweite App mit derselben Dienst-ID", async () => {
    const service = { id: "grafana", host: null, host_id: null, state: "running", tone: null, image: null };
    mockApi(undefined, { services: [
      { ...service, name: "Grafana A", url: "https://grafana-a.example.org" },
      { ...service, name: "Grafana B", url: "https://grafana-b.example.org" },
    ] });
    const open = vi.spyOn(window, "open").mockImplementation(() => null);
    renderHarness();
    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    const input = await screen.findByLabelText("Suchen");
    fireEvent.change(input, { target: { value: "grafana" } });
    const second = await screen.findByRole("option", { name: "Grafana B" });
    expect(screen.getByRole("option", { selected: true })).toHaveAccessibleName("Grafana A");

    fireEvent.keyDown(input, { key: "ArrowDown" });
    expect(screen.getByRole("option", { selected: true })).toBe(second);
    fireEvent.keyDown(input, { key: "Enter" });
    expect(open).toHaveBeenCalledExactlyOnceWith("https://grafana-b.example.org", "_blank", "noopener,noreferrer");
  });

  it("öffnet nach einer Server-Umbenennung die zuvor ausgewählte App", async () => {
    const service = { name: "Grafana", state: "running", tone: null, image: null };
    const first = {
      ...service, id: "h-a:grafana", host_id: "h-a", host: "Server A", url: "https://grafana-a.example.org",
    };
    const second = {
      ...service, id: "h-b:grafana", host_id: "h-b", host: "Server B", url: "https://grafana-b.example.org",
    };
    mockApi(undefined, { services: [first, second] });
    const open = vi.spyOn(window, "open").mockImplementation(() => null);
    const client = renderHarness();
    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    const input = await screen.findByLabelText("Suchen");
    fireEvent.change(input, { target: { value: "Grafana" } });
    const option = await screen.findByRole("option", { name: /Server B/ });
    fireEvent.keyDown(input, { key: "ArrowDown" });
    expect(option).toHaveAttribute("aria-selected", "true");

    mockApi(undefined, { services: [{ ...second, host: "Server Neu" }, first] });
    await client.invalidateQueries({ queryKey: ["overview"] });
    const renamed = await screen.findByRole("option", { name: /Server Neu/ });
    expect(screen.getAllByRole("option")[0]).toBe(renamed);
    expect(renamed).toHaveAttribute("aria-selected", "true");
    fireEvent.keyDown(input, { key: "Enter" });
    expect(open).toHaveBeenCalledExactlyOnceWith(second.url, "_blank", "noopener,noreferrer");
  });

  it("öffnet nach einer Adressänderung die neue URL der zuvor ausgewählten App", async () => {
    const service = { name: "Grafana", state: "running", tone: null, image: null };
    const first = {
      ...service, id: "h-a:grafana", host_id: "h-a", host: "Server A", url: "https://grafana-a.example.org",
    };
    const second = {
      ...service, id: "h-b:grafana", host_id: "h-b", host: "Server B", url: "https://grafana-b.example.org",
    };
    mockApi(undefined, { services: [first, second] });
    const open = vi.spyOn(window, "open").mockImplementation(() => null);
    const client = renderHarness();
    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    const input = await screen.findByLabelText("Suchen");
    fireEvent.change(input, { target: { value: "Grafana" } });
    const option = await screen.findByRole("option", { name: /Server B/ });
    fireEvent.keyDown(input, { key: "ArrowDown" });
    expect(option).toHaveAttribute("aria-selected", "true");

    const updated = { ...second, url: "https://grafana-new.example.org" };
    mockApi(undefined, { services: [updated, { ...first, host: "Server A neu" }] });
    await client.invalidateQueries({ queryKey: ["overview"] });
    await screen.findByRole("option", { name: /Server A neu/ });
    expect(screen.getAllByRole("option")[0]).toHaveAccessibleName(/Server B/);
    expect(screen.getByRole("option", { selected: true })).toBe(screen.getByRole("option", { name: /Server B/ }));
    fireEvent.keyDown(input, { key: "Enter" });
    expect(open).toHaveBeenCalledExactlyOnceWith(updated.url, "_blank", "noopener,noreferrer");
  });

  it.each([true, false])("behält die App bei kollidierenden Kennungen ausgewählt (vorhandene Kollision: %s)", async (existingCollision) => {
    const service = { name: "Grafana", host_id: "h1", state: "running", tone: null, image: null };
    const first = {
      ...service, id: "other", catalog_key: "catalog-a:other", host: "Server A", url: "https://grafana-a.example.org",
    };
    const second = {
      ...service, id: "grafana", catalog_key: "catalog-a:grafana", host: "Server B", url: "https://grafana-b.example.org",
    };
    const collision = {
      ...service, id: second.id, catalog_key: "catalog-b:grafana", host: "Server C", url: "https://grafana-c.example.org",
    };
    mockApi(undefined, { services: existingCollision ? [first, second, collision] : [first, second] });
    const open = vi.spyOn(window, "open").mockImplementation(() => null);
    const client = renderHarness();
    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    const input = await screen.findByLabelText("Suchen");
    fireEvent.change(input, { target: { value: "Grafana" } });
    const option = await screen.findByRole("option", { name: /Server B/ });
    fireEvent.keyDown(input, { key: "ArrowDown" });
    expect(option).toHaveAttribute("aria-selected", "true");

    const updated = { ...second, url: existingCollision ? "https://grafana-new.example.org" : second.url };
    mockApi(undefined, { services: [{ ...first, host: "Server A neu" }, collision, updated] });
    await client.invalidateQueries({ queryKey: ["overview"] });
    await screen.findByRole("option", { name: /Server A neu/ });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(open).toHaveBeenCalledExactlyOnceWith(updated.url, "_blank", "noopener,noreferrer");
  });

  it.each(["catalog-a:grafana", undefined])("behält die App, wenn dieselbe Kennung nachgeladen wird (%s)", async (catalogKey) => {
    const service = { name: "Grafana", host_id: "h1", state: "running", tone: null, image: null };
    const first = { ...service, id: "other", host: "Server A", url: "https://grafana-a.example.org" };
    const second = {
      ...service, id: "grafana", catalog_key: catalogKey, host: "Server B", url: "https://grafana-b.example.org",
    };
    const duplicate = { ...second, url: "https://grafana-c.example.org" };
    mockApi(undefined, { services: [first, second] });
    const open = vi.spyOn(window, "open").mockImplementation(() => null);
    const client = renderHarness();
    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    const input = await screen.findByLabelText("Suchen");
    fireEvent.change(input, { target: { value: "Grafana" } });
    const option = await screen.findByRole("option", { name: /Server B/ });
    fireEvent.keyDown(input, { key: "ArrowDown" });
    expect(option).toHaveAttribute("aria-selected", "true");

    mockApi(undefined, { services: [first, duplicate, second] });
    await client.invalidateQueries({ queryKey: ["overview"] });
    await waitFor(() => expect(screen.getAllByRole("option", { name: /Server B/ })).toHaveLength(2));
    fireEvent.keyDown(input, { key: "Enter" });
    expect(open).toHaveBeenCalledExactlyOnceWith(second.url, "_blank", "noopener,noreferrer");
  });

  it("verlangt eine neue Auswahl, wenn zwei nachgeladene Apps zur bisherigen Auswahl passen", async () => {
    const service = { name: "Grafana", host_id: "h1", state: "running", tone: null, image: null };
    const first = { ...service, id: "other", host: "Server A", url: "https://grafana-a.example.org" };
    const second = { ...service, id: "grafana", host: "Server B", url: "https://grafana-b.example.org" };
    mockApi(undefined, { services: [first, second] });
    const open = vi.spyOn(window, "open").mockImplementation(() => null);
    const client = renderHarness();
    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    const input = await screen.findByLabelText("Suchen");
    fireEvent.change(input, { target: { value: "Grafana" } });
    const option = await screen.findByRole("option", { name: /Server B/ });
    fireEvent.keyDown(input, { key: "ArrowDown" });
    expect(option).toHaveAttribute("aria-selected", "true");

    mockApi(undefined, { services: [first, second, { ...second, host: "Server C" }] });
    await client.invalidateQueries({ queryKey: ["overview"] });
    await screen.findByRole("option", { name: /Server C/ });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(open).not.toHaveBeenCalled();
    expect(screen.queryByRole("option", { selected: true })).toBeNull();

    fireEvent.keyDown(input, { key: "ArrowDown" });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(open).toHaveBeenCalledExactlyOnceWith(first.url, "_blank", "noopener,noreferrer");
  });

  it.each(["https://grafana-b.example.org", "https://grafana-a.example.org"])(
    "verlangt eine neue Auswahl, wenn nur die andere App eine Adresse hat (%s)", async (url) => {
      const first = {
        id: "grafana", catalog_key: "catalog-a:grafana", host_id: "h1", name: "Grafana", host: "Server A",
        url: "https://grafana-a.example.org", state: "running", tone: null, image: null,
      };
      const second = { ...first, host: "Server B", url: null };
      mockApi(undefined, { services: [first, second] });
      const open = vi.spyOn(window, "open").mockImplementation(() => null);
      const client = renderHarness();
      fireEvent.keyDown(window, { key: "k", ctrlKey: true });
      const input = await screen.findByLabelText("Suchen");
      fireEvent.change(input, { target: { value: "Grafana" } });
      expect(await screen.findByRole("option", { name: /Server A/ })).toHaveAttribute("aria-selected", "true");

      mockApi(undefined, { services: [{ ...first, url: null }, { ...second, url }] });
      await client.invalidateQueries({ queryKey: ["overview"] });
      const remaining = await screen.findByRole("option", { name: /Server B/ });
      expect(screen.queryByRole("option", { name: /Server A/ })).toBeNull();
      fireEvent.keyDown(input, { key: "Enter" });
      expect(open).not.toHaveBeenCalled();
      expect(screen.queryByRole("option", { selected: true })).toBeNull();

      // JSDOM führt Tab-Wechsel und native Tastatur-Klicks nicht selbst aus.
      act(() => remaining.focus());
      expect(remaining).toHaveFocus();
      expect(fireEvent.keyDown(remaining, { key: "Enter" })).toBe(true);
      fireEvent.click(remaining);
      expect(open).toHaveBeenCalledExactlyOnceWith(url, "_blank", "noopener,noreferrer");
    },
  );

  it("öffnet nach Tab und Pfeiltasten den fokussierten Treffer", async () => {
    const service = { name: "Grafana", host_id: "h1", state: "running", tone: null, image: null };
    const first = { ...service, id: "first", host: "Server A", url: "https://grafana-a.example.org" };
    const second = { ...service, id: "second", host: "Server B", url: "https://grafana-b.example.org" };
    mockApi(undefined, { services: [first, second] });
    const open = vi.spyOn(window, "open").mockImplementation(() => null);
    renderHarness();
    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    const input = await screen.findByLabelText("Suchen");
    fireEvent.change(input, { target: { value: "Grafana" } });
    const firstOption = await screen.findByRole("option", { name: /Server A/ });
    const secondOption = screen.getByRole("option", { name: /Server B/ });

    // JSDOM führt Tab-Wechsel und native Tastatur-Klicks nicht selbst aus.
    act(() => firstOption.focus());
    fireEvent.keyDown(document.activeElement!, { key: "ArrowDown" });
    expect(secondOption).toHaveAttribute("aria-selected", "true");
    expect(secondOption).toHaveFocus();
    fireEvent.keyDown(document.activeElement!, { key: "ArrowUp" });
    expect(firstOption).toHaveFocus();
    fireEvent.keyDown(document.activeElement!, { key: "ArrowDown" });
    const focused = document.activeElement!;
    expect(fireEvent.keyDown(focused, { key: "Enter" })).toBe(true);
    fireEvent.click(focused);
    expect(open).toHaveBeenCalledExactlyOnceWith(second.url, "_blank", "noopener,noreferrer");
  });

  it.each(["neue URL", "neue Reihenfolge"])("verlangt bei gleichen App-Kennungen eine neue Auswahl (%s)", async (change) => {
    const first = {
      id: "grafana", catalog_key: "catalog-a:grafana", host_id: "h1", name: "Grafana", host: "Server A",
      url: "https://grafana-a.example.org", state: "running", tone: null, image: null,
    };
    const second = { ...first, host: "Server B" };
    mockApi(undefined, { services: [first, second] });
    const open = vi.spyOn(window, "open").mockImplementation(() => null);
    const client = renderHarness();
    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    const input = await screen.findByLabelText("Suchen");
    fireEvent.change(input, { target: { value: "Grafana" } });
    const option = await screen.findByRole("option", { name: /Server A/ });
    fireEvent.mouseEnter(option);
    expect(option).toHaveAttribute("aria-selected", "true");

    const updated = change === "neue URL"
      ? [{ ...first, host: "Server A neu", url: "https://grafana-new.example.org" }, second]
      : [second, first];
    mockApi(undefined, { services: updated });
    await client.invalidateQueries({ queryKey: ["overview"] });
    const firstResult = change === "neue URL" ? /Server A neu/ : /Server B/;
    await waitFor(() => {
      expect(screen.getAllByRole("option")[0]).toHaveAccessibleName(firstResult);
    });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(open).not.toHaveBeenCalled();
    expect(screen.queryByRole("option", { selected: true })).toBeNull();
  });
});
