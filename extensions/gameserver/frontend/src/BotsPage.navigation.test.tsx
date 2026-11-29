/** Zwei Seiten eines Moduls: Der Kern rendert je Pfad den Export aus demselben Bundle. */
import { fireEvent, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { renderInShell } from "../../../_shared/frontend/src/testShell";

vi.mock("../../../../frontend/src/lib/catalog", () => ({
  usePages: () => ({
    data: [
      { ext_id: "gameserver", path: "/gameservers", component: "GameServerPage" },
      { ext_id: "gameserver", path: "/bots", component: "BotsPage" },
    ],
    isLoading: false,
  }),
}));
const bundle = async () => await import("./index");

beforeEach(() => {
  window.__nodvardDeck = {
    React: undefined as never, ReactDOM: undefined as never, ReactJsxRuntime: undefined as never,
    getAccessToken: () => "tok", confirmDialog: vi.fn(), promptDialog: vi.fn(), hasPermission: vi.fn().mockReturnValue(true),
  };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const url = typeof input === "string" ? input : input.toString();
    const json = (data: unknown) => new Response(JSON.stringify(data), { status: 200 });
    if (url.endsWith("/ext/gameserver/bots")) {
      return json({ bots: [], hosts: [], templates: [], tag: "bots", limits: { memory_mb: [128, 4096], cpus: [0.25, 4] } });
    }
    if (url.endsWith("/ext/gameserver/servers")) return json([]);
    if (url.endsWith("/ext/gameserver/profiles")) return json([]);
    throw new Error(`Unerwarteter Fetch: ${url}`);
  }));
});

const LINKS = { "Menü Bots": "/ext/gameserver/bots", "Menü Gameserver": "/ext/gameserver/gameservers" };

describe("zwei Seiten im Gameserver-Bundle", () => {
  it("/bots zeigt die Bots-Seite, /gameservers die Gameserver-Seite", async () => {
    window.history.replaceState({}, "", "/ext/gameserver/bots");
    renderInShell(LINKS, bundle);
    expect(await screen.findByRole("heading", { name: "Bots" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("link", { name: "Menü Gameserver" }));
    expect(await screen.findByRole("heading", { name: "Gameserver" })).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Bots" })).toBeNull();
    fireEvent.click(screen.getByRole("link", { name: "Menü Bots" }));
    expect(await screen.findByRole("heading", { name: "Bots" })).toBeInTheDocument();
  });
});
