import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import { ContainersPage } from "./ContainersPage";
import { changesText, membersText, type StackOut } from "./Stacks";

const base = (over: Partial<StackOut>): StackOut => ({
  project: "x", state: "running", running: 1, problems: 0, total: 1, containers: [], source: "compose", working_dir: "/opt/stacks/x",
  config_files: ["/opt/stacks/x/compose.yaml"], is_self: false, changes: { changed: [], added: [], removed: [] }, changed: false,
  check_error: null, adopted: false, adoption_note: null, ...over,
});

const STACKS: StackOut[] = [
  base({ project: "media", working_dir: "/opt/stacks/media" }),
  base({
    project: "shop", running: 2, total: 2, working_dir: "/opt/stacks/shop", changed: true,
    changes: { changed: ["web"], added: ["cache"], removed: [] },
    containers: [
      { name: "shop-web-1", service: "web", state: "running", status: "Up 6 minutes" },
      { name: "shop-worker-1", service: "worker", state: "running", status: "Up 6 minutes (unhealthy)" },
    ],
  }),
  base({ project: "teil", state: "partial", running: 1, problems: 1, total: 3 }),
  base({ project: "weg", changes: null, changed: null, check_error: 'Die Datei ließ sich nicht prüfen: compose file "/opt/stacks/weg/docker-compose.yml" is invalid' }),
  base({ project: "viele", changes: null, changed: null, check_error: "Nicht geprüft: Je Server werden höchstens 60 Stacks geprüft." }),
  base({ project: "app", adopted: true, running: 2, total: 2 }),
  base({ project: "leer", adopted: true, state: "stopped", running: 0, total: 0, changed: null, changes: null }),
  base({ project: "umgezogen", adoption_note: "Übernommen aus /opt/alt, der Stack läuft inzwischen aber mit anderen Dateien. Übernimm ihn neu, damit Nodvard Deck die richtigen kennt." }),
  base({ project: "portainer", source: "portainer", working_dir: "/data/compose/3", config_files: [], changes: null, changed: null, state: "running", running: 1, total: 1 }),
];

const requests: string[] = [];
const bodies: unknown[] = [];

function serve(over: Record<string, (init?: RequestInit) => Response | Promise<Response>> = {}) {
  const urls: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    urls.push(url);
    requests.push(`${init?.method ?? "GET"} ${url}`);
    if (typeof init?.body === "string") bodies.push(JSON.parse(init.body));
    for (const [part, answer] of Object.entries(over)) {
      if (url.includes(part)) return answer(init);
    }
    if (url.endsWith("/ext/docker/hosts")) return Response.json({ hosts: [{ id: "h1", name: "pi-host" }] });
    if (url.endsWith("/stacks?check=false")) return Response.json({ host_id: "h1", stacks: STACKS, check_error: null });
    if (url.endsWith("/stacks/usage")) return Response.json({ host_id: "h1", usage: { shop: { cpu_percent: 1.75, mem_used: 2 * 1024 ** 2 }, media: { cpu_percent: 0.1, mem_used: null } } });
    if (url.endsWith("/stacks/shop/file")) {
      return Response.json({ project: "shop", working_dir: "/opt/stacks/shop", files: [
        { path: "/opt/stacks/shop/compose.yaml", content: "services:\n  web:\n    image: busybox:1.37\n", error: null },
        { path: "/opt/stacks/shop/extra.yml", content: null, error: "Die Datei gibt es nicht mehr." },
      ], env: [
        { path: "/opt/stacks/shop/.env", names: ["DB_PASSWORD", "TZ"], error: null },
        { path: "/opt/stacks/shop/fehlt.env", names: [], error: "Die Datei gibt es nicht mehr." },
        { path: "/opt/stacks/shop/prod.env", names: ["A"], error: null, note: "Ab Zeile 2 liest Nodvard Deck die Namen nicht mehr sicher." },
      ] });
    }
    if (url.includes("/widgets/matrix")) return Response.json({ data: [], meta: {} });
    if (url.includes("/image-updates")) return Response.json({ data: {}, hosts: {} });
    if (url.includes("/ext/docker/stats")) return Response.json({ data: {} });
    throw new Error(url);
  }));
  return urls;
}

function openMore(row: HTMLElement): HTMLDetailsElement {
  const more = row.querySelector("details")!;
  if (!more.open) fireEvent.click(within(more).getByText("Mehr"));
  return more;
}

function menuAction(row: HTMLElement, name: string) {
  fireEvent.click(within(openMore(row)).getByRole("button", { name }));
}

beforeAll(() => {
  Object.defineProperty(HTMLDialogElement.prototype, "showModal", { configurable: true, value(this: HTMLDialogElement) { this.open = true; } });
  Object.defineProperty(HTMLDialogElement.prototype, "close", { configurable: true, value(this: HTMLDialogElement) { this.open = false; this.dispatchEvent(new Event("close")); } });
});
afterAll(() => {
  Reflect.deleteProperty(HTMLDialogElement.prototype, "showModal");
  Reflect.deleteProperty(HTMLDialogElement.prototype, "close");
});

beforeEach(() => {
  requests.length = 0;
  bodies.length = 0;
  window.history.replaceState({}, "", "/ext/docker/matrix?tab=stacks");
  window.__nodvardDeck = {
    React: undefined as never, ReactDOM: undefined as never, ReactJsxRuntime: undefined as never,
    getAccessToken: () => "tok", confirmDialog: vi.fn(), promptDialog: vi.fn(), hasPermission: vi.fn().mockReturnValue(true),
  };
});
afterEach(() => {
  vi.unstubAllGlobals();
  window.history.replaceState({}, "", "/");
});

describe("Reiter Stacks", () => {
  it("zeigt die Liste und reicht die Prüfblöcke einzeln nach", async () => {
    let first!: (response: Response) => void;
    let second!: (response: Response) => void;
    serve({
      "/stacks?check=false": () => Response.json({
        stacks: STACKS.slice(0, 2).map((stack) => ({ ...stack, changes: null, changed: null })),
        check_error: null,
      }),
      "/stacks/checks?after=media": () => new Promise((resolve) => { second = resolve; }),
      "/stacks/checks": () => new Promise((resolve) => { first = resolve; }),
    });
    render(<ContainersPage />);
    const shop = await screen.findByTestId("stack-shop");
    expect(await screen.findByTestId("stack-media")).toBeInTheDocument();
    expect(within(shop).queryByText("Datei geändert, noch nicht angewendet")).toBeNull();
    await act(async () => first(Response.json({
      checks: { media: { changes: null, changed: null, check_error: "Nicht geprüft." } },
      check_error: "Zeitlimit", next_after: "media",
    })));
    expect(await screen.findByText(/ließ sich nicht prüfen: Zeitlimit/)).toBeInTheDocument();
    await act(async () => second(Response.json({
      checks: { shop: { changes: STACKS[1].changes, changed: true, check_error: null } },
      check_error: null, next_after: null,
    })));
    expect(within(shop).getByText("Datei geändert, noch nicht angewendet")).toBeInTheDocument();
  });

  it("kennzeichnet Stacks, die in den eingetroffenen Prüfblöcken fehlen", async () => {
    serve({
      "/stacks?check=false": () => Response.json({
        stacks: [STACKS[0], STACKS[1], STACKS[6], STACKS[8]].map((stack) => ({
          ...stack, changes: null, changed: null,
        })),
        check_error: null,
      }),
      "/stacks/checks": () => Response.json({
        checks: { shop: { changes: STACKS[1].changes, changed: true, check_error: null } },
        check_error: null, next_after: null,
      }),
    });
    render(<ContainersPage />);

    const media = await screen.findByTestId("stack-media");
    expect(await within(media).findByText(/Nicht geprüft/)).toBeInTheDocument();
    expect(within(screen.getByTestId("stack-shop")).getByText("Datei geändert, noch nicht angewendet")).toBeInTheDocument();
    expect(within(screen.getByTestId("stack-leer")).queryByText(/Nicht geprüft/)).toBeNull();
    expect(within(screen.getByTestId("stack-portainer")).queryByText(/Nicht geprüft/)).toBeNull();
  });

  it("zeigt Zustand, Verbrauch und was noch nicht angewendet ist", async () => {
    serve();
    render(<ContainersPage />);
    const shop = await screen.findByTestId("stack-shop");
    expect(shop).toHaveClass("rounded-lg", "sm:border-0");
    expect(within(shop).getByText("Datei geändert, noch nicht angewendet")).toBeInTheDocument();
    expect(shop.textContent).toContain("geändert: web · neu in der Datei: cache. Übernommen wird das erst");
    expect(shop.textContent).toContain("Container: shop-web-1, shop-worker-1 (ungesund)");
    await waitFor(() => expect(shop.textContent).toContain("2 von 2 Containern laufen · /opt/stacks/shop · CPU 1.8 % · RAM 2.0 MB"));
    expect(screen.getByTestId("stack-media").textContent).toContain("CPU 0.1 % · RAM n.\u00a0v.");
    expect(screen.getByTestId("stack-media").textContent).not.toContain("geändert");
    expect(within(screen.getByTestId("stack-teil")).getByText("läuft teilweise")).toBeInTheDocument();
    expect(within(screen.getByTestId("stack-teil")).getByText("1 Container mit Problemen")).toBeInTheDocument();
    expect(screen.getByTestId("stack-weg").textContent).toContain("Die Datei ließ sich nicht prüfen: compose file");
    // Nicht geprüft ist nicht dasselbe wie „nicht geändert“.
    expect(screen.getByTestId("stack-viele").textContent).toContain("Nicht geprüft: Je Server werden höchstens 60 Stacks geprüft.");
    const portainer = screen.getByTestId("stack-portainer");
    expect(portainer.textContent).toContain("Von Portainer verwaltet");
    expect(within(portainer).queryByRole("button", { name: "Datei ansehen" })).toBeNull();
  });

  it("die Datei zum Ansehen, eine fehlende mit Grund", async () => {
    serve();
    render(<ContainersPage />);
    const shop = await screen.findByTestId("stack-shop");
    menuAction(shop, "Datei ansehen");
    const file = await screen.findByTestId("stack-file-shop");
    expect(file.querySelector("pre")?.textContent).toBe("services:\n  web:\n    image: busybox:1.37\n");
    expect(file.textContent).toContain("/opt/stacks/shop/extra.yml");
    expect(file.textContent).toContain("Die Datei gibt es nicht mehr.");
    const [env, missing, partly] = within(file).getAllByTestId("stack-env");
    expect(partly.textContent).toBe("/opt/stacks/shop/prod.envVariablen: AAb Zeile 2 liest Nodvard Deck die Namen nicht mehr sicher.");
    expect(env.textContent).toBe("/opt/stacks/shop/.envVariablen: DB_PASSWORD, TZ");
    expect(missing.textContent).toBe("/opt/stacks/shop/fehlt.envDie Datei gibt es nicht mehr.");
    expect(file.textContent).toContain("Die Werte aus .env zeigt Nodvard Deck nicht");
  });

  it("die Datei eines Stacks wird zur eigenen Vorlage, nur die Compose-Datei", async () => {
    const compose = "services:\n  web:\n    image: busybox:1.37\n";
    serve({ "/own-templates": () => Response.json({ id: "a1b2c3d4e5f6a7b8", name: "Laden", summary: "", compose, updated_at: "2026-10-30T22:00:00+00:00" }, { status: 201 }) });
    render(<ContainersPage />);
    menuAction(await screen.findByTestId("stack-shop"), "Datei ansehen");
    const file = await screen.findByTestId("stack-file-shop");
    expect(within(file).queryByRole("button", { name: "Als Vorlage speichern: /opt/stacks/shop/extra.yml" })).toBeNull();
    fireEvent.click(within(file).getByRole("button", { name: "Als Vorlage speichern: /opt/stacks/shop/compose.yaml" }));
    const name = within(file).getByRole("textbox", { name: "Name der Vorlage" }) as HTMLInputElement;
    expect(name.value).toBe("shop");
    expect(within(file).getByTestId("save-template").textContent).toContain("keine .env");
    fireEvent.change(name, { target: { value: "Laden" } });
    fireEvent.click(within(file).getByRole("button", { name: "Vorlage speichern" }));
    expect(await within(file).findByRole("status")).toHaveTextContent("Als Vorlage „Laden“ gespeichert. Du findest sie unter „Neuer Stack“.");
    expect(requests.filter((r) => r.startsWith("POST "))).toEqual(["POST /api/v1/ext/docker/own-templates"]);
    expect(bodies.at(-1)).toEqual({ name: "Laden", summary: "", compose });
    expect(within(file).queryByTestId("save-template")).toBeNull();
  });

  it("ein Ladefehler ist keine leere Liste, und eine geplatzte Prüfung wird genannt", async () => {
    serve({
      "/stacks/usage": () => Response.json({ usage: {} }),
      "/stacks": () => new Response(JSON.stringify({ detail: "Cannot connect to the Docker daemon" }), { status: 502 }),
    });
    render(<ContainersPage />);
    expect((await screen.findByTestId("load-error")).textContent).toContain("Cannot connect to the Docker daemon");
    expect(screen.queryByText("Auf diesem Server läuft kein Compose-Projekt.")).toBeNull();
  });

  it("nennt, wenn die Prüfung auf Änderungen nicht lief", async () => {
    serve({
      "/stacks/usage": () => Response.json({ usage: {} }),
      "/stacks": () => Response.json({ stacks: [], check_error: "Server nicht erreichbar: timeout" }),
    });
    render(<ContainersPage />);
    expect(await screen.findByText(/ließ sich nicht prüfen: Server nicht erreichbar: timeout/)).toBeInTheDocument();
    expect(screen.getByText("Auf diesem Server läuft kein Compose-Projekt.")).toBeInTheDocument();
  });

  it("ohne hosts.execute gibt es den Reiter nicht", async () => {
    (window.__nodvardDeck.hasPermission as ReturnType<typeof vi.fn>).mockReturnValue(false);
    const urls = serve();
    render(<ContainersPage />);
    await screen.findByText("Noch kein Server mit Docker");
    expect(screen.queryByRole("button", { name: "Stacks" })).toBeNull();
    expect(urls.some((u) => u.includes("/stacks"))).toBe(false);
  });
});

describe("Übernehmen", () => {
  const adoptUrl = (project: string) => `/stacks/${project}/adopt`;

  it("erst prüfen, dann übernehmen; am Ende steht es da", async () => {
    const urls = serve({
      [adoptUrl("media")]: (init) => (init?.method === "POST"
        ? Response.json({ project: "media", adopted: true })
        : Response.json({ ok: true, reasons: [], working_dir: "/opt/stacks/media", config_files: ["/opt/stacks/media/compose.yaml"], env_files: [] })),
    });
    render(<ContainersPage />);
    const media = await screen.findByTestId("stack-media");
    fireEvent.click(within(media).getByRole("button", { name: "Übernehmen" }));
    const panel = await screen.findByTestId("adopt-media");
    expect(panel.textContent).toContain("Am Server ändert sich dabei nichts");
    expect(panel.textContent).toContain("Gemerkt werden der Ordner /opt/stacks/media und /opt/stacks/media/compose.yaml.");
    fireEvent.click(within(panel).getByRole("button", { name: "Jetzt übernehmen" }));
    expect(await screen.findByText("„media“ ist übernommen.")).toBeInTheDocument();
    expect(requests).toContain(`POST /api/v1/ext/docker/hosts/h1${adoptUrl("media")}`);
    expect(bodies[0]).toEqual({ working_dir: "/opt/stacks/media", config_files: ["/opt/stacks/media/compose.yaml"], env_files: [] });
    expect(urls.filter((u) => u.endsWith("/stacks?check=false")).length).toBe(2);
  });

  it("mit Grund dagegen gibt es keinen Knopf", async () => {
    serve({ [adoptUrl("media")]: () => Response.json({ ok: false, reasons: ["Das ist Nodvard Deck selbst."], working_dir: "/opt/x", config_files: [], env_files: [] }) });
    render(<ContainersPage />);
    fireEvent.click(within(await screen.findByTestId("stack-media")).getByRole("button", { name: "Übernehmen" }));
    const panel = await screen.findByTestId("adopt-media");
    expect(panel.textContent).toContain("So lässt sich der Stack nicht übernehmen:Das ist Nodvard Deck selbst.");
    expect(within(panel).queryByRole("button", { name: "Jetzt übernehmen" })).toBeNull();
  });

  it("übernommen, auch ohne Container; loslassen nur nach Rückfrage", async () => {
    serve({ [adoptUrl("leer")]: () => Response.json({ project: "leer", adopted: false }) });
    render(<ContainersPage />);
    const leer = await screen.findByTestId("stack-leer");
    expect(within(leer).getByText("übernommen")).toBeInTheDocument();
    expect(leer.textContent).toContain("gerade keine Container");
    // Ohne Container gibt es nichts, was eine Änderung anwenden könnte.
    expect(leer.textContent).not.toContain("geändert");
    expect(leer.textContent).not.toContain("Nicht geprüft");
    menuAction(leer, "Übernahme aufheben");
    await waitFor(() => expect(window.__nodvardDeck.confirmDialog).toHaveBeenCalled());
    const question = String((window.__nodvardDeck.confirmDialog as ReturnType<typeof vi.fn>).mock.calls[0][0]);
    expect(question).toContain("Container bleiben, wie sie sind");
    expect(question).toContain("verschwindet er danach aus der Liste");
    expect(requests.some((r) => r.startsWith("DELETE"))).toBe(false);

    (window.__nodvardDeck.confirmDialog as ReturnType<typeof vi.fn>).mockResolvedValue(true);
    menuAction(leer, "Übernahme aufheben");
    expect(await screen.findByText("Übernahme von „leer“ aufgehoben.")).toBeInTheDocument();
    expect(requests).toContain(`DELETE /api/v1/ext/docker/hosts/h1${adoptUrl("leer")}`);
  });

  it("nach einem Umzug: Hinweis und „Neu übernehmen“", async () => {
    serve();
    render(<ContainersPage />);
    const moved = await screen.findByTestId("stack-umgezogen");
    expect(moved.textContent).toContain("Übernimm ihn neu");
    expect(within(moved).getByRole("button", { name: "Neu übernehmen" })).toBeInTheDocument();
    expect(within(openMore(moved)).getByRole("button", { name: "Übernahme aufheben" })).toBeInTheDocument();
    expect(within(moved).queryByText("übernommen")).toBeNull();
  });

  it("scheitert das Übernehmen, steht der Grund beim Knopf, die Prüfung bleibt stehen", async () => {
    serve({
      [adoptUrl("media")]: (init) => (init?.method === "POST"
        ? new Response(JSON.stringify({ detail: "Der Stack läuft inzwischen mit anderen Dateien als bei der Prüfung." }), { status: 409 })
        : Response.json({ ok: true, reasons: [], working_dir: "/opt/stacks/media", config_files: ["/opt/stacks/media/compose.yaml"], env_files: ["/opt/stacks/media/prod.env"] })),
    });
    render(<ContainersPage />);
    fireEvent.click(within(await screen.findByTestId("stack-media")).getByRole("button", { name: "Übernehmen" }));
    const panel = await screen.findByTestId("adopt-media");
    expect(panel.textContent).toContain("/opt/stacks/media/compose.yaml, /opt/stacks/media/prod.env");
    fireEvent.click(within(panel).getByRole("button", { name: "Jetzt übernehmen" }));
    expect((await within(panel).findByRole("alert")).textContent).toBe(
      "Übernehmen hat nicht geklappt: Der Stack läuft inzwischen mit anderen Dateien als bei der Prüfung.",
    );
    expect(within(panel).getByRole("button", { name: "Jetzt übernehmen" })).toBeInTheDocument();
    const checks = requests.filter((r) => r.startsWith("GET") && r.endsWith(adoptUrl("media"))).length;
    fireEvent.click(within(panel).getByRole("button", { name: "Prüfung neu laden" }));
    await waitFor(() => expect(requests.filter((r) => r.startsWith("GET") && r.endsWith(adoptUrl("media"))).length).toBe(checks + 1));
  });
});

describe("Stack-Aktionen", () => {
  it.each(["Nodvard Deck", "Nodvard Dock"])("%s zeigt drei Hauptaktionen und den Rest unter Mehr", async (product) => {
    window.__nodvardDeck.getProductName = () => product;
    serve();
    render(<ContainersPage />);
    const app = await screen.findByTestId("stack-app");
    expect(within(app).getAllByRole("button").filter((button) => !button.closest("details")).map((button) => button.textContent)).toEqual(
      ["Anwenden", "Bearbeiten", "Update"],
    );
    const more = within(app).getByTestId("stack-more-app");
    expect(more).not.toHaveAttribute("open");
    expect(more.querySelector("summary")).toHaveAttribute("aria-label", "Mehr: Weitere Aktionen für app");
    openMore(app);
    expect(within(more).getAllByRole("button").map((button) => button.textContent)).toEqual([
      "Datei ansehen", "Aus Git", "Stoppen", "Übernahme aufheben", "Sicherungen", "Löschen",
    ]);
    expect(within(app).queryByRole("button", { name: /Herunterfahren|Images holen/ })).toBeNull();
    expect(within(more).getByRole("button", { name: "Löschen" }).className).toContain("red");
    const media = screen.getByTestId("stack-media");
    expect(within(media).getByRole("button", { name: "Übernehmen" })).toBeInTheDocument();
    expect(within(openMore(media)).getAllByRole("button").map((button) => button.textContent)).toEqual(["Datei ansehen"]);
    expect(within(media).queryByRole("button", { name: /Anwenden|Bearbeiten|Update/ })).toBeNull();
    const leer = screen.getByTestId("stack-leer");
    expect(within(openMore(leer)).queryByRole("button", { name: "Stoppen" })).toBeNull();
    expect(within(leer).getByRole("button", { name: "Anwenden: leer" })).toBeInTheDocument();
    expect(within(leer).getByRole("button", { name: "Update" })).toBeInTheDocument();
  });

  it.each([
    ["Nur anhalten", "docker.stack_stop", "Stoppen", "gestoppt"],
    ["Container entfernen", "docker.stack_down", "Herunterfahren", "heruntergefahren"],
  ])("Stoppen mit „%s“ geht über die Freigabe", async (choice, action, label, result) => {
    serve({
      [`/actions/${action}`]: () => Response.json({ id: "a1", status: "proposed", risk: action.endsWith("down") ? "high" : "medium" }, { status: 202 }),
      "/actions/a1/approve": () => Response.json({ id: "a1", status: "succeeded", result: { output: `Stack „app“ ${result}.` } }),
    });
    render(<ContainersPage />);
    const app = await screen.findByTestId("stack-app");
    menuAction(app, "Stoppen");
    const dialog = await screen.findByRole("dialog", { name: "Stack „app“ stoppen" });
    expect(within(dialog).getByRole("radio", { name: "Nur anhalten" })).toBeChecked();
    expect(dialog.textContent).toContain("Volumes bleiben");
    expect(dialog.textContent).toContain("Container");
    expect(requests.some((r) => r.startsWith("POST"))).toBe(false);
    expect(within(app).getByTestId("stack-more-app")).not.toHaveAttribute("open");
    fireEvent.click(within(dialog).getByRole("radio", { name: choice }));
    if (choice === "Container entfernen") expect(dialog.textContent).toContain("Was nur im Container lag");
    fireEvent.click(within(dialog).getByRole("button", { name: "Stoppen" }));
    expect(await screen.findByText(`Stack „app“ ${result}.`)).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(window.__nodvardDeck.confirmDialog).not.toHaveBeenCalled();
    expect(requests).toContain(`POST /api/v1/hosts/h1/actions/${action}`);
    expect(bodies[0]).toEqual({ payload: { project: "app" }, reason: `Stack „app“ über die Docker-Seite: ${label}.` });
  });

  it("bei gestoppten Containern ist Entfernen vorgewählt, Anhalten gesperrt", async () => {
    serve({
      "/stacks/usage": () => Response.json({ usage: {} }),
      "/stacks": () => Response.json({ stacks: [base({ project: "app", adopted: true, state: "stopped", running: 0, total: 2 })] }),
    });
    render(<ContainersPage />);
    menuAction(await screen.findByTestId("stack-app"), "Stoppen");
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByRole("radio", { name: "Nur anhalten" })).toBeDisabled();
    expect(within(dialog).getByRole("radio", { name: "Container entfernen" })).toBeChecked();
  });

  it("Löschen: der Ordner nur angehakt, mit Warnung, über die Freigabe", async () => {
    const confirm = window.__nodvardDeck.confirmDialog as ReturnType<typeof vi.fn>;
    confirm.mockResolvedValue(true);
    serve({
      "/stacks/app/delete": (init) => init?.method === "POST"
        ? Response.json({ action_id: "d1", status: "proposed", risk: "high", detail: null }, { status: 202 })
        : Response.json({ folder: "/opt/stacks/app", folder_refusal: null }),
      "/actions/d1/approve": () => Response.json({ id: "d1", status: "succeeded", result: {
        output: "Stack „app“ heruntergefahren und gelöscht. Der Ordner /opt/stacks/app ist gelöscht. Die Volumes bleiben; unbenutzte löschst du im Reiter Volumes." } }),
    });
    render(<ContainersPage />);
    menuAction(await screen.findByTestId("stack-app"), "Löschen");
    const panel = await screen.findByTestId("delete-app");
    expect(panel.textContent).toContain("Die Volumes bleiben.");
    expect(within(panel).queryByText(/ein Zurück gibt es nicht/)).toBeNull();
    fireEvent.click(within(panel).getByRole("checkbox"));
    expect(within(panel).getByText(/Sie sind danach weg, ein Zurück gibt es nicht/)).toBeInTheDocument();
    fireEvent.click(within(panel).getByRole("button", { name: "Stack löschen" }));
    expect(await screen.findByText(/Der Ordner \/opt\/stacks\/app ist gelöscht\./)).toBeInTheDocument();
    expect(String(confirm.mock.calls[0][0])).toBe(
      "Stack „app“ löschen? Auch der Ordner /opt/stacks/app mit allen Dateien darin wird gelöscht; ein Zurück gibt es nicht. Die Volumes bleiben.");
    expect(bodies.at(-1)).toEqual({ remove_folder: true });
    expect(screen.queryByTestId("delete-app")).toBeNull();
  });

  it("Löschen: ein Ordner, der bleiben muss, lässt sich nicht anhaken", async () => {
    serve({ "/stacks/app/delete": () => Response.json({ folder: "/opt/stacks/app", folder_refusal: "Den Ordner /opt/stacks/app löscht Nodvard Deck nicht: Darin liegt noch ein anderer Stack." }) });
    render(<ContainersPage />);
    menuAction(await screen.findByTestId("stack-app"), "Löschen");
    const panel = await screen.findByTestId("delete-app");
    expect(within(panel).getByRole("checkbox")).toBeDisabled();
    expect(panel.textContent).toContain("Darin liegt noch ein anderer Stack.");
  });

  it("Löschen: ein Fehler ohne Ergebnis bleibt im Bereich stehen", async () => {
    (window.__nodvardDeck.confirmDialog as ReturnType<typeof vi.fn>).mockResolvedValue(true);
    serve({
      "/stacks/app/delete": (init) => init?.method === "POST"
        ? Response.json({ action_id: "d2", status: "proposed", risk: "high", detail: null }, { status: 202 })
        : Response.json({ folder: "/opt/stacks/app", folder_refusal: null }),
      "/actions/d2/approve": () => Response.json({ id: "d2", status: "failed", result: { error: "Der Stack „app“ ist nicht übernommen." } }),
    });
    render(<ContainersPage />);
    menuAction(await screen.findByTestId("stack-app"), "Löschen");
    const panel = await screen.findByTestId("delete-app");
    fireEvent.click(within(panel).getByRole("button", { name: "Stack löschen" }));
    expect((await within(panel).findByRole("alert")).textContent).toContain("Der Stack „app“ ist nicht übernommen.");
  });

  it("Löschen: ein Teilerfolg steht als Warnung über der Liste", async () => {
    (window.__nodvardDeck.confirmDialog as ReturnType<typeof vi.fn>).mockResolvedValue(true);
    serve({
      "/stacks/app/delete": (init) => init?.method === "POST"
        ? Response.json({ action_id: "d3", status: "proposed", risk: "high", detail: null }, { status: 202 })
        : Response.json({ folder: "/opt/stacks/app", folder_refusal: null }),
      "/actions/d3/approve": () => Response.json({ id: "d3", status: "failed", result: {
        output: "Stack „app“ heruntergefahren.", error: "Der Ordner /opt/stacks/app ließ sich nicht ganz löschen: Permission denied." } }),
    });
    render(<ContainersPage />);
    menuAction(await screen.findByTestId("stack-app"), "Löschen");
    fireEvent.click(within(await screen.findByTestId("delete-app")).getByRole("button", { name: "Stack löschen" }));
    const warning = await screen.findByRole("alert");
    expect(warning.textContent).toContain("Stack „app“ heruntergefahren.");
    expect(warning.textContent).toContain("ließ sich nicht ganz löschen");
    expect(screen.queryByTestId("delete-app")).toBeNull();
  });

  it("Update: wählt die Dienste mit Update, nennt Datenspeicher und bietet den Rückweg an", async () => {
    const confirm = window.__nodvardDeck.confirmDialog as ReturnType<typeof vi.fn>;
    confirm.mockResolvedValue(true);
    const plan = {
      services: [
        { service: "db", container: "app-db-1", image: "postgres:16", status: "update", reason: null, data_store: true, backup: false },
        { service: "web", container: "app-web-1", image: "nginx:1.27", status: "update", reason: null, data_store: false, backup: true },
        { service: "worker", container: "app-worker-1", image: "eigenes:1", status: "local", reason: null, data_store: false, backup: false },
      ],
      updates: ["db", "web"], data_store: true, rollback: ["web"],
    };
    serve({
      "/stacks/app/update": (init) => init?.method === "POST"
        ? Response.json({ action_id: "u1", status: "proposed", risk: "medium", detail: null }, { status: 202 })
        : Response.json(plan),
      "/actions/u1/approve": () => Response.json({ id: "u1", status: "succeeded", result: { output: "Stack „app“ aktualisiert: web. Prüfung danach: läuft stabil. Die alten Images bleiben als Sicherung." } }),
    });
    render(<ContainersPage />);
    fireEvent.click(within(await screen.findByTestId("stack-app")).getByRole("button", { name: "Update" }));
    const panel = await screen.findByTestId("update-app");
    expect(panel.textContent).toContain("selbst gebaut, keine Registry");
    expect(panel.textContent).toContain("Dabei ist ein Datenspeicher (db)");
    fireEvent.click(within(panel).getByRole("checkbox", { name: "db aktualisieren" }));
    expect(panel.textContent).not.toContain("Dabei ist ein Datenspeicher");
    expect(within(panel).getByRole("button", { name: "Zurück zur vorigen Version (web)" })).toBeInTheDocument();
    fireEvent.click(within(panel).getByRole("button", { name: "Jetzt aktualisieren" }));
    expect(await screen.findByText(/Stack „app“ aktualisiert: web\./)).toBeInTheDocument();
    expect(String(confirm.mock.calls[0][0])).toMatch(/^Stack „app“ aktualisieren \(web\)\? /);
    expect(bodies.at(-1)).toEqual({ services: ["web"], expected_services: ["web"], backup: false });
  });

  it("Update: Volumes vorher sichern, mit Größe, Platz und Grund, wenn es nicht geht", async () => {
    (window.__nodvardDeck.confirmDialog as ReturnType<typeof vi.fn>).mockResolvedValue(true);
    const plan = {
      services: [
        { service: "web", container: "app-web-1", image: "nginx:1.27", status: "update", reason: null, data_store: false, backup: false, volumes: ["app_daten"] },
        { service: "cache", container: "app-cache-1", image: "redis:7", status: "update", reason: null, data_store: true, backup: false, volumes: [] },
      ],
      updates: ["web", "cache"], data_store: true, rollback: [],
      volume_backup: { volumes: { app_daten: 2 * 1024 ** 3 }, free_bytes: 50 * 1024 ** 3, folder: "/home/deck/nodvard-sicherungen/app/", error: null },
    };
    serve({
      "/stacks/app/update": (init) => init?.method === "POST"
        ? Response.json({ action_id: "u2", status: "proposed", risk: "high", detail: null }, { status: 202 })
        : Response.json(plan),
      "/actions/u2/approve": () => Response.json({ id: "u2", status: "succeeded", result: { output: "Stack „app“ aktualisiert: web, cache. Volumes gesichert in /home/deck/nodvard-sicherungen/app/x." } }),
    });
    render(<ContainersPage />);
    fireEvent.click(within(await screen.findByTestId("stack-app")).getByRole("button", { name: "Update" }));
    const panel = await screen.findByTestId("update-app");
    const tick = within(panel).getByRole("checkbox", { name: /Volumes vorher sichern \(app_daten: 2(\.0|,0)? GB, frei 50(\.0|,0)? GB\)/ });
    expect(panel.textContent).toContain("Die Archive kommen nach /home/deck/nodvard-sicherungen/app/");
    fireEvent.click(tick);
    fireEvent.click(within(panel).getByRole("button", { name: "Jetzt aktualisieren" }));
    expect(await screen.findByText(/Volumes gesichert in/)).toBeInTheDocument();
    expect(bodies.at(-1)).toEqual({ services: ["web", "cache"], expected_services: ["web", "cache"], backup: true });
    fireEvent.click(within(await screen.findByTestId("stack-app")).getByRole("button", { name: "Update" }));
    expect(await screen.findByRole("checkbox", { name: /Volumes vorher sichern/ })).not.toBeChecked();
  });

  it("Update: ohne Platz lässt sich die Sicherung nicht anhaken", async () => {
    serve({ "/stacks/app/update": () => Response.json({
      services: [{ service: "web", container: "app-web-1", image: "nginx:1.27", status: "update", reason: null, data_store: false, backup: false, volumes: ["app_daten"] }],
      updates: ["web"], data_store: false, rollback: [],
      volume_backup: { volumes: { app_daten: 9 * 1024 ** 3 }, free_bytes: 1024 ** 3, folder: "/home/deck/nodvard-sicherungen/app/", error: "Zu wenig Platz: Die Volumes brauchen bis zu 9 GB, frei sind 1 GB." },
    }) });
    render(<ContainersPage />);
    fireEvent.click(within(await screen.findByTestId("stack-app")).getByRole("button", { name: "Update" }));
    const panel = await screen.findByTestId("update-app");
    expect(within(panel).getByRole("checkbox", { name: /Volumes vorher sichern/ })).toBeDisabled();
    expect(panel.textContent).toContain("Zu wenig Platz");
  });

  it("Update: meldet die Sicherungsmöglichkeit für die gewählte Teilmenge", async () => {
    const web = { service: "web", container: "app-web-1", image: "nginx:1.27", status: "update", reason: null, data_store: false, backup: false, volumes: ["app_data"] };
    const worker = { ...web, service: "worker", container: "app-worker-1", image: "busybox", volumes: ["app_cache"] };
    const all = {
      services: [web, worker], updates: ["web", "worker"], data_store: false, rollback: [],
      volume_backup: { volumes: {}, free_bytes: null, folder: null, error: "Zu viele Volumes." },
    };
    serve({
      "/update/volume-backup": (init) => {
        expect(JSON.parse(String(init?.body))).toEqual({ services: ["web"] });
        return Response.json({ volumes: { app_data: 2048 }, free_bytes: 4096, folder: "/backups/app/", error: null });
      },
      "/update": () => Response.json(all),
    });
    render(<ContainersPage />);
    const app = await screen.findByTestId("stack-app");
    fireEvent.click(within(app).getByRole("button", { name: "Update" }));
    expect(await within(app).findByText("Zu viele Volumes.")).toBeInTheDocument();
    const backup = within(app).getByRole("checkbox", { name: /Volumes vorher sichern/ });
    expect(backup).toBeDisabled();
    const choice = within(app).getByRole("checkbox", { name: "worker aktualisieren" });
    fireEvent.click(choice);
    await waitFor(() => expect(backup).toBeEnabled());
    fireEvent.click(backup);
    expect(backup).toBeChecked();
    fireEvent.click(choice);
    const update = within(app).getByRole("button", { name: "Jetzt aktualisieren" });
    expect(backup).toBeChecked();
    expect(update).toBeDisabled();
    expect(app.textContent).toContain("Nimm den Haken heraus, wenn du ohne Sicherung aktualisieren willst.");
    fireEvent.click(backup);
    expect(backup).not.toBeChecked();
    expect(backup).toBeDisabled();
    expect(update).toBeEnabled();
  });

  describe("Update: gescheiterte Neuberechnung der Sicherung", () => {
    const web = { service: "web", container: "app-web-1", image: "nginx:1.27", status: "update", reason: null, data_store: false, backup: false, volumes: ["app_data"] };
    const worker = { ...web, service: "worker", container: "app-worker-1", image: "busybox", volumes: ["app_cache"] };

    /** Hakt die Sicherung an und wählt dann einen Dienst ab; die Prüfung für den Rest scheitert. */
    async function dropWorker(check: () => Response) {
      vi.mocked(window.__nodvardDeck.confirmDialog).mockResolvedValue(true);
      serve({
        "/update/volume-backup": check,
        "/stacks/app/update": (init) => init?.method === "POST"
          ? Response.json({ action_id: "u3", status: "proposed", risk: "medium", detail: null }, { status: 202 })
          : Response.json({
            services: [web, worker], updates: ["web", "worker"], data_store: false, rollback: [],
            volume_backup: { volumes: { app_data: 2048, app_cache: 1024 }, free_bytes: 4096, folder: "/backups/app/", error: null },
          }),
        "/actions/u3/approve": () => Response.json({ id: "u3", status: "succeeded", result: { output: "Stack „app“ aktualisiert: web." } }),
      });
      render(<ContainersPage />);
      const app = await screen.findByTestId("stack-app");
      fireEvent.click(within(app).getByRole("button", { name: "Update" }));
      const backup = await within(app).findByRole("checkbox", { name: /Volumes vorher sichern/ });
      fireEvent.click(backup);
      fireEvent.click(within(app).getByRole("checkbox", { name: "worker aktualisieren" }));
      const update = within(app).getByRole("button", { name: "Jetzt aktualisieren" });
      expect(update).toBeDisabled();
      expect(await within(app).findByText("Der Server antwortet nicht.")).toBeInTheDocument();
      return { app, backup, update };
    }
    const failure = () => Response.json({ detail: "Der Server antwortet nicht." }, { status: 502 });

    it("der Wunsch bleibt stehen, sperrt das Update und gilt nach erneuter Prüfung", async () => {
      let broken = true;
      const { app, backup, update } = await dropWorker(() => broken
        ? failure() : Response.json({ volumes: { app_data: 2048 }, free_bytes: 4096, folder: "/backups/app/", error: null }));
      expect(backup).toBeChecked();
      expect(update).toBeDisabled();
      broken = false;
      fireEvent.click(within(app).getByRole("button", { name: "Erneut prüfen" }));
      const retry = await within(app).findByRole("button", { name: "Jetzt aktualisieren" });
      await waitFor(() => expect(retry).toBeEnabled());
      expect(within(app).getByRole("checkbox", { name: /Volumes vorher sichern/ })).toBeChecked();
      fireEvent.click(retry);
      expect(await screen.findByText("Stack „app“ aktualisiert: web.")).toBeInTheDocument();
      expect(bodies.at(-1)).toEqual({ services: ["web"], expected_services: ["web"], backup: true });
      fireEvent.click(within(await screen.findByTestId("stack-app")).getByRole("button", { name: "Update" }));
      expect(await screen.findByRole("checkbox", { name: "worker aktualisieren" })).toBeChecked();
      expect(screen.getByRole("checkbox", { name: /Volumes vorher sichern/ })).not.toBeChecked();
    });

    it("ohne Sicherung geht es erst nach dem Abwählen", async () => {
      const { backup, update } = await dropWorker(failure);
      expect(update).toBeDisabled();
      fireEvent.click(backup);
      expect(update).toBeEnabled();
      fireEvent.click(update);
      expect(await screen.findByText("Stack „app“ aktualisiert: web.")).toBeInTheDocument();
      expect(bodies.at(-1)).toEqual({ services: ["web"], expected_services: ["web"], backup: false });
    });

    it("eine gescheiterte Prüfung hat einen eigenen Hinweis", async () => {
      const { app } = await dropWorker(failure);
      expect(app.textContent).toContain("Die Prüfung der Sicherung ist gescheitert.");
      expect(app.textContent).not.toContain("So lassen sich die Volumes nicht sichern.");
    });
  });

  it("Update: auch bei voller Auswahl prüft „Erneut prüfen“ die Sicherung neu", async () => {
    vi.mocked(window.__nodvardDeck.confirmDialog).mockResolvedValue(true);
    const web = { service: "web", container: "app-web-1", image: "nginx:1.27", status: "update", reason: null, data_store: false, backup: false, volumes: ["app_data"] };
    const worker = { ...web, service: "worker", container: "app-worker-1", image: "busybox", volumes: ["app_cache"] };
    let unreadable = true;
    serve({
      "/update/volume-backup": () => Response.json({ volumes: { app_data: 2048 }, free_bytes: 4096, folder: "/backups/app/", error: null }),
      "/stacks/app/update": (init) => init?.method === "POST"
        ? Response.json({ action_id: "u4", status: "proposed", risk: "medium", detail: null }, { status: 202 })
        : Response.json({
          services: [web, worker], updates: ["web", "worker"], data_store: false, rollback: [],
          volume_backup: unreadable
            ? { volumes: { app_data: null, app_cache: null }, free_bytes: null, folder: null, error: "Die Größe der Volumes ließ sich nicht lesen: Zeitüberschreitung" }
            : { volumes: { app_data: 2048, app_cache: 1024 }, free_bytes: 4096, folder: "/backups/app/", error: null },
        }),
      "/actions/u4/approve": () => Response.json({ id: "u4", status: "succeeded", result: { output: "Stack „app“ aktualisiert: web, worker." } }),
    });
    render(<ContainersPage />);
    const app = await screen.findByTestId("stack-app");
    fireEvent.click(within(app).getByRole("button", { name: "Update" }));
    const backup = await within(app).findByRole("checkbox", { name: /Volumes vorher sichern/ });
    const choice = within(app).getByRole("checkbox", { name: "worker aktualisieren" });
    fireEvent.click(choice);
    await waitFor(() => expect(backup).toBeEnabled());
    fireEvent.click(backup);
    fireEvent.click(choice);
    expect(backup).toBeChecked();
    expect(within(app).getByRole("button", { name: "Jetzt aktualisieren" })).toBeDisabled();
    unreadable = false;
    fireEvent.click(within(app).getByRole("button", { name: "Erneut prüfen" }));
    await waitFor(() => expect(within(app).getByRole("button", { name: "Jetzt aktualisieren" })).toBeEnabled());
    expect(within(app).getByRole("checkbox", { name: /Volumes vorher sichern/ })).toBeChecked();
    fireEvent.click(within(app).getByRole("button", { name: "Jetzt aktualisieren" }));
    expect(await screen.findByText("Stack „app“ aktualisiert: web, worker.")).toBeInTheDocument();
    expect(bodies.at(-1)).toEqual({ services: ["web", "worker"], expected_services: ["web", "worker"], backup: true });
  });

  it("Update: nach einem Ladefehler sind die Dienste im ersten Plan ausgewählt", async () => {
    let first = true;
    serve({
      "/stacks/app/update": () => first ? new Response(null, { status: 503 }) : Response.json({
        services: [{ service: "web", image: "nginx", status: "update" }],
        updates: ["web"], rollback: [],
      }),
    });
    render(<ContainersPage />);
    const app = within(await screen.findByTestId("stack-app"));
    fireEvent.click(app.getByRole("button", { name: "Update" }));
    const retry = await app.findByRole("button", { name: "Erneut versuchen" });
    first = false;
    fireEvent.click(retry);
    expect(await app.findByRole("checkbox", { name: "web aktualisieren" })).toBeChecked();
    expect(app.getByRole("button", { name: "Jetzt aktualisieren" })).toBeEnabled();
  });

  it("Update: Erneut prüfen nimmt keine weiteren Dienste in die Auswahl auf", async () => {
    const confirm = vi.mocked(window.__nodvardDeck.confirmDialog);
    confirm.mockResolvedValue(true);
    const web = { service: "web", image: "nginx", status: "update", volumes: ["app_data"] };
    const worker = { service: "worker", image: "busybox", status: "update" };
    const backup = { volumes: { app_data: 2048 }, free_bytes: 4096, folder: "/backups/app/", error: null };
    let first = true;
    serve({
      "/update/volume-backup": () => Response.json(backup),
      "/stacks/app/update": (init) => init?.method === "POST"
        ? Response.json({ action_id: "u4", status: "proposed", risk: "medium", detail: null }, { status: 202 })
        : Response.json({
          services: [web, { ...worker, status: first ? "current" : "update" }],
          updates: first ? ["web"] : ["web", "worker"], rollback: [],
          volume_backup: first ? { ...backup, error: "Zu wenig Platz" } : backup,
        }),
      "/actions/u4/approve": () => Response.json({ id: "u4", status: "succeeded", result: { output: "Stack aktualisiert" } }),
    });
    render(<ContainersPage />);
    const app = within(await screen.findByTestId("stack-app"));
    fireEvent.click(app.getByRole("button", { name: "Update" }));
    expect(await app.findByRole("checkbox", { name: /Volumes vorher sichern/ })).toBeDisabled();
    expect(app.getByRole("button", { name: "Jetzt aktualisieren" })).toBeEnabled();
    first = false;
    fireEvent.click(app.getByRole("button", { name: "Erneut prüfen" }));
    expect(await app.findByRole("checkbox", { name: "worker aktualisieren" })).not.toBeChecked();
    expect(app.getByRole("checkbox", { name: "web aktualisieren" })).toBeChecked();
    fireEvent.click(app.getByRole("button", { name: "Jetzt aktualisieren" }));
    expect(await screen.findByText("Stack aktualisiert")).toBeInTheDocument();
    expect(confirm.mock.calls[0][0]).toContain("(web)");
    expect(bodies.at(-1)).toEqual({ services: ["web"], expected_services: ["web"], backup: false });
  });

  it("Update: ohne benannte Volumes in der Auswahl bleibt der Wunsch stehen und sperrt", async () => {
    vi.mocked(window.__nodvardDeck.confirmDialog).mockResolvedValue(true);
    const web = { service: "web", container: "app-web-1", image: "nginx:1.27", status: "update", reason: null, data_store: false, backup: false, volumes: ["app_data"] };
    const worker = { ...web, service: "worker", container: "app-worker-1", image: "busybox", volumes: [] };
    serve({
      "/update/volume-backup": () => Response.json({ volumes: {}, free_bytes: null, folder: null, error: "Die Dienste mit Update haben keine benannten Volumes." }),
      "/stacks/app/update": (init) => init?.method === "POST"
        ? Response.json({ action_id: "u5", status: "proposed", risk: "medium", detail: null }, { status: 202 })
        : Response.json({
          services: [web, worker], updates: ["web", "worker"], data_store: false, rollback: [],
          volume_backup: { volumes: { app_data: 2048 }, free_bytes: 4096, folder: "/backups/app/", error: null },
        }),
      "/actions/u5/approve": () => Response.json({ id: "u5", status: "succeeded", result: { output: "Stack „app“ aktualisiert: worker." } }),
    });
    render(<ContainersPage />);
    const app = await screen.findByTestId("stack-app");
    fireEvent.click(within(app).getByRole("button", { name: "Update" }));
    fireEvent.click(await within(app).findByRole("checkbox", { name: /Volumes vorher sichern/ }));
    fireEvent.click(within(app).getByRole("checkbox", { name: "web aktualisieren" }));
    const update = within(app).getByRole("button", { name: "Jetzt aktualisieren" });
    expect(within(app).getByRole("checkbox", { name: /Volumes vorher sichern/ })).toBeChecked();
    expect(update).toBeDisabled();
    expect(app.textContent).toContain("Die gewählten Dienste haben keine benannten Volumes.");
    fireEvent.click(within(app).getByRole("checkbox", { name: /Volumes vorher sichern/ }));
    expect(update).toBeEnabled();
    fireEvent.click(update);
    expect(await screen.findByText("Stack „app“ aktualisiert: worker.")).toBeInTheDocument();
    expect(bodies.at(-1)).toEqual({ services: ["worker"], expected_services: ["worker"], backup: false });
  });

  it.each(["busybox:latest", "docker.io/library/busybox:latest", "index.docker.io/library/busybox"])(
    "Update: nennt den Dienst mit dem gleichwertigen Namen %s in der Rückfrage", async (image) => {
      vi.mocked(window.__nodvardDeck.confirmDialog).mockResolvedValue(true);
      const web = { service: "web", container: "app-web-1", image: "busybox", image_key: "busybox:latest",
        status: "update", reason: null, data_store: false, backup: false };
      serve({ "/update": () => Response.json({
        services: [web, { ...web, service: "worker", image, status: "current" },
          { ...web, service: "other", image: "busybox:1", image_key: "busybox:1", status: "current" }],
        updates: ["web"], rollback: [],
      }) });
      render(<ContainersPage />);
      const app = await screen.findByTestId("stack-app");
      fireEvent.click(within(app).getByRole("button", { name: "Update" }));
      fireEvent.click(await within(app).findByRole("button", { name: "Jetzt aktualisieren" }));
      expect(window.__nodvardDeck.confirmDialog).toHaveBeenCalledWith(
        expect.stringContaining("(web, worker)"), expect.anything(),
      );
      await waitFor(() => expect(bodies.at(-1)).toMatchObject({ services: ["web"], expected_services: ["web", "worker"] }));
    },
  );

  it("Update: der Rückweg geht über die eigene Adresse", async () => {
    (window.__nodvardDeck.confirmDialog as ReturnType<typeof vi.fn>).mockResolvedValue(true);
    serve({
      "/stacks/app/rollback": () => Response.json({ action_id: "r1", status: "proposed", risk: "high", detail: null }, { status: 202 }),
      "/stacks/app/update": () => Response.json({ services: [], updates: [], data_store: false, rollback: ["web"] }),
    });
    window.__nodvardDeck.hasPermission = vi.fn((permission: string) => !permission.startsWith("actions.approve:"));
    render(<ContainersPage />);
    fireEvent.click(within(await screen.findByTestId("stack-app")).getByRole("button", { name: "Update" }));
    const panel = await screen.findByTestId("update-app");
    expect(panel.textContent).toContain("Für keinen Dienst meldet die Image-Prüfung gerade ein Update.");
    fireEvent.click(within(panel).getByRole("button", { name: "Zurück zur vorigen Version (web)" }));
    expect(await screen.findByText("Vorgeschlagen. Es fehlt noch die Freigabe durch einen Admin, siehe „Aktionen“.")).toBeInTheDocument();
    expect(requests).toContain("POST /api/v1/ext/docker/hosts/h1/stacks/app/rollback");
  });

  it("Update: nicht angewendete Änderungen sperren, gleiche Images kommen mit, gestoppte bleiben", async () => {
    const confirm = window.__nodvardDeck.confirmDialog as ReturnType<typeof vi.fn>;
    confirm.mockResolvedValue(true);
    let unapplied = ["web"];
    const plan = () => ({
      services: [
        { service: "web", container: "app-web-1", image: "nginx:1.27", status: "update", reason: null, data_store: false, backup: true, backup_at: "2026-10-14T08:00:00+00:00" },
        { service: "web2", container: "app-web2-1", image: "nginx:1.27", status: "current", reason: null, data_store: false, backup: false },
        { service: "cron", container: "app-cron-1", image: "busybox:1.37", status: "update", reason: null, data_store: false, backup: false, stopped: true },
      ],
      updates: ["web"], data_store: false, rollback: ["web"], unapplied, unapplied_error: null,
    });
    serve({
      "/stacks/app/update": (init) => init?.method === "POST"
        ? Response.json({ action_id: "u2", status: "proposed", risk: "medium", detail: null }, { status: 202 })
        : Response.json(plan()),
      "/actions/u2/approve": () => Response.json({ id: "u2", status: "failed", result: { error: "Update von web, web2 nicht sauber gelaufen. Zurück auf der vorigen Version, sie läuft wieder." } }),
    });
    render(<ContainersPage />);
    fireEvent.click(within(await screen.findByTestId("stack-app")).getByRole("button", { name: "Update" }));
    let panel = await screen.findByTestId("update-app");
    expect(within(panel).getByRole("alert").textContent).toContain("In der Datei steht für web etwas anderes, als gerade läuft.");
    expect(within(panel).getByRole("button", { name: "Jetzt aktualisieren" })).toBeDisabled();
    expect(within(panel).getByRole("button", { name: /^Zurück zur vorigen Version \(web, Sicherung vom 14\.10\.2026\)$/ })).toBeDisabled();
    expect(within(panel).queryByRole("checkbox", { name: "cron aktualisieren" })).toBeNull();
    expect(panel.textContent).toContain("Gestoppte Dienste aktualisiert Deck hier nicht");
    expect(panel.textContent).toContain("web2 nutzt dasselbe Image und kommt mit.");
    unapplied = [];
    fireEvent.click(within(await screen.findByTestId("stack-app")).getByRole("button", { name: "Update" }));
    fireEvent.click(within(await screen.findByTestId("stack-app")).getByRole("button", { name: "Update" }));
    panel = await screen.findByTestId("update-app");
    await waitFor(() => expect(within(panel).getByRole("button", { name: "Jetzt aktualisieren" })).toBeEnabled());
    fireEvent.click(within(panel).getByRole("button", { name: "Jetzt aktualisieren" }));
    const warning = await screen.findByRole("alert");
    expect(warning.textContent).toContain("nicht sauber gelaufen");
    expect(screen.queryByTestId("update-app")).toBeNull();
    expect(String(confirm.mock.calls[0][0])).toMatch(/^Stack „app“ aktualisieren \(web, web2\)\? /);
    expect(bodies.at(-1)).toEqual({ services: ["web"], expected_services: ["web", "web2"], backup: false });
  });

  it("Umzug von Portainer: Ordner, Warnung und Freigabe", async () => {
    const confirm = window.__nodvardDeck.confirmDialog as ReturnType<typeof vi.fn>;
    confirm.mockResolvedValue(true);
    serve({
      "/stacks/portainer/from-portainer": (init) => init?.method === "POST"
        ? Response.json({ action_id: "p1", status: "proposed", risk: "high", detail: null }, { status: 202 })
        : Response.json({ project: "portainer", folder: "/opt/stacks/portainer", portainer_id: "3", services: ["app"], problem: null }),
      "/actions/p1/approve": () => Response.json({ id: "p1", status: "succeeded", result: {
        output: "Stack „portainer“ liegt jetzt in /opt/stacks/portainer und ist übernommen. Prüfung danach: Container läuft stabil." } }),
    });
    render(<ContainersPage />);
    fireEvent.click(within(await screen.findByTestId("stack-portainer")).getByRole("button", { name: "Von Portainer übernehmen" }));
    const panel = await screen.findByTestId("portainer-portainer");
    expect(panel.textContent).toContain("/opt/stacks/portainer");
    expect(panel.textContent).toContain("Lösche den Stack danach nicht in Portainer");
    expect(panel.textContent).toContain("was nur in den alten Containern lag und nicht in einem Volume oder Ordner, geht dabei verloren.");
    fireEvent.click(within(panel).getByRole("button", { name: "Umziehen" }));
    expect(await screen.findByText(/liegt jetzt in \/opt\/stacks\/portainer/)).toBeInTheDocument();
    expect(String(confirm.mock.calls[0][0])).toMatch(/^Stack „portainer“ von Portainer nach \/opt\/stacks\/portainer holen/);
    expect(String(confirm.mock.calls[0][0])).toContain("was nur in den alten Containern lag und nicht in einem Volume oder Ordner, ist danach weg.");
    expect(requests).toContain("POST /api/v1/ext/docker/hosts/h1/stacks/portainer/from-portainer");
  });

  it("Umzug von Portainer: ein Grund sperrt den Knopf", async () => {
    serve({ "/stacks/portainer/from-portainer": () => Response.json({
      project: "portainer", folder: "/opt/stacks/portainer", portainer_id: "3", services: ["app"],
      problem: "„app“ bindet ./daten ein. Die Daten liegen auf dem Server unter /data/compose/3/daten.",
    }) });
    render(<ContainersPage />);
    fireEvent.click(within(await screen.findByTestId("stack-portainer")).getByRole("button", { name: "Von Portainer übernehmen" }));
    const panel = await screen.findByTestId("portainer-portainer");
    expect(within(panel).getByRole("alert").textContent).toContain("/data/compose/3/daten");
    expect(within(panel).getByRole("button", { name: "Umziehen" })).toBeDisabled();
  });

  it("Nodvard Deck selbst bekommt keinen Umzug", async () => {
    const own = base({ project: "deck", source: "portainer", working_dir: "/data/compose/9", config_files: [], changes: null, changed: null, is_self: true });
    STACKS.push(own);
    try {
      serve();
      render(<ContainersPage />);
      const row = await screen.findByTestId("stack-deck");
      expect(within(row).queryByRole("button", { name: "Von Portainer übernehmen" })).toBeNull();
      expect(within(await screen.findByTestId("stack-portainer")).getByRole("button", { name: "Von Portainer übernehmen" })).toBeInTheDocument();
    } finally {
      STACKS.pop();
    }
  });

  it("Umzug von Portainer: ein gestoppter Stack wird vorher genannt", async () => {
    const confirm = window.__nodvardDeck.confirmDialog as ReturnType<typeof vi.fn>;
    confirm.mockResolvedValue(false);
    serve({ "/stacks/portainer/from-portainer": () => Response.json({
      project: "portainer", folder: "/opt/stacks/portainer", portainer_id: "3", services: ["app"], stopped: true, problem: null,
    }) });
    render(<ContainersPage />);
    fireEvent.click(within(await screen.findByTestId("stack-portainer")).getByRole("button", { name: "Von Portainer übernehmen" }));
    const panel = await screen.findByTestId("portainer-portainer");
    expect(panel.textContent).toContain("Der Stack ist gerade gestoppt; der Umzug startet ihn.");
    fireEvent.click(within(panel).getByRole("button", { name: "Umziehen" }));
    await waitFor(() => expect(confirm).toHaveBeenCalled());
    expect(String(confirm.mock.calls[0][0])).toContain("Der Stack ist gerade gestoppt; der Umzug startet ihn.");
    expect(requests.some((r) => r.startsWith("POST"))).toBe(false);
  });

  it("Images holen liegt unter Update und nennt eine ausstehende Freigabe", async () => {
    (window.__nodvardDeck.confirmDialog as ReturnType<typeof vi.fn>).mockResolvedValue(true);
    (window.__nodvardDeck.hasPermission as ReturnType<typeof vi.fn>).mockImplementation((p: string) => !p.startsWith("actions.approve"));
    serve({
      "/stacks/app/update": () => Response.json({ services: [], updates: [], data_store: false, rollback: [] }),
      "/actions/docker.stack_pull": () => Response.json({ id: "a2", status: "proposed", risk: "medium" }, { status: 202 }),
    });
    render(<ContainersPage />);
    const app = await screen.findByTestId("stack-app");
    expect(within(openMore(app)).queryByRole("button", { name: /Images holen/ })).toBeNull();
    fireEvent.click(within(app).getByRole("button", { name: "Update" }));
    const panel = await screen.findByTestId("update-app");
    fireEvent.click(within(panel).getByRole("button", { name: "Images holen" }));
    expect(await screen.findByText(/^Stack „app“, Images holen: vorgeschlagen/)).toBeInTheDocument();
    expect(String((window.__nodvardDeck.confirmDialog as ReturnType<typeof vi.fn>).mock.calls[0][0])).toMatch(/^Images für den Stack „app“ neu holen\? /);
    expect(bodies[0]).toEqual({ payload: { project: "app" }, reason: "Stack „app“ über die Docker-Seite: Images holen." });
  });

  it("Images holen lässt den Sicherungswunsch für diesen Stack stehen", async () => {
    (window.__nodvardDeck.confirmDialog as ReturnType<typeof vi.fn>).mockResolvedValue(true);
    (window.__nodvardDeck.hasPermission as ReturnType<typeof vi.fn>).mockImplementation((p: string) => !p.startsWith("actions.approve"));
    let first = true;
    let reload!: (response: Response) => void;
    serve({
      "/stacks?check=false": () => {
        if (!first) return new Promise<Response>((resolve) => { reload = resolve; });
        first = false;
        return Response.json({ stacks: STACKS, check_error: null });
      },
      "/actions/docker.stack_pull": () => Response.json({ id: "a2", status: "proposed", risk: "medium" }, { status: 202 }),
      "/stacks/app/update": (init) => init?.method === "POST"
        ? Response.json({ action_id: "u2", status: "proposed", risk: "high" }, { status: 202 })
        : Response.json({
          services: [{ service: "web", image: "nginx", status: "update", volumes: ["app_data"] }],
          updates: ["web"], rollback: [],
          volume_backup: { volumes: { app_data: 2048 }, free_bytes: 4096, folder: "/backups/app/", error: null },
        }),
    });
    render(<ContainersPage />);
    const backup = () => screen.findByRole("checkbox", { name: /Volumes vorher sichern/ });
    fireEvent.click(within(await screen.findByTestId("stack-app")).getByRole("button", { name: "Update" }));
    fireEvent.click(await backup());
    fireEvent.click(screen.getByRole("button", { name: "Images holen" }));
    await screen.findByText("Lade die Stacks …");
    reload(Response.json({ stacks: STACKS, check_error: null }));
    expect(await backup()).toBeChecked();
    fireEvent.click(screen.getByRole("button", { name: "Jetzt aktualisieren" }));
    await waitFor(() => expect(bodies.at(-1)).toMatchObject({ backup: true }));
  });

  describe("Update nach einer Stack-Aktion", () => {
    const services = ["web", "worker", "db", "cache"].map((service) => ({
      service, image: service, status: "update", volumes: [service + "_data"],
    }));
    const backup = { volumes: { web_data: 2048, db_data: 1024 }, free_bytes: 4096, folder: "/backups/app/", error: null };
    const plan = (updates: string[], error: string | null = null) => Response.json({
      services: services.map((s) => updates.includes(s.service) ? s : { ...s, status: "current" }),
      updates, rollback: [], volume_backup: { ...backup, error },
    });

    async function openUpdate(updates: () => string[], approve = false, backupError: () => string | null = () => null) {
      vi.mocked(window.__nodvardDeck.confirmDialog).mockResolvedValue(true);
      vi.mocked(window.__nodvardDeck.hasPermission).mockImplementation((p) => approve || !p.startsWith("actions.approve"));
      let first = true;
      let reload!: (response: Response) => void;
      serve({
        "/stacks?check=false": () => {
          if (!first) return new Promise<Response>((resolve) => { reload = resolve; });
          first = false;
          return Response.json({ stacks: STACKS, check_error: null });
        },
        "/actions/docker.stack_": () => Response.json({ id: "a1", status: "proposed", risk: "medium" }, { status: 202 }),
        "/actions/a1/approve": () => Response.json({ id: "a1", status: "succeeded", result: { output: "Angewendet." } }),
        "/actions/u1/approve": () => Response.json({ id: "u1", status: "succeeded", result: { output: "Stack „app“ aktualisiert: web." } }),
        "/update/volume-backup": () => Response.json(backup),
        "/stacks/app/update": (init) => init?.method === "POST"
          ? Response.json({ action_id: "u1", status: "proposed", risk: "medium" }, { status: 202 })
          : plan(updates(), backupError()),
      });
      render(<ContainersPage />);
      fireEvent.click(within(await screen.findByTestId("stack-app")).getByRole("button", { name: "Update" }));
      return async (action?: string) => {
        if (action) fireEvent.click(screen.getByRole("button", { name: action }));
        await screen.findByText("Lade die Stacks …");
        reload(Response.json({ stacks: STACKS, check_error: null }));
      };
    }

    it.each(["gelaufen", "vorgeschlagen"])("Anwenden bei einem anderen Stack, %s, erhält den Sicherungswunsch", async (state) => {
      const reload = await openUpdate(() => ["web"], state === "gelaufen");
      fireEvent.click(await screen.findByRole("checkbox", { name: /Volumes vorher sichern/ }));
      await reload("Anwenden: leer");
      await screen.findByText(state === "gelaufen" ? /Angewendet[.]/ : /Stack „leer“, Anwenden: vorgeschlagen/);
      expect(await screen.findByRole("checkbox", { name: /Volumes vorher sichern/ })).toBeChecked();
      fireEvent.click(screen.getByRole("button", { name: "Jetzt aktualisieren" }));
      await waitFor(() => expect(bodies.at(-1)).toMatchObject({ services: ["web"], backup: true }));
    });

    it.each([true, false])("nach dem Vorschlag für web mit direkter Freigabe %s", async (approve) => {
      let updates = ["web", "worker"];
      const reload = await openUpdate(() => updates, approve);
      fireEvent.click(await screen.findByRole("checkbox", { name: /Volumes vorher sichern/ }));
      fireEvent.click(screen.getByRole("checkbox", { name: "worker aktualisieren" }));
      await waitFor(() => expect(screen.getByRole("button", { name: "Jetzt aktualisieren" })).toBeEnabled());
      fireEvent.click(screen.getByRole("button", { name: "Jetzt aktualisieren" }));
      await screen.findByText(approve ? "Stack „app“ aktualisiert: web." : /^Vorgeschlagen[.]/);
      expect(requests.includes("POST /api/v1/actions/u1/approve")).toBe(approve);
      expect(bodies.at(-1)).toMatchObject({ services: ["web"], backup: true });

      updates = ["worker"];
      await reload();
      fireEvent.click(within(await screen.findByTestId("stack-app")).getByRole("button", { name: "Update" }));
      const worker = await screen.findByRole("checkbox", { name: "worker aktualisieren" });
      if (approve) {
        expect(worker).toBeChecked();
        expect(screen.getByRole("checkbox", { name: /Volumes vorher sichern/ })).not.toBeChecked();
      } else {
        expect(worker).not.toBeChecked();
        expect(screen.getByRole("button", { name: "Jetzt aktualisieren" })).toBeDisabled();
        fireEvent.click(worker);
        expect(screen.getByRole("checkbox", { name: /Volumes vorher sichern/ })).toBeChecked();
      }
    });

    it("Erneut prüfen erhält den Sicherungswunsch, wenn das letzte gewählte Update entfällt", async () => {
      let updates = ["web", "worker"];
      serve({
        "/update/volume-backup": () => Response.json({ detail: "Der Stand hat sich geändert (web)." }, { status: 409 }),
        "/stacks/app/update": () => plan(updates),
      });
      render(<ContainersPage />);
      fireEvent.click(within(await screen.findByTestId("stack-app")).getByRole("button", { name: "Update" }));
      fireEvent.click(await screen.findByRole("checkbox", { name: /Volumes vorher sichern/ }));
      updates = ["worker"];
      fireEvent.click(screen.getByRole("checkbox", { name: "worker aktualisieren" }));
      await screen.findByText(/Der Stand hat sich geändert/);
      fireEvent.click(screen.getByRole("button", { name: "Erneut prüfen" }));
      await waitFor(() => expect(screen.queryByRole("checkbox", { name: "web aktualisieren" })).toBeNull());
      const worker = await screen.findByRole("checkbox", { name: "worker aktualisieren" });
      expect(worker).not.toBeChecked();
      expect(screen.getByRole("button", { name: "Jetzt aktualisieren" })).toBeDisabled();
      fireEvent.click(worker);
      expect(screen.getByRole("checkbox", { name: /Volumes vorher sichern/ })).toBeChecked();
    });

    it("Images holen erhält die leere Auswahl nach der erneuten Prüfung des einzigen Updates", async () => {
      let updates = ["web"];
      let error: string | null = null;
      const reload = await openUpdate(() => updates, false, () => error);
      fireEvent.click(await screen.findByRole("checkbox", { name: /Volumes vorher sichern/ }));
      error = "Zu wenig Platz";
      await reload("Images holen");
      const retry = await screen.findByRole("button", { name: "Erneut prüfen" });
      expect(screen.getByRole("checkbox", { name: "web aktualisieren" })).toBeChecked();
      updates = ["worker"];
      error = null;
      fireEvent.click(retry);
      expect(await screen.findByRole("checkbox", { name: "worker aktualisieren" })).not.toBeChecked();

      await reload("Images holen");
      const worker = await screen.findByRole("checkbox", { name: "worker aktualisieren" });
      expect(worker).not.toBeChecked();
      expect(screen.getByRole("button", { name: "Jetzt aktualisieren" })).toBeDisabled();
      fireEvent.click(worker);
      expect(screen.getByRole("checkbox", { name: /Volumes vorher sichern/ })).toBeChecked();
    });

    it("eine bewusst leere Auswahl bleibt beim Neuladen leer", async () => {
      const reload = await openUpdate(() => ["web"]);
      fireEvent.click(await screen.findByRole("checkbox", { name: "web aktualisieren" }));
      await reload("Images holen");
      expect(await screen.findByRole("checkbox", { name: "web aktualisieren" })).not.toBeChecked();
    });

    it("Images holen wählt ohne eigene Dienstauswahl auch neue Updates aus", async () => {
      let updates = ["web"];
      const reload = await openUpdate(() => updates);
      fireEvent.click(await screen.findByRole("checkbox", { name: /Volumes vorher sichern/ }));
      updates = ["web", "worker"];
      await reload("Images holen");
      expect(await screen.findByRole("checkbox", { name: "worker aktualisieren" })).toBeChecked();
      expect(screen.getByRole("checkbox", { name: "web aktualisieren" })).toBeChecked();
    });

    it.each(["Images holen", "Anwenden: leer"])("%s erhält die geänderte Auswahl", async (action) => {
      let updates = ["web", "worker"];
      const reload = await openUpdate(() => updates);
      fireEvent.click(await screen.findByRole("checkbox", { name: "worker aktualisieren" }));
      await waitFor(() => expect(screen.getByRole("checkbox", { name: /Volumes vorher sichern/ })).toBeEnabled());
      updates = ["web", "worker", "cache"];
      await reload(action);
      expect(await screen.findByRole("checkbox", { name: "worker aktualisieren" })).not.toBeChecked();
      expect(screen.getByRole("checkbox", { name: "cache aktualisieren" })).not.toBeChecked();
      fireEvent.click(screen.getByRole("button", { name: "Jetzt aktualisieren" }));
      await waitFor(() => expect(bodies.at(-1)).toEqual({ services: ["web"], expected_services: ["web"], backup: false }));
    });

    it.each(["neu", "aktuell"])("Erneut prüfen lädt den Plan bei einem Dienst mit Status %s", async (state) => {
      let updates = ["web", "worker", "db"];
      const checks = vi.fn((init?: RequestInit) => {
        const selected = JSON.parse(String(init?.body)).services;
        if (selected.some((s: string) => !updates.includes(s))) {
          return Response.json({ detail: "Der Stand hat sich geändert (db); bitte neu laden." }, { status: 409 });
        }
        if (updates.length === 3) return Response.json({ detail: "Der Server antwortet nicht." }, { status: 502 });
        return Response.json(backup);
      });
      serve({ "/update/volume-backup": checks, "/stacks/app/update": () => plan(updates) });
      render(<ContainersPage />);
      fireEvent.click(within(await screen.findByTestId("stack-app")).getByRole("button", { name: "Update" }));
      const worker = await screen.findByRole("checkbox", { name: "worker aktualisieren" });
      if (state === "aktuell") updates = ["web", "worker"];
      fireEvent.click(worker);
      await screen.findByText(state === "aktuell" ? /Der Stand hat sich geändert/ : "Der Server antwortet nicht.");
      if (state === "neu") updates = [...updates, "cache"];
      fireEvent.click(screen.getByRole("button", { name: "Erneut prüfen" }));
      await waitFor(() => expect(checks).toHaveBeenCalledTimes(2));
      expect(JSON.parse(String(checks.mock.calls[1][0]?.body))).toEqual({ services: state === "neu" ? ["db", "web"] : ["web"] });
      expect(screen.getByRole("checkbox", { name: "web aktualisieren" })).toBeChecked();
      expect(screen.getByRole("checkbox", { name: "worker aktualisieren" })).not.toBeChecked();
      if (state === "neu") expect(screen.getByRole("checkbox", { name: "cache aktualisieren" })).not.toBeChecked();
      else expect(screen.queryByRole("checkbox", { name: "db aktualisieren" })).toBeNull();
      await waitFor(() => expect(screen.getByRole("checkbox", { name: /Volumes vorher sichern/ })).toBeEnabled());
    });
  });

  it("der Sicherungswunsch gehört zu Server und Stack", async () => {
    const stacks = [
      base({ project: "app", adopted: true, working_dir: "/opt/stacks/app", config_files: ["/opt/stacks/app/compose.yaml"],
        containers: [{ name: "app-web-1", service: "web", state: "running", status: "Up" }] }),
      base({ project: "wiki", adopted: true, working_dir: "/opt/stacks/wiki", config_files: ["/opt/stacks/wiki/compose.yaml"],
        containers: [{ name: "wiki-db-1", service: "db", state: "running", status: "Up" }] }),
    ];
    serve({
      "/stacks?check=false": () => Response.json({ stacks, check_error: null }),
      "/stacks/usage": () => Response.json({ usage: {} }),
      "/stacks/app/update": () => Response.json({
        services: [{ service: "web", container: "app-web-1", image: "nginx", status: "update", volumes: ["app_data"] }],
        updates: ["web"], rollback: [],
        volume_backup: { volumes: { app_data: 2048 }, free_bytes: 4096, folder: "/backups/app/", error: null },
      }),
      "/stacks/wiki/update": () => Response.json({
        services: [{ service: "db", container: "wiki-db-1", image: "postgres", status: "update", volumes: ["wiki_data"] }],
        updates: ["db"], rollback: [],
        volume_backup: { volumes: { wiki_data: 1024 }, free_bytes: 4096, folder: "/backups/wiki/", error: null },
      }),
      "/ext/docker/hosts": () => Response.json({ hosts: [{ id: "h1", name: "pi" }, { id: "h2", name: "nas" }] }),
    });
    render(<ContainersPage />);
    async function openUpdate(project: string) {
      fireEvent.click(within(await screen.findByTestId(`stack-${project}`)).getByRole("button", { name: "Update" }));
      return screen.findByRole("checkbox", { name: new RegExp(`Volumes vorher sichern.*${project}_data`) });
    }
    fireEvent.click(await openUpdate("app"));
    expect(await openUpdate("wiki")).not.toBeChecked();
    expect(await openUpdate("app")).toBeChecked();
    const server = screen.getByRole("combobox", { name: "Server" });
    fireEvent.change(server, { target: { value: "h2" } });
    expect(await openUpdate("app")).not.toBeChecked();
    fireEvent.change(server, { target: { value: "h1" } });
    expect(await openUpdate("app")).toBeChecked();
  });

  it("Images holen wartet auch auf eine laufende Aktion eines anderen Stacks", async () => {
    const confirm = window.__nodvardDeck.confirmDialog as ReturnType<typeof vi.fn>;
    confirm.mockResolvedValue(true);
    serve({
      "/actions/docker.stack_up": () => new Promise<Response>(() => {}),
      "/stacks/leer/update": () => Response.json({ services: [], updates: [], data_store: false, rollback: [] }),
    });
    render(<ContainersPage />);
    fireEvent.click(within(await screen.findByTestId("stack-app")).getByRole("button", { name: "Anwenden: app" }));
    await waitFor(() => expect(requests).toContain("POST /api/v1/hosts/h1/actions/docker.stack_up"));
    fireEvent.click(within(screen.getByTestId("stack-leer")).getByRole("button", { name: "Update" }));
    const panel = await screen.findByTestId("update-leer");
    const pull = within(panel).getByRole("button", { name: "Images holen" });
    expect(pull).toBeDisabled();
    fireEvent.click(pull);
    expect(confirm).toHaveBeenCalledOnce();
    expect(requests.filter((request) => request.startsWith("POST"))).toEqual(["POST /api/v1/hosts/h1/actions/docker.stack_up"]);
  });

  it("Images holen bleibt ohne Container, beim Laden und bei einem Ladefehler erreichbar", async () => {
    const confirm = window.__nodvardDeck.confirmDialog as ReturnType<typeof vi.fn>;
    confirm.mockResolvedValue(false);
    let answer!: (response: Response) => void;
    serve({ "/stacks/leer/update": () => new Promise<Response>((resolve) => { answer = resolve; }) });
    render(<ContainersPage />);
    const leer = await screen.findByTestId("stack-leer");
    fireEvent.click(within(leer).getByRole("button", { name: "Update" }));
    expect(within(leer).getByText("Lade die Übersicht …")).toBeInTheDocument();
    fireEvent.click(within(leer).getByRole("button", { name: "Images holen" }));
    await waitFor(() => expect(confirm).toHaveBeenCalledOnce());
    await act(async () => { answer(Response.json({ detail: "Server nicht erreichbar" }, { status: 502 })); });
    expect(await within(leer).findByText(/Server nicht erreichbar/)).toBeInTheDocument();
    fireEvent.click(within(leer).getByRole("button", { name: "Images holen" }));
    await waitFor(() => expect(confirm).toHaveBeenCalledTimes(2));
    expect(requests.some((r) => r.startsWith("POST"))).toBe(false);
  });

  it.each(["Abbrechen", "Escape"])("Stoppen mit „%s“ löst keine Aktion aus", async (cancel) => {
    serve();
    render(<ContainersPage />);
    menuAction(await screen.findByTestId("stack-app"), "Stoppen");
    const dialog = await screen.findByRole("dialog");
    if (cancel === "Escape") fireEvent(dialog, new Event("cancel", { cancelable: true }));
    else fireEvent.click(within(dialog).getByRole("button", { name: "Abbrechen" }));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(requests.some((r) => r.startsWith("POST"))).toBe(false);
  });

});

describe("Bearbeiten", () => {
  it("öffnet den Editor nur bei übernommenen Stacks und lädt nach dem Speichern die Liste neu", async () => {
    serve({
      "/stacks/app/file": () => Response.json({ project: "app", working_dir: "/opt/stacks/x", files: [
        { path: "/opt/stacks/x/compose.yaml", content: "services: {}\n", error: null, sha256: "a".repeat(64) },
      ] }),
    });
    render(<ContainersPage />);
    const app = await screen.findByTestId("stack-app");
    fireEvent.click(within(app).getByRole("button", { name: "Bearbeiten" }));
    expect(await screen.findByTestId("stack-editor-app")).toBeInTheDocument();
    fireEvent.click(within(screen.getByTestId("stack-editor-app")).getByRole("button", { name: "Schließen" }));
    await waitFor(() => expect(screen.queryByTestId("stack-editor-app")).toBeNull());
  });

  it("ein anderer Knopf schließt den Editor mit offener Änderung nur nach Rückfrage", async () => {
    serve({
      "/stacks/app/file": () => Response.json({ project: "app", working_dir: "/opt/stacks/x", files: [
        { path: "/opt/stacks/x/compose.yaml", content: "services: {}\n", error: null, sha256: "a".repeat(64) },
      ] }),
    });
    const confirm = window.__nodvardDeck.confirmDialog as ReturnType<typeof vi.fn>;
    confirm.mockResolvedValue(false);
    render(<ContainersPage />);
    const app = await screen.findByTestId("stack-app");
    fireEvent.click(within(app).getByRole("button", { name: "Bearbeiten" }));
    fireEvent.change(await screen.findByRole("textbox", { name: "Inhalt von compose.yaml" }), { target: { value: "geändert\n" } });
    menuAction(app, "Datei ansehen");
    await waitFor(() => expect(confirm).toHaveBeenCalledWith("Deine Änderung im Editor ist noch nicht gespeichert. Verwerfen?", { confirmLabel: "Verwerfen" }));
    expect(screen.getByTestId("stack-editor-app")).toBeInTheDocument();
    confirm.mockResolvedValue(true);
    menuAction(app, "Datei ansehen");
    await waitFor(() => expect(screen.queryByTestId("stack-editor-app")).toBeNull());
  });
});

describe("Neuer Stack", () => {
  it("öffnet das Formular über der Liste", async () => {
    serve({ "/new-stack": () => Response.json({ root: "/opt/stacks", default: "/opt/stacks", root_state: "dir", root_problem: null, setting_problem: null, home: "/home/deck" }) });
    render(<ContainersPage />);
    await screen.findByTestId("stacks");
    fireEvent.click(screen.getByRole("button", { name: "Neuer Stack" }));
    expect(await screen.findByTestId("new-stack")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Neuer Stack" })).toBeNull();
  });
});

describe("changesText", () => {
  it("nennt nur, was aussteht", () => {
    expect(changesText({ changed: [], added: [], removed: ["alt", "rest"] })).toBe("nicht mehr in der Datei: alt, rest");
    expect(changesText({ changed: [], added: [], removed: [] })).toBe("");
  });

  it("Container mit ihrem Zustand, wenn er vom Laufen abweicht", () => {
    expect(membersText([
      { name: "a", service: "a", state: "running", status: "Up" },
      { name: "b", service: "b", state: "exited", status: "Exited (0)" },
      { name: "c", service: "c", state: "restarting", status: "Restarting (1)" },
    ])).toBe("a, b (gestoppt), c (startet neu)");
  });
});

it("Dock erklärt die Übernahme eines Stacks", async () => {
  window.__nodvardDeck.getProductName = () => "Nodvard Dock";
  serve({ "/stacks/media/adopt": () => Response.json({ ok: true, reasons: [], working_dir: "/opt/stacks/media", config_files: [], env_files: [] }) });
  render(<ContainersPage />);
  const row = await screen.findByTestId("stack-media");
  fireEvent.click(within(row).getByRole("button", { name: "Übernehmen" }));
  expect(await screen.findByText(/Übernehmen heißt: Nodvard Dock merkt sich/)).toBeInTheDocument();
});
