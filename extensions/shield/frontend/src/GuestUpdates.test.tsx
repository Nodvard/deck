import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { GuestUpdates, type GuestRun, type GuestsOverview } from "./GuestUpdates";

const DATA: GuestsOverview = {
  available: true,
  guests: [
    { host_id: "a", name: "web", node: "pve", kind: "lxc", vmid: "101", power: "running", locked: null, way: "ssh", way_label: "Direkt (SSH)", selected: true, updates: 3, note: null },
    {
      host_id: "b", name: "alt", node: "pve", kind: "qemu", vmid: "102", power: "stopped", locked: null, way: "none", way_label: "Kein Zugang",
      selected: false, updates: null, note: "Kein Zugang: Richte SSH für diese VM ein, dann kann Deck sie aktualisieren.",
    },
  ],
  summary: { guests: 2, reachable: 1, no_access: 1, selected: 1 },
};

function answer(status: number, body: unknown) {
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify(body), { status })));
}

const RUN: GuestRun = {
  id: "gst_1", host_id: "a", status: "error", snapshot: "nodvard-upd-20261114-213000", can_rollback: true,
  summary: "Das Update ist fehlgeschlagen. Der Snapshot nodvard-upd-20261114-213000 bleibt stehen.",
};

/** Antwortet je Adresse; merkt sich die ändernden Aufrufe. */
function serve(runs: GuestRun[], guests: GuestsOverview = DATA) {
  const posts: { url: string; body: unknown }[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if ((init?.method ?? "GET") === "POST") {
      posts.push({ url, body: init?.body ? JSON.parse(String(init.body)) : null });
      return new Response(JSON.stringify({ action_id: "a1", status: "proposed", risk: url.includes("rollback") ? "high" : "medium" }), { status: 200 });
    }
    return new Response(JSON.stringify(url.includes("/guests/runs") ? { runs } : guests), { status: 200 });
  }));
  return posts;
}

function permissions(...granted: string[]) {
  window.__nodvardDeck.hasPermission = vi.fn((name: string) => granted.includes(name));
}

beforeEach(() => {
  window.__nodvardDeck = {
    React: undefined as never, ReactDOM: undefined as never, ReactJsxRuntime: undefined as never,
    getAccessToken: () => "tok", confirmDialog: vi.fn(), promptDialog: vi.fn(), hasPermission: vi.fn().mockReturnValue(true),
  };
});
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("GuestUpdates", () => {
  it("zeigt Gäste mit Weg, Zustand und Hinweis; Knöpfe nur für Gäste mit direktem Zugang", async () => {
    answer(200, DATA);
    render(<GuestUpdates />);
    expect(await screen.findByTestId("guest-101")).toHaveTextContent("Direkt (SSH)");
    expect(screen.getByTestId("guest-101")).toHaveTextContent("3 offen");
    expect(screen.getByTestId("guest-101")).toHaveTextContent("in der Vorauswahl");
    expect(screen.getByTestId("guest-102")).toHaveTextContent("ausgeschaltet");
    expect(screen.getByTestId("guest-102")).toHaveTextContent("Richte SSH für diese VM ein");
    expect(screen.getAllByRole("button").map((b) => b.textContent)).toEqual(["Mit Snapshot aktualisieren"]);
    expect(screen.getByTestId("guest-102").querySelector("button")).toBeNull();
  });

  it("zeigt den festen Hinweis für einen nicht lesbaren Knotenstatus und den zweiten Gast", async () => {
    answer(200, {
      ...DATA,
      guests: [
        { ...DATA.guests[0], note: "Der Zustand des Gasts ist bei Proxmox gerade nicht lesbar." },
        DATA.guests[1],
      ],
    });
    render(<GuestUpdates />);
    expect(await screen.findByTestId("guest-101")).toHaveTextContent("Der Zustand des Gasts ist bei Proxmox gerade nicht lesbar.");
    expect(screen.getByTestId("guest-102")).toHaveTextContent("alt");
  });

  it("zeigt ohne Verwaltungsrecht keine ändernden Knöpfe", async () => {
    permissions("soc.read");
    serve([RUN]);
    render(<GuestUpdates />);
    expect(await screen.findByTestId("guest-run-101")).toHaveTextContent("bleibt stehen");
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("bietet kein Update an, wenn nichts offen ist oder der Gast aus ist", async () => {
    const guests = { ...DATA, guests: [{ ...DATA.guests[0], updates: 0 }, { ...DATA.guests[0], host_id: "c", vmid: "103", power: "stopped" as const }] };
    serve([], guests);
    render(<GuestUpdates />);
    await screen.findByTestId("guest-101");
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("schlägt das Update erst nach der Rückfrage vor und nennt den Snapshot", async () => {
    permissions("soc.manage");
    const posts = serve([]);
    const confirm = vi.fn().mockResolvedValueOnce(false).mockResolvedValueOnce(true);
    window.__nodvardDeck.confirmDialog = confirm;
    render(<GuestUpdates />);
    fireEvent.click(await screen.findByRole("button", { name: "Mit Snapshot aktualisieren" }));
    await waitFor(() => expect(confirm).toHaveBeenCalledTimes(1));
    expect(confirm.mock.calls[0][0]).toContain("Snapshot");
    expect(confirm.mock.calls[0][0]).toContain("nicht von selbst zurückgesetzt");
    expect(posts).toEqual([]);
    fireEvent.click(screen.getByRole("button", { name: "Mit Snapshot aktualisieren" }));
    await waitFor(() => expect(posts).toHaveLength(1));
    expect(posts[0].url).toContain("/defender/guests/a/upgrade");
    expect(posts[0].body).toEqual({ mode: "all" });
    expect(await screen.findByText(/Wartet auf Freigabe/)).toBeInTheDocument();
  });

  it("setzt nur nach eigener Rückfrage zurück und warnt vor dem Datenverlust", async () => {
    permissions("soc.manage");
    const posts = serve([RUN, { ...RUN, id: "gst_0", can_rollback: false }]);
    const confirm = vi.fn().mockResolvedValueOnce(false).mockResolvedValueOnce(true);
    window.__nodvardDeck.confirmDialog = confirm;
    render(<GuestUpdates />);
    expect(await screen.findByTestId("guest-101")).toHaveTextContent("letztes Update fehlgeschlagen");
    fireEvent.click(screen.getByRole("button", { name: "Zurücksetzen" }));
    await waitFor(() => expect(confirm).toHaveBeenCalledTimes(1));
    expect(confirm.mock.calls[0][0]).toContain("geht verloren");
    expect(confirm.mock.calls[0][0]).toContain("wird sein eigener Stand mit zurückgesetzt");
    expect(confirm.mock.calls[0][1]).toMatchObject({ danger: true });
    expect(posts).toEqual([]);
    fireEvent.click(screen.getByRole("button", { name: "Zurücksetzen" }));
    await waitFor(() => expect(posts).toHaveLength(1));
    expect(posts[0].url).toContain("/defender/guests/runs/gst_1/rollback");
  });

  it("meldet einen Ladefehler der Läufe, statt Gäste ohne ihren letzten Lauf zu zeigen", async () => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => (
      String(input).includes("/guests/runs")
        ? new Response(JSON.stringify({ detail: "Datenbank nicht erreichbar." }), { status: 500 })
        : new Response(JSON.stringify(DATA), { status: 200 })
    )));
    render(<GuestUpdates />);
    expect(await screen.findByTestId("load-error")).toHaveTextContent("Datenbank nicht erreichbar.");
    expect(screen.queryByTestId("guest-list")).toBeNull();
  });

  it("fragt ohne Gäste nicht nach Läufen", async () => {
    answer(200, { available: true, guests: [], summary: { guests: 0, reachable: 0, no_access: 0, selected: 0 } });
    render(<GuestUpdates />);
    await waitFor(() => expect(fetch).toHaveBeenCalled());
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(fetch).toHaveBeenCalledTimes(1);
  });

  it("bietet während eines laufenden Updates kein zweites an", async () => {
    permissions("soc.manage");
    serve([{ ...RUN, status: "updating", can_rollback: false }]);
    render(<GuestUpdates />);
    expect(await screen.findByTestId("guest-101")).toHaveTextContent("Updates laufen");
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("verlangt nach einem fehlgeschlagenen Update erst eine Entscheidung", async () => {
    permissions("soc.manage");
    const posts = serve([{ ...RUN, can_discard: true }]);
    const confirm = vi.fn().mockResolvedValue(true);
    window.__nodvardDeck.confirmDialog = confirm;
    render(<GuestUpdates />);
    await screen.findByTestId("guest-run-101");
    expect(screen.getAllByRole("button").map((b) => b.textContent)).toEqual(["Zurücksetzen", "Snapshot verwerfen"]);
    fireEvent.click(screen.getByRole("button", { name: "Snapshot verwerfen" }));
    await waitFor(() => expect(posts).toHaveLength(1));
    expect(confirm.mock.calls[0][0]).toContain("nicht mehr");
    expect(posts[0].url).toContain("/defender/guests/runs/gst_1/discard");
  });

  const ABORTED: GuestRun = {
    id: "gst_2", host_id: "a", status: "error", snapshot: null, can_rollback: false, can_discard: false,
    summary: "Abgebrochen, bevor etwas am Gast geändert wurde.",
  };

  it("zeigt den jüngsten Lauf und bietet den Rückweg eines älteren an, wenn der jüngere folgenlos abbrach", async () => {
    permissions("soc.manage");
    const posts = serve([ABORTED, { ...RUN, status: "ok" }]);
    window.__nodvardDeck.confirmDialog = vi.fn().mockResolvedValue(true);
    render(<GuestUpdates />);
    expect(await screen.findByTestId("guest-run-101")).toHaveTextContent("Abgebrochen, bevor");
    expect(screen.getByTestId("guest-101")).toHaveTextContent("letztes Update fehlgeschlagen");
    fireEvent.click(screen.getByRole("button", { name: "Zurücksetzen" }));
    await waitFor(() => expect(posts).toHaveLength(1));
    expect(posts[0].url).toContain("/defender/guests/runs/gst_1/rollback");
    expect(vi.mocked(window.__nodvardDeck.confirmDialog).mock.calls[0][0]).toContain("nodvard-upd-20261114-213000");
  });

  it("verlangt auch hinter einem folgenlosen Abbruch erst eine Entscheidung über den Snapshot", async () => {
    permissions("soc.manage");
    const posts = serve([ABORTED, { ...RUN, can_discard: true }]);
    window.__nodvardDeck.confirmDialog = vi.fn().mockResolvedValue(true);
    render(<GuestUpdates />);
    await screen.findByTestId("guest-run-101");
    expect(screen.getAllByRole("button").map((b) => b.textContent)).toEqual(["Zurücksetzen", "Snapshot verwerfen"]);
    fireEvent.click(screen.getByRole("button", { name: "Snapshot verwerfen" }));
    await waitFor(() => expect(posts).toHaveLength(1));
    expect(posts[0].url).toContain("/defender/guests/runs/gst_1/discard");
  });

  it("bietet während eines laufenden Updates keinen Rückweg auf einen älteren Lauf an", async () => {
    permissions("soc.manage");
    serve([{ ...ABORTED, status: "updating" }, { ...RUN, can_discard: true }]);
    render(<GuestUpdates />);
    expect(await screen.findByTestId("guest-101")).toHaveTextContent("Updates laufen");
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("bietet Zurücksetzen nur an, wenn der Lauf es erlaubt", async () => {
    permissions("soc.manage");
    serve([{ ...RUN, status: "rolled_back", can_rollback: false }]);
    render(<GuestUpdates />);
    expect(await screen.findByTestId("guest-101")).toHaveTextContent("zurückgesetzt");
    expect(screen.queryByRole("button", { name: "Zurücksetzen" })).toBeNull();
  });

  it("zeigt einen nie geprüften Gast nicht als aktuell", async () => {
    const row = { ...DATA.guests[0], updates: null, updates_unchecked: true };
    answer(200, { ...DATA, guests: [row] });
    render(<GuestUpdates />);
    const li = await screen.findByTestId("guest-101");
    expect(li).toHaveTextContent("noch nicht geprüft");
    expect(li).not.toHaveTextContent("aktuell");
  });

  it("zeigt nichts, wenn es keine Gäste gibt", async () => {
    answer(200, { available: false, guests: [], summary: { guests: 0, reachable: 0, no_access: 0, selected: 0 } });
    const { container } = render(<GuestUpdates />);
    await waitFor(() => expect(fetch).toHaveBeenCalled());
    expect(container).toBeEmptyDOMElement();
  });

  it("nennt einen Ladefehler mit Grund und erneutem Versuch statt einer leeren Liste", async () => {
    answer(502, { detail: "Proxmox antwortet nicht." });
    render(<GuestUpdates />);
    expect(await screen.findByTestId("load-error")).toHaveTextContent("Proxmox antwortet nicht.");
    expect(screen.getByRole("button", { name: "Erneut versuchen" })).toBeInTheDocument();
  });

  it.each([
    ["error", ["Zurücksetzen", "Snapshot verwerfen"], "letztes Update fehlgeschlagen"],
    ["ok", ["Mit Snapshot aktualisieren", "Zurücksetzen"], "letztes Update fertig"],
  ] as const)("lädt nach, solange Updates laufen, und zeigt danach den Ausgang %s", async (status, buttons, label) => {
    const running: GuestRun = { ...RUN, status: "updating", summary: null, can_rollback: false, can_discard: false };
    const runs = [running];
    const fetch = vi.fn(async (input: RequestInfo | URL) => new Response(
      JSON.stringify(String(input).includes("/guests/runs") ? { runs } : DATA), { status: 200 },
    ));
    vi.stubGlobal("fetch", fetch);
    vi.useFakeTimers();
    render(<GuestUpdates />);
    await act(async () => vi.advanceTimersByTimeAsync(0));
    expect(screen.getByTestId("guest-101")).toHaveTextContent("Updates laufen");
    expect(screen.queryAllByRole("button")).toHaveLength(0);
    runs[0] = { ...RUN, status, can_rollback: true, can_discard: status === "error" };
    await act(async () => vi.advanceTimersByTimeAsync(5000));
    expect(screen.getByTestId("guest-101")).toHaveTextContent(label);
    expect(screen.getAllByRole("button").map((b) => b.textContent)).toEqual(buttons);
    const calls = fetch.mock.calls.length;
    await act(async () => vi.advanceTimersByTimeAsync(30_000));
    expect(fetch).toHaveBeenCalledTimes(calls);
  });

  it("stellt beim Nachladen keine Abfrage an, solange die vorige noch läuft", async () => {
    const running: GuestRun = { ...RUN, status: "updating", summary: null, can_rollback: false, can_discard: false };
    let slow = false;
    const fetch = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (slow && !url.includes("/guests/runs")) await new Promise(() => {});
      return new Response(JSON.stringify(url.includes("/guests/runs") ? { runs: [running] } : DATA), { status: 200 });
    });
    vi.stubGlobal("fetch", fetch);
    vi.useFakeTimers();
    render(<GuestUpdates />);
    await act(async () => vi.advanceTimersByTimeAsync(0));
    slow = true;
    await act(async () => vi.advanceTimersByTimeAsync(30_000));
    expect(fetch).toHaveBeenCalledTimes(3);
  });

  it("lädt ohne laufendes Update nicht nach", async () => {
    const fetch = vi.fn(async (input: RequestInfo | URL) => new Response(
      JSON.stringify(String(input).includes("/guests/runs") ? { runs: [RUN] } : DATA), { status: 200 },
    ));
    vi.stubGlobal("fetch", fetch);
    vi.useFakeTimers();
    render(<GuestUpdates />);
    await act(async () => vi.advanceTimersByTimeAsync(0));
    expect(fetch).toHaveBeenCalledTimes(2);
    await act(async () => vi.advanceTimersByTimeAsync(30_000));
    expect(fetch).toHaveBeenCalledTimes(2);
  });

  it("warnt, wenn das Modul Proxmox fehlt", async () => {
    answer(200, { ...DATA, available: false });
    render(<GuestUpdates />);
    expect(await screen.findByTestId("guests-no-proxmox")).toBeInTheDocument();
  });
});
