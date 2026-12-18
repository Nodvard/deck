import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi, type Mock } from "vitest";

import { ContainerWatch } from "./ContainerWatch";
import { SocPage } from "./SocPage";

/** Stolperstellen: Ladefehler sind keine leere Liste, Großaktionen fragen nach, Fehler mit Grund. */

const OVERVIEW = {
  hosts: [
    { host_id: "h1", host_name: "pi", host_status: "up", reachable: true, clamav_installed: true, lynis_installed: true, last_scan: null, last_audit: null, scanning: false, auditing: false },
    { host_id: "h2", host_name: "docker", host_status: "up", reachable: true, clamav_installed: true, lynis_installed: true, last_scan: null, last_audit: null, scanning: false, auditing: false },
  ],
  summary: { hosts: 2, protected: 2, open_threats: 0, quarantined: 0, neutralized_total: 0, findings_30d: 0, avg_hardening: null, score: 80 },
  config: { auto_quarantine: true, realtime_enabled: true, watch_interval_min: 10, quick_scan_cron: "0 2 * * *", deep_scan_cron: "30 3 * * 0", audit_cron: "0 1 * * *" },
};

type Call = { url: string; method: string };

/** `broken`: Teilpfade, die mit einem Serverfehler antworten, bis `heal()` aufgerufen wird. */
function mockFetch(calls: Call[], broken: string[] = []) {
  const failing = new Set(broken);
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input.toString();
    const method = init?.method ?? "GET";
    calls.push({ url, method });
    const json = (data: unknown, status = 200) => new Response(JSON.stringify(data), { status });
    for (const part of failing) {
      if (url.includes(part) && method === "GET") return json({ detail: "Datenbank gerade gesperrt." }, 500);
    }
    if (url.includes("/defender/overview")) return json(OVERVIEW);
    if (url.endsWith("/defender/updates")) return json({ hosts: [], runs: [], summary: { hosts: 2, checked: 2, up_to_date: 2, packages: 0, security: 0, reboot: 0 } });
    if (url.endsWith("/defender/guard")) return json({ hosts: [], summary: { failed_24h: 0, banned: 0, open_events: 0, fail2ban_running: 2, hosts: 2 } });
    if (url.includes("/defender/findings-page") && method === "GET") return json({ items: [], total: 0, next_cursor: null });
    if (url.includes("/defender/scans") && method === "GET") return json([]);
    if (url.includes("/defender/audits") && method === "GET") return json([]);
    if (url.includes("/defender/scans") && method === "POST") return json({ scans: ["s1", "s2"] });
    if (url.includes("/defender/audits") && method === "POST") return json({ audits: [], skipped: [] });
    throw new Error(`Unerwarteter Fetch: ${method} ${url}`);
  });
  return Object.assign(fetchMock, { heal: () => failing.clear() });
}

let confirmDialog: Mock<(message: string) => Promise<boolean>>;
beforeEach(() => {
  confirmDialog = vi.fn<(message: string) => Promise<boolean>>().mockResolvedValue(true);
  window.__nodvardDeck = {
    React: undefined as never, ReactDOM: undefined as never, ReactJsxRuntime: undefined as never,
    getAccessToken: () => "tok", confirmDialog, promptDialog: vi.fn(), hasPermission: vi.fn().mockReturnValue(true),
  };
});

function openTab(tab: string) {
  window.history.replaceState(null, "", `/ext/shield/soc?tab=${tab}`);
}

describe("Ladefehler sind keine Entwarnung", () => {
  it("Quarantäne: sagt den Grund statt „Keine Funde“ und lädt auf Wunsch neu", async () => {
    openTab("quarantine");
    const emptyText = /^Keine offenen Funde und keine Dateien in Quarantäne/;
    const calls: Call[] = [];
    const fetchMock = mockFetch(calls, ["/defender/findings-page"]);
    vi.stubGlobal("fetch", fetchMock);
    render(<SocPage />);
    const alert = await screen.findByTestId("load-error");
    expect(alert).toHaveTextContent("Die Liste der Funde ließ sich gerade nicht laden: Datenbank gerade gesperrt.");
    expect(alert).toHaveTextContent("Das heißt nicht, dass alles in Ordnung ist.");
    expect(screen.queryByText(emptyText)).not.toBeInTheDocument();

    fetchMock.heal();
    fireEvent.click(within(alert).getByRole("button", { name: "Erneut versuchen" }));
    expect(await screen.findByText(emptyText)).toBeInTheDocument();
    expect(screen.getByLabelText("Filter")).toBeInTheDocument();
    expect(screen.queryByTestId("load-error")).toBeNull();
  });

  it("Härtung: kein „Noch kein Härtungs-Audit“, wenn die Ergebnisse nicht ladbar sind", async () => {
    openTab("hardening");
    const fetchMock = mockFetch([], ["/defender/audits"]);
    vi.stubGlobal("fetch", fetchMock);
    render(<SocPage />);
    expect(await screen.findByTestId("load-error")).toHaveTextContent("Die Liste der Härtungs-Audits ließ sich gerade nicht laden");
    expect(screen.queryByText("Noch kein Härtungs-Audit")).toBeNull();
    fetchMock.heal();
    fireEvent.click(screen.getByRole("button", { name: "Erneut versuchen" }));
    expect(await screen.findByText("Noch kein Härtungs-Audit")).toBeInTheDocument();
  });

  it("Scans: kein „Noch keine Scans“, wenn der Verlauf nicht ladbar ist", async () => {
    openTab("scans");
    vi.stubGlobal("fetch", mockFetch([], ["/defender/scans"]));
    render(<SocPage />);
    expect(await screen.findByTestId("load-error")).toHaveTextContent("Der Verlauf ließ sich gerade nicht laden");
    expect(screen.queryByText("Noch keine Scans.")).toBeNull();
  });
});

describe("Pentest-Systeme", () => {
  it("lädt nach einer Werkzeug-Ausnahme alle geöffneten Fundseiten des Servers neu", async () => {
    window.history.replaceState(null, "", "/ext/shield/soc?tab=quarantine&host=h1");
    let changed = false;
    const queries: URLSearchParams[] = [];
    const posts: unknown[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(input.toString(), window.location.origin);
      const json = (body: unknown) => new Response(JSON.stringify(body));
      if (url.pathname.endsWith("/findings/pentest-folders")) {
        posts.push(JSON.parse(init?.body as string));
        changed = true;
        return json({ changed: 1 });
      }
      if (url.pathname.endsWith("/overview")) return json({ ...OVERVIEW, hosts: [
        { ...OVERVIEW.hosts[0], os_id: "kali", pentest_system: true, pentest_tools_excluded: changed },
        OVERVIEW.hosts[1],
      ] });
      if (url.pathname.endsWith("/findings-page")) {
        queries.push(url.searchParams);
        const older = url.searchParams.get("cursor") === "older";
        return json({
          items: [{ id: older ? "f2" : "f1", host_id: "h1", host_name: "pi", path: older ? "/tmp/b" : "/tmp/a",
            signature: `${older ? "Älter" : "Aktuell"}${changed ? " neu" : ""}`, status: "detected", detected_at: 1 }],
          total: 2, next_cursor: older ? null : "older", revision: changed ? "2" : "1",
        });
      }
      return json({ hosts: [], runs: [], summary: {} });
    }));
    render(<SocPage />);
    await screen.findByText("Aktuell");
    fireEvent.click(await screen.findByRole("button", { name: "Ältere anzeigen" }));
    await screen.findByText("Älter");
    fireEvent.click(screen.getByRole("button", { name: "Werkzeug-Ordner dieses Systems ausnehmen" }));
    await screen.findByText("Älter neu");
    expect(screen.getByText("Aktuell neu")).toBeInTheDocument();
    expect(screen.getByText("2 von 2 angezeigt")).toBeInTheDocument();
    expect(await screen.findByRole("button", { name: "Werkzeug-Ordner wieder prüfen" })).toBeInTheDocument();
    expect(posts).toEqual([{ host_id: "h1", os_id: "kali", enabled: true }]);
    expect(queries.map((query) => query.get("offset"))).toEqual(["0", "1", "0", "1"]);
    expect(queries.every((query) => query.get("host") === "h1" && query.get("active") === "true")).toBe(true);
  });

  it("löst die Wächter-Bindung erst nach Bestätigung und bietet danach das Einschalten an", async () => {
    openTab("quarantine");
    const changedAt = "2026-10-16T07:00:00+00:00";
    const resets: unknown[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = input.toString();
      const json = (body: unknown) => new Response(JSON.stringify(body));
      if (init?.method === "POST") {
        expect(url).toMatch(/\/defender\/realtime\/h2\/reset-binding$/);
        resets.push(JSON.parse(init.body as string));
        return json({ ok: true });
      }
      if (url.includes("/defender/overview")) return json({ ...OVERVIEW, hosts: [
        OVERVIEW.hosts[0],
        {
          ...OVERVIEW.hosts[1], realtime_configured: true, realtime_requested: resets.length === 0,
          realtime_reset: resets.length ? null : { changed_at: changedAt },
        },
      ] });
      if (url.includes("/defender/findings")) return json([]);
      return json({ hosts: [], runs: [], summary: {} });
    }));
    render(<SocPage />);

    const reset = await screen.findByRole("button", { name: "Wächter-Bindung lösen" });
    confirmDialog.mockResolvedValueOnce(false);
    await act(async () => { fireEvent.click(reset); });
    expect(resets).toEqual([]);
    expect(confirmDialog.mock.calls[0][0]).toContain("außer Betrieb");

    fireEvent.click(reset);
    expect(await screen.findByRole("button", { name: "Echtzeit einschalten" })).toBeEnabled();
    expect(resets).toEqual([{ confirm_stopped: true, changed_at: changedAt }]);
  });

  it("stellt den Wächter des Servers auf Intervall, bevor er Werkzeug-Ausnahmen ändern kann", async () => {
    openTab("quarantine");
    const requests: { url: string; body: unknown }[] = [];
    let realtime = true;
    let requested = true;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = input.toString();
      const json = (body: unknown) => new Response(JSON.stringify(body));
      if (init?.method === "POST") {
        requests.push({ url, body: init.body ? JSON.parse(init.body as string) : null });
        if (url.endsWith("/defender/realtime/h2")) {
          requested = JSON.parse(init.body as string).enable;
          return json({ action_id: "switch", status: "proposed" });
        }
        if (url.endsWith("/actions/switch/approve")) {
          realtime = requested;
          return json({ status: "succeeded" });
        }
        if (url.endsWith("/defender/findings/pentest-folders")) return json({ changed: 0 });
        throw new Error(`Unerwarteter Aufruf: ${url}`);
      }
      if (url.includes("/defender/overview")) return json({ ...OVERVIEW, hosts: [
        OVERVIEW.hosts[0],
        { ...OVERVIEW.hosts[1], os_id: "kali", pentest_system: true, realtime_requested: realtime },
      ] });
      if (url.includes("/defender/findings")) return json([]);
      return json({ hosts: [], runs: [], summary: {} });
    }));
    render(<SocPage />);

    const interval = await screen.findByRole("button", { name: "Auf Intervall umstellen" });
    expect(interval.closest("section")).toHaveTextContent("docker");
    const excludeLabel = "Werkzeug-Ordner dieses Systems ausnehmen";
    expect(screen.queryByRole("button", { name: excludeLabel })).toBeNull();
    confirmDialog.mockResolvedValueOnce(false);
    await act(async () => { fireEvent.click(interval); });
    expect(requests).toEqual([]);

    fireEvent.click(interval);
    fireEvent.click(await screen.findByRole("button", { name: excludeLabel }));
    await waitFor(() => expect(requests).toEqual([
      { url: expect.stringMatching(/\/defender\/realtime\/h2$/), body: { enable: false } },
      { url: expect.stringMatching(/\/actions\/switch\/approve$/), body: null },
      { url: expect.stringMatching(/\/defender\/findings\/pentest-folders$/), body: { host_id: "h2", os_id: "kali", enabled: true } },
    ]));

    const enable = screen.getByRole("button", { name: "Echtzeit einschalten" });
    await waitFor(() => expect(enable).toBeEnabled());
    fireEvent.click(enable);
    expect(await screen.findByRole("button", { name: "Auf Intervall umstellen" })).toBeInTheDocument();
    expect(requests.slice(3)).toEqual([
      { url: expect.stringMatching(/\/defender\/realtime\/h2$/), body: { enable: true } },
      { url: expect.stringMatching(/\/actions\/switch\/approve$/), body: null },
    ]);
  });

  it.each([false, true])("filtert Pentest-Karten nach Server auch bei aktiver Ausnahme %s", async (excluded) => {
    window.history.replaceState(null, "", "/ext/shield/soc?tab=quarantine&host=h1");
    const requests: unknown[] = [];
    const overview = { ...OVERVIEW, hosts: [
      { ...OVERVIEW.hosts[0], os_id: "debian", pentest_system: false },
      { ...OVERVIEW.hosts[1], os_id: "kali", pentest_system: !excluded, pentest_tools_excluded: excluded },
    ] };
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = input.toString();
      if (url.includes("/defender/findings/pentest-folders") && init?.method === "POST") {
        requests.push(JSON.parse(init.body as string));
        return new Response(JSON.stringify({ changed: 0 }), { status: 200 });
      }
      const data = url.includes("/defender/overview") ? overview
        : url.includes("/defender/findings") ? [] : { hosts: [], runs: [], summary: {} };
      return new Response(JSON.stringify(data), { status: 200 });
    }));
    render(<SocPage />);

    await screen.findByText(/^Keine offenen Funde und keine Dateien in Quarantäne/);
    expect(screen.getByTestId("host-filter")).toHaveTextContent("Ansicht für pi");
    const label = excluded ? "Werkzeug-Ordner wieder prüfen" : "Werkzeug-Ordner dieses Systems ausnehmen";
    expect(screen.queryByRole("button", { name: label })).toBeNull();
    expect(screen.queryByText("Pentest-System erkannt")).toBeNull();
    expect(screen.queryByText("Werkzeug-Ausnahmen gespeichert")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Alle Server anzeigen" }));
    const button = await screen.findByRole("button", { name: label });
    expect(button.closest("section")).toHaveTextContent("docker");
    fireEvent.click(button);
    await waitFor(() => expect(requests).toEqual([{ host_id: "h2", os_id: "kali", enabled: !excluded }]));
    expect(confirmDialog).toHaveBeenCalledWith(expect.stringContaining("docker"), expect.anything());
  });

  it.each([false, true])("wartet vor dem Ausnehmen auf die Antwort %s", async (confirmed) => {
    openTab("quarantine");
    const calls: Call[] = [];
    let answer!: (confirmed: boolean) => void;
    confirmDialog.mockReturnValueOnce(new Promise<boolean>((resolve) => { answer = resolve; }));
    const pentest = { ...OVERVIEW, hosts: [{ ...OVERVIEW.hosts[0], os_id: "kali", pentest_system: true, pentest_tools_excluded: false }] };
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = input.toString();
      const method = init?.method ?? "GET";
      calls.push({ url, method });
      const data = url.includes("/defender/overview") ? pentest
        : url.includes("/defender/findings/pentest-folders") ? { changed: 300 }
          : url.includes("/defender/findings") ? [] : { hosts: [], runs: [], summary: {} };
      return new Response(JSON.stringify(data), { status: 200 });
    }));
    render(<SocPage />);

    expect(await screen.findByText("Dieser Server ist ein Pentest-System. Die Funde unter /usr/share stammen meist aus mitgelieferten Werkzeugen.")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Werkzeug-Ordner dieses Systems ausnehmen" }));
    await waitFor(() => expect(confirmDialog).toHaveBeenCalledWith(expect.stringContaining("nur für diesen Server"), expect.anything()));
    const posts = () => calls.filter((call) => call.method === "POST" && call.url.includes("pentest-folders"));
    expect(posts()).toHaveLength(0);

    await act(async () => { answer(confirmed); });
    expect(posts()).toHaveLength(confirmed ? 1 : 0);
  });

  it("zeigt den Knopf auf einem normalen Server nicht", async () => {
    openTab("quarantine");
    vi.stubGlobal("fetch", mockFetch([]));
    render(<SocPage />);
    await screen.findByText(/^Keine offenen Funde und keine Dateien in Quarantäne/);
    expect(screen.queryByRole("button", { name: "Werkzeug-Ordner dieses Systems ausnehmen" })).toBeNull();
  });

  it.each(["debian", undefined])("lässt gespeicherte Ausnahmen auch ohne Funde bei System %s zurücknehmen", async (osId) => {
    openTab("quarantine");
    const requests: unknown[] = [];
    const overview = { ...OVERVIEW, hosts: [{ ...OVERVIEW.hosts[0], os_id: osId, pentest_system: false, pentest_tools_excluded: true }] };
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = input.toString();
      if (url.includes("/defender/findings/pentest-folders") && init?.method === "POST") {
        requests.push(JSON.parse(init.body as string));
        return new Response(JSON.stringify({ changed: 0 }), { status: 200 });
      }
      const data = url.includes("/defender/overview") ? overview
        : url.includes("/defender/findings") ? [] : { hosts: [], runs: [], summary: {} };
      return new Response(JSON.stringify(data), { status: 200 });
    }));
    render(<SocPage />);

    expect(await screen.findByText("Werkzeug-Ausnahmen gespeichert")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Werkzeug-Ordner wieder prüfen" }));
    await waitFor(() => expect(requests).toEqual([{ host_id: "h1", os_id: osId ?? "", enabled: false }]));
    expect(confirmDialog).toHaveBeenCalledWith(expect.stringContaining("wieder prüfen"), expect.anything());
    expect(screen.queryByText("Pentest-System erkannt")).toBeNull();
  });
});

describe("Tiefenscan und Audit auf allen Servern fragen nach", () => {
  it("Tiefenscan: Rückfrage nennt die Zahl der Server, Abbrechen startet nichts", async () => {
    openTab("overview");
    const calls: Call[] = [];
    vi.stubGlobal("fetch", mockFetch(calls));
    render(<SocPage />);
    await screen.findByText("Geschützte Server");
    confirmDialog.mockResolvedValueOnce(false);
    fireEvent.click(screen.getByRole("button", { name: /Tiefenscan/ }));
    await waitFor(() => expect(confirmDialog).toHaveBeenCalledTimes(1));
    expect(confirmDialog.mock.calls[0][0]).toContain("Tiefenscan auf allen 2 Servern starten?");
    expect(calls.some((c) => c.method === "POST")).toBe(false);

    fireEvent.click(screen.getByRole("button", { name: /Tiefenscan/ }));
    await waitFor(() => expect(calls.some((c) => c.url.includes("/defender/scans") && c.method === "POST")).toBe(true));
  });

  it("Härtungs-Audit: erst nach der Rückfrage", async () => {
    openTab("overview");
    const calls: Call[] = [];
    vi.stubGlobal("fetch", mockFetch(calls));
    render(<SocPage />);
    await screen.findByText("Geschützte Server");
    fireEvent.click(screen.getByRole("button", { name: /Härtungs-Audit/ }));
    await waitFor(() => expect(calls.some((c) => c.url.includes("/defender/audits") && c.method === "POST")).toBe(true));
    expect(confirmDialog.mock.calls[0][0]).toContain("Härtungs-Audit auf allen 2 Servern starten?");
  });
});

describe("Container-Wache: Fehler mit Grund", () => {
  const INCIDENT = {
    id: "inc-1", host_name: "docker", target: "nginx", message: "Container CRASH", created_at: 1750000000, status: "open",
    status_label: "Offen", status_changed_at: null, ai_summary: null, action_id: null, is_crash: true,
  };

  it("zeigt den Grund vom Server statt „HTTP 500“ und meldet einen gescheiterten Statuswechsel", async () => {
    let historyBroken = true;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";
      const json = (data: unknown, status = 200) => new Response(JSON.stringify(data), { status });
      if (url.includes("/ext/shield/history")) {
        return historyBroken ? json({ detail: "Verlauf gerade nicht lesbar." }, 500) : json({ items: [INCIDENT], total: 1, hosts: ["docker"] });
      }
      if (url.endsWith("/ext/shield/stats")) return json({ by_status: { open: 1 }, pending_batch: 0, watched_hosts: 1, ai_healthy: true, ai_message: "ok" });
      if (url.endsWith("/incidents/inc-1/resolve") && method === "POST") return json({ detail: "Dafür fehlt dir das Recht." }, 403);
      throw new Error(`Unerwarteter Fetch: ${method} ${url}`);
    }));
    const { unmount } = render(<ContainerWatch />);
    expect(await screen.findByText("Fehler: Verlauf gerade nicht lesbar.")).toBeInTheDocument();
    expect(screen.queryByText(/HTTP 500/)).toBeNull();
    unmount();

    historyBroken = false;
    render(<ContainerWatch />);
    const row = await screen.findByTestId("incident-inc-1");
    fireEvent.click(within(row).getByRole("button", { name: "Erledigt" }));
    expect(await screen.findByText("Status ließ sich nicht ändern: Dafür fehlt dir das Recht.")).toBeInTheDocument();
  });
});
