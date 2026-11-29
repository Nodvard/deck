import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";

import { BotCard, type Bot } from "./BotCard";
import { BotConsole, shellHref } from "./BotConsole";

const BOT: Bot = {
  name: "mein-bot", host_id: "h1", host_name: "bot-pi", template: "python", state: "ready",
  desired: { memory_mb: 512, cpus: 1, autostart: true }, status: { state: "running", restart_count: 0 },
};
let urls: string[];
let canExecute: boolean;
let feeds: ReadableStreamDefaultController<Uint8Array>[];
let answer: (() => Response) | null;

function send(index: number, ...events: object[]) {
  const text = events.map((e) => JSON.stringify(e) + "\n").join("");
  feeds[index].enqueue(new TextEncoder().encode(text));
}

beforeEach(() => {
  urls = [];
  feeds = [];
  answer = null;
  canExecute = true;
  window.__nodvardDeck = {
    React: undefined as never, ReactDOM: undefined as never, ReactJsxRuntime: undefined as never,
    getAccessToken: () => "tok", hasPermission: () => canExecute,
    confirmDialog: vi.fn().mockResolvedValue(true), promptDialog: vi.fn(),
  };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    urls.push(String(input));
    if (answer) return answer();
    return new Response(new ReadableStream<Uint8Array>({ start: (c) => { feeds.push(c); } }), { status: 200 });
  }));
});

it("liest den Live-Log des Bots und zeigt Zeilen und Hinweise", async () => {
  render(<BotConsole hostId="h1" bot="mein-bot" running />);
  await waitFor(() => expect(feeds).toHaveLength(1));
  expect(urls[0]).toMatch(/\/ext\/gameserver\/bots\/hosts\/h1\/mein-bot\/logs$/);
  await act(async () => send(0, { line: "gestartet ***" }, { note: "3 Zeilen ausgelassen" }));
  expect(await screen.findByText("gestartet ***")).toBeInTheDocument();
  expect(screen.getByText("3 Zeilen ausgelassen")).toBeInTheDocument();
});

it("hält die Anzeige bei Pause an und holt nach Weiter auf", async () => {
  render(<BotConsole hostId="h1" bot="mein-bot" running />);
  await waitFor(() => expect(feeds).toHaveLength(1));
  await act(async () => send(0, { line: "eins" }));
  await screen.findByText("eins");
  fireEvent.click(screen.getByRole("button", { name: "Pause" }));
  await act(async () => send(0, { line: "zwei" }));
  expect(screen.queryByText("zwei")).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Weiter" }));
  expect(await screen.findByText("zwei")).toBeInTheDocument();
});

it("filtert die Zeilen mit der Suche", async () => {
  render(<BotConsole hostId="h1" bot="mein-bot" running />);
  await waitFor(() => expect(feeds).toHaveLength(1));
  await act(async () => send(0, { line: "Verbunden mit Discord" }, { line: "Fehler: Zeitüberschreitung" }));
  await screen.findByText("Verbunden mit Discord");
  fireEvent.change(screen.getByLabelText("Im Log suchen"), { target: { value: "fehler" } });
  expect(screen.queryByText("Verbunden mit Discord")).not.toBeInTheDocument();
  expect(screen.getByText("Fehler: Zeitüberschreitung")).toBeInTheDocument();
  fireEvent.change(screen.getByLabelText("Im Log suchen"), { target: { value: "gibt es nicht" } });
  expect(screen.getByText("Keine Zeile passt zur Suche.")).toBeInTheDocument();
});

it("nennt den Grund für das Ende und verbindet auf Wunsch neu", async () => {
  render(<BotConsole hostId="h1" bot="mein-bot" running />);
  await waitFor(() => expect(feeds).toHaveLength(1));
  await act(async () => { send(0, { line: "eins" }, { end: "Der Bot wurde gelöscht." }); feeds[0].close(); });
  expect(await screen.findByText("Der Bot wurde gelöscht.")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Neu verbinden" }));
  await waitFor(() => expect(feeds).toHaveLength(2));
  expect(screen.queryByText("Der Bot wurde gelöscht.")).not.toBeInTheDocument();
});

it("hebt die Pause beim Neuverbinden auf", async () => {
  render(<BotConsole hostId="h1" bot="mein-bot" running />);
  await waitFor(() => expect(feeds).toHaveLength(1));
  await act(async () => send(0, { line: "alt" }));
  await screen.findByText("alt");
  fireEvent.click(screen.getByRole("button", { name: "Pause" }));
  await act(async () => { send(0, { end: "Der Bot wurde neu gestartet." }); feeds[0].close(); });
  fireEvent.click(await screen.findByRole("button", { name: "Neu verbinden" }));
  await waitFor(() => expect(feeds).toHaveLength(2));
  await act(async () => send(1, { line: "neu" }));
  expect(await screen.findByText("neu")).toBeInTheDocument();
  expect(screen.queryByText("alt")).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Pause" })).toBeInTheDocument();
});

it("zeigt einen Ladefehler mit Grund statt eines leeren Logs", async () => {
  answer = () => new Response(JSON.stringify({ detail: "Der Container gehört nicht zu diesem Bot." }), { status: 409 });
  render(<BotConsole hostId="h1" bot="mein-bot" running />);
  expect(await screen.findByRole("alert")).toHaveTextContent("Der Container gehört nicht zu diesem Bot.");
  expect(screen.queryByText("Warte auf Ausgaben …")).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Neu verbinden" })).toBeInTheDocument();
});

it("bietet die Shell nur für einen laufenden Bot an", () => {
  const { rerender } = render(<BotConsole hostId="h1" bot="mein-bot" running />);
  expect(screen.getByRole("link", { name: "Shell öffnen" })).toHaveAttribute("href", "/terminal?host=h1&scope=bot&ref=mein-bot");
  rerender(<BotConsole hostId="h1" bot="mein-bot" running={false} />);
  expect(screen.queryByRole("link", { name: "Shell öffnen" })).not.toBeInTheDocument();
  expect(shellHref("h 1", "mein-bot")).toBe("/terminal?host=h+1&scope=bot&ref=mein-bot");
});

it("öffnet die Konsole erst auf Klick und nur mit Ausführungsrecht", async () => {
  const { unmount } = render(<BotCard bot={BOT} label="Python" onChange={() => {}} />);
  expect(urls).toHaveLength(0);
  fireEvent.click(screen.getByRole("button", { name: "Konsole" }));
  await waitFor(() => expect(urls.some((u) => u.endsWith("/logs"))).toBe(true));
  unmount();
  canExecute = false;
  render(<BotCard bot={BOT} label="Python" onChange={() => {}} />);
  expect(screen.queryByRole("button", { name: "Konsole" })).not.toBeInTheDocument();
});

it("bietet für einen fehlenden Container keine Konsole an", () => {
  render(<BotCard bot={{ ...BOT, status: { state: "missing" } }} label="Python" onChange={() => {}} />);
  expect(screen.queryByRole("button", { name: "Konsole" })).not.toBeInTheDocument();
});
