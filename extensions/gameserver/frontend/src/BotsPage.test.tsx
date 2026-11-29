import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { BotsPage } from "./BotsPage";

const TEMPLATES = [
  { id: "python", label: "Python", description: "Ein einfacher Bot in Python." },
  { id: "discord-node", label: "Discord (Node.js)", description: "Ein Discord-Bot mit discord.js." },
];
const DATA = {
  bots: [], hosts: [{ host_id: "h1", name: "bot-pi" }], templates: TEMPLATES, tag: "bots",
  limits: { memory_mb: [128, 4096], cpus: [0.25, 4] },
};

const ok = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });

let data: unknown;
let check: unknown;
let calls: { url: string; method: string; body?: string }[];

beforeEach(() => {
  data = DATA;
  check = { ok: true, docker_version: "27.3.1" };
  calls = [];
  window.history.replaceState({}, "", "/ext/gameserver/bots");
  window.__nodvardDeck = {
    React: undefined as never, ReactDOM: undefined as never, ReactJsxRuntime: undefined as never,
    getAccessToken: () => "tok", confirmDialog: vi.fn().mockResolvedValue(true), promptDialog: vi.fn(), hasPermission: vi.fn().mockReturnValue(true),
  };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input.toString();
    const method = init?.method ?? "GET";
    calls.push({ url, method, body: init?.body as string | undefined });
    if (url.endsWith("/ext/gameserver/bots") && method === "GET") return data instanceof Response ? data.clone() : ok(data);
    if (url.endsWith("/bots/hosts/h1/check")) return ok(check);
    if (url.endsWith("/bots/hosts/h1/search")) return ok({ found: [{ name: "gefunden", complete: true }, { name: "halber-bot", complete: false }] });
    if (url.endsWith("/bots/hosts/h1/import")) return ok({ imported: ["gefunden"] });
    if (url.endsWith("/ext/gameserver/bots") && method === "POST") return ok({ action_id: "a1", status: "proposed", risk: "medium" });
    if (url.endsWith("/actions/a1/approve")) return ok({ id: "a1", status: "succeeded" });
    throw new Error(`Unerwarteter Fetch: ${method} ${url}`);
  }));
});

describe("BotsPage", () => {
  it("ohne Bot-Server steht, welche Markierung fehlt", async () => {
    data = { ...DATA, hosts: [] };
    render(<BotsPage />);
    expect(await screen.findByText("Noch kein Server für Bots")).toBeInTheDocument();
    expect(screen.getByText(/Markierung „bots“/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Neuer Bot" })).toBeNull();
  });

  it("ohne Bot steht der Leerzustand, mit Bot die Karte", async () => {
    render(<BotsPage />);
    expect(await screen.findByText("Noch kein Bot angelegt")).toBeInTheDocument();
    data = { ...DATA, bots: [{ name: "mein-bot", host_id: "h1", host_name: "bot-pi", template: "python", state: "ready", desired: { memory_mb: 512 } }] };
    render(<BotsPage />);
    expect(await screen.findByTestId("bot-mein-bot")).toHaveTextContent("Python auf bot-pi · 512 MB");
  });

  it("ein Ladefehler ist keine leere Liste", async () => {
    data = ok({ detail: "Datenbank gerade gesperrt." }, 500);
    render(<BotsPage />);
    expect(await screen.findByTestId("load-error")).toHaveTextContent("Die Liste der Bots ließ sich gerade nicht laden: Datenbank gerade gesperrt.");
    expect(screen.queryByText("Noch kein Bot angelegt")).toBeNull();
  });

  it("Neuer Bot: prüft den Server, zeigt den Hinweis zum Heimnetz und legt über das Gate an", async () => {
    render(<BotsPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Neuer Bot" }));
    expect(await screen.findByText("Docker 27.3.1 ist erreichbar.")).toBeInTheDocument();
    expect(screen.getByText(/Geräte in deinem Heimnetz erreichen/)).toBeInTheDocument();
    const create = screen.getByRole("button", { name: "Anlegen" });
    expect(create).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: /Discord \(Node.js\)/ }));
    fireEvent.change(screen.getByPlaceholderText("mein-bot"), { target: { value: "Mein Bot" } });
    expect(create).toBeDisabled();
    fireEvent.change(screen.getByPlaceholderText("mein-bot"), { target: { value: "mein-bot" } });
    expect(create).toBeEnabled();
    fireEvent.click(create);
    await waitFor(() => expect(calls.some((c) => c.method === "POST" && c.url.endsWith("/bots"))).toBe(true));
    const post = calls.find((c) => c.method === "POST" && c.url.endsWith("/bots"))!;
    expect(JSON.parse(post.body!)).toEqual({ name: "mein-bot", template: "discord-node", host_id: "h1" });
    expect(await screen.findByText("Bot „mein-bot“ ist angelegt und läuft.")).toBeInTheDocument();
  });

  it("ein Server, der nicht taugt, sperrt Anlegen und nennt den Grund", async () => {
    check = { ok: false, reason: "Mit einem root-Zugang legt Deck keine Bots an." };
    render(<BotsPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Neuer Bot" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("root-Zugang");
    fireEvent.change(screen.getByPlaceholderText("mein-bot"), { target: { value: "mein-bot" } });
    expect(screen.getByRole("button", { name: "Anlegen" })).toBeDisabled();
  });

  it("ohne Recht zum Ausführen gibt es keinen Knopf", async () => {
    (window.__nodvardDeck!.hasPermission as ReturnType<typeof vi.fn>).mockReturnValue(false);
    render(<BotsPage />);
    await screen.findByText("Noch kein Bot angelegt");
    expect(screen.queryByRole("button", { name: "Neuer Bot" })).toBeNull();
  });

  it("Bots suchen liest zuerst und trägt erst nach Bestätigung ein", async () => {
    render(<BotsPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Bots auf bot-pi suchen" }));
    expect(await screen.findByText(/halber-bot: unvollständig/)).toBeInTheDocument();
    expect(calls.some((c) => c.url.endsWith("/import"))).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "Bot gefunden eintragen" }));
    await waitFor(() => expect(calls.some((c) => c.url.endsWith("/import"))).toBe(true));
    expect(window.__nodvardDeck!.confirmDialog).toHaveBeenCalledWith(expect.stringContaining("Geheimnisse"));
    const post = calls.find((c) => c.url.endsWith("/import"))!;
    expect(JSON.parse(post.body!)).toEqual({ names: ["gefunden"] });
  });

  it("abgebrochene Übernahme schreibt nichts", async () => {
    vi.mocked(window.__nodvardDeck!.confirmDialog).mockResolvedValue(false);
    render(<BotsPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Bots auf bot-pi suchen" }));
    fireEvent.click(await screen.findByRole("button", { name: "Bot gefunden eintragen" }));
    await waitFor(() => expect(window.__nodvardDeck!.confirmDialog).toHaveBeenCalled());
    expect(calls.some((c) => c.url.endsWith("/import"))).toBe(false);
  });
});
