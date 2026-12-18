import { useQueryClient } from "@tanstack/react-query";
import { LogOut, Menu, Search, X } from "lucide-react";
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { Link, NavLink, Outlet, useLocation } from "react-router-dom";

import { BetaBadge, isBeta } from "../components/BetaBadge";
import { CommandPalette, useCommandPaletteHotkey } from "../components/CommandPalette";
import { DemoBanner } from "../components/DemoBanner";
import { DesignNotice } from "../components/DesignNotice";
import { GlobalDialogs } from "../components/GlobalDialogs";
import { LiveLimitNotice } from "../components/LiveLimitNotice";
import { Icon } from "../components/Icon";
import { NotificationBell } from "../components/NotificationBell";
import { Vard } from "../components/Vard";
import { useUnreadNotifications } from "./NotificationsPage";
import { api } from "../lib/api";
import { localImageUrl } from "../lib/branding";
import { refreshExtensionQueries, useCapabilities, useCoreFeatures, usePages } from "../lib/catalog";
import { useChangelogNotice } from "../lib/changelog";
import { dispatchDeckEvent, findDeck } from "../lib/deckGlobal";
import { setDeckTimezone } from "../lib/deckTimezone";
import { usePreferences } from "../lib/firstSteps";
import { applyTheme, currentTheme, isTheme } from "../lib/theme";
import { useProactiveTokenRefresh } from "../lib/tokenRefresh";
import { useWsSubscription, wsClient } from "../lib/ws";
import { useAuthStore } from "../state/auth";
import { useBrandingStore } from "../state/branding";
import { useEdition } from "../state/edition";
import type { PageOut } from "../widgets/types";

/** Gruppiert PageOut[] nach nav_section (docs/02-EXTENSION-API.md §5), sortiert nach nav_order.
 * Abschnitte mit nur EINER Seite wandern gesammelt unter "Werkzeuge" -- sonst stünde
 * z. B. "DOKUMENTE" als Überschrift über genau einem Eintrag "Dokumente". */
export function groupPagesBySection(pages: PageOut[]) {
  const sorted = [...pages].filter((p) => p.show_in_nav !== false).sort((a, b) => a.nav_order - b.nav_order);
  const bySection = new Map<string, PageOut[]>();
  for (const page of sorted) {
    const key = page.nav_section ?? "";
    const list = bySection.get(key) ?? [];
    list.push(page);
    bySection.set(key, list);
  }
  const sections = new Map<string, PageOut[]>();
  const singles: PageOut[] = [];
  for (const [section, list] of bySection) {
    if (section && list.length === 1) singles.push(list[0]);
    else sections.set(section, list);
  }
  if (singles.length === 1) sections.set(singles[0].nav_section ?? "", singles);
  else if (singles.length > 1) sections.set("Werkzeuge", singles);
  return sections;
}

function navClass({ isActive }: { isActive: boolean }) {
  return `group flex items-center gap-2.5 rounded-lg px-2.5 py-1.5 text-sm transition-colors ${
    isActive ? "nav-active font-medium text-white" : "text-white/70 hover:bg-white/5 hover:text-white"
  }`;
}

function NavItem({ to, icon, label, end, badge, beta }: { to: string; icon: string; label: string; end?: boolean; badge?: number; beta?: boolean }) {
  return (
    <NavLink to={to} end={end} className={navClass}>
      <Icon name={icon} className="opacity-80 group-hover:opacity-100" />
      <span className="flex-1 truncate">{label}</span>
      {beta && <BetaBadge className="text-[10px] leading-none" spoken={false} />}
      {badge !== undefined && badge > 0 && (
        <span className="accent-gradient rounded-full px-1.5 text-[10px] font-semibold text-on-accent" aria-label={`${badge} ungelesen`}>
          {badge > 99 ? "99+" : badge}
        </span>
      )}
    </NavLink>
  );
}

function Clock() {
  const [now, setNow] = useState(() => new Date());
  useEffect(() => {
    const timer = window.setInterval(() => setNow(new Date()), 30_000);
    return () => window.clearInterval(timer);
  }, []);
  return (
    <span className="hidden text-xs tabular-nums text-white/60 md:inline">
      {now.toLocaleDateString("de-DE", { weekday: "short", day: "2-digit", month: "2-digit" })} ·{" "}
      {now.toLocaleTimeString("de-DE", { hour: "2-digit", minute: "2-digit" })}
    </span>
  );
}

export function AppShell() {
  const edition = useEdition();
  // main.tsx lädt das schon beim Boot (vor dem Login) -- hier nur noch lesen, kein
  // zweiter Fetch (siehe state/branding.ts).
  const branding = useBrandingStore((s) => s.branding);
  const { data: pages } = usePages();
  const { data: capabilities } = useCapabilities();
  const features = useCoreFeatures();
  const user = useAuthStore((s) => s.user);
  const logout = useAuthStore((s) => s.logout);
  // Terminal-Seite und Terminal-API verlangen dieselbe Berechtigung.
  const canUseTerminal = useAuthStore((s) => s.hasPermission("hosts.execute"));
  const canReadNotifications = useAuthStore((s) => s.hasPermission("notifications.read"));
  const canReadHosts = useAuthStore((s) => s.hasPermission("hosts.read"));
  const unreadNotifications = useUnreadNotifications(canReadNotifications);
  // „Neu“ bleibt an der Version, bis der Stand auf der Über-Seite gelesen wurde.
  const { version: appVersion, isNew: changelogIsNew } = useChangelogNotice();
  const queryClient = useQueryClient();
  // Das Theme des Kontos gilt auf jedem Gerät; bis die Antwort da ist, bleibt das im Browser gemerkte.
  // Nur einmal je Sitzung: danach bestimmt die Wahl unter „Darstellung“. Erst eine Antwort von nach dem Anmelden
  // zählt, ein Rest im Zwischenspeicher könnte noch vom vorigen Konto im selben Tab stammen.
  const preferences = usePreferences();
  const savedTheme = preferences.isFetchedAfterMount ? preferences.data?.theme : undefined;
  const accountThemeApplied = useRef(false);
  useEffect(() => {
    if (accountThemeApplied.current || savedTheme === undefined) return;
    accountThemeApplied.current = true;
    if (isTheme(savedTheme) && savedTheme !== currentTheme()) applyTheme(savedTheme);
  }, [savedTheme]);
  const [paletteOpen, setPaletteOpen] = useState(false);
  useCommandPaletteHotkey(setPaletteOpen);

  // Handy/Tablet: die Seitenleiste ist ein ausklappbares Menü (unter 900 px).
  // Bei jeder Navigation (auch Tippen auf den Eintrag der schon offenen Seite: gleiche
  // Adresse, aber neuer `location.key`) und mit Esc klappt es wieder zu.
  const [menuOpen, setMenuOpen] = useState(false);
  const location = useLocation();
  const mainRef = useRef<HTMLElement>(null);
  useLayoutEffect(() => {
    if (!mainRef.current) return;
    mainRef.current.scrollTop = 0;
    mainRef.current.scrollLeft = 0;
  }, [location.pathname]);
  useEffect(() => setMenuOpen(false), [location.key]);
  useEffect(() => {
    if (!menuOpen) return;
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") setMenuOpen(false); };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [menuOpen]);

  // Schaltvorgänge aus anderen Sitzungen ändern auch die verfügbaren Kernfunktionen.
  useWsSubscription("events", (payload) => {
    const name = (payload as { name?: string }).name;
    if (typeof name === "string" && name.startsWith("extension.")) {
      void refreshExtensionQueries(queryClient);
    }
    // Die Erreichbarkeitsprüfung (`host.status_changed`) meldet, wenn ein Server ausfällt oder wieder da ist:
    // Server-Liste, Server-Seite und Cockpit ziehen sofort nach, ohne auf den 30-Sekunden-Abruf zu warten.
    if (name === "host.status_changed") {
      void queryClient.invalidateQueries({ queryKey: ["hosts"] });
      void queryClient.invalidateQueries({ queryKey: ["overview"] });
    }
  });

  // Erweiterungen, Upload/Download und Export erneuern bei 401 nicht selbst
  // -- das Token wird im sichtbaren Tab kurz vor Ablauf erneuert (lib/tokenRefresh.ts).
  useProactiveTokenRefresh();

  useEffect(() => {
    const shell = findDeck();
    if (!shell) return;
    shell.locale = user?.locale === "en" ? "en" : "de";
    dispatchDeckEvent("locale");
    return () => { delete shell.locale; };
  }, [user?.locale]);

  // Zeitzone des Dashboards für die Zeitplan-Wähler (lib/deckTimezone.ts). GET /me darf
  // jeder Angemeldete, auch ohne `settings.write`; scheitert es, rechnen die Wähler in der
  // Zeit des Geräts.
  useEffect(() => {
    api.get<{ timezone?: string }>("/me")
      .then((me) => setDeckTimezone(me.timezone || null))
      .catch(() => undefined);
  }, []);

  // Eine WS-Verbindung für die gesamte Shell-Lebensdauer (Multiplex-Hub) --
  // einzelne Widgets abonnieren nur noch Kanäle, siehe lib/ws.ts.
  useEffect(() => {
    wsClient.ensureConnected();
    return () => wsClient.disconnect();
  }, []);

  const sections = groupPagesBySection(pages ?? []);
  const productName = branding?.product_name ?? edition.product_name;
  const logoUrl = localImageUrl(branding?.logo_url);
  // Ein leerer Anzeigename ("") ließe Kreis und Namen leer -- deshalb || statt ??.
  const userName = user?.display_name || user?.username || "";
  const isMac = typeof navigator !== "undefined" && /Mac|iPhone|iPad/.test(navigator.platform);

  return (
    <div className="flex h-screen supports-[height:100dvh]:h-dvh bg-[var(--color-background)] text-[var(--color-text)]">
      {menuOpen && (
        <div className="fixed inset-0 z-30 bg-scrim/60 backdrop-blur-sm min-[900px]:hidden" onClick={() => setMenuOpen(false)} aria-hidden="true" data-testid="menu-backdrop" />
      )}
      <aside
        id="hauptmenue"
        className={`fixed inset-y-0 left-0 z-40 flex w-72 max-w-[85vw] flex-none flex-col border-r border-[var(--color-line)] bg-[var(--color-side)] shadow-2xl shadow-scrim/60 transition-transform duration-200 min-[900px]:static min-[900px]:z-auto min-[900px]:w-60 min-[900px]:translate-x-0 min-[900px]:shadow-none ${
          menuOpen ? "translate-x-0" : "-translate-x-full"
        }`}
      >
        <button
          type="button"
          onClick={() => setMenuOpen(false)}
          className="absolute right-3 top-5 rounded-md p-1.5 text-white/60 hover:bg-white/10 hover:text-white min-[900px]:hidden"
          aria-label="Menü schließen"
        >
          <X size={18} />
        </button>
        <Link to="/" className="flex items-center gap-3 pb-4 pl-4 pr-12 pt-5 min-[900px]:pr-4">
          {logoUrl ? (
            <img src={logoUrl} alt="" className="h-9 w-9 rounded-xl object-contain" />
          ) : (
            <span className="accent-gradient grid h-9 w-9 place-items-center rounded-xl text-base font-bold text-on-accent">
              {productName.slice(0, 1).toUpperCase()}
            </span>
          )}
          <span className="min-w-0">
            <span className="block truncate text-[15px] font-semibold leading-tight">{productName}</span>
            <span className="block text-[11px] leading-tight text-white/50">{edition.choose_modules ? "Homelab-Cockpit" : "Docker-Verwaltung"}</span>
          </span>
        </Link>
        {capabilities?.feature_flags.demo_mode && (
          <span className="mx-4 mb-2 inline-block w-fit rounded bg-amber-500/20 px-1.5 py-0.5 text-xs font-medium text-amber-300">
            Demo-Modus
          </span>
        )}
        <nav className="flex flex-1 flex-col gap-5 overflow-y-auto px-3 pb-4" aria-label="Hauptnavigation">
          <div className="flex flex-col gap-0.5">
            {edition.choose_modules && <NavItem to="/" end icon="layout-dashboard" label="Übersicht" />}
            {edition.choose_modules && canReadHosts && <NavItem to="/apps" icon="boxes" label="Apps" />}
            {edition.choose_modules && features.files && <NavItem to="/files" icon="folder-open" label="Dateien" />}
            {edition.choose_modules && features.terminal && canUseTerminal && <NavItem to="/terminal" icon="terminal" label="Terminal" />}
            {canReadNotifications && <NavItem to="/notifications" icon="bell" label="Meldungen" badge={unreadNotifications} />}
            <NavItem to="/actions" icon="shield-check" label="Aktionen" />
          </div>
          {[...sections.entries()].map(([section, sectionPages]) => (
            <div key={section || "_"}>
              {section && <p className="mb-1.5 px-2.5 text-xs font-semibold text-white/40">{section}</p>}
              <div className="flex flex-col gap-0.5">
                {sectionPages.map((page) => (
                  <NavItem key={`${page.ext_id}:${page.id}`} to={`/ext/${page.ext_id}${page.path}`} icon={page.icon ?? "box"} label={page.title} beta={isBeta(page.stage)} />
                ))}
              </div>
            </div>
          ))}
        </nav>
        <div className="border-t border-white/[0.06] p-3">
          <NavItem to="/settings" icon="settings" label="Einstellungen" />
          <div className="mt-2 flex items-center gap-2.5 rounded-lg px-2.5 py-2">
            <span className="grid h-8 w-8 flex-none place-items-center rounded-full bg-white/10 text-xs font-semibold uppercase">
              {userName.slice(0, 2).toUpperCase()}
            </span>
            <span className="min-w-0 flex-1 truncate text-sm">{userName}</span>
            <button
              type="button"
              onClick={() => void logout()}
              className="rounded-md p-1.5 text-white/50 hover:bg-white/10 hover:text-white"
              aria-label="Abmelden"
              title="Abmelden"
            >
              <LogOut size={15} />
            </button>
          </div>
          {appVersion && (
            <Link
              to="/settings/about"
              title={`Über ${edition.product_name}`}
              className="mt-1 flex w-fit items-center gap-1.5 rounded-md px-2.5 py-1 text-[11px] text-white/35 hover:bg-white/5 hover:text-white/70"
            >
              v{appVersion}
              {changelogIsNew && (
                <>
                  {" "}
                  <span data-testid="changelog-neu" className="accent-gradient rounded-full px-1.5 text-[10px] font-semibold text-on-accent">
                    Neu
                  </span>
                </>
              )}
            </Link>
          )}
        </div>
      </aside>

      <div className="flex min-w-0 flex-1 flex-col">
        <header className="app-header flex h-14 flex-none items-center gap-2 border-b border-white/[0.06] px-3 sm:gap-3 sm:px-6">
          <button
            type="button"
            onClick={() => setMenuOpen(true)}
            className="rounded-lg p-2 text-white/70 hover:bg-white/5 hover:text-white min-[900px]:hidden"
            aria-label="Menü öffnen"
            aria-controls="hauptmenue"
            aria-expanded={menuOpen}
          >
            <Menu size={20} />
          </button>
          <button
            type="button"
            onClick={() => setPaletteOpen(true)}
            className="flex min-w-0 flex-none items-center gap-2.5 rounded-lg border border-white/10 bg-white/[0.03] p-2 text-sm text-white/50 hover:border-white/20 hover:text-white/80 min-[481px]:flex-1 min-[481px]:px-3 min-[481px]:py-1.5 sm:max-w-md"
            aria-label="Suchen oder springen"
          >
            <Search size={15} className="flex-none" />
            <span className="hidden flex-1 truncate text-left min-[481px]:block">Suchen oder springen …</span>
            <kbd className="hidden rounded border border-white/15 px-1.5 text-[10px] sm:inline">{isMac ? "⌘" : "Strg"} K</kbd>
          </button>
          <div className="ml-auto flex flex-none items-center gap-2 sm:gap-4">
            <Vard />
            <Clock />
            {canReadNotifications && (
              <NotificationBell unread={unreadNotifications} />
            )}
          </div>
        </header>
        {edition.choose_modules && <DemoBanner />}
        <DesignNotice />
        <LiveLimitNotice />
        <main ref={mainRef} className="app-backdrop min-h-0 flex-1 overflow-auto">
          <Outlet />
        </main>
      </div>
      <CommandPalette open={paletteOpen} onOpenChange={setPaletteOpen} />
      <GlobalDialogs />
    </div>
  );
}
