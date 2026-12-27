import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { HostFilter } from "./api";
import { SecurityChecks } from "./SecurityChecks";

const HOST = {
  host_id: "server/1", host_name: "Heimserver", external_enabled: true,
  cve: {
    status: "ok", checked_at: 1794000000, counts: { high: 1, critical: 1 }, error: null,
    findings: [
      { package: "openssl", installed_version: "3.0.1", cve: "CVE-2026-1234", severity: "critical", fixed_version: "3.0.2" },
      { package: "curl", installed_version: "8.1", cve: "CVE-2026-5678", severity: "high", fixed_version: null },
    ],
  },
  external: {
    status: "warning", checked_at: 1794000000, open_ports: [22, 443, 8443], new_ports: [8443], warnings: [], error: null,
    certificates: [{
      hostname: "home.test", port: 443, status: "warning", issuer: "Home CA", expires_at: 1795000000,
      days_remaining: 12, hostname_matches: false, self_signed: true, trusted: false, protocol: "TLSv1.3",
      weak_protocols: ["TLSv1"], protocol_check_available: true, warnings: ["Zertifikat läuft bald ab."], error: null,
    }],
  },
};

const json = (data: unknown, status = 200) => new Response(JSON.stringify(data), { status });

afterEach(() => vi.useRealTimers());

beforeEach(() => {
  window.__nodvardDeck = {
    React: undefined as never, ReactDOM: undefined as never, ReactJsxRuntime: undefined as never,
    getAccessToken: () => "tok", confirmDialog: vi.fn(), promptDialog: vi.fn(), hasPermission: () => true,
  };
});

it("zeigt CVEs und HTTPS-Befunde mit dem Update-Link für genau diesen Server", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => json({ hosts: [HOST] })));
  render(<SecurityChecks canManage />);
  const host = within(await screen.findByTestId("checks-server/1"));
  expect(host.getByText("1 kritisch")).toBeInTheDocument();
  expect(host.getByText("1 hoch")).toBeInTheDocument();
  expect(host.getByText("openssl")).toBeInTheDocument();
  expect(host.getByText("CVE-2026-1234")).toBeInTheDocument();
  expect(host.getByText("Installiert: 3.0.1")).toBeInTheDocument();
  expect(host.getByText("Behoben ab: 3.0.2")).toBeInTheDocument();
  expect(host.getByText("Noch keine behobene Version bekannt.")).toBeInTheDocument();
  expect(host.getByRole("link", { name: "Updates ansehen" })).toHaveAttribute("href", "/ext/shield/soc?tab=updates&host=server%2F1");
  expect(host.getByText(/Offene TCP-Ports/).parentElement).toHaveTextContent("22, 443, 8443");
  expect(host.getByText("Neu erreichbar seit der letzten Prüfung: 8443")).toBeInTheDocument();
  expect(host.getByText("HTTPS: home.test:443")).toBeInTheDocument();
  expect(host.getByText("Home CA")).toBeInTheDocument();
  expect(host.getByText(/in 12 Tagen/)).toBeInTheDocument();
  expect(host.getByText("passt nicht zum Zertifikat")).toBeInTheDocument();
  expect(host.getByText(/Selbstsigniertes Zertifikat: Der Server bestätigt/)).toBeInTheDocument();
  expect(host.getByText("Schwache TLS-Protokolle: TLSv1")).toBeInTheDocument();
});

it("zeigt übersprungene Ubuntu-Meldungen neben den geprüften CVEs", async () => {
  const error = "1 Meldung aus dem Ubuntu-Archiv übersprungen. Ein Eintrag enthält zu viele JSON-Werte (Grenze: 200000).";
  vi.stubGlobal("fetch", vi.fn(async () => json({ hosts: [{ ...HOST, cve: { ...HOST.cve, error } }] })));
  render(<SecurityChecks canManage />);
  const host = within(await screen.findByTestId("checks-server/1"));
  expect(host.getByText(`CVE-Prüfung unvollständig. ${error}`)).toBeInTheDocument();
  expect(host.getByText("CVE-2026-1234")).toBeInTheDocument();
  expect(host.queryByText(/CVE-Prüfung nicht abgeschlossen/)).toBeNull();
});

it("gibt bei ausschließlich übersprungenen Ubuntu-Meldungen keine Entwarnung", async () => {
  const error = "2 Meldungen aus dem Ubuntu-Archiv übersprungen. Ungültiges JSON oder Meldungsformat.";
  vi.stubGlobal("fetch", vi.fn(async () => json({ hosts: [{ ...HOST,
    cve: { ...HOST.cve, status: "error", findings: [], counts: { high: 0, critical: 0 }, error },
  }] })));
  render(<SecurityChecks canManage />);
  const host = within(await screen.findByTestId("checks-server/1"));
  expect(host.queryByText("Keine Lücken, für die es eine Korrektur gibt.")).toBeNull();
  expect(host.queryByText("0 kritisch")).toBeNull();
  expect(host.queryByText("0 hoch")).toBeNull();
  expect(host.getByText(`CVE-Prüfung nicht abgeschlossen. ${error}`)).toBeInTheDocument();
});

it("zeigt im Serverfilter nur den gewählten Server und keine Verwaltungsaktionen ohne Berechtigung", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => json({ hosts: [HOST, { ...HOST, host_id: "other", host_name: "Zweiter Server" }] })));
  render(<HostFilter.Provider value="other"><SecurityChecks canManage={false} /></HostFilter.Provider>);
  await screen.findByTestId("checks-other");
  expect(screen.queryByTestId("checks-server/1")).toBeNull();
  expect(screen.queryByRole("switch")).toBeNull();
  expect(screen.queryByRole("button", { name: "Jetzt prüfen" })).toBeNull();
  expect(screen.getByRole("link", { name: "Updates ansehen" })).toHaveAttribute("href", "/ext/shield/soc?tab=updates&host=other");
});

it("startet genau eine lesende Prüfung und übernimmt ihr Ergebnis", async () => {
  let finish!: (response: Response) => void;
  const fetch = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === "POST") return new Promise<Response>((resolve) => { finish = resolve; });
    return json({ hosts: [{ ...HOST, cve: null, external: null }] });
  });
  vi.stubGlobal("fetch", fetch);
  render(<SecurityChecks canManage />);
  await screen.findByTestId("checks-server/1");
  const button = screen.getByRole("button", { name: "Jetzt prüfen" });
  fireEvent.click(button);
  fireEvent.click(button);
  expect(screen.getByRole("button", { name: "Bitte warten …" })).toBeDisabled();
  expect(screen.getByRole("switch")).toBeDisabled();
  await waitFor(() => expect(fetch.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(1));
  expect(fetch).toHaveBeenCalledWith("/api/v1/ext/shield/defender/checks/server%2F1/run", expect.objectContaining({ method: "POST" }));
  await act(async () => finish(json(HOST)));
  expect(await screen.findByText("CVE-2026-1234")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Jetzt prüfen" })).toBeEnabled();
});

it("beginnt nach einer neuen CVE-Prüfung desselben Servers wieder mit 100 Funden", async () => {
  const findings = Array.from({ length: 201 }, (_, index) => ({
    ...HOST.cve.findings[0], cve: `CVE-2026-${1000 + index}`,
  }));
  const host = { ...HOST, cve: { ...HOST.cve, findings, counts: { high: 0, critical: 201 } } };
  const updated = { ...host, cve: { ...host.cve, checked_at: host.cve.checked_at + 1 } };
  vi.stubGlobal("fetch", vi.fn()
    .mockResolvedValueOnce(json({ hosts: [host] }))
    .mockResolvedValueOnce(json({ ...host, running: true }, 202))
    .mockResolvedValueOnce(json({ hosts: [updated] })));
  render(<SecurityChecks canManage />);
  fireEvent.click(await screen.findByRole("button", { name: "Weitere anzeigen" }));
  expect(screen.getAllByText(/^CVE-2026-/)).toHaveLength(200);
  vi.useFakeTimers();
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Jetzt prüfen" })));
  expect(screen.getAllByText(/^CVE-2026-/)).toHaveLength(200);
  await act(async () => vi.advanceTimersByTimeAsync(5000));
  expect(screen.getByRole("button", { name: "Jetzt prüfen" })).toBeEnabled();
  expect(screen.getAllByText(/^CVE-2026-/)).toHaveLength(100);
  expect(screen.getByRole("button", { name: "Weitere anzeigen" })).toBeInTheDocument();
});

it("schaltet nur die externe Prüfung aus und kennzeichnet das letzte Ergebnis", async () => {
  const fetch = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => init?.method === "PATCH" ? json({ ...HOST, external_enabled: false }) : json({ hosts: [HOST] }));
  vi.stubGlobal("fetch", fetch);
  render(<SecurityChecks canManage />);
  const toggle = await screen.findByRole("switch", { name: "Externe Prüfung für Heimserver" });
  fireEvent.click(toggle);
  await waitFor(() => expect(toggle).not.toBeChecked());
  expect(fetch).toHaveBeenCalledWith("/api/v1/ext/shield/defender/checks/server%2F1", expect.objectContaining({ method: "PATCH", body: JSON.stringify({ external_enabled: false }) }));
  expect(screen.getByText(/Das letzte Ergebnis bleibt zur Orientierung sichtbar/)).toBeInTheDocument();
  expect(screen.getByText(/Letztes Ergebnis:/)).toBeInTheDocument();
  expect(screen.getByText("CVE-2026-1234")).toBeInTheDocument();
});

it("holt das Ergebnis nach einer sofort bestätigten Hintergrundprüfung und beendet das Nachladen", async () => {
  const fetch = vi.fn()
    .mockResolvedValueOnce(json({ hosts: [{ ...HOST, cve: null, external: null }] }))
    .mockResolvedValueOnce(json({ ...HOST, cve: null, external: null, running: true }, 202))
    .mockResolvedValueOnce(json({ hosts: [{ ...HOST, running: false }] }));
  vi.stubGlobal("fetch", fetch);
  render(<SecurityChecks canManage />);
  const button = await screen.findByRole("button", { name: "Jetzt prüfen" });
  vi.useFakeTimers();
  await act(async () => fireEvent.click(button));
  expect(screen.getByRole("button", { name: "Prüfung läuft …" })).toBeDisabled();
  expect(screen.getByRole("switch")).toBeDisabled();
  await act(async () => vi.advanceTimersByTimeAsync(5000));
  expect(screen.getByText("CVE-2026-1234")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Jetzt prüfen" })).toBeEnabled();
  expect(fetch).toHaveBeenCalledTimes(3);
  await act(async () => vi.advanceTimersByTimeAsync(15_000));
  expect(fetch).toHaveBeenCalledTimes(3);
});

it.each(["error", "unsupported"])("gibt bei CVE-Status %s und fehlender externer Prüfung keine Entwarnung", async (status) => {
  vi.stubGlobal("fetch", vi.fn(async () => json({ hosts: [{ ...HOST,
    cve: { ...HOST.cve, status, findings: [], counts: { high: 0, critical: 0 }, error: "Paketbestand nicht prüfbar" },
    external: { ...HOST.external, status: "unavailable", open_ports: [], new_ports: [], certificates: [], error: "Zeitüberschreitung" },
  }] })));
  render(<SecurityChecks canManage />);
  await screen.findByTestId("checks-server/1");
  expect(screen.getByText(/Paketbestand nicht prüfbar/)).toBeInTheDocument();
  expect(screen.getByText(/Externe Prüfung nicht abgeschlossen.*Zeitüberschreitung/)).toBeInTheDocument();
  expect(screen.queryByText("0 kritisch")).toBeNull();
  expect(screen.queryByText(/Keine Lücken, für die es eine Korrektur gibt/)).toBeNull();
  expect(screen.queryByText(/Keine der geprüften Verbindungen/)).toBeNull();
});

it("kennzeichnet fehlende Protokollprüfung und unbekannte Zertifikatsfelder", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => json({ hosts: [{ ...HOST, external: { ...HOST.external, certificates: [{
    ...HOST.external.certificates[0], issuer: null, expires_at: null, days_remaining: null, hostname_matches: null, self_signed: null,
    trusted: null, protocol: null, weak_protocols: [], protocol_check_available: false, warnings: [], error: "TLS nicht erreichbar",
  }] } }] })));
  render(<SecurityChecks canManage />);
  expect(await screen.findByText(/Zertifikat nicht vollständig geprüft: TLS nicht erreichbar/)).toBeInTheDocument();
  expect(screen.getByText("Schwache TLS-Protokolle konnten nicht vollständig geprüft werden.")).toBeInTheDocument();
  expect(screen.getAllByText("nicht geprüft")).toHaveLength(2);
  expect(screen.queryByText("passt zum Zertifikat")).toBeNull();
});

it("zeigt Ladefehler und kann die Prüfungen erneut laden", async () => {
  const fetch = vi.fn().mockResolvedValueOnce(json({ detail: "Dienst nicht erreichbar" }, 503)).mockImplementation(async () => json({ hosts: [HOST] }));
  vi.stubGlobal("fetch", fetch);
  render(<SecurityChecks canManage />);
  expect(await screen.findByRole("alert")).toHaveTextContent("Der Schutzstatus ist deshalb unbekannt.");
  fireEvent.click(screen.getByRole("button", { name: "Prüfungen erneut laden" }));
  await screen.findByTestId("checks-server/1");
  expect(screen.queryByRole("alert")).toBeNull();
});

it("behält den Schalter bei einer abgelehnten Änderung und zeigt den Grund", async () => {
  vi.stubGlobal("fetch", vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => init?.method === "PATCH"
    ? json({ detail: "Externe Prüfungen sind global ausgeschaltet." }, 409)
    : json({ hosts: [{ ...HOST, external_enabled: false }] })));
  render(<SecurityChecks canManage />);
  const toggle = await screen.findByRole("switch");
  fireEvent.click(toggle);
  expect(await screen.findByRole("alert")).toHaveTextContent("Externe Prüfungen sind global ausgeschaltet.");
  expect(toggle).not.toBeChecked();
  expect(toggle).toBeEnabled();
});

it("sagt, dass die Außenprüfung aus dem Heimnetz und nicht aus dem Internet prüft", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => json({ hosts: [HOST] })));
  render(<SecurityChecks canManage={false} />);
  await screen.findByTestId("checks-server/1");
  expect(screen.getByText(/geprüft aus dem Heimnetz \(von Deck aus\), nicht aus dem Internet/)).toBeInTheDocument();
});

it("zeigt Einträge ohne Korrektur und unbewertete Einträge dezent unter dem Ergebnis", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => json({ hosts: [{ ...HOST,
    cve: { ...HOST.cve, findings: [], counts: { high: 0, critical: 0 }, unrated: { no_fix: 12, unimportant: 5, undetermined: 3, foreign: 2 } },
  }] })));
  render(<SecurityChecks canManage />);
  await screen.findByTestId("checks-server/1");
  const note = screen.getByText(/Nicht gemeldet:/);
  expect(note.textContent).toMatch(/12 Lücken ohne verfügbare Korrektur \(davon 5 von Debian als unbedeutend eingestuft\)\. 3 Lücken noch nicht bewertet\. 2 Lücken bei Paketen, die nicht aus Debian stammen/);
  expect(screen.getByText("Keine Lücken, für die es eine Korrektur gibt.")).toBeInTheDocument();
});

it("nennt Lücken ohne Korrektur auch bei einer unvollständigen Prüfung", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => json({ hosts: [{ ...HOST,
    cve: { ...HOST.cve, status: "error", findings: [], counts: { high: 0, critical: 0 }, error: "1 Meldung übersprungen.", unrated: { no_fix: 12, unimportant: 0, undetermined: 0 } },
  }] })));
  render(<SecurityChecks canManage />);
  await screen.findByTestId("checks-server/1");
  expect(screen.getByText(/CVE-Prüfung nicht abgeschlossen/)).toBeInTheDocument();
  expect(screen.getByText(/Nicht gemeldet:/)).toHaveTextContent("12 Lücken ohne verfügbare Korrektur.");
  expect(screen.queryByText(/Keine Lücken, für die es eine Korrektur gibt/)).toBeNull();
});

it("begrenzt eine sehr lange Fundliste und zeigt auf Wunsch weitere Einträge", async () => {
  const findings = Array.from({ length: 20_000 }, (_, index) => ({
    package: "linux-image-generic", installed_version: "6.8.0-31.31", cve: `CVE-2026-${10_000 + index}`, severity: "high", fixed_version: "6.8.0-140.140",
  }));
  vi.stubGlobal("fetch", vi.fn(async () => json({ hosts: [{ ...HOST, cve: { ...HOST.cve, findings, counts: { high: 20_000, critical: 0 } } }] })));
  render(<SecurityChecks canManage />);
  const host = within(await screen.findByTestId("checks-server/1"));
  expect(host.getAllByText(/^CVE-2026-/)).toHaveLength(100);
  expect(host.getByText("100 von 20.000 Funden angezeigt, die schwersten zuerst.")).toBeInTheDocument();
  expect(host.getByText("20000 hoch")).toBeInTheDocument();
  fireEvent.click(host.getByRole("button", { name: "Weitere anzeigen" }));
  expect(host.getAllByText(/^CVE-2026-/)).toHaveLength(200);
  expect(host.getByText("200 von 20.000 Funden angezeigt, die schwersten zuerst.")).toBeInTheDocument();
});

it("blendet die Schaltfläche für weitere Einträge am Ende der Fundliste aus", async () => {
  const findings = Array.from({ length: 101 }, (_, index) => ({ ...HOST.cve.findings[0], cve: `CVE-2026-${10_000 + index}` }));
  vi.stubGlobal("fetch", vi.fn(async () => json({ hosts: [{ ...HOST, cve: { ...HOST.cve, findings } }] })));
  render(<SecurityChecks canManage />);
  const host = within(await screen.findByTestId("checks-server/1"));
  fireEvent.click(host.getByRole("button", { name: "Weitere anzeigen" }));
  expect(host.getAllByText(/^CVE-2026-/)).toHaveLength(101);
  expect(host.queryByRole("button", { name: "Weitere anzeigen" })).toBeNull();
  expect(host.queryByText(/Funden angezeigt/)).toBeNull();
});

it("nennt je Quellpaket die nicht aufgeführten Funde und zählt sie mit", async () => {
  const findings = Array.from({ length: 101 }, (_, index) => ({ ...HOST.cve.findings[0], cve: `CVE-2026-${10_000 + index}` }));
  const truncated = [
    { source: "linux", packages: ["linux-headers-5.15.0-25", "linux-libc-dev"], count: 61_451 },
    { source: "openssl", packages: ["libssl3"], count: 1 },
  ];
  vi.stubGlobal("fetch", vi.fn(async () => json({ hosts: [{ ...HOST, cve: { ...HOST.cve, findings, truncated } }] })));
  render(<SecurityChecks canManage />);
  const host = within(await screen.findByTestId("checks-server/1"));
  expect(host.getByText("100 von 61.553 Funden angezeigt, die schwersten zuerst.")).toBeInTheDocument();
  expect(host.getByText(/je Quellpaket nur die schwersten Funde/)).toBeInTheDocument();
  expect(host.getByText("linux: 61.451 weitere Funde (linux-headers-5.15.0-25, linux-libc-dev)")).toBeInTheDocument();
  expect(host.getByText("openssl: 1 weiterer Fund (libssl3)")).toBeInTheDocument();
  fireEvent.click(host.getByRole("button", { name: "Weitere anzeigen" }));
  expect(host.getAllByText(/^CVE-2026-/)).toHaveLength(101);
  expect(host.getByText("101 von 61.553 Funden angezeigt, die schwersten zuerst.")).toBeInTheDocument();
  expect(host.queryByRole("button", { name: "Weitere anzeigen" })).toBeNull();
});

it("nennt bei Funden den Hersteller der Distribution statt Debian", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => json({ hosts: [HOST] })));
  render(<SecurityChecks canManage />);
  await screen.findByTestId("checks-server/1");
  expect(screen.getByText(/beim Hersteller der Distribution eine Korrektur/)).toBeInTheDocument();
  expect(screen.queryByText(/bei Debian eine Korrektur/)).toBeNull();
});

it("bezieht den Korrektur-Hinweis in einer gemischten Liste nur auf Funde mit Korrekturversion", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => json({ hosts: [HOST] })));
  render(<SecurityChecks canManage />);
  await screen.findByTestId("checks-server/1");
  expect(screen.getByText(/^Für Funde mit Korrekturversion gilt: Es gibt beim Hersteller der Distribution eine Korrektur/)).toBeInTheDocument();
  expect(screen.queryByText(/Für diese Pakete gibt es/)).toBeNull();
  expect(screen.getByText("Behoben ab: 3.0.2")).toBeInTheDocument();
  expect(screen.getByText("Noch keine behobene Version bekannt.")).toBeInTheDocument();
});

it("zeigt keinen Korrektur-Hinweis, wenn kein Fund eine Korrekturversion hat", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => json({ hosts: [{ ...HOST,
    cve: { ...HOST.cve, findings: [HOST.cve.findings[1]], counts: { high: 1, critical: 0 } },
  }] })));
  render(<SecurityChecks canManage />);
  await screen.findByTestId("checks-server/1");
  expect(screen.getByText("CVE-2026-5678")).toBeInTheDocument();
  expect(screen.getByText("Noch keine behobene Version bekannt.")).toBeInTheDocument();
  expect(screen.queryByText(/eine Korrektur/)).toBeNull();
});

it("weist bei Fedora-Update-Kennungen darauf hin, dass es keine CVE-Nummer ist", async () => {
  const update = { package: "chromium", installed_version: "159.0-1", cve: "FEDORA-2026-ad3ac5373d", severity: "high", fixed_version: "0:159.1-1.fc44" };
  vi.stubGlobal("fetch", vi.fn(async () => json({ hosts: [{ ...HOST,
    cve: { ...HOST.cve, findings: [update, HOST.cve.findings[0]], counts: { high: 1, critical: 1 } },
  }] })));
  render(<SecurityChecks canManage />);
  const host = within(await screen.findByTestId("checks-server/1"));
  expect(host.getByText("FEDORA-2026-ad3ac5373d")).toBeInTheDocument();
  expect(host.getAllByText("Update-Kennung von Fedora, keine CVE-Nummer.")).toHaveLength(1);
  expect(host.getByText("CVE-2026-1234").parentElement).not.toHaveTextContent("Update-Kennung");
});
