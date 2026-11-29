import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";

import { ContainersPage } from "./ContainersPage";
import { ResourceList } from "./Resources";

const image = { id: "aaa111", name: "app:latest", dangling: false, size: 1_200_000_000, created: null, in_use: false };
const disk = [
  { type: "Images", label: "Images", total: 5, active: 1, size: 3_866_000_000, reclaimable: 393_100_000 },
  { type: "Build Cache", label: "Build-Cache", total: 388, active: 0, size: 10_150_000_000, reclaimable: 9_113_000_000 },
];
let images: (Omit<typeof image, "name" | "in_use"> & { name: string | null; in_use: boolean | null })[];
let usage: (Omit<(typeof disk)[number], "reclaimable"> & { reclaimable: number | null })[];
let running: boolean;
let health: string | null;
let portsUnknown: boolean;

beforeEach(() => {
  window.history.replaceState({}, "", "/ext/docker/matrix");
  window.__nodvardDeck = {
    React: undefined as never, ReactDOM: undefined as never, ReactJsxRuntime: undefined as never,
    getAccessToken: () => "tok", confirmDialog: vi.fn().mockResolvedValue(false), promptDialog: vi.fn(),
    hasPermission: () => true,
  };
  running = false;
  health = "unhealthy";
  portsUnknown = false;
  usage = disk;
  images = [image, { ...image, name: "app:stable" },
    { ...image, id: "bbb222", name: null, dangling: true },
    { ...image, id: "ccc333", name: "used:latest", in_use: true },
    { ...image, id: "ddd444", name: "unknown:latest", in_use: null }];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.includes("/widgets/matrix")) return Response.json({ data: [
      { id: "h1:web", name: "web", host: "docker", host_id: "h1", container: "web", state: "exited", tone: "neutral", status: "Exited (0)" },
    ] });
    if (url.endsWith("/stats")) return Response.json({ data: {} });
    if (url.endsWith("/hosts/h1/docker")) return Response.json({ disk: usage, images });
    if (url.endsWith("/hosts/h1/images")) return Response.json({ total_size_bytes: 423_200_000, images: [
      { id: "aaa111", short_id: "aaa111", names: ["app:latest"], size_bytes: 13_600_000,
        dangling: false, used_by: [], in_use: false, removable: true },
    ] });
    if (url.endsWith("/inspect")) return Response.json({
      image: "app:latest", image_id: null, started_at: null, finished_at: null, running, exit_code: 0,
      oom_killed: false, health, restart_policy: "no", restart_count: 0, privileged: false,
      network_mode: "bridge", memory_limit: 4 * 1024 ** 3,
      ports: portsUnknown ? [] : [{ container: "80/tcp", published: ["8080"] }], ports_unknown: portsUnknown,
      mounts: [], networks: [], env_keys: [], compose: null,
    });
    return Response.json({ data: {}, hosts: {} });
  }));
});

async function storage() {
  render(<ContainersPage />);
  fireEvent.click(await screen.findByRole("button", { name: "Docker-Speicher" }));
  return within(await screen.findByTestId("storage-h1"));
}

it("zeigt Docker-Größen dezimal mit der Genauigkeit von system df", async () => {
  const panel = await storage();
  expect(panel.getByText("3.866 GB")).toBeInTheDocument();
  expect(panel.getByText("10.15 GB")).toBeInTheDocument();
  expect(panel.getAllByText("1.2 GB").length).toBe(5);
});

it("zeigt auch Ressourcen und Plattenbelegung in dezimalen Docker-Einheiten", async () => {
  render(<ResourceList hostId="h1" kind="images" />);
  expect(await screen.findByText("Plattenbelegung der Images: 423.2 MB")).toBeInTheDocument();
  expect(screen.getByText("13.6 MB")).toBeInTheDocument();
});

it("zeigt RAM-Limits weiterhin binär", async () => {
  render(<ContainersPage />);
  fireEvent.click(await screen.findByRole("button", { name: "Details" }));
  const panel = within(await screen.findByTestId("inspect-h1:web"));
  expect(panel.getByText("4 GB")).toBeInTheDocument();
});

it("erklärt unbekannte Ports bei einem älteren Hilfsskript", async () => {
  portsUnknown = true;
  render(<ContainersPage />);
  fireEvent.click(await screen.findByRole("button", { name: "Details" }));
  const panel = within(await screen.findByTestId("inspect-h1:web"));
  expect(panel.getByText(/Ports unbekannt.*Hilfsskript.*älter/)).toBeInTheDocument();
  expect(panel.getByText(/Einrichtungsbefehl.*erneut/)).toBeInTheDocument();
  expect(panel.getByText("Konfigurierte Ports (Container gestoppt)").nextElementSibling?.textContent).not.toBe("keine");
});

it.each(["healthy", "unhealthy", "starting", null])("zeigt bei gestoppten Containern keinen alten Healthcheck: %s", async (status) => {
  health = status;
  render(<ContainersPage />);
  fireEvent.click(await screen.findByRole("button", { name: "Details" }));
  const panel = within(await screen.findByTestId("inspect-h1:web"));
  expect(panel.getByText("gestoppt")).toBeInTheDocument();
  expect(panel.getByText("Konfigurierte Ports (Container gestoppt)")).toBeInTheDocument();
  expect(panel.getByText("8080 → 80/tcp")).toBeInTheDocument();
});

it("verwendet für mehrere Tags derselben Image-ID verschiedene Zeilenschlüssel", async () => {
  const errors = vi.spyOn(console, "error").mockImplementation(() => {});
  try {
    const panel = await storage();
    expect(panel.getByText("app:latest")).toBeInTheDocument();
    expect(panel.getByText("app:stable")).toBeInTheDocument();
    expect(errors.mock.calls.filter((call) => call.some((part) => String(part).includes("same key")))).toEqual([]);
  } finally {
    errors.mockRestore();
  }
});

it.each([
  ["Verwaiste Images entfernen", "1 Image", "bbb222"],
  ["Ungenutzte Images entfernen", "2 Images", "aaa111"],
  ["Build-Cache leeren", "verwaisten Build-Cache", "Platz für diese Auswahl unbekannt"],
])("zeigt eine eigene Vorschau samt Rückfrage: %s", async (label, count, target) => {
  const panel = await storage();
  const preview = panel.getByRole("group", { name: `Vorschau: ${label}` });
  expect(preview.textContent).toContain(count);
  expect(preview.textContent).toContain(target);
  expect(preview.textContent).not.toContain("ccc333");
  expect(preview.textContent).not.toContain("ddd444");
  expect(preview.textContent).not.toContain("1.2 GB");
  fireEvent.click(within(preview).getByRole("button", { name: label }));
  await waitFor(() => expect(window.__nodvardDeck.confirmDialog).toHaveBeenCalled());
  const text = vi.mocked(window.__nodvardDeck.confirmDialog).mock.calls[0][0];
  expect(text).toContain(count);
  expect(text).toContain(target);
  expect(vi.mocked(fetch).mock.calls.some(([, init]) => init?.method === "POST")).toBe(false);
});

it("ordnet Dockers Freigabe-Schätzung nur allen ungenutzten Images zu", async () => {
  const panel = await storage();
  expect(panel.queryByText(/frei machbar/)).toBeNull();
  const all = panel.getByRole("group", { name: "Vorschau: Ungenutzte Images entfernen" });
  expect(all.textContent).toContain("Docker schätzt für alle ungenutzten Images: 393.1 MB");
  expect(all.textContent).toContain("Nutzung unbekannt");
  expect(panel.getByRole("group", { name: "Vorschau: Verwaiste Images entfernen" }).textContent).toContain("Platz für diese Auswahl unbekannt");
  expect(panel.getByRole("group", { name: "Vorschau: Build-Cache leeren" }).textContent).not.toContain("9.113 GB");
});

it.each([null, 0])("unterscheidet fehlende Schätzung von null Byte: %s", async (reclaimable) => {
  usage = [{ ...disk[0], reclaimable }];
  const panel = await storage();
  const all = panel.getByRole("group", { name: "Vorschau: Ungenutzte Images entfernen" });
  expect(all.textContent).toContain(reclaimable === null ? "Platz für diese Auswahl unbekannt" : "Docker schätzt für alle ungenutzten Images: 0 B");
});

it.each(["Verwaiste Images entfernen", "Ungenutzte Images entfernen"])("begrenzt die Vorschau und Rückfrage: %s", async (label) => {
  images = Array.from({ length: 108 }, (_, i) => ({ ...image, id: `image${i}`, dangling: true }));
  images.push({ ...images[0], name: "app:stable" });
  const panel = await storage();
  const preview = panel.getByRole("group", { name: `Vorschau: ${label}` });
  const text = preview.querySelector("p")!.textContent!;
  expect(text).toContain("108 Images");
  expect(text).toContain("image4");
  expect(text).not.toContain("image5");
  expect(text).toContain("… und 103 weitere");
  if (label === "Verwaiste Images entfernen") expect(text).not.toContain("neu bauen");
  else expect(text).toContain("Selbst gebaute Images musst du bei Bedarf neu bauen.");
  fireEvent.click(within(preview).getByRole("button", { name: label }));
  await waitFor(() => expect(window.__nodvardDeck.confirmDialog).toHaveBeenCalled());
  expect(vi.mocked(window.__nodvardDeck.confirmDialog).mock.calls[0][0]).toContain(text);
});

it("unterscheidet bekannte Kandidaten von Dockers gesamter Schätzung", async () => {
  const panel = await storage();
  const preview = panel.getByRole("group", { name: "Vorschau: Ungenutzte Images entfernen" });
  expect(preview.textContent).toContain("2 Images nachweislich ungenutzt");
  expect(preview.textContent).toContain("unabhängig von dieser Liste");
  expect(preview.textContent).toContain("Nutzung unbekannt: 1");
});
