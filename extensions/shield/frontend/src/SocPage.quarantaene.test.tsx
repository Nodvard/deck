import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";

import { GlobalDialogs } from "../../../../frontend/src/components/GlobalDialogs";
import { promptDialog } from "../../../../frontend/src/state/dialogs";
import { SocPage } from "./SocPage";

const folder = "/usr/share/archiv/dateien";
let findings: Record<string, unknown>[];
let scanResult: Record<string, unknown>;
let posts: { url: string; body: unknown }[];

beforeEach(() => {
  window.history.replaceState(null, "", "/ext/shield/soc?tab=quarantine");
  findings = [
    { id: "f1", host_id: "h1", host_name: "pi", path: `${folder}/test`, status: "detected", signature: "Test", detected_at: 1 },
    { id: "f2", host_id: "h1", host_name: "pi", path: `${folder}/alt`, status: "quarantined", signature: "Test", detected_at: 1 },
  ];
  scanResult = { scans: ["s1"] };
  posts = [];
  window.__nodvardDeck = {
    React: undefined as never, ReactDOM: undefined as never, ReactJsxRuntime: undefined as never,
    getAccessToken: () => "tok", hasPermission: vi.fn().mockReturnValue(true),
    confirmDialog: vi.fn().mockResolvedValue(true), promptDialog: vi.fn().mockResolvedValue(folder),
  };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const json = (data: unknown) => new Response(JSON.stringify(data));
    if (init?.method === "POST") {
      posts.push({ url, body: init.body ? JSON.parse(String(init.body)) : null });
      return json(url.endsWith("/scans") ? scanResult : { closed: 1 });
    }
    if (url.includes("/overview")) return json({
      hosts: [{ host_id: "h1", host_name: "pi", reachable: true, clamav_installed: true }],
      summary: { hosts: 1, protected: 1, open_threats: 1, quarantined: 1, score: 80 },
      config: { auto_quarantine: true },
    });
    if (url.includes("/findings")) return json(findings);
    if (url.endsWith("/updates")) return json({ hosts: [], runs: [], summary: {} });
    if (url.endsWith("/guard")) return json({ hosts: [], summary: {} });
    return json([]);
  }));
});

it("308: blendet Serveraktionen ohne Ausführungsrecht aus", async () => {
  window.__nodvardDeck.hasPermission = (permission) => permission !== "hosts.execute";
  render(<SocPage />);
  await screen.findByText(`pi: ${folder}/test`);
  for (const name of ["In Quarantäne", "Wiederherstellen", "Endgültig löschen", "Ordner ausnehmen"]) {
    expect(screen.queryByRole("button", { name })).toBeNull();
  }
  expect(screen.getByRole("button", { name: "Ignorieren" })).toBeInTheDocument();
});

it.each(["Starten", "Schnellscan starten"])("308: zeigt den Hinweis zur fehlenden automatischen Quarantäne über %s", async (button) => {
  window.history.replaceState(null, "", "/ext/shield/soc?tab=scans");
  scanResult = { scans: ["s1"], auto_quarantine: false, hint: "Funde werden ohne Ausführungsrecht nicht automatisch in die Quarantäne verschoben." };
  render(<SocPage />);
  fireEvent.click(await screen.findByRole("button", { name: button }));
  await screen.findByText(/Funde werden ohne Ausführungsrecht/);
});

it("328: nennt ungeprüfte Dateien und Containerdaten vor der globalen Ausnahme", async () => {
  render(<SocPage />);
  fireEvent.click(await screen.findByRole("button", { name: "Ordner ausnehmen" }));
  await waitFor(() => expect(window.__nodvardDeck.confirmDialog).toHaveBeenCalledTimes(2));
  const confirm = vi.mocked(window.__nodvardDeck.confirmDialog);
  expect(confirm.mock.calls[1][0]).toContain("Dateien");
  expect(confirm.mock.calls[1][0]).toContain("Container");
  expect(confirm.mock.calls[1][0]).toContain("anderen Servern");
});

it("525: übernimmt einen gewählten Elternordner in Bestätigung und Anfrage", async () => {
  vi.mocked(window.__nodvardDeck.promptDialog).mockResolvedValue("/usr/share/archiv");
  render(<SocPage />);
  fireEvent.click(await screen.findByRole("button", { name: "Ordner ausnehmen" }));
  await waitFor(() => expect(posts).toHaveLength(1));
  expect(window.__nodvardDeck.promptDialog).toHaveBeenCalledWith(expect.any(String), folder, { preserveWhitespace: true });
  expect(window.__nodvardDeck.confirmDialog).toHaveBeenCalledWith(expect.stringContaining("„/usr/share/archiv“"), expect.anything());
  expect(posts[0].body).toEqual({ host_id: "h1", folder: "/usr/share/archiv", all_servers: true });
});

it("525: bricht die Ordnerwahl ohne Änderung ab", async () => {
  vi.mocked(window.__nodvardDeck.promptDialog).mockResolvedValue(null);
  render(<SocPage />);
  fireEvent.click(await screen.findByRole("button", { name: "Ordner ausnehmen" }));
  await waitFor(() => expect(window.__nodvardDeck.promptDialog).toHaveBeenCalled());
  expect(window.__nodvardDeck.confirmDialog).not.toHaveBeenCalled();
  expect(posts).toEqual([]);
});

it("übernimmt einen Ordner mit Leerzeichen am Ende aus dem Dialog", async () => {
  const folderWithSpace = `${folder} `;
  findings[0].path = `${folderWithSpace}/test`;
  window.__nodvardDeck.promptDialog = promptDialog;
  render(<><SocPage /><GlobalDialogs /></>);
  fireEvent.click(await screen.findByRole("button", { name: "Ordner ausnehmen" }));
  expect(screen.getByRole("textbox")).toHaveValue(folderWithSpace);
  fireEvent.click(screen.getByRole("button", { name: "OK" }));
  await waitFor(() => expect(posts).toHaveLength(1));
  expect(posts[0].body).toEqual({ host_id: "h1", folder: folderWithSpace, all_servers: true });
});

it.each(["", "relativ", "/usr", "/usr/share/anders", "/usr/share/archiv/..", "/usr/share/*"])("525: lehnt einen unzulässigen Ordner ab: %s", async (value) => {
  vi.mocked(window.__nodvardDeck.promptDialog).mockResolvedValue(value);
  render(<SocPage />);
  fireEvent.click(await screen.findByRole("button", { name: "Ordner ausnehmen" }));
  await screen.findByText(/Wähle den vorgeschlagenen Ordner/);
  expect(window.__nodvardDeck.confirmDialog).not.toHaveBeenCalled();
  expect(posts).toEqual([]);
});
