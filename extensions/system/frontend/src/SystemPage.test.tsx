import { cardTable } from "../../../../frontend/src/test/mobileLayout";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, type Mock, vi } from "vitest";

import { navigateTo } from "../../../_shared/frontend/src/testShell";

import type { LiveData } from "./LiveView";
import { formatUptime, SystemPage, type SystemInfo, tileState } from "./SystemPage";

const INFO: SystemInfo = {
  host: { id: "h-pi", name: "Raspberry Pi", address: "192.168.1.72" },
  os: "Debian GNU/Linux 13 (trixie)", kernel: "6.18.39+rpt-rpi-v8", arch: "aarch64", hostname: "Raspberry Pi",
  uptime_s: 70454, load: [0.58, 1, 0.76], cpus: 4, cpu_percent: 3,
  mem_total: 3885880 * 1024, mem_available: 700000 * 1024, swap_total: 2097148 * 1024, swap_used: 1487428 * 1024,
  disks: [
    { device: "/dev/sda2", fstype: "ext4", mount: "/", size: 250e9, used: 70e9, available: 167e9, percent: 29.4, tone: "good" },
    { device: "/dev/sdb1", fstype: "ext4", mount: "/mnt/daten", size: 100e9, used: 95e9, available: 5e9, percent: 95, tone: "danger" },
  ],
  failed_units: ["nginx.service"],
  updates: [{ package: "linux-image-rpi-v8", security: false }, { package: "openssl", security: true }],
  reboot_required: true, temperature_c: 44.3,
  findings: [{ tone: "danger", text: "/mnt/daten zu 95 % voll" }, { tone: "warn", text: "Swap zu 71 % belegt, RAM knapp" }],
};

const LIVE: LiveData = {
  complete: true, interval_s: 1.02, uptime_s: 70454,
  cpu: {
    model: "Raspberry Pi 4 Model B Rev 1.5", cores: 4,
    total: { percent: 37.5, user: 25, system: 10, iowait: 2.5, steal: 0 },
    per_core: [
      { id: 0, percent: 100, freq_mhz: 1800 }, { id: 1, percent: 20, freq_mhz: 1800 },
      { id: 2, percent: 15, freq_mhz: 600 }, { id: 3, percent: 15, freq_mhz: 600 },
    ],
    load: [0.58, 1, 0.76],
  },
  memory: {
    total: 3885880 * 1024, used: 1714472 * 1024, available: 2171408 * 1024, free: 400000 * 1024, buffers: 50000 * 1024,
    cached: 1600000 * 1024, shared: 20000 * 1024, dirty: 100 * 1024, swap_total: 2097148 * 1024, swap_used: 1487428 * 1024,
  },
  temperatures: [{ source: "thermal", label: "cpu-thermal", celsius: 52.1 }, { source: "nvme", label: "Composite", celsius: 41.9 }],
  fans: [],
  disks: [{ name: "sda", read_bps: 1048576, write_bps: 2097152, read_iops: 10, write_iops: 40, busy_percent: 25 }],
  network: [
    { name: "eth0", virtual: false, rx_bps: 1000000, tx_bps: 200000, rx_total: 5e9, tx_total: 1e9, errors: 0, drops: 0, speed_mbps: 1000, state: "up" },
    { name: "docker0", virtual: true, rx_bps: 500, tx_bps: 500, rx_total: 1e6, tx_total: 1e6, errors: 0, drops: 0, speed_mbps: null, state: "down" },
  ],
  filesystems: [{ device: "/dev/sda2", fstype: "ext4", mount: "/", size: 250e9, used: 80e9, available: 150e9, percent: 34.8 }],
  processes: [
    { pid: 812, name: "python3 (nodvard_deck)", user: "nodvard", cpu_percent: 12.5, mem_bytes: 100e6 },
    { pid: 900, name: "pihole-FTL", user: "pihole", cpu_percent: 1.5, mem_bytes: 300e6 },
  ],
  process_count: 212,
  throttled: { raw: "0x50000", flags: ["Unterspannung (seit Start)", "gedrosselt (seit Start)"] },
};

/** Antwort auf `GET` und `PUT …/temp-limit` (allgemeine Grenze 75 °C), für alle Mocks, die sonst Unbekanntes ablehnen. */
function tempLimitAnswer(url: string, init?: RequestInit): Response | null {
  if (/\/ext\/system\/hosts\/[^/]+\/service-watch$/.test(url)) {
    return new Response(JSON.stringify({ units: [], enabled: true, interval_min: 2 }));
  }
  const match = /\/ext\/system\/hosts\/([^/]+)\/temp-limit$/.exec(url);
  if (!match) return null;
  const own = init?.method === "PUT" ? (JSON.parse(String(init.body)) as { own_c: number | null }).own_c : null;
  return new Response(JSON.stringify({ host_id: match[1], own_c: own, global_c: 75, effective_c: own ?? 75 }), { status: 200 });
}

function mockFetch(calls: string[], infoStatus = 200, info: SystemInfo = INFO, live: LiveData = LIVE) {
  return vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input.toString();
    calls.push(url);
    const limit = tempLimitAnswer(url, init);
    if (limit) return limit;
    if (url.endsWith("/api/v1/hosts")) {
      return new Response(JSON.stringify([
        { id: "h-pi", display_name: "Raspberry Pi", address: "192.168.1.72", os_family: "linux", status: "up" },
        { id: "g-valheim", display_name: "game-win", address: "192.168.1.92", os_family: "windows", status: "running" },
      ]), { status: 200 });
    }
    if (url.includes("/ext/system/hosts/h-pi/live")) return new Response(JSON.stringify(live), { status: 200 });
    if (url.includes("/ext/system/hosts/h-pi/info")) {
      return infoStatus === 200
        ? new Response(JSON.stringify(info), { status: 200 })
        : new Response(JSON.stringify({ detail: "Nicht erreichbar: timeout" }), { status: infoStatus });
    }
    throw new Error(`Unerwarteter Fetch: ${url}`);
  });
}

beforeEach(() => {
  // Der gewählte Server steht in der Adresszeile -- jeder Test beginnt ohne, und ohne gemerkten Server.
  window.history.replaceState({}, "", "/ext/system/system");
  window.localStorage.clear();
  window.__nodvardDeck = {
    React: undefined as never, ReactDOM: undefined as never, ReactJsxRuntime: undefined as never,
    getAccessToken: () => "tok", confirmDialog: vi.fn(), promptDialog: vi.fn(), hasPermission: vi.fn().mockReturnValue(true),
  };
});

describe("SystemPage", () => {
  it("zeigt bereits gelesene Pakete neben dem Hinweis zum Teilstand", async () => {
    window.history.replaceState({}, "", "/ext/system/system?host=h-pi");
    const info = { ...INFO, updates_error: "Unvollständig, 2 von 10 Paketen" };
    vi.stubGlobal("fetch", mockFetch([], 200, info));
    render(<SystemPage />);
    fireEvent.click(await screen.findByRole("tab", { name: "Zustand & Updates" }));
    const updates = within((await screen.findByRole("heading", { name: "Updates" })).parentElement!);
    expect(updates.getByText(info.updates_error)).toBeInTheDocument();
    expect(updates.getByText("openssl")).toBeInTheDocument();
  });

  it("bietet die Dienstüberwachung beim gewählten Server an", async () => {
    vi.stubGlobal("fetch", mockFetch([]));
    navigateTo("/ext/system/system?host=h-pi");
    render(<SystemPage />);
    fireEvent.click(await screen.findByRole("tab", { name: "Zustand & Updates" }));
    expect(await screen.findByTestId("service-watch")).toHaveTextContent("Dienste überwachen");
    expect(await screen.findByLabelText("nginx.service")).not.toBeChecked();
    expect(screen.getByRole("button", { name: "Alarm-Regeln" })).toBeInTheDocument();
  });

  it("öffnet die Alarm-Regeln für den gewählten Server", async () => {
    window.history.replaceState({}, "", "/ext/system/system?host=h-pi");
    const fetch = mockFetch([]);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith("/hosts/h-pi/alarm-rules")) {
        return new Response(JSON.stringify({ rules: {
          cpu: { enabled: true, threshold: 90, duration_min: 10, severity: "warning", recovery: 80 },
          load: { enabled: true, threshold: 100, duration_min: 10, severity: "warning", recovery: 80 },
          ram: { enabled: true, threshold: 90, duration_min: 10, severity: "warning", recovery: 85 },
          swap: { enabled: true, threshold: 80, duration_min: 20, severity: "warning", recovery: 60 },
        }, own: false, enabled: true }));
      }
      return fetch(input, init);
    }));
    render(<SystemPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Alarm-Regeln" }));
    expect(await screen.findByLabelText("CPU Grenze (%)")).toHaveValue(90);
    expect(screen.getByRole("button", { name: "Alarm-Regeln" })).toHaveAttribute("aria-expanded", "true");
  });

  it("zeigt SSH-Sicherheitsupdates auch bei leerer Proxmox-Paketliste", async () => {
    window.history.replaceState({}, "", "/ext/system/system?host=h-pi");
    const info = { ...INFO, updates: [], ssh_security_updates: ["openssl"] };
    vi.stubGlobal("fetch", mockFetch([], 200, info));
    render(<SystemPage />);
    fireEvent.click(await screen.findByRole("tab", { name: "Zustand & Updates" }));
    const updates = within((await screen.findByRole("heading", { name: "Updates" })).parentElement!);
    expect(updates.getByText("Proxmox meldet keine offenen Updates.")).toBeInTheDocument();
    expect(updates.getByText(/Sicherheits-Update.*SSH/)).toBeInTheDocument();
    expect(updates.getByText("openssl")).toBeInTheDocument();
    expect(updates.queryByText(/Auf dem neuesten Stand/)).not.toBeInTheDocument();
  });

  it("zeigt einen Fehler der Update-Quelle ohne eine andere Paketanzahl", async () => {
    window.history.replaceState({}, "", "/ext/system/system?host=h-pi");
    const error = "Updates nicht abrufbar: Die Verbindung zum Anbieter ist gestört.";
    const info = { ...INFO, updates: null, updates_error: error, findings: [{ tone: "warn", text: error }] };
    vi.stubGlobal("fetch", mockFetch([], 200, info));
    render(<SystemPage />);
    fireEvent.click(await screen.findByRole("tab", { name: "Zustand & Updates" }));
    const heading = await screen.findByRole("heading", { name: "Updates" });
    const updates = within(heading.parentElement!);
    expect(updates.getByText(error)).toBeInTheDocument();
    expect(within(screen.getByTestId("findings")).getByText(error)).toBeInTheDocument();
    expect(updates.queryByTestId("updates")).toBeNull();
    expect(updates.queryByText("Paketverwaltung nicht unterstützt (nur apt).")).toBeNull();
    expect(screen.getByText(/Debian GNU\/Linux 13/)).toBeInTheDocument();
  });

  it("kennzeichnet die per SSH gelesene Paketliste", async () => {
    window.history.replaceState({}, "", "/ext/system/system?host=h-pi");
    const info: SystemInfo = { ...INFO, updates: [{ package: "paket-0", security: true }], updates_source: "ssh" };
    vi.stubGlobal("fetch", mockFetch([], 200, info));
    render(<SystemPage />);
    fireEvent.click(await screen.findByRole("tab", { name: "Zustand & Updates" }));
    const updates = await screen.findByRole("heading", { name: "Updates" });
    expect(within(updates.parentElement!).getByText("Quelle: SSH")).toBeInTheDocument();
    expect(within(updates.parentElement!).getByText(/1 Sicherheits-Update/)).toBeInTheDocument();
  });

  it.each([
    { percent: null, display: "Messung nicht verfügbar" },
    { percent: 0, display: "0 %" },
  ])("zeigt im Zustandsreiter $display ohne leere Lastangabe", async ({ percent, display }) => {
    window.history.replaceState({}, "", "/ext/system/system?host=h-pi");
    vi.stubGlobal("fetch", mockFetch([], 200, { ...INFO, cpu_percent: percent, load: [] }));
    render(<SystemPage />);
    fireEvent.click(await screen.findByRole("tab", { name: "Zustand & Updates" }));
    const tile = (await screen.findByText("CPU", { selector: "p" })).parentElement!;
    expect(within(tile).getByText(display)).toBeInTheDocument();
    expect(within(tile).getByText("4 Kerne")).toBeInTheDocument();
    expect(within(tile).queryByText(/Last/)).toBeNull();
  });

  it("zeigt fehlende CPU-Messungen mit einem Hinweis", async () => {
    const live = { ...LIVE, cpu: { ...LIVE.cpu, total: null, per_core: [{ id: 0, percent: null, freq_mhz: null }] } };
    window.history.replaceState({}, "", "/ext/system/system?host=h-pi");
    vi.stubGlobal("fetch", mockFetch([], 200, INFO, live));
    render(<SystemPage />);
    const cores = await screen.findByTestId("cores");
    const tile = screen.getByText("CPU", { selector: "p" }).parentElement!;
    expect(within(tile).getByText("Messung nicht verfügbar")).toBeInTheDocument();
    expect(within(cores).getByText("Messung nicht verfügbar")).toBeInTheDocument();
    expect(within(tile).queryByText("–")).toBeNull();
    expect(within(cores).queryByText("–")).toBeNull();
  });

  it("zeigt CPU-Werte ohne Takt und Last im Container", async () => {
    const live = { ...LIVE, cpu: { ...LIVE.cpu, load: [], per_core: [{ id: 0, percent: 0, freq_mhz: null }] } };
    window.history.replaceState({}, "", "/ext/system/system?host=h-pi");
    vi.stubGlobal("fetch", mockFetch([], 200, INFO, live));
    render(<SystemPage />);
    const cores = await screen.findByTestId("cores");
    const tile = screen.getByText("CPU", { selector: "p" }).parentElement!;
    expect(within(tile).getByText("38 %")).toBeInTheDocument();
    expect(within(tile).getByText("Takt nicht verfügbar")).toBeInTheDocument();
    expect(within(cores).getByText("0.0 %")).toBeInTheDocument();
    expect(screen.getByTestId("cpu-breakdown")).toHaveTextContent("Last nicht verfügbar");
  });

  it.each([
    { frequencies: [1800.7, 600.2, null, 1200.9], expected: "Takt: Durchschnitt 1201 MHz, min 600, max 1801" },
    { frequencies: [1000.4, 1000.4, 1001.4, null], expected: "Takt: Durchschnitt 1001 MHz, min 1000, max 1001" },
    { frequencies: [1800.5, null], expected: "Takt: Durchschnitt 1801 MHz, min 1801, max 1801" },
  ])("CPU-Takt fasst vorhandene Werte gerundet zusammen: $frequencies", async ({ frequencies, expected }) => {
    const per_core = frequencies.map((freq_mhz, id) => ({ id, percent: 10, freq_mhz }));
    const live = { ...LIVE, cpu: { ...LIVE.cpu, cores: per_core.length, per_core } };
    window.history.replaceState({}, "", "/ext/system/system?host=h-pi");
    vi.stubGlobal("fetch", mockFetch([], 200, INFO, live));
    render(<SystemPage />);
    await screen.findByTestId("cores");
    const tile = screen.getByText("CPU", { selector: "p" }).parentElement!;
    expect(within(tile).getByText(expected)).toBeInTheDocument();
    expect(within(tile).getByText(`${per_core.length} Kerne`)).toBeInTheDocument();
    expect(within(tile).queryByText("Takt nicht verfügbar")).toBeNull();
  });

  it.each([{ frequencies: [] }, { frequencies: [null, null] }])("CPU-Takt fehlt ohne Messwerte: $frequencies", async ({ frequencies }) => {
    const per_core = frequencies.map((freq_mhz, id) => ({ id, percent: 10, freq_mhz }));
    const live = { ...LIVE, cpu: { ...LIVE.cpu, cores: per_core.length, per_core } };
    window.history.replaceState({}, "", "/ext/system/system?host=h-pi");
    vi.stubGlobal("fetch", mockFetch([], 200, INFO, live));
    render(<SystemPage />);
    const cores = await screen.findByTestId("cores");
    const tile = screen.getByText("CPU", { selector: "p" }).parentElement!;
    expect(within(tile).getByText("Takt nicht verfügbar")).toBeInTheDocument();
    expect(within(tile).queryByText(/Takt: Durchschnitt/)).toBeNull();
    expect(within(cores).queryByText(/MHz/)).toBeNull();
  });

  it("CPU-Takt je Kern hat normale Schriftgröße und volle Deckkraft", async () => {
    window.history.replaceState({}, "", "/ext/system/system?host=h-pi");
    vi.stubGlobal("fetch", mockFetch([]));
    render(<SystemPage />);
    const cores = await screen.findByTestId("cores");
    const frequencies = within(cores).getAllByText(/MHz$/);
    expect(frequencies).toHaveLength(4);
    for (const frequency of frequencies) {
      expect(frequency).toHaveClass("text-sm");
      expect(frequency).not.toHaveClass("opacity-50");
      expect(frequency).not.toHaveClass("text-[10px]");
    }
  });

  it("Sprung von der Server-Seite (?host=): Befunde zuerst, Platten, Dienste, Updates", async () => {
    window.history.replaceState({}, "", "/ext/system/system?host=h-pi");
    try {
      vi.stubGlobal("fetch", mockFetch([]));
      render(<SystemPage />);
      fireEvent.click(await screen.findByRole("tab", { name: "Zustand & Updates" }));
      const findings = await screen.findByTestId("findings");
      expect(findings.textContent).toContain("/mnt/daten zu 95 % voll");
      expect(screen.getByRole("heading", { level: 2 }).textContent).toBe("Server-Zustand: Raspberry Pi");
      expect(screen.getByText(/Debian GNU\/Linux 13 \(trixie\) · Kernel 6\.18\.39/)).toBeInTheDocument();
      expect(screen.getByTestId("disks").textContent).toContain("95 % von 93 GB");
      expect(screen.getByTestId("failed-units").textContent).toContain("nginx.service");
      expect(screen.getByTestId("updates").textContent).toContain("2 Update(s) ausstehend, davon 1 Sicherheits-Update(s)");
      expect(screen.getByText("Neustart nötig, damit installierte Updates greifen.")).toBeInTheDocument();
      // Nur Linux-Hosts in der Auswahl.
      expect(screen.getByTestId("host-picker-selected").textContent).toContain("Raspberry Pi");
      expect(screen.queryByText(/game-win/)).toBeNull();
    } finally {
      window.history.replaceState({}, "", "/");
    }
  });

  it("Netzlaufwerke und ein Zeitlimit beim Lesen der Platten werden angezeigt, nicht verschwiegen", async () => {
    window.history.replaceState({}, "", "/ext/system/system?host=h-pi");
    try {
      const info: SystemInfo = { ...INFO, df_failed: true, network_mounts: [{ fstype: "nfs4", mount: "/mnt/pve/nas", device: "nas.example:/export/backup" }] };
      const live: LiveData = { ...LIVE, df_failed: true, network_mounts: info.network_mounts };
      vi.stubGlobal("fetch", mockFetch([], 200, info, live));
      render(<SystemPage />);
      expect((await screen.findByTestId("live-df-timeout")).textContent).toContain("Plattenbelegung konnte nicht gelesen werden");
      expect(screen.getByTestId("live-network-mounts").textContent).toContain("Netzlaufwerk, Belegung nicht gemessen");
      fireEvent.click(await screen.findByRole("tab", { name: "Zustand & Updates" }));
      expect((await screen.findByTestId("df-timeout")).textContent).toContain("Plattenbelegung konnte nicht gelesen werden");
      expect(screen.getByTestId("network-mounts").textContent).toContain("/mnt/pve/nas · nas.example:/export/backup · nfs4");
    } finally {
      window.history.replaceState({}, "", "/");
    }
  });

  it.each([
    { status: "timeout", text: "Die Plattenbelegung konnte nicht gelesen werden: Der Server hat nicht rechtzeitig geantwortet, wahrscheinlich hängt ein Laufwerk." },
    { status: "failed", text: "Die Plattenbelegung konnte nicht gelesen werden." },
    { status: "unavailable", text: "Die Plattenbelegung konnte auf dem Server nicht gemessen werden." },
  ])("Hinweis zur Plattenbelegung passt zur Marke $status, und oben steht nicht „Alles in Ordnung“", async ({ status, text }) => {
    window.history.replaceState({}, "", "/ext/system/system?host=h-pi");
    try {
      const finding = { tone: "warn", text: "Plattenbelegung konnte nicht gelesen werden" };
      const info: SystemInfo = { ...INFO, disks: [], failed_units: [], df_failed: true, df_status: status, findings: [finding] };
      vi.stubGlobal("fetch", mockFetch([], 200, info, { ...LIVE, filesystems: [], df_failed: true, df_status: status }));
      render(<SystemPage />);
      expect((await screen.findByTestId("live-df-timeout")).textContent).toBe(text);
      fireEvent.click(await screen.findByRole("tab", { name: "Zustand & Updates" }));
      expect((await screen.findByTestId("df-timeout")).textContent).toBe(text);
      expect(screen.getByTestId("findings").textContent).toBe(finding.text);
      expect(screen.queryByText(/Alles in Ordnung/)).toBeNull();
    } finally {
      window.history.replaceState({}, "", "/");
    }
  });

  it("Temperatur über der Warnschwelle wird gelb markiert, darunter nicht", async () => {
    window.history.replaceState({}, "", "/ext/system/system?host=h-pi");
    try {
      vi.stubGlobal("fetch", mockFetch([], 200, { ...INFO, temperature_c: 78, temperature_tone: "warn" }));
      render(<SystemPage />);
      fireEvent.click(await screen.findByRole("tab", { name: "Zustand & Updates" }));
      expect((await screen.findByText("78 °C")).className).toContain("text-amber-300");
      cleanup();
      vi.stubGlobal("fetch", mockFetch([], 200, { ...INFO, temperature_tone: "good" }));
      render(<SystemPage />);
      fireEvent.click(await screen.findByRole("tab", { name: "Zustand & Updates" }));
      expect((await screen.findByText("44 °C")).className).not.toContain("text-amber-300");
    } finally {
      window.history.replaceState({}, "", "/");
    }
  });

  it("Zustand & Updates: Temperaturgrenze einstellen, danach wird der Zustand neu geladen", async () => {
    window.history.replaceState({}, "", "/ext/system/system?host=h-pi");
    try {
      const calls: string[] = [];
      const puts: unknown[] = [];
      const base = mockFetch(calls);
      vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        if (init?.method === "PUT") puts.push(JSON.parse(String(init.body)));
        return base(input, init);
      }));
      render(<SystemPage />);
      fireEvent.click(await screen.findByRole("tab", { name: "Zustand & Updates" }));
      const limit = await screen.findByTestId("temp-limit");
      expect(limit.textContent).toContain("Dieser Server warnt ab 75 °C");
      expect(calls.filter((c) => c.includes("/info")).length).toBe(1);
      fireEvent.change(within(limit).getByLabelText("Warnen ab (°C)"), { target: { value: "90" } });
      fireEvent.click(within(limit).getByRole("button", { name: "Speichern" }));
      await within(limit).findByText("Gespeichert. Dieser Server warnt jetzt ab 90 °C.");
      expect(puts).toEqual([{ own_c: 90 }]);
      await waitFor(() => expect(calls.filter((c) => c.includes("/info")).length).toBe(2));
    } finally {
      window.history.replaceState({}, "", "/");
    }
  });

  it("Zustand & Updates: ohne Temperaturwert keine Grenze zum Einstellen", async () => {
    window.history.replaceState({}, "", "/ext/system/system?host=h-pi");
    try {
      const calls: string[] = [];
      vi.stubGlobal("fetch", mockFetch(calls, 200, { ...INFO, temperature_c: null }));
      render(<SystemPage />);
      const tab = await screen.findByRole("tab", { name: "Zustand & Updates" });
      await screen.findByTestId("temp-limit"); // die Live-Ansicht hat Sensoren
      const asked = calls.filter((c) => c.endsWith("/temp-limit")).length;
      fireEvent.click(tab);
      await screen.findByTestId("system-info");
      expect(screen.queryByTestId("temp-limit")).toBeNull();
      expect(calls.filter((c) => c.endsWith("/temp-limit")).length).toBe(asked);
    } finally {
      window.history.replaceState({}, "", "/");
    }
  });

  it("Live-Ansicht: die Grenze steht bei den Sensoren, ohne Sensoren nicht", async () => {
    window.history.replaceState({}, "", "/ext/system/system?host=h-pi");
    try {
      vi.stubGlobal("fetch", mockFetch([]));
      render(<SystemPage />);
      const sensors = (await screen.findByTestId("sensors")).closest("section") as HTMLElement;
      expect((await within(sensors).findByTestId("temp-limit")).textContent).toContain("Dieser Server warnt ab 75 °C");
      cleanup();
      const bare: LiveData = { ...LIVE, temperatures: [] };
      const calls: string[] = [];
      const base = mockFetch(calls);
      vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => (
        String(input).includes("/live") ? new Response(JSON.stringify(bare), { status: 200 }) : base(input, init)
      )));
      render(<SystemPage />);
      await screen.findByText(/Dieser Server meldet keine Sensoren/);
      expect(screen.queryByTestId("temp-limit")).toBeNull();
      expect(calls.some((c) => c.endsWith("/temp-limit"))).toBe(false);
    } finally {
      window.history.replaceState({}, "", "/");
    }
  });

  it("ohne ?host= erst wählen; Fehler ehrlich anzeigen", async () => {
    const calls: string[] = [];
    vi.stubGlobal("fetch", mockFetch(calls, 502));
    render(<SystemPage />);
    expect(await screen.findByText(/Einen Linux-Server wählen/)).toBeInTheDocument();
    fireEvent.click(await screen.findByRole("button", { name: /Raspberry Pi/ }));
    fireEvent.click(await screen.findByRole("tab", { name: "Zustand & Updates" }));
    expect(await screen.findByText("Fehler: Nicht erreichbar: timeout")).toBeInTheDocument();
    expect(calls.filter((c) => c.includes("/info")).length).toBe(1);
  });

  it("ohne Linux-Server (z. B. frische Installation oder nur Windows): Leerzustand mit Weg zu Server & Zugänge statt eines leeren Menüs", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify([
      { id: "g-win", display_name: "Spiele-PC", address: "192.168.1.50", os_family: "windows", status: "unknown" },
    ]), { status: 200 })));
    render(<SystemPage />);
    expect(await screen.findByText("Noch kein Linux-Server")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Server & Zugänge öffnen" })).toHaveAttribute("href", "/settings/hosts");
    expect(screen.queryByText(/Einen Linux-Server wählen/)).toBeNull();
  });

  it("während die Server laden, steht noch kein Leerzustand da", () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>(() => undefined)));
    render(<SystemPage />);
    expect(screen.queryByText("Noch kein Linux-Server")).toBeNull();
  });

  it("Kacheln zeigen die Auslastung aus dem Server-Zustand, einen Befund als Hinweis", async () => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/api/v1/hosts")) {
        return new Response(JSON.stringify([
          { id: "h-pi", display_name: "Raspberry Pi", address: "192.168.1.72", os_family: "linux", status: "up" },
          { id: "h-nas", display_name: "NAS", address: "192.168.1.20", os_family: "linux", status: "up" },
        ]), { status: 200 });
      }
      if (url.endsWith("/ext/system/widgets/health")) {
        return new Response(JSON.stringify({ data: [
          { host_id: "h-pi", summary: "Debian – alles in Ordnung", tone: "good", cpu_percent: 12.4, mem_percent: 48 },
          { host_id: "h-nas", summary: "/mnt/daten zu 95 % voll", tone: "danger", cpu_percent: 3, mem_percent: null },
        ] }), { status: 200 });
      }
      throw new Error(`Unerwarteter Fetch: ${url}`);
    }));
    render(<SystemPage />);
    await waitFor(() => expect(screen.getByRole("button", { name: /Raspberry Pi/ }).textContent).toContain("CPU 12 % · RAM 48 %"));
    const nas = screen.getByRole("button", { name: /NAS/ });
    expect(nas.textContent).toContain("CPU 3 %");
    expect(nas.textContent).toContain("/mnt/daten zu 95 % voll");
    expect(screen.getByRole("button", { name: /Raspberry Pi/ }).textContent).not.toContain("alles in Ordnung");
  });

  it("tileState: ohne Auslastung bleibt der Text des Zustands, ein Befund ist immer der Hinweis", () => {
    expect(tileState(undefined)).toEqual({ extra: null, hint: null });
    expect(tileState({ host_id: "a", summary: "Debian – alles in Ordnung", tone: "good" })).toEqual({ extra: "Debian – alles in Ordnung", hint: null });
    expect(tileState({ host_id: "a", summary: "Swap knapp", tone: "warn", cpu_percent: null, mem_percent: 71 })).toEqual({ extra: "RAM 71 %", hint: "Swap knapp" });
    expect(tileState({ host_id: "a", summary: "nicht erreichbar: timeout", tone: "danger" })).toEqual({ extra: null, hint: "nicht erreichbar: timeout" });
    expect(tileState({ host_id: "a", summary: "ausgeschaltet", tone: "neutral" })).toEqual({ extra: null, hint: null });
  });

  it("ein Server ohne SSH-Zugang steht in der Auswahl mit dem Hinweis dazu", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify([
      { id: "h-nas", display_name: "NAS", address: "192.168.1.20", os_family: "linux", status: "unknown", credential: null },
      { id: "h-pi", display_name: "Raspberry Pi", address: "192.168.1.72", os_family: "linux", status: "up", credential: { id: "c1", kind: "ssh_key", username: "nodvard", port: 22 } },
    ]), { status: 200 })));
    render(<SystemPage />);
    const nas = await screen.findByRole("button", { name: /NAS/ });
    expect(nas.textContent).toContain("192.168.1.20");
    expect(nas.textContent).toContain("ohne SSH-Zugang");
    expect(screen.getByRole("button", { name: /Raspberry Pi/ }).textContent).not.toContain("ohne SSH-Zugang");
  });

  it("die Auswahl schreibt ?host=; derselbe Link wirkt wieder, nachdem man hier umgeschaltet hat", async () => {
    window.history.replaceState({}, "", "/ext/system/system?host=h-pi&x=1");
    vi.stubGlobal("fetch", mockFetch([]));
    render(<SystemPage />);
    await waitFor(() => expect(screen.getByRole("heading", { level: 2 }).textContent).toBe("Server-Zustand: Raspberry Pi"));

    expect(screen.getByTestId("host-picker-selected").textContent).toContain("Raspberry Pi");
    navigateTo("/ext/system/system?x=1"); // Link ohne Server: Auswahl offen, ?x= bleibt
    expect(screen.getByText(/Einen Linux-Server wählen/)).toBeInTheDocument();
    expect(window.location.search).toBe("?x=1");

    // Für den Router ist das dieselbe Adresse wie beim Öffnen -- die Seite muss trotzdem umschalten.
    navigateTo("/ext/system/system?host=h-pi&x=1");
    expect(screen.getByRole("heading", { level: 2 }).textContent).toBe("Server-Zustand: Raspberry Pi");
    expect(screen.getByTestId("host-picker-selected").textContent).toContain("Raspberry Pi");

    navigateTo("/ext/system/system?x=1");
    fireEvent.click(screen.getByRole("button", { name: /Raspberry Pi/ }));
    expect(window.location.search).toBe("?x=1&host=h-pi");
    expect(await screen.findByText("Raspberry Pi 4 Model B Rev 1.5", { exact: false })).toBeInTheDocument();
  });

  it("Laufzeit lesbar", () => {
    expect(formatUptime(70454)).toBe("19 h 34 min");
    expect(formatUptime(3 * 86400 + 7200)).toBe("3 d 2 h");
  });

  it("Live-Ansicht wie im Task-Manager: Kerne, Speicher, Sensoren, Platten, Netz, Prozesse", async () => {
    window.history.replaceState({}, "", "/ext/system/system?host=h-pi");
    try {
      const calls: string[] = [];
      vi.stubGlobal("fetch", mockFetch(calls));
      render(<SystemPage />);
      const cores = await screen.findByTestId("cores");
      expect(cores.textContent).toContain("Kern 0100 %");
      expect(cores.textContent).toContain("1800 MHz");
      expect(screen.getByTestId("cpu-breakdown").textContent).toContain("Warten auf I/O 2.5 %");
      expect(screen.getByTestId("sensors").textContent).toContain("cpu-thermal");
      expect(screen.getByTestId("live-disks").textContent).toContain("1.0 MB/s");
      expect(screen.getByTestId("throttled").textContent).toContain("Unterspannung (seit Start)");
      // Virtuelle Schnittstellen erst auf Wunsch.
      expect(screen.getByTestId("live-network").textContent).not.toContain("docker0");
      fireEvent.click(screen.getByLabelText(/virtuelle Schnittstellen zeigen/));
      expect(screen.getByTestId("live-network").textContent).toContain("docker0");
      // Sortierung nach RAM: pihole-FTL (300 MB) vor Nodvard Deck (100 MB).
      fireEvent.click(screen.getByRole("button", { name: "nach RAM" }));
      const rows = screen.getByTestId("processes").querySelectorAll("tbody tr");
      expect(rows[0].textContent).toContain("pihole-FTL");
      expect(calls.some((c) => c.includes("/info"))).toBe(false);
    } finally {
      window.history.replaceState({}, "", "/");
    }
  });
});

describe("Dienst neu starten", () => {
  interface Call { url: string; method: string; body: unknown }
  let confirmDialog: Mock<(message: string) => Promise<boolean>>;
  let permissions: Set<string>;

  const WITH_SERVICES: SystemInfo = {
    ...INFO,
    failed_units: ["nginx.service", "mnt-daten.mount"],
    running_units: ["cron.service", "nginx.service", "sshd.service"],
    restartable_units: ["nginx.service", "cron.service"],
  };

  function mockRestartFetch(calls: Call[], opts: { approvedStatus?: string; error?: string; restartStatus?: number } = {}) {
    return vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";
      calls.push({ url, method, body: typeof init?.body === "string" ? JSON.parse(init.body) : undefined });
      const limit = tempLimitAnswer(url, init);
      if (limit) return limit;
      if (url.endsWith("/api/v1/hosts")) {
        return new Response(JSON.stringify([{ id: "h-pi", display_name: "Raspberry Pi", address: "192.168.1.72", os_family: "linux", status: "up" }]), { status: 200 });
      }
      if (url.includes("/ext/system/hosts/h-pi/live")) return new Response(JSON.stringify(LIVE), { status: 200 });
      if (url.includes("/ext/system/hosts/h-pi/info")) return new Response(JSON.stringify(WITH_SERVICES), { status: 200 });
      if (url.endsWith("/ext/system/hosts/h-pi/services/restart") && method === "POST") {
        if (opts.restartStatus && opts.restartStatus !== 200) return new Response(JSON.stringify({ detail: opts.error }), { status: opts.restartStatus });
        return new Response(JSON.stringify({ action_id: "a1", status: "proposed", risk: "medium", detail: null }), { status: 200 });
      }
      if (url.endsWith("/api/v1/actions/a1/approve")) {
        const status = opts.approvedStatus ?? "succeeded";
        return new Response(JSON.stringify(
          status === "succeeded"
            ? { id: "a1", status, result: { success: true, output: "nginx.service auf Raspberry Pi neu gestartet – Zustand jetzt: active." } }
            : { id: "a1", status, result: { success: false, error: "nginx.service auf Raspberry Pi ließ sich nicht neu starten: Unit not found." } },
        ), { status: 200 });
      }
      throw new Error(`Unerwarteter Fetch: ${url}`);
    });
  }

  async function openInfo() {
    window.history.replaceState({}, "", "/ext/system/system?host=h-pi");
    render(<SystemPage />);
    fireEvent.click(await screen.findByRole("tab", { name: "Zustand & Updates" }));
    await screen.findByTestId("failed-units");
  }

  beforeEach(() => {
    confirmDialog = vi.fn<(message: string) => Promise<boolean>>().mockResolvedValue(true);
    permissions = new Set(["hosts.execute", "actions.approve:medium"]);
    window.__nodvardDeck = {
      React: undefined as never, ReactDOM: undefined as never, ReactJsxRuntime: undefined as never,
      getAccessToken: () => "tok", confirmDialog, promptDialog: vi.fn(), hasPermission: (p: string) => permissions.has(p),
    };
  });

  it("startet einen ausgefallenen Dienst nach Rückfrage neu: vorschlagen, freigeben, Ergebnis zeigen", async () => {
    const calls: Call[] = [];
    vi.stubGlobal("fetch", mockRestartFetch(calls));
    try {
      await openInfo();
      fireEvent.click(within(screen.getByTestId("failed-units")).getByRole("button", { name: "nginx.service neu starten" }));
      await waitFor(() => expect(screen.getByRole("status").textContent).toContain("nginx.service auf Raspberry Pi neu gestartet – Zustand jetzt: active."));
      expect(confirmDialog).toHaveBeenCalledWith(
        expect.stringContaining("Dienst nginx.service auf Raspberry Pi neu starten?"),
        expect.objectContaining({ confirmLabel: "Neu starten" }),
      );
      const restart = calls.find((c) => c.url.endsWith("/services/restart"));
      expect(restart?.method).toBe("POST");
      expect(restart?.body).toEqual({ unit: "nginx.service" });
      expect(calls.some((c) => c.url.endsWith("/actions/a1/approve") && c.method === "POST")).toBe(true);
      await waitFor(() => expect(calls.filter((c) => c.url.includes("/info")).length).toBe(2));
    } finally {
      window.history.replaceState({}, "", "/");
    }
  });

  it("auch in der Liste der laufenden Dienste", async () => {
    const calls: Call[] = [];
    vi.stubGlobal("fetch", mockRestartFetch(calls));
    try {
      await openInfo();
      const list = screen.getByTestId("running-units");
      expect(list.textContent).toContain("3 laufende Dienste");
      fireEvent.click(within(list).getByRole("button", { name: "cron.service neu starten" }));
      await waitFor(() => expect(calls.some((c) => c.url.endsWith("/services/restart"))).toBe(true));
      expect(calls.find((c) => c.url.endsWith("/services/restart"))?.body).toEqual({ unit: "cron.service" });
      expect(confirmDialog).toHaveBeenCalledWith(expect.stringContaining("Dienst cron.service auf Raspberry Pi neu starten?"), expect.anything());
    } finally {
      window.history.replaceState({}, "", "/");
    }
  });

  it("zeigt keinen Knopf bei Diensten, die der Server nie neu startet", async () => {
    vi.stubGlobal("fetch", mockRestartFetch([]));
    try {
      await openInfo();
      const failed = screen.getByTestId("failed-units");
      expect(failed.textContent).toContain("mnt-daten.mount");
      expect(within(failed).queryByRole("button", { name: "mnt-daten.mount neu starten" })).toBeNull();
      expect(within(failed).getByRole("button", { name: "nginx.service neu starten" })).toBeTruthy();
      const list = screen.getByTestId("running-units");
      expect(list.textContent).toContain("sshd.service");
      expect(within(list).queryByRole("button", { name: "sshd.service neu starten" })).toBeNull();
      expect(within(list).getAllByRole("button").length).toBe(2);
    } finally {
      window.history.replaceState({}, "", "/");
    }
  });

  it("bei abgebrochener Rückfrage passiert nichts", async () => {
    confirmDialog.mockResolvedValue(false);
    const calls: Call[] = [];
    vi.stubGlobal("fetch", mockRestartFetch(calls));
    try {
      await openInfo();
      fireEvent.click(within(screen.getByTestId("failed-units")).getByRole("button", { name: "nginx.service neu starten" }));
      await waitFor(() => expect(confirmDialog).toHaveBeenCalled());
      expect(calls.some((c) => c.method === "POST")).toBe(false);
    } finally {
      window.history.replaceState({}, "", "/");
    }
  });

  it("ohne Freigabe-Recht bleibt es beim Vorschlag", async () => {
    permissions.delete("actions.approve:medium");
    const calls: Call[] = [];
    vi.stubGlobal("fetch", mockRestartFetch(calls));
    try {
      await openInfo();
      fireEvent.click(within(screen.getByTestId("failed-units")).getByRole("button", { name: "nginx.service neu starten" }));
      await waitFor(() => expect(screen.getByRole("status").textContent).toContain("wartet auf Freigabe"));
      expect(calls.some((c) => c.url.includes("/approve"))).toBe(false);
    } finally {
      window.history.replaceState({}, "", "/");
    }
  });

  it("zeigt Fehlschläge und Ablehnungen der Route ehrlich", async () => {
    const failed: Call[] = [];
    vi.stubGlobal("fetch", mockRestartFetch(failed, { approvedStatus: "failed" }));
    try {
      await openInfo();
      fireEvent.click(within(screen.getByTestId("failed-units")).getByRole("button", { name: "nginx.service neu starten" }));
      expect((await screen.findByRole("alert")).textContent).toContain("Fehlgeschlagen: nginx.service auf Raspberry Pi ließ sich nicht neu starten: Unit not found.");
    } finally {
      window.history.replaceState({}, "", "/");
    }
    cleanup();

    const refused: Call[] = [];
    vi.stubGlobal("fetch", mockRestartFetch(refused, { restartStatus: 409, error: "Der SSH-Dienst wird hier nicht neu gestartet." }));
    try {
      await openInfo();
      fireEvent.click(within(screen.getByTestId("failed-units")).getByRole("button", { name: "nginx.service neu starten" }));
      expect((await screen.findByRole("alert")).textContent).toContain("Der SSH-Dienst wird hier nicht neu gestartet.");
      expect(refused.some((c) => c.url.includes("/approve"))).toBe(false);
    } finally {
      window.history.replaceState({}, "", "/");
    }
  });

  it("Serverwechsel während des Neustarts: Ergebnis und Sperre gehören nicht zum neuen Server", async () => {
    const infos: string[] = [];
    let release: () => void = () => undefined;
    const gate = new Promise<void>((resolve) => { release = resolve; });
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";
      const limit = tempLimitAnswer(url, init);
      if (limit) return limit;
      if (url.endsWith("/api/v1/hosts")) {
        return new Response(JSON.stringify([
          { id: "h-pi", display_name: "Raspberry Pi", address: "192.168.1.72", os_family: "linux", status: "up" },
          { id: "h-nas", display_name: "NAS", address: "192.168.1.50", os_family: "linux", status: "up" },
        ]), { status: 200 });
      }
      if (url.includes("/live")) return new Response(JSON.stringify(LIVE), { status: 200 });
      if (url.includes("/info")) {
        const id = url.includes("h-nas") ? "h-nas" : "h-pi";
        infos.push(id);
        return new Response(JSON.stringify({ ...WITH_SERVICES, host: { id, name: id === "h-nas" ? "NAS" : "Raspberry Pi", address: "x" } }), { status: 200 });
      }
      if (url.endsWith("/services/restart") && method === "POST") {
        await gate;
        return new Response(JSON.stringify({ action_id: "a1", status: "succeeded", risk: "medium", detail: null }), { status: 200 });
      }
      if (url.endsWith("/api/v1/actions/a1")) {
        return new Response(JSON.stringify({ id: "a1", status: "succeeded", result: { success: true, output: "nginx.service auf Raspberry Pi neu gestartet – Zustand jetzt: active." } }), { status: 200 });
      }
      throw new Error(`Unerwarteter Fetch: ${method} ${url}`);
    }));
    try {
      await openInfo();
      fireEvent.click(within(screen.getByTestId("failed-units")).getByRole("button", { name: "nginx.service neu starten" }));
      await waitFor(() => expect(within(screen.getByTestId("failed-units")).getByRole("button", { name: "nginx.service neu starten" }).textContent).toBe("Startet neu …"));
      fireEvent.click(screen.getByRole("button", { name: "Server wechseln" }));
      fireEvent.click(within(screen.getByTestId("host-picker")).getByRole("button", { name: /NAS/ }));
      await waitFor(() => expect(infos).toEqual(["h-pi", "h-nas"]));
      // Auf dem anderen Server ist nichts gesperrt.
      const button = await waitFor(() => within(screen.getByTestId("failed-units")).getByRole("button", { name: "nginx.service neu starten" }));
      expect((button as HTMLButtonElement).disabled).toBe(false);
      release();
      await new Promise((r) => setTimeout(r, 50));
      expect(screen.queryByRole("status")).toBeNull();
      expect(screen.queryByRole("alert")).toBeNull();
      // Der alte Server wird nicht mehr nachgeladen.
      expect(infos).toEqual(["h-pi", "h-nas"]);
    } finally {
      window.history.replaceState({}, "", "/");
    }
  });

  it("ohne Recht zum Vorschlagen gibt es keine Knöpfe", async () => {
    permissions.clear();
    vi.stubGlobal("fetch", mockRestartFetch([]));
    try {
      await openInfo();
      expect(screen.getByTestId("failed-units").textContent).toBe("nginx.servicemnt-daten.mount");
      expect(screen.queryByRole("button", { name: /neu starten/ })).toBeNull();
    } finally {
      window.history.replaceState({}, "", "/");
    }
  });
});

it("390 px: Live-Messwerte und Dateisysteme sind Karten", async () => {
  window.history.replaceState({}, "", "/ext/system/system?host=h-pi");
  vi.stubGlobal("fetch", mockFetch([]));
  render(<SystemPage />);
  await screen.findByTestId("live-network");
  for (const [id, labels] of [
    ["sensors", ["Quelle", "Wert"]],
    ["live-disks", ["Lesen", "Schreiben", "IOPS l/s", "Aktiv"]],
    ["live-network", ["Status", "Empfangen", "Gesendet", "Gesamt ↓ / ↑", "Fehler / verworfen"]],
    ["live-filesystems", ["Gerät", "Belegung", "Verwendet"]],
    ["processes", ["Name", "Benutzer", "CPU", "RAM"]],
  ] as const) await cardTable(screen.getByTestId(id), [...labels], "min-[900px]");
  fireEvent.click(screen.getByRole("tab", { name: "Zustand & Updates" }));
  await cardTable(await screen.findByTestId("disks"), ["Gerät", "Belegung", "Frei"], "min-[900px]");
}, 30000);
