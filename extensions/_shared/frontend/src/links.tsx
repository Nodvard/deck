import { useEffect, useState } from "react";

import { authedFetch } from "./api";

export { SettingsLink } from "./SettingsLink";
export { safeHref } from "./safeHref";

/** Ein Text aus den Einstellungen der Erweiterung (`GET /extensions/<id>/settings`), solange er
 * nicht ankommt oder leer ist: `fallback`. Nie ein Fehler -- der Hinweis soll immer lesbar bleiben. */
export function useSettingText(extId: string, key: string, fallback: string): string {
  const [value, setValue] = useState(fallback);
  useEffect(() => {
    let cancelled = false;
    authedFetch(`/extensions/${extId}/settings`)
      .then((res) => (res.ok ? (res.json() as Promise<{ values?: Record<string, unknown> }>) : null))
      .then((body) => {
        const text = body?.values?.[key];
        if (!cancelled && typeof text === "string" && text.trim()) setValue(text.trim());
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, [extId, key]);
  return value;
}
