import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { fetchSystem } from "./systemQuery";

beforeEach(() => {
  window.__nodvardDeck = {
    React: undefined as never, ReactDOM: undefined as never, ReactJsxRuntime: undefined as never,
    getAccessToken: () => "tok", confirmDialog: vi.fn(), promptDialog: vi.fn(), hasPermission: () => true,
  };
});

afterEach(() => vi.unstubAllGlobals());

it("kodiert die Kennung im Pfad", async () => {
  const fetch = vi.fn(async (_input: RequestInfo | URL) => new Response("{}"));
  vi.stubGlobal("fetch", fetch);
  await fetchSystem("a/b?c", "info");
  expect(fetch.mock.calls.map(([input]) => String(input))).toEqual(["/api/v1/ext/system/hosts/a%2Fb%3Fc/info"]);
});
