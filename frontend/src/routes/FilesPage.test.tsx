import { act, fireEvent, render as renderPlain, screen, waitFor, within } from "@testing-library/react";
import { useEffect } from "react";
import type { ReactElement } from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { GlobalDialogs } from "../components/GlobalDialogs";
import { HANDOVER_BUSY_TEXT } from "../lib/download";
import { useAuthStore } from "../state/auth";
import { useDialogsStore } from "../state/dialogs";
import { FilesPage, uploadNotice } from "./FilesPage";

/** Die Seite liest und schreibt die Adresse (`?source=`, `?host=`, `?path=`); im Betrieb steckt sie immer in einem Router. */
function render(ui: ReactElement, initialEntry = "/files") {
  return renderPlain(<MemoryRouter initialEntries={[initialEntry]}>{ui}</MemoryRouter>);
}

// Transfer-Fortschritt kommt im Betrieb über den WS-Hub (`runs.<id>`) -- hier ein
// Stellvertreter, über den ein Test das "succeeded"/"failed" des Laufs selbst schickt.
const wsHandlers = new Map<string, (payload: unknown) => void>();
vi.mock("../lib/ws", () => ({
  useWsSubscription: (channel: string | null | undefined, handler: (payload: unknown) => void) => {
    useEffect(() => {
      if (!channel) return;
      wsHandlers.set(channel, handler);
      return () => { wsHandlers.delete(channel); };
    }, [channel]);
  },
}));

/** Ein DataTransfer-Ersatz verbindet dragStart und drop, da jsdom kein natives Drag-and-drop anbietet. */
function makeDataTransfer() {
  const store = new Map<string, string>();
  const types: string[] = [];
  return {
    effectAllowed: "none",
    dropEffect: "none",
    get types() {
      return types;
    },
    setData(type: string, value: string) {
      store.set(type, value);
      if (!types.includes(type)) types.push(type);
    },
    getData(type: string) {
      return store.get(type) ?? "";
    },
  };
}

const SOURCES = [
  { source_id: "ssh-sftp:pve2", label: "SSH (SFTP): pve2", icon: "server", caps: { write: true, rename: true, remove: true, mkdir: true, search: false, range_read: true } },
  { source_id: "nextcloud", label: "Nextcloud", icon: "cloud", caps: { write: true, rename: true, remove: true, mkdir: true, search: true, range_read: true } },
];

const POWER_ROOT = [
  { name: "notes.txt", path: "/notes.txt", is_dir: false, size: 42, modified_at: null, mime: "text/plain" },
  { name: "docs", path: "/docs", is_dir: true, size: null, modified_at: null, mime: null },
];

// Ordnerinhalt der pve2-Quelle -- Tests können ihn ersetzen (Links etc.).
let powerRoot: unknown[] = POWER_ROOT;

let mkdirCalls: unknown[];
let renameCalls: unknown[];
let removeCalls: unknown[];
let transferCount: number;

function mockFetch(onTransfer?: (body: unknown) => void) {
  return vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input.toString();
    const method = init?.method ?? "GET";

    if (url.endsWith("/api/v1/files/sources") && method === "GET") {
      return new Response(JSON.stringify(SOURCES), { status: 200 });
    }
    if (url.includes("/api/v1/files/ssh-sftp%3Apve2/list") && method === "GET") {
      return new Response(JSON.stringify({ items: powerRoot }), { status: 200 });
    }
    if (url.includes("/api/v1/files/nextcloud/list") && method === "GET") {
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }
    if (url.includes("/api/v1/files/ssh-sftp%3Apve2/download?path=%2Fnotes.txt") && method === "GET") {
      return new Response("Einkaufsliste: Milch", { status: 200 });
    }
    if (url.endsWith("/api/v1/files/transfer") && method === "POST") {
      const body = JSON.parse(init!.body as string);
      onTransfer?.(body);
      return new Response(JSON.stringify({ run_id: `run-${++transferCount}` }), { status: 200 });
    }
    if (url.endsWith("/api/v1/files/ssh-sftp%3Apve2/mkdir") && method === "POST") {
      mkdirCalls.push(JSON.parse(init!.body as string));
      return new Response(JSON.stringify({}), { status: 200 });
    }
    if (url.endsWith("/api/v1/files/ssh-sftp%3Apve2/rename") && method === "POST") {
      renameCalls.push(JSON.parse(init!.body as string));
      return new Response(JSON.stringify({}), { status: 200 });
    }
    if (url.endsWith("/api/v1/files/ssh-sftp%3Apve2/remove") && method === "POST") {
      removeCalls.push(JSON.parse(init!.body as string));
      return new Response(JSON.stringify({}), { status: 200 });
    }
    throw new Error(`Unerwarteter Fetch in diesem Test: ${method} ${url}`);
  });
}

beforeEach(() => {
  useAuthStore.setState({
    accessToken: "tok", status: "authenticated", mfaToken: null,
    user: { id: "owner", username: "test", display_name: null, email: null, is_owner: false, locale: "de", permissions: [] },
  });
  useDialogsStore.setState({ confirmPending: null, promptPending: null });
  mkdirCalls = [];
  renameCalls = [];
  removeCalls = [];
  transferCount = 0;
  powerRoot = POWER_ROOT;
  wsHandlers.clear();
});

describe("FilesPage Suche", () => {
  it("sendet während einer Suche weder per Klick noch per Enter eine zweite Anfrage", async () => {
    let finish!: (response: Response) => void;
    const pending = new Promise<Response>((resolve) => { finish = resolve; });
    const fallback = mockFetch();
    const search = vi.fn(() => pending);
    vi.stubGlobal("fetch", (input: RequestInfo | URL, init?: RequestInit) =>
      String(input).includes("/files/search/page") ? search() : fallback(input, init));
    render(<FilesPage />);
    await screen.findByText("⠿ notes.txt", {}, { timeout: 5000 });
    const input = screen.getByLabelText("Suchbegriff");
    const button = screen.getByRole("button", { name: "Suchen" });
    fireEvent.change(input, { target: { value: "notes" } });
    fireEvent.click(button);
    fireEvent.keyDown(input, { key: "Enter" });
    fireEvent.click(button);
    expect(search).toHaveBeenCalledTimes(1);
    await act(async () => finish(Response.json({ items: [], total: 0 })));
    expect(button).toBeEnabled();
  });

  it.each([[], [{ source_id: "nextcloud", entry: POWER_ROOT[0] }]].map((hits) => ({ hits })))(
    "kennzeichnet unvollständige Suchergebnisse ($hits.length Treffer)",
    async ({ hits }) => {
      const fallback = mockFetch();
      vi.stubGlobal("fetch", (input: RequestInfo | URL, init?: RequestInit) =>
        String(input).includes("/files/search/page")
          ? Promise.resolve(Response.json({ items: hits, total: hits.length, failed_sources: ["nextcloud"] }))
          : fallback(input, init),
      );
      render(<FilesPage />);
      const input = await screen.findByRole("textbox", { name: "Suchbegriff" }, { timeout: 5000 });
      fireEvent.change(input, { target: { value: "notes" } });
      fireEvent.click(screen.getByRole("button", { name: "Suchen" }));

      expect(await screen.findByText(
        "Die Suche ist unvollständig. Mindestens eine Ordnerliste oder ein Dateiinhalt konnte nicht gelesen werden.",
        {}, { timeout: 5000 },
      )).toBeInTheDocument();
      expect(screen.queryByText("Keine Treffer.")).toBeNull();
      if (hits.length) expect(screen.getByText("/notes.txt")).toBeInTheDocument();
    },
  );

  it("zeigt keine verspäteten Treffer nach einer leeren Suche", async () => {
    let resolveSearch!: (response: Response) => void;
    const pending = new Promise<Response>((resolve) => { resolveSearch = resolve; });
    const fallback = mockFetch();
    const fetchMock = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      return String(input).includes("/files/search") ? pending : fallback(input, init);
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<FilesPage />);
    await screen.findByRole("button", { name: "docs" });
    const input = screen.getByPlaceholderText("Suche über alle Quellen …");
    fireEvent.change(input, { target: { value: "notes" } });
    fireEvent.click(screen.getByRole("button", { name: "Suchen" }));
    fireEvent.change(input, { target: { value: "" } });
    fireEvent.keyDown(input, { key: "Enter" });

    await act(async () => {
      resolveSearch(Response.json({ items: [{ source_id: "nextcloud", entry: POWER_ROOT[0] }], next_cursor: null, total: 1 }));
      await pending;
    });
    expect(screen.getByRole("alert")).toHaveTextContent("Bitte einen Suchbegriff eingeben.");
    expect(screen.queryByText(/Suchergebnisse für/)).toBeNull();
    expect(fetchMock.mock.calls.filter(([url]) => String(url).includes("/files/search"))).toHaveLength(1);
  });

  it("startet nach einer laufenden Anfrage die zuletzt mit Enter abgeschickte Suche", async () => {
    let finish!: (response: Response) => void;
    const pending = new Promise<Response>((resolve) => { finish = resolve; });
    const fallback = mockFetch();
    const queries: string[] = [];
    vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://deck");
      if (!url.pathname.endsWith("/files/search/page")) return fallback(input, init);
      const query = url.searchParams.get("q")!;
      queries.push(query);
      if (query === "alt") return pending;
      const entry = { ...POWER_ROOT[0], name: "aktuell.pdf", path: "/aktuell.pdf" };
      return Response.json({ items: [{ source_id: "nextcloud", entry }], total: 1 });
    });
    render(<FilesPage />);
    await screen.findByRole("button", { name: "docs" });
    const input = screen.getByLabelText("Suchbegriff");
    for (const value of ["alt", "dazwischen", "aktuell"]) {
      fireEvent.change(input, { target: { value } });
      fireEvent.keyDown(input, { key: "Enter" });
    }
    expect(queries).toEqual(["alt"]);
    await act(async () => finish(Response.json({ items: [{ source_id: "nextcloud", entry: POWER_ROOT[0] }], total: 1 })));
    expect(queries).toEqual(["alt", "aktuell"]);
    expect(await screen.findByText("/aktuell.pdf")).toBeInTheDocument();
    expect(screen.queryByText("/notes.txt")).not.toBeInTheDocument();
  });

  it.each([
    ["Klick", ""], ["Enter", ""], ["Klick", "   "], ["Enter", "   "],
  ])("weist leere Suchbegriffe mit %s zurück: %j", async (action, value) => {
    const fetchMock = mockFetch();
    vi.stubGlobal("fetch", fetchMock);
    render(<FilesPage />);
    await screen.findByRole("button", { name: "docs" });
    const input = screen.getByPlaceholderText("Suche über alle Quellen …");
    fireEvent.change(input, { target: { value } });
    if (action === "Klick") fireEvent.click(screen.getByRole("button", { name: "Suchen" }));
    else fireEvent.keyDown(input, { key: "Enter" });

    expect(screen.getByRole("alert")).toHaveTextContent("Bitte einen Suchbegriff eingeben.");
    expect(input).toHaveAccessibleDescription("Bitte einen Suchbegriff eingeben.");
    expect(input).toHaveAttribute("aria-invalid", "true");
    expect(fetchMock.mock.calls.filter(([url]) => String(url).includes("/files/search"))).toHaveLength(0);
    expect(screen.queryByText(/Suchergebnisse für/)).toBeNull();

    fireEvent.change(input, { target: { value: "notes" } });
    expect(screen.queryByRole("alert")).toBeNull();
    expect(input).toHaveAttribute("aria-invalid", "false");
  });

  it.each(["", "   "])("zeigt frühere Treffer nicht für die leere Eingabe %j", async (value) => {
    const fallback = mockFetch();
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).includes("/files/search/page?q=notes")) {
        return Response.json({ items: [{ source_id: "nextcloud", entry: POWER_ROOT[0] }], next_cursor: null, total: 1 });
      }
      return fallback(input, init);
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<FilesPage />);
    await screen.findByRole("button", { name: "docs" });
    const input = screen.getByPlaceholderText("Suche über alle Quellen …");
    fireEvent.change(input, { target: { value: "notes" } });
    fireEvent.click(screen.getByRole("button", { name: "Suchen" }));
    expect(await screen.findByText("/notes.txt")).toBeInTheDocument();

    fireEvent.change(input, { target: { value } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(screen.getByRole("alert")).toHaveTextContent("Bitte einen Suchbegriff eingeben.");
    expect(screen.queryByText("/notes.txt")).toBeNull();
    expect(screen.queryByText(/Suchergebnisse für/)).toBeNull();
    expect(fetchMock.mock.calls.filter(([url]) => String(url).includes("/files/search"))).toHaveLength(1);
  });
});

describe("FilesPage Server-Quellen", () => {
  it("zeigt bei einer Server-Quelle Status und Betriebssystem, bei anderen Quellen nichts davon", async () => {
    const calls: string[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      calls.push(url);
      if (url.endsWith("/api/v1/files/sources")) {
        return new Response(JSON.stringify([{ ...SOURCES[0], host_id: "h-pve2" }, SOURCES[1]]), { status: 200 });
      }
      if (url.endsWith("/api/v1/hosts")) {
        return new Response(JSON.stringify([{ id: "h-pve2", name: "pve2", status: "up", os_family: "proxmox" }]), { status: 200 });
      }
      if (url.includes("/list")) return new Response(JSON.stringify({ items: [] }), { status: 200 });
      throw new Error(`Unerwarteter Fetch in diesem Test: ${url}`);
    }));
    render(<FilesPage />);
    const label = await screen.findByTestId("source-host-ssh-sftp:pve2");
    expect(label.textContent).toContain("SSH (SFTP): pve2");
    expect(label.textContent).toContain("Proxmox");
    expect(within(label).getByRole("img").getAttribute("aria-label")).toBe("erreichbar");
    expect(screen.queryByTestId("source-host-nextcloud")).toBeNull();
  });

  it("ein ausgeschalteter Gast steht grau als „aus“ da, nicht als nicht erreichbar", async () => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/api/v1/files/sources")) {
        return new Response(JSON.stringify([{ ...SOURCES[0], host_id: "h-pve2" }, SOURCES[1]]), { status: 200 });
      }
      if (url.endsWith("/api/v1/hosts")) {
        return new Response(JSON.stringify([{ id: "h-pve2", name: "pve2", status: "down", os_family: "linux", power_state: "stopped" }]), { status: 200 });
      }
      if (url.includes("/list")) return new Response(JSON.stringify({ items: [] }), { status: 200 });
      throw new Error(`Unerwarteter Fetch in diesem Test: ${url}`);
    }));
    render(<FilesPage />);
    const label = await screen.findByTestId("source-host-ssh-sftp:pve2");
    expect(within(label).getByRole("img").getAttribute("aria-label")).toBe("aus");
    expect(label.textContent).toContain("Linux · aus");
  });

  it("ein beim Anbieter gelöschter Gast steht grau als „nicht mehr vorhanden“ da", async () => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/api/v1/files/sources")) {
        return new Response(JSON.stringify([{ ...SOURCES[0], host_id: "h-pve2" }, SOURCES[1]]), { status: 200 });
      }
      if (url.endsWith("/api/v1/hosts")) {
        return new Response(
          JSON.stringify([{ id: "h-pve2", name: "pve2", status: "down", os_family: "linux", gone_since: "2026-10-16T08:00:00+00:00" }]),
          { status: 200 },
        );
      }
      if (url.includes("/list")) return new Response(JSON.stringify({ items: [] }), { status: 200 });
      throw new Error(`Unerwarteter Fetch in diesem Test: ${url}`);
    }));
    render(<FilesPage />);
    const label = await screen.findByTestId("source-host-ssh-sftp:pve2");
    expect(within(label).getByRole("img").getAttribute("aria-label")).toBe("nicht mehr vorhanden");
    expect(label.textContent).toContain("Linux · nicht mehr vorhanden");
  });

  it("ohne Server-Quellen fragt die Seite die Serverliste gar nicht erst ab", async () => {
    const calls: string[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      calls.push(url);
      if (url.endsWith("/api/v1/files/sources")) return new Response(JSON.stringify([SOURCES[1]]), { status: 200 });
      if (url.includes("/list")) return new Response(JSON.stringify({ items: [] }), { status: 200 });
      throw new Error(`Unerwarteter Fetch in diesem Test: ${url}`);
    }));
    render(<FilesPage />);
    await waitFor(() => expect(calls.some((c) => c.includes("/api/v1/files/nextcloud/list"))).toBe(true));
    expect(calls.some((c) => c.endsWith("/api/v1/hosts"))).toBe(false);
  });
});

describe("FilesPage Vorschau", () => {
  it("„Ansehen“ zeigt eine Textdatei über der Liste, ein zweiter Klick schließt sie; Ordner haben keinen Knopf", async () => {
    vi.stubGlobal("fetch", mockFetch());
    render(<FilesPage />);
    const row = (await screen.findByText("⠿ notes.txt")).closest("tr")!;
    expect(within(screen.getByText("docs").closest("tr")!).queryByRole("button", { name: "Ansehen" })).toBeNull();

    const view = within(row).getByRole("button", { name: "Ansehen" });
    fireEvent.click(view);
    const dialog = await screen.findByRole("dialog", { name: "Vorschau: notes.txt" });
    expect(await within(dialog).findByText("Einkaufsliste: Milch")).toBeInTheDocument();
    expect(view).toHaveAttribute("aria-pressed", "true");

    fireEvent.click(view);
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Vorschau: notes.txt" })).toBeNull());
  });
});

describe("FilesPage Drag&Drop", () => {
  it("zieht eine Datei auf eine andere Quelle: Zielordner-Dialog öffnet mit dieser Quelle, Bestätigen kopiert", async () => {
    let transferBody: unknown = null;
    vi.stubGlobal("fetch", mockFetch((body) => (transferBody = body)));
    render(<FilesPage />);

    const fileRow = (await screen.findByText("⠿ notes.txt")).closest("tr")!;
    const nextcloudEntry = await screen.findByRole("button", { name: "Nextcloud" });

    const dataTransfer = makeDataTransfer();
    fireEvent.dragStart(fileRow, { dataTransfer });
    fireEvent.drop(nextcloudEntry, { dataTransfer });

    // Ordner-Auswahl: nicht mehr blind in die Wurzel -- erst wählen.
    const dialog = await screen.findByRole("dialog");
    expect(transferBody).toBeNull();
    const sourceList = within(dialog).getByRole("list", { name: "Zielquelle" });
    expect(within(sourceList).getByRole("button", { name: "Nextcloud" })).toHaveAttribute("aria-pressed", "true");
    fireEvent.click(within(dialog).getByRole("button", { name: "Hierher kopieren" }));

    await waitFor(() => expect(transferBody).not.toBeNull());
    expect(transferBody).toEqual({
      from: { source: "ssh-sftp:pve2", path: "/notes.txt" },
      to: { source: "nextcloud", path: "/notes.txt" },
    });
  });

  it("zieht eine Datei in einen Ordner derselben Quelle", async () => {
    let transferBody: unknown = null;
    vi.stubGlobal("fetch", mockFetch((body) => (transferBody = body)));
    render(<FilesPage />);

    const fileRow = (await screen.findByText("⠿ notes.txt")).closest("tr")!;
    const folderRow = (await screen.findByText("docs")).closest("tr")!;

    const dataTransfer = makeDataTransfer();
    fireEvent.dragStart(fileRow, { dataTransfer });
    fireEvent.drop(folderRow, { dataTransfer });

    await waitFor(() => expect(transferBody).not.toBeNull());
    expect(transferBody).toEqual({
      from: { source: "ssh-sftp:pve2", path: "/notes.txt" },
      to: { source: "ssh-sftp:pve2", path: "/docs/notes.txt" },
    });
  });

  it("Ordner sind nicht ziehbar (draggable=false), nur Dateien", async () => {
    vi.stubGlobal("fetch", mockFetch());
    render(<FilesPage />);

    const folderRow = (await screen.findByText("docs")).closest("tr")!;
    const fileRow = (await screen.findByText("⠿ notes.txt")).closest("tr")!;

    expect(folderRow).toHaveAttribute("draggable", "false");
    expect(fileRow).toHaveAttribute("draggable", "true");
  });

  it("überspringt den Transfer, wenn Ziel und Quelle identisch sind, statt sinnlos zu kopieren", async () => {
    const fetchMock = mockFetch();
    vi.stubGlobal("fetch", fetchMock);
    render(<FilesPage />);

    const fileRow = (await screen.findByText("⠿ notes.txt")).closest("tr")!;
    // "SSH (SFTP): pve2" erscheint zweimal (Seitenleiste UND Breadcrumb, wenn diese
    // Quelle aktiv ist) -- die Seitenleiste ist im DOM immer die erste.
    const [powerEntry] = await screen.findAllByRole("button", { name: "SSH (SFTP): pve2" });

    const dataTransfer = makeDataTransfer();
    fireEvent.dragStart(fileRow, { dataTransfer });
    fireEvent.drop(powerEntry, { dataTransfer });
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "Hierher kopieren" }));

    expect(await screen.findByText(/Ziel ist identisch mit der Quelle/)).toBeInTheDocument();
    expect(fetchMock).not.toHaveBeenCalledWith(expect.stringContaining("/files/transfer"), expect.anything());
  });
});

/** GlobalDialogs mitrendern, damit Dateiaktionen über die sichtbaren Dialoge bestätigt werden. */
describe("FilesPage Handy-Layout", () => {
  it("Quellen stehen auf schmalen Bildschirmen über der Liste, die Tabelle scrollt in sich", async () => {
    vi.stubGlobal("fetch", mockFetch());
    render(<FilesPage />);

    await screen.findByText("⠿ notes.txt");
    const sidebar = screen.getByRole("heading", { name: "Dateien" }).parentElement!;
    expect(sidebar).toHaveClass("w-full", "lg:w-48");
    expect(sidebar).not.toHaveClass("w-48");
    expect(sidebar.parentElement).toHaveClass("flex-col", "lg:flex-row");
    expect(screen.getByRole("table").parentElement).toHaveClass("overflow-x-auto");
  });

  it("unter 640 px wird jede Zeile zur Karte mit allen Knöpfen, ab sm bleibt es die Tabelle", async () => {
    vi.stubGlobal("fetch", mockFetch());
    render(<FilesPage />);

    const card = (await screen.findByText("⠿ notes.txt")).closest("tr")!;
    // Karte: Zeile gestapelt; Tabelle, Kopf und Zeile kehren ab `sm` zur Tabelle zurück.
    expect(card).toHaveClass("flex", "flex-col", "sm:table-row");
    expect(screen.getByRole("table")).toHaveClass("block", "sm:table");
    expect(screen.getByRole("table").querySelector("thead")).toHaveClass("hidden", "sm:table-header-group");
    // Laden, Kopieren, Umbenennen und Löschen sind in der Karte erreichbar; die Knöpfe dürfen umbrechen.
    for (const name of ["Laden", "Kopieren nach …", "Umbenennen", "Löschen"]) {
      expect(within(card).getByRole("button", { name })).toBeEnabled();
    }
    const buttons = within(card).getByRole("button", { name: "Löschen" }).parentElement!;
    expect(buttons).toHaveClass("flex-wrap");
    expect(buttons.closest("td")).toHaveClass("block", "sm:table-cell");
    // Werte tragen ihre Beschriftung; bei einem Ordner ist die Größe leer, die leere Zelle fällt auf dem Handy weg.
    expect([...card.querySelectorAll("td[data-label]")].map((td) => td.getAttribute("data-label"))).toEqual(["Größe", "Geändert"]);
    const folderSize = screen.getByRole("button", { name: "docs" }).closest("tr")!.querySelector("td[data-label='Größe']")!;
    expect(folderSize).toBeEmptyDOMElement();
    expect(folderSize).toHaveClass("empty:hidden", "sm:empty:table-cell");
    expect(card).toHaveAttribute("role", "row");
  });
});

describe("FilesPage Dialoge (Umbenennen/Löschen/Neuer-Ordner)", () => {
  it("bricht das Löschen ab, wenn der Bestätigungsdialog abgebrochen wird", async () => {
    vi.stubGlobal("fetch", mockFetch());
    render(
      <>
        <FilesPage />
        <GlobalDialogs />
      </>,
    );

    const deleteButtons = await screen.findAllByRole("button", { name: "Löschen" });
    fireEvent.click(deleteButtons[0]); // notes.txt ist die erste Zeile

    await screen.findByText("'notes.txt' wirklich löschen?");
    fireEvent.click(screen.getByRole("button", { name: "Abbrechen" }));

    await waitFor(() => expect(screen.queryByText("'notes.txt' wirklich löschen?")).not.toBeInTheDocument());
    expect(removeCalls).toHaveLength(0);
  });

  it("löscht, sobald im echten Dialog bestätigt wird", async () => {
    vi.stubGlobal("fetch", mockFetch());
    render(
      <>
        <FilesPage />
        <GlobalDialogs />
      </>,
    );

    const deleteButtons = await screen.findAllByRole("button", { name: "Löschen" });
    fireEvent.click(deleteButtons[0]);

    await screen.findByText("'notes.txt' wirklich löschen?");
    const dialog = within(screen.getByRole("dialog"));
    fireEvent.click(dialog.getByRole("button", { name: "Löschen" }));

    await waitFor(() => expect(removeCalls).toEqual([{ path: "/notes.txt", recursive: false }]));
  });

  it("legt einen Ordner an, mit dem im echten Prompt-Dialog eingegebenen Namen", async () => {
    vi.stubGlobal("fetch", mockFetch());
    render(
      <>
        <FilesPage />
        <GlobalDialogs />
      </>,
    );

    fireEvent.click(await screen.findByRole("button", { name: "+ Ordner" }));
    const dialog = within(await screen.findByRole("dialog"));
    await dialog.findByText("Name des neuen Ordners:");
    fireEvent.change(dialog.getByRole("textbox"), { target: { value: "neuer-ordner" } });
    fireEvent.click(dialog.getByRole("button", { name: "OK" }));

    await waitFor(() => expect(mkdirCalls).toEqual([{ path: "/neuer-ordner" }]));
  });

  it("bricht Umbenennen ab, wenn der Prompt-Dialog leer bestätigt wird", async () => {
    vi.stubGlobal("fetch", mockFetch());
    render(
      <>
        <FilesPage />
        <GlobalDialogs />
      </>,
    );

    const renameButtons = await screen.findAllByRole("button", { name: "Umbenennen" });
    fireEvent.click(renameButtons[0]);

    const dialog = within(await screen.findByRole("dialog"));
    const input = dialog.getByRole("textbox");
    expect(input).toHaveValue("notes.txt"); // Startwert ist der aktuelle Name
    fireEvent.change(input, { target: { value: "" } });
    fireEvent.click(dialog.getByRole("button", { name: "OK" }));

    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(renameCalls).toHaveLength(0);
  });
});

/** Der XMLHttpRequest-Ersatz zeichnet Uploads auf und löst Fortschritts- sowie Abschlussereignisse aus. */
describe("FilesPage Upload-Fortschritt", () => {
  it("zeigt den Fortschrittsbalken während des Uploads und blendet ihn danach aus", async () => {
    vi.stubGlobal("fetch", mockFetch());

    let capturedXhr: FakeXhr | null = null;
    class FakeXhr {
      upload = { onprogress: null as ((e: { lengthComputable: boolean; loaded: number; total: number }) => void) | null };
      onload: (() => void) | null = null;
      onerror: (() => void) | null = null;
      status = 200;
      openedUrl = "";
      open(_method: string, url: string) {
        this.openedUrl = url;
      }
      setRequestHeader() {
        /* no-op im Fake */
      }
      send() {
        capturedXhr = this;
      }
    }
    vi.stubGlobal("XMLHttpRequest", FakeXhr as unknown as typeof XMLHttpRequest);

    render(<FilesPage />);
    const file = new File(["hallo welt"], "notiz.txt", { type: "text/plain" });
    await screen.findByRole("button", { name: "Hochladen" });
    const input = document.querySelector('input[type="file"]') as HTMLInputElement;
    expect(input).not.toBeNull();
    fireEvent.change(input, { target: { files: [file] } });

    await waitFor(() => expect(capturedXhr).not.toBeNull());
    expect(capturedXhr!.openedUrl).toContain("/upload?path=");

    act(() => capturedXhr!.upload.onprogress?.({ lengthComputable: true, loaded: 5, total: 10 }));
    await screen.findByText(/notiz\.txt.*wird hochgeladen … 50%/);
    expect(screen.getByRole("progressbar")).toHaveAttribute("aria-valuenow", "50");

    act(() => capturedXhr!.upload.onprogress?.({ lengthComputable: true, loaded: 10, total: 10 }));
    await screen.findByText(/wird hochgeladen … 100%/);

    act(() => capturedXhr!.onload?.());
    await waitFor(() => expect(screen.queryByRole("progressbar")).not.toBeInTheDocument());
    await screen.findByText("'notiz.txt' hochgeladen.");
  });

  it("zeigt nach dem Hochladen den Hinweis der Quelle", async () => {
    vi.stubGlobal("fetch", mockFetch());
    let capturedXhr: FakeXhr | null = null;
    class FakeXhr {
      upload = { onprogress: null };
      onload: (() => void) | null = null;
      onerror: (() => void) | null = null;
      status = 200;
      responseText = JSON.stringify({ name: "main.py", path: "/main.py", is_dir: false, metadata: { notice: "Erst nach einem Neustart aktiv." } });
      open() {}
      setRequestHeader() {}
      send() {
        capturedXhr = this;
      }
    }
    vi.stubGlobal("XMLHttpRequest", FakeXhr as unknown as typeof XMLHttpRequest);

    render(<FilesPage />);
    await screen.findByRole("button", { name: "Hochladen" });
    const input = document.querySelector('input[type="file"]') as HTMLInputElement;
    fireEvent.change(input, { target: { files: [new File(["x"], "main.py")] } });
    await waitFor(() => expect(capturedXhr).not.toBeNull());
    act(() => capturedXhr!.onload?.());
    await screen.findByText("'main.py' hochgeladen. Erst nach einem Neustart aktiv.");
  });
});

describe("uploadNotice", () => {
  it("nimmt nur einen kurzen Text aus metadata.notice", () => {
    expect(uploadNotice(JSON.stringify({ metadata: { notice: "  Hinweis  " } }))).toBe("Hinweis");
    expect(uploadNotice(JSON.stringify({ metadata: { notice: "x".repeat(500) } }))).toHaveLength(200);
    for (const body of ["", "kein json", "null", "{}", JSON.stringify({ metadata: { notice: 5 } }), JSON.stringify({ metadata: { notice: " " } })]) {
      expect(uploadNotice(body)).toBeNull();
    }
  });
});

describe("FilesPage Zielordner-Dialog", () => {
  async function openPickerFor(name: string) {
    const row = (await screen.findByText(`⠿ ${name}`)).closest("tr")!;
    fireEvent.click(within(row).getByRole("button", { name: "Kopieren nach …" }));
    return screen.findByRole("dialog");
  }

  async function moveToDocs() {
    const dialog = await openPickerFor("notes.txt");
    fireEvent.click(await within(dialog).findByRole("button", { name: "docs" }));
    fireEvent.click(within(dialog).getByLabelText("Verschieben"));
    fireEvent.click(within(dialog).getByRole("button", { name: "Hierher verschieben" }));
  }

  it.each(["Quelle", "Ordner"])("behält die aktuelle Liste bei, wenn sich während des Verschiebens %s ändert", async (changed) => {
    let finish!: (response: Response) => void;
    const pending = new Promise<Response>((resolve) => { finish = resolve; });
    const fallback = mockFetch();
    const fetchMock = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/rename")) return pending;
      if (url.includes("/list?path=%2Fdocs")) return Promise.resolve(Response.json({ items: [] }));
      return fallback(input, init);
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<FilesPage />);
    await moveToDocs();
    await waitFor(() => expect(fetchMock.mock.calls.some(([url]) => String(url).endsWith("/rename"))).toBe(true));
    if (changed === "Quelle") {
      fireEvent.click(screen.getByRole("button", { name: "Nextcloud" }));
    } else {
      fireEvent.click(screen.getByRole("button", { name: "docs" }));
    }
    await screen.findByText("Leer.");
    finish(Response.json({}));
    await screen.findByText("'notes.txt' verschoben.");
    expect(await screen.findByText("Leer.")).toBeInTheDocument();
    expect(screen.queryByText("⠿ notes.txt")).toBeNull();
    expect(removeCalls).toEqual([]);
  });

  it.each([
    ["gleiche Anmeldung", true, false],
    ["neue Anmeldung desselben Kontos", false, false],
    ["anderes Konto", false, true],
  ])("wiederholt Verschieben nach 401 nur in derselben Anmeldung (%s)", async (_case, sameSession, differentUser) => {
    const fallback = mockFetch();
    const bearerTokens: (string | null)[] = [];
    vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/rename")) {
        bearerTokens.push(new Headers(init?.headers).get("Authorization"));
        return bearerTokens.length === 1 ? Response.json({}, { status: 401 }) : Response.json({});
      }
      if (url.endsWith("/auth/refresh")) {
        const user = useAuthStore.getState().user!;
        return Response.json({
          access_token: "tok-neu",
          user: { ...user, id: differentUser ? "anderes-konto" : user.id },
          same_session: sameSession,
        });
      }
      return fallback(input, init);
    });
    render(<FilesPage />);
    await moveToDocs();
    await waitFor(() => expect(useAuthStore.getState().accessToken).toBe("tok-neu"));
    if (sameSession) await screen.findByText("'notes.txt' verschoben.");
    expect(bearerTokens).toEqual(sameSession ? ["Bearer tok", "Bearer tok-neu"] : ["Bearer tok"]);
    expect(removeCalls).toEqual([]);
  });

  it("verfolgt zwei Transfers bis zum jeweiligen Abschluss", async () => {
    vi.stubGlobal("fetch", mockFetch());
    render(<FilesPage />);
    for (const id of ["run-1", "run-2"]) {
      const dialog = await openPickerFor("notes.txt");
      fireEvent.click(within(dialog).getByRole("button", { name: "Nextcloud" }));
      fireEvent.click(within(dialog).getByRole("button", { name: "Hierher kopieren" }));
      await waitFor(() => expect(wsHandlers.has(`runs.${id}`)).toBe(true));
    }
    expect([...wsHandlers.keys()]).toEqual(["runs.run-1", "runs.run-2"]);
    for (const id of ["run-2", "run-1"]) {
      act(() => wsHandlers.get(`runs.${id}`)!({ status: "succeeded", bytes: 42 }));
      await waitFor(() => expect(wsHandlers.has(`runs.${id}`)).toBe(false));
    }
  });

  it("Kopieren nach …: Quelle wählen, in einen Unterordner navigieren, dorthin kopieren", async () => {
    let transferBody: unknown = null;
    vi.stubGlobal("fetch", mockFetch((body) => (transferBody = body)));
    render(<FilesPage />);

    const dialog = await openPickerFor("notes.txt");
    fireEvent.click(await within(dialog).findByRole("button", { name: "docs" }));
    await waitFor(() => expect(within(dialog).getByText(/Ziel: SSH \(SFTP\): pve2 · \/docs\/notes\.txt/)).toBeInTheDocument());
    fireEvent.click(within(dialog).getByRole("button", { name: "Hierher kopieren" }));

    await waitFor(() => expect(transferBody).toEqual({
      from: { source: "ssh-sftp:pve2", path: "/notes.txt" },
      to: { source: "ssh-sftp:pve2", path: "/docs/notes.txt" },
    }));
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it.each([42, null])("verschiebt in derselben Quelle mit einem einzigen Umbenennen (Größe %s)", async (size) => {
    powerRoot = [{ ...POWER_ROOT[0], size }, POWER_ROOT[1]];
    let transferBody: unknown = null;
    vi.stubGlobal("fetch", mockFetch((body) => (transferBody = body)));
    render(<FilesPage />);
    await moveToDocs();
    await screen.findByText("'notes.txt' verschoben.");
    expect(renameCalls).toEqual([{ src: "/notes.txt", dst: "/docs/notes.txt" }]);
    expect(transferBody).toBeNull();
    expect(removeCalls).toEqual([]);
  });

  it("zeigt einen Zielkonflikt beim Verschieben und versucht kein Kopieren oder Löschen", async () => {
    const fallback = mockFetch();
    const fetchMock = vi.fn((input: RequestInfo | URL, init?: RequestInit) => String(input).endsWith("/rename")
      ? Promise.resolve(Response.json({ detail: "Am Ziel liegt bereits eine Datei." }, { status: 409 }))
      : fallback(input, init));
    vi.stubGlobal("fetch", fetchMock);
    render(<FilesPage />);
    await moveToDocs();
    await screen.findByText("Fehler: Am Ziel liegt bereits eine Datei.");
    expect(fetchMock.mock.calls.some(([url]) => String(url).endsWith("/transfer"))).toBe(false);
    expect(removeCalls).toEqual([]);
  });

  it.each(["Quelle ersetzt", "Ziel überschrieben", "Transfer fehlgeschlagen"])(
    "behält die Datei bei verschiedenen Quellen (%s)", async (scenario) => {
      powerRoot = [{ ...POWER_ROOT[0], size: 3 }, POWER_ROOT[1]];
      const files = new Map([["Quelle", "abc"], ["Ziel", ""]]);
      const fallback = mockFetch();
      vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
        if (String(input).endsWith("/remove")) files.delete("Quelle");
        if (String(input).endsWith("/transfer")) files.set("Ziel", files.get("Quelle")!);
        return fallback(input, init);
      });
      render(<FilesPage />);
      const dialog = await openPickerFor("notes.txt");
      fireEvent.click(within(dialog).getByLabelText("Verschieben"));
      fireEvent.click(within(dialog).getByRole("button", { name: "Nextcloud" }));
      expect(within(dialog).queryByLabelText("Verschieben")).toBeNull();
      fireEvent.click(within(dialog).getByRole("button", { name: "Hierher kopieren" }));
      await waitFor(() => expect(wsHandlers.has("runs.run-1")).toBe(true));
      if (scenario === "Quelle ersetzt") files.set("Quelle", "neu");
      if (scenario === "Ziel überschrieben") files.set("Ziel", "xyz");
      const failed = scenario === "Transfer fehlgeschlagen";
      act(() => wsHandlers.get("runs.run-1")!(failed
        ? { status: "failed", error: "Kein Platz" }
        : { status: "succeeded", bytes: 3 }));
      await screen.findByText(failed ? "Transfer fehlgeschlagen: Kein Platz" : "'notes.txt' kopiert (3 B).");
      expect(files.get("Quelle")).toBe(scenario === "Quelle ersetzt" ? "neu" : "abc");
      expect(files.get("Ziel")).toBe(scenario === "Ziel überschrieben" ? "xyz" : "abc");
      expect(removeCalls).toEqual([]);
    },
  );

  it("legt im Dialog einen neuen Zielordner an und wechselt hinein", async () => {
    vi.stubGlobal("fetch", mockFetch());
    render(<FilesPage />);

    const dialog = await openPickerFor("notes.txt");
    fireEvent.click(within(dialog).getByRole("button", { name: "+ Neuer Ordner hier" }));
    fireEvent.change(within(dialog).getByLabelText("Name des neuen Ordners"), { target: { value: "Archiv" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Anlegen" }));

    await waitFor(() => expect(mkdirCalls).toEqual([{ path: "/Archiv" }]));
    await waitFor(() => expect(within(dialog).getByText(/· \/Archiv\/notes\.txt/)).toBeInTheDocument());
  });

  it("wechselt bei einer verspäteten Ordneranlage nicht in einen anderen Zielpfad", async () => {
    let finish!: (response: Response) => void;
    const pending = new Promise<Response>((resolve) => { finish = resolve; });
    const fallback = mockFetch();
    const fetchMock = vi.fn((input: RequestInfo | URL, init?: RequestInit) =>
      String(input).endsWith("/mkdir") ? pending : fallback(input, init),
    );
    vi.stubGlobal("fetch", fetchMock);
    render(<FilesPage />);
    const dialog = await openPickerFor("notes.txt");
    fireEvent.click(within(dialog).getByRole("button", { name: "+ Neuer Ordner hier" }));
    fireEvent.change(within(dialog).getByLabelText("Name des neuen Ordners"), { target: { value: "Archiv" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Anlegen" }));
    await waitFor(() => expect(fetchMock.mock.calls.some(([url]) => String(url).endsWith("/mkdir"))).toBe(true));
    fireEvent.click(within(dialog).getByRole("button", { name: "Nextcloud" }));
    await act(async () => { finish(Response.json({})); await pending; });
    expect(within(dialog).getByText("Ziel: Nextcloud · /notes.txt")).toBeInTheDocument();
  });
});

describe("FilesPage Links", () => {
  beforeEach(() => {
    powerRoot = [
      ...POWER_ROOT,
      { name: "current", path: "/current", is_dir: true, size: null, modified_at: null, mime: null, metadata: { symlink: true } },
      { name: "latest.log", path: "/latest.log", is_dir: false, size: 10, modified_at: null, mime: null, metadata: { symlink: true } },
      { name: "kaputt", path: "/kaputt", is_dir: false, size: null, modified_at: null, mime: null, metadata: { symlink: true, broken: true } },
    ];
  });

  it("zeigt bei Links ein Link-Symbol, bei normalen Einträgen keines", async () => {
    vi.stubGlobal("fetch", mockFetch());
    render(<FilesPage />);

    const folderLinkRow = (await screen.findByText("current")).closest("tr")!;
    const fileLinkRow = screen.getByText("⠿ latest.log").closest("tr")!;
    const plainRow = screen.getByText("⠿ notes.txt").closest("tr")!;

    expect(within(folderLinkRow).getByRole("img", { name: "Link" })).toBeInTheDocument();
    expect(within(fileLinkRow).getByRole("img", { name: "Link" })).toBeInTheDocument();
    expect(within(plainRow).queryByRole("img", { name: "Link" })).toBeNull();
    // Ein Link auf einen Ordner bleibt ein öffnbarer Ordner.
    expect(within(folderLinkRow).getByRole("button", { name: "current" })).toBeInTheDocument();
    // Ein funktionierender Link auf eine Datei ist wie eine Datei ladbar und ziehbar.
    expect(within(fileLinkRow).getByRole("button", { name: "Laden" })).toBeInTheDocument();
    expect(fileLinkRow).toHaveAttribute("draggable", "true");
    expect(within(fileLinkRow).queryByText("Link ins Leere")).toBeNull();
  });

  it("markiert einen Link ins Leere und bietet dafür weder Laden noch Kopieren noch Ziehen an", async () => {
    vi.stubGlobal("fetch", mockFetch());
    render(<FilesPage />);

    const brokenRow = (await screen.findByText("Link ins Leere")).closest("tr")!;

    expect(within(brokenRow).getByText("kaputt")).toBeInTheDocument();
    expect(within(brokenRow).getByRole("img", { name: "Link" })).toBeInTheDocument();
    expect(within(brokenRow).queryByRole("button", { name: "Laden" })).toBeNull();
    expect(within(brokenRow).queryByRole("button", { name: "Kopieren nach …" })).toBeNull();
    expect(brokenRow).toHaveAttribute("draggable", "false");
    // Wegräumen (Umbenennen/Löschen) bleibt möglich.
    expect(within(brokenRow).getByRole("button", { name: "Umbenennen" })).toBeInTheDocument();
    expect(within(brokenRow).getByRole("button", { name: "Löschen" })).toBeInTheDocument();
  });

  it("löscht einen Link auf einen Ordner nur als Link (nicht rekursiv), einen echten Ordner rekursiv", async () => {
    vi.stubGlobal("fetch", mockFetch());
    render(
      <>
        <FilesPage />
        <GlobalDialogs />
      </>,
    );

    async function loescheZeile(name: string) {
      const row = (await screen.findByText(name)).closest("tr")!;
      fireEvent.click(within(row).getByRole("button", { name: "Löschen" }));
      const dialog = within(await screen.findByRole("dialog"));
      fireEvent.click(dialog.getByRole("button", { name: "Löschen" }));
    }

    await loescheZeile("current"); // Link auf einen Ordner
    await waitFor(() => expect(removeCalls).toEqual([{ path: "/current", recursive: false }]));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());

    await loescheZeile("docs"); // echter Ordner
    await waitFor(() => expect(removeCalls).toHaveLength(2));
    expect(removeCalls[1]).toEqual({ path: "/docs", recursive: true });
  });

  it("benennt einen Link ins Leere um und lädt danach die Liste neu", async () => {
    const fetchMock = mockFetch();
    vi.stubGlobal("fetch", fetchMock);
    render(
      <>
        <FilesPage />
        <GlobalDialogs />
      </>,
    );

    const brokenRow = (await screen.findByText("Link ins Leere")).closest("tr")!;
    const listCallsBefore = fetchMock.mock.calls.filter(([u]) => String(u).includes("/list")).length;
    fireEvent.click(within(brokenRow).getByRole("button", { name: "Umbenennen" }));

    const dialog = within(await screen.findByRole("dialog"));
    fireEvent.change(dialog.getByRole("textbox"), { target: { value: "neuer-name" } });
    fireEvent.click(dialog.getByRole("button", { name: "OK" }));

    await waitFor(() => expect(renameCalls).toEqual([{ src: "/kaputt", dst: "/neuer-name" }]));
    await waitFor(() =>
      expect(fetchMock.mock.calls.filter(([u]) => String(u).includes("/list")).length).toBeGreaterThan(listCallsBefore),
    );
  });

  it("startet beim Ziehen eines Links ins Leere keinen Transfer", async () => {
    let transferBody: unknown = null;
    vi.stubGlobal("fetch", mockFetch((body) => (transferBody = body)));
    render(<FilesPage />);

    const brokenRow = (await screen.findByText("Link ins Leere")).closest("tr")!;
    const folderRow = screen.getByText("docs").closest("tr")!;

    const dataTransfer = makeDataTransfer();
    fireEvent.dragStart(brokenRow, { dataTransfer });
    fireEvent.drop(folderRow, { dataTransfer });

    expect(dataTransfer.types).toEqual([]);
    expect(transferBody).toBeNull();
  });
});

describe("FilesPage ohne Quellen", () => {
  function renderEmpty() {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).endsWith("/api/v1/files/sources")) return new Response("[]", { status: 200 });
      throw new Error(`Unerwarteter Fetch: ${String(input)}`);
    }));
    render(<FilesPage />);
  }
  const user = (permissions: string[]) =>
    useAuthStore.setState({ user: { id: "u1", username: "a", display_name: null, email: null, is_owner: false, locale: "de", permissions } });

  it("sagt, was zu tun ist, mit Knöpfen zu Modulen und Servern (je nach Recht)", async () => {
    user(["extensions.manage", "hosts.write"]);
    renderEmpty();
    const empty = await screen.findByTestId("files-no-sources");
    expect(empty.textContent).toContain("Noch keine Dateiquellen");
    expect(within(empty).getByRole("link", { name: "Module ansehen" })).toHaveAttribute("href", "/settings/extensions");
    expect(within(empty).getByRole("link", { name: "Server & Zugänge" })).toHaveAttribute("href", "/settings/hosts");
    expect(document.body.textContent).not.toContain("FileSource");
  });

  it("ohne Rechte nur Text", async () => {
    user(["files.read"]);
    renderEmpty();
    const empty = await screen.findByTestId("files-no-sources");
    expect(empty.textContent).toContain("Administrator");
    expect(within(empty).queryByRole("link")).toBeNull();
  });
});

/**
 * Abgelaufene Anmeldung (Tab lange im Hintergrund, Rechner im Ruhezustand): Laden und
 * Hochladen erneuern wie `api.get` einmal still und versuchen es noch einmal -- statt mit
 * "Nicht authentifiziert" zu scheitern. Das Token "tok" ist hier abgelaufen, erst "tok-neu" gilt.
 */
describe("FilesPage bei abgelaufener Anmeldung", () => {
  const UNAVAILABLE = "Server gerade nicht erreichbar, bitte gleich noch einmal versuchen.";
  const USER = { id: "u1", username: "nico", display_name: null, email: null, is_owner: true, locale: "de", permissions: ["*"] };
  const SOURCE = "ssh-sftp%3Apve2";

  let refreshCalls: number;
  let downloadAuth: (string | null)[];
  let clickedDownloads: string[];

  /** Antwortet auf alles, was die Seite beim Start braucht, und auf /auth/refresh nach `refresh`. */
  function stubBackend(opts: { refresh: () => Response; download?: (auth: string | null) => Response }) {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const auth = new Headers(init?.headers).get("Authorization");
      if (url.endsWith("/api/v1/auth/refresh")) {
        refreshCalls += 1;
        return opts.refresh();
      }
      if (url.endsWith("/api/v1/files/sources")) return new Response(JSON.stringify(SOURCES), { status: 200 });
      if (url.includes(`/api/v1/files/${SOURCE}/list`)) return new Response(JSON.stringify({ items: POWER_ROOT }), { status: 200 });
      if (url.includes(`/api/v1/files/${SOURCE}/download`)) {
        downloadAuth.push(auth);
        if (opts.download) return opts.download(auth);
        return auth === "Bearer tok-neu"
          ? new Response("inhalt", { status: 200 })
          : new Response(JSON.stringify({ detail: "Nicht authentifiziert." }), { status: 401 });
      }
      throw new Error(`Unerwarteter Fetch in diesem Test: ${url}`);
    }));
  }

  const refreshOk = () => Response.json({ access_token: "tok-neu", user: USER, same_session: true });

  beforeEach(() => {
    refreshCalls = 0;
    downloadAuth = [];
    clickedDownloads = [];
    useAuthStore.setState({ accessToken: "tok", user: USER, status: "authenticated", mfaToken: null });
    // jsdom kennt keine Blob-Adressen.
    const urlStatics = URL as unknown as Record<string, unknown>;
    urlStatics.createObjectURL = () => "blob:test";
    urlStatics.revokeObjectURL = () => {};
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (this: HTMLAnchorElement) {
      clickedDownloads.push(this.download);
    });
  });

  afterEach(() => {
    const urlStatics = URL as unknown as Record<string, unknown>;
    delete urlStatics.createObjectURL;
    delete urlStatics.revokeObjectURL;
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  async function clickDownload() {
    const row = (await screen.findByText("⠿ notes.txt")).closest("tr")!;
    fireEvent.click(within(row).getByRole("button", { name: "Laden" }));
  }

  describe("Laden", () => {
    it("erste Antwort 401: erneuert einmal und lädt mit dem neuen Token", async () => {
      stubBackend({ refresh: refreshOk });
      render(<FilesPage />);

      await clickDownload();

      await waitFor(() => expect(clickedDownloads).toEqual(["notes.txt"]));
      expect(refreshCalls).toBe(1);
      expect(downloadAuth).toEqual(["Bearer tok", "Bearer tok-neu"]);
      expect(screen.queryByText(/Fehler/)).toBeNull();
    });

    it("Erneuerung abgelehnt: verständliche Meldung statt HTTP 401, kein dritter Versuch", async () => {
      stubBackend({ refresh: () => new Response(JSON.stringify({ detail: "Abgelaufen" }), { status: 401 }) });
      render(<FilesPage />);

      await clickDownload();

      expect(await screen.findByText("Fehler: Nicht authentifiziert.")).toBeInTheDocument();
      expect(refreshCalls).toBe(1);
      expect(downloadAuth).toEqual(["Bearer tok"]);
      expect(clickedDownloads).toEqual([]);
    });

    it("Server beim Erneuern nicht erreichbar: klare Meldung, kein dritter Versuch, weiter angemeldet", async () => {
      stubBackend({ refresh: () => new Response("Bad Gateway", { status: 502 }) });
      render(<FilesPage />);

      await clickDownload();

      expect(await screen.findByText(`Fehler: ${UNAVAILABLE}`)).toBeInTheDocument();
      expect(downloadAuth).toEqual(["Bearer tok"]);
      expect(useAuthStore.getState().status).toBe("authenticated");
    });

    it("anderer Fehler: Text des Servers statt HTTP <Status>, ohne Erneuerung", async () => {
      stubBackend({ refresh: refreshOk, download: () => new Response(JSON.stringify({ detail: "Die Quelle antwortet nicht." }), { status: 502 }) });
      render(<FilesPage />);

      await clickDownload();

      expect(await screen.findByText("Fehler: Die Quelle antwortet nicht.")).toBeInTheDocument();
      expect(refreshCalls).toBe(0);
      expect(downloadAuth).toEqual(["Bearer tok"]);
    });

    describe("in Nodvard Link", () => {
      let messages: string[];
      let reply: (message: string) => string;

      beforeEach(() => {
        messages = [];
        reply = (message) => (message === "ende" ? "fertig" : "weiter");
        const channel = {
          onmessage: null as ((event: { data: unknown }) => void) | null,
          postMessage(message: string) {
            messages.push(message);
            queueMicrotask(() => channel.onmessage?.({ data: reply(message) }));
          },
        };
        (globalThis as Record<string, unknown>).nodvardLink = channel;
      });

      afterEach(() => {
        delete (globalThis as Record<string, unknown>).nodvardLink;
      });

      it("übergibt die Datei an die App statt einen Browser-Download zu starten", async () => {
        stubBackend({ refresh: refreshOk, download: () => new Response("inhalt", { status: 200 }) });
        render(<FilesPage />);

        await clickDownload();

        await waitFor(() => expect(messages).toEqual(["beginn\n6\nnotes.txt", `stueck\n${btoa("inhalt")}`, "ende"]));
        expect(clickedDownloads).toEqual([]);
        expect(screen.queryByText(/Fehler/)).toBeNull();
      });

      it("die App ist beschäftigt: Meldung auf der Seite", async () => {
        reply = () => "fehler\nbelegt";
        stubBackend({ refresh: refreshOk, download: () => new Response("inhalt", { status: 200 }) });
        render(<FilesPage />);

        await clickDownload();

        expect(await screen.findByText(`Fehler: ${HANDOVER_BUSY_TEXT}`)).toBeInTheDocument();
        expect(clickedDownloads).toEqual([]);
      });
    });
  });

  describe("Hochladen", () => {
    class FakeXhr {
      static instances: FakeXhr[] = [];
      upload = { onprogress: null as ((e: { lengthComputable: boolean; loaded: number; total: number }) => void) | null };
      onload: (() => void) | null = null;
      onerror: (() => void) | null = null;
      status = 0;
      responseText = "";
      headers: Record<string, string> = {};
      open() {
        /* no-op im Fake */
      }
      setRequestHeader(name: string, value: string) {
        this.headers[name] = value;
      }
      send() {
        FakeXhr.instances.push(this);
      }
      /** Der Server antwortet. */
      respond(status: number, body: unknown = "") {
        this.status = status;
        this.responseText = typeof body === "string" ? body : JSON.stringify(body);
        act(() => this.onload?.());
      }
      progress(loaded: number, total: number) {
        act(() => this.upload.onprogress?.({ lengthComputable: true, loaded, total }));
      }
    }

    async function startUpload() {
      render(<FilesPage />);
      await screen.findByRole("button", { name: "Hochladen" });
      const input = document.querySelector('input[type="file"]') as HTMLInputElement;
      fireEvent.change(input, { target: { files: [new File(["hallo welt"], "notiz.txt", { type: "text/plain" })] } });
      await waitFor(() => expect(FakeXhr.instances).toHaveLength(1));
    }

    const expired = { detail: "Nicht authentifiziert." };

    beforeEach(() => {
      FakeXhr.instances = [];
      vi.stubGlobal("XMLHttpRequest", FakeXhr as unknown as typeof XMLHttpRequest);
    });

    it("erste Antwort 401: erneuert einmal, wiederholt mit dem neuen Token, Fortschritt beginnt neu", async () => {
      stubBackend({ refresh: refreshOk });
      await startUpload();
      const [first] = FakeXhr.instances;
      expect(first.headers.Authorization).toBe("Bearer tok");
      first.progress(5, 10);
      await screen.findByText(/wird hochgeladen … 50%/);

      first.respond(401, expired);

      await waitFor(() => expect(FakeXhr.instances).toHaveLength(2));
      const second = FakeXhr.instances[1];
      expect(second.headers.Authorization).toBe("Bearer tok-neu");
      expect(refreshCalls).toBe(1);
      await screen.findByText(/wird hochgeladen … 0%/);
      second.progress(10, 10);
      await screen.findByText(/wird hochgeladen … 100%/);
      second.respond(200);

      await screen.findByText("'notiz.txt' hochgeladen.");
      expect(screen.queryByRole("progressbar")).not.toBeInTheDocument();
    });

    it("Erneuerung abgelehnt: verständliche Meldung statt HTTP 401, kein zweiter Versuch", async () => {
      stubBackend({ refresh: () => new Response(JSON.stringify({ detail: "Abgelaufen" }), { status: 401 }) });
      await startUpload();

      FakeXhr.instances[0].respond(401, expired);

      expect(await screen.findByText("Fehler: Nicht authentifiziert.")).toBeInTheDocument();
      expect(FakeXhr.instances).toHaveLength(1);
      expect(refreshCalls).toBe(1);
      expect(screen.queryByRole("progressbar")).not.toBeInTheDocument();
    });

    it("Server beim Erneuern nicht erreichbar: klare Meldung, kein zweiter Versuch", async () => {
      stubBackend({ refresh: () => new Response("Bad Gateway", { status: 502 }) });
      await startUpload();

      FakeXhr.instances[0].respond(401, expired);

      expect(await screen.findByText(`Fehler: ${UNAVAILABLE}`)).toBeInTheDocument();
      expect(FakeXhr.instances).toHaveLength(1);
    });

    it("auch der zweite Versuch bekommt 401: Meldung, kein dritter Versuch", async () => {
      stubBackend({ refresh: refreshOk });
      await startUpload();

      FakeXhr.instances[0].respond(401, expired);
      await waitFor(() => expect(FakeXhr.instances).toHaveLength(2));
      FakeXhr.instances[1].respond(401, expired);

      expect(await screen.findByText("Fehler: Nicht authentifiziert.")).toBeInTheDocument();
      expect(FakeXhr.instances).toHaveLength(2);
      expect(refreshCalls).toBe(1);
    });

    it("anderer Fehler: Text des Servers, weder Erneuerung noch zweiter Versuch", async () => {
      stubBackend({ refresh: refreshOk });
      await startUpload();

      FakeXhr.instances[0].respond(413, { detail: "Die Datei ist zu groß." });

      expect(await screen.findByText("Fehler: Die Datei ist zu groß.")).toBeInTheDocument();
      expect(FakeXhr.instances).toHaveLength(1);
      expect(refreshCalls).toBe(0);
    });
  });
});

describe("FilesPage verspätete Listen", () => {
  it("eine späte Antwort der vorher gewählten Quelle ersetzt nicht die Liste der neuen", async () => {
    let releaseOld!: () => void;
    const oldHeld = new Promise<void>((resolve) => {
      releaseOld = resolve;
    });
    const inner = mockFetch();
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).includes("/api/v1/files/ssh-sftp%3Apve2/list")) await oldHeld;
      return inner(input, init);
    }));
    render(<FilesPage />);

    fireEvent.click(await screen.findByRole("button", { name: "Nextcloud" }));
    await waitFor(() => expect(inner.mock.calls.some(([url]) => String(url).includes("/files/nextcloud/list"))).toBe(true));
    await act(async () => {
      releaseOld();
      await oldHeld;
      await new Promise((resolve) => setTimeout(resolve, 20));
    });

    expect(screen.queryByText("⠿ notes.txt")).not.toBeInTheDocument();
    expect(screen.queryAllByRole("button", { name: "Löschen" })).toHaveLength(0);
  });
});

it("lädt 100.000 Dateien über die normale Dateiseite bis zum Ende", async () => {
  const requests: number[] = [];
  const source = { source_id: "gross", label: "Großer Ordner", icon: "folder", caps: { write: false, rename: false, remove: false, mkdir: false, search: false, range_read: false } };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const url = new URL(String(input), "http://deck");
    if (url.pathname.endsWith("/files/sources")) return Response.json([source]);
    if (url.pathname.endsWith("/files/gross/list")) {
      const offset = Number(url.searchParams.get("cursor") ?? 0);
      requests.push(offset);
      const items = Array.from({ length: 500 }, (_, i) => ({ name: `f${String(offset + i).padStart(6, "0")}.bin`, path: `/f${String(offset + i).padStart(6, "0")}.bin`, is_dir: false, size: 1 }));
      return Response.json({ items, next_cursor: offset + 500 < 100_000 ? String(offset + 500) : null, total: 100_000 });
    }
    throw new Error(url.href);
  }));
  render(<FilesPage />);
  await screen.findByText(/500 von 100000 Einträgen geladen/);
  const seen = new Set<string>();
  const table = screen.getByRole("table");
  const next = screen.getByRole("button", { name: "Weitere laden" });
  for (let offset = 0; offset < 100_000; offset += 500) {
    await waitFor(() => expect(table.querySelector("tbody tr td")?.textContent).toContain(`f${String(offset).padStart(6, "0")}.bin`));
    const rows = table.querySelectorAll("tbody tr");
    expect(rows.length).toBe(500);
    rows.forEach((row) => seen.add(row.firstElementChild!.textContent!));
    if (offset + 500 < 100_000) await act(async () => { fireEvent.click(next); });
  }
  expect(seen.size).toBe(100_000);
  expect(requests).toEqual(Array.from({ length: 200 }, (_, i) => i * 500));
  expect(screen.getByText(/100000 von 100000 Einträgen geladen. Noch 0 nicht geladen/)).toBeInTheDocument();
  expect(screen.getByText("Anzeige: Einträge 99501 bis 100000.")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Weitere laden" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Vorherige Einträge" }));
  expect(screen.getByText("⠿ f099000.bin")).toBeInTheDocument();
}, 180000);

it("zeigt alle 100.000 Suchtreffer über Weitere laden", async () => {
  const fallback = mockFetch();
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input), "http://deck");
    if (!url.pathname.endsWith("/files/search/page")) return fallback(input, init);
    const offset = Number(url.searchParams.get("cursor") ?? 0);
    return Response.json({
      items: Array.from({ length: 500 }, (_, i) => ({ source_id: "nextcloud", entry: { name: `treffer${offset + i}`, path: `/treffer${offset + i}`, is_dir: false } })),
      next_cursor: offset + 500 < 100_000 ? String(offset + 500) : null, total: 100_000,
    });
  }));
  render(<FilesPage />);
  await screen.findByRole("button", { name: "docs" });
  fireEvent.change(screen.getByLabelText("Suchbegriff"), { target: { value: "treffer" } });
  fireEvent.click(screen.getByRole("button", { name: "Suchen" }));
  await screen.findByText(/500 von 100000 Treffern/);
  const seen = new Set<string>();
  const list = screen.getByText(`Suchergebnisse für 'treffer'`).parentElement!.nextElementSibling!;
  const next = screen.getByRole("button", { name: "Weitere Treffer laden" });
  for (let offset = 0; offset < 100_000; offset += 500) {
    await waitFor(() => expect(list.firstElementChild?.textContent).toBe(`nextcloud /treffer${offset}`));
    expect(list.children.length).toBe(500);
    Array.from(list.children).forEach((item) => seen.add(item.textContent!));
    if (offset + 500 < 100_000) await act(async () => { fireEvent.click(next); });
  }
  expect(seen.size).toBe(100_000);
  expect(screen.getByText(/100000 von 100000 Treffern geladen. Noch 0 nicht geladen/)).toBeInTheDocument();
  expect(screen.getByText("Anzeige: Treffer 99501 bis 100000.")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Weitere Treffer laden" })).toBeNull();
}, 180000);

it("lädt den Ordner nach einer abgelaufenen Fortsetzung neu", async () => {
  const fallback = mockFetch();
  const cursors: (string | null)[] = [];
  vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input), "http://deck");
    if (!url.pathname.endsWith("/files/ssh-sftp%3Apve2/list")) return fallback(input, init);
    const cursor = url.searchParams.get("cursor");
    cursors.push(cursor);
    if (cursor) return Response.json({ detail: "Fortsetzung abgelaufen" }, { status: 400 });
    if (cursors.length === 1) return Response.json({ items: [POWER_ROOT[0]], next_cursor: "alt", total: 2 });
    return Response.json({ items: [{ ...POWER_ROOT[0], name: "neu.txt", path: "/neu.txt" }], total: 1 });
  });
  render(<FilesPage />);
  fireEvent.click(await screen.findByRole("button", { name: "Weitere laden" }));
  expect(await screen.findByText("⠿ neu.txt")).toBeInTheDocument();
  expect(screen.queryByText("⠿ notes.txt")).toBeNull();
  expect(cursors).toEqual([null, "alt", null]);
});

it("behält geladene Dateien bei einem Seitenfehler und setzt kleine Seiten fort", async () => {
  const fallback = mockFetch();
  let moreCalls = 0;
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input), "http://deck");
    if (!url.pathname.endsWith("/files/ssh-sftp%3Apve2/list")) return fallback(input, init);
    if (!url.searchParams.has("cursor")) return Response.json({ items: [POWER_ROOT[0]], next_cursor: "weiter", total: 2 });
    moreCalls++;
    return moreCalls === 1 ? Response.json({ detail: "Verbindung weg" }, { status: 502 }) : Response.json({ items: [{ ...POWER_ROOT[0], name: "zweite.txt", path: "/zweite.txt" }], next_cursor: null, total: 2 });
  }));
  render(<FilesPage />);
  await screen.findByText(/1 von 2 Einträgen/);
  fireEvent.click(screen.getByRole("button", { name: "Weitere laden" }));
  expect(await screen.findByText(/Verbindung weg/)).toBeInTheDocument();
  expect(screen.getByText("⠿ notes.txt")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Weitere laden" }));
  expect(await screen.findByText("⠿ zweite.txt")).toBeInTheDocument();
  expect(screen.getByText("⠿ notes.txt")).toBeInTheDocument();
  expect(screen.getByText(/2 von 2 Einträgen geladen. Noch 0/)).toBeInTheDocument();
  expect(moreCalls).toBe(2);
});

it.each(["Quellenauswahl", "Schließen"])("verwirft eine laufende Suchseite nach %s", async (action) => {
  const fallback = mockFetch();
  let finish!: (response: Response) => void;
  const held = new Promise<Response>((resolve) => { finish = resolve; });
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input), "http://deck");
    if (!url.pathname.endsWith("/files/search/page")) return fallback(input, init);
    if (url.searchParams.has("cursor")) return held;
    return Response.json({ items: [], next_cursor: "weiter", total: 1 });
  }));
  render(<FilesPage />);
  await screen.findByRole("button", { name: "docs" });
  fireEvent.change(screen.getByLabelText("Suchbegriff"), { target: { value: "treffer" } });
  fireEvent.click(screen.getByRole("button", { name: "Suchen" }));
  fireEvent.click(await screen.findByRole("button", { name: "Weitere Treffer laden" }));
  fireEvent.click(screen.getByRole("button", { name: action === "Schließen" ? "schließen" : "Nextcloud" }));
  await act(async () => finish(Response.json({ items: [{ source_id: "nextcloud", entry: POWER_ROOT[0] }], total: 1 })));
  expect(screen.queryByText("Suchergebnisse für 'treffer'")).not.toBeInTheDocument();
});

it("entfernt den Suchseitenfehler nach erfolgreichem Nachladen", async () => {
  const fallback = mockFetch();
  let attempts = 0;
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input), "http://deck");
    if (!url.pathname.endsWith("/files/search/page")) return fallback(input, init);
    if (!url.searchParams.has("cursor")) return Response.json({ items: [], next_cursor: "weiter", total: 1 });
    if (++attempts === 1) return Response.json({ detail: "Verbindung weg" }, { status: 502 });
    return Response.json({ items: [{ source_id: "nextcloud", entry: POWER_ROOT[0] }], total: 1 });
  }));
  render(<FilesPage />);
  await screen.findByRole("button", { name: "docs" });
  fireEvent.change(screen.getByLabelText("Suchbegriff"), { target: { value: "treffer" } });
  fireEvent.click(screen.getByRole("button", { name: "Suchen" }));
  const more = await screen.findByRole("button", { name: "Weitere Treffer laden" });
  fireEvent.click(more);
  expect(await screen.findByText(/Verbindung weg/)).toBeInTheDocument();
  fireEvent.click(more);
  await screen.findByText(/1 von 1 Treffern/);
  expect(screen.queryByText(/Verbindung weg/)).not.toBeInTheDocument();
});
