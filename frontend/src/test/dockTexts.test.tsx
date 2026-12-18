import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ActionsPage } from "../routes/ActionsPage";
import { NotificationsPage } from "../routes/NotificationsPage";
import { AppearanceSettings } from "../routes/settings/AppearanceSettings";
import { AuditSettings } from "../routes/settings/AuditSettings";
import { AutomationSettings } from "../routes/settings/AutomationSettings";
import { HostDetailSettings } from "../routes/settings/HostDetailSettings";
import { NotificationSettings } from "../routes/settings/NotificationSettings";
import { SettingsLayout } from "../routes/settings/SettingsLayout";
import { TelemetrySettings } from "../routes/settings/TelemetrySettings";
import { TimeAndLogCard } from "../routes/settings/TimeAndLogCard";
import { UpdateOverview } from "../routes/settings/UpdateOverview";
import { VaultSettings } from "../routes/settings/VaultSettings";
import { AccessPanel } from "../routes/settings/hosts/AccessPanel";
import { useAuthStore } from "../state/auth";
import { useBrandingStore } from "../state/branding";
import { DECK_EDITION, useEditionStore } from "../state/edition";
import { hostFixture } from "./hostsMock";

vi.mock("../lib/ws", () => ({ useWsSubscription: () => undefined }));

const DOCK = {
  ...DECK_EDITION,
  id: "dock",
  product_name: "Nodvard Dock",
  service: "nodvard-dock",
  image: "ghcr.io/nodvard/dock",
  choose_modules: false,
  repo_tools: false,
};

function assertNoDeckLeftovers(text: string, where: string) {
  expect(text, `${where} enthält „Deck“`).not.toMatch(/\bDeck\b/i);
  expect(text, `${where} enthält „Theme“`).not.toMatch(/\bTheme\b/);
  expect(text, `${where} enthält doppelte Bindestriche`).not.toMatch(/\s--\s/);
}

function mockDockApi() {
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    const path = url.replace(/^\/api\/v1/, "").split("?")[0];
    if (path === "/settings/notification-types") {
      return Response.json([
        { id: "deck.backup_failed", label: "Dock-Sicherung fehlgeschlagen" },
        { id: "deck.security_update", label: "Dock-Sicherheitsupdate verfügbar" },
        { id: "host.down", label: "Server nicht erreichbar" },
        { id: "docker.image_updates", label: "Container-Image-Updates verfügbar" },
      ]);
    }
    if (path === "/settings") {
      return Response.json([
        { key: "autonomy.mode", value: "propose" },
        { key: "autonomy.max_risk", value: "low" },
        { key: "security.deny_patterns", value: [] },
        { key: "maintenance.windows", value: [] },
        { key: "notifications.push_types", value: {} },
      ]);
    }
    if (path === "/telemetry") {
      return Response.json({
        choices: { basis: false, nutzung: false, fehler: false },
        blocked: "privacy",
        preview: { schema: 1, id: "dock-id" },
        history: [],
        next_send_at: null,
        pending_deletions: 0,
      });
    }
    if (path === "/actions") return Response.json([]);
    if (path === "/secrets") return Response.json([]);
    if (path === "/hosts") return Response.json([hostFixture()]);
    if (path === "/hosts/h1") return Response.json(hostFixture());
    if (path === "/hosts/h1/credentials") return Response.json([]);
    if (path === "/hosts/h1/known-hosts") return Response.json([]);
    if (path === "/hosts/h1/requirements") return Response.json([]);
    if (path === "/audit") {
      return Response.json([
        {
          id: "a1", ts: "2026-12-09T10:00:00Z", actor_type: "system", actor_id: "demo-mode",
          action: "system.restart.requested", target_type: "system", target_id: null,
          outcome: "success", reason: null, detail: {}, ip: null, user_agent: null,
        },
      ]);
    }
    if (path === "/users") return Response.json([]);
    if (path === "/extensions") return Response.json([{ id: "docker", name: "Docker", state: "enabled" }]);
    if (path === "/ext/docker/image-updates") return Response.json({ data: {}, hosts: { h1: { checked_at: "2026-12-09T10:00:00Z", error: null } } });
    if (path === "/ext/docker/hosts") return Response.json({ hosts: [{ id: "h1", mode: "full" }] });
    if (path === "/notifications") return Response.json([], { headers: { "X-Total-Count": "0", "X-Has-More": "false" } });
    if (path === "/notifications/unread-count") return Response.json({ unread: 0 });
    if (path === "/me") return Response.json({ totp_enabled: false });
    throw new Error(`Unerwarteter Fetch in Dock-Textprüfung: ${path}`);
  }));
}

beforeEach(() => {
  useEditionStore.setState({ edition: DOCK, loaded: true });
  useAuthStore.setState({
    accessToken: "tok",
    status: "authenticated",
    mfaToken: null,
    user: { id: "u1", username: "owner", display_name: "Inhaber", email: null, is_owner: true, locale: "de", permissions: ["*"] },
  });
  useBrandingStore.setState({
    branding: {
      product_name: "Nodvard Dock",
      short_name: "Nodvard Dock",
      logo_url: null,
      favicon_url: null,
      login_subtitle: null,
      support_url: null,
      colors: { accent: "#0ea5e9", accent_strong: "#0369a1", background: "#0b1220", surface: "#111a2b", text: "#e6ebf5" },
    },
    loaded: true,
  });
  mockDockApi();
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  useEditionStore.setState({ edition: DECK_EDITION, loaded: false });
});

describe("EDITION=dock: sichtbare Texte ohne Deck-Reste und ohne rohe englische Prioritäten", () => {
  it("aktualisiert den Produktnamen in Darstellung und Zugängen, sobald die Ausgabe feststeht", () => {
    useEditionStore.setState({ edition: DECK_EDITION, loaded: false });
    const client = new QueryClient();
    render(
      <QueryClientProvider client={client}>
        <AppearanceSettings />
        <AccessPanel host={hostFixture()} credentials={[]} />
      </QueryClientProvider>,
    );
    expect(screen.getByText(/^Wie Nodvard Deck aussieht/)).toBeInTheDocument();
    expect(screen.getByText(/Nodvard Deck erzeugt einen eigenen Schlüssel/)).toBeInTheDocument();
    act(() => useEditionStore.setState({ edition: DOCK, loaded: true }));
    expect(screen.getByText(/^Wie Nodvard Dock aussieht/)).toBeInTheDocument();
    expect(screen.getByText(/Nodvard Dock erzeugt einen eigenen Schlüssel/)).toBeInTheDocument();
  });

  it("Einstellungen, Benachrichtigungen, Nutzungsdaten, Automatik, Aktionen, Tresor, Server-Detail, Protokoll, Darstellung und Updates", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });

    const cases: [string, () => Promise<void>][] = [
      ["SettingsLayout", async () => {
        render(<MemoryRouter initialEntries={["/settings/account"]}><SettingsLayout /></MemoryRouter>);
        await screen.findByText("Über Nodvard Dock");
      }],
      ["NotificationSettings", async () => {
        render(<NotificationSettings />);
        await screen.findByRole("table", { name: "Meldungsarten" });
        const text = document.body.textContent ?? "";
        expect(text).not.toMatch(/\b(min|low|default|high|urgent)\b/i);
      }],
      ["TelemetrySettings", async () => {
        render(<TelemetrySettings />);
        await screen.findByLabelText("JSON-Vorschau");
      }],
      ["AutomationSettings", async () => {
        render(<AutomationSettings />);
        expect(await screen.findByRole("button", { name: /^Hoch/ })).toHaveTextContent("Container und Volumes löschen");
        expect(screen.getByRole("button", { name: /^Mittel/ })).toHaveTextContent("Images herunterladen");
        expect(screen.getByRole("button", { name: /^Kritisch/ })).not.toHaveTextContent(/löschen/i);
        expect(document.body.textContent).not.toContain("Gäste aus Sicherungen");
      }],
      ["ActionsPage", async () => {
        render(<MemoryRouter><ActionsPage /></MemoryRouter>);
        await screen.findByTestId("actions-empty");
        expect(document.body.textContent).not.toMatch(/Skripte|Nodvard Shield|Nodvard KI|Container-Wache/);
      }],
      ["VaultSettings", async () => {
        render(<MemoryRouter><VaultSettings /></MemoryRouter>);
        await screen.findByTestId("vault-empty");
      }],
      ["HostDetailSettings", async () => {
        render(
          <QueryClientProvider client={client}>
            <MemoryRouter initialEntries={["/settings/hosts/h1"]}>
              <Routes><Route path="/settings/hosts/:hostId" element={<HostDetailSettings />} /></Routes>
            </MemoryRouter>
          </QueryClientProvider>,
        );
        await screen.findByRole("link", { name: "Container anzeigen" });
      }],
      ["AuditSettings", async () => {
        render(
          <QueryClientProvider client={client}>
            <MemoryRouter><AuditSettings /></MemoryRouter>
          </QueryClientProvider>,
        );
        await screen.findByText("Neustart von Nodvard Dock angefordert");
        expect(document.body.textContent).toContain("System · Demo-Modus");
        expect(document.body.textContent).not.toContain("demo-mode");
      }],
      ["AppearanceSettings", async () => {
        render(<AppearanceSettings />);
        await screen.findByRole("radiogroup", { name: "Farbschema" });
      }],
      ["UpdateOverview", async () => {
        render(
          <UpdateOverview
            deck={{
              current: "0.15.2", latest: null, available: false, channel: "stable", enabled: true,
              checked_at: "2026-12-09T10:00:00Z", source: "cache", official_image: true,
              official_image_name: "ghcr.io/nodvard/dock", helper: false,
            }}
          />,
        );
        await screen.findByText("Keine Dock-Updates", { exact: false });
      }],
      ["TimeAndLogCard", async () => {
        render(<TimeAndLogCard settings={[{ key: "system.timezone", value: "Europe/Berlin" }]} />);
        await screen.findByText("Zeit & Protokoll");
        expect(document.body.textContent).not.toContain("Morgen-Briefing");
      }],
      ["NotificationsPage", async () => {
        render(
          <QueryClientProvider client={client}>
            <MemoryRouter><NotificationsPage /></MemoryRouter>
          </QueryClientProvider>,
        );
        await screen.findByText(/Noch keine Meldungen/);
        expect(document.body.textContent).not.toContain("Lageberichte");
      }],
    ];

    for (const [name, mount] of cases) {
      await mount();
      assertNoDeckLeftovers(document.body.textContent ?? "", name);
      cleanup();
    }
  });
});
