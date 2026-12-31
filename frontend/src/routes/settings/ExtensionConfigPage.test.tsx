import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, RouterProvider, Routes, createMemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { GlobalDialogs } from "../../components/GlobalDialogs";
import { guideUrl } from "../../lib/docs";
import { useAuthStore } from "../../state/auth";
import { useDialogsStore } from "../../state/dialogs";
import { DECK_EDITION, resetEditionStore, useEditionStore } from "../../state/edition";
import { ExtensionConfigPage } from "./ExtensionConfigPage";
import { ExtensionsSettings } from "./ExtensionsSettings";

type Call = { method: string; url: string; body: unknown };
type Handler = (body: unknown, url: string) => unknown;

/** Antwortet nach "METHODE /pfad" (ohne Query); `Response`-Objekte gehen unverändert durch, ein Promise wird abgewartet. */
function mockApi(routes: Record<string, Handler>) {
  const calls: Call[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = (typeof input === "string" ? input : input.toString()).replace(/^\/api\/v1/, "");
    const method = init?.method ?? "GET";
    const body = typeof init?.body === "string" ? JSON.parse(init.body) : undefined;
    calls.push({ method, url, body });
    const handler = routes[`${method} ${url.split("?")[0]}`];
    if (!handler) throw new Error(`Unerwarteter Fetch: ${method} ${url}`);
    const result = await handler(body, url);
    if (result instanceof Response) return result;
    return result === undefined ? new Response(null, { status: 204 }) : new Response(JSON.stringify(result), { status: 200 });
  }));
  return calls;
}

const fail = (status: number, detail: string) => new Response(JSON.stringify({ detail }), { status });

beforeEach(() => {
  useAuthStore.setState({
    accessToken: "tok", status: "authenticated", mfaToken: null,
    user: { id: "u1", username: "nico", display_name: "Nico", email: null, is_owner: true, locale: "de", permissions: ["*"] },
  });
});

const SCHEMA = {
  type: "object",
  properties: {
    server_url: { type: "string", title: "Server", pattern: "^https?://\\S+$", "x-pattern-message": "Die Adresse muss mit http:// beginnen." },
    topic: { type: "string", title: "Thema" },
  },
  required: ["server_url", "topic"],
  "x-test-message": true,
  "x-secrets": [
    { label: "tok", title: "Zugriffstoken (optional)", optional: true },
    { label: "pw", title: "Passwort" },
  ],
};

function ext(extra: object = {}) {
  return { id: "demo", name: "Demo", description: null, icon: "server", state: "enabled", version: "1", ...extra };
}

function settings(secretState: Record<string, boolean> = {}, values: object = { server_url: "https://x", topic: "t" }) {
  return {
    schema: SCHEMA, values,
    secrets: [
      { label: "tok", title: "Zugriffstoken (optional)", description: null, item: null, is_set: secretState.tok ?? false, optional: true },
      { label: "pw", title: "Passwort", description: null, item: null, is_set: secretState.pw ?? false },
    ],
  };
}

function renderConfig(extId = "demo") {
  return render(
    <MemoryRouter initialEntries={[`/settings/extensions/${extId}`]}>
      <Routes><Route path="/settings/extensions/:extId" element={<><ExtensionConfigPage /><GlobalDialogs /></>} /></Routes>
    </MemoryRouter>,
  );
}

const initialValues = { server_url: "https://x", topic: "t" };
const newServer = "https://new.example";
const targetConflict = "Das Ziel für diese Zugangsdaten wurde geändert. Bitte die Seite neu laden.";

// SHA-256 der Zielbindung für die beiden Adressen.
const targetRevisions: Record<string, string> = {
  [initialValues.server_url]: "21898f3ea8fc505bdf9f112b931fed342015964aaecd453c137c9c389fc29b98",
  [newServer]: "c5a773f943b51f59acbefe01c913cd24e8c9d26d14912f3e33670c597bdfd883",
};

function boundPasswordSettings(values: typeof initialValues, passwordSet: boolean, passwordCleared = false) {
  const data = settings({ pw: passwordSet }, values);
  return {
    ...data,
    schema: {
      ...SCHEMA,
      "x-secrets": SCHEMA["x-secrets"].map((slot) => slot.label === "pw" ? { ...slot, "x-secret-bound-to": ["server_url"] } : slot),
    },
    secrets: data.secrets.map((slot) => slot.label === "pw"
      ? { ...slot, target_revision: targetRevisions[values.server_url] }
      : slot),
    secrets_cleared: passwordCleared ? ["pw"] : [],
  };
}

function passwordConfirmationRequired() {
  return new Response(JSON.stringify({ detail: "Passwort?", code: "confirm_required", two_factor: false }), { status: 403 });
}

async function confirmWithPassword() {
  const dialog = await screen.findByTestId("identity-dialog");
  fireEvent.change(within(dialog).getByLabelText("Aktuelles Passwort"), { target: { value: "testpasswort" } });
  fireEvent.click(within(dialog).getByRole("button", { name: "Bestätigen" }));
}

it("behält die gespeicherten Einstellungen bei einer verspäteten Passwortantwort", async () => {
  const pendingPassword = held();
  let storedValues = initialValues;
  let passwordSet = false;
  const calls = mockApi({
    "GET /extensions/demo": () => ext(),
    "GET /extensions/demo/settings": () => boundPasswordSettings(storedValues, passwordSet),
    "PUT /extensions/demo/secrets": (body) => {
      if ((body as { target_revision: string }).target_revision !== targetRevisions[storedValues.server_url]) {
        return fail(409, targetConflict);
      }
      passwordSet = true;
      return pendingPassword.promise;
    },
    "PUT /extensions/demo/settings": (body) => {
      const { values, current_password } = body as { values: Partial<typeof initialValues>; current_password?: string };
      const merged = { ...storedValues, ...values };
      const cleared = passwordSet && merged.server_url !== storedValues.server_url;
      if (cleared && !current_password) return passwordConfirmationRequired();
      if (cleared) passwordSet = false;
      storedValues = merged;
      return boundPasswordSettings(storedValues, passwordSet, cleared);
    },
  });
  renderConfig();

  const row = await screen.findByTestId("secret-pw");
  fireEvent.change(within(row).getByLabelText("Passwort"), { target: { value: "testpasswort" } });
  fireEvent.click(within(row).getByRole("button", { name: "Speichern" }));
  await waitFor(() => expect(calls.find((call) => call.url === "/extensions/demo/secrets")?.body)
    .toMatchObject({ label: "pw", target_revision: targetRevisions[initialValues.server_url] }));

  const server = screen.getByLabelText(/^Server/);
  fireEvent.change(server, { target: { value: newServer } });
  const save = screen.getAllByRole("button", { name: "Speichern" })[0];
  fireEvent.click(save);
  await confirmWithPassword();
  await screen.findByText(/Einstellungen gespeichert.*Zugangsdaten gelöscht: Passwort/);
  expect(save).toBeDisabled();

  await releaseNow(pendingPassword, undefined);
  expect(server).toHaveValue(newServer);
  expect(save).toBeDisabled();
  expect(within(screen.getByTestId("secret-pw")).getByText("Fehlt")).toBeInTheDocument();
});

describe("Anleitung zur Erweiterung", () => {
  it.each([["proxmox", "42-proxmox-verbinden"], ["ntfy", "5-push-nachrichten-ntfy"]])("%s: Link zum passenden Abschnitt der Anleitung", async (id, anchor) => {
    mockApi({
      [`GET /extensions/${id}`]: () => ext({ id, name: "Das Modul" }),
      [`GET /extensions/${id}/settings`]: () => settings(),
    });
    renderConfig(id);
    const link = await screen.findByTestId("extension-guide");
    expect(link).toHaveAttribute("href", `https://github.com/nodvard/deck/blob/main/docs/11-ERST-EINRICHTUNG.md#${anchor}`);
    expect(link.textContent).toContain("Anleitung zu „Das Modul“");
  });

  it("pihole: zeigt „Anleitung zu „Pi-hole““ mit der Adresse aus guideUrl", async () => {
    mockApi({
      "GET /extensions/pihole": () => ext({ id: "pihole", name: "Pi-hole" }),
      "GET /extensions/pihole/settings": () => settings(),
    });
    renderConfig("pihole");
    const link = await screen.findByTestId("extension-guide");
    await waitFor(() => expect(link).toHaveTextContent("Anleitung zu „Pi-hole“"));
    expect(link).toHaveAttribute("href", guideUrl("pihole"));
  });

  it("eine Erweiterung ohne eigenen Abschnitt bekommt keinen Link", async () => {
    mockApi({ "GET /extensions/demo": () => ext(), "GET /extensions/demo/settings": () => settings() });
    renderConfig();
    await screen.findByRole("button", { name: "Verbindung testen" });
    expect(screen.queryByTestId("extension-guide")).toBeNull();
  });
});

describe("Verbindung testen", () => {
  it.each(["/ext/other/test", "/ext/demo/../../settings/test", "/ext/demo/\t..\t/\t..\t/settings/test"])("blockiert eine ungültige Testadresse %s", async (path) => {
    const calls = mockApi({
      "GET /extensions/demo": () => ext(),
      "GET /extensions/demo/settings": () => ({ ...settings(), schema: { ...SCHEMA, "x-connection-test-url": path } }),
    });
    renderConfig();
    expect(await screen.findByRole("button", { name: "Verbindung testen" })).toBeDisabled();
    expect(screen.getByText("Die Testadresse der Erweiterung ist ungültig.")).toBeInTheDocument();
    expect(calls.every((call) => call.method === "GET")).toBe(true);
  });

  it("zeigt ein erfolgreiches Ergebnis grün und fragt den Test-Endpunkt", async () => {
    const calls = mockApi({
      "GET /extensions/demo": () => ext(),
      "GET /extensions/demo/settings": () => settings({ pw: true }),
      "POST /extensions/demo/test": () => ({ ok: true, message: "Verbindung funktioniert.", details: null }),
    });
    renderConfig();
    fireEvent.click(await screen.findByRole("button", { name: "Verbindung testen" }));
    const box = await screen.findByTestId("test-result");
    expect(within(box).getByText("Verbindung funktioniert.")).toBeInTheDocument();
    expect(box.className).toContain("emerald");
    expect(calls.find((c) => c.url === "/extensions/demo/test")?.body).toEqual({ mode: "connection" });
  });

  it("zeigt einen Fehler rot, samt Ergebnis je Verbindung", async () => {
    mockApi({
      "GET /extensions/demo": () => ext(),
      "GET /extensions/demo/settings": () => settings({ pw: true }),
      "POST /extensions/demo/test": () => ({
        ok: false, message: "1 von 2 Verbindungen funktionieren nicht – Einzelheiten unten.",
        details: [
          { name: "pve1", ok: true, message: "Verbindung funktioniert." },
          { name: "pve2", ok: false, message: "Keine Antwort von 10.0.0.2:8006 – Adresse und Port prüfen." },
        ],
      }),
    });
    renderConfig();
    fireEvent.click(await screen.findByRole("button", { name: "Verbindung testen" }));
    const box = await screen.findByTestId("test-result");
    expect(box.className).toContain("red");
    expect(within(box).getByText(/1 von 2 Verbindungen/)).toBeInTheDocument();
    expect(within(box).getByText(/Keine Antwort von 10.0.0.2:8006/)).toBeInTheDocument();
    expect(within(box).getByText(/pve1:/)).toBeInTheDocument();
  });

  it("zeigt Fehler des Servers (z. B. Begrenzung) als rotes Ergebnis", async () => {
    mockApi({
      "GET /extensions/demo": () => ext(),
      "GET /extensions/demo/settings": () => settings({ pw: true }),
      "POST /extensions/demo/test": () => fail(429, "Zu viele Tests hintereinander. Bitte in 1 Minute erneut versuchen."),
    });
    renderConfig();
    fireEvent.click(await screen.findByRole("button", { name: "Verbindung testen" }));
    const box = await screen.findByTestId("test-result");
    expect(box.className).toContain("red");
    expect(within(box).getByText(/Zu viele Tests/)).toBeInTheDocument();
  });

  it("sendet mit „Testnachricht senden“ den Modus message", async () => {
    const calls = mockApi({
      "GET /extensions/demo": () => ext(),
      "GET /extensions/demo/settings": () => settings({ pw: true }),
      "POST /extensions/demo/test": () => ({ ok: true, message: "Testnachricht gesendet – sie sollte gleich auf dem Gerät ankommen." }),
    });
    renderConfig();
    fireEvent.click(await screen.findByRole("button", { name: "Testnachricht senden" }));
    await screen.findByText(/Testnachricht gesendet/);
    expect(calls.find((c) => c.url === "/extensions/demo/test")?.body).toEqual({ mode: "message" });
  });

  it("verlangt erst Speichern, wenn das Formular geändert ist, und erst Einschalten bei ausgeschalteten Modulen", async () => {
    mockApi({
      "GET /extensions/demo": () => ext(),
      "GET /extensions/demo/settings": () => settings({ pw: true }),
    });
    renderConfig();
    const button = await screen.findByRole("button", { name: "Verbindung testen" });
    expect(button).toBeEnabled();
    fireEvent.change(screen.getByLabelText(/^Thema/), { target: { value: "neu" } });
    expect(button).toBeDisabled();
    expect(screen.getByText(/Erst speichern, dann testen/)).toBeInTheDocument();
  });

  it("deaktiviert den Test bei ausgeschalteter Erweiterung", async () => {
    mockApi({
      "GET /extensions/demo": () => ext({ state: "disabled" }),
      "GET /extensions/demo/settings": () => settings(),
    });
    renderConfig();
    await screen.findByText(/Erst die Erweiterung einschalten/);
    expect(screen.getByRole("button", { name: "Verbindung testen" })).toBeDisabled();
  });

  it("zeigt den letzten Test, wenn die Seite neu geöffnet wird", async () => {
    mockApi({
      "GET /extensions/demo": () => ext({ last_test: { ok: false, message: "Zugangsdaten abgelehnt – Benutzername, Token oder Passwort prüfen." } }),
      "GET /extensions/demo/settings": () => settings({ pw: true }),
    });
    renderConfig();
    const box = await screen.findByTestId("test-result");
    expect(box).toHaveTextContent("Letzter Test:");
    expect(box).toHaveTextContent("Zugangsdaten abgelehnt");
  });
});

describe("Einrichtung nötig", () => {
  it("zeigt auf der Einstellungsseite die Gründe", async () => {
    mockApi({
      "GET /extensions/demo": () => ext({ needs_setup: true, setup_reasons: ["„Thema“ ist noch nicht ausgefüllt.", "Zugangsdaten fehlen: Passwort."] }),
      "GET /extensions/demo/settings": () => settings(),
    });
    renderConfig();
    const banner = await screen.findByRole("status");
    expect(banner).toHaveTextContent("Einrichtung nötig");
    expect(banner).toHaveTextContent("Zugangsdaten fehlen: Passwort.");
  });

  it("markiert in der Modul-Liste Module, die Einrichtung brauchen, mit Link zur Einstellungsseite", async () => {
    mockApi({
      "GET /extensions": () => [
        { id: "proxmox", version: "1", state: "enabled", source: "bundled", name: "Proxmox VE", description: null, icon: "server", granted_permissions: [], last_error: null, has_settings: true, needs_setup: true, setup_reasons: ["Zugangsdaten fehlen: API-Token-Geheimnis (pve1).", "Bei „Proxmox-Server“ fehlt noch ein Eintrag.", "Dritter Grund."] },
        { id: "ntfy", version: "1", state: "enabled", source: "bundled", name: "ntfy", description: null, icon: "bell", granted_permissions: [], last_error: null, has_settings: true, needs_setup: false, setup_reasons: [] },
      ],
    });
    render(
      <QueryClientProvider client={new QueryClient()}><MemoryRouter><ExtensionsSettings /></MemoryRouter></QueryClientProvider>,
    );
    const row = await screen.findByTestId("ext-proxmox");
    expect(within(row).getByText("Einrichtung nötig")).toBeInTheDocument();
    expect(within(row).getByText("Zugangsdaten fehlen: API-Token-Geheimnis (pve1).")).toBeInTheDocument();
    expect(within(row).getByText("und 1 weitere")).toBeInTheDocument();
    expect(within(row).getByRole("link", { name: /Jetzt einrichten/ })).toHaveAttribute("href", "/settings/extensions/proxmox");
    const ok = screen.getByTestId("ext-ntfy");
    expect(within(ok).queryByText("Einrichtung nötig")).toBeNull();
    expect(within(ok).getByRole("link", { name: /Konfigurieren/ })).toBeInTheDocument();
  });
});

describe("Zugangsdaten in der Verbindungskarte", () => {
  it("zeigt gesetzt / nicht gesetzt / optional, nie einen Wert", async () => {
    mockApi({
      "GET /extensions/demo": () => ext(),
      "GET /extensions/demo/settings": () => settings({ pw: true }),
    });
    renderConfig();
    const pw = await screen.findByTestId("secret-pw");
    expect(within(pw).getByText("Hinterlegt")).toBeInTheDocument();
    expect(within(pw).getByRole("button", { name: "Ersetzen" })).toBeInTheDocument();
    expect(within(pw).getByRole("button", { name: "Entfernen" })).toBeInTheDocument();
    expect(within(pw).queryByLabelText("Passwort")).toBeNull(); // kein Eingabefeld, solange nichts ersetzt wird
    const tok = screen.getByTestId("secret-tok");
    expect(within(tok).getByText("Nicht gesetzt (optional)")).toBeInTheDocument();
    expect(within(tok).queryByRole("button", { name: "Entfernen" })).toBeNull();
  });

  it("ersetzt ein Geheimnis über das Eingabefeld", async () => {
    const calls = mockApi({
      "GET /extensions/demo": () => ext(),
      "GET /extensions/demo/settings": () => settings({ pw: true }),
      "PUT /extensions/demo/secrets": () => undefined,
    });
    renderConfig();
    const pw = await screen.findByTestId("secret-pw");
    fireEvent.click(within(pw).getByRole("button", { name: "Ersetzen" }));
    fireEvent.change(within(pw).getByLabelText("Passwort"), { target: { value: "neu-geheim" } });
    fireEvent.click(within(pw).getByRole("button", { name: "Ersetzen" }));
    await within(pw).findByText("Ersetzt.");
    expect(calls.find((c) => c.method === "PUT")?.body).toEqual({ label: "pw", value: "neu-geheim" });
    expect(within(pw).getByText("Hinterlegt")).toBeInTheDocument();
    expect(within(pw).queryByLabelText("Passwort")).toBeNull();
  });

  it("speichert Zugangsdaten mit dem Zielstand aus den geladenen Einstellungen", async () => {
    const targetRevision = "a".repeat(64);
    const displayed = settings({ pw: true });
    const calls = mockApi({
      "GET /extensions/demo": () => ext(),
      "GET /extensions/demo/settings": () => ({
        ...displayed, secrets: displayed.secrets.map((slot) => ({ ...slot, target_revision: targetRevision })),
      }),
      "PUT /extensions/demo/secrets": () => new Response(
        JSON.stringify({ detail: "Das Ziel wurde geändert. Bitte die Seite neu laden." }), { status: 409 },
      ),
    });
    renderConfig();
    const pw = await screen.findByTestId("secret-pw");
    fireEvent.click(within(pw).getByRole("button", { name: "Ersetzen" }));
    fireEvent.change(within(pw).getByLabelText("Passwort"), { target: { value: "fixture-value" } });
    fireEvent.click(within(pw).getByRole("button", { name: "Ersetzen" }));
    await within(pw).findByText(/Bitte die Seite neu laden/);
    expect(calls.find((call) => call.method === "PUT")?.body).toEqual({
      label: "pw", value: "fixture-value", target_revision: targetRevision,
    });
  });

  it.each([false, true])("Passwortentwurf nach dem Speichern (Ziel geändert: %s)", async (targetChanged) => {
    const initial = settings();
    const withRevision = (data: ReturnType<typeof settings>, revision: string) => ({
      ...data, secrets: data.secrets.map((slot) => slot.label === "pw" ? { ...slot, target_revision: revision } : slot),
    });
    const oldRevision = "a".repeat(64);
    const savedServer = targetChanged ? "https://new.example" : "https://x";
    const calls = mockApi({
      "GET /extensions/demo": () => ext(),
      "GET /extensions/demo/settings": () => withRevision(initial, oldRevision),
      "PUT /extensions/demo/settings": () => withRevision(
        settings({}, { server_url: savedServer, topic: "neu" }), targetChanged ? "b".repeat(64) : oldRevision,
      ),
    });
    renderConfig();
    fireEvent.change(await screen.findByLabelText("Passwort"), { target: { value: "fixture-value" } });
    fireEvent.change(screen.getByLabelText(/^Thema/), { target: { value: "neu" } });
    fireEvent.click(screen.getAllByRole("button", { name: "Speichern" })[0]);
    await screen.findByText("Einstellungen gespeichert.");

    const row = within(screen.getByTestId("secret-pw"));
    const saveSecret = row.getByRole("button", { name: "Speichern" });
    expect(calls.filter((call) => call.method === "PUT").map((call) => call.body)).toEqual([{ values: { topic: "neu" } }]);
    expect(screen.getByLabelText(/^Server/)).toHaveValue(savedServer);
    expect(row.getByLabelText("Passwort")).toHaveValue(targetChanged ? "" : "fixture-value");
    if (targetChanged) expect(saveSecret).toBeDisabled();
    else expect(saveSecret).toBeEnabled();
  });

  it("ein gespeichertes Geheimnis ersetzt der Kern erst mit dem Passwort aus dem Dialog", async () => {
    const confirmRequired = () => new Response(
      JSON.stringify({ detail: "Hier sind schon Zugangsdaten hinterlegt. Zum Ersetzen bitte das aktuelle Passwort eingeben.", code: "confirm_required", two_factor: true }),
      { status: 403 },
    );
    const calls = mockApi({
      "GET /extensions/demo": () => ext(),
      "GET /extensions/demo/settings": () => settings({ pw: true }),
      "PUT /extensions/demo/secrets": (body) => ((body as { current_password?: string }).current_password ? undefined : confirmRequired()),
    });
    renderConfig();
    const pw = await screen.findByTestId("secret-pw");
    fireEvent.click(within(pw).getByRole("button", { name: "Ersetzen" }));
    fireEvent.change(within(pw).getByLabelText("Passwort"), { target: { value: "neu-geheim" } });
    fireEvent.click(within(pw).getByRole("button", { name: "Ersetzen" }));
    const dialog = await screen.findByTestId("identity-dialog");
    expect(dialog).toHaveTextContent("Zum Ersetzen bitte das aktuelle Passwort eingeben.");
    const confirm = within(dialog).getByRole("button", { name: "Bestätigen" });
    expect(confirm).toBeDisabled();
    fireEvent.change(within(dialog).getByLabelText("Aktuelles Passwort"), { target: { value: "mein-passwort" } });
    expect(confirm).toBeDisabled(); // mit Zwei-Faktor fehlt noch der Code
    fireEvent.change(within(dialog).getByLabelText("Code aus der Authenticator-App"), { target: { value: "123456" } });
    fireEvent.click(confirm);
    await within(pw).findByText("Ersetzt.");
    expect(calls.filter((c) => c.method === "PUT").map((c) => c.body)).toEqual([
      { label: "pw", value: "neu-geheim" },
      { label: "pw", value: "neu-geheim", current_password: "mein-passwort", totp_code: "123456" },
    ]);
  });

  it("bricht man den Passwort-Dialog ab, bleibt das alte Geheimnis", async () => {
    const calls = mockApi({
      "GET /extensions/demo": () => ext(),
      "GET /extensions/demo/settings": () => settings({ pw: true }),
      "PUT /extensions/demo/secrets": () => new Response(JSON.stringify({ detail: "Passwort?", code: "confirm_required", two_factor: false }), { status: 403 }),
    });
    renderConfig();
    const pw = await screen.findByTestId("secret-pw");
    fireEvent.click(within(pw).getByRole("button", { name: "Ersetzen" }));
    fireEvent.change(within(pw).getByLabelText("Passwort"), { target: { value: "neu-geheim" } });
    fireEvent.click(within(pw).getByRole("button", { name: "Ersetzen" }));
    const dialog = await screen.findByTestId("identity-dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "Abbrechen" }));
    await waitFor(() => expect(screen.queryByTestId("identity-dialog")).toBeNull());
    expect(calls.filter((c) => c.method === "PUT")).toHaveLength(1);
    expect(within(pw).queryByText("Ersetzt.")).toBeNull();
  });

  it.each([undefined, "a".repeat(64)])("entfernt ein Geheimnis erst nach Rückfrage (Zielstand: %s)", async (revision) => {
    const displayed = settings({ pw: true });
    const calls = mockApi({
      "GET /extensions/demo": () => ext(),
      "GET /extensions/demo/settings": () => ({
        ...displayed, secrets: displayed.secrets.map((slot) => slot.label === "pw" ? { ...slot, target_revision: revision } : slot),
      }),
      "DELETE /extensions/demo/secrets": () => undefined,
    });
    renderConfig();
    const pw = await screen.findByTestId("secret-pw");
    fireEvent.click(within(pw).getByRole("button", { name: "Entfernen" }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("„Passwort“ wirklich entfernen?");
    expect(calls.some((c) => c.method === "DELETE")).toBe(false);
    fireEvent.click(within(dialog).getByRole("button", { name: "Entfernen" }));
    await within(pw).findByText("Entfernt.");
    const suffix = revision ? `&target_revision=${revision}` : "";
    expect(calls.find((c) => c.method === "DELETE")?.url).toBe(`/extensions/demo/secrets?label=pw${suffix}`);
    expect(within(pw).getByText("Fehlt")).toBeInTheDocument();
    expect(within(pw).getByLabelText("Passwort")).toBeInTheDocument(); // gleich neu eintragbar
  });

  it.each(["gleiches Ziel", "Löschfehler zuerst", "Speicherantwort zuerst"])("hält die Passwortanzeige beim Speichern und Entfernen konsistent (%s)", async (order) => {
    const targetChanged = order !== "gleiches Ziel";
    const saving = held();
    const removing = held();
    let storedValues = initialValues;
    let passwordSet = true;
    let settingsSaved = false;
    const calls = mockApi({
      "GET /extensions/demo": () => ext(),
      "GET /extensions/demo/settings": () => boundPasswordSettings(storedValues, passwordSet),
      "PUT /extensions/demo/settings": (body) => {
        const { values, current_password } = body as { values: Partial<typeof initialValues>; current_password?: string };
        const merged = { ...storedValues, ...values };
        const cleared = passwordSet && merged.server_url !== storedValues.server_url;
        if (cleared && !current_password) return passwordConfirmationRequired();
        if (cleared) passwordSet = false;
        storedValues = merged;
        settingsSaved = true;
        const response = boundPasswordSettings(storedValues, passwordSet, cleared);
        return saving.promise.then(() => response);
      },
      "DELETE /extensions/demo/secrets": (body, url) => {
        const revision = new URLSearchParams(url.split("?")[1]).get("target_revision");
        if (revision?.length !== 64) return fail(422, "Ungültige Zielrevision.");
        if (revision !== targetRevisions[storedValues.server_url]) {
          return removing.promise.then(() => fail(409, targetConflict));
        }
        if (passwordSet && !(body as { current_password?: string } | undefined)?.current_password) {
          return passwordConfirmationRequired();
        }
        passwordSet = false;
        return undefined;
      },
    });
    renderConfig();
    const field = await screen.findByLabelText(targetChanged ? /^Server/ : /^Thema/);
    fireEvent.change(field, { target: { value: targetChanged ? newServer : "neu" } });
    fireEvent.click(screen.getAllByRole("button", { name: "Speichern" })[0]);
    if (targetChanged) await confirmWithPassword();
    await waitFor(() => expect(settingsSaved).toBe(true));

    fireEvent.click(within(screen.getByTestId("secret-pw")).getByRole("button", { name: "Entfernen" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "Entfernen" }));

    if (targetChanged) {
      await waitFor(() => expect(calls.find((call) => call.method === "DELETE")).toBeDefined());
      if (order === "Speicherantwort zuerst") await releaseNow(saving, undefined);
      await releaseNow(removing, undefined);
      await screen.findByText(targetConflict);
    } else {
      await confirmWithPassword();
      await within(screen.getByTestId("secret-pw")).findByText("Fehlt");
    }
    if (order !== "Speicherantwort zuerst") await releaseNow(saving, undefined);

    expect(calls.find((call) => call.method === "DELETE")?.url)
      .toBe(`/extensions/demo/secrets?label=pw&target_revision=${targetRevisions[initialValues.server_url]}`);
    expect(within(screen.getByTestId("secret-pw")).getByText("Fehlt")).toBeInTheDocument();
    if (targetChanged) expect(within(screen.getByTestId("secret-pw")).getByText(targetConflict)).toBeInTheDocument();
    expect(screen.getByText(/Einstellungen gespeichert\./)).toBeInTheDocument();
  });

  it("zeigt den Löschfehler am Zugang und räumt ihn nach dem nächsten erfolgreichen Speichern auf", async () => {
    mockApi({
      "GET /extensions/demo": () => ext(),
      "GET /extensions/demo/settings": () => boundPasswordSettings(initialValues, true),
      "DELETE /extensions/demo/secrets": () => fail(409, targetConflict),
      "PUT /extensions/demo/settings": () => boundPasswordSettings({ ...initialValues, topic: "neu" }, true),
    });
    renderConfig();
    const row = await screen.findByTestId("secret-pw");
    fireEvent.click(within(row).getByRole("button", { name: "Entfernen" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "Entfernen" }));
    await within(row).findByText(targetConflict);

    fireEvent.change(screen.getByLabelText(/^Thema/), { target: { value: "neu" } });
    fireEvent.click(screen.getAllByRole("button", { name: "Speichern" })[0]);
    await screen.findByText("Einstellungen gespeichert.");
    expect(screen.queryByText(targetConflict)).toBeNull();
  });

  it("entfernt nichts, wenn die Rückfrage abgebrochen wird", async () => {
    const calls = mockApi({
      "GET /extensions/demo": () => ext(),
      "GET /extensions/demo/settings": () => settings({ pw: true }),
    });
    renderConfig();
    const pw = await screen.findByTestId("secret-pw");
    fireEvent.click(within(pw).getByRole("button", { name: "Entfernen" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "Abbrechen" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(calls.some((c) => c.method === "DELETE")).toBe(false);
    expect(within(pw).getByText("Hinterlegt")).toBeInTheDocument();
  });
});

describe("Musterprüfung (pattern)", () => {
  it("zeigt die deutsche Meldung und sperrt das Speichern, bis das Muster passt", async () => {
    const calls = mockApi({
      "GET /extensions/demo": () => ext(),
      "GET /extensions/demo/settings": () => settings({ pw: true }),
      "PUT /extensions/demo/settings": (body) => settings({ pw: true }, (body as { values: object }).values),
    });
    renderConfig();
    const field = await screen.findByLabelText(/^Server/);
    fireEvent.change(field, { target: { value: "nas.lan" } });
    expect(await screen.findAllByText("Die Adresse muss mit http:// beginnen.")).not.toHaveLength(0);
    expect(field).toHaveAttribute("aria-invalid", "true");
    expect(screen.getAllByRole("button", { name: "Speichern" })[0]).toBeDisabled();
    expect(calls.some((c) => c.method === "PUT")).toBe(false);

    fireEvent.change(field, { target: { value: "http://nas.lan" } });
    expect(screen.queryByText("Die Adresse muss mit http:// beginnen.")).toBeNull();
    fireEvent.click(screen.getAllByRole("button", { name: "Speichern" })[0]);
    await screen.findByText("Einstellungen gespeichert.");
  });
});

/** Mit echtem Router: Weiterleitungen und Seitenwechsel sind über `router` sichtbar und steuerbar. */
function renderAt(entries: string[]) {
  const router = createMemoryRouter(
    [{ path: "/settings/extensions/:extId", element: <><ExtensionConfigPage /><GlobalDialogs /></> }, { path: "*", element: <p>Liste</p> }],
    { initialEntries: entries, initialIndex: entries.length - 1 },
  );
  render(<RouterProvider router={router} />);
  return router;
}

const where = (router: ReturnType<typeof renderAt>) => router.state.location.pathname + router.state.location.search + router.state.location.hash;

describe("Modul in Dock einschalten", () => {
  const permissions = ["docker.read", "docker.manage"];
  const conflict = "Bitte prüfe und bestätige die aktuellen Modulrechte.";

  beforeEach(() => {
    useEditionStore.setState({
      edition: { ...DECK_EDITION, id: "dock", product_name: "Nodvard Dock", choose_modules: false, repo_tools: false },
      loaded: true,
    });
  });
  afterEach(resetEditionStore);

  function mockModule(pending = permissions, changed?: string[]) {
    let enabled = false;
    const calls = mockApi({
      "GET /extensions/demo": () => enabled ? ext() : ext({ state: "disabled", pending_permissions: pending }),
      "GET /extensions/demo/settings": () => settings(),
      "GET /extensions/other": () => ext({ id: "other", name: "Anderes Modul" }),
      "GET /extensions/other/settings": () => settings(),
      "POST /extensions/demo/enable": (body) => {
        if (changed) {
          pending = changed;
          changed = undefined;
        }
        const confirmed = (body as { confirmed_permissions?: string[] } | undefined)?.confirmed_permissions ?? [];
        if (confirmed.join(",") !== pending.join(",")) return fail(409, conflict);
        enabled = true;
        return ext();
      },
    });
    return () => calls.filter((call) => call.method === "POST").map((call) => call.body);
  }

  async function askForPermissions(rights: string[]) {
    fireEvent.click(await screen.findByRole("button", { name: "Einschalten" }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent(rights.join(", "));
    return within(dialog);
  }

  it("fragt beide offenen Rechte ab und schaltet das Modul mit genau diesen Rechten ein", async () => {
    const posts = mockModule();
    renderConfig();
    const dialog = await askForPermissions(permissions);
    expect(posts()).toEqual([]);
    fireEvent.click(dialog.getByRole("button", { name: "Einschalten" }));
    await screen.findByText("„Demo“ eingeschaltet.");
    expect(posts()).toEqual([{ confirmed_permissions: permissions }]);
    expect(screen.queryByRole("button", { name: "Einschalten" })).toBeNull();
  });

  it("schließt den Dialog beim sofortigen Verlassen der Seite und sendet nichts", async () => {
    const posts = mockModule();
    const router = renderAt(["/settings/extensions/demo"]);
    const button = await screen.findByRole("button", { name: "Einschalten" });

    fireEvent.click(button);
    expect(screen.getByRole("dialog")).toHaveTextContent(permissions.join(", "));
    await act(() => router.navigate("/settings/extensions"));

    expect(screen.getByText("Liste")).toBeInTheDocument();
    expect(useDialogsStore.getState().confirmPending).toBeNull();
    expect(posts()).toEqual([]);
  });

  it("sendet nach Abbruch nichts und bietet das Einschalten erneut an", async () => {
    const posts = mockModule();
    renderConfig();
    const dialog = await askForPermissions(permissions);
    await act(async () => { fireEvent.click(dialog.getByRole("button", { name: "Abbrechen" })); });
    expect(posts()).toEqual([]);
    expect(screen.getByRole("button", { name: "Einschalten" })).toBeEnabled();
  });

  it("zeigt nach 409 die Servermeldung und fragt beim nächsten Klick die aktuellen Rechte ab", async () => {
    const changed = ["docker.logs"];
    const posts = mockModule(permissions, changed);
    renderConfig();
    const first = await askForPermissions(permissions);
    fireEvent.click(first.getByRole("button", { name: "Einschalten" }));
    await screen.findByText(conflict);
    await waitFor(() => expect(screen.getByRole("button", { name: "Einschalten" })).toBeEnabled());
    expect(screen.getByRole("alert")).toHaveTextContent(conflict);
    const second = await askForPermissions(changed);
    expect(second.queryByText(/docker.read|docker.manage/)).toBeNull();
    fireEvent.click(second.getByRole("button", { name: "Einschalten" }));
    await screen.findByText("„Demo“ eingeschaltet.");
    expect(posts()).toEqual([{ confirmed_permissions: permissions }, { confirmed_permissions: changed }]);
  });

  it("schaltet ohne offene Rechte direkt und ohne Body ein", async () => {
    const posts = mockModule([]);
    renderConfig();
    fireEvent.click(await screen.findByRole("button", { name: "Einschalten" }));
    await screen.findByText("„Demo“ eingeschaltet.");
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(posts()).toEqual([undefined]);
  });

  it("fragt nach dem Modulwechsel erst mit den Angaben des neuen Moduls nach den gleichen Rechten", async () => {
    const loading = held();
    const disabled = { state: "disabled", pending_permissions: permissions };
    const other = ext({ ...disabled, id: "other", name: "Anderes Modul" });
    const enabled = ext({ id: other.id, name: other.name });
    let active = false;
    const calls = mockApi({
      "GET /extensions/demo": () => ext(disabled),
      "GET /extensions/demo/settings": () => settings(),
      "GET /extensions/other": () => active ? enabled : loading.promise,
      "GET /extensions/other/settings": () => settings(),
      "POST /extensions/other/enable": () => {
        active = true;
        return enabled;
      },
    });
    const router = renderAt(["/settings/extensions/demo"]);
    await screen.findByRole("button", { name: "Einschalten" });

    await act(() => router.navigate("/settings/extensions/other"));
    const test = await screen.findByRole("button", { name: "Verbindung testen" });
    expect(test).toBeDisabled();
    expect(screen.getByRole("button", { name: "Testnachricht senden" })).toBeDisabled();
    const button = screen.queryByRole("button", { name: "Einschalten" });
    if (button) fireEvent.click(button);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.queryByRole("heading", { name: /Demo/ })).toBeNull();

    await releaseNow(loading, other);
    expect(test).toBeDisabled();
    const dialog = await askForPermissions(permissions);
    expect(dialog.getByText(/Anderes Modul/)).toBeInTheDocument();
    expect(dialog.queryByText(/Demo/)).toBeNull();
    fireEvent.click(dialog.getByRole("button", { name: "Einschalten" }));
    await screen.findByText("„Anderes Modul“ eingeschaltet.");
    expect(test).toBeEnabled();
    expect(calls.filter((call) => call.method === "POST")).toEqual([
      { method: "POST", url: "/extensions/other/enable", body: { confirmed_permissions: permissions } },
    ]);
  });

  it("schließt den offenen Dialog beim Wechsel und ignoriert eine Bestätigung während des Ladens", async () => {
    const loading = held();
    const nextRights = ["docker.logs"];
    const other = ext({ id: "other", name: "Anderes Modul", state: "disabled", pending_permissions: nextRights });
    const calls = mockApi({
      "GET /extensions/demo": () => ext({ state: "disabled", pending_permissions: permissions }),
      "GET /extensions/demo/settings": () => settings(),
      "GET /extensions/other": () => loading.promise,
      "GET /extensions/other/settings": () => settings(),
      "POST /extensions/other/enable": () => ext({ ...other, state: "enabled" }),
    });
    const router = renderAt(["/settings/extensions/demo"]);
    const dialog = await askForPermissions(permissions);
    expect(dialog.getByText(/Demo/)).toBeInTheDocument();
    const confirm = dialog.getByRole("button", { name: "Einschalten" });

    await act(() => router.navigate("/settings/extensions/other"));
    const visibleDialog = screen.queryByRole("dialog");
    await act(async () => { fireEvent.click(confirm); });
    expect(calls.filter((call) => call.method === "POST")).toEqual([]);
    expect(visibleDialog).toBeNull();
    expect(screen.queryByRole("button", { name: "Einschalten" })).toBeNull();

    await releaseNow(loading, other);
    const next = await askForPermissions(nextRights);
    expect(next.getByText(/Anderes Modul/)).toBeInTheDocument();
    expect(next.queryByText(/Demo|docker.read|docker.manage/)).toBeNull();
    await act(async () => { fireEvent.click(next.getByRole("button", { name: "Einschalten" })); });
    await screen.findByText("„Anderes Modul“ eingeschaltet.");
    expect(calls.filter((call) => call.method === "POST")).toEqual([
      { method: "POST", url: "/extensions/other/enable", body: { confirmed_permissions: nextRights } },
    ]);
  });
});

/** Eine Antwort, die erst kommt, wenn der Test sie freigibt. */
function held() {
  let release: (value: unknown) => void = () => {};
  const promise = new Promise<unknown>((resolve) => { release = resolve; });
  return { promise, release };
}

/** Gibt eine zurückgehaltene Antwort frei und lässt alles durchlaufen, was daran hängt. */
async function releaseNow(gate: ReturnType<typeof held>, value: unknown) {
  await act(async () => {
    gate.release(value);
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}

describe("alte Adresse einer umbenannten Erweiterung", () => {
  /** Wie das Backend: unter der alten Kennung kommt dieselbe Erweiterung, `id` ist die heutige. */
  function renamedApi(extra: Record<string, Handler> = {}) {
    const renamed = () => ext({ id: "renamed", name: "Umbenannt", legacy_ids: ["old"] });
    return mockApi({
      "GET /extensions/old": renamed,
      "GET /extensions/old/settings": () => settings({ pw: true }),
      "GET /extensions/renamed": renamed,
      "GET /extensions/renamed/settings": () => settings({ pw: true }),
      "PUT /extensions/renamed/settings": (body) => settings({ pw: true }, (body as { values: object }).values),
      "PUT /extensions/old/settings": () => { throw new Error("Gespeichert wurde über die alte Kennung."); },
      ...extra,
    });
  }

  it("leitet /settings/extensions/<alt> auf die heutige Kennung um und arbeitet danach nur noch mit ihr", async () => {
    const calls = renamedApi();
    const router = renderAt(["/settings/extensions/old?x=1#h"]);

    expect(await screen.findByRole("heading", { name: /Umbenannt/ })).toBeInTheDocument();
    await waitFor(() => expect(where(router)).toBe("/settings/extensions/renamed?x=1#h"));

    // Speichern und Testen laufen mit der heutigen Kennung.
    fireEvent.change(await screen.findByLabelText(/^Thema/), { target: { value: "neu" } });
    fireEvent.click(screen.getAllByRole("button", { name: "Speichern" })[0]);
    await screen.findByText("Einstellungen gespeichert.");
    expect(calls.filter((c) => c.method === "PUT").map((c) => c.url)).toEqual(["/extensions/renamed/settings"]);
  });

  it("ersetzt die alte Adresse im Verlauf: „Zurück“ führt zur Liste, nicht auf die alte Adresse", async () => {
    renamedApi();
    const router = renderAt(["/settings/extensions", "/settings/extensions/old"]);
    await waitFor(() => expect(where(router)).toBe("/settings/extensions/renamed"));

    expect(router.state.historyAction).toBe("REPLACE");
    await router.navigate(-1);
    expect(where(router)).toBe("/settings/extensions");
  });

  it("unter der heutigen Kennung bleibt die Adresse stehen, es gibt keine Weiterleitung", async () => {
    const calls = renamedApi();
    const router = renderAt(["/settings/extensions/renamed"]);
    await screen.findByRole("heading", { name: /Umbenannt/ });

    expect(where(router)).toBe("/settings/extensions/renamed");
    expect(router.state.historyAction).toBe("POP");
    expect(calls.some((c) => c.url.startsWith("/extensions/old"))).toBe(false);
  });

  const RENAMED = ext({ id: "renamed", name: "Umbenannt", legacy_ids: ["old"] });

  it("eine späte Antwort zur alten Kennung holt niemanden von der Seite weg, die er inzwischen geöffnet hat", async () => {
    const gate = held();
    renamedApi({ "GET /extensions/old": () => gate.promise });
    const router = renderAt(["/settings/extensions", "/settings/extensions/old"]);

    fireEvent.click(await screen.findByText(/Alle Erweiterungen/));
    await screen.findByText("Liste");
    await releaseNow(gate, RENAMED);

    expect(where(router)).toBe("/settings/extensions");
    expect(screen.getByText("Liste")).toBeInTheDocument();
  });

  it("nach dem Wechsel auf eine andere Erweiterung bleibt deren Seite stehen, auch wenn die alte Antwort noch kommt", async () => {
    const gate = held();
    renamedApi({
      "GET /extensions/old": () => gate.promise,
      "GET /extensions/demo": () => ext(),
      "GET /extensions/demo/settings": () => settings(),
    });
    const router = renderAt(["/settings/extensions/old"]);

    await act(() => router.navigate("/settings/extensions/demo"));
    await screen.findByRole("heading", { name: /Demo/ });
    await releaseNow(gate, RENAMED);

    expect(where(router)).toBe("/settings/extensions/demo");
    expect(screen.getByRole("heading", { name: /Demo/ })).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: /Umbenannt/ })).toBeNull();
  });

  it("die Weiterleitung nimmt Abfrage und Anker, die beim Eintreffen der Antwort in der Adresse stehen", async () => {
    const gate = held();
    renamedApi({ "GET /extensions/old": () => gate.promise });
    const router = renderAt(["/settings/extensions/old?x=1"]);
    await screen.findByLabelText(/^Thema/);

    await act(() => router.navigate("/settings/extensions/old?x=2#neu"));
    await releaseNow(gate, RENAMED);

    await waitFor(() => expect(where(router)).toBe("/settings/extensions/renamed?x=2#neu"));
  });
});

describe("Antworten, die erst nach einem Wechsel der Erweiterung ankommen", () => {
  const OTHER_VALUES = { server_url: "https://y", topic: "andere" };

  it.each(["aktiv", "Ladefehler", "ausgeschaltet"])("wartet mit Tests und QR-Link auf den Modulstatus (%s)", async (status) => {
    const loading = held();
    const retry = held();
    const state = status === "ausgeschaltet" ? "disabled" : "enabled";
    const other = ext({ id: "other", state });
    const responses = [loading.promise, retry.promise, other];
    const path = "/ext/other/link";
    const calls = mockApi({
      "GET /extensions/demo": () => ext(),
      "GET /extensions/demo/settings": () => settings(),
      "GET /extensions/other": () => responses.shift(),
      "GET /extensions/other/settings": () => ({ ...settings(), schema: { ...SCHEMA, "x-qr-url": path } }),
      [`GET ${path}`]: () => ({ url: "https://example.com" }),
    });
    const router = renderAt(["/settings/extensions/demo"]);
    await screen.findByRole("heading", { name: /Demo/ });
    await act(() => router.navigate("/settings/extensions/other"));
    const test = await screen.findByRole("button", { name: "Verbindung testen" });
    const message = screen.getByRole("button", { name: "Testnachricht senden" });
    const linkCalls = () => calls.filter((call) => call.url === path);
    const expectUnknown = () => {
      expect(linkCalls()).toHaveLength(0);
      expect(test).toBeDisabled();
      expect(message).toBeDisabled();
      expect(screen.queryByText(/Erst die Erweiterung einschalten/)).toBeNull();
      expect(screen.queryByText(/sobald die Erweiterung eingeschaltet ist/)).toBeNull();
    };
    if (status === "aktiv") {
      expectUnknown();
      await releaseNow(loading, other);
    } else {
      await releaseNow(loading, fail(500, "Modulstatus fehlt"));
      expect(screen.getByRole("alert")).toHaveTextContent("Modulstatus fehlt");
      expectUnknown();
      fireEvent.click(screen.getByRole("button", { name: "Erneut versuchen" }));
      expectUnknown();
      await releaseNow(retry, fail(503, "Dienst nicht verfügbar"));
      expect(screen.getByRole("alert")).toHaveTextContent("Dienst nicht verfügbar");
      fireEvent.click(screen.getByRole("button", { name: "Erneut versuchen" }));
      await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
      expect(calls.filter((call) => call.url === "/extensions/other/settings")).toHaveLength(1);
    }

    if (state === "disabled") {
      expect(screen.getByText(/Erst die Erweiterung einschalten/)).toBeInTheDocument();
      expect(screen.getByText(/sobald die Erweiterung eingeschaltet ist/)).toBeInTheDocument();
      expect(test).toBeDisabled();
      expect(message).toBeDisabled();
      expect(linkCalls()).toHaveLength(0);
    } else {
      expect(test).toBeEnabled();
      expect(message).toBeEnabled();
      await screen.findByTestId("qr-link");
      expect(linkCalls()).toHaveLength(1);
    }
  });

  it("behält beim erneuten Abruf des Modulstatus den Entwurf und die Fehlermeldung zu den Einstellungen", async () => {
    let active = false;
    mockApi({
      "GET /extensions/demo": () => active ? ext() : fail(500, "Status fehlt"),
      "GET /extensions/demo/settings": () => settings(),
      "PUT /extensions/demo/settings": () => fail(500, "Speichern fehlgeschlagen"),
    });
    renderConfig();
    fireEvent.change(await screen.findByLabelText(/^Thema/), { target: { value: "Entwurf" } });
    fireEvent.click(screen.getAllByRole("button", { name: "Speichern" })[0]);
    await screen.findByText("Speichern fehlgeschlagen");
    active = true;
    fireEvent.click(screen.getByRole("button", { name: "Erneut versuchen" }));
    await screen.findByRole("heading", { name: /Demo/ });
    expect(screen.getByLabelText(/^Thema/)).toHaveValue("Entwurf");
    expect(screen.getByText("Speichern fehlgeschlagen")).toBeInTheDocument();
    expect(screen.queryByText(/Status fehlt/)).toBeNull();
  });

  it("entfernt das alte Formular beim Wechsel und zeigt es auch bei einem Ladefehler nicht wieder", async () => {
    const loading = held();
    mockApi({
      "GET /extensions/demo": () => ext(),
      "GET /extensions/demo/settings": () => settings(),
      "GET /extensions/missing": () => fail(404, "Modul fehlt"),
      "GET /extensions/missing/settings": () => loading.promise,
    });
    const router = renderAt(["/settings/extensions/demo"]);
    fireEvent.change(await screen.findByLabelText(/^Thema/), { target: { value: "Entwurf" } });
    expect(screen.getAllByRole("button", { name: "Speichern" })[0]).toBeEnabled();

    await act(() => router.navigate("/settings/extensions/missing"));
    expect(screen.queryByLabelText(/^Thema/)).toBeNull();
    expect(screen.getByRole("button", { name: "Speichern" })).toBeDisabled();
    await releaseNow(loading, fail(404, "Modul fehlt"));
    expect(await screen.findByText("Modul fehlt")).toBeInTheDocument();
    expect(screen.getByTestId("load-error")).toHaveTextContent("Modul fehlt");
    expect(screen.queryByLabelText(/^Thema/)).toBeNull();
    expect(screen.queryByTestId("secret-pw")).toBeNull();
    expect(screen.queryByRole("heading", { name: /Demo/ })).toBeNull();
  });

  it("die Einstellungen der vorher offenen Erweiterung überschreiben das Formular nicht", async () => {
    const gate = held();
    mockApi({
      "GET /extensions/demo": () => ext(),
      "GET /extensions/demo/settings": () => gate.promise,
      "GET /extensions/other": () => ext({ id: "other", name: "Andere" }),
      "GET /extensions/other/settings": () => settings({}, OTHER_VALUES),
    });
    const router = renderAt(["/settings/extensions/demo"]);
    await screen.findByRole("heading", { name: /Demo/ });

    await act(() => router.navigate("/settings/extensions/other"));
    await waitFor(() => expect(screen.getByLabelText(/^Thema/)).toHaveValue("andere"));
    await releaseNow(gate, settings());

    expect(screen.getByLabelText(/^Thema/)).toHaveValue("andere");
    expect(screen.getByRole("heading", { name: /Andere/ })).toBeInTheDocument();
  });

  it("ein Speichern, das erst danach fertig wird, ändert die neue Seite nicht und meldet dort nichts", async () => {
    const gate = held();
    const calls = mockApi({
      "GET /extensions/demo": () => ext(),
      "GET /extensions/demo/settings": () => settings(),
      "PUT /extensions/demo/settings": () => gate.promise,
      "GET /extensions/other": () => ext({ id: "other", name: "Andere" }),
      "GET /extensions/other/settings": () => settings({}, OTHER_VALUES),
    });
    const router = renderAt(["/settings/extensions/demo"]);
    fireEvent.change(await screen.findByLabelText(/^Thema/), { target: { value: "neu" } });
    fireEvent.click(screen.getAllByRole("button", { name: "Speichern" })[0]);
    await waitFor(() => expect(calls.some((c) => c.method === "PUT")).toBe(true));

    await act(() => router.navigate("/settings/extensions/other"));
    await waitFor(() => expect(screen.getByLabelText(/^Thema/)).toHaveValue("andere"));
    const before = calls.length;
    await releaseNow(gate, settings({}, { server_url: "https://x", topic: "neu" }));

    expect(screen.getByLabelText(/^Thema/)).toHaveValue("andere");
    expect(screen.queryByText("Einstellungen gespeichert.")).toBeNull();
    expect(screen.getByRole("heading", { name: /Andere/ })).toBeInTheDocument();
    expect(calls.slice(before)).toEqual([]);
  });

  it("Fehler der vorher offenen Erweiterung (Laden oder Speichern) erscheinen nicht auf der neuen Seite", async () => {
    const loading = held();
    const saving = held();
    mockApi({
      "GET /extensions/demo": () => ext(),
      "GET /extensions/demo/settings": () => loading.promise,
      "GET /extensions/other": () => ext({ id: "other", name: "Andere" }),
      "GET /extensions/other/settings": () => settings({}, OTHER_VALUES),
      "PUT /extensions/other/settings": () => saving.promise,
      "GET /extensions/third": () => ext({ id: "third", name: "Dritte" }),
      "GET /extensions/third/settings": () => settings(),
    });
    const router = renderAt(["/settings/extensions/demo"]);
    await screen.findByRole("heading", { name: /Demo/ });

    await act(() => router.navigate("/settings/extensions/other"));
    await waitFor(() => expect(screen.getByLabelText(/^Thema/)).toHaveValue("andere"));
    await releaseNow(loading, fail(500, "Laden ging schief"));
    expect(screen.queryByText(/Laden ging schief/)).toBeNull();

    fireEvent.change(screen.getByLabelText(/^Thema/), { target: { value: "neu" } });
    fireEvent.click(screen.getAllByRole("button", { name: "Speichern" })[0]);
    await act(() => router.navigate("/settings/extensions/third"));
    await waitFor(() => expect(screen.getByLabelText(/^Thema/)).toHaveValue("t"));
    await releaseNow(saving, fail(400, "Speichern ging schief"));
    expect(screen.queryByText(/Speichern ging schief/)).toBeNull();
    expect(screen.getByRole("heading", { name: /Dritte/ })).toBeInTheDocument();
  });
});
