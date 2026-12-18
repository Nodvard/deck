import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { GlobalDialogs } from "../../components/GlobalDialogs";
import { browserTimeZone, getDeckTimezone, setDeckTimezone } from "../../lib/deckTimezone";
import { mobileBrowserEnabled, settingsTabBarLayout } from "../../test/mobileLayout";
import { useAuthStore } from "../../state/auth";
import { useBrandingStore } from "../../state/branding";
import { DECK_EDITION, useEditionStore } from "../../state/edition";
import { AccountSettings } from "./AccountSettings";
import { AppearanceSettings } from "./AppearanceSettings";
import { AuditSettings, parseLocaleDate, targetText } from "./AuditSettings";
import { AutomationSettings } from "./AutomationSettings";
import { ExtensionConfigPage } from "./ExtensionConfigPage";
import { ExtensionsSettings } from "./ExtensionsSettings";
import { SettingsLayout } from "./SettingsLayout";
import { SystemSettings } from "./SystemSettings";
import { filterTimezones, timezoneOptions } from "./TimezonePicker";

const BRANDING = {
  product_name: "Alt-Name", short_name: "Alt", logo_url: null as string | null, favicon_url: null,
  login_subtitle: null, support_url: null,
  colors: { accent: "#0ea5e9", accent_strong: "#0369a1", background: "#0b1220", surface: "#111a2b", text: "#e6ebf5" },
};

type Handler = (method: string, body: unknown) => unknown;

/** Mein Konto: nach „Einrichten“ will der Server das aktuelle Passwort. */
async function enterSetupPassword(password = "geheim123") {
  fireEvent.change(await screen.findByLabelText(/^Passwort zur Bestätigung/), { target: { value: password } });
  fireEvent.click(screen.getByRole("button", { name: "Weiter" }));
}

function mockApi(routes: Record<string, Handler>) {
  const calls: { method: string; path: string; body: unknown }[] = [];
  const fn = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input.toString();
    const path = url.replace(/^\/api\/v1/, "").split("?")[0];
    const method = init?.method ?? "GET";
    const body = typeof init?.body === "string" ? JSON.parse(init.body) : init?.body;
    calls.push({ method, path, body });
    const handler = routes[`${method} ${path}`];
    if (!handler) throw new Error(`Unerwarteter Fetch: ${method} ${path}`);
    const result = handler(method, body);
    if (result instanceof Response) return result;
    return result === undefined ? new Response(null, { status: 204 }) : new Response(JSON.stringify(result), { status: 200 });
  });
  vi.stubGlobal("fetch", fn);
  return calls;
}

function setUser(permissions: string[], isOwner = false) {
  useAuthStore.setState({
    accessToken: "tok", status: "authenticated", mfaToken: null,
    user: { id: "u1", username: "nico", display_name: "Nico", email: null, is_owner: isOwner, locale: "de", permissions },
  });
}

beforeEach(() => {
  setUser(["*"]);
  useBrandingStore.setState({ branding: structuredClone(BRANDING), loaded: true });
});

describe("Einstellungen", () => {
  it("zeigt Nutzungsdaten ausschließlich dem Inhaber", () => {
    setUser(["*"], true);
    const view = render(
      <MemoryRouter initialEntries={["/settings/account"]}>
        <Routes><Route path="/settings/*" element={<SettingsLayout />} /></Routes>
      </MemoryRouter>,
    );
    expect(screen.getByRole("link", { name: /Nutzungsdaten/ })).toHaveAttribute("href", "/settings/telemetry");
    view.unmount();
    setUser(["*"], false);
    render(
      <MemoryRouter initialEntries={["/settings/account"]}>
        <Routes><Route path="/settings/*" element={<SettingsLayout />} /></Routes>
      </MemoryRouter>,
    );
    expect(screen.queryByRole("link", { name: /Nutzungsdaten/ })).not.toBeInTheDocument();
  });
  it("zeigt nur die Bereiche, für die Rechte vorhanden sind", () => {
    setUser(["audit.read"]);
    render(
      <MemoryRouter initialEntries={["/settings/account"]}>
        <Routes><Route path="/settings/*" element={<SettingsLayout />} /></Routes>
      </MemoryRouter>,
    );
    const nav = within(screen.getByRole("navigation", { name: "Einstellungen" }));
    expect(nav.getByText("Mein Konto")).toBeInTheDocument();
    expect(nav.getByText("Protokoll")).toBeInTheDocument();
    expect(nav.queryByText("Benutzer")).not.toBeInTheDocument();
    expect(nav.getByText("Darstellung")).toBeInTheDocument();
    expect(nav.queryByText("System")).not.toBeInTheDocument();
  });

  it("zeigt den Bereich „System“ mit der Berechtigung für die Einstellungen", () => {
    setUser(["settings.write"]);
    render(
      <MemoryRouter initialEntries={["/settings/account"]}>
        <Routes><Route path="/settings/*" element={<SettingsLayout />} /></Routes>
      </MemoryRouter>,
    );
    const nav = within(screen.getByRole("navigation", { name: "Einstellungen" }));
    expect(nav.getByRole("link", { name: /System/ })).toHaveAttribute("href", "/settings/system");
  });

  it("„Server & Zugänge“ gibt es nur mit dem Recht hosts.write", () => {
    setUser(["hosts.read", "audit.read"]);
    render(
      <MemoryRouter initialEntries={["/settings/account"]}>
        <Routes><Route path="/settings/*" element={<SettingsLayout />} /></Routes>
      </MemoryRouter>,
    );
    const nav = within(screen.getByRole("navigation", { name: "Einstellungen" }));
    expect(nav.queryByText("Server & Zugänge")).not.toBeInTheDocument();
  });

  it("„Server & Zugänge“ steht mit hosts.write in der Navigation, nach „Benutzer“", () => {
    setUser(["hosts.write", "users.read"]);
    render(
      <MemoryRouter initialEntries={["/settings/account"]}>
        <Routes><Route path="/settings/*" element={<SettingsLayout />} /></Routes>
      </MemoryRouter>,
    );
    const nav = within(screen.getByRole("navigation", { name: "Einstellungen" }));
    const link = nav.getByText("Server & Zugänge").closest("a");
    expect(link).toHaveAttribute("href", "/settings/hosts");
    const labels = nav.getAllByRole("link").map((a) => a.textContent ?? "");
    expect(labels.findIndex((t) => t.startsWith("Server & Zugänge"))).toBe(labels.findIndex((t) => t.startsWith("Benutzer")) + 1);
  });

  it("am Handy zeigt ein Pfeil, dass die Leiste weitergeht, auch nach der Weiterleitung von /settings", () => {
    render(
      <MemoryRouter initialEntries={["/settings"]}>
        <Routes><Route path="/settings/*" element={<SettingsLayout />} /></Routes>
      </MemoryRouter>,
    );
    const list = screen.getByRole("navigation", { name: "Einstellungen" }).querySelector("ul")!;
    Object.defineProperty(list, "scrollWidth", { configurable: true, value: 1200 });
    Object.defineProperty(list, "clientWidth", { configurable: true, value: 360 });
    fireEvent.scroll(list);
    expect(screen.getByRole("button", { name: "Nach rechts blättern" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Nach links blättern" })).not.toBeInTheDocument();
  });

  it("blendet den Reiterpfeil aus, sobald die Reiter bei größerer Breite Platz haben", () => {
    render(
      <MemoryRouter initialEntries={["/settings/account"]}>
        <Routes><Route path="/settings/*" element={<SettingsLayout />} /></Routes>
      </MemoryRouter>,
    );
    const nav = screen.getByRole("navigation", { name: "Einstellungen" });
    const list = nav.querySelector("ul")!;
    const row = list.parentElement!;
    const contentWidth = 680;
    let availableWidth = 660;
    Object.defineProperty(row, "clientWidth", { get: () => availableWidth });
    Object.defineProperty(list, "clientWidth", {
      get: () => availableWidth - 36 * row.querySelectorAll("button").length,
    });
    Object.defineProperty(list, "scrollWidth", {
      get: () => Math.max(contentWidth, list.clientWidth),
    });

    fireEvent(window, new Event("resize"));
    expect(screen.getByRole("button", { name: "Nach rechts blättern" })).toBeInTheDocument();
    availableWidth = 690;
    fireEvent(window, new Event("resize"));
    expect(screen.queryByRole("button", { name: "Nach rechts blättern" })).not.toBeInTheDocument();
    expect(list.clientWidth).toBe(list.scrollWidth);
    availableWidth = 660;
    fireEvent(window, new Event("resize"));
    expect(screen.getByRole("button", { name: "Nach rechts blättern" })).toBeInTheDocument();
  });

  it("Reiterpfeile liegen als undurchsichtige Schaltflächen außerhalb des Scrollbereichs", () => {
    setUser(["*"], true);
    render(
      <MemoryRouter initialEntries={["/settings/account"]}>
        <Routes><Route path="/settings/*" element={<SettingsLayout />} /></Routes>
      </MemoryRouter>,
    );
    const nav = screen.getByRole("navigation", { name: "Einstellungen" });
    const list = nav.querySelector("ul")!;
    Object.defineProperty(list, "scrollWidth", { configurable: true, value: 1200 });
    Object.defineProperty(list, "clientWidth", { configurable: true, value: 360 });
    list.scrollLeft = 200;
    fireEvent.scroll(list);

    const leftBtn = screen.getByRole("button", { name: "Nach links blättern" });
    const rightBtn = screen.getByRole("button", { name: "Nach rechts blättern" });
    const row = list.parentElement!;
    expect(row.className).toContain("flex");
    expect(list.className).toContain("min-w-0");
    expect(list.className).toContain("flex-1");
    expect(Array.from(row.children)).toEqual([leftBtn, list, rightBtn]);
    for (const button of [leftBtn, rightBtn]) {
      expect(button.className).not.toContain("absolute");
      expect(button.className).toContain("flex-none");
      expect(button.className).toContain("bg-[var(--color-surface)]");
      expect(button.className).toContain("lg:hidden");
    }
  });

  it.skipIf(!mobileBrowserEnabled).each([960, 1440])("960 px und 1440 px: Einstellungs-Reiterleiste bei %i px ohne überdeckten Text", async (width) => {
    setUser(["*"], true);
    const { container } = render(
      <MemoryRouter initialEntries={["/settings/account"]}>
        <Routes><Route path="/settings/*" element={<SettingsLayout />} /></Routes>
      </MemoryRouter>,
    );
    const list = screen.getByRole("navigation", { name: "Einstellungen" }).querySelector("ul")!;
    Object.defineProperty(list, "scrollWidth", { configurable: true, value: 1200 });
    Object.defineProperty(list, "clientWidth", { configurable: true, value: 360 });
    list.scrollLeft = 200;
    fireEvent.scroll(list);
    await settingsTabBarLayout(container, width);
  }, 30000);

  it("Mein Konto: Profil speichern und Passwort mit Prüfung ändern", async () => {
    const me = { id: "u1", username: "nico", display_name: "Nico", email: null, is_owner: false, locale: "de", permissions: ["*"], totp_enabled: false };
    const calls = mockApi({
      "GET /me": () => me,
      "PATCH /me": (_m, body) => ({ ...me, ...(body as object) }),
      "POST /me/password": () => undefined,
    });
    render(<AccountSettings />);
    fireEvent.change(await screen.findByDisplayValue("Nico"), { target: { value: "Nico B." } });
    fireEvent.click(screen.getByRole("button", { name: "Profil speichern" }));
    await screen.findByText("Profil gespeichert.");
    expect(calls.find((c) => c.method === "PATCH")?.body).toMatchObject({ display_name: "Nico B." });
    expect(useAuthStore.getState().user?.display_name).toBe("Nico B.");

    fireEvent.change(screen.getByLabelText("Aktuelles Passwort"), { target: { value: "alt-passwort" } });
    fireEvent.change(screen.getByLabelText("Neues Passwort"), { target: { value: "neues-passwort" } });
    fireEvent.change(screen.getByLabelText("Neues Passwort wiederholen"), { target: { value: "vertippt" } });
    fireEvent.click(screen.getByRole("button", { name: "Passwort ändern" }));
    await screen.findByText("Die beiden neuen Passwörter stimmen nicht überein.");
    expect(calls.some((c) => c.path === "/me/password")).toBe(false);

    fireEvent.change(screen.getByLabelText("Neues Passwort wiederholen"), { target: { value: "neues-passwort" } });
    fireEvent.click(screen.getByRole("button", { name: "Passwort ändern" }));
    await screen.findByText("Passwort geändert.");
    expect(calls.find((c) => c.path === "/me/password")?.body).toEqual({ current_password: "alt-passwort", new_password: "neues-passwort" });
  });

  /** Mein Konto; `POST /me/password` antwortet der Reihe nach mit `answers` (danach 204). */
  function mockPasswordChange(totpEnabled: boolean, answers: Response[] = []) {
    const calls = mockApi({
      "GET /me": () => ({ id: "u1", username: "nico", display_name: "", email: null, is_owner: false, locale: "de", permissions: [], totp_enabled: totpEnabled, recovery_codes_remaining: 4 }),
    });
    const base = globalThis.fetch as unknown as (input: RequestInfo | URL, init?: RequestInit) => Promise<Response>;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith("/me/password") && init?.method === "POST") {
        calls.push({ method: "POST", path: "/me/password", body: JSON.parse(init.body as string) });
        return answers.shift() ?? new Response(null, { status: 204 });
      }
      return base(input, init);
    }));
    return calls;
  }

  const CODE_LABEL = /^Code aus der App oder Wiederherstellungs-Code/;

  function fillPasswords(current = "alt-passwort") {
    fireEvent.change(screen.getByLabelText("Aktuelles Passwort"), { target: { value: current } });
    fireEvent.change(screen.getByLabelText("Neues Passwort"), { target: { value: "neues-passwort" } });
    fireEvent.change(screen.getByLabelText("Neues Passwort wiederholen"), { target: { value: "neues-passwort" } });
  }

  it("Mein Konto: Passwort ändern zeigt das Code-Feld nur mit Zwei-Faktor und schickt den Code mit", async () => {
    const calls = mockPasswordChange(true);
    render(<AccountSettings />);
    const code = await screen.findByLabelText(CODE_LABEL);
    expect(screen.getByText(/zum Beispiel Google Authenticator, Microsoft Authenticator oder Aegis/)).toBeInTheDocument();
    expect(screen.getByText(/Hast du das Handy nicht zur Hand, nimm einen Wiederherstellungs-Code; er ist danach verbraucht\./)).toBeInTheDocument();
    const button = screen.getByRole("button", { name: "Passwort ändern" });
    fillPasswords();
    // Ohne Code geht es nicht los: Der Server würde ohnehin 403 sagen.
    expect(button).toBeDisabled();
    fireEvent.change(code, { target: { value: " 123 456 " } });
    expect(button).toBeEnabled();
    fireEvent.click(button);
    await screen.findByText("Passwort geändert.");
    expect(calls.find((c) => c.path === "/me/password")?.body).toEqual({
      current_password: "alt-passwort", new_password: "neues-passwort", totp_code: "123 456",
    });
    // Nichts bleibt stehen: weder die Passwörter noch der (jetzt verbrauchte) Code.
    expect(screen.getByLabelText("Aktuelles Passwort")).toHaveValue("");
    expect(screen.getByLabelText(CODE_LABEL)).toHaveValue("");
    // Mit einem Wiederherstellungs-Code ist einer weniger übrig: Das Konto wird neu geladen.
    await waitFor(() => expect(calls.filter((c) => c.method === "GET" && c.path === "/me")).toHaveLength(2));
  });

  it("Mein Konto: Passwort ändern ohne Zwei-Faktor hat kein Code-Feld und schickt keinen Code", async () => {
    const calls = mockPasswordChange(false);
    render(<AccountSettings />);
    await screen.findByLabelText("Aktuelles Passwort");
    expect(screen.queryByLabelText(CODE_LABEL)).not.toBeInTheDocument();
    expect(screen.queryByText(/Google Authenticator/)).not.toBeInTheDocument();
    fillPasswords();
    fireEvent.click(screen.getByRole("button", { name: "Passwort ändern" }));
    await screen.findByText("Passwort geändert.");
    expect(calls.find((c) => c.path === "/me/password")?.body).toEqual({ current_password: "alt-passwort", new_password: "neues-passwort" });
  });

  it("Mein Konto: Passwort ändern zeigt falsches Passwort, falschen Code und Sperre verständlich an", async () => {
    const calls = mockPasswordChange(true, [
      json(400, { detail: "Das aktuelle Passwort stimmt nicht." }),
      json(400, { detail: "Der Zwei-Faktor-Code stimmt nicht.", code: "totp_wrong" }),
      json(400, { detail: "Dieser Code wurde schon benutzt. Warte, bis die App einen neuen Code anzeigt.", code: "totp_used" }),
      json(429, { detail: LOCKED_WITH_HINT }, { "Retry-After": "900" }),
    ]);
    render(<AccountSettings />);
    const code = await screen.findByLabelText(CODE_LABEL);
    const button = screen.getByRole("button", { name: "Passwort ändern" });
    fillPasswords("falsch");
    fireEvent.change(code, { target: { value: "abcde-fghjk" } });
    fireEvent.click(button);
    await screen.findByText("Das aktuelle Passwort stimmt nicht.");
    // Falsches Passwort: Den Code hat der Server gar nicht geprüft, er bleibt stehen (ein Wiederherstellungs-Code
    // wäre sonst verloren, wenn er abgetippt war).
    expect(screen.getByLabelText(CODE_LABEL)).toHaveValue("abcde-fghjk");
    expect(screen.getByLabelText("Aktuelles Passwort")).toHaveValue("falsch");

    fireEvent.change(screen.getByLabelText("Aktuelles Passwort"), { target: { value: "richtig" } });
    fireEvent.change(screen.getByLabelText(CODE_LABEL), { target: { value: "000000" } });
    fireEvent.click(button);
    await screen.findByText("Der Zwei-Faktor-Code stimmt nicht.");
    // Der Code wurde abgelehnt: Das Feld ist leer, die Passwörter bleiben stehen.
    expect(screen.getByLabelText(CODE_LABEL)).toHaveValue("");
    expect(screen.getByLabelText("Aktuelles Passwort")).toHaveValue("richtig");
    expect(screen.getByLabelText("Neues Passwort")).toHaveValue("neues-passwort");
    expect(button).toBeDisabled();

    fireEvent.change(screen.getByLabelText(CODE_LABEL), { target: { value: "123456" } });
    fireEvent.click(button);
    await screen.findByText("Dieser Code wurde schon benutzt. Warte, bis die App einen neuen Code anzeigt.");
    expect(screen.getByLabelText(CODE_LABEL)).toHaveValue("");

    fireEvent.change(screen.getByLabelText(CODE_LABEL), { target: { value: "654321" } });
    fireEvent.click(button);
    // Gesperrt sind nur Codes aus der App: Die Meldung sagt, dass ein Wiederherstellungs-Code weiter geht.
    await screen.findByText(LOCKED_WITH_HINT);
    expect(screen.getByLabelText(CODE_LABEL)).toHaveValue("654321");
    expect(calls.filter((c) => c.path === "/me/password")).toHaveLength(4);
  });

  it("Mein Konto: Passwort ändern fragt nach dem Code, wenn Zwei-Faktor erst anderswo eingeschaltet wurde", async () => {
    // `GET /me` sagt „aus“, der Server verlangt trotzdem einen Code (403 `totp_missing`): Das Feld erscheint.
    const calls = mockPasswordChange(false, [
      json(403, { detail: "Zum Ändern des Passworts brauchst du jetzt deinen Zwei-Faktor-Code. Nutzt du die Handy-App und siehst kein Feld dafür, aktualisiere zuerst die App.", code: "totp_missing" }),
    ]);
    render(<AccountSettings />);
    await screen.findByLabelText("Aktuelles Passwort");
    expect(screen.queryByLabelText(CODE_LABEL)).not.toBeInTheDocument();
    fillPasswords();
    fireEvent.click(screen.getByRole("button", { name: "Passwort ändern" }));
    const code = await screen.findByLabelText(CODE_LABEL);
    // Im Browser ist der Hinweis auf die App-Aktualisierung fehl am Platz: Hier zeigt die Seite das Feld selbst.
    expect(screen.getByText("Zum Ändern des Passworts brauchst du deinen Zwei-Faktor-Code. Trag ihn im Feld darunter ein.")).toBeInTheDocument();
    expect(screen.queryByText(/aktualisiere zuerst die App/)).not.toBeInTheDocument();
    expect(screen.getByLabelText("Aktuelles Passwort")).toHaveValue("alt-passwort");
    fireEvent.change(code, { target: { value: "123456" } });
    fireEvent.click(screen.getByRole("button", { name: "Passwort ändern" }));
    await screen.findByText("Passwort geändert.");
    expect(calls.filter((c) => c.path === "/me/password").map((c) => c.body)).toEqual([
      { current_password: "alt-passwort", new_password: "neues-passwort" },
      { current_password: "alt-passwort", new_password: "neues-passwort", totp_code: "123456" },
    ]);
  });

  it("Mein Konto: ausgeblendete Erste Schritte lassen sich wieder anzeigen", async () => {
    const me = { id: "u1", username: "nico", display_name: "Nico", email: null, is_owner: false, locale: "de", permissions: ["*"], totp_enabled: false };
    const calls = mockApi({
      "GET /me": () => me,
      "GET /me/preferences": () => ({ first_steps_dismissed: true }),
      "PATCH /me/preferences": (_m, body) => body,
    });
    render(<AccountSettings />);
    fireEvent.click(await screen.findByRole("button", { name: "Wieder anzeigen" }));
    await waitFor(() => expect(screen.queryByRole("button", { name: "Wieder anzeigen" })).not.toBeInTheDocument());
    expect(calls.find((c) => c.method === "PATCH" && c.path === "/me/preferences")?.body).toEqual({ first_steps_dismissed: false });
  });

  it("Mein Konto: ohne ausgeblendete Erste Schritte keine Karte dazu", async () => {
    const me = { id: "u1", username: "nico", display_name: "Nico", email: null, is_owner: false, locale: "de", permissions: ["*"], totp_enabled: false };
    mockApi({ "GET /me": () => me, "GET /me/preferences": () => ({ first_steps_dismissed: false }) });
    render(<AccountSettings />);
    await screen.findByDisplayValue("Nico");
    expect(screen.queryByText("Wieder anzeigen")).not.toBeInTheDocument();
  });

  it("Mein Konto: Zwei-Faktor einrichten zeigt den Schlüssel und bestätigt den Code", async () => {
    let enabled = false;
    const calls = mockApi({
      "GET /me": () => ({ id: "u1", username: "nico", display_name: "", email: null, is_owner: false, locale: "de", permissions: [], totp_enabled: enabled }),
      "POST /me/totp/setup": () => ({ secret: "ABCDEFGHIJKLMNOP", otpauth_uri: "otpauth://totp/x?secret=ABCDEFGHIJKLMNOP" }),
      "POST /me/totp/confirm": () => { enabled = true; return undefined; },
    });
    render(<AccountSettings />);
    fireEvent.click(await screen.findByRole("button", { name: "Einrichten" }));
    await screen.findByTestId("totp-password");
    expect(screen.queryByRole("button", { name: "Später einrichten" })).not.toBeInTheDocument();
    await enterSetupPassword();
    expect(await screen.findByTestId("totp-secret")).toHaveTextContent("ABCD EFGH IJKL MNOP");
    // Der QR-Code kommt aus dem otpauth-Link des Servers und wird im Browser gezeichnet.
    const qr = screen.getByRole("img", { name: "QR-Code für die Authenticator-App" });
    expect(qr.tagName.toLowerCase()).toBe("svg");
    expect(qr.querySelector("path")?.getAttribute("d")?.length ?? 0).toBeGreaterThan(200);
    expect(screen.getByRole("link", { name: /in der App öffnen/ })).toHaveAttribute("href", "otpauth://totp/x?secret=ABCDEFGHIJKLMNOP");
    // „Später einrichten“ gibt es nur im Assistenten, hier reicht „Abbrechen“.
    expect(screen.queryByRole("button", { name: "Später einrichten" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Abbrechen" })).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Bestätigungscode"), { target: { value: "123 456" } });
    fireEvent.click(screen.getByRole("button", { name: "Bestätigen" }));
    await screen.findByText("Zwei-Faktor-Anmeldung ist aktiv.");
    expect(calls.find((c) => c.path === "/me/totp/confirm")?.body).toEqual({ code: "123456" });
    expect(calls.find((c) => c.path === "/me/totp/setup")?.body).toEqual({ current_password: "geheim123" });
    await screen.findByText("Aktiv");
  });

  it("Mein Konto: Zwei-Faktor einrichten fragt zuerst das Passwort und zeigt dessen Fehler", async () => {
    let attempt = 0;
    const calls = mockApi({
      "GET /me": () => ({ id: "u1", username: "nico", display_name: "", email: null, is_owner: false, locale: "de", permissions: [], totp_enabled: false }),
    });
    const base = globalThis.fetch as unknown as (input: RequestInfo | URL, init?: RequestInit) => Promise<Response>;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith("/me/totp/setup") && init?.method === "POST") {
        calls.push({ method: "POST", path: "/me/totp/setup", body: JSON.parse(init.body as string) });
        attempt += 1;
        if (attempt === 1) return new Response(JSON.stringify({ detail: "Das aktuelle Passwort stimmt nicht." }), { status: 400 });
        return new Response(JSON.stringify({ secret: "ABCDEFGHIJKLMNOP", otpauth_uri: "otpauth://totp/x?secret=ABCDEFGHIJKLMNOP" }), { status: 200 });
      }
      return base(input, init);
    }));
    render(<AccountSettings />);
    fireEvent.click(await screen.findByRole("button", { name: "Einrichten" }));
    // Erst die Passwortabfrage, noch kein Aufruf an den Server.
    const next = screen.getByRole("button", { name: "Weiter" });
    expect(next).toBeDisabled();
    expect(calls.some((c) => c.path === "/me/totp/setup")).toBe(false);
    fireEvent.change(screen.getByLabelText(/^Passwort zur Bestätigung/), { target: { value: "falsch" } });
    fireEvent.click(next);
    expect(await screen.findByText("Das aktuelle Passwort stimmt nicht.")).toBeInTheDocument();
    expect(screen.queryByTestId("totp-secret")).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText(/^Passwort zur Bestätigung/), { target: { value: "richtig" } });
    fireEvent.click(screen.getByRole("button", { name: "Weiter" }));
    expect(await screen.findByTestId("totp-secret")).toBeInTheDocument();
    expect(calls.filter((c) => c.path === "/me/totp/setup").map((c) => c.body)).toEqual([
      { current_password: "falsch" },
      { current_password: "richtig" },
    ]);
  });

  it("Mein Konto: Wiederherstellungs-Codes werden einmal gezeigt und lassen sich mit Passwort und Code neu erzeugen", async () => {
    let enabled = false;
    let remaining = 0;
    const calls = mockApi({
      "GET /me": () => ({ id: "u1", username: "nico", display_name: "", email: null, is_owner: false, locale: "de", permissions: [], totp_enabled: enabled, recovery_codes_remaining: remaining }),
      "POST /me/totp/setup": () => ({ secret: "ABCDEFGHIJKLMNOP", otpauth_uri: "otpauth://totp/x?secret=ABCDEFGHIJKLMNOP" }),
      "POST /me/totp/confirm": () => { enabled = true; remaining = 10; return { recovery_codes: ["AAAAA-BBBBB", "CCCCC-DDDDD"] }; },
      "POST /me/recovery-codes": () => { remaining = 10; return { recovery_codes: ["EEEEE-FFFFF", "GGGGG-HHHHH"] }; },
    });
    render(<AccountSettings />);
    fireEvent.click(await screen.findByRole("button", { name: "Einrichten" }));
    await enterSetupPassword();
    await screen.findByTestId("totp-secret");
    fireEvent.change(screen.getByLabelText("Bestätigungscode"), { target: { value: "123456" } });
    fireEvent.click(screen.getByRole("button", { name: "Bestätigen" }));

    const panel = await screen.findByTestId("recovery-codes");
    expect(panel).toHaveTextContent("AAAAA-BBBBB");
    expect(panel).toHaveTextContent("CCCCC-DDDDD");
    fireEvent.click(screen.getByRole("button", { name: "Ich habe die Codes gesichert" }));
    await waitFor(() => expect(screen.queryByTestId("recovery-codes")).not.toBeInTheDocument());
    expect(await screen.findByText(/Noch 10 von 10 Codes übrig/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Neue Wiederherstellungs-Codes erzeugen" }));
    const renew = within(screen.getByTestId("renew-codes"));
    const generate = renew.getByRole("button", { name: "Erzeugen" });
    expect(generate).toBeDisabled();
    fireEvent.change(renew.getByLabelText(/^Passwort zur Bestätigung/), { target: { value: "geheim123" } });
    expect(generate).toBeDisabled();
    fireEvent.change(renew.getByLabelText(/^Code aus der App oder Wiederherstellungs-Code/), { target: { value: "AAAAA-BBBBB " } });
    fireEvent.click(generate);
    expect(await screen.findByTestId("recovery-codes")).toHaveTextContent("EEEEE-FFFFF");
    expect(calls.find((c) => c.path === "/me/recovery-codes")?.body).toEqual({ current_password: "geheim123", totp_code: "AAAAA-BBBBB" });
  });

  it("Mein Konto: neue Wiederherstellungs-Codes zeigen einen falschen Code an und lassen einen neuen eintippen", async () => {
    mockApi({
      "GET /me": () => ({ id: "u1", username: "nico", display_name: "", email: null, is_owner: false, locale: "de", permissions: [], totp_enabled: true, recovery_codes_remaining: 2 }),
    });
    const answers = [
      { detail: "Das aktuelle Passwort stimmt nicht." },
      { detail: "Dieser Code wurde schon benutzt. Warte, bis die App einen neuen Code anzeigt.", code: "totp_used" },
    ];
    const base = globalThis.fetch as unknown as (input: RequestInfo | URL, init?: RequestInit) => Promise<Response>;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith("/me/recovery-codes")) {
        return new Response(JSON.stringify(answers.shift()), { status: 400 });
      }
      return base(input, init);
    }));
    render(<AccountSettings />);
    fireEvent.click(await screen.findByRole("button", { name: "Neue Wiederherstellungs-Codes erzeugen" }));
    const renew = within(screen.getByTestId("renew-codes"));
    const codeField = () => renew.getByLabelText(/^Code aus der App oder Wiederherstellungs-Code/);
    fireEvent.change(renew.getByLabelText(/^Passwort zur Bestätigung/), { target: { value: "falsch" } });
    fireEvent.change(codeField(), { target: { value: "ABCDE-FGHJK" } });
    fireEvent.click(renew.getByRole("button", { name: "Erzeugen" }));
    await screen.findByText("Das aktuelle Passwort stimmt nicht.");
    // Falsches Passwort: Den Code hat der Server gar nicht geprüft, er bleibt stehen.
    expect(codeField()).toHaveValue("ABCDE-FGHJK");

    fireEvent.change(renew.getByLabelText(/^Passwort zur Bestätigung/), { target: { value: "geheim123" } });
    fireEvent.change(codeField(), { target: { value: "123456" } });
    fireEvent.click(renew.getByRole("button", { name: "Erzeugen" }));
    await screen.findByText("Dieser Code wurde schon benutzt. Warte, bis die App einen neuen Code anzeigt.");
    expect(codeField()).toHaveValue("");
    expect(renew.getByLabelText(/^Passwort zur Bestätigung/)).toHaveValue("geheim123");
    expect(renew.getByRole("button", { name: "Erzeugen" })).toBeDisabled();
    expect(screen.queryByTestId("recovery-codes")).not.toBeInTheDocument();
  });

  /** Mein Konto mit eingeschalteter Zwei-Faktor-Anmeldung; `DELETE /me/totp` antwortet der Reihe nach mit `answers`. */
  function mockDisable(answers: Response[]) {
    let enabled = true;
    const calls = mockApi({
      "GET /me": () => ({ id: "u1", username: "nico", display_name: "", email: null, is_owner: false, locale: "de", permissions: [], totp_enabled: enabled, recovery_codes_remaining: 4 }),
    });
    const base = globalThis.fetch as unknown as (input: RequestInfo | URL, init?: RequestInit) => Promise<Response>;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith("/me/totp") && init?.method === "DELETE") {
        calls.push({ method: "DELETE", path: "/me/totp", body: JSON.parse(init.body as string) });
        const answer = answers.shift() ?? new Response(null, { status: 204 });
        if (answer.status === 204) enabled = false;
        return answer;
      }
      return base(input, init);
    }));
    return calls;
  }

  const json = (status: number, body: unknown, headers?: Record<string, string>) =>
    new Response(JSON.stringify(body), { status, headers });

  const LOCKED_WITH_HINT =
    "Zu viele Fehlversuche. Bitte in 15 Minuten erneut versuchen. Mit einem noch unbenutzten Wiederherstellungs-Code geht es auch jetzt.";

  async function openDisable() {
    render(<AccountSettings />);
    fireEvent.click(await screen.findByRole("button", { name: "Abschalten" }));
    return within(screen.getByTestId("disable-2fa"));
  }

  it("Mein Konto: Zwei-Faktor abschalten verlangt Passwort und Code und zeigt die Fehler", async () => {
    const calls = mockDisable([
      json(400, { detail: "Das aktuelle Passwort stimmt nicht." }),
      json(400, { detail: "Der Zwei-Faktor-Code stimmt nicht.", code: "totp_wrong" }),
    ]);
    const box = await openDisable();
    const confirm = box.getByRole("button", { name: "Abschalten" });
    expect(confirm).toBeDisabled();
    fireEvent.change(box.getByLabelText(/^Passwort zum Abschalten/), { target: { value: "falsch" } });
    expect(confirm).toBeDisabled();
    fireEvent.change(box.getByLabelText(/^Code aus der App oder Wiederherstellungs-Code/), { target: { value: " 123 456 " } });
    fireEvent.click(confirm);
    await screen.findByText("Das aktuelle Passwort stimmt nicht.");
    // Falsches Passwort: Den Code hat der Server gar nicht geprüft, beide Eingaben bleiben stehen.
    expect(box.getByLabelText(/^Code aus der App oder Wiederherstellungs-Code/)).toHaveValue(" 123 456 ");
    expect(box.getByLabelText(/^Passwort zum Abschalten/)).toHaveValue("falsch");

    fireEvent.change(box.getByLabelText(/^Passwort zum Abschalten/), { target: { value: "richtig" } });
    fireEvent.change(box.getByLabelText(/^Code aus der App oder Wiederherstellungs-Code/), { target: { value: "000000" } });
    fireEvent.click(confirm);
    await screen.findByText("Der Zwei-Faktor-Code stimmt nicht.");
    // Der Code wurde abgelehnt: Das Code-Feld ist leer (ein App-Code gilt nur kurz), das Passwort bleibt stehen.
    expect(box.getByLabelText(/^Code aus der App oder Wiederherstellungs-Code/)).toHaveValue("");
    expect(box.getByLabelText(/^Passwort zum Abschalten/)).toHaveValue("richtig");
    expect(confirm).toBeDisabled();

    fireEvent.change(box.getByLabelText(/^Code aus der App oder Wiederherstellungs-Code/), { target: { value: "654321" } });
    fireEvent.click(confirm);
    await screen.findByText("Zwei-Faktor-Anmeldung abgeschaltet.");
    expect(calls.filter((c) => c.method === "DELETE").map((c) => c.body)).toEqual([
      { current_password: "falsch", totp_code: "123 456" },
      { current_password: "richtig", totp_code: "000000" },
      { current_password: "richtig", totp_code: "654321" },
    ]);
  });

  it("Mein Konto: Zwei-Faktor abschalten geht auch mit einem Wiederherstellungs-Code", async () => {
    const calls = mockDisable([]);
    const box = await openDisable();
    expect(box.getByText(/Wiederherstellungs-Codes, er ist danach verbraucht/)).toBeInTheDocument();
    fireEvent.change(box.getByLabelText(/^Passwort zum Abschalten/), { target: { value: "richtig" } });
    fireEvent.change(box.getByLabelText(/^Code aus der App oder Wiederherstellungs-Code/), { target: { value: "abcde-fghjk" } });
    fireEvent.click(box.getByRole("button", { name: "Abschalten" }));
    await screen.findByText("Zwei-Faktor-Anmeldung abgeschaltet.");
    expect(calls.find((c) => c.method === "DELETE")?.body).toEqual({ current_password: "richtig", totp_code: "abcde-fghjk" });
  });

  it("Mein Konto: Zwei-Faktor abschalten zeigt fehlenden Code und Sperre verständlich an", async () => {
    mockDisable([
      json(403, { detail: "Bitte gib zusätzlich den aktuellen Zwei-Faktor-Code aus deiner App oder einen Wiederherstellungs-Code ein.", code: "totp_missing" }),
      json(429, { detail: LOCKED_WITH_HINT }, { "Retry-After": "900" }),
    ]);
    const box = await openDisable();
    fireEvent.change(box.getByLabelText(/^Passwort zum Abschalten/), { target: { value: "richtig" } });
    fireEvent.change(box.getByLabelText(/^Code aus der App oder Wiederherstellungs-Code/), { target: { value: "123456" } });
    fireEvent.click(box.getByRole("button", { name: "Abschalten" }));
    await screen.findByText(/Bitte gib zusätzlich den aktuellen Zwei-Faktor-Code/);
    fireEvent.change(box.getByLabelText(/^Code aus der App oder Wiederherstellungs-Code/), { target: { value: "123456" } });
    fireEvent.click(box.getByRole("button", { name: "Abschalten" }));
    // Gesperrt sind nur Codes aus der App: Die Meldung sagt, dass ein Wiederherstellungs-Code weiter geht.
    await screen.findByText(LOCKED_WITH_HINT);
    expect(box.getByLabelText(/^Code aus der App oder Wiederherstellungs-Code/)).toHaveValue("123456");
    // Zwei-Faktor ist weiter an: der Bereich zum Abschalten bleibt offen.
    expect(screen.getByTestId("disable-2fa")).toBeInTheDocument();
  });

  it("Darstellung: Theme wählen gilt sofort und wird im Konto gespeichert", async () => {
    let patchBody: unknown = null;
    mockApi({ "PATCH /me/preferences": (_m, body) => { patchBody = body; return { first_steps_dismissed: false, ...(body as object) }; } });
    render(<AppearanceSettings />);
    expect(screen.getByRole("radio", { name: /Schlicht dunkel/ })).toHaveAttribute("aria-checked", "true");
    fireEvent.click(screen.getByRole("radio", { name: /Klassisch hell/ }));
    expect(document.documentElement.dataset.theme).toBe("classic");
    await waitFor(() => expect(patchBody).toEqual({ theme: "classic" }));
    expect(screen.getByRole("radio", { name: /Klassisch hell/ })).toHaveAttribute("aria-checked", "true");
    delete document.documentElement.dataset.theme;
  });

  it("Darstellung: ohne Branding-Recht bleibt Branding verborgen", () => {
    setUser(["audit.read"]);
    mockApi({});
    render(<AppearanceSettings />);
    expect(screen.getByRole("radiogroup", { name: "Farbschema" })).toBeInTheDocument();
    expect(document.body.textContent).not.toMatch(/\bTheme\b/);
    expect(screen.queryByRole("region", { name: "Branding" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Speichern" })).toBeNull();
  });

  it("Darstellung: Vard ist ohne Branding-Recht bedienbar und die Theme-Auswahl funktioniert weiter", async () => {
    setUser([]);
    const previous = useEditionStore.getState();
    useEditionStore.setState({ edition: DECK_EDITION, loaded: true });
    let preferences = { first_steps_dismissed: false, theme: "simple", vard_enabled: false };
    const calls = mockApi({
      "GET /me/preferences": () => preferences,
      "PATCH /me/preferences": (_method, body) => (preferences = { ...preferences, ...(body as object) }),
    });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const view = render(<QueryClientProvider client={client}><AppearanceSettings /></QueryClientProvider>);
    try {
      await waitFor(() => expect(screen.getByRole("switch", { name: "Vard anzeigen" })).toBeEnabled());
      expect(document.querySelector('img[src*="/vard/"]')).toBeNull();
      fireEvent.click(screen.getByRole("switch", { name: "Vard anzeigen" }));
      await waitFor(() => expect(screen.getByRole("switch")).toBeChecked());
      fireEvent.click(screen.getByRole("radio", { name: /Klassisch hell/ }));
      await waitFor(() => expect(preferences.theme).toBe("classic"));
      expect(document.documentElement.dataset.theme).toBe("classic");
      expect(preferences.vard_enabled).toBe(true);
      expect(calls.filter((call) => call.method === "PATCH").map((call) => call.body)).toEqual([
        { vard_enabled: true }, { theme: "classic" },
      ]);
      expect(screen.queryByText("Eigenes CSS")).toBeNull();
    } finally {
      view.unmount();
      client.clear();
      useEditionStore.setState(previous);
      delete document.documentElement.dataset.theme;
    }
  });

  it("Darstellung: eigenes CSS lädt erst beim Öffnen, speichert und zeigt die Ablehnung des Servers", async () => {
    let stored = ":root { --color-accent: #e11d48; }";
    const calls = mockApi({
      "GET /branding/custom-css": () => ({ css: stored }),
      "PUT /branding/custom-css": (_m, body) => {
        const css = (body as { css: string }).css;
        if (css.includes("@import")) throw new Error("„@import“ ist im eigenen CSS nicht erlaubt.");
        stored = css;
        return { css };
      },
    });
    render(<AppearanceSettings />);
    expect(calls.filter((c) => c.path === "/branding/custom-css")).toHaveLength(0);
    fireEvent.click(screen.getByRole("button", { name: "Bearbeiten" }));
    const editor = await screen.findByLabelText("Eigenes CSS");
    expect(editor).toHaveValue(stored);

    fireEvent.change(editor, { target: { value: ".panel { border-radius: 0; }" } });
    fireEvent.click(within(editor.closest("section")!).getByRole("button", { name: "Speichern" }));
    await screen.findByText(/das eigene CSS gilt jetzt für alle/);
    expect(stored).toBe(".panel { border-radius: 0; }");
    expect(document.getElementById("custom-css")?.getAttribute("href")).toMatch(/^\/api\/v1\/branding\/custom\.css\?v=\d+$/);

    fireEvent.change(editor, { target: { value: "@import 'https://example.com/a.css';" } });
    fireEvent.click(within(editor.closest("section")!).getByRole("button", { name: "Speichern" }));
    expect(await screen.findByText(/@import/, { selector: "p, span, div" })).toBeInTheDocument();
    document.getElementById("custom-css")?.remove();
  });

  it("Darstellung: zeigt, wenn das eigene CSS in diesem Tab über den Notausgang aus ist, und schaltet es wieder ein", () => {
    window.history.replaceState(null, "", "/settings/appearance?ohne-css=1");
    mockApi({});
    render(<AppearanceSettings />);
    expect(screen.getByRole("status")).toHaveTextContent(/In diesem Tab ist das eigene CSS abgeschaltet/);
    fireEvent.click(screen.getByRole("button", { name: "Wieder einschalten" }));
    expect(screen.queryByText(/In diesem Tab ist das eigene CSS abgeschaltet/)).toBeNull();
    expect(window.location.search).toBe("");
    expect(document.getElementById("custom-css")).not.toBeNull();
    document.getElementById("custom-css")?.remove();
    window.sessionStorage.clear();
    window.history.replaceState(null, "", "/");
  });

  it("Darstellung: eigenes CSS nur mit Branding-Recht", () => {
    setUser(["audit.read"]);
    mockApi({});
    render(<AppearanceSettings />);
    expect(screen.queryByText("Eigenes CSS")).toBeNull();
  });

  it("Aussehen: Logo-Upload, falscher Bildtyp und Speichern aller Felder", async () => {
    let putBody: Record<string, unknown> | null = null;
    const calls = mockApi({
      "POST /branding/logo": () => ({ ...BRANDING, logo_url: "/api/v1/branding/logo" }),
      "PUT /branding": (_m, body) => { putBody = body as Record<string, unknown>; return body; },
    });
    render(<AppearanceSettings />);
    expect(screen.getByText("kein Logo")).toBeInTheDocument();

    const input = document.querySelector('input[type="file"]') as HTMLInputElement;
    fireEvent.change(input, { target: { files: [new File(["%PDF"], "x.pdf", { type: "application/pdf" })] } });
    await screen.findByText(/Nicht unterstützter Bildtyp/);
    expect(calls).toHaveLength(0);

    fireEvent.change(input, { target: { files: [new File(["<svg/>"], "logo.svg", { type: "image/svg+xml" })] } });
    await screen.findByText("Logo hochgeladen.");
    expect(useBrandingStore.getState().branding?.logo_url).toBe("/api/v1/branding/logo");

    fireEvent.change(screen.getByDisplayValue("Alt-Name"), { target: { value: "Muster GmbH" } });
    fireEvent.change(screen.getByPlaceholderText("mailto:support@firma.de"), { target: { value: "mailto:it@muster.de" } });
    fireEvent.click(screen.getByRole("button", { name: /Rubin/ }));
    fireEvent.click(screen.getByRole("button", { name: "Speichern" }));
    await screen.findByText("Gespeichert.");
    expect(putBody).toMatchObject({
      product_name: "Muster GmbH", support_url: "mailto:it@muster.de", logo_url: "/api/v1/branding/logo",
      colors: { accent: "#e11d48", accent_strong: "#7c3aed" },
    });
  });

  it("Aussehen: Favicon hochladen statt Adresse eintragen, .ico ohne Typ geht auch", async () => {
    const calls = mockApi({
      "POST /branding/favicon": () => ({ ...BRANDING, favicon_url: "/api/v1/branding/favicon" }),
    });
    render(<AppearanceSettings />);
    expect(screen.queryByPlaceholderText("https://…/favicon.png")).toBeNull();
    expect(screen.getByText("kein eigenes Favicon")).toBeInTheDocument();

    const input = screen.getByLabelText("Favicon-Datei") as HTMLInputElement;
    fireEvent.change(input, { target: { files: [new File(["GIF89a"], "x.gif", { type: "image/gif" })] } });
    await screen.findByText(/Nicht unterstützter Bildtyp: image\/gif/);
    expect(calls).toHaveLength(0);

    fireEvent.change(input, { target: { files: [new File(["\0\0\x01\0"], "favicon.ico", { type: "" })] } });
    await screen.findByText("Favicon hochgeladen.");
    expect(calls).toHaveLength(1);
    expect(useBrandingStore.getState().branding?.favicon_url).toBe("/api/v1/branding/favicon");
    expect(screen.getByAltText("Aktuelles Favicon").getAttribute("src")).toMatch(/^\/api\/v1\/branding\/favicon\?v=\d+$/);
    expect(screen.getByRole("button", { name: /Entfernen/ })).toBeInTheDocument();
  });

  it("Aussehen: alte fremde Adressen für Logo und Favicon zeigen einen Hinweis statt eines kaputten Bildes", async () => {
    let putBody: Record<string, unknown> | null = null;
    useBrandingStore.setState({
      branding: { ...BRANDING, logo_url: "https://cdn.example.org/logo.png", favicon_url: "https://cdn.example.org/favicon.png" },
      loaded: true,
    });
    mockApi({ "PUT /branding": (_m, body) => { putBody = body as Record<string, unknown>; return body; } });
    render(<AppearanceSettings />);
    expect(screen.queryByAltText("Aktuelles Logo")).toBeNull();
    expect(screen.queryByAltText("Aktuelles Favicon")).toBeNull();
    // Die alte Adresse steht im Hinweis, damit man das Bild dort holen und hochladen kann.
    const hints = screen.getAllByRole("status").map((el) => el.textContent ?? "");
    expect(hints).toContainEqual(expect.stringMatching(/^Das Logo liegt auf einer fremden Adresse \(https:\/\/cdn\.example\.org\/logo\.png\)/));
    expect(hints).toContainEqual(expect.stringMatching(/^Das Favicon liegt auf einer fremden Adresse \(https:\/\/cdn\.example\.org\/favicon\.png\)/));

    // Andere Felder lassen sich trotzdem speichern, der alte Wert geht unverändert mit.
    fireEvent.change(screen.getByDisplayValue("Alt-Name"), { target: { value: "Neu" } });
    fireEvent.click(screen.getByRole("button", { name: "Speichern" }));
    await screen.findByText("Gespeichert.");
    expect(putBody).toMatchObject({ product_name: "Neu", favicon_url: "https://cdn.example.org/favicon.png" });
  });

  it("Aussehen: die kleine Zeile unter dem Namen heißt „Untertitel“, nicht „Kurzname“ (so heißt bei Servern die feste Kennung)", () => {
    mockApi({});
    render(<AppearanceSettings />);
    expect(screen.getByLabelText(/^Untertitel/)).toBeInTheDocument();
    expect(screen.queryByLabelText(/Kurzname/)).toBeNull();
  });

  it("Aussehen: der Untertitel sagt, dass er auch der App-Name auf dem Handy ist", () => {
    mockApi({});
    render(<AppearanceSettings />);
    expect(screen.getByText(/Name der App auf dem Handy/)).toBeInTheDocument();
  });

  it("Aussehen: ungültige Hex-Farbe wird nicht gespeichert", async () => {
    const calls = mockApi({});
    render(<AppearanceSettings />);
    fireEvent.change(screen.getByLabelText("Akzent (Hex)"), { target: { value: "#12" } });
    fireEvent.click(screen.getByRole("button", { name: "Speichern" }));
    await screen.findByText(/Ungültige Farbe/);
    expect(calls).toHaveLength(0);
  });

  it("Automatik: Modus und Risikostufe, eigenes Sperrmuster, Wartungsfenster", async () => {
    setUser(["*"], true);
    const calls = mockApi({
      "GET /settings": () => [
        { key: "autonomy.mode", value: "propose" }, { key: "autonomy.max_risk", value: "low" },
        { key: "security.deny_patterns", value: [] }, { key: "maintenance.windows", value: [] },
      ],
      "GET /hosts": () => [{ id: "h1", name: "pi", display_name: "Raspberry Pi" }],
      "GET /me": () => ({ totp_enabled: false }),
      "PUT /settings/autonomy": (_m, b) => ({ mode: (b as { mode: string }).mode, max_risk: (b as { max_risk: string }).max_risk }),
      "PUT /settings/security.deny_patterns": (_m, b) => ({ key: "security.deny_patterns", ...(b as object) }),
      "PUT /settings/maintenance.windows": (_m, b) => ({ key: "maintenance.windows", ...(b as object) }),
    });
    render(<AutomationSettings />);
    fireEvent.click(await screen.findByRole("radio", { name: /Selbstständig handeln/ }));
    fireEvent.click(screen.getByRole("button", { name: /Mittel/ }));
    fireEvent.click(screen.getAllByRole("button", { name: "Speichern" })[0]);
    fireEvent.change(await screen.findByLabelText("Anmeldepasswort zur Bestätigung"), { target: { value: "mein-passwort" } });
    fireEvent.click(screen.getByRole("button", { name: "Bestätigen und speichern" }));
    await screen.findByText("Gespeichert.");
    // Beides in einem Schritt, mit der Bestätigung des Inhabers.
    expect(calls.filter((c) => c.method === "PUT").map((c) => [c.path, c.body])).toEqual([
      ["/settings/autonomy", { mode: "full", max_risk: "medium", current_password: "mein-passwort", totp_code: "" }],
    ]);

    fireEvent.change(screen.getByLabelText("Neues Muster"), { target: { value: "(" } });
    fireEvent.click(screen.getByRole("button", { name: "Hinzufügen" }));
    await screen.findByText("Das ist kein gültiger regulärer Ausdruck.");
    fireEvent.change(screen.getByLabelText("Neues Muster"), { target: { value: "docker\\s+volume\\s+rm" } });
    fireEvent.click(screen.getByRole("button", { name: "Hinzufügen" }));
    fireEvent.change(await screen.findByLabelText("Anmeldepasswort zur Bestätigung"), { target: { value: "konto-pw" } });
    fireEvent.click(screen.getByRole("button", { name: "Bestätigen und speichern" }));
    await screen.findByText("Muster hinzugefügt.");
    expect(calls.at(-1)?.body).toEqual({ value: ["docker\\s+volume\\s+rm"], current_password: "konto-pw", totp_code: "" });

    fireEvent.click(screen.getByRole("button", { name: "Fenster hinzufügen" }));
    const win = within(screen.getByTestId("maintenance-window"));
    fireEvent.click(win.getByRole("button", { name: "Wöchentlich" }));
    fireEvent.change(win.getByLabelText("Stunde"), { target: { value: "2" } });
    expect(win.getByText("Jeden Sonntag um 02:00")).toBeInTheDocument();
    fireEvent.change(win.getByLabelText("Gilt für"), { target: { value: "some" } });
    fireEvent.click(win.getByLabelText("Raspberry Pi"));
    fireEvent.click(screen.getAllByRole("button", { name: "Speichern" }).at(-1)!);
    await screen.findByText("Wartungsfenster gespeichert.");
    expect(calls.at(-1)?.body).toEqual({ value: [{ cron: "0 2 * * 0", duration_minutes: 60, host_ids: ["h1"] }] });
  });

  describe("Automatik: Selbstständigkeit nur für den Inhaber", () => {
    function autonomyServer(opts: { totpEnabled?: boolean; firstPut?: Response } = {}) {
      let first = opts.firstPut;
      const calls = mockApi({
        "GET /settings": () => [
          { key: "autonomy.mode", value: "full" }, { key: "autonomy.max_risk", value: "low" },
          { key: "security.deny_patterns", value: [] }, { key: "maintenance.windows", value: [] },
        ],
        "GET /hosts": () => [],
        "GET /me": () => ({ totp_enabled: opts.totpEnabled ?? false }),
        "PUT /settings/autonomy": (_m, b) => {
          if (first) {
            const answer = first;
            first = undefined;
            return answer;
          }
          return { mode: (b as { mode: string }).mode, max_risk: (b as { max_risk: string }).max_risk };
        },
      });
      return calls;
    }

    const puts = (calls: { method: string; path: string; body: unknown }[]) => calls.filter((c) => c.method === "PUT").map((c) => c.body);

    it("nennt bei der Stufe „Hoch“ auch das Wiederherstellen von Gästen aus Sicherungen", async () => {
      autonomyServer();
      render(<AutomationSettings />);
      expect((await screen.findByRole("button", { name: /Hoch/ })).textContent).toContain("Gäste aus Sicherungen wiederherstellen");
    });

    it("Dock nennt bei der Stufe „Hoch“ keine Gäste aus Sicherungen", async () => {
      const previous = useEditionStore.getState();
      useEditionStore.setState({
        edition: { ...DECK_EDITION, id: "dock", product_name: "Nodvard Dock", choose_modules: false, repo_tools: false },
        loaded: true,
      });
      try {
        autonomyServer();
        render(<AutomationSettings />);
        const high = await screen.findByRole("button", { name: /Hoch/ });
        expect(high.textContent).toContain("Container und Volumes löschen");
        expect(high.textContent).not.toContain("Gäste aus Sicherungen");
      } finally {
        useEditionStore.setState(previous);
      }
    });

    it("andere als der Inhaber sehen die Einstellung, ändern sie aber nicht", async () => {
      const calls = autonomyServer();
      render(<AutomationSettings />);
      expect(await screen.findByRole("radio", { name: /Nur vorschlagen/ })).toBeDisabled();
      expect(screen.getByRole("button", { name: /Hoch/ })).toBeDisabled();
      expect(screen.getAllByText(/Das ändert nur der Inhaber/)).toHaveLength(2);
      expect(screen.getByRole("button", { name: "Hinzufügen" })).toBeDisabled();
      // Der einzige „Speichern“-Knopf gehört zum Wartungsfenster, nicht zur Selbstständigkeit.
      expect(screen.queryAllByRole("button", { name: "Speichern" })).toHaveLength(1);
      expect(puts(calls)).toEqual([]);
    });

    it("mit Zwei-Faktor steht das Codefeld gleich da; Passwort und Code gehen mit", async () => {
      setUser(["*"], true);
      const calls = autonomyServer({ totpEnabled: true });
      render(<AutomationSettings />);
      fireEvent.click(await screen.findByRole("button", { name: /Hoch/ }));
      fireEvent.click(screen.getAllByRole("button", { name: "Speichern" })[0]);
      fireEvent.change(await screen.findByLabelText("Anmeldepasswort zur Bestätigung"), { target: { value: "pw-inhaber" } });
      const code = await screen.findByLabelText(/Zwei-Faktor-Code/);
      expect(screen.getByRole("button", { name: "Bestätigen und speichern" })).toBeDisabled();
      fireEvent.change(code, { target: { value: "123456" } });
      fireEvent.click(screen.getByRole("button", { name: "Bestätigen und speichern" }));
      await screen.findByText("Gespeichert.");
      expect(puts(calls)).toEqual([{ mode: "full", max_risk: "high", current_password: "pw-inhaber", totp_code: "123456" }]);
    });

    it("fragt der Server nach dem Code, bleibt das Passwort stehen und das Codefeld erscheint", async () => {
      setUser(["*"], true);
      const missing = new Response(JSON.stringify({ detail: "Bitte gib den Zwei-Faktor-Code ein.", code: "totp_missing" }), { status: 403 });
      const calls = autonomyServer({ firstPut: missing });
      render(<AutomationSettings />);
      fireEvent.click(await screen.findByRole("radio", { name: /Nur vorschlagen/ }));
      fireEvent.click(screen.getAllByRole("button", { name: "Speichern" })[0]);
      fireEvent.change(await screen.findByLabelText("Anmeldepasswort zur Bestätigung"), { target: { value: "pw-inhaber" } });
      fireEvent.click(screen.getByRole("button", { name: "Bestätigen und speichern" }));
      expect(await screen.findByText("Bitte gib den Zwei-Faktor-Code ein.")).toBeInTheDocument();
      expect(screen.getByLabelText("Anmeldepasswort zur Bestätigung")).toHaveValue("pw-inhaber");
      fireEvent.change(screen.getByLabelText(/Zwei-Faktor-Code/), { target: { value: "654321" } });
      fireEvent.click(screen.getByRole("button", { name: "Bestätigen und speichern" }));
      await screen.findByText("Gespeichert.");
      expect(puts(calls).at(-1)).toEqual({ mode: "propose", max_risk: "low", current_password: "pw-inhaber", totp_code: "654321" });
    });

    it("Abbrechen schließt die Bestätigung, gespeichert wird nichts", async () => {
      setUser(["*"], true);
      const calls = autonomyServer();
      render(<AutomationSettings />);
      fireEvent.click(await screen.findByRole("button", { name: /Mittel/ }));
      fireEvent.click(screen.getAllByRole("button", { name: "Speichern" })[0]);
      fireEvent.click(await screen.findByRole("button", { name: "Abbrechen" }));
      expect(screen.queryByLabelText("Anmeldepasswort zur Bestätigung")).toBeNull();
      expect(puts(calls)).toEqual([]);
    });
  });

  it("Erweiterungen: mitgelieferte zeigen die Programmversion, nachinstallierte ihre eigene, ältere Server v<Version>", async () => {
    const base = { state: "enabled", description: null, icon: null, granted_permissions: [], last_error: null };
    mockApi({
      "GET /extensions": () => [
        { ...base, id: "eigen", name: "Mitgeliefert", version: "0.1.0", source: "bundled", bundled: true, display_version: "0.6.0" },
        { ...base, id: "fremd", name: "Fremd", version: "2.3.4", source: "pip", bundled: false, display_version: "2.3.4" },
        { ...base, id: "alt", name: "Alt", version: "0.1.0", source: "bundled" },
      ],
    });
    render(<ExtensionsSettings />, { wrapper: QueryWrapper });
    expect((await screen.findByTestId("ext-version-eigen")).textContent).toBe("Teil von Nodvard Deck 0.6.0");
    expect(screen.getByTestId("ext-version-fremd").textContent).toBe("v2.3.4");
    expect(screen.getByTestId("ext-version-alt").textContent).toBe("v0.1.0");
    expect(screen.queryByText("v0.1.0", { selector: "[data-testid=ext-version-eigen]" })).toBeNull();
  });

  it("Erweiterungen: Ausschalten fragt nach und ruft disable auf", async () => {
    let state = "enabled";
    const calls = mockApi({
      "GET /extensions": () => [{
        id: "shield", version: "1.0.0", state, source: "bundled", name: "Nodvard Shield", description: "Sicherheitsvorfälle",
        icon: "shield", granted_permissions: [], last_error: null,
      }],
      "POST /extensions/shield/disable": () => { state = "disabled"; return { id: "shield", state }; },
    });
    render(<><ExtensionsSettings /><GlobalDialogs /></>, { wrapper: QueryWrapper });
    fireEvent.click(await screen.findByRole("switch", { name: "Nodvard Shield ausschalten" }));
    fireEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Ausschalten" }));
    await screen.findByText("„Nodvard Shield“ ausgeschaltet.");
    await waitFor(() => expect(screen.getByRole("switch", { name: "Nodvard Shield einschalten" })).toBeInTheDocument());
    expect(calls.some((c) => c.path === "/extensions/shield/disable")).toBe(true);
  });

  it("Erweiterungen: defekte, inkompatible und nicht mehr vorhandene Module heißen nicht „Aus“", async () => {
    const row = (id: string, state: string, last_error: string | null = null, unavailable = false) => ({
      id, version: "1.0.0", state, source: "bundled", name: id, description: null, icon: null, granted_permissions: [], last_error, unavailable,
    });
    mockApi({
      "GET /extensions": () => [
        row("kaputt", "error", "on_start() fehlgeschlagen: boom"),
        row("alt", "incompatible", "api_version '0.1' inkompatibel"),
        row("weg", "uninstalling"),
        row("nicht-mehr-da", "disabled", null, true),
        row("aus", "disabled"),
        row("an", "enabled"),
      ],
    });
    render(<><ExtensionsSettings /><GlobalDialogs /></>, { wrapper: QueryWrapper });
    const badge = async (id: string) => within(await screen.findByTestId(`ext-${id}`));
    expect((await badge("kaputt")).getByText("Fehler")).toBeInTheDocument();
    expect((await badge("kaputt")).queryByText("Aus")).toBeNull();
    expect((await badge("alt")).getByText("Nicht kompatibel")).toBeInTheDocument();
    expect((await badge("weg")).getByText("Wird entfernt")).toBeInTheDocument();
    expect((await badge("weg")).getByRole("switch")).toBeDisabled();
    expect((await badge("nicht-mehr-da")).getByText("Nicht mehr vorhanden")).toBeInTheDocument();
    expect((await badge("nicht-mehr-da")).queryByRole("button", { name: "nicht-mehr-da ausschalten" })).toBeNull();
    expect((await badge("nicht-mehr-da")).queryByRole("button", { name: "nicht-mehr-da neu starten" })).toBeNull();
    expect((await badge("nicht-mehr-da")).queryByRole("switch")).toBeNull();
    expect((await badge("nicht-mehr-da")).queryByText("Aus")).toBeNull();
    expect((await badge("nicht-mehr-da")).queryByText("Fehler")).toBeNull();
    expect((await badge("aus")).getByText("Aus")).toBeInTheDocument();
    expect((await badge("an")).getByText("Aktiv")).toBeInTheDocument();
  });

  it("Erweiterungen: bei fehlenden Modulen lassen sich nur aktive Module ausschalten", async () => {
    mockApi({
      "GET /extensions": () => [
        {
          id: "fehlt-aus", version: "1.0.0", state: "disabled", unavailable: true, source: "bundled", name: "Fehlendes Modul",
          description: null, icon: null, granted_permissions: [], last_error: null,
        },
        {
          id: "fehlt-alt", version: "1.0.0", state: "enabled", unavailable: true, source: "bundled", name: "Altes Modul",
          description: null, icon: null, granted_permissions: [], last_error: null,
        },
        {
          id: "vorhanden", version: "1.0.0", state: "enabled", unavailable: false, source: "bundled", name: "Vorhandenes Modul",
          description: null, icon: null, granted_permissions: [], last_error: null,
        },
      ],
    });
    render(<><ExtensionsSettings /><GlobalDialogs /></>, { wrapper: QueryWrapper });
    for (const id of ["fehlt-aus", "fehlt-alt"]) {
      const row = within(await screen.findByTestId(`ext-${id}`));
      expect(row.getByText("Nicht mehr vorhanden")).toBeInTheDocument();
      expect(row.queryByRole("button", { name: /neu starten/i })).toBeNull();
      expect(row.queryByRole("switch")).toBeNull();
    }
    expect(within(screen.getByTestId("ext-fehlt-aus")).queryByRole("button", { name: /ausschalten/i })).toBeNull();
    expect(within(screen.getByTestId("ext-fehlt-alt")).getByRole("button", { name: "Altes Modul ausschalten" })).toBeEnabled();
    const present = within(screen.getByTestId("ext-vorhanden"));
    expect(present.getByText("Aktiv")).toBeInTheDocument();
    expect(present.getByRole("switch", { name: "Vorhandenes Modul ausschalten" })).toBeInTheDocument();
  });

  it("Erweiterungen: gemeldete Module sind eingeklappt und lassen sich dauerhaft ausschalten", async () => {
    let active = true;
    const calls = mockApi({
      "GET /extensions": () => active ? [{
        id: "fehlt", version: "1.0.0", state: "enabled", unavailable: true, removal_reported: true,
        source: "bundled", name: "Fehlendes Modul", description: null, icon: null,
        granted_permissions: [], last_error: null,
      }] : [],
      "GET /hosts": () => [],
      "POST /extensions/fehlt/disable": () => { active = false; return { id: "fehlt", state: "disabled" }; },
    });
    render(<><ExtensionsSettings /><GlobalDialogs /></>, { wrapper: QueryWrapper });

    const summary = await screen.findByText("Nicht mehr vorhandene Module");
    const details = summary.closest("details");
    expect(details).not.toHaveAttribute("open");
    fireEvent.click(summary);
    expect(details).toHaveAttribute("open");

    const row = within(await screen.findByTestId("ext-fehlt"));
    expect(row.getByText("Nicht mehr vorhanden")).toBeInTheDocument();
    expect(row.queryByRole("button", { name: /neu starten/i })).toBeNull();
    fireEvent.click(row.getByRole("button", { name: "Fehlendes Modul ausschalten" }));
    const dialog = within(await screen.findByRole("dialog"));
    expect(calls.filter((c) => c.method === "POST")).toEqual([]);
    fireEvent.click(dialog.getByRole("button", { name: "Ausschalten" }));
    await screen.findByText("„Fehlendes Modul“ ausgeschaltet.");
    expect(calls.filter((c) => c.method === "POST")).toEqual([
      { method: "POST", path: "/extensions/fehlt/disable", body: undefined },
    ]);
    await waitFor(() => expect(screen.queryByTestId("ext-fehlt")).toBeNull());
  });

  it("Erweiterungen: eine Erweiterung im Fehlerstatus lässt sich ausschalten (eigener Knopf ruft disable auf)", async () => {
    let state = "error";
    const calls = mockApi({
      "GET /extensions": () => [{
        id: "shield", version: "1.0.0", state, source: "bundled", name: "Nodvard Shield", description: null,
        icon: "shield", granted_permissions: [], last_error: state === "error" ? "on_start() fehlgeschlagen: boom" : null,
      }],
      "POST /extensions/shield/disable": () => { state = "disabled"; return { id: "shield", state }; },
    });
    render(<><ExtensionsSettings /><GlobalDialogs /></>, { wrapper: QueryWrapper });
    const row = within(await screen.findByTestId("ext-shield"));
    // Statt des Schalters zwei Knöpfe: „Neu starten“ und „Ausschalten“.
    expect(row.queryByRole("switch")).toBeNull();
    fireEvent.click(row.getByRole("button", { name: "Nodvard Shield ausschalten" }));
    fireEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Ausschalten" }));
    await screen.findByText("„Nodvard Shield“ ausgeschaltet.");
    expect(calls.some((c) => c.path === "/extensions/shield/disable")).toBe(true);
    expect(calls.some((c) => c.path === "/extensions/shield/enable")).toBe(false);
    await waitFor(() => expect(within(screen.getByTestId("ext-shield")).queryByRole("button", { name: "Nodvard Shield ausschalten" })).toBeNull());
  });

  it("Erweiterungen: „Neu starten“ schaltet eine Erweiterung im Fehlerstatus wieder ein", async () => {
    let state = "error";
    const calls = mockApi({
      "GET /extensions": () => [{
        id: "shield", version: "1.0.0", state, source: "bundled", name: "Nodvard Shield", description: null,
        icon: "shield", granted_permissions: [], last_error: state === "error" ? "on_start() fehlgeschlagen: boom" : null,
      }],
      "POST /extensions/shield/enable": () => { state = "enabled"; return { id: "shield", state }; },
    });
    render(<><ExtensionsSettings /><GlobalDialogs /></>, { wrapper: QueryWrapper });
    fireEvent.click(within(await screen.findByTestId("ext-shield")).getByRole("button", { name: "Nodvard Shield neu starten" }));
    await screen.findByText("„Nodvard Shield“ eingeschaltet.");
    expect(calls.some((c) => c.path === "/extensions/shield/enable")).toBe(true);
    expect(calls.some((c) => c.path === "/extensions/shield/disable")).toBe(false);
    expect(await within(screen.getByTestId("ext-shield")).findByRole("switch", { name: "Nodvard Shield ausschalten" })).toBeInTheDocument();
  });

  it("Erweiterungen: aktive und ausgeschaltete Module haben Schalter, defekte einen Ausschaltknopf", async () => {
    const row = (id: string, state: string) => ({
      id, version: "1.0.0", state, source: "bundled", name: id, description: null, icon: null, granted_permissions: [], last_error: null,
    });
    mockApi({ "GET /extensions": () => [row("aus", "disabled"), row("an", "enabled"), row("kaputt", "error")] });
    render(<><ExtensionsSettings /><GlobalDialogs /></>, { wrapper: QueryWrapper });
    await screen.findByTestId("ext-kaputt");
    expect(within(screen.getByTestId("ext-kaputt")).getByRole("button", { name: "kaputt ausschalten" })).toBeInTheDocument();
    expect(within(screen.getByTestId("ext-kaputt")).getByRole("button", { name: "kaputt neu starten" })).toBeInTheDocument();
    expect(within(screen.getByTestId("ext-aus")).queryByRole("button", { name: "aus ausschalten" })).toBeNull();
    expect(within(screen.getByTestId("ext-an")).queryByRole("button", { name: "an ausschalten" })).toBeNull();
    expect(within(screen.getByTestId("ext-an")).getByRole("switch", { name: "an ausschalten" })).toBeInTheDocument();
  });

  it("Erweiterungen: scheitert das Einschalten, steht der Grund da statt „eingeschaltet“", async () => {
    let state = "disabled";
    let last_error: string | null = null;
    mockApi({
      "GET /extensions": () => [{
        id: "shield", version: "1.0.0", state, source: "bundled", name: "Nodvard Shield", description: null,
        icon: "shield", granted_permissions: [], last_error,
      }],
      "POST /extensions/shield/enable": () => {
        state = "error";
        last_error = "setup() fehlgeschlagen: boom";
        return { id: "shield", state, last_error, name: "Nodvard Shield" };
      },
    });
    render(<><ExtensionsSettings /><GlobalDialogs /></>, { wrapper: QueryWrapper });
    fireEvent.click(await screen.findByRole("switch", { name: "Nodvard Shield einschalten" }));
    expect(await screen.findByText("„Nodvard Shield“ ließ sich nicht einschalten: Beim Vorbereiten des Moduls ist ein Fehler aufgetreten: boom")).toBeInTheDocument();
    expect(screen.queryByText("„Nodvard Shield“ eingeschaltet.")).toBeNull();
    await waitFor(() => expect(within(screen.getByTestId("ext-shield")).getByText("Fehler")).toBeInTheDocument());
  });
});


function QueryWrapper({ children }: { children: ReactNode }) {
  return <QueryClientProvider client={new QueryClient()}>{children}</QueryClientProvider>;
}

describe("Erweiterung konfigurieren", () => {
  const SCHEMA = {
    type: "object",
    properties: {
      connections: {
        type: "array", title: "Proxmox-Server", "x-item-title": "Server",
        items: {
          type: "object",
          properties: {
            name: { type: "string", title: "Kurzname" },
            base_url: { type: "string", title: "Adresse" },
            tls_insecure_skip_verify: { type: "boolean", title: "Selbstsigniertes Zertifikat erlauben" },
          },
          required: ["name", "base_url"],
        },
      },
      suppressed_hosts: { type: "array", items: { type: "string" }, title: "Ignorierte Server", "x-advanced": true },
      mode: { type: "string", enum: ["http", "https"], title: "Link-Schema", "x-enum-labels": { https: "Verschlüsselt (https)" } },
    },
  };

  function renderConfig() {
    return render(
      <MemoryRouter initialEntries={["/settings/extensions/proxmox"]}>
        <Routes><Route path="/settings/extensions/:extId" element={<ExtensionConfigPage />} /></Routes>
      </MemoryRouter>,
    );
  }

  it("baut das Formular aus dem Schema und speichert Listen, Schalter und erweiterte Felder", async () => {
    const calls = mockApi({
      "GET /extensions/proxmox": () => ({ id: "proxmox", name: "Proxmox VE", description: "Server einlesen", icon: "server", state: "enabled", version: "0.1.0" }),
      "GET /extensions/proxmox/settings": () => ({ schema: SCHEMA, values: { internal: 1 }, secrets: [] }),
      "PUT /extensions/proxmox/settings": (_m, body) => ({
        schema: SCHEMA, values: (body as { values: object }).values,
        secrets: [{ label: "proxmox-token:pve2", title: "API-Token", description: null, item: "pve2", is_set: false }],
      }),
      "PUT /extensions/proxmox/secrets": () => undefined,
    });
    renderConfig();
    expect(await screen.findByText("Noch kein Server eingetragen.")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Server hinzufügen" }));
    fireEvent.change(screen.getByLabelText(/^Kurzname/), { target: { value: "pve2" } });
    fireEvent.change(screen.getByLabelText(/^Adresse/), { target: { value: "https://pve:8006" } });
    fireEvent.click(screen.getByRole("switch", { name: "Selbstsigniertes Zertifikat erlauben" }));
    expect(screen.getByRole("option", { name: "Verschlüsselt (https)" })).toBeInTheDocument();
    expect(screen.getByRole("option", { name: "http" })).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Link-Schema"), { target: { value: "https" } });
    fireEvent.click(screen.getByRole("button", { name: /Erweitert/ }));
    const words = screen.getByLabelText("Ignorierte Server");
    fireEvent.change(words, { target: { value: "pihole" } });
    fireEvent.keyDown(words, { key: "Enter" });
    fireEvent.click(screen.getByRole("button", { name: "Speichern" }));
    await screen.findByText("Einstellungen gespeichert.");
    expect(calls.find((c) => c.method === "PUT")?.body).toEqual({
      values: {
        mode: "https", suppressed_hosts: ["pihole"],
        connections: [{ name: "pve2", base_url: "https://pve:8006", tls_insecure_skip_verify: true }],
      },
    });

    fireEvent.change(screen.getByLabelText("API-Token – pve2"), { target: { value: "geheim" } });
    fireEvent.click(screen.getAllByRole("button", { name: "Speichern" }).at(-1)!);
    await screen.findByText("Hinterlegt");
    expect(calls.find((c) => c.path === "/extensions/proxmox/secrets")).toMatchObject({ method: "PUT", body: { label: "proxmox-token:pve2", value: "geheim" } });
  });

  it("schickt nur Geändertes (nie versteckte Felder), meldet gelöschte Zugangsdaten und löscht Entferntes per null", async () => {
    const schema = {
      type: "object",
      properties: {
        server_url: { type: "string", title: "Adresse" },
        topic: { type: "string", title: "Thema" },
        servers: { type: "object", "x-hidden": true },
      },
      "x-secrets": [{ label: "tk", title: "Zugriffstoken", "x-secret-bound-to": ["server_url"] }],
    };
    const calls = mockApi({
      "GET /extensions/proxmox": () => ({ id: "proxmox", name: "Proxmox VE", description: null, icon: "server", state: "enabled", version: "0.1.0" }),
      "GET /extensions/proxmox/settings": () => ({
        schema, values: { server_url: "https://a", topic: "t", servers: { h1: { profile: "x" } } },
        secrets: [{ label: "tk", title: "Zugriffstoken", description: null, item: null, is_set: true }],
      }),
      "PUT /extensions/proxmox/settings": () => ({
        schema, values: { server_url: "https://b", servers: { h1: { profile: "neu" } } },
        secrets: [{ label: "tk", title: "Zugriffstoken", description: null, item: null, is_set: false }],
        secrets_cleared: ["tk"],
      }),
    });
    renderConfig();
    fireEvent.change(await screen.findByLabelText(/^Adresse/), { target: { value: "https://b" } });
    fireEvent.change(screen.getByLabelText(/^Thema/), { target: { value: "" } });
    fireEvent.click(screen.getByRole("button", { name: "Speichern" }));
    expect(await screen.findByText(/diese Zugangsdaten gelöscht: Zugriffstoken/)).toBeInTheDocument();
    expect(calls.find((c) => c.method === "PUT")?.body).toEqual({ values: { server_url: "https://b", topic: null } });
  });

  it("sperrt das Eintragen eines Zugangs, solange eine geänderte Adresse ihn beim Speichern wieder löschen würde", async () => {
    const schema = {
      type: "object",
      properties: { server_url: { type: "string", title: "Adresse" }, topic: { type: "string", title: "Thema" } },
      "x-secrets": [{ label: "tk", title: "Zugriffstoken", "x-secret-bound-to": ["server_url"] }],
    };
    mockApi({
      "GET /extensions/proxmox": () => ({ id: "proxmox", name: "Proxmox VE", description: null, icon: "server", state: "enabled", version: "0.1.0" }),
      "GET /extensions/proxmox/settings": () => ({
        schema, values: { server_url: "https://a", topic: "t" },
        secrets: [{ label: "tk", title: "Zugriffstoken", description: null, item: null, is_set: true }],
      }),
    });
    renderConfig();
    fireEvent.click(await screen.findByRole("button", { name: "Ersetzen" }));
    fireEvent.change(screen.getByLabelText("Zugriffstoken"), { target: { value: "neu" } });
    const replace = () => within(screen.getByTestId("secret-tk")).getByRole("button", { name: /Ersetzen/ });
    expect(replace()).toBeEnabled();
    // Nur das Thema geändert: Adresse gleich, nichts gesperrt.
    fireEvent.change(screen.getByLabelText(/^Thema/), { target: { value: "anders" } });
    expect(replace()).toBeEnabled();
    expect(screen.queryByText(/Beim Speichern werden diese Zugangsdaten gelöscht/)).not.toBeInTheDocument();
    // Neue Adresse: erst speichern, dann das Token.
    fireEvent.change(screen.getByLabelText(/^Adresse/), { target: { value: "https://b" } });
    expect(replace()).toBeDisabled();
    expect(screen.getByText(/Beim Speichern werden diese Zugangsdaten gelöscht.*Zugriffstoken/)).toBeInTheDocument();
    expect(screen.getByText(/Erst die Einstellungen mit der neuen Adresse speichern/)).toBeInTheDocument();
    // Nur ein Schlussstrich dazu zählt nicht als neue Adresse, andere Schreibweisen derselben Adresse auch nicht.
    fireEvent.change(screen.getByLabelText(/^Adresse/), { target: { value: "https://a/" } });
    expect(replace()).toBeEnabled();
    fireEvent.change(screen.getByLabelText(/^Adresse/), { target: { value: "HTTPS://A:443//" } });
    expect(replace()).toBeEnabled();
    expect(screen.queryByText(/Beim Speichern werden diese Zugangsdaten gelöscht/)).not.toBeInTheDocument();
    // Ein anderer Pfad schon (im Zweifel ein neues Ziel).
    fireEvent.change(screen.getByLabelText(/^Adresse/), { target: { value: "https://a/anderes" } });
    expect(replace()).toBeDisabled();
  });

  it("sperrt auch, wenn nur eines von mehreren gebundenen Feldern neu eingetragen wird (Ersatz-Server)", async () => {
    const schema = {
      type: "object",
      properties: { url: { type: "string", title: "Server" }, failover_url: { type: "string", title: "Ersatz-Server" } },
      "x-secrets": [{ label: "key", title: "Schlüssel", optional: true, "x-secret-bound-to": ["url", "failover_url"] }],
    };
    mockApi({
      "GET /extensions/proxmox": () => ({ id: "proxmox", name: "Proxmox VE", description: null, icon: "server", state: "enabled", version: "0.1.0" }),
      "GET /extensions/proxmox/settings": () => ({
        schema, values: { url: "http://haupt:11434" },
        secrets: [{ label: "key", title: "Schlüssel", description: null, item: null, is_set: true, optional: true }],
      }),
    });
    renderConfig();
    await screen.findByLabelText(/^Server/);
    expect(screen.queryByText(/Beim Speichern werden diese Zugangsdaten gelöscht/)).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText(/^Ersatz-Server/), { target: { value: "http://eigener-server:11434" } });
    expect(screen.getByText(/Beim Speichern werden diese Zugangsdaten gelöscht.*Schlüssel/)).toBeInTheDocument();
  });

  describe("doppelte Namen in einer Liste mit Zugangsdaten je Eintrag", () => {
    const POOL = {
      type: "object",
      properties: {
        connections: {
          type: "array", title: "Geräte", "x-item-title": "Gerät",
          items: {
            type: "object",
            properties: { name: { type: "string", title: "Kurzname" }, base_url: { type: "string", title: "Adresse" } },
            required: ["name", "base_url"],
          },
        },
      },
      "x-secrets": [{ label: "pw:{name}", title: "Passwort", per_item: "connections", "x-secret-bound-to": ["base_url"] }],
    };
    const slot = (name: string, isSet = true) => ({ label: `pw:${name}`, title: "Passwort", description: null, item: name, is_set: isSet });
    const device = (name: string, url: string) => ({ name, base_url: url });
    const EXT = { id: "proxmox", name: "Proxmox VE", description: null, icon: "server", state: "enabled", version: "0.1.0" };

    it("warnt und sperrt, wenn ein Eintrag mit gleicher Adresse doppelt angelegt wird, und nennt danach den richtigen Grund", async () => {
      const dup = [device("nas", "https://a"), device("nas", "https://a")];
      mockApi({
        "GET /extensions/proxmox": () => EXT,
        "GET /extensions/proxmox/settings": () => ({ schema: POOL, values: { connections: [device("nas", "https://a")] }, secrets: [slot("nas")] }),
        "PUT /extensions/proxmox/settings": () => ({
          schema: POOL, values: { connections: dup }, secrets: [slot("nas", false), slot("nas", false)], secrets_cleared: ["pw:nas"],
        }),
      });
      renderConfig();
      fireEvent.click(await screen.findByRole("button", { name: "Gerät hinzufügen" }));
      fireEvent.change(screen.getAllByLabelText(/^Kurzname/)[1], { target: { value: "nas" } });
      fireEvent.change(screen.getAllByLabelText(/^Adresse/)[1], { target: { value: "https://a" } });
      expect(screen.getByText(/Ein Name kommt mehrfach vor. Beim Speichern werden diese Zugangsdaten gelöscht: Passwort \(nas\)/)).toBeInTheDocument();
      expect(screen.queryByText(/Du hast eine Adresse/)).not.toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "Ersetzen" }));
      expect(screen.getByText(/Dieser Name kommt mehrfach vor/)).toBeInTheDocument();
      expect(within(screen.getByTestId("secret-pw:nas")).getByRole("button", { name: /Ersetzen/ })).toBeDisabled();

      fireEvent.click(screen.getByRole("button", { name: "Speichern" }));
      expect(await screen.findByText(/Weil ein Name mehrfach vorkommt, wurden diese Zugangsdaten gelöscht: Passwort \(nas\)/)).toBeInTheDocument();
      expect(screen.queryByText(/Weil sich eine Adresse/)).not.toBeInTheDocument();
      // Der Server liefert das Label für beide Einträge; die Oberfläche zeigt es einmal.
      expect(screen.getAllByTestId("secret-pw:nas")).toHaveLength(1);
      expect(screen.getByText(/Dieser Name kommt mehrfach vor/)).toBeInTheDocument();
    });

    it("warnt bei beiden Einträgen, wenn der erste auf den Namen des zweiten umbenannt wird", async () => {
      mockApi({
        "GET /extensions/proxmox": () => EXT,
        "GET /extensions/proxmox/settings": () => ({
          schema: POOL, values: { connections: [device("a", "https://a"), device("b", "https://b")] }, secrets: [slot("a"), slot("b")],
        }),
      });
      renderConfig();
      fireEvent.change((await screen.findAllByLabelText(/^Kurzname/))[0], { target: { value: "b" } });
      expect(screen.getByText(/Ein Name kommt mehrfach vor.*Passwort \(b\)/)).toBeInTheDocument();
      expect(screen.getByText(/Beim Speichern werden diese Zugangsdaten gelöscht, danach trägst du sie neu ein: Passwort \(a\)/)).toBeInTheDocument();
    });

    it("sperrt auch beim alten Namen mit Leerzeichen am Rand, dessen Label der Server so meldet", async () => {
      mockApi({
        "GET /extensions/proxmox": () => EXT,
        "GET /extensions/proxmox/settings": () => ({
          schema: POOL, values: { connections: [device(" nas", "https://a")] }, secrets: [{ ...slot("nas"), label: "pw: nas" }],
        }),
      });
      renderConfig();
      fireEvent.change(await screen.findByLabelText(/^Adresse/), { target: { value: "https://b" } });
      expect(screen.getByText(/Beim Speichern werden diese Zugangsdaten gelöscht, danach trägst du sie neu ein: Passwort \(nas\)/)).toBeInTheDocument();
      fireEvent.click(within(screen.getByTestId("secret-pw: nas")).getByRole("button", { name: "Ersetzen" }));
      expect(screen.getByText(/Erst die Einstellungen mit der neuen Adresse speichern/)).toBeInTheDocument();
      expect(within(screen.getByTestId("secret-pw: nas")).getByRole("button", { name: /Ersetzen/ })).toBeDisabled();
    });

    it("blendet das Geheimnis eines alten Namens mit Leerzeichen nach x-visible-when aus", async () => {
      const hidden = {
        ...POOL,
        properties: { ...POOL.properties, mode: { type: "string", default: "a" } },
        "x-secrets": [{ ...POOL["x-secrets"][0], "x-visible-when": { mode: "b" } }],
      };
      mockApi({
        "GET /extensions/proxmox": () => EXT,
        "GET /extensions/proxmox/settings": () => ({
          schema: hidden, values: { connections: [device(" nas", "https://a")] }, secrets: [{ ...slot("nas"), label: "pw: nas" }],
        }),
      });
      renderConfig();
      expect(await screen.findByLabelText(/^Adresse/)).toBeInTheDocument();
      expect(screen.queryByTestId("secret-pw: nas")).not.toBeInTheDocument();
    });
  });

  it("lässt beim ersten Einrichten erst die Adresse speichern, dann die Zugangsdaten eintragen", async () => {
    const schema = {
      type: "object",
      properties: { server_url: { type: "string", title: "Adresse" } },
      "x-secrets": [{ label: "tk", title: "Zugriffstoken", "x-secret-bound-to": ["server_url"] }],
    };
    const slot = { label: "tk", title: "Zugriffstoken", description: null, item: null, is_set: false };
    mockApi({
      "GET /extensions/proxmox": () => ({ id: "proxmox", name: "Proxmox VE", description: null, icon: "server", state: "enabled", version: "0.1.0" }),
      "GET /extensions/proxmox/settings": () => ({ schema, values: {}, secrets: [slot] }),
      "PUT /extensions/proxmox/settings": () => ({ schema, values: { server_url: "https://b" }, secrets: [slot] }),
    });
    renderConfig();
    const save = () => within(screen.getByTestId("secret-tk")).getByRole("button", { name: /Speichern/ });
    await screen.findByLabelText(/^Adresse/);
    fireEvent.change(screen.getByLabelText("Zugriffstoken"), { target: { value: "neu" } });
    expect(save()).toBeDisabled();
    expect(screen.getByText(/Erst die Adresse eintragen und die Einstellungen speichern/)).toBeInTheDocument();

    // Adresse getippt, aber noch nicht gespeichert: der Server würde den Wert ablehnen.
    fireEvent.change(screen.getByLabelText(/^Adresse/), { target: { value: "https://b" } });
    expect(save()).toBeDisabled();

    fireEvent.click(screen.getAllByRole("button", { name: "Speichern" })[0]);
    await screen.findByText("Einstellungen gespeichert.");
    expect(save()).toBeEnabled();
    expect(screen.queryByText(/Erst die Adresse eintragen und die Einstellungen speichern/)).not.toBeInTheDocument();
  });

  it("ein Zugang mit Standardadresse aus dem Schema ist sofort frei", async () => {
    const schema = {
      type: "object",
      properties: { server_url: { type: "string", title: "Adresse", default: "https://standard.example" } },
      "x-secrets": [{ label: "tk", title: "Zugriffstoken", "x-secret-bound-to": ["server_url"] }],
    };
    mockApi({
      "GET /extensions/proxmox": () => ({ id: "proxmox", name: "Proxmox VE", description: null, icon: "server", state: "enabled", version: "0.1.0" }),
      "GET /extensions/proxmox/settings": () => ({
        schema, values: {}, secrets: [{ label: "tk", title: "Zugriffstoken", description: null, item: null, is_set: false }],
      }),
    });
    renderConfig();
    fireEvent.change(await screen.findByLabelText("Zugriffstoken"), { target: { value: "neu" } });
    expect(within(screen.getByTestId("secret-tk")).getByRole("button", { name: /Speichern/ })).toBeEnabled();
  });

  it("zeigt „Fehler“ für eine defekte Erweiterung", async () => {
    mockApi({
      "GET /extensions/proxmox": () => ({ id: "proxmox", name: "Proxmox VE", description: null, icon: "server", state: "error", version: "0.1.0" }),
      "GET /extensions/proxmox/settings": () => ({ schema: null, values: {}, secrets: [] }),
    });
    renderConfig();
    expect(await screen.findByText("Fehler")).toBeInTheDocument();
    expect(screen.queryByText("Aus")).toBeNull();
  });

  it("zeigt ein fehlendes eingeschaltetes Modul auch beim Konfigurieren neutral an", async () => {
    mockApi({
      "GET /extensions/proxmox": () => ({ id: "proxmox", name: "Proxmox VE", description: null, icon: "server", state: "enabled", unavailable: true, version: "0.1.0" }),
      "GET /extensions/proxmox/settings": () => ({ schema: null, values: {}, secrets: [] }),
    });
    renderConfig();
    expect(await screen.findByText("Nicht mehr vorhanden")).toBeInTheDocument();
    expect(screen.queryByText("Aktiv")).toBeNull();
  });
});

describe("Protokoll", () => {
  it("nennt Änderungen an Servern und Zugängen in verständlichem Deutsch", async () => {
    const actions = [
      ["host.created", "Server angelegt"], ["host.updated", "Server geändert"], ["host.deleted", "Server gelöscht"],
      ["host.credential_added", "SSH-Zugang hinterlegt"], ["host.credential_deleted", "SSH-Zugang gelöscht"],
      ["host.key_generated", "SSH-Schlüssel erzeugt"], ["host.known_key_pinned", "Server-Schlüssel bestätigt"],
      ["host.known_key_forgotten", "Server-Schlüssel vergessen"], ["host.connection_checked", "Verbindung geprüft"],
      ["host.group_changed", "Gruppe geändert"], ["host.credential_made_default", "Standard-Zugang umgestellt"],
      ["host.setup_with_password", "Server mit Passwort einrichten"],
      ["host.helpers_updated", "Server-Hilfsskripte aktualisieren"],
      ["extension.enabled", "Erweiterung eingeschaltet"], ["extension.disabled", "Erweiterung ausgeschaltet"],
      ["extension.auto_enabled", "Erweiterung automatisch eingeschaltet"],
      ["extension.adopted", "Erweiterung übernimmt Einstellungen eines anderen Moduls"],
      ["proxmox.connect_with_password", "Proxmox mit Passwort verbinden"],
      ["backups.connection_received", "Proxmox-Backups: Zugang übernommen"],
      ["proxmox.certificate_confirmed", "Proxmox: Fingerabdruck des Zertifikats bestätigt"],
      ["backups.certificate_confirmed", "Proxmox-Backups: Fingerabdruck des Zertifikats bestätigt"],
    ];
    mockApi({
      "GET /audit": () => actions.map(([action], i) => ({
        id: `a${i}`, ts: "2026-09-30T10:00:00Z", actor_type: "user", actor_id: "u1", action, target_type: "host",
        target_id: "h1", outcome: "success", reason: null, detail: {}, ip: null, user_agent: null,
      })),
      "GET /users": () => [{ id: "u1", username: "nico" }],
    });
    render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><MemoryRouter><AuditSettings /></MemoryRouter></QueryClientProvider>);
    for (const [, label] of actions) expect(await screen.findByText(label)).toBeInTheDocument();
  });

  it("nennt Änderungen an Benutzern in verständlichem Deutsch und zeigt den Namen auch eines gelöschten Kontos", async () => {
    const entry = (id: string, action: string, targetId: string, detail: Record<string, unknown>) => ({
      id, ts: "2026-10-02T10:00:00Z", actor_type: "user", actor_id: "u1", action, target_type: "user", target_id: targetId,
      outcome: "success", reason: null, detail, ip: null, user_agent: null,
    });
    mockApi({
      "GET /audit": () => [
        entry("b1", "user.created", "u2", { username: "gast", roles: ["viewer"] }),
        entry("b2", "user.updated", "u2", { username: "gast", password_reset: true }),
        entry("b3", "user.deleted", "0c1b5f8e-aaaa-bbbb-cccc-0000000000aa", { username: "weg", roles: [] }),
      ],
      "GET /users": () => [{ id: "u1", username: "nico" }, { id: "u2", username: "gast" }],
    });
    render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><MemoryRouter><AuditSettings /></MemoryRouter></QueryClientProvider>);
    for (const label of ["Benutzer angelegt", "Benutzer geändert", "Benutzer gelöscht"]) expect(await screen.findByText(label)).toBeInTheDocument();
    await waitFor(() => expect([...document.querySelectorAll("tbody tr td:nth-child(5)")].map((td) => td.textContent))
      .toEqual(["Benutzer · gast", "Benutzer · gast", "Benutzer · weg"]));
  });

  it("nennt Dateizugriffe auf Servern in verständlichem Deutsch", async () => {
    const actions = [
      ["files.access", "Zugriff auf Dateien eines Servers"], ["files.download", "Datei heruntergeladen"],
      ["files.upload", "Datei hochgeladen"], ["files.mkdir", "Ordner angelegt"], ["files.rename", "Datei umbenannt"],
      ["files.remove", "Datei gelöscht"], ["files.search", "Server nach Dateien durchsucht"],
      ["files.transfer_start", "Kopieren gestartet"], ["files.transfer", "Datei kopiert"],
    ];
    mockApi({
      "GET /audit": () => actions.map(([action], i) => ({
        id: `f${i}`, ts: "2026-09-30T10:00:00Z", actor_type: "user", actor_id: "u1", action, target_type: "file_source",
        target_id: "ssh-sftp:pve1", outcome: "success", reason: null, detail: { path: "/etc/hosts" }, ip: null, user_agent: null,
      })),
      "GET /users": () => [{ id: "u1", username: "bastler" }],
    });
    render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><MemoryRouter><AuditSettings /></MemoryRouter></QueryClientProvider>);
    for (const [, label] of actions) expect(await screen.findByText(label)).toBeInTheDocument();
  });
});

describe("Protokoll ohne Server-Rechte", () => {
  it("zeigt bei weggelassener Ausgabe einen Hinweis", async () => {
    mockApi({
      "GET /audit": () => [{
        id: "a1", ts: "2026-09-30T10:00:00Z", actor_type: "system", actor_id: "gate", action: "action.executed", target_type: "action",
        target_id: "x1", outcome: "success", reason: null, detail: { action_type: "shell.exec", result: { success: true, exit_code: 0 } },
        output_hidden: true, ip: null, user_agent: null,
      }],
    });
    render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><MemoryRouter><AuditSettings /></MemoryRouter></QueryClientProvider>);
    fireEvent.click(await screen.findByText("Aktion ausgeführt"));
    expect(await screen.findByText("Ausgabe nur für Nutzer mit Server-Rechten sichtbar")).toBeInTheDocument();
  });
});

describe("Protokoll: Namen statt Codes und Nummern", () => {
  const entry = (over: Record<string, unknown>) => ({
    id: "a1", ts: "2026-10-01T10:00:00Z", actor_type: "user", actor_id: "u1", action: "login.succeeded", target_type: "user",
    target_id: "u1", outcome: "success", reason: null, detail: {}, ip: null, user_agent: null, ...over,
  });

  function mockAudit(entries: unknown[]) {
    mockApi({
      "GET /audit": () => entries,
      "GET /users": () => [{ id: "u1", username: "nico" }],
      "GET /hosts": () => [{ id: "0c1b5f8e-aaaa-bbbb-cccc-000000000001", name: "bastel-pi", display_name: "Bastel-Pi" }],
      "GET /extensions": () => [{ id: "shield", name: "Nodvard Shield", state: "enabled" }],
    });
    render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><MemoryRouter><AuditSettings /></MemoryRouter></QueryClientProvider>);
  }

  it("der technische Name steht nicht mehr als Zeile unter dem Vorgang, nur noch als Tooltip", async () => {
    mockAudit([entry({})]);
    const label = await screen.findByText("Anmeldung");
    expect(label).toHaveAttribute("title", "login.succeeded");
    expect(document.body.textContent).not.toContain("login.succeeded");
  });

  it("Ziel mit Namen: „Benutzer · nico“ und „Server · Bastel-Pi“, nie die lange Nummer", async () => {
    mockAudit([
      entry({ id: "a1" }),
      entry({ id: "a2", action: "host.created", target_type: "host", target_id: "0c1b5f8e-aaaa-bbbb-cccc-000000000001" }),
      entry({ id: "a3", action: "host.created", target_type: "host", target_id: "0c1b5f8e-aaaa-bbbb-cccc-0000000000ff" }),
    ]);
    await screen.findAllByText("Anmeldung");
    await waitFor(() => expect(document.body.textContent).toContain("Server · Bastel-Pi"));
    expect(document.body.textContent).toContain("Benutzer · nico");
    // Ein gelöschter Server: nur die Art, keine unlesbare Nummer in der Tabelle.
    const cells = [...document.querySelectorAll("tbody tr td:nth-child(5)")].map((td) => td.textContent);
    expect(cells).toEqual(["Benutzer · nico", "Server · Bastel-Pi", "Server"]);
    expect(document.body.textContent).not.toMatch(/user ·|host ·/);
  });

  it("Erweiterungen mit ihrem Namen, die Nummer steht in den Einzelheiten", async () => {
    mockAudit([entry({ action: "extension.enabled", target_type: "extension", target_id: "shield" })]);
    await waitFor(() => expect(document.body.textContent).toContain("Erweiterung · Nodvard Shield"));
    fireEvent.click(screen.getByText("Erweiterung eingeschaltet"));
    expect(screen.getByText("extension.enabled")).toBeInTheDocument(); // Einzelheiten: der technische Name
    expect(screen.getByText("Erweiterung · shield")).toBeInTheDocument(); // Einzelheiten: die Kennung
  });

  it("targetText: Art auf Deutsch, Namen wo bekannt", () => {
    const names = { users: { u1: "nico" }, hosts: {}, extension: (id: string) => id };
    expect(targetText({ target_type: null, target_id: null }, names)).toBe("–");
    expect(targetText({ target_type: "setting", target_id: "system.timezone" }, names)).toBe("Einstellung · system.timezone");
    expect(targetText({ target_type: "action", target_id: "0c1b5f8e-aaaa-bbbb-cccc-000000000009" }, names)).toBe("Aktion");
    expect(targetText({ target_type: "backup", target_id: null }, names)).toBe("Sicherung");
    // Gelöschte Meldung: der Titel steht im Eintrag, beim Sammel-Löschen gibt es keine Kennung.
    expect(
      targetText({ target_type: "notification", target_id: "01a115cab48f-45a6-d309-8219-4b4b8d24943e", action: "notifications.deleted", detail: { title: "Neue Login-IP" } }, names),
    ).toBe("Meldung · Neue Login-IP");
    expect(targetText({ target_type: "notification", target_id: null, action: "notifications.deleted", detail: { count: 3 } }, names)).toBe("Meldung");
    expect(targetText({ target_type: "gibtsnicht", target_id: "x" }, names)).toBe("gibtsnicht · x");
  });

  it("Datumsfeld richtet sich nach der Sprache und System-Auslöser stehen auf Deutsch", async () => {
    const urls: string[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === "string" ? input : input.toString();
      urls.push(url);
      const path = url.replace(/^\/api\/v1/, "").split("?")[0];
      if (path === "/audit") return new Response(JSON.stringify([entry({ id: "a9", actor_type: "system", actor_id: "demo-mode", action: "system.demo.seeded" })]), { status: 200 });
      if (path === "/users" || path === "/hosts" || path === "/extensions") return new Response(JSON.stringify([]), { status: 200 });
      throw new Error(`Unerwarteter Fetch: ${url}`);
    }));
    const view = render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><MemoryRouter><AuditSettings /></MemoryRouter></QueryClientProvider>);
    expect(await screen.findByText("System · Demo-Modus")).toBeInTheDocument();
    expect(document.body.textContent).not.toContain("demo-mode");
    const since = screen.getByLabelText("Seit") as HTMLInputElement;
    expect(since.type).toBe("text");
    expect(since.placeholder).toBe("TT.MM.JJJJ");
    fireEvent.change(since, { target: { value: "09.12.2026" } });
    await waitFor(() => expect(urls.some((u) => u.includes("since=2026-12-09T00%3A00%3A00.000Z"))).toBe(true));
    expect(parseLocaleDate("12/09/2026", "en")).toBe("2026-12-09");
    expect(parseLocaleDate("09.12.2026", "de")).toBe("2026-12-09");
    expect(parseLocaleDate("31.02.2026", "de")).toBeNull();
    view.unmount();

    useAuthStore.setState({
      user: { ...useAuthStore.getState().user!, locale: "en" },
    });
    render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><MemoryRouter><AuditSettings /></MemoryRouter></QueryClientProvider>);
    expect((await screen.findByLabelText("Seit") as HTMLInputElement).placeholder).toBe("MM/DD/YYYY");
  });
});

describe("System: Zeit & Protokoll", () => {
  beforeEach(() => {
    window.__nodvardDeck ??= {} as Window["__nodvardDeck"];
    setDeckTimezone(null);
    // Nur das Recht dieser Karte: die Karte „Sicherung“ (system.read) hat eigene Tests.
    setUser(["settings.write"]);
  });

  // Eine Zone, die sicher nicht die des Geräts ist -- sonst gäbe es keinen Vorschlag.
  const SAVED = browserTimeZone() === "Asia/Tokyo" ? "Europe/Berlin" : "Asia/Tokyo";
  const settingsRows = () => [
    { key: "autonomy.mode", value: "propose" },
    { key: "system.timezone", value: SAVED },
    { key: "audit.retention_days", value: 90 },
    { key: "jobs.run_retention_days", value: 30 },
    { key: "notifications.retention_days", value: 180 },
  ];

  it("zeigt die gespeicherten Werte und speichert Zone und Aufbewahrung", async () => {
    const calls = mockApi({
      "GET /settings": settingsRows,
      "PUT /settings/system.timezone": (_m, body) => ({ key: "system.timezone", value: (body as { value: string }).value }),
      "PUT /settings/audit.retention_days": (_m, body) => ({ key: "audit.retention_days", value: (body as { value: number }).value }),
    });
    render(<SystemSettings />);
    expect(await screen.findByText("Zeit & Protokoll")).toBeInTheDocument();
    expect(screen.getByDisplayValue("90")).toBeInTheDocument();
    expect(screen.queryByRole("listbox", { name: "Zeitzonen" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Zeitzone ändern" }));
    expect(within(screen.getByRole("listbox", { name: "Zeitzonen" })).getByRole("option", { selected: true })).toHaveTextContent(SAVED);

    fireEvent.change(screen.getByLabelText("Zeitzone suchen"), { target: { value: "new york" } });
    const options = within(screen.getByRole("listbox", { name: "Zeitzonen" })).getAllByRole("option");
    expect(options).toHaveLength(1);
    expect(options[0].textContent).toMatch(/^America\/New_York/);
    fireEvent.click(within(options[0]).getByRole("button"));
    expect(screen.getByText("nicht gespeichert")).toBeInTheDocument();
    expect(screen.queryByRole("listbox", { name: "Zeitzonen" })).toBeNull();

    fireEvent.change(screen.getByLabelText("Protokoll aufbewahren (Tage)"), { target: { value: "365" } });
    fireEvent.click(screen.getByRole("button", { name: "Speichern" }));
    await screen.findByText("Gespeichert.");

    expect(calls.filter((c) => c.method === "PUT").map((c) => [c.path, c.body])).toEqual([
      ["/settings/system.timezone", { value: "America/New_York" }],
      ["/settings/audit.retention_days", { value: 365 }],
    ]);
    // Die Zeitplan-Wähler rechnen sofort in der neuen Zone.
    expect(getDeckTimezone()).toBe("America/New_York");
    expect(screen.getByRole("button", { name: "Speichern" })).toBeDisabled();
  });

  it("speichert nur, was sich geändert hat", async () => {
    const calls = mockApi({
      "GET /settings": settingsRows,
      "PUT /settings/audit.retention_days": () => ({}),
    });
    render(<SystemSettings />);
    const save = await screen.findByRole("button", { name: "Speichern" });
    expect(save).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Protokoll aufbewahren (Tage)"), { target: { value: "30" } });
    fireEvent.click(save);
    await screen.findByText("Gespeichert.");
    expect(calls.filter((c) => c.method === "PUT").map((c) => c.path)).toEqual(["/settings/audit.retention_days"]);
    expect(getDeckTimezone()).toBeNull();
  });

  it("lässt nur 7 bis 3650 Tage zu", async () => {
    const calls = mockApi({ "GET /settings": settingsRows });
    render(<SystemSettings />);
    const input = await screen.findByLabelText("Protokoll aufbewahren (Tage)");
    for (const bad of ["6", "3651", "", "abc", "12,5"]) {
      fireEvent.change(input, { target: { value: bad } });
      expect(screen.getByRole("alert")).toHaveTextContent("zwischen 7 und 3650");
      expect(screen.getByRole("button", { name: "Speichern" })).toBeDisabled();
    }
    for (const good of ["7", "3650"]) {
      fireEvent.change(input, { target: { value: good } });
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Speichern" })).toBeEnabled();
    }
    expect(calls.some((c) => c.method === "PUT")).toBe(false);
  });

  it("zeigt den Job-Verlauf neben dem Protokoll und speichert ihn einzeln", async () => {
    const calls = mockApi({
      "GET /settings": () => settingsRows().map((r) => (r.key === "jobs.run_retention_days" ? { ...r, value: 45 } : r)),
      "PUT /settings/jobs.run_retention_days": (_m, body) => ({ key: "jobs.run_retention_days", value: (body as { value: number }).value }),
    });
    render(<SystemSettings />);
    const runs = (await screen.findByLabelText("Job-Verlauf aufbewahren (Tage)")) as HTMLInputElement;
    expect(runs.value).toBe("45");
    expect(screen.getByLabelText("Protokoll aufbewahren (Tage)")).toHaveValue(90);
    expect(screen.getByText(/Ältere Läufe der Zeitpläne/)).toHaveTextContent(/Zwischen 1 und 3650 Tagen/);
    expect(screen.getByRole("button", { name: "Speichern" })).toBeDisabled();

    fireEvent.change(runs, { target: { value: "7" } });
    fireEvent.click(screen.getByRole("button", { name: "Speichern" }));
    await screen.findByText("Gespeichert.");

    expect(calls.filter((c) => c.method === "PUT").map((c) => [c.path, c.body])).toEqual([
      ["/settings/jobs.run_retention_days", { value: 7 }],
    ]);
    expect(screen.getByRole("button", { name: "Speichern" })).toBeDisabled();
  });

  it("nimmt 30 Tage an, wenn der Server den Job-Verlauf noch nicht meldet", async () => {
    mockApi({ "GET /settings": () => settingsRows().filter((r) => r.key !== "jobs.run_retention_days") });
    render(<SystemSettings />);
    expect(await screen.findByLabelText("Job-Verlauf aufbewahren (Tage)")).toHaveValue(30);
    expect(screen.getByRole("button", { name: "Speichern" })).toBeDisabled();
  });

  it("lässt beim Job-Verlauf nur 1 bis 3650 Tage zu", async () => {
    const calls = mockApi({ "GET /settings": settingsRows });
    render(<SystemSettings />);
    const input = await screen.findByLabelText("Job-Verlauf aufbewahren (Tage)");
    for (const bad of ["0", "3651", "", "abc", "1,5", "-3"]) {
      fireEvent.change(input, { target: { value: bad } });
      expect(screen.getByRole("alert")).toHaveTextContent("zwischen 1 und 3650");
      expect(input).toHaveAttribute("aria-invalid", "true");
      expect(screen.getByRole("button", { name: "Speichern" })).toBeDisabled();
    }
    for (const good of ["1", "3650"]) {
      fireEvent.change(input, { target: { value: good } });
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Speichern" })).toBeEnabled();
    }
    expect(calls.some((c) => c.method === "PUT")).toBe(false);
  });

  it("speichert Protokoll und Job-Verlauf zusammen, ein Fehler beim zweiten merkt sich das erste", async () => {
    const puts: string[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input).replace(/^\/api\/v1/, "");
      if (path === "/settings") return new Response(JSON.stringify(settingsRows()), { status: 200 });
      puts.push(`${init?.method ?? "GET"} ${path}`);
      if (path === "/settings/audit.retention_days") return new Response(JSON.stringify({}), { status: 200 });
      return new Response(JSON.stringify({ detail: "jobs.run_retention_days muss zwischen 1 und 3650 Tagen liegen." }), { status: 422 });
    }));
    render(<SystemSettings />);
    fireEvent.change(await screen.findByLabelText("Protokoll aufbewahren (Tage)"), { target: { value: "120" } });
    fireEvent.change(screen.getByLabelText("Job-Verlauf aufbewahren (Tage)"), { target: { value: "10" } });
    fireEvent.click(screen.getByRole("button", { name: "Speichern" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("jobs.run_retention_days muss zwischen 1 und 3650");
    expect(puts).toEqual(["PUT /settings/audit.retention_days", "PUT /settings/jobs.run_retention_days"]);
    // Erneut speichern: das Protokoll ist schon gespeichert und geht nicht noch einmal raus.
    fireEvent.click(screen.getByRole("button", { name: "Speichern" }));
    await waitFor(() => expect(puts).toHaveLength(3));
    expect(puts[2]).toBe("PUT /settings/jobs.run_retention_days");
  });

  it("zeigt die Meldungen als dritte Zahl und speichert sie einzeln", async () => {
    const calls = mockApi({
      "GET /settings": settingsRows,
      "PUT /settings/notifications.retention_days": (_m, body) => ({
        key: "notifications.retention_days", value: (body as { value: number }).value,
      }),
    });
    render(<SystemSettings />);
    const notes = (await screen.findByLabelText("Meldungen aufbewahren (Tage)")) as HTMLInputElement;
    expect(notes.value).toBe("180");
    expect(screen.getByLabelText("Protokoll aufbewahren (Tage)")).toHaveValue(90);
    expect(screen.getByLabelText("Job-Verlauf aufbewahren (Tage)")).toHaveValue(30);
    expect(screen.getByText(/Ältere Meldungen werden jede Nacht gelöscht, nur ungelesene kritische bleiben stehen\./)).toHaveTextContent(
      "Zwischen 1 und 3650 Tagen.",
    );
    expect(screen.getByRole("button", { name: "Speichern" })).toBeDisabled();

    fireEvent.change(notes, { target: { value: "14" } });
    fireEvent.click(screen.getByRole("button", { name: "Speichern" }));
    await screen.findByText("Gespeichert.");

    expect(calls.filter((c) => c.method === "PUT").map((c) => [c.path, c.body])).toEqual([
      ["/settings/notifications.retention_days", { value: 14 }],
    ]);
    expect(screen.getByRole("button", { name: "Speichern" })).toBeDisabled();
  });

  it("nimmt 90 Tage an, wenn der Server die Meldungen noch nicht meldet", async () => {
    mockApi({ "GET /settings": () => settingsRows().filter((r) => r.key !== "notifications.retention_days") });
    render(<SystemSettings />);
    expect(await screen.findByLabelText("Meldungen aufbewahren (Tage)")).toHaveValue(90);
    expect(screen.getByRole("button", { name: "Speichern" })).toBeDisabled();
  });

  it("lässt bei den Meldungen nur 1 bis 3650 Tage zu", async () => {
    const calls = mockApi({ "GET /settings": settingsRows });
    render(<SystemSettings />);
    const input = await screen.findByLabelText("Meldungen aufbewahren (Tage)");
    for (const bad of ["0", "3651", "", "abc", "1,5", "-3"]) {
      fireEvent.change(input, { target: { value: bad } });
      expect(screen.getByRole("alert")).toHaveTextContent("zwischen 1 und 3650");
      expect(input).toHaveAttribute("aria-invalid", "true");
      expect(screen.getByRole("button", { name: "Speichern" })).toBeDisabled();
    }
    for (const good of ["1", "3650"]) {
      fireEvent.change(input, { target: { value: good } });
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Speichern" })).toBeEnabled();
    }
    expect(calls.some((c) => c.method === "PUT")).toBe(false);
  });

  it("zeigt den Fehler des Servers bei den Meldungen je Feld und merkt sich, was schon gespeichert ist", async () => {
    const puts: string[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input).replace(/^\/api\/v1/, "");
      if (path === "/settings") return new Response(JSON.stringify(settingsRows()), { status: 200 });
      puts.push(`${init?.method ?? "GET"} ${path}`);
      if (path === "/settings/notifications.retention_days") {
        return new Response(JSON.stringify({ detail: "notifications.retention_days muss zwischen 1 und 3650 Tagen liegen." }), { status: 422 });
      }
      return new Response(JSON.stringify({}), { status: 200 });
    }));
    render(<SystemSettings />);
    fireEvent.change(await screen.findByLabelText("Protokoll aufbewahren (Tage)"), { target: { value: "120" } });
    fireEvent.change(screen.getByLabelText("Job-Verlauf aufbewahren (Tage)"), { target: { value: "10" } });
    fireEvent.change(screen.getByLabelText("Meldungen aufbewahren (Tage)"), { target: { value: "30" } });
    fireEvent.click(screen.getByRole("button", { name: "Speichern" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("notifications.retention_days muss zwischen 1 und 3650");
    expect(puts).toEqual([
      "PUT /settings/audit.retention_days", "PUT /settings/jobs.run_retention_days", "PUT /settings/notifications.retention_days",
    ]);
    // Erneut speichern: Protokoll und Job-Verlauf sind schon gespeichert und gehen nicht noch einmal raus.
    fireEvent.click(screen.getByRole("button", { name: "Speichern" }));
    await waitFor(() => expect(puts).toHaveLength(4));
    expect(puts[3]).toBe("PUT /settings/notifications.retention_days");
  });

  it("schlägt die Zone des Geräts vor", async () => {
    mockApi({ "GET /settings": settingsRows });
    render(<SystemSettings />);
    const hint = (await screen.findByText(/Dieses Gerät steht in/)).closest("p")!;
    expect(hint).toHaveTextContent(browserTimeZone());
    fireEvent.click(within(hint).getByRole("button", { name: "Diese Zone übernehmen" }));
    expect(screen.getByText("nicht gespeichert")).toBeInTheDocument();
    expect(screen.queryByText(/Dieses Gerät steht in/)).not.toBeInTheDocument();
  });

  it("zeigt einen Fehler des Servers und merkt sich, was schon gespeichert ist", async () => {
    const fn = vi.fn(async (input: RequestInfo | URL) => {
      const path = String(input).replace(/^\/api\/v1/, "");
      if (path === "/settings") return new Response(JSON.stringify(settingsRows()), { status: 200 });
      if (path === "/settings/system.timezone") return new Response(JSON.stringify({}), { status: 200 });
      return new Response(JSON.stringify({ detail: "audit.retention_days muss zwischen 7 und 3650 Tagen liegen." }), { status: 422 });
    });
    vi.stubGlobal("fetch", fn);
    render(<SystemSettings />);
    fireEvent.click(await screen.findByRole("button", { name: "Diese Zone übernehmen" }));
    fireEvent.change(screen.getByLabelText("Protokoll aufbewahren (Tage)"), { target: { value: "400" } });
    fireEvent.click(screen.getByRole("button", { name: "Speichern" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("muss zwischen 7 und 3650");
    expect(getDeckTimezone()).toBe(browserTimeZone());
  });

  it("Zonensuche: findet ohne Rücksicht auf Groß-/Kleinschreibung und Unterstriche", () => {
    const zones = timezoneOptions(["Mars/Olympus"]);
    expect(zones).toContain("UTC");
    expect(zones).toContain("Europe/Berlin");
    expect(zones).toContain("Mars/Olympus");
    expect(filterTimezones(zones, "BERLIN")).toContain("Europe/Berlin");
    expect(filterTimezones(zones, "america new york")).toEqual(["America/New_York"]);
    expect(filterTimezones(zones, "  ")).toHaveLength(zones.length);
    expect(filterTimezones(zones, "gibt-es-nicht")).toEqual([]);
  });
});
