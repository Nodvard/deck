import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import { getSessionGeneration, useAuthStore } from "../state/auth";
import { useVard } from "./vard";

afterEach(() => {
  useAuthStore.setState({ user: null, status: "anonymous" });
  vi.unstubAllGlobals();
});

function setup() {
  useAuthStore.setState({ status: "authenticated", accessToken: "a", user: {
    id: "a", username: "a", display_name: "A", email: null, locale: "de", is_owner: false, permissions: [],
  } });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrapper = ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  return { client, wrapper };
}

it("eine vor dem Ausschalten gestartete Antwort kann Vard nicht wieder einschalten", async () => {
  const { client, wrapper } = setup();
  let finish!: (value: Response) => void;
  let reads = 0;
  vi.stubGlobal("fetch", vi.fn(async (_input, init?: RequestInit) => {
    if (init?.method !== "PATCH" && ++reads === 2) return new Promise<Response>((resolve) => { finish = resolve; });
    return new Response(JSON.stringify({ vard_enabled: init?.method !== "PATCH" }));
  }));
  const hook = renderHook(() => useVard(), { wrapper });
  try {
    await waitFor(() => expect(hook.result.current.enabled).toBe(true));
    let pending!: Promise<void>;
    act(() => { pending = client.refetchQueries({ queryKey: ["me", "vard", "a"] }); });
    await waitFor(() => expect(reads).toBe(2));
    await act(async () => hook.result.current.save(false));
    expect(hook.result.current.enabled).toBe(false);
    await act(async () => {
      finish(new Response(JSON.stringify({ vard_enabled: true })));
      await pending;
    });
    expect(hook.result.current.enabled).toBe(false);
    expect(client.getQueryData(["me", "vard", "a", getSessionGeneration()])).toMatchObject({ enabled: false });
  } finally {
    hook.unmount();
    client.clear();
  }
});

it("übernimmt nach dem Speichern eine neu geladene Kontoeinstellung", async () => {
  const { client, wrapper } = setup();
  vi.stubGlobal("fetch", vi.fn(async (_input, init?: RequestInit) =>
    Response.json({ vard_enabled: init?.method === "PATCH" })));
  const hook = renderHook(() => useVard(), { wrapper });
  try {
    await waitFor(() => expect(hook.result.current.supported).toBe(true));
    await act(async () => hook.result.current.save(true));
    await waitFor(() => expect(hook.result.current.enabled).toBe(true));
    await act(async () => client.refetchQueries({ queryKey: ["me", "vard"] }));
    await waitFor(() => expect(hook.result.current.enabled).toBe(false));
  } finally {
    hook.unmount();
    client.clear();
  }
});

it("verwirft eine während des Speicherns gestartete Abfrage", async () => {
  const { client, wrapper } = setup();
  let finishSave!: (value: Response) => void;
  let finishRead!: (value: Response) => void;
  const patch = new Promise<Response>((resolve) => { finishSave = resolve; });
  const read = new Promise<Response>((resolve) => { finishRead = resolve; });
  const fetch = vi.fn((_input, init?: RequestInit) => init?.method === "PATCH" ? patch
    : Promise.resolve(Response.json({ vard_enabled: true })));
  vi.stubGlobal("fetch", fetch);
  const hook = renderHook(() => useVard(), { wrapper });
  try {
    await waitFor(() => expect(hook.result.current.enabled).toBe(true));
    let saving!: Promise<void>;
    act(() => { saving = hook.result.current.save(false); });
    await waitFor(() => expect(fetch).toHaveBeenCalledTimes(2));
    fetch.mockReturnValueOnce(read);
    let pending!: Promise<void>;
    act(() => { pending = client.refetchQueries({ queryKey: ["me", "vard"] }); });
    await waitFor(() => expect(fetch).toHaveBeenCalledTimes(3));
    const signal = fetch.mock.calls[2][1]?.signal;
    await act(async () => {
      finishSave(Response.json({ vard_enabled: false }));
      await saving;
    });
    const cancelled = signal?.aborted;
    await act(async () => {
      finishRead(Response.json({ vard_enabled: true }));
      await pending;
    });
    expect(cancelled).toBe(true);
    expect(client.getQueriesData({ queryKey: ["me", "vard"] })).toEqual([
      [expect.any(Array), expect.objectContaining({ enabled: false })],
    ]);
    expect(hook.result.current.enabled).toBe(false);
  } finally {
    hook.unmount();
    client.clear();
  }
});
