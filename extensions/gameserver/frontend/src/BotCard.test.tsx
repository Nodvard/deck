import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";

import { BotCard, type Bot } from "./BotCard";

const BOT: Bot = {
  name: "mein-bot", host_id: "h1", host_name: "bot-pi", template: "python", state: "ready",
  desired: { memory_mb: 512, cpus: 1, autostart: true }, pending: true,
  status: { state: "running", restart_count: 2, cpu: "1.2%", memory: "32MiB / 512MiB", data_bytes: 4096 },
};
let calls: { url: string; method: string; body?: string }[];
let canExecute: boolean;
let canUseVault: boolean;
const changed = vi.fn();

beforeEach(() => {
  calls = [];
  canExecute = true;
  canUseVault = true;
  changed.mockClear();
  window.__nodvardDeck = {
    React: undefined as never, ReactDOM: undefined as never, ReactJsxRuntime: undefined as never,
    getAccessToken: () => "tok", hasPermission: (permission) => permission === "hosts.execute" ? canExecute : canUseVault,
    confirmDialog: vi.fn().mockResolvedValue(true), promptDialog: vi.fn(),
  };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? "GET";
    calls.push({ url, method, body: init?.body as string | undefined });
    const data = url.endsWith("/deletion") ? { secret_names: ["DISCORD_TOKEN"], remove_data: false } :
      url.endsWith("/config") ? { pending: true } :
      url.endsWith("/approve") ? { id: "a1", status: "succeeded" } :
      { action_id: "a1", status: "proposed", risk: "low" };
    return new Response(JSON.stringify(data), { status: 200 });
  }));
});

it("zeigt Betrieb, Auslastung und noch nicht angewendete Werte", () => {
  render(<BotCard bot={BOT} label="Python" onChange={changed} />);
  expect(screen.getByText("Läuft")).toBeInTheDocument();
  expect(screen.getByText(/Neustarts: 2/)).toBeInTheDocument();
  expect(screen.getByText(/1.2%/)).toBeInTheDocument();
  expect(screen.getByText(/Einstellungen geändert, wirkt nach Anwenden/)).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Anwenden" })).toBeInTheDocument();
});

it("zeigt Discord-Bots den Tresorweg mit passendem Recht", () => {
  const { rerender } = render(<BotCard bot={{ ...BOT, template: "discord-python" }} label="Discord" onChange={changed} />);
  expect(screen.getByText(/bot-secret:mein-bot:DISCORD_TOKEN/)).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Zum Tresor" })).toHaveAttribute("href", "/settings/vault");
  canUseVault = false;
  rerender(<BotCard bot={{ ...BOT, name: "zweiter", template: "discord-node" }} label="Discord" onChange={changed} />);
  expect(screen.queryByRole("link", { name: "Zum Tresor" })).toBeNull();
});

it.each(["Starten", "Stoppen", "Neustarten", "Anwenden"])("%s läuft über das Gate", async (label) => {
  render(<BotCard bot={{ ...BOT, status: { state: "stopped" } }} label="Python" onChange={changed} />);
  fireEvent.click(screen.getByRole("button", { name: label }));
  const action = { Starten: "start", Stoppen: "stop", Neustarten: "restart", Anwenden: "apply" }[label];
  await waitFor(() => expect(calls.some((c) => c.method === "POST" && c.url.endsWith(`/mein-bot/${action}`))).toBe(true));
  if (label === "Stoppen") expect(window.__nodvardDeck!.confirmDialog).toHaveBeenCalled();
  await waitFor(() => expect(changed).toHaveBeenCalled());
});

it("speichert Grenzen und Autostart ohne einen Neustart auszulösen", async () => {
  render(<BotCard bot={BOT} label="Python" onChange={changed} />);
  fireEvent.change(screen.getByLabelText("Speicher (MB)"), { target: { value: "1024" } });
  fireEvent.change(screen.getByLabelText("CPU-Grenze"), { target: { value: "2" } });
  fireEvent.click(screen.getByLabelText("Mit dem Server starten"));
  fireEvent.click(screen.getByRole("button", { name: "Einstellungen speichern" }));
  await waitFor(() => expect(changed).toHaveBeenCalled());
  const put = calls.find((c) => c.method === "PUT")!;
  expect(JSON.parse(put.body!)).toEqual({ memory_mb: 1024, cpus: 2, autostart: false });
  expect(calls.some((c) => c.method === "POST")).toBe(false);
});

it("Reparieren verwendet Anwenden bei fehlendem Container", async () => {
  render(<BotCard bot={{ ...BOT, status: { state: "missing" } }} label="Python" onChange={changed} />);
  expect(screen.getByText("Container fehlt")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Reparieren" }));
  await waitFor(() => expect(calls.some((c) => c.url.endsWith("/mein-bot/apply"))).toBe(true));
});

it.each([false, true])("Löschen nennt Geheimnisse und übernimmt die Datenwahl %s", async (removeData) => {
  render(<BotCard bot={BOT} label="Python" onChange={changed} />);
  fireEvent.click(screen.getByRole("button", { name: "Löschen" }));
  expect(await screen.findByText(/DISCORD_TOKEN/)).toBeInTheDocument();
  expect(screen.getByText(/Manuell angelegte Tresor-Einträge bleiben erhalten/)).toBeInTheDocument();
  const checkbox = screen.getByLabelText("Code und Daten ebenfalls löschen");
  expect(checkbox).not.toBeChecked();
  if (removeData) fireEvent.click(checkbox);
  fireEvent.click(screen.getByRole("button", { name: "Bot endgültig löschen" }));
  await waitFor(() => expect(calls.some((c) => c.url.endsWith("/mein-bot/delete"))).toBe(true));
  const post = calls.find((c) => c.url.endsWith("/mein-bot/delete"))!;
  expect(JSON.parse(post.body!)).toEqual({ remove_data: removeData });
});

it("ein abgebrochener Stopp sendet keinen Befehl", async () => {
  vi.mocked(window.__nodvardDeck!.confirmDialog).mockResolvedValue(false);
  render(<BotCard bot={BOT} label="Python" onChange={changed} />);
  fireEvent.click(screen.getByRole("button", { name: "Stoppen" }));
  await waitFor(() => expect(window.__nodvardDeck!.confirmDialog).toHaveBeenCalled());
  expect(calls).toEqual([]);
});

it("Leser sehen Status und Abweichung ohne Bedienknöpfe", () => {
  canExecute = false;
  render(<BotCard bot={{ ...BOT, drifted: true }} label="Python" onChange={changed} />);
  expect(screen.getByText(/Weicht vom Stand in Deck ab/)).toBeInTheDocument();
  expect(screen.queryByRole("button")).toBeNull();
  expect(screen.queryByRole("checkbox")).toBeNull();
});

it("ohne gemerkten Abdruck der Geheimnisse bietet die Karte Anwenden an", async () => {
  render(<BotCard bot={{ ...BOT, pending: false, secrets_unconfirmed: true }} label="Python" onChange={changed} />);
  expect(screen.getByText(/weiß nicht, ob der Bot die Geheimnisse/)).toBeInTheDocument();
  expect(screen.queryByText(/Einstellungen geändert/)).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Anwenden" }));
  await waitFor(() => expect(calls.some((c) => c.method === "POST" && c.url.endsWith("/mein-bot/apply"))).toBe(true));
});

it("geänderte Geheimnisse im Tresor bieten Anwenden an", async () => {
  render(<BotCard bot={{ ...BOT, pending: false, secrets_changed: true }} label="Python" onChange={changed} />);
  expect(screen.getByText(/Geheimnisse im Tresor wurden geändert/)).toBeInTheDocument();
  expect(screen.queryByText(/Einstellungen geändert/)).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Anwenden" }));
  await waitFor(() => expect(calls.some((c) => c.method === "POST" && c.url.endsWith("/mein-bot/apply"))).toBe(true));
});

it("Dateien führt in den Code-Ordner des Bots im Dateimanager", () => {
  render(<BotCard bot={BOT} label="Python" onChange={changed} />);
  expect(screen.getByRole("link", { name: "Dateien" })).toHaveAttribute("href", "/files?source=gs-bots%3Ah1&path=%2Fmein-bot%2Fcode");
});

it("ohne Ausführrecht oder ohne bekannten Server gibt es keinen Weg zu den Dateien", () => {
  const { unmount } = render(<BotCard bot={{ ...BOT, host_name: null }} label="Python" onChange={changed} />);
  expect(screen.queryByRole("link", { name: "Dateien" })).toBeNull();
  unmount();
  canExecute = false;
  render(<BotCard bot={BOT} label="Python" onChange={changed} />);
  expect(screen.queryByRole("link", { name: "Dateien" })).toBeNull();
});
