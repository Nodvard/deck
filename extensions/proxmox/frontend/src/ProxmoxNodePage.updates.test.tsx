import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { ProxmoxNodePage } from "./ProxmoxNodePage";

let count: number;
let reads: number;
let failed: boolean;
let rebootPending: boolean;
let staleNode: boolean;
let responseDelay: number;
let partial: boolean;

beforeEach(() => {
  vi.useFakeTimers();
  count = 31;
  reads = 0;
  failed = false;
  rebootPending = false;
  staleNode = false;
  responseDelay = 0;
  partial = false;
  window.history.replaceState({}, "", "/ext/proxmox/nodes?tab=updates");
  window.__nodvardDeck = {
    React: undefined as never, ReactDOM: undefined as never, ReactJsxRuntime: undefined as never,
    getAccessToken: () => "tok", confirmDialog: vi.fn(), promptDialog: vi.fn(), hasPermission: () => true,
  };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    let body: unknown = {};
    if (url.includes("/ext/proxmox/hosts")) body = [{
      id: "h-node", name: "pve1", display_name: "pve1", status: "up", kind: "hypervisor", provider_ref: "primary/node/pve1",
    }];
    else if (url.endsWith("/ext/proxmox/updates")) {
      reads += 1;
      body = { nodes: [{
        connection: "primary", node: "pve1", count, error: failed ? "Nicht erreichbar" : null, packages: [],
        complete: !partial, total: partial ? 10000 : count,
        stale: failed, observed_at: 1_700_000_000, reboot_pending: rebootPending,
        summary: partial ? `Unvollständig, ${count} von 10000 Paketen` : count ? `${count} Updates verfügbar` : "Auf dem neuesten Stand",
        badge: count ? `${count} Updates` : "aktuell", tone: count ? "warn" : "good",
      }, ...(staleNode ? [{
        connection: "primary", node: "pve2", count: 0, error: "Nicht erreichbar", packages: [],
        stale: true, observed_at: 1_700_000_000, summary: "Alter Stand", badge: "0 (alt)", tone: "warn",
      }] : [])] };
      if (responseDelay) await new Promise((resolve) => window.setTimeout(resolve, responseDelay));
    } else if (url.endsWith("/connections") || url.endsWith("/tools")) body = [];
    return new Response(JSON.stringify(body), { status: 200 });
  }));
});

afterEach(() => vi.useRealTimers());

it.each([0, 31])("kennzeichnet %i gelesene Pakete in einer unvollständigen Liste", async (loaded) => {
  partial = true;
  count = loaded;
  await act(async () => { render(<ProxmoxNodePage />); });
  const tile = screen.getByTestId("tile-updates");
  expect(tile).toHaveTextContent(`Unvollständig, ${loaded} von 10000 Paketen`);
  expect(tile).not.toHaveTextContent("alles auf dem neuesten Stand");
});

it("zeigt neben einem Nullstand auch den Teilstand eines anderen Knotens", async () => {
  count = 0;
  partial = true;
  staleNode = true;
  await act(async () => { render(<ProxmoxNodePage />); });
  const tile = screen.getByTestId("tile-updates");
  expect(tile).toHaveTextContent("pve1: Unvollständig, 0 von 10000 Paketen");
  expect(tile).toHaveTextContent("Stand von");
});

it("ordnet bei gleichen Namen jeder Knotenkarte ihren eigenen Paketstand zu", async () => {
  const provider_ref = "Demo/node/demo-heimserver";
  const base = { status: "up", kind: "hypervisor", provider_ref };
  const update = { connection: "Demo", node: "demo-heimserver", error: null, packages: [], tone: "warn" };
  vi.mocked(fetch).mockImplementation(async (input) => {
    const url = String(input);
    const body = url.endsWith("/ext/proxmox/hosts")
      ? [
        { ...base, id: "example-node", name: "demo-heimserver", display_name: "Beispiel-Heimserver", metadata: { demo_fixture: "node" } },
        { ...base, id: "real-node", name: "demo-heimserver", display_name: "Echter Heimserver" },
      ]
      : url.endsWith("/ext/proxmox/updates")
        ? { nodes: [
          { ...update, example: true, count: 1, badge: "1 Update", summary: "Beispiel-Paket" },
          { ...update, count: 4, badge: "4 Updates", summary: "Echte Pakete" },
        ] }
        : [];
    return new Response(JSON.stringify(body), { status: 200 });
  });

  const { container } = await act(async () => render(<ProxmoxNodePage />));
  expect(within(container.querySelector<HTMLElement>("#host-real-node")!).getByTitle("Zu den Updates")).toHaveTextContent("4 Updates");
  expect(within(container.querySelector<HTMLElement>("#host-example-node")!).getByTitle("Zu den Updates")).toHaveTextContent("1 Update");
});

it("holt nach Ablauf der Frist die leere Paketliste und entfernt die alte Zahl", async () => {
  await act(async () => { render(<ProxmoxNodePage />); });
  expect(screen.getByTestId("tile-updates")).toHaveTextContent("31");
  count = 0;
  await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
  expect(reads).toBe(2);
  expect(screen.getByTestId("tile-updates")).toHaveTextContent("aktuell");
  expect(screen.getByTestId("tile-updates")).not.toHaveTextContent("31");
});

it("holt nach der Rückkehr vom Einspielen den Paketstand neu", async () => {
  await act(async () => { render(<ProxmoxNodePage />); });
  expect(screen.getByTestId("tile-updates")).toHaveTextContent("31");
  count = 0;
  await act(async () => { fireEvent.focus(window); });
  expect(reads).toBe(2);
  expect(screen.getByTestId("tile-updates")).toHaveTextContent("aktuell");
});

it("zeigt langsame Antworten an und wartet danach eine Minute bis zum nächsten Abruf", async () => {
  responseDelay = 80_000;
  await act(async () => { render(<ProxmoxNodePage />); });
  await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
  expect(reads).toBe(1);
  await act(async () => { await vi.advanceTimersByTimeAsync(20_000); });
  expect(screen.getByTestId("tile-updates")).toHaveTextContent("31");
  count = 0;
  await act(async () => { await vi.advanceTimersByTimeAsync(59_999); });
  expect(reads).toBe(1);
  await act(async () => { await vi.advanceTimersByTimeAsync(1); });
  expect(reads).toBe(2);
  await act(async () => { await vi.advanceTimersByTimeAsync(80_000); });
  expect(reads).toBe(2);
  expect(screen.getByTestId("tile-updates")).toHaveTextContent("aktuell");
});

it("erkennt den Fehlercontainer bei einem gescheiterten Update-Abruf", async () => {
  vi.mocked(fetch).mockImplementationOnce(async () => new Response(JSON.stringify({ detail: "Nicht erreichbar" }), { status: 503 }));
  await act(async () => { render(<ProxmoxNodePage />); });
  expect(screen.getByTestId("load-error")).toHaveTextContent("Nicht erreichbar");
  expect(screen.getByRole("alert")).toHaveTextContent("Die Liste der Updates ließ sich gerade nicht laden");
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Erneut versuchen" })); });
  expect(screen.queryByTestId("load-error")).not.toBeInTheDocument();
  expect(screen.getByTestId("tile-updates")).toHaveTextContent("31");
});

it.each([0, 31])("kennzeichnet den alten Stand von %i Paketen auch in der Zusammenfassung", async (oldCount) => {
  count = oldCount;
  await act(async () => { render(<ProxmoxNodePage />); });
  failed = true;
  await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
  const tile = screen.getByTestId("tile-updates");
  expect(tile).toHaveTextContent(String(oldCount));
  expect(tile).toHaveTextContent(`Stand von ${new Date(1_700_000_000_000).toLocaleString("de-DE")}`);
  expect(tile).not.toHaveTextContent("alles auf dem neuesten Stand");
});

it.each([false, true])("fasst Fokusereignisse während eines Abrufs zusammen (Fehler: %s)", async (oldFailed) => {
  await act(async () => { render(<ProxmoxNodePage />); });
  let finish!: (response: Response) => void;
  vi.mocked(fetch).mockImplementationOnce(() => new Promise<Response>((resolve) => { finish = resolve; }));
  await act(async () => { fireEvent.focus(window); });
  count = 0;
  await act(async () => { fireEvent.focus(window); });
  await act(async () => { fireEvent.focus(window); });
  expect(vi.mocked(fetch).mock.calls.filter(([url]) => String(url).endsWith("/ext/proxmox/updates"))).toHaveLength(2);
  expect(screen.getByTestId("tile-updates")).toHaveTextContent("31");
  await act(async () => {
    finish(new Response(JSON.stringify(oldFailed ? { detail: "Nicht erreichbar" } : { nodes: [{
      connection: "primary", node: "pve1", count: 31, error: null, packages: [],
      summary: "31 Updates verfügbar", badge: "31 Updates", tone: "warn",
    }] }), { status: oldFailed ? 503 : 200 }));
  });
  expect(reads).toBe(2);
  expect(screen.getByTestId("tile-updates")).toHaveTextContent("aktuell");
  expect(screen.queryByTestId("load-error")).not.toBeInTheDocument();
  await act(async () => { await vi.advanceTimersByTimeAsync(59_999); });
  expect(reads).toBe(2);
  await act(async () => { await vi.advanceTimersByTimeAsync(1); });
  expect(reads).toBe(3);
});

it("beendet das Nachladen beim Verlassen der Seite trotz ausstehender Antwort", async () => {
  responseDelay = 80_000;
  const page = await act(async () => render(<ProxmoxNodePage />));
  await act(async () => { fireEvent.focus(window); });
  page.unmount();
  await act(async () => { await vi.advanceTimersByTimeAsync(180_000); });
  await act(async () => { fireEvent.focus(window); });
  expect(reads).toBe(1);
});

it.each([0, 31])("erhält den Neustart-Hinweis bei %i Paketen und einem veralteten zweiten Knoten", async (packages) => {
  count = packages;
  rebootPending = true;
  staleNode = true;
  await act(async () => { render(<ProxmoxNodePage />); });
  const tile = screen.getByTestId("tile-updates");
  expect(tile).toHaveTextContent("Neustart nötig");
  expect(tile).toHaveTextContent("Stand von");
  expect(tile).toHaveTextContent("nicht alles abrufbar");
  if (packages > 0) expect(tile).toHaveTextContent(String(packages));
});
