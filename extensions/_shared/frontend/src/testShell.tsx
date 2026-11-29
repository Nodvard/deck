/**
 * Testhilfe (nur für *.test.tsx, in keinem Bundle): Erweiterungsseiten, die der Adresszeile folgen (location.ts), in
 * zwei Aufbauten prüfen.
 */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render } from "@testing-library/react";
import { Link, RouterProvider, createBrowserRouter } from "react-router-dom";

import { dispatchDeckEvent } from "../../../../frontend/src/lib/deckGlobal";
import { setExtensionBundleLoader } from "../../../../frontend/src/lib/extensionBundle";
import { ExtensionPage } from "../../../../frontend/src/routes/ExtensionPage";

/** Ein Link ohne Kern-Shell: neuer Verlaufseintrag plus die Ereignisse, die ExtensionPage nach jeder Navigation feuert. */
export function navigateTo(url: string): void {
  act(() => {
    window.history.pushState(null, "", url);
    dispatchDeckEvent("navigate");
  });
}

/**
 * Die echte Kette Router -> ExtensionPage -> Seite, darüber Links (`links`: Beschriftung -> Ziel). Die Testdatei ersetzt
 * per `vi.mock` selbst den Seitenkatalog (`frontend/src/lib/catalog`), `bundle` liefert statt des Bundles die Seite
 * aus den Quellen (ein `vi.mock` auf die Bundle-Adresse greift nicht auf jedem Betriebssystem). Der QueryClient gehört dazu, weil ExtensionPage bei einer nicht gefundenen Seite
 * Abfragen stellt. Vorbild: SocPage.navigation.test.tsx.
 */
export function renderInShell(links: Record<string, string>, bundle: () => Promise<Record<string, unknown>>): void {
  // Einmal vorab laden: jedes weitere Laden derselben Seite liefert sofort das fertige Modul (kein neuer Import je Navigation).
  const loaded = bundle();
  loaded.catch(() => undefined);
  setExtensionBundleLoader(() => loaded);
  const menu = (
    <nav>
      {Object.entries(links).map(([label, to]) => (
        <Link key={label} to={to}>{label}</Link>
      ))}
    </nav>
  );
  const router = createBrowserRouter([{ path: "/ext/:extId/*", element: <>{menu}<ExtensionPage /></> }]);
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
}
