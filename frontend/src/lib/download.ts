/**
 * Datei aus dem Speicher der Seite sichern. Im Browser ist das ein normaler Download. Die Android-App Nodvard Link
 * kann solche Dateien nicht selbst ablegen und nimmt sie stattdessen in Stücken entgegen.
 */
import { browserDownload } from "./backups";

const CHUNK_BYTES = 256 * 1024;
const REPLY_TIMEOUT_MS = 30_000;

export const HANDOVER_BUSY_TEXT = "Es läuft noch ein anderer Download. Versuch es gleich noch einmal.";
export const HANDOVER_SILENT_TEXT = "Die App hat die Datei nicht angenommen. Versuch es noch einmal.";

interface HandoverChannel {
  postMessage(message: string): void;
  onmessage: ((event: { data: unknown }) => void) | null;
}

function handoverChannel(): HandoverChannel | null {
  const channel = (globalThis as { nodvardLink?: Partial<HandoverChannel> }).nodvardLink;
  // Ein Rahmen mit diesem Namen wäre auch ein Objekt mit postMessage.
  if (!channel || (channel as { window?: unknown }).window === channel) return null;
  return typeof channel.postMessage === "function" ? (channel as HandoverChannel) : null;
}

function saveInBrowser(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob);
  browserDownload.start(url, filename);
  URL.revokeObjectURL(url);
}

function base64(bytes: Uint8Array): string {
  let binary = "";
  for (let offset = 0; offset < bytes.length; offset += 0x8000) {
    binary += String.fromCharCode(...bytes.subarray(offset, offset + 0x8000));
  }
  return btoa(binary);
}

// Nach einem Zeitlimit können alte Antworten nachkommen; die auf den Abbruch ist die letzte davon.
let draining = false;

function ask(channel: HandoverChannel, message: string): Promise<string> {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      draining = true;
      try {
        channel.postMessage("abbruch");
      } catch {
        // Die App ist nicht mehr erreichbar.
      }
      reject(new Error(HANDOVER_SILENT_TEXT));
    }, REPLY_TIMEOUT_MS);
    channel.onmessage = (event) => {
      const reply = String(event.data);
      if (draining) {
        draining = reply !== "abgebrochen";
        return;
      }
      clearTimeout(timer);
      channel.onmessage = null;
      resolve(reply);
    };
    try {
      channel.postMessage(message);
    } catch (err) {
      clearTimeout(timer);
      channel.onmessage = null;
      reject(err instanceof Error ? err : new Error(String(err)));
    }
  });
}

// Erfolg und die übrigen Fehler meldet die App selbst in ihrer Leiste.
async function handOver(channel: HandoverChannel, blob: Blob, filename: string): Promise<void> {
  const name = filename.replace(/[\u0000-\u001f\u007f]/g, "");
  const start = await ask(channel, `beginn\n${blob.size}\n${name}`);
  if (start === "fehler\nbelegt") throw new Error(HANDOVER_BUSY_TEXT);
  if (start !== "weiter") return;
  try {
    for (let offset = 0; offset < blob.size; offset += CHUNK_BYTES) {
      const chunk = new Uint8Array(await blob.slice(offset, offset + CHUNK_BYTES).arrayBuffer());
      if ((await ask(channel, `stueck\n${base64(chunk)}`)) !== "weiter") return;
    }
  } catch (err) {
    // Sonst hält die App die halbe Datei fest und lehnt die nächste ab.
    if (!draining) await ask(channel, "abbruch").catch(() => undefined);
    throw err;
  }
  await ask(channel, "ende");
}

let pending: Promise<unknown> = Promise.resolve();

/** Im Browser startet der Download sofort; in der App endet das Versprechen, wenn die Datei übergeben ist. */
export function saveFile(blob: Blob, filename: string): Promise<void> {
  const channel = handoverChannel();
  if (!channel) {
    try {
      saveInBrowser(blob, filename);
      return Promise.resolve();
    } catch (err) {
      return Promise.reject(err);
    }
  }
  // Die App nimmt eine Datei zur Zeit an.
  const turn = pending.then(() => handOver(channel, blob, filename));
  pending = turn.catch(() => undefined);
  return turn;
}
