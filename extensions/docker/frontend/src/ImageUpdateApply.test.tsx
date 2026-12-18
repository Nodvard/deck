import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ACTION_POLL_INTERVAL_MS, type ActionState } from "../../../_shared/frontend/src/actions";
import { UpdatePanel } from "./ImageUpdateApply";

const finished = vi.fn();
let kind: string;
let status: string;
let approvalConflict: boolean;
let approvalDelay: number;
let proposalDelay: number;
let polledStatus: string;
let polledDecision: ActionState["gate_decision"];
let pollUnavailable: boolean;
let calls: { url: string; method: string }[];

beforeEach(() => {
  kind = "compose_missing";
  status = "succeeded";
  approvalConflict = false;
  approvalDelay = 0;
  proposalDelay = 0;
  polledStatus = "proposed";
  polledDecision = undefined;
  pollUnavailable = false;
  calls = [];
  finished.mockReset();
  window.__nodvardDeck = {
    React: undefined as never,
    ReactDOM: undefined as never,
    ReactJsxRuntime: undefined as never,
    getAccessToken: () => "tok",
    hasPermission: vi.fn().mockReturnValue(true),
    confirmDialog: vi.fn().mockResolvedValue(true),
    promptDialog: vi.fn(),
  };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    init?.signal?.throwIfAborted();
    const url = String(input);
    calls.push({ url, method: init?.method ?? "GET" });
    if (url.endsWith("/image-update/plan")) return Response.json({ ok: false, kind, reason: "Compose fehlt." });
    if (url.endsWith("/compose-install")) {
      if (proposalDelay > 0) await new Promise((resolve) => setTimeout(resolve, proposalDelay));
      init?.signal?.throwIfAborted();
      return Response.json({ action_id: "a1", status: "proposed", risk: "high" }, { status: 202 });
    }
    if (url.endsWith("/actions/a1/approve")) {
      if (approvalDelay > 0) await new Promise((resolve) => setTimeout(resolve, approvalDelay));
      init?.signal?.throwIfAborted();
      if (approvalConflict) return Response.json({ detail: "Der Vorschlag wurde bereits entschieden." }, { status: 409 });
      return Response.json({ id: "a1", status, result: { error: "Installation fehlgeschlagen." } });
    }
    if (url.endsWith("/actions/a1")) {
      if (pollUnavailable) return Response.json({}, { status: 503 });
      return Response.json({ id: "a1", status: polledStatus, gate_decision: polledDecision });
    }
    throw new Error(`Unerwarteter Aufruf: ${url}`);
  }));
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

function panel() {
  render(<UpdatePanel hostId="h1" container="web" onStarted={vi.fn()} onFinished={finished} onClose={vi.fn()} />);
  return screen.findByText("Compose fehlt.");
}

describe("Compose installieren", () => {
  it.each([true, false])("zeigt den Knopf mit hosts.execute, HIGH-Freigabe: %s", async (approve) => {
    window.__nodvardDeck!.hasPermission = vi.fn((permission) => permission === "hosts.execute" || (approve && permission === "actions.approve:high"));
    await panel();
    expect(screen.getByRole("button", { name: "Compose installieren" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Schließen" })).toBeInTheDocument();
  });

  it("versteckt den Knopf ohne hosts.execute", async () => {
    window.__nodvardDeck!.hasPermission = vi.fn((permission) => permission === "actions.approve:high");
    await panel();
    expect(screen.queryByRole("button", { name: "Compose installieren" })).not.toBeInTheDocument();
  });

  it("zeigt bei anderen Gründen keine Installation", async () => {
    kind = "compose_v1";
    await panel();
    expect(screen.queryByRole("button", { name: "Compose installieren" })).not.toBeInTheDocument();
  });

  it("fragt nach Paketmanager und Serverquellen und installiert bei Abbruch nichts", async () => {
    vi.mocked(window.__nodvardDeck!.confirmDialog).mockResolvedValue(false);
    await panel();
    fireEvent.click(screen.getByRole("button", { name: "Compose installieren" }));
    await waitFor(() => expect(window.__nodvardDeck!.confirmDialog).toHaveBeenCalledWith(
      "Compose v2 über den Paketmanager aus den Paketquellen deines Servers installieren?",
      { title: "Compose installieren", confirmLabel: "Installieren", danger: true },
    ));
    expect(calls.filter((call) => call.method === "POST")).toEqual([]);
  });

  it("gibt HIGH frei und lädt auf Wunsch den Update-Plan erneut", async () => {
    await panel();
    fireEvent.click(screen.getByRole("button", { name: "Compose installieren" }));
    await screen.findByText("Compose ist installiert. Du kannst das Update erneut starten.");
    expect(calls.filter((call) => call.method === "POST").map((call) => call.url)).toEqual([
      "/api/v1/ext/docker/hosts/h1/compose-install", "/api/v1/actions/a1/approve",
    ]);
    expect(finished).toHaveBeenCalledOnce();
    fireEvent.click(screen.getByRole("button", { name: "Update erneut starten" }));
    await waitFor(() => expect(calls.filter((call) => call.url.endsWith("/image-update/plan"))).toHaveLength(2));
  });

  it.each(["executing", "succeeded"])("verfolgt eine gleichzeitige Freigabe mit Status %s", async (currentStatus) => {
    approvalConflict = true;
    polledStatus = currentStatus;
    await panel();
    vi.useFakeTimers();
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Compose installieren" })); });
    if (currentStatus === "executing") {
      await act(async () => { await vi.advanceTimersByTimeAsync(ACTION_POLL_INTERVAL_MS); });
      expect(screen.getByRole("status")).toHaveTextContent("Läuft noch");
      expect(screen.getByRole("button", { name: "Installiert …" })).toBeDisabled();
      polledStatus = "succeeded";
      await act(async () => { await vi.advanceTimersByTimeAsync(ACTION_POLL_INTERVAL_MS); });
    }
    expect(screen.getByRole("button", { name: "Update erneut starten" })).toBeEnabled();
    expect(finished).toHaveBeenCalledOnce();
    expect(calls.filter(({ url }) => url === "/api/v1/actions/a1/approve")).toHaveLength(1);
    expect(calls).toContainEqual({ url: "/api/v1/actions/a1", method: "GET" });
  });

  it.each([
    ["succeeded", "Compose ist installiert. Du kannst das Update erneut starten.", undefined],
    ["denied", "Abgelehnt: Bitte erst die Sicherung abwarten.", { rule: "user:reject", user_reason: "Bitte erst die Sicherung abwarten." }],
    ["denied", "Abgelehnt", { rule: "user:reject", user_reason: null }],
    ["expired", "Abgelaufen", undefined],
    ["failed", "Fehlgeschlagen: unbekannter Fehler", undefined],
  ] as const)("verfolgt eine externe Freigabe oder Entscheidung bis %s", async (endStatus, message, decision) => {
    window.__nodvardDeck!.hasPermission = vi.fn((permission) => permission === "hosts.execute");
    await panel();
    vi.useFakeTimers();
    const install = screen.getByRole("button", { name: "Compose installieren" });
    await act(async () => { fireEvent.click(install); });
    expect(screen.getByRole("status")).toHaveTextContent("Wartet auf Freigabe");
    expect(install).toBeDisabled();
    fireEvent.click(install);
    await act(async () => { await vi.advanceTimersByTimeAsync(ACTION_POLL_INTERVAL_MS); });
    expect(screen.getByRole("status")).toHaveTextContent("Wartet auf Freigabe");
    expect(calls.filter((call) => call.method === "POST")).toEqual([
      { url: "/api/v1/ext/docker/hosts/h1/compose-install", method: "POST" },
    ]);

    if (endStatus === "succeeded" || endStatus === "failed") {
      polledStatus = "executing";
      await act(async () => { await vi.advanceTimersByTimeAsync(ACTION_POLL_INTERVAL_MS); });
      expect(screen.getByRole("status")).toHaveTextContent("Läuft noch");
      expect(install).toBeDisabled();
    }
    expect(finished).not.toHaveBeenCalled();

    polledStatus = endStatus;
    polledDecision = decision;
    await act(async () => { await vi.advanceTimersByTimeAsync(ACTION_POLL_INTERVAL_MS); });
    expect(screen.getByRole("status").textContent).toBe(message);
    if (endStatus === "succeeded") {
      expect(finished).toHaveBeenCalledOnce();
      await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Update erneut starten" })); });
      expect(calls.filter((call) => call.url.endsWith("/image-update/plan"))).toHaveLength(2);
    } else {
      expect(finished).not.toHaveBeenCalled();
      expect(screen.queryByRole("button", { name: "Update erneut starten" })).not.toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Compose installieren" })).toBeEnabled();
    }
  });

  it("meldet einen Fehlschlag und bietet keinen erfolgreichen Neustart an", async () => {
    status = "failed";
    await panel();
    fireEvent.click(screen.getByRole("button", { name: "Compose installieren" }));
    await screen.findByText("Fehlgeschlagen: Installation fehlgeschlagen.");
    expect(screen.queryByRole("button", { name: "Update erneut starten" })).not.toBeInTheDocument();
    expect(finished).not.toHaveBeenCalled();
  });

  it.each([[75_000, 0], [55_000, 20_000]])(
    "wartet auf Vorprüfung und Freigabe (%s und %s ms)", async (preflight, approval) => {
      proposalDelay = preflight;
      approvalDelay = approval;
      status = "executing";
      polledStatus = "succeeded";
      await panel();
      vi.useFakeTimers();
      await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Compose installieren" })); });
      await act(async () => { await vi.advanceTimersByTimeAsync(preflight + approval); });
      expect(calls).toContainEqual({ url: "/api/v1/actions/a1/approve", method: "POST" });
      expect(screen.getByRole("status")).toHaveTextContent("Läuft noch");
      await act(async () => { await vi.advanceTimersByTimeAsync(ACTION_POLL_INTERVAL_MS); });
      expect(screen.getByRole("button", { name: "Update erneut starten" })).toBeEnabled();
      expect(finished).toHaveBeenCalledOnce();
    },
  );

  it.each([
    ["proposed", false], ["executing", false], ["executing", true],
  ] as const)("beendet Statusabfragen nach einem Ausfall ab %s und sperrt bis zum Neuladen (selbst freigegeben: %s)", async (lastStatus, approve) => {
    window.__nodvardDeck!.hasPermission = vi.fn((permission) => permission === "hosts.execute" || (approve && permission === "actions.approve:high"));
    proposalDelay = 30_000;
    if (approve) status = "executing";
    await panel();
    vi.useFakeTimers();
    const install = screen.getByRole("button", { name: "Compose installieren" });
    await act(async () => { fireEvent.click(install); });
    polledStatus = lastStatus;
    await act(async () => { await vi.advanceTimersByTimeAsync(proposalDelay + ACTION_POLL_INTERVAL_MS); });
    expect(screen.getByRole("status")).toHaveTextContent(lastStatus === "proposed" ? "Wartet auf Freigabe" : "Läuft noch");
    expect(install).toBeDisabled();

    pollUnavailable = true;
    await act(async () => { await vi.advanceTimersByTimeAsync(60_000 - ACTION_POLL_INTERVAL_MS - 1); });
    expect(install).toBeDisabled();
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(screen.getByRole("status")).toHaveTextContent("Den aktuellen Stand findest du unter „Aktionen“.");
    expect(screen.getByRole("status")).toHaveTextContent("Lade die Übersicht danach neu, statt erneut zu installieren.");
    // Die Installation kann noch laufen: kein zweiter Vorschlag, bis die Übersicht neu geladen ist.
    expect(screen.getByRole("button", { name: "Bereits vorgeschlagen" })).toBeDisabled();
    expect(screen.queryByRole("button", { name: "Compose installieren" })).not.toBeInTheDocument();
    expect(finished).not.toHaveBeenCalled();

    const callsAtTimeout = calls.length;
    await act(async () => { await vi.advanceTimersByTimeAsync(ACTION_POLL_INTERVAL_MS * 2); });
    expect(calls).toHaveLength(callsAtTimeout);
    fireEvent.click(screen.getByRole("button", { name: "Bereits vorgeschlagen" }));
    expect(calls.filter((call) => call.url.endsWith("/compose-install"))).toHaveLength(1);

    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Neu laden" })); });
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(calls.filter((call) => call.url.endsWith("/image-update/plan"))).toHaveLength(2);
    expect(screen.getByRole("button", { name: "Compose installieren" })).toBeEnabled();
    expect(screen.queryByRole("button", { name: "Neu laden" })).not.toBeInTheDocument();
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
  });
});

it.each([
  [{ status: "succeeded", result: { output: "Aktualisiert" } }, "Fertig: Aktualisiert", "text-emerald-300"],
  [{ status: "denied", gate_decision: { rule: "user:reject" } }, "Abgelehnt", "opacity-70"],
  [{ status: "denied" }, "Von einer Sicherheitsregel gesperrt", "text-red-300"],
  [{ status: "expired" }, "Abgelaufen", "opacity-70"],
  [{ status: "dismissed" }, "Verworfen", "opacity-70"],
] as const)("zeigt das Ergebnis einer gleichzeitigen Entscheidung über das Image-Update (%j)", async (outcome, message, color) => {
  const started = vi.fn();
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    calls.push({ url, method: init?.method ?? "GET" });
    if (url.endsWith("/image-update/plan")) {
      return Response.json({
        ok: true, plan_id: "p1", container: "web", image: "web:latest", project: "demo", service: "web",
        affected: [], warnings: [], risk: "high",
      });
    }
    if (url.endsWith("/image-update")) return Response.json({ action_id: "a1", status: "proposed", risk: "high" });
    if (url.endsWith("/actions/a1/approve")) return Response.json({ detail: "Schon freigegeben." }, { status: 409 });
    if (url.endsWith("/actions/a1")) return Response.json({ id: "a1", ...outcome });
    throw new Error(`Unerwarteter Aufruf: ${url}`);
  }));
  render(<UpdatePanel hostId="h1" container="web" onStarted={started} onFinished={finished} onClose={vi.fn()} />);
  fireEvent.click(await screen.findByRole("button", { name: "Jetzt einspielen" }));
  expect(await screen.findByText(message)).toHaveClass(color);
  expect(calls).toContainEqual({ url: "/api/v1/actions/a1", method: "GET" });
  expect(started).toHaveBeenCalledOnce();
  expect(finished).toHaveBeenCalledOnce();
});
