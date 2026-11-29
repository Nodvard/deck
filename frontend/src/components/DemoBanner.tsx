/** Einklappbarer Hinweis auf Beispieldaten mit Löschknopf für berechtigte Nutzer. */
import { FlaskConical, Loader2 } from "lucide-react";
import { useEffect, useState } from "react";
import { Link } from "react-router-dom";

import { canManageDemo, useDemoStatus, useRemoveDemo } from "../lib/demo";
import { useAuthStore } from "../state/auth";

export function DemoBanner() {
  const [expanded, setExpanded] = useState(() => {
    try {
      return window.sessionStorage.getItem("nodvard-deck.demo-banner-seen") !== "1";
    } catch {
      return true;
    }
  });
  const can = useAuthStore((s) => s.hasPermission);
  const status = useDemoStatus(can("hosts.read"));
  const { run, busy, error } = useRemoveDemo();
  const data = status.data;
  useEffect(() => {
    if (!data?.active) return;
    try {
      window.sessionStorage.setItem("nodvard-deck.demo-banner-seen", "1");
    } catch {
      setExpanded(true);
    }
  }, [data?.active]);
  if (!data?.active) return null;
  return (
    <div
      role="status"
      data-testid="demo-banner"
      data-expanded={expanded}
      className="demo-banner flex flex-none flex-col gap-2 border-b border-amber-400/25 bg-amber-500/15 px-4 py-2 text-sm text-amber-100 sm:flex-row sm:items-center sm:gap-3 sm:px-6"
    >
      <FlaskConical size={16} className="hidden flex-none text-amber-300 sm:block" aria-hidden />
      <button type="button" className="demo-banner-summary flex items-center gap-1 text-left font-semibold min-[481px]:hidden" onClick={() => setExpanded((value) => !value)} aria-expanded={expanded}>
        Beispieldaten <span className="font-normal underline underline-offset-2">Details</span>
      </button>
      <p className={`min-w-0 flex-1 break-words ${expanded ? "" : "max-[480px]:hidden"}`}>
        <strong className="font-semibold">Du siehst Beispieldaten.</strong>{" "}
        <span className={`text-amber-100/80 ${expanded ? "" : "max-[480px]:hidden"}`}>
          Alles hier ist ausgedacht
          {canManageDemo(can) ? "." : " – ein Administrator kann sie löschen."}
        </span>{" "}
        <span className={`text-amber-100/80 ${expanded ? "" : "max-[480px]:hidden"}`} data-testid="demo-modules-hint">
          Wie viel davon zu sehen ist, hängt von den eingeschalteten Modulen ab
          {can("extensions.manage") ? (
            <>
              {" "}
              (<Link to="/settings/extensions" className="underline underline-offset-2 hover:text-amber-50">Module ansehen</Link>).
            </>
          ) : "."}
        </span>
        {error && <span role="alert" className="mt-1 block text-red-200">{error}</span>}
      </p>
      {canManageDemo(can) && (
        <button
          type="button"
          onClick={() => void run(data)}
          disabled={busy}
          className={`inline-flex flex-none items-center justify-center gap-1.5 self-start rounded-lg border border-amber-300/40 bg-amber-400/15 px-3 py-1.5 text-sm font-medium text-amber-50 transition hover:bg-amber-400/25 disabled:cursor-not-allowed disabled:opacity-60 sm:self-auto ${expanded ? "" : "max-[480px]:hidden"}`}
        >
          {busy && <Loader2 size={14} className="animate-spin" />}
          Beispieldaten löschen
        </button>
      )}
    </div>
  );
}
