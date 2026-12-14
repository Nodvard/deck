/**
 * Karte für `x-qr-url` mit eigenen QR-Feldern oder dem Link und Hinweis aus `url` und `text`.
 */
import { useEffect, useState } from "react";

import { QrCode } from "../../components/QrCode";
import { api } from "../../lib/api";
import { Card } from "./ui";

interface QrLinkAnswer {
  url?: string | null;
  text?: string | null;
  error?: string | null;
  qr_url?: string | null;
  qr_text?: string | null;
}

type Loaded = { state: "loading" } | { state: "failed" } | { state: "ready"; data: QrLinkAnswer };

export function QrLinkCard({
  path, enabled, reloadKey, unsaved,
}: {
  path: string;
  /** Eine ausgeschaltete Erweiterung hat die Route nicht: dann gar nicht erst fragen. */
  enabled: boolean;
  /** Ändert sich nach jedem Speichern, dann wird neu geladen. */
  reloadKey: number;
  /** Das Formular hat Änderungen, die noch nicht gespeichert sind (der Code zeigt den gespeicherten Stand). */
  unsaved: boolean;
}) {
  const [result, setResult] = useState<Loaded>({ state: "loading" });

  useEffect(() => {
    if (!enabled) return;
    let alive = true;
    setResult({ state: "loading" });
    api.get<QrLinkAnswer>(path)
      .then((data) => alive && setResult({ state: "ready", data }))
      .catch(() => alive && setResult({ state: "failed" }));
    return () => { alive = false; };
  }, [path, enabled, reloadKey]);

  const data = result.state === "ready" ? result.data : undefined;
  const url = data?.qr_url || data?.url;
  let body: JSX.Element;
  if (!enabled) {
    body = <p className="text-sm text-white/55">Der QR-Code erscheint, sobald die Erweiterung eingeschaltet ist.</p>;
  } else if (result.state === "loading") {
    body = <p className="text-sm text-white/50">Lade …</p>;
  } else if (result.state === "failed") {
    body = <p role="alert" className="text-sm text-red-300">Der QR-Code konnte nicht geladen werden.</p>;
  } else if (!url) {
    body = <p role="status" className="text-sm text-amber-200/90">{result.data.error || "Es lässt sich noch kein QR-Code berechnen."}</p>;
  } else {
    const hint = result.data.qr_url ? result.data.qr_text : result.data.text;
    body = (
      <div className="flex flex-wrap items-start gap-5">
        <QrCode value={url} label="QR-Code" size={176} />
        <div className="min-w-[14rem] flex-1 space-y-2">
          {hint && <p className="text-sm text-white/70">{hint}</p>}
          <p data-testid="qr-link" className="break-all rounded-lg border border-white/10 bg-black/25 px-3 py-2 font-mono text-xs text-white/80">{url}</p>
        </div>
      </div>
    );
  }

  return (
    <Card title="QR-Code" description="Berechnet aus den gespeicherten Einstellungen. Nach dem Speichern aktualisiert.">
      {body}
      {enabled && unsaved && (
        <p role="status" className="mt-3 text-xs text-amber-200/80">Du hast Änderungen, die noch nicht gespeichert sind. Der Code zeigt den gespeicherten Stand.</p>
      )}
    </Card>
  );
}
