import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { useAuthStore } from "../state/auth";
import { ActionWaitTimeout, isAbortError, isActionRunning, throwIfAborted, waitForAction } from "./actions";
import { ApiError } from "./api";

type Step = { status: number; body?: unknown } | Error;

/** Antwortet der Reihe nach mit `steps` (die letzte bleibt stehen) und merkt sich die URLs. */
function stubSteps(steps: Step[]) {
  const urls: string[] = [];
  let i = 0;
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    urls.push(typeof input === "string" ? input : input.toString());
    const step = steps[Math.min(i, steps.length - 1)];
    i += 1;
    if (step instanceof Error) throw step;
    return new Response(step.body === undefined ? null : JSON.stringify(step.body), { status: step.status });
  }));
  return urls;
}

beforeEach(() => {
  vi.useFakeTimers();
  useAuthStore.setState({ accessToken: "tok", user: null, status: "authenticated", mfaToken: null });
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("throwIfAborted", () => {
  it("wirft nur bei einem schon abgebrochenen Signal einen AbortError", () => {
    const controller = new AbortController();
    expect(() => throwIfAborted(controller.signal)).not.toThrow();
    expect(() => throwIfAborted(undefined)).not.toThrow();
    controller.abort();
    let caught: unknown;
    try {
      throwIfAborted(controller.signal);
    } catch (err) {
      caught = err;
    }
    expect(isAbortError(caught)).toBe(true);
  });
});

describe("isActionRunning", () => {
  it("approved und executing laufen noch, alles andere ist fertig", () => {
    expect(isActionRunning("executing")).toBe(true);
    expect(isActionRunning("approved")).toBe(true);
    expect(isActionRunning("succeeded")).toBe(false);
    expect(isActionRunning("failed")).toBe(false);
    expect(isActionRunning(undefined)).toBe(false);
  });
});

describe("waitForAction", () => {
  it("fragt alle 3 s nach, bis die Aktion fertig ist", async () => {
    const urls = stubSteps([
      { status: 200, body: { id: "a1", status: "executing" } },
      { status: 200, body: { id: "a1", status: "succeeded", result: { success: true } } },
    ]);
    const done = waitForAction<{ status: string }>("a1");

    await vi.advanceTimersByTimeAsync(2999);
    expect(urls).toHaveLength(0);
    await vi.advanceTimersByTimeAsync(1);
    expect(urls).toEqual(["/api/v1/actions/a1"]);
    await vi.advanceTimersByTimeAsync(3000);

    await expect(done).resolves.toMatchObject({ status: "succeeded" });
    expect(urls).toHaveLength(2);
  });

  it("wertet kurze Aussetzer (Netzwerkfehler, 502) nicht als Ergebnis", async () => {
    stubSteps([
      new TypeError("Failed to fetch"),
      { status: 502, body: { detail: "Bad Gateway" } },
      { status: 200, body: { id: "a1", status: "failed", result: { error: "kaputt" } } },
    ]);
    const done = waitForAction<{ status: string }>("a1");
    await vi.advanceTimersByTimeAsync(9000);
    await expect(done).resolves.toMatchObject({ status: "failed" });
  });

  it("liefert beim Statusabgleich die erste erfolgreiche Antwort, auch wenn die Aktion noch läuft", async () => {
    const urls = stubSteps([
      { status: 503 },
      { status: 200, body: { id: "a1", status: "executing" } },
    ]);
    const done = waitForAction("a1", { phase: "status", maxMs: 10_000 });
    expect(urls).toHaveLength(1);
    await vi.advanceTimersByTimeAsync(3000);
    await expect(done).resolves.toMatchObject({ status: "executing" });
    await vi.advanceTimersByTimeAsync(10_000);
    expect(urls).toHaveLength(2);
  });

  it("beendet einen weiter fehlschlagenden Statusabgleich innerhalb seiner Frist", async () => {
    const urls = stubSteps([{ status: 503 }]);
    const caught = waitForAction("a1", { phase: "status", maxMs: 10_000 }).catch((err: unknown) => err);
    await vi.advanceTimersByTimeAsync(10_000);
    expect(await caught).toBeInstanceOf(ActionWaitTimeout);
    const before = urls.length;
    expect(before).toBeGreaterThan(1);
    await vi.advanceTimersByTimeAsync(10_000);
    expect(urls).toHaveLength(before);
  });

  it("findet eine Freigabe auch nach mehr als 30 Sekunden ohne Serverantwort", async () => {
    stubSteps([
      ...Array.from({ length: 11 }, () => new TypeError("Verbindung unterbrochen")),
      { status: 200, body: { id: "a1", status: "proposed" } },
      { status: 200, body: { id: "a1", status: "executing" } },
    ]);
    const done = waitForAction("a1", { phase: "approval" });
    await vi.advanceTimersByTimeAsync(36_000);
    await expect(done).resolves.toMatchObject({ status: "executing" });
  });

  it("hört nach 30 Sekunden auf, wenn die Freigabe offen bleibt", async () => {
    const urls = stubSteps([{ status: 200, body: { id: "a1", status: "proposed" } }]);
    const caught = waitForAction("a1", { phase: "approval" }).catch((err: unknown) => err);
    await vi.advanceTimersByTimeAsync(30_000);
    expect(await caught).toBeInstanceOf(ActionWaitTimeout);
    const before = urls.length;
    await vi.advanceTimersByTimeAsync(30_000);
    expect(urls).toHaveLength(before);
  });

  it("findet eine Freigabe nach einem Ausfall, der auf einen offenen Vorschlag folgt", async () => {
    stubSteps([
      { status: 200, body: { id: "a1", status: "proposed" } },
      ...Array.from({ length: 11 }, () => new TypeError("Verbindung unterbrochen")),
      { status: 200, body: { id: "a1", status: "succeeded" } },
    ]);
    const done = waitForAction("a1", { phase: "approval" }).catch((err: unknown) => err);
    await vi.advanceTimersByTimeAsync(36_000);
    expect(await done).toMatchObject({ status: "succeeded" });
  });

  it("gibt bei 4xx sofort auf", async () => {
    stubSteps([{ status: 404, body: { detail: "Unbekannte Aktion." } }]);
    const done = waitForAction("a1");
    const caught = done.catch((err: unknown) => err);
    await vi.advanceTimersByTimeAsync(3000);
    const err = await caught;
    expect(err).toBeInstanceOf(ApiError);
    expect((err as ApiError).status).toBe(404);
  });

  it("gibt nach der Höchstdauer mit einem Hinweis auf", async () => {
    stubSteps([{ status: 200, body: { id: "a1", status: "executing" } }]);
    const caught = waitForAction("a1", { maxMs: 10_000 }).catch((err: unknown) => err);
    await vi.advanceTimersByTimeAsync(12_000);
    expect(await caught).toBeInstanceOf(ActionWaitTimeout);
  });

  it("eine hängende Antwort hält weder Frist noch Abbruch auf", async () => {
    let calls = 0;
    vi.stubGlobal("fetch", vi.fn((_input: RequestInfo | URL, init?: RequestInit) => {
      calls += 1;
      // Wie ein Browser: Die Anfrage endet erst, wenn ihr Signal abbricht.
      return new Promise<Response>((_, reject) => {
        init?.signal?.addEventListener("abort", () => reject(new DOMException("Abgebrochen", "AbortError")));
      });
    }));
    const timedOut = waitForAction("a1", { maxMs: 10_000 }).catch((err: unknown) => err);
    await vi.advanceTimersByTimeAsync(12_000);
    expect(await timedOut).toBeInstanceOf(ActionWaitTimeout);

    const controller = new AbortController();
    const aborted = waitForAction("a1", { signal: controller.signal }).catch((err: unknown) => err);
    await vi.advanceTimersByTimeAsync(3000);
    const before = calls;
    controller.abort();
    expect(isAbortError(await aborted)).toBe(true);
    expect(calls).toBe(before);
  });

  it("eine Antwort ohne Ende des Inhalts zählt nach ihrer Frist wie ein Aussetzer", async () => {
    let calls = 0;
    vi.stubGlobal("fetch", vi.fn(async () => {
      calls += 1;
      if (calls === 1) return new Response(new ReadableStream({ start() {} }), { status: 200 });
      return new Response(JSON.stringify({ id: "a1", status: "succeeded" }), { status: 200 });
    }));
    const done = waitForAction<{ status: string }>("a1");
    await vi.advanceTimersByTimeAsync(3000 + 30_000 + 3000);
    await expect(done).resolves.toMatchObject({ status: "succeeded" });
    expect(calls).toBe(2);
  });

  it("hört beim Abbrechen (Seite verlassen) auf zu fragen", async () => {
    const urls = stubSteps([{ status: 200, body: { id: "a1", status: "executing" } }]);
    const controller = new AbortController();
    const caught = waitForAction("a1", { signal: controller.signal }).catch((err: unknown) => err);
    await vi.advanceTimersByTimeAsync(3000);
    expect(urls).toHaveLength(1);
    controller.abort();
    expect(isAbortError(await caught)).toBe(true);
    await vi.advanceTimersByTimeAsync(30_000);
    expect(urls).toHaveLength(1);
  });
});
