import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { ContainersPage } from "../../extensions/docker/frontend/src/ContainersPage";
import { SystemPage, type SystemInfo } from "../../extensions/system/frontend/src/SystemPage";

const ok = (body: unknown) => new Response(JSON.stringify(body), { status: 200 });

beforeEach(() => {
  window.__nodvardDeck = {
    React: undefined as never, ReactDOM: undefined as never, ReactJsxRuntime: undefined as never,
    getAccessToken: () => "test", confirmDialog: vi.fn(), promptDialog: vi.fn(),
    hasPermission: () => true,
  };
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it("zeigt alle 2000 Container auf 50 Hosts und einen Teilfehler", async () => {
  window.history.replaceState({}, "", "/ext/docker/matrix");
  const rows = Array.from({ length: 2000 }, (_, i) => ({
    id: `h${Math.floor(i / 40)}:container-${i}`, name: `container-${i}`, container: `container-${i}`,
    host_id: `h${Math.floor(i / 40)}`, host: `Server ${Math.floor(i / 40)}`,
    state: "running", status: "Up 2 hours", tone: "good", url: null, is_self: false,
  }));
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.endsWith("/ext/docker/widgets/matrix")) return ok({ data: rows, meta: {} });
    if (url.endsWith("/ext/docker/stats")) return ok({ data: {}, hosts: {} });
    if (url.endsWith("/ext/docker/image-updates")) return ok({ data: {}, hosts: {} });
    throw new Error(`Unerwartete Anfrage: ${url}`);
  }));
  const view = render(<ContainersPage />);
  await waitFor(() => expect(view.container.querySelectorAll('[data-testid^="row-"]')).toHaveLength(2000), { timeout: 60_000 });
  expect(new Set([...view.container.querySelectorAll('[data-testid^="row-"]')].map((row) => row.getAttribute("data-testid"))))
    .toEqual(new Set(rows.map((row) => `row-${row.id}`)));
  expect(screen.getAllByRole("heading", { level: 3 })).toHaveLength(50);
  expect(screen.getByTestId("row-h49:container-1999")).toHaveTextContent("container-1999");
  cleanup();

  const partial = rows.filter((row) => row.host_id !== "h49");
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.endsWith("/ext/docker/widgets/matrix")) return ok({ data: [
      ...partial, { id: "h49:__error__", host_id: "h49", host: "Server 49", name: "Server 49",
        state: "error", status: "Nicht erreichbar: Server antwortet nicht", tone: "danger", url: null },
    ], meta: {} });
    if (url.endsWith("/ext/docker/stats") || url.endsWith("/ext/docker/image-updates")) return ok({ data: {}, hosts: {} });
    throw new Error(`Unerwartete Anfrage: ${url}`);
  }));
  const next = render(<ContainersPage />);
  await waitFor(() => expect(next.container.querySelectorAll('[data-testid^="row-"]')).toHaveLength(1961), { timeout: 60_000 });
  expect(screen.getAllByRole("heading", { level: 3 })).toHaveLength(50);
  expect(screen.getByText("Nicht erreichbar: Server antwortet nicht")).toBeInTheDocument();
  expect(new Set([...next.container.querySelectorAll('[data-testid^="row-"]')].map((row) => row.getAttribute("data-testid"))))
    .toEqual(new Set([...partial.map((row) => `row-${row.id}`), "row-h49:__error__"]));
});

it("zählt 10000 Pakete genauso wie die sichtbare Liste", async () => {
  window.history.replaceState({}, "", "/ext/system/system?host=h0");
  const updates = Array.from({ length: 10_000 }, (_, i) => ({ package: `paket-${i}`, security: i % 10 === 0 }));
  const info: SystemInfo = {
    host: { id: "h0", name: "Server 0", address: "192.0.2.1" }, os: "Debian GNU/Linux 13", kernel: "6.1",
    arch: "amd64", hostname: "server-0", uptime_s: 100, load: [], cpus: 4, cpu_percent: 0, mem_total: 1e9,
    mem_available: 5e8, swap_total: 0, swap_used: 0, disks: [], failed_units: [], running_units: [],
    updates, reboot_required: false, temperature_c: null, findings: [],
  };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.endsWith("/hosts")) return ok([{ id: "h0", name: "server-0", display_name: "Server 0",
      address: "192.0.2.1", os_family: "linux", has_credential: true, status: "up", tags: [] }]);
    if (url.endsWith("/info")) return ok(info);
    if (url.endsWith("/temp-limit")) return ok({ host_id: "h0", own_c: null, global_c: 75, effective_c: 75 });
    if (url.endsWith("/widgets/health")) return ok({ data: [] });
    if (url.endsWith("/live")) return new Response(JSON.stringify({ detail: "Messung unterbrochen" }), { status: 502 });
    throw new Error(`Unerwartete Anfrage: ${url}`);
  }));
  render(<SystemPage />);
  fireEvent.click(await screen.findByRole("tab", { name: "Zustand & Updates" }));
  const list = await screen.findByTestId("updates");
  const summary = within(list).getByText("10000 Update(s) ausstehend, davon 1000 Sicherheits-Update(s)");
  expect(list).not.toHaveAttribute("open");
  fireEvent.click(summary);
  expect(list).toHaveAttribute("open");
  const rows = within(list).getAllByRole("listitem");
  expect(rows).toHaveLength(updates.length);
  expect(new Set(rows.map((row) => row.textContent))).toEqual(new Set(updates.map((row) => row.package)));
  expect(within(list).getByText("paket-9999")).toBeVisible();
});
