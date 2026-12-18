/**
 * Einstellungen mit Seitennavigation. Jeder Bereich ist eine eigene Unterseite
 * (/settings/<bereich>); Bereiche ohne passende Berechtigung werden nicht angezeigt.
 */
import { BookOpen, Blocks, Bot, ChevronLeft, ChevronRight, ExternalLink, HardDrive, History, Info, KeyRound, Palette, Server, UserCircle, Users } from "lucide-react";
import { Bell, type LucideIcon } from "lucide-react";
import { NavLink, Navigate, Outlet, useLocation } from "react-router-dom";

import { useScrollRow } from "../../../../extensions/_shared/frontend/src/scrollRow";
import { guideUrl } from "../../lib/docs";
import { useAuthStore } from "../../state/auth";
import { useEdition } from "../../state/edition";

interface Section {
  path: string;
  label: string;
  description: string;
  icon: LucideIcon;
  /** Eine Berechtigung oder eine Liste, von der eine reicht. */
  permission?: string | string[];
  ownerOnly?: boolean;
}

export const SECTIONS: Section[] = [
  { path: "account", label: "Mein Konto", description: "Profil, Passwort, Zwei-Faktor", icon: UserCircle },
  { path: "appearance", label: "Darstellung", description: "Farbschema, Logo, Akzentfarbe", icon: Palette },
  { path: "users", label: "Benutzer", description: "Konten und Rollen", icon: Users, permission: "users.read" },
  { path: "hosts", label: "Server & Zugänge", description: "Server anlegen, SSH-Zugang, Prüfung", icon: Server, permission: "hosts.write" },
  { path: "vault", label: "Tresor", description: "Passwörter, Schlüssel, Tokens", icon: KeyRound, permission: "secrets.read" },
  { path: "automation", label: "Automatik & Sicherheit", description: "Freigaben, Sperrliste, Wartung", icon: Bot, permission: "settings.write" },
  { path: "notifications", label: "Benachrichtigungen", description: "Push-Meldungen und Prioritäten", icon: Bell, permission: "settings.write" },
  // `system.read` zeigt die Sicherung, `settings.write` die Karte „Zeit & Protokoll“ -- eines reicht für den Reiter.
  { path: "system", label: "System", description: "Sicherung, Zeit, Protokoll", icon: HardDrive, permission: ["system.read", "settings.write"] },
  { path: "extensions", label: "Erweiterungen", description: "Module ein- und ausschalten", icon: Blocks, permission: "extensions.manage" },
  { path: "audit", label: "Protokoll", description: "Wer hat wann was getan", icon: History, permission: "audit.read" },
  { path: "telemetry", label: "Nutzungsdaten", description: "Freiwillig teilen, ansehen und löschen", icon: Info, ownerOnly: true },
  // Für jeden angemeldeten Nutzer, ohne Berechtigung: Version und Änderungsprotokoll.
  { path: "about", label: "Über Nodvard Deck", description: "Version und Änderungsprotokoll", icon: Info },
];

export function editionSections(chooseModules: boolean, productName: string): Section[] {
  return SECTIONS.map((section) => section.path === "about" ? { ...section, label: `Über ${productName}` }
    : section.path === "extensions" && !chooseModules
      ? { ...section, path: "extensions/docker", label: "Docker", description: "Einstellungen" } : section);
}

export function useVisibleSections(): Section[] {
  const edition = useEdition();
  const hasPermission = useAuthStore((s) => s.hasPermission);
  // `user` abonnieren, damit sich die Liste nach dem Laden der Rechte aktualisiert.
  const user = useAuthStore((s) => s.user);
  return editionSections(edition.choose_modules, edition.product_name).filter((s) => {
    if (s.ownerOnly && !user?.is_owner) return false;
    if (!s.permission) return true;
    const wanted = Array.isArray(s.permission) ? s.permission : [s.permission];
    return wanted.some((p) => hasPermission(p));
  });
}

export function SettingsLayout(): JSX.Element {
  const sections = useVisibleSections();
  const location = useLocation();
  const { ref: bar, row, edges } = useScrollRow<HTMLUListElement>(location.pathname, { arrowsOutside: true });

  function scrollBar(direction: -1 | 1) {
    const calm = window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
    row?.scrollBy({ left: direction * row.clientWidth * 0.7, behavior: calm ? "auto" : "smooth" });
  }

  const arrowButton =
    "flex h-8 w-8 flex-none items-center justify-center rounded-lg border border-[var(--color-line)] bg-[var(--color-surface)] text-white/75 hover:border-[var(--color-line-strong)] hover:text-white lg:hidden";

  if (location.pathname.replace(/\/$/, "") === "/settings") {
    return <Navigate to="/settings/account" replace />;
  }

  return (
    <div className="mx-auto flex w-full max-w-6xl flex-col gap-6 p-4 sm:p-6 lg:flex-row">
      <nav aria-label="Einstellungen" className="lg:w-60 lg:flex-none">
        <h1 className="mb-3 px-2 text-xs font-semibold text-white/40">Einstellungen</h1>
        <div className="flex items-center gap-1 lg:block">
          {edges.left && (
            <button type="button" tabIndex={-1} aria-label="Nach links blättern" onClick={() => scrollBar(-1)} className={arrowButton}>
              <ChevronLeft size={16} aria-hidden="true" />
            </button>
          )}
          <ul ref={bar} className="flex min-w-0 flex-1 gap-1 overflow-x-auto pb-1 lg:flex-col lg:pb-0">
            {sections.map(({ path, label, description, icon: Icon }) => (
              <li key={path}>
                <NavLink
                  to={`/settings/${path}`}
                  className={({ isActive }) =>
                    `flex items-start gap-3 whitespace-nowrap rounded-lg px-3 py-2 text-sm transition lg:whitespace-normal ${
                      isActive ? "bg-white/[0.08] text-white" : "text-white/60 hover:bg-white/[0.04] hover:text-white"
                    }`
                  }
                >
                  {({ isActive }) => (
                    <>
                      <Icon size={17} className={`mt-0.5 flex-none ${isActive ? "text-[var(--color-accent)]" : ""}`} />
                      <span>
                        <span className="block font-medium">{label}</span>
                        <span className="hidden text-xs text-white/40 lg:block">{description}</span>
                      </span>
                    </>
                  )}
                </NavLink>
              </li>
            ))}
            {/* Verlässt das Dashboard: die Anleitung liegt im Quellcode und öffnet in einem neuen Tab. */}
            <li>
              <a
                href={guideUrl()}
                target="_blank"
                rel="noopener noreferrer"
                data-testid="settings-guide-link"
                className="flex items-start gap-3 whitespace-nowrap rounded-lg px-3 py-2 text-sm text-white/60 transition hover:bg-white/[0.04] hover:text-white lg:whitespace-normal"
              >
                <BookOpen size={17} className="mt-0.5 flex-none" />
                <span>
                  <span className="flex items-center gap-1.5 font-medium">
                    Anleitung <ExternalLink size={12} aria-hidden className="flex-none opacity-70" />
                    <span className="sr-only">(öffnet in neuem Tab)</span>
                  </span>
                  <span className="hidden text-xs text-white/40 lg:block">Schritt für Schritt erklärt</span>
                </span>
              </a>
            </li>
          </ul>
          {edges.right && (
            <button type="button" tabIndex={-1} aria-label="Nach rechts blättern" onClick={() => scrollBar(1)} className={arrowButton}>
              <ChevronRight size={16} aria-hidden="true" />
            </button>
          )}
        </div>
      </nav>
      <div className="min-w-0 flex-1">
        <Outlet />
      </div>
    </div>
  );
}
