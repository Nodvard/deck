import { CARD_BODY, CARD_CELL, CARD_CELL_PLAIN, CARD_HEAD, CARD_ROW, CARD_TABLE } from "../../components/cardTable";
/**
 * Protokoll: alle sicherheitsrelevanten Vorgänge (Anmeldungen, Freigaben,
 * ausgeführte Befehle, Einstellungs-Änderungen) mit Filter und Export.
 */
import { ChevronDown, ChevronRight, Download, Search } from "lucide-react";
import { Fragment, useEffect, useId, useMemo, useState } from "react";

import { api, apiErrorFromResponse, apiFetchResponse } from "../../lib/api";
import { saveFile } from "../../lib/download";
import { useExtensionLabel } from "../../lib/extensionNames";
import { useAuthStore } from "../../state/auth";
import { Badge, Button, NoticeLine, PageHeader, Toggle, errorText, inputClass, type Notice } from "./ui";
import { productText, useEdition } from "../../state/edition";

interface AuditEntry {
  id: string;
  ts: string;
  actor_type: string;
  actor_id: string;
  action: string;
  target_type: string | null;
  target_id: string | null;
  outcome: string;
  reason: string | null;
  detail: Record<string, unknown>;
  /** Ausgabe wurde weggelassen, weil dem Nutzer die Server-Rechte fehlen. */
  output_hidden?: boolean;
  ip: string | null;
  user_agent: string | null;
}

const PAGE = 100;

/** Laufen im Hintergrund dauernd mit (z. B. jeder Proxmox-Abruf) und verdecken sonst alles andere. */
const AUTOMATIC_ACTIONS = ["secret.used"];

const ACTION_LABELS: Record<string, string> = {
  "login.succeeded": "Anmeldung",
  "login.failed": "Anmeldung fehlgeschlagen",
  "logout.succeeded": "Abmeldung",
  "login.locked": "Anmeldung gesperrt oder gebremst",
  "mfa.failed": "Zwei-Faktor-Code falsch",
  "mfa.recovery_used": "Wiederherstellungs-Code benutzt",
  "auth.password_change": "Passwort geändert",
  "branding.custom_css.saved": "Eigenes CSS gespeichert",
  "auth.recovery_codes_generated": "Wiederherstellungs-Codes erzeugt",
  "auth.2fa_disabled": "Zwei-Faktor abgeschaltet",
  "auth.refresh_reused": "Alte Anmeldung erneut benutzt, Sitzung beendet",
  "auth.password_check_failed": "Passwortabfrage fehlgeschlagen",
  "auth.password_check_locked": "Sicherheitsabfragen vorübergehend gesperrt",
  "auth.totp_confirm_failed": "Zwei-Faktor-Einrichtung: falscher Code",
  "auth.totp_check_failed": "Bestätigung: falscher Code (App oder Wiederherstellungs-Code)",
  "auth.password_reset_cli": "Passwort per Notfall-Befehl zurückgesetzt",
  "auth.2fa_disabled_cli": "Zwei-Faktor per Notfall-Befehl abgeschaltet",
  "user.created": "Benutzer angelegt",
  "user.updated": "Benutzer geändert",
  "user.deleted": "Benutzer gelöscht",
  "user.2fa_reset": "Zwei-Faktor zurückgesetzt",
  "setup.completed": "Einrichtung abgeschlossen",
  "setup.failed": "Einrichtungscode falsch",
  "action.approved": "Aktion freigegeben",
  "action.denied": "Aktion abgelehnt",
  "action.dismissed": "Aktion verworfen",
  "action.executed": "Aktion ausgeführt",
  "action.expired": "Aktion abgelaufen",
  "action.proposed": "Aktion vorgeschlagen",
  "scripts.standing_approval.granted": "Dauerfreigabe erteilt",
  "scripts.standing_approval.revoked": "Dauerfreigabe zurückgezogen",
  "scripts.standing_approval.expired": "Dauerfreigabe erloschen",
  "backups.restore_copy": "Gast aus Sicherung als Kopie wiederhergestellt",
  "service_matrix.image_update": "Container-Image aktualisiert",
  "ext_system.temp_limit_changed": "Temperaturgrenze eines Servers geändert",
  "ext_system.service_watch_changed": "Dienstauswahl für die Überwachung geändert",
  "ext_system.alarm_rules_changed": "Alarmregeln geändert",
  "hello.started": "Hello World gestartet",
  "exec.denied": "Befehl gesperrt",
  "console.open": "Konsole geöffnet",
  "terminal.open": "Terminal geöffnet",
  "terminal.close": "Terminal geschlossen",
  "files.access": "Zugriff auf Dateien eines Servers",
  "files.download": "Datei heruntergeladen",
  "files.upload": "Datei hochgeladen",
  "files.mkdir": "Ordner angelegt",
  "files.rename": "Datei umbenannt",
  "files.remove": "Datei gelöscht",
  "files.search": "Server nach Dateien durchsucht",
  "files.transfer_start": "Kopieren gestartet",
  "files.transfer": "Datei kopiert",
  "secret.used": "Zugangsdaten verwendet",
  "secret.created": "Eintrag im Tresor angelegt",
  "secret.replaced": "Wert im Tresor ersetzt",
  "secret.updated": "Eintrag im Tresor geändert",
  "secret.deleted": "Eintrag im Tresor gelöscht",
  "system.settings.changed": "Systemeinstellung geändert",
  "system.backup.created": "Sicherung erstellt",
  "system.backup.failed": "Sicherung fehlgeschlagen",
  "system.backup.config_changed": "Sicherungs-Einstellungen geändert",
  "system.backup.key_set": "Sicherungspasswort festgelegt",
  "system.backup.download_prepared": "Sicherung zum Herunterladen erstellt",
  "system.backup.downloaded": "Sicherung heruntergeladen",
  "system.backup.verified": "Sicherung geprüft",
  "system.backup.deleted": "Sicherung gelöscht",
  "job.run.started": "Job-Lauf gestartet",
  "job.run.cancelled": "Job-Lauf abgebrochen",
  "system.restore.uploaded": "Sicherung zum Wiederherstellen hochgeladen",
  "system.restore.upload_failed": "Hochladen zum Wiederherstellen fehlgeschlagen",
  "system.restore.inspected": "Sicherung vor dem Wiederherstellen geprüft",
  "system.restore.inspect_failed": "Prüfung vor dem Wiederherstellen fehlgeschlagen",
  "system.restore.scheduled": "Wiederherstellung vorgemerkt",
  "system.restore.schedule_failed": "Wiederherstellung konnte nicht vorgemerkt werden",
  "system.restore.cancelled": "Wiederherstellung abgebrochen",
  "system.restore.applied": "Wiederherstellung durchgeführt",
  "system.restore.failed": "Wiederherstellung fehlgeschlagen",
  "system.restore.replaced_deleted": "Alten Stand nach der Wiederherstellung gelöscht",
  "system.restart.requested": "Neustart von Nodvard Deck angefordert",
  "system.update.requested": "Update angefordert",
  "system.update.request_refused": "Update-Anforderung abgelehnt",
  "system.update.request_unclear": "Update angefordert, Ausgang unklar",
  "system.update.rollback_requested": "Rückweg auf die vorige Version angefordert",
  "system.update.rollback_refused": "Rückweg abgelehnt",
  "system.update.applied": "Update eingespielt",
  "system.update.reverted": "Zurück auf die vorige Version",
  "system.update.rolled_back": "Update zurückgenommen",
  "system.update.refused": "Update vom Update-Helfer abgelehnt",
  "system.update.aborted": "Update abgebrochen",
  "system.update.failed_manual": "Update: bitte von Hand nachsehen",
  "system.update.external_change": "Update abgebrochen: Container von außen geändert",
  "system.update.failed": "Update fehlgeschlagen",
  "system.pelican.configured": "Pelican-Updates eingerichtet",
  "system.pelican.config_refused": "Einrichtung der Pelican-Updates abgelehnt",
  "system.demo.seeded": "Beispieldaten angelegt",
  "system.demo.removed": "Beispieldaten entfernt",
  "extension.settings": "Erweiterung eingerichtet",
  "extension.test": "Erweiterung getestet",
  "extension.secret_set": "Zugangsdaten hinterlegt",
  "extension.secret_removed": "Zugangsdaten gelöscht",
  "extension.enabled": "Erweiterung eingeschaltet",
  "extension.disabled": "Erweiterung ausgeschaltet",
  "extension.auto_enabled": "Erweiterung automatisch eingeschaltet",
  "extension.adopted": "Erweiterung übernimmt Einstellungen eines anderen Moduls",
  "extension.permissions_updated": "Neue Rechte eines mitgelieferten Moduls mit dem Update übernommen",
  "extension.takeover_allowed": "Erweiterung darf Daten einer entfernten übernehmen",
  "proxmox.connect_with_password": "Proxmox mit Passwort verbinden",
  "backups.connection_received": "Proxmox-Backups: Zugang übernommen",
  "proxmox.guest_ops": "Proxmox: Gast für eine andere Erweiterung geändert",
  "proxmox.certificate_confirmed": "Proxmox: Fingerabdruck des Zertifikats bestätigt",
  "backups.certificate_confirmed": "Proxmox-Backups: Fingerabdruck des Zertifikats bestätigt",
  "host.created": "Server angelegt",
  "host.updated": "Server geändert",
  "host.deleted": "Server gelöscht",
  "host.credential_added": "SSH-Zugang hinterlegt",
  "host.credential_deleted": "SSH-Zugang gelöscht",
  "host.credential_made_default": "Standard-Zugang umgestellt",
  "host.key_generated": "SSH-Schlüssel erzeugt",
  "host.known_key_pinned": "Server-Schlüssel bestätigt",
  "host.known_key_forgotten": "Server-Schlüssel vergessen",
  "host.connection_checked": "Verbindung geprüft",
  "host.ssh_retry_reset": "Anmeldepause aufgehoben",
  "host.setup_with_password": "Server mit Passwort einrichten",
  "host.helpers_updated": "Server-Hilfsskripte aktualisieren",
  "host.group_changed": "Gruppe geändert",
  "shield.finding_ignored": "Fund ignoriert",
  "shield.folder_excluded": "Ordner von den Scans ausgenommen",
  "shield.pentest_folders_excluded": "Werkzeug-Ordner des Pentest-Systems von den Scans ausgenommen",
  "shield.pentest_folders_restored": "Werkzeug-Ordner des Pentest-Systems wieder in die Scans aufgenommen",
  "shield.realtime_binding_reset": "Bindung des Echtzeit-Wächters gelöst",
  "shield.folder_findings_reopened": "Funde eines ausgenommenen Ordners wieder beachtet",
  "shield.finding_reopened": "Fund wieder beachtet",
  "shield.malware_found": "Schadsoftware gefunden",
  "shield.quarantine": "Datei in Quarantäne verschoben",
  "shield.ssh_hardening": "SSH-Härtung geändert",
  "shield.fail2ban_config": "Fail2ban-Einstellungen geändert",
  "shield.guard_bruteforce": "Angriff auf SSH erkannt",
  "shield.guard_new_login_ip": "Anmeldung von neuer Adresse bemerkt",
  "shield.guard_new_port": "Neuer offener Port bemerkt",
  "shield.guard_file_changed": "Wichtige Datei geändert",
  "shield.guard_fail2ban_down": "Fail2ban läuft nicht",
  "shield.guard_acknowledged": "Sicherheitsereignis bestätigt",
  "shield.updates_all": "Alle Updates eingespielt",
  "shield.updates_security": "Sicherheitsupdates eingespielt",
  "shield.updates_cleanup": "Aufräumen nach Updates ausgeführt",
  "shield.updates_reboot": "Server neu gestartet",
  "shield.updates_proposed_all": "Updates für alle Server vorgeschlagen",
  "shield.guest_update": "Proxmox-Gast mit Snapshot aktualisiert",
  "shield.guest_rollback": "Proxmox-Gast auf den Snapshot vor dem Update zurückgesetzt",
  "shield.guest_discard": "Snapshot vor einem fehlgeschlagenen Gast-Update verworfen",
  "shield.incident": "Vorfall erfasst und von Nodvard KI bewertet",
  "shield.incident_status": "Status eines Vorfalls geändert",
  "shield.proposal_rejected": "Vorschlag von Nodvard KI abgelehnt",
  "shield.watch_path_added": "Ordner zum Echtzeit-Wächter hinzugefügt",
  "inventory.hardware_scan": "Inventar: Teile vom Server ausgelesen",
  "service_matrix.tile_url": "Docker: eigene Kachel-Adresse gespeichert",
  "docker.stack_adopt": "Docker: Stack übernommen",
  "docker.stack_release": "Docker: Übernahme eines Stacks aufgehoben",
  "docker.stack_root": "Docker: Ordner für neue Stacks geändert",
  "docker.stack_git_source": "Docker: Git-Quelle für einen Stack eingetragen",
  "docker.stack_git_source_removed": "Docker: Git-Quelle eines Stacks entfernt",
  "docker.stack_git_fetch": "Docker: Stand eines Stacks aus Git geholt",
  "gameserver.bot_create": "Bot angelegt",
  "gameserver.bot_start": "Bot gestartet",
  "gameserver.bot_stop": "Bot gestoppt",
  "gameserver.bot_restart": "Bot neu gestartet",
  "gameserver.bot_apply": "Bot-Einstellungen angewendet",
  "gameserver.bot_delete": "Bot gelöscht",
  "gameserver.bot_file_create": "Bot: Datei oder Ordner angelegt",
  "gameserver.bot_file_change": "Bot: Datei geändert",
  "gameserver.bot_file_rename": "Bot: Datei oder Ordner umbenannt",
  "gameserver.bot_file_delete": "Bot: Datei oder Ordner gelöscht",
  "app.created": "App angelegt",
  "app.updated": "App geändert",
  "app.deleted": "App gelöscht",
  "app.reordered": "Apps umsortiert",
  "notifications.deleted": "Meldung gelöscht",
};

/** Ältere Protokolleinträge behalten ihre Vorsilbe und bekommen die aktuelle Beschriftung. */
const LEGACY_ACTION_PREFIXES: Record<string, string> = { "nexus_soc.": "shield." };

/** Die deutsche Beschriftung eines Vorgangs; `undefined`, wenn es keine gibt (dann zeigt die Tabelle den Namen roh).
 * Der Test `backend/tests/test_audit_labels.py` sorgt dafür, dass jeder Vorgang, den der Code auslöst, eine hat. */
export function auditActionLabel(action: string): string | undefined {
  const direct = ACTION_LABELS[action];
  if (direct) return productText(direct);
  for (const [legacy, current] of Object.entries(LEGACY_ACTION_PREFIXES)) {
    if (action.startsWith(legacy)) {
      const mapped = ACTION_LABELS[current + action.slice(legacy.length)];
      return mapped ? productText(mapped) : undefined;
    }
  }
  return undefined;
}

const OUTCOME_TONE: Record<string, "good" | "bad" | "warn" | "neutral"> = {
  success: "good", succeeded: "good", failure: "bad", failed: "bad", denied: "bad", error: "bad",
};

const OUTCOME_LABELS: Record<string, string> = { success: "Erfolgreich", failure: "Fehlgeschlagen", denied: "Abgelehnt", proposed: "Vorgeschlagen" };

/** Was ein Eintrag betrifft, in Worten (die API nennt die Art englisch: `user`, `host` ...). */
const TARGET_LABELS: Record<string, string> = {
  user: "Benutzer", host: "Server", host_group: "Servergruppe", action: "Aktion", extension: "Erweiterung", backup: "Sicherung",
  file_source: "Dateiquelle", script: "Skript", job_run: "Job-Lauf",
  restore: "Wiederherstellung", system: "System", setting: "Einstellung", secret: "Zugangsdaten", container: "Container", app: "App",
  notification: "Meldung", stack: "Stack",
};

const UUID_START = /^[0-9a-f]{8}-[0-9a-f]{4}-/i;

/** Ein Ziel für die Tabelle: „Benutzer · nico“, „Server · Bastel-Pi“. Eine bloße Nummer sagt niemandem etwas, sie steht
 * nur in den Einzelheiten. */
export function targetText(
  e: Pick<AuditEntry, "target_type" | "target_id"> & Partial<Pick<AuditEntry, "action" | "detail">>,
  names: { users: Record<string, string>; hosts: Record<string, string>; extension: (id: string) => string },
): string {
  if (!e.target_type) return "–";
  const kind = TARGET_LABELS[e.target_type] ?? e.target_type;
  if (!e.target_id) return kind;
  // Ein gelöschtes Konto steht nicht mehr in der Benutzerliste; sein Name steht im Eintrag selbst
  // (`user.created`, `user.updated`, `user.deleted`).
  const recorded = e.action?.startsWith("user.") && typeof e.detail?.username === "string" ? e.detail.username : undefined;
  // Eine gelöschte Meldung gibt es nicht mehr; ihr Titel steht im Eintrag selbst (`notifications.deleted`).
  const title = e.target_type === "notification" && typeof e.detail?.title === "string" ? e.detail.title : undefined;
  const name =
    e.target_type === "user" ? names.users[e.target_id] ?? recorded
    : e.target_type === "host" ? names.hosts[e.target_id]
    : e.target_type === "extension" ? names.extension(e.target_id)
    : e.target_type === "notification" ? title
    : undefined;
  if (name) return `${kind} · ${name}`;
  return UUID_START.test(e.target_id) ? kind : `${kind} · ${e.target_id}`;
}

const ACTOR_LABELS: Record<string, string> = { user: "Benutzer", system: "System", extension: "Erweiterung", ai: "KI", token: "API-Token", anonymous: "Nicht angemeldet" };

const SYSTEM_ACTOR_LABELS: Record<string, string> = {
  "demo-mode": "Demo-Modus",
  backup: "Sicherung",
  updater: "Update-Helfer",
  "update-helper": "Update-Helfer",
  gate: "Freigabe",
  scheduler: "Zeitplan",
  reachability: "Erreichbarkeit",
  metrics: "Messwerte",
  restore: "Wiederherstellung",
  telemetry: "Nutzungsdaten",
};

function validCalendarDate(year: number, month: number, day: number): string | null {
  if (year < 1970 || year > 9999 || month < 1 || month > 12 || day < 1 || day > 31) return null;
  const check = new Date(Date.UTC(year, month - 1, day));
  if (check.getUTCFullYear() !== year || check.getUTCMonth() !== month - 1 || check.getUTCDate() !== day) return null;
  return `${String(year).padStart(4, "0")}-${String(month).padStart(2, "0")}-${String(day).padStart(2, "0")}`;
}

/** Parst eine Datumseingabe im Format der Sprache (de: TT.MM.JJJJ, en: MM/DD/YYYY) oder ISO (JJJJ-MM-TT). */
export function parseLocaleDate(raw: string, locale = "de"): string | null {
  const trimmed = raw.trim();
  if (!trimmed) return "";
  const iso = /^(\d{4})-(\d{2})-(\d{2})$/.exec(trimmed);
  if (iso) return validCalendarDate(Number(iso[1]), Number(iso[2]), Number(iso[3]));
  if (locale.toLowerCase().startsWith("en")) {
    const us = /^(\d{1,2})\/(\d{1,2})\/(\d{4})$/.exec(trimmed);
    return us ? validCalendarDate(Number(us[3]), Number(us[1]), Number(us[2])) : null;
  }
  const de = /^(\d{1,2})\.(\d{1,2})\.(\d{4})$/.exec(trimmed);
  return de ? validCalendarDate(Number(de[3]), Number(de[2]), Number(de[1])) : null;
}

export function AuditSettings(): JSX.Element {
  const edition = useEdition();
  const hasPermission = useAuthStore((s) => s.hasPermission);
  const locale = useAuthStore((s) => s.user?.locale ?? "de");
  const dateFormat = locale.toLowerCase().startsWith("en") ? "MM/DD/YYYY" : "TT.MM.JJJJ";
  const dateErrorId = useId();
  const [entries, setEntries] = useState<AuditEntry[]>([]);
  const [done, setDone] = useState(false);
  const [loading, setLoading] = useState(true);
  const [notice, setNotice] = useState<Notice>(null);
  const [outcome, setOutcome] = useState("");
  const [actorType, setActorType] = useState("");
  const [sinceText, setSinceText] = useState("");
  const parsedSince = parseLocaleDate(sinceText, locale);
  const since = parsedSince ?? "";
  const sinceInvalid = sinceText.trim() !== "" && parsedSince === null;
  const [search, setSearch] = useState("");
  const [hideAutomatic, setHideAutomatic] = useState(true);
  const [open, setOpen] = useState<string | null>(null);
  const [userNames, setUserNames] = useState<Record<string, string>>({});
  const [hostNames, setHostNames] = useState<Record<string, string>>({});
  const extensionLabel = useExtensionLabel(entries.some((e) => e.target_type === "extension" || e.actor_type === "extension"));

  function query(offset: number): string {
    const params = new URLSearchParams({ limit: String(PAGE), offset: String(offset) });
    if (outcome) params.set("outcome", outcome);
    if (actorType) params.set("actor_type", actorType);
    if (since) params.set("since", new Date(since).toISOString());
    if (hideAutomatic) for (const a of AUTOMATIC_ACTIONS) params.append("exclude_action", a);
    return params.toString();
  }

  async function load(offset: number) {
    setLoading(true);
    setNotice(null);
    try {
      const page = await api.get<AuditEntry[]>(`/audit?${query(offset)}`);
      setEntries((prev) => (offset === 0 ? page : [...prev, ...page]));
      setDone(page.length < PAGE);
    } catch (err) {
      setNotice({ kind: "error", text: errorText(err) });
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => { void load(0); }, [outcome, actorType, since, hideAutomatic]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    // Namen statt Nummern: wer wen oder was betrifft. Fehlt das Recht oder klappt die Abfrage nicht, bleibt es bei der Nummer.
    if (hasPermission("users.read")) {
      api.get<{ id: string; username: string }[]>("/users")
        .then((users) => setUserNames(Object.fromEntries(users.map((u) => [u.id, u.username]))))
        .catch(() => {});
    }
    if (hasPermission("hosts.read")) {
      api.get<{ id: string; display_name?: string; name: string }[]>("/hosts")
        .then((hosts) => setHostNames(Object.fromEntries(hosts.map((h) => [h.id, h.display_name || h.name]))))
        .catch(() => {});
    }
  }, [hasPermission]);

  const visible = useMemo(() => {
    const needle = search.trim().toLowerCase();
    if (!needle) return entries;
    return entries.filter((e) =>
      [e.action, auditActionLabel(e.action), e.actor_id, userNames[e.actor_id], e.target_type, e.target_id, e.target_id ? userNames[e.target_id] ?? hostNames[e.target_id] : null, e.reason, e.ip, JSON.stringify(e.detail)]
        .some((v) => v?.toLowerCase().includes(needle)),
    );
  }, [entries, search, userNames, hostNames]);

  async function exportFile() {
    const params = new URLSearchParams(query(0));
    params.delete("limit");
    params.delete("offset");
    try {
      // Wie `api.get`: bei 401 einmal still erneuern und wiederholen, Fehlertext aus der Antwort.
      const res = await apiFetchResponse(`/audit/export?${params}`);
      if (!res.ok) throw await apiErrorFromResponse(res);
      await saveFile(await res.blob(), `protokoll-${new Date().toISOString().slice(0, 10)}.ndjson`);
    } catch (err) {
      setNotice({ kind: "error", text: `Export fehlgeschlagen: ${errorText(err)}` });
    }
  }

  function actorName(e: AuditEntry): string {
    if (e.actor_type === "user") return userNames[e.actor_id] ?? e.actor_id;
    const who = e.actor_type === "extension" && e.actor_id
      ? extensionLabel(e.actor_id)
      : e.actor_type === "system" && e.actor_id
        ? (SYSTEM_ACTOR_LABELS[e.actor_id] ?? e.actor_id)
        : e.actor_id;
    return `${ACTOR_LABELS[e.actor_type] ?? e.actor_type}${who && who !== e.actor_type ? ` · ${who}` : ""}`;
  }

  return (
    <div>
      <PageHeader
        title="Protokoll"
        description="Jede Anmeldung, Freigabe und Änderung wird hier festgehalten und kann nicht bearbeitet werden."
        actions={<Button onClick={() => void exportFile()}><Download size={14} /> Exportieren</Button>}
      />
      <NoticeLine notice={notice} />

      <div className="mb-4 grid items-start gap-2 sm:grid-cols-2 lg:grid-cols-4">
        <span className="relative block">
          <Search size={14} className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-white/35" />
          <input aria-label="Suchen" placeholder="Suchen …" value={search} onChange={(e) => setSearch(e.target.value)} className={`${inputClass} pl-9`} />
        </span>
        <select aria-label="Ergebnis" value={outcome} onChange={(e) => setOutcome(e.target.value)} className={inputClass}>
          <option value="">Alle Ergebnisse</option>
          <option value="success">Erfolgreich</option>
          <option value="failure">Fehlgeschlagen</option>
          <option value="denied">Abgelehnt</option>
          <option value="proposed">Vorgeschlagen</option>
        </select>
        <select aria-label="Auslöser" value={actorType} onChange={(e) => setActorType(e.target.value)} className={inputClass}>
          <option value="">Alle Auslöser</option>
          {Object.entries(ACTOR_LABELS).filter(([k]) => edition.choose_modules || k !== "ai").map(([k, v]) => <option key={k} value={k}>{v}</option>)}
        </select>
        <div>
          <input
            aria-label="Seit"
            type="text"
            inputMode="numeric"
            placeholder={dateFormat}
            aria-invalid={sinceInvalid || undefined}
            aria-describedby={sinceInvalid ? dateErrorId : undefined}
            value={sinceText}
            onChange={(e) => setSinceText(e.target.value)}
            className={`${inputClass}${sinceInvalid ? " border-red-500/60" : ""}`}
          />
          {sinceInvalid && (
            <p id={dateErrorId} className="mt-1 text-xs text-red-300">
              Datum nicht erkannt. Verwende {dateFormat}. Der Datumsfilter ist inaktiv.
            </p>
          )}
        </div>
      </div>
      <div className="mb-4 flex items-center gap-2.5 text-sm text-white/65">
        <Toggle label="Automatische Zugriffe ausblenden" checked={hideAutomatic} onChange={setHideAutomatic} />
        Automatische Zugriffe von Erweiterungen ausblenden
      </div>

      <div className="panel p-3 sm:p-0">
        <table role="table" className={`${CARD_TABLE} text-left text-sm`}>
          <thead role="rowgroup" className={`${CARD_HEAD} border-b border-white/[0.06] text-xs text-white/40`}>
            <tr>
              <th className="w-6 px-3 py-2.5" />
              <th className="px-3 py-2.5 font-medium">Zeitpunkt</th>
              <th className="px-3 py-2.5 font-medium">Vorgang</th>
              <th className="px-3 py-2.5 font-medium">Wer</th>
              <th className="px-3 py-2.5 font-medium">Ziel</th>
              <th className="whitespace-nowrap px-3 py-2.5 font-medium sm:min-w-[8rem]">Ergebnis</th>
            </tr>
          </thead>
          <tbody role="rowgroup" className={CARD_BODY}>
            {visible.map((e) => (
              <Fragment key={e.id}>
                <tr role="row" className={`${CARD_ROW} cursor-pointer hover:bg-white/[0.03]`} onClick={() => setOpen(open === e.id ? null : e.id)}>
                  <td role="cell" className={`${CARD_CELL_PLAIN} min-w-0 [overflow-wrap:anywhere] sm:px-3 sm:py-2 text-white/40`}>{open === e.id ? <ChevronDown size={14} /> : <ChevronRight size={14} />}</td>
                  <td role="cell" data-label="Zeitpunkt" className={`${CARD_CELL} min-w-0 py-1 [overflow-wrap:anywhere] sm:whitespace-nowrap sm:px-3 sm:py-2 tabular-nums text-white/60`}>{new Date(e.ts).toLocaleString("de-DE")}</td>
                  <td data-label="Vorgang" role="cell" className={`${CARD_CELL} min-w-0 [overflow-wrap:anywhere] sm:px-3 sm:py-2`}>
                    {/* Der technische Name (`login.succeeded`) steht nur noch im Tooltip und in den Einzelheiten. */}
                    <span className="block" title={auditActionLabel(e.action) ? e.action : undefined}>{auditActionLabel(e.action) ?? e.action}</span>
                  </td>
                  <td data-label="Wer" role="cell" className={`${CARD_CELL} min-w-0 [overflow-wrap:anywhere] sm:px-3 sm:py-2 text-white/70`}>{actorName(e)}</td>
                  <td data-label="Ziel" role="cell" className={`${CARD_CELL} min-w-0 [overflow-wrap:anywhere] sm:max-w-[10rem] lg:max-w-[16rem] sm:truncate sm:px-3 sm:py-2 text-white/60`} title={e.target_id ?? undefined}>{targetText(e, { users: userNames, hosts: hostNames, extension: extensionLabel })}</td>
                  <td data-label="Ergebnis" role="cell" className={`${CARD_CELL} min-w-0 sm:min-w-[8rem] sm:whitespace-nowrap sm:px-3 sm:py-2`}><Badge tone={OUTCOME_TONE[e.outcome] ?? "neutral"}>{OUTCOME_LABELS[e.outcome] ?? e.outcome}</Badge></td>
                </tr>
                {open === e.id && (
                  <tr role="row" className={`${CARD_ROW} bg-black/20`}>
                    <td role="cell" className={`${CARD_CELL_PLAIN} min-w-0 [overflow-wrap:anywhere]`} />
                    <td role="cell" colSpan={5} className={`${CARD_CELL_PLAIN} min-w-0 [overflow-wrap:anywhere] sm:px-3 sm:py-3 text-xs`}>
                      <dl className="grid gap-x-6 gap-y-1 sm:grid-cols-[auto_1fr]">
                        <dt className="text-white/40">Vorgang</dt><dd className="font-mono">{e.action}</dd>
                        {e.target_type && (<><dt className="text-white/40">Ziel</dt><dd className="break-all">{TARGET_LABELS[e.target_type] ?? e.target_type}{e.target_id ? ` · ${e.target_id}` : ""}</dd></>)}
                        {e.reason && (<><dt className="text-white/40">Grund</dt><dd>{e.reason}</dd></>)}
                        {e.ip && (<><dt className="text-white/40">IP-Adresse</dt><dd className="font-mono">{e.ip}</dd></>)}
                        {e.user_agent && (<><dt className="text-white/40">Browser</dt><dd className="truncate">{e.user_agent}</dd></>)}
                      </dl>
                      {e.output_hidden && <p className="mt-2 text-white/50">Ausgabe nur für Nutzer mit Server-Rechten sichtbar</p>}
                      {Object.keys(e.detail ?? {}).length > 0 && (
                        <pre className="mt-2 max-h-64 overflow-auto rounded-md bg-black/40 p-2 font-mono text-[11px] text-white/70">{JSON.stringify(e.detail, null, 2)}</pre>
                      )}
                    </td>
                  </tr>
                )}
              </Fragment>
            ))}
          </tbody>
        </table>
        {!loading && visible.length === 0 && <p className="px-5 py-8 text-center text-sm text-white/45">Keine Einträge gefunden.</p>}
      </div>
      <div className="mt-3 flex items-center justify-between text-xs text-white/45">
        <span>{visible.length} Einträge angezeigt</span>
        {!done && <Button busy={loading} onClick={() => void load(entries.length)}>Ältere laden</Button>}
      </div>
    </div>
  );
}
