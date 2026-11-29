import { useEffect, useRef, useState } from "react";

import { authedFetch, errorText } from "../../../_shared/frontend/src/api";

const MAX_LINES = 2000;

type Entry = { text: string; note?: boolean };

export function shellHref(hostId: string, bot: string): string {
  return `/terminal?${new URLSearchParams({ host: hostId, scope: "bot", ref: bot }).toString()}`;
}

export function BotConsole({ hostId, bot, running }: { hostId: string; bot: string; running: boolean }): JSX.Element {
  const [entries, setEntries] = useState<Entry[]>([]);
  const [held, setHeld] = useState<Entry[] | null>(null);
  const [search, setSearch] = useState("");
  const [ended, setEnded] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);
  const box = useRef<HTMLPreElement | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    setEntries([]);
    setHeld(null);
    setEnded(null);
    setError(null);

    const add = (added: Entry[]) => setEntries((prev) => {
      const next = prev.concat(added);
      return next.length > MAX_LINES ? next.slice(next.length - MAX_LINES) : next;
    });

    const read = async () => {
      try {
        const res = await authedFetch(
          `/ext/gameserver/bots/hosts/${encodeURIComponent(hostId)}/${encodeURIComponent(bot)}/logs`,
          { signal: controller.signal },
        );
        if (controller.signal.aborted) return;
        if (!res.ok || !res.body) throw new Error(await errorText(res));
        const reader = res.body.getReader();
        const decoder = new TextDecoder();
        let rest = "";
        let reason: string | null = null;
        for (;;) {
          const { value, done } = await reader.read();
          if (controller.signal.aborted) return;
          if (done) break;
          rest += decoder.decode(value, { stream: true });
          const parts = rest.split("\n");
          rest = parts.pop() ?? "";
          const added: Entry[] = [];
          for (const part of parts) {
            if (!part) continue;
            const event = JSON.parse(part) as { line?: string; note?: string; end?: string };
            if (typeof event.line === "string") added.push({ text: event.line });
            else if (typeof event.note === "string") added.push({ text: event.note, note: true });
            else if (typeof event.end === "string") reason = event.end;
          }
          if (added.length > 0) add(added);
        }
        setEnded(reason ?? "Die Verbindung zum Live-Log ist abgebrochen.");
      } catch (err) {
        if (controller.signal.aborted) return;
        setError(err instanceof Error ? err.message : String(err));
      }
    };
    void read();
    return () => controller.abort();
  }, [hostId, bot, attempt]);

  const shown = held ?? entries;
  const needle = search.trim().toLowerCase();
  const visible = needle ? shown.filter((e) => e.text.toLowerCase().includes(needle)) : shown;

  useEffect(() => {
    if (!held && box.current) box.current.scrollTop = box.current.scrollHeight;
  }, [entries, held]);

  return (
    <div className="space-y-2 rounded-lg border border-white/10 p-3" data-testid={`bot-console-${bot}`}>
      <div className="flex flex-wrap items-center gap-2">
        <input
          type="search" className="input w-48" placeholder="Im Log suchen" aria-label="Im Log suchen"
          value={search} onChange={(e) => setSearch(e.target.value)}
        />
        <button type="button" className="btn-secondary" onClick={() => setHeld(held ? null : entries)}>
          {held ? "Weiter" : "Pause"}
        </button>
        {(ended || error) && <button type="button" className="btn-secondary" onClick={() => setAttempt((n) => n + 1)}>Neu verbinden</button>}
        {running && <a className="btn-secondary" href={shellHref(hostId, bot)}>Shell öffnen</a>}
      </div>
      {held && <p className="text-sm text-white/55">Angehalten. Neue Zeilen erscheinen nach „Weiter“.</p>}
      {error && <p role="alert" className="text-sm text-amber-300">{error}</p>}
      <pre ref={box} aria-label={`Live-Log von ${bot}`} className="max-h-80 overflow-auto whitespace-pre-wrap break-all rounded bg-black/40 p-2 text-xs">
        {visible.length === 0 && !error
          ? <span className="text-white/55">{needle ? "Keine Zeile passt zur Suche." : ended ? "Der Log ist leer." : "Warte auf Ausgaben …"}</span>
          : visible.map((entry, index) => (
            <span key={index} className={entry.note ? "block text-amber-300" : "block"}>{entry.text}</span>
          ))}
      </pre>
      {ended && <p role="status" className="text-sm text-white/55">{ended}</p>}
      <p className="text-sm text-white/55">
        Geheimnisse des Bots erscheinen hier als ***, wenn sie wörtlich oder in einer gängigen Kodierung im Log stehen; anders verpackte Werte erkennt Deck nicht. In der Logdatei von Docker auf dem Server stehen sie weiter im Klartext, wenn dein Bot sie ausgibt.
        Die Shell läuft als der Benutzer des Bots; das ist bequem, aber keine Sicherheitsgrenze.
      </p>
    </div>
  );
}
