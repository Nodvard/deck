import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { useAuthStore } from "../state/auth";
import { TerminalPage, terminalSocketUrl } from "./TerminalPage";

/**
 * xterm.js und WebSocket sind Test-Doubles (jsdom hat weder Canvas noch echte
 * Sockets). Geprüft wird der Vertrag der Seite gegen die bestehende Terminal-API:
 * Ticket holen, WS-Brücke öffnen, Bytes in beide Richtungen, Resize als
 * JSON-Steuerframe, Tabs bleiben beim Umschalten verbunden. Die echte Kette (SSH ->
 * WS) ist Backend-seitig bewiesen (test_terminal_api.py) und live im Browser.
 */
class FakeTerminal {
  static instances: FakeTerminal[] = [];
  cols = 120;
  rows = 30;
  written: (string | Uint8Array)[] = [];
  disposed = false;
  private dataHandler: (d: string) => void = () => {};
  private resizeHandler: (s: { cols: number; rows: number }) => void = () => {};
  constructor() {
    FakeTerminal.instances.push(this);
  }
  loadAddon() {}
  open() {}
  focus() {}
  write(data: string | Uint8Array) {
    this.written.push(data);
  }
  onData(handler: (d: string) => void) {
    this.dataHandler = handler;
  }
  onResize(handler: (s: { cols: number; rows: number }) => void) {
    this.resizeHandler = handler;
  }
  dispose() {
    this.disposed = true;
  }
  type(d: string) {
    this.dataHandler(d);
  }
  resize(cols: number, rows: number) {
    this.resizeHandler({ cols, rows });
  }
}

vi.mock("@xterm/xterm", () => ({ Terminal: FakeTerminal }));
vi.mock("@xterm/addon-fit", () => ({ FitAddon: class { fit() {} } }));

class FakeWebSocket {
  static OPEN = 1;
  static instances: FakeWebSocket[] = [];
  readyState = 0;
  binaryType = "blob";
  sent: (string | Uint8Array)[] = [];
  closed = false;
  onopen: (() => void) | null = null;
  onmessage: ((ev: { data: unknown }) => void) | null = null;
  onclose: ((ev: { code: number }) => void) | null = null;
  constructor(public url: string) {
    FakeWebSocket.instances.push(this);
  }
  send(data: string | Uint8Array) {
    this.sent.push(data);
  }
  close() {
    this.closed = true;
  }
  serverOpen() {
    this.readyState = 1;
    this.onopen?.();
  }
}

const HOSTS = [
  { id: "h-pi", name: "pi-host", display_name: "Raspberry Pi", address: "192.168.1.72", kind: "sbc", status: "up" },
  { id: "h-vm", name: "proxmox-pve2-vm-110", display_name: "win-game", address: "192.168.1.92", kind: "vm", status: "up" },
  { id: "h-none", name: "ohne-ssh", display_name: "ohne-ssh", address: "10.0.0.9", kind: null, status: "up" },
];

function mockFetch(sessions: unknown[], ids: { terminal: string[]; console: string[] } = { terminal: ["h-pi", "h-vm"], console: ["h-vm"] }, hosts: unknown[] = HOSTS) {
  let n = 0;
  return vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input.toString();
    const method = init?.method ?? "GET";
    if (url.endsWith("/api/v1/hosts")) return new Response(JSON.stringify(hosts));
    if (url.endsWith("/api/v1/terminal/hosts")) return new Response(JSON.stringify(ids.terminal));
    if (url.endsWith("/api/v1/console/hosts")) return new Response(JSON.stringify(ids.console));
    if (url.endsWith("/api/v1/terminal/sessions") && method === "POST") {
      sessions.push(JSON.parse(init?.body as string));
      n += 1;
      return new Response(JSON.stringify({ session_id: `s${n}`, ws_url: `/api/v1/ws/terminal/s${n}` }));
    }
    throw new Error(`Unerwarteter Fetch in diesem Test: ${method} ${url}`);
  });
}

function renderPage(path = "/terminal") {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <TerminalPage />
    </MemoryRouter>,
  );
}

beforeEach(() => {
  FakeTerminal.instances = [];
  FakeWebSocket.instances = [];
  vi.stubGlobal("WebSocket", FakeWebSocket);
  useAuthStore.setState({
    accessToken: "tok",
    user: { id: "u1", username: "owner1", display_name: null, email: null, is_owner: true, locale: "de", permissions: ["*"] },
    status: "authenticated",
    mfaToken: null,
  });
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("TerminalPage", () => {
  it("ohne Server mit Terminal: verweist auf „Server & Zugänge“ statt auf eine Seite, die es nicht gibt", async () => {
    vi.stubGlobal("fetch", mockFetch([], { terminal: [], console: [] }));
    renderPage();
    const empty = await screen.findByTestId("terminal-empty");
    expect(empty.textContent).toContain("Noch kein Server mit Terminal");
    expect(empty.textContent).toContain("braucht einen SSH-Zugang");
    expect(screen.getByRole("link", { name: "SSH-Zugang einrichten" })).toHaveAttribute("href", "/settings/hosts");
    expect(document.body.textContent).not.toContain("Einstellungen → Hosts");
  });

  it("ohne Recht hosts.write kein Link (die Seite wäre nicht erreichbar), aber derselbe Hinweis", async () => {
    useAuthStore.setState({ user: { id: "u2", username: "viewer", display_name: null, email: null, is_owner: false, locale: "de", permissions: ["hosts.read", "hosts.execute"] } });
    vi.stubGlobal("fetch", mockFetch([], { terminal: [], console: [] }));
    renderPage();
    expect((await screen.findByTestId("terminal-empty")).textContent).toContain("braucht einen SSH-Zugang");
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
  });

  it("ganz ohne Server: Knopf „Server hinzufügen“", async () => {
    vi.stubGlobal("fetch", mockFetch([], { terminal: [], console: [] }, []));
    renderPage();
    const empty = await screen.findByTestId("terminal-empty");
    expect(empty.textContent).toContain("Noch kein Server angelegt");
    expect(screen.getByRole("link", { name: "Server hinzufügen" })).toHaveAttribute("href", "/settings/hosts");
  });

  it("Zugänge da, aber kein Terminal: das Modul ist aus, Link zu den Erweiterungen nur mit extensions.manage", async () => {
    const withAccess = HOSTS.map((h) => ({ ...h, credential: { kind: "ssh_key" } }));
    vi.stubGlobal("fetch", mockFetch([], { terminal: [], console: [] }, withAccess));
    renderPage();
    expect((await screen.findByTestId("terminal-empty")).textContent).toContain("Modul „Terminal“ eingeschaltet");
    expect(screen.getByRole("link", { name: "Module ansehen" })).toHaveAttribute("href", "/settings/extensions");
    cleanup();

    useAuthStore.setState({ user: { id: "u2", username: "op", display_name: null, email: null, is_owner: false, locale: "de", permissions: ["hosts.read", "hosts.execute", "hosts.write"] } });
    renderPage();
    await screen.findByTestId("terminal-empty");
    expect(screen.queryByRole("link", { name: "Module ansehen" })).not.toBeInTheDocument();
  });

  it("eine Suche ohne Treffer ist kein Leerzustand der Installation", async () => {
    vi.stubGlobal("fetch", mockFetch([]));
    renderPage();
    await screen.findByText("Raspberry Pi");
    fireEvent.change(screen.getByLabelText("Server suchen"), { target: { value: "gibtsnicht" } });
    expect(screen.getByText(/Kein Server passt zu „gibtsnicht“/)).toBeInTheDocument();
    expect(screen.queryByTestId("terminal-empty")).toBeNull();
  });

  it("bietet nur Hosts mit Terminal an, Konsole zusätzlich wo verfügbar", async () => {
    vi.stubGlobal("fetch", mockFetch([]));
    renderPage();
    await screen.findByText("Raspberry Pi");
    expect(screen.getByText("win-game")).toBeTruthy();
    expect(screen.queryByText("ohne-ssh")).toBeNull();
    expect(screen.getAllByRole("button", { name: "Terminal öffnen" })).toHaveLength(2);
    expect(screen.getByRole("link", { name: "Konsole" }).getAttribute("href")).toBe("/console/h-vm");
  });

  it("zeigt VMs und LXC desselben Knotens gemeinsam nach Gastnummer sortiert", async () => {
    const hosts = [
      { id: "lxc-102", title: "LXC 102", kind: "lxc", ref: "zuhause/lxc/pve1/102" },
      { id: "vm-101", title: "VM 101", kind: "vm", ref: "zuhause/qemu/pve1/101" },
      { id: "lxc-100", title: "LXC 100", kind: "lxc", ref: "zuhause/lxc/pve1/100" },
    ].map(({ id, title, kind, ref }) => ({
      id, name: id, display_name: title, kind, category: kind, parent_label: "pve1",
      provider_ext_id: "proxmox", provider_ref: ref,
    }));
    vi.stubGlobal("fetch", mockFetch([], { terminal: hosts.map((h) => h.id), console: [] }, hosts));
    renderPage();

    const tiles = await screen.findAllByRole("group");
    expect(tiles.map((tile) => tile.getAttribute("aria-label"))).toEqual(["LXC 100", "VM 101", "LXC 102"]);
  });

  it("erklärt Terminal und Konsole und dimmt die Knöpfe eines nicht erreichbaren Servers", async () => {
    const hosts = HOSTS.map((h) => ((h as { id: string }).id === "h-vm" ? { ...(h as object), status: "down" } : h));
    vi.stubGlobal("fetch", mockFetch([], undefined, hosts));
    renderPage();
    await screen.findByText("Raspberry Pi");
    expect(screen.getByTestId("terminal-explain")).toHaveTextContent("Terminal: SSH mit dem Zugang von Nodvard Deck.");
    expect(screen.getByTestId("terminal-explain")).toHaveTextContent("Konsole: Bildschirm des Gasts über Proxmox, geht auch ohne SSH.");
    const [pi, vm] = screen.getAllByRole("button", { name: "Terminal öffnen" });
    expect(pi).not.toHaveClass("opacity-50");
    expect(vm).toHaveClass("opacity-50");
    expect(vm).toHaveAttribute("title", expect.stringContaining("nicht erreichbar"));
    expect(screen.getByRole("link", { name: "Konsole" })).toHaveClass("opacity-50");
  });

  it("ein laut Proxmox ausgeschalteter Gast: gedimmt mit „Ausgeschaltet.“ und Plakette", async () => {
    const hosts = HOSTS.map((h) => ((h as { id: string }).id === "h-vm"
      ? { ...(h as object), status: "down", category: "vm", parent_label: "pve1", power_state: "stopped" } : h));
    vi.stubGlobal("fetch", mockFetch([], undefined, hosts));
    renderPage();
    await screen.findByText("Raspberry Pi");
    const [, vm] = screen.getAllByRole("button", { name: "Terminal öffnen" });
    expect(vm).toHaveClass("opacity-50");
    expect(vm).toHaveAttribute("title", "Ausgeschaltet. SSH mit dem Zugang von Nodvard Deck");
    expect(screen.getByRole("group", { name: "win-game" })).toHaveTextContent("VM auf pve1");
  });

  it("ein in Proxmox gelöschter Gast: gedimmt mit „Nicht mehr vorhanden.“, graue Ampel", async () => {
    const hosts = HOSTS.map((h) => ((h as { id: string }).id === "h-vm"
      ? { ...(h as object), status: "down", category: "vm", parent_label: "pve1", gone_since: "2026-10-16T08:00:00Z" } : h));
    vi.stubGlobal("fetch", mockFetch([], undefined, hosts));
    renderPage();
    await screen.findByText("Raspberry Pi");
    const [, vm] = screen.getAllByRole("button", { name: "Terminal öffnen" });
    expect(vm).toHaveClass("opacity-50");
    expect(vm).toHaveAttribute("title", "Nicht mehr vorhanden. SSH mit dem Zugang von Nodvard Deck");
    expect(screen.getByRole("img", { name: "nicht mehr vorhanden" })).toBeInTheDocument();
  });

  it("öffnet eine echte Sitzung: Ticket mit Terminalgröße, Bytes hin und zurück, Resize als Steuerframe", async () => {
    const sessions: unknown[] = [];
    vi.stubGlobal("fetch", mockFetch(sessions));
    renderPage();
    fireEvent.click((await screen.findAllByRole("button", { name: "Terminal öffnen" }))[0]);

    await waitFor(() => expect(FakeWebSocket.instances).toHaveLength(1));
    expect(sessions).toEqual([{ host_id: "h-pi", cols: 120, rows: 30 }]);
    const ws = FakeWebSocket.instances[0];
    expect(ws.url).toBe(`ws://${window.location.host}/api/v1/ws/terminal/s1`);
    expect(ws.binaryType).toBe("arraybuffer");

    act(() => ws.serverOpen());
    const term = FakeTerminal.instances[0];
    act(() => ws.onmessage?.({ data: new TextEncoder().encode("admin@pi-host:~$ ").buffer }));
    expect(new TextDecoder().decode(term.written[0] as Uint8Array)).toBe("admin@pi-host:~$ ");

    term.type("ls\r");
    expect(new TextDecoder().decode(ws.sent[0] as Uint8Array)).toBe("ls\r");

    term.resize(100, 40);
    expect(JSON.parse(ws.sent[1] as string)).toEqual({ type: "resize", cols: 100, rows: 40 });

    act(() => ws.onmessage?.({ data: JSON.stringify({ type: "exit", code: 0 }) }));
    expect(String(term.written.at(-1))).toContain("Sitzung beendet, Code 0");
    expect(screen.getByRole("button", { name: "Neu verbinden" })).toBeTruthy();
  });

  it("mehrere Tabs: Umschalten lässt die andere Sitzung offen, Schließen beendet nur die eigene", async () => {
    vi.stubGlobal("fetch", mockFetch([]));
    renderPage();
    const openButtons = await screen.findAllByRole("button", { name: "Terminal öffnen" });
    fireEvent.click(openButtons[0]);
    fireEvent.click(openButtons[0]);
    fireEvent.click(openButtons[1]);
    await waitFor(() => expect(FakeWebSocket.instances).toHaveLength(3));

    const tabs = screen.getAllByRole("tab").map((t) => t.textContent);
    expect(tabs).toEqual(["Raspberry Pi", "Raspberry Pi (2)", "win-game"]);
    expect(screen.getAllByRole("tab")[2].getAttribute("aria-selected")).toBe("true");

    fireEvent.click(screen.getAllByRole("tab")[0]);
    expect(FakeWebSocket.instances.every((ws) => !ws.closed)).toBe(true);

    fireEvent.click(screen.getByRole("button", { name: "Raspberry Pi (2) schließen" }));
    expect(FakeWebSocket.instances[1].closed).toBe(true);
    expect(FakeWebSocket.instances[0].closed).toBe(false);
    expect(FakeWebSocket.instances[2].closed).toBe(false);
    expect(screen.getAllByRole("tab").map((t) => t.textContent)).toEqual(["Raspberry Pi", "win-game"]);
  });

  it("Oeffnungsfehler vom Server wird im Klartext gezeigt", async () => {
    vi.stubGlobal("fetch", mockFetch([]));
    renderPage();
    fireEvent.click((await screen.findAllByRole("button", { name: "Terminal öffnen" }))[0]);
    await waitFor(() => expect(FakeWebSocket.instances).toHaveLength(1));
    const ws = FakeWebSocket.instances[0];
    act(() => ws.serverOpen());
    act(() => ws.onmessage?.({ data: JSON.stringify({ type: "error", message: "Host key mismatch" }) }));
    expect(await screen.findByText("Host key mismatch")).toBeTruthy();
  });

  it("Oeffnungsfehler mit leerem Grund zeigt trotzdem einen Satz statt nichts", async () => {
    vi.stubGlobal("fetch", mockFetch([]));
    renderPage();
    fireEvent.click((await screen.findAllByRole("button", { name: "Terminal öffnen" }))[0]);
    await waitFor(() => expect(FakeWebSocket.instances).toHaveLength(1));
    const ws = FakeWebSocket.instances[0];
    act(() => ws.serverOpen());
    act(() => ws.onmessage?.({ data: JSON.stringify({ type: "error", message: "" }) }));
    expect(await screen.findByText("Sitzung konnte nicht geöffnet werden.")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Neu verbinden" })).toBeTruthy();
  });

  it("Oeffnungsfehler: der deutsche Grund vom Server steht da (Server antwortet nicht)", async () => {
    vi.stubGlobal("fetch", mockFetch([]));
    renderPage();
    fireEvent.click((await screen.findAllByRole("button", { name: "Terminal öffnen" }))[0]);
    await waitFor(() => expect(FakeWebSocket.instances).toHaveLength(1));
    const ws = FakeWebSocket.instances[0];
    act(() => ws.serverOpen());
    const reason = "Server antwortet nicht (Zeitüberschreitung bei 192.168.2.10:22). Ist er eingeschaltet und im Netz?";
    act(() => ws.onmessage?.({ data: JSON.stringify({ type: "error", message: reason }) }));
    expect(await screen.findByText(reason)).toBeTruthy();
  });

  it("zeigt bei einem Ende durch Leerlauf oder entzogene Anmeldung den Grund statt nur „getrennt“", async () => {
    vi.stubGlobal("fetch", mockFetch([]));
    renderPage();
    fireEvent.click((await screen.findAllByRole("button", { name: "Terminal öffnen" }))[0]);
    await waitFor(() => expect(FakeWebSocket.instances).toHaveLength(1));
    const ws = FakeWebSocket.instances[0];
    act(() => ws.serverOpen());
    act(() => ws.onclose?.({ code: 4408 }));
    expect(await screen.findByText("Die Sitzung wurde wegen Leerlauf beendet.")).toBeTruthy();
  });

  it("Handy: Hostliste über dem Terminal statt 240 px daneben", async () => {
    vi.stubGlobal("fetch", mockFetch([]));
    renderPage();
    await screen.findByText("Raspberry Pi");
    const aside = screen.getByRole("complementary");
    expect(aside).toHaveClass("w-full", "lg:w-60");
    expect(aside).not.toHaveClass("w-60");
    expect(aside.parentElement).toHaveClass("flex-col", "lg:flex-row");
  });

  it("Handy: Liste wird ohne offenen Tab nicht fest abgeschnitten, der Hinweis passt zu jeder Breite", async () => {
    const hosts = HOSTS.map((h) => ((h as { id: string }).id === "h-vm" ? { ...(h as object), category: "vm", parent_label: "pve1" } : h));
    vi.stubGlobal("fetch", mockFetch([], undefined, hosts));
    renderPage();
    await screen.findByText("Raspberry Pi");
    expect(screen.getAllByRole("group")).toHaveLength(2);
    const list = screen.getByTestId("terminal-hostlist");
    // jsdom wertet keine Media Queries aus, daher die Klassen.
    expect(list).toHaveClass("max-h-[60dvh]", "overflow-auto", "sm:max-h-48", "lg:max-h-none");
    expect(list).not.toHaveClass("max-h-48");
    expect(screen.getByTestId("terminal-hint")).toHaveTextContent("Einen Server wählen, jede Sitzung öffnet sich als eigener Tab.");
  });

  it("?host=<id> öffnet direkt einen Tab", async () => {
    const sessions: unknown[] = [];
    vi.stubGlobal("fetch", mockFetch(sessions));
    renderPage("/terminal?host=h-vm");
    await waitFor(() => expect(FakeWebSocket.instances).toHaveLength(1));
    expect(sessions).toEqual([{ host_id: "h-vm", cols: 120, rows: 30 }]);
    expect(screen.getAllByRole("tab").map((t) => t.textContent)).toEqual(["win-game"]);
  });

  it("?host=…&scope=container&ref=… öffnet eine Shell im Container, auch ohne Terminal auf dem Server selbst", async () => {
    const sessions: unknown[] = [];
    vi.stubGlobal("fetch", mockFetch(sessions, { terminal: [], console: [] }, HOSTS.map((h) => ({ ...h, credential: { kind: "ssh_key" } }))));
    renderPage("/terminal?host=h-pi&scope=container&ref=nginx");
    await waitFor(() => expect(FakeWebSocket.instances).toHaveLength(1));
    expect(sessions).toEqual([{ host_id: "h-pi", cols: 120, rows: 30, scope: "container", ref: "nginx" }]);
    expect(screen.getAllByRole("tab").map((t) => t.textContent)).toEqual(["nginx @ Raspberry Pi"]);
  });

  it.each([
    "/terminal?host=h-pi&scope=container&ref=x%3Brm",
    "/terminal?host=h-pi&scope=container",
    "/terminal?host=h-pi&ref=nginx",
    "/terminal?host=h-pi&scope=Container&ref=nginx",
  ])("ein ungültiger oder halber Link %s öffnet gar nichts -- nie die Shell des Servers", async (path) => {
    const sessions: unknown[] = [];
    vi.stubGlobal("fetch", mockFetch(sessions));
    renderPage(path);
    expect(await screen.findByRole("alert")).toHaveTextContent("unvollständig oder ungültig");
    expect(sessions).toEqual([]);
    expect(FakeWebSocket.instances).toHaveLength(0);
    expect(screen.queryAllByRole("tab")).toHaveLength(0);
  });

  it("baut wss:// hinter HTTPS", () => {
    expect(terminalSocketUrl("/api/v1/ws/terminal/x", { protocol: "https:", host: "deck.home.example" })).toBe(
      "wss://deck.home.example/api/v1/ws/terminal/x",
    );
  });

  it.each([
    ["host_no_credential", true],
    ["host_not_configured", true],
    ["host_no_credential", false],
    ["host_not_configured", false],
  ])("behandelt %s passend zum Einrichtungsrecht (%s)", async (code, canWriteHosts) => {
    if (!canWriteHosts) {
      const user = useAuthStore.getState().user!;
      useAuthStore.setState({ user: { ...user, is_owner: false, permissions: ["hosts.read", "hosts.execute"] } });
    }
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.endsWith("/api/v1/hosts")) return new Response(JSON.stringify(HOSTS));
      if (url.endsWith("/api/v1/terminal/hosts")) return new Response(JSON.stringify([]));
      if (url.endsWith("/api/v1/console/hosts")) return new Response(JSON.stringify([]));
      if (url.endsWith("/api/v1/terminal/sessions") && init?.method === "POST") {
        return new Response(
          JSON.stringify({ detail: "Der Server ist für die Konsole nicht eingerichtet.", code }),
          { status: 404 },
        );
      }
      throw new Error(`Unerwarteter Fetch: ${url}`);
    }));
    renderPage("/terminal?host=h-pi&scope=container&ref=nginx");
    expect(await screen.findByText("Der Server ist für die Konsole nicht eingerichtet.")).toBeInTheDocument();
    const setup = screen.queryByRole("link", { name: "Server einrichten" });
    const retry = screen.queryByRole("button", { name: "Neu verbinden" });
    if (canWriteHosts) {
      expect(setup).toHaveAttribute("href", "/settings/hosts/h-pi");
      expect(setup).toHaveAttribute("target", "_blank");
      expect(retry).toBeInTheDocument();
    } else {
      expect(setup).toBeNull();
      expect(retry).toBeNull();
    }
  });

  it.each([
    [undefined, "Der Container „nginx“ ist gestoppt. Starte ihn zuerst auf der Docker-Seite."],
    ["container_paused", "Der Container „nginx“ ist pausiert. Setze ihn zuerst direkt auf dem Server fort."],
  ])("öffnet beim erneuten Verbinden eine neue Sitzung (%s)", async (reasonCode, message) => {
    const sessions: unknown[] = [];
    vi.stubGlobal("fetch", mockFetch(sessions, { terminal: [], console: [] }, HOSTS.map((h) => ({ ...h, credential: { kind: "ssh_key" } }))));
    renderPage("/terminal?host=h-pi&scope=container&ref=nginx");
    await waitFor(() => expect(FakeWebSocket.instances).toHaveLength(1));
    const ws = FakeWebSocket.instances[0];
    act(() => ws.serverOpen());
    act(() => ws.onmessage?.({
      data: JSON.stringify({
        type: "error",
        code: "container_stopped",
        reason_code: reasonCode,
        message,
      }),
    }));
    expect(await screen.findByText(message)).toBeInTheDocument();
    const setup = screen.queryByRole("link", { name: "Container öffnen" });
    if (reasonCode === "container_paused") {
      expect(setup).not.toBeInTheDocument();
    } else {
      expect(setup).toHaveAttribute("href", "/ext/docker/matrix?host=h-pi");
      expect(setup).toHaveAttribute("target", "_blank");
    }
    fireEvent.click(screen.getByRole("button", { name: "Neu verbinden" }));
    await waitFor(() => expect(FakeWebSocket.instances).toHaveLength(2));
    expect(sessions).toHaveLength(2);
    expect(sessions[1]).toEqual(sessions[0]);
  });

  it("verweist bei einem fehlenden Terminal-Anbieter auf die Erweiterungen", async () => {
    vi.stubGlobal("fetch", mockFetch([]));
    renderPage("/terminal?host=h-pi");
    await waitFor(() => expect(FakeWebSocket.instances).toHaveLength(1));
    const ws = FakeWebSocket.instances[0];
    act(() => ws.onmessage?.({
      data: JSON.stringify({ type: "error", code: "shell_no_provider", message: "Für diese Konsole ist derzeit kein Modul aktiv." }),
    }));
    act(() => ws.onclose?.({ code: 4501 }));

    expect(await screen.findByRole("link", { name: "Erweiterungen öffnen" })).toHaveAttribute("href", "/settings/extensions");
    expect(screen.queryByRole("button", { name: "Neu verbinden" })).not.toBeInTheDocument();
  });

  it("verbindet die Container-Konsole erneut, wenn das Ziel wieder verfügbar ist", async () => {
    const sessions: unknown[] = [];
    vi.stubGlobal("fetch", mockFetch(sessions, { terminal: [], console: [] }));
    renderPage("/terminal?host=h-pi&scope=container&ref=nginx");
    await waitFor(() => expect(FakeWebSocket.instances).toHaveLength(1));
    act(() => FakeWebSocket.instances[0].onclose?.({ code: 4501 }));

    fireEvent.click(await screen.findByRole("button", { name: "Neu verbinden" }));

    await waitFor(() => expect(FakeWebSocket.instances).toHaveLength(2));
    expect(sessions).toHaveLength(2);
    expect(sessions[1]).toEqual(sessions[0]);
  });
});
