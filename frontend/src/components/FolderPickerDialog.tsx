/** Beschreibbare Quelle und Zielordner für Transfers wählen; der Dateiname bleibt erhalten. */
import * as Dialog from "@radix-ui/react-dialog";
import { useEffect, useLayoutEffect, useRef, useState } from "react";

import { api, ApiError, apiFetch } from "../lib/api";
import { currentSessionGuard } from "../state/auth";

export interface PickerSource {
  source_id: string;
  label: string;
  caps: { write: boolean; mkdir: boolean };
}

interface DirEntry {
  name: string;
  path: string;
  is_dir: boolean;
}

interface DirPage {
  items: DirEntry[];
  next_cursor?: string | null;
  total?: number | null;
}

export interface FolderChoice {
  sourceId: string;
  dirPath: string;
  move: boolean;
}

function joinPath(base: string, name: string): string {
  return base === "/" ? `/${name}` : `${base}/${name}`;
}

function parentOf(path: string): string {
  const idx = path.lastIndexOf("/");
  return idx <= 0 ? "/" : path.slice(0, idx);
}

export function FolderPickerDialog({
  open,
  onOpenChange,
  sources,
  fileName,
  initialSourceId,
  moveSourceId,
  isCurrentSession = currentSessionGuard(),
  onConfirm,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  sources: PickerSource[];
  fileName: string;
  initialSourceId: string | null;
  moveSourceId: string | null;
  isCurrentSession?: () => boolean;
  onConfirm: (choice: FolderChoice) => void;
}) {
  const writable = sources.filter((s) => s.caps.write);
  const [sourceId, setSourceId] = useState<string | null>(null);
  const [path, setPath] = useState("/");
  const [dirs, setDirs] = useState<DirEntry[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [newFolder, setNewFolder] = useState<string | null>(null);
  const [move, setMove] = useState(false);
  const [nextCursor, setNextCursor] = useState<string | null>(null);
  const [loaded, setLoaded] = useState(0);
  const [total, setTotal] = useState<number | null>(null);
  const [loading, setLoading] = useState(false);
  const [start, setStart] = useState(0);
  const [reload, setReload] = useState(0);
  const requestId = useRef(0);
  const view = useRef<symbol | null>(null);
  useLayoutEffect(() => {
    view.current = open ? Symbol() : null;
    return () => { view.current = null; };
  }, [open, sourceId, path]);

  useEffect(() => {
    if (!open) return;
    const start = writable.find((s) => s.source_id === initialSourceId) ?? writable[0];
    setSourceId(start?.source_id ?? null);
    setPath("/");
    setMove(false);
    setNewFolder(null);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- nur beim Öffnen neu setzen
  }, [open, initialSourceId]);

  useEffect(() => {
    if (!open || !sourceId) return;
    let cancelled = false;
    const startedIn = view.current;
    const isCurrentView = () => !cancelled && view.current === startedIn;
    requestId.current++;
    setDirs(null);
    setError(null);
    setNextCursor(null);
    setLoaded(0);
    setTotal(null);
    setStart(0);
    setLoading(false);
    api
      .get<DirPage>(`/files/${encodeURIComponent(sourceId)}/list?path=${encodeURIComponent(path)}&paged=true`)
      .then((res) => {
        if (!isCurrentView()) return;
        setDirs(res.items.filter((e) => e.is_dir).sort((a, b) => a.name.localeCompare(b.name)));
        setNextCursor(res.next_cursor ?? null);
        setLoaded(res.items.length);
        setTotal(res.total ?? null);
      })
      .catch((err: unknown) => {
        if (isCurrentView()) setError(err instanceof ApiError ? err.message : String(err));
      });
    return () => {
      cancelled = true;
      requestId.current++;
    };
  }, [open, sourceId, path, reload]);

  const source = writable.find((s) => s.source_id === sourceId) ?? null;
  const canMove = source !== null && sourceId === moveSourceId;
  const moving = canMove && move;

  async function loadMore() {
    if (!sourceId || !nextCursor || loading) return;
    const startedIn = view.current;
    const request = ++requestId.current;
    const isCurrentView = () => view.current === startedIn && request === requestId.current;
    setLoading(true);
    setError(null);
    try {
      const res = await api.get<DirPage>(`/files/${encodeURIComponent(sourceId)}/list?path=${encodeURIComponent(path)}&paged=true&cursor=${encodeURIComponent(nextCursor)}`);
      if (!isCurrentView()) return;
      const folders = res.items.filter((entry) => entry.is_dir).sort((a, b) => a.name.localeCompare(b.name));
      setDirs((previous) => [...(previous ?? []), ...folders]);
      setLoaded((previous) => previous + res.items.length);
      setNextCursor(res.next_cursor ?? null);
      setTotal(res.total ?? null);
    } catch (err) {
      if (!isCurrentView()) return;
      if (err instanceof ApiError && err.status === 400) {
        setNextCursor(null);
        setReload((value) => value + 1);
      } else {
        setError(err instanceof ApiError ? err.message : String(err));
      }
    } finally {
      if (isCurrentView()) setLoading(false);
    }
  }

  async function createFolder() {
    if (!sourceId || !newFolder?.trim()) return;
    const startedIn = view.current;
    const isCurrentView = () => isCurrentSession() && view.current === startedIn;
    const target = joinPath(path, newFolder.trim());
    try {
      await apiFetch(`/files/${encodeURIComponent(sourceId)}/mkdir`, {
        method: "POST", body: JSON.stringify({ path: target }), isCurrentSession,
      });
      if (!isCurrentView()) return;
      setNewFolder(null);
      setPath(target);
    } catch (err) {
      if (isCurrentView()) setError(err instanceof ApiError ? err.message : String(err));
    }
  }

  const crumbs = [{ label: source?.label ?? "/", path: "/" }];
  let acc = "";
  for (const part of path.split("/").filter(Boolean)) {
    acc += `/${part}`;
    crumbs.push({ label: part, path: acc });
  }

  return (
    <Dialog.Root open={open} onOpenChange={onOpenChange}>
      <Dialog.Portal>
        <Dialog.Overlay className="fixed inset-0 bg-scrim/60" />
        <Dialog.Content className="fixed left-1/2 top-1/2 flex max-h-[85vh] w-full max-w-[min(100vw-2rem,42rem)] -translate-x-1/2 -translate-y-1/2 flex-col rounded-lg border border-white/10 bg-[var(--color-surface)] p-4 shadow-xl">
          <Dialog.Title className="mb-1 text-lg font-semibold">Zielordner wählen</Dialog.Title>
          <Dialog.Description className="mb-3 text-sm opacity-70">
            Wohin soll '{fileName}'? Quelle links, Ordner rechts.
          </Dialog.Description>

          <div className="flex min-h-0 flex-1 flex-col gap-3 sm:flex-row">
            <ul className="max-h-32 shrink-0 space-y-0.5 sm:max-h-none sm:w-44 overflow-auto text-sm" aria-label="Zielquelle">
              {writable.map((s) => (
                <li key={s.source_id}>
                  <button
                    type="button"
                    onClick={() => {
                      if (sourceId !== s.source_id) {
                        setMove(false);
                        setNewFolder(null);
                      }
                      setSourceId(s.source_id);
                      setPath("/");
                    }}
                    aria-pressed={s.source_id === sourceId}
                    className={`w-full break-words rounded px-2 py-1 text-left ${s.source_id === sourceId ? "bg-white/10 font-medium" : "opacity-80 hover:opacity-100"}`}
                  >
                    {s.label}
                  </button>
                </li>
              ))}
            </ul>

            <div className="flex min-w-0 flex-1 flex-col">
              <nav className="mb-2 flex flex-wrap items-center gap-1 text-sm" aria-label="Pfad im Ziel">
                {crumbs.map((c, i) => (
                  <span key={c.path}>
                    {i > 0 && <span className="opacity-40"> / </span>}
                    <button type="button" onClick={() => setPath(c.path)} className="opacity-80 hover:underline hover:opacity-100">
                      {c.label}
                    </button>
                  </span>
                ))}
              </nav>
              <ul className="min-h-40 flex-1 overflow-auto rounded border border-white/10 text-sm" aria-label="Ordner">
                {path !== "/" && (
                  <li>
                    <button type="button" onClick={() => setPath(parentOf(path))} className="w-full px-2 py-1 text-left opacity-70 hover:bg-white/5">
                      ↑ ..
                    </button>
                  </li>
                )}
                {!dirs && !error && <li className="px-2 py-1 opacity-60">Lade …</li>}
                {error && <li className="px-2 py-1 text-red-400">{error}</li>}
                {dirs?.length === 0 && <li className="px-2 py-1 opacity-60">{nextCursor ? "Bisher keine Unterordner geladen." : "Keine Unterordner."}</li>}
                {dirs?.slice(start, start + 500).map((d) => (
                  <li key={d.path}>
                    <button type="button" onClick={() => setPath(d.path)} className="w-full break-words px-2 py-1 text-left hover:bg-white/5">
                      {d.name}
                    </button>
                  </li>
                ))}
              </ul>
              {dirs && <p className="text-xs opacity-70">{total === null ? `${loaded} Einträge geladen.` : `${loaded} von ${total} Einträgen geladen. Noch ${Math.max(0, total - loaded)} nicht geladen.`}{nextCursor && total === null ? " Weitere Einträge vorhanden." : ""}</p>}
              {start > 0 && <button type="button" onClick={() => setStart((value) => Math.max(0, value - 500))}>Vorherige Ordner</button>}
              {dirs && start + 500 < dirs.length && <button type="button" onClick={() => setStart((value) => value + 500)}>Weitere Ordner zeigen</button>}
              {nextCursor && <button type="button" disabled={loading} onClick={() => void loadMore()}>Weitere laden</button>}
              {source?.caps.mkdir && (
                <div className="mt-2 flex items-center gap-2 text-xs">
                  {newFolder === null ? (
                    <button type="button" onClick={() => setNewFolder("")} className="rounded bg-white/10 px-2 py-1 hover:bg-white/20">
                      + Neuer Ordner hier
                    </button>
                  ) : (
                    <>
                      <input
                        autoFocus
                        value={newFolder}
                        onChange={(e) => setNewFolder(e.target.value)}
                        onKeyDown={(e) => e.key === "Enter" && void createFolder()}
                        placeholder="Ordnername"
                        aria-label="Name des neuen Ordners"
                        className="rounded bg-white/10 px-2 py-1"
                      />
                      <button type="button" onClick={() => void createFolder()} className="rounded bg-white/10 px-2 py-1 hover:bg-white/20">
                        Anlegen
                      </button>
                      <button type="button" onClick={() => setNewFolder(null)} className="opacity-60 hover:opacity-100">
                        Abbrechen
                      </button>
                    </>
                  )}
                </div>
              )}
            </div>
          </div>

          <div className="mt-4 flex flex-wrap items-center gap-3 border-t border-white/10 pt-3 text-sm">
            <p className="min-w-0 flex-1 break-all text-xs opacity-70">
              Ziel: {source?.label ?? "?"} · {joinPath(path, fileName)}
            </p>
            {canMove && (
              <label className="flex items-center gap-1 text-xs">
                <input type="checkbox" checked={move} onChange={(e) => setMove(e.target.checked)} />
                Verschieben
              </label>
            )}
            {moveSourceId && source && !canMove && (
              <p className="text-xs opacity-70">Verschieben ist nur innerhalb derselben Quelle möglich.</p>
            )}
            <Dialog.Close asChild>
              <button type="button" className="rounded bg-white/10 px-3 py-1.5 hover:bg-white/20">
                Abbrechen
              </button>
            </Dialog.Close>
            <button
              type="button"
              disabled={!sourceId}
              onClick={() => {
                if (!sourceId) return;
                onConfirm({ sourceId, dirPath: path, move: moving });
                onOpenChange(false);
              }}
              className="rounded bg-[var(--color-accent)] px-3 py-1.5 font-medium text-[var(--color-background)] disabled:opacity-40"
            >
              {moving ? "Hierher verschieben" : "Hierher kopieren"}
            </button>
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}
