import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { mockHostsApi, reply } from "../../../test/hostsMock";
import { useAuthStore } from "../../../state/auth";
import { DECK_EDITION, resetEditionStore, useEditionStore } from "../../../state/edition";
import { ReachabilityCard, intervalLabel } from "./ReachabilityCard";

function setUser(permissions: string[]) {
  useAuthStore.setState({
    accessToken: "tok", status: "authenticated", mfaToken: null,
    user: { id: "u1", username: "nico", display_name: "Nico", email: null, is_owner: false, locale: "de", permissions },
  });
}

function renderCard() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={client}><ReachabilityCard /></QueryClientProvider>);
}

const SETTINGS = [
  { key: "autonomy.mode", value: "propose" },
  { key: "hosts.reachability.enabled", value: true },
  { key: "hosts.reachability.interval_minutes", value: 2 },
];

beforeEach(() => setUser(["*"]));
afterEach(() => {
  if (useEditionStore.getState().edition.id === "dock") resetEditionStore();
  vi.clearAllMocks();
  vi.unstubAllGlobals();
});

describe("Karte „Erreichbarkeit prüfen“", () => {
  it("zeigt Schalter und Abstand aus den Einstellungen", async () => {
    mockHostsApi({ "GET /settings": SETTINGS });
    renderCard();
    expect(await screen.findByText("Erreichbarkeit prüfen")).toBeInTheDocument();
    expect(screen.getByRole("switch", { name: "Erreichbarkeit regelmäßig prüfen" })).toHaveAttribute("aria-checked", "true");
    expect(screen.getByRole("combobox", { name: "Wie oft prüfen" })).toHaveValue("2");
    expect(screen.getByRole("button", { name: "Speichern" })).toBeDisabled();
  });

  it("ohne gespeicherte Werte gelten die Vorgaben: an, alle 2 Minuten", async () => {
    mockHostsApi({ "GET /settings": [] });
    renderCard();
    expect(await screen.findByRole("switch", { name: "Erreichbarkeit regelmäßig prüfen" })).toHaveAttribute("aria-checked", "true");
    expect(screen.getByRole("combobox", { name: "Wie oft prüfen" })).toHaveValue("2");
  });

  it("speichert nur, was geändert wurde", async () => {
    const calls = mockHostsApi({
      "GET /settings": SETTINGS,
      "PUT /settings/hosts.reachability.interval_minutes": (c: { body: unknown }) => ({ key: "hosts.reachability.interval_minutes", value: (c.body as { value: number }).value }),
    });
    renderCard();
    fireEvent.change(await screen.findByRole("combobox", { name: "Wie oft prüfen" }), { target: { value: "10" } });
    fireEvent.click(screen.getByRole("button", { name: "Speichern" }));
    expect(await screen.findByText("Gespeichert.")).toBeInTheDocument();
    const puts = calls.filter((c) => c.method === "PUT");
    expect(puts).toHaveLength(1);
    expect(puts[0].path).toBe("/settings/hosts.reachability.interval_minutes");
    expect(puts[0].body).toEqual({ value: 10 });
    expect(screen.getByRole("button", { name: "Speichern" })).toBeDisabled();
  });

  it("Ausschalten schickt nur den Schalter und sperrt die Auswahl", async () => {
    const calls = mockHostsApi({
      "GET /settings": SETTINGS,
      "PUT /settings/hosts.reachability.enabled": { key: "hosts.reachability.enabled", value: false },
    });
    renderCard();
    fireEvent.click(await screen.findByRole("switch", { name: "Erreichbarkeit regelmäßig prüfen" }));
    expect(screen.getByRole("combobox", { name: "Wie oft prüfen" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Speichern" }));
    await screen.findByText("Gespeichert.");
    expect(calls.filter((c) => c.method === "PUT").map((c) => [c.path, c.body])).toEqual([
      ["/settings/hosts.reachability.enabled", { value: false }],
    ]);
  });

  it("zeigt einen Fehler des Servers und lässt den Knopf stehen", async () => {
    mockHostsApi({
      "GET /settings": SETTINGS,
      "PUT /settings/hosts.reachability.interval_minutes": reply(422, { detail: "hosts.reachability.interval_minutes muss zwischen 1 und 60 Minuten liegen." }),
    });
    renderCard();
    fireEvent.change(await screen.findByRole("combobox", { name: "Wie oft prüfen" }), { target: { value: "5" } });
    fireEvent.click(screen.getByRole("button", { name: "Speichern" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("muss zwischen 1 und 60 Minuten liegen");
    expect(screen.getByRole("button", { name: "Speichern" })).toBeEnabled();
  });

  it("zeigt einen ungewöhnlichen gespeicherten Abstand trotzdem an", async () => {
    mockHostsApi({ "GET /settings": [{ key: "hosts.reachability.interval_minutes", value: 45 }] });
    renderCard();
    expect(await screen.findByRole("combobox", { name: "Wie oft prüfen" })).toHaveValue("45");
    expect(screen.getByRole("option", { name: "Alle 45 Minuten" })).toBeInTheDocument();
  });

  it("überwacht Messwerte auch bei ausgeschalteter Portprüfung mit fünf Minuten Wartezeit", async () => {
    mockHostsApi({ "GET /settings": [{ key: "hosts.reachability.enabled", value: false }] });
    renderCard();
    expect(await screen.findByRole("switch", { name: "Bei fehlenden Messwerten warnen" })).toHaveAttribute("aria-checked", "true");
    expect(screen.getByRole("spinbutton", { name: "Zeit ohne Messwerte (Minuten)" })).toHaveValue(5);
    expect(screen.getByRole("spinbutton", { name: "Zeit ohne Messwerte (Minuten)" })).toBeEnabled();
    expect(screen.getByText(/aber die Anmeldung oder die Messung hängt/)).toBeInTheDocument();
  });

  it("lädt und speichert die Zeit ohne Messwerte", async () => {
    const calls = mockHostsApi({
      "GET /settings": [...SETTINGS, { key: "hosts.metrics_alerts.timeout_minutes", value: 12 }],
      "PUT /settings/hosts.metrics_alerts.timeout_minutes": { key: "hosts.metrics_alerts.timeout_minutes", value: 3 },
    });
    renderCard();
    const input = await screen.findByRole("spinbutton", { name: "Zeit ohne Messwerte (Minuten)" });
    expect(input).toHaveValue(12);
    fireEvent.change(input, { target: { value: "3" } });
    fireEvent.click(screen.getByRole("button", { name: "Speichern" }));
    await screen.findByText("Gespeichert.");
    expect(calls.filter((c) => c.method === "PUT").map((c) => [c.path, c.body])).toEqual([
      ["/settings/hosts.metrics_alerts.timeout_minutes", { value: 3 }],
    ]);
  });

  it("schaltet Messwertwarnungen unabhängig aus", async () => {
    const calls = mockHostsApi({
      "GET /settings": SETTINGS,
      "PUT /settings/hosts.metrics_alerts.enabled": { key: "hosts.metrics_alerts.enabled", value: false },
    });
    renderCard();
    fireEvent.click(await screen.findByRole("switch", { name: "Bei fehlenden Messwerten warnen" }));
    expect(screen.getByRole("spinbutton", { name: "Zeit ohne Messwerte (Minuten)" })).toBeDisabled();
    expect(screen.getByRole("combobox", { name: "Wie oft prüfen" })).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: "Speichern" }));
    await screen.findByText("Gespeichert.");
    expect(calls.filter((c) => c.method === "PUT").map((c) => [c.path, c.body])).toEqual([
      ["/settings/hosts.metrics_alerts.enabled", { value: false }],
    ]);
  });

  it.each(["", "0", "61", "1.5"])("lässt die ungültige Wartezeit %s nicht speichern", async (value) => {
    mockHostsApi({ "GET /settings": SETTINGS });
    renderCard();
    fireEvent.change(await screen.findByRole("spinbutton", { name: "Zeit ohne Messwerte (Minuten)" }), { target: { value } });
    expect(screen.getByRole("button", { name: "Speichern" })).toBeDisabled();
  });

  it("speichert das Ausschalten und die Portprüfung trotz ungültiger Wartezeit", async () => {
    const calls = mockHostsApi({
      "GET /settings": [...SETTINGS, { key: "hosts.metrics_alerts.timeout_minutes", value: 12 }],
      "PUT /settings/hosts.reachability.interval_minutes": { key: "hosts.reachability.interval_minutes", value: 5 },
      "PUT /settings/hosts.metrics_alerts.enabled": { key: "hosts.metrics_alerts.enabled", value: false },
    });
    renderCard();
    const minutes = await screen.findByRole("spinbutton", { name: "Zeit ohne Messwerte (Minuten)" });
    fireEvent.change(minutes, { target: { value: "" } });
    fireEvent.click(screen.getByRole("switch", { name: "Bei fehlenden Messwerten warnen" }));
    fireEvent.change(screen.getByRole("combobox", { name: "Wie oft prüfen" }), { target: { value: "5" } });
    const save = screen.getByRole("button", { name: "Speichern" });
    expect(save).toBeEnabled();
    expect(minutes).toHaveValue(12);
    fireEvent.click(save);
    await screen.findByText("Gespeichert.");
    expect(calls.filter((c) => c.method === "PUT").map((c) => [c.path, c.body])).toEqual([
      ["/settings/hosts.reachability.interval_minutes", { value: 5 }],
      ["/settings/hosts.metrics_alerts.enabled", { value: false }],
    ]);
  });

  it("gibt es ohne das Recht settings.write gar nicht und fragt nichts ab", async () => {
    setUser(["hosts.read", "hosts.write"]);
    const calls = mockHostsApi({});
    renderCard();
    await new Promise((r) => setTimeout(r, 30));
    expect(screen.queryByText("Erreichbarkeit prüfen")).toBeNull();
    expect(calls).toHaveLength(0);
  });

  it("meldet, wenn die Einstellung nicht geladen werden kann", async () => {
    mockHostsApi({ "GET /settings": reply(500, { detail: "kaputt" }) });
    renderCard();
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("Die Einstellung konnte nicht geladen werden."));
  });

  it("prüft Ping standardmäßig mit einer Paketverlustgrenze von 25 Prozent", async () => {
    mockHostsApi({ "GET /settings": SETTINGS });
    renderCard();
    expect(await screen.findByRole("switch", { name: "Zusätzlich Ping prüfen" })).toHaveAttribute("aria-checked", "true");
    expect(screen.getByRole("spinbutton", { name: "Warnung ab Paketverlust (%)" })).toHaveValue(25);
    const hint = screen.getByText(/Ping schickt drei kurze Anfragen/);
    expect(hint).toHaveTextContent("Bei eigenen Servern meldet die Port-Prüfung einen Ausfall.");
    expect(hint).toHaveTextContent("Bei Proxmox meldet Deck einen vollständigen Ping-Ausfall kritisch.");
    expect(hint).toHaveTextContent("Bei Proxmox prüft Deck den Port nur mit eingerichtetem Standard-SSH-Zugang.");
    expect(hint).toHaveTextContent("Bei ausgeschaltetem Ping oder fehlender Messung bleiben offene Ping-Alarme bestehen.");
    expect(hint).toHaveTextContent("Im Wartungsfenster bleiben Meldungen im Verlauf, ohne Push.");
  });

  it("speichert die Ping-Grenze und den Schalter einzeln", async () => {
    const calls = mockHostsApi({
      "GET /settings": SETTINGS,
      "PUT /settings/hosts.reachability.loss_percent": { key: "hosts.reachability.loss_percent", value: 50 },
      "PUT /settings/hosts.reachability.ping_enabled": { key: "hosts.reachability.ping_enabled", value: false },
    });
    renderCard();
    fireEvent.change(await screen.findByRole("spinbutton", { name: "Warnung ab Paketverlust (%)" }), { target: { value: "50" } });
    fireEvent.click(screen.getByRole("button", { name: "Speichern" }));
    await screen.findByText("Gespeichert.");
    fireEvent.click(screen.getByRole("switch", { name: "Zusätzlich Ping prüfen" }));
    expect(screen.getByRole("spinbutton", { name: "Warnung ab Paketverlust (%)" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Speichern" }));
    await waitFor(() => expect(calls.filter((c) => c.method === "PUT")).toHaveLength(2));
    expect(calls.filter((c) => c.method === "PUT").map((c) => [c.path, c.body])).toEqual([
      ["/settings/hosts.reachability.loss_percent", { value: 50 }],
      ["/settings/hosts.reachability.ping_enabled", { value: false }],
    ]);
  });

  it.each(["0", "100", "25.5"])("speichert die ungültige Paketverlustgrenze %s nicht", async (value) => {
    mockHostsApi({ "GET /settings": SETTINGS });
    renderCard();
    fireEvent.change(await screen.findByRole("spinbutton", { name: "Warnung ab Paketverlust (%)" }), { target: { value } });
    expect(screen.getByRole("button", { name: "Speichern" })).toBeDisabled();
  });

  it.each([
    ["Zusätzlich Ping prüfen", "hosts.reachability.ping_enabled"],
    ["Erreichbarkeit regelmäßig prüfen", "hosts.reachability.enabled"],
  ])("schaltet %s trotz ungültiger Paketverlustgrenze aus", async (label, key) => {
    const calls = mockHostsApi({ "GET /settings": SETTINGS, [`PUT /settings/${key}`]: { key, value: false } });
    renderCard();
    const loss = await screen.findByRole("spinbutton", { name: "Warnung ab Paketverlust (%)" });
    fireEvent.change(loss, { target: { value: "100" } });
    fireEvent.click(screen.getByRole("switch", { name: label }));
    expect(loss).toBeDisabled();
    const save = screen.getByRole("button", { name: "Speichern" });
    expect(save).toBeEnabled();
    fireEvent.click(save);
    await screen.findByText("Gespeichert.");
    expect(calls.filter((c) => c.method === "PUT").map((c) => [c.path, c.body])).toEqual([
      [`/settings/${key}`, { value: false }],
    ]);
  });
});

describe("intervalLabel", () => {
  it("nennt den Abstand in einfachem Deutsch", () => {
    expect(intervalLabel(1)).toBe("Jede Minute");
    expect(intervalLabel(2)).toBe("Alle 2 Minuten");
    expect(intervalLabel(60)).toBe("Jede Stunde");
  });
});


describe("Ungeplante Neustarts", () => {
  it("speichert Neustartmeldungen und Messwertwarnungen zusammen", async () => {
    const calls = mockHostsApi({
      "GET /settings": SETTINGS,
      "PUT /settings/hosts.reboots.enabled": { key: "hosts.reboots.enabled", value: false },
      "PUT /settings/hosts.reboots.severity": { key: "hosts.reboots.severity", value: "critical" },
      "PUT /settings/hosts.metrics_alerts.enabled": { key: "hosts.metrics_alerts.enabled", value: false },
      "PUT /settings/hosts.metrics_alerts.timeout_minutes": { key: "hosts.metrics_alerts.timeout_minutes", value: 3 },
    });
    renderCard();
    fireEvent.change(await screen.findByRole("combobox", { name: "Meldestufe bei Neustart" }), { target: { value: "critical" } });
    fireEvent.click(screen.getByRole("switch", { name: "Ungeplante Neustarts melden" }));
    fireEvent.change(screen.getByRole("spinbutton", { name: "Zeit ohne Messwerte (Minuten)" }), { target: { value: "3" } });
    fireEvent.click(screen.getByRole("switch", { name: "Bei fehlenden Messwerten warnen" }));
    fireEvent.click(screen.getByRole("button", { name: "Speichern" }));
    await screen.findByText("Gespeichert.");
    expect(calls.filter((c) => c.method === "PUT").map((c) => [c.path, c.body])).toEqual([
      ["/settings/hosts.reboots.enabled", { value: false }],
      ["/settings/hosts.reboots.severity", { value: "critical" }],
      ["/settings/hosts.metrics_alerts.enabled", { value: false }],
      ["/settings/hosts.metrics_alerts.timeout_minutes", { value: 3 }],
    ]);
    expect(screen.getByRole("button", { name: "Speichern" })).toBeDisabled();
  });

  it("ist standardmäßig eingeschaltet und erklärt Prüfung und Entwarnung", async () => {
    mockHostsApi({ "GET /settings": [] });
    renderCard();
    expect(await screen.findByRole("switch", { name: "Ungeplante Neustarts melden" })).toHaveAttribute("aria-checked", "true");
    expect(screen.getByRole("combobox", { name: "Meldestufe bei Neustart" })).toHaveValue("warning");
    expect(screen.getByText(/Ohne Messwerte ist keine Prüfung möglich/)).toHaveTextContent("Entwarnung als Info");
    expect(screen.getByRole("option", { name: "Kritisch" })).toBeInTheDocument();
  });

  it("zeigt in Dock nur die verfügbare Portprüfung", async () => {
    useEditionStore.setState({
      edition: { ...DECK_EDITION, id: "dock", product_name: "Nodvard Dock", choose_modules: false },
      loaded: true,
    });
    mockHostsApi({ "GET /settings": SETTINGS });
    const { unmount } = renderCard();
    expect(await screen.findByRole("switch", { name: "Erreichbarkeit regelmäßig prüfen" })).toBeVisible();
    expect(screen.queryByRole("switch", { name: "Ungeplante Neustarts melden" })).not.toBeInTheDocument();
    expect(screen.queryByRole("combobox", { name: "Meldestufe bei Neustart" })).not.toBeInTheDocument();
    expect(screen.queryByRole("switch", { name: "Bei fehlenden Messwerten warnen" })).not.toBeInTheDocument();
    unmount();
  });

  it("speichert die Meldestufe und den Schalter unabhängig von der Erreichbarkeit", async () => {
    const calls = mockHostsApi({
      "GET /settings": SETTINGS,
      "PUT /settings/hosts.reboots.enabled": { key: "hosts.reboots.enabled", value: false },
      "PUT /settings/hosts.reboots.severity": { key: "hosts.reboots.severity", value: "critical" },
    });
    renderCard();
    fireEvent.change(await screen.findByRole("combobox", { name: "Meldestufe bei Neustart" }), { target: { value: "critical" } });
    fireEvent.click(screen.getByRole("switch", { name: "Ungeplante Neustarts melden" }));
    expect(screen.getByRole("combobox", { name: "Meldestufe bei Neustart" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Speichern" }));
    await screen.findByText("Gespeichert.");
    expect(calls.filter((c) => c.method === "PUT").map((c) => [c.path, c.body])).toEqual([
      ["/settings/hosts.reboots.enabled", { value: false }],
      ["/settings/hosts.reboots.severity", { value: "critical" }],
    ]);
    expect(screen.getByRole("switch", { name: "Erreichbarkeit regelmäßig prüfen" })).toHaveAttribute("aria-checked", "true");
  });

  it("zeigt gespeicherte Werte und meldet Speicherfehler", async () => {
    mockHostsApi({
      "GET /settings": [{ key: "hosts.reboots.enabled", value: false }, { key: "hosts.reboots.severity", value: "info" }],
      "PUT /settings/hosts.reboots.enabled": reply(500, { detail: "Speichern fehlgeschlagen." }),
    });
    renderCard();
    expect(await screen.findByRole("switch", { name: "Ungeplante Neustarts melden" })).toHaveAttribute("aria-checked", "false");
    expect(screen.getByRole("combobox", { name: "Meldestufe bei Neustart" })).toHaveValue("info");
    fireEvent.click(screen.getByRole("switch", { name: "Ungeplante Neustarts melden" }));
    fireEvent.click(screen.getByRole("button", { name: "Speichern" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Speichern fehlgeschlagen.");
    expect(screen.getByRole("button", { name: "Speichern" })).toBeEnabled();
  });
});
