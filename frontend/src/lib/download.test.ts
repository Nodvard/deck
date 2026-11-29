import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { HANDOVER_BUSY_TEXT, HANDOVER_SILENT_TEXT, saveFile } from "./download";

type Reply = (message: string) => string | null;

/** Spielt die Gegenseite in der App: merkt sich die Nachrichten und antwortet wie vorgegeben. */
function installChannel(reply: Reply = (message) => (message === "ende" ? "fertig" : "weiter")) {
  const messages: string[] = [];
  const channel = {
    onmessage: null as ((event: { data: unknown }) => void) | null,
    postMessage(message: string) {
      messages.push(message);
      const answer = reply(message);
      if (answer !== null) queueMicrotask(() => channel.onmessage?.({ data: answer }));
    },
  };
  (globalThis as Record<string, unknown>).nodvardLink = channel;
  return { messages, channel };
}

function received(messages: string[]): Uint8Array {
  const parts = messages.filter((m) => m.startsWith("stueck\n")).map((m) => atob(m.slice(7)));
  return Uint8Array.from(parts.join(""), (c) => c.charCodeAt(0));
}

let clicked: { download: string; href: string }[];
let revoked: string[];

beforeEach(() => {
  clicked = [];
  revoked = [];
  const urlStatics = URL as unknown as Record<string, unknown>;
  urlStatics.createObjectURL = vi.fn(() => "blob:test");
  urlStatics.revokeObjectURL = (url: string) => {
    expect(clicked).toHaveLength(1);
    revoked.push(url);
  };
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (this: HTMLAnchorElement) {
    clicked.push({ download: this.download, href: this.href });
  });
});

afterEach(() => {
  const urlStatics = URL as unknown as Record<string, unknown>;
  delete urlStatics.createObjectURL;
  delete urlStatics.revokeObjectURL;
  delete (globalThis as Record<string, unknown>).nodvardLink;
  vi.restoreAllMocks();
  vi.useRealTimers();
});

describe("saveFile im Browser", () => {
  it("startet den Download sofort und gibt die Adresse erst danach frei", () => {
    void saveFile(new Blob(["abc"]), "notiz.txt");

    expect(clicked).toEqual([{ download: "notiz.txt", href: "blob:test" }]);
    expect(revoked).toEqual(["blob:test"]);
  });

  it("ein fremdes Objekt ohne postMessage zählt nicht als App", () => {
    (globalThis as Record<string, unknown>).nodvardLink = { onmessage: null };

    void saveFile(new Blob(["abc"]), "notiz.txt");

    expect(clicked).toHaveLength(1);
  });
});

describe("saveFile in Nodvard Link", () => {
  it("übergibt Größe, Namen und Inhalt und löst keinen Browser-Download aus", async () => {
    const { messages } = installChannel();

    await saveFile(new Blob(["abc"]), "notiz.txt");

    expect(messages).toEqual(["beginn\n3\nnotiz.txt", "stueck\nYWJj", "ende"]);
    expect(clicked).toEqual([]);
    expect(URL.createObjectURL).not.toHaveBeenCalled();
  });

  it("teilt große Dateien in Stücke und verliert kein Byte", async () => {
    const { messages } = installChannel();
    const bytes = Uint8Array.from({ length: 600_000 }, (_, i) => (i * 31) % 256);

    await saveFile(new Blob([bytes]), "gross.bin");

    expect(messages[0]).toBe("beginn\n600000\ngross.bin");
    expect(messages.filter((m) => m.startsWith("stueck\n")).map((m) => atob(m.slice(7)).length)).toEqual([262_144, 262_144, 75_712]);
    expect(received(messages)).toEqual(bytes);
    expect(messages.at(-1)).toBe("ende");
  });

  it("eine leere Datei kommt ohne Stück an", async () => {
    const { messages } = installChannel();

    await saveFile(new Blob([]), "leer.txt");

    expect(messages).toEqual(["beginn\n0\nleer.txt", "ende"]);
  });

  it("zu groß für die App: schickt nichts weiter, die Meldung zeigt die App", async () => {
    const { messages } = installChannel(() => "fehler\nzu_gross");

    await saveFile(new Blob(["abc"]), "film.mkv");

    expect(messages).toEqual(["beginn\n3\nfilm.mkv"]);
    expect(clicked).toEqual([]);
  });

  it("Fehler beim Ablegen mitten in der Datei: hört auf", async () => {
    let chunks = 0;
    const { messages } = installChannel((m) => (m.startsWith("stueck") && ++chunks === 2 ? "fehler\nspeichern" : "weiter"));

    await saveFile(new Blob([new Uint8Array(600_000)]), "gross.bin");

    expect(messages.filter((m) => m.startsWith("stueck\n"))).toHaveLength(2);
    expect(messages).not.toContain("ende");
  });

  it("die App ist noch mit einer anderen Datei beschäftigt: verständlicher Fehler", async () => {
    installChannel(() => "fehler\nbelegt");

    await expect(saveFile(new Blob(["abc"]), "notiz.txt")).rejects.toThrow(HANDOVER_BUSY_TEXT);
  });

  it("zwei Dateien gehen nacheinander, nie gleichzeitig", async () => {
    const { messages } = installChannel();

    await Promise.all([saveFile(new Blob(["abc"]), "erste.txt"), saveFile(new Blob(["de"]), "zweite.txt")]);

    expect(messages).toEqual(["beginn\n3\nerste.txt", "stueck\nYWJj", "ende", "beginn\n2\nzweite.txt", "stueck\nZGU=", "ende"]);
  });

  it("nach einem Fehler geht die nächste Datei trotzdem", async () => {
    let busy = true;
    const { messages } = installChannel(() => (busy ? "fehler\nbelegt" : "weiter"));
    await expect(saveFile(new Blob(["abc"]), "erste.txt")).rejects.toThrow();
    busy = false;

    await saveFile(new Blob(["de"]), "zweite.txt");

    expect(messages.at(-1)).toBe("ende");
  });

  it("keine Antwort: gibt nach einer halben Minute auf und sagt der App Bescheid", async () => {
    vi.useFakeTimers();
    const { messages } = installChannel((m) => (m === "abbruch" ? "abgebrochen" : null));

    const result = saveFile(new Blob(["abc"]), "notiz.txt");
    const failed = expect(result).rejects.toThrow(HANDOVER_SILENT_TEXT);
    await vi.advanceTimersByTimeAsync(29_999);
    expect(messages).toEqual(["beginn\n3\nnotiz.txt"]);
    await vi.advanceTimersByTimeAsync(1);

    await failed;
    expect(messages).toEqual(["beginn\n3\nnotiz.txt", "abbruch"]);
  });

  it("verspätete Antworten nach dem Aufgeben stören die nächste Datei nicht", async () => {
    vi.useFakeTimers();
    const { messages, channel } = installChannel(() => null);
    const first = expect(saveFile(new Blob(["abc"]), "erste.txt")).rejects.toThrow(HANDOVER_SILENT_TEXT);
    await vi.advanceTimersByTimeAsync(30_000);
    await first;

    const second = saveFile(new Blob(["de"]), "zweite.txt");
    await vi.advanceTimersByTimeAsync(0);
    expect(messages.at(-1)).toBe("beginn\n2\nzweite.txt");
    channel.onmessage?.({ data: "fehler\nspeichern" });
    channel.onmessage?.({ data: "abgebrochen" });
    channel.onmessage?.({ data: "weiter" });
    await vi.advanceTimersByTimeAsync(0);
    expect(messages.at(-1)).toBe("stueck\nZGU=");
    channel.onmessage?.({ data: "weiter" });
    await vi.advanceTimersByTimeAsync(0);
    channel.onmessage?.({ data: "fertig" });

    await second;
    expect(messages.at(-1)).toBe("ende");
  });

  it("die App nimmt keine Nachricht an: Fehler sofort, kein späterer Abbruch", async () => {
    vi.useFakeTimers();
    const messages: string[] = [];
    (globalThis as Record<string, unknown>).nodvardLink = {
      onmessage: null,
      postMessage(message: string) {
        messages.push(message);
        throw new Error("Kanal geschlossen");
      },
    };

    await expect(saveFile(new Blob(["abc"]), "notiz.txt")).rejects.toThrow("Kanal geschlossen");
    await vi.advanceTimersByTimeAsync(60_000);

    expect(messages).toEqual(["beginn\n3\nnotiz.txt"]);
  });

  it("die Datei lässt sich mittendrin nicht lesen: gibt die App wieder frei", async () => {
    const { messages } = installChannel((message) => (message === "abbruch" ? "abgebrochen" : "weiter"));
    const blob = new Blob(["abc"]);
    vi.spyOn(blob, "slice").mockImplementation(() => {
      throw new Error("nicht lesbar");
    });

    await expect(saveFile(blob, "notiz.txt")).rejects.toThrow("nicht lesbar");

    expect(messages).toEqual(["beginn\n3\nnotiz.txt", "abbruch"]);
  });

  it("Steuerzeichen im Namen gehen nicht mit", async () => {
    const { messages } = installChannel();

    await saveFile(new Blob([]), "a\nb\r\tc.txt");

    expect(messages[0]).toBe("beginn\n0\nabc.txt");
  });

  it("ein Rahmen namens nodvardLink zählt nicht als App", () => {
    const frame = document.createElement("iframe");
    document.body.appendChild(frame);
    (globalThis as Record<string, unknown>).nodvardLink = frame.contentWindow;

    void saveFile(new Blob(["abc"]), "notiz.txt");

    expect(clicked).toHaveLength(1);
    frame.remove();
  });
});
