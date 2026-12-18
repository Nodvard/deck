import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";

import { ServiceWatch } from "./ServiceWatch";

const url = "/api/v1/ext/system/hosts/h/service-watch";

beforeEach(() => {
  window.__nodvardDeck = {
    React: undefined as never, ReactDOM: undefined as never, ReactJsxRuntime: undefined as never,
    getAccessToken: () => "tok", confirmDialog: vi.fn(), promptDialog: vi.fn(), hasPermission: () => true,
  };
});

function mockConfig(units: string[] = [], enabled = true, excluded?: boolean) {
  const puts: { url: string; units: string[] }[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === "PUT") {
      units = JSON.parse(String(init.body)).units;
      puts.push({ url: String(input), units });
    }
    return new Response(JSON.stringify({ units, enabled, interval_min: 2, excluded }));
  }));
  return puts;
}

it("speichert ausgewählte und manuell ergänzte Dienste für diesen Server", async () => {
  const puts = mockConfig();
  render(<ServiceWatch hostId="h" units={["nginx.service", "ssh.service", "x.timer"]} />);
  fireEvent.click(await screen.findByLabelText("nginx.service"));
  expect(screen.queryByLabelText("x.timer")).toBeNull();
  fireEvent.change(screen.getByLabelText("Weiterer Dienst"), { target: { value: "backup@home.service" } });
  fireEvent.click(screen.getByRole("button", { name: "Hinzufügen" }));
  expect(screen.getByLabelText("backup@home.service")).toBeChecked();
  fireEvent.click(screen.getByRole("button", { name: "Auswahl speichern" }));
  await screen.findByText("Auswahl gespeichert.");
  expect(puts).toEqual([{ url, units: ["nginx.service", "backup@home.service"] }]);
  expect(screen.getByText(/Prüfung alle 2/)).toBeInTheDocument();
});

it("lädt gespeicherte gestoppte Dienste und erlaubt eine leere Auswahl", async () => {
  const puts = mockConfig(["gestoppt.service"]);
  render(<ServiceWatch hostId="h" units={[]} />);
  fireEvent.click(await screen.findByLabelText("gestoppt.service"));
  fireEvent.click(screen.getByRole("button", { name: "Auswahl speichern" }));
  await screen.findByText("Auswahl gespeichert.");
  expect(puts[0].units).toEqual([]);
});

it("zeigt ohne Änderungsrecht nur die Auswahl", async () => {
  window.__nodvardDeck.hasPermission = () => false;
  const puts = mockConfig(["nginx.service"]);
  render(<ServiceWatch hostId="h" units={["nginx.service"]} />);
  expect(await screen.findByLabelText("nginx.service")).toBeDisabled();
  expect(screen.queryByLabelText("Weiterer Dienst")).toBeNull();
  expect(screen.queryByRole("button", { name: "Auswahl speichern" })).toBeNull();
  expect(puts).toEqual([]);
});

it.each(["*.service", "a.timer", "$(id).service", "a;id.service"])("nimmt %s nicht als Dienst an", async (value) => {
  mockConfig();
  render(<ServiceWatch hostId="h" units={[]} />);
  fireEvent.change(await screen.findByLabelText("Weiterer Dienst"), { target: { value } });
  expect(screen.getByRole("button", { name: "Hinzufügen" })).toBeDisabled();
});

it("nennt eine ausgeschaltete Prüfung", async () => {
  mockConfig([], false);
  render(<ServiceWatch hostId="h" units={[]} />);
  expect(await screen.findByText(/in den Moduleinstellungen ausgeschaltet/)).toBeInTheDocument();
});

it("zeigt für einen ausgeschlossenen Server keine Prüffrequenz und lässt die Auswahl speichern", async () => {
  const puts = mockConfig([], true, true);
  render(<ServiceWatch hostId="h" units={["nginx.service"]} />);
  fireEvent.click(await screen.findByLabelText("nginx.service"));
  expect(screen.getByText(/unter „Server ohne Warnungen“ ausgeschlossen/)).toBeInTheDocument();
  expect(screen.queryByText(/Prüfung alle/)).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Auswahl speichern" }));
  await screen.findByText("Auswahl gespeichert.");
  expect(puts).toEqual([{ url, units: ["nginx.service"] }]);
  expect(screen.queryByText(/Prüfung alle/)).toBeNull();
});

it("zeigt Ladefehler mit erneutem Versuch", async () => {
  vi.stubGlobal("fetch", vi.fn().mockRejectedValueOnce(new Error("Verbindung unterbrochen"))
    .mockResolvedValue(new Response(JSON.stringify({ units: [], enabled: true, interval_min: 2 }))));
  render(<ServiceWatch hostId="h" units={[]} />);
  expect(await screen.findByRole("alert")).toHaveTextContent("Verbindung unterbrochen");
  fireEvent.click(screen.getByRole("button", { name: "Erneut versuchen" }));
  expect(await screen.findByLabelText("Weiterer Dienst")).toBeInTheDocument();
});

it("behält die Auswahl bei einem Speicherfehler", async () => {
  mockConfig();
  render(<ServiceWatch hostId="h" units={["nginx.service"]} />);
  fireEvent.click(await screen.findByLabelText("nginx.service"));
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({ detail: "Speichern fehlgeschlagen" }), { status: 500 })));
  fireEvent.click(screen.getByRole("button", { name: "Auswahl speichern" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Speichern fehlgeschlagen");
  expect(screen.getByLabelText("nginx.service")).toBeChecked();
});

it("verwirft eine verspätete Antwort des zuvor gewählten Servers", async () => {
  let release: (response: Response) => void = () => undefined;
  const slow = new Promise<Response>((resolve) => { release = resolve; });
  vi.stubGlobal("fetch", vi.fn().mockReturnValueOnce(slow).mockResolvedValueOnce(
    new Response(JSON.stringify({ units: ["neu.service"], enabled: true, interval_min: 5 })),
  ));
  const view = render(<ServiceWatch hostId="alt" units={[]} />);
  view.rerender(<ServiceWatch hostId="neu" units={[]} />);
  expect(await screen.findByLabelText("neu.service")).toBeChecked();
  release(new Response(JSON.stringify({ units: ["alt.service"], enabled: true, interval_min: 2 })));
  await waitFor(() => expect(screen.queryByLabelText("alt.service")).toBeNull());
  expect(screen.getByLabelText("neu.service")).toBeChecked();
});
