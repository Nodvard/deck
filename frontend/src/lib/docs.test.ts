/// <reference types="vite/client" />
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { DECK_EDITION, resetEditionStore, useEditionStore } from "../state/edition";
import { EXTENSION_GUIDE, GUIDE_PATH, GUIDE_SECTIONS, REPO_URL, guideUrl, repoFile } from "./docs";
import { LEGACY_ENV_GUIDE } from "./overview";

export interface DirEntry {
  name: string;
  isDirectory: () => boolean;
  isFile: () => boolean;
}

// Das Kern-Projekt hat keine Node-Typen, darum geht `fs` über einen Import mit zusammengesetztem Namen
// (wie in lib/thirdParty.test.ts).
const nodeFs = "node:" + "fs";
const fs = (await import(/* @vite-ignore */ nodeFs)) as {
  readFileSync: (file: URL, encoding: "utf-8") => string;
  readdirSync: (dir: URL, options: { withFileTypes: true }) => DirEntry[];
};
const here = (relative: string) => new URL(relative, import.meta.url);
const read = (relative: string) => fs.readFileSync(here(relative), "utf-8");

export function walkFiles(
  root: string,
  readDir: (dir: string) => DirEntry[] = (dir) => fs.readdirSync(here(dir), { withFileTypes: true }),
): string[] {
  const base = root.replace(/\/+$/, "");
  const files: string[] = [];
  const visit = (prefix: string) => {
    const dir = prefix ? `${base}/${prefix}` : base;
    for (const entry of readDir(dir)) {
      const rel = prefix ? `${prefix}/${entry.name}` : entry.name;
      if (entry.isDirectory()) visit(rel);
      else if (entry.isFile()) files.push(rel);
    }
  };
  visit("");
  return files.sort();
}

export function findExtensionManifests(
  root: string,
  readDir: (dir: string) => DirEntry[] = (dir) => fs.readdirSync(here(dir), { withFileTypes: true }),
): string[] {
  const base = root.replace(/\/+$/, "");
  const manifests: string[] = [];
  for (const entry of readDir(base)) {
    if (!entry.isDirectory()) continue;
    const sub = `${base}/${entry.name}`;
    if (readDir(sub).some((child) => child.isFile() && child.name === "extension.toml")) {
      manifests.push(`${entry.name}/extension.toml`);
    }
  }
  return manifests.sort();
}

/** Die Anker, die GitHub zu den Überschriften einer Markdown-Datei vergibt: klein geschrieben, alles außer Buchstaben,
 * Ziffern, Leerzeichen, „-“ und „_“ weg, Leerzeichen zu „-“; Umlaute bleiben. Gleiche Überschriften bekommen „-1“, „-2“ ...
 * Überschriften in Codeblöcken zählen nicht (dort stehen Kommentare wie „# Einrichtungscode: …“). */
export function githubAnchors(markdown: string): string[] {
  const seen = new Map<string, number>();
  const anchors: string[] = [];
  let fenced = false;
  for (const line of markdown.split("\n")) {
    if (/^\s*(```|~~~)/.test(line)) fenced = !fenced;
    const heading = !fenced ? line.match(/^#{1,6}\s+(.*?)\s*#*\s*$/) : null;
    if (!heading) continue;
    const text = heading[1].replace(/`/g, "").replace(/\[([^\]]*)\]\([^)]*\)/g, "$1");
    const base = text.toLowerCase().replace(/[^\p{L}\p{N}\s_-]/gu, "").replace(/\s/g, "-");
    const count = seen.get(base) ?? 0;
    seen.set(base, count + 1);
    anchors.push(count === 0 ? base : `${base}-${count}`);
  }
  return anchors;
}

describe("githubAnchors", () => {
  it("bildet die Anker wie GitHub: Satzzeichen weg, Umlaute bleiben, ein Gedankenstrich lässt „--“ übrig", () => {
    const md = [
      "# Erst-Einrichtung – Schritt für Schritt",
      "## 2. Einrichtungsassistent (/setup)",
      "### 10.1 In der Oberfläche (empfohlen)",
      "### 5.2 SSH-Zugang einrichten – drei Wege",
      "```",
      "# kein Abschnitt",
      "```",
      "## Doppelt",
      "## Doppelt",
    ].join("\n");
    expect(githubAnchors(md)).toEqual([
      "erst-einrichtung--schritt-für-schritt", "2-einrichtungsassistent-setup", "101-in-der-oberfläche-empfohlen",
      "52-ssh-zugang-einrichten--drei-wege", "doppelt", "doppelt-1",
    ]);
  });
});

describe("Link zum Umbenennen alter Umgebungsvariablen", () => {
  it("die Überschrift gibt es in deploy/README.md", () => {
    const anchor = LEGACY_ENV_GUIDE.split("#")[1];
    expect(githubAnchors(read("../../../deploy/README.md"))).toContain(anchor);
  });
});

describe("Verzeichnisdurchlauf ohne recursive-Option", () => {
  const dirEntry = (name: string, kind: "dir" | "file"): DirEntry => ({
    name,
    isDirectory: () => kind === "dir",
    isFile: () => kind === "file",
  });

  it("findExtensionManifests prüft nur Unterverzeichnisse mit extension.toml über withFileTypes", () => {
    const tree: Record<string, DirEntry[]> = {
      extensions: [
        dirEntry("tsconfig.json", "file"),
        dirEntry("_shared", "dir"),
        dirEntry("pihole", "dir"),
        dirEntry("uptime-kuma", "dir"),
      ],
      "extensions/_shared": [dirEntry("index.ts", "file")],
      "extensions/pihole": [dirEntry("extension.toml", "file"), dirEntry("frontend", "dir")],
      "extensions/uptime-kuma": [dirEntry("extension.toml", "file")],
    };
    const visited: string[] = [];
    const manifests = findExtensionManifests("extensions/", (dir) => {
      visited.push(dir);
      return tree[dir] ?? [];
    });
    expect(manifests).toEqual(["pihole/extension.toml", "uptime-kuma/extension.toml"]);
    expect(visited).toEqual(["extensions", "extensions/_shared", "extensions/pihole", "extensions/uptime-kuma"]);
  });

  it("walkFiles durchläuft verschachtelte Ordner rekursiv mit POSIX-Pfaden", () => {
    const tree: Record<string, DirEntry[]> = {
      src: [dirEntry("App.tsx", "file"), dirEntry("pages", "dir")],
      "src/pages": [dirEntry("Settings.tsx", "file"), dirEntry("sub", "dir")],
      "src/pages/sub": [dirEntry("Guide.ts", "file")],
    };
    const files = walkFiles("src/", (dir) => tree[dir] ?? []);
    expect(files).toEqual(["App.tsx", "pages/Settings.tsx", "pages/sub/Guide.ts"]);
  });
});

describe.each([
  {
    language: "Deutsch",
    path: GUIDE_PATH,
    clientFields: /Gerätename und IP-Adresse, soweit vorhanden/,
    approval: /über die Freigabe/i,
    exclusiveWrites: /als einziges der hier beschriebenen Dienste-Module/i,
    removedParts: /Benutzernamen, Passwörter, Suchteile und Anker/,
    visiblePath: /URL-Pfad bleibt sichtbar und kann Zugriffsschlüssel enthalten/,
  },
  {
    language: "English",
    path: "docs/en/FIRST-SETUP.md",
    clientFields: /device name and IP address, where available/,
    approval: /through the approval gate/i,
    exclusiveWrites: /the only module in this group that writes/i,
    removedParts: /username, password, query string, and fragment/,
    visiblePath: /URL path remains visible and may contain access keys/,
  },
])("Dienste in der Erst-Einrichtung ($language)", ({ path, clientFields, approval, exclusiveWrites, removedParts, visiblePath }) => {
  const guide = read(`../../../${path}`);
  const pihole = guide.match(/^### G\.10 Pi-hole\b[\s\S]*?(?=^### )/m)?.[0] ?? "";
  const uptimeKuma = guide.match(/^### G\.11 Uptime Kuma\b[\s\S]*?(?=^### )/m)?.[0] ?? "";

  it("nennt Gerätename und IP-Adresse für die aktivsten Geräte", () => {
    expect(pihole).toMatch(clientFields);
  });

  it("beschreibt Pi-hole-Freigaben ohne Ausschließlichkeitsanspruch", () => {
    expect(pihole).toMatch(approval);
    expect(pihole).not.toMatch(exclusiveWrites);
  });

  it("nennt die entfernten URL-Bestandteile und den sichtbaren Pfad", () => {
    expect(uptimeKuma).toMatch(visiblePath);
    expect(uptimeKuma).toMatch(removedParts);
  });
});

describe("Links in die Anleitung", () => {
  const guide = read(`../../../${GUIDE_PATH}`);
  const anchors = new Set(githubAnchors(guide));

  beforeEach(() => {
    resetEditionStore();
  });

  afterEach(() => {
    resetEditionStore();
  });

  it("die Anleitung gibt es, und jeder Anker aus GUIDE_SECTIONS ist eine Überschrift darin", () => {
    expect(anchors.size).toBeGreaterThan(20);
    const missing = Object.entries(GUIDE_SECTIONS).filter(([, anchor]) => !anchors.has(anchor)).map(([key, anchor]) => `${key}: #${anchor}`);
    expect(missing, "Überschrift in der Anleitung umbenannt? Dann den Anker in lib/docs.ts nachziehen").toEqual([]);
  });

  it("der Pelican-Link führt zur Überschrift für den Einrichtungscode", () => {
    const url = new URL(guideUrl("pelican"));
    expect(url.pathname).toBe("/nodvard/deck/blob/main/docs/19-PELICAN.md");
    expect(githubAnchors(read("../../../docs/19-PELICAN.md"))).toContain(url.hash.slice(1));
  });

  it("jeder Abschnitt, den eine Erweiterung nennt, gibt es", () => {
    for (const [ext, section] of Object.entries(EXTENSION_GUIDE)) expect(GUIDE_SECTIONS[section], ext).toBeTruthy();
  });

  it("jedes Beta-Modul hat einen Eintrag in EXTENSION_GUIDE", () => {
    const withoutGuide = new Set(["gameserver", "network"]); // kein Anleitungsabschnitt vorgesehen
    const betaIds: string[] = [];
    for (const manifestRel of findExtensionManifests("../../../extensions")) {
      const manifest = read(`../../../extensions/${manifestRel}`).replace(/\r\n/g, "\n");
      if (!/^\s*stage\s*=\s*"beta"\s*(?:#.*)?$/m.test(manifest)) continue;
      const id = manifest.match(/^\s*id\s*=\s*"([^"]+)"/m)?.[1];
      expect(id, manifestRel).toBeTruthy();
      if (id) betaIds.push(id);
    }
    expect(betaIds.length).toBeGreaterThanOrEqual(9);
    const missing = betaIds.filter((id) => !withoutGuide.has(id) && !EXTENSION_GUIDE[id]).sort();
    expect(missing).toEqual([]);
  });

  it("die englische Anleitung hat zu jeder Überschrift G.4 bis G.13 eine Überschrift gleicher Nummer", () => {
    const appendixGNumbers = (markdown: string) => {
      const numbers: string[] = [];
      let fenced = false;
      for (const line of markdown.replace(/\r\n/g, "\n").split("\n")) {
        if (/^\s*(```|~~~)/.test(line)) fenced = !fenced;
        if (fenced) continue;
        const match = line.match(/^###\s+(G\.(?:[4-9]|1[0-3]))\s+\S/);
        if (match) numbers.push(match[1]);
      }
      return numbers;
    };
    const expected = ["G.4", "G.5", "G.6", "G.7", "G.8", "G.9", "G.10", "G.11", "G.12", "G.13"];
    expect(appendixGNumbers(guide)).toEqual(expected);
    expect(appendixGNumbers(read("../../../docs/en/FIRST-SETUP.md"))).toEqual(expected);
  });

  it("fest eingetragene Anker auf die Anleitung im Quelltext der Oberfläche gibt es ebenfalls", () => {
    const files = walkFiles("../").filter((f) => /\.(ts|tsx)$/.test(f) && !/\.test\./.test(f));
    expect(files.length).toBeGreaterThan(50);
    const wrong: string[] = [];
    for (const file of files) {
      const text = read(`../${file}`);
      for (const match of text.matchAll(/11-ERST-EINRICHTUNG\.md#([^\s"'`)]+)/g)) {
        if (!anchors.has(match[1])) wrong.push(`${file}: #${match[1]}`);
      }
    }
    expect(wrong).toEqual([]);
  });

  it("baut die Adressen auf dem öffentlichen Quellcode auf", () => {
    expect(REPO_URL).toBe("https://github.com/nodvard/deck");
    expect(repoFile("deploy/README.md", "update-helfer")).toBe("https://github.com/nodvard/deck/blob/main/deploy/README.md#update-helfer");
    expect(guideUrl()).toBe("https://github.com/nodvard/deck/blob/main/docs/11-ERST-EINRICHTUNG.md");
    expect(guideUrl("locked")).toBe("https://github.com/nodvard/deck/blob/main/docs/11-ERST-EINRICHTUNG.md#73-ausgesperrt-notfall-befehle");
  });

  it("verlinkt nur die deutsche Anleitung", () => {
    expect(GUIDE_PATH).not.toContain("/en/");
  });

  it("in der Dock-Ausgabe zeigt guideUrl weiter auf die Dock-Anleitung", () => {
    useEditionStore.setState({ edition: { ...DECK_EDITION, id: "dock", choose_modules: false }, loaded: true });
    expect(guideUrl()).toBe("https://github.com/nodvard/deck/blob/main/deploy/nodvard-dock/README.md");
    expect(guideUrl("servers")).toBe("https://github.com/nodvard/deck/blob/main/deploy/nodvard-dock/README.md#3-server-verbinden-auch-den-eigenen");
    expect(guideUrl("pihole")).toBe("https://github.com/nodvard/deck/blob/main/deploy/nodvard-dock/README.md");
  });

  it("nach einem Wechsel auf Dock liefert guideUrl nach dem Zurücksetzen wieder Deck-Links", () => {
    useEditionStore.setState({ edition: { ...DECK_EDITION, id: "dock", choose_modules: false }, loaded: true });
    expect(guideUrl("pihole")).toBe("https://github.com/nodvard/deck/blob/main/deploy/nodvard-dock/README.md");
    resetEditionStore();
    expect(guideUrl("pihole")).toBe("https://github.com/nodvard/deck/blob/main/docs/11-ERST-EINRICHTUNG.md#g10-pi-hole-beta");
  });
});
