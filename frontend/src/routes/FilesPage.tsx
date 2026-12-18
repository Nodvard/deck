/** Dateimanager für registrierte Quellen: Ordner und Breadcrumbs sind direkte Kopierziele, andere Quellen nutzen die Ordnerauswahl.
 * Einzeldateien lassen sich zwischen Quellen kopieren und innerhalb einer Quelle verschieben.
 * source/path oder host/path in der Adresse wählen den Ordner; ungültige Werte zeigen den Start mit Hinweis. */
import { styleRef } from "../../../extensions/_shared/frontend/src/csp";
import { useCallback, useEffect, useLayoutEffect, useRef, useState, type DragEvent } from "react";
import { useSearchParams } from "react-router-dom";

import { osLabel, StatusDot } from "../../../extensions/_shared/frontend/src/HostPicker";
import { isGone, isSwitchedOff } from "../../../extensions/_shared/frontend/src/hostKind";
import { ButtonLink, EmptyState } from "../components/EmptyState";
import { CARD_BODY, CARD_CELL, CARD_CELL_PLAIN, CARD_HEAD, CARD_ROW, CARD_TABLE } from "../components/cardTable";
import { Icon } from "../components/Icon";
import { FilePreview, previewKind, type PreviewKind } from "../components/FilePreview";
import { FolderPickerDialog, type FolderChoice } from "../components/FolderPickerDialog";
import { api, ApiError, apiErrorFromBody, apiErrorFromResponse, apiFetch, apiFetchResponse, refreshAfterUnauthorized } from "../lib/api";
import { saveFile } from "../lib/download";
import { useWsSubscription } from "../lib/ws";
import { currentSessionGuard, useAuthStore } from "../state/auth";
import { confirmDialog, promptDialog } from "../state/dialogs";

interface FileSourceOut {
  source_id: string;
  label: string;
  icon: string;
  caps: { write: boolean; rename: boolean; remove: boolean; mkdir: boolean; search: boolean; range_read: boolean };
  /** Server hinter der Quelle (SSH-Quellen); fehlt bei Nextcloud & Co. und bei älteren Versionen. */
  host_id?: string | null;
  /** Pfade der Quelle sind die des Servers; nur dann gehören wichtige Orte und Server-Links hierher. */
  host_paths?: boolean;
}

/** Ein wichtiger Ort eines Servers (`GET /files/places`). */
export interface FilePlaceOut {
  label: string;
  path: string;
  icon: string;
  hint: string | null;
}

/** Was die Adresse der Seite verlangt (`?source=`, `?host=`, `?path=`); `null` = nicht angegeben. */
function readLocation(params: URLSearchParams): { source: string | null; host: string | null; path: string | null } {
  return { source: params.get("source"), host: params.get("host"), path: params.get("path") };
}

/** Ein Ordner aus der Adresse zählt nur, wenn er absolut ist; ob es ihn gibt, sagt die Quelle beim Öffnen. */
function isAbsolutePath(path: string): boolean {
  return path.startsWith("/") && !path.includes("\0");
}

/** Was die Leiste von einem Server zeigt: Status-Ampel und Betriebssystem (wie die Server-Kacheln). */
interface SourceHost { status: string; os_family: string; power_state?: string | null; gone_since?: string | null }

interface FileEntryOut {
  name: string;
  path: string;
  is_dir: boolean;
  size: number | null;
  modified_at: string | null;
  mime: string | null;
  /** Von der Quelle mitgegeben; die SFTP-Quelle markiert Links mit `symlink`, Links ins
   * Leere zusätzlich mit `broken`. */
  metadata?: { symlink?: boolean; broken?: boolean };
}

interface SearchHit {
  source_id: string;
  entry: FileEntryOut;
}

interface FilePage<T> {
  items: T[];
  next_cursor?: string | null;
  total?: number | null;
  failed_sources?: string[];
}

interface FileLocation { sourceId: string; path: string }
type TransferFile = FileLocation & { name: string };
type TransferRun = FileLocation & { id: string; name: string; isCurrentSession: () => boolean };
type TransferEvent = { status?: string; bytes?: number; error?: string };

function TransferSubscription({ run, onEvent }: { run: TransferRun; onEvent: (run: TransferRun, data: TransferEvent) => void }) {
  useWsSubscription(`runs.${run.id}`, (payload) => onEvent(run, payload as TransferEvent));
  return null;
}

function postFileChange<T = unknown>(path: string, body: object, isCurrentSession: () => boolean) {
  return apiFetch<T>(path, { method: "POST", body: JSON.stringify(body), isCurrentSession });
}

function joinPath(base: string, name: string): string {
  return base === "/" ? `/${name}` : `${base}/${name}`;
}

/** Links ins Leere lassen sich nur umbenennen oder löschen, da ihr Ziel nicht lesbar ist. */
function isBrokenLink(entry: FileEntryOut): boolean {
  return entry.metadata?.symlink === true && entry.metadata?.broken === true;
}

/** Herunterladen, Kopieren und Ziehen gibt es nur für echte Dateien (keine Ordner, keine
 * Links ins Leere). */
function canTransfer(entry: FileEntryOut): boolean {
  return !entry.is_dir && !isBrokenLink(entry);
}

function LinkMark(): JSX.Element {
  return (
    <span role="img" aria-label="Link" title="Link (verweist auf ein anderes Ziel)" className="ml-1.5 opacity-70">
      Link
    </span>
  );
}

function formatSize(size: number | null): string {
  if (size === null) return "";
  if (size < 1024) return `${size} B`;
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`;
  if (size < 1024 * 1024 * 1024) return `${(size / 1024 / 1024).toFixed(1)} MB`;
  return `${(size / 1024 / 1024 / 1024).toFixed(1).replace(/\.0$/, "")} GB`;
}

/** XMLHttpRequest meldet Upload-Fortschritt; jeder Versuch liest das aktuelle Token aus dem Store. */
function sendUpload(
  sourceId: string,
  dirPath: string,
  file: File,
  onProgress: (percent: number) => void,
): Promise<{ status: number; text: string }> {
  return new Promise((resolve, reject) => {
    const token = useAuthStore.getState().accessToken;
    const xhr = new XMLHttpRequest();
    xhr.open("POST", `/api/v1/files/${encodeURIComponent(sourceId)}/upload?path=${encodeURIComponent(joinPath(dirPath, file.name))}`);
    if (token) xhr.setRequestHeader("Authorization", `Bearer ${token}`);
    xhr.setRequestHeader("Content-Type", "application/octet-stream");
    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable) onProgress(Math.round((e.loaded / e.total) * 100));
    };
    xhr.onload = () => resolve({ status: xhr.status, text: xhr.responseText });
    xhr.onerror = () => reject(new Error("Netzwerkfehler beim Hochladen."));
    xhr.send(file);
  });
}

/**
 * Hochladen mit Fortschritt. Kommt ein 401 zurück (Anmeldung abgelaufen, z. B. nach einer
 * langen Pause), wird wie bei `apiFetch` einmal still erneuert und der Upload EINMAL
 * wiederholt -- der Fortschritt beginnt dann bei 0. Bei anderen Fehlern gibt es keinen
 * zweiten Versuch.
 */
async function uploadWithProgress(
  sourceId: string, dirPath: string, file: File, onProgress: (percent: number) => void, isCurrentSession: () => boolean,
): Promise<string | null> {
  let res = await sendUpload(sourceId, dirPath, file, onProgress);
  if (res.status === 401 && isCurrentSession() && (await refreshAfterUnauthorized()) && isCurrentSession()) {
    onProgress(0);
    res = await sendUpload(sourceId, dirPath, file, onProgress);
  }
  if (res.status < 200 || res.status >= 300) throw apiErrorFromBody(res.status, res.text);
  return uploadNotice(res.text);
}

/** Hinweis der Quelle zur gespeicherten Datei (`metadata.notice` des Eintrags), etwa dass ein Neustart nötig ist. */
export function uploadNotice(body: string): string | null {
  try {
    const notice: unknown = (JSON.parse(body) as { metadata?: { notice?: unknown } } | null)?.metadata?.notice;
    return typeof notice === "string" && notice.trim() ? notice.trim().slice(0, 200) : null;
  } catch {
    return null;
  }
}

export function FilesPage(): JSX.Element {
  const canManageExtensions = useAuthStore((s) => s.hasPermission("extensions.manage"));
  const canWriteHosts = useAuthStore((s) => s.hasPermission("hosts.write"));
  const [sources, setSources] = useState<FileSourceOut[] | null>(null);
  const [sourceHosts, setSourceHosts] = useState<Record<string, SourceHost>>({});
  const [sourceId, setSourceId] = useState<string | null>(null);
  const [path, setPath] = useState("/");
  const [listing, setListing] = useState<(FileLocation & { items: FileEntryOut[] }) | null>(null);
  const entries = listing?.sourceId === sourceId && listing.path === path ? listing.items : null;
  const [nextCursor, setNextCursor] = useState<string | null>(null);
  const [total, setTotal] = useState<number | null>(null);
  const [listStart, setListStart] = useState(0);
  const [listLoading, setListLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<string | null>(null);
  // Vorschau einer Datei (Text, Bild) über der Liste; ein Ordnerwechsel schließt sie.
  const [preview, setPreview] = useState<{ entry: FileEntryOut; kind: PreviewKind } | null>(null);
  useEffect(() => setPreview(null), [sourceId, path]);
  const closePreview = useCallback(() => setPreview(null), []);
  const [query, setQuery] = useState("");
  const [searchError, setSearchError] = useState<string | null>(null);
  const [searchHits, setSearchHits] = useState<SearchHit[] | null>(null);
  const [searchWarning, setSearchWarning] = useState<string | null>(null);
  const [searchCursor, setSearchCursor] = useState<string | null>(null);
  const [searchTotal, setSearchTotal] = useState<number | null>(null);
  const [searchStart, setSearchStart] = useState(0);
  const [searchLoading, setSearchLoading] = useState(false);
  const searchRequest = useRef(0);
  const activeSearchRequest = useRef<number | null>(null);
  const pendingSearch = useRef<string | null>(null);
  const clearSearch = useCallback(() => {
    searchRequest.current++;
    pendingSearch.current = null;
    setSearchHits(null);
    setSearchWarning(null);
    setSearchCursor(null);
    setSearchTotal(null);
    setSearchStart(0);
    setSearchError(null);
  }, []);
  const [transferRuns, setTransferRuns] = useState<TransferRun[]>([]);
  const [uploadProgress, setUploadProgress] = useState<{ name: string; percent: number } | null>(null);
  const [draggingPath, setDraggingPath] = useState<string | null>(null);
  const [dropTargetKey, setDropTargetKey] = useState<string | null>(null);
  const [picker, setPicker] = useState<{
    file: TransferFile;
    targetSourceId: string | null;
    isCurrentSession: () => boolean;
  } | null>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const [searchParams, setSearchParams] = useSearchParams();
  const addressKey = searchParams.toString();
  /** Die Adresse, die diese Seite zuletzt selbst geschrieben hat: Sie ist keine neue Anfrage von aussen. */
  const writtenAddress = useRef<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [placesByHost, setPlacesByHost] = useState<Record<string, FilePlaceOut[]>>({});

  const activeSource = sources?.find((s) => s.source_id === sourceId) ?? null;
  const placeHostId = activeSource?.host_paths !== false ? activeSource?.host_id ?? null : null;
  const places = placeHostId ? placesByHost[placeHostId] ?? [] : [];

  const loadSources = useCallback(() => {
    api
      .get<FileSourceOut[]>("/files/sources")
      .then((list) => {
        setSources(list);
        // Status und System der Server hinter SSH-Quellen; ohne Server-Quellen oder ohne Leserecht eben ohne.
        if (list.some((s) => s.host_id)) {
          api
            .get<({ id: string } & SourceHost)[]>("/hosts")
            .then((hosts) => setSourceHosts(Object.fromEntries(hosts.map((h) => [h.id, { status: h.status, os_family: h.os_family, power_state: h.power_state, gone_since: h.gone_since }]))))
            .catch(() => undefined);
        }
      })
      .catch((err: unknown) => setError(err instanceof ApiError ? err.message : String(err)));
    // eslint-disable-next-line react-hooks/exhaustive-deps -- laeuft bewusst nur beim Mount
  }, []);

  useEffect(() => {
    loadSources();
  }, [loadSources]);

  // Quelle und Ordner aus der Adresse übernehmen (sobald die Quellen da sind, und wenn von aussen eine neue Adresse
  // kommt, etwa ein Link von der Server-Seite). Ohne Angabe: die erste Quelle, wie immer.
  useEffect(() => {
    if (!sources || addressKey === writtenAddress.current) return;
    const want = readLocation(new URLSearchParams(addressKey));
    const asksForSource = want.source !== null || want.host !== null;
    const target = want.source !== null ? sources.find((s) => s.source_id === want.source) : want.host !== null ? sources.find((s) => s.host_id === want.host && s.host_paths !== false) : undefined;
    let problem: string | null = null;
    if (asksForSource && !target) {
      problem =
        want.source !== null
          ? `Die Quelle „${want.source}“ gibt es nicht (mehr).${sources.length > 0 ? " Du siehst stattdessen die erste Quelle." : ""}`
          : "Für diesen Server gibt es keine Dateiquelle. Dafür braucht er einen SSH-Zugang, und das Modul „Terminal“ muss eingeschaltet sein.";
    }
    const folder = want.path !== null && isAbsolutePath(want.path) ? want.path : null;
    if (want.path !== null && folder === null && !problem) {
      problem = `Der Ordner „${want.path}“ ist ungültig: Ein Pfad beginnt mit „/“. Du siehst den Hauptordner.`;
    }
    setNotice(problem);
    clearSearch();
    if (target) {
      setSourceId(target.source_id);
      setPath(folder ?? "/");
    } else if (!sourceId && sources.length > 0) {
      setSourceId(sources[0].source_id);
      setPath(asksForSource ? "/" : folder ?? "/");
    } else if (folder !== null && !asksForSource) {
      setPath(folder);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps -- reagiert nur auf neue Quellen und eine neue Adresse
  }, [sources, addressKey]);

  // Die Adresse mitführen (`replace`: kein neuer Verlaufseintrag pro Klick im Explorer).
  useEffect(() => {
    if (!sourceId) return;
    const next = new URLSearchParams({ source: sourceId, path }).toString();
    writtenAddress.current = next;
    if (next !== addressKey) setSearchParams(new URLSearchParams(next), { replace: true });
    // eslint-disable-next-line react-hooks/exhaustive-deps -- schreibt nur, wenn sich Quelle oder Ordner aendern
  }, [sourceId, path]);

  // Wichtige Orte des Servers hinter der gewählten Quelle; einmal je Server, ein Fehler heisst einfach: keine Orte.
  useEffect(() => {
    if (!placeHostId || placeHostId in placesByHost) return;
    let cancelled = false;
    const store = (list: FilePlaceOut[]) => !cancelled && setPlacesByHost((prev) => ({ ...prev, [placeHostId]: list }));
    api
      .get<FilePlaceOut[]>(`/files/places?host_id=${encodeURIComponent(placeHostId)}`)
      .then(store)
      .catch(() => store([]));
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- `placesByHost` ist nur der Zwischenspeicher
  }, [placeHostId]);

  // Nur die zuletzt angeforderte Liste zählt: Eine verspätete Antwort einer anderen Quelle oder eines anderen Ordners
  // zeigte sonst deren Pfade, und Umbenennen oder Löschen träfe sie auf der jetzt gewählten Quelle.
  const listRequest = useRef(0);
  const currentView = useRef<FileLocation | null>(null);
  useLayoutEffect(() => {
    currentView.current = sourceId ? { sourceId, path } : null;
    return () => { currentView.current = null; };
  }, [sourceId, path]);

  const loadDir = useCallback((sid: string, p: string, cursor?: string, start = 0) => {
    const isCurrentView = () => currentView.current?.sourceId === sid && currentView.current.path === p;
    if (!isCurrentView()) return;
    const request = ++listRequest.current;
    setError(null);
    setListLoading(true);
    if (!cursor) {
      setListing(null);
      setNextCursor(null);
      setTotal(null);
      setListStart(0);
    }
    api
      .get<FilePage<FileEntryOut>>(`/files/${encodeURIComponent(sid)}/list?path=${encodeURIComponent(p)}&paged=true${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ""}`)
      .then((res) => {
        if (request !== listRequest.current || !isCurrentView()) return;
        setListing((previous) => ({
          sourceId: sid, path: p,
          items: cursor && previous?.sourceId === sid && previous.path === p ? [...previous.items, ...res.items] : res.items,
        }));
        setNextCursor(res.next_cursor ?? null);
        setTotal(res.total ?? null);
        setListStart(start);
      })
      .catch((err: unknown) => {
        if (request !== listRequest.current || !isCurrentView()) return;
        if (cursor && err instanceof ApiError && err.status === 400) {
          loadDir(sid, p);
          return;
        }
        setError(err instanceof ApiError ? err.message : String(err));
      })
      .finally(() => { if (request === listRequest.current && isCurrentView()) setListLoading(false); });
  }, []);

  useEffect(() => {
    if (sourceId) loadDir(sourceId, path);
  }, [sourceId, path, loadDir]);

  function onTransferEvent(run: TransferRun, data: TransferEvent) {
    const isCurrentSession = run.isCurrentSession();
    const finished = data.status === "succeeded" || data.status === "failed";
    if (finished || !isCurrentSession) setTransferRuns((runs) => runs.filter(({ id }) => id !== run.id));
    if (!isCurrentSession) return;
    if (data.status === "succeeded") {
      setMessage(`'${run.name}' kopiert (${formatSize(data.bytes ?? 0)}).`);
      loadDir(run.sourceId, run.path);
    } else if (data.status === "failed") {
      setMessage(`Transfer fehlgeschlagen: ${data.error ?? "unbekannter Fehler"}`);
    } else if (typeof data.bytes === "number") {
      setMessage(`Kopiere '${run.name}' … (${formatSize(data.bytes)})`);
    }
  }

  function breadcrumbs(): { label: string; path: string }[] {
    const parts = path.split("/").filter(Boolean);
    const crumbs = [{ label: activeSource?.label ?? "/", path: "/" }];
    let acc = "";
    for (const part of parts) {
      acc += `/${part}`;
      crumbs.push({ label: part, path: acc });
    }
    return crumbs;
  }

  async function download(entry: FileEntryOut) {
    if (!sourceId) return;
    setBusy(true);
    try {
      // Wie `api.get`: bei 401 einmal still erneuern und wiederholen, Fehlertext aus der Antwort.
      const res = await apiFetchResponse(`/files/${encodeURIComponent(sourceId)}/download?path=${encodeURIComponent(entry.path)}`);
      if (!res.ok) throw await apiErrorFromResponse(res);
      await saveFile(await res.blob(), entry.name);
    } catch (err) {
      setMessage(`Fehler: ${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setBusy(false);
    }
  }

  async function upload(file: File) {
    if (!sourceId) return;
    const isCurrentSession = currentSessionGuard();
    setBusy(true);
    setMessage(null);
    setUploadProgress({ name: file.name, percent: 0 });
    try {
      const notice = await uploadWithProgress(sourceId, path, file, (percent) => {
        if (isCurrentSession()) setUploadProgress({ name: file.name, percent });
      }, isCurrentSession);
      if (!isCurrentSession()) return;
      setMessage(notice ? `'${file.name}' hochgeladen. ${notice}` : `'${file.name}' hochgeladen.`);
      loadDir(sourceId, path);
    } catch (err) {
      setMessage(`Fehler: ${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setBusy(false);
      setUploadProgress(null);
    }
  }

  async function mkdir() {
    if (!sourceId) return;
    const isCurrentSession = currentSessionGuard();
    const name = await promptDialog("Name des neuen Ordners:");
    if (!name) return;
    try {
      await postFileChange(`/files/${encodeURIComponent(sourceId)}/mkdir`, { path: joinPath(path, name) }, isCurrentSession);
      if (isCurrentSession()) loadDir(sourceId, path);
    } catch (err) {
      if (isCurrentSession()) setMessage(`Fehler: ${err instanceof ApiError ? err.message : String(err)}`);
    }
  }

  async function rename(entry: FileEntryOut) {
    if (!sourceId) return;
    const isCurrentSession = currentSessionGuard();
    const newName = await promptDialog(`Neuer Name für '${entry.name}':`, entry.name);
    if (!newName || newName === entry.name) return;
    try {
      await postFileChange(`/files/${encodeURIComponent(sourceId)}/rename`, { src: entry.path, dst: joinPath(path, newName) }, isCurrentSession);
      if (isCurrentSession()) loadDir(sourceId, path);
    } catch (err) {
      if (isCurrentSession()) setMessage(`Fehler: ${err instanceof ApiError ? err.message : String(err)}`);
    }
  }

  async function remove(entry: FileEntryOut) {
    if (!sourceId) return;
    const isCurrentSession = currentSessionGuard();
    const ok = await confirmDialog(`'${entry.name}' wirklich löschen?`, { danger: true, confirmLabel: "Löschen" });
    if (!ok) return;
    try {
      // Ein Link auf einen Ordner ist auch ein Ordner (`is_dir`), wird aber nur als Link
      // entfernt: rekursives Löschen lehnt die Quelle bei Links ab, das Ziel bleibt.
      const recursive = entry.is_dir && entry.metadata?.symlink !== true;
      await postFileChange(`/files/${encodeURIComponent(sourceId)}/remove`, { path: entry.path, recursive }, isCurrentSession);
      if (isCurrentSession()) loadDir(sourceId, path);
    } catch (err) {
      if (isCurrentSession()) setMessage(`Fehler: ${err instanceof ApiError ? err.message : String(err)}`);
    }
  }

  const DRAG_MIME = "application/x-nodvard-deck-file-entry";

  function onEntryDragStart(e: DragEvent, entry: FileEntryOut) {
    if (!sourceId || !canTransfer(entry)) return; // Ordner (siehe Modul-Docstring) und Links ins Leere sind keine Transfer-Quelle
    e.dataTransfer.effectAllowed = "copy";
    e.dataTransfer.setData(DRAG_MIME, JSON.stringify({ sourceId, path: entry.path, name: entry.name }));
    setDraggingPath(entry.path);
  }

  function onEntryDragEnd() {
    setDraggingPath(null);
    setDropTargetKey(null);
  }

  function canDropAt(targetSourceId: string, key: string) {
    return (e: DragEvent) => {
      if (!e.dataTransfer.types.includes(DRAG_MIME)) return;
      const target = sources?.find((s) => s.source_id === targetSourceId);
      if (!target?.caps.write) return;
      e.preventDefault();
      e.dataTransfer.dropEffect = "copy";
      setDropTargetKey(key);
    };
  }

  async function startTransfer(
    file: TransferFile,
    targetSourceId: string,
    targetDirPath: string,
    move = false,
    isCurrentSession = currentSessionGuard(),
  ) {
    if (!isCurrentSession()) return;
    const sameSource = file.sourceId === targetSourceId;
    const destPath = joinPath(targetDirPath, file.name);
    if (sameSource && destPath === file.path) {
      setMessage("Ziel ist identisch mit der Quelle, nichts zu tun.");
      return;
    }
    try {
      if (move) {
        if (!sameSource) return;
        await postFileChange(`/files/${encodeURIComponent(file.sourceId)}/rename`, {
          src: file.path, dst: destPath,
        }, isCurrentSession);
        if (!isCurrentSession()) return;
        setMessage(`'${file.name}' verschoben.`);
        loadDir(targetSourceId, targetDirPath);
        loadDir(file.sourceId, file.path.substring(0, file.path.lastIndexOf("/")) || "/");
        return;
      }
      const res = await postFileChange<{ run_id: string }>("/files/transfer", {
        from: { source: file.sourceId, path: file.path },
        to: { source: targetSourceId, path: destPath },
      }, isCurrentSession);
      if (!isCurrentSession()) return;
      setTransferRuns((runs) => [...runs, {
        id: res.run_id, name: file.name, sourceId: targetSourceId, path: targetDirPath, isCurrentSession,
      }]);
      const targetLabel = sources?.find((s) => s.source_id === targetSourceId)?.label ?? targetSourceId;
      setMessage(`Kopiere '${file.name}' nach ${targetLabel} · ${destPath} …`);
    } catch (err) {
      if (isCurrentSession()) setMessage(`Fehler: ${err instanceof ApiError ? err.message : String(err)}`);
    }
  }

  function readDragged(e: DragEvent): TransferFile | null {
    e.preventDefault();
    setDropTargetKey(null);
    const raw = e.dataTransfer.getData(DRAG_MIME);
    return raw ? (JSON.parse(raw) as TransferFile) : null;
  }

  async function handleDrop(e: DragEvent, targetSourceId: string, targetDirPath: string) {
    const dragged = readDragged(e);
    if (dragged) await startTransfer(dragged, targetSourceId, targetDirPath);
  }

  /** Ablegen auf eine Quelle in der Seitenleiste: Zielordner im Dialog wählen,
   * statt blind in deren Wurzel zu kopieren. */
  function handleSourceDrop(e: DragEvent, targetSourceId: string) {
    const dragged = readDragged(e);
    if (dragged) setPicker({ file: dragged, targetSourceId, isCurrentSession: currentSessionGuard() });
  }

  function onPicked(choice: FolderChoice) {
    if (!picker) return;
    void startTransfer(picker.file, choice.sourceId, choice.dirPath, choice.move, picker.isCurrentSession);
  }

  async function runSearch(term: string, cursor?: string) {
    if (!term.trim()) {
      clearSearch();
      setSearchError("Bitte einen Suchbegriff eingeben.");
      return;
    }
    if (activeSearchRequest.current !== null) {
      if (!cursor && activeSearchRequest.current !== searchRequest.current) pendingSearch.current = term;
      return;
    }
    if (!cursor) clearSearch();
    const request = ++searchRequest.current;
    activeSearchRequest.current = request;
    setSearchError(null);
    setSearchLoading(true);
    try {
      const page = await api.get<FilePage<SearchHit>>(`/files/search/page?q=${encodeURIComponent(term)}${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ""}`);
      if (request === searchRequest.current) {
        setSearchHits((previous) => cursor ? [...(previous ?? []), ...page.items] : page.items);
        setSearchCursor(page.next_cursor ?? null);
        setSearchTotal(page.total ?? null);
        if (cursor && searchHits && searchStart + 500 < searchHits.length + page.items.length) {
          setSearchStart((start) => start + 500);
        }
        setSearchWarning(page.failed_sources?.length ? `Diese Quellen konnten nicht vollständig durchsucht werden: ${page.failed_sources.join(", ")}.` : null);
      }
    } catch (err) {
      if (request === searchRequest.current) setSearchError(err instanceof ApiError ? err.message : String(err));
    } finally {
      activeSearchRequest.current = null;
      if (pendingSearch.current !== null) void runSearch(pendingSearch.current);
      else setSearchLoading(false);
    }
  }

  function showMoreEntries() {
    if (!entries || !sourceId) return;
    if (listStart + 500 < entries.length) setListStart((start) => start + 500);
    else if (nextCursor) loadDir(sourceId, path, nextCursor, Math.floor(entries.length / 500) * 500);
  }

  function showMoreHits() {
    if (!searchHits) return;
    if (searchStart + 500 < searchHits.length) setSearchStart((start) => start + 500);
    else if (searchCursor) void runSearch(query, searchCursor);
  }

  return (
    // Handy: Quellen über der Liste statt fest 192 px daneben.
    <div className="flex h-full flex-col gap-4 p-4 sm:p-6 lg:flex-row">
      {transferRuns.map((run) => <TransferSubscription key={run.id} run={run} onEvent={onTransferEvent} />)}
      <div className={`w-full shrink-0 ${sources?.length === 0 ? "lg:max-w-xl" : "lg:w-48"}`}>
        <h2 className="mb-2 text-lg font-semibold">Dateien</h2>
        {notice && (
          <p role="status" data-testid="files-link-notice" className="mb-2 rounded-lg border border-amber-400/25 bg-amber-400/[0.07] px-3 py-2 text-xs text-amber-100/90">
            {notice}
          </p>
        )}
        {error && <p className="text-sm text-red-400">Fehler: {error}</p>}
        {!sources && !error && <p className="text-sm opacity-60">Lade …</p>}
        {sources && sources.length === 0 && (
          <EmptyState
            compact
            icon="folder-open"
            testId="files-no-sources"
            title="Noch keine Dateiquellen"
            text={
              canManageExtensions
                ? "Dateien kommen von Modulen. Schalte unter Einstellungen → Erweiterungen eines ein, zum Beispiel Terminal (Dateien auf deinen Servern, dafür braucht der Server einen SSH-Zugang) oder Nextcloud."
                : "Dateien kommen von Modulen. Sobald ein Administrator eines einschaltet, erscheinen sie hier. Dateien auf Servern sieht nur, wer auch Befehle auf Servern ausführen darf."
            }
            action={
              canManageExtensions || canWriteHosts ? (
                <>
                  {canManageExtensions && <ButtonLink to="/settings/extensions">Module ansehen</ButtonLink>}
                  {canWriteHosts && <ButtonLink to="/settings/hosts" variant={canManageExtensions ? "secondary" : "primary"}>Server &amp; Zugänge</ButtonLink>}
                </>
              ) : undefined
            }
          />
        )}
        <ul className="text-sm">
          {sources?.map((s) => (
            <li key={s.source_id}>
              <button
                type="button"
                onClick={() => {
                  setSourceId(s.source_id);
                  setPath("/");
                  clearSearch();
                  setNotice(null);
                }}
                onDragOver={canDropAt(s.source_id, `side:${s.source_id}`)}
                onDragLeave={() => setDropTargetKey((k) => (k === `side:${s.source_id}` ? null : k))}
                onDrop={(e) => handleSourceDrop(e, s.source_id)}
                title={s.caps.write ? `Datei hier ablegen, um sie in einen Ordner von '${s.label}' zu kopieren` : undefined}
                className={`w-full rounded px-2 py-1 text-left ${sourceId === s.source_id ? "bg-white/10 font-medium" : "opacity-80 hover:opacity-100"} ${dropTargetKey === `side:${s.source_id}` ? "outline outline-2 outline-[var(--color-accent)]" : ""}`}
              >
                <SourceLabel source={s} host={s.host_id ? sourceHosts[s.host_id] : undefined} />
              </button>
            </li>
          ))}
        </ul>
        {places.length > 0 && (
          <div className="mt-4" data-testid="files-places">
            <h3 className="mb-1 px-2 text-xs font-semibold opacity-60">Wichtige Orte</h3>
            <ul className="text-sm">
              {places.map((place) => (
                <li key={place.path}>
                  <button
                    type="button"
                    onClick={() => {
                      setPath(place.path);
                      clearSearch();
                      setMessage(null);
                    }}
                    title={place.hint ? `${place.hint} (${place.path})` : place.path}
                    className={`flex w-full items-center gap-2 rounded px-2 py-1 text-left ${path === place.path ? "bg-white/10 font-medium" : "opacity-80 hover:opacity-100"}`}
                  >
                    <Icon name={place.icon} size={14} className="flex-none" />
                    <span className="min-w-0 truncate">{place.label}</span>
                  </button>
                </li>
              ))}
            </ul>
          </div>
        )}
      </div>

      {/* Ohne Quelle gibt es nichts zu durchsuchen oder zu zeigen -- der Leerzustand links reicht. */}
      <div className={`min-w-0 flex-1 ${sources?.length === 0 ? "hidden" : ""}`}>
        <div className="mb-2 flex flex-wrap items-center gap-2 text-sm">
          {breadcrumbs().map((c, i) => (
            <span key={c.path}>
              {i > 0 && <span className="opacity-40"> / </span>}
              <button
                type="button"
                className={`opacity-80 hover:opacity-100 hover:underline ${dropTargetKey === `crumb:${c.path}` ? "rounded outline outline-2 outline-[var(--color-accent)]" : ""}`}
                onClick={() => setPath(c.path)}
                onDragOver={sourceId ? canDropAt(sourceId, `crumb:${c.path}`) : undefined}
                onDragLeave={() => setDropTargetKey((k) => (k === `crumb:${c.path}` ? null : k))}
                onDrop={(e) => sourceId && void handleDrop(e, sourceId, c.path)}
              >
                {c.label}
              </button>
            </span>
          ))}
        </div>

        <div className="mb-3 flex flex-wrap items-center gap-2">
          <input
            className="rounded bg-white/10 px-2 py-1 text-sm"
            placeholder="Suche über alle Quellen …"
            aria-label="Suchbegriff"
            aria-describedby={searchError ? "files-search-error" : undefined}
            aria-invalid={Boolean(searchError)}
            value={query}
            onChange={(e) => {
              setQuery(e.target.value);
              clearSearch();
            }}
            onKeyDown={(e) => e.key === "Enter" && void runSearch(query)}
          />
          <button type="button" disabled={searchLoading} onClick={() => void runSearch(query)} className="rounded bg-white/10 px-2 py-1 text-xs hover:bg-white/20">
            Suchen
          </button>
          {activeSource?.caps.mkdir && (
            <button type="button" onClick={() => void mkdir()} className="rounded bg-white/10 px-2 py-1 text-xs hover:bg-white/20">
              + Ordner
            </button>
          )}
          {activeSource?.caps.write && (
            <>
              <input
                ref={fileInputRef}
                type="file"
                className="hidden"
                onChange={(e) => {
                  const file = e.target.files?.[0];
                  if (file) void upload(file);
                  e.target.value = "";
                }}
              />
              <button
                type="button"
                disabled={busy}
                onClick={() => fileInputRef.current?.click()}
                className="rounded bg-white/10 px-2 py-1 text-xs hover:bg-white/20 disabled:opacity-40"
              >
                Hochladen
              </button>
            </>
          )}
        </div>
        {searchError && <p id="files-search-error" role="alert" className="mb-2 text-sm text-red-400">{searchError}</p>}
        {message && <p className="mb-2 text-sm opacity-80">{message}</p>}
        {uploadProgress && (
          <div className="mb-2">
            <p className="mb-1 text-xs opacity-70">
              '{uploadProgress.name}' wird hochgeladen … {uploadProgress.percent}%
            </p>
            <div role="progressbar" aria-valuenow={uploadProgress.percent} aria-valuemin={0} aria-valuemax={100} className="h-1.5 w-full overflow-hidden rounded bg-white/10">
              <div className="h-full bg-[var(--color-accent)] transition-[width]" ref={styleRef({ width: `${uploadProgress.percent}%` })} />
            </div>
          </div>
        )}

        {searchHits && (
          <div className="mb-4">
            <div className="mb-1 flex items-center justify-between">
              <h3 className="text-sm font-semibold opacity-80">Suchergebnisse für '{query}'</h3>
              <button type="button" onClick={clearSearch} className="text-xs opacity-60 hover:opacity-100">
                schließen
              </button>
            </div>
            {searchWarning && <>
              <p role="status" className="mb-1 text-sm text-amber-300">
                Die Suche ist unvollständig. Mindestens eine Ordnerliste oder ein Dateiinhalt konnte nicht gelesen werden.
              </p>
              <p className="mb-1 text-sm text-amber-300">{searchWarning}</p>
            </>}
            <ul className="text-sm">
              {searchHits.length === 0 && !searchError && !searchWarning && <li className="opacity-60">Keine Treffer.</li>}
              {searchHits.slice(searchStart, searchStart + 500).map((hit) => (
                <li key={`${hit.source_id}:${hit.entry.path}`} className="py-0.5">
                  <span className="opacity-50">{hit.source_id}</span> {hit.entry.path}
                </li>
              ))}
            </ul>
            <p className="text-xs opacity-70">
              {searchTotal === null ? `${searchHits.length} Treffer geladen.` : `${searchHits.length} von ${searchTotal} Treffern geladen. Noch ${Math.max(0, searchTotal - searchHits.length)} nicht geladen.`}
              {searchCursor && searchTotal === null ? " Weitere Treffer vorhanden." : ""}
            </p>
            {searchHits.length > 0 && <p className="text-xs opacity-70">Anzeige: Treffer {searchStart + 1} bis {Math.min(searchStart + 500, searchHits.length)}.</p>}
            {searchStart > 0 && <button type="button" onClick={() => setSearchStart((start) => Math.max(0, start - 500))}>Vorherige Treffer</button>}
            {(searchStart + 500 < searchHits.length || searchCursor) && (
              <button type="button" disabled={searchLoading} onClick={showMoreHits}>Weitere Treffer laden</button>
            )}
          </div>
        )}

        {preview && sourceId && (
          <FilePreview
            key={`${sourceId}:${preview.entry.path}`}
            sourceId={sourceId}
            entry={preview.entry}
            kind={preview.kind}
            onClose={closePreview}
            onDownload={() => void download(preview.entry)}
          />
        )}
        {!entries && !error && <p className="text-sm opacity-60">Lade …</p>}
        {entries && entries.length === 0 && <p className="text-sm opacity-60">Leer.</p>}
        {entries && entries.length > 0 && (
          <div className="overflow-x-auto">
            <table role="table" className={CARD_TABLE}>
              <thead role="rowgroup" className={CARD_HEAD}>
                <tr role="row" className="border-b border-white/10 text-left text-xs opacity-60">
                  <th role="columnheader" className="py-1 w-1/2">Name</th>
                  <th role="columnheader" className="py-1 whitespace-nowrap">Größe</th>
                  <th role="columnheader" className="py-1 whitespace-nowrap">Geändert</th>
                  <th role="columnheader" className="py-1 whitespace-nowrap">Aktionen</th>
                </tr>
              </thead>
              <tbody role="rowgroup" className={CARD_BODY}>
                {entries.slice(listStart, listStart + 500).map((entry) => (
                  <tr role="row"
                    key={entry.path}
                    draggable={canTransfer(entry)}
                    onDragStart={(e) => onEntryDragStart(e, entry)}
                    onDragEnd={onEntryDragEnd}
                    onDragOver={entry.is_dir && sourceId ? canDropAt(sourceId, `dir:${entry.path}`) : undefined}
                    onDragLeave={entry.is_dir ? () => setDropTargetKey((k) => (k === `dir:${entry.path}` ? null : k)) : undefined}
                    onDrop={entry.is_dir && sourceId ? (e) => void handleDrop(e, sourceId, entry.path) : undefined}
                    title={canTransfer(entry) ? "Ziehen, um in eine andere Quelle oder einen Ordner zu kopieren" : undefined}
                    className={[
                      CARD_ROW,
                      "bg-white/5 sm:bg-transparent",
                      canTransfer(entry) && "cursor-grab active:cursor-grabbing",
                      draggingPath === entry.path && "opacity-40",
                      dropTargetKey === `dir:${entry.path}` && "outline outline-2 outline-[var(--color-accent)]",
                    ]
                      .filter(Boolean)
                      .join(" ")}
                  >
                    <td role="cell" className={`${CARD_CELL_PLAIN} py-1.5 break-words`}>
                      {entry.is_dir ? (
                        <button type="button" className="hover:underline" onClick={() => setPath(entry.path)}>
                          {entry.name}
                        </button>
                      ) : (
                        <span>{isBrokenLink(entry) ? "" : "⠿ "}{entry.name}</span>
                      )}
                      {entry.metadata?.symlink === true && <LinkMark />}
                      {isBrokenLink(entry) && (
                        <span className="ml-2 text-xs text-amber-400" title="Das Ziel des Links fehlt oder lässt sich nicht lesen.">
                          Link ins Leere
                        </span>
                      )}
                    </td>
                    <td role="cell" data-label="Größe" className={`${CARD_CELL} py-1.5 whitespace-nowrap opacity-70`}>{entry.is_dir ? "" : formatSize(entry.size)}</td>
                    <td role="cell" data-label="Geändert" className={`${CARD_CELL} py-1.5 whitespace-nowrap opacity-70`}>{entry.modified_at ? new Date(entry.modified_at).toLocaleString("de-DE") : ""}</td>
                    <td role="cell" className={`${CARD_CELL_PLAIN} py-1.5 whitespace-nowrap`}>
                      {(canTransfer(entry) || activeSource?.caps.rename || activeSource?.caps.remove) && (
                        <div className="flex flex-wrap gap-1.5 sm:flex-nowrap">
                          {canTransfer(entry) && previewKind(entry) && (
                            <button
                              type="button"
                              aria-pressed={preview?.entry.path === entry.path}
                              onClick={() => {
                                const kind = previewKind(entry);
                                setPreview(preview?.entry.path === entry.path || !kind ? null : { entry, kind });
                              }}
                              className="rounded bg-white/10 px-1.5 py-0.5 text-xs hover:bg-white/20"
                            >
                              Ansehen
                            </button>
                          )}
                          {canTransfer(entry) && (
                            <button type="button" disabled={busy} onClick={() => void download(entry)} className="rounded bg-white/10 px-1.5 py-0.5 text-xs hover:bg-white/20">
                              Laden
                            </button>
                          )}
                          {canTransfer(entry) && sourceId && (
                            <button
                              type="button"
                              onClick={() => setPicker({
                                file: { sourceId, path: entry.path, name: entry.name },
                                targetSourceId: null,
                                isCurrentSession: currentSessionGuard(),
                              })}
                              className="rounded bg-white/10 px-1.5 py-0.5 text-xs hover:bg-white/20"
                            >
                              Kopieren nach …
                            </button>
                          )}
                          {activeSource?.caps.rename && (
                            <button type="button" onClick={() => void rename(entry)} className="rounded bg-white/10 px-1.5 py-0.5 text-xs hover:bg-white/20">
                              Umbenennen
                            </button>
                          )}
                          {activeSource?.caps.remove && (
                            <button type="button" onClick={() => void remove(entry)} className="rounded bg-red-500/20 px-1.5 py-0.5 text-xs hover:bg-red-500/30">
                              Löschen
                            </button>
                          )}
                        </div>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
        {entries && (
          <div className="mt-2 flex flex-wrap gap-3 text-sm">
            <p>
              {total === null ? `${entries.length} Einträge geladen.` : `${entries.length} von ${total} Einträgen geladen. Noch ${Math.max(0, total - entries.length)} nicht geladen.`}
              {nextCursor && total === null ? " Weitere Einträge vorhanden." : ""}
            </p>
            {entries.length > 0 && <p>Anzeige: Einträge {listStart + 1} bis {Math.min(listStart + 500, entries.length)}.</p>}
            {listStart > 0 && <button type="button" onClick={() => setListStart((start) => Math.max(0, start - 500))}>Vorherige Einträge</button>}
            {(listStart + 500 < entries.length || nextCursor) && (
              <button type="button" disabled={listLoading} onClick={showMoreEntries}>Weitere laden</button>
            )}
          </div>
        )}
      </div>
      <FolderPickerDialog
        open={picker !== null}
        onOpenChange={(open) => !open && setPicker(null)}
        sources={sources ?? []}
        fileName={picker?.file.name ?? ""}
        initialSourceId={picker?.targetSourceId ?? null}
        moveSourceId={sources?.find((s) => s.source_id === picker?.file.sourceId && s.caps.rename)?.source_id ?? null}
        isCurrentSession={picker?.isCurrentSession}
        onConfirm={onPicked}
      />
    </div>
  );
}

/** Name der Quelle; bei einer Server-Quelle davor die Status-Ampel und dahinter das Betriebssystem. */
function SourceLabel({ source, host }: { source: FileSourceOut; host: SourceHost | undefined }) {
  if (!host) return <>{source.label}</>;
  const off = isGone(host) ? "nicht mehr vorhanden" : isSwitchedOff(host) ? "aus" : "";
  const detail = [osLabel(host.os_family), off].filter(Boolean).join(" · ");
  return (
    <span className="flex items-center gap-2" data-testid={`source-host-${source.source_id}`}>
      <StatusDot status={host.status} powerState={host.power_state} goneSince={host.gone_since} />
      <span className="min-w-0 truncate">{source.label}</span>
      {detail && <span className="ml-auto flex-none text-xs opacity-50">{detail}</span>}
    </span>
  );
}
