import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { HostFilter } from "./api";
import { SocPage } from "./SocPage";
import { WeeklyReports } from "./WeeklyReports";

const FIRST = 1793602800;
const SECOND = FIRST - 7 * 86400;
const SUMMARY = { updates: 3, security_updates: 1, new_findings: 1, resolved_findings: 1, unknown_update_hosts: 1, unknown_security_update_hosts: 1 };
const metadata = (id = "w1", created_at = FIRST) => ({ id, created_at, period_start: created_at - 7 * 86400, period_end: created_at, host_count: 2, summary: SUMMARY });
const REPORT = {
  ...metadata(), certificates_note: "Zertifikate stammen aus der letzten Außenprüfung des jeweiligen Servers.",
  hosts: [
    {
      host_id: "pi", host_name: "Raspberry Pi", updates: { open: 3, security: 1, checked_at: FIRST - 60, error: null },
      scan: { status: "infected", infected: 1, files_scanned: 1200, started_at: FIRST - 120, finished_at: FIRST - 60 },
      fail2ban: { status: "running", banned: 2, checked_at: FIRST - 60, error: null }, lynis: { hardening_index: 78, created_at: FIRST - 300 },
      cve: { status: "ok", checked_at: FIRST - 50, high: 2, critical: 1, findings: 3, error: null },
      external: { status: "warning", checked_at: FIRST - 40, open_ports: [22, 443], new_ports: [443], warnings: ["Zertifikat läuft bald ab."], error: null, ports_complete: true },
      findings: { new: [{ id: "f1", path: "/tmp/test.txt", signature: "Test.Signatur", status: "detected" }], resolved: [{ id: "f2", path: "/tmp/alt.txt", signature: "Alt.Signatur", status: "deleted" }] },
      certificates: null,
    },
    { host_id: "empty", host_name: "Ohne Messwerte", updates: null, scan: null, fail2ban: null, lynis: null, findings: { new: [], resolved: [] }, certificates: null },
  ],
};

const json = (data: unknown, status = 200) => new Response(JSON.stringify(data), { status });
function fetchReports() {
  return vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    expect(init?.method ?? "GET").toBe("GET");
    const url = input.toString();
    if (url.endsWith("/reports")) return json({ items: [metadata(), metadata("w2", SECOND)], total: 2 });
    if (url.endsWith("/reports/w1")) return json(REPORT);
    if (url.endsWith("/reports/w2")) return json({ ...REPORT, ...metadata("w2", SECOND), hosts: [{ ...REPORT.hosts[0], host_name: "Alter Servername" }] });
    throw new Error(`Unerwarteter Abruf: ${url}`);
  });
}

beforeEach(() => {
  window.history.replaceState(null, "", "/ext/shield/soc?tab=reports");
  window.__nodvardDeck = {
    React: undefined as never, ReactDOM: undefined as never, ReactJsxRuntime: undefined as never,
    getAccessToken: () => "tok", confirmDialog: vi.fn(), promptDialog: vi.fn(), hasPermission: vi.fn().mockReturnValue(true),
  };
  vi.stubGlobal("fetch", fetchReports());
});

describe("Wochenberichte", () => {
  it("nennt im Wochenbericht die Gesamtzahl einschließlich ausgelassener CVE-Funde", async () => {
    const fallback = fetchReports();
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (input.toString().endsWith("/reports/w1")) return json({ ...REPORT, hosts: [{
        ...REPORT.hosts[0], cve: { ...REPORT.hosts[0].cve, findings: 501, critical: 201, high: 0 },
      }] });
      return fallback(input, init);
    }));
    render(<WeeklyReports />);
    const host = within(await screen.findByTestId("report-host-pi"));
    expect(host.getByText("501 Funde insgesamt, davon 201 kritisch und 0 hoch")).toBeInTheDocument();
  });

  it("nennt CVEs ohne Korrektur auch nach einer unvollständigen Prüfung", async () => {
    const fallback = fetchReports();
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (input.toString().endsWith("/reports/w1")) return json({ ...REPORT, hosts: [{
        ...REPORT.hosts[0], cve: {
          ...REPORT.hosts[0].cve, status: "error", findings: null, critical: null, high: null,
          unrated: { no_fix: 2, unimportant: 0, undetermined: 0 },
        },
      }] });
      return fallback(input, init);
    }));
    render(<WeeklyReports />);
    const host = within(await screen.findByTestId("report-host-pi"));
    expect(host.getByText("Prüfung fehlgeschlagen")).toBeInTheDocument();
    expect(host.getByText(/2 Lücken ohne verfügbare Korrektur/)).toBeInTheDocument();
  });

  it("zeigt CVEs ohne Korrektur oder Bewertung getrennt von der Fundliste", async () => {
    const fallback = fetchReports();
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (input.toString().endsWith("/reports/w1")) return json({ ...REPORT, hosts: [{
        ...REPORT.hosts[0], cve: {
          ...REPORT.hosts[0].cve, findings: 0, critical: 0, high: 0,
          unrated: { no_fix: 2, unimportant: 1, undetermined: 3, foreign: 4 },
        },
      }] });
      return fallback(input, init);
    }));
    render(<WeeklyReports />);
    const host = within(await screen.findByTestId("report-host-pi"));
    expect(host.getByText("0 Funde insgesamt, davon 0 kritisch und 0 hoch")).toBeInTheDocument();
    expect(host.queryByText("5 Funde, davon 0 kritisch und 0 hoch")).toBeNull();
    expect(host.getByText(/2 Lücken ohne verfügbare Korrektur.*1 von Debian als unbedeutend.*3 Lücken noch nicht bewertet/)).toBeInTheDocument();
    expect(host.getByText(/4 Lücken bei Paketen, die nicht aus Debian stammen/)).toBeInTheDocument();
  });

  it("zeigt bei einer unvollständigen Außenprüfung bestätigte offene Ports", async () => {
    const fallback = fetchReports();
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (input.toString().endsWith("/reports/w1")) return json({ ...REPORT, hosts: [{
        ...REPORT.hosts[0], external: { ...REPORT.hosts[0].external, status: "unavailable", ports_complete: false, error: "Die Außenprüfung war unvollständig." },
      }] });
      return fallback(input, init);
    }));
    render(<WeeklyReports />);
    const host = within(await screen.findByTestId("report-host-pi"));
    expect(host.getByText("Prüfung unvollständig")).toBeInTheDocument();
    expect(host.getByText(/Bestätigte offene Ports: 22, 443/)).toBeInTheDocument();
    expect(host.getByText("Die Außenprüfung war unvollständig.")).toBeInTheDocument();
  });

  it("zeigt einen vollständigen Portscan ohne offene Ports trotz TLS-Fehler", async () => {
    const fallback = fetchReports();
    const certificateError = "dienst.example:443: Das Zertifikat konnte nicht gelesen werden. Der Dienst ist nicht erreichbar oder unterstützt kein passendes TLS.";
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (input.toString().endsWith("/reports/w1")) return json({ ...REPORT, hosts: [{
        ...REPORT.hosts[0],
        external: { status: "unavailable", checked_at: FIRST, open_ports: [], new_ports: [], warnings: [certificateError],
          ports_complete: true, error: "Die Außenprüfung war unvollständig. Prüfe die Serveradresse, Firewall und bekannten Dienste." },
      }] });
      return fallback(input, init);
    }));
    render(<WeeklyReports />);
    const host = within(await screen.findByTestId("report-host-pi"));
    expect(host.getByText("0 offene Ports")).toBeInTheDocument();
    expect(host.getByText("Prüfung unvollständig")).toBeInTheDocument();
    expect(host.getByText(certificateError)).toBeInTheDocument();
    expect(host.queryByText("Anzahl offener Ports unbekannt")).toBeNull();
  });

  it.each([{ warnings: [] }, { warnings: ["dienst.example:443: Der Dienst erlaubt veraltete Verschlüsselung: TLS 1.0."] }])(
    "kennzeichnet die Außenprüfung mit Warnungen auch ohne ablaufende Zertifikate ($warnings)", async ({ warnings }) => {
      const fallback = fetchReports();
      vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        if (input.toString().endsWith("/reports/w1")) return json({ ...REPORT, hosts: [{
          ...REPORT.hosts[0], external: { ...REPORT.hosts[0].external, warnings }, expiring_certificates: [],
        }] });
        return fallback(input, init);
      }));
      render(<WeeklyReports />);
      const host = within(await screen.findByTestId("report-host-pi"));
      expect(host.getByText("Prüfung mit Warnungen")).toBeInTheDocument();
      expect(host.getByText("2 offene Ports, davon 1 neu")).toBeInTheDocument();
      expect(host.getByText("Keine in den nächsten 30 Tagen")).toBeInTheDocument();
      for (const warning of warnings) expect(host.getByText(warning)).toBeInTheDocument();
    },
  );

  it.each([
    ["error", "error", "Prüfung fehlgeschlagen", "Prüfung fehlgeschlagen"],
    ["unsupported", "unavailable", "Nicht unterstützt", "Prüfung unvollständig"],
  ])("zeigt bei CVE=%s und Außenprüfung=%s keine gemessenen Nullwerte", async (cveStatus, externalStatus, cveText, externalText) => {
    const fallback = fetchReports();
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (input.toString().endsWith("/reports/w1")) return json({ ...REPORT, hosts: [{
        ...REPORT.hosts[0],
        cve: { status: cveStatus, checked_at: FIRST, high: 0, critical: 0, findings: 0, error: "Abgebrochen" },
        external: { status: externalStatus, checked_at: FIRST, open_ports: [], new_ports: [], warnings: [], error: null },
      }] });
      return fallback(input, init);
    }));
    render(<WeeklyReports />);
    const host = within(await screen.findByTestId("report-host-pi"));
    const cve = within(host.getByText("CVE-Abgleich").parentElement!);
    const external = within(host.getByText("Außenprüfung").parentElement!);
    expect(cve.getByText(cveText)).toBeInTheDocument();
    expect(external.getByText(externalText)).toBeInTheDocument();
    expect(external.getByText("Anzahl offener Ports unbekannt")).toBeInTheDocument();
    expect(cve.getByText("Abgebrochen")).toBeInTheDocument();
    expect(cve.queryByText(/0 Funde insgesamt/)).toBeNull();
    expect(external.queryByText("0 offene Ports")).toBeNull();
  });

  it.each([
    { ports: [45001], complete: false },
    { ports: [], complete: false },
    { ports: [], complete: undefined },
  ])("zeigt bei einem Port-Teilscan keine Gesamtzahl ($ports, $complete)", async ({ ports, complete }) => {
    const fallback = fetchReports();
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (input.toString().endsWith("/reports/w1")) return json({ ...REPORT, hosts: [{
        ...REPORT.hosts[0],
        external: { status: "warning", checked_at: FIRST, open_ports: ports, new_ports: [], warnings: [], error: null, ports_complete: complete },
      }] });
      return fallback(input, init);
    }));
    render(<WeeklyReports />);
    const host = within(await screen.findByTestId("report-host-pi"));
    expect(host.getByText("Prüfung unvollständig")).toBeInTheDocument();
    expect(host.getByText("Anzahl offener Ports unbekannt")).toBeInTheDocument();
    if (ports.length) expect(host.getByText("Bestätigte offene Ports: 45001")).toBeInTheDocument();
    expect(host.queryByText(/^\d+ offene Ports/)).toBeNull();
  });

  it("verarbeitet unbekannte Messwerte aus fehlgeschlagenen Prüfungen", async () => {
    const fallback = fetchReports();
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (input.toString().endsWith("/reports/w1")) return json({ ...REPORT, hosts: [{
        ...REPORT.hosts[0],
        cve: { status: "error", checked_at: FIRST, high: null, critical: null, findings: null, error: null },
        external: { status: "error", checked_at: FIRST, open_ports: null, new_ports: null, warnings: [], error: null },
      }] });
      return fallback(input, init);
    }));
    render(<WeeklyReports />);
    const host = within(await screen.findByTestId("report-host-pi"));
    expect(host.getAllByText("Prüfung fehlgeschlagen")).toHaveLength(2);
  });

  it.each([undefined, false])("unterscheidet ältere Berichte (Erfassung=%s) von nie geprüften Servern", async (checks_recorded) => {
    const fallback = fetchReports();
    const old = checks_recorded === undefined ? REPORT.hosts[1] : { ...REPORT.hosts[1], checks_recorded, cve: null, external: null };
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (input.toString().endsWith("/reports/w1")) return json({ ...REPORT, hosts: [
        { ...REPORT.hosts[0], checks_recorded: true, cve: null, external: null }, old,
      ] });
      return fallback(input, init);
    }));
    render(<WeeklyReports />);
    const unchecked = within(await screen.findByTestId("report-host-pi"));
    expect(unchecked.getByText("Noch kein gespeicherter CVE-Abgleich")).toBeInTheDocument();
    expect(unchecked.getByText("Noch keine gespeicherte Außenprüfung")).toBeInTheDocument();
    expect(within(screen.getByTestId("report-host-empty")).getAllByText("In diesem älteren Bericht nicht erfasst")).toHaveLength(2);
  });

  it("zeigt Neustartbedarf, SSH-Funde und Sicherheitsereignisse", async () => {
    const fallback = fetchReports();
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => input.toString().endsWith("/reports/w1") ? json({ ...REPORT, hosts: [{
      ...REPORT.hosts[0], updates: { ...REPORT.hosts[0].updates, reboot_required: true },
      ssh: { checked_at: FIRST, error: null, findings: [{ key: "permitrootlogin", value: "yes", severity: "critical", text: "root darf sich mit Passwort anmelden", advice: "PermitRootLogin prohibit-password" }] },
      events: [{ id: "e1", kind: "file_changed", severity: "warning", title: "Datei geändert: /etc/hosts", acknowledged: true, created_at: FIRST - 60 },
        { id: "e2", kind: "bruteforce", severity: "critical", title: "30 fehlgeschlagene SSH-Anmeldungen", acknowledged: false, created_at: FIRST - 120 }],
    }] }) : fallback(input, init)));
    render(<WeeklyReports />);
    const host = within(await screen.findByTestId("report-host-pi"));
    expect(host.getByText("Neustart nötig")).toBeInTheDocument();
    expect(host.getByText("root darf sich mit Passwort anmelden")).toBeInTheDocument();
    expect(host.getByText("PermitRootLogin prohibit-password")).toBeInTheDocument();
    expect(host.getByText("Datei geändert: /etc/hosts")).toBeInTheDocument();
    expect(host.getByText("30 fehlgeschlagene SSH-Anmeldungen")).toBeInTheDocument();
    expect(host.getByText(/Warnung · Bestätigt/)).toBeInTheDocument();
    expect(host.getByText(/Kritisch · Offen/)).toBeInTheDocument();
  });

  it("unterscheidet alte Berichte von gespeicherten unauffälligen Ergebnissen", async () => {
    const fallback = fetchReports();
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => input.toString().endsWith("/reports/w1") ? json({ ...REPORT, hosts: [REPORT.hosts[0], {
      ...REPORT.hosts[1], updates: { open: 0, security: 0, checked_at: FIRST, error: null, reboot_required: false },
      ssh: { checked_at: FIRST, findings: [], error: null }, events: [],
    }] }) : fallback(input, init)));
    render(<WeeklyReports />);
    const old = within(await screen.findByTestId("report-host-pi"));
    expect(old.getByText("Neustartbedarf unbekannt")).toBeInTheDocument();
    expect(old.getByText("Keine gespeicherten SSH-Prüfdaten")).toBeInTheDocument();
    expect(old.getByText("Ereignisse wurden in diesem Bericht nicht erfasst.")).toBeInTheDocument();
    const checked = within(screen.getByTestId("report-host-empty"));
    expect(checked.getByText("Kein Neustart nötig")).toBeInTheDocument();
    expect(checked.getByText("Keine SSH-Auffälligkeiten im gespeicherten Stand")).toBeInTheDocument();
    expect(checked.getByText("Keine gespeicherten Ereignisse in diesem Zeitraum")).toBeInTheDocument();
  });

  it.each(["Nicht erreichbar", "sshd: Permission denied", null])("zeigt eine nicht lesbare SSH-Prüfung mit Grund: %s", async (error) => {
    const fallback = fetchReports();
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => input.toString().endsWith("/reports/w1") ? json({ ...REPORT, hosts: [{
      ...REPORT.hosts[0], ssh: { checked_at: FIRST, findings: null, error },
    }] }) : fallback(input, init)));
    render(<WeeklyReports />);
    const host = within(await screen.findByTestId("report-host-pi"));
    expect(host.getByText("SSH-Zustand unbekannt")).toBeInTheDocument();
    if (error) expect(host.getByText(error)).toBeInTheDocument();
    expect(host.queryByText("Keine SSH-Auffälligkeiten im gespeicherten Stand")).toBeNull();
  });

  it("zeigt bald ablaufende Zertifikate und den leeren Fall", async () => {
    const certs = [{ hostname: "bald.example", port: 443, expires_at: FIRST + 9 * 86400, days_remaining: 9 }, { hostname: "alt.example", port: 8443, expires_at: FIRST - 86400, days_remaining: -1 }];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = input.toString();
      if (url.endsWith("/reports")) return json({ items: [metadata()], total: 1 });
      return json({ ...REPORT, hosts: [{ ...REPORT.hosts[0], certificates: null, expiring_certificates: certs }, { ...REPORT.hosts[1], certificates: null, expiring_certificates: [] }] });
    }));
    render(<WeeklyReports />);
    const pi = within(await screen.findByTestId("report-host-pi"));
    expect(pi.getByText(/bald\.example:443 · noch 9 Tage/)).toBeInTheDocument();
    expect(pi.getByText(/alt\.example:8443 · abgelaufen/)).toBeInTheDocument();
    expect(within(screen.getByTestId("report-host-empty")).getByText("Keine in den nächsten 30 Tagen")).toBeInTheDocument();
  });

  it("zeigt gespeicherte Werte, Funde und unbekannte Daten ohne falsche Entwarnung", async () => {
    render(<WeeklyReports />);
    const pi = within(await screen.findByTestId("report-host-pi"));
    expect(pi.getByText("3 offen, davon 1 Sicherheitsupdate")).toBeInTheDocument();
    expect(pi.getByText(/Bedrohung gefunden: 1 Fund/)).toBeInTheDocument();
    expect(pi.getByText("2 gesperrte Adressen")).toBeInTheDocument();
    expect(pi.getByText("78 / 100")).toBeInTheDocument();
    expect(pi.getByText("3 Funde insgesamt, davon 1 kritisch und 2 hoch")).toBeInTheDocument();
    expect(pi.getByText("2 offene Ports, davon 1 neu")).toBeInTheDocument();
    expect(pi.getByText("Zertifikat läuft bald ab.")).toBeInTheDocument();
    expect(pi.getByText("/tmp/test.txt")).toBeInTheDocument();
    expect(pi.getByText("/tmp/alt.txt")).toBeInTheDocument();
    expect(pi.getByText("Keine gespeicherten Zertifikatsdaten")).toBeInTheDocument();
    const empty = within(screen.getByTestId("report-host-empty"));
    expect(empty.getByText("Keine gespeicherten Update-Daten")).toBeInTheDocument();
    expect(empty.getByText("Noch kein gespeicherter Virenscan")).toBeInTheDocument();
    expect(empty.getByText("Keine gespeicherten Fail2ban-Daten")).toBeInTheDocument();
    expect(empty.getByText("Noch kein erfolgreicher Härtungstest")).toBeInTheDocument();
    expect(screen.getByText(/Verlauf der letzten 12 Wochen/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Zeitplan einstellen" })).toHaveAttribute("href", "/settings/extensions/shield");
  });

  it("wählt ältere Berichte und behält den Link beim erneuten Öffnen", async () => {
    const view = render(<WeeklyReports />);
    const older = (await screen.findAllByRole("button", { name: /Bericht vom/ }))[1];
    fireEvent.click(older);
    expect(await screen.findByText("Alter Servername")).toBeInTheDocument();
    expect(window.location.search).toBe("?tab=reports&report=w2");
    expect(older).toHaveAttribute("aria-pressed", "true");
    view.unmount();
    render(<WeeklyReports />);
    expect(await screen.findByText("Alter Servername")).toBeInTheDocument();
  });

  it("öffnet den Meldungslink in Shield ohne aktuelle Serverdaten abzurufen", async () => {
    window.history.replaceState(null, "", "/ext/shield/soc?tab=reports&report=w2");
    const fetch = fetchReports();
    vi.stubGlobal("fetch", fetch);
    render(<SocPage />);
    expect(screen.getByRole("tab", { name: "Wochenbericht" })).toHaveAttribute("aria-selected", "true");
    expect(await screen.findByText("Alter Servername")).toBeInTheDocument();
    expect(screen.queryByTestId("shield-more")).toBeNull();
    fireEvent.click(screen.getAllByRole("button", { name: /Bericht vom/ })[0]);
    expect(await screen.findByTestId("report-host-pi")).toBeInTheDocument();
    expect(fetch.mock.calls.every(([url]) => url.toString().includes("/reports"))).toBe(true);
  });

  it("beachtet den Serverfilter", async () => {
    render(<HostFilter.Provider value="pi"><WeeklyReports /></HostFilter.Provider>);
    expect(await screen.findByTestId("report-host-pi")).toBeInTheDocument();
    expect(screen.queryByTestId("report-host-empty")).toBeNull();
  });

  it("zeigt nach fehlgeschlagenem Laden den Grund und kann erneut laden", async () => {
    const fetch = fetchReports().mockImplementationOnce(async () => json({ detail: "Datenbank nicht erreichbar" }, 503));
    vi.stubGlobal("fetch", fetch);
    render(<WeeklyReports />);
    expect(await screen.findByRole("alert")).toHaveTextContent("Datenbank nicht erreichbar");
    expect(screen.queryByText("Noch kein Wochenbericht")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Erneut versuchen" }));
    expect(await screen.findByTestId("report-host-pi")).toBeInTheDocument();
  });

  it("zeigt einen nicht mehr gespeicherten Bericht als Fehler mit Wiederholung", async () => {
    const fallback = fetchReports();
    let missing = true;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) =>
      input.toString().endsWith("/reports/w1") && missing ? json({ detail: "Bericht nicht gefunden" }, 404) : fallback(input, init)));
    render(<WeeklyReports />);
    expect(await screen.findByRole("alert")).toHaveTextContent("Bericht nicht gefunden");
    missing = false;
    fireEvent.click(screen.getByRole("button", { name: "Erneut versuchen" }));
    expect(await screen.findByTestId("report-host-pi")).toBeInTheDocument();
  });

  it("unterscheidet bestätigte Nullwerte und nicht lesbare Sicherheitsupdates", async () => {
    const fallback = fetchReports();
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => input.toString().endsWith("/reports/w1") ? json({ ...REPORT, hosts: [{
      ...REPORT.hosts[0], updates: { open: 0, security: null, checked_at: FIRST, error: "Sicherheitsupdates nicht lesbar" },
      scan: { ...REPORT.hosts[0].scan, status: "clean", infected: 0 }, fail2ban: { status: "running", banned: 0, checked_at: FIRST, error: null },
    }] }) : fallback(input, init)));
    render(<WeeklyReports />);
    const host = within(await screen.findByTestId("report-host-pi"));
    expect(host.getByText("0 offen, Sicherheitsupdates unbekannt")).toBeInTheDocument();
    expect(host.getByText("Sicherheitsupdates nicht lesbar")).toBeInTheDocument();
    expect(host.getByText("0 gesperrte Adressen")).toBeInTheDocument();
    expect(host.getByText(/Sauber: 0 Funde/)).toBeInTheDocument();
  });

  it("zeigt ohne Fail2ban keine Null als gemessene Sperrenzahl", async () => {
    const fallback = fetchReports();
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => input.toString().endsWith("/reports/w1") ? json({ ...REPORT, hosts: [{
      ...REPORT.hosts[0], fail2ban: { status: "none", banned: null, checked_at: FIRST, error: null },
    }] }) : fallback(input, init)));
    render(<WeeklyReports />);
    const host = within(await screen.findByTestId("report-host-pi"));
    expect(host.getByText("Anzahl der Sperren unbekannt")).toBeInTheDocument();
    expect(host.queryByText("0 gesperrte Adressen")).toBeNull();
  });

  it("erklärt die leere Historie und verbirgt den Einstellungslink ohne Recht", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => json({ items: [], total: 0 })));
    window.__nodvardDeck.hasPermission = vi.fn((permission) => permission === "settings.write");
    render(<WeeklyReports />);
    expect(await screen.findByText("Noch kein Wochenbericht")).toBeInTheDocument();
    expect(screen.getByText(/Der erste Bericht erscheint zum eingestellten Wochenzeitpunkt/)).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Zeitplan einstellen" })).toBeNull();
  });

  it("zeigt während des Ladens keinen leeren Verlauf", async () => {
    let resolve!: (r: Response) => void;
    vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>((r) => { resolve = r; })));
    render(<WeeklyReports />);
    expect(screen.getByText("Lade Wochenberichte …")).toBeInTheDocument();
    expect(screen.queryByText("Noch kein Wochenbericht")).toBeNull();
    await act(async () => resolve(json({ items: [], total: 0 })));
    await waitFor(() => expect(screen.getByText("Noch kein Wochenbericht")).toBeInTheDocument());
  });
});
