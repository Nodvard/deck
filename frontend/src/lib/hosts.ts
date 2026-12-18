/**
 * Server & Zugänge (Einstellungen → Server & Zugänge): Typen der Antworten aus `api/v1/hosts.py`, `host_access.py` und
 * `services/host_check.py`, die Abfragen (react-query) und kleine Anzeige-Helfer.
 */
import { useQueries, useQuery, type QueryClient } from "@tanstack/react-query";

import { api, ApiError } from "./api";
import { hostHealth, type HostCredentialSummary, type HostOut } from "./overview";

export type { HostCredentialSummary, HostOut };

// Schlüssel und Passwörter aus Formularen gehen nie über `useMutation` (die Eingabe bliebe im Mutations-Cache) und in
// keinen Query-Key: Die Formulare rufen `api.post` direkt auf und leeren das Feld vorher. Die einzige Antwort mit
// Schlüsselbezug ist der öffentliche Teil (`public_key`).
export type CredentialKind = "ssh_key" | "ssh_password" | "api_token";

export interface CredentialOut {
  id: string;
  host_id: string;
  kind: CredentialKind;
  username: string;
  port: number;
  is_default: boolean;
  created_at: string;
}

export interface MakeDefaultOut extends CredentialOut {
  /** Gesetzt, wenn der alte Zugang gelöscht wurde: sein Schlüssel steht weiter auf dem Server. */
  notice: string | null;
}

export interface GeneratedKeyOut {
  credential: CredentialOut;
  public_key: string;
  fingerprint: string;
}

/** Ein Hilfsskript, das der Einrichtungsbefehl mitbringt (im Befehl steht es base64-kodiert). */
export interface SetupHelper {
  ext_id: string;
  /** Anzeigename der Erweiterung. */
  module: string;
  /** Ort auf dem Server. */
  path: string;
  version: number;
  sha256: string;
  text: string;
}

export interface SetupOut {
  username: string;
  public_key: string;
  fingerprint: string;
  one_liner: string;
  script: string;
  notes: string[];
  groups: string[];
  sudo: boolean;
  /** Ob zu `sudo` die volle Regel gehört (sonst nur die Regeln der Hilfsskripte). Fehlt bei älteren Servern: dann ja. */
  full_sudo?: boolean;
  /** Ob der Befehl eine vorhandene volle Regel von Nodvard Deck entfernt. Fehlt bei älteren Servern. */
  drop_full_rule?: boolean;
  /** Fehlt bei älteren Servern. */
  helpers?: SetupHelper[];
  /**
   * Der kurze Befehl in einer Zeile (curl): lädt `one_liner` als Skript von Nodvard Deck, prüft die Prüfsumme und führt
   * es erst dann aus. `null` ohne Adresse, unter der der Server Deck erreicht (Grund in `short_command_note`); fehlt bei
   * älteren Servern.
   */
  short_command?: string | null;
  /** Derselbe kurze Befehl mit wget. */
  short_command_wget?: string | null;
  short_command_note?: string | null;
  /** So lange lädt der kurze Befehl das Skript. */
  short_command_expires_in_s?: number | null;
}

/** Antwort von `POST /hosts/{id}/credentials/{cid}/setup-with-password`. */
export interface SetupWithPasswordOut {
  /** Der Befehl ist gelaufen, und die Prüfung mit dem neuen Schlüssel hat keinen Fehler gefunden. */
  ok: boolean;
  /** „Verbindung prüfen“ mit dem neuen Schlüssel; `null`, wenn die Prüfung gerade nicht laufen konnte. */
  check: ConnectionCheck | null;
  notes: string[];
  /** Meldungen des Einrichtungsbefehls (nur seine eigenen Zeilen). */
  messages: string[];
  /** Der Zugang ist jetzt der Standard (nur, wenn der Server noch keinen hatte). */
  made_default: boolean;
}

/** Fehler-Body derselben Route: fester Satz, fester Code, je nach Fall Fingerabdruck oder Meldungen des Befehls. */
export interface SetupWithPasswordError {
  detail: string;
  code: string;
  host_key?: HostKeyInfo;
  messages?: string[];
}

export interface RequirementOut {
  ext_id: string;
  id: string;
  label: string;
  check_command: string | null;
  ok_text: string;
  fail_hint: string;
  unix_group: string | null;
  needs_root: boolean;
  root_reason: string | null;
  order: number;
}

export type CheckStatus = "ok" | "warn" | "fail" | "skipped" | "confirm";

export interface CheckItem {
  id: string;
  label: string;
  status: CheckStatus;
  detail: string;
  hint: string;
}

export interface HostKeyInfo {
  status: "known" | "new" | "changed";
  key_type: string;
  fingerprint: string;
  expected: string | null;
}

export interface ConnectionCheck {
  ok: boolean;
  checked_at: string;
  items: CheckItem[];
  host_key: HostKeyInfo | null;
  os: { pretty_name: string | null; arch: string | null; model: string | null } | null;
  credential_id: string | null;
  /** Die volle sudo-Regel ist da, aber nicht nötig (auch wenn sie beim Server gewollt ist). Fehlt bei älteren Kernen. */
  full_rule_removable?: boolean;
}

export interface KnownKeyOut {
  key_type: string;
  fingerprint: string;
  first_seen_at: string;
  accepted_by_user_id: string | null;
  accepted_by_label: string | null;
}

export interface GroupOut {
  id: string;
  name: string;
  description: string;
}

export const CREDENTIAL_KIND_LABEL: Record<string, string> = {
  ssh_key: "Schlüssel",
  ssh_password: "Passwort",
  api_token: "Zugriffstoken",
};

/** Nur SSH-Zugänge gehören auf diese Seite (Zugriffstoken kennt keine Oberfläche). */
export function isSshCredential(credential: { kind: string }): boolean {
  return credential.kind === "ssh_key" || credential.kind === "ssh_password";
}

/**
 * Wie weit der Zugang belegt ist, aus Serverzustand und Ergebnis von „Verbindung prüfen“ (`login`). Ein gespeicherter
 * Zugang beweist nichts (Befehl fehlt, Passwort falsch), „Erreichbar“ heißt nur: Der SSH-Port nimmt Verbindungen an.
 * Grün wird ein SSH-Zugang erst mit belegter Anmeldung (`login_ok_at`); antwortet der Server ohne sie: `unconfirmed`.
 */
export type AccessState = "ok" | "login-failed" | "never-answered" | "no-answer" | "unchecked" | "unconfirmed";

type AccessHost = Pick<HostOut, "status" | "last_seen_at"> & Partial<Pick<HostOut, "login_ok_at" | "credential">>;

/** Hat der Server einen SSH-Zugang, dessen Anmeldung noch nie belegt wurde? */
export function loginUnproven(host: Partial<Pick<HostOut, "credential" | "login_ok_at">>): boolean {
  return !!host.credential && isSshCredential(host.credential) && !host.login_ok_at;
}

export function accessState(host: AccessHost, login: "ok" | "fail" | null = null): AccessState {
  if (login === "ok") return "ok";
  if (login === "fail") return "login-failed";
  const health = hostHealth(host.status);
  if (health === "online") return loginUnproven(host) ? "unconfirmed" : "ok";
  if (neverAnswered(host)) return health === "unknown" ? "unchecked" : "never-answered";
  return health === "unknown" ? "unchecked" : "no-answer";
}

/** Ein Server, der noch nie geantwortet hat: es gibt keinen Beleg, dass er je erreichbar war. */
export function neverAnswered(host: Pick<HostOut, "status" | "last_seen_at">): boolean {
  return hostHealth(host.status) !== "online" && !host.last_seen_at;
}

/** Ergebnis der Anmeldung in einer Verbindungsprüfung: `null`, wenn die Prüfung sie gar nicht erreicht hat. */
export function loginOutcome(result: ConnectionCheck): "ok" | "fail" | null {
  const item = result.items.find((i) => i.id === "login");
  if (!item || item.status === "skipped") return null;
  return item.status === "ok" ? "ok" : "fail";
}

/** Die kurze Beschriftung eines Zugangs, etwa „Schlüssel · nodvard“. */
export function accessLabel(credential: Pick<HostCredentialSummary, "kind" | "username">): string {
  return `${CREDENTIAL_KIND_LABEL[credential.kind] ?? credential.kind} · ${credential.username}`;
}

// ---------------------------------------------------------------------------
// Abfragen
// ---------------------------------------------------------------------------

export function useHost(hostId: string) {
  return useQuery({ queryKey: ["hosts", hostId], queryFn: () => api.get<HostOut>(`/hosts/${hostId}`) });
}

export function useCredentials(hostId: string) {
  return useQuery({
    queryKey: ["hosts", hostId, "credentials"],
    queryFn: () => api.get<CredentialOut[]>(`/hosts/${hostId}/credentials`),
  });
}

export function useKnownKeys(hostId: string) {
  return useQuery({
    queryKey: ["hosts", hostId, "known-hosts"],
    queryFn: () => api.get<KnownKeyOut[]>(`/hosts/${hostId}/known-hosts`),
  });
}

export function useRequirements(hostId: string) {
  return useQuery({
    queryKey: ["hosts", hostId, "requirements"],
    queryFn: () => api.get<RequirementOut[]>(`/hosts/${hostId}/requirements`),
  });
}

export function useGroups() {
  return useQuery({ queryKey: ["host-groups"], queryFn: () => api.get<GroupOut[]>("/host-groups") });
}

/** Wer in welcher Gruppe ist: je Gruppe eine Abfrage `GET /hosts?group=<id>` (die Gruppen-API
 * selbst nennt keine Mitglieder). Ergebnis: Gruppen-ID -> IDs der Server. */
export function useGroupMembers(groupIds: string[]): { members: Record<string, string[]>; isLoading: boolean } {
  const results = useQueries({
    queries: groupIds.map((id) => ({
      queryKey: ["hosts", "group", id],
      queryFn: () => api.get<HostOut[]>(`/hosts?group=${encodeURIComponent(id)}`),
    })),
  });
  const members: Record<string, string[]> = {};
  groupIds.forEach((id, i) => {
    members[id] = (results[i]?.data ?? []).map((h) => h.id);
  });
  return { members, isLoading: results.some((r) => r.isLoading) };
}

/** Der Einrichtungsbefehl. Ändert nichts auf dem Server (GET); die Wahl von sudo und Gruppen steht im Key. */
export function useSetup(
  hostId: string, credentialId: string,
  options: { sudo: boolean; fullSudo?: boolean; dropFullRule?: boolean; groups: string[]; enabled: boolean },
) {
  const groups = [...options.groups].sort();
  const fullSudo = options.sudo && Boolean(options.fullSudo);
  const dropFullRule = options.sudo && !fullSudo && Boolean(options.dropFullRule);
  const query = new URLSearchParams();
  query.set("sudo", String(options.sudo));
  if (fullSudo) query.set("full_sudo", "true");
  if (dropFullRule) query.set("drop_full_rule", "true");
  for (const g of groups) query.append("groups", g);
  // Über diese Adresse erreicht der Server Deck meist auch; sie kommt in den kurzen Befehl.
  query.set("base", window.location.origin);
  return useQuery({
    queryKey: ["hosts", hostId, "credentials", credentialId, "setup", options.sudo, fullSudo, dropFullRule, groups],
    queryFn: () => api.get<SetupOut>(`/hosts/${hostId}/credentials/${credentialId}/setup?${query.toString()}`),
    enabled: options.enabled,
    retry: false,
  });
}

/** Nach jeder Änderung an einem Server: Liste, Einzelansicht, Zugänge und Schlüssel neu laden. */
export function refreshHosts(queryClient: QueryClient): Promise<void> {
  return queryClient.invalidateQueries({ queryKey: ["hosts"] });
}

// ---------------------------------------------------------------------------
// Helfer für die Anzeige
// ---------------------------------------------------------------------------

/**
 * Die Meldungen des Backends (422) je Feld: `{name: "Kurzname: ...", address: "..."}`. Die deutschen Texte kommen vom
 * Backend (`api/errors.py` schneidet das englische Präfix ab), hier wird nur zugeordnet. Bei Listenfeldern (`tags.0`)
 * zählt das Feld davor. Alles andere (409, Text): leer.
 */
export function fieldErrors(err: unknown): Record<string, string> {
  if (!(err instanceof ApiError) || err.status !== 422) return {};
  const body = err.detail;
  const items = typeof body === "object" && body !== null ? (body as { detail?: unknown }).detail : undefined;
  if (!Array.isArray(items)) return {};
  const out: Record<string, string> = {};
  for (const item of items) {
    if (typeof item !== "object" || item === null) continue;
    const { loc, msg } = item as { loc?: unknown; msg?: unknown };
    if (!Array.isArray(loc) || typeof msg !== "string") continue;
    const field = loc.find((part) => typeof part === "string" && !["body", "query", "path"].includes(part));
    if (typeof field === "string" && !(field in out)) out[field] = msg;
  }
  return out;
}

/**
 * Geht ein hier eingetipptes Passwort unverschlüsselt durchs Netz? Ja, wenn die Seite über `http:` läuft, außer sie ist
 * direkt auf diesem Rechner geöffnet (localhost, 127.x.x.x, ::1). Hinter einem HTTPS-Proxy sieht der Browser `https:`.
 */
export function sendsInClear(location: Pick<Location, "protocol" | "hostname">): boolean {
  if (location.protocol === "https:") return false;
  const host = location.hostname.replace(/^\[|\]$/g, "").toLowerCase();
  return !(host === "localhost" || host === "::1" || /^127\.\d+\.\d+\.\d+$/.test(host));
}

/** Wo der öffentliche Server-Schlüssel dieses Typs auf dem Server liegt (zum Vergleichen des Fingerabdrucks). */
export function hostKeyFile(keyType: string): string {
  const kind = keyType.includes("ed25519") ? "ed25519" : keyType.includes("ecdsa") ? "ecdsa" : keyType.includes("rsa") ? "rsa" : "*";
  return `/etc/ssh/ssh_host_${kind}_key.pub`;
}

/** Kurzfassung einer Verbindungsprüfung für die Liste: „4 von 5 in Ordnung“. */
export function checkSummary(result: ConnectionCheck): string {
  if (result.items.some((i) => i.status === "confirm")) return "Server-Schlüssel noch nicht bestätigt";
  const counted = result.items.filter((i) => i.status !== "skipped");
  const ok = counted.filter((i) => i.status === "ok").length;
  if (ok === counted.length) return "Alles in Ordnung";
  return `${ok} von ${counted.length} in Ordnung`;
}

export interface TextPart {
  text: string;
  code: boolean;
}

// Befehle, die in Hinweisen vorkommen: in „…“ (sudo apt install …) oder der Vergleich des Fingerabdrucks.
const COMMAND_RE = /„((?:sudo|apt|systemctl|ssh-keygen|usermod|raspi-config)\b[^“]*)“|(ssh-keygen -lf \S+)/g;

/** Zerlegt einen Hinweistext, damit Befehle als `<code>` (mit Kopierknopf) erscheinen können. */
export function splitCommands(text: string): TextPart[] {
  const parts: TextPart[] = [];
  let last = 0;
  for (const match of text.matchAll(COMMAND_RE)) {
    const index = match.index ?? 0;
    if (index > last) parts.push({ text: text.slice(last, index), code: false });
    parts.push({ text: match[1] ?? match[2] ?? "", code: true });
    last = index + match[0].length;
  }
  if (last < text.length) parts.push({ text: text.slice(last), code: false });
  return parts;
}

/** `30.09.2026`, leer bei einem ungültigen Wert. */
export function formatDate(iso: string): string {
  const date = new Date(iso);
  if (!iso || Number.isNaN(date.getTime())) return "";
  return date.toLocaleDateString("de-DE", { day: "2-digit", month: "2-digit", year: "numeric" });
}
