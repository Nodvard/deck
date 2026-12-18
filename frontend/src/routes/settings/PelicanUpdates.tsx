import { useCallback, useEffect, useState } from "react";

import { ApiError, api } from "../../lib/api";
import { browserNavigation } from "../../lib/restore";
import { AFTER_SUCCESS_PATH, requestUpdate } from "../../lib/updater";
import { useAuthStore } from "../../state/auth";
import { ConfirmForm } from "./UpdateHelper";
import type { UpdateStatus } from "./UpdatesCard";
import { Button, NoticeLine, errorText, inputClass, type Notice } from "./ui";

export interface PelicanStatus {
  configured: boolean;
  panel: string | null;
  pending: boolean;
  pending_id?: string | null;
  last_result: { request_id?: string | null; from: string; to: string; current: string; success: boolean } | null;
}

export const pelicanTiming = { pollMs: 3000, timeoutMs: 30 * 60 * 1000 };

export function PelicanUpdates({ status, onStatus }: { status: UpdateStatus; onStatus: (status: UpdateStatus) => void }) {
  const isOwner = useAuthStore((s) => Boolean(s.user?.is_owner));
  const [panel, setPanel] = useState(status.pelican?.panel ?? "");
  const [key, setKey] = useState("");
  const [password, setPassword] = useState("");
  const [code, setCode] = useState("");
  const [busy, setBusy] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const pendingRequest = status.pelican?.pending ? status.pelican.pending_id ?? "" : null;
  const [followedRequest, setFollowedRequest] = useState(pendingRequest);
  const following = followedRequest !== null;
  const [notice, setNotice] = useState<Notice>(null);

  const follow = useCallback((requestId: string) => {
    setConfirming(false);
    setNotice(null);
    setFollowedRequest(requestId);
  }, []);

  useEffect(() => {
    if (pendingRequest !== null) follow(pendingRequest);
  }, [follow, pendingRequest]);

  useEffect(() => {
    if (followedRequest === null) return;
    let active = true;
    let timer: ReturnType<typeof setTimeout>;
    const deadline = performance.now() + pelicanTiming.timeoutMs;
    async function poll() {
      try {
        const next = await api.get<UpdateStatus>("/system/updates");
        if (!active) return;
        const pelican = next.pelican;
        const result = pelican?.last_result;
        const matched = Boolean(followedRequest) && result?.request_id === followedRequest;
        const pending = pelican?.pending && (!followedRequest || pelican.pending_id === followedRequest);
        if (matched || !pending) {
          onStatus(next);
          setFollowedRequest(null);
          if (matched && result?.success) browserNavigation.assign(AFTER_SUCCESS_PATH);
          setNotice(followedRequest && !matched
            ? { kind: "error", text: "Für diesen Neustart liegt kein Ergebnis vor. Prüfe den Server im Panel." }
            : null);
          return;
        }
      } catch {
        // Deck ist während des Neustarts nicht erreichbar.
      }
      if (!active) return;
      if (performance.now() >= deadline) {
        setFollowedRequest(null);
        setNotice({ kind: "error", text: "Der Neustart wurde nicht rechtzeitig bestätigt. Prüfe den Server und die Konsole im Panel." });
        return;
      }
      timer = setTimeout(() => void poll(), pelicanTiming.pollMs);
    }
    timer = setTimeout(() => void poll(), pelicanTiming.pollMs);
    return () => { active = false; clearTimeout(timer); };
  }, [followedRequest, onStatus]);

  async function sendUpdate(pw: string, totp: string) {
    try {
      return await requestUpdate(status.latest!, pw, totp);
    } catch (err) {
      if (err instanceof ApiError && err.status === 502 && typeof err.detail === "object" && err.detail !== null) {
        const requestId = (err.detail as { request_id?: unknown }).request_id;
        if (typeof requestId === "string" && requestId) {
          // Der Auftrag steht, nur die Antwort des Panels ist unklar: weiter verfolgen und den Grund zeigen.
          follow(requestId);
          setNotice({ kind: "error", text: errorText(err) });
        }
      }
      throw err;
    }
  }

  async function save() {
    setBusy(true);
    setNotice(null);
    const payload = { panel, api_key: key, current_password: password, totp_code: code };
    setKey("");
    setPassword("");
    setCode("");
    try {
      await api.put("/system/updates/pelican", payload);
      onStatus(await api.get<UpdateStatus>("/system/updates"));
      setNotice({ kind: "ok", text: "Pelican-Zugang gespeichert." });
    } catch (err) {
      setNotice({ kind: "error", text: errorText(err) });
    } finally {
      setBusy(false);
    }
  }

  const pelican = status.pelican!;
  const last = pelican.last_result;
  const imageRef = status.available && status.approved && status.latest_digest
    ? `${status.official_image_name}@${status.latest_digest}` : null;
  const ready = isOwner && pelican.configured && Boolean(imageRef) && status.official_image && !pelican.pending;
  return (
    <section className="mt-4 space-y-3" aria-label="Pelican-Updates">
      <NoticeLine notice={notice} />
      <p className="text-sm text-white/70">Deck läuft unter Pelican. Beim Aktualisieren startet der Server neu und Wings lädt das Abbild.</p>
      <p className="text-xs text-white/55">
        {status.approved ? "Signierte Freigabe für das Pelican-Abbild geprüft." : "Keine gültige signierte Freigabe für das Pelican-Abbild vorhanden."}
      </p>
      {imageRef && <p className="text-sm">
        Trage vor dem Neustart dieses freigegebene Abbild im Panel ein.
        <code className="block break-all">{imageRef}</code>
      </p>}
      {!pelican.configured && <p className="text-sm">{isOwner
        ? "Kein Client-API-Schlüssel hinterlegt. Hinterlege ihn unten unter Pelican-Zugang oder starte den Server mit dem freigegebenen Abbild von Hand im Panel neu."
        : "Kein Client-API-Schlüssel hinterlegt."}</p>}
      {!isOwner && <p className="text-sm">Zugang hinterlegen und per Knopf aktualisieren kann nur der Inhaber dieser Installation (Owner).</p>}
      {last && !following && <p role="status" className="text-sm">{last.success
        ? `Letztes Update auf Version ${last.current} abgeschlossen und protokolliert.`
        : `Letztes Update auf Version ${last.to} fehlgeschlagen: Es läuft Version ${last.current}. Prüfe Abbild und Registry-Verbindung im Panel.`}</p>}
      {following ? <p role="status" className="text-sm">Warte auf den Neustart und die neue Version …</p> :
        <Button variant="primary" disabled={!ready} onClick={() => setConfirming(true)}>Jetzt aktualisieren</Button>}
      {confirming && !following && <ConfirmForm title={`Auf Version ${status.latest} aktualisieren`} submitLabel="Jetzt aktualisieren"
        variant="primary" send={sendUpdate} onCancel={() => setConfirming(false)}
        onSent={(requested) => follow(requested.request_id)}>
        <p className="text-sm">Der Pelican-Server wird mit dem freigegebenen Abbild neu gestartet. Lass die Abbild-Referenz im Panel bis zum Abschluss eingetragen.</p>
      </ConfirmForm>}
      {isOwner && <details>
        <summary className="cursor-pointer text-sm">Pelican-Zugang {pelican.configured ? "ersetzen" : "hinterlegen"}</summary>
        <p className="my-2 text-sm">Erstelle im Pelican-Konto unter API-Zugang einen Client-API-Schlüssel mit Zugriff auf diesen Server und dem Recht control.restart. Der Schlüssel wird verschlüsselt im Tresor gespeichert.</p>
        <form aria-label="Pelican-Zugang" className="space-y-2" onSubmit={(e) => { e.preventDefault(); void save(); }}>
          <label className="block text-sm">Panel-Adresse (HTTPS)<input className={inputClass} type="url" required value={panel} onChange={(e) => setPanel(e.target.value)} /></label>
          <label className="block text-sm">Client-API-Schlüssel<input className={inputClass} type="password" autoComplete="off" required value={key} onChange={(e) => setKey(e.target.value)} /></label>
          <label className="block text-sm">Anmeldepasswort zur Bestätigung<input className={inputClass} type="password" autoComplete="current-password" required value={password} onChange={(e) => setPassword(e.target.value)} /></label>
          <label className="block text-sm">Zwei-Faktor-Code (falls eingerichtet)<input className={inputClass} autoComplete="one-time-code" value={code} onChange={(e) => setCode(e.target.value)} /></label>
          <Button type="submit" busy={busy} disabled={busy || following || !key || !password || !panel}>Zugang speichern</Button>
        </form>
      </details>}
    </section>
  );
}
