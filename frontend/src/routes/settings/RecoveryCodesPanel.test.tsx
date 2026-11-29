import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { HANDOVER_BUSY_TEXT } from "../../lib/download";
import { RecoveryCodesPanel } from "./RecoveryCodesPanel";

function installChannel(reply: (message: string) => string) {
  const messages: string[] = [];
  const channel = {
    onmessage: null as ((event: { data: unknown }) => void) | null,
    postMessage(message: string) {
      messages.push(message);
      queueMicrotask(() => channel.onmessage?.({ data: reply(message) }));
    },
  };
  (globalThis as Record<string, unknown>).nodvardLink = channel;
  return messages;
}

function clickSave() {
  render(<RecoveryCodesPanel codes={["aaaa-bbbb", "cccc-dddd"]} username="demo" onDone={() => {}} />);
  fireEvent.click(screen.getByRole("button", { name: /Als Textdatei speichern/ }));
}

afterEach(() => {
  const urlStatics = URL as unknown as Record<string, unknown>;
  delete urlStatics.createObjectURL;
  delete urlStatics.revokeObjectURL;
  delete (globalThis as Record<string, unknown>).nodvardLink;
  vi.restoreAllMocks();
});

describe("Wiederherstellungs-Codes als Datei", () => {
  it("im Browser: Download mit festem Namen", () => {
    const urlStatics = URL as unknown as Record<string, unknown>;
    urlStatics.createObjectURL = () => "blob:test";
    urlStatics.revokeObjectURL = () => {};
    const saved: string[] = [];
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (this: HTMLAnchorElement) {
      saved.push(this.download);
    });

    clickSave();

    expect(saved).toEqual(["wiederherstellungs-codes.txt"]);
  });

  it("in Nodvard Link: die Codes gehen an die App", async () => {
    const messages = installChannel((message) => (message === "ende" ? "fertig" : "weiter"));

    clickSave();

    await waitFor(() => expect(messages.at(-1)).toBe("ende"));
    expect(messages[0]).toMatch(/^beginn\n\d+\nwiederherstellungs-codes\.txt$/);
    const text = new TextDecoder().decode(Uint8Array.from(atob(messages[1].slice(7)), (c) => c.charCodeAt(0)));
    expect(text).toContain("Wiederherstellungs-Codes für demo");
    expect(text).toContain("aaaa-bbbb\ncccc-dddd\n");
  });

  it("die App nimmt die Datei nicht an: Meldung statt Schweigen", async () => {
    installChannel(() => "fehler\nbelegt");

    clickSave();

    expect(await screen.findByText(`Speichern hat nicht geklappt: ${HANDOVER_BUSY_TEXT}`)).toBeInTheDocument();
  });
});
