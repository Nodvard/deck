import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { mobileLayout } from "../test/mobileLayout";
import { FolderPickerDialog } from "./FolderPickerDialog";

afterEach(() => vi.unstubAllGlobals());

it("390 px: Quellen und Zielordner stehen untereinander", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ items: [{ name: "Dokumente", path: "/Dokumente", is_dir: true }] })));
  render(<FolderPickerDialog open onOpenChange={vi.fn()} fileName="Rechnung.pdf" initialSourceId="dateien" moveSourceId="dateien" onConfirm={vi.fn()}
    sources={[{ source_id: "dateien", label: "Meine Dateien", caps: { write: true, mkdir: true } }]} />);
  await screen.findByRole("button", { name: /Dokumente/ });
  const source = screen.getByRole("list", { name: "Zielquelle" });
  expect(source.parentElement).toHaveClass("flex-col", "sm:flex-row");
  expect(source).not.toHaveClass("w-44");
  expect(source).toHaveClass("sm:w-44");
  await mobileLayout(screen.getByRole("dialog"));
}, 30000);

it("findet einen Zielordner hinter 100.000 Dateien durch Nachladen", async () => {
  const offsets: number[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const offset = Number(new URL(String(input), "http://deck").searchParams.get("cursor") ?? 0);
    offsets.push(offset);
    const items = offset < 100_000
      ? Array.from({ length: 500 }, (_, i) => ({ name: `datei${offset + i}`, path: `/datei${offset + i}`, is_dir: false }))
      : [{ name: "Ziel", path: "/Ziel", is_dir: true }];
    return Response.json({ items, total: 100_001, next_cursor: offset < 100_000 ? String(offset + 500) : null });
  }));
  render(<FolderPickerDialog open onOpenChange={vi.fn()} fileName="Rechnung.pdf" initialSourceId="dateien" moveSourceId={null} onConfirm={vi.fn()}
    sources={[{ source_id: "dateien", label: "Meine Dateien", caps: { write: true, mkdir: false } }]} />);
  for (let loaded = 500; loaded <= 100_000; loaded += 500) {
    await waitFor(() => expect(screen.getByText(`${loaded} von 100001 Einträgen geladen. Noch ${100_001 - loaded} nicht geladen.`)).toBeInTheDocument());
    expect(screen.queryByText("Keine Unterordner.")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Weitere laden" }));
  }
  expect(await screen.findByRole("button", { name: "Ziel" })).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Weitere laden" })).toBeNull();
  expect(offsets).toEqual(Array.from({ length: 201 }, (_, i) => i * 500));
}, 60000);

it("behält die Fortsetzung der Zielordnerwahl nach einem Seitenfehler", async () => {
  let attempts = 0;
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    if (!String(input).includes("cursor=")) return Response.json({ items: [], next_cursor: "weiter", total: 1 });
    attempts++;
    return attempts === 1 ? Response.json({ detail: "Verbindung weg" }, { status: 502 }) : Response.json({ items: [{ name: "Ziel", path: "/Ziel", is_dir: true }], next_cursor: null, total: 1 });
  }));
  render(<FolderPickerDialog open onOpenChange={vi.fn()} fileName="Rechnung.pdf" initialSourceId="dateien" moveSourceId={null} onConfirm={vi.fn()}
    sources={[{ source_id: "dateien", label: "Meine Dateien", caps: { write: true, mkdir: false } }]} />);
  fireEvent.click(await screen.findByRole("button", { name: "Weitere laden" }));
  expect(await screen.findByText("Verbindung weg")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Weitere laden" }));
  expect(await screen.findByRole("button", { name: "Ziel" })).toBeInTheDocument();
  expect(attempts).toBe(2);
});

it("lädt die Zielordner nach einer abgelaufenen Fortsetzung neu", async () => {
  const cursors: (string | null)[] = [];
  vi.stubGlobal("fetch", async (input: RequestInfo | URL) => {
    const cursor = new URL(String(input), "http://deck").searchParams.get("cursor");
    cursors.push(cursor);
    if (cursor) return Response.json({ detail: "Fortsetzung abgelaufen" }, { status: 400 });
    if (cursors.length === 1) return Response.json({ items: [], next_cursor: "alt" });
    return Response.json({ items: [{ name: "Ziel", path: "/Ziel", is_dir: true }] });
  });
  render(<FolderPickerDialog open onOpenChange={vi.fn()} fileName="Rechnung.pdf" initialSourceId="dateien" moveSourceId={null} onConfirm={vi.fn()}
    sources={[{ source_id: "dateien", label: "Meine Dateien", caps: { write: true, mkdir: false } }]} />);
  fireEvent.click(await screen.findByRole("button", { name: "Weitere laden" }));
  expect(await screen.findByRole("button", { name: "Ziel" })).toBeInTheDocument();
  expect(cursors).toEqual([null, "alt", null]);
});

it("verschiebt angezeigte Ordner beim Nachladen nicht", async () => {
  const folders = Array.from({ length: 500 }, (_, i) => ({ name: `Ziel ${i}`, path: `/ziel-${i}`, is_dir: true }));
  vi.stubGlobal("fetch", async (input: RequestInfo | URL) =>
    String(input).includes("cursor=")
      ? Response.json({ items: [{ name: "Ablage", path: "/ablage", is_dir: true }] })
      : Response.json({ items: folders, next_cursor: "weiter" }));
  render(<FolderPickerDialog open onOpenChange={vi.fn()} fileName="Rechnung.pdf" initialSourceId="dateien" moveSourceId={null} onConfirm={vi.fn()}
    sources={[{ source_id: "dateien", label: "Meine Dateien", caps: { write: true, mkdir: false } }]} />);
  await screen.findByText("Ziel 499");
  fireEvent.click(screen.getByText("Weitere laden", { selector: "button" }));
  fireEvent.click(await screen.findByText("Weitere Ordner zeigen"));
  expect(screen.getByRole("button", { name: "Ablage" })).toBeInTheDocument();
  expect(screen.queryByText(/Ziel \d/)).toBeNull();
}, 15000);
