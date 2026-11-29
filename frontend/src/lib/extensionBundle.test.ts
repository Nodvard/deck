import { afterEach, describe, expect, it, vi } from "vitest";

import { loadExtensionBundle, setExtensionBundleLoader } from "./extensionBundle";

afterEach(() => setExtensionBundleLoader());

describe("loadExtensionBundle", () => {
  it("fragt den eingesetzten Lader mit der Adresse", async () => {
    const loader = vi.fn(async () => ({ Seite: 1 }));
    setExtensionBundleLoader(loader);
    await expect(loadExtensionBundle("/api/v1/extensions/x/frontend/index.js?v=dev")).resolves.toEqual({ Seite: 1 });
    expect(loader).toHaveBeenCalledWith("/api/v1/extensions/x/frontend/index.js?v=dev");
  });

  it("fällt ohne Argument auf den echten Import zurück", async () => {
    setExtensionBundleLoader(async () => ({}));
    setExtensionBundleLoader();
    await expect(loadExtensionBundle("/gibt-es-nicht.js")).rejects.toBeDefined();
  });
});
