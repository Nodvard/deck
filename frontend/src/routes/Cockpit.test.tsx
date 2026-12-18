import { cardTable, mobileLayout } from "../test/mobileLayout";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import postcss from "postcss";
import tailwindcss from "tailwindcss";

import { previewState, respond } from "../preview/fixtures";
import { useAuthStore } from "../state/auth";
import { Cockpit } from "./Cockpit";

const confirmDialog = vi.hoisted(() => vi.fn(async (..._args: unknown[]) => true));
vi.mock("../state/dialogs", () => ({ confirmDialog, promptDialog: vi.fn(async () => null) }));

/** Dieselben, einem typischen Homelab nachgebildeten Daten wie die Design-Vorschau. */
function mockFetch(overrides: Record<string, unknown> = {}) {
  return vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input.toString();
    const path = url.replace(/^https?:\/\/[^/]+/, "");
    const key = path.replace(/^\/api\/v1/, "");
    const sent = typeof init?.body === "string" ? JSON.parse(init.body) : undefined;
    const body = key in overrides ? overrides[key] : respond(path, init?.method ?? "GET", sent);
    if (body === undefined) throw new Error(`Unerwarteter Fetch: ${path}`);
    return new Response(JSON.stringify(body), { status: 200 });
  });
}

function renderCockpit() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <Cockpit />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

function login(permissions: string[], isOwner = true) {
  useAuthStore.setState({
    accessToken: "tok",
    user: { id: "u1", username: "nico", display_name: "Nico Benks", email: null, is_owner: isOwner, locale: "de", permissions },
    status: "authenticated",
    mfaToken: null,
  });
}

beforeEach(() => {
  login(["*"]);
  previewState.noHosts = false;
  previewState.start = false;
  previewState.firstStepsDismissed = false;
  previewState.demo = false;
  previewState.noApps = false;
  previewState.customApps = null;
  confirmDialog.mockClear();
  confirmDialog.mockImplementation(async () => true);
});

describe("Cockpit", () => {
  it("zeigt Nodvard-OS-Updates und den letzten Versuch bei Knoten und Maschinen", async () => {
    const hosts = respond("/api/v1/hosts", "GET") as Record<string, unknown>[];
    vi.stubGlobal("fetch", mockFetch({
      "/hosts": hosts.map((host) => host.id === "n-pve2" || host.id === "g-docker" ? {
        ...host,
        os_update: {
          current_version: "0.8.1",
          available_update: { version: "0.9.0" },
          last_update_attempt: { at: "2026-12-05T18:42:00Z", result: "failed", version: "0.9.0" },
        },
      } : host),
    }));
    renderCockpit();

    for (const id of ["node-n-pve2", "machine-g-docker"]) {
      const row = await screen.findByTestId(id);
      expect(within(row).getByText("Nodvard OS 0.8.1 · Update 0.9.0 verfügbar")).toBeInTheDocument();
      expect(within(row).getByText("Letzter Update-Versuch: Fehlgeschlagen auf 0.9.0")).toBeInTheDocument();
    }
  });

  it("zeigt die offene Zwei-Faktor-Erinnerung unabhängig von der Karte Erste Schritte", async () => {
    vi.stubGlobal("fetch", mockFetch({
      "/me/preferences": { first_steps_dismissed: true, totp_setup_skipped: true, totp_reminder_dismissed: false },
      "/me": { id: "u1", totp_enabled: false },
    }));
    renderCockpit();
    const reminder = await screen.findByTestId("totp-reminder");
    expect(within(reminder).getByRole("link", { name: "Einstellungen → Mein Konto" })).toHaveAttribute("href", "/settings/account");
    expect(screen.queryByTestId("first-steps")).not.toBeInTheDocument();
  });

  it("Lagebild: sachliche Überschrift ohne Begrüßung, was Aufmerksamkeit braucht, Kennzahlen", async () => {
    vi.stubGlobal("fetch", mockFetch());
    renderCockpit();
    expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("Übersicht");
    await waitFor(() => expect(screen.getByTestId("cockpit-status").textContent).toContain("2 Dinge brauchen deine Aufmerksamkeit"));
    expect(screen.getByTestId("stat-Server").textContent).toContain("3/3");
    expect(screen.getByTestId("stat-Dienste").textContent).toContain("13/14");
    expect(screen.getByTestId("stat-Backups").textContent).toContain("3/5");
    expect(screen.getByTestId("stat-Backups").textContent).toContain("2 noch ohne Lauf");
    expect(screen.getByTestId("stat-Freigaben").textContent).toContain("warten auf dich");
    const attention = screen.getByTestId("attention");
    expect(attention.textContent).toContain("Eine Aktion wartet auf Freigabe");
    expect(attention.textContent).toContain("Speicher local-lvm auf pve2 fast voll: 95 %");
  });

  it("Infrastruktur: Knoten mit Live-Auslastung, Maschinen mit Konsole/Terminal", async () => {
    vi.stubGlobal("fetch", mockFetch());
    renderCockpit();
    const pve2 = await screen.findByTestId("node-n-pve2");
    await waitFor(() => expect(within(pve2).getByRole("img", { name: "CPU 14 %" })).toBeInTheDocument());
    expect(within(pve2).getByRole("img", { name: "RAM 83 %" })).toBeInTheDocument();
    expect(screen.getByTestId("node-n-pve2-uptime").textContent).toBe("10 h 38 min");

    // Name fuehrt auf die Server-Seite (Plesk-Stil) -- Knoten wie Maschinen.
    expect(within(pve2).getByRole("link", { name: "pve2" })).toHaveAttribute("href", "/hosts/n-pve2");
    const valheim = await screen.findByTestId("machine-g-valheim");
    expect(within(valheim).getByRole("link", { name: "game-win" })).toHaveAttribute("href", "/hosts/g-valheim");
    expect(within(valheim).getByRole("link", { name: "Konsole game-win" })).toHaveAttribute("href", "/console/g-valheim");
    await waitFor(() => expect(within(valheim).getByRole("link", { name: "Terminal game-win" })).toHaveAttribute("href", "/terminal?host=g-valheim"));
    // Der Pi hat Messwerte aus dem Verlauf -> Karte wie die Knoten (statt Zeile); weder VM noch Container -> keine Konsole.
    const pi = await screen.findByTestId("server-h-pi");
    expect(screen.queryByTestId("machine-h-pi")).toBeNull();
    expect(within(pi).queryByRole("link", { name: /Konsole/ })).toBeNull();
    await waitFor(() => expect(within(pi).getByRole("link", { name: "Terminal Heimserver" })).toHaveAttribute("href", "/terminal?host=h-pi"));
  });

  it.each([
    ["g-valheim", "game-win"],
    ["g-bastion", "bastion"],
  ])("laufender Gast %s behält mit Messwerten seinen Konsolenlink", async (id, name) => {
    const hosts = (respond("/api/v1/hosts", "GET") as { id: string }[]).map((h) =>
      h.id === id ? { ...h, status: "running", power_state: "running" } : h);
    vi.stubGlobal("fetch", mockFetch({
      "/hosts": hosts,
      "/hosts/metrics/latest": {
        hosts: {
          [id]: {
            cpu: 25, mem: 50, disk: null, mem_used_bytes: 1024 ** 3, mem_total_bytes: 2 * 1024 ** 3,
            disk_used_bytes: null, disk_total_bytes: null, uptime_s: 3600,
            at: new Date().toISOString(), age_s: 8, stale: false,
          },
        },
        stale_after_s: 120,
      },
    }));
    renderCockpit();
    const row = await screen.findByTestId(`server-${id}`);
    expect(within(row).getByRole("img", { name: "CPU 25 %" })).toBeInTheDocument();
    expect(within(row).getByRole("img", { name: "RAM 50 %" })).toBeInTheDocument();
    expect(within(row).getByRole("link", { name: `Konsole ${name}` })).toHaveAttribute("href", `/console/${id}`);
  });

  it("Apps: nur mit Web-Oberfläche, auf Wunsch alle, filterbar", async () => {
    vi.stubGlobal("fetch", mockFetch());
    renderCockpit();
    const apps = await screen.findByTestId("apps");
    expect(within(apps).getByTestId("app-docker:grafana")).toHaveAttribute("href", "http://192.168.2.21:3000");
    expect(within(apps).queryByTestId("app-docker:redis")).toBeNull();

    fireEvent.click(screen.getByLabelText("auch ohne Web-Oberfläche"));
    expect(within(screen.getByTestId("apps")).getByTestId("app-docker:redis")).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText("Apps filtern"), { target: { value: "heim" } });
    const names = within(screen.getByTestId("apps")).getAllByTestId(/^app-/).map((el) => el.getAttribute("data-testid"));
    expect(names).toEqual(expect.arrayContaining(["app-Heimserver:pihole", "app-Heimserver:npm-nginx-1"]));
    expect(names).not.toContain("app-docker:grafana");
  });

  it("ausgeschaltete Gäste: grau „aus“, keine Störung; die Tabelle ist nach Art gruppiert", async () => {
    const calm = { ...(respond("/api/v1/overview", "GET") as object), pending_actions: 0, attention: [] };
    const hosts = (respond("/api/v1/hosts", "GET") as { id: string; status: string; power_state: string | null }[]).map((h) =>
      h.id === "g-bastion" ? { ...h, status: "down", power_state: "stopped" } : h);
    vi.stubGlobal("fetch", mockFetch({ "/overview": calm, "/hosts": hosts }));
    renderCockpit();
    await waitFor(() => expect(screen.getByTestId("cockpit-status").textContent).toContain("Alles läuft rund."));
    expect(screen.getByTestId("stat-Server").textContent).toContain("3/3");
    expect(screen.getByTestId("stat-Server-extra").textContent).toBe("+ 4 VMs · 2 LXC");
    expect(screen.getByTestId("stat-Server").lastElementChild).toHaveTextContent(/^3 online · 1 aus$/);
    expect(screen.getByTestId("attention").textContent).toContain("Nichts offen");
    expect(screen.getByTestId("attention").textContent).not.toContain("bastion");

    const lxc = await screen.findByTestId("host-group-lxc");
    expect(within(lxc).getByTestId("group-lxc").textContent).toMatch(/^LXC\d+$/);
    const row = within(lxc).getByTestId("machine-g-bastion");
    expect(row.querySelector(".status-dot")?.className).toContain("stopped");
    expect(row.querySelector(".status-dot")?.getAttribute("title")).toBe("aus");
    expect(row.textContent).toContain("LXC auf pve1");
    expect(screen.getByTestId("host-group-server").textContent).toContain("Physische Server");
    expect(screen.getByTestId("host-group-vm").textContent).toContain("Virtuelle Maschinen");
  });

  it("Gast, dessen Zustand Proxmox gerade nicht liefert: „unbekannt“, nicht „noch nicht geprüft“", async () => {
    const calm = { ...(respond("/api/v1/overview", "GET") as object), pending_actions: 0, attention: [] };
    const hosts = (respond("/api/v1/hosts", "GET") as { id: string }[]).map((h) =>
      h.id === "g-bastion" ? { ...h, status: "unknown", power_state: "running" } : h);
    vi.stubGlobal("fetch", mockFetch({ "/overview": calm, "/hosts": hosts }));
    renderCockpit();
    await waitFor(() => expect(screen.getByTestId("cockpit-status").textContent).toContain("Keine Störung bekannt."));
    const status = screen.getByTestId("cockpit-status").textContent ?? "";
    expect(status).toContain("3 von 3 Servern online (dazu 4 VMs · 2 LXC), 1 unbekannt");
    expect(status).not.toContain("noch nicht geprüft");
    expect(screen.getByTestId("stat-Server").textContent).toContain("3 online · 1 unbekannt");
  });

  it("nennt Gastprobleme neben den Zuständen der physischen Server ohne doppelte Zählung", async () => {
    const hosts = (respond("/api/v1/hosts", "GET") as { id: string }[]).map((host) => {
      if (host.id === "h-pi" || host.id === "g-bastion") return { ...host, status: "down", power_state: "running" };
      if (host.id === "g-valheim") return { ...host, status: "unknown", power_state: "running" };
      if (host.id === "g-ki") return { ...host, status: "down", power_state: "running", gone_since: "2026-10-16T08:00:00Z" };
      return host;
    });
    vi.stubGlobal("fetch", mockFetch({ "/hosts": hosts }));
    renderCockpit();
    await waitFor(() => expect(screen.getByTestId("stat-Server")).toHaveTextContent("2/3"));
    expect(screen.getByTestId("stat-Server").lastElementChild).toHaveTextContent(/^2 online · 2 nicht erreichbar · 1 unbekannt$/);
  });

  it("in Proxmox gelöschter Gast: zählt nicht mit, grau mit „nicht mehr vorhanden · entfernen“", async () => {
    const calm = { ...(respond("/api/v1/overview", "GET") as object), pending_actions: 0, attention: [] };
    const hosts = (respond("/api/v1/hosts", "GET") as { id: string }[]).map((h) =>
      h.id === "g-ki" ? { ...h, status: "up", gone_since: "2026-10-16T08:00:00Z" } : h);
    vi.stubGlobal("fetch", mockFetch({ "/overview": calm, "/hosts": hosts }));
    renderCockpit();
    await waitFor(() => expect(screen.getByTestId("stat-Server-extra").textContent).toBe("+ 3 VMs · 2 LXC"));
    const gone = await screen.findByTestId("machine-g-ki-gone");
    expect(gone.textContent).toContain("nicht mehr vorhanden");
    expect(within(gone).getByRole("link", { name: "entfernen" })).toHaveAttribute("href", "/settings/hosts");
    expect(screen.getByTestId("machine-g-ki").querySelector(".status-dot")?.getAttribute("title")).toBe("nicht mehr vorhanden");
  });

  it("ausgeschalteter Gast: seine nicht abrufbaren Container sind keine Aufmerksamkeit, ein laufender Server bleibt drin", async () => {
    const base = respond("/api/v1/overview", "GET") as { services: object[] };
    const placeholder = (name: string) => ({ id: `${name}:__error__`, name: `⚠ ${name}`, host: name, host_id: null, state: "error", tone: "danger", url: null, image: null, unreachable: true });
    const overview = {
      ...base, pending_actions: 0, attention: [], services: [placeholder("bastion"), placeholder("docker")],
      services_running: 0, services_unreachable_hosts: ["bastion", "docker"],
    };
    const hosts = (respond("/api/v1/hosts", "GET") as { id: string; status: string; power_state: string | null }[]).map((h) =>
      h.id === "g-bastion" ? { ...h, status: "down", power_state: "stopped" } : h);
    vi.stubGlobal("fetch", mockFetch({ "/overview": overview, "/hosts": hosts }));
    renderCockpit();

    await waitFor(() => expect(screen.getByTestId("attention").textContent).toContain("Container nicht abrufbar: docker"));
    expect(screen.getByTestId("attention").textContent).not.toContain("bastion");
    expect(screen.getByTestId("stat-Dienste").textContent).toContain("Container von 1 Server nicht abrufbar");
  });

  it("in Proxmox gelöschter Gast: seine nicht abrufbaren Container sind keine Aufmerksamkeit", async () => {
    const base = respond("/api/v1/overview", "GET") as { services: object[] };
    const placeholder = (name: string) => ({ id: `${name}:__error__`, name: `⚠ ${name}`, host: name, host_id: null, state: "error", tone: "danger", url: null, image: null, unreachable: true });
    const overview = {
      ...base, pending_actions: 0, attention: [], services: [placeholder("ki-server"), placeholder("docker")],
      services_running: 0, services_unreachable_hosts: ["ki-server", "docker"],
    };
    const hosts = (respond("/api/v1/hosts", "GET") as { id: string }[]).map((h) =>
      h.id === "g-ki" ? { ...h, status: "down", gone_since: "2026-10-16T08:00:00Z" } : h);
    vi.stubGlobal("fetch", mockFetch({ "/overview": overview, "/hosts": hosts }));
    renderCockpit();

    await waitFor(() => expect(screen.getByTestId("attention").textContent).toContain("Container nicht abrufbar: docker"));
    expect(screen.getByTestId("attention").textContent).not.toContain("ki-server");
    expect(screen.getByTestId("stat-Dienste").textContent).toContain("Container von 1 Server nicht abrufbar");
  });

  it("alles gut: 'Alles läuft rund' und leere Aufmerksamkeits-Liste", async () => {
    const calm = { ...(respond("/api/v1/overview", "GET") as object), pending_actions: 0, attention: [] };
    vi.stubGlobal("fetch", mockFetch({ "/overview": calm }));
    renderCockpit();
    await waitFor(() => expect(screen.getByTestId("cockpit-status").textContent).toContain("Alles läuft rund. 3 von 3 Servern online (dazu 4 VMs · 2 LXC), 13 Dienste aktiv."));
    expect(screen.getByTestId("attention").textContent).toContain("Nichts offen");
  });

  it("ungesunder Container ist eine Warnung und zählt nicht als laufender Dienst", async () => {
    const base = respond("/api/v1/overview", "GET") as { services: Record<string, unknown>[] } & Record<string, unknown>;
    const services = base.services.map((service, index) => index === 0
      ? { ...service, state: "running", tone: "warn", name: "grafana" }
      : service);
    const overview = { ...base, services, services_running: 12, pending_actions: 0, attention: [] };
    vi.stubGlobal("fetch", mockFetch({ "/overview": overview }));
    renderCockpit();

    await waitFor(() => expect(screen.getByTestId("cockpit-status").textContent).toContain("Eine Sache braucht deine Aufmerksamkeit"));
    expect(screen.getByTestId("cockpit-status").textContent).not.toContain("Alles läuft rund");
    expect(screen.getByTestId("stat-Dienste").textContent).toContain("12/14");
    expect(screen.getByTestId("stat-Dienste").textContent).toContain("1 Container ist ungesund");
    expect(screen.getByTestId("attention").textContent).toContain("Container ungesund: grafana");
  });

  it("Hinweis „Hilfsskripte aktualisieren“: dezent, mit Link zur Einrichtung und zum Wegklicken, ohne „Nichts offen“", async () => {
    const hint = {
      host_id: "h-pi", host_name: "Heimserver", modules: ["Nodvard Shield", "Server-Zustand"], checked_at: new Date().toISOString(),
    };
    const overview = { ...(respond("/api/v1/overview", "GET") as object), pending_actions: 0, attention: [], helper_hints: [hint] };
    const fetchMock = mockFetch({ "/overview": overview, "/hosts/h-pi/helper-hint/dismiss": {} });
    vi.stubGlobal("fetch", fetchMock);
    renderCockpit();
    const row = await screen.findByTestId("helper-hint");
    expect(row.textContent).toContain(
      "Heimserver: Hilfsskripte aktualisieren, damit Nodvard Shield und Server-Zustand mit engen Rechten laufen",
    );
    expect(within(row).getByRole("link")).toHaveAttribute("href", "/settings/hosts/h-pi?befehl=1");
    expect(screen.getByTestId("attention").textContent).not.toContain("Nichts offen");
    // Dezent: Die Lage oben bleibt „rund“, der Hinweis ist kein Problem.
    await waitFor(() => expect(screen.getByTestId("cockpit-status").textContent).toContain("Alles läuft rund"));

    fireEvent.click(within(row).getByRole("button", { name: "Hinweis zu Heimserver ausblenden" }));
    await waitFor(() => expect(fetchMock.mock.calls.some(
      ([url, init]) => String(url).endsWith("/hosts/h-pi/helper-hint/dismiss") && (init as RequestInit | undefined)?.method === "POST",
    )).toBe(true));
  });

  it("Hinweis ohne Recht zum Ändern: nur Text, kein Link und kein Knopf; ein Modul „läuft“", async () => {
    login(["hosts.read"], false);
    const hint = { host_id: "h-pi", host_name: "Heimserver", modules: ["Nodvard Shield"], checked_at: new Date().toISOString() };
    const overview = { ...(respond("/api/v1/overview", "GET") as object), pending_actions: 0, attention: [], helper_hints: [hint] };
    vi.stubGlobal("fetch", mockFetch({ "/overview": overview }));
    renderCockpit();
    const row = await screen.findByTestId("helper-hint");
    expect(row.textContent).toContain("Heimserver: Hilfsskripte aktualisieren, damit Nodvard Shield mit engen Rechten läuft");
    expect(within(row).queryByRole("link")).toBeNull();
    expect(within(row).queryByRole("button")).toBeNull();
  });

  it("zeigt Hilfsskript-Beispiele als reine Hinweise", async () => {
    const helper_hints = ["Hilfsskript fehlt.", "Hilfsskript ist veraltet."].map((example_note, i) => ({
      host_id: `demo-${i}`, host_name: `Beispiel ${i}`, modules: [], checked_at: new Date().toISOString(), example_note,
    }));
    const overview = { ...(respond("/api/v1/overview", "GET") as object), helper_hints };
    vi.stubGlobal("fetch", mockFetch({ "/overview": overview }));
    renderCockpit();
    for (const [i, row] of (await screen.findAllByTestId("helper-hint")).entries()) {
      expect(row).toHaveTextContent(helper_hints[i].example_note);
      expect(within(row).queryByRole("link")).toBeNull();
      expect(within(row).queryByRole("button")).toBeNull();
      expect(row).not.toHaveTextContent("geprüft");
    }
  });

  it("Hinweis auf einem Server nur mit den Regeln der Skripte: sagt, dass dort kein root da ist", async () => {
    const hint = {
      host_id: "h-pi", host_name: "Heimserver", modules: ["Nodvard Shield"], checked_at: new Date().toISOString(), without_root: true,
    };
    const overview = { ...(respond("/api/v1/overview", "GET") as object), pending_actions: 0, attention: [], helper_hints: [hint] };
    vi.stubGlobal("fetch", mockFetch({ "/overview": overview }));
    renderCockpit();
    const row = await screen.findByTestId("helper-hint");
    expect(row.textContent).toContain("Heimserver: Hilfsskripte aktualisieren, sonst hat Nodvard Shield dort kein root");
  });

  it("Volle sudo-Regel nicht nötig: Hinweis führt zum Einrichtungsbefehl mit „Volle sudo-Regel entfernen“", async () => {
    const hint = {
      host_id: "h-pi", host_name: "Heimserver", modules: [], checked_at: new Date().toISOString(), full_rule_removable: true,
    };
    const overview = { ...(respond("/api/v1/overview", "GET") as object), pending_actions: 0, attention: [], helper_hints: [hint] };
    vi.stubGlobal("fetch", mockFetch({ "/overview": overview }));
    renderCockpit();
    const row = await screen.findByTestId("helper-hint");
    expect(row.textContent).toContain("Heimserver: die volle sudo-Regel ist dort nicht nötig, die Hilfsskripte reichen");
    expect(within(row).getByRole("link")).toHaveAttribute("href", "/settings/hosts/h-pi?befehl=regel-entfernen");
  });

  it("Proxy, der nicht eingetragen ist: dezenter Hinweis mit Link zur Einstellung", async () => {
    const proxies = [{ address: "192.168.2.1", last_seen: new Date().toISOString() }];
    const overview = { ...(respond("/api/v1/overview", "GET") as object), pending_actions: 0, attention: [], untrusted_proxies: proxies };
    vi.stubGlobal("fetch", mockFetch({ "/overview": overview }));
    renderCockpit();
    const row = await screen.findByTestId("proxy-hint");
    expect(row.textContent).toBe(
      "Anmeldungen kommen über einen Proxy (192.168.2.1), der nicht eingetragen ist. Ohne Eintrag sieht Nodvard Deck die echte Adresse nicht.",
    );
    expect(within(row).getByRole("link")).toHaveAttribute("href", "/settings/system");
    expect(screen.queryByText("Nichts offen.")).toBeNull();
  });

  it("alte Umgebungsvariablen: Hinweis mit altem und neuem Namen, ohne „Nichts offen“", async () => {
    const legacy = [
      { old: "LATTICE_TIMEZONE", new: "NODVARD_DECK_TIMEZONE" },
      { old: "LATTICE_LOG_JSON", new: "NODVARD_DECK_LOG_JSON" },
    ];
    const overview = { ...(respond("/api/v1/overview", "GET") as object), pending_actions: 0, attention: [], legacy_env: legacy };
    vi.stubGlobal("fetch", mockFetch({ "/overview": overview }));
    renderCockpit();
    const row = await screen.findByTestId("legacy-env-hint");
    expect(row.textContent).toContain(
      "2 Einstellungen stehen noch unter ihrem alten Namen. Nodvard Deck liest sie nicht mehr, es gilt die Vorgabe.",
    );
    expect(row.textContent).toContain("und erstelle ihn neu");
    expect(row.textContent).toContain("LATTICE_TIMEZONE → NODVARD_DECK_TIMEZONE");
    expect(within(row).getByRole("link", { name: "Anleitung" })).toHaveAttribute(
      "href", "https://github.com/nodvard/deck/blob/main/deploy/README.md#umgebungsvariablen-alte-namen-umbenennen",
    );
    expect(row.textContent).toContain("LATTICE_LOG_JSON → NODVARD_DECK_LOG_JSON");
    expect(screen.queryByText("Nichts offen.")).toBeNull();
    await waitFor(() => expect(screen.getByTestId("cockpit-status").textContent).toContain("Alles läuft rund"));
  });

  it("eine alte Umgebungsvariable: Satz in der Einzahl", async () => {
    const overview = {
      ...(respond("/api/v1/overview", "GET") as object), pending_actions: 0, attention: [],
      legacy_env: [{ old: "LATTICE_ENV", new: "NODVARD_DECK_ENV" }],
    };
    vi.stubGlobal("fetch", mockFetch({ "/overview": overview }));
    renderCockpit();
    expect((await screen.findByTestId("legacy-env-hint")).textContent).toContain(
      "Eine Einstellung steht noch unter ihrem alten Namen. Nodvard Deck liest ihn nicht mehr, es gilt die Vorgabe.",
    );
  });

  it("alter Name neben dem neuen: nur löschen, nicht umbenennen", async () => {
    const overview = {
      ...(respond("/api/v1/overview", "GET") as object), pending_actions: 0, attention: [],
      legacy_env: [{ old: "LATTICE_LOG_JSON", new: "NODVARD_DECK_LOG_JSON", new_set: true }],
    };
    vi.stubGlobal("fetch", mockFetch({ "/overview": overview }));
    renderCockpit();
    const row = await screen.findByTestId("legacy-env-hint");
    expect(row.textContent).toContain("LATTICE_LOG_JSON löschen, NODVARD_DECK_LOG_JSON ist schon gesetzt");
    expect(row.textContent).not.toContain("→");
    expect(row.textContent).toContain(
      "Neben einem neuen Einstellungsnamen steht noch der alte. Es gilt der neue, den alten kannst du löschen. Lösche sie dort",
    );
    expect(row.textContent).not.toContain("es gilt die Vorgabe");
  });

  it("gemischte Liste: gezählt werden nur die Namen ohne neuen daneben", async () => {
    const overview = {
      ...(respond("/api/v1/overview", "GET") as object), pending_actions: 0, attention: [],
      legacy_env: [
        { old: "LATTICE_ENV", new: "NODVARD_DECK_ENV" },
        { old: "LATTICE_LOG_JSON", new: "NODVARD_DECK_LOG_JSON", new_set: true },
        { old: "LATTICE_TIMEZONE", new: "NODVARD_DECK_TIMEZONE", new_set: true },
      ],
    };
    vi.stubGlobal("fetch", mockFetch({ "/overview": overview }));
    renderCockpit();
    const row = await screen.findByTestId("legacy-env-hint");
    expect(row.textContent).toContain(
      "Eine Einstellung steht noch unter ihrem alten Namen. Nodvard Deck liest ihn nicht mehr, es gilt die Vorgabe. "
      + "Wo der neue Name schon gesetzt ist, gilt er, den alten kannst du löschen. Ändere die Namen dort",
    );
  });

  it("Proxy-Hinweis mit mehreren Adressen in einem Satz", async () => {
    const proxies = ["192.168.2.1", "172.18.0.5"].map((address) => ({ address, last_seen: new Date().toISOString() }));
    const overview = { ...(respond("/api/v1/overview", "GET") as object), pending_actions: 0, attention: [], untrusted_proxies: proxies };
    vi.stubGlobal("fetch", mockFetch({ "/overview": overview }));
    renderCockpit();
    const row = await screen.findByTestId("proxy-hint");
    expect(row.textContent).toContain("über Proxys (192.168.2.1 und 172.18.0.5), die nicht eingetragen sind");
  });

  it("alle Docker-Server nicht erreichbar: „unbekannt“ statt 0 von 3", async () => {
    const base = respond("/api/v1/overview", "GET") as { services: object[] };
    const dead = ["a", "b", "c"].map((h) => ({
      id: `${h}:__error__`, name: `⚠ ${h}`, host: h, host_id: null, state: "error", tone: "danger", url: null, image: null, unreachable: true,
    }));
    const overview = { ...base, pending_actions: 0, attention: [], services: dead, services_running: 0, services_unreachable_hosts: ["a", "b", "c"] };
    vi.stubGlobal("fetch", mockFetch({ "/overview": overview }));
    renderCockpit();

    await waitFor(() => expect(screen.getByTestId("stat-Dienste").textContent).toContain("Container von 3 Servern nicht abrufbar"));
    const stat = screen.getByTestId("stat-Dienste").textContent ?? "";
    expect(stat).toContain("unbekannt");
    expect(stat).not.toContain("0/");
    expect(screen.getByTestId("cockpit-status").textContent).not.toContain("Dienste aktiv");
  });

  it("nur ein Docker-Server nicht erreichbar: die übrigen zählen, der Ausfall steht daneben", async () => {
    const base = respond("/api/v1/overview", "GET") as { services: object[] };
    const live = (n: string, state: string) => ({ id: `h1:${n}`, name: n, host: "h1", host_id: "h1", state, tone: null, url: null, image: null });
    const dead = { id: "h2:__error__", name: "⚠ h2", host: "h2", host_id: null, state: "error", tone: "danger", url: null, image: null, unreachable: true };
    const overview = {
      ...base, pending_actions: 0, attention: [], services: [live("a", "running"), live("b", "running"), live("c", "exited"), dead],
      services_running: 2, services_unreachable_hosts: ["h2"],
    };
    vi.stubGlobal("fetch", mockFetch({ "/overview": overview }));
    renderCockpit();

    await waitFor(() => expect(screen.getByTestId("stat-Dienste").textContent).toContain("2/3"));
    expect(screen.getByTestId("stat-Dienste").textContent).toContain("Container von 1 Server nicht abrufbar");
    // Kachel gelb und Überschrift „Alles läuft rund“ passen nicht zusammen: der Server steht unter „Braucht Aufmerksamkeit“.
    expect(screen.getByTestId("cockpit-status").textContent).not.toContain("Alles läuft rund");
    expect(screen.getByTestId("attention").textContent).toContain("Container nicht abrufbar: h2");
  });

  it("zeigt bei 0/0 Backups einen neutralen Leerzustand", async () => {
    const overview = {
      ...(respond("/api/v1/overview", "GET") as object),
      backups: { total: 0, ok: 0, failed: 0, running: 0, unknown: 0, failed_names: [], unreachable_names: [] },
    };
    vi.stubGlobal("fetch", mockFetch({ "/overview": overview }));
    renderCockpit();

    const empty = await screen.findByText("Noch keine Sicherungen");
    const stat = screen.getByTestId("stat-Backups");
    expect(stat).toHaveTextContent("0/0");
    expect(empty).toHaveClass("text-white/55");
    expect(stat.querySelector(".text-emerald-300")).toBeNull();
    expect(stat).not.toHaveTextContent("alle erfolgreich");
  });

  it("zeigt vorhandene erfolgreiche Backups weiterhin grün", async () => {
    const overview = {
      ...(respond("/api/v1/overview", "GET") as object),
      backups: { total: 2, ok: 2, failed: 0, running: 0, unknown: 0, failed_names: [], unreachable_names: [] },
    };
    vi.stubGlobal("fetch", mockFetch({ "/overview": overview }));
    renderCockpit();

    const success = await screen.findByText("alle erfolgreich");
    expect(success).toHaveClass("text-emerald-300");
    expect(screen.getByTestId("stat-Backups")).toHaveTextContent("2/2");
  });

  it("meldet fehlende Backup-Daten ohne Aussage über die Erreichbarkeit", async () => {
    const base = respond("/api/v1/overview", "GET") as { backups: object };
    const overview = {
      ...base,
      pending_actions: 0,
      attention: [],
      backups: { total: 3, ok: 3, failed: 0, running: 0, unknown: 0, failed_names: [], unreachable_names: ["pve1"] },
    };
    vi.stubGlobal("fetch", mockFetch({ "/overview": overview }));
    renderCockpit();

    await waitFor(() => expect(screen.getByTestId("cockpit-status").textContent).toContain("Eine Sache braucht deine Aufmerksamkeit"));
    const stat = screen.getByTestId("stat-Backups").textContent ?? "";
    expect(stat).toContain("3/3");
    expect(stat).toContain("Eine Backup-Abfrage fehlgeschlagen");
    expect(stat).not.toContain("alle erfolgreich");
    expect(screen.getByTestId("attention").textContent).toContain("Backup-Daten nicht abrufbar: pve1");
  });

  it("zeigt und zählt alle Hinweise zu unvollständigen Backup-Daten", async () => {
    const overview = {
      ...(respond("/api/v1/overview", "GET") as object),
      pending_actions: 0,
      attention: [],
      backups: {
        total: 2, ok: 2, failed: 0, running: 0, unknown: 0, failed_names: [], unreachable_names: [],
        coverage_notes: ["VM 100: Unvollständig, 1 von 2", "VM 101: Unvollständig, 2 von 3"],
      },
    };
    vi.stubGlobal("fetch", mockFetch({ "/overview": overview }));
    renderCockpit();

    expect(await screen.findByText("Unvollständiger Stand")).toHaveClass("text-amber-300");
    const card = screen.getByTestId("stat-Backups");
    expect(card).toHaveTextContent("2/2");
    expect(card).not.toHaveTextContent("alle erfolgreich");
    expect(screen.getByTestId("attention")).toHaveTextContent("VM 100: Unvollständig, 1 von 2");
    expect(screen.getByTestId("attention")).toHaveTextContent("VM 101: Unvollständig, 2 von 3");
    expect(screen.getByTestId("cockpit-status")).toHaveTextContent("2 Dinge brauchen deine Aufmerksamkeit");
  });

  it("nur tote Backup-Verbindungen: keine Zahl 0/0, sondern die Warnung", async () => {
    const base = respond("/api/v1/overview", "GET") as { backups: object };
    const overview = {
      ...base,
      pending_actions: 0,
      attention: [],
      backups: { total: 0, ok: 0, failed: 0, running: 0, unknown: 0, failed_names: [], unreachable_names: ["pve1", "pve2"] },
    };
    vi.stubGlobal("fetch", mockFetch({ "/overview": overview }));
    renderCockpit();

    await waitFor(() => expect(screen.getByTestId("cockpit-status").textContent).toContain("2 Dinge brauchen deine Aufmerksamkeit"));
    const stat = screen.getByTestId("stat-Backups").textContent ?? "";
    expect(stat).toContain("–");
    expect(stat).not.toContain("0/0");
    expect(stat).toContain("2 Backup-Abfragen fehlgeschlagen");
  });

  it("ohne hosts.read: nur Module, keine Infrastruktur-Abfragen", async () => {
    login(["notifications.read"], false);
    const fetchMock = mockFetch();
    vi.stubGlobal("fetch", fetchMock);
    renderCockpit();
    expect(await screen.findByTestId("modules")).toBeInTheDocument();
    expect(screen.queryByTestId("stat-Server")).toBeNull();
    const urls = fetchMock.mock.calls.map(([u]) => String(u));
    expect(urls.some((u) => u.includes("/hosts") || u.includes("/overview"))).toBe(false);
  });

  it("ohne einen einzigen Server: kein „Alles läuft rund“, sondern ein Leerzustand mit Knopf", async () => {
    vi.stubGlobal("fetch", mockFetch({ "/hosts": [], "/overview": { ...(respond("/api/v1/overview", "GET") as object), services: [], services_running: 0, backups: null, pending_actions: 0, attention: [] } }));
    renderCockpit();
    const empty = await screen.findByTestId("cockpit-no-hosts");
    expect(screen.getByTestId("cockpit-status").textContent).toBe("Noch kein Server eingerichtet.");
    expect(screen.getByTestId("cockpit-status").textContent).not.toContain("Alles läuft rund");
    expect(screen.getByTestId("stat-Server").textContent).not.toContain("0/0");
    expect(within(empty).getByRole("link", { name: "Server hinzufügen" })).toHaveAttribute("href", "/settings/hosts?neu=1");
    expect(document.body.textContent).not.toContain("Noch keine Hosts bekannt");
  });

  it("Leerzustand: „Mit Beispieldaten ansehen“ legt Beispieldaten an, danach sieht das Cockpit gefüllt aus und das Band erscheint", async () => {
    previewState.noHosts = true;
    vi.stubGlobal("fetch", mockFetch());
    renderCockpit();
    const empty = await screen.findByTestId("cockpit-no-hosts");
    fireEvent.click(within(empty).getByRole("button", { name: "Mit Beispieldaten ansehen" }));
    expect(await screen.findByTestId("machine-demo-nas")).toBeInTheDocument();
    expect(screen.queryByTestId("cockpit-no-hosts")).toBeNull();
    expect(screen.getByTestId("machine-demo-sicherung").textContent).toContain("192.0.2.13");
    await waitFor(() => expect(screen.getByTestId("cockpit-status").textContent).toContain("Dinge brauchen deine Aufmerksamkeit"));
    expect(screen.getByTestId("stat-Server")).toHaveTextContent("3/5");
    expect(screen.getByTestId("stat-Server")).toHaveTextContent("3 online · 1 nicht erreichbar · 1 noch nicht geprüft");
  });

  it("Leerzustand ohne Recht auf Beispieldaten (nur hosts.write): Knopf „Server hinzufügen“, aber kein Beispiel-Knopf", async () => {
    login(["hosts.read", "hosts.write"], false);
    vi.stubGlobal("fetch", mockFetch({ "/hosts": [], "/overview": { ...(respond("/api/v1/overview", "GET") as object), services: [], attention: [], pending_actions: 0 } }));
    renderCockpit();
    const empty = await screen.findByTestId("cockpit-no-hosts");
    expect(within(empty).getByRole("link", { name: "Server hinzufügen" })).toBeInTheDocument();
    expect(within(empty).queryByRole("button", { name: "Mit Beispieldaten ansehen" })).toBeNull();
  });

  it("ohne Recht hosts.write: derselbe Leerzustand, aber ohne Knopf", async () => {
    login(["hosts.read"], false);
    vi.stubGlobal("fetch", mockFetch({ "/hosts": [], "/overview": { ...(respond("/api/v1/overview", "GET") as object), services: [], attention: [], pending_actions: 0 } }));
    renderCockpit();
    const empty = await screen.findByTestId("cockpit-no-hosts");
    expect(empty.textContent).toContain("Administrator");
    expect(within(empty).queryByRole("link")).toBeNull();
  });

  it("Erste Schritte verlinken die Anleitung", async () => {
    previewState.start = true;
    vi.stubGlobal("fetch", mockFetch());
    renderCockpit();
    const card = await screen.findByTestId("first-steps");
    expect(within(card).getByTestId("first-steps-guide")).toHaveAttribute("href", "https://github.com/nodvard/deck/blob/main/docs/11-ERST-EINRICHTUNG.md");
    expect(within(card).getByTestId("first-steps-guide")).toHaveAttribute("target", "_blank");
  });

  it("Erste Schritte oben im Cockpit, solange etwas offen ist; weg, wenn alles erledigt ist", async () => {
    previewState.start = true; // ein Server ohne Zugang, Module brauchen Einrichtung
    vi.stubGlobal("fetch", mockFetch());
    const first = renderCockpit();
    const card = await screen.findByTestId("first-steps");
    expect(within(card).getByTestId("first-step-server")).toHaveAttribute("data-done", "true");
    expect(within(card).getByRole("link", { name: "Zugang einrichten" })).toHaveAttribute("href", "/settings/hosts/h-pi");
    first.unmount();

    previewState.start = false; // der Normalfall der Vorschau: alles erledigt
    renderCockpit();
    await screen.findByTestId("cockpit-status");
    await waitFor(() => expect(screen.getByTestId("stat-Server").textContent).toContain("3/3"));
    expect(screen.queryByTestId("first-steps")).toBeNull();
  });

  it("„Braucht Aufmerksamkeit“ nennt zur Quelle den Namen der Erweiterung, auch bei der alten Kennung einer umbenannten", async () => {
    const overview = {
      ...(respond("/api/v1/overview", "GET") as object),
      attention: [
        { id: "n1", ts: new Date().toISOString(), severity: "warning", title: "Lagebericht der Container-Wache", source_ext_id: "nexus-soc" },
        { id: "n2", ts: new Date().toISOString(), severity: "warning", title: "Speicher fast voll", source_ext_id: "proxmox" },
      ],
    };
    const extensions = [
      { id: "shield", name: "Nodvard Shield", legacy_ids: ["nexus-soc"], state: "enabled" },
      { id: "proxmox", name: "Proxmox VE", state: "enabled" },
    ];
    vi.stubGlobal("fetch", mockFetch({ "/overview": overview, "/extensions": extensions }));
    renderCockpit();

    const attention = await screen.findByTestId("attention");
    await waitFor(() => expect(attention.textContent).toContain("Nodvard Shield"));
    expect(attention.textContent).toContain("Proxmox VE");
    expect(attention.textContent).not.toContain("nexus-soc");
  });

  it("ohne Recht auf Server und Module: keine Schritte dafür (und keine Abfragen dazu)", async () => {
    login(["notifications.read"], false);
    const fetchMock = mockFetch({ "/dashboard/layouts": [{ id: "l1", name: "Standard", is_default: true, items: [], created_at: "", updated_at: "" }] });
    vi.stubGlobal("fetch", fetchMock);
    renderCockpit();
    expect(await screen.findByTestId("modules")).toBeInTheDocument();
    const card = await screen.findByTestId("first-steps");
    expect(within(card).queryByTestId("first-step-server")).toBeNull();
    expect(within(card).queryByTestId("first-step-modules")).toBeNull();
    const urls = fetchMock.mock.calls.map(([u]) => String(u));
    expect(urls.some((u) => u.endsWith("/hosts") || u.endsWith("/extensions"))).toBe(false);
  });

  describe("eigene Apps („+ App hinzufügen“)", () => {
    it("zeigt eigene Apps zuerst, danach die erkannten Dienste, dazu Gruppen-Knöpfe", async () => {
      vi.stubGlobal("fetch", mockFetch());
      renderCockpit();
      const apps = await screen.findByTestId("apps");
      const ids = Array.from(apps.children).map((el) => el.getAttribute("data-testid"));
      expect(ids.slice(0, 6)).toEqual(["app-custom-ca1", "app-custom-ca2", "app-custom-ca3", "app-custom-ca4", "app-custom-ca5", "app-custom-ca6"]);
      expect(ids).toContain("app-docker:grafana");
      expect(ids.indexOf("app-docker:grafana")).toBeGreaterThan(5);
      // Die Kennzahl „Dienste“ zählt weiter nur erkannte Container, keine Links.
      await waitFor(() => expect(screen.getByTestId("stat-Dienste").textContent).toContain("13/14"));
      const groups = within(screen.getByTestId("app-groups")).getAllByRole("button").map((b) => b.textContent);
      expect(groups).toEqual(["Alle 16", "Netzwerk 2", "Speicher 1", "Smart Home 1", "Überwachung 1", "Ohne Gruppe 1", "Erkannt 10"]);
      fireEvent.click(within(screen.getByTestId("app-groups")).getByRole("button", { name: /^Netzwerk/ }));
      expect(Array.from(screen.getByTestId("apps").children).map((el) => el.getAttribute("data-testid"))).toEqual(["app-custom-ca1", "app-custom-ca2"]);
    });

    it("mit apps.write: Knopf „App hinzufügen“ legt eine App an, sie erscheint sofort in der Liste", async () => {
      const fetchMock = mockFetch();
      vi.stubGlobal("fetch", fetchMock);
      renderCockpit();
      await screen.findByTestId("apps");
      fireEvent.click(screen.getByRole("button", { name: /App hinzufügen/ }));
      const dialog = await screen.findByRole("dialog", { name: "App hinzufügen" });
      fireEvent.change(within(dialog).getByLabelText("Name"), { target: { value: "Proxmox" } });
      fireEvent.change(within(dialog).getByLabelText("Adresse"), { target: { value: "192.168.1.23:8006" } });
      fireEvent.click(within(dialog).getByRole("button", { name: "Server" }));
      fireEvent.change(within(dialog).getByLabelText(/Gruppe/), { target: { value: "Infrastruktur" } });
      fireEvent.click(within(dialog).getByRole("button", { name: "Hinzufügen" }));

      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
      const post = fetchMock.mock.calls.find(([, init]) => (init as RequestInit | undefined)?.method === "POST");
      expect(String(post?.[0])).toBe("/api/v1/apps");
      expect(JSON.parse(String((post?.[1] as RequestInit).body))).toMatchObject({ name: "Proxmox", url: "http://192.168.1.23:8006", icon: "server", group: "Infrastruktur" });
      const tile = await within(screen.getByTestId("apps")).findByText("Proxmox");
      expect(tile.closest("a")).toHaveAttribute("href", "http://192.168.1.23:8006");
      expect(tile.closest("a")).toHaveAttribute("rel", "noopener noreferrer");
      expect(within(screen.getByTestId("app-groups")).getByRole("button", { name: /^Infrastruktur/ })).toBeInTheDocument();
    });

    it("mit apps.write: Bearbeiten ändert den Namen, Löschen entfernt die Kachel", async () => {
      vi.stubGlobal("fetch", mockFetch());
      renderCockpit();
      await screen.findByTestId("app-custom-ca6");
      fireEvent.click(screen.getByRole("button", { name: "Menü für Drucker" }));
      fireEvent.click(screen.getByRole("menuitem", { name: /Bearbeiten/ }));
      const dialog = await screen.findByRole("dialog", { name: "App bearbeiten" });
      fireEvent.change(within(dialog).getByLabelText("Name"), { target: { value: "Etikettendrucker" } });
      fireEvent.click(within(dialog).getByRole("button", { name: "Speichern" }));
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
      expect(await screen.findByText("Etikettendrucker")).toBeInTheDocument();

      fireEvent.click(screen.getByRole("button", { name: "Menü für Etikettendrucker" }));
      fireEvent.click(screen.getByRole("menuitem", { name: /Löschen/ }));
      await waitFor(() => expect(screen.queryByTestId("app-custom-ca6")).toBeNull());
      expect(confirmDialog).toHaveBeenCalledTimes(1);
    });

    it("ohne apps.write: Kacheln ja, aber kein Knopf, kein Menü", async () => {
      login(["hosts.read"], false);
      vi.stubGlobal("fetch", mockFetch());
      renderCockpit();
      expect(await screen.findByTestId("app-custom-ca1")).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: /App hinzufügen/ })).toBeNull();
      expect(screen.queryByRole("button", { name: /^Menü für / })).toBeNull();
    });

    it("keine Apps und kein Recht: der Bereich fehlt ganz", async () => {
      login(["hosts.read"], false);
      previewState.noApps = true;
      vi.stubGlobal("fetch", mockFetch());
      renderCockpit();
      await waitFor(() => expect(screen.getByTestId("stat-Server").textContent).toContain("3/3"));
      await screen.findByTestId("host-group-server");
      expect(screen.queryByTestId("apps-section")).toBeNull();
    });

    it("keine Apps, aber das Recht: Leerzustand mit Knopf, der den Dialog öffnet", async () => {
      previewState.noApps = true;
      vi.stubGlobal("fetch", mockFetch());
      renderCockpit();
      const empty = await screen.findByTestId("apps-empty");
      expect(empty.textContent).toContain("Noch keine Apps");
      fireEvent.click(within(empty).getByRole("button", { name: /App hinzufügen/ }));
      expect(await screen.findByRole("dialog", { name: "App hinzufügen" })).toBeInTheDocument();
    });

    it("ohne hosts.read: keine Apps und keine Abfrage dazu", async () => {
      login(["notifications.read", "apps.write"], false);
      const fetchMock = mockFetch();
      vi.stubGlobal("fetch", fetchMock);
      renderCockpit();
      expect(await screen.findByTestId("modules")).toBeInTheDocument();
      expect(screen.queryByTestId("apps-section")).toBeNull();
      expect(fetchMock.mock.calls.map(([u]) => String(u)).some((u) => u.includes("/overview") || u.includes("/apps"))).toBe(false);
    });
  });
});

it("390 px: Server erscheinen als beschriftete Karten", async () => {
  vi.stubGlobal("fetch", mockFetch());
  renderCockpit();
  const row = await screen.findByTestId("node-n-pve2");
  await cardTable(row.closest("table")!, ["CPU", "RAM", "Platte", "Adresse", "Läuft seit"]);
}, 30000);

it("390 px: Neue Server ohne Messwerte zeigen lange Adressen vollständig", async () => {
  const hosts = respond("/api/v1/hosts", "GET") as { id: string }[];
  const address = `neuer-server.${"standort".repeat(7)}.${"messwerte".repeat(7)}.example`;
  const host = {
    ...hosts.find(entry => entry.id === "h-pi")!,
    id: "h-neu", name: "neu", display_name: "Neuer Server", address,
    status: "unknown", last_seen_at: null, login_ok_at: null,
  };
  vi.stubGlobal("fetch", mockFetch({
    "/hosts": [host],
    "/hosts/metrics/latest": { hosts: {}, stale_after_s: 120 },
    "/pages": [{ ext_id: "system", path: "/system", title: "Server-Zustand" }],
  }));
  renderCockpit();
  const row = await screen.findByTestId("machine-h-neu");
  expect(within(row).getByText(address)).toBeInTheDocument();
  expect(await within(row).findByText("Noch keine Messwerte")).toBeInTheDocument();
  expect(row.querySelector('[data-label="CPU"]')).toHaveTextContent("–");
  expect(row.querySelector('[data-label="RAM"]')).toHaveTextContent("–");
  expect(row.querySelector('[data-label="Messwerte"]')).toHaveTextContent("CPU, RAM und Platte: –");
  await mobileLayout(row.closest('section[aria-label="Server"]')!, 'td[data-label="Adresse"] > span:first-child');
}, 30000);

it.each([390, 480, 481, 639, 640, 1024, 1536])("%i px: fehlende Messwerte verschieben keine Tabellenspalten", async (width) => {
  vi.stubGlobal("fetch", mockFetch());
  renderCockpit();
  const row = await screen.findByTestId("machine-g-valheim");
  const table = row.closest("table")!;
  const fsModule = "node:fs";
  const { readFileSync } = await import(/* @vite-ignore */ fsModule);
  const styles = readFileSync("src/styles/index.css", "utf8");
  const result = await postcss([tailwindcss({ content: [{ raw: table.outerHTML }], theme: {}, plugins: [] })])
    .process(styles, { from: undefined });
  const css = result.root.clone();
  // JSDOM wertet Media Queries nicht aus; die echten CSS-Regeln für diese Breite bleiben erhalten.
  css.walkAtRules("media", rule => {
    const range = rule.params.match(/^\((min|max)-width: (\d+)px\)$/);
    if (range && (range[1] === "min" ? width >= Number(range[2]) : width <= Number(range[2]))) {
      rule.replaceWith(...rule.nodes!);
    } else {
      rule.remove();
    }
  });
  css.walkDecls(declaration => { if (declaration.prop !== "display") declaration.remove(); });
  const sheet = document.createElement("style");
  sheet.textContent = css.toString();
  document.head.append(sheet);
  try {
    const visible = [...row.querySelectorAll("td")].filter(cell => getComputedStyle(cell).display !== "none");
    const labels = visible.map((cell, index) => cell.dataset.label ?? (index === 0 ? "Name" : "Aktionen"));
    const expected = width <= 480 ? ["Messwerte"] : ["CPU", "RAM", "Platte"];
    if (width < 640 || width >= 1536) expected.push("Läuft seit");
    expect(labels).toEqual(["Name", ...(width < 640 || width >= 768 ? ["Adresse"] : []), ...expected, "Aktionen"]);
    if (width >= 640) {
      const headers = [...table.querySelectorAll("thead th")].filter(cell => getComputedStyle(cell).display !== "none");
      expect(labels).toEqual(headers.map(cell => cell.textContent));
    }
  } finally {
    sheet.remove();
  }
});
