import { cardTable, mobileBrowserEnabled, withMobilePage } from "../../../../frontend/src/test/mobileLayout";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi, type Mock } from "vitest";

import { navigateTo } from "../../../_shared/frontend/src/testShell";

import { ProxmoxNodePage, shieldUpdatesHref } from "./ProxmoxNodePage";

const HOSTS = [
  { id: "h-vm", name: "docker", display_name: "docker", status: "running", kind: "vm", provider_ref: "pve2/qemu/pve2/100" },
  { id: "h-lxc", name: "docker-lxc", display_name: "docker-lxc", status: "running", kind: "lxc", provider_ref: "pve1/lxc/pve1/100" },
];

const METRICS = { values: { cpu_percent: 12.5, mem_used_bytes: 512 * 1024 * 1024, mem_total_bytes: 2 * 1024 ** 3, uptime_s: 3725 }, sampled_at: "2026-09-19T00:00:00Z" };

/**
 * `POST /hosts/{id}/actions/{type}` liefert bei autonomy.mode=propose (Default) immer `status="proposed"`, nie ein direktes
 * Ergebnis (siehe ActionStatus-Enum); der Mock bildet das nach.
 */
function mockFetch(
  opts: { onAction?: (url: string) => void; onApprove?: (url: string) => void; connections?: unknown[]; approveBody?: unknown; hosts?: unknown[] } = {},
) {
  return vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input.toString();
    const method = init?.method ?? "GET";
    if (url.includes("/ext/proxmox/hosts")) {
      return new Response(JSON.stringify(opts.hosts ?? HOSTS), { status: 200 });
    }
    if (url.includes("/hosts/") && url.includes("/metrics")) {
      return new Response(JSON.stringify(METRICS), { status: 200 });
    }
    if (url.endsWith("/ext/proxmox/connections") && method === "GET") {
      return new Response(JSON.stringify(opts.connections ?? []), { status: 200 });
    }
    if (url.includes("/actions/") && method === "POST" && !url.includes("/approve")) {
      opts.onAction?.(url);
      // Herunterfahren hat mittleres Risiko, alles andere hier hohes (wie capabilities.py).
      const risk = url.includes("/actions/vm.shutdown") ? "medium" : "high";
      return new Response(JSON.stringify({ id: "a1", status: "proposed", risk }), { status: 202 });
    }
    if (url.endsWith("/actions/a1/approve") && method === "POST") {
      opts.onApprove?.(url);
      return new Response(JSON.stringify(opts.approveBody ?? { id: "a1", status: "succeeded" }), { status: 200 });
    }
    throw new Error(`Unerwarteter Fetch in diesem Test: ${method} ${url}`);
  });
}

let confirmDialog: Mock<(message: string, options?: { danger?: boolean }) => Promise<boolean>>;
let hasPermission: Mock<(permission: string) => boolean>;

beforeEach(() => {
  // Reiter stehen in der Adresse (`?tab=`): jeder Test beginnt ohne.
  window.history.replaceState({}, "", "/ext/proxmox/nodes");
  confirmDialog = vi.fn<(message: string, options?: { danger?: boolean }) => Promise<boolean>>().mockResolvedValue(true);
  hasPermission = vi.fn<(permission: string) => boolean>().mockReturnValue(true);
  // Die Kern-Shell (frontend/src/main.tsx) wird hier gestubbt, wie sie jedes Extension-Bundle zur Laufzeit vorfindet.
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

/** Seltene Aktionen liegen unter „Mehr“: wie im Browser erst aufklappen (jsdom zeigte sie auch zugeklappt). */
function openMenus() {
  for (const summary of screen.getAllByText("Mehr")) fireEvent.click(summary);
}

describe("ProxmoxNodePage", () => {
  it("zeigt Aktions-Buttons fuer VM- UND LXC-Hosts (Regressionstest fuer den kind==='vm'-Bug)", async () => {
    vi.stubGlobal("fetch", mockFetch());
    render(<ProxmoxNodePage />);

    await screen.findByText("docker");
    await screen.findByText("docker-lxc");

    // Auch die LXC-Zeile (pve1) hat „Starten“, nicht nur die VM-Zeile.
    expect(screen.getAllByRole("button", { name: "Starten" })).toHaveLength(2);
  });

  it("loest 'Starten' ohne Rueckfrage aus", async () => {
    let calledUrl: string | null = null;
    vi.stubGlobal("fetch", mockFetch({ onAction: (url) => (calledUrl = url) }));
    render(<ProxmoxNodePage />);

    const startButtons = await screen.findAllByRole("button", { name: "Starten" });
    fireEvent.click(startButtons[0]);

    await waitFor(() => expect(calledUrl).toContain("vm.start"));
    expect(confirmDialog).not.toHaveBeenCalled();
  });

  it("startet eine angehaltene VM trotz suspended-Sperre über den Aktionsweg", async () => {
    const onAction = vi.fn();
    vi.stubGlobal("fetch", mockFetch({
      hosts: [{ ...HOSTS[0], status: "down", metadata: { lock: "suspended", template: false } }],
      onAction,
    }));
    render(<ProxmoxNodePage />);

    const row = (await screen.findByText("docker")).closest("tr")!;
    expect(within(row).getByText("Gesperrt: Angehalten")).toBeInTheDocument();
    const start = within(row).getByRole("button", { name: "Starten" });
    expect(start).toBeEnabled();
    fireEvent.click(start);

    await waitFor(() => expect(onAction).toHaveBeenCalledExactlyOnceWith(expect.stringContaining("/hosts/h-vm/actions/vm.start")));
    await screen.findByText("docker: Starten -> abgeschlossen.");
    expect(confirmDialog).not.toHaveBeenCalled();
  });

  it.each([
    ["backup", "Backup"],
    ["suspending", "Anhalten"],
    ["unbekannte-sperre", "unbekannte-sperre"],
    ["__proto__", "__proto__"],
    ["constructor", "constructor"],
  ])("zeigt die Sperre %s und blockiert Starten", async (lock, label) => {
    const onAction = vi.fn();
    vi.stubGlobal("fetch", mockFetch({
      hosts: [{ ...HOSTS[0], status: "down", metadata: { lock } }],
      onAction,
    }));
    render(<ProxmoxNodePage />);

    const start = await screen.findByRole("button", { name: "Starten" });
    expect(screen.getByText(`Gesperrt: ${label}`)).toBeInTheDocument();
    expect(start).toBeDisabled();
    fireEvent.click(start);
    expect(onAction).not.toHaveBeenCalled();
  });

  it("bietet für eine Vorlage auch bei suspended keine Startaktion an", async () => {
    vi.stubGlobal("fetch", mockFetch({
      hosts: [{ ...HOSTS[0], status: "down", metadata: { lock: "suspended", template: true } }],
    }));
    render(<ProxmoxNodePage />);

    const row = (await screen.findByText("docker")).closest("tr")!;
    expect(within(row).getByText("Vorlage")).toBeInTheDocument();
    expect(within(row).queryByRole("button", { name: "Starten" })).not.toBeInTheDocument();
  });

  it("fragt bei 'Hart ausschalten' erst nach, warnt vor Datenverlust und bricht ohne Aktion ab, wenn abgelehnt", async () => {
    // vm.stop zieht in Proxmox virtuell den Stecker: der Knopf warnt davor, statt nur „wirklich stoppen?“ zu fragen.
    confirmDialog.mockResolvedValue(false);
    const fetchMock = mockFetch();
    vi.stubGlobal("fetch", fetchMock);
    render(<ProxmoxNodePage />);

    await screen.findAllByText("Mehr");
    openMenus();
    const stopButtons = screen.getAllByRole("button", { name: "Hart ausschalten" });
    fireEvent.click(stopButtons[0]);

    await waitFor(() => expect(confirmDialog).toHaveBeenCalled());
    expect(confirmDialog.mock.calls[0][0]).toBe('"docker-lxc" wirklich hart ausschalten? Das ist wie Stecker ziehen: nicht gespeicherte Daten gehen verloren.');
    expect(confirmDialog.mock.calls[0][1]).toEqual(expect.objectContaining({ danger: true }));
    expect(fetchMock).not.toHaveBeenCalledWith(expect.stringContaining("/actions/vm.stop"), expect.anything());
  });

  it("'Herunterfahren' ist der normale Knopf: sauberes Herunterfahren mit Rückfrage, 'Hart ausschalten' bleibt als roter Ausweg", async () => {
    // Zweiter Teil: vm.shutdown (/status/shutdown) statt nur hartem Ausschalten.
    const calls: string[] = [];
    vi.stubGlobal("fetch", mockFetch({ onAction: (url) => calls.push(url) }));
    render(<ProxmoxNodePage />);

    const shutdownButtons = await screen.findAllByRole("button", { name: "Herunterfahren" });
    openMenus();
    const hardButtons = screen.getAllByRole("button", { name: "Hart ausschalten" });
    expect(shutdownButtons).toHaveLength(2);
    // Erst die normale Wahl, dann (rot abgesetzt) das harte Ausschalten.
    expect(shutdownButtons[0].compareDocumentPosition(hardButtons[0]) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(hardButtons[0].className).toContain("text-red-300");
    expect(shutdownButtons[0].className).not.toContain("red");

    fireEvent.click(shutdownButtons[0]);

    await waitFor(() => expect(confirmDialog).toHaveBeenCalled());
    expect(confirmDialog.mock.calls[0][0]).toBe('"docker-lxc" sauber herunterfahren? Das Betriebssystem in der VM fährt geordnet herunter.');
    expect(confirmDialog.mock.calls[0][1]).toEqual(expect.objectContaining({ danger: false }));
    await waitFor(() => expect(calls).toHaveLength(1));
    expect(calls[0]).toContain("/hosts/h-lxc/actions/vm.shutdown");
    expect(calls[0]).not.toContain("vm.stop");
    // Mittleres Risiko -> die Seite bestätigt mit der passenden Berechtigung.
    await waitFor(() => expect(hasPermission).toHaveBeenCalledWith("actions.approve:medium"));
    await screen.findByText("docker-lxc: Herunterfahren -> abgeschlossen.");
  });

  it("'Herunterfahren': läuft der Gast nach der Wartezeit noch, steht der Hinweis des Backends auf der Seite", async () => {
    const output = "Herunterfahren angefordert, läuft nach 190s noch (der Gast ist noch nicht aus).";
    vi.stubGlobal(
      "fetch",
      mockFetch({
        approveBody: { id: "a1", status: "succeeded", result: { success: true, output, detail: { task_id: "UPID:x", task_status: "running" } } },
      }),
    );
    render(<ProxmoxNodePage />);

    fireEvent.click((await screen.findAllByRole("button", { name: "Herunterfahren" }))[0]);

    await screen.findByText(`docker-lxc: Herunterfahren -> ${output}`);
    expect(screen.queryByText(/abgeschlossen\./)).not.toBeInTheDocument();
  });

  it("mehrere Gäste nacheinander herunterfahren: jeder Knopf bleibt bis zum eigenen Ende gesperrt, keine Meldung überschreibt die andere", async () => {
    // Herunterfahren dauert bis zu ~190 s -- man startet typischerweise mehrere. Jede
    // Freigabe hängt hier, bis der Test sie beendet.
    const finish: Record<string, () => void> = {};
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";
      if (url.includes("/ext/proxmox/hosts")) return new Response(JSON.stringify(HOSTS), { status: 200 });
      if (url.includes("/metrics")) return new Response(JSON.stringify(METRICS), { status: 200 });
      if (url.endsWith("/ext/proxmox/connections") && method === "GET") return new Response("[]", { status: 200 });
      const start = /\/hosts\/([^/]+)\/actions\/vm\.shutdown$/.exec(url);
      if (start && method === "POST") return new Response(JSON.stringify({ id: `a-${start[1]}`, status: "proposed", risk: "medium" }), { status: 202 });
      const approve = /\/actions\/a-([^/]+)\/approve$/.exec(url);
      if (approve && method === "POST") {
        await new Promise<void>((resolve) => { finish[approve[1]] = resolve; });
        return new Response(JSON.stringify({ id: `a-${approve[1]}`, status: "succeeded" }), { status: 200 });
      }
      throw new Error(`Unerwarteter Fetch in diesem Test: ${method} ${url}`);
    }));
    render(<ProxmoxNodePage />);

    const [first, second] = await screen.findAllByRole("button", { name: "Herunterfahren" });
    fireEvent.click(first);
    await waitFor(() => expect(first).toHaveTextContent("…"));
    // Zweiter Gast, während der erste noch herunterfährt: der erste Knopf bleibt gesperrt.
    fireEvent.click(second);
    await waitFor(() => expect(second).toHaveTextContent("…"));
    expect(first).toBeDisabled();
    expect(first).toHaveTextContent("…");
    expect(Object.keys(finish).sort()).toEqual(["h-lxc", "h-vm"]);

    // Der erste ist zuerst fertig: sein Knopf wird frei, der des zweiten bleibt gesperrt.
    finish["h-lxc"]();
    await screen.findByText("docker-lxc: Herunterfahren -> abgeschlossen.");
    await waitFor(() => expect(first).not.toBeDisabled());
    expect(first).toHaveTextContent("Herunterfahren");
    expect(second).toBeDisabled();
    expect(second).toHaveTextContent("…");

    // Danach der zweite: beide Meldungen stehen nebeneinander da.
    finish["h-vm"]();
    await screen.findByText("docker: Herunterfahren -> abgeschlossen.");
    await waitFor(() => expect(second).not.toBeDisabled());
    expect(screen.getByText("docker-lxc: Herunterfahren -> abgeschlossen.")).toBeInTheDocument();
  });

  it("eine neue Aktion räumt die Meldungen fertiger Aktionen weg, damit keine alten Zeilen stehen bleiben", async () => {
    vi.stubGlobal("fetch", mockFetch());
    render(<ProxmoxNodePage />);

    const [first, second] = await screen.findAllByRole("button", { name: "Starten" });
    fireEvent.click(first);
    await screen.findByText("docker-lxc: Starten -> abgeschlossen.");
    // Die nächste Aktion (anderer Host) beginnt: die Meldung der fertigen verschwindet.
    fireEvent.click(second);
    await screen.findByText("docker: Starten -> abgeschlossen.");
    expect(screen.queryByText("docker-lxc: Starten -> abgeschlossen.")).not.toBeInTheDocument();
  });

  it("'Herunterfahren' ohne Bestätigung im Dialog: nichts wird ausgelöst", async () => {
    confirmDialog.mockResolvedValue(false);
    const fetchMock = mockFetch();
    vi.stubGlobal("fetch", fetchMock);
    render(<ProxmoxNodePage />);

    fireEvent.click((await screen.findAllByRole("button", { name: "Herunterfahren" }))[0]);

    await waitFor(() => expect(confirmDialog).toHaveBeenCalled());
    expect(fetchMock).not.toHaveBeenCalledWith(expect.stringContaining("/actions/vm.shutdown"), expect.anything());
  });

  it("bestätigt einen eigenen Vorschlag automatisch, wenn der Nutzer die Berechtigung hat", async () => {
    let approved = false;
    vi.stubGlobal("fetch", mockFetch({ onApprove: () => (approved = true) }));
    render(<ProxmoxNodePage />);

    const stopButtons = await screen.findAllByRole("button", { name: "Hart ausschalten" });
    fireEvent.click(stopButtons[0]);

    await waitFor(() => expect(approved).toBe(true));
    expect(hasPermission).toHaveBeenCalledWith("actions.approve:high");
    await screen.findByText(/abgeschlossen/);
  });

  it("bestätigt NICHT automatisch ohne die noetige Berechtigung -- verweist auf 'Aktionen'", async () => {
    hasPermission.mockReturnValue(false);
    let approveCalled = false;
    vi.stubGlobal("fetch", mockFetch({ onApprove: () => (approveCalled = true) }));
    render(<ProxmoxNodePage />);

    const stopButtons = await screen.findAllByRole("button", { name: "Hart ausschalten" });
    fireEvent.click(stopButtons[0]);

    await screen.findByText(/Freigabe durch einen Admin nötig/);
    expect(approveCalled).toBe(false);
  });

  it("zeigt echte Live-Metriken beim Aufklappen einer VM-Zeile", async () => {
    vi.stubGlobal("fetch", mockFetch());
    render(<ProxmoxNodePage />);

    const toggle = (await screen.findAllByLabelText("Details anzeigen"))[0];
    fireEvent.click(toggle);

    await screen.findByText("12.5 %");
    expect(screen.getByText(/512.*MB.*\/.*2 GB/)).toBeInTheDocument();
  });

  it("gruppiert Hosts nach Proxmox-Verbindung (Multi-Instanz)", async () => {
    vi.stubGlobal("fetch", mockFetch());
    render(<ProxmoxNodePage />);

    await screen.findByText("docker"); // warten, bis geladen ist
    const headings = screen.getAllByRole("heading", { level: 3 }).map((h) => h.textContent);
    expect(headings).toEqual(["pve1", "pve2"]);
  });
});

/** Verbindungen über die Oberfläche verwalten (`ConnectionsPanel`). */
describe("ProxmoxNodePage ConnectionsPanel", () => {
  it("legt eine neue Verbindung an und fordert danach ein Token an", async () => {
    let created: unknown = null;
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";
      if (url.includes("/ext/proxmox/hosts")) return new Response(JSON.stringify([]), { status: 200 });
      if (url.endsWith("/ext/proxmox/connections") && method === "GET") {
        return new Response(JSON.stringify(created ? [created] : []), { status: 200 });
      }
      if (url.endsWith("/ext/proxmox/connections") && method === "POST") {
        created = { ...JSON.parse(init?.body as string), has_token: false };
        return new Response(JSON.stringify(created), { status: 201 });
      }
      throw new Error(`Unerwarteter Fetch in diesem Test: ${method} ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<ProxmoxNodePage />);

    fireEvent.click(await screen.findByRole("button", { name: "+ Neue Verbindung" }));
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "pve2" } });
    fireEvent.change(screen.getByLabelText("Adresse (URL)"), { target: { value: "https://192.168.1.23:8006" } });
    fireEvent.change(screen.getByLabelText("Token-ID"), { target: { value: "root@pam!dashboard" } });
    fireEvent.click(screen.getByRole("button", { name: "Anlegen" }));

    await screen.findByText(/jetzt noch ein Token setzen/);
    expect((created as { name: string }).name).toBe("pve2");
    await screen.findByText("pve2");
  });

  it("zeigt nach einem Zertifikatswechsel über „Zertifikat“ den neuen Fingerabdruck zum Bestätigen", async () => {
    const old = Array.from({ length: 32 }, () => "AB").join(":");
    const fresh = Array.from({ length: 32 }, () => "CD").join(":");
    const conn = {
      name: "pve2", base_url: "https://x:8006", token_id: "t", tls_insecure_skip_verify: false, enabled: true, has_token: true,
      tls_fingerprint_sha256: old, tls_fingerprint_invalid: false,
    };
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";
      if (url.includes("/ext/proxmox/hosts")) return new Response(JSON.stringify([]), { status: 200 });
      if (url.endsWith("/ext/proxmox/connections") && method === "GET") return new Response(JSON.stringify([conn]), { status: 200 });
      if (url.endsWith("/ext/proxmox/connections/pve2/certificate") && method === "GET") {
        return new Response(JSON.stringify({ sha256: fresh, trusted: false, stored: old, stored_invalid: false, matches: false }), { status: 200 });
      }
      throw new Error(`Unerwarteter Fetch in diesem Test: ${method} ${url}`);
    }));
    render(<ProxmoxNodePage />);

    expect(await screen.findByText("Fingerabdruck gemerkt")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Zertifikat" }));
    expect(await screen.findByTestId("certificate-changed")).toBeInTheDocument();
    expect(screen.getByLabelText("Fingerabdruck des Servers")).toHaveTextContent(fresh);
    expect(screen.getByRole("button", { name: "Neuen Fingerabdruck bestätigen" })).toBeDisabled();
  });

  it("setzt ein Token ueber promptDialog, nie ueber ein Textfeld", async () => {
    let tokenValue: string | null = null;
    let tokenBody: { label: string; value: string } | null = null;
    const conn = { name: "pve2", base_url: "https://x:8006", token_id: "t", tls_insecure_skip_verify: false, enabled: true, has_token: false };
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";
      if (url.includes("/ext/proxmox/hosts")) return new Response(JSON.stringify([]), { status: 200 });
      if (url.endsWith("/ext/proxmox/connections") && method === "GET") return new Response(JSON.stringify([conn]), { status: 200 });
      if (url.endsWith("/extensions/proxmox/secrets") && method === "PUT") {
        tokenBody = JSON.parse(init?.body as string);
        tokenValue = tokenBody!.value;
        return new Response(null, { status: 204 });
      }
      throw new Error(`Unerwarteter Fetch in diesem Test: ${method} ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    window.__nodvardDeck.promptDialog = vi.fn().mockResolvedValue("geheimes-token");
    render(<ProxmoxNodePage />);

    fireEvent.click(await screen.findByRole("button", { name: "Token setzen" }));

    await waitFor(() => expect(tokenValue).toBe("geheimes-token"));
    expect(tokenBody).toEqual({ label: "proxmox-token:pve2", value: "geheimes-token" });
    expect(screen.queryByRole("textbox", { name: /token/i })).not.toBeInTheDocument();
  });

  it("ersetzt ein vorhandenes Token (Knopf „Token ersetzen“, früher 409 beim zweiten Setzen)", async () => {
    let put: { label: string; value: string } | null = null;
    const conn = { name: "pve2", base_url: "https://x:8006", token_id: "t", tls_insecure_skip_verify: false, enabled: true, has_token: true };
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";
      if (url.includes("/ext/proxmox/hosts")) return new Response(JSON.stringify([]), { status: 200 });
      if (url.endsWith("/ext/proxmox/connections") && method === "GET") return new Response(JSON.stringify([conn]), { status: 200 });
      if (url.endsWith("/extensions/proxmox/secrets") && method === "PUT") {
        put = JSON.parse(init?.body as string);
        return new Response(null, { status: 204 });
      }
      throw new Error(`Unerwarteter Fetch in diesem Test: ${method} ${url}`);
    }));
    window.__nodvardDeck.promptDialog = vi.fn().mockResolvedValue("neues-token");
    render(<ProxmoxNodePage />);

    fireEvent.click(await screen.findByRole("button", { name: "Token ersetzen" }));

    await waitFor(() => expect(put).toEqual({ label: "proxmox-token:pve2", value: "neues-token" }));
    await screen.findByText('Token für "pve2" gesetzt.');
  });

  it("schaltet eine Verbindung ueber den Aktiv-Knopf um (unabhaengiges Aktivieren/Deaktivieren)", async () => {
    let lastPatch: unknown = null;
    const conn = { name: "pve2", base_url: "https://x:8006", token_id: "t", tls_insecure_skip_verify: false, enabled: true, has_token: true };
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";
      if (url.includes("/ext/proxmox/hosts")) return new Response(JSON.stringify([]), { status: 200 });
      if (url.endsWith("/ext/proxmox/connections") && method === "GET") return new Response(JSON.stringify([conn]), { status: 200 });
      if (url.endsWith("/ext/proxmox/connections/pve2") && method === "PUT") {
        lastPatch = JSON.parse(init?.body as string);
        return new Response(JSON.stringify({ ...conn, enabled: false }), { status: 200 });
      }
      throw new Error(`Unerwarteter Fetch in diesem Test: ${method} ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<ProxmoxNodePage />);

    fireEvent.click(await screen.findByRole("button", { name: "aktiv" }));

    await waitFor(() => expect(lastPatch).toEqual({ enabled: false }));
  });

  it("fragt vor dem Entfernen einer Verbindung nach und entfernt sie danach", async () => {
    let deleted = false;
    const order: string[] = [];
    const conn = { name: "pve2", base_url: "https://x:8006", token_id: "t", tls_insecure_skip_verify: false, enabled: true, has_token: true };
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";
      if (url.includes("/ext/proxmox/hosts")) return new Response(JSON.stringify([]), { status: 200 });
      if (url.endsWith("/ext/proxmox/connections") && method === "GET") {
        return new Response(JSON.stringify(deleted ? [] : [conn]), { status: 200 });
      }
      if (url.endsWith("/extensions/proxmox/secrets?label=proxmox-token%3Apve2") && method === "DELETE") {
        const body = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
        order.push(body.current_password ? "token-mit-passwort" : "token");
        if (!body.current_password) {
          return new Response(JSON.stringify({ detail: "Bitte Passwort.", code: "confirm_required", two_factor: false }), { status: 403 });
        }
        return new Response(null, { status: 204 });
      }
      if (url.endsWith("/ext/proxmox/connections/pve2") && method === "DELETE") {
        order.push("verbindung");
        deleted = true;
        return new Response(null, { status: 204 });
      }
      throw new Error(`Unerwarteter Fetch in diesem Test: ${method} ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    window.__nodvardDeck.confirmIdentity = vi.fn().mockResolvedValue({ current_password: "pw" });
    render(<ProxmoxNodePage />);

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
      if (url.includes("/ext/proxmox/hosts")) return new Response(JSON.stringify([]), { status: 200 });
      if (url.endsWith("/ext/proxmox/connections") && method === "GET") return new Response(JSON.stringify(conns), { status: 200 });
      if (method !== "GET") {
        calls.push(`${method} ${url.replace(/^.*\/api\/v1/, "")}`);
        return method === "PUT" ? new Response(JSON.stringify(conns[0]), { status: 200 }) : new Response(null, { status: 204 });
      }
      throw new Error(`Unerwarteter Fetch in diesem Test: ${method} ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<ProxmoxNodePage />);

    fireEvent.click((await screen.findAllByRole("button", { name: "aktiv" }))[0]);
    await waitFor(() => expect(calls).toHaveLength(1));
    fireEvent.click((await screen.findAllByRole("button", { name: "Entfernen" }))[0]);
    await waitFor(() => expect(calls).toHaveLength(3));

    expect(calls).toEqual([
      "PUT /ext/proxmox/connections/pve1%20",
      "DELETE /extensions/proxmox/secrets?label=proxmox-token%3Apve1%20",
      "DELETE /ext/proxmox/connections/pve1%20",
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
      if (url.includes("/ext/proxmox/hosts")) return new Response(JSON.stringify([]), { status: 200 });
      if (url.endsWith("/ext/proxmox/connections") && method === "GET") {
        if (tokenDropped) readsAfterDrop += 1;
        return new Response(JSON.stringify([{ ...conn, has_token: !tokenDropped }]), { status: 200 });
      }
      if (url.endsWith("/extensions/proxmox/secrets?label=proxmox-token%3Apve2") && method === "DELETE") {
        const body = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
        order.push(body.current_password ? "token-mit-passwort" : "token");
        if (!body.current_password) {
          return new Response(JSON.stringify({ detail: "Bitte Passwort.", code: "confirm_required", two_factor: false }), { status: 403 });
        }
        tokenDropped = true;
        return new Response(null, { status: 204 });
      }
      if (url.endsWith("/ext/proxmox/connections/pve2") && method === "DELETE") {
        order.push("verbindung");
        return new Response(JSON.stringify({ detail: "Speichern fehlgeschlagen." }), { status: 500 });
      }
      throw new Error(`Unerwarteter Fetch in diesem Test: ${method} ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    window.__nodvardDeck.confirmIdentity = vi.fn().mockResolvedValue({ current_password: "pw" });
    render(<ProxmoxNodePage />);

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
      if (url.includes("/ext/proxmox/hosts")) return new Response(JSON.stringify([]), { status: 200 });
      if (url.endsWith("/ext/proxmox/connections") && method === "GET") {
        return new Response(JSON.stringify(deleted ? [] : [conn]), { status: 200 });
      }
      if (url.endsWith("/extensions/proxmox/secrets?label=proxmox-token%3Apve2") && method === "DELETE") {
        const body = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
        order.push(body.current_password ? "token-mit-passwort" : "token");
        if (!body.current_password) {
          return new Response(JSON.stringify({ detail: "Bitte Passwort.", code: "confirm_required", two_factor: false }), { status: 403 });
        }
        return new Response(null, { status: 204 });
      }
      if (url.endsWith("/ext/proxmox/connections/pve2") && method === "DELETE") {
        order.push("verbindung");
        deleted = true;
        return new Response(null, { status: 204 });
      }
      throw new Error(`Unerwarteter Fetch in diesem Test: ${method} ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    window.__nodvardDeck.confirmIdentity = vi.fn().mockResolvedValue(null);
    render(<ProxmoxNodePage />);

    fireEvent.click(await screen.findByRole("button", { name: "Entfernen" }));

    await waitFor(() => expect(window.__nodvardDeck.confirmDialog).toHaveBeenCalledWith(expect.stringContaining("pve2"), expect.anything()));
    await waitFor(() => expect(order).toEqual(["token"]));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(deleted).toBe(false);
  });

  it.each([true, false])("Alte Tokens: Löschbefehle nur nach Backup-Prüfung (%s)", async (backupsChecked) => {
    const conn = { name: "pve2", base_url: "https://x:8006", token_id: "nodvard@pve!deck-3", tls_insecure_skip_verify: true, enabled: true, has_token: true };
    const calls: string[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";
      calls.push(`${method} ${url}`);
      if (url.includes("/ext/proxmox/hosts")) return new Response(JSON.stringify([]), { status: 200 });
      if (url.endsWith("/ext/proxmox/connections") && method === "GET") return new Response(JSON.stringify([conn]), { status: 200 });
      if (url.endsWith("/ext/proxmox/connections/pve2/old-tokens") && method === "GET") {
        return new Response(JSON.stringify({
          connection: "pve2", user: "nodvard@pve", backups_checked: backupsChecked, privsep_off: ["nodvard@pve!voll"],
          tokens: [
            { token_id: "nodvard@pve!deck", name: "deck", privsep: true, command: "pveum user token remove nodvard@pve deck" },
            { token_id: "nodvard@pve!deck-2", name: "deck-2", privsep: true, command: "pveum user token remove nodvard@pve deck-2" },
          ],
        }), { status: 200 });
      }
      throw new Error(`Unerwarteter Fetch in diesem Test: ${method} ${url}`);
    }));
    render(<ProxmoxNodePage />);

    fireEvent.click(await screen.findByRole("button", { name: "Alte Tokens" }));
    expect(await screen.findByText(/Ohne Privilegientrennung/)).toHaveTextContent("nodvard@pve!voll");
    if (backupsChecked) {
      expect(screen.getByLabelText("Befehle zum Löschen").textContent).toBe(
        "pveum user token remove nodvard@pve deck\npveum user token remove nodvard@pve deck-2",
      );
    } else {
      expect(screen.getByText(/Deck konnte die Token-IDs/)).toBeInTheDocument();
      expect(screen.queryByLabelText("Befehle zum Löschen")).not.toBeInTheDocument();
    }
    expect(calls.filter((c) => !c.startsWith("GET "))).toEqual([]);
  });
  it("Konsole: Link auf die Kern-Konsole nur fuer laufende Gaeste", async () => {
    // Echte Statuswerte aus der Discovery ("up"/"down", HostStatus), nicht "running".
    const hosts = [
      { ...HOSTS[0], status: "up" },
      { ...HOSTS[1], status: "down" },
    ];
    const base = mockFetch();
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        if (url.includes("/ext/proxmox/hosts")) return new Response(JSON.stringify(hosts), { status: 200 });
        return base(input, init);
      }),
    );
    render(<ProxmoxNodePage />);
    await screen.findByText("docker-lxc");

    const link = screen.getByRole("link", { name: "Konsole" });
    expect(link.getAttribute("href")).toBe("/console/h-vm");
    expect(link.getAttribute("target")).toBe("_blank");
    // Gestoppter Container: kein Link, nur ein deaktivierter Hinweis.
    expect(screen.getAllByText("Konsole")).toHaveLength(2);
    expect(screen.getAllByRole("link", { name: "Konsole" })).toHaveLength(1);
  });

  it("bietet nur die Knoepfe an, die zum Zustand passen, und zeigt VM/LXC statt vm/lxc", async () => {
    const hosts = [
      { ...HOSTS[0], status: "up" },
      { ...HOSTS[1], status: "down" },
    ];
    const base = mockFetch();
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        if (url.includes("/ext/proxmox/hosts")) return new Response(JSON.stringify(hosts), { status: 200 });
        return base(input, init);
      }),
    );
    render(<ProxmoxNodePage />);
    await screen.findByText("docker-lxc");

    const vmRow = screen.getByText("docker").closest("tr")!;
    const lxcRow = screen.getByText("docker-lxc").closest("tr")!;
    const names = (row: HTMLElement) => [...row.querySelectorAll("button")].map((b) => b.textContent);
    // Laufende VM: kein "Starten"; gestoppter Container: weder Ausschalten noch Neustarten.
    // Das harte Ausschalten steht als Ausweg ganz hinten, "Herunterfahren" ist die normale Wahl.
    expect(names(vmRow)).toEqual(["▸", "Herunterfahren", "Neustarten", "Snapshot anlegen", "Hart ausschalten"]);
    expect(names(lxcRow)).toEqual(["▸", "Starten", "Snapshot anlegen"]);
    // Direkt in der Zeile nur Starten/Herunterfahren, der Rest unter „Mehr“.
    const menu = (id: string) => [...screen.getByTestId(`more-${id}`).querySelectorAll("button")].map((b) => b.textContent);
    expect(menu("h-vm")).toEqual(["Neustarten", "Snapshot anlegen", "Hart ausschalten"]);
    expect(menu("h-lxc")).toEqual(["Snapshot anlegen"]);
    expect(vmRow.textContent).toContain("VM");
    expect(lxcRow.textContent).toContain("LXC");
  });

  function richFetch(calls: { url: string; method: string; body?: unknown }[]) {
    const hosts = [
      { id: "h-node", name: "pve-pve2-pve2", display_name: "Proxmox-Knoten pve2", status: "up", kind: "hypervisor", provider_ref: "pve2/node/pve2" },
      { ...HOSTS[0], status: "up" },
    ];
    const storage = {
      pools: [
        {
          id: "pve2/pve2/local", connection: "pve2", node: "pve2", storage: "local", type: "dir",
          content_labels: ["ISO-Images", "VM-Disks"], shared: false, total: 100 * 1024 ** 3, used: 46 * 1024 ** 3,
          used_percent: 46.4, tone: "good",
          volumes: [{ volid: "local:102/vm-102-disk-0.qcow2", vmid: "102", name: "Zabbix", size: 45 * 1024 ** 3 }],
          other: { backup: { label: "Backups", count: 3, size: 17 * 1024 ** 3 } },
        },
      ],
      errors: [],
    };
    return vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";
      calls.push({ url, method, body: init?.body ? JSON.parse(init.body as string) : undefined });
      if (url.includes("/ext/proxmox/hosts")) return new Response(JSON.stringify(hosts), { status: 200 });
      if (url.endsWith("/ext/proxmox/storage")) return new Response(JSON.stringify(storage), { status: 200 });
      if (url.endsWith("/ext/proxmox/updates")) {
        return new Response(JSON.stringify({
          nodes: [
            {
              connection: "pve2", node: "pve2", error: null, count: 2, badge: "2 Updates", tone: "warn",
              summary: "2 Updates verfügbar, darunter ein neuer Kernel (danach Neustart nötig)",
              pve_version: "9.2.20", running_kernel: "7.0.14-16-pve", reboot_pending: false, last_check: 1790213570, last_check_ok: true,
              packages: [
                { package: "proxmox-kernel-7.0.14-19-pve-signed", title: "Proxmox Kernel Image (signed)", old_version: null, version: "7.0.14-19", new_package: true },
                { package: "pve-firewall", title: "Proxmox VE Firewall", old_version: "6.0.5", version: "6.0.6", new_package: false },
              ],
            },
            { connection: "pve1", node: "pve1", error: null, count: 0, badge: "aktuell", tone: "good", summary: "Auf dem neuesten Stand", packages: [] },
          ],
          errors: [],
        }), { status: 200 });
      }
      if (url.includes("/ext/proxmox/tasks?")) {
        const withConsole = url.includes("include_console=true");
        const base = { connection: "pve2", node: "pve2", guest_id: null, guest_name: null, user: "root@pam", endtime: null };
        const tasks = [
          ...(withConsole ? [{ ...base, upid: "UPID:pve2:5", type: "vncproxy", type_label: "Konsole geöffnet", guest_id: "100", guest_name: "docker", user: "root@pam!dashboard", status: "OK", running: false, ok: true, starttime: 1790000500, duration_s: 60 }] : []),
          { ...base, upid: "UPID:pve2:4", type: "vzdump", type_label: "Backup", guest_id: "102", guest_name: "Zabbix", status: null, running: true, ok: null, starttime: 1790000400, duration_s: null },
          { ...base, upid: "UPID:pve2:3", type: "qmstart", type_label: "VM gestartet", guest_id: "100", guest_name: "docker", status: "OK", running: false, ok: true, starttime: 1790000300, duration_s: 4 },
          { ...base, upid: "UPID:pve2:2", type: "stopall", type_label: "Alle Gäste gestoppt (Knoten fährt herunter)", status: "unexpected status", running: false, ok: false, starttime: 1790000200, duration_s: 125 },
          // Andere Verbindung -- darf nicht in der "pve2"-Gruppe landen.
          { ...base, connection: "pve1", node: "pve1", upid: "UPID:pve1:1", type: "startall", type_label: "Alle Gäste gestartet (Knotenstart)", status: "OK", running: false, ok: true, starttime: 1790000100, duration_s: 2 },
        ];
        return new Response(JSON.stringify({ tasks, errors: [] }), { status: 200 });
      }
      if (url.includes("/ext/proxmox/tasks/pve2/pve2/log?upid=")) {
        return new Response(JSON.stringify({ lines: ["starting VM 100", "TASK OK"] }), { status: 200 });
      }
      if (url.endsWith("/ext/proxmox/connections")) return new Response("[]", { status: 200 });
      if (url.endsWith("/hosts/h-node/tools")) return new Response("[]", { status: 200 });
      if (url.includes("/metrics")) return new Response(JSON.stringify(METRICS), { status: 200 });
      if (url.includes("/ext/proxmox/nodes/h-node/health")) {
        return new Response(JSON.stringify({
          cpu_model: "AMD Ryzen 9 7940HS w/ Radeon 780M Graphics", cpu_cores: 8, cpu_threads: 16,
          loadavg: [0.22, 0.2, 0.29], io_wait_percent: 1.4,
          mem_total: 14 * 1024 ** 3, mem_available: 2 * 1024 ** 3, swap_total: 8 * 1024 ** 3, swap_used: 1024 ** 3,
          rootfs_total: 100 * 1024 ** 3, rootfs_used: 46 * 1024 ** 3, ksm_shared: 1024 ** 3, uptime_s: 3 * 86400 + 5 * 3600,
          pve_version: "9.2.20", kernel: "7.0.14-16-pve", boot_mode: "EFI", disks_error: null,
          disks: [
            { devpath: "/dev/nvme0n1", model: "Example NVMe 1TB", summary: "NVMe · 1.0 TB · 97 % Restlebensdauer · 34 °C", badge: "gesund", tone: "good", power_on_hours: 12345 },
            { devpath: "/dev/sdb", model: "Alte Platte", summary: "HDD · 2.0 TB", badge: "SMART: FAILED", tone: "danger", power_on_hours: null },
          ],
          zfs: [{ name: "rpool", badge: "DEGRADED", tone: "warn", summary: "eingeschränkt – eine Platte fehlt oder ist defekt, die Redundanz ist weg · 120 GB von 960 GB belegt" }],
          zfs_error: null,
        }), { status: 200 });
      }
      if (url.includes("/ext/proxmox/guests/h-vm/details")) {
        return new Response(JSON.stringify({
          kind: "qemu", cores: 4, sockets: 1, cpu_type: "x86-64-v2-AES", memory_mb: 3072, balloon_mb: 2048, swap_mb: null,
          os: "Linux", onboot: true, startup_order: 4, bios: "SeaBIOS", machine: "q35", agent_enabled: true, agent_responding: false,
          running: true, tags: [], passthrough: ["hostpci0: 0000:01:00"], other_ips: [],
          disks: [
            { slot: "scsi0", kind: "disk", storage: "local-lvm", volume: "vm-103-disk-0", size: "102G", mountpoint: null },
            { slot: "scsi1", kind: "disk", storage: "local-lvm", volume: "vm-103-disk-1", size: "1536M", mountpoint: null },
            { slot: "ide2", kind: "cdrom", storage: "local", volume: "iso/debian-13.6.0-amd64-netinst.iso", size: "755M", mountpoint: null },
            { slot: "unused0", kind: "unused", storage: "local-lvm", volume: "vm-103-disk-9", size: null, mountpoint: null },
          ],
          networks: [
            { slot: "net0", name: null, model: "virtio", mac: "BC:24:11:2B:6C:40", bridge: "vmbr0", vlan: null, firewall: true, configured_ip: null, link_down: false, ips: [] },
          ],
        }), { status: 200 });
      }
      if (url.includes("/ext/proxmox/guests/h-vm/snapshots")) {
        return new Response(JSON.stringify([
          { name: "vor-update", description: "Vor dem Update", snaptime: 1790000000, parent: null, with_ram: true },
        ]), { status: 200 });
      }
      if (url.includes("/actions/vm.config_set") && method === "POST") {
        return new Response(JSON.stringify({ id: "a1", status: "proposed", risk: "medium" }), { status: 202 });
      }
      if (url.includes("/actions/vm.snapshot_") && method === "POST") {
        return new Response(JSON.stringify({ id: "a1", status: "proposed", risk: "high" }), { status: 202 });
      }
      if (url.endsWith("/actions/a1/approve")) return new Response(JSON.stringify({ id: "a1", status: "succeeded" }), { status: 200 });
      throw new Error(`Unerwarteter Fetch in diesem Test: ${method} ${url}`);
    });
  }

  it.each(["Starten", "Hardware ändern", "Zurückrollen", "Löschen", "Mehr"])(
    "zeigt die Beispiel-Gastdetails ohne die Aktion %s",
    async (action) => {
      const base = richFetch([]);
      vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const res = await base(input, init);
        if (!String(input).includes("/ext/proxmox/hosts")) return res;
        const hosts = await res.json();
        return new Response(JSON.stringify(hosts.map((host: { id: string }) => host.id === "h-vm"
          ? { ...host, status: "down", provider_ext_id: null, metadata: { demo_fixture: "guest" } }
          : host)));
      }));
      render(<ProxmoxNodePage />);

      const row = (await screen.findByText("docker")).closest("tr")!;
      fireEvent.click(within(row).getByRole("button", { name: "Details anzeigen" }));
      expect(await screen.findByTestId("details-h-vm")).toHaveTextContent("4 vCPU");
      expect(await screen.findByTestId("snapshots-h-vm")).toHaveTextContent("vor-update");
      expect(screen.queryByRole("button", { name: action })).not.toBeInTheDocument();
      if (action === "Mehr") expect(within(row).queryByText("Mehr")).not.toBeInTheDocument();
    },
  );

  it("formatiert Speicher und Gast-RAM mit Komma und ohne unnötige Nachkommastelle", async () => {
    const base = richFetch([]);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const res = await base(input, init);
      if (String(input).endsWith("/ext/proxmox/storage")) {
        const body = await res.json();
        body.pools[0].used = 46.5 * 1024 ** 3;
        return new Response(JSON.stringify(body));
      }
      if (String(input).includes("/guests/h-vm/details")) {
        return new Response(JSON.stringify({ ...await res.json(), memory_mb: 3584 }));
      }
      return res;
    }));
    render(<ProxmoxNodePage />);
    fireEvent.click(await screen.findByRole("tab", { name: "Speicher" }));
    expect(await screen.findByText(/46,5 GB/)).toHaveTextContent("46,5 GB / 100 GB");
    fireEvent.click(screen.getByRole("tab", { name: "VMs & LXC" }));
    fireEvent.click(screen.getByRole("button", { name: "Details anzeigen" }));
    expect(await screen.findByTestId("details-h-vm")).toHaveTextContent("3,5 GB, Ballooning ab 2 GB");
  });

  it.each([
    { template: true, lock: null, label: "Vorlage" },
    { template: false, lock: "snapshot", label: "Gesperrt: Snapshot" },
    { template: false, lock: "__proto__", label: "Gesperrt: __proto__" },
  ])("erkennt $label auch aus frisch geladenen Gastdetails", async ({ template, lock, label }) => {
    const base = richFetch([]);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const res = await base(input, init);
      if (!String(input).includes("/guests/h-vm/details")) return res;
      return new Response(JSON.stringify({ ...await res.json(), template, lock }));
    }));
    render(<ProxmoxNodePage />);
    fireEvent.click(await screen.findByRole("button", { name: "Details anzeigen" }));
    const details = await screen.findByTestId("details-h-vm");
    expect(within(details).getByText(label)).toBeInTheDocument();
    const edit = within(details).getByRole("button", { name: "Hardware ändern" });
    if (lock) expect(edit).toBeDisabled();
    else expect(edit).toBeEnabled();
  });

  it.each(["WARNINGS", "WARNINGS: 2"])("zeigt %s als Warnung und behält echte Fehler rot", async (status) => {
    const base = richFetch([]);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const res = await base(input, init);
      if (!String(input).includes("/ext/proxmox/tasks?")) return res;
      const body = await res.json();
      body.tasks.push({ ...body.tasks[1], upid: "warn", status, ok: false });
      return new Response(JSON.stringify(body));
    }));
    render(<ProxmoxNodePage />);
    fireEvent.click(await screen.findByRole("tab", { name: /Aufgaben/ }));
    const warning = await screen.findByTestId("task-warn");
    expect(within(warning).getByText(/Warnung/)).toHaveClass("text-amber-300");
    expect(within(warning).getByText(/Warnung/)).not.toHaveClass("text-red-300");
    expect(screen.getByText("unexpected status")).toHaveClass("text-red-300");
    expect(within(screen.getByTestId("task-UPID:pve2:3")).getByText("OK")).toHaveClass("text-emerald-300");
    expect(within(screen.getByTestId("task-UPID:pve2:4")).getByText("läuft")).toHaveClass("text-amber-300");
  });

  it.each([null, ""])("behauptet bei fehlendem Aufgabenstatus %s keinen Fehler", async (status) => {
    const base = richFetch([]);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const res = await base(input, init);
      if (!String(input).includes("/ext/proxmox/tasks?")) return res;
      const body = await res.json();
      body.tasks.push({ ...body.tasks[1], upid: "unknown", status, ok: false });
      return new Response(JSON.stringify(body));
    }));
    render(<ProxmoxNodePage />);
    fireEvent.click(await screen.findByRole("tab", { name: /Aufgaben/ }));
    const row = await screen.findByTestId("task-unknown");
    expect(within(row).getByText("unbekannt")).not.toHaveClass("text-red-300");
  });

  it("zeigt einen ausgefallenen Knoten rot als nicht erreichbar und gestoppte Gäste weiter grau", async () => {
    const base = richFetch([]);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const res = await base(input, init);
      if (!String(input).includes("/ext/proxmox/hosts")) return res;
      const hosts = await res.json();
      hosts.forEach((h: { status: string }) => { h.status = "down"; });
      return new Response(JSON.stringify(hosts));
    }));
    render(<ProxmoxNodePage />);
    expect(await screen.findByText("(Knoten) · nicht erreichbar")).toHaveClass("text-red-300");
    const guest = screen.getByText("docker").closest("tr")!;
    expect(within(guest).getAllByText("gestoppt")).toHaveLength(2);
    expect(within(guest).getByRole("cell", { name: "gestoppt" })).toHaveClass("opacity-60");
  });

  it.each(["vm", "lxc"])("erkennt %s-Vorlagen in der Liste und bietet keine Startaktion an", async (kind) => {
    const base = richFetch([]);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const res = await base(input, init);
      if (!String(input).includes("/ext/proxmox/hosts")) return res;
      const hosts = await res.json();
      hosts[1] = { ...hosts[1], kind, status: "down", metadata: { template: true } };
      return new Response(JSON.stringify(hosts));
    }));
    render(<ProxmoxNodePage />);
    const row = (await screen.findByText("docker")).closest("tr")!;
    expect(within(row).getByText("Vorlage")).toBeInTheDocument();
    expect(within(row).queryByRole("button", { name: "Starten" })).toBeNull();
    expect(within(row).queryByRole("button", { name: "Snapshot anlegen" })).toBeNull();
    fireEvent.click(within(row).getByRole("button", { name: "Details anzeigen" }));
    expect(await screen.findByRole("button", { name: "Hardware ändern" })).toBeEnabled();
    const snapshots = await screen.findByTestId("snapshots-h-vm");
    expect(within(snapshots).getByRole("button", { name: "Zurückrollen" })).toBeDisabled();
    expect(within(snapshots).getByRole("button", { name: "Löschen" })).toBeDisabled();
  });

  it.each(["vm", "lxc"])("zeigt die %s-Sperre und sperrt Aktionen", async (kind) => {
    const base = richFetch([]);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const res = await base(input, init);
      if (!String(input).includes("/ext/proxmox/hosts")) return res;
      const hosts = await res.json();
      hosts[1] = { ...hosts[1], kind, metadata: { lock: "backup" } };
      return new Response(JSON.stringify(hosts));
    }));
    render(<ProxmoxNodePage />);
    const row = (await screen.findByText("docker")).closest("tr")!;
    expect(within(row).getByText("Gesperrt: Backup")).toBeInTheDocument();
    expect(within(row).getByRole("button", { name: "Herunterfahren" })).toBeDisabled();
    fireEvent.click(within(row).getByText("Mehr"));
    expect(within(row).getByRole("button", { name: "Hart ausschalten" })).toBeDisabled();
    fireEvent.click(within(row).getByRole("button", { name: "Details anzeigen" }));
    expect(await screen.findByRole("button", { name: "Hardware ändern" })).toBeDisabled();
    const snapshots = await screen.findByTestId("snapshots-h-vm");
    expect(within(snapshots).getByRole("button", { name: "Zurückrollen" })).toBeDisabled();
    expect(within(snapshots).getByRole("button", { name: "Löschen" })).toBeDisabled();
  });

  it.each([
    { kind: "vm", status: "down", action: "Starten" },
    { kind: "vm", status: "up", action: "Herunterfahren" },
    { kind: "lxc", status: "down", action: "Starten" },
    { kind: "lxc", status: "up", action: "Herunterfahren" },
  ])("gibt $action für $kind nach Ende der Sperre auf der offenen Seite wieder frei", async ({ kind, status, action }) => {
    const base = richFetch([]);
    let lock: string | null = "backup";
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const res = await base(input, init);
      if (String(input).includes("/ext/proxmox/hosts")) {
        const hosts = await res.json();
        hosts[1] = { ...hosts[1], kind, status, metadata: { lock } };
        return new Response(JSON.stringify(hosts));
      }
      if (String(input).includes("/guests/h-vm/details")) {
        return new Response(JSON.stringify({ ...await res.json(), kind: kind === "vm" ? "qemu" : "lxc", lock }));
      }
      return res;
    });
    vi.stubGlobal("fetch", fetchMock);
    vi.useFakeTimers();
    let unmount: (() => void) | undefined;
    try {
      await act(async () => { ({ unmount } = render(<ProxmoxNodePage />)); });
      const row = screen.getByText("docker").closest("tr")!;
      fireEvent.click(within(row).getByRole("button", { name: "Details anzeigen" }));
      await act(async () => {});
      expect(within(row).getByRole("button", { name: action })).toBeDisabled();
      expect(screen.getByRole("button", { name: "Hardware ändern" })).toBeDisabled();
      const snapshots = screen.getByTestId("snapshots-h-vm");
      expect(within(snapshots).getByRole("button", { name: "Zurückrollen" })).toBeDisabled();
      expect(within(snapshots).getByRole("button", { name: "Löschen" })).toBeDisabled();
      expect(screen.getAllByText("Gesperrt: Backup")).toHaveLength(2);

      fireEvent.click(screen.getByRole("tab", { name: "Speicher" }));
      lock = null;
      await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
      fireEvent.click(screen.getByRole("tab", { name: "VMs & LXC" }));

      expect(within(row).getByRole("button", { name: action })).toBeEnabled();
      expect(screen.getByRole("button", { name: "Hardware ändern" })).toBeEnabled();
      expect(within(snapshots).getByRole("button", { name: "Zurückrollen" })).toBeEnabled();
      expect(within(snapshots).getByRole("button", { name: "Löschen" })).toBeEnabled();
      expect(screen.queryByText("Gesperrt: Backup")).not.toBeInTheDocument();

      unmount?.();
      const calls = fetchMock.mock.calls.length;
      await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
      expect(fetchMock).toHaveBeenCalledTimes(calls);
    } finally {
      unmount?.();
      vi.useRealTimers();
    }
  });

  it("aktualisiert offene Gastdetails auch wenn die Hostliste vorübergehend ausfällt", async () => {
    const base = richFetch([]);
    let listUnavailable = false;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (listUnavailable && url.includes("/hosts?tag=proxmox")) return new Response("{}", { status: 503 });
      const res = await base(input, init);
      if (!url.includes("/guests/h-vm/details")) return res;
      return new Response(JSON.stringify({ ...await res.json(), lock: listUnavailable ? "backup" : null }));
    }));
    vi.useFakeTimers();
    let unmount: (() => void) | undefined;
    try {
      await act(async () => { ({ unmount } = render(<ProxmoxNodePage />)); });
      const row = within(screen.getByText("docker").closest("tr")!);
      fireEvent.click(row.getByRole("button", { name: "Details anzeigen" }));
      await act(async () => {});
      expect(row.getByRole("button", { name: "Herunterfahren" })).toBeEnabled();

      listUnavailable = true;
      await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
      expect(row.getByRole("button", { name: "Herunterfahren" })).toBeDisabled();
    } finally {
      unmount?.();
      vi.useRealTimers();
    }
  });

  it.each([16_000, 46_000])("zeigt langsame Gastdetails nach %i ms und fasst weitere Aktualisierungen zusammen", async (delay) => {
    const base = richFetch([]);
    let lock: string | null = "backup";
    let detailLoads = 0;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const res = await base(input, init);
      if (!String(input).includes("/guests/h-vm/details")) return res;
      const body = { ...await res.json(), lock };
      detailLoads += 1;
      await new Promise((resolve) => setTimeout(resolve, delay));
      return new Response(JSON.stringify(body));
    }));
    vi.useFakeTimers();
    let unmount: (() => void) | undefined;
    async function advance(ms: number) {
      for (let elapsed = 0; elapsed < ms; elapsed += 1000) {
        await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
      }
    }
    try {
      await act(async () => { ({ unmount } = render(<ProxmoxNodePage />)); });
      fireEvent.click(screen.getByRole("button", { name: "Details anzeigen" }));
      await act(async () => {});
      expect(screen.getByText("Lade Details …")).toBeInTheDocument();
      expect(detailLoads).toBe(1);

      await advance(delay);
      expect(screen.getByTestId("details-h-vm")).toHaveTextContent("Gesperrt: Backup");
      expect(screen.getByRole("button", { name: "Hardware ändern" })).toBeDisabled();
      expect(detailLoads).toBe(2);

      lock = null;
      await advance(2 * delay);
      expect(screen.getByTestId("details-h-vm")).not.toHaveTextContent("Gesperrt: Backup");
      expect(screen.getByRole("button", { name: "Hardware ändern" })).toBeEnabled();
      expect(detailLoads).toBe(4);

      unmount?.();
      await advance(2 * delay);
      expect(detailLoads).toBe(4);
    } finally {
      unmount?.();
      vi.useRealTimers();
    }
  });

  it("sperrt und entsperrt Gastaktionen anhand der Live-Details bei abweichender Liste", async () => {
    const base = richFetch([]);
    let listLock: string | null = null;
    let detailLock: string | null = "backup";
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const res = await base(input, init);
      const url = String(input);
      if (url.includes("/ext/proxmox/hosts")) {
        const hosts = await res.json();
        return new Response(JSON.stringify(hosts.map((host: { id: string }) => host.id === "h-vm"
          ? { ...host, metadata: { lock: listLock } }
          : host)));
      }
      if (url.includes("/guests/h-vm/details")) {
        return new Response(JSON.stringify({ ...await res.json(), lock: detailLock }));
      }
      return res;
    }));
    vi.useFakeTimers();
    let unmount: (() => void) | undefined;
    try {
      await act(async () => { ({ unmount } = render(<ProxmoxNodePage />)); });
      const row = screen.getByText("docker").closest("tr")!;
      fireEvent.click(within(row).getByRole("button", { name: "Details anzeigen" }));
      await act(async () => {});
      const shutdown = within(row).getByRole("button", { name: "Herunterfahren" });
      const snapshots = within(screen.getByTestId("snapshots-h-vm"));
      const rollback = snapshots.getByRole("button", { name: "Zurückrollen" });
      const remove = snapshots.getByRole("button", { name: "Löschen" });
      const edit = screen.getByRole("button", { name: "Hardware ändern" });
      for (const button of [shutdown, rollback, remove, edit]) expect(button).toBeDisabled();
      expect(within(row).getByText("Gesperrt: Backup")).toBeInTheDocument();

      listLock = "backup";
      detailLock = null;
      await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
      for (const button of [shutdown, rollback, remove, edit]) expect(button).toBeEnabled();
      expect(screen.queryByText("Gesperrt: Backup")).not.toBeInTheDocument();

      fireEvent.click(within(row).getByRole("button", { name: "Details einklappen" }));
      expect(shutdown).toBeEnabled();
    } finally {
      unmount?.();
      vi.useRealTimers();
    }
  });

  it("übernimmt aus verspäteten Details nur den neueren Teil des Gastzustands", async () => {
    const base = richFetch([]);
    let listed = { template: false, lock: null as string | null, observed_at: 10, observation: { source: "deck", order: 1 } };
    let respond!: () => void;
    let detailRequests = 0;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const res = await base(input, init);
      if (url.includes("/ext/proxmox/hosts")) {
        const [node, vm] = await res.json();
        return new Response(JSON.stringify([node, { ...vm, metadata: listed }]));
      }
      if (url.includes("/guests/h-vm/details")) {
        if (++detailRequests > 1) return new Response("{}", { status: 503 });
        await new Promise<void>((resolve) => { respond = resolve; });
        return new Response(JSON.stringify({
          ...await res.json(), template: true, lock: "backup", observed_at: 40,
          template_observation: { source: "deck", order: 2 }, lock_observation: { source: "deck", order: 4 },
        }));
      }
      return res;
    }));
    vi.useFakeTimers();
    let unmount: (() => void) | undefined;
    try {
      await act(async () => { ({ unmount } = render(<ProxmoxNodePage />)); });
      const row = within(screen.getByText("docker").closest("tr")!);
      fireEvent.click(row.getByRole("button", { name: "Details anzeigen" }));
      await act(async () => {});

      listed = { ...listed, observed_at: 30, observation: { source: "deck", order: 3 } };
      await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
      await act(async () => { respond(); });

      expect(row.getByRole("button", { name: "Herunterfahren" })).toBeDisabled();
      expect(row.getByText("Gesperrt: Backup")).toBeInTheDocument();
    } finally {
      unmount?.();
      vi.useRealTimers();
    }
  });

  it.each([
    { name: "verspätete Details", listLock: null, detailLock: "backup", listTime: 30, detailTime: 40, lateDetails: true },
    { name: "zurückgestellte Uhr", listLock: "backup", detailLock: null, listTime: 60, detailTime: 110, lateDetails: false },
  ])("bevorzugt den neuesten Sperrgrund ($name)", async ({
    listLock, detailLock, listTime, detailTime, lateDetails,
  }) => {
    const calls: { url: string; method: string; body?: unknown }[] = [];
    const base = richFetch(calls);
    let detailRequests = 0;
    let refreshed = false;
    let respond!: () => void;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const res = await base(input, init);
      if (url.includes("/ext/proxmox/hosts")) {
        const [node, vm] = await res.json();
        return new Response(JSON.stringify([node, { ...vm, metadata: {
          lock: refreshed ? listLock : "backup", observed_at: refreshed ? listTime : 10,
          observation: { source: "deck", order: refreshed ? 3 : 1 },
        } }]));
      }
      if (url.includes("/guests/h-vm/details")) {
        if (++detailRequests > 1) return new Response("{}", { status: 503 });
        await new Promise<void>((resolve) => { respond = resolve; });
        return new Response(JSON.stringify({ ...await res.json(), lock: detailLock, observed_at: detailTime,
          lock_observation: { source: "deck", order: 2 },
        }));
      }
      return res;
    }));
    vi.useFakeTimers();
    let unmount: (() => void) | undefined;
    try {
      await act(async () => { ({ unmount } = render(<ProxmoxNodePage />)); });
      const row = within(screen.getByText("docker").closest("tr")!);
      const shutdown = row.getByRole("button", { name: "Herunterfahren" });
      expect(shutdown).toBeDisabled();
      fireEvent.click(row.getByRole("button", { name: "Details anzeigen" }));
      await act(async () => {});

      let confirm!: (ok: boolean) => void;
      if (!lateDetails) {
        await act(async () => { respond(); });
        expect(shutdown).toBeEnabled();
        fireEvent.click(row.getByRole("button", { name: "Details einklappen" }));
        confirmDialog.mockImplementationOnce(() => new Promise<boolean>((resolve) => { confirm = resolve; }));
        fireEvent.click(shutdown);
      }
      refreshed = true;
      await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
      if (lateDetails) {
        expect(shutdown).toBeEnabled();
        await act(async () => { respond(); });
        fireEvent.click(row.getByRole("button", { name: "Details einklappen" }));
        expect(shutdown).toBeEnabled();
      } else {
        await act(async () => { confirm(true); });
        expect(shutdown).toBeDisabled();
        expect(calls.some(({ method }) => method === "POST")).toBe(false);
      }
    } finally {
      unmount?.();
      vi.useRealTimers();
    }
  });

  it.each([
    { switchGuest: false, restarted: false },
    { switchGuest: true, restarted: false },
    { switchGuest: false, restarted: true },
  ])("übernimmt eine erneut beobachtete Backup-Sperre bei geschlossenen Details ($switchGuest, $restarted)", async ({ switchGuest, restarted }) => {
    const calls: { url: string; method: string; body?: unknown }[] = [];
    const base = richFetch(calls);
    let listObservedAt = 10;
    let detailObservedAt = 30;
    let listSource = "vor-neustart";
    let detailSource = listSource;
    let detailLock: string | null = null;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes("/guests/h-lxc/details")) return new Response("{}", { status: 503 });
      const res = await base(input, init);
      if (url.includes("/ext/proxmox/hosts")) {
        const [node, vm] = await res.json();
        return new Response(JSON.stringify([
          node, { ...vm, metadata: {
            lock: "backup", observed_at: listObservedAt,
            ...(restarted && { observation: { source: listSource, order: listObservedAt } }),
          } }, { ...HOSTS[1], status: "up" },
        ]));
      }
      if (url.includes("/guests/h-vm/details")) {
        return new Response(JSON.stringify({
          ...await res.json(), lock: detailLock, observed_at: detailObservedAt,
          ...(restarted && { lock_observation: { source: detailSource, order: detailObservedAt } }),
        }));
      }
      return res;
    }));
    let confirm!: (ok: boolean) => void;
    confirmDialog.mockImplementationOnce(() => new Promise<boolean>((resolve) => { confirm = resolve; }));
    vi.useFakeTimers();
    let unmount: (() => void) | undefined;
    try {
      await act(async () => { ({ unmount } = render(<ProxmoxNodePage />)); });
      const row = within(screen.getByText("docker").closest("tr")!);
      const shutdown = row.getByRole("button", { name: "Herunterfahren" });
      expect(shutdown).toBeDisabled();
      fireEvent.click(row.getByRole("button", { name: "Details anzeigen" }));
      await act(async () => {});
      expect(shutdown).toBeEnabled();

      const other = within(screen.getByText("docker-lxc").closest("tr")!);
      fireEvent.click(switchGuest
        ? other.getByRole("button", { name: "Details anzeigen" })
        : row.getByRole("button", { name: "Details einklappen" }));
      expect(screen.queryByTestId("details-h-vm")).not.toBeInTheDocument();

      await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
      expect(shutdown).toBeEnabled();
      listObservedAt = 20;
      await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
      expect(shutdown).toBeEnabled();
      fireEvent.click(shutdown);
      expect(confirmDialog).toHaveBeenCalledTimes(1);

      listObservedAt = restarted ? 5 : 40;
      if (restarted) listSource = "nach-neustart";
      await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
      await act(async () => { confirm(true); });
      expect(shutdown).toBeDisabled();
      expect(row.getByText("Gesperrt: Backup")).toBeInTheDocument();
      expect(other.getByRole("button", { name: "Herunterfahren" })).toBeEnabled();
      expect(calls.some(({ method }) => method === "POST")).toBe(false);
      expect(calls.filter(({ url }) => url.includes("/guests/h-vm/details"))).toHaveLength(1);

      if (restarted) {
        detailSource = listSource;
        detailObservedAt = 6;
        detailLock = "backup";
      }
      fireEvent.click(row.getByRole("button", { name: "Details anzeigen" }));
      await act(async () => {});
      expect(screen.getByTestId("details-h-vm")).toHaveTextContent("Gesperrt: Backup");
      expect(shutdown).toBeDisabled();

      detailObservedAt = 50;
      detailLock = null;
      await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
      expect(shutdown).toBeEnabled();
    } finally {
      unmount?.();
      vi.useRealTimers();
    }
  });

  it.each([false, true])("merkt die Sperre bei geschlossenen Details (Gastwechsel: %s)", async (switchGuest) => {
    const calls: { url: string; method: string; body?: unknown }[] = [];
    const base = richFetch(calls);
    let listLock: string | undefined;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes("/guests/h-lxc/details")) return new Response("{}", { status: 503 });
      const res = await base(input, init);
      if (url.includes("/ext/proxmox/hosts")) {
        const [node, vm] = await res.json();
        return new Response(JSON.stringify([
          node, { ...vm, metadata: listLock ? { lock: listLock } : undefined }, { ...HOSTS[1], status: "up" },
        ]));
      }
      if (url.includes("/guests/h-vm/details")) {
        return new Response(JSON.stringify({ ...await res.json(), lock: "backup" }));
      }
      return res;
    }));
    vi.useFakeTimers();
    let unmount: (() => void) | undefined;
    try {
      await act(async () => { ({ unmount } = render(<ProxmoxNodePage />)); });
      const row = within(screen.getByText("docker").closest("tr")!);
      const other = within(screen.getByText("docker-lxc").closest("tr")!);
      fireEvent.click(row.getByRole("button", { name: "Details anzeigen" }));
      await act(async () => {});
      const shutdown = row.getByRole("button", { name: "Herunterfahren" });
      expect(shutdown).toBeDisabled();

      fireEvent.click(switchGuest
        ? other.getByRole("button", { name: "Details anzeigen" })
        : row.getByRole("button", { name: "Details einklappen" }));
      await act(async () => {});
      expect(screen.queryByTestId("details-h-vm")).not.toBeInTheDocument();
      expect(row.getByText("Gesperrt: Backup")).toBeInTheDocument();
      expect(shutdown).toBeDisabled();
      expect(other.getByRole("button", { name: "Herunterfahren" })).toBeEnabled();

      await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
      expect(shutdown).toBeDisabled();
      fireEvent.click(shutdown);
      expect(confirmDialog).not.toHaveBeenCalled();
      expect(calls.some(({ method }) => method === "POST")).toBe(false);

      listLock = "snapshot";
      await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
      expect(row.getByText("Gesperrt: Snapshot")).toBeInTheDocument();
      listLock = undefined;
      await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
      expect(shutdown).toBeEnabled();
    } finally {
      unmount?.();
      vi.useRealTimers();
    }
  });

  it("verwirft eine verspätete Gästeabfrage nach dem Start eines Gasts", async () => {
    const base = richFetch([]);
    let hostLoads = 0;
    let started = false;
    let finishPoll!: () => void;
    const poll = new Promise<void>((resolve) => { finishPoll = resolve; });
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/actions/vm.start") && init?.method === "POST") {
        return new Response(JSON.stringify({ id: "a1", status: "proposed", risk: "medium" }), { status: 202 });
      }
      const res = await base(input, init);
      if (url.endsWith("/actions/a1/approve")) started = true;
      if (!url.includes("/ext/proxmox/hosts")) return res;
      const status = started ? "up" : "down";
      if (++hostLoads === 2) await poll;
      const hosts = await res.json();
      return new Response(JSON.stringify(hosts.map((host: { id: string }) => host.id === "h-vm"
        ? { ...host, status }
        : host)));
    }));
    vi.useFakeTimers();
    let unmount: (() => void) | undefined;
    try {
      await act(async () => { ({ unmount } = render(<ProxmoxNodePage />)); });
      const row = within(screen.getByText("docker").closest("tr")!);
      await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
      expect(hostLoads).toBe(2);
      fireEvent.click(row.getByRole("button", { name: "Starten" }));
      await act(async () => {});
      expect(hostLoads).toBe(3);
      expect(row.getByRole("button", { name: "Herunterfahren" })).toBeEnabled();
      await act(async () => { finishPoll(); });
      expect(row.getByRole("button", { name: "Herunterfahren" })).toBeEnabled();
      expect(row.queryByRole("button", { name: "Starten" })).not.toBeInTheDocument();
    } finally {
      finishPoll();
      unmount?.();
      vi.useRealTimers();
    }
  });

  it.each(["Liste", "Details"])("sperrt ein offenes Hardwareformular anhand der %s und erhält Eingaben", async (source) => {
    const calls: { url: string; method: string; body?: unknown }[] = [];
    const base = richFetch(calls);
    let lock: string | null = null;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const res = await base(input, init);
      const url = String(input);
      if (source === "Details" && url.includes("/guests/h-vm/details")) {
        return new Response(JSON.stringify({ ...await res.json(), lock }));
      }
      if (source !== "Liste" || !url.includes("/ext/proxmox/hosts")) return res;
      const hosts = await res.json();
      return new Response(JSON.stringify(hosts.map((host: { id: string }) => host.id === "h-vm"
        ? { ...host, metadata: { lock } }
        : host)));
    }));
    let confirm!: (ok: boolean) => void;
    confirmDialog.mockImplementationOnce(() => new Promise<boolean>((resolve) => { confirm = resolve; }));
    vi.useFakeTimers();
    let unmount: (() => void) | undefined;
    try {
      await act(async () => { ({ unmount } = render(<ProxmoxNodePage />)); });
      fireEvent.click(screen.getByRole("button", { name: "Details anzeigen" }));
      await act(async () => {});
      fireEvent.click(screen.getByRole("button", { name: "Hardware ändern" }));
      const form = screen.getByTestId("edit-h-vm");
      const cores = within(form).getByLabelText("Kerne");
      const save = within(form).getByRole("button", { name: "Speichern" });
      fireEvent.change(cores, { target: { value: "6" } });
      fireEvent.click(save);
      expect(confirmDialog).toHaveBeenCalledTimes(1);

      lock = "backup";
      await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
      expect(save).toBeDisabled();
      await act(async () => { confirm(true); });
      fireEvent.submit(form);
      await act(async () => {});
      expect(confirmDialog).toHaveBeenCalledTimes(1);
      expect(calls.some((c) => c.url.includes("/actions/vm.config_set"))).toBe(false);
      expect(cores).toHaveValue(6);

      lock = null;
      await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
      expect(save).toBeEnabled();
      expect(cores).toHaveValue(6);
    } finally {
      unmount?.();
      vi.useRealTimers();
    }
  });

  it("behält Hardware-Eingaben beim regelmäßigen Nachladen", async () => {
    const calls: { url: string; method: string; body?: unknown }[] = [];
    const base = richFetch(calls);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const res = await base(input, init);
      if (!String(input).includes("/guests/h-vm/details")) return res;
      const loads = calls.filter((c) => c.url.includes("/guests/h-vm/details")).length;
      return new Response(JSON.stringify({ ...await res.json(), memory_mb: loads === 1 ? 3072 : 4096 }));
    }));
    vi.useFakeTimers();
    let unmount: (() => void) | undefined;
    try {
      await act(async () => { ({ unmount } = render(<ProxmoxNodePage />)); });
      fireEvent.click(screen.getByRole("button", { name: "Details anzeigen" }));
      await act(async () => {});
      fireEvent.click(screen.getByRole("button", { name: "Hardware ändern" }));
      fireEvent.change(screen.getByLabelText("Kerne"), { target: { value: "6" } });
      const detailsCalls = () => calls.filter((c) => c.url.includes("/guests/h-vm/details")).length;
      expect(detailsCalls()).toBe(1);

      await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
      await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });

      expect(calls.filter((c) => c.url.includes("/ext/proxmox/hosts"))).toHaveLength(3);
      expect(detailsCalls()).toBe(3);
      expect(screen.getByLabelText("Kerne")).toHaveValue(6);
      fireEvent.click(screen.getByRole("button", { name: "Speichern" }));
      await act(async () => {});
      const post = calls.find((c) => c.method === "POST" && c.url.endsWith("/actions/vm.config_set"));
      expect(post?.body).toHaveProperty("payload.changes", { cores: 6 });
    } finally {
      unmount?.();
      vi.useRealTimers();
    }
  });

  it("erholt sich nach einem fehlgeschlagenen Abgleich und behält die aufgeklappten Details", async () => {
    const base = richFetch([]);
    let failRefresh = false;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).includes("/ext/proxmox/hosts") && failRefresh) {
        return new Response(JSON.stringify({ detail: "Vorübergehend nicht erreichbar" }), { status: 503 });
      }
      return base(input, init);
    }));
    vi.useFakeTimers();
    let unmount: (() => void) | undefined;
    try {
      await act(async () => { ({ unmount } = render(<ProxmoxNodePage />)); });
      fireEvent.click(screen.getByRole("button", { name: "Details anzeigen" }));
      await act(async () => {});
      const details = screen.getByTestId("details-h-vm");

      failRefresh = true;
      await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
      expect(screen.getByTestId("load-error")).toHaveTextContent("Vorübergehend nicht erreichbar");
      expect(screen.getByTestId("details-h-vm")).toBe(details);

      failRefresh = false;
      await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
      expect(screen.queryByTestId("load-error")).not.toBeInTheDocument();
      expect(screen.getByTestId("details-h-vm")).toBe(details);
    } finally {
      unmount?.();
      vi.useRealTimers();
    }
  });

  it("hält bei suspended alle Aktionen außer Starten gesperrt", async () => {
    const base = richFetch([]);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const res = await base(input, init);
      if (!String(input).includes("/ext/proxmox/hosts")) return res;
      const hosts = await res.json();
      hosts[1] = { ...hosts[1], status: "unknown", metadata: { lock: "suspended" } };
      return new Response(JSON.stringify(hosts));
    }));
    render(<ProxmoxNodePage />);

    const row = (await screen.findByText("docker")).closest("tr")!;
    expect(within(row).getByRole("button", { name: "Starten" })).toBeEnabled();
    expect(within(row).getByRole("button", { name: "Herunterfahren" })).toBeDisabled();
    fireEvent.click(within(row).getByText("Mehr"));
    for (const name of ["Neustarten", "Snapshot anlegen", "Hart ausschalten"]) {
      expect(within(row).getByRole("button", { name })).toBeDisabled();
    }
    fireEvent.click(within(row).getByRole("button", { name: "Details anzeigen" }));
    expect(await screen.findByRole("button", { name: "Hardware ändern" })).toBeDisabled();
    const snapshots = await screen.findByTestId("snapshots-h-vm");
    expect(within(snapshots).getByRole("button", { name: "Zurückrollen" })).toBeDisabled();
    expect(within(snapshots).getByRole("button", { name: "Löschen" })).toBeDisabled();
  });

  it.skipIf(!mobileBrowserEnabled)("Mobiles Layout: Gaststatus wechselt bei 768 px", async () => {
    vi.stubGlobal("fetch", richFetch([]));
    render(<ProxmoxNodePage />);
    const guest = await screen.findByText("docker");

    await withMobilePage(guest.closest("table")!, async page => {
      for (const width of [390, 640, 767, 768, 899, 900, 1024]) {
        await page.setViewportSize({ width, height: 844 });
        const status = await page.evaluate(() => {
          const row = document.querySelector("tbody > tr")!;
          const nameStatus = row.querySelector("td:nth-child(2) > span:last-child")!;
          const statusCell = row.querySelector('td[data-label="Status"]')!;
          return {
            underName: getComputedStyle(nameStatus).display !== "none",
            inStatusCell: getComputedStyle(statusCell).display !== "none",
          };
        });
        expect(status, `Gaststatus bei ${width} px`).toEqual({
          underName: width < 768,
          inStatusCell: width >= 768,
        });
      }
    });
  }, 30000);

  it("Mobiles Layout (bis 899 px): Gäste, Pools, Pakete und Aufgaben sind Karten", async () => {
    vi.stubGlobal("fetch", richFetch([]));
    render(<ProxmoxNodePage />);
    const guest = await screen.findByText("docker");
    const table = guest.closest("table")!;
    const nameCell = guest.closest("td")!;
    const statusCell = nameCell.closest("tr")!.querySelector('td[data-label="Status"]');
    expect(within(nameCell).getByText("läuft")).toHaveClass("block", "md:hidden");
    expect(statusCell).toHaveTextContent("läuft");
    expect(statusCell).toHaveClass("hidden", "md:table-cell");
    expect(within(table).getByText("Status")).toHaveClass("hidden", "md:table-cell");

    await cardTable(table, [], "min-[900px]");
    fireEvent.click(screen.getByRole("tab", { name: /Speicher/ }));
    await cardTable((await screen.findByTestId("pool-local")).closest("table")!, ["Inhalt", "Belegung"], "min-[900px]");
    fireEvent.click(screen.getByRole("tab", { name: /Updates/ }));
    const packages = await screen.findByText(/Pakete anzeigen/);
    packages.closest("details")!.open = true;
    await cardTable(packages.closest("details")!.querySelector("table")!, ["Version", "Beschreibung"], "min-[900px]");
    fireEvent.click(screen.getByRole("tab", { name: /Aufgaben/ }));
    const task = await screen.findByTestId("task-UPID:pve2:4");
    await cardTable(task.closest("table")!, ["Zeit", "Aufgabe", "Benutzer", "Status", "Dauer"], "min-[900px]");
  }, 30000);

  it("zeigt Knoten (kind=hypervisor) -- vorher fehlten sie komplett", async () => {
    vi.stubGlobal("fetch", richFetch([]));
    render(<ProxmoxNodePage />);
    expect(await screen.findByText("Proxmox-Knoten pve2")).toBeInTheDocument();
  });

  it("Speicher: Belegung je Pool und welche Gast-Disks darauf liegen", async () => {
    vi.stubGlobal("fetch", richFetch([]));
    render(<ProxmoxNodePage />);
    await screen.findByTestId("pool-local");
    fireEvent.click(screen.getByRole("tab", { name: "Speicher" }));
    const pool = screen.getByTestId("pool-local");
    expect(pool.textContent).toContain("Zabbix (45 GB)");
    expect(pool.textContent).toContain("3 Backups (17 GB)");
    expect(pool.textContent).toContain("46.4 %");
    expect(within(pool).getByRole("progressbar")).toHaveAttribute("aria-valuenow", "46.4");
  });

  it.each([false, true])("Speicher: nicht erreichbar ohne irreführende Belegung (alte Zahlen: %s)", async (stale) => {
    const fetchMock = richFetch([]);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const response = await fetchMock(input, init);
      if (!input.toString().endsWith("/ext/proxmox/storage")) return response;
      const data = await response.json();
      Object.assign(data.pools[0], {
        active: false, used_percent: null, tone: "danger",
        used: stale ? 46 * 1024 ** 3 : null, total: stale ? 100 * 1024 ** 3 : null,
      });
      return new Response(JSON.stringify(data), { status: 200 });
    }));
    render(<ProxmoxNodePage />);
    await screen.findByTestId("pool-local");
    expect(screen.getByTestId("tile-storage")).toHaveTextContent("local (pve2) nicht erreichbar");
    fireEvent.click(screen.getByRole("tab", { name: "Speicher" }));
    const pool = screen.getByTestId("pool-local");
    expect(within(pool).getByText("nicht erreichbar")).toHaveClass("text-red-300");
    expect(within(pool).queryByRole("progressbar")).not.toBeInTheDocument();
    expect(pool.textContent).not.toMatch(/0 B \/ 0 B|46 GB \/ 100 GB/);
  });

  it("Snapshots: aufklappen, zurueckrollen geht mit Rueckfrage ueber den Aktionsweg", async () => {
    const calls: { url: string; method: string; body?: unknown }[] = [];
    vi.stubGlobal("fetch", richFetch(calls));
    confirmDialog.mockResolvedValue(true);
    render(<ProxmoxNodePage />);
    await screen.findByText("docker");

    fireEvent.click(screen.getByRole("button", { name: "Details anzeigen" }));
    const list = await screen.findByTestId("snapshots-h-vm");
    expect(list.textContent).toContain("vor-update");
    expect(list.textContent).toContain("mit RAM");

    fireEvent.click(within(list).getByRole("button", { name: "Zurückrollen" }));
    await waitFor(() => expect(calls.some((c) => c.url.endsWith("/actions/a1/approve"))).toBe(true));
    expect(confirmDialog).toHaveBeenCalledWith(expect.stringContaining("vor-update"), expect.anything());
    const post = calls.find((c) => c.url.includes("/actions/vm.snapshot_rollback"));
    expect(post?.url).toContain("/hosts/h-vm/actions/vm.snapshot_rollback");
    expect((post?.body as { payload: unknown }).payload).toEqual({ snapname: "vor-update" });
    expect(await screen.findByText("docker: Snapshot zurückrollen „vor-update“ -> abgeschlossen.")).toBeInTheDocument();
  });

  it("sendet nach einer im offenen Dialog erkannten Sperre keinen Snapshot-Rollback", async () => {
    const calls: { url: string; method: string }[] = [];
    const base = richFetch(calls);
    let lock: string | null = null;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const res = await base(input, init);
      if (!String(input).includes("/guests/h-vm/details")) return res;
      return new Response(JSON.stringify({ ...await res.json(), lock }));
    }));
    let confirm!: (ok: boolean) => void;
    confirmDialog.mockImplementationOnce(() => new Promise<boolean>((resolve) => { confirm = resolve; }));
    vi.useFakeTimers();
    let unmount: (() => void) | undefined;
    try {
      await act(async () => { ({ unmount } = render(<ProxmoxNodePage />)); });
      fireEvent.click(screen.getByRole("button", { name: "Details anzeigen" }));
      await act(async () => {});
      const rollback = within(screen.getByTestId("snapshots-h-vm")).getByRole("button", { name: "Zurückrollen" });
      fireEvent.click(rollback);
      expect(confirmDialog).toHaveBeenCalledWith(expect.stringContaining("vor-update"), expect.anything());

      lock = "backup";
      await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
      expect(rollback).toBeDisabled();
      await act(async () => { confirm(true); });
      expect(calls.filter((c) => c.method === "POST")).toHaveLength(0);
    } finally {
      unmount?.();
      vi.useRealTimers();
    }
  });

  it("fehlgeschlagene Aktion zeigt den Grund und einen deutschen Namen statt vm.snapshot_rollback", async () => {
    const base = richFetch([]);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.endsWith("/actions/a1/approve")) {
        return new Response(JSON.stringify({ id: "a1", status: "failed", result: { success: false, error: "VM is locked (backup)\n" } }), { status: 200 });
      }
      return base(input, init);
    }));
    render(<ProxmoxNodePage />);
    await screen.findByText("docker");
    fireEvent.click(screen.getByRole("button", { name: "Details anzeigen" }));
    fireEvent.click(within(await screen.findByTestId("snapshots-h-vm")).getByRole("button", { name: "Zurückrollen" }));

    expect(await screen.findByText("docker: Snapshot zurückrollen „vor-update“ -> fehlgeschlagen: VM is locked (backup)")).toBeInTheDocument();
    expect(screen.queryByText(/vm\.snapshot_rollback/)).toBeNull();
  });

  it("zwei Snapshots desselben Gasts löschen: jede Meldung bleibt, der Fehlschlag wird nicht von der späteren Erfolgsmeldung ersetzt", async () => {
    const base = richFetch([]);
    const release: Record<string, () => void> = {};
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";
      if (url.includes("/ext/proxmox/guests/h-vm/snapshots")) {
        return new Response(JSON.stringify([
          { name: "a", description: null, snaptime: 1790000000, parent: null, with_ram: false },
          { name: "b", description: null, snaptime: 1790000001, parent: "a", with_ram: false },
        ]), { status: 200 });
      }
      const start = /\/actions\/vm\.snapshot_delete$/.exec(url);
      if (start && method === "POST") {
        const { payload } = JSON.parse(String(init?.body)) as { payload: { snapname: string } };
        return new Response(JSON.stringify({ id: `a-${payload.snapname}`, status: "proposed", risk: "high" }), { status: 202 });
      }
      const approve = /\/actions\/a-([^/]+)\/approve$/.exec(url);
      if (approve && method === "POST") {
        if (approve[1] === "a") {
          // Das erste Löschen dauert (Proxmox sperrt den Gast).
          await new Promise<void>((resolve) => { release.a = resolve; });
          return new Response(JSON.stringify({ id: "a-a", status: "succeeded" }), { status: 200 });
        }
        return new Response(JSON.stringify({ id: "a-b", status: "failed", result: { success: false, error: "VM is locked (snapshot-delete)" } }), { status: 200 });
      }
      return base(input, init);
    }));
    render(<ProxmoxNodePage />);
    await screen.findByText("docker");
    fireEvent.click(screen.getByRole("button", { name: "Details anzeigen" }));
    const list = await screen.findByTestId("snapshots-h-vm");
    const rows = within(list).getAllByRole("listitem");
    fireEvent.click(within(rows[0]).getByRole("button", { name: "Löschen" }));
    await waitFor(() => expect(release.a).toBeDefined());
    fireEvent.click(within(rows[1]).getByRole("button", { name: "Löschen" }));
    await screen.findByText("docker: Snapshot löschen „b“ -> fehlgeschlagen: VM is locked (snapshot-delete)");

    release.a();
    await screen.findByText("docker: Snapshot löschen „a“ -> abgeschlossen.");
    // Der Fehlschlag von „b“ steht weiter da.
    expect(screen.getByText("docker: Snapshot löschen „b“ -> fehlgeschlagen: VM is locked (snapshot-delete)")).toBeInTheDocument();
  });

  it("Aufgabenverlauf: was, wer, ob es geklappt hat -- Konsolen erst auf Wunsch, Protokoll per Klick", async () => {
    const calls: { url: string; method: string; body?: unknown }[] = [];
    vi.stubGlobal("fetch", richFetch(calls));
    render(<ProxmoxNodePage />);

    const started = await screen.findByTestId("task-UPID:pve2:3");
    expect(started.textContent).toContain("VM gestartet · docker");
    expect(started.textContent).toContain("root@pam");
    expect(started.textContent).toContain("OK");
    expect(started.textContent).toContain("4s");
    expect(screen.getByTestId("task-UPID:pve2:4").textContent).toContain("läuft");
    const stopall = screen.getByTestId("task-UPID:pve2:2");
    expect(stopall.textContent).toContain("unexpected status");
    expect(stopall.textContent).toContain("2m 5s");
    // Nur die eigene Verbindung, Konsolen standardmäßig ausgeblendet.
    expect(screen.queryByTestId("task-UPID:pve1:1")).toBeNull();
    expect(screen.queryByTestId("task-UPID:pve2:5")).toBeNull();
    expect(screen.getByTestId("tasks-count-pve2")).toHaveTextContent("3 Aufgaben");

    fireEvent.click(screen.getByRole("tab", { name: "Aufgabenverlauf" }));
    fireEvent.click(started);
    expect(await screen.findByText(/starting VM 100\s+TASK OK/)).toBeInTheDocument();
    const logCall = calls.find((c) => c.url.includes("/log?upid="));
    expect(logCall?.url).toContain(`upid=${encodeURIComponent("UPID:pve2:3")}`);

    fireEvent.click(screen.getByLabelText("Konsolen-Öffnungen anzeigen"));
    expect(await screen.findByTestId("task-UPID:pve2:5")).toBeInTheDocument();
    expect(calls.some((c) => c.url.includes("include_console=true"))).toBe(true);
  });

  it("Sprung von der Server-Seite (?host=&tasks=1): Gast markiert und aufgeklappt, Verlauf nur für ihn", async () => {
    window.history.replaceState({}, "", "/ext/proxmox/nodes?host=h-vm&tasks=1");
    try {
      vi.stubGlobal("fetch", richFetch([]));
      render(<ProxmoxNodePage />);
      // Der Reiter „Aufgabenverlauf“ ist offen, nur mit den Aufgaben dieses Gasts.
      await waitFor(() => expect(screen.getByTestId("tasks-count-pve2")).toHaveTextContent("1 Aufgabe"));
      expect(screen.getByRole("tab", { name: "Aufgabenverlauf" })).toHaveAttribute("aria-selected", "true");
      expect(screen.getByTestId("task-UPID:pve2:3")).toBeInTheDocument();
      expect(screen.queryByTestId("task-UPID:pve2:2")).toBeNull();
      fireEvent.click(screen.getByRole("button", { name: "Filter entfernen" }));
      await waitFor(() => expect(screen.getByTestId("tasks-count-pve2")).toHaveTextContent("3 Aufgaben"));
      // Die volle Liste bleibt im Reiter (nur der Filter ist weg), die Adresse behält ?host=.
      expect(screen.getByRole("tab", { name: "Aufgabenverlauf" })).toHaveAttribute("aria-selected", "true");
      expect(window.location.search).toBe("?host=h-vm&tab=tasks");

      // Im Reiter „VMs & LXC“ ist der Gast markiert und aufgeklappt; nach dem Wechsel per Hand bleibt er offen.
      const row = document.getElementById("host-h-vm")!;
      expect(row.className).toContain("nodvard-deck-focus");
      fireEvent.click(screen.getByRole("tab", { name: "VMs & LXC" }));
      expect(row).toBeVisible();
      expect(within(row).getByRole("button", { name: "Details einklappen" })).toBeInTheDocument();
    } finally {
      window.history.replaceState({}, "", "/");
    }
  });

  it("derselbe Link noch einmal auf die offene Seite: Filter, aufgeklappter Gast und Scrollen wie beim ersten Mal", async () => {
    const scrolled: string[] = [];
    const original = Element.prototype.scrollIntoView;
    Element.prototype.scrollIntoView = function (this: Element) { scrolled.push(this.id); };
    window.history.replaceState({}, "", "/ext/proxmox/nodes?host=h-vm&tasks=1");
    try {
      vi.stubGlobal("fetch", richFetch([]));
      render(<ProxmoxNodePage />);
      await waitFor(() => expect(screen.getByTestId("tasks-count-pve2")).toHaveTextContent("1 Aufgabe"));
      await waitFor(() => expect(scrolled).toEqual(["tasks-pve2"]));
      const row = () => document.getElementById("host-h-vm")!;

      // Auf der Seite verstellen: Filter weg, anderer Reiter, Gast zu.
      fireEvent.click(screen.getByRole("button", { name: "Filter entfernen" }));
      await waitFor(() => expect(screen.getByTestId("tasks-count-pve2")).toHaveTextContent("3 Aufgaben"));
      fireEvent.click(screen.getByRole("tab", { name: "VMs & LXC" }));
      fireEvent.click(within(row()).getByRole("button", { name: "Details einklappen" }));

      // Für den Router ist das dieselbe Adresse wie beim Öffnen -- die Seite muss trotzdem folgen.
      navigateTo("/ext/proxmox/nodes?host=h-vm&tasks=1");
      await waitFor(() => expect(screen.getByTestId("tasks-count-pve2")).toHaveTextContent("1 Aufgabe"));
      expect(screen.getByRole("tab", { name: "Aufgabenverlauf" })).toHaveAttribute("aria-selected", "true");
      // Der Gast ist wieder aufgeklappt (im Reiter daneben).
      expect(within(row()).getByRole("button", { name: "Details einklappen", hidden: true })).toBeInTheDocument();
      await waitFor(() => expect(scrolled).toEqual(["tasks-pve2", "tasks-pve2"]));
    } finally {
      Element.prototype.scrollIntoView = original;
      window.history.replaceState({}, "", "/");
    }
  });

  it("derselbe Link auf einen Knoten klappt die zugeklappte Karte wieder auf", async () => {
    window.history.replaceState({}, "", "/ext/proxmox/nodes?host=h-node");
    try {
      vi.stubGlobal("fetch", richFetch([]));
      render(<ProxmoxNodePage />);
      expect(await screen.findByText(/AMD Ryzen 9 7940HS/)).toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "Knotendetails einklappen" }));
      expect(screen.queryByText(/AMD Ryzen 9 7940HS/)).toBeNull();

      navigateTo("/ext/proxmox/nodes?host=h-node");
      expect(await screen.findByText(/AMD Ryzen 9 7940HS/)).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Knotendetails einklappen" })).toBeInTheDocument();
    } finally {
      window.history.replaceState({}, "", "/");
    }
  });

  it("Sprung auf einen Knoten (?host=): Karte gleich aufgeklappt mit Hardware", async () => {
    window.history.replaceState({}, "", "/ext/proxmox/nodes?host=h-node");
    try {
      vi.stubGlobal("fetch", richFetch([]));
      render(<ProxmoxNodePage />);
      expect(await screen.findByText(/AMD Ryzen 9 7940HS/)).toBeInTheDocument();
      expect(document.getElementById("host-h-node")?.className).toContain("nodvard-deck-focus");
    } finally {
      window.history.replaceState({}, "", "/");
    }
  });

  it("Hardware ändern: nur geänderte Felder, Rückfrage, über das Gate, danach neu geladen", async () => {
    const calls: { url: string; method: string; body?: unknown }[] = [];
    vi.stubGlobal("fetch", richFetch(calls));
    render(<ProxmoxNodePage />);
    fireEvent.click(await screen.findByRole("button", { name: "Details anzeigen" }));
    fireEvent.click(await screen.findByRole("button", { name: "Hardware ändern" }));
    const form = screen.getByTestId("edit-h-vm");
    expect(within(form).getByLabelText("RAM (MB)")).toHaveValue(3072);
    expect(within(form).getByRole("button", { name: "Speichern" })).toBeDisabled();

    fireEvent.change(within(form).getByLabelText("Kerne"), { target: { value: "6" } });
    fireEvent.click(within(form).getByLabelText("Autostart"));
    fireEvent.click(within(form).getByRole("button", { name: "Speichern" }));

    await waitFor(() => expect(confirmDialog).toHaveBeenCalled());
    expect(confirmDialog.mock.calls[0][0]).toContain("Kerne: 4 → 6, Autostart: an → aus");
    await waitFor(() => expect(calls.some((c) => c.url.endsWith("/actions/a1/approve"))).toBe(true));
    const trigger = calls.find((c) => c.url.includes("/actions/vm.config_set"));
    expect(trigger?.body).toMatchObject({ payload: { changes: { cores: 6, onboot: false } } });
    expect(await screen.findByRole("status")).toHaveTextContent("Geändert.");
    await waitFor(() => expect(calls.filter((c) => c.url.includes("/guests/h-vm/details")).length).toBe(2));
    expect(screen.queryByTestId("edit-h-vm")).toBeNull();
  });

  it("Hardware ändern: ohne hosts.execute kein Knopf", async () => {
    hasPermission.mockImplementation((p: string) => p !== "hosts.execute");
    vi.stubGlobal("fetch", richFetch([]));
    render(<ProxmoxNodePage />);
    fireEvent.click(await screen.findByRole("button", { name: "Details anzeigen" }));
    await screen.findByTestId("details-h-vm");
    expect(screen.queryByRole("button", { name: "Hardware ändern" })).toBeNull();
  });

  it("Updates: was je Knoten wartet, Kernel-Hinweis, Pakete aufklappbar -- nur die eigene Verbindung", async () => {
    vi.stubGlobal("fetch", richFetch([]));
    render(<ProxmoxNodePage />);

    const pve2 = await screen.findByTestId("updates-pve2");
    fireEvent.click(screen.getByRole("tab", { name: /^Updates/ }));
    expect(pve2).toBeVisible();
    expect(within(pve2).getByText("2 Updates").className).toContain("amber");
    expect(pve2.textContent).toContain("darunter ein neuer Kernel (danach Neustart nötig)");
    expect(pve2.textContent).toContain("Proxmox 9.2.20 · Kernel 7.0.14-16-pve");
    expect(pve2.textContent).toContain("6.0.5 → 6.0.6");
    expect(pve2.textContent).toContain("neu: 7.0.14-19");
    expect(within(pve2).getByText("Pakete anzeigen (2)")).toBeInTheDocument();
    // pve1 gehört zu einer anderen Verbindung ohne Hosts auf dieser Seite.
    expect(screen.queryByTestId("updates-pve1")).toBeNull();
  });

  describe("Updates: „In Shield einspielen“ je Knoten", () => {
    const SHIELD_TOOL = { ext_id: "shield", id: "security", title: "Sicherheit", category: "monitoring", order: 50, href: "/ext/shield/soc?host=h-node" };
    const SYSTEM_TOOL = { ext_id: "system", id: "system", title: "Server-Zustand", category: "monitoring", order: 50, href: "/ext/system/system?host=h-node" };

    function withTools(tools: Response | (() => Response), calls: { url: string; method: string }[], counts?: number) {
      const base = richFetch(calls);
      return vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        if (url.endsWith("/hosts/h-node/tools")) {
          calls.push({ url, method: init?.method ?? "GET" });
          return typeof tools === "function" ? tools() : tools.clone();
        }
        if (counts !== undefined && url.endsWith("/ext/proxmox/updates")) {
          return new Response(JSON.stringify({
            nodes: [{ connection: "pve2", node: "pve2", error: null, count: counts, badge: "aktuell", tone: "good", summary: "Auf dem neuesten Stand", packages: [] }],
            errors: [],
          }), { status: 200 });
        }
        return base(input, init);
      });
    }

    it("mit Shield: Link zur Update-Zentrale dieses Knotens, Adresse vom Kern, gefragt erst beim Öffnen des Reiters", async () => {
      const calls: { url: string; method: string }[] = [];
      vi.stubGlobal("fetch", withTools(new Response(JSON.stringify([SYSTEM_TOOL, SHIELD_TOOL]), { status: 200 }), calls));
      render(<ProxmoxNodePage />);
      await screen.findByTestId("updates-pve2");
      expect(calls.some((c) => c.url.endsWith("/tools"))).toBe(false);

      fireEvent.click(screen.getByRole("tab", { name: /^Updates/ }));
      const link = await screen.findByRole("link", { name: "In Shield einspielen" });
      expect(link).toHaveAttribute("href", "/ext/shield/soc?host=h-node&tab=updates");
      expect(within(screen.getByTestId("updates-pve2")).getByTestId("updates-shield-pve2")).toBe(link);
      expect(calls.filter((c) => c.url.endsWith("/hosts/h-node/tools"))).toHaveLength(1);
    });

    it.each([
      ["Shield aus oder kein Recht (der Kern bietet das Werkzeug nicht an)", () => new Response(JSON.stringify([SYSTEM_TOOL]), { status: 200 })],
      ["Kern antwortet mit Fehler", () => new Response(JSON.stringify({ detail: "kaputt" }), { status: 500 })],
    ])("kein Link: %s", async (_label, tools) => {
      const calls: { url: string; method: string }[] = [];
      vi.stubGlobal("fetch", withTools(tools, calls));
      render(<ProxmoxNodePage />);
      await screen.findByTestId("updates-pve2");
      fireEvent.click(screen.getByRole("tab", { name: /^Updates/ }));
      await waitFor(() => expect(calls.some((c) => c.url.endsWith("/hosts/h-node/tools"))).toBe(true));
      await new Promise((resolve) => setTimeout(resolve, 0));
      expect(screen.queryByRole("link", { name: "In Shield einspielen" })).toBeNull();
      expect(screen.getByTestId("updates-pve2").textContent).toContain("2 Updates");
    });

    it("kein Link, wenn auf dem Knoten nichts wartet", async () => {
      const calls: { url: string; method: string }[] = [];
      vi.stubGlobal("fetch", withTools(new Response(JSON.stringify([SHIELD_TOOL]), { status: 200 }), calls, 0));
      render(<ProxmoxNodePage />);
      await screen.findByTestId("updates-pve2");
      fireEvent.click(screen.getByRole("tab", { name: /^Updates/ }));
      await waitFor(() => expect(calls.some((c) => c.url.endsWith("/hosts/h-node/tools"))).toBe(true));
      await new Promise((resolve) => setTimeout(resolve, 0));
      expect(screen.queryByRole("link", { name: "In Shield einspielen" })).toBeNull();
    });

    it("shieldUpdatesHref: nur das Werkzeug von Shield, nur Adressen in Deck, Reiter immer „Updates“", () => {
      expect(shieldUpdatesHref([SHIELD_TOOL])).toBe("/ext/shield/soc?host=h-node&tab=updates");
      expect(shieldUpdatesHref([{ ...SHIELD_TOOL, href: "/ext/shield/soc?tab=guard&host=h-node" }])).toBe("/ext/shield/soc?tab=updates&host=h-node");
      expect(shieldUpdatesHref([])).toBeNull();
      expect(shieldUpdatesHref([SYSTEM_TOOL])).toBeNull();
      expect(shieldUpdatesHref([{ ...SHIELD_TOOL, id: "andere" }])).toBeNull();
      expect(shieldUpdatesHref([{ ...SHIELD_TOOL, ext_id: "anderes-modul" }])).toBeNull();
      expect(shieldUpdatesHref([{ ...SHIELD_TOOL, href: "https://example.com/soc" }])).toBeNull();
      expect(shieldUpdatesHref([{ ...SHIELD_TOOL, href: "//example.com/soc" }])).toBeNull();
    });
  });

  it("Updates: überfälliger oder fehlgeschlagener Prüflauf von Proxmox steht mit Grund da, ein frischer nicht", async () => {
    const base = richFetch([]);
    const node = (name: string, over: Record<string, unknown>) => ({
      connection: "pve2", node: name, error: null, count: 0, badge: "aktuell", tone: "good", summary: "Auf dem neuesten Stand",
      pve_version: "9.2.20", running_kernel: "7.0.14-16-pve", packages: [], ...over,
    });
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.endsWith("/ext/proxmox/updates")) {
        return new Response(JSON.stringify({
          nodes: [
            node("pve2", { last_check: 1790000000, last_check_ok: true, last_check_status: "OK", last_check_age_s: 3600, last_check_stale: false }),
            node("alt", { last_check: 1790000000, last_check_ok: true, last_check_status: "OK", last_check_age_s: 90 * 3600, last_check_stale: true }),
            node("kaputt", { last_check: 1790000000, last_check_ok: false, last_check_status: "command 'apt-get update' failed: exit code 100", last_check_age_s: 3600, last_check_stale: false }),
            node("neu", {}),
          ],
          errors: [],
        }), { status: 200 });
      }
      return base(input, init);
    }));
    render(<ProxmoxNodePage />);

    await screen.findByTestId("updates-pve2");
    fireEvent.click(screen.getByRole("tab", { name: /^Updates/ }));
    expect(screen.getByTestId("updates-check-stale-alt")).toBeVisible();
    expect(screen.queryByTestId("updates-check-stale-pve2")).toBeNull();
    expect(screen.queryByTestId("updates-check-failed-pve2")).toBeNull();
    expect(screen.getByTestId("updates-check-stale-alt").textContent).toContain("seit 90 Stunden nicht gelaufen");
    expect(screen.getByTestId("updates-check-failed-kaputt").textContent).toContain("command 'apt-get update' failed: exit code 100");
    expect(screen.getByTestId("updates-neu").textContent).toContain("noch kein Prüflauf von Proxmox gefunden");
  });

  it("Updates/Speicher: nicht erreichbare Verbindung steht als Hinweis da statt still zu fehlen", async () => {
    const base = richFetch([]);
    const dead = "GET /nodes -> All connection attempts failed";
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.endsWith("/ext/proxmox/updates")) {
        return new Response(JSON.stringify({ nodes: [], errors: [{ connection: "pve2", error: dead }] }), { status: 200 });
      }
      if (url.endsWith("/ext/proxmox/storage")) {
        return new Response(JSON.stringify({
          pools: [],
          errors: [{ connection: "pve2", error: dead }, { connection: "pve2", node: "pve2", error: "HTTP 500" }, { connection: "pve1", error: dead }],
        }), { status: 200 });
      }
      return base(input, init);
    }));
    render(<ProxmoxNodePage />);

    const hint = await screen.findByTestId("unreachable-pve2");
    expect(hint).toBeVisible(); // gleich im ersten Reiter, zusammengefasst
    expect([...hint.querySelectorAll("p")].map((p) => p.textContent)).toEqual([
      `Updates und Speicher gerade nicht abrufbar: ${dead}`,
      "Speicher von Knoten pve2 gerade nicht abrufbar: HTTP 500",
    ]);
    // In den Reitern „Speicher“ und „Updates“ steht jeweils nur der eigene Teil.
    fireEvent.click(screen.getByRole("tab", { name: "Speicher" }));
    expect([...screen.getByTestId("unreachable-storage-pve2").querySelectorAll("p")].map((p) => p.textContent)).toEqual([
      `Speicher gerade nicht abrufbar: ${dead}`,
      "Speicher von Knoten pve2 gerade nicht abrufbar: HTTP 500",
    ]);
    expect(screen.getByTestId("unreachable-storage-pve2")).toBeVisible();
    fireEvent.click(screen.getByRole("tab", { name: /^Updates/ }));
    expect(screen.getByTestId("unreachable-updates-pve2")).toHaveTextContent(`Updates gerade nicht abrufbar: ${dead}`);
    // pve1 hat hier keine Hosts und damit keinen Abschnitt.
    expect(screen.queryByTestId("unreachable-pve1")).toBeNull();
  });

  it("Gast-Details: Hardware, Disks mit Speicherort, Netz, Agent -- ehrlich, wenn der Agent nicht antwortet", async () => {
    vi.stubGlobal("fetch", richFetch([]));
    render(<ProxmoxNodePage />);
    await screen.findByText("docker");

    fireEvent.click(screen.getByRole("button", { name: "Details anzeigen" }));
    const details = await screen.findByTestId("details-h-vm");
    expect(details.textContent).toContain("4 vCPU (x86-64-v2-AES)");
    expect(details.textContent).toContain("3 GB, Ballooning ab 2 GB");
    expect(details.textContent).toContain("ja (Reihenfolge 4)");
    expect(within(details).getByText("eingerichtet, antwortet nicht").className).toContain("amber");
    expect(details.textContent).toContain("102 GB auf local-lvm");
    expect(details.textContent).toContain("1,5 GB auf local-lvm");
    expect(details.textContent).toContain("CD/DVD: iso/debian-13.6.0-amd64-netinst.iso");
    expect(within(details).getByText(/Nicht zugeordnet: local-lvm:vm-103-disk-9/).closest("li")?.className).toContain("amber");
    expect(details.textContent).toContain("hostpci0: 0000:01:00");
    expect(details.textContent).toContain("vmbr0 · virtio · BC:24:11:2B:6C:40 · Firewall");
  });

  it("Knoten aufklappen: Hardware und Datenträger mit SMART, erst beim Aufklappen geladen", async () => {
    const calls: { url: string; method: string; body?: unknown }[] = [];
    vi.stubGlobal("fetch", richFetch(calls));
    render(<ProxmoxNodePage />);
    await screen.findByText("Proxmox-Knoten pve2");
    expect(calls.some((c) => c.url.includes("/health"))).toBe(false);

    fireEvent.click(screen.getByRole("button", { name: "Knotendetails anzeigen" }));
    const panel = await screen.findByTestId("node-health-h-node");
    expect(panel.textContent).toContain("AMD Ryzen 9 7940HS w/ Radeon 780M Graphics (8 Kerne / 16 Threads)");
    expect(panel.textContent).toContain("0.22 / 0.20 / 0.29 · IO-Wartezeit 1.4 %");
    expect(panel.textContent).toContain("3d 5h");
    expect(panel.textContent).toContain("Proxmox 9.2.20 · Kernel 7.0.14-16-pve · EFI");
    expect(within(panel).getByText("gesund").className).toContain("emerald");
    expect(within(panel).getByText("SMART: FAILED").className).toContain("red");
    const zfs = within(panel).getByTestId("zfs-pools");
    expect(within(zfs).getByText("rpool")).toBeInTheDocument();
    expect(within(zfs).getByText("DEGRADED")).toBeInTheDocument();
    expect(within(zfs).getByText(/Redundanz ist weg/)).toBeInTheDocument();
    expect(panel.textContent).toContain("97 % Restlebensdauer · 34 °C");
  });
});

describe("ProxmoxNodePage ohne Server", () => {
  function emptyFetch() {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/ext/proxmox/hosts")) return new Response("[]", { status: 200 });
      if (url.endsWith("/ext/proxmox/connections")) return new Response("[]", { status: 200 });
      throw new Error(`Unerwarteter Fetch in diesem Test: ${url}`);
    }));
  }

  it("erklärt in normalem Deutsch, was fehlt, und führt zu den Moduleinstellungen (nur mit Recht)", async () => {
    emptyFetch();
    render(<ProxmoxNodePage />);
    expect(await screen.findByText("Noch keine Proxmox-Server gefunden")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Proxmox einrichten" })).toHaveAttribute("href", "/settings/extensions/proxmox");
    for (const word of ["Discovery", "Basis-URL", "entdeckt"]) expect(document.body.textContent).not.toContain(word);
  });

  it("ohne Recht extensions.manage nur der Text", async () => {
    hasPermission.mockReturnValue(false);
    emptyFetch();
    render(<ProxmoxNodePage />);
    await screen.findByText("Noch keine Proxmox-Server gefunden");
    expect(screen.queryByRole("link", { name: "Proxmox einrichten" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Mit Passwort verbinden" })).toBeNull();
  });

  it("bietet „Mit Passwort verbinden“ an und öffnet das Formular (nur mit secrets.write)", async () => {
    hasPermission.mockImplementation((permission) => permission === "secrets.write");
    emptyFetch();
    render(<ProxmoxNodePage />);
    await screen.findByText("Noch keine Proxmox-Server gefunden");
    expect(document.body.textContent).toContain("Nodvard Deck legt dort einen eigenen Zugang an");
    // Im leeren Zustand und neben der Verbindungsliste.
    const buttons = await screen.findAllByRole("button", { name: "Mit Passwort verbinden" });
    expect(buttons).toHaveLength(2);
    fireEvent.click(buttons[buttons.length - 1]);
    expect(await screen.findByTestId("proxmox-connect")).toBeInTheDocument();
    expect(screen.getByLabelText("Adresse des Proxmox-Servers")).toBeInTheDocument();
    expect(screen.queryByText("Noch keine Proxmox-Server gefunden")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Abbrechen" }));
    expect(screen.queryByTestId("proxmox-connect")).toBeNull();
  });

  it("nach dem Verbinden lädt die Seite gleich und nach ein paar Sekunden noch einmal (das Einlesen läuft dann)", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      hasPermission.mockImplementation((permission) => permission === "secrets.write");
      let hostLoads = 0;
      vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes("/ext/proxmox/hosts")) {
          hostLoads += 1;
          return new Response("[]", { status: 200 });
        }
        if (url.endsWith("/ext/proxmox/connections")) return new Response("[]", { status: 200 });
        if (url.endsWith("/ext/proxmox/connect/certificate")) {
          return new Response(JSON.stringify({
            base_url: "https://192.168.2.10:8006",
            certificate: { sha256: "AB", trusted: true, subject: null, issuer: null, not_after: null, alt_names: [] },
          }), { status: 200 });
        }
        if (url.endsWith("/ext/proxmox/connect")) {
          return new Response(JSON.stringify({
            status: "connected", connection: { name: "pve1", base_url: "https://192.168.2.10:8006", token_id: "nodvard@pve!deck", tls_insecure_skip_verify: false },
            created: [], nodes: ["pve1"], notes: [], discovery: "started",
          }), { status: 200 });
        }
        throw new Error(`Unerwarteter Fetch in diesem Test: ${url}`);
      }));
      render(<ProxmoxNodePage />);
      const buttons = await screen.findAllByRole("button", { name: "Mit Passwort verbinden" });
      fireEvent.click(buttons[0]);
      fireEvent.change(screen.getByLabelText("Adresse des Proxmox-Servers"), { target: { value: "192.168.2.10" } });
      fireEvent.click(screen.getByRole("button", { name: "Weiter" }));
      fireEvent.change(await screen.findByLabelText("Passwort"), { target: { value: "geheim" } });
      fireEvent.click(screen.getByRole("button", { name: "Verbinden" }));
      await screen.findByTestId("proxmox-connect-done");
      await waitFor(() => expect(hostLoads).toBe(2));
      await vi.advanceTimersByTimeAsync(5000);
      await waitFor(() => expect(hostLoads).toBe(3));
    } finally {
      vi.useRealTimers();
    }
  });
});


it("Mobiles Layout (bis 899 px): Verbindungsaktionen umbrechen in der Karte", async () => {
  vi.stubGlobal("fetch", mockFetch({ connections: [{ name: "pve2", base_url: "https://" + "proxmox".repeat(24) + ".test:8006", enabled: true, has_token: true }] }));
  render(<ProxmoxNodePage />);
  fireEvent.click(await screen.findByRole("tab", { name: /Verbindungen/ }));
  const button = await screen.findByRole("button", { name: "Alte Tokens" });
  expect(button.parentElement).toHaveClass("flex-wrap");
  expect(button.closest("table")).toHaveClass("min-[900px]:table");
  await cardTable(button.closest("table")!, ["Adresse", "Zertifikat", "Token", "Aktiv"], "min-[900px]");
}, 30000);
