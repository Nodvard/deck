import { cardTable } from "../../../../frontend/src/test/mobileLayout";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi, type Mock } from "vitest";

import { navigateTo } from "../../../_shared/frontend/src/testShell";

import { BackupsPage } from "./BackupsPage";

const JOBS = [
  { job_ref: "pve2--job1--100", connection: "pve2", vmid: "100", name: "docker", host_id: "h1", node: "pve2", storage: "backup-pve1", schedule: "0 2 * * *", enabled: true, last_status: "failed", last_run_at: 1700000000 },
];

/**
 * Der Mock bildet den Server nach: `POST .../retry` liefert bei autonomy.mode=propose (Default) immer `status="proposed"`,
 * die Seite muss den Vorschlag also selbst bestätigen.
 */
function mockFetch(opts: { jobs?: unknown[]; history?: unknown[]; onRetry?: () => void; onApprove?: () => void; connections?: unknown[]; unprotected?: unknown; inventory?: unknown } = {}) {
  return vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input.toString();
    const method = init?.method ?? "GET";
    if (url.endsWith("/ext/backups/connections") && method === "GET") {
      return new Response(JSON.stringify(opts.connections ?? []), { status: 200 });
    }
    if (url.endsWith("/ext/backups/inventory")) {
      return new Response(JSON.stringify(opts.inventory ?? { guests: [], errors: [] }), { status: 200 });
    }
    if (url.endsWith("/ext/backups/unprotected")) {
      return new Response(JSON.stringify(opts.unprotected ?? { guests: [], errors: [] }), { status: 200 });
    }
    if (url.endsWith("/ext/backups/unprotected/pve2/110/job") && method === "POST") {
      return new Response(JSON.stringify({ action_id: "a1", status: "proposed", risk: "high" }), { status: 200 });
    }
    if (url.endsWith("/history") && opts.history) {
      return new Response(JSON.stringify(opts.history), { status: 200 });
    }
    if (url.includes("/ext/backups/jobs") && !url.includes("/history") && !url.includes("/retry")) {
      return new Response(JSON.stringify(opts.jobs ?? JOBS), { status: 200 });
    }
    if (url.includes("/retry") && method === "POST") {
      opts.onRetry?.();
      return new Response(JSON.stringify({ action_id: "a1", status: "proposed", risk: "medium" }), { status: 200 });
    }
    if (url.endsWith("/actions/a1/approve") && method === "POST") {
      opts.onApprove?.();
      return new Response(JSON.stringify({ id: "a1", status: "succeeded" }), { status: 200 });
    }
    throw new Error(`Unerwarteter Fetch in diesem Test: ${method} ${url}`);
  });
}

let confirmDialog: Mock<(message: string) => Promise<boolean>>;
let hasPermission: Mock<(permission: string) => boolean>;

beforeEach(() => {
  confirmDialog = vi.fn<(message: string) => Promise<boolean>>().mockResolvedValue(true);
  hasPermission = vi.fn<(permission: string) => boolean>().mockReturnValue(true);
  window.__nodvardDeck = {
    React: undefined as never,
    ReactDOM: undefined as never,
    ReactJsxRuntime: undefined as never,
    getAccessToken: () => "tok",
    confirmDialog,
    promptDialog: vi.fn().mockResolvedValue(null),
    hasPermission,
  };
});

describe("BackupsPage Zusammenfassung", () => {
  it("zeigt beim Laden des Verlaufs den HTTP-Fehler einer HTML-Antwort", async () => {
    const fetchMock = mockFetch();
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith("/history")) {
        return new Response("<html>Abfrage gescheitert</html>", { status: 500 });
      }
      return fetchMock(input, init);
    }));
    render(<BackupsPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Verlauf" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("HTTP 500");
  });

  it.each([true, false])("zeigt Teilstände im Verlauf mit gelesenen Läufen: %s", async (hasEntries) => {
    const fetchMock = mockFetch({ jobs: [{ ...JOBS[0], last_status: "ok", coverage_note: "Unvollständig, 500 von 601" }] });
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith("/history")) return new Response(JSON.stringify(hasEntries ? [{
        upid: "group", node: "pve2", status: "ok", started_at: 1700000000,
        coverage_note: "Protokoll: Unvollständig, 5000 von 8000",
      }] : []), { status: 200, headers: { "X-Deck-Coverage": "Unvollständig, 400 von 601" } });
      return fetchMock(input, init);
    }));
    render(<BackupsPage />);
    expect(await screen.findByText("Unvollständig, 500 von 601")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Verlauf" }));
    expect(await screen.findByText("Unvollständig, 400 von 601")).toBeInTheDocument();
    if (hasEntries) {
      expect(await screen.findByText("Protokoll: Unvollständig, 5000 von 8000")).toBeInTheDocument();
      expect(screen.getByText(/OK \(pve2\)/)).toBeInTheDocument();
    }
    expect(screen.queryByText("Keine Läufe bekannt.")).not.toBeInTheDocument();
  });

  it.each([false, true])("fragt vor dem Anlegen mit Löschhinweis nach (bestätigt: %s)", async (confirmed) => {
    confirmDialog.mockResolvedValueOnce(confirmed);
    const fetchMock = mockFetch({
      unprotected: {
        guests: [{ connection: "pve2", vmid: "110", name: "game-win", host_id: "h2", kind: "VM" }],
        errors: [],
      },
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<BackupsPage />);

    await screen.findByRole("button", { name: "Verlauf" });
    fireEvent.click(await screen.findByRole("button", { name: "Job anlegen" }));
    fireEvent.click(screen.getByRole("button", { name: "Anlegen" }));

    await waitFor(() => expect(confirmDialog).toHaveBeenCalled());
    expect(confirmDialog.mock.calls[0][0]).toMatch(/Sicherungen .*gelöscht werden/);
    if (confirmed) await screen.findByText("Angelegt.");
    else expect(await screen.findByRole("button", { name: "Anlegen" })).toBeEnabled();
    const posts = fetchMock.mock.calls.filter(([, init]) => init?.method === "POST").map(([url]) => url);
    expect(posts).toEqual(confirmed ? [
      expect.stringContaining("/ext/backups/unprotected/pve2/110/job"),
      expect.stringContaining("/actions/a1/approve"),
    ] : []);
    if (confirmed) {
      const createIndex = fetchMock.mock.calls.findIndex(([url]) => String(url).endsWith("/pve2/110/job"));
      expect(confirmDialog.mock.invocationCallOrder[0]).toBeLessThan(fetchMock.mock.invocationCallOrder[createIndex]);
    }
  });

  it("zeigt für einen ungesicherten Beispielgast keine Schreibaktionen", async () => {
    vi.stubGlobal("fetch", mockFetch({ unprotected: {
      guests: [
        { connection: "Demo", vmid: "105", name: "Beispiel-LXC", kind: "Container", read_only: true },
        { connection: "Demo", vmid: "105", name: "Echter Gast", kind: "Container" },
      ], errors: [],
    } }));
    render(<BackupsPage />);

    const box = within(await screen.findByTestId("unprotected"));
    const [example, real] = box.getAllByRole("listitem").map((row) => within(row));
    expect(example.getByText("Beispiel-LXC")).toBeInTheDocument();
    expect(example.queryByRole("button")).toBeNull();
    expect(real.getByRole("button", { name: "Bewusst so lassen" })).toBeEnabled();
    expect(real.getByRole("button", { name: "Job anlegen" })).toBeEnabled();
  });

  it("ordnet Sicherungen nach Verbindung und Beispielstatus zu", async () => {
    const job = { ...JOBS[0], connection: "Demo", vmid: "101" };
    const exampleJob = { ...job, job_ref: "Demo--demo-taeglich--101", read_only: true };
    const entry = { connection: "Demo", vmid: "101", newest_at: 1700000000, total_size: 100 };
    vi.stubGlobal("fetch", mockFetch({
      jobs: [job, exampleJob],
      inventory: { guests: [
        { ...entry, count: 1, storages: ["echter-speicher"] },
        { ...entry, count: 7, storages: ["demo-speicher"], read_only: true },
      ] },
    }));
    render(<BackupsPage />);

    await waitFor(() => expect(screen.getByTestId(`inventory-${job.job_ref}`)).toHaveTextContent("echter-speicher"));
    expect(screen.getByTestId(`inventory-${exampleJob.job_ref}`)).toHaveTextContent("demo-speicher");
  });

  it.each([true, false])("ignoriert Beispielspeicher beim Job-Anlegen mit echtem Job: %s", async (withRealJob) => {
    const demoJobs = ["demo-taeglich", "demo-woechentlich"].map((jobId) => ({
      ...JOBS[0], job_ref: `Demo--${jobId}--101`, connection: "Demo", vmid: "101",
      storage: "demo-speicher", read_only: true,
    }));
    vi.stubGlobal("fetch", mockFetch({
      jobs: [...demoJobs, ...(withRealJob ? JOBS : [])],
      unprotected: {
        guests: [{ connection: "pve2", vmid: "110", name: "game-win", host_id: "h2", kind: "VM" }],
        errors: [],
      },
    }));
    render(<BackupsPage />);

    await screen.findAllByRole("button", { name: "Verlauf" });
    fireEvent.click(await screen.findByRole("button", { name: "Job anlegen" }));
    const form = await screen.findByTestId("new-job-pve2-110");
    expect(within(form).getByLabelText("Speicher")).toHaveValue(withRealJob ? "backup-pve1" : "");
    if (!withRealJob) expect(within(form).getByRole("button", { name: "Anlegen" })).toBeDisabled();
  });

  it.each(["ok", "failed"])("deaktiviert Änderungen an Beispieldaten mit Status %s", async (status) => {
    const fetchMock = mockFetch({ jobs: [{ ...JOBS[0], last_status: status, read_only: true }] });
    vi.stubGlobal("fetch", fetchMock);
    render(<BackupsPage />);

    expect(await screen.findByRole("button", { name: "Verlauf" })).toBeEnabled();
    const run = screen.getByRole("button", { name: status === "failed" ? "Erneut versuchen" : "Jetzt sichern" });
    const edit = screen.getByRole("button", { name: "Job bearbeiten" });
    expect(run).toBeDisabled();
    expect(edit).toBeDisabled();
    expect(run).toHaveAttribute("title", "Beispieldaten können nur angesehen werden.");
    fireEvent.click(run);
    fireEvent.click(edit);
    expect(confirmDialog).not.toHaveBeenCalled();
    expect(fetchMock.mock.calls.some(([url]) => /\/(retry|config|edit)$/.test(String(url)))).toBe(false);
  });

  it("zeigt einen Sammeljob mit unklarem Gastergebnis ohne Erfolgsmeldung", async () => {
    vi.stubGlobal("fetch", mockFetch({
      jobs: [{ ...JOBS[0], last_status: "job_error" }],
      history: [{ upid: "group", node: "pve2", status: "job_error", started_at: 1700000000, finished_at: 1700000300 }],
    }));
    render(<BackupsPage />);

    expect(await screen.findByText("Job mit Fehlern, Gast unklar")).toHaveClass("text-amber-300");
    expect(screen.getByText("1 Sicherungsjob: 1 ohne bestätigtes erfolgreiches Backup")).toBeInTheDocument();
    expect(document.body).not.toHaveTextContent("alle zuletzt erfolgreich");
    expect(screen.queryByText("Fehlgeschlagen")).toBeNull();
    expect(screen.queryByRole("button", { name: "Erneut versuchen" })).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Verlauf" }));
    await waitFor(() => expect(screen.getAllByText(/Job mit Fehlern, Gast unklar/)).toHaveLength(2));
    expect(screen.queryByRole("button", { name: /^Warum ist der Lauf/ })).toBeNull();
    expect(screen.queryByRole("button", { name: /^Sammelprotokoll prüfen/ })).toBeNull();
    expect(screen.queryByTestId("failure-cause")).toBeNull();
  });

  it.each([
    { status: "ok", logReadable: true, label: "OK" },
    { status: "failed", logReadable: true, label: "Fehlgeschlagen" },
    { status: "job_error", logReadable: true, label: "Job mit Fehlern, Gast unklar", message: "In den gelesenen Protokollzeilen steht kein Ergebnis für diesen Gast." },
    { status: "job_error", logReadable: false, label: "Job mit Fehlern, Gast unklar", message: "Das Sammelprotokoll ließ sich nicht lesen." },
    { status: null, logReadable: false, label: "Job mit Fehlern, Gast unklar", message: "Der Lauf ist nicht mehr verfügbar." },
  ])("prüft das Sammelprotokoll im Verlauf: $status, lesbar: $logReadable", async ({ status, logReadable, label, message }) => {
    const upid = "UPID:pve2:a:vzdump:";
    const entry = { upid, node: "pve2", status: "job_error", started_at: 1700000000 };
    const base = mockFetch({ history: [{ ...entry, log_unchecked: true }] });
    const jobPath = `/jobs/${JOBS[0].job_ref}`;
    const query = `?upid=${encodeURIComponent(upid)}`;
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith(`${jobPath}/failure`)) {
        return Response.json({ detail: "Die Suche ist unvollständig." }, { status: 409 });
      }
      if (url.endsWith(`${jobPath}/history${query}`)) {
        return Response.json(status === null ? [] : [{ ...entry, status, log_readable: logReadable }]);
      }
      if (url.endsWith(`${jobPath}/failure${query}`) && status === "failed") {
        return Response.json({ what: "Der Gast war gesperrt.", log_readable: true });
      }
      return base(input, init);
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<BackupsPage />);

    fireEvent.click(await screen.findByRole("button", { name: "Verlauf" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Die Suche ist unvollständig.");
    const check = await screen.findByRole("button", { name: /^Sammelprotokoll prüfen/ });
    const run = check.closest("li")!;
    fireEvent.click(check);
    expect(fetchMock).toHaveBeenCalledWith(expect.stringContaining(`/history${query}`), expect.anything());
    await waitFor(() => expect(run).toHaveTextContent(`– ${label} (pve2)`));
    if (message) expect(await within(run).findByText(message)).toBeInTheDocument();
    if (status === "failed") {
      expect(await screen.findByText("Der Gast war gesperrt.")).toBeInTheDocument();
      expect(within(run).getByRole("button", { name: /^Warum ist der Lauf/ })).toHaveAttribute("aria-pressed", "true");
    } else {
      expect(fetchMock).not.toHaveBeenCalledWith(expect.stringContaining(`/failure${query}`), expect.anything());
    }
    if (logReadable) expect(within(run).queryByRole("button", { name: /^Sammelprotokoll prüfen/ })).toBeNull();
    else expect(within(run).getByRole("button", { name: /^Sammelprotokoll prüfen/ })).toBeEnabled();
    expect(screen.queryByText(/Grund nicht lesbar/)).toBeNull();
  });

  it("zeigt ein unlesbares Sammelprotokoll im Verlauf und lässt es erneut prüfen", async () => {
    const upid = "UPID:pve2:a:vzdump:";
    const entry = { upid, node: "pve2", status: "job_error", started_at: 1700000000 };
    const base = mockFetch({ history: [{ ...entry, log_readable: false }] });
    const urlPart = `/jobs/${JOBS[0].job_ref}/history?upid=${encodeURIComponent(upid)}`;
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith(urlPart)) {
        return Response.json([{ ...entry, status: "ok", log_readable: true }]);
      }
      return base(input, init);
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<BackupsPage />);

    fireEvent.click(await screen.findByRole("button", { name: "Verlauf" }));
    const message = await screen.findByText("Das Sammelprotokoll ließ sich nicht lesen.");
    const run = message.closest("li")!;
    fireEvent.click(within(run).getByRole("button", { name: /^Sammelprotokoll prüfen/ }));

    expect(fetchMock).toHaveBeenCalledWith(expect.stringContaining(urlPart), expect.anything());
    await waitFor(() => expect(run).toHaveTextContent("– OK (pve2)"));
    expect(within(run).queryByRole("button", { name: /^Sammelprotokoll prüfen/ })).toBeNull();
    expect(within(run).queryByText("Das Sammelprotokoll ließ sich nicht lesen.")).toBeNull();
  });

  it.each([{ connections: [] }, { connections: [{ name: "pve1", base_url: "https://pve1:8006", enabled: true, has_token: true }] }])(
    "zeigt ohne Sicherungsjobs einen neutralen Leerzustand bei Verbindungen %j",
    async ({ connections }) => {
      vi.stubGlobal("fetch", mockFetch({ jobs: [], connections }));
      render(<BackupsPage />);

      const empty = await screen.findByText("Keine Sicherungsjobs gefunden");
      expect(empty).toHaveClass("opacity-60");
      expect(document.body).not.toHaveTextContent("alle zuletzt erfolgreich");
      expect(document.body).not.toHaveTextContent("0 Job");
      expect(document.querySelector(".text-emerald-300")).toBeNull();
    },
  );

  it.each([1, 2])("zeigt %i erfolgreiche Sicherungsjobs mit passendem Plural", async (count) => {
    const jobs = Array.from({ length: count }, (_, i) => ({ ...JOBS[0], job_ref: `job-${i}`, last_status: "ok" }));
    vi.stubGlobal("fetch", mockFetch({ jobs }));
    render(<BackupsPage />);

    expect(await screen.findByText(`${count} ${count === 1 ? "Sicherungsjob" : "Sicherungsjobs"}: alle zuletzt erfolgreich`)).toBeInTheDocument();
    expect(screen.queryByText("Keine Sicherungsjobs gefunden")).toBeNull();
  });

  it("zeigt bei ausschließlich unerreichbaren Verbindungen keinen Leerzustand oder Erfolg", async () => {
    vi.stubGlobal("fetch", mockFetch({ jobs: [{ ...JOBS[0], last_status: "unreachable", error: "Zeitüberschreitung" }] }));
    render(<BackupsPage />);

    expect(await screen.findByTestId("unreachable")).toHaveTextContent("nicht erreichbar");
    expect(screen.queryByText("Keine Sicherungsjobs gefunden")).toBeNull();
    expect(document.body).not.toHaveTextContent("alle zuletzt erfolgreich");
  });
});

describe("BackupsPage retry()", () => {
  it("sagt gleich oben, dass das Modul nur für Proxmox gedacht ist, und wohin die Sicherung von Nodvard Deck selbst gehört", async () => {
    vi.stubGlobal("fetch", mockFetch());
    render(<BackupsPage />);
    const scope = await screen.findByTestId("backups-scope");
    expect(scope.textContent).toContain("Backup-Jobs deiner Proxmox-Server");
    expect(scope.textContent).toContain("Ohne Proxmox brauchst du dieses Modul nicht");
    expect(scope.textContent).toContain("Einstellungen → System");
  });

  it("fragt vor 'Erneut versuchen' ueber den echten Dialog-Mechanismus nach, nicht window.confirm()", async () => {
    const fetchMock = mockFetch();
    vi.stubGlobal("fetch", fetchMock);
    render(<BackupsPage />);

    fireEvent.click(await screen.findByRole("button", { name: "Erneut versuchen" }));

    await waitFor(() => expect(confirmDialog).toHaveBeenCalledWith(expect.stringContaining("docker")));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledWith(expect.stringContaining("/retry"), expect.anything()));
  });

  it("sagt in der Rückfrage, dass nach der Aufbewahrung des Jobs ältere Sicherungen gelöscht werden können", async () => {
    vi.stubGlobal("fetch", mockFetch());
    render(<BackupsPage />);

    fireEvent.click(await screen.findByRole("button", { name: "Erneut versuchen" }));

    await waitFor(() => expect(confirmDialog).toHaveBeenCalled());
    const message = confirmDialog.mock.calls[0][0];
    expect(message).toContain("Aufbewahrung");
    expect(message).toContain("ältere Sicherungen");
    expect(message).toContain("auch manuelle und die anderer Jobs");
    expect(message).toContain("bleibt alles erhalten");
    expect(message).not.toContain("volles Backup");
  });

  it("bietet bei einem erfolgreichen Backup 'Jetzt sichern' an, nicht 'Erneut versuchen'", async () => {
    const fetchMock = mockFetch({ jobs: [{ ...JOBS[0], last_status: "ok" }] });
    vi.stubGlobal("fetch", fetchMock);
    render(<BackupsPage />);

    const button = await screen.findByRole("button", { name: "Jetzt sichern" });
    expect(screen.queryByRole("button", { name: "Erneut versuchen" })).toBeNull();
    fireEvent.click(button);
    await waitFor(() => expect(fetchMock).toHaveBeenCalledWith(expect.stringContaining("/retry"), expect.anything()));
  });

  it("zeigt waehrend eines laufenden Backups keinen Sicherungs-Knopf", async () => {
    vi.stubGlobal("fetch", mockFetch({ jobs: [{ ...JOBS[0], last_status: "running" }] }));
    render(<BackupsPage />);

    await screen.findByText("Läuft");
    expect(screen.queryByRole("button", { name: "Erneut versuchen" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Jetzt sichern" })).toBeNull();
  });

  it("bricht ab, wenn die Rueckfrage abgelehnt wird", async () => {
    confirmDialog.mockResolvedValue(false);
    const fetchMock = mockFetch();
    vi.stubGlobal("fetch", fetchMock);
    render(<BackupsPage />);

    fireEvent.click(await screen.findByRole("button", { name: "Erneut versuchen" }));

    await waitFor(() => expect(confirmDialog).toHaveBeenCalled());
    expect(fetchMock).not.toHaveBeenCalledWith(expect.stringContaining("/retry"), expect.anything());
  });

  it("bestätigt einen vorgeschlagenen Retry automatisch, wenn der Nutzer die Berechtigung hat", async () => {
    let approved = false;
    vi.stubGlobal("fetch", mockFetch({ onApprove: () => (approved = true) }));
    render(<BackupsPage />);

    fireEvent.click(await screen.findByRole("button", { name: "Erneut versuchen" }));

    await waitFor(() => expect(approved).toBe(true));
    expect(hasPermission).toHaveBeenCalledWith("actions.approve:medium");
    await screen.findByText(/angenommen/);
  });

  it("bestätigt NICHT automatisch ohne die noetige Berechtigung -- verweist auf 'Aktionen'", async () => {
    hasPermission.mockReturnValue(false);
    let approveCalled = false;
    vi.stubGlobal("fetch", mockFetch({ onApprove: () => (approveCalled = true) }));
    render(<BackupsPage />);

    fireEvent.click(await screen.findByRole("button", { name: "Erneut versuchen" }));

    await screen.findByText(/Freigabe durch einen Admin nötig/);
    expect(approveCalled).toBe(false);
  });

  /** Ein großes Backup würde den Backup-Speicher füllen: der Server warnt (409 + space_warning), die Seite fragt
   * nach und schickt erst bei „Trotzdem“ erneut. */
  function mockSpaceWarning(retryBodies: unknown[]) {
    const base = mockFetch();
    return vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/retry") && init?.method === "POST") {
        const body = JSON.parse(String(init.body ?? "{}"));
        retryBodies.push(body);
        if (!body.ignore_space) {
          return new Response(
            JSON.stringify({ detail: "'docker' hat bis zu 532 GB zu sichern, auf Speicher 'backup-pi' sind aber nur noch 146 GB frei.", space_warning: { vmid: "100" } }),
            { status: 409 },
          );
        }
      }
      return base(input, init);
    });
  }

  it("warnt, wenn das Backup nicht auf den Speicher passt, und sendet erst bei 'Trotzdem' erneut", async () => {
    const retryBodies: unknown[] = [];
    vi.stubGlobal("fetch", mockSpaceWarning(retryBodies));
    render(<BackupsPage />);

    fireEvent.click(await screen.findByRole("button", { name: "Erneut versuchen" }));

    await waitFor(() =>
      expect(confirmDialog).toHaveBeenCalledWith(expect.stringContaining("nur noch 146 GB frei"), expect.objectContaining({ confirmLabel: "Trotzdem" })),
    );
    await screen.findByText(/angenommen/);
    expect(retryBodies).toEqual([{}, { ignore_space: true }]);
  });

  it("bricht nach der Platz-Warnung ab, wenn 'Trotzdem' abgelehnt wird", async () => {
    confirmDialog.mockImplementation(async (message: string) => !message.includes("Speicher reicht"));
    const retryBodies: unknown[] = [];
    vi.stubGlobal("fetch", mockSpaceWarning(retryBodies));
    render(<BackupsPage />);

    fireEvent.click(await screen.findByRole("button", { name: "Erneut versuchen" }));

    await waitFor(() => expect(confirmDialog).toHaveBeenCalledTimes(2));
    expect(retryBodies).toEqual([{}]);
    expect(screen.queryByText(/Fehler/)).toBeNull();
  });
});

/** Verbindungen über API/UI verwalten, wie in ProxmoxNodePage.test.tsx; backups hält eine eigene, unabhängige
 * Verbindungsliste. */
describe("BackupsPage ConnectionsPanel", () => {
  it("legt eine neue Verbindung an und fordert danach ein Token an", async () => {
    let created: unknown = null;
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";
      if (url.includes("/ext/backups/jobs") && !url.includes("/history") && !url.includes("/retry")) {
        return new Response(JSON.stringify([]), { status: 200 });
      }
      if (url.endsWith("/ext/backups/connections") && method === "GET") {
        return new Response(JSON.stringify(created ? [created] : []), { status: 200 });
      }
      if (url.endsWith("/ext/backups/connections") && method === "POST") {
        created = { ...JSON.parse(init?.body as string), has_token: false };
        return new Response(JSON.stringify(created), { status: 201 });
      }
      throw new Error(`Unerwarteter Fetch in diesem Test: ${method} ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<BackupsPage />);

    fireEvent.click(await screen.findByRole("button", { name: "+ Neue Verbindung" }));
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "pve2" } });
    fireEvent.change(screen.getByLabelText("Adresse (URL)"), { target: { value: "https://192.168.1.23:8006" } });
    fireEvent.change(screen.getByLabelText("Token-ID"), { target: { value: "root@pam!dashboard" } });
    fireEvent.click(screen.getByRole("button", { name: "Anlegen" }));

    await screen.findByText(/jetzt noch ein Token setzen/);
    expect((created as { name: string }).name).toBe("pve2");
  });

  it("zeigt den Stand des Zertifikats und bietet über „Zertifikat“ das Merken des Fingerabdrucks an", async () => {
    const conn = { name: "pve2", base_url: "https://x:8006", token_id: "t", tls_insecure_skip_verify: true, enabled: true, has_token: true };
    const base = mockFetch({ connections: [conn], jobs: [] });
    const certificateCalls: string[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.endsWith("/ext/backups/connections/pve2/certificate")) {
        certificateCalls.push(init?.method ?? "GET");
        const fingerprint = Array.from({ length: 32 }, () => "AB").join(":");
        return new Response(JSON.stringify({ sha256: fingerprint, trusted: false, stored: null, stored_invalid: false, matches: false }), { status: 200 });
      }
      return base(input, init);
    }));
    render(<BackupsPage />);

    expect(await screen.findByText("wird nicht geprüft")).toBeInTheDocument();
    expect(certificateCalls).toEqual([]);
    fireEvent.click(screen.getByRole("button", { name: "Zertifikat" }));
    expect(await screen.findByRole("button", { name: "Fingerabdruck merken" })).toBeDisabled();
    expect(certificateCalls).toEqual(["GET"]);
  });

  it("schaltet eine Verbindung ueber den Aktiv-Knopf um (unabhaengiges Aktivieren/Deaktivieren)", async () => {
    let lastPatch: unknown = null;
    const conn = { name: "pve2", base_url: "https://x:8006", token_id: "t", tls_insecure_skip_verify: false, enabled: true, has_token: true };
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";
      if (url.includes("/ext/backups/jobs") && !url.includes("/history") && !url.includes("/retry")) {
        return new Response(JSON.stringify([]), { status: 200 });
      }
      if (url.endsWith("/ext/backups/connections") && method === "GET") return new Response(JSON.stringify([conn]), { status: 200 });
      if (url.endsWith("/ext/backups/connections/pve2") && method === "PUT") {
        lastPatch = JSON.parse(init?.body as string);
        return new Response(JSON.stringify({ ...conn, enabled: false }), { status: 200 });
      }
      throw new Error(`Unerwarteter Fetch in diesem Test: ${method} ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<BackupsPage />);

    fireEvent.click(await screen.findByRole("button", { name: "aktiv" }));

    await waitFor(() => expect(lastPatch).toEqual({ enabled: false }));
  });

  it("setzt und ersetzt ein Token über die Einstellungs-Schnittstelle (früher 409 beim zweiten Setzen)", async () => {
    const puts: { label: string; value: string }[] = [];
    const conn = { name: "pve2", base_url: "https://x:8006", token_id: "t", tls_insecure_skip_verify: false, enabled: true, has_token: true };
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";
      if (url.includes("/ext/backups/jobs") && !url.includes("/history") && !url.includes("/retry")) {
        return new Response(JSON.stringify([]), { status: 200 });
      }
      if (url.endsWith("/ext/backups/connections") && method === "GET") return new Response(JSON.stringify([conn]), { status: 200 });
      if (url.endsWith("/extensions/backups/secrets") && method === "PUT") {
        puts.push(JSON.parse(init?.body as string));
        return new Response(null, { status: 204 });
      }
      throw new Error(`Unerwarteter Fetch in diesem Test: ${method} ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    (window.__nodvardDeck.promptDialog as ReturnType<typeof vi.fn>).mockResolvedValue("neues-token");
    render(<BackupsPage />);

    fireEvent.click(await screen.findByRole("button", { name: "Token ersetzen" }));

    await waitFor(() => expect(puts).toEqual([{ label: "backups-token:pve2", value: "neues-token" }]));
    await screen.findByText('Token für "pve2" gesetzt.');
  });

  it("fragt vor dem Entfernen einer Verbindung nach und entfernt sie danach", async () => {
    let deleted = false;
    const order: string[] = [];
    const conn = { name: "pve2", base_url: "https://x:8006", token_id: "t", tls_insecure_skip_verify: false, enabled: true, has_token: true };
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";
      if (url.includes("/ext/backups/jobs") && !url.includes("/history") && !url.includes("/retry")) {
        return new Response(JSON.stringify([]), { status: 200 });
      }
      if (url.endsWith("/ext/backups/connections") && method === "GET") {
        return new Response(JSON.stringify(deleted ? [] : [conn]), { status: 200 });
      }
      if (url.endsWith("/extensions/backups/secrets?label=backups-token%3Apve2") && method === "DELETE") {
        const body = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
        order.push(body.current_password ? "token-mit-passwort" : "token");
        if (!body.current_password) {
          return new Response(JSON.stringify({ detail: "Bitte Passwort.", code: "confirm_required", two_factor: false }), { status: 403 });
        }
        return new Response(null, { status: 204 });
      }
      if (url.endsWith("/ext/backups/connections/pve2") && method === "DELETE") {
        order.push("verbindung");
        deleted = true;
        return new Response(null, { status: 204 });
      }
      throw new Error(`Unerwarteter Fetch in diesem Test: ${method} ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    window.__nodvardDeck.confirmIdentity = vi.fn().mockResolvedValue({ current_password: "pw" });
    render(<BackupsPage />);

    fireEvent.click(await screen.findByRole("button", { name: "Entfernen" }));

    await waitFor(() => expect(window.__nodvardDeck.confirmDialog).toHaveBeenCalledWith(expect.stringContaining("pve2"), expect.anything()));
    await waitFor(() => expect(deleted).toBe(true));
    expect(order).toEqual(["token", "token-mit-passwort", "verbindung"]);
  });

  it("Name mit Leerzeichen am Ende: Umschalten und Entfernen treffen genau diese Verbindung, nicht die gleichnamige", async () => {
    const calls: string[] = [];
    const base = { base_url: "https://x:8006", token_id: "t", tls_insecure_skip_verify: false, enabled: true, has_token: true };
    const conns = [{ ...base, name: "pve1 " }, { ...base, name: "pve1" }];
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";
      if (url.includes("/ext/backups/jobs") && !url.includes("/history") && !url.includes("/retry")) {
        return new Response(JSON.stringify([]), { status: 200 });
      }
      if (url.endsWith("/ext/backups/connections") && method === "GET") return new Response(JSON.stringify(conns), { status: 200 });
      if (method !== "GET") {
        calls.push(`${method} ${url.replace(/^.*\/api\/v1/, "")}`);
        return method === "PUT" ? new Response(JSON.stringify(conns[0]), { status: 200 }) : new Response(null, { status: 204 });
      }
      throw new Error(`Unerwarteter Fetch in diesem Test: ${method} ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<BackupsPage />);

    fireEvent.click((await screen.findAllByRole("button", { name: "aktiv" }))[0]);
    await waitFor(() => expect(calls).toHaveLength(1));
    fireEvent.click((await screen.findAllByRole("button", { name: "Entfernen" }))[0]);
    await waitFor(() => expect(calls).toHaveLength(3));

    expect(calls).toEqual([
      "PUT /ext/backups/connections/pve1%20",
      "DELETE /extensions/backups/secrets?label=backups-token%3Apve1%20",
      "DELETE /ext/backups/connections/pve1%20",
    ]);
  });

  it("sagt, wenn das Token schon gelöscht ist, die Verbindung aber stehen blieb", async () => {
    let tokenDropped = false;
    let readsAfterDrop = 0;
    const order: string[] = [];
    const conn = { name: "pve2", base_url: "https://x:8006", token_id: "t", tls_insecure_skip_verify: false, enabled: true, has_token: true };
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";
      if (url.includes("/ext/backups/jobs") && !url.includes("/history") && !url.includes("/retry")) {
        return new Response(JSON.stringify([]), { status: 200 });
      }
      if (url.endsWith("/ext/backups/connections") && method === "GET") {
        if (tokenDropped) readsAfterDrop += 1;
        return new Response(JSON.stringify([{ ...conn, has_token: !tokenDropped }]), { status: 200 });
      }
      if (url.endsWith("/extensions/backups/secrets?label=backups-token%3Apve2") && method === "DELETE") {
        const body = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
        order.push(body.current_password ? "token-mit-passwort" : "token");
        if (!body.current_password) {
          return new Response(JSON.stringify({ detail: "Bitte Passwort.", code: "confirm_required", two_factor: false }), { status: 403 });
        }
        tokenDropped = true;
        return new Response(null, { status: 204 });
      }
      if (url.endsWith("/ext/backups/connections/pve2") && method === "DELETE") {
        order.push("verbindung");
        return new Response(JSON.stringify({ detail: "Speichern fehlgeschlagen." }), { status: 500 });
      }
      throw new Error(`Unerwarteter Fetch in diesem Test: ${method} ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    window.__nodvardDeck.confirmIdentity = vi.fn().mockResolvedValue({ current_password: "pw" });
    render(<BackupsPage />);

    fireEvent.click(await screen.findByRole("button", { name: "Entfernen" }));

    await waitFor(() => expect(window.__nodvardDeck.confirmDialog).toHaveBeenCalledWith(expect.stringContaining("pve2"), expect.anything()));
    expect(await screen.findByText(/Das Token ist gelöscht, die Verbindung aber noch da: Speichern fehlgeschlagen/)).toBeInTheDocument();
    expect(order).toEqual(["token", "token-mit-passwort", "verbindung"]);
    await waitFor(() => expect(readsAfterDrop).toBeGreaterThan(0));
    const row = (await screen.findByText("fehlt")).closest("tr");
    expect(row?.textContent).toContain("pve2");
    expect(screen.getByRole("button", { name: "Token setzen" })).toBeInTheDocument();
  });

  it("lässt die Verbindung stehen, wenn die Passwort-Rückfrage zum Token abgebrochen wird", async () => {
    let deleted = false;
    const order: string[] = [];
    const conn = { name: "pve2", base_url: "https://x:8006", token_id: "t", tls_insecure_skip_verify: false, enabled: true, has_token: true };
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";
      if (url.includes("/ext/backups/jobs") && !url.includes("/history") && !url.includes("/retry")) {
        return new Response(JSON.stringify([]), { status: 200 });
      }
      if (url.endsWith("/ext/backups/connections") && method === "GET") {
        return new Response(JSON.stringify(deleted ? [] : [conn]), { status: 200 });
      }
      if (url.endsWith("/extensions/backups/secrets?label=backups-token%3Apve2") && method === "DELETE") {
        const body = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
        order.push(body.current_password ? "token-mit-passwort" : "token");
        if (!body.current_password) {
          return new Response(JSON.stringify({ detail: "Bitte Passwort.", code: "confirm_required", two_factor: false }), { status: 403 });
        }
        return new Response(null, { status: 204 });
      }
      if (url.endsWith("/ext/backups/connections/pve2") && method === "DELETE") {
        order.push("verbindung");
        deleted = true;
        return new Response(null, { status: 204 });
      }
      throw new Error(`Unerwarteter Fetch in diesem Test: ${method} ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    window.__nodvardDeck.confirmIdentity = vi.fn().mockResolvedValue(null);
    render(<BackupsPage />);

    fireEvent.click(await screen.findByRole("button", { name: "Entfernen" }));

    await waitFor(() => expect(window.__nodvardDeck.confirmDialog).toHaveBeenCalledWith(expect.stringContaining("pve2"), expect.anything()));
    await waitFor(() => expect(order).toEqual(["token"]));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(deleted).toBe(false);
  });

  it("zeigt Gäste ohne Backup-Job -- und nichts, wenn alles erfasst ist", async () => {
    vi.stubGlobal("fetch", mockFetch({
      unprotected: {
        guests: [
          { connection: "pve2", vmid: "100", name: "docker", host_id: "h1", kind: "VM" },
          { connection: "pve1", vmid: "104", name: "Teleport", host_id: null, kind: "Container" },
        ],
        errors: [{ connection: "alt", error: "nicht erreichbar" }],
      },
    }));
    const { unmount } = render(<BackupsPage />);
    const box = await screen.findByTestId("unprotected");
    expect(box.textContent).toContain("Ohne Backup-Job (2)");
    expect(box.textContent).toContain("docker · VM 100 · pve2");
    expect(box.textContent).toContain("Teleport · Container 104 · pve1");
    expect(box.textContent).toContain("alt: nicht prüfbar (nicht erreichbar)");
    unmount();

    vi.stubGlobal("fetch", mockFetch());
    render(<BackupsPage />);
    await screen.findByText("Proxmox-Backups");
    await waitFor(() => expect(screen.queryByTestId("unprotected")).toBeNull());
  });

  it("zeigt nächsten Lauf, Aufbewahrung und was wirklich auf den Speichern liegt -- auch für Gäste ohne Job", async () => {
    const jobs = [{ ...JOBS[0], next_run_at: 1790281800, retention: "letzte 3" }];
    const fetchMock = mockFetch({
      unprotected: { guests: [{ connection: "pve1", vmid: "104", name: "Teleport", host_id: null, kind: "Container" }], errors: [] },
      inventory: {
        guests: [
          { connection: "pve2", vmid: "100", count: 3, total_size: 11.5e9, newest_at: 1790209802, oldest_at: 1790123402, storages: ["backup-pve1"] },
          { connection: "pve1", vmid: "104", count: 1, total_size: 0.7e9, newest_at: 1788865818, oldest_at: 1788865818, storages: ["backup-pi"] },
        ],
        orphans: [{ connection: "pve2", vmid: "999", kind: "qemu", count: 2, total_size: 5e9, newest_at: 1788298941, oldest_at: 1788298900, storages: ["local"] }],
        errors: [],
      },
    });
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.endsWith("/ext/backups/jobs")) return new Response(JSON.stringify(jobs), { status: 200 });
      return fetchMock(input, init);
    }));
    render(<BackupsPage />);

    const cell = await screen.findByTestId("inventory-pve2--job1--100");
    await waitFor(() => expect(cell.textContent).toContain("3× · neueste"));
    expect(cell.textContent).toContain("11.5 GB (backup-pve1)");
    expect(screen.getByText(/nächster:/)).toBeInTheDocument();
    expect(screen.getByText("behält: letzte 3")).toBeInTheDocument();
    const box = screen.getByTestId("unprotected");
    await waitFor(() => expect(box.textContent).toContain("1× · neueste"));
    expect(box.textContent).toContain("700 MB (backup-pi)");
    expect(screen.getByTestId("orphans").textContent).toContain("VM 999 (gesehen über pve2) · 2× · neueste");
  });

  it("'Bewusst so lassen' fragt nach einer Begründung, 'Wieder warnen' nimmt es zurück", async () => {
    let guests = [
      { connection: "pve2", vmid: "100", name: "docker", host_id: "h1", kind: "VM", acknowledged: false, note: null as string | null },
      { connection: "pve2", vmid: "110", name: "game-win", host_id: "h2", kind: "VM", acknowledged: false, note: null as string | null },
    ];
    const calls: { url: string; method: string; body?: unknown }[] = [];
    const base = mockFetch();
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";
      if (url.includes("/acknowledged")) {
        calls.push({ url, method, body: init?.body ? JSON.parse(init.body as string) : undefined });
        guests = guests.map((g) => (url.includes(`/${g.vmid}/`) ? { ...g, acknowledged: method === "PUT", note: method === "PUT" ? "Risiko bewusst" : null } : g));
        return new Response(null, { status: 204 });
      }
      if (url.endsWith("/ext/backups/unprotected")) return new Response(JSON.stringify({ guests, errors: [] }), { status: 200 });
      return base(input, init);
    }));
    (window.__nodvardDeck.promptDialog as ReturnType<typeof vi.fn>).mockResolvedValue("Risiko bewusst");
    render(<BackupsPage />);

    const box = await screen.findByTestId("unprotected");
    expect(box.textContent).toContain("Ohne Backup-Job (2)");
    fireEvent.click(within(box).getAllByRole("button", { name: "Bewusst so lassen" })[0]);

    const accepted = await screen.findByTestId("unprotected-accepted");
    expect(accepted.textContent).toContain("docker");
    expect(accepted.textContent).toContain("„Risiko bewusst“");
    expect(screen.getByTestId("unprotected").textContent).toContain("Ohne Backup-Job (1)");
    expect(calls[0]).toEqual({ url: "/api/v1/ext/backups/unprotected/pve2/100/acknowledged", method: "PUT", body: { note: "Risiko bewusst" } });

    fireEvent.click(within(accepted).getByRole("button", { name: "Wieder warnen" }));
    await waitFor(() => expect(screen.queryByTestId("unprotected-accepted")).toBeNull());
    expect(calls[1].method).toBe("DELETE");
  });

  it("ohne settings.write keine Entscheidungs-Knöpfe", async () => {
    (window.__nodvardDeck.hasPermission as ReturnType<typeof vi.fn>).mockImplementation((p: string) => p !== "settings.write");
    vi.stubGlobal("fetch", mockFetch({
      unprotected: { guests: [{ connection: "pve2", vmid: "110", name: "game-win", host_id: null, kind: "VM" }], errors: [] },
    }));
    render(<BackupsPage />);
    const box = await screen.findByTestId("unprotected");
    expect(within(box).queryByRole("button", { name: "Bewusst so lassen" })).toBeNull();
  });

  it("Sprung von der Server-Seite (?host=): nur die Jobs dieses Hosts -- ehrlich, wenn keiner ihn erfasst", async () => {
    window.history.replaceState({}, "", "/ext/backups/backups?host=h1");
    try {
      vi.stubGlobal("fetch", mockFetch());
      const { unmount } = render(<BackupsPage />);
      expect((await screen.findByTestId("host-filter")).textContent).toContain("Nur docker");
      expect(screen.getByText("(100)")).toBeInTheDocument();
      unmount();

      window.history.replaceState({}, "", "/ext/backups/backups?host=h-ohne-job");
      render(<BackupsPage />);
      expect(await screen.findByText(/Kein Backup-Job erfasst diesen Server/)).toBeInTheDocument();
      expect(screen.queryByText("(100)")).toBeNull();
      fireEvent.click(screen.getByRole("button", { name: "Filter entfernen" }));
      expect(await screen.findByText("(100)")).toBeInTheDocument();
    } finally {
      window.history.replaceState({}, "", "/");
    }
  });

  it("derselbe Link wirkt wieder, nachdem der Filter hier entfernt wurde", async () => {
    window.history.replaceState({}, "", "/ext/backups/backups?x=1&host=h-ohne-job");
    try {
      vi.stubGlobal("fetch", mockFetch());
      render(<BackupsPage />);
      expect(await screen.findByText(/Kein Backup-Job erfasst diesen Server/)).toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "Filter entfernen" }));
      expect(await screen.findByText("(100)")).toBeInTheDocument();
      expect(window.location.search).toBe("?x=1"); // nur ?host= entfernt

      // Für den Router ist das dieselbe Adresse wie beim Öffnen -- die Seite muss trotzdem filtern.
      navigateTo("/ext/backups/backups?x=1&host=h-ohne-job");
      expect(screen.getByTestId("host-filter")).toBeInTheDocument();
      expect(screen.queryByText("(100)")).toBeNull();

      navigateTo("/ext/backups/backups?host=h1");
      expect(screen.getByTestId("host-filter").textContent).toContain("Nur docker");
      expect(screen.getByText("(100)")).toBeInTheDocument();
    } finally {
      window.history.replaceState({}, "", "/");
    }
  });

  it("Job bearbeiten: nur Änderungen, Warnung bei weniger Aufbewahrung, über das Gate", async () => {
    const posted: unknown[] = [];
    const base = mockFetch();
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/jobs/pve2--job1--100/config")) {
        return new Response(JSON.stringify({ job_id: "job1", schedule: "02:00", enabled: true, storage: "backup-pve1", mode: "snapshot",
          "keep-last": 3, "keep-daily": 0, "keep-weekly": 2, "keep-monthly": 0, "keep-yearly": 0 }), { status: 200 });
      }
      if (url.includes("/jobs/pve2--job1--100/edit")) {
        posted.push(JSON.parse(String(init?.body)));
        return new Response(JSON.stringify({ action_id: "e1", status: "proposed", risk: "high" }), { status: 200 });
      }
      if (url.endsWith("/actions/e1/approve")) {
        return new Response(JSON.stringify({ status: "succeeded", result: { output: "Geändert: Letzte 3 → 1." } }), { status: 200 });
      }
      return base(input, init);
    }));
    const confirm = vi.fn().mockResolvedValue(true);
    window.__nodvardDeck.confirmDialog = confirm;
    render(<BackupsPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Job bearbeiten" }));
    const form = await screen.findByTestId("job-edit-pve2--job1--100");
    expect(form.textContent).toContain("Gilt für alle Gäste dieses Jobs: docker");
    fireEvent.change(within(form).getByLabelText("Letzte"), { target: { value: "1" } });
    expect(form.textContent).toContain("Weniger Aufbewahrung");
    fireEvent.click(within(form).getByRole("button", { name: "Speichern" }));
    await waitFor(() => expect(posted).toEqual([{ changes: { "keep-last": 1 } }]));
    expect(confirm.mock.calls[0][1]).toMatchObject({ danger: true });
    expect(await screen.findByText("Geändert: Letzte 3 → 1.")).toBeInTheDocument();
  });

  it("Job bearbeiten: Gäste anderer Jobs derselben Verbindung zählen nicht mit", async () => {
    const jobs = [
      { ...JOBS[0], job_ref: "pve2--west--nightly--100", job_id: "west--nightly", vmid: "100", name: "docker" },
      { ...JOBS[0], job_ref: "pve2--west--weekly--200", job_id: "west--weekly", vmid: "200", name: "nextcloud" },
    ];
    const base = mockFetch({ jobs });
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/config")) {
        return new Response(JSON.stringify({ job_id: "west--nightly", schedule: "02:00", enabled: true, storage: "backup-pve1", mode: "snapshot",
          "keep-last": 3, "keep-daily": 0, "keep-weekly": 0, "keep-monthly": 0, "keep-yearly": 0 }), { status: 200 });
      }
      return base(input, init);
    }));
    render(<BackupsPage />);
    fireEvent.click((await screen.findAllByRole("button", { name: "Job bearbeiten" }))[0]);
    const form = await screen.findByTestId(`job-edit-${jobs[0].job_ref}`);
    expect(form.textContent).toContain("Gilt für alle Gäste dieses Jobs: docker");
    expect(form.textContent).not.toContain("nextcloud");
  });

  /** Eine tote Verbindung (pve1 aus) versteckt nicht mehr alle anderen Jobs. */
  it("zeigt eine nicht erreichbare Verbindung als Hinweis und die übrigen Jobs normal", async () => {
    const jobs = [
      { job_ref: "", connection: "pve1", vmid: "", name: "Verbindung pve1", host_id: null, node: null, storage: "GET /cluster/backup -> All connection attempts failed",
        schedule: null, enabled: false, last_status: "unreachable", last_run_at: null, error: "GET /cluster/backup -> All connection attempts failed" },
      JOBS[0],
    ];
    const base = mockFetch();
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.endsWith("/ext/backups/jobs")) return new Response(JSON.stringify(jobs), { status: 200 });
      return base(input, init);
    }));
    render(<BackupsPage />);

    const note = await screen.findByTestId("unreachable");
    expect(note.textContent).toContain("Verbindung „pve1“ nicht erreichbar");
    expect(note.textContent).toContain("All connection attempts failed");
    expect(screen.getAllByRole("button", { name: "Erneut versuchen" })).toHaveLength(1);
    expect(screen.getByText("1 Sicherungsjob: 1 ohne bestätigtes erfolgreiches Backup")).toBeInTheDocument();
    expect(screen.getByText("(100)")).toBeInTheDocument();
  });

  it("zeigt beim Laden den Grund vom Server statt nur 'HTTP 409'", async () => {
    const base = mockFetch();
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.endsWith("/ext/backups/jobs")) return new Response(JSON.stringify({ detail: "Keine Verbindung konfiguriert." }), { status: 409 });
      return base(input, init);
    }));
    render(<BackupsPage />);
    expect(await screen.findByText("Fehler: Keine Verbindung konfiguriert.")).toBeInTheDocument();
  });

  /** Aufbewahrung ehrlich zeigen -- "alle behalten" ist nur in Proxmox änderbar,
   * und wer statt der Speicher-Regel eine eigene setzt, wird gewarnt. */
  function mockJobConfig(config: Record<string, unknown>) {
    const base = mockFetch();
    return vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/jobs/pve2--job1--100/config")) {
        return new Response(JSON.stringify({ job_id: "job1", schedule: "02:00", enabled: true, storage: "backup-pve1", mode: "snapshot",
          "keep-last": 0, "keep-daily": 0, "keep-weekly": 0, "keep-monthly": 0, "keep-yearly": 0, ...config }), { status: 200 });
      }
      return base(input, init);
    });
  }

  it("Job bearbeiten: 'alle behalten' sperrt die Aufbewahrung mit Hinweis", async () => {
    vi.stubGlobal("fetch", mockJobConfig({ "keep-all": true }));
    render(<BackupsPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Job bearbeiten" }));
    const form = await screen.findByTestId("job-edit-pve2--job1--100");
    expect(form.textContent).toContain("Behält alle Sicherungen");
    expect(within(form).queryByLabelText("Letzte")).toBeNull();
    expect(within(form).getByLabelText("Zeitplan")).toBeInTheDocument();
  });

  it("Job bearbeiten: eigene Regel statt der des Speichers warnt", async () => {
    vi.stubGlobal("fetch", mockJobConfig({}));
    render(<BackupsPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Job bearbeiten" }));
    const form = await screen.findByTestId("job-edit-pve2--job1--100");
    expect(form.textContent).not.toContain("löscht Proxmox");
    fireEvent.change(within(form).getByLabelText("Letzte"), { target: { value: "2" } });
    expect(form.textContent).toContain("Bisher galt die Aufbewahrung des Speichers");
  });
});

it("390 px: Verbindungen und Sicherungsjobs sind Karten", async () => {
  const connection = { name: "pve2", base_url: "https://" + "server".repeat(24) + ".test:8006", enabled: true, has_token: true };
  vi.stubGlobal("fetch", mockFetch({ connections: [connection] }));
  render(<BackupsPage />);
  await screen.findByRole("button", { name: "Erneut versuchen" });
  const details = screen.getByText("Verbindungen verwalten").closest("details")!;
  details.open = true;
  await cardTable(details.querySelector("table")!, ["Adresse", "Zertifikat", "Token", "Aktiv"], "min-[900px]");
  const jobTable = screen.getByRole("button", { name: "Erneut versuchen" }).closest("table")!;
  expect(within(jobTable).getByRole("button", { name: "Job bearbeiten" }).parentElement).toHaveClass("flex-wrap");
  await cardTable(jobTable, ["Storage", "Zeitplan", "Letzter Status", "Letzter Lauf", "Vorhanden"], "min-[900px]");
}, 30000);
