import { AlertTriangle } from "lucide-react";

import { GuideLink } from "./GuideLink";

/** Ruhiger Hinweis über der Anmeldung; anders als die Warnung in den Einstellungen nicht wegklickbar. */
export function LoginInsecureNotice({ insecure }: { insecure: boolean }) {
  if (!insecure) return null;

  return (
    <div role="note" data-testid="login-insecure-notice" className="mb-4 flex items-start gap-3 rounded-lg border border-amber-500/40 bg-amber-500/10 p-3 text-sm text-amber-100">
      <AlertTriangle size={18} aria-hidden className="mt-0.5 flex-none" />
      <div className="min-w-0 flex-1">
        <p>Deck sieht diese Verbindung als unverschlüsselt an (HTTP). Passwort und Code können mitgelesen werden, wenn kein HTTPS-Proxy oder VPN davor liegt.</p>
        <GuideLink section="secureConnection" className="mt-1">Verbindung absichern</GuideLink>
      </div>
    </div>
  );
}
