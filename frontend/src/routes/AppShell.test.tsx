import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { SEEN_KEY } from "../lib/changelog";
import { getDeckTimezone, setDeckTimezone } from "../lib/deckTimezone";
import { applyTheme } from "../lib/theme";
import { previewState, respond } from "../preview/fixtures";
import { useWsSubscription } from "../lib/ws";
import { useAuthStore } from "../state/auth";
import { DECK_EDITION, useEditionStore } from "../state/edition";
import type { PageOut } from "../widgets/types";
import { AppShell, groupPagesBySection } from "./AppShell";
import { AccountSettings } from "./settings/AccountSettings";
import { AboutSettings } from "./settings/AboutSettings";

vi.mock("../lib/ws", () => ({
  wsClient: { ensureConnected: vi.fn(), disconnect: vi.fn() },
  useWsSubscription: vi.fn(),
}));

const page = (id: string, title: string, nav_section: string | null, nav_order: number, show_in_nav = true): PageOut => ({
  ext_id: id, id, path: `/${id}`, title, icon: null, nav_section, nav_order, permissions: [], component: "X", mobile: "widgets", show_in_nav,
});

describe("groupPagesBySection", () => {
  it("Abschnitte mit einer einzigen Seite landen gesammelt unter 'Werkzeuge'", () => {
    const sections = groupPagesBySection([
      page("backups", "Backups", "Infrastruktur", 20),
      page("nodes", "Proxmox", "Infrastruktur", 10),
      page("documents", "Dokumente", "Dokumente", 10),
      page("inventory", "Inventar", "Inventar", 11),
      page("hidden", "Versteckt", "Infrastruktur", 5, false),
    ]);
    expect([...sections.keys()]).toEqual(["Infrastruktur", "Werkzeuge"]);
    expect(sections.get("Infrastruktur")!.map((p) => p.title)).toEqual(["Proxmox", "Backups"]);
    expect(sections.get("Werkzeuge")!.map((p) => p.title)).toEqual(["Dokumente", "Inventar"]);
  });

  it("eine einzelne Einzelseite behält ihren eigenen Abschnitt", () => {
    const sections = groupPagesBySection([page("soc", "Nodvard Shield", "Sicherheit", 20)]);
    expect([...sections.keys()]).toEqual(["Sicherheit"]);
  });
});

it("übernimmt die im Profil gespeicherte Sprache für Erweiterungshinweise", async () => {
  const previousShell = window.__nodvardDeck;
  const me = {
    id: "u1", username: "nico", display_name: "Nico", email: null, is_owner: true, locale: "de",
    permissions: ["*"], totp_enabled: false,
  };
  window.__nodvardDeck = {} as NodvardDeckShell;
  const localeEvents = vi.fn(() => window.__nodvardDeck.locale);
  window.addEventListener("nodvard-deck:locale", localeEvents);
  const request = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input).replace(/^https?:\/\/[^/]+/, "");
    const method = init?.method ?? "GET";
    if (path === "/api/v1/me" && method === "PATCH") Object.assign(me, JSON.parse(init?.body as string));
    const data = path === "/api/v1/me" ? me : respond(path, method) ?? {};
    return new Response(JSON.stringify(data), { status: 200 });
  });
  vi.stubGlobal("fetch", request);
  useAuthStore.setState({ accessToken: "tok", status: "authenticated", mfaToken: null, user: { ...me } });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const app = render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/konto"]}>
        <Routes>
          <Route element={<AppShell />}>
            <Route path="/konto" element={<AccountSettings />} />
          </Route>
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  try {
    const language = await screen.findByLabelText("Sprache für übersetzte Hinweise");
    expect(language).toHaveValue("de");
    expect(window.__nodvardDeck.locale).toBe("de");
    for (const locale of ["en", "de"]) {
      fireEvent.change(language, { target: { value: locale } });
      fireEvent.click(screen.getByRole("button", { name: "Profil speichern" }));
      await waitFor(() => {
        expect(me.locale).toBe(locale);
        expect(window.__nodvardDeck.locale).toBe(locale);
        expect(localeEvents).toHaveLastReturnedWith(locale);
      });
    }
  } finally {
    app.unmount();
    window.removeEventListener("nodvard-deck:locale", localeEvents);
    window.__nodvardDeck = previousShell;
    vi.unstubAllGlobals();
  }
});

describe("AppShell: Token vorab erneuern", () => {
  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  function renderShell(visibility: DocumentVisibilityState) {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.spyOn(document, "visibilityState", "get").mockImplementation(() => visibility);
    const refreshes: string[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input).replace(/^https?:\/\/[^/]+/, "");
      if (path === "/api/v1/auth/refresh") {
        refreshes.push(path);
        return new Response(JSON.stringify({ access_token: "neu", user: useAuthStore.getState().user }), { status: 200 });
      }
      return new Response(JSON.stringify(respond(path, init?.method ?? "GET") ?? {}), { status: 200 });
    }));
    useAuthStore.setState({
      accessToken: "alt",
      user: { id: "u1", username: "nico", display_name: "Nico", email: null, is_owner: true, locale: "de", permissions: ["*"] },
      status: "authenticated",
      mfaToken: null,
    });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <AppShell />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    return refreshes;
  }

  it("zurück in den sichtbaren Tab nach Ablauf: holt ein neues Token, bevor eine Erweiterung 401 bekommt", async () => {
    const refreshes = renderShell("visible");
    await screen.findByText("Nico");
    vi.setSystemTime(Date.now() + 20 * 60_000);
    document.dispatchEvent(new Event("visibilitychange"));
    await waitFor(() => expect(useAuthStore.getState().accessToken).toBe("neu"));
    expect(refreshes).toHaveLength(1);
  });

  it("die Höhe folgt dem sichtbaren Bereich, sonst verdeckt die Browserleiste am Handy das Seitenende", async () => {
    renderShell("visible");
    await screen.findByText("Nico");
    expect(document.querySelector(".h-screen")).toHaveClass("supports-[height:100dvh]:h-dvh");
  });

  it("zeigt die Suche bis 480 Pixel nur als beschriftetes Symbol", async () => {
    renderShell("visible");
    const search = await screen.findByRole("button", { name: "Suchen oder springen" });
    expect(search).toHaveClass("flex-none");
    expect(search.querySelector("span")).toHaveClass("hidden", "min-[481px]:block");
  });

  it("Hintergrund-Tab erneuert nicht (das Refresh-Token wird ohne Gnadenfrist rotiert)", async () => {
    const refreshes = renderShell("hidden");
    await screen.findByText("Nico");
    vi.setSystemTime(Date.now() + 20 * 60_000);
    document.dispatchEvent(new Event("visibilitychange"));
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(refreshes).toHaveLength(0);
    expect(useAuthStore.getState().accessToken).toBe("alt");
  });
});

describe("AppShell: Version und Änderungsprotokoll", () => {
  // Stand der Vorschau-Daten (preview/fixtures.ts): Version 0.4.0, ein unveröffentlichter Eintrag.
  const CURRENT_STAMP = "0.4.0|1";

  beforeEach(() => window.localStorage.clear());
  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  function renderShell(changelogStatus = 200, current?: string) {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input).replace(/^https?:\/\/[^/]+/, "");
      const route = path.split("?")[0];
      if (route === "/api/v1/app/changelog" && changelogStatus !== 200) {
        return new Response(JSON.stringify({ detail: "kaputt" }), { status: changelogStatus });
      }
      if (route === "/api/v1/app/changelog" && current) {
        return new Response(JSON.stringify({ ...respond(path, "GET") as object, current }), { status: 200 });
      }
      return new Response(JSON.stringify(respond(path, init?.method ?? "GET") ?? {}), { status: 200 });
    }));
    useAuthStore.setState({
      accessToken: "tok",
      user: { id: "u1", username: "nico", display_name: "Nico", email: null, is_owner: true, locale: "de", permissions: ["*"] },
      status: "authenticated",
      mfaToken: null,
    });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    return render(
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={["/"]}>
          <Routes>
            <Route element={<AppShell />}>
              <Route path="/" element={<p>Startseite</p>} />
              <Route path="/settings/about" element={<AboutSettings />} />
            </Route>
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );
  }

  it("zeigt unten in der Seitenleiste die Version als Link auf „Über Nodvard Deck“", async () => {
    renderShell();
    const link = await screen.findByRole("link", { name: "v0.4.0" });
    expect(link).toHaveAttribute("href", "/settings/about");
    expect(link).toHaveAttribute("title", "Über Nodvard Deck");
    // Die Seitenleiste wird auch im Handy-Menü verwendet.
    expect(link.closest("aside")).toHaveAttribute("id", "hauptmenue");
    fireEvent.click(link);
    expect(await screen.findByRole("heading", { name: "Über Nodvard Deck" })).toBeInTheDocument();
    expect(await screen.findByRole("heading", { name: "Diese Installation" })).toBeInTheDocument();
  });

  it("verweist in Dock auf „Über Nodvard Dock“", async () => {
    const previous = useEditionStore.getState();
    useEditionStore.setState({ edition: { ...DECK_EDITION, id: "dock", product_name: "Nodvard Dock" }, loaded: true });
    const view = renderShell();
    try {
      const link = await screen.findByRole("link", { name: "v0.4.0" });
      expect(link).toHaveAttribute("title", "Über Nodvard Dock");
      fireEvent.click(link);
      expect(await screen.findByRole("heading", { name: "Über Nodvard Dock" })).toBeInTheDocument();
    } finally {
      view.unmount();
      useEditionStore.setState(previous);
    }
  });

  it("beim ersten Besuch keine Neu-Markierung, der Stand wird still gemerkt", async () => {
    renderShell();
    await screen.findByRole("link", { name: "v0.4.0" });
    await waitFor(() => expect(window.localStorage.getItem(SEEN_KEY)).toBe(CURRENT_STAMP));
    expect(screen.queryByTestId("changelog-neu")).not.toBeInTheDocument();
  });

  it("übernimmt die Versionsnummer vom Server und hält den Link unter der Navigation", async () => {
    renderShell(200, "0.13.0");
    const link = await screen.findByRole("link", { name: "v0.13.0" });
    expect(link).toHaveAttribute("href", "/settings/about");
    const sidebar = link.closest("aside")!;
    expect(sidebar.lastElementChild).toContainElement(link);
    const nav = screen.getByRole("navigation", { name: "Hauptnavigation" });
    expect(nav.compareDocumentPosition(link) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    fireEvent.click(link);
    const installation = (await screen.findByRole("heading", { name: "Diese Installation" })).closest("section")!;
    expect(installation).toHaveTextContent("0.13.0");
  });

  it("neuer Stand: „Neu“ am Link, und die Seite „Über Nodvard Deck“ räumt es ab", async () => {
    window.localStorage.setItem(SEEN_KEY, "0.3.0|0");
    renderShell();
    const link = await screen.findByRole("link", { name: "v0.4.0 Neu" });
    expect(screen.getByTestId("changelog-neu")).toBeInTheDocument();

    fireEvent.click(link);
    await screen.findByRole("heading", { name: "Über Nodvard Deck" });
    await waitFor(() => expect(screen.queryByTestId("changelog-neu")).not.toBeInTheDocument());
    expect(window.localStorage.getItem(SEEN_KEY)).toBe(CURRENT_STAMP);
    expect(screen.getByRole("link", { name: "v0.4.0" })).toBeInTheDocument();
  });

  it("ohne Speicher: die Seitenleiste funktioniert, es gibt nur nie eine Markierung", async () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => { throw new Error("gesperrt"); });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new Error("gesperrt"); });
    renderShell();
    expect(await screen.findByRole("link", { name: "v0.4.0" })).toBeInTheDocument();
    expect(screen.queryByTestId("changelog-neu")).not.toBeInTheDocument();
  });

  it("Handy-Menü: klappt auch zu, wenn man den Eintrag der schon offenen Seite antippt", async () => {
    renderShell();
    const toggle = await screen.findByRole("button", { name: "Menü öffnen" });
    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");

    // Dieselbe Adresse (Seiten ändern ihren Reiter per replaceState am Router vorbei):
    // aus Router-Sicht ändern sich Pfad und Abfrage nicht, nur der Schlüssel der Navigation.
    fireEvent.click(screen.getByRole("link", { name: "Übersicht" }));
    await waitFor(() => expect(toggle).toHaveAttribute("aria-expanded", "false"));
  });

  it("zeigt ab 900 px wie die Erweiterungstabellen die feste Seitenleiste", async () => {
    renderShell();
    const toggle = await screen.findByRole("button", { name: "Menü öffnen" });
    const sidebar = document.getElementById("hauptmenue")!;
    expect(sidebar).toHaveClass("-translate-x-full", "min-[900px]:static", "min-[900px]:translate-x-0");
    expect(toggle).toHaveClass("min-[900px]:hidden");
    expect(screen.getByRole("button", { name: "Menü schließen" })).toHaveClass("min-[900px]:hidden");

    fireEvent.click(toggle);
    expect(sidebar).toHaveClass("translate-x-0");
    expect(screen.getByTestId("menu-backdrop")).toHaveClass("min-[900px]:hidden");
    fireEvent.click(screen.getByTestId("menu-backdrop"));
    expect(toggle).toHaveAttribute("aria-expanded", "false");
  });

  it("schlägt die Abfrage fehl, fehlt nur die Versionsnummer -- der Rest der Seitenleiste bleibt", async () => {
    renderShell(500);
    await screen.findByText("Nico");
    expect(screen.queryByRole("link", { name: /^v\d/ })).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Übersicht" })).toBeInTheDocument();
  });
});

describe("AppShell: Zeitzone des Dashboards", () => {
  beforeEach(() => {
    window.__nodvardDeck ??= {} as Window["__nodvardDeck"];
    setDeckTimezone(null);
  });
  afterEach(() => {
    setDeckTimezone(null);
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  function renderShell(meStatus = 200) {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input).replace(/^https?:\/\/[^/]+/, "");
      if (path === "/api/v1/me" && meStatus !== 200) return new Response(JSON.stringify({ detail: "kaputt" }), { status: meStatus });
      return new Response(JSON.stringify(respond(path, init?.method ?? "GET") ?? {}), { status: 200 });
    }));
    useAuthStore.setState({
      accessToken: "tok",
      // Kein `settings.write`: jeder Angemeldete bekommt die Zone aus GET /me.
      user: { id: "u1", username: "nico", display_name: "Nico", email: null, is_owner: false, locale: "de", permissions: ["hosts.read"] },
      status: "authenticated",
      mfaToken: null,
    });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    return render(
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={["/"]}>
          <Routes><Route element={<AppShell />}><Route path="/" element={<p>Startseite</p>} /></Route></Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );
  }

  it("lädt die Zone beim Start aus GET /me für die Zeitplan-Wähler", async () => {
    renderShell();
    await waitFor(() => expect(getDeckTimezone()).toBe("Europe/Berlin"));
  });

  it("ohne Antwort bleibt die Zone leer, die Wähler rechnen dann in der Zeit des Geräts", async () => {
    renderShell(500);
    await screen.findByText("Startseite");
    expect(getDeckTimezone()).toBeNull();
  });
});

describe("AppShell: Theme des Kontos", () => {
  afterEach(() => {
    applyTheme("simple");
    vi.unstubAllGlobals();
  });

  it("ein Rest vom vorigen Konto im Zwischenspeicher setzt kein Theme, erst die frische Antwort", async () => {
    let answer: (theme: string) => void = () => {};
    const fresh = new Promise<string>((resolve) => (answer = resolve));
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input).replace(/^https?:\/\/[^/]+/, "");
      if (path === "/api/v1/me/preferences") return new Response(JSON.stringify({ first_steps_dismissed: false, theme: await fresh }), { status: 200 });
      return new Response(JSON.stringify(respond(path, init?.method ?? "GET") ?? {}), { status: 200 });
    }));
    applyTheme("simple");
    useAuthStore.setState({
      accessToken: "tok",
      user: { id: "u2", username: "anna", display_name: "Anna", email: null, is_owner: false, locale: "de", permissions: ["hosts.read"] },
      status: "authenticated",
      mfaToken: null,
    });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    // Das vorige Konto im selben Tab hatte „Klassisch hell“.
    client.setQueryData(["me", "preferences"], { first_steps_dismissed: false, theme: "classic" });
    render(
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={["/"]}>
          <Routes><Route element={<AppShell />}><Route path="/" element={<p>Startseite</p>} /></Route></Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    await screen.findByText("Startseite");
    expect(document.documentElement.dataset.theme).toBe("simple");
    answer("pro");
    await waitFor(() => expect(document.documentElement.dataset.theme).toBe("pro"));
  });
});

describe("AppShell: Beispieldaten-Band", () => {
  afterEach(() => {
    previewState.demo = false;
    vi.unstubAllGlobals();
  });

  function renderShell() {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input).replace(/^https?:\/\/[^/]+/, "");
      return new Response(JSON.stringify(respond(path, init?.method ?? "GET") ?? {}), { status: 200 });
    }));
    useAuthStore.setState({
      accessToken: "tok",
      user: { id: "u1", username: "nico", display_name: "Nico", email: null, is_owner: true, locale: "de", permissions: ["*"] },
      status: "authenticated",
      mfaToken: null,
    });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <AppShell />
        </MemoryRouter>
      </QueryClientProvider>,
    );
  }

  it("zeigt über jeder Seite das Band, solange Beispieldaten da sind, und nimmt es nach dem Löschen weg", async () => {
    previewState.demo = true;
    renderShell();
    const banner = await screen.findByTestId("demo-banner");
    expect(banner.textContent).toContain("Du siehst Beispieldaten.");
    expect(banner.compareDocumentPosition(document.querySelector("main")!) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it("ohne Beispieldaten: kein Band", async () => {
    previewState.demo = false;
    renderShell();
    await waitFor(() => expect(screen.getByRole("navigation", { name: "Hauptnavigation" })).toBeInTheDocument());
    await new Promise((r) => setTimeout(r, 50));
    expect(screen.queryByTestId("demo-banner")).toBeNull();
  });

  it("fragt in Dock keine Beispieldaten ab", async () => {
    const previous = useEditionStore.getState();
    useEditionStore.setState({ edition: { ...DECK_EDITION, id: "dock", choose_modules: false }, loaded: true });
    try {
      previewState.demo = true;
      renderShell();
      await screen.findByRole("navigation", { name: "Hauptnavigation" });
      expect(vi.mocked(fetch).mock.calls.map(([url]) => String(url))).not.toContain("/api/v1/demo");
      expect(screen.queryByTestId("demo-banner")).toBeNull();
    } finally {
      useEditionStore.setState(previous);
    }
  });
});

describe("AppShell: Serverzustand live", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.mocked(useWsSubscription).mockClear();
  });

  it("lädt Server und Cockpit neu, wenn die Erreichbarkeitsprüfung einen Wechsel meldet", async () => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input).replace(/^https?:\/\/[^/]+/, "");
      return new Response(JSON.stringify(respond(path, init?.method ?? "GET") ?? {}), { status: 200 });
    }));
    useAuthStore.setState({
      accessToken: "tok",
      user: { id: "u1", username: "nico", display_name: "Nico", email: null, is_owner: true, locale: "de", permissions: ["*"] },
      status: "authenticated",
      mfaToken: null,
    });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    client.setQueryData(["hosts", "all"], []);
    client.setQueryData(["overview"], {});
    client.setQueryData(["pages"], []);
    render(
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <AppShell />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    await screen.findByText("Nico");
    const events = vi.mocked(useWsSubscription).mock.calls.filter(([channel]) => channel === "events").at(-1)![1];

    events({ name: "notification.created" });
    expect(client.getQueryState(["hosts", "all"])?.isInvalidated).toBe(false);

    events({ name: "host.status_changed", data: { host_id: "h1", status: "down" } });
    expect(client.getQueryState(["hosts", "all"])?.isInvalidated).toBe(true);
    expect(client.getQueryState(["overview"])?.isInvalidated).toBe(true);
  });
});

describe("AppShell: fester Platz für Vard", () => {
  afterEach(() => {
    useEditionStore.setState({ edition: DECK_EDITION, loaded: false });
    useAuthStore.setState({ user: null, status: "anonymous" });
    vi.unstubAllGlobals();
  });

  it("wartet auf die bestätigte Ausgabe und setzt Vard neben die Bedienelemente im Header", async () => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input);
      const body = path === "/api/v1/me/preferences"
        ? { first_steps_dismissed: false, vard_enabled: true }
        : respond(path, init?.method ?? "GET") ?? {};
      return new Response(JSON.stringify(body));
    }));
    useEditionStore.setState({ edition: DECK_EDITION, loaded: false });
    useAuthStore.setState({ accessToken: "a", status: "authenticated", user: {
      id: "vard", username: "anna", display_name: "Anna", email: null, locale: "de", permissions: [], is_owner: false,
    } });
    const client = new QueryClient();
    const view = render(<QueryClientProvider client={client}><MemoryRouter><AppShell /></MemoryRouter></QueryClientProvider>);
    try {
      await screen.findByText("Anna");
      await waitFor(() => expect(client.getQueryState(["me", "preferences"])?.status).toBe("success"));
      expect(document.querySelector('img[src*="/vard/"]')).toBeNull();
      act(() => useEditionStore.setState({ loaded: true }));
      const trigger = await screen.findByRole("button", { name: "Vard-Hilfe öffnen" });
      expect(trigger.closest("header")).toContainElement(screen.getByRole("button", { name: "Suchen oder springen" }));
      expect(trigger.closest("header")).toHaveClass("flex-none");
      expect(screen.queryByRole("dialog")).toBeNull();
      act(() => useEditionStore.setState({ edition: { ...DECK_EDITION, id: "dock" } }));
      expect(document.querySelector('img[src*="/vard/"]')).toBeNull();
      expect(screen.queryByRole("button", { name: "Vard-Hilfe öffnen" })).toBeNull();
    } finally {
      view.unmount();
      client.clear();
    }
  });
});
