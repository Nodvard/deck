import { cardTable } from "../../../../frontend/src/test/mobileLayout";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";

beforeEach(() => {
  window.history.replaceState(null, "", "/ext/shield/soc");
  window.__nodvardDeck = {
    React: undefined as never, ReactDOM: undefined as never, ReactJsxRuntime: undefined as never,
    getAccessToken: () => "tok", confirmDialog: vi.fn(), promptDialog: vi.fn(), hasPermission: () => true,
  };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const url = input.toString();
    const json = (data: unknown) => new Response(JSON.stringify(data), { status: 200 });
    if (url.endsWith("/defender/checks")) return json({ hosts: [{
      host_id: "h1", host_name: "Server", external_enabled: true, running: false,
      cve: { status: "ok", checked_at: 1, counts: { high: 1, critical: 0 }, error: null,
        findings: [{ package: "openssl", installed_version: "3.0.1", cve: "CVE-2026-1234", severity: "high", fixed_version: "3.0.2" }] },
      external: null,
    }] });
    if (url.endsWith("/defender/overview")) return json({
      hosts: [{
        host_id: "h1", host_name: "Server", host_status: "up", reachable: true, rpm_ostree: true,
        clamav_installed: false, lynis_installed: false, last_scan: null, last_audit: null,
        scanning: false, auditing: false,
      }],
      summary: { hosts: 1, protected: 0, open_threats: 0, quarantined: 0, neutralized_total: 0, findings_30d: 0, avg_hardening: 0, score: 0 },
      config: {},
    });
    if (url.endsWith("/defender/guard")) return json({
      hosts: [{
        host_id: "h1", host_name: "Server", host_status: "up", checking: false, open_events: 0,
        view: {
          is_root: true, ssh_log_found: true, failed_24h: 0, attacker_count: 0, banned_count: 0,
          fail2ban: "running", jails: { sshd: { banned: [] } }, attackers: [], logins: [], ports: [],
          files_watched: 0, files_pending: [], checked_at: 1, ssh_findings: [],
        },
      }],
      summary: { hosts: 1, failed_24h: 0, attackers: 0, banned: 0, open_events: 0, fail2ban_running: 1, new_ports: 0, files_pending: 0 },
      config: { enabled: true, file_watch: true },
    });
    if (url.endsWith("/defender/updates")) return json({
      hosts: [{
        host_id: "h1", host_name: "Server", host_status: "up", checking: false, busy: null, last_run: null,
        status: {
          manager: "apt", count: 1, security_count: 1, reboot_required: false, reboot_reasons: [],
          kernel: null, latest_kernel: null, uptime_s: 3600, unattended: true,
          refresh_error: null, error: null, checked_at: 1,
          packages: [{ name: "openssl", current_version: "3.0.13", new_version: "3.0.14", security: true }],
        },
      }],
      runs: [], summary: { hosts: 1, checked: 1, up_to_date: 0, packages: 1, security: 1, reboot: 0, errors: 0 },
      config: { check_enabled: false, auto_enabled: false },
    });
    if (url.endsWith("/hosts/h1/credentials")) return json([
      { id: "key-1", kind: "ssh_key", username: "deck", port: 22, is_default: true },
    ]);
    if (url.includes("/hosts/h1/ssh-hardening?")) return json({
      has_key: true, authorized: true, hardened: false, managed: false, root: false, warning: null,
    });
    if (url.endsWith("/hosts/h1/fail2ban")) return json({
      bantime: 600, findtime: 900, maxretry: 5, ignoreip: ["192.0.2.1"], deck_address: "192.0.2.1",
      jails: ["sshd"], available_jails: ["sshd"],
    });
    if (/\/defender\/(findings|scans|events)(\?|$)/.test(url)) return json([]);
    throw new Error(`Unerwarteter Fetch: ${url}`);
  }));
});

async function renderBundle() {
  const bundlePath = "../dist/index.js";
  const { SocPage }: typeof import("./SocPage") = await import(bundlePath);
  render(<SocPage />);
}

it.each(["de", "en"] as const)("erklärt im Bundle ungeprüfte Funde nach der Ordnerausnahme auf %s", async (language) => {
  window.__nodvardDeck.locale = language;
  vi.mocked(window.__nodvardDeck.confirmDialog).mockResolvedValue(true);
  vi.mocked(window.__nodvardDeck.promptDialog).mockImplementation(async (_message, value) => value ?? null);
  const base = fetch;
  const json = (data: unknown) => new Response(JSON.stringify(data), { status: 200 });
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = input.toString();
    if (url.endsWith("/findings/exclude-folder")) return json({ ok: true, closed: 0, unchecked: 3 });
    if (url.includes("/defender/findings")) return json([{
      id: "unchecked", host_id: "h1", host_name: "Server", status: "detected", signature: "Test.Signature",
      path: "/usr/share/adaptixc2/extenders/stub.x64.bin", detected_at: 1, note: null,
    }]);
    return base(input, init);
  }));
  window.history.replaceState(null, "", "/ext/shield/soc?tab=quarantine");
  await renderBundle();
  fireEvent.click(await screen.findByRole("button", { name: "Ordner ausnehmen" }));
  const notice = await screen.findByText(language === "de" ? /0 Funde geschlossen/ : /0 findings closed/);
  expect(notice).toHaveTextContent(language === "de" ? "3 Funde unter diesem Ordner sind ungeprüft" : "3 findings under this folder are unchecked");
  expect(notice).toHaveTextContent(language === "de" ? "vollständiger Scan" : "complete scan");
});

it("übersetzt im geöffneten Bundle die Zeitlimit-Hilfe beim Profil-Sprachwechsel", async () => {
  const base = fetch;
  const help = "Der Rest ist ungeprüft. Trage große Ordner unter „Ausgenommene Ordner“ ein oder erhöhe „Zeitlimit für den Tiefenscan“ auf bis zu 168 Stunden und starte den Tiefenscan erneut.";
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (input.toString().includes("/defender/scans?")) {
      return new Response(JSON.stringify([{
        id: "scan", host_id: "h1", host_name: "Server", kind: "deep", status: "error", trigger: "manual",
        paths: ["/srv"], started_at: 1, finished_at: 2, infected: 0, error: help,
      }]), { status: 200 });
    }
    return base(input, init);
  }));
  window.history.replaceState(null, "", "/ext/shield/soc?tab=scans");
  await renderBundle();
  expect(await screen.findByText(help)).toBeInTheDocument();
  act(() => {
    window.__nodvardDeck.locale = "en";
    window.dispatchEvent(new Event("nodvard-deck:locale"));
  });
  expect(await screen.findByText(/Deep scan time limit.*168 hours/)).toBeInTheDocument();
});

it.each(["ignore", "exclude-folder", "reopen-folder"] as const)("lädt im Bundle nach alter Aktion (%s) nur den aktuell gewählten Server", async (action) => {
  vi.mocked(window.__nodvardDeck!.promptDialog).mockImplementation(async (_message, value) => value ?? null);
  const base = fetch;
  const json = (data: unknown) => new Response(JSON.stringify(data), { status: 200 });
  let finishA!: (response: Response) => void;
  let finishB!: (response: Response) => void;
  let confirmB!: (ok: boolean) => void;
  const pendingA = new Promise<Response>((resolve) => { finishA = resolve; });
  const pendingB = new Promise<Response>((resolve) => { finishB = resolve; });
  const confirmationB = new Promise<boolean>((resolve) => { confirmB = resolve; });
  const confirmDialog = vi.mocked(window.__nodvardDeck!.confirmDialog).mockResolvedValue(true);
  const queries: string[] = [];
  const started: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(input.toString(), window.location.origin);
    if (url.pathname.endsWith("/defender/overview")) {
      const overview = await (await base(input, init)).json();
      return json({ ...overview, hosts: [overview.hosts[0], { ...overview.hosts[0], host_id: "h2", host_name: "Server B" }] });
    }
    if (url.pathname.endsWith("/defender/findings-page")) {
      const host = url.searchParams.get("host")!;
      queries.push(host);
      const items = Array.from({ length: action === "exclude-folder" ? 10 : 1 }, (_, i) => ({
        id: `${host}-${i}`, host_id: host, host_name: host === "h1" ? "Server" : "Server B",
        path: `/usr/share/sploits/bin/${i}.zip`, signature: "Test", status: action === "reopen-folder" ? "ignored" : "detected",
        quarantine_path: null, detected_at: 1, status_changed_at: null,
        note: action === "reopen-folder" ? "Der Ordner /usr/share/sploits/bin ist auf allen Servern von den Scans ausgenommen." : null,
      }));
      return json({ items, total: items.length, next_cursor: null });
    }
    if (init?.method === "POST" && url.pathname.endsWith(`/${action}`)) {
      const host = action === "ignore" ? url.pathname.includes("/h1-0/") ? "h1" : "h2"
        : (JSON.parse(init.body as string) as { host_id: string }).host_id;
      started.push(host);
      return host === "h1" ? pendingA : pendingB;
    }
    return base(input, init);
  }));
  window.history.replaceState(null, "", "/ext/shield/soc?tab=quarantine&host=h1");
  await renderBundle();
  if (action === "reopen-folder") fireEvent.change(await screen.findByLabelText("Filter"), { target: { value: "all" } });
  const buttonName = action === "ignore" ? "Ignorieren" : action === "exclude-folder"
    ? "Diesen Ordner ausnehmen" : "Alle Funde dieses Ordners wieder beachten";
  fireEvent.click(await screen.findByRole("button", { name: buttonName }));
  await waitFor(() => expect(started).toEqual(["h1"]));

  act(() => {
    window.history.pushState(null, "", "/ext/shield/soc?tab=quarantine&host=h2");
    window.dispatchEvent(new PopStateEvent("popstate"));
  });
  await screen.findByTestId("finding-text-h2-0");
  const switchedAt = queries.length;
  confirmDialog.mockImplementationOnce(() => confirmationB);
  fireEvent.click(screen.getByRole("button", { name: buttonName }));
  // Abschluss auf A und Start auf B halten die Zahl laufender Aktionen konstant.
  await act(async () => {
    confirmB(true);
    finishA(json({ ok: true, closed: 10, reopened: 1 }));
    await new Promise((resolve) => setTimeout(resolve, 0));
  });

  expect(started).toEqual(["h1", "h2"]);
  expect.soft(queries.slice(switchedAt)).toContain("h2");
  expect.soft(queries.slice(switchedAt)).not.toContain("h1");
  expect.soft(screen.queryByTestId("finding-text-h1-0")).toBeNull();
  expect.soft(screen.queryByTestId("finding-text-h2-0")).toBeInTheDocument();
  expect(within(screen.getByTestId("host-filter")).getByText("Server B")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: action === "ignore" ? "Ignoriere …" : buttonName })).toBeDisabled();
  await act(async () => { finishB(json({ ok: true, closed: 10, reopened: 1 })); });
});

it("zeigt im Bundle bei ?host=__proto__ eine numerische Bedrohungszahl", async () => {
  window.history.replaceState(null, "", "/ext/shield/soc?host=__proto__");
  const base = fetch;
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const response = await base(input, init);
    if (!input.toString().endsWith("/defender/overview")) return response;
    return new Response(JSON.stringify({ ...await response.json(), open_findings_by_host: {} }), { status: 200 });
  }));
  await renderBundle();
  const threats = await screen.findByRole("button", { name: /Offene Bedrohungen/ });
  expect(within(threats).getByText("0")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Alle Server anzeigen" }));
  expect(await screen.findByTestId("host-h1")).toBeInTheDocument();
});

it("lädt im Bundle weitere Funde für den ausgewählten Server", async () => {
  window.history.replaceState(null, "", "/ext/shield/soc?host=h1&tab=quarantine");
  const fallback = fetch;
  const calls: URLSearchParams[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(input.toString(), window.location.origin);
    if (url.pathname.endsWith("/defender/findings-page")) {
      calls.push(url.searchParams);
      const position = url.searchParams.has("cursor") ? 1 : 0;
      const items = [{
        id: `fund-${position}`, host_id: "h1", host_name: "Server", path: `/tmp/${position}`, signature: "Test.Signature",
        status: "detected", detected_at: 1, status_changed_at: null, note: null,
      }];
      return new Response(JSON.stringify({ items, total: 2, next_cursor: position === 0 ? "nach-fund-0" : null }), { status: 200 });
    }
    return fallback(input, init);
  }));
  await renderBundle();
  expect(await screen.findByText("1 von 2 angezeigt")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Ältere anzeigen" }));
  expect(await screen.findByTestId("finding-text-fund-1")).toBeInTheDocument();
  expect(screen.getByTestId("finding-text-fund-0")).toBeInTheDocument();
  expect(calls.map((query) => query.get("cursor"))).toEqual([null, "nach-fund-0"]);
  expect(calls.every((query) => query.get("host") === "h1")).toBe(true);
  expect(calls.every((query) => query.get("limit") === "200")).toBe(true);
  expect(screen.queryByRole("button", { name: "Ältere anzeigen" })).toBeNull();
});

it("zeigt im Bundle die manuelle Installation auf rpm-ostree ohne Installationsknöpfe", async () => {
  await renderBundle();
  const host = within(await screen.findByTestId("host-h1"));
  expect(host.getByText("unveränderliches System (rpm-ostree): Installation von Hand, dann Neustart")).toBeInTheDocument();
  expect(host.getByText("rpm-ostree install clamav clamav-update lynis fail2ban")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "ClamAV installieren" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Lynis installieren" })).toBeNull();
});

it("zeigt die CVE-Karte im Bundle und verlinkt die Updates des Servers", async () => {
  await renderBundle();
  const checks = within(await screen.findByTestId("checks-h1"));
  expect(checks.getByText("CVE-2026-1234")).toBeInTheDocument();
  expect(checks.getByText("1 hoch")).toBeInTheDocument();
  expect(checks.getByRole("link", { name: "Updates ansehen" })).toHaveAttribute("href", "/ext/shield/soc?tab=updates&host=h1");
});

it("zeigt nach der CVE-Karte die Paketliste mit beschrifteten Versionen", async () => {
  await renderBundle();
  const checks = within(await screen.findByTestId("checks-h1"));
  expect(checks.getByText("CVE-2026-1234")).toBeInTheDocument();
  expect(checks.getByRole("link", { name: "Updates ansehen" })).toHaveAttribute("href", "/ext/shield/soc?tab=updates&host=h1");
  fireEvent.click(screen.getByRole("tab", { name: /Updates/ }));
  const host = within(await screen.findByTestId("updates-h1"));
  fireEvent.click(host.getByRole("button", { name: "1 Paket anzeigen" }));
  const row = within(host.getByText("openssl").closest("tr")!);
  expect(row.getByText("3.0.13")).toHaveAttribute("data-label", "installiert");
  expect(row.getByText("3.0.14")).toHaveAttribute("data-label", "neu");
  expect(row.getByText("Sicherheit")).toBeInTheDocument();
});

it("zeigt im Bundle SSH-Härtung und Fail2ban-Einstellungen des Servers", async () => {
  await renderBundle();
  const label = await screen.findByText("Handlungsbedarf");
  expect(label).not.toHaveAttribute("style");
  expect(label).toHaveAttribute("data-deck-style");
  fireEvent.click(screen.getByRole("tab", { name: /Einbruchschutz/ }));
  const host = within(await screen.findByTestId("guard-h1"));
  await waitFor(() => expect(host.getByRole("button", { name: "SSH härten" })).toBeEnabled());
  fireEvent.click(host.getByRole("button", { name: "Fail2ban-Einstellungen" }));
  expect(await host.findByLabelText("Sperrdauer (Sekunden)")).toHaveValue(600);
  expect(host.getByRole("checkbox", { name: "sshd (Pflicht)" })).toBeChecked();
  expect(host.getByRole("button", { name: "Einstellungen übernehmen" })).toBeInTheDocument();
  expect(host.getByRole("button", { name: "SSH härten" })).toBeEnabled();
});

it("zeigt im Bundle nach einer fehlgeschlagenen Update-Prüfung einen unbekannten Stand", async () => {
  const base = fetch;
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (!input.toString().endsWith("/defender/updates")) return base(input, init);
    return new Response(JSON.stringify({
      hosts: [{
        host_id: "h1", host_name: "Server", host_status: "up", checking: false, busy: null, last_run: null,
        status: {
          manager: "apt", count: 0, security_count: 0, packages: [], reboot_required: false, reboot_reasons: [],
          error: "Die Paketverwaltung ist gesperrt. Später erneut prüfen.", checked_at: null,
        },
      }],
      runs: [], config: {},
      summary: { hosts: 1, checked: 0, up_to_date: 0, packages: 0, security: 0, reboot: 0, errors: 1 },
    }), { status: 200 });
  }));
  await renderBundle();
  const side = within(await screen.findByTestId("side-summary"));
  expect(await side.findByText(/Update-Prüfung fehlgeschlagen/)).toBeInTheDocument();
  fireEvent.click(screen.getByRole("tab", { name: /Updates/ }));
  const host = within(await screen.findByTestId("updates-h1"));
  expect(host.getByText("Prüfung fehlgeschlagen")).toBeInTheDocument();
  expect(host.getByText("Die Paketverwaltung ist gesperrt. Später erneut prüfen.")).toBeInTheDocument();
  expect(screen.getAllByText("unbekannt")).toHaveLength(3);
  expect(host.queryByRole("button", { name: "Alle einspielen" })).not.toBeInTheDocument();
});

it("nennt im Bundle normale Updates neben fehlgeschlagenen Prüfungen", async () => {
  const base = fetch;
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (!input.toString().endsWith("/defender/updates")) return base(input, init);
    return new Response(JSON.stringify({
      hosts: [], runs: [], summary: { hosts: 2, checked: 1, up_to_date: 0, packages: 3, security: 0, reboot: 0, errors: 1 },
    }), { status: 200 });
  }));
  await renderBundle();
  const side = within(await screen.findByTestId("side-summary"));
  expect(await side.findByText("3 Updates offen. 1 Update-Prüfung fehlgeschlagen. Unter „Updates“ den Grund prüfen und erneut versuchen.")).toBeInTheDocument();
});

it("zeigt im Bundle Paketnamen und Versionen als Karten", async () => {
  await renderBundle();
  fireEvent.click(await screen.findByRole("tab", { name: /Updates/ }));
  const host = within(await screen.findByTestId("updates-h1"));
  fireEvent.click(host.getByRole("button", { name: "1 Paket anzeigen" }));
  const table = host.getByRole("table");
  await cardTable(table, ["installiert", "neu"], "min-[900px]");
  const row = within(within(table).getByText("openssl").closest("tr")!);
  expect(row.getByText("3.0.13")).toHaveAttribute("data-label", "installiert");
  expect(row.getByText("3.0.14")).toHaveAttribute("data-label", "neu");
  expect(row.getByText("Sicherheit")).toBeInTheDocument();
}, 30000);

it("öffnet im Bundle den Wochenbericht ohne aktuelle Serverdaten abzurufen", async () => {
  window.history.replaceState(null, "", "/ext/shield/soc?tab=reports");
  const fetch = vi.fn(async (input: RequestInfo | URL) => {
    expect(input.toString()).toMatch(/\/reports$/);
    return new Response(JSON.stringify({ items: [], total: 0 }), { status: 200 });
  });
  vi.stubGlobal("fetch", fetch);
  await renderBundle();
  expect(screen.getByRole("tab", { name: "Wochenbericht" })).toHaveAttribute("aria-selected", "true");
  expect(await screen.findByText("Noch kein Wochenbericht")).toBeInTheDocument();
  expect(fetch).toHaveBeenCalledTimes(1);
});
