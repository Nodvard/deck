import { afterEach, expect, it, vi } from "vitest";

import { DECK_EDITION, resetEditionStore, useEditionStore } from "./edition";

afterEach(() => {
  resetEditionStore();
  vi.unstubAllGlobals();
});

it.each([{}, null, { id: "unbekannt" }])("eine Antwort ohne bekannte Ausgabekennung bestätigt Deck nicht: %j", async (body) => {
  useEditionStore.setState({ edition: DECK_EDITION, loaded: false });
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify(body))));
  await useEditionStore.getState().load();
  expect(useEditionStore.getState().loaded).toBe(false);
});

it.each(["deck", "dock"])("bestätigt die Ausgabe %s", async (id) => {
  useEditionStore.setState({ edition: DECK_EDITION, loaded: false });
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({ id }))));
  await useEditionStore.getState().load();
  expect(useEditionStore.getState()).toMatchObject({ loaded: true, edition: { id } });
});

it("resetEditionStore setzt den Zustand auf eine frische Kopie von DECK_EDITION zurück", () => {
  useEditionStore.setState({ edition: { ...DECK_EDITION, id: "dock", choose_modules: false }, loaded: true });
  const before = useEditionStore.getState();
  resetEditionStore();
  before.edition.id = "mutiert";
  expect(useEditionStore.getState()).toMatchObject({ edition: DECK_EDITION, loaded: false });
  expect(useEditionStore.getState().edition).not.toBe(before.edition);
  expect(useEditionStore.getState().edition).not.toBe(DECK_EDITION);
});
