import type { ReactNode } from "react";
import { useParams } from "react-router-dom";

import { NotFoundPage } from "./ErrorPages";

const ID = /^[A-Za-z0-9][A-Za-z0-9_-]*$/;

/**
 * Zeigt die Seite nur, wenn jede Kennung der Adresse die Form einer Kennung hat. React Router dekodiert auch `%2F` und
 * `%3F`, eine Abfrage mit so einem Wert träfe eine andere API-Route.
 */
export function ValidIds({ children }: { children: ReactNode }) {
  const { "*": _rest, ...ids } = useParams();
  return Object.values(ids).every((id) => id !== undefined && ID.test(id)) ? <>{children}</> : <NotFoundPage />;
}
