/** Strg+K oder ⌘K öffnet die Navigation zu Seiten, Servern und Apps; Aktionen bleiben auf ihren Seiten. */
import * as Dialog from "@radix-ui/react-dialog";
import { ArrowRight, BookOpen, ExternalLink, Monitor, Search, Server, SquareTerminal } from "lucide-react";
import { useEffect, useMemo, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";

import { safeHref } from "../lib/apps";
import { useCoreFeatures, usePages } from "../lib/catalog";
import { guideUrl } from "../lib/docs";
import { hasConsole, type ServiceOut, useHosts, useOverview, useTerminalHosts } from "../lib/overview";
import { useVisibleSections } from "../routes/settings/SettingsLayout";
import { editionPathAvailable } from "../lib/editionRoutes";
import { useEdition } from "../state/edition";
import { useAuthStore } from "../state/auth";
import { Icon } from "./Icon";

export interface PaletteItem {
  id: string;
  app?: {
    services: readonly ServiceOut[];
    serviceKey?: string;
    identity?: string;
  };
  group: "Seiten" | "Server" | "Apps";
  title: string;
  subtitle?: string;
  icon: JSX.Element;
  keywords: string;
  run: () => void;
}

/** `permission` wie im Menü (AppShell.tsx): ohne Recht fehlt die Seite auch hier. */
const CORE_PAGES: { path: string; title: string; icon: string; keywords: string; permission?: string | string[] }[] = [
  { path: "/", title: "Übersicht", icon: "layout-dashboard", keywords: "start dashboard home cockpit" },
  { path: "/apps", title: "Apps", icon: "boxes", keywords: "app launcher kacheln links lesezeichen", permission: "hosts.read" },
  { path: "/files", title: "Dateien", icon: "folder-open", keywords: "dateimanager explorer nextcloud sftp" },
  { path: "/terminal", title: "Terminal", icon: "terminal", keywords: "ssh shell konsole", permission: "hosts.execute" },
  { path: "/notifications", title: "Meldungen", icon: "bell", keywords: "benachrichtigungen warnungen alerts", permission: "notifications.read" },
  { path: "/actions", title: "Aktionen & Freigaben", icon: "shield-check", keywords: "gate vorschlaege freigabe approve" },
];

/** Suchwörter je Einstellungsbereich. Titel und nötiges Recht kommen aus SettingsLayout
 * (SECTIONS), damit Palette und Einstellungs-Menü dieselben Bereiche zeigen. */
const SETTINGS_KEYWORDS: Record<string, string> = {
  account: "settings profil passwort 2fa totp konto",
  appearance: "settings branding logo farben design anmeldeseite",
  users: "settings nutzer rollen benutzerverwaltung accounts",
  hosts: "settings server hinzufügen zugang zugänge ssh schlüssel rechner hosts raspberry nas verbindung prüfen",
  vault: "settings tresor passwörter passwort schlüssel token zugangsdaten secrets ablauf",
  automation: "settings autonomie freigabe sperrliste wartung",
  extensions: "settings module extensions plugins",
  audit: "settings audit log verlauf",
  system: "settings sicherung datensicherung wiederherstellen zeitzone aufbewahrung",
  about: "settings version changelog änderungsprotokoll neuigkeiten release über nodvard deck",
};

/** Alle Suchbegriffe müssen vorkommen (Reihenfolge egal) -- "prox kno" findet "Proxmox-Knoten". */
export function matches(item: Pick<PaletteItem, "title" | "subtitle" | "keywords">, query: string): boolean {
  const haystack = `${item.title} ${item.subtitle ?? ""} ${item.keywords}`.toLowerCase();
  return query
    .toLowerCase()
    .split(/\s+/)
    .filter(Boolean)
    .every((token) => haystack.includes(token));
}

function usePaletteItems(open: boolean): PaletteItem[] {
  const edition = useEdition();
  const sections = useVisibleSections();
  const navigate = useNavigate();
  const { data: pages } = usePages();
  const features = useCoreFeatures();
  const hasPermission = useAuthStore((s) => s.hasPermission);
  // `user` abonnieren, damit die Liste nach dem Laden der Rechte neu gebaut wird.
  const user = useAuthStore((s) => s.user);
  const canReadHosts = useAuthStore((s) => s.hasPermission("hosts.read"));
  const canExecute = useAuthStore((s) => s.hasPermission("hosts.execute"));
  const { data: hosts } = useHosts(open && canReadHosts);
  const services = useOverview(open && canReadHosts && edition.choose_modules).data?.services;
  const canUseTerminal = canExecute && features.terminal;
  const { data: terminalHosts } = useTerminalHosts(open && canUseTerminal && edition.choose_modules);

  return useMemo(() => {
    const items: PaletteItem[] = [];
    const allowed = (permission?: string | string[]) =>
      !permission || (Array.isArray(permission) ? permission : [permission]).some((p) => hasPermission(p));
    const settingsPages = sections.map((section) => ({
      path: `/settings/${section.path}`, title: `Einstellungen: ${section.label}`, icon: "settings",
      keywords: SETTINGS_KEYWORDS[section.path] ?? "settings", permission: section.permission,
    }));
    for (const page of [...CORE_PAGES, ...settingsPages]) {
      if (!allowed(page.permission) || !editionPathAvailable(page.path, edition.choose_modules)
        || !edition.choose_modules && ["/", "/terminal"].includes(page.path)
        || page.path === "/terminal" && !features.terminal
        || page.path === "/files" && !features.files) continue;
      items.push({
        id: `page:${page.path}`, group: "Seiten", title: page.title, keywords: page.keywords,
        icon: <Icon name={page.icon} />, run: () => navigate(page.path),
      });
    }
    // Keine Seite des Dashboards: die Anleitung öffnet in einem neuen Tab (Suchwörter: hilfe, anleitung, doku).
    items.push({
      id: "guide", group: "Seiten", title: "Anleitung", subtitle: "öffnet in neuem Tab",
      keywords: "hilfe anleitung doku dokumentation handbuch erste schritte einrichtung",
      icon: <BookOpen size={16} strokeWidth={1.8} />, run: () => window.open(guideUrl(), "_blank", "noopener,noreferrer"),
    });
    for (const page of pages ?? []) {
      items.push({
        id: `ext:${page.ext_id}:${page.id}`, group: "Seiten", title: page.title, subtitle: page.nav_section ?? undefined,
        keywords: `${page.ext_id} ${page.path}`, icon: <Icon name={page.icon} />,
        run: () => navigate(`/ext/${page.ext_id}${page.path}`),
      });
    }
    const terminalIds = new Set(terminalHosts ?? []);
    for (const host of hosts ?? []) {
      items.push({
        id: `host:${host.id}`, group: "Server", title: host.display_name, subtitle: host.address,
        keywords: `${host.name} ${host.kind ?? ""} server seite einstellungen werkzeuge`, icon: <Server size={16} strokeWidth={1.8} />,
        run: () => navigate(edition.choose_modules ? `/hosts/${host.id}` : `/settings/hosts/${host.id}`),
      });
      if (edition.choose_modules && hasConsole(host)) {
        items.push({
          id: `console:${host.id}`, group: "Server", title: `${host.display_name}: Konsole`, subtitle: host.address,
          keywords: `${host.name} ${host.kind ?? ""} bildschirm vnc`, icon: <Monitor size={16} strokeWidth={1.8} />,
          run: () => navigate(`/console/${host.id}`),
        });
      }
      if (edition.choose_modules && canUseTerminal && terminalIds.has(host.id)) {
        items.push({
          id: `terminal:${host.id}`, group: "Server", title: `${host.display_name}: Terminal`, subtitle: host.address,
          keywords: `${host.name} ssh shell`, icon: <SquareTerminal size={16} strokeWidth={1.8} />,
          run: () => navigate(`/terminal?host=${encodeURIComponent(host.id)}`),
        });
      }
    }
    if (!services) return items;
    const serviceCounts = new Map<string, number>();
    const identityCounts = new Map<string, number>();
    const apps = services.flatMap((service) => {
      const serviceKey = service.catalog_key ? `catalog:${service.catalog_key}` : JSON.stringify([service.host_id, service.id]);
      // Auch Dienste ohne Link können dieselbe Kennung belegen.
      serviceCounts.set(serviceKey, (serviceCounts.get(serviceKey) ?? 0) + 1);
      const url = safeHref(service.url);
      if (!url) return [];
      const identity = JSON.stringify([serviceKey, service.name, url]);
      identityCounts.set(identity, (identityCounts.get(identity) ?? 0) + 1);
      return [{ service, url, serviceKey, identity }];
    });
    const appOccurrences = new Map<string, number>();
    for (const { service, url, serviceKey, identity } of apps) {
      const uniqueServiceKey = serviceCounts.get(serviceKey) === 1 ? serviceKey : undefined;
      const uniqueIdentity = identityCounts.get(identity) === 1 ? identity : undefined;
      const appKey = uniqueServiceKey ?? identity;
      const occurrence = (appOccurrences.get(appKey) ?? 0) + 1;
      appOccurrences.set(appKey, occurrence);
      items.push({
        id: `app:${appKey}:${occurrence}`, app: { services, serviceKey: uniqueServiceKey, identity: uniqueIdentity },
        group: "Apps", title: service.name, subtitle: service.host ?? undefined,
        keywords: `${service.image ?? ""} app oeffnen`, icon: <ExternalLink size={16} strokeWidth={1.8} />,
        run: () => window.open(url, "_blank", "noopener,noreferrer"),
      });
    }
    return items;
  }, [pages, hosts, services, terminalHosts, features.terminal, features.files, canUseTerminal, navigate, hasPermission, user, edition, sections]);
}

export function CommandPalette({ open, onOpenChange }: { open: boolean; onOpenChange: (open: boolean) => void }) {
  const [query, setQuery] = useState("");
  const [active, setActive] = useState<Pick<PaletteItem, "id" | "app" | "subtitle"> | null>();
  const items = usePaletteItems(open);
  const listRef = useRef<HTMLDivElement>(null);

  const results = useMemo(() => {
    const search = query.trim().toLowerCase();
    const limit = 40;
    if (!search) return items.filter((item) => item.group === "Seiten").slice(0, limit);

    const exact: PaletteItem[] = [];
    const partial: PaletteItem[] = [];
    for (const item of items) {
      if (item.title.trim().toLowerCase() === search) exact.push(item);
      else if (matches(item, search)) partial.push(item);
    }
    const visibleExact = exact.slice(0, limit);
    const visiblePartial = partial.slice(0, limit - visibleExact.length);
    return [visibleExact, visiblePartial].flatMap((visible) => {
      const groups = new Set(visible.map((item) => item.group));
      return [...groups].flatMap((group) => visible.filter((item) => item.group === group));
    });
  }, [items, query]);

  const previousApp = active?.app;
  let activeIndex = results.findIndex((item) => {
    // Die laufende Nummer unterscheidet App-Treffer nur im selben Datenstand.
    if (!previousApp || previousApp.services === item.app?.services) return item.id === active?.id;
    if (!item.app) return false;
    return (previousApp.serviceKey !== undefined && previousApp.serviceKey === item.app.serviceKey)
      || (previousApp.identity !== undefined && previousApp.identity === item.app.identity
        && active?.subtitle === item.subtitle);
  });
  if (activeIndex === -1 && active !== null && !previousApp) activeIndex = 0;
  const activeItem = results[activeIndex];
  const selectedId = activeItem?.id;

  useEffect(() => {
    if (!open) {
      setQuery("");
      setActive(undefined);
    } else if (active?.id !== selectedId || active?.app?.services !== activeItem?.app?.services) {
      // Nach einer mehrdeutigen Zuordnung muss der Nutzer neu auswählen.
      setActive(activeItem ?? (active?.app ? null : undefined));
    }
  }, [open, active, activeItem, selectedId]);
  useEffect(() => {
    listRef.current?.querySelector(`[data-index="${activeIndex}"]`)?.scrollIntoView?.({ block: "nearest" });
  }, [activeIndex, selectedId]);

  function choose(item: PaletteItem | undefined) {
    if (!item) return;
    onOpenChange(false);
    item.run();
  }

  function onKeyDown(event: React.KeyboardEvent) {
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      const focused = event.target instanceof HTMLButtonElement && listRef.current?.contains(event.target)
        ? event.target : undefined;
      const index = focused ? Number(focused.dataset.index) : activeIndex;
      const step = event.key === "ArrowDown" ? 1 : -1;
      const next = Math.max(0, Math.min(index + step, results.length - 1));
      setActive(results[next]);
      if (focused) listRef.current?.querySelector<HTMLButtonElement>(`[data-index="${next}"]`)?.focus();
    } else if (event.key === "Enter" && !(event.target instanceof HTMLButtonElement)) {
      event.preventDefault();
      choose(activeItem);
    }
  }

  let lastGroup: string | null = null;
  return (
    <Dialog.Root open={open} onOpenChange={onOpenChange}>
      <Dialog.Portal>
        <Dialog.Overlay className="fixed inset-0 z-40 bg-scrim/60 backdrop-blur-sm" />
        <Dialog.Content
          className="panel fixed left-1/2 top-[12vh] z-50 w-full max-w-[min(100vw-2rem,36rem)] -translate-x-1/2 overflow-hidden p-0"
          aria-describedby={undefined}
          onKeyDown={onKeyDown}
        >
          <Dialog.Title className="sr-only">Suchen und springen</Dialog.Title>
          <div className="flex items-center gap-3 border-b border-white/10 px-4 py-3">
            <Search size={18} className="opacity-60" />
            <input
              autoFocus
              value={query}
              onChange={(e) => {
                setQuery(e.target.value);
                setActive(undefined);
              }}
              placeholder="Seite, Server oder App suchen …"
              aria-label="Suchen"
              className="w-full bg-transparent text-sm outline-none placeholder:opacity-50"
            />
            <kbd className="rounded border border-white/15 px-1.5 py-0.5 text-[10px] opacity-60">Esc</kbd>
          </div>
          <div ref={listRef} className="max-h-[55vh] overflow-y-auto p-2" role="listbox" aria-label="Treffer">
            {results.length === 0 && <p className="px-3 py-6 text-center text-sm opacity-60">Nichts gefunden.</p>}
            {results.map((item, index) => {
              const header = item.group !== lastGroup ? item.group : null;
              lastGroup = item.group;
              return (
                <div key={item.id}>
                  {header && <p className="px-3 pb-1 pt-2 text-xs font-semibold opacity-50">{header}</p>}
                  <button
                    type="button"
                    role="option"
                    aria-selected={index === activeIndex}
                    data-index={index}
                    onFocus={() => setActive(item)}
                    onMouseEnter={() => setActive(item)}
                    onClick={() => choose(item)}
                    className={`flex w-full items-center gap-3 rounded-lg px-3 py-2 text-left text-sm ${index === activeIndex ? "nav-active" : "hover:bg-white/5"}`}
                  >
                    <span className="opacity-80">{item.icon}</span>
                    <span className="min-w-0 flex-1 break-words">{item.title}</span>
                    {item.subtitle && <span className="break-words text-xs opacity-50">{item.subtitle}</span>}
                    {index === activeIndex && <ArrowRight size={14} className="opacity-60" />}
                  </button>
                </div>
              );
            })}
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}

/** Strg+K / ⌘K öffnet die Palette von überall. */
export function useCommandPaletteHotkey(setOpen: (open: boolean) => void) {
  useEffect(() => {
    function onKey(event: KeyboardEvent) {
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k") {
        event.preventDefault();
        setOpen(true);
      }
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [setOpen]);
}
