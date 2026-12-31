import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { createMemoryRouter, RouterProvider, type RouteObject } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { setExtensionBundleLoader } from "../lib/extensionBundle";
import { respond } from "../preview/fixtures";
import { useAuthStore } from "../state/auth";
import { routes } from "./router";

vi.mock("../lib/ws", () => ({
  wsClient: { ensureConnected: vi.fn(), disconnect: vi.fn() },
  useWsSubscription: vi.fn(),
}));

vi.mock("@novnc/novnc", () => ({
  default: class extends EventTarget {
    focus() {}
    disconnect() {}
  },
}));

const USER = { id: "u1", username: "nico", display_name: "Nico", email: null, is_owner: true, locale: "de", permissions: ["*"] };
const UUID = "3f2b8c1e-5d4a-4f6b-9a7c-0123456789ab";
const FOREIGN = ["h1%2Ffremdziel", "h1%3Ffremdziel", "..%2Ffremdziel", "..%5Cfremdziel", "h1%09fremdziel", "-fremdziel"];

const requests: { url: string; body: string }[] = [];
const loadBundle = vi.fn(async (_url: string) => ({}));

function paramRoutes(tree: RouteObject[], base = ""): string[] {
  return tree.flatMap((route) => {
    const path = route.path?.startsWith("/") ? route.path : [base, route.path].filter(Boolean).join("/");
    return [...(route.path?.includes(":") ? [path] : []), ...paramRoutes(route.children ?? [], path)];
  });
}

const PATHS = paramRoutes(routes);

function address(path: string, id: string) {
  return path.replace(/:\w+/g, () => id).replaceAll("*", "seite");
}

it("ersetzt jedes Sternchen im Pfad", () => {
  expect(address("/ext/:extId/*/*", "h1")).toBe("/ext/h1/seite/seite");
});

function open(path: string, id: string) {
  const entry = address(path, id);
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <RouterProvider router={createMemoryRouter(routes, { initialEntries: [entry] })} />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.spyOn(console, "error").mockImplementation(() => {});
  requests.length = 0;
  loadBundle.mockClear();
  setExtensionBundleLoader(loadBundle);
  useAuthStore.setState({ accessToken: "tok", user: USER, status: "authenticated", mfaToken: null });
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    requests.push({ url, body: String(init?.body ?? "") });
    if (url === "/api/v1/pages") {
      return new Response(JSON.stringify([
        { ext_id: "h1", id: "seite", path: "/seite", title: "Seite", icon: "file", component: "Seite", legacy_ext_ids: ["alte-kennung"] },
      ]));
    }
    return new Response(JSON.stringify(respond(url, init?.method ?? "GET") ?? {}));
  }));
});

afterEach(() => {
  cleanup();
  setExtensionBundleLoader();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  useAuthStore.setState({ accessToken: null, user: null, status: "anonymous", mfaToken: null });
});

it("findet die bekannten Routen mit Kennung", () => {
  expect(PATHS).toEqual(expect.arrayContaining([
    "/console/:hostId", "/hosts/:hostId", "/settings/hosts/:hostId", "/settings/extensions/:extId", "/ext/:extId/*",
  ]));
});

describe.each(PATHS)("%s mit ungültiger Kennung", (path) => {
  it.each(FOREIGN)("%s: Seite nicht gefunden, keine Abfrage", async (id) => {
    open(path, id);
    expect(await screen.findByTestId("not-found")).toHaveTextContent("Seite nicht gefunden");
    // Das Menü ist geladen, die Abfragen der Seite wären jetzt auch gelaufen.
    await waitFor(() => expect(requests.some(({ url }) => url === "/api/v1/pages")).toBe(true));
    expect(requests.filter(({ url, body }) => `${url} ${body}`.includes("fremdziel"))).toEqual([]);
    expect(loadBundle).not.toHaveBeenCalled();
  });
});

describe("gültige Kennung", () => {
  it.each(["h1", UUID])("Server-Routen fragen %s ab", async (id) => {
    for (const path of ["/console/:hostId", "/hosts/:hostId", "/settings/hosts/:hostId"]) {
      requests.length = 0;
      open(path, id);
      await waitFor(() => expect(requests.map(({ url }) => url)).toContain(`/api/v1/hosts/${id}`));
      expect(screen.queryByTestId("not-found")).not.toBeInTheDocument();
      cleanup();
    }
  });

  it.each(["shield", "alte-kennung", "hello_world"])("Einstellungen der Erweiterung %s", async (id) => {
    open("/settings/extensions/:extId", id);
    await waitFor(() => expect(requests.map(({ url }) => url)).toContain(`/api/v1/extensions/${id}/settings`));
  });

  it.each(["h1", "alte-kennung"])("Seite der Erweiterung %s", async (id) => {
    open("/ext/:extId/*", id);
    await waitFor(() => expect(loadBundle).toHaveBeenCalledWith(expect.stringContaining("/api/v1/extensions/h1/frontend/index.js")));
  });
});
