import type { ReactNode } from "react";

import { deck } from "./deck";
import { buttonClass } from "./ui";

/** Link (im Aussehen eines Knopfes) auf eine Seite des Kerns; ohne das Recht gibt es nichts zu klicken. */
export function SettingsLink({
  to, permission, variant = "primary", children,
}: { to: string; permission: string; variant?: "primary" | "secondary"; children: ReactNode }) {
  if (!deck().hasPermission(permission)) return null;
  return <a href={to} className={buttonClass(variant)}>{children}</a>;
}
