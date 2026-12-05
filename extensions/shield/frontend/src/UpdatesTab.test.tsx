import { cardTable, withTailwindStyles } from "../../../../frontend/src/test/mobileLayout";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi, type Mock } from "vitest";

import { HostFilter } from "./api";
import { deckRestartHint, FOLLOW_KEY, RETRY_MS, UpdatesTab, type ProposeAllResult, type UpdateRun, type UpdatesOverview } from "./UpdatesTab";

const now = Date.now() / 1000;

const DATA: UpdatesOverview = {
  hosts: [
    {
      host_id: "h-pi", host_name: "Raspberry Pi", host_status: "up", checking: false, busy: null, last_run: null,
      status: {
        manager: "apt", count: 3, security_count: 2, reboot_required: true, reboot_reasons: ["neuer Kernel 6.8.12-10-pve (läuft: 6.8.12-4-pve)"],
        kernel: "6.8.12-4-pve", latest_kernel: "6.8.12-10-pve", uptime_s: 200000, unattended: false, refresh_error: null, error: null, checked_at: now - 120,
        phased_count: 0, phasing: "checked",
        packages: [
          { name: "openssl", new_version: "3.0.14", current_version: "3.0.13", repo: "stable-security", security: true },
          { name: "libssl3", new_version: "3.0.14", current_version: "3.0.13", repo: "stable-security", security: true },
          { name: "base-files", new_version: "12.4+deb12u7", current_version: "12.4+deb12u6", repo: "stable", security: false },
        ],
      },
    },
    {
      host_id: "h-docker", host_name: "docker", host_status: "up", checking: false, busy: null,
      status: {
        manager: "apt", count: 0, security_count: 0, reboot_required: false, reboot_reasons: [], kernel: "6.1.0-25-amd64", latest_kernel: null,
        uptime_s: 5000, unattended: true, refresh_error: null, error: null, checked_at: now - 60, packages: [],
      },
      last_run: {
        id: "r1", host_id: "h-docker", host_name: "docker", mode: "security", mode_label: "Sicherheitsupdates", trigger: "schedule",
        status: "ok", upgraded: 4, summary: "4 Paket(e) aktualisiert", output_tail: "4 upgraded", started_at: now - 3600, finished_at: now - 3500,
      },
    },
  ],
  summary: { hosts: 2, checked: 2, up_to_date: 1, packages: 3, security: 2, reboot: 1, errors: 0 },
  runs: [
    {
      id: "r1", host_id: "h-docker", host_name: "docker", mode: "security", mode_label: "Sicherheitsupdates", trigger: "schedule",
      status: "ok", upgraded: 4, summary: "4 Paket(e) aktualisiert", output_tail: "4 upgraded, 0 newly installed", started_at: now - 3600, finished_at: now - 3500,
    },
  ],
  config: { check_enabled: true, check_cron: "0 6 * * *", auto_enabled: true, auto_mode: "security", auto_cron: "30 3 * * *", auto_reboot: false, auto_tag: null },
};

type Call = { url: string; method: string; body: unknown };

function mockFetch(calls: Call[]) {
  return vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input.toString();
    const method = init?.method ?? "GET";
    calls.push({ url, method, body: init?.body ? JSON.parse(init.body as string) : null });
    const json = (data: unknown) => new Response(JSON.stringify(data), { status: 200 });
    if (url.endsWith("/defender/guests")) return json({ available: false, guests: [], summary: { guests: 0, reachable: 0, no_access: 0, selected: 0 } });
    if (url.endsWith("/defender/updates")) return json(DATA);
    if (url.endsWith("/defender/updates/check")) return json({ hosts: 2 });
    if (url.endsWith("/hosts/h-pi/upgrade")) return json({ action_id: "a1", status: "proposed" });
    if (url.endsWith("/hosts/h-pi/install")) return json({ action_id: "a2", status: "proposed" });
    if (url.endsWith("/actions/a1/approve") || url.endsWith("/actions/a2/approve")) return json({ status: "succeeded", result: {} });
    throw new Error(`Unerwarteter Fetch: ${method} ${url}`);
  });
}

let confirmDialog: Mock<(message: string) => Promise<boolean>>;
beforeEach(() => {
  // Gemerkte Läufe (Folgen über ein Neuladen hinweg) dürfen nicht in den nächsten Test wandern.
  window.sessionStorage.clear();
  confirmDialog = vi.fn<(message: string) => Promise<boolean>>().mockResolvedValue(true);
  window.__nodvardDeck = {
    React: undefined as never, ReactDOM: undefined as never, ReactJsxRuntime: undefined as never,
    getAccessToken: () => "tok", confirmDialog, promptDialog: vi.fn(), hasPermission: vi.fn().mockReturnValue(true),
  };
});

describe("Update-Zentrale", () => {
  it("ohne Server: Hinweis mit Link zu „Server & Zugänge“", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({ ...DATA, hosts: [] }), { status: 200 })));
    render(<UpdatesTab canManage />);
    expect(await screen.findByText(/Linux-Server mit SSH-Zugang angelegt/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Zugang einrichten" })).toHaveAttribute("href", "/settings/hosts");
  });

  it("zeigt Zusammenfassung, Zeitpläne und den Stand je Server", async () => {
    vi.stubGlobal("fetch", mockFetch([]));
    render(<UpdatesTab canManage />);

    const pi = within(await screen.findByTestId("updates-h-pi"));
    expect(pi.getByText("2 Sicherheitsupdates")).toBeInTheDocument();
    expect(pi.getByText("Neustart nötig")).toBeInTheDocument();
    expect(pi.getByText(/neuer Kernel 6.8.12-10-pve/)).toBeInTheDocument();
    expect(within(screen.getByTestId("updates-h-docker")).getByText("aktuell")).toBeInTheDocument();
    expect(screen.getByText(/Prüfung: Täglich um 06:00/)).toBeInTheDocument();
    expect(screen.getByText(/Sicherheitsupdates · Täglich um 03:30/)).toBeInTheDocument();

    fireEvent.click(pi.getByText("3 Pakete anzeigen"));
    expect(pi.getByText("openssl")).toBeInTheDocument();
    expect(pi.getAllByText("Sicherheit")).toHaveLength(2);
  });

  it("nennt die Server, die nie automatisch neu starten", async () => {
    const original = DATA.config;
    DATA.config = { ...original, auto_reboot: true, auto_reboot_skip: ["nas-box", "pve2"] };
    try {
      vi.stubGlobal("fetch", mockFetch([]));
      render(<UpdatesTab canManage />);
      expect(await screen.findByText("Neustart danach: automatisch, außer nas-box, pve2")).toBeInTheDocument();
    } finally {
      DATA.config = original;
    }
  });

  it("ein Server ohne bekannten Paketmanager (z. B. NAS) steht als „nicht unterstützt“ da, nicht als Fehler", async () => {
    const nas = {
      host_id: "h-nas", host_name: "NAS", host_status: "unknown", checking: false, busy: null, last_run: null,
      status: {
        manager: null, count: 0, security_count: 0, reboot_required: false, reboot_reasons: [], kernel: null, latest_kernel: null,
        uptime_s: null, unattended: null, refresh_error: null, error: "Kein unterstützter Paketmanager (apt, dnf, apk) gefunden.",
        // So steht es im Backend: „kein Paketmanager“ ist ein gültiges Ergebnis, die Prüfung ist erfolgt.
        unsupported: true, checked_at: now - 60, attempted_at: now - 60, packages: [],
      },
    };
    const data = { ...DATA, hosts: [...DATA.hosts, nas], summary: { ...DATA.summary, hosts: 3 } };
    vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify(data), { status: 200 })));
    render(<UpdatesTab canManage />);

    const row = within(await screen.findByTestId("updates-h-nas"));
    expect(row.getByText("nicht unterstützt")).toBeInTheDocument();
    expect(row.queryByText("Fehler")).toBeNull();
    expect(screen.getByText("1 nicht unterstützt")).toBeInTheDocument();
    expect(screen.queryByText(/noch nicht geprüft/)).toBeNull();
    expect(row.queryByText(/noch nie erfolgreich geprüft/)).toBeNull();
    expect(row.getByText(/geprüft gerade eben/)).toBeInTheDocument();
  });

  it("scheitert die Prüfung, steht der Grund da, dazu die letzte erfolgreiche Prüfung und der letzte Versuch; ausgebliebene Prüfung wird gemeldet", async () => {
    const base = DATA.hosts[1];
    const failing = {
      ...base, host_id: "h-fail", host_name: "pve2", check_overdue: false,
      status: { ...base.status!, error: "Verbindung abgelehnt", checked_at: now - 3 * 86400, attempted_at: now - 600 },
    };
    const never = {
      ...base, host_id: "h-never", host_name: "neu", check_overdue: false,
      status: { ...base.status!, manager: null, error: "Zeitüberschreitung", checked_at: null, attempted_at: now - 600 },
    };
    const missed = { ...base, host_id: "h-missed", host_name: "alt", check_overdue: true, status: { ...base.status!, checked_at: now - 3 * 86400 } };
    const data = { ...DATA, hosts: [DATA.hosts[0], failing, never, missed] };
    vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify(data), { status: 200 })));
    render(<UpdatesTab canManage />);

    const fail = (await screen.findByTestId("updates-h-fail")).textContent ?? "";
    expect(fail).toContain("Verbindung abgelehnt");
    expect(fail).toContain("geprüft vor 3 Tagen");
    expect(fail).toContain("letzter Versuch vor 10 Min. fehlgeschlagen");
    const nie = screen.getByTestId("updates-h-never").textContent ?? "";
    expect(nie).toContain("noch nie erfolgreich geprüft");
    expect(nie).toContain("Zeitüberschreitung");
    expect(screen.getByTestId("updates-overdue-h-missed").textContent).toContain("geplante Prüfung ist hier ausgeblieben");
    expect(screen.queryByTestId("updates-overdue-h-pi")).toBeNull();
    expect(screen.queryByTestId("updates-overdue-h-fail")).toBeNull();
  });

  it.each([
    ["dpkg", "Die Paketverwaltung meldet einen dpkg-Fehler. Auf dem Server „sudo dpkg --configure -a“ ausführen, die dort angezeigten Fehler beheben und anschließend erneut prüfen."],
    ["locked", "Die Paketverwaltung ist durch einen anderen Vorgang gesperrt. Bitte warten, bis dieser beendet ist, und anschließend erneut prüfen. Sperrdateien nicht löschen."],
    ["permission", "Für die Paketprüfung fehlen Root-Rechte. Unter „Server & Zugänge“ den Server mit „Root-Rechte ohne Passwort“ neu einrichten und anschließend erneut prüfen."],
    ["timeout", "Zeitüberschreitung bei der Paketprüfung. Die Verbindung zum Server und dessen Auslastung prüfen und anschließend erneut prüfen."],
  ] as const)("zeigt bei %s den Grund mit nächstem Schritt und einen unbekannten Update-Stand", async (errorKind, errorText) => {
    const host = {
      ...DATA.hosts[1],
      status: { ...DATA.hosts[1].status!, error: errorText, error_kind: errorKind, attempted_at: now },
    };
    const data = {
      ...DATA, hosts: [host],
      summary: { hosts: 1, checked: 0, up_to_date: 0, packages: 0, security: 0, reboot: 0, errors: 1 },
    };
    const calls: Call[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      calls.push({ url: input.toString(), method: init?.method ?? "GET", body: init?.body ? JSON.parse(init.body as string) : null });
      return new Response(JSON.stringify(input.toString().endsWith("/check") ? { hosts: 1 } : data), { status: 200 });
    }));
    render(<UpdatesTab canManage />);
    const row = within(await screen.findByTestId("updates-h-docker"));
    expect(row.getByText("Prüfung fehlgeschlagen")).toBeInTheDocument();
    expect(row.getByText(errorText)).toBeInTheDocument();
    expect(row.getByText(/Stand stammt aus der letzten erfolgreichen Prüfung/)).toBeInTheDocument();
    expect(row.queryByText("aktuell")).not.toBeInTheDocument();
    expect(row.queryByText("nicht unterstützt")).not.toBeInTheDocument();
    expect(screen.getAllByText("unbekannt")).toHaveLength(3);
    expect(screen.getByText("1 Prüfung fehlgeschlagen")).toBeInTheDocument();
    fireEvent.click(row.getByRole("button", { name: "docker prüfen" }));
    await waitFor(() => expect(calls.some((c) => c.method === "POST" && JSON.stringify(c.body) === JSON.stringify({ host_ids: ["h-docker"] }))).toBe(true));
  });

  it("bietet nach einem Prüfungsfehler keine veralteten Update-Vorschläge an", async () => {
    const data = {
      ...DATA, hosts: [{ ...DATA.hosts[0], status: { ...DATA.hosts[0].status!, error: "Die Paketverwaltung ist gesperrt. Nach Ende des laufenden Updates erneut prüfen." } }],
      summary: { ...DATA.summary, hosts: 1, checked: 0, up_to_date: 0, packages: 0, security: 0, errors: 1 },
    };
    vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify(data), { status: 200 })));
    render(<UpdatesTab canManage />);
    const row = within(await screen.findByTestId("updates-h-pi"));
    expect(row.getByText("Prüfung fehlgeschlagen")).toBeInTheDocument();
    expect(row.getByRole("button", { name: "3 Pakete anzeigen" })).toBeInTheDocument();
    expect(row.queryByRole("button", { name: "Alle einspielen" })).not.toBeInTheDocument();
    expect(row.queryByRole("button", { name: "Sicherheitsupdates einspielen" })).not.toBeInTheDocument();
    expect(row.queryByRole("button", { name: "Neu starten" })).not.toBeInTheDocument();
    expect(row.queryByRole("button", { name: "Aufräumen" })).not.toBeInTheDocument();
    expect(row.queryByRole("button", { name: "Einrichten" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Alle .*vorschlagen/ })).not.toBeInTheDocument();
  });

  it("spielt Sicherheitsupdates nach Rückfrage über das Gate ein", async () => {
    const calls: Call[] = [];
    vi.stubGlobal("fetch", mockFetch(calls));
    render(<UpdatesTab canManage />);
    const pi = within(await screen.findByTestId("updates-h-pi"));

    fireEvent.click(pi.getByRole("button", { name: "Sicherheitsupdates einspielen" }));
    await waitFor(() => expect(screen.getByText("Raspberry Pi: Erledigt.")).toBeInTheDocument());
    expect(confirmDialog).toHaveBeenCalledWith(expect.stringContaining("2 Sicherheitsupdates auf"), expect.anything());
    expect(calls.find((c) => c.url.endsWith("/hosts/h-pi/upgrade"))?.body).toEqual({ mode: "security" });
    expect(calls.some((c) => c.url.endsWith("/actions/a1/approve"))).toBe(true);
  });

  it("fragt eine lange Aktion (202 'executing') nach, statt sie als Fehler zu zeigen", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const calls: Call[] = [];
      const base = mockFetch(calls);
      let polls = 0;
      vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        if (url.endsWith("/actions/a1/approve")) {
          calls.push({ url, method: "POST", body: null });
          return new Response(JSON.stringify({ status: "executing", result: null }), { status: 202 });
        }
        if (url.endsWith("/actions/a1")) {
          polls += 1;
          const status = polls < 2 ? "executing" : "succeeded";
          return new Response(JSON.stringify({ id: "a1", status, result: {} }), { status: 200 });
        }
        return base(input, init);
      }));
      render(<UpdatesTab canManage />);
      const pi = within(await screen.findByTestId("updates-h-pi"));

      fireEvent.click(pi.getByRole("button", { name: "Sicherheitsupdates einspielen" }));
      await waitFor(() => expect(confirmDialog).toHaveBeenCalled());
      await waitFor(() => expect(calls.some((c) => c.url.endsWith("/actions/a1/approve"))).toBe(true));
      // Noch nicht fertig: weder Ergebnis noch Fehler, der Hinweis "läuft" bleibt stehen.
      await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
      expect(polls).toBe(1);
      expect(screen.queryByText(/Fehlgeschlagen/)).not.toBeInTheDocument();
      expect(screen.queryByText("Raspberry Pi: Erledigt.")).not.toBeInTheDocument();
      await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
      await waitFor(() => expect(screen.getByText("Raspberry Pi: Erledigt.")).toBeInTheDocument());
    } finally {
      vi.useRealTimers();
    }
  });

  it("hört nach dem Verlassen des Reiters auf, eine laufende Aktion nachzufragen", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const calls: Call[] = [];
      const base = mockFetch(calls);
      let polls = 0;
      vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        if (url.endsWith("/actions/a1/approve")) {
          calls.push({ url, method: "POST", body: null });
          return new Response(JSON.stringify({ status: "executing", result: null }), { status: 202 });
        }
        if (url.endsWith("/actions/a1")) {
          polls += 1;
          return new Response(JSON.stringify({ id: "a1", status: "executing", result: {} }), { status: 200 });
        }
        return base(input, init);
      }));
      const view = render(<UpdatesTab canManage />);
      const pi = within(await screen.findByTestId("updates-h-pi"));
      fireEvent.click(pi.getByRole("button", { name: "Sicherheitsupdates einspielen" }));
      await waitFor(() => expect(calls.some((c) => c.url.endsWith("/actions/a1/approve"))).toBe(true));
      await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
      expect(polls).toBe(1);
      view.unmount();
      await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
      expect(polls).toBe(1);
    } finally {
      vi.useRealTimers();
    }
  });

  describe("Proxmox: „Alle Updates“ als dist-upgrade", () => {
    const withOption = (on: boolean): UpdatesOverview => ({ ...DATA, config: { ...DATA.config, proxmox_dist_upgrade: on } });

    function stubWith(data: UpdatesOverview, calls: Call[], upgradeAnswer: unknown) {
      const base = mockFetch(calls);
      vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        if (url.endsWith("/defender/updates")) return new Response(JSON.stringify(data), { status: 200 });
        if (url.endsWith("/hosts/h-pi/upgrade")) {
          calls.push({ url, method: init?.method ?? "GET", body: init?.body ? JSON.parse(init.body as string) : null });
          return new Response(JSON.stringify(upgradeAnswer), { status: 200 });
        }
        return base(input, init);
      }));
    }

    it("mit der Einstellung nennt die Rückfrage dist-upgrade und dass Pakete entfernt werden können", async () => {
      stubWith(withOption(true), [], { action_id: "a1", status: "proposed", risk: "high" });
      render(<UpdatesTab canManage />);
      fireEvent.click(within(await screen.findByTestId("updates-h-pi")).getByRole("button", { name: "Alle einspielen" }));

      await waitFor(() => expect(confirmDialog).toHaveBeenCalled());
      const [text, options] = confirmDialog.mock.calls[0] as unknown as [string, { danger?: boolean }];
      expect(text).toContain("dist-upgrade");
      expect(text).toContain("Pakete entfernen");
      expect(options.danger).toBe(true);
    });

    it("ohne die Einstellung bleibt die Rückfrage wie bisher", async () => {
      stubWith(withOption(false), [], { action_id: "a1", status: "proposed", risk: "medium" });
      render(<UpdatesTab canManage />);
      fireEvent.click(within(await screen.findByTestId("updates-h-pi")).getByRole("button", { name: "Alle einspielen" }));

      await waitFor(() => expect(confirmDialog).toHaveBeenCalled());
      const [text, options] = confirmDialog.mock.calls[0] as unknown as [string, { danger?: boolean }];
      expect(text).not.toContain("dist-upgrade");
      expect(options.danger).toBe(false);
    });

    it("die Stufe aus der Antwort der Route zählt: ohne Recht für „hoch“ wird nicht freigegeben, der Vorschlag bleibt offen", async () => {
      const calls: Call[] = [];
      stubWith(withOption(true), calls, { action_id: "a1", status: "proposed", risk: "high" });
      window.__nodvardDeck.hasPermission = vi.fn((p: string) => p !== "actions.approve:high");
      render(<UpdatesTab canManage />);
      fireEvent.click(within(await screen.findByTestId("updates-h-pi")).getByRole("button", { name: "Alle einspielen" }));

      await waitFor(() => expect(screen.getByText(/Wartet auf Freigabe/)).toBeInTheDocument());
      expect(calls.some((c) => c.url.includes("/approve"))).toBe(false);
      expect(screen.queryByText(/Fehlgeschlagen/)).not.toBeInTheDocument();
    });
  });

  describe("Alle Updates vorschlagen", () => {
    const base = DATA.hosts[0];
    const baseState = base.status!;
    const host = (id: string, name: string, patch: Partial<NonNullable<typeof base.status>> | null, extra: object = {}) => ({
      ...base, host_id: id, host_name: name, last_run: null, ...extra,
      status: patch === null ? null : { ...baseState, reboot_required: false, reboot_reasons: [], ...patch },
    });
    // pi (2 Sicherheitsupdates, 3 gesamt), web (1 Sicherheitsupdate, 4 gesamt), db (nur normale Updates), docker (aktuell),
    // nas (nicht unterstützt), neu (nie geprüft), busy (spielt gerade ein).
    const MANY: UpdatesOverview = {
      ...DATA,
      hosts: [
        DATA.hosts[0],
        host("h-web", "web", { count: 4, security_count: 1 }),
        host("h-db", "db", { count: 2, security_count: 0 }),
        DATA.hosts[1],
        host("h-nas", "NAS", { manager: null, count: 0, security_count: 0, unsupported: true, error: "Kein Paketmanager" }),
        host("h-neu", "neu", null),
        host("h-busy", "beschäftigt", { count: 9, security_count: 3 }, { busy: "all" }),
      ],
    };
    const ANSWER: ProposeAllResult = {
      mode: "security",
      results: [
        { host_id: "h-pi", name: "Raspberry Pi", result: "proposed", action_id: "a1", status: "proposed", risk: "medium" },
        { host_id: "h-web", name: "web", result: "proposed", action_id: "a2", status: "proposed", risk: "medium" },
      ],
      counts: { proposed: 2, skipped: 0, failed: 0, total: 2 },
    };

    function stub(data: UpdatesOverview, calls: Call[], answer: ProposeAllResult | { status: number; body: unknown } = ANSWER) {
      const fallback = mockFetch(calls);
      vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        if (url.endsWith("/defender/updates")) return new Response(JSON.stringify(data), { status: 200 });
        if (url.endsWith("/defender/updates/propose-all")) {
          calls.push({ url, method: init?.method ?? "GET", body: init?.body ? JSON.parse(init.body as string) : null });
          return "status" in answer && "body" in answer
            ? new Response(JSON.stringify(answer.body), { status: answer.status })
            : new Response(JSON.stringify(answer), { status: 200 });
        }
        return fallback(input, init);
      }));
    }

    it("zeigt je Art einen Knopf mit der Zahl der Server, für die etwas anzulegen wäre", async () => {
      stub(MANY, []);
      render(<UpdatesTab canManage />);
      // Sicherheitsupdates: pi, web. Alle Updates: pi, web, db. Nicht dabei: aktuell, nicht unterstützt, nie geprüft, beschäftigt.
      expect(await screen.findByRole("button", { name: "Alle Sicherheitsupdates vorschlagen (2)" })).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Alle Updates vorschlagen (3)" })).toBeInTheDocument();
    });

    it("fehlt, wenn nichts offen ist, ohne Verwaltungsrecht und in der Ansicht eines einzelnen Servers", async () => {
      const upToDate: UpdatesOverview = { ...DATA, hosts: [DATA.hosts[1]] };
      stub(upToDate, []);
      const view = render(<UpdatesTab canManage />);
      await screen.findByTestId("updates-h-docker");
      expect(screen.queryByRole("button", { name: /vorschlagen/ })).toBeNull();
      view.unmount();

      stub(MANY, []);
      const readOnly = render(<UpdatesTab canManage={false} />);
      await screen.findByTestId("updates-h-pi");
      expect(screen.queryByRole("button", { name: /vorschlagen/ })).toBeNull();
      readOnly.unmount();

      render(<HostFilter.Provider value="h-pi"><UpdatesTab canManage /></HostFilter.Provider>);
      await screen.findByTestId("updates-h-pi");
      expect(screen.queryByRole("button", { name: /vorschlagen/ })).toBeNull();
      expect(screen.getByRole("button", { name: "Sicherheitsupdates einspielen" })).toBeInTheDocument(); // die Einzel-Knöpfe bleiben
    });

    it("sind nur normale Updates offen, gibt es nur „Alle Updates vorschlagen“", async () => {
      const onlyNormal: UpdatesOverview = { ...DATA, hosts: [host("h-db", "db", { count: 2, security_count: 0 })] };
      stub(onlyNormal, []);
      render(<UpdatesTab canManage />);
      expect(await screen.findByRole("button", { name: "Alle Updates vorschlagen (1)" })).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: /Alle Sicherheitsupdates vorschlagen/ })).toBeNull();
    });

    it("fragt mit der Zahl und den Namen nach; bei „Abbrechen“ wird nichts angelegt", async () => {
      const calls: Call[] = [];
      stub(MANY, calls);
      confirmDialog.mockResolvedValue(false);
      render(<UpdatesTab canManage />);
      fireEvent.click(await screen.findByRole("button", { name: "Alle Sicherheitsupdates vorschlagen (2)" }));

      await waitFor(() => expect(confirmDialog).toHaveBeenCalled());
      const [text, options] = confirmDialog.mock.calls[0] as unknown as [string, { confirmLabel?: string; danger?: boolean }];
      expect(text).toContain("die Sicherheitsupdates auf 2 Servern");
      expect(text).toContain("Raspberry Pi, web");
      // Ehrlich: erst nach der Freigabe – es sei denn, die Automatik steht auf „Selbstständig handeln“ (dann startet es sofort).
      expect(text).toContain("Eingespielt wird erst nach deiner Freigabe unter „Aktionen“");
      expect(text).toContain("Einstellungen → Automatik");
      expect(text).toContain("„Selbstständig handeln“");
      expect(text).not.toContain("noch nichts eingespielt");
      expect(text).toContain("Dort kannst du sie auch gesammelt freigeben.");
      expect(text).not.toContain("einzeln");
      expect(text).not.toContain("beschäftigt");
      expect(options).toMatchObject({ confirmLabel: "Vorschläge anlegen", danger: false });
      expect(calls.some((c) => c.url.endsWith("/propose-all"))).toBe(false);
      expect(screen.queryByTestId("propose-all-result")).toBeNull();
    });

    it("legt die Vorschläge für genau die bestätigten Server an, gibt nichts frei und zeigt Zusammenfassung mit Link zu „Aktionen“", async () => {
      const calls: Call[] = [];
      stub(MANY, calls, {
        mode: "security",
        results: [
          { host_id: "h-pi", name: "Raspberry Pi", result: "proposed", action_id: "a1", status: "proposed", risk: "medium" },
          { host_id: "h-web", name: "web", result: "skipped", reason: "Vorschlag „Alle Updates“ wartet schon auf Freigabe." },
        ],
        counts: { proposed: 1, skipped: 1, failed: 0, total: 2 },
      });
      render(<UpdatesTab canManage />);
      fireEvent.click(await screen.findByRole("button", { name: "Alle Sicherheitsupdates vorschlagen (2)" }));

      const summary = within(await screen.findByTestId("propose-all-result"));
      expect(summary.getByText("1 vorgeschlagen, 1 übersprungen.")).toBeInTheDocument();
      expect(summary.getByText("Übersprungen: web (Vorschlag „Alle Updates“ wartet schon auf Freigabe).")).toBeInTheDocument();
      expect(summary.getByRole("link", { name: "Zu „Aktionen“ zum Freigeben" })).toHaveAttribute("href", "/actions");
      expect(calls.find((c) => c.url.endsWith("/propose-all"))).toMatchObject({ method: "POST", body: { mode: "security", host_ids: ["h-pi", "h-web"] } });
      // Nur vorschlagen: kein Weg über die Einzelroute und keine Freigabe.
      expect(calls.some((c) => c.url.includes("/hosts/") || c.url.includes("/approve"))).toBe(false);
      expect(screen.queryByText(/Fehlgeschlagen/)).toBeNull();
    });

    it("„Alle Updates“ schickt dieselben Server wie die Rückfrage und nennt bei der Proxmox-Einstellung dist-upgrade", async () => {
      const calls: Call[] = [];
      stub({ ...MANY, config: { ...MANY.config, proxmox_dist_upgrade: true } }, calls, {
        ...ANSWER, mode: "all", results: ANSWER.results.map((r) => ({ ...r, risk: "high" })),
      });
      render(<UpdatesTab canManage />);
      fireEvent.click(await screen.findByRole("button", { name: "Alle Updates vorschlagen (3)" }));

      await screen.findByTestId("propose-all-result");
      const [text, options] = confirmDialog.mock.calls[0] as unknown as [string, { danger?: boolean }];
      expect(text).toContain("alle Updates auf 3 Servern");
      expect(text).toContain("dist-upgrade");
      // Hohes Risiko steht auf der Aktionen-Seite nicht in der Sammel-Freigabe: die Rückfrage verspricht sie nicht.
      expect(text).toContain("Du gibst sie einzeln frei, sie stehen nicht in der Sammel-Freigabe.");
      expect(text).not.toContain("auch gesammelt freigeben");
      expect(options.danger).toBe(true);
      expect(calls.find((c) => c.url.endsWith("/propose-all"))?.body).toEqual({ mode: "all", host_ids: ["h-pi", "h-web", "h-db"] });
    });

    it("ohne die Proxmox-Einstellung (und bei Sicherheitsupdates) kein Hinweis auf dist-upgrade", async () => {
      stub({ ...MANY, config: { ...MANY.config, proxmox_dist_upgrade: false } }, []);
      render(<UpdatesTab canManage />);
      fireEvent.click(await screen.findByRole("button", { name: "Alle Updates vorschlagen (3)" }));
      await waitFor(() => expect(confirmDialog).toHaveBeenCalled());
      expect(String(confirmDialog.mock.calls[0][0])).not.toContain("dist-upgrade");
      expect(String(confirmDialog.mock.calls[0][0])).toContain("Dort kannst du sie auch gesammelt freigeben.");
      expect(String(confirmDialog.mock.calls[0][0])).not.toContain("einzeln");
      expect((confirmDialog.mock.calls[0] as unknown as [string, { danger?: boolean }])[1].danger).toBe(false);
    });

    it("gemischt (apt mit dist-upgrade, dnf ohne): die Rückfrage nennt, welche einzeln freigegeben werden und welche gesammelt", async () => {
      const mixed: UpdatesOverview = {
        ...MANY,
        config: { ...MANY.config, proxmox_dist_upgrade: true },
        hosts: [...MANY.hosts, host("h-fed", "fedora", { manager: "dnf", count: 5, security_count: 0 })],
      };
      stub(mixed, []);
      render(<UpdatesTab canManage />);
      fireEvent.click(await screen.findByRole("button", { name: "Alle Updates vorschlagen (4)" }));
      await waitFor(() => expect(confirmDialog).toHaveBeenCalled());
      const text = String(confirmDialog.mock.calls[0][0]);
      expect(text).toContain("haben die Vorschläge für Raspberry Pi, web, db hohes Risiko: Die gibst du einzeln frei, die übrigen auch gesammelt.");
      expect(text).not.toContain("fedora hohes Risiko");
      expect(text).not.toContain("sie stehen nicht in der Sammel-Freigabe");
    });

    it("bei Sicherheitsupdates gilt dist-upgrade nie: auch mit der Proxmox-Einstellung wird gesammelt freigegeben", async () => {
      stub({ ...MANY, config: { ...MANY.config, proxmox_dist_upgrade: true } }, []);
      render(<UpdatesTab canManage />);
      fireEvent.click(await screen.findByRole("button", { name: "Alle Sicherheitsupdates vorschlagen (2)" }));
      await waitFor(() => expect(confirmDialog).toHaveBeenCalled());
      expect(String(confirmDialog.mock.calls[0][0])).toContain("Dort kannst du sie auch gesammelt freigeben.");
      expect(String(confirmDialog.mock.calls[0][0])).not.toContain("einzeln");
    });

    describe("Zusammenfassung: gesammelt oder einzeln freigeben", () => {
      const open = (risk: string, ids: string[]): ProposeAllResult => ({
        mode: "all",
        results: ids.map((id, i) => ({ host_id: id, name: id, result: "proposed" as const, action_id: `a${i}`, status: "proposed", risk })),
        counts: { proposed: ids.length, skipped: 0, failed: 0, total: ids.length },
      });

      async function summaryFor(answer: ProposeAllResult) {
        stub(MANY, [], answer);
        render(<UpdatesTab canManage />);
        fireEvent.click(await screen.findByRole("button", { name: "Alle Updates vorschlagen (3)" }));
        return (await screen.findByTestId("propose-all-result")).textContent ?? "";
      }

      it("normales Risiko: dort geht es auch gesammelt", async () => {
        const text = await summaryFor(open("medium", ["h-pi", "h-web"]));
        expect(text).toContain("Zu „Aktionen“ zum Freigeben – dort geht es auch gesammelt.");
        expect(text).not.toContain("einzeln");
      });

      it("hohes Risiko (dist-upgrade): nur einzeln, nicht gesammelt", async () => {
        const text = await summaryFor(open("high", ["h-pi", "h-web"]));
        expect(text).toContain("diese 2 Vorschläge haben hohes Risiko und werden einzeln freigegeben, nicht gesammelt.");
        expect(text).not.toContain("dort geht es auch gesammelt");
      });

      it("kritisches Risiko, ein Vorschlag: ebenfalls nur einzeln", async () => {
        const text = await summaryFor(open("critical", ["h-pi"]));
        expect(text).toContain("dieser Vorschlag hat hohes Risiko und wird einzeln freigegeben, nicht gesammelt.");
      });

      it("gemischt: sagt beides", async () => {
        const answer = open("medium", ["h-pi", "h-web", "h-db"]);
        answer.results[0].risk = "high";
        const text = await summaryFor(answer);
        expect(text).toContain("2 Vorschläge kannst du gesammelt freigeben, 1 mit hohem Risiko nur einzeln.");
        expect(text).not.toContain("dort geht es auch gesammelt");
      });

      it("schon von der Automatik gestartete Vorschläge zählen nicht als „einzeln freizugeben“", async () => {
        const answer = open("high", ["h-pi", "h-web"]);
        answer.results[0].status = "executing";
        const text = await summaryFor(answer);
        expect(text).toContain("Bei 1 Server hat die Automatik schon freigegeben");
        expect(text).toContain("dieser Vorschlag hat hohes Risiko und wird einzeln freigegeben, nicht gesammelt.");
      });
    });

    it("Fehlschläge stehen mit Grund da; ohne neuen Vorschlag gibt es keinen Link zum Freigeben", async () => {
      stub(MANY, [], {
        mode: "security",
        results: [
          { host_id: "h-pi", name: "Raspberry Pi", result: "failed", reason: "Keine Sicherheitsupdates offen." },
          { host_id: "h-web", name: "web", result: "skipped", reason: "Es läuft gerade ein Einspiel-Lauf." },
        ],
        counts: { proposed: 0, skipped: 1, failed: 1, total: 2 },
      });
      render(<UpdatesTab canManage />);
      fireEvent.click(await screen.findByRole("button", { name: "Alle Sicherheitsupdates vorschlagen (2)" }));

      const summary = within(await screen.findByTestId("propose-all-result"));
      expect(summary.getByText("Es wurde kein Vorschlag angelegt.")).toBeInTheDocument();
      expect(summary.getByText("Fehlgeschlagen: Raspberry Pi (Keine Sicherheitsupdates offen).")).toBeInTheDocument();
      expect(summary.getByText("Übersprungen: web (Es läuft gerade ein Einspiel-Lauf).")).toBeInTheDocument();
      expect(summary.queryByRole("link")).toBeNull();
    });

    it("hat die Automatik schon freigegeben, steht das da und der Link nur für die, die noch warten", async () => {
      stub(MANY, [], {
        mode: "security",
        results: [
          { host_id: "h-pi", name: "Raspberry Pi", result: "proposed", action_id: "a1", status: "executing", risk: "medium" },
          { host_id: "h-web", name: "web", result: "proposed", action_id: "a2", status: "executing", risk: "medium" },
        ],
        counts: { proposed: 2, skipped: 0, failed: 0, total: 2 },
      });
      render(<UpdatesTab canManage />);
      fireEvent.click(await screen.findByRole("button", { name: "Alle Sicherheitsupdates vorschlagen (2)" }));

      const summary = within(await screen.findByTestId("propose-all-result"));
      expect(summary.getByText("2 vorgeschlagen.")).toBeInTheDocument();
      expect(summary.getByText(/Bei 2 Servern hat die Automatik schon freigegeben/)).toBeInTheDocument();
      expect(summary.queryByRole("link")).toBeNull();
    });

    it("zeigt den Fehler der Route (z. B. „gerade schon Vorschläge“) und lässt den Knopf wieder zu", async () => {
      stub(MANY, [], { status: 409, body: { detail: "Es werden gerade schon Vorschläge angelegt – bitte einen Moment warten." } });
      render(<UpdatesTab canManage />);
      fireEvent.click(await screen.findByRole("button", { name: "Alle Sicherheitsupdates vorschlagen (2)" }));

      expect(await screen.findByText(/gerade schon Vorschläge angelegt/)).toBeInTheDocument();
      expect(screen.queryByTestId("propose-all-result")).toBeNull();
      expect(screen.getByRole("button", { name: "Alle Sicherheitsupdates vorschlagen (2)" })).toBeEnabled();
    });

    it("sperrt beide Knöpfe, solange die Vorschläge angelegt werden", async () => {
      let release: (r: Response) => void = () => undefined;
      const fallback = mockFetch([]);
      vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        if (url.endsWith("/defender/updates")) return new Response(JSON.stringify(MANY), { status: 200 });
        if (url.endsWith("/propose-all")) return new Promise<Response>((resolve) => { release = resolve; });
        return fallback(input, init);
      }));
      render(<UpdatesTab canManage />);
      fireEvent.click(await screen.findByRole("button", { name: "Alle Sicherheitsupdates vorschlagen (2)" }));

      expect(await screen.findByRole("button", { name: "Lege Vorschläge an …" })).toBeDisabled();
      expect(screen.getByRole("button", { name: "Alle Updates vorschlagen (3)" })).toBeDisabled();
      await act(async () => { release(new Response(JSON.stringify(ANSWER), { status: 200 })); });
      expect(await screen.findByTestId("propose-all-result")).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Alle Sicherheitsupdates vorschlagen (2)" })).toBeEnabled();
    });
  });

  it("Neustart fragt deutlich nach und braucht die Freigabe für hohes Risiko", async () => {
    const calls: Call[] = [];
    vi.stubGlobal("fetch", mockFetch(calls));
    const hasPermission = vi.fn((p: string) => p !== "actions.approve:high");
    window.__nodvardDeck.hasPermission = hasPermission;
    render(<UpdatesTab canManage />);
    const pi = within(await screen.findByTestId("updates-h-pi"));

    fireEvent.click(pi.getByRole("button", { name: "Neu starten" }));
    await waitFor(() => expect(screen.getByText(/Wartet auf Freigabe/)).toBeInTheDocument());
    expect(confirmDialog).toHaveBeenCalledWith(expect.stringContaining("nicht erreichbar"), expect.objectContaining({ danger: true }));
    expect(calls.find((c) => c.url.endsWith("/hosts/h-pi/upgrade"))?.body).toEqual({ mode: "reboot" });
    expect(calls.some((c) => c.url.includes("/approve"))).toBe(false);
  });

  it("zeigt nach ausgelöstem Neustart weder „Neustart nötig“ noch den Knopf erneut", async () => {
    const since = now - 30;
    const pi = DATA.hosts[0];
    const data: UpdatesOverview = {
      ...DATA,
      hosts: [{ ...pi, status: { ...pi.status!, checked_at: now - 3600, reboot_pending_since: since } }, DATA.hosts[1]],
      summary: { ...DATA.summary, reboot: 0 },
    };
    const fallback = mockFetch([]);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      return url.endsWith("/defender/updates") ? new Response(JSON.stringify(data), { status: 200 }) : fallback(input, init);
    }));
    render(<UpdatesTab canManage />);

    const row = within(await screen.findByTestId("updates-h-pi"));
    const hhmm = new Date(since * 1000).toLocaleTimeString("de-DE", { hour: "2-digit", minute: "2-digit" });
    expect(row.getByText(`Neustart ausgelöst (${hhmm}) – die nächste Prüfung zeigt den neuen Stand.`)).toBeInTheDocument();
    expect(row.queryByText("Neustart nötig")).toBeNull();
    expect(row.queryByRole("button", { name: "Neu starten" })).toBeNull();
    expect(row.queryByText(/Grund:/)).toBeNull();
    // Einspielen und Prüfen bleiben möglich.
    expect(row.getByRole("button", { name: "Sicherheitsupdates einspielen" })).toBeInTheDocument();
    expect(row.getByRole("button", { name: "Raspberry Pi prüfen" })).toBeInTheDocument();
  });

  it("zeigt einen ausgelösten Neustart auch ohne Paketstand", async () => {
    const data: UpdatesOverview = {
      ...DATA,
      hosts: [{ ...DATA.hosts[0], status: null, reboot_pending_since: now - 30 }, DATA.hosts[1]],
      summary: { ...DATA.summary, checked: 1, reboot: 0 },
    };
    vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify(data), { status: 200 })));
    render(<UpdatesTab canManage />);

    const row = within(await screen.findByTestId("updates-h-pi"));
    expect(row.getByText("noch nicht geprüft")).toBeInTheDocument();
    expect(row.getByText(/Neustart ausgelöst/)).toBeInTheDocument();
    expect(row.getByRole("button", { name: "Raspberry Pi prüfen" })).toBeEnabled();
    expect(within(screen.getByTestId("updates-h-docker")).getByText("aktuell")).toBeInTheDocument();
  });

  it("prüft alle Server und zeigt den Verlauf mit Ausgabe", async () => {
    const calls: Call[] = [];
    vi.stubGlobal("fetch", mockFetch(calls));
    render(<UpdatesTab canManage />);
    await screen.findByTestId("updates-h-pi");

    fireEvent.click(screen.getByRole("button", { name: /Alle jetzt prüfen/ }));
    await waitFor(() => expect(screen.getByText("2 Server werden geprüft …")).toBeInTheDocument());
    expect(calls.find((c) => c.url.endsWith("/updates/check"))?.body).toEqual({ host_ids: "all" });

    const runs = within(screen.getByTestId("update-runs"));
    expect(runs.getByText("automatisch")).toBeInTheDocument();
    fireEvent.click(runs.getByText("Ausgabe"));
    expect(runs.getByText("4 upgraded, 0 newly installed")).toBeInTheDocument();
  });

  it("zeigt den Verlauf unter 900 px gestapelt", async () => {
    vi.stubGlobal("fetch", mockFetch([]));
    render(<UpdatesTab canManage />);
    const run = await screen.findByTestId("update-run-r1");
    expect(run.firstElementChild).toHaveClass("flex-col", "min-[900px]:flex-row");
    expect(within(run).getByText("Status")).toHaveClass("min-[900px]:hidden");
    expect(within(run).getByText("Server")).toBeInTheDocument();
    expect(within(run).getByText("Aktion")).toBeInTheDocument();
    expect(within(run).getByText("Zeit")).toBeInTheDocument();
    expect(within(run).getByText("Ergebnis")).toBeInTheDocument();
  });

  it("erlaubt bei langen Fehlertexten im Verlauf einen Notumbruch", async () => {
    const summary = `Error: ${"x".repeat(280)}`;
    const data = { ...DATA, runs: [{ ...DATA.runs[0], status: "error", summary }] };
    const fallback = mockFetch([]);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      return input.toString().endsWith("/defender/updates")
        ? new Response(JSON.stringify(data), { status: 200 }) : fallback(input, init);
    }));
    render(<UpdatesTab canManage />);
    const run = await screen.findByTestId("update-run-r1");
    const result = within(run).getByText(summary);
    expect(result.textContent).toBe(summary);
    await withTailwindStyles(run, () => {
      const style = getComputedStyle(result);
      expect(style.whiteSpace).toBe("normal");
      expect(style.overflowWrap).toBe("break-word");
      expect(style.wordBreak).not.toBe("break-all");
    });
  });

  it("ohne Verwaltungsrecht keine Knöpfe", async () => {
    vi.stubGlobal("fetch", mockFetch([]));
    render(<UpdatesTab canManage={false} />);
    await screen.findByTestId("updates-h-pi");
    expect(screen.queryByRole("button", { name: "Sicherheitsupdates einspielen" })).toBeNull();
    expect(screen.queryByRole("button", { name: /Alle jetzt prüfen/ })).toBeNull();
  });
});

describe("Zwei Wege, Updates automatisch einzuspielen", () => {
  function withConfig(config: Partial<UpdatesOverview["config"]>) {
    const data = { ...DATA, config: { ...DATA.config, ...config } };
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.endsWith("/defender/updates")) return new Response(JSON.stringify(data), { status: 200 });
      throw new Error(`Unerwarteter Fetch: ${url}`);
    }));
  }

  it("ein Satz erklärt den Unterschied zwischen Nodvard Deck und unattended-upgrades", async () => {
    withConfig({});
    render(<UpdatesTab canManage />);
    const text = (await screen.findByTestId("auto-explain")).textContent ?? "";
    expect(text).toContain("Nodvard Deck spielt sie nach seinem Zeitplan ein");
    expect(text).toContain("unattended-upgrades");
    expect(text).toContain("Einer der beiden Wege reicht.");
  });

  it("spielt Nodvard Deck für alle Server selbst ein, entfällt der Tipp; „Aufräumen“ bleibt", async () => {
    withConfig({ auto_enabled: true, auto_tag: null });
    render(<UpdatesTab canManage />);
    await screen.findByText("Raspberry Pi");
    expect(screen.queryByText(/Tipp: Der Server kann Sicherheitsupdates/)).toBeNull();
    expect(screen.queryByRole("button", { name: "Einrichten" })).toBeNull();
    // Auch beim Server mit unattended-upgrades (docker) gibt es „Aufräumen“, unabhängig vom Tipp.
    expect(screen.getAllByRole("button", { name: "Aufräumen" })).toHaveLength(2);
  });

  it("ohne eigenes Einspielen (oder nur für markierte Server) bleibt der Tipp beim Server ohne unattended-upgrades", async () => {
    for (const config of [{ auto_enabled: false }, { auto_enabled: true, auto_tag: "updates" }]) {
      withConfig(config);
      const { unmount } = render(<UpdatesTab canManage />);
      expect(await screen.findByText(/Tipp: Der Server kann Sicherheitsupdates/)).toBeInTheDocument();
      expect(screen.getAllByRole("button", { name: "Einrichten" })).toHaveLength(1);
      unmount();
    }
  });
});


describe("Updates auf dem Server, auf dem Nodvard Deck läuft", () => {
  const DOCKER = { all: ["containerd.io", "docker-ce"], security: ["docker-ce"] };
  const pi = DATA.hosts[0];

  function withPi(status: Partial<NonNullable<typeof pi.status>>, last_run: UpdateRun | null = null): UpdatesOverview {
    return { ...DATA, hosts: [{ ...pi, status: { ...pi.status!, ...status }, last_run }, DATA.hosts[1]] };
  }

  const run = (status: string, summary: string | null = null): UpdateRun => ({
    id: "r9", host_id: "h-pi", host_name: "Raspberry Pi", mode: "security", mode_label: "Sicherheitsupdates", trigger: "manual",
    status, upgraded: 2, summary, output_tail: null, started_at: now, finished_at: status === "running" ? null : now + 60,
  });

  it("deckRestartHint: nur mit Docker-Paketen in dieser Art, und nicht auf einem anderen Server", () => {
    expect(deckRestartHint({ ...pi.status!, docker_packages: DOCKER, deck_host: true }, "all"))
      .toBe(" Dabei sind die Docker-Pakete containerd.io, docker-ce, und hier läuft Nodvard Deck: Es ist danach kurz nicht erreichbar und lädt von selbst neu.");
    expect(deckRestartHint({ ...pi.status!, docker_packages: DOCKER, deck_host: true }, "security"))
      .toBe(" Dabei ist das Docker-Paket docker-ce, und hier läuft Nodvard Deck: Es ist danach kurz nicht erreichbar und lädt von selbst neu.");
    expect(deckRestartHint({ ...pi.status!, docker_packages: DOCKER, deck_host: null }, "all"))
      .toBe(" Dabei sind die Docker-Pakete containerd.io, docker-ce. Läuft hier Nodvard Deck, ist es danach kurz nicht erreichbar und lädt von selbst neu.");
    expect(deckRestartHint({ ...pi.status!, docker_packages: DOCKER, deck_host: false }, "all")).toBe("");
    expect(deckRestartHint({ ...pi.status!, docker_packages: { all: ["containerd.io"], security: [] }, deck_host: true }, "security")).toBe("");
    expect(deckRestartHint({ ...pi.status!, docker_packages: DOCKER, deck_host: true }, "cleanup")).toBe("");
    expect(deckRestartHint(pi.status, "all")).toBe("");
  });

  it("die Rückfrage vor dem Einspielen sagt, dass Nodvard Deck kurz weg ist", async () => {
    const base = mockFetch([]);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.endsWith("/defender/updates")) return new Response(JSON.stringify(withPi({ docker_packages: DOCKER, deck_host: true })), { status: 200 });
      return base(input, init);
    }));
    render(<UpdatesTab canManage />);
    const row = within(await screen.findByTestId("updates-h-pi"));
    fireEvent.click(row.getByRole("button", { name: "Sicherheitsupdates einspielen" }));
    await waitFor(() => expect(confirmDialog).toHaveBeenCalled());
    expect(confirmDialog.mock.calls[0][0]).toContain("Dabei ist das Docker-Paket docker-ce, und hier läuft Nodvard Deck: Es ist danach kurz nicht erreichbar und lädt von selbst neu.");
  });

  it("endet die Aktion durch den Neustart von Nodvard Deck, folgt die Seite dem Lauf und zeigt sein Ergebnis", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      let overview = withPi({});
      const base = mockFetch([]);
      vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        if (url.endsWith("/defender/updates")) return new Response(JSON.stringify(overview), { status: 200 });
        if (url.endsWith("/actions/a1/approve")) return new Response(JSON.stringify({ status: "executing", result: null }), { status: 202 });
        if (url.endsWith("/actions/a1")) {
          // Nach dem Neustart: Der Kern hat die Aktion als unterbrochen beendet, Shield hat den Lauf wieder aufgenommen.
          overview = withPi({}, run("running"));
          return new Response(JSON.stringify({
            id: "a1", status: "failed", result: { error: "Durch Neustart unterbrochen – Ausgang unbekannt, bitte auf dem Server prüfen." },
          }), { status: 200 });
        }
        return base(input, init);
      }));
      render(<UpdatesTab canManage />);
      fireEvent.click(within(await screen.findByTestId("updates-h-pi")).getByRole("button", { name: "Sicherheitsupdates einspielen" }));
      await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
      await waitFor(() => expect(screen.getByText(/Raspberry Pi: Nodvard Deck wurde zwischendurch neu gestartet/)).toBeInTheDocument());
      expect(screen.queryByText(/Durch Neustart unterbrochen/)).not.toBeInTheDocument();
      expect(JSON.parse(window.sessionStorage.getItem(FOLLOW_KEY) ?? "{}")).toHaveProperty("h-pi");

      overview = withPi({}, run("ok", "2 Paket(e) aktualisiert"));
      await act(async () => { await vi.advanceTimersByTimeAsync(4000); });
      await waitFor(() => expect(screen.getByText("Raspberry Pi: 2 Paket(e) aktualisiert")).toBeInTheDocument());
      expect(window.sessionStorage.getItem(FOLLOW_KEY)).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it("nach dem Neuladen der Seite folgt sie dem gemerkten Lauf weiter, ein Fehler steht als Fehler da", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      window.sessionStorage.setItem(FOLLOW_KEY, JSON.stringify({ "h-pi": { host_name: "Raspberry Pi", prev_run: null, since: Date.now() } }));
      let overview = withPi({}, run("running"));
      vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify(overview), { status: 200 })));
      render(<UpdatesTab canManage />);
      await screen.findByTestId("updates-h-pi");
      expect(screen.queryByText(/Raspberry Pi: Fehlgeschlagen/)).not.toBeInTheDocument();

      overview = withPi({}, run("error", "E: Sub-process /usr/bin/dpkg returned an error code (1)"));
      await act(async () => { await vi.advanceTimersByTimeAsync(4000); });
      const alert = await screen.findByText("Raspberry Pi: Fehlgeschlagen: E: Sub-process /usr/bin/dpkg returned an error code (1)");
      expect(alert.closest("[role=alert]")).not.toBeNull();
      expect(window.sessionStorage.getItem(FOLLOW_KEY)).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it("ein gemerkter Lauf, zu dem nach 10 Minuten nichts kam, wird vergessen", async () => {
    window.sessionStorage.setItem(FOLLOW_KEY, JSON.stringify({ "h-pi": { host_name: "Raspberry Pi", prev_run: null, since: Date.now() - 11 * 60 * 1000 } }));
    vi.stubGlobal("fetch", mockFetch([]));
    render(<UpdatesTab canManage />);
    await screen.findByTestId("updates-h-pi");
    await waitFor(() => expect(window.sessionStorage.getItem(FOLLOW_KEY)).toBeNull());
  });

  it("ist Nodvard Deck nicht erreichbar, sagt der Reiter das und versucht es nach kurzer Pause selbst wieder", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      let down = true;
      const calls: Call[] = [];
      const base = mockFetch(calls);
      vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        if (down) throw new TypeError("Failed to fetch");
        return base(input, init);
      }));
      render(<UpdatesTab canManage />);
      expect(await screen.findByTestId("updates-offline")).toHaveTextContent("versucht es in ein paar Sekunden selbst wieder");
      expect(screen.queryByText(/^Fehler:/)).not.toBeInTheDocument();

      await act(async () => { await vi.advanceTimersByTimeAsync(RETRY_MS); });
      expect(screen.getByTestId("updates-offline")).toBeInTheDocument();  // immer noch weg: weiter versuchen
      down = false;
      await act(async () => { await vi.advanceTimersByTimeAsync(RETRY_MS); });
      await screen.findByTestId("updates-h-pi");
      expect(screen.queryByTestId("updates-offline")).not.toBeInTheDocument();
      // Wieder da: kein weiteres Nachfragen ohne Grund.
      const before = calls.length;
      await act(async () => { await vi.advanceTimersByTimeAsync(RETRY_MS * 3); });
      expect(calls.length).toBe(before);
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("Automatische Sicherheitsupdates einrichten", () => {
  function deferred<T>() {
    let resolve!: (value: T) => void;
    const promise = new Promise<T>((r) => { resolve = r; });
    return { promise, resolve };
  }

  /** Server ohne unattended-upgrades und ohne eigenes Einspielen, damit „Einrichten“ da ist; die Freigabe antwortet wie vorgegeben. */
  function stubSetup(calls: Call[], approve: () => Response | Promise<Response>) {
    const base = mockFetch(calls);
    const data = { ...DATA, config: { ...DATA.config, auto_enabled: false } };
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.endsWith("/defender/updates") && (init?.method ?? "GET") === "GET") return new Response(JSON.stringify(data), { status: 200 });
      if (url.endsWith("/actions/a2/approve")) return approve();
      return base(input, init);
    }));
  }

  const checks = (calls: Call[]) => calls.filter((c) => c.method === "POST" && c.url.endsWith("/updates/check"));

  it("lässt das Ergebnis stehen, auch wenn die Folgeprüfung antwortet", async () => {
    const calls: Call[] = [];
    stubSetup(calls, () => new Response(JSON.stringify({ status: "failed", result: { error: "E: unattended-upgrades nicht gefunden" } }), { status: 200 }));
    render(<UpdatesTab canManage />);
    fireEvent.click(await screen.findByRole("button", { name: "Einrichten" }));

    await waitFor(() => expect(checks(calls)).toHaveLength(1));
    expect(checks(calls)[0].body).toEqual({ host_ids: ["h-pi"] });
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)));
    expect(screen.getByRole("alert")).toHaveTextContent("Raspberry Pi: Fehlgeschlagen: E: unattended-upgrades nicht gefunden");
    expect(screen.queryByText(/werden geprüft/)).toBeNull();
  });

  it("zeigt ein gelungenes Einrichten an", async () => {
    stubSetup([], () => new Response(JSON.stringify({ status: "succeeded", result: {} }), { status: 200 }));
    render(<UpdatesTab canManage />);
    fireEvent.click(await screen.findByRole("button", { name: "Einrichten" }));
    await screen.findByText("Raspberry Pi: Erledigt.");
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)));
    expect(screen.getByText("Raspberry Pi: Erledigt.")).toBeInTheDocument();
  });

  it("sperrt den Knopf, solange es läuft, und startet es kein zweites Mal", async () => {
    const approve = deferred<Response>();
    const calls: Call[] = [];
    stubSetup(calls, () => approve.promise);
    render(<UpdatesTab canManage />);
    fireEvent.click(await screen.findByRole("button", { name: "Einrichten" }));

    const running = await screen.findByRole("button", { name: "Richte ein …" });
    expect(running).toBeDisabled();
    expect(screen.getByText("Automatische Sicherheitsupdates werden auf „Raspberry Pi“ eingerichtet. Das kann einige Minuten dauern.")).toBeInTheDocument();
    fireEvent.click(running);
    expect(confirmDialog).toHaveBeenCalledTimes(1);
    expect(calls.filter((c) => c.method === "POST" && c.url.endsWith("/hosts/h-pi/install"))).toHaveLength(1);

    await act(async () => { approve.resolve(new Response(JSON.stringify({ status: "succeeded", result: {} }), { status: 200 })); });
    expect(await screen.findByText("Raspberry Pi: Erledigt.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Einrichten" })).toBeEnabled();
  });
});

describe("Updates, die Ubuntu wegen Phasing zurückhält", () => {
  /** `older`: ein Stand von vor der Phasing-Prüfung, ohne `phasing` und `phased_count`. */
  const ubuntu = (security: number, phased: number | null | "older", phasing: "checked" | "unavailable" = "checked") => ({
    ...DATA,
    hosts: [{
      ...DATA.hosts[0], host_id: "h-ubu", host_name: "ubuntu",
      status: {
        ...DATA.hosts[0].status!, reboot_required: false, reboot_reasons: [], count: 4, security_count: security,
        ...(phased === "older"
          ? { phased_count: undefined, phasing: undefined }
          : { phased_count: phased, phasing, kept_back_count: phasing === "checked" ? 0 : null, held_count: 0,
              installable_count: 4 - (phased ?? 0), installable_security_count: security }),
        packages: [
          { name: "openssl", new_version: "3.0.14", current_version: "3.0.13", repo: "noble-security", security: security > 0 },
          { name: "base-files", new_version: "13ubuntu10.2", current_version: "13ubuntu10.1", repo: "noble-updates", security: false },
          { name: "python3-apt", new_version: "2.7.7ubuntu5", current_version: "2.7.7ubuntu4", repo: "noble-updates", security: false, phased: typeof phased === "number" && phased > 0 },
          { name: "ubuntu-pro-client", new_version: "36", current_version: "35", repo: "noble-updates", security: false, phased: typeof phased === "number" && phased > 0 },
        ],
      },
    }],
  });
  const stub = (data: UpdatesOverview) => vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify(data), { status: 200 })));

  it("nennt die Zahl, erklärt Phasing auf Klick und markiert die Pakete", async () => {
    stub(ubuntu(0, 2));
    render(<UpdatesTab canManage />);
    const row = within(await screen.findByTestId("updates-h-ubu"));
    expect(row.getByText("2 Updates")).toBeInTheDocument();
    const hint = row.getByRole("button", { name: "dazu 2 durch Phasing verzögert" });
    expect(hint).toHaveAttribute("title", expect.stringContaining("schrittweise"));
    expect(row.queryByText(/hält apt das Update zurück/)).not.toBeInTheDocument();

    fireEvent.click(hint);
    expect(hint).toHaveAttribute("aria-expanded", "true");
    expect(row.getByText(/Bis dieser Server an der Reihe ist, hält apt das Update zurück/)).toBeInTheDocument();

    fireEvent.click(row.getByText("4 Pakete anzeigen"));
    expect(row.getAllByText("verzögert")).toHaveLength(2);
  });

  it("neben den Sicherheitsupdates steht, was dazu verzögert ist", async () => {
    stub(ubuntu(1, 2));
    render(<UpdatesTab canManage />);
    const row = within(await screen.findByTestId("updates-h-ubu"));
    expect(row.getByText("1 Sicherheitsupdate")).toBeInTheDocument();
    expect(row.getByRole("button", { name: "dazu 2 durch Phasing verzögert" })).toBeInTheDocument();
  });

  it("geprüft und nichts zurückgehalten (etwa Debian): kein Hinweis", async () => {
    stub(ubuntu(0, 0));
    render(<UpdatesTab canManage />);
    const row = within(await screen.findByTestId("updates-h-ubu"));
    expect(row.getByText("4 Updates")).toBeInTheDocument();
    expect(row.queryByText(/Phasing/)).not.toBeInTheDocument();
  });

  it("ein älterer Stand ohne Phasing-Prüfung sagt das, statt 0 anzunehmen", async () => {
    stub(ubuntu(0, "older"));
    render(<UpdatesTab canManage />);
    const row = within(await screen.findByTestId("updates-h-ubu"));
    const note = row.getByRole("button", { name: "Phasing noch nicht geprüft" });
    expect(note).toHaveAttribute("title", expect.stringContaining("„Prüfen“"));
    fireEvent.click(note);
    expect(row.getByText(/zeigt erst die nächste Prüfung/)).toBeInTheDocument();
  });

  it("scheiterte die Phasing-Prüfung, steht das da statt 0", async () => {
    stub(ubuntu(0, null, "unavailable"));
    render(<UpdatesTab canManage />);
    const row = within(await screen.findByTestId("updates-h-ubu"));
    const note = row.getByRole("button", { name: "Phasing-Prüfung nicht verfügbar" });
    expect(note).toHaveAttribute("title", expect.stringContaining("nicht durchrechnen"));
    expect(row.queryByText(/durch Phasing verzögert/)).not.toBeInTheDocument();
  });

  it("ein älterer Stand bekommt den Phasing-Hinweis mit der nächsten Prüfung", async () => {
    let current = ubuntu(0, "older");
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (init?.method === "POST" && String(input).endsWith("/updates/check")) {
        current = ubuntu(0, 2);
        return new Response(JSON.stringify({ hosts: 1 }), { status: 200 });
      }
      return new Response(JSON.stringify(current), { status: 200 });
    }));
    render(<UpdatesTab canManage />);
    const row = within(await screen.findByTestId("updates-h-ubu"));
    expect(row.getByRole("button", { name: "Phasing noch nicht geprüft" })).toBeInTheDocument();
    fireEvent.click(row.getByRole("button", { name: "ubuntu prüfen" }));
    expect(await row.findByRole("button", { name: "dazu 2 durch Phasing verzögert" })).toBeInTheDocument();
    expect(row.queryByText("Phasing noch nicht geprüft")).not.toBeInTheDocument();
  });

  it("während der Prüfung steht kein „noch nicht geprüft“ daneben", async () => {
    const data = ubuntu(0, "older");
    data.hosts[0] = { ...data.hosts[0], checking: true };
    stub(data);
    render(<UpdatesTab canManage />);
    const row = within(await screen.findByTestId("updates-h-ubu"));
    expect(row.getByText("prüft …")).toBeInTheDocument();
    expect(row.queryByText(/Phasing/)).not.toBeInTheDocument();
  });

  it("ohne Updates oder ohne apt kein Phasing-Hinweis, auch bei älteren Ständen", async () => {
    const data = ubuntu(0, "older");
    data.hosts = [
      { ...data.hosts[0], host_id: "h-leer", host_name: "leer", status: { ...data.hosts[0].status!, count: 0, packages: [] } },
      { ...data.hosts[0], host_id: "h-dnf", host_name: "fedora", status: { ...data.hosts[0].status!, manager: "dnf" } },
    ];
    stub(data);
    render(<UpdatesTab canManage />);
    await screen.findByTestId("updates-h-leer");
    expect(screen.queryByText(/Phasing/)).not.toBeInTheDocument();
  });

  it("während Prüfen oder Einspielen kein „davon“ neben dem Abzeichen", async () => {
    const data = ubuntu(0, 2);
    data.hosts[0] = { ...data.hosts[0], checking: true };
    stub(data);
    render(<UpdatesTab canManage />);
    const row = within(await screen.findByTestId("updates-h-ubu"));
    expect(row.getByText("prüft …")).toBeInTheDocument();
    expect(row.queryByText(/durch Phasing verzögert/)).not.toBeInTheDocument();
  });

  it("hält Ubuntu alle Updates zurück, gibt es kein „Alle einspielen“ und kein gelbes Abzeichen", async () => {
    stub(ubuntu(0, 4));
    render(<UpdatesTab canManage />);
    const row = within(await screen.findByTestId("updates-h-ubu"));
    expect(row.getByText("4 verzögert").className).not.toContain("amber");
    expect(row.getByRole("button", { name: "durch Phasing verzögert" })).toBeInTheDocument();
    expect(row.queryByRole("button", { name: "Alle einspielen" })).not.toBeInTheDocument();
  });

  it("„Alle einspielen“ sagt vorher, dass diese Updates noch nicht kommen", async () => {
    stub(ubuntu(0, 2));
    confirmDialog.mockResolvedValue(false);
    render(<UpdatesTab canManage />);
    const row = within(await screen.findByTestId("updates-h-ubu"));
    fireEvent.click(row.getByRole("button", { name: "Alle einspielen" }));
    await waitFor(() => expect(confirmDialog).toHaveBeenCalled());
    const question = String(confirmDialog.mock.calls[0][0]);
    expect(question).toContain("Alle 2 Updates auf „ubuntu“");
    expect(question).toContain("Nicht dabei: 2 Pakete, die Ubuntu wegen Phasing noch zurückhält.");
  });
});

describe("Updates, die „Alle einspielen“ nicht einspielt: zurückgehalten und gesperrt", () => {
  type P = { name: string; security?: boolean; phased?: boolean; kept_back?: boolean; held?: boolean };
  /** Ein Stand wie vom Server: die Zählung je Grund aus den Paketen. */
  const state = (pkgs: P[], extra: object = {}) => {
    const packages = pkgs.map((p) => ({ new_version: "2", current_version: "1", repo: "stable", security: false, phased: false, kept_back: false, held: false, ...p }));
    const ok = (p: (typeof packages)[number]) => !p.phased && !p.kept_back && !p.held;
    return {
      ...DATA.hosts[0].status!, reboot_required: false, reboot_reasons: [], packages, count: packages.length, phasing: "checked" as const,
      security_count: packages.filter((p) => p.security).length, phased_count: packages.filter((p) => p.phased).length,
      kept_back_count: packages.filter((p) => p.kept_back).length, held_count: packages.filter((p) => p.held).length,
      installable_count: packages.filter(ok).length, installable_security_count: packages.filter((p) => p.security && ok(p)).length,
      ...extra,
    };
  };
  const overview = (...rows: { id: string; st: ReturnType<typeof state>; full_upgrade?: boolean }[]): UpdatesOverview => ({
    ...DATA,
    summary: {
      ...DATA.summary,
      packages: rows.reduce((n, r) => n + r.st.count, 0), security: rows.reduce((n, r) => n + r.st.security_count, 0),
      installable: rows.reduce((n, r) => n + r.st.installable_count + (r.full_upgrade ? r.st.kept_back_count : 0), 0),
      installable_security: rows.reduce((n, r) => n + r.st.installable_security_count, 0),
      not_installable: {
        phased: rows.reduce((n, r) => n + r.st.phased_count, 0), held: rows.reduce((n, r) => n + r.st.held_count, 0),
        kept_back: rows.reduce((n, r) => n + (r.full_upgrade ? 0 : r.st.kept_back_count), 0),
      },
      not_installable_security: {
        phased: rows.reduce((n, r) => n + r.st.packages.filter((p) => p.security && p.phased).length, 0),
        kept_back: rows.reduce((n, r) => n + r.st.packages.filter((p) => p.security && p.kept_back).length, 0),
        held: rows.reduce((n, r) => n + r.st.packages.filter((p) => p.security && p.held).length, 0),
      },
    },
    hosts: rows.map((r) => ({ ...DATA.hosts[0], host_id: r.id, host_name: r.id, status: r.st, full_upgrade: r.full_upgrade, last_run: null })),
  });
  const stub = (data: UpdatesOverview) => vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify(data), { status: 200 })));
  const camera = [{ name: "libcamera-ipa", kept_back: true }, { name: "librpicam-app1", kept_back: true }, { name: "rpicam-apps-core", kept_back: true }];

  it("alle zurückgehalten (wie beim Pi des Nutzers): ehrliches Abzeichen, kein „Alle einspielen“, Hinweis auf full-upgrade", async () => {
    stub(overview({ id: "pi", st: state(camera) }));
    render(<UpdatesTab canManage />);
    const row = within(await screen.findByTestId("updates-pi"));
    const chip = row.getByText("3 zurückgehalten");
    expect(chip.className).not.toContain("amber");
    expect(row.queryByRole("button", { name: "Alle einspielen" })).not.toBeInTheDocument();
    expect(row.queryByRole("button", { name: "Sicherheitsupdates einspielen" })).not.toBeInTheDocument();
    const note = row.getByRole("button", { name: "braucht full-upgrade" });
    expect(note).toHaveAttribute("title", expect.stringContaining("sudo apt full-upgrade"));
    fireEvent.click(note);
    expect(row.getByText(/Was dort unter „REMOVED“ \(deutsch „ENTFERNT“\) steht, wird entfernt/)).toBeInTheDocument();
    fireEvent.click(row.getByText("3 Pakete anzeigen"));
    expect(row.getAllByText("zurückgehalten")).toHaveLength(3);
    expect(screen.getByText("davon 3 zurückgehalten")).toBeInTheDocument();
  });

  it("gemischt: zählt nur Einspielbares und sagt in der Rückfrage, was stehen bleibt", async () => {
    stub(overview({ id: "pi", st: state([{ name: "base-files" }, { name: "tzdata" }, ...camera, { name: "openssh-server", held: true }]) }));
    confirmDialog.mockResolvedValue(false);
    render(<UpdatesTab canManage />);
    const row = within(await screen.findByTestId("updates-pi"));
    expect(row.getByText("2 Updates")).toBeInTheDocument();
    expect(row.getByRole("button", { name: "dazu 3 zurückgehalten, braucht full-upgrade" })).toBeInTheDocument();
    expect(row.getByRole("button", { name: "dazu 1 gesperrt" })).toBeInTheDocument();
    fireEvent.click(row.getByRole("button", { name: "Alle einspielen" }));
    await waitFor(() => expect(confirmDialog).toHaveBeenCalled());
    const question = String(confirmDialog.mock.calls[0][0]);
    expect(question).toContain("Alle 2 Updates auf „pi“");
    expect(question).toContain("Nicht dabei: 3 zurückgehaltene Pakete, die „apt full-upgrade“ auf dem Server brauchen; 1 gesperrtes Paket.");
  });

  it("nur gesperrt: sagt, wie man die Sperre aufhebt", async () => {
    stub(overview({ id: "pi", st: state([{ name: "openssh-server", held: true }]) }));
    render(<UpdatesTab canManage />);
    const row = within(await screen.findByTestId("updates-pi"));
    expect(row.getByText("1 gesperrt")).toBeInTheDocument();
    expect(row.getByRole("button", { name: "mit apt-mark hold gesperrt" })).toHaveAttribute("title", expect.stringContaining("apt-mark unhold"));
    expect(row.queryByRole("button", { name: "Alle einspielen" })).not.toBeInTheDocument();
  });

  it("ein zurückgehaltenes Sicherheitsupdate bleibt sichtbar, bekommt aber keinen Knopf, der Pakete entfernen könnte", async () => {
    stub(overview({ id: "pi", st: state([{ name: "openssl", security: true, kept_back: true }]) }));
    render(<UpdatesTab canManage />);
    const row = within(await screen.findByTestId("updates-pi"));
    expect(row.getByText("1 zurückgehalten").className).toContain("amber");
    expect(row.getByRole("button", { name: "davon 1 Sicherheit, braucht full-upgrade" })).toBeInTheDocument();
    expect(row.queryByRole("button", { name: "Sicherheitsupdates einspielen" })).not.toBeInTheDocument();
    expect(screen.getAllByText("davon 1 zurückgehalten")).toHaveLength(2); // bei „Offene Updates“ und „Sicherheitsupdates“
  });

  it("„Sicherheitsupdates einspielen“ nennt nur, was kommt, und was stehen bleibt", async () => {
    stub(overview({ id: "pi", st: state([{ name: "openssl", security: true }, { name: "openssh-server", security: true, held: true }]) }));
    confirmDialog.mockResolvedValue(false);
    render(<UpdatesTab canManage />);
    const row = within(await screen.findByTestId("updates-pi"));
    expect(row.getByText("1 Sicherheitsupdate")).toBeInTheDocument();
    fireEvent.click(row.getByRole("button", { name: "Sicherheitsupdates einspielen" }));
    await waitFor(() => expect(confirmDialog).toHaveBeenCalled());
    expect(String(confirmDialog.mock.calls[0][0])).toContain("1 Sicherheitsupdate auf „pi“ jetzt einspielen? Ein weiteres ist nicht einspielbar (1 gesperrt) und bleibt stehen.");
  });

  it("ein verzögertes Sicherheitsupdate nennt die Rückfrage als verzögert, nicht als zurückgehalten", async () => {
    stub(overview({ id: "pi", st: state([{ name: "openssl", security: true }, { name: "libc6", security: true, phased: true }]) }));
    confirmDialog.mockResolvedValue(false);
    render(<UpdatesTab canManage />);
    const row = within(await screen.findByTestId("updates-pi"));
    fireEvent.click(row.getByRole("button", { name: "Sicherheitsupdates einspielen" }));
    await waitFor(() => expect(confirmDialog).toHaveBeenCalled());
    expect(String(confirmDialog.mock.calls[0][0])).toContain("Ein weiteres ist nicht einspielbar (1 durch Phasing verzögert) und bleibt stehen.");
    expect(screen.getAllByText("davon 1 durch Phasing verzögert")).toHaveLength(2);
  });

  it("nur Phasing: die Kopfzahl sagt „verzögert“, nicht „zurückgehalten“", async () => {
    stub(overview({ id: "ubu", st: state([{ name: "python3-apt", phased: true }, { name: "tzdata", phased: true }]) }));
    render(<UpdatesTab canManage />);
    const row = within(await screen.findByTestId("updates-ubu"));
    expect(row.getByText("2 verzögert")).toBeInTheDocument();
    expect(screen.getByText("davon 2 durch Phasing verzögert")).toBeInTheDocument();
    expect(screen.queryByText(/zurückgehalten/)).not.toBeInTheDocument();
  });

  it("mehrere Gründe und nichts einspielbar: „nicht einspielbar“, die Gründe einzeln", async () => {
    stub(overview({ id: "pi", st: state([{ name: "tzdata", phased: true }, camera[0], { name: "openssh-server", held: true }]) }));
    render(<UpdatesTab canManage />);
    const row = within(await screen.findByTestId("updates-pi"));
    expect(row.getByText("3 nicht einspielbar").className).not.toContain("amber");
    expect(row.getByRole("button", { name: "1 durch Phasing verzögert" })).toBeInTheDocument();
    expect(row.getByRole("button", { name: "1 zurückgehalten, braucht full-upgrade" })).toBeInTheDocument();
    expect(row.getByRole("button", { name: "1 gesperrt" })).toBeInTheDocument();
    expect(screen.getByText("davon 1 durch Phasing verzögert, 1 zurückgehalten, 1 gesperrt")).toBeInTheDocument();
  });

  it("auf Proxmox mit dist-upgrade kommen zurückgehaltene mit „Alle einspielen“ mit", async () => {
    stub(overview({ id: "pve", st: state(camera), full_upgrade: true }));
    confirmDialog.mockResolvedValue(false);
    render(<UpdatesTab canManage />);
    const row = within(await screen.findByTestId("updates-pve"));
    expect(row.getByText("3 Updates")).toBeInTheDocument();
    expect(row.queryByText(/full-upgrade/)).not.toBeInTheDocument();
    fireEvent.click(row.getByRole("button", { name: "Alle einspielen" }));
    await waitFor(() => expect(confirmDialog).toHaveBeenCalled());
    expect(String(confirmDialog.mock.calls[0][0])).not.toContain("Nicht dabei");
  });

  it("auf Proxmox mit dist-upgrade bleibt ein zurückgehaltenes Sicherheitsupdate ein Sicherheitsupdate", async () => {
    stub(overview({ id: "pve", st: state([{ name: "openssl", security: true, kept_back: true }, { name: "curl" }]), full_upgrade: true }));
    render(<UpdatesTab canManage />);
    const row = within(await screen.findByTestId("updates-pve"));
    expect(row.getByText("1 Sicherheitsupdate")).toBeInTheDocument();
    expect(row.getByRole("button", { name: "Alle einspielen" })).toBeInTheDocument();
    // „install --only-upgrade“ nimmt es nicht mit, nur dist-upgrade über „Alle einspielen“.
    expect(row.queryByRole("button", { name: "Sicherheitsupdates einspielen" })).not.toBeInTheDocument();
  });

  it("ein Stand aus 0.12.0 (Phasing bekannt, Einteilung noch nicht) zählt die verzögerten nicht mit", async () => {
    const { installable_count: _i, installable_security_count: _s, kept_back_count: _k, held_count: _h, ...older } =
      state([{ name: "base-files" }, { name: "tzdata" }, { name: "python3-apt", phased: true }]);
    stub({ ...DATA, hosts: [{ ...DATA.hosts[0], host_id: "pi", host_name: "pi", status: older, last_run: null }] });
    render(<UpdatesTab canManage />);
    const row = within(await screen.findByTestId("updates-pi"));
    expect(row.getByText("2 Updates")).toBeInTheDocument();
    expect(row.getByRole("button", { name: "dazu 1 durch Phasing verzögert" })).toBeInTheDocument();
  });

  it.each([
    ["phased", { phased: true }, false],
    ["held", { held: true }, false],
    ["kept_back", { kept_back: true }, false],
    ["mehrere Merkmale", { phased: true, held: true, kept_back: true }, true],
  ])("alter Stand ohne installable_security_count: %s", async (_reason, flags, runnable) => {
    const { installable_count: _i, installable_security_count: _s, ...older } = state([
      { name: "libssl3", security: true, ...flags },
      { name: "tzdata", phased: true },
      ...(runnable ? [{ name: "openssl", security: true }] : []),
    ]);
    stub({ ...DATA, hosts: [{ ...DATA.hosts[0], host_id: "pi", host_name: "pi", status: older, last_run: null }] });
    confirmDialog.mockResolvedValue(false);
    render(<UpdatesTab canManage />);
    const row = within(await screen.findByTestId("updates-pi"));
    const button = row.queryByRole("button", { name: "Sicherheitsupdates einspielen" });
    if (runnable) {
      expect(button).toBeInTheDocument();
      fireEvent.click(button!);
      await waitFor(() => expect(confirmDialog).toHaveBeenCalled());
      expect(String(confirmDialog.mock.calls[0][0])).toContain("1 Sicherheitsupdate auf");
    } else {
      expect(button).not.toBeInTheDocument();
    }
  });

  it("ist unbekannt, was apt zurückhält, gibt es keinen gezielten Sicherheitslauf, das Sicherheitsupdate bleibt sichtbar", async () => {
    const st = state([{ name: "openssl", security: true }, { name: "curl" }], { phasing: "unavailable", phased_count: null, kept_back_count: null });
    const data = overview({ id: "pi", st });
    // So liefert es der Server: kein gezielter Lauf, also nicht einspielbar, Grund „nicht prüfbar“.
    stub({ ...data, summary: { ...data.summary, installable_security: 0, not_installable_security: { phased: 0, kept_back: 0, held: 0, unknown: 1 } } });
    render(<UpdatesTab canManage />);
    const row = within(await screen.findByTestId("updates-pi"));
    expect(row.getByText("1 Sicherheitsupdate")).toBeInTheDocument();
    expect(row.queryByRole("button", { name: "Sicherheitsupdates einspielen" })).not.toBeInTheDocument();
    expect(row.getByRole("button", { name: "Alle einspielen" })).toBeInTheDocument();
    expect(row.getByRole("button", { name: "Phasing-Prüfung nicht verfügbar" })).toHaveAttribute("title", expect.stringContaining("„Sicherheitsupdates einspielen“ gibt es so lange nicht"));
    expect(screen.queryByRole("button", { name: "Alle Sicherheitsupdates vorschlagen (1)" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Alle Updates vorschlagen (1)" })).toBeInTheDocument();
    expect(screen.getByText("davon 1 nicht prüfbar")).toBeInTheDocument();
  });

  it("liefert der Server die Gründe zur Kopfzahl nicht mit, steht dort nur die Summe", async () => {
    const data = overview({ id: "pi", st: state(camera) });
    const { not_installable: _n, not_installable_security: _ns, ...summary } = data.summary;
    stub({ ...data, summary });
    render(<UpdatesTab canManage />);
    await screen.findByTestId("updates-pi");
    expect(screen.getByText("davon 3 nicht einspielbar")).toBeInTheDocument();
  });

  it("der Sammel-Vorschlag zählt Server mit nur Zurückgehaltenem nicht mit", async () => {
    stub(overview({ id: "pi", st: state(camera) }, { id: "web", st: state([{ name: "curl" }]) }));
    render(<UpdatesTab canManage />);
    expect(await screen.findByRole("button", { name: "Alle Updates vorschlagen (1)" })).toBeInTheDocument();
  });

  it("ein Fehler bei der Prüfung lässt den alten Stand mit seinen Gründen stehen", async () => {
    stub(overview({ id: "pi", st: state(camera, { error: "Zeitüberschreitung. Die Prüfung erneut starten." }) }));
    render(<UpdatesTab canManage />);
    const row = within(await screen.findByTestId("updates-pi"));
    expect(row.getByText("Prüfung fehlgeschlagen")).toBeInTheDocument();
    expect(row.getByRole("button", { name: "braucht full-upgrade" })).toBeInTheDocument();
    expect(row.getByRole("button", { name: "3 Pakete anzeigen" })).toBeInTheDocument();
    expect(row.getByText(/Zeitüberschreitung/)).toBeInTheDocument();
  });

  it("scheitern die Probeläufe, zählt alles außer dem Gesperrten als einspielbar und sagt, dass Phasing unbekannt ist", async () => {
    const st = state([{ name: "base-files" }, { name: "openssh-server", held: true }], {
      phasing: "unavailable", phased_count: null, kept_back_count: null,
    });
    stub(overview({ id: "pi", st }));
    render(<UpdatesTab canManage />);
    const row = within(await screen.findByTestId("updates-pi"));
    expect(row.getByText("1 Update")).toBeInTheDocument();
    expect(row.getByRole("button", { name: "dazu 1 gesperrt" })).toBeInTheDocument();
    expect(row.getByRole("button", { name: "Phasing-Prüfung nicht verfügbar" })).toBeInTheDocument();
  });
});

it("390 px: Paketnamen und Versionen stehen in Karten", async () => {
  vi.stubGlobal("fetch", mockFetch([]));
  render(<UpdatesTab canManage />);
  const row = within(await screen.findByTestId("updates-h-pi"));
  fireEvent.click(row.getByText("3 Pakete anzeigen"));
  await cardTable(row.getByRole("table"), ["installiert", "neu"], "min-[900px]");
}, 30000);
