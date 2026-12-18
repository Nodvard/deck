import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { AlarmRules } from "./AlarmRules";

const rules = () => ({
  cpu: { enabled: true, threshold: 90, duration_min: 10, severity: "warning", recovery: 80 },
  load: { enabled: true, threshold: 100, duration_min: 10, severity: "warning", recovery: 80 },
  ram: { enabled: true, threshold: 90, duration_min: 10, severity: "warning", recovery: 85 },
  swap: { enabled: true, threshold: 80, duration_min: 20, severity: "warning", recovery: 60 },
});

function permit(change = true) {
  window.__nodvardDeck = {
    React: undefined as never, ReactDOM: undefined as never, ReactJsxRuntime: undefined as never,
    getAccessToken: () => "tok", confirmDialog: vi.fn(), promptDialog: vi.fn(), hasPermission: () => change,
  };
}

function mockRules(own = false) {
  return vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
    const body = init?.body ? JSON.parse(String(init.body)) : null;
    return new Response(JSON.stringify({ rules: body?.rules ?? rules(), own: init?.method === "PUT" ? body.rules !== null : own, enabled: true }));
  });
}

beforeEach(() => permit());

describe("AlarmRules", () => {
  it("zeigt die Vorlage und speichert eigene Grenzen, Dauer, Stufe und Schalter", async () => {
    const fetch = mockRules();
    vi.stubGlobal("fetch", fetch);
    render(<AlarmRules hostId="h-1" />);
    expect(await screen.findByText("Dieser Server nutzt die Linux-Vorlage.")).toBeInTheDocument();
    expect(screen.getByLabelText("Swap Mindestdauer (Minuten)")).toHaveValue(20);
    fireEvent.change(screen.getByLabelText("CPU Grenze (%)"), { target: { value: "95" } });
    fireEvent.change(screen.getByLabelText("CPU Mindestdauer (Minuten)"), { target: { value: "15" } });
    fireEvent.change(screen.getByLabelText("CPU Meldestufe"), { target: { value: "critical" } });
    fireEvent.change(screen.getByLabelText("CPU Entwarnung bis (%)"), { target: { value: "75" } });
    fireEvent.click(screen.getByLabelText("Swap"));
    fireEvent.click(screen.getByRole("button", { name: "Alarm-Regeln speichern" }));
    await screen.findByText("Alarm-Regeln gespeichert.");
    const [url, init] = fetch.mock.calls.find(([, call]) => call?.method === "PUT")!;
    expect(url).toBe("/api/v1/ext/system/hosts/h-1/alarm-rules");
    const saved = JSON.parse(String(init?.body)).rules;
    expect(saved.cpu).toEqual({ enabled: true, threshold: 95, duration_min: 15, severity: "critical", recovery: 75 });
    expect(saved.swap.enabled).toBe(false);
    expect(screen.getByText("Dieser Server nutzt eigene Regeln.")).toBeInTheDocument();
  });

  it("setzt eigene Regeln zurück und bearbeitet die Vorlage für alle Server", async () => {
    const fetch = mockRules(true);
    vi.stubGlobal("fetch", fetch);
    render(<AlarmRules hostId="h-1" />);
    fireEvent.click(await screen.findByRole("button", { name: "Linux-Vorlage nutzen" }));
    await screen.findByText("Dieser Server nutzt die Linux-Vorlage.");
    const reset = fetch.mock.calls.find(([, call]) => call?.method === "PUT");
    expect(JSON.parse(String(reset?.[1]?.body))).toEqual({ rules: null });
    fireEvent.change(screen.getByLabelText("Regeln bearbeiten für"), { target: { value: "all" } });
    await screen.findByText("Diese Vorlage gilt für Server ohne eigene Regeln.");
    expect(fetch).toHaveBeenLastCalledWith("/api/v1/ext/system/alarm-rules", expect.anything());
    fireEvent.change(screen.getByLabelText("RAM Grenze (%)"), { target: { value: "95" } });
    fireEvent.click(screen.getByRole("button", { name: "Alarm-Regeln speichern" }));
    await screen.findByText("Alarm-Regeln gespeichert.");
    expect(fetch.mock.calls.filter(([, call]) => call?.method === "PUT").at(-1)?.[0]).toBe("/api/v1/ext/system/alarm-rules");
  });

  it.each([
    ["CPU Grenze (%)", "101"],
    ["CPU Grenze (%)", ""],
    ["CPU Entwarnung bis (%)", "90"],
    ["RAM Mindestdauer (Minuten)", "0"],
    ["RAM Mindestdauer (Minuten)", "1441"],
  ])("verhindert das Speichern von %s mit dem Wert %j", async (label, value) => {
    const fetch = mockRules();
    vi.stubGlobal("fetch", fetch);
    render(<AlarmRules hostId="h-1" />);
    fireEvent.click(await screen.findByLabelText("Swap"));
    const save = screen.getByRole("button", { name: "Alarm-Regeln speichern" });
    expect(save).toBeEnabled();
    fireEvent.change(screen.getByLabelText(label), { target: { value } });
    expect(save).toBeDisabled();
    expect(screen.getByRole("alert")).toBeInTheDocument();
    fireEvent.click(save);
    expect(fetch.mock.calls.some(([, call]) => call?.method === "PUT")).toBe(false);
  });

  it("zeigt ohne Änderungsrecht nur gesperrte Werte", async () => {
    permit(false);
    vi.stubGlobal("fetch", mockRules());
    render(<AlarmRules hostId="h-1" />);
    expect(await screen.findByLabelText("CPU Grenze (%)")).toBeDisabled();
    expect(screen.queryByRole("button", { name: "Alarm-Regeln speichern" })).toBeNull();
  });

  it("zeigt Ladefehler mit erneutem Versuch und Fehler beim Speichern", async () => {
    let failing = true;
    const ok = mockRules();
    vi.stubGlobal("fetch", vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => failing || init?.method === "PUT"
      ? new Response(JSON.stringify({ detail: "Keine Verbindung" }), { status: 502 }) : ok(url, init)));
    render(<AlarmRules hostId="h-1" />);
    await screen.findByTestId("load-error");
    failing = false;
    fireEvent.click(screen.getByRole("button", { name: "Erneut versuchen" }));
    fireEvent.change(await screen.findByLabelText("CPU Grenze (%)"), { target: { value: "95" } });
    fireEvent.click(screen.getByRole("button", { name: "Alarm-Regeln speichern" }));
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("Keine Verbindung"));
    expect(screen.getByLabelText("CPU Grenze (%)")).toHaveValue(95);
    expect(screen.getByText("Dieser Server nutzt die Linux-Vorlage.")).toBeInTheDocument();
  });
});
