/** Wegweiser zu den Modulen „Pi-hole“ und „Nginx Proxy Manager“ (PageSpec `component="NetworkPage"`). */
import { useEffect, useState } from "react";

import { authedFetch } from "../../../_shared/frontend/src/api";
import { deck } from "../../../_shared/frontend/src/deck";
import { Card, Notice, Page, buttonClass } from "../../../_shared/frontend/src/ui";

type CatalogPage = { ext_id: string; path: string; component: string };

const MOVED = [
  { id: "pihole", component: "PiholePage", title: "Pi-hole", text: "Anfragen, Blockierung, aktivste Geräte und Sperrlisten." },
  {
    id: "npm", component: "NpmPage",
    title: "Nginx Proxy Manager", text: "Proxy-Hosts, Zertifikate und der Adress-Check zu den Containern.",
  },
] as const;

export function NetworkPage(): JSX.Element {
  const [pages, setPages] = useState<CatalogPage[] | null>(null);
  const [error, setError] = useState(false);
  const canManage = deck().hasPermission("extensions.manage");

  useEffect(() => {
    let cancelled = false;
    authedFetch("/pages")
      .then((res) => {
        if (!res.ok) throw new Error();
        return res.json() as Promise<CatalogPage[]>;
      })
      .then((data) => { if (!cancelled) setPages(data); })
      .catch(() => { if (!cancelled) setError(true); });
    return () => { cancelled = true; };
  }, []);

  return (
    <Page title="Netzwerk" description="Pi-hole und Nginx Proxy Manager sind jetzt eigene Module. Einstellungen, Kacheln und Zugangsdaten sind mit umgezogen.">
      {error && <Notice text="Seitenkatalog konnte nicht geladen werden." />}
      <div data-testid="moved" className="grid gap-4 md:grid-cols-2">
        {MOVED.map((m) => {
          const page = pages?.find((p) => p.ext_id === m.id && p.component === m.component);
          return (
            <Card key={m.id} title={m.title}>
              <p className="mb-3 text-sm text-white/60">{m.text}</p>
              {page ? (
                <div className="flex flex-wrap gap-2">
                  <a href={`/ext/${page.ext_id}${page.path}`} className={buttonClass("primary", true)}>{m.title} öffnen</a>
                  {canManage && <a href={`/settings/extensions/${m.id}`} className={buttonClass("ghost", true)}>Einstellungen</a>}
                </div>
              ) : pages && (
                <>
                  <p className="mb-3 text-sm text-white/60">
                    Für dieses Konto ist keine Seite verfügbar. Prüfe, ob das Modul in der Modulauswahl enthalten und eingeschaltet ist.
                  </p>
                  {canManage && <a href="/settings/extensions" className={buttonClass("ghost", true)}>Erweiterungen verwalten</a>}
                </>
              )}
            </Card>
          );
        })}
      </div>
    </Page>
  );
}
