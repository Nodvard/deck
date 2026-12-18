import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { clearQueriesOnAccountChange } from "../lib/accountCache";
import { getSessionGeneration, useAuthStore } from "../state/auth";
import { DECK_EDITION, useEditionStore } from "../state/edition";
import { AppearanceSettings } from "../routes/settings/AppearanceSettings";
import { Vard } from "./Vard";

const preferences = (vard_enabled?: unknown) => ({ first_steps_dismissed: false, theme: "simple", vard_enabled });
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => { resolve = done; });
  return { promise, resolve };
}
function account(id: string) {
  useAuthStore.setState({ status: "authenticated", accessToken: id, user: {
    id, username: id, display_name: id, email: null, is_owner: false, permissions: [], locale: "de",
  } });
}
let stop = () => {};
let client: QueryClient;
beforeEach(() => {
  useAuthStore.setState({ user: null, status: "anonymous" });
  account("a");
  useEditionStore.setState({ edition: DECK_EDITION, loaded: true });
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  stop = clearQueriesOnAccountChange(client);
});
afterEach(() => {
  cleanup();
  stop();
  client.clear();
  useEditionStore.setState({ edition: DECK_EDITION, loaded: false });
  useAuthStore.setState({ user: null, status: "anonymous" });
  vi.unstubAllGlobals();
});
function show(settings = true) {
  return render(<QueryClientProvider client={client}><Vard />{settings && <AppearanceSettings />}</QueryClientProvider>);
}

describe("Vard", () => {
  it.each([undefined, false, "true", null])("ohne bestätigtes true bleibt die Figur aus: %s", async (value) => {
    vi.stubGlobal("fetch", vi.fn(async () => json(preferences(value))));
    show();
    await waitFor(() => expect(client.getQueryState(["me", "vard", "a", getSessionGeneration()])?.status).toBe("success"));
    expect(document.querySelector('img[src*="/vard/"]')).toBeNull();
    expect(screen.queryByRole("button", { name: "Vard-Hilfe öffnen" })).toBeNull();
  });

  it("wartet auf die Einstellung und öffnet die Einführung nur per Knopf, auch nach einem Bildfehler", async () => {
    const answer = deferred<Response>();
    vi.stubGlobal("fetch", vi.fn(() => answer.promise));
    show(false);
    expect(document.querySelector("img")).toBeNull();
    await act(async () => answer.resolve(json(preferences(true))));
    const trigger = await screen.findByRole("button", { name: "Vard-Hilfe öffnen" });
    expect(screen.queryByRole("dialog")).toBeNull();
    fireEvent.error(trigger.querySelector("img")!);
    expect(trigger.querySelector("img")).toBeNull();
    trigger.focus();
    fireEvent.click(trigger);
    expect(screen.getByRole("dialog", { name: "Willkommen bei Vard" })).toBeInTheDocument();
    fireEvent.keyDown(document.activeElement!, { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await waitFor(() => expect(trigger).toHaveFocus());
    fireEvent.click(trigger);
    fireEvent.click(screen.getByRole("button", { name: "Schließen" }));
    await waitFor(() => expect(trigger).toHaveFocus());
  });

  it("ein gespeicherter Rest aus einer früheren Anmeldung gilt erst nach einer frischen Antwort", async () => {
    const answer = deferred<Response>();
    client.setQueryData(["me", "vard", "a", getSessionGeneration()], { enabled: true, isCurrentSession: () => true });
    vi.stubGlobal("fetch", vi.fn(() => answer.promise));
    show();
    expect(document.querySelector("img")).toBeNull();
    await act(async () => answer.resolve(json(preferences(false))));
    await waitFor(() => expect(screen.getByRole("switch")).toBeEnabled());
    expect(document.querySelector("img")).toBeNull();
  });

  it("blendet beim Ausschalten sofort Figur und Hilfe aus, behält das bei Speicherfehlern und erlaubt Wiederholung", async () => {
    const patch = deferred<Response>();
    const retry = deferred<Response>();
    let on = true;
    const patches: unknown[] = [];
    vi.stubGlobal("fetch", vi.fn((_input, init?: RequestInit) => {
      if (init?.method !== "PATCH") return Promise.resolve(json(preferences(on)));
      patches.push(JSON.parse(String(init.body)));
      return patches.length === 1 ? patch.promise : retry.promise;
    }));
    const view = show();
    const toggle = screen.getByRole("switch", { name: "Vard anzeigen" });
    fireEvent.click(await screen.findByRole("button", { name: "Vard-Hilfe öffnen" }));
    fireEvent.click(toggle);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(document.querySelector("img")).toBeNull();
    await act(async () => patch.resolve(json({ detail: "nicht erreichbar" }, 503)));
    expect(await screen.findByRole("alert")).toHaveTextContent("Vard bleibt für diese Sitzung ausgeblendet");
    await act(async () => client.refetchQueries({ queryKey: ["me", "vard", "a"] }));
    expect(document.querySelector("img")).toBeNull();
    view.unmount();
    const reopened = show();
    await screen.findByRole("button", { name: "Erneut speichern" });
    expect(document.querySelector("img")).toBeNull();
    await waitFor(() => expect(screen.getByRole("button", { name: "Erneut speichern" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "Erneut speichern" }));
    await waitFor(() => expect(patches).toEqual([{ vard_enabled: false }, { vard_enabled: false }]));
    expect(screen.getByRole("switch")).toBeDisabled();
    on = false;
    await act(async () => retry.resolve(json(preferences(on))));
    await waitFor(() => expect(screen.getByRole("switch")).toBeEnabled());
    expect(screen.getByRole("switch")).not.toBeChecked();
    await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
    reopened.unmount();
    client.clear();
    show();
    await waitFor(() => expect(screen.getByRole("switch")).toBeEnabled());
    expect(screen.getByRole("switch")).not.toBeChecked();
    expect(screen.queryByRole("button", { name: "Vard-Hilfe öffnen" })).toBeNull();
  });

  it("lädt beim Einschalten erst nach erfolgreichem Speichern und bleibt bei Fehlern aus", async () => {
    const patch = deferred<Response>();
    let failed = true;
    vi.stubGlobal("fetch", vi.fn((_input, init?: RequestInit) => init?.method === "PATCH"
      ? failed ? Promise.resolve(json({}, 503)) : patch.promise
      : Promise.resolve(json(preferences(false)))));
    show();
    await waitFor(() => expect(screen.getByRole("switch")).toBeEnabled());
    fireEvent.click(screen.getByRole("switch"));
    expect(await screen.findByRole("alert")).toHaveTextContent("Vard konnte nicht eingeschaltet werden");
    expect(document.querySelector("img")).toBeNull();
    failed = false;
    fireEvent.click(screen.getByRole("button", { name: "Erneut speichern" }));
    expect(document.querySelector("img")).toBeNull();
    await act(async () => patch.resolve(json(preferences(true))));
    await screen.findByRole("button", { name: "Vard-Hilfe öffnen" });
    expect(screen.getByRole("switch")).toBeChecked();
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("verwirft eine verspätete Ladeantwort von Konto A nach dem Wechsel zu B", async () => {
    const old = deferred<Response>();
    vi.stubGlobal("fetch", vi.fn(() => useAuthStore.getState().user?.id === "a"
      ? old.promise : Promise.resolve(json(preferences(false)))));
    show();
    await act(async () => account("b"));
    await waitFor(() => expect(screen.getByRole("switch")).toBeEnabled());
    await act(async () => old.resolve(json(preferences(true))));
    expect(document.querySelector("img")).toBeNull();
    expect(screen.getByRole("switch")).not.toBeChecked();
  });

  it.each([200, 401, 503])("überträgt eine verspätete Speicherantwort (%s) nicht auf Konto B", async (status) => {
    const old = deferred<Response>();
    vi.stubGlobal("fetch", vi.fn((_input, init?: RequestInit) => init?.method === "PATCH"
      ? old.promise : Promise.resolve(json(preferences(false)))));
    show();
    await waitFor(() => expect(screen.getByRole("switch")).toBeEnabled());
    fireEvent.click(screen.getByRole("switch"));
    await waitFor(() => expect(vi.mocked(fetch).mock.calls.some(([, init]) => init?.method === "PATCH")).toBe(true));
    await act(async () => account("b"));
    await waitFor(() => expect(screen.getByRole("switch")).toBeEnabled());
    await act(async () => old.resolve(json(preferences(true), status)));
    expect(document.querySelector("img")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByRole("switch")).not.toBeChecked();
    expect(vi.mocked(fetch).mock.calls.filter(([, init]) => init?.method === "PATCH")).toHaveLength(1);
  });

  it("lässt Vard nach einem Sitzungswechsel desselben Kontos wieder speichern", async () => {
    const refreshed = deferred<Response>();
    const user = useAuthStore.getState().user;
    const patches: unknown[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input, init?: RequestInit) => {
      if (input === "/api/v1/auth/refresh") return refreshed.promise;
      if (init?.method !== "PATCH") return json(preferences(false));
      patches.push(JSON.parse(String(init.body)));
      const token = new Headers(init.headers).get("Authorization");
      return token === "Bearer a" ? json({}, 401) : json(preferences(true));
    }));
    const view = show();
    const toggle = screen.getByRole("switch");
    await waitFor(() => expect(toggle).toBeEnabled());
    fireEvent.click(toggle);
    await waitFor(() => expect(fetch).toHaveBeenCalledWith("/api/v1/auth/refresh", expect.anything()));
    await act(async () => {
      refreshed.resolve(json({ access_token: "new", user, same_session: false }));
      await useAuthStore.getState().refresh();
    });
    await waitFor(() => expect(useAuthStore.getState().accessToken).toBe("new"));
    expect(patches).toEqual([{ vard_enabled: true }]);
    await waitFor(() => expect(toggle).toBeEnabled());
    view.unmount();
    show();
    const reopened = screen.getByRole("switch");
    await waitFor(() => expect(reopened).toBeEnabled());
    fireEvent.click(reopened);
    await waitFor(() => expect(patches).toEqual([{ vard_enabled: true }, { vard_enabled: true }]));
    await screen.findByRole("button", { name: "Vard-Hilfe öffnen" });
    expect(reopened).toBeChecked();
  });

  it("zeigt bei einem Ladefehler keine Figur und bietet erneutes Laden", async () => {
    let failed = true;
    vi.stubGlobal("fetch", vi.fn(async () => failed ? json({}, 503) : json(preferences(true))));
    show();
    expect(await screen.findByRole("alert")).toHaveTextContent("konnte nicht geladen werden");
    expect(document.querySelector("img")).toBeNull();
    failed = false;
    fireEvent.click(screen.getByRole("button", { name: "Erneut laden" }));
    await screen.findByRole("button", { name: "Vard-Hilfe öffnen" });
  });

  it("ein unbekannter oder nicht bestätigter Ausgabestand und Dock laden Vard nicht", () => {
    const fetch = vi.fn();
    vi.stubGlobal("fetch", fetch);
    useEditionStore.setState({ loaded: false });
    const view = show();
    expect(fetch).not.toHaveBeenCalled();
    view.unmount();
    useEditionStore.setState({ loaded: true, edition: { ...DECK_EDITION, id: "dock" } });
    show();
    expect(fetch).not.toHaveBeenCalled();
    expect(screen.queryByRole("switch")).toBeNull();
  });
});
