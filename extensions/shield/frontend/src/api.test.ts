import { beforeEach, expect, it, vi } from "vitest";

import { runAction } from "../../../_shared/frontend/src/actions";
import { proposeAndApprove } from "./api";

vi.mock("../../../_shared/frontend/src/actions", async (original) => ({
  ...await original<typeof import("../../../_shared/frontend/src/actions")>(), runAction: vi.fn(),
}));

beforeEach(() => {
  window.__nodvardDeck = {
    React: undefined as never, ReactDOM: undefined as never, ReactJsxRuntime: undefined as never,
    getAccessToken: () => "tok", confirmDialog: vi.fn(), promptDialog: vi.fn(), hasPermission: () => true,
  };
});

it("verlinkt auch bei einem fehlenden Hilfsskript auf die Einrichtung", async () => {
  vi.mocked(runAction).mockResolvedValue({ tone: "error", text: "Fehlgeschlagen", approved: true, action: {
    status: "failed", result: { error: "Auf dem Server fehlt das Hilfsskript von Nodvard Shield, ohne das geht diese Aktion nicht." },
  } });
  const notice = await proposeAndApprove("/install", { package: "lynis" }, "medium");
  expect(notice.kind).toBe("error");
  expect(notice.links).toEqual([{ href: "/settings/hosts", label: "Zugang einrichten" }]);
});
