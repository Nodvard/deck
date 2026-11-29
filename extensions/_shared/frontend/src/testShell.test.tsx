import { loadExtensionBundle } from "../../../../frontend/src/lib/extensionBundle";
import { screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { renderInShell } from "./testShell";

vi.mock("../../../../frontend/src/lib/catalog", () => ({
  usePages: () => ({ data: [], isLoading: false }),
  refreshExtensionQueries: vi.fn(),
}));

describe("renderInShell", () => {
  it("stellt einen QueryClient bereit, auch wenn die Seite nicht gefunden wird", async () => {
    window.history.replaceState(null, "", "/ext/demo/missing");
    renderInShell({ Start: "/ext/demo/page" }, async () => ({}));
    expect(await screen.findByRole("link", { name: "Start" })).toBeInTheDocument();
  });

  it("lädt die Seite einmal vorab und gibt sie bei jedem weiteren Laden sofort zurück", async () => {
    window.history.replaceState(null, "", "/ext/demo/missing");
    const bundle = vi.fn(async () => ({ Seite: 1 }));
    renderInShell({ Start: "/ext/demo/page" }, bundle);
    expect(bundle).toHaveBeenCalledTimes(1);
    await loadExtensionBundle("/a");
    await loadExtensionBundle("/b");
    expect(bundle).toHaveBeenCalledTimes(1);
  });
});
