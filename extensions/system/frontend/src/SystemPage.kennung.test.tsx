import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { SystemPage } from "./SystemPage";

const fetch = vi.fn(async (input: RequestInfo | URL) => {
  const url = String(input);
  if (url.endsWith("/hosts")) {
    return new Response(JSON.stringify([
      { id: "h1", name: "nas", display_name: "NAS", os_family: "linux", credential: { kind: "ssh_key" } },
    ]));
  }
  if (url.endsWith("/health")) return new Response(JSON.stringify({ data: [] }));
  return new Response(JSON.stringify({ detail: "SSH-Verbindung fehlgeschlagen" }), { status: 502 });
});

async function open(host?: string): Promise<string[]> {
  const search = host === undefined ? "" : `?host=${host}`;
  window.history.replaceState({}, "", `/ext/system/system${search}`);
  render(<SystemPage />);
  await act(async () => {});
  // Die Alarmregeln fragen erst nach dem Aufklappen ab.
  const rules = screen.queryByRole("button", { name: "Alarm-Regeln" });
  if (rules) fireEvent.click(rules);
  await act(async () => {});
  return fetch.mock.calls.map(([input]) => String(input));
}

beforeEach(() => {
  fetch.mockClear();
  vi.stubGlobal("fetch", fetch);
  window.localStorage.clear();
  window.__nodvardDeck = {
    React: undefined as never, ReactDOM: undefined as never, ReactJsxRuntime: undefined as never,
    getAccessToken: () => "tok", confirmDialog: vi.fn(), promptDialog: vi.fn(), hasPermission: () => true,
  };
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it.each(["..", "a%2Fb", "h1%3Fx", "h1%09", "-h1", ""])("?host=%s wählt keinen Server", async (host) => {
  const urls = await open(host);
  expect(urls.filter((url) => url.includes("/ext/system/hosts/") || url.includes("alarm-rules"))).toEqual([]);
  expect(screen.queryByRole("tab", { name: "Live" })).not.toBeInTheDocument();
  expect(urls).toEqual([]);
  expect(screen.getByText("Seite nicht gefunden")).toBeInTheDocument();
});

it.each(["..", ""])("?host=%s übernimmt den gespeicherten Server nicht", async (host) => {
  window.localStorage.setItem("nodvard.host-picker.system", "h1");
  const urls = await open(host);
  expect(urls).toEqual([]);
  expect(window.location.search).toBe(`?host=${host}`);
  expect(screen.getByText("Seite nicht gefunden")).toBeInTheDocument();
});

it("ohne host wird der gespeicherte Server gewählt", async () => {
  window.localStorage.setItem("nodvard.host-picker.system", "h1");
  const urls = await open();
  expect(window.location.search).toBe("?host=h1");
  expect(urls).toContain("/api/v1/ext/system/hosts/h1/live");
});

it("?host=h1 fragt den Server ab", async () => {
  const urls = await open("h1");
  expect(urls).toContain("/api/v1/ext/system/hosts/h1/live");
  expect(urls).toContain("/api/v1/ext/system/hosts/h1/alarm-rules");
});
