import { render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { NetworkPage } from "./NetworkPage";

const PAGES = [
  { ext_id: "pihole", path: "/pihole", component: "PiholePage" },
  { ext_id: "npm", path: "/npm", component: "NpmPage" },
];

const hasPermission = vi.fn();
const fetchMock = vi.fn();

beforeEach(() => {
  hasPermission.mockImplementation((permission: string) => permission === "extensions.manage");
  vi.stubGlobal("__nodvardDeck", {
    React: undefined as never, ReactDOM: undefined as never, ReactJsxRuntime: undefined as never,
    getAccessToken: () => "tok", confirmDialog: vi.fn(), promptDialog: vi.fn(), hasPermission,
  });
  fetchMock.mockResolvedValue(new Response(JSON.stringify(PAGES)));
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

describe("Netzwerk", () => {
  it("verweist auf die beiden Module, die den Inhalt übernommen haben", async () => {
    render(<NetworkPage />);
    const moved = within(screen.getByTestId("moved"));
    expect(await moved.findByRole("link", { name: "Pi-hole öffnen" })).toHaveAttribute("href", "/ext/pihole/pihole");
    expect(moved.getByRole("link", { name: "Nginx Proxy Manager öffnen" })).toHaveAttribute("href", "/ext/npm/npm");
    expect(moved.getAllByRole("link", { name: "Einstellungen" }).map((a) => a.getAttribute("href"))).toEqual([
      "/settings/extensions/pihole", "/settings/extensions/npm",
    ]);
  });

  it("öffnet nur das katalogisierte Pi-hole und erklärt das fehlende NPM-Ziel", async () => {
    fetchMock.mockResolvedValue(new Response(JSON.stringify([{ ...PAGES[0], path: "/dns" }])));
    render(<NetworkPage />);

    expect(await screen.findByRole("link", { name: "Pi-hole öffnen" })).toHaveAttribute("href", "/ext/pihole/dns");
    expect(fetchMock).toHaveBeenCalledWith("/api/v1/pages", expect.any(Object));
    const npm = within(screen.getByRole("heading", { name: "Nginx Proxy Manager" }).closest("section")!);
    expect(npm.getByText(/Modulauswahl/)).toBeInTheDocument();
    expect(npm.queryByRole("link", { name: "Nginx Proxy Manager öffnen" })).not.toBeInTheDocument();
    expect(npm.queryByRole("link", { name: "Einstellungen" })).not.toBeInTheDocument();
    expect(npm.getByRole("link", { name: "Erweiterungen verwalten" })).toHaveAttribute("href", "/settings/extensions");
  });

  it.each([{ pages: PAGES }, { pages: [PAGES[0]] }])("bietet ohne Verwaltungsrecht keine Einstellungslinks an (%j)", async ({ pages }) => {
    hasPermission.mockReturnValue(false);
    fetchMock.mockResolvedValue(new Response(JSON.stringify(pages)));
    render(<NetworkPage />);

    expect(await screen.findByRole("link", { name: "Pi-hole öffnen" })).toHaveAttribute("href", "/ext/pihole/pihole");
    expect(screen.queryAllByRole("link").filter((link) => link.getAttribute("href")?.startsWith("/settings"))).toEqual([]);
  });

  it("zeigt bei einem Katalogfehler keine festen Zielseiten an", async () => {
    fetchMock.mockResolvedValue(new Response("", { status: 500 }));
    render(<NetworkPage />);

    expect(await screen.findByRole("alert")).toHaveTextContent("Seitenkatalog konnte nicht geladen werden.");
    expect(screen.queryAllByRole("link")).toEqual([]);
    expect(screen.queryByText(/Modulauswahl/)).not.toBeInTheDocument();
  });
});
