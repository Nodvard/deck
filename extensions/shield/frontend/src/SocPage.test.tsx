import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi, type Mock } from "vitest";

import { dispatchDeckEvent } from "../../../../frontend/src/lib/deckGlobal";
import { respond } from "../../../../frontend/src/preview/fixtures";

import { SocPage } from "./SocPage";

const OVERVIEW = {
  hosts: [
    {
      host_id: "h-pi", host_name: "Raspberry Pi", host_status: "up", reachable: true, clamav_installed: true, clamav_version: "1.0.7",
      signature_version: "27410", signature_date: "Wed Sep 24 2026", freshclam_active: true, lynis_installed: true, quarantine_files: 1,
      last_scan: { id: "s1", host_id: "h-pi", host_name: "Raspberry Pi", kind: "quick", kind_label: "Schnellscan", paths: ["/tmp"], trigger: "schedule",
        status: "clean", files_scanned: 1200, infected: 0, error: null, output_tail: null, started_at: Date.now() / 1000 - 600, finished_at: null },
      last_audit: { status: "ok", hardening_index: 68, warnings: 2, created_at: 1, error: null }, scanning: false, auditing: false,
    },
    {
      host_id: "h-docker", host_name: "docker", host_status: "up", reachable: true, clamav_installed: false, lynis_installed: false,
      last_scan: null, last_audit: null, scanning: false, auditing: false,
    },
  ],
  summary: { hosts: 2, protected: 1, open_threats: 1, quarantined: 1, neutralized_total: 3, findings_30d: 2, avg_hardening: 68, score: 55 },
  config: { auto_quarantine: true, realtime_enabled: true, watch_interval_min: 10, quick_scan_cron: "0 2 * * *", deep_scan_cron: "30 3 * * 0", audit_cron: "0 1 * * *" },
};

const FINDINGS = [
  { id: "f1", host_id: "h-pi", host_name: "Raspberry Pi", path: "/tmp/eicar.com", signature: "Win.Test.EICAR_HC-1", status: "detected",
    quarantine_path: null, note: null, detected_at: 1758800000, status_changed_at: null },
  { id: "f2", host_id: "h-pi", host_name: "Raspberry Pi", path: "/home/x.sh", signature: "Unix.Trojan.Mirai", status: "quarantined",
    quarantine_path: "/var/lib/nexus-quarantine/f2_x.sh", note: null, detected_at: 1758700000, status_changed_at: 1758700001 },
];

type Call = { url: string; method: string; body: unknown };

function mockFetch(calls: Call[]) {
  return vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input.toString();
    const method = init?.method ?? "GET";
    calls.push({ url, method, body: init?.body ? JSON.parse(init.body as string) : null });
    const json = (data: unknown) => new Response(JSON.stringify(data), { status: 200 });
    if (url.includes("/defender/overview")) return json(OVERVIEW);
    if (url.endsWith("/defender/updates")) return json({ hosts: [], runs: [], summary: { hosts: 2, checked: 2, up_to_date: 1, packages: 3, security: 2, reboot: 0 } });
    if (url.endsWith("/defender/guard")) return json({ hosts: [], summary: { failed_24h: 57, banned: 1, open_events: 0, fail2ban_running: 2, hosts: 2 } });
    if (url.includes("/defender/events") && method === "GET") return json([]);
    if (url.includes("/defender/findings") && method === "GET") return json(FINDINGS);
    if (url.includes("/defender/scans") && method === "GET") return json([]);
    if (url.includes("/defender/scans") && method === "POST") return json({ scans: ["s9", "s10"] });
    if (url.endsWith("/findings/f1/quarantine")) return json({ ok: true });
    if (url.endsWith("/findings/f2/restore")) return json({ action_id: "a1", status: "proposed" });
    if (url.endsWith("/hosts/h-docker/install")) return json({ action_id: "a2", status: "proposed" });
    if (url.includes("/actions/") && url.endsWith("/approve")) return json({ status: "succeeded", result: {} });
    throw new Error(`Unerwarteter Fetch: ${method} ${url}`);
  });
}

let confirmDialog: Mock<(message: string) => Promise<boolean>>;
beforeEach(() => {
  window.history.replaceState(null, "", "/ext/shield/soc");
  confirmDialog = vi.fn<(message: string) => Promise<boolean>>().mockResolvedValue(true);
  window.__nodvardDeck = {
    React: undefined as never, ReactDOM: undefined as never, ReactJsxRuntime: undefined as never,
    getAccessToken: () => "tok", confirmDialog, promptDialog: vi.fn(async (_message, value) => value ?? null), hasPermission: vi.fn().mockReturnValue(true),
  };
});

describe("Nodvard Shield Virenschutz", () => {
  it("zeigt den aktuellen Schnellscan-Abschnitt ohne Aufklappen", async () => {
    const base = mockFetch([]);
    const progress = "Ordner 4 von 5: /home";
    let started = false;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (input.toString().includes("/defender/scans") && (init?.method ?? "GET") === "GET") {
        return new Response(JSON.stringify(started ? [{
          ...OVERVIEW.hosts[0].last_scan, status: "running", progress, files_scanned: 1200,
        }] : []), { status: 200 });
      }
      return base(input, init);
    }));
    window.history.replaceState(null, "", "/ext/shield/soc?tab=scans");
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      render(<SocPage />);
      await screen.findByText("Noch keine Scans.");
      started = true;
      await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
      const scans = within(screen.getByTestId("scan-list"));
      expect(scans.getByRole("status")).toHaveTextContent(progress);
      expect(scans.getByText("läuft")).toBeInTheDocument();
      expect(scans.queryByText("sauber")).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it("lädt Funde für den gewählten Server vor der Begrenzung", async () => {
    window.history.replaceState(null, "", "/ext/shield/soc?host=h-pi&tab=quarantine");
    const calls: string[] = [];
    const fallback = mockFetch([]);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(input.toString(), window.location.origin);
      if (url.pathname.endsWith("/defender/findings/page")) {
        calls.push(url.search);
        const items = url.searchParams.get("host") === "h-pi" ? [FINDINGS[0]] : [];
        return new Response(JSON.stringify({ items, total: items.length, next_cursor: null }), { status: 200 });
      }
      return fallback(input, init);
    }));
    render(<SocPage />);
    expect(await screen.findByTestId("finding-text-f1")).toHaveTextContent("/tmp/eicar.com");
    expect(calls.some((query) => new URLSearchParams(query).get("host") === "h-pi")).toBe(true);
  });

  it("nennt die Gesamtzahl und lädt weitere Funde ohne Duplikate", async () => {
    window.history.replaceState(null, "", "/ext/shield/soc?tab=quarantine");
    const calls: URLSearchParams[] = [];
    const fallback = mockFetch([]);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(input.toString(), window.location.origin);
      if (url.pathname.endsWith("/defender/findings/page")) {
        calls.push(url.searchParams);
        const more = url.searchParams.get("cursor") === "nach-f1";
        const items = more ? FINDINGS : [FINDINGS[0]];
        const data = { items, total: 2, next_cursor: more ? null : "nach-f1" };
        return new Response(JSON.stringify(data), { status: 200 });
      }
      return fallback(input, init);
    }));
    render(<SocPage />);
    expect(await screen.findByText("1 von 2 angezeigt")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Weitere Funde laden" }));
    expect(await screen.findByTestId("finding-text-f2")).toBeInTheDocument();
    expect(screen.getAllByTestId("finding-text-f1")).toHaveLength(1);
    expect(screen.getAllByTestId("finding-text-f2")).toHaveLength(1);
    expect(screen.queryByRole("button", { name: "Weitere Funde laden" })).toBeNull();
    expect(calls[0].get("limit")).toBe("1000");
    expect(calls[0].has("cursor")).toBe(false);
    expect(calls[1].get("limit")).toBe("1000");
    expect(calls[1].get("cursor")).toBe("nach-f1");
    expect(calls.every((query) => query.get("active_only") === "true")).toBe(true);
  });

  it("behält geladene Funde und wiederholt nur die fehlgeschlagene Folgeseite", async () => {
    window.history.replaceState(null, "", "/ext/shield/soc?tab=quarantine");
    const calls: (string | null)[] = [];
    const fallback = mockFetch([]);
    const third = { ...FINDINGS[0], id: "f3" };
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(input.toString(), window.location.origin);
      if (!url.pathname.endsWith("/defender/findings/page")) return fallback(input, init);
      const cursor = url.searchParams.get("cursor");
      calls.push(cursor);
      if (cursor === "nach-f2" && calls.length === 3) return new Response("{}", { status: 503 });
      const data = cursor === null
        ? { items: [FINDINGS[0]], total: 3, next_cursor: "nach-f1" }
        : cursor === "nach-f1"
          ? { items: [FINDINGS[1]], total: 2, next_cursor: "nach-f2" }
          : { items: [third], total: 2, next_cursor: null };
      return new Response(JSON.stringify(data), { status: 200 });
    }));
    render(<SocPage />);
    const more = () => screen.getByRole("button", { name: "Weitere Funde laden" });
    await screen.findByTestId("finding-text-f1");
    fireEvent.click(more());
    await screen.findByTestId("finding-text-f2");
    fireEvent.click(more());
    const retry = await screen.findByRole("button", { name: "Erneut versuchen" });
    expect(screen.getByTestId("finding-text-f1")).toBeInTheDocument();
    expect(screen.getByTestId("finding-text-f2")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Ignorieren" })).toBeEnabled();
    fireEvent.click(retry);
    expect(await screen.findByTestId("finding-text-f3")).toBeInTheDocument();
    expect(calls).toEqual([null, "nach-f1", "nach-f2", "nach-f2"]);
  });

  it("kann bei leerer aktiver Liste zu erledigten Funden wechseln", async () => {
    window.history.replaceState(null, "", "/ext/shield/soc?host=h-pi&tab=quarantine");
    const calls: URLSearchParams[] = [];
    const fallback = mockFetch([]);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(input.toString(), window.location.origin);
      if (url.pathname.endsWith("/defender/findings/page")) {
        calls.push(url.searchParams);
        const items = url.searchParams.get("active_only") === "false" ? [{ ...FINDINGS[0], status: "deleted" }] : [];
        return new Response(JSON.stringify({ items, total: items.length, next_cursor: null }), { status: 200 });
      }
      return fallback(input, init);
    }));
    render(<SocPage />);
    await screen.findByText("Keine Funde");
    fireEvent.change(screen.getByRole("combobox", { name: "Filter" }), { target: { value: "all" } });
    expect(await screen.findByTestId("finding-text-f1")).toHaveTextContent("gelöscht");
    expect(calls[1].has("cursor")).toBe(false);
    expect(calls[1].get("host")).toBe("h-pi");
    expect(calls[1].get("active_only")).toBe("false");
  });

  it.each([false, true])("rpm-ostree zeigt die manuelle Installation, ClamAV vorhanden: %s", async (clamavInstalled) => {
    const fallback = mockFetch([]);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (input.toString().includes("/defender/overview")) {
        return new Response(JSON.stringify({
          ...OVERVIEW,
          hosts: [{ ...OVERVIEW.hosts[1], rpm_ostree: true, clamav_installed: clamavInstalled }],
          summary: { ...OVERVIEW.summary, open_threats: 0 },
        }), { status: 200 });
      }
      return fallback(input, init);
    }));
    render(<SocPage />);
    const host = within(await screen.findByTestId("host-h-docker"));
    expect(host.getByText("unveränderliches System (rpm-ostree): Installation von Hand, dann Neustart")).toBeInTheDocument();
    expect(host.getByText("rpm-ostree install clamav clamav-update lynis fail2ban")).toBeInTheDocument();
    if (!clamavInstalled) expect(host.getByText("nicht installiert")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "ClamAV installieren" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Lynis installieren" })).toBeNull();
  });

  it("ohne Server: führt zu „Server & Zugänge“ statt zu einer Seite, die es nicht gibt", async () => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === "string" ? input : input.toString();
      const json = (data: unknown) => new Response(JSON.stringify(data), { status: 200 });
      if (url.includes("/defender/overview")) return json({ ...OVERVIEW, hosts: [], summary: { ...OVERVIEW.summary, hosts: 0 } });
      if (url.includes("/defender/findings") || url.includes("/defender/scans") || url.includes("/defender/events")) return json([]);
      throw new Error(`Unerwarteter Fetch: ${url}`);
    }));
    render(<SocPage />);
    expect(await screen.findByText(/Keine Linux-Server mit SSH-Zugang gefunden\. Einrichten unter/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Einstellungen → Server & Zugänge" })).toHaveAttribute("href", "/settings/hosts");
    expect(document.body.textContent).not.toContain("Server-Seite ein");
  });

  it("zeigt Schutzwert, Kennzahlen und den Schutzstatus je Server", async () => {
    vi.stubGlobal("fetch", mockFetch([]));
    render(<SocPage />);
    const pi = within(await screen.findByTestId("host-h-pi"));
    expect(pi.getByText("ClamAV 1.0.7")).toBeInTheDocument();
    expect(pi.getByText("sauber")).toBeInTheDocument();
    expect(screen.getByRole("img", { name: "Schutzwert 55 von 100" })).toBeInTheDocument();
    expect(screen.getByText("1 / 2")).toBeInTheDocument();
    expect(within(screen.getByTestId("host-h-docker")).getByText("nicht installiert")).toBeInTheDocument();
  });

  it("zeigt über ?host= nur einen Server und kann zurück zu allen", async () => {
    window.history.replaceState(null, "", "/ext/shield/soc?host=h-pi");
    vi.stubGlobal("fetch", mockFetch([]));
    render(<SocPage />);
    const banner = within(await screen.findByTestId("host-filter"));
    await waitFor(() => expect(banner.getByText("Raspberry Pi")).toBeInTheDocument());
    expect(screen.getByTestId("host-h-pi")).toBeInTheDocument();
    expect(screen.queryByTestId("host-h-docker")).toBeNull();
    fireEvent.click(banner.getByRole("button", { name: "Alle Server anzeigen" }));
    expect(await screen.findByTestId("host-h-docker")).toBeInTheDocument();
    expect(window.location.search).toBe("");
  });

  it("zeigt die Lage aus Updates und Einbruchschutz und springt in den Reiter", async () => {
    vi.stubGlobal("fetch", mockFetch([]));
    render(<SocPage />);
    const side = within(await screen.findByTestId("side-summary"));
    expect(side.getByText("2 Sicherheitsupdates offen")).toBeInTheDocument();
    expect(side.getByText(/ruhig · 57 SSH-Fehlversuche/)).toBeInTheDocument();
    expect(within(screen.getByRole("tab", { name: /Updates/ })).getByTitle("Sicherheitsupdates")).toHaveTextContent("2");
  });

  it.each([0, 1])("meldet fehlgeschlagene Update-Prüfungen auch bei %s erfolgreich geprüften Servern", async (checked) => {
    const base = mockFetch([]);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (input.toString().endsWith("/defender/updates")) {
        return new Response(JSON.stringify({
          hosts: [], runs: [], summary: { hosts: 2, checked, up_to_date: checked, packages: 0, security: 0, reboot: 0, errors: 2 - checked },
        }), { status: 200 });
      }
      return base(input, init);
    }));
    render(<SocPage />);
    const side = within(await screen.findByTestId("side-summary"));
    expect(await side.findByText(/Update-Prüfung(?:en)? fehlgeschlagen\. Unter „Updates“ den Grund prüfen und erneut versuchen\./)).toBeInTheDocument();
    expect(side.queryByText(/Server aktuell/)).not.toBeInTheDocument();
  });

  it.each([
    [1, 1, "1 Sicherheitsupdate offen. 1 Update-Prüfung fehlgeschlagen."],
    [2, 2, "2 Sicherheitsupdates offen. 2 Update-Prüfungen fehlgeschlagen."],
  ])("nennt %s Sicherheitsupdates vor %s fehlgeschlagenen Prüfungen", async (security, errors, text) => {
    const base = mockFetch([]);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (input.toString().endsWith("/defender/updates")) {
        return new Response(JSON.stringify({
          hosts: [], runs: [], summary: { hosts: errors + 1, checked: 1, up_to_date: 0, packages: security, security, reboot: 0, errors },
        }), { status: 200 });
      }
      return base(input, init);
    }));
    render(<SocPage />);
    const side = within(await screen.findByTestId("side-summary"));
    const label = await side.findByText(`${text} Unter „Updates“ den Grund prüfen und erneut versuchen.`);
    expect(label.closest("button")?.querySelector("span.bg-red-400")).toBeInTheDocument();
    expect(side.queryByText(/Server aktuell/)).not.toBeInTheDocument();
  });

  it.each([1, 3])("nennt %s normale Updates neben einer fehlgeschlagenen Prüfung", async (packages) => {
    const base = mockFetch([]);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (input.toString().endsWith("/defender/updates")) {
        return new Response(JSON.stringify({
          hosts: [], runs: [], summary: { hosts: 2, checked: 1, up_to_date: 0, packages, security: 0, reboot: 0, errors: 1 },
        }), { status: 200 });
      }
      return base(input, init);
    }));
    render(<SocPage />);
    const side = within(await screen.findByTestId("side-summary"));
    const text = `${packages} ${packages === 1 ? "Update" : "Updates"} offen. 1 Update-Prüfung fehlgeschlagen. Unter „Updates“ den Grund prüfen und erneut versuchen.`;
    const label = await side.findByText(text);
    expect(label.closest("button")?.querySelector("span.bg-amber-400")).toBeInTheDocument();
  });

  it("nennt bei noch ausstehender Update-Prüfung den Stand unbekannt", async () => {
    const base = mockFetch([]);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (input.toString().endsWith("/defender/updates")) {
        return new Response(JSON.stringify({
          hosts: [], runs: [], summary: { hosts: 2, checked: 1, up_to_date: 1, packages: 0, security: 0, reboot: 0, errors: 0 },
        }), { status: 200 });
      }
      return base(input, init);
    }));
    render(<SocPage />);
    const side = within(await screen.findByTestId("side-summary"));
    expect(await side.findByText("Update-Stand noch nicht für alle Server bekannt. Unter „Updates“ prüfen.")).toBeInTheDocument();
    expect(side.queryByText(/Alle 2 Server aktuell/)).not.toBeInTheDocument();
  });

  it.each([
    [1, 1, "1 Server aktuell, 1 nicht unterstützt"],
    [0, 2, "2 Server nicht unterstützt"],
  ])("zählt %s aktuelle und %s nicht unterstützte Server als fertig geprüft", async (checked, unsupported, text) => {
    const base = mockFetch([]);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (input.toString().endsWith("/defender/updates")) {
        return new Response(JSON.stringify({
          hosts: [
            ...Array.from({ length: checked }, () => ({ status: { unsupported: false } })),
            ...Array.from({ length: unsupported }, () => ({ status: { unsupported: true } })),
          ],
          summary: { hosts: 2, checked, up_to_date: checked, packages: 0, security: 0, reboot: 0, errors: 0 },
        }), { status: 200 });
      }
      return base(input, init);
    }));
    render(<SocPage />);
    const side = within(await screen.findByTestId("side-summary"));
    const label = await side.findByText(text);
    expect(label.closest("button")?.querySelector("span.bg-white\\/40")).toBeInTheDocument();
    expect(side.queryByText(/noch nicht für alle Server bekannt/)).not.toBeInTheDocument();
    expect(side.queryByText(/Alle 2 Server aktuell/)).not.toBeInTheDocument();
  });

  it("startet einen Schnellscan für alle Server und installiert ClamAV über die Freigabe", async () => {
    const calls: Call[] = [];
    vi.stubGlobal("fetch", mockFetch(calls));
    render(<SocPage />);
    await screen.findByTestId("host-h-pi");
    fireEvent.click(screen.getByRole("button", { name: /Schnellscan starten/ }));
    await screen.findByText(/2 Server werden geprüft/);
    expect(calls.find((c) => c.method === "POST" && c.url.includes("/defender/scans"))?.body).toEqual({ kind: "quick", host_ids: "all" });

    fireEvent.click(within(screen.getByTestId("host-h-docker")).getByRole("button", { name: "ClamAV installieren" }));
    await screen.findByText(/ClamAV installieren \(docker\): Erledigt/);
    expect(calls.find((c) => c.url.endsWith("/hosts/h-docker/install"))?.body).toEqual({ package: "clamav" });
    expect(calls.some((c) => c.url.endsWith("/actions/a2/approve"))).toBe(true);
  });

  it("warnt bei abgeschaltetem Signatur-Update und schaltet es beim Aktualisieren wieder ein", async () => {
    const calls: Call[] = [];
    const off = { ...OVERVIEW, hosts: [{ ...OVERVIEW.hosts[0], freshclam_active: false, init_system: "systemd" }, OVERVIEW.hosts[1]] };
    const base = mockFetch(calls);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/defender/overview")) return new Response(JSON.stringify(off), { status: 200 });
      if (url.endsWith("/hosts/h-pi/install")) {
        calls.push({ url, method: init?.method ?? "GET", body: JSON.parse(init?.body as string) });
        return new Response(JSON.stringify({ action_id: "a3", status: "proposed" }), { status: 200 });
      }
      return base(input, init);
    }));
    render(<SocPage />);
    const pi = within(await screen.findByTestId("host-h-pi"));
    expect(pi.getByText(/Auto-Update aus/)).toBeInTheDocument();
    fireEvent.click(pi.getByRole("button", { name: "Signaturen" }));
    await waitFor(() => expect(calls.some((c) => c.url.endsWith("/actions/a3/approve"))).toBe(true));
    expect(confirmDialog).toHaveBeenCalledWith(expect.stringContaining("automatische Signatur-Update wird dabei eingeschaltet"), expect.anything());
    expect(calls.find((c) => c.url.endsWith("/hosts/h-pi/install"))?.body).toEqual({ package: "signatures" });
  });

  it.each(["none", "openrc"])("zeigt bei %s die manuelle Signaturaktualisierung", async (initSystem) => {
    const noInit = {
      ...OVERVIEW,
      hosts: [{ ...OVERVIEW.hosts[0], freshclam_active: null, init_system: initSystem }, OVERVIEW.hosts[1]],
      attention: [{
        kind: "signatures", tone: "warn", host_id: "h-pi", host_name: "Raspberry Pi",
        title: "Raspberry Pi: Virensignaturen sind 5 Tage alt",
        hint: "Signaturen aktualisieren und das automatische Update einschalten.",
        action_label: "Signaturen aktualisieren",
      }],
    };
    const base = mockFetch([]);
    vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/defender/overview")) return Promise.resolve(new Response(JSON.stringify(noInit), { status: 200 }));
      return base(input, init);
    }));
    render(<SocPage />);
    const pi = within(await screen.findByTestId("host-h-pi"));
    expect(pi.getByText(/ClamAV/)).toBeInTheDocument();
    if (initSystem === "none") expect(pi.getByText(/kein unterstützter Systemdienst/)).toBeInTheDocument();
    else expect(pi.getByText(/Status der Auto-Updates unbekannt/)).toBeInTheDocument();
    expect(pi.queryByRole("button", { name: "Signaturen" })).not.toBeInTheDocument();
    expect(pi.getByText("sudo freshclam")).toBeInTheDocument();
    const attention = within(screen.getByTestId("shield-attention"));
    expect(attention.queryByRole("button", { name: "Signaturen aktualisieren" })).not.toBeInTheDocument();
    expect(attention.getByText("sudo freshclam")).toBeInTheDocument();
  });

  it("zeigt in der Vorschau die Signaturaktion für den Proxmox-Knoten", async () => {
    const base = mockFetch([]);
    vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      if (input.toString().includes("/defender/overview")) {
        const data = respond("/api/v1/ext/shield/defender/overview", "GET");
        return Promise.resolve(new Response(JSON.stringify(data), { status: 200 }));
      }
      return base(input, init);
    }));
    render(<SocPage />);
    const attention = within(await screen.findByTestId("shield-attention"));
    expect(attention.getByText(/Proxmox-Knoten pve2: Virensignaturen/)).toBeInTheDocument();
    expect(attention.getByRole("button", { name: "Signaturen aktualisieren" })).toBeInTheDocument();
  });

  it("zeigt bei fehlendem Init-Typ einen unbekannten Systemdienst", async () => {
    const base = mockFetch([]);
    vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      if (input.toString().includes("/defender/overview")) {
        return Promise.resolve(new Response(JSON.stringify({
          ...OVERVIEW,
          hosts: [{ ...OVERVIEW.hosts[0], freshclam_active: null }],
          attention: [{
            kind: "signatures", tone: "warn", host_id: "h-pi", host_name: "Raspberry Pi",
            title: "Raspberry Pi: Virensignaturen sind 5 Tage alt",
            hint: "Signaturen aktualisieren und das automatische Update einschalten.",
            action_label: "Signaturen aktualisieren",
          }],
        }), { status: 200 }));
      }
      return base(input, init);
    }));
    render(<SocPage />);
    const pi = within(await screen.findByTestId("host-h-pi"));
    expect(pi.getByText(/Systemdienst für Signaturupdates unbekannt/)).toBeInTheDocument();
    expect(pi.queryByText("sudo freshclam")).not.toBeInTheDocument();
    const attention = within(screen.getByTestId("shield-attention"));
    expect(attention.getByText(/Systemdienst für Signaturupdates unbekannt/)).toBeInTheDocument();
    expect(attention.queryByRole("button", { name: "Signaturen aktualisieren" })).not.toBeInTheDocument();
    expect(attention.queryByText("sudo freshclam")).not.toBeInTheDocument();
  });

  it("Quarantäne: offene Funde verschieben, in Quarantäne liegende wiederherstellen", async () => {
    const calls: Call[] = [];
    vi.stubGlobal("fetch", mockFetch(calls));
    render(<SocPage />);
    await screen.findByTestId("host-h-pi");
    fireEvent.click(screen.getByRole("tab", { name: /Quarantäne/ }));
    const list = within(await screen.findByTestId("findings"));
    expect(list.getByText("Win.Test.EICAR_HC-1")).toBeInTheDocument();
    expect(list.getByTestId("finding-text-f1")).toHaveClass("flex-[1_1_14rem]");
    fireEvent.click(list.getByRole("button", { name: "In Quarantäne" }));
    await waitFor(() => expect(calls.some((c) => c.url.endsWith("/findings/f1/quarantine"))).toBe(true));

    fireEvent.click(list.getByRole("button", { name: "Wiederherstellen" }));
    await waitFor(() => expect(calls.some((c) => c.url.endsWith("/actions/a1/approve"))).toBe(true));
    expect(confirmDialog).toHaveBeenCalledWith(expect.stringContaining("Fehlalarm"), expect.objectContaining({ danger: true }));
  });

  it("viele offene Funde in einem Ordner: Hinweis, Ordner ausnehmen nach Rückfrage", async () => {
    const calls: Call[] = [];
    const crowd = Array.from({ length: 10 }, (_, i) => ({
      id: `k${i}`, host_id: "h-pi", host_name: "Raspberry Pi", path: `/usr/share/sploits/bin/${i}.zip`, signature: "Html.Exploit",
      status: "detected", quarantine_path: null, note: null, detected_at: 1758800000, status_changed_at: null,
    }));
    const deeper = Array.from({ length: 3 }, (_, i) => ({ ...crowd[0], id: `u${i}`, path: `/usr/share/sploits/bin/sub/${i}.zip` }));
    const base = mockFetch(calls);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/defender/findings") && (init?.method ?? "GET") === "GET") return new Response(JSON.stringify([...FINDINGS, ...crowd, ...deeper]), { status: 200 });
      if (url.endsWith("/findings/exclude-folder")) {
        calls.push({ url, method: "POST", body: JSON.parse(init?.body as string) });
        return new Response(JSON.stringify({ ok: true, folder: "/usr/share/sploits/bin", closed: 10 }), { status: 200 });
      }
      return base(input, init);
    }));
    render(<SocPage />);
    await screen.findByTestId("host-h-pi");
    fireEvent.click(screen.getByRole("tab", { name: /Quarantäne/ }));
    const hint = await screen.findByTestId("crowded-folder");
    expect(hint).toHaveTextContent("„/usr/share/sploits/bin“");
    expect(hint).toHaveTextContent("Auf Raspberry Pi sind 13 Funde");
    expect(hint).toHaveTextContent("Ausgenommene Ordner");
    fireEvent.click(screen.getByRole("button", { name: "Ordner ausnehmen und Funde schließen" }));
    await waitFor(() => expect(calls.some((c) => c.url.endsWith("/findings/exclude-folder"))).toBe(true));
    expect(confirmDialog).toHaveBeenCalledWith(expect.stringContaining("auf ALLEN Servern"), expect.objectContaining({ danger: true }));
    expect(confirmDialog).toHaveBeenCalledWith(expect.stringContaining("Offene Funde in diesem Ordner werden auf allen Servern geschlossen."), expect.anything());
    expect(confirmDialog).toHaveBeenCalledWith(expect.stringContaining("Entfernst du den Ausschluss"), expect.anything());
    expect(calls.find((c) => c.url.endsWith("/findings/exclude-folder"))?.body).toEqual({ host_id: "h-pi", folder: "/usr/share/sploits/bin", all_servers: true });
    expect(confirmDialog).toHaveBeenCalledTimes(2);
  });

  it.each([
    { answers: [false], sent: false },
    { answers: [true, false], sent: false },
    { answers: [true, true], sent: true },
  ])("nimmt den Elternordner eines einzelnen Funds nur nach beiden Rückfragen aus: $answers", async ({ answers, sent }) => {
    for (const answer of answers) confirmDialog.mockResolvedValueOnce(answer);
    const calls: Call[] = [];
    const findings = [
      { ...FINDINGS[0], id: "single", path: "/usr/share/einzel/virus.zip", status: "detected" },
      { ...FINDINGS[0], id: "protected", path: "/usr/bin/virus", status: "detected" },
    ];
    const base = mockFetch(calls);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/defender/findings") && (init?.method ?? "GET") === "GET") return new Response(JSON.stringify(findings), { status: 200 });
      if (url.endsWith("/findings/exclude-folder")) {
        calls.push({ url, method: init?.method ?? "GET", body: JSON.parse(init?.body as string) });
        return new Response(JSON.stringify({ ok: true, closed: 1 }), { status: 200 });
      }
      return base(input, init);
    }));
    render(<SocPage />);
    await screen.findByTestId("host-h-pi");
    fireEvent.click(screen.getByRole("tab", { name: /Quarantäne/ }));
    const list = within(await screen.findByTestId("findings"));
    const button = within(list.getByTestId("finding-text-single").closest("li")!).getByRole("button", { name: "Ordner ausnehmen" });
    expect(within(list.getByTestId("finding-text-protected").closest("li")!).queryByRole("button", { name: "Ordner ausnehmen" })).toBeNull();
    await act(async () => { fireEvent.click(button); });
    expect(confirmDialog).toHaveBeenCalledTimes(answers.length);
    expect(confirmDialog).toHaveBeenNthCalledWith(1, expect.stringContaining("1 offenen Fund"), { danger: true, confirmLabel: "Ordner ausnehmen" });
    expect(confirmDialog).toHaveBeenNthCalledWith(1, expect.stringContaining("auf ALLEN Servern"), expect.anything());
    if (answers.length === 2) {
      expect(confirmDialog).toHaveBeenNthCalledWith(2, expect.stringContaining("Rechte des Ordners nur auf Raspberry Pi"), { danger: true, confirmLabel: "Ja, für alle Server" });
    }
    const requests = calls.filter((c) => c.url.endsWith("/findings/exclude-folder"));
    expect(requests).toHaveLength(sent ? 1 : 0);
    if (sent) expect(requests[0]).toEqual({
      url: expect.any(String), method: "POST", body: { host_id: "h-pi", folder: "/usr/share/einzel", all_servers: true },
    });
  });

  it("bietet bei 200 Funden in 150 Ordnern jede zulässige Ordneraktion an", async () => {
    const findings = Array.from({ length: 200 }, (_, i) => ({
      ...FINDINGS[0], id: `bulk-${i}`, path: `/usr/share/archive-${i % 150}/files/${i}.zip`,
    }));
    const base = mockFetch([]);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (input.toString().includes("/defender/findings") && (init?.method ?? "GET") === "GET") {
        return new Response(JSON.stringify(findings), { status: 200 });
      }
      return base(input, init);
    }));
    confirmDialog.mockResolvedValue(false);
    render(<SocPage />);
    await screen.findByTestId("host-h-pi");
    fireEvent.click(screen.getByRole("tab", { name: /Quarantäne/ }));
    const list = within(await screen.findByTestId("findings"));
    expect(list.getAllByRole("button", { name: "Ordner ausnehmen" })).toHaveLength(200);
    expect(screen.queryByTestId("crowded-folder")).toBeNull();
    const row = list.getByTestId("finding-text-bulk-149").closest("li")!;
    await act(async () => { fireEvent.click(within(row).getByRole("button", { name: "Ordner ausnehmen" })); });
    expect(confirmDialog).toHaveBeenCalledWith(expect.stringContaining("„/usr/share/archive-149/files“"), expect.anything());
    expect(confirmDialog).toHaveBeenCalledWith(expect.stringContaining("mindestens 1 offenen Fund"), expect.anything());
  });

  it.each(["", "Der Pfad ist nicht gesichert.\n"])("ein ausgenommener Fund mit vorheriger Notiz %j lässt sich wieder beachten", async (previous) => {
    const calls: Call[] = [];
    const closed = {
      id: "g1", host_id: "h-pi", host_name: "Raspberry Pi", path: "/usr/share/sploits/bin/1.zip", signature: "Html.Exploit",
      status: "ignored", quarantine_path: null, detected_at: 1758800000, status_changed_at: 1758800100,
      note: previous + "Der Ordner /usr/share/sploits/bin ist auf allen Servern von den Scans ausgenommen.",
    };
    const base = mockFetch(calls);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/defender/findings") && (init?.method ?? "GET") === "GET") return new Response(JSON.stringify([...FINDINGS, closed]), { status: 200 });
      if (url.endsWith("/findings/reopen-folder")) {
        calls.push({ url, method: "POST", body: JSON.parse(init?.body as string) });
        return new Response(JSON.stringify({ ok: true, reopened: 300 }), { status: 200 });
      }
      return base(input, init);
    }));
    render(<SocPage />);
    await screen.findByTestId("host-h-pi");
    fireEvent.click(screen.getByRole("tab", { name: /Quarantäne/ }));
    fireEvent.change(await screen.findByLabelText("Filter"), { target: { value: "all" } });
    fireEvent.click(await screen.findByRole("button", { name: "Alle Funde dieses Ordners wieder beachten" }));
    await waitFor(() => expect(calls.some((c) => c.url.endsWith("/findings/reopen-folder"))).toBe(true));
    expect(calls.find((c) => c.url.endsWith("/findings/reopen-folder"))?.body).toEqual({ host_id: "h-pi", folder: "/usr/share/sploits/bin" });
    expect(confirmDialog).toHaveBeenCalledWith(expect.stringContaining("Die Ausnahme selbst bleibt"), expect.anything());
  });

  it("Ordner-Knöpfe sperren sich während des Laufs, Texte nennen Unterordner und den Grund der Rechteprüfung", async () => {
    const calls: Call[] = [];
    const crowd = Array.from({ length: 10 }, (_, i) => ({
      id: `k${i}`, host_id: "h-pi", host_name: "Raspberry Pi", path: `/usr/share/sploits/bin/${i}.zip`, signature: "Html.Exploit",
      status: "detected", quarantine_path: null, note: null, detected_at: 1758800000, status_changed_at: null,
    }));
    const base = mockFetch(calls);
    let finish: () => void = () => undefined;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/defender/findings") && (init?.method ?? "GET") === "GET") return new Response(JSON.stringify([...FINDINGS, ...crowd]), { status: 200 });
      if (url.endsWith("/findings/exclude-folder")) {
        calls.push({ url, method: "POST", body: JSON.parse(init?.body as string) });
        await new Promise<void>((resolve) => { finish = resolve; });
        return new Response(JSON.stringify({ ok: true, closed: 10 }), { status: 200 });
      }
      return base(input, init);
    }));
    render(<SocPage />);
    await screen.findByTestId("host-h-pi");
    fireEvent.click(screen.getByRole("tab", { name: /Quarantäne/ }));
    expect(await screen.findByTestId("crowded-folder")).toHaveTextContent("samt Unterordnern offen");
    fireEvent.click(screen.getByRole("button", { name: "Ordner ausnehmen und Funde schließen" }));
    await waitFor(() => expect(calls.filter((c) => c.url.endsWith("/findings/exclude-folder"))).toHaveLength(1));
    expect(screen.getByRole("button", { name: "Ordner ausnehmen und Funde schließen" })).toBeDisabled();
    expect(confirmDialog).toHaveBeenCalledWith(expect.stringContaining("„/usr/share/sploits/bin“ samt Unterordnern auf ALLEN"), expect.anything());
    expect(confirmDialog).toHaveBeenCalledWith(expect.stringContaining("nicht geprüft, ob dort andere Konten in den Ordner schreiben dürfen"), expect.anything());
    finish();
  });

  it("der Sammel-Knopf zum Wiederbeachten steht nur einmal je Ordner und ist während des Laufs gesperrt", async () => {
    const calls: Call[] = [];
    const note = "Der Ordner /usr/share/sploits/bin ist auf allen Servern von den Scans ausgenommen.";
    const closed = Array.from({ length: 4 }, (_, i) => ({
      id: `g${i}`, host_id: "h-pi", host_name: "Raspberry Pi", path: `/usr/share/sploits/bin/${i}.zip`, signature: "Html.Exploit",
      status: "ignored", quarantine_path: null, detected_at: 1758800000, status_changed_at: 1758800100, note,
    }));
    const base = mockFetch(calls);
    let finish: () => void = () => undefined;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/defender/findings") && (init?.method ?? "GET") === "GET") return new Response(JSON.stringify([...FINDINGS, ...closed]), { status: 200 });
      if (url.endsWith("/findings/reopen-folder")) {
        calls.push({ url, method: "POST", body: JSON.parse(init?.body as string) });
        await new Promise<void>((resolve) => { finish = resolve; });
        return new Response(JSON.stringify({ ok: true, reopened: 4 }), { status: 200 });
      }
      return base(input, init);
    }));
    render(<SocPage />);
    await screen.findByTestId("host-h-pi");
    fireEvent.click(screen.getByRole("tab", { name: /Quarantäne/ }));
    fireEvent.change(await screen.findByLabelText("Filter"), { target: { value: "all" } });
    const button = await screen.findByRole("button", { name: "Alle Funde dieses Ordners wieder beachten" });
    expect(screen.getAllByRole("button", { name: "Alle Funde dieses Ordners wieder beachten" })).toHaveLength(1);
    fireEvent.click(button);
    await waitFor(() => expect(calls.filter((c) => c.url.endsWith("/findings/reopen-folder"))).toHaveLength(1));
    expect(screen.getByRole("button", { name: "Alle Funde dieses Ordners wieder beachten" })).toBeDisabled();
    expect(confirmDialog).toHaveBeenCalledWith(expect.stringContaining("samt Unterordnern"), expect.anything());
    finish();
  });

  it("Ordner mit Sternchen im Namen werden nicht zum Ausnehmen angeboten", async () => {
    const calls: Call[] = [];
    const star = Array.from({ length: 10 }, (_, i) => ({
      id: `s${i}`, host_id: "h-pi", host_name: "Raspberry Pi", path: `/srv/*/${i}.zip`, signature: "Html.Exploit",
      status: "detected", quarantine_path: null, note: null, detected_at: 1758800000, status_changed_at: null,
    }));
    const base = mockFetch(calls);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/defender/findings") && (init?.method ?? "GET") === "GET") return new Response(JSON.stringify([...FINDINGS, ...star]), { status: 200 });
      return base(input, init);
    }));
    render(<SocPage />);
    await screen.findByTestId("host-h-pi");
    fireEvent.click(screen.getByRole("tab", { name: /Quarantäne/ }));
    await screen.findByTestId("findings");
    expect(screen.queryByTestId("crowded-folder")).toBeNull();
    expect(screen.queryByRole("button", { name: "Ordner ausnehmen" })).toBeNull();
  });

  it("Systemordner und ihre Unterordner werden nicht zum Ausnehmen angeboten", async () => {
    const calls: Call[] = [];
    const risky = ["/tmp", "/tmp/ablage", "/srv/upload", "/home/anna", "/usr/lib64"].flatMap((dir, d) =>
      Array.from({ length: 10 }, (_, i) => ({
        id: `r${d}-${i}`, host_id: "h-pi", host_name: "Raspberry Pi", path: `${dir}/${i}.zip`, signature: "Html.Exploit",
        status: "detected", quarantine_path: null, note: null, detected_at: 1758800000, status_changed_at: null,
      })));
    const base = mockFetch(calls);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/defender/findings") && (init?.method ?? "GET") === "GET") return new Response(JSON.stringify([...FINDINGS, ...risky]), { status: 200 });
      return base(input, init);
    }));
    render(<SocPage />);
    await screen.findByTestId("host-h-pi");
    fireEvent.click(screen.getByRole("tab", { name: /Quarantäne/ }));
    await screen.findByTestId("findings");
    expect(screen.queryByTestId("crowded-folder")).toBeNull();
  });

  it("ohne die zweite Bestätigung („für alle Server“) geht nichts an den Server", async () => {
    const calls: Call[] = [];
    const crowd = Array.from({ length: 10 }, (_, i) => ({
      id: `k${i}`, host_id: "h-pi", host_name: "Raspberry Pi", path: `/usr/share/sploits/bin/${i}.zip`, signature: "Html.Exploit",
      status: "detected", quarantine_path: null, note: null, detected_at: 1758800000, status_changed_at: null,
    }));
    const base = mockFetch(calls);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/defender/findings") && (init?.method ?? "GET") === "GET") return new Response(JSON.stringify(crowd), { status: 200 });
      return base(input, init);
    }));
    confirmDialog.mockResolvedValueOnce(true).mockResolvedValueOnce(false);
    render(<SocPage />);
    await screen.findByTestId("host-h-pi");
    fireEvent.click(screen.getByRole("tab", { name: /Quarantäne/ }));
    await screen.findByTestId("crowded-folder");
    fireEvent.click(screen.getByRole("button", { name: "Ordner ausnehmen und Funde schließen" }));
    await waitFor(() => expect(confirmDialog).toHaveBeenCalledTimes(2));
    expect(confirmDialog).toHaveBeenLastCalledWith(expect.stringContaining("allen Servern"), expect.anything());
    expect(calls.some((c) => c.url.endsWith("/findings/exclude-folder"))).toBe(false);
  });

  it("an der Grenze der Liste (200 Funde) heißt die Zahl „mindestens“", async () => {
    const calls: Call[] = [];
    const many = Array.from({ length: 200 }, (_, i) => ({
      id: `m${i}`, host_id: "h-pi", host_name: "Raspberry Pi", path: `/usr/share/sploits/bin/${i}.zip`, signature: "Html.Exploit",
      status: "detected", quarantine_path: null, note: null, detected_at: 1758800000, status_changed_at: null,
    }));
    const base = mockFetch(calls);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/defender/findings") && (init?.method ?? "GET") === "GET") return new Response(JSON.stringify(many), { status: 200 });
      return base(input, init);
    }));
    render(<SocPage />);
    await screen.findByTestId("host-h-pi");
    fireEvent.click(screen.getByRole("tab", { name: /Quarantäne/ }));
    expect(await screen.findByTestId("crowded-folder")).toHaveTextContent("mindestens 200 Funde");
    fireEvent.click(screen.getByRole("button", { name: "Ordner ausnehmen und Funde schließen" }));
    await waitFor(() => expect(confirmDialog).toHaveBeenCalledWith(expect.stringContaining("mindestens 200 offenen Funde"), expect.anything()));
  });

  it("ohne das Recht für Einstellungen kein Knopf zum Ausnehmen", async () => {
    const crowd = Array.from({ length: 10 }, (_, i) => ({
      id: `k${i}`, host_id: "h-pi", host_name: "Raspberry Pi", path: `/usr/share/sploits/bin/${i}.zip`, signature: "Html.Exploit",
      status: "detected", quarantine_path: null, note: null, detected_at: 1758800000, status_changed_at: null,
    }));
    const base = mockFetch([]);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/defender/findings") && (init?.method ?? "GET") === "GET") return new Response(JSON.stringify(crowd), { status: 200 });
      return base(input, init);
    }));
    (window.__nodvardDeck!.hasPermission as Mock).mockImplementation((p: string) => p !== "extensions.manage");
    render(<SocPage />);
    await screen.findByTestId("host-h-pi");
    fireEvent.click(screen.getByRole("tab", { name: /Quarantäne/ }));
    await screen.findByTestId("findings");
    expect(screen.queryByTestId("crowded-folder")).toBeNull();
  });

  it("wenige Funde in einem Ordner: kein Hinweis", async () => {
    vi.stubGlobal("fetch", mockFetch([]));
    render(<SocPage />);
    await screen.findByTestId("host-h-pi");
    fireEvent.click(screen.getByRole("tab", { name: /Quarantäne/ }));
    await screen.findByTestId("findings");
    expect(screen.queryByTestId("crowded-folder")).toBeNull();
  });

  it("ohne Bestätigung passiert beim Wiederherstellen nichts", async () => {
    confirmDialog.mockResolvedValue(false);
    const calls: Call[] = [];
    vi.stubGlobal("fetch", mockFetch(calls));
    render(<SocPage />);
    await screen.findByTestId("host-h-pi");
    fireEvent.click(screen.getByRole("tab", { name: /Quarantäne/ }));
    fireEvent.click(within(await screen.findByTestId("findings")).getByRole("button", { name: "Wiederherstellen" }));
    await waitFor(() => expect(confirmDialog).toHaveBeenCalled());
    expect(calls.some((c) => c.url.endsWith("/findings/f2/restore"))).toBe(false);
  });
});

/** Wie die Kern-Shell: pushState (kein Browser-Ereignis) und danach die Navigations-Ereignisse (beide Namen). */
function navigateTo(url: string) {
  act(() => {
    window.history.pushState(null, "", url);
    dispatchDeckEvent("navigate");
  });
}

describe("Nodvard Shield folgt der Adresszeile", () => {
  // Abrufe, die beim Testende noch laufen (Reiter wurden gerade erst umgeschaltet), landen sonst nach
  // dem letzten act() im State und React meldet "not wrapped in act". Vor dem Aufräumen abwarten.
  afterEach(async () => {
    await act(async () => { await new Promise((r) => setTimeout(r, 0)); });
    vi.unstubAllGlobals();
  });

  it("wechselt den Reiter, wenn ein Link auf die offene Seite ?tab= setzt", async () => {
    vi.stubGlobal("fetch", mockFetch([]));
    render(<SocPage />);
    await screen.findByTestId("host-h-pi");
    expect(screen.getByRole("tab", { name: /Übersicht/ })).toHaveAttribute("aria-selected", "true");

    navigateTo("/ext/shield/soc?tab=quarantine");
    expect(screen.getByRole("tab", { name: /Quarantäne/ })).toHaveAttribute("aria-selected", "true");
    expect(await screen.findByTestId("findings")).toBeInTheDocument();

    navigateTo("/ext/shield/soc?tab=guard");
    expect(screen.getByRole("tab", { name: /Einbruchschutz/ })).toHaveAttribute("aria-selected", "true");
    expect(screen.queryByTestId("findings")).toBeNull();
  });

  it("folgt auch Zurück/Vor (popstate) und fällt bei unbekanntem Reiter auf die Übersicht", async () => {
    window.history.replaceState(null, "", "/ext/shield/soc?tab=hardening");
    vi.stubGlobal("fetch", mockFetch([]));
    render(<SocPage />);
    expect(screen.getByRole("tab", { name: /Härtung/ })).toHaveAttribute("aria-selected", "true");

    act(() => {
      window.history.replaceState(null, "", "/ext/shield/soc?tab=unsinn");
      window.dispatchEvent(new PopStateEvent("popstate"));
    });
    expect(screen.getByRole("tab", { name: /Übersicht/ })).toHaveAttribute("aria-selected", "true");
    expect(await screen.findByTestId("host-h-pi")).toBeInTheDocument(); // Abrufe fertig, bevor der Test endet
  });

  it("der Server-Filter folgt ?host= und lässt sich wieder entfernen", async () => {
    vi.stubGlobal("fetch", mockFetch([]));
    render(<SocPage />);
    await screen.findByTestId("host-h-docker");
    expect(screen.queryByTestId("host-filter")).toBeNull();

    navigateTo("/ext/shield/soc?host=h-pi");
    const banner = within(screen.getByTestId("host-filter"));
    await waitFor(() => expect(banner.getByText("Raspberry Pi")).toBeInTheDocument());
    expect(screen.queryByTestId("host-h-docker")).toBeNull();

    // Anderer Server, gleiche Seite: der Filter wechselt mit.
    navigateTo("/ext/shield/soc?host=h-docker");
    await waitFor(() => expect(within(screen.getByTestId("host-filter")).getByText("docker")).toBeInTheDocument());
    expect(screen.queryByTestId("host-h-pi")).toBeNull();

    // Link ohne ?host= (z. B. Menüeintrag): alle Server wieder da.
    navigateTo("/ext/shield/soc");
    expect(screen.queryByTestId("host-filter")).toBeNull();
    expect(await screen.findByTestId("host-h-pi")).toBeInTheDocument();
  });

  it("Reiter und Server-Filter zusammen aus einem Link (wie die Einbruchschutz-Nachricht)", async () => {
    vi.stubGlobal("fetch", mockFetch([]));
    render(<SocPage />);
    await screen.findByTestId("host-h-pi");
    navigateTo("/ext/shield/soc?tab=guard&host=h-pi");
    expect(screen.getByRole("tab", { name: /Einbruchschutz/ })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByTestId("host-filter")).toBeInTheDocument();
  });

  it("ein Klick auf einen Reiter schreibt ihn in die Adresszeile und behält ?host=", async () => {
    window.history.replaceState(null, "", "/ext/shield/soc?host=h-pi");
    const before = window.history.length;
    vi.stubGlobal("fetch", mockFetch([]));
    render(<SocPage />);
    await screen.findByTestId("host-h-pi");

    fireEvent.click(screen.getByRole("tab", { name: /Updates/ }));
    expect(window.location.search).toBe("?host=h-pi&tab=updates");
    expect(screen.getByRole("tab", { name: /Updates/ })).toHaveAttribute("aria-selected", "true");

    fireEvent.click(screen.getByRole("tab", { name: /Übersicht/ }));
    expect(window.location.search).toBe("?host=h-pi"); // Übersicht ist Standard und braucht keinen Eintrag
    // replaceState: kein zusätzlicher Verlaufseintrag
    expect(window.history.length).toBe(before);
  });

  it("nach einem Klick in der Seite wirkt derselbe Link erneut (Router-Adresse und Seite laufen auseinander)", async () => {
    window.history.replaceState(null, "", "/ext/shield/soc?tab=quarantine");
    vi.stubGlobal("fetch", mockFetch([]));
    render(<SocPage />);
    await screen.findByTestId("findings");

    fireEvent.click(screen.getByRole("tab", { name: /Scans/ }));
    expect(screen.getByRole("tab", { name: /Scans/ })).toHaveAttribute("aria-selected", "true");
    expect(screen.queryByTestId("findings")).toBeNull();

    // Derselbe Link wie beim Öffnen: für den Router bleibt die Adresse gleich, die Seite muss trotzdem umschalten.
    navigateTo("/ext/shield/soc?tab=quarantine");
    expect(screen.getByRole("tab", { name: /Quarantäne/ })).toHaveAttribute("aria-selected", "true");
    expect(await screen.findByTestId("findings")).toBeInTheDocument();
  });

  it("der Knopf 'Alle Server anzeigen' entfernt nur ?host=", async () => {
    window.history.replaceState(null, "", "/ext/shield/soc?tab=scans&host=h-pi");
    vi.stubGlobal("fetch", mockFetch([]));
    render(<SocPage />);
    const banner = within(await screen.findByTestId("host-filter"));
    fireEvent.click(banner.getByRole("button", { name: "Alle Server anzeigen" }));
    expect(window.location.search).toBe("?tab=scans");
    expect(screen.queryByTestId("host-filter")).toBeNull();
  });

  it("Scan-Verlauf: Marker-Zeilen (neu und alt) bleiben unsichtbar, der Rest der Ausgabe nicht", async () => {
    const scan = (id: string, tail: string | null) => ({
      id, host_id: "h-pi", host_name: "Raspberry Pi", kind: "quick", kind_label: "Schnellscan", paths: ["/tmp"], trigger: "manual",
      status: "infected", files_scanned: 12, infected: 1, error: null, output_tail: tail, started_at: 1758800000, finished_at: 1758800060,
    });
    const scans = [
      scan("s-neu", "/tmp/eicar.com: Win.Test.EICAR_HC-1 FOUND\nScanned files: 12\n@@scan-rc-0123456789abcdef=1\n"),
      scan("s-alt", "/tmp/alt.sh: Unix.Trojan.Mirai FOUND\n@@nexus-rc=1\n"),
      scan("s-nur-marke", "@@scan-rc-fedcba9876543210=0\n"),
    ];
    const base = mockFetch([]);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/defender/scans") && (init?.method ?? "GET") === "GET") return new Response(JSON.stringify(scans), { status: 200 });
      return base(input, init);
    }));
    window.history.replaceState(null, "", "/ext/shield/soc?tab=scans");
    render(<SocPage />);
    await screen.findByTestId("scan-list");
    const scanList = () => screen.getByTestId("scan-list");
    const rows = () => within(scanList()).getAllByRole("button");
    const output = () => scanList().querySelector("pre")?.textContent ?? null;

    // Es ist immer nur ein Lauf aufgeklappt: einer nach dem anderen.
    fireEvent.click(rows()[0]);
    expect(output()).toBe("/tmp/eicar.com: Win.Test.EICAR_HC-1 FOUND\nScanned files: 12");
    fireEvent.click(rows()[1]);
    expect(output()).toBe("/tmp/alt.sh: Unix.Trojan.Mirai FOUND");
    // Nur die Marke: gar kein leerer Ausgabekasten.
    fireEvent.click(rows()[2]);
    expect(scanList().querySelector("pre")).toBeNull();
    expect(scanList().textContent).not.toContain("@@");
  });

  it("Quarantäne nennt den Tresor, aber keinen Serverpfad", async () => {
    window.history.replaceState(null, "", "/ext/shield/soc?tab=quarantine");
    vi.stubGlobal("fetch", mockFetch([]));
    render(<SocPage />);
    await screen.findByTestId("findings");
    expect(screen.getByText(/im Tresor auf dem Server/)).toBeInTheDocument();
    expect(screen.queryByText(/\/var\/lib\/nexus-quarantine/)).toBeNull();
  });
});
