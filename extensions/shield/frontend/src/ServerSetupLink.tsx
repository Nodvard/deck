/** Link zur Seite „Server & Zugänge“ (Einstellungen), nur für Nutzer, die dort etwas tun dürfen. */
import { deck } from "../../../_shared/frontend/src/deck";

export const ROOT_ACCESS_MESSAGE = "Für diese Aktion braucht Deck root-Rechte oder die Hilfsskripte aus „Server für diesen Schlüssel einrichten“.";

export function needsRootAccess(text: string): boolean {
  return /root-Rechte|Hilfsskript.*(?:fehlt|veraltet|verändert|nicht lesen)|fehlt.*Hilfsskript/i.test(text);
}

export function RootAccessHint({ text, showLink = true }: { text: string; showLink?: boolean }) {
  if (!needsRootAccess(text)) return null;
  return <span> {text.includes(ROOT_ACCESS_MESSAGE) ? null : ROOT_ACCESS_MESSAGE} {showLink && <ServerSetupLink />}</span>;
}

export function ServerSetupLink({ className = "" }: { className?: string }) {
  if (!deck().hasPermission("hosts.write")) return null;
  return (
    <a href="/settings/hosts" className={`underline underline-offset-2 ${className}`}>
      Zugang einrichten
    </a>
  );
}
