import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ComponentProps } from "react";
import { describe, expect, it, vi } from "vitest";

import { stats } from "../components/TimeSeriesChart";
import { useAuthStore } from "../state/auth";
import { HostHistory } from "./HostHistory";

const GB = 1024 ** 3;

function renderPingHistory(series: Record<string, (number | null)[]>, extra: Record<string, unknown> = {}) {
  const timestamps = Array.from({ length: 10 }, (_, index) => 120 + 30 * index);
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({
    range: "1h", source: "lattice", step_s: 30, timestamps, max: {},
    series: Object.fromEntries(
      Object.entries(series).map(([key, values]) => [key, timestamps.map((_, index) =>
        index % 4 === 0 ? values[index / 4] : null,
      )]),
    ),
    ...extra,
  }))));
  useAuthStore.setState({ accessToken: "tok", status: "authenticated" } as never);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={client}><HostHistory hostId="ping-host" /></QueryClientProvider>);
}

describe("Ping-Verlauf", () => {
  it("zeigt Paketverlust und Ausfall getrennt von der Port-Prüfung", async () => {
    renderPingHistory({
      ping_loss_percent: [33.3, 100, 0], ping_down_percent: [0, 100, 0],
      port_down_percent: [0, 0, 0], ping_available: [1, 1, 1],
    });
    const loss = await screen.findByTestId("chart-Paketverlust (Ping)");
    expect(loss).toHaveTextContent("verlorene Pakete");
    expect(loss.querySelectorAll("svg circle")).toHaveLength(3);
    const outage = screen.getByTestId("chart-Ausfall");
    expect(outage).toHaveTextContent("Ping ausgefallen");
    expect(outage).toHaveTextContent("Port ausgefallen");
    expect(outage.querySelectorAll("svg circle")).toHaveLength(6);
    expect(screen.getByText(/Paketverlust zeigt den Anteil fehlender Ping-Antworten/)).toBeInTheDocument();
  });

  it("zeigt den Rückfall auf die Port-Prüfung ohne erfundene Ping-Werte", async () => {
    renderPingHistory({ port_down_percent: [0, 100, 0], ping_available: [0, 0, 0] }, { ping_available_latest: 0 });
    expect(await screen.findByText(/Ping ist hier nicht möglich oder wurde blockiert/)).toHaveTextContent("Paketverlust kann dabei nicht gemessen werden");
    expect(screen.getByTestId("chart-Ausfall")).toHaveTextContent("Port ausgefallen");
    expect(screen.queryByTestId("chart-Paketverlust (Ping)")).toBeNull();
  });

  it("unterscheidet ausgeschalteten Ping von fehlender Unterstützung", async () => {
    renderPingHistory({ port_down_percent: [0, 0, 0], ping_available: [-1, -1, -1] }, { ping_available_latest: -1 });
    expect(await screen.findByText("Ping ist ausgeschaltet.")).toBeInTheDocument();
    expect(screen.queryByText(/Ping ist hier nicht möglich/)).toBeNull();
  });

  it.each([
    ["unresolved", "Die Adresse für die Ping-Prüfung konnte nicht aufgelöst werden."],
    ["timeout", "Die Ping-Prüfung hat zu lange gedauert."],
  ])("zeigt den Grund für eine fehlende Messung (%s)", async (reason, message) => {
    renderPingHistory({ ping_available: [0, 0, 0] }, { ping_available_latest: 0, ping_error_latest: reason });
    expect(await screen.findByText(message, { exact: false })).toBeInTheDocument();
    expect(screen.queryByText(/Deck nutzt die Port-Prüfung/)).toBeNull();
    expect(screen.queryByTestId("chart-Paketverlust (Ping)")).toBeNull();
  });

  it("verwendet bei gemischten Messungen den letzten Ping-Zustand", async () => {
    renderPingHistory({ port_down_percent: [0, 0, 0], ping_available: [1, 1, 0] }, { ping_available_latest: -1 });
    expect(await screen.findByText(/Ping ist ausgeschaltet/)).toBeInTheDocument();
    expect(screen.queryByText(/Ping ist hier nicht möglich/)).toBeNull();
  });

  it("zeigt verfügbare Kurven mit einem Hinweis auf die ausgefallene Quelle", async () => {
    renderPingHistory(
      { ping_loss_percent: [33.3, 0, 0] },
      { unavailable_sources: ["provider"] },
    );
    expect(await screen.findByText("Der Verlauf vom Anbieter ist nicht abrufbar.")).toBeInTheDocument();
    expect(screen.getByTestId("chart-Paketverlust (Ping)")).toBeInTheDocument();
    expect(fetch).toHaveBeenCalledWith(
      "/api/v1/hosts/ping-host/metrics/history?range=1h&include_partial=true", expect.anything(),
    );
  });

  it("zeigt Ping und Dateisysteme samt Hinweisen im ergänzten Verlauf", async () => {
    renderPingHistory({
      ping_loss_percent: [33.3, 0, 0], "fs_used_percent:/srv": [40, 50, 60],
    }, { ping_available_latest: -1, includes_provider_history: true });
    expect(await screen.findByTestId("chart-Paketverlust (Ping)")).toBeInTheDocument();
    expect(screen.getByTestId("chart-Dateisystem /srv")).toBeInTheDocument();
    expect(screen.getByText("Ping ist ausgeschaltet.")).toBeInTheDocument();
    expect(screen.getByText(/Paketverlust zeigt den Anteil fehlender Ping-Antworten/)).toBeInTheDocument();
    expect(screen.getByText(/Wähle „7 Tage“ für den Wochenverlauf/)).toBeInTheDocument();
    expect(screen.getByText(/Quelle: Eigene Messung und eingelesene Werte/)).toBeInTheDocument();
  });
});

function history(range: string) {
  return {
    range, source: "lattice", step_s: 30, timestamps: [100, 130, 160, 190], max: {},
    series: {
      cpu_percent: [10, 30, null, 50],
      mem_used_bytes: [1 * GB, 1.5 * GB, null, 2 * GB],
      mem_total_bytes: [4 * GB, 4 * GB, null, 4 * GB],
      temp_c: [50, 51, null, 52],
      swap_used_bytes: [null, null, null, null],
    },
  };
}

function renderHistory(calls: string[], status = 200, props: Partial<ComponentProps<typeof HostHistory>> = {}, empty = false, source = "lattice") {
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const url = typeof input === "string" ? input : input.toString();
    calls.push(url);
    const range = new URL(url, "http://x").searchParams.get("range") ?? "1h";
    if (status !== 200) return new Response(JSON.stringify({ detail: "Kein MetricsProvider" }), { status });
    const body = empty ? { ...history(range), source, series: {} } : history(range);
    return new Response(JSON.stringify(body), { status: 200 });
  }));
  useAuthStore.setState({ accessToken: "tok", status: "authenticated" } as never);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <HostHistory hostId="h-pi" {...props} />
    </QueryClientProvider>,
  );
}

describe("HostHistory", () => {
  it("zeigt nur Diagramme mit Werten, Legende mit aktuell/min/Ø/max", async () => {
    const calls: string[] = [];
    renderHistory(calls);
    const cpu = await screen.findByTestId("chart-CPU");
    // aktuell 50, min 10, Mittel 30 (Lücke zählt nicht), max 50
    expect(cpu.querySelector("tbody")?.textContent).toBe("Auslastung50 %10 %30 %50 %");
    expect(screen.getByTestId("chart-Arbeitsspeicher")).toBeInTheDocument();
    expect(screen.getByTestId("chart-Temperatur")).toBeInTheDocument();
    expect(screen.queryByTestId("chart-Auslagerung (Swap)")).toBeNull();
    expect(screen.getByText(/Quelle: Eigene Messung · Auflösung 30 s/)).toBeInTheDocument();
  });

  it("Zeitraum-Wahl fragt den passenden Verlauf ab", async () => {
    const calls: string[] = [];
    renderHistory(calls);
    await screen.findByTestId("chart-CPU");
    fireEvent.click(screen.getByRole("button", { name: "7 Tage" }));
    await waitFor(() => expect(calls.some((c) => c.endsWith("/hosts/h-pi/metrics/history?range=7d&include_partial=true"))).toBe(true));
    expect(screen.getByRole("button", { name: "7 Tage" })).toHaveAttribute("aria-pressed", "true");
  });

  it("ohne Anbieter (404) verschwindet der Abschnitt ganz", async () => {
    const calls: string[] = [];
    const { container } = renderHistory(calls, 404);
    await waitFor(() => expect(calls.length).toBe(1));
    await waitFor(() => expect(container.querySelector('[data-testid="host-history"]')).toBeNull());
  });

  describe("ohne Messwerte", () => {
    it("Server online: Hinweis auf die ersten Messwerte", async () => {
      renderHistory([], 200, { host: { status: "up", last_seen_at: "2026-10-01T10:00:00Z" }, canCheck: true }, true);
      const text = (await screen.findByText(/Noch keine Messwerte\./)).textContent ?? "";
      expect(text).toContain("alle 30 Sekunden, in ein paar Minuten erscheinen die ersten Kurven");
      expect(text).not.toContain("--");
      expect(screen.queryByTestId("history-no-connection")).toBeNull();
    });

    it("Server antwortet, Anmeldung nie belegt: Hinweis auf den Zugang statt „in ein paar Minuten“", async () => {
      const credential = { id: "c1", kind: "ssh_key" as const, username: "nodvard", port: 22 };
      renderHistory([], 200, { host: { status: "up", last_seen_at: "2026-10-01T10:00:00Z", credential, login_ok_at: null }, canCheck: true }, true);
      const note = await screen.findByTestId("history-login-unproven");
      expect(note.textContent).toContain("die Anmeldung ist noch nicht bestätigt");
      expect(note.textContent).not.toContain("in ein paar Minuten");
      expect(screen.getByRole("link", { name: "Zum Zugang" })).toHaveAttribute("href", "#zugang");
    });

    it("Anmeldung belegt, aber noch keine Messwerte: Kurven kommen gleich", async () => {
      const credential = { id: "c1", kind: "ssh_key" as const, username: "nodvard", port: 22 };
      renderHistory([], 200, { host: { status: "up", last_seen_at: "2026-10-01T10:00:00Z", credential, login_ok_at: "2026-10-01T10:00:00Z" }, canCheck: true }, true);
      expect((await screen.findByText(/Noch keine Messwerte\./)).textContent).toContain("in ein paar Minuten erscheinen die ersten Kurven");
      expect(screen.queryByTestId("history-login-unproven")).toBeNull();
    });

    it("Server hat nie geantwortet: klarer Hinweis auf den Zugang statt „in ein paar Minuten“", async () => {
      renderHistory([], 200, { host: { status: "down", last_seen_at: null }, canCheck: true }, true);
      const note = await screen.findByTestId("history-no-connection");
      expect(note.textContent).toContain("Noch keine Verbindung, prüfe zuerst den Zugang.");
      expect(note.textContent).not.toContain("in ein paar Minuten");
      expect(screen.getByRole("link", { name: "Zum Zugang" })).toHaveAttribute("href", "#zugang");
    });

    it("noch nie geprüft (Zustand unbekannt) zählt genauso", async () => {
      renderHistory([], 200, { host: { status: "unknown", last_seen_at: null }, canCheck: true }, true);
      expect((await screen.findByTestId("history-no-connection")).textContent).toContain("Noch keine Verbindung");
    });

    it("ohne Recht zum Prüfen: kein Verweis auf eine Karte, die es für die Person nicht gibt", async () => {
      renderHistory([], 200, { host: { status: "down", last_seen_at: null }, canCheck: false }, true);
      const note = await screen.findByTestId("history-no-connection");
      expect(note.textContent).toContain("Noch keine Verbindung zu diesem Server");
      expect(note.textContent).not.toContain("prüfe zuerst");
      expect(screen.queryByRole("link", { name: "Zum Zugang" })).toBeNull();
    });

    it("Server hat früher geantwortet, jetzt nicht: sagt das, ohne auf den Zugang zu verweisen", async () => {
      renderHistory([], 200, { host: { status: "down", last_seen_at: "2026-10-01T09:00:00Z" }, canCheck: true }, true);
      const note = await screen.findByTestId("history-no-connection");
      expect(note.textContent).toContain("der Server antwortet gerade nicht");
      expect(screen.queryByRole("link", { name: "Zum Zugang" })).toBeNull();
    });

    it("Werte vom Anbieter (z. B. Proxmox): bleibt beim allgemeinen Satz", async () => {
      renderHistory([], 200, { host: { status: "stopped", last_seen_at: null }, canCheck: true }, true, "provider");
      await screen.findByText(/Noch keine Messwerte\./);
      expect(screen.queryByTestId("history-no-connection")).toBeNull();
    });
  });

  describe("Quelle des Verlaufs vom Anbieter", () => {
    const host = { status: "up", last_seen_at: "2026-10-01T10:00:00Z", provider_ext_id: "proxmox" };

    function renderProviderHistory(extensions: unknown, props: Partial<ComponentProps<typeof HostHistory>> = {}, mixed = false) {
      vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/extensions")) {
          return extensions === null ? new Response(JSON.stringify({ detail: "kaputt" }), { status: 500 }) : new Response(JSON.stringify(extensions));
        }
        return new Response(JSON.stringify({
          ...history("1h"), source: mixed ? "lattice" : "provider", includes_provider_history: mixed,
        }));
      }));
      useAuthStore.setState({ accessToken: "tok", status: "authenticated" } as never);
      render(
        <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
          <HostHistory hostId="vm-1" host={host} {...props} />
        </QueryClientProvider>,
      );
    }

    it("nennt das Modul, das den Server eingelesen hat, statt fest „Proxmox“", async () => {
      renderProviderHistory([{ id: "proxmox", name: "Eigener Hypervisor", state: "enabled" }]);
      expect(await screen.findByText(/Quelle: Eigener Hypervisor · Auflösung 30 s/)).toBeInTheDocument();
      expect(screen.queryByText(/Quelle: Proxmox/)).toBeNull();
    });

    it("nennt bei einem ergänzten Verlauf beide Quellen", async () => {
      renderProviderHistory([{ id: "proxmox", name: "Proxmox VE", state: "enabled" }], {}, true);
      expect(await screen.findByText(/Quelle: Eigene Messung und Proxmox VE · Auflösung 30 s/)).toBeInTheDocument();
    });

    it("kennt auch ein ausgeschaltetes Modul beim Namen", async () => {
      renderProviderHistory([{ id: "proxmox", name: "Proxmox VE", state: "disabled" }]);
      expect(await screen.findByText(/Quelle: Proxmox VE/)).toBeInTheDocument();
    });

    it("solange die Modul-Liste fehlt (oder nicht abrufbar ist): „Quelle: eingelesen“", async () => {
      renderProviderHistory(null);
      expect(await screen.findByText(/Quelle: eingelesen · Auflösung 30 s/)).toBeInTheDocument();
    });

    it("ohne Angabe, wer den Server eingelesen hat, ebenfalls „Quelle: eingelesen“", async () => {
      renderProviderHistory([], { host: { status: "up", last_seen_at: null } });
      expect(await screen.findByText(/Quelle: eingelesen/)).toBeInTheDocument();
    });
  });

  it("Statistik ignoriert Lücken", () => {
    expect(stats([null, 2, null, 4])).toEqual({ current: 4, min: 2, avg: 3, max: 4 });
    expect(stats([null, null])).toEqual({ current: null, min: null, avg: null, max: null });
  });
});

it("zeigt den Füllstand wichtiger Dateisysteme über sieben Tage mit Messlücken", async () => {
  const calls: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    calls.push(url);
    if (new URL(url, "http://x").searchParams.get("range") !== "7d") {
      return new Response(JSON.stringify(history("1h")));
    }
    return new Response(JSON.stringify({
      ...history("7d"),
      step_s: 1200,
      timestamps: [1200, 2400, 3600, 4800],
      series: {
        "fs_used_percent:/": [80, 85, null, 91],
        "fs_used_percent:/srv/Daten alt": [40, null, null, 60],
        "fs_used_percent:/leer": [null, null, null, null],
      },
    }));
  }));
  useAuthStore.setState({ accessToken: "tok", status: "authenticated" } as never);
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <HostHistory hostId="gast" />
    </QueryClientProvider>,
  );
  await screen.findByTestId("chart-CPU");
  expect(screen.queryByTestId("chart-Dateisystem /")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "7 Tage" }));
  const root = await screen.findByTestId("chart-Dateisystem /");
  expect(root.querySelector("tbody")?.textContent).toBe("belegt91 %80 %85 %91 %");
  expect(screen.getByTestId("chart-Dateisystem /srv/Daten alt")).toBeInTheDocument();
  expect(screen.queryByTestId("chart-Dateisystem /leer")).toBeNull();
  expect(screen.getByText(/Wähle „7 Tage“ für den Wochenverlauf/)).toBeInTheDocument();
  expect(root.querySelector('path[stroke-width="2"]')?.getAttribute("d")).toMatch(/^M[^ML]+L[^ML]+M[^ML]+$/);
  expect(calls.some((url) => url.endsWith("/hosts/gast/metrics/history?range=7d&include_partial=true"))).toBe(true);
  expect(screen.getByRole("button", { name: "7 Tage" })).toHaveAttribute("aria-pressed", "true");
});
