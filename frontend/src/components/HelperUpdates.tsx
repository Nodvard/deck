import { useState } from "react";

import { apiFetch } from "../lib/api";
import type { HelperUpdateTarget } from "../lib/overview";

type Server = { id: string; name: string; target?: HelperUpdateTarget | null };
type SelectedServer = Server & { target: HelperUpdateTarget };
type Result = { host_id: string; updated: boolean; detail: string };

export function HelperUpdates({ hosts, attemptsRemaining, onFinished }: {
  hosts: Server[];
  attemptsRemaining: number;
  onFinished: () => void | Promise<void>;
}) {
  const [open, setOpen] = useState(false);
  const [selectedHosts, setSelectedHosts] = useState<SelectedServer[]>([]);
  const [loginUser, setLoginUser] = useState("root");
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [messages, setMessages] = useState<string[]>([]);
  const selected = selectedHosts.filter((choice) => hosts.some((host) => host.id === choice.id));
  const canSubmit = !busy && selected.length > 0 && selected.length <= attemptsRemaining && !!password;
  if (!hosts.length && !messages.length) return null;

  return (
    <div className="space-y-3 px-4 py-3 text-sm">
      <button type="button" className="btn" disabled={busy} onClick={() => {
        setOpen(!open);
        setSelectedHosts([]);
        setPassword("");
      }}>
        Hilfsskripte aktualisieren
      </button>
      {open && (
        <form className="space-y-3" onSubmit={async (event) => {
          event.preventDefault();
          if (!canSubmit) return;
          setBusy(true);
          setMessages([]);
          const secret = password;
          setPassword("");
          try {
            const results = await apiFetch<Result[]>("/hosts/helpers/update", { method: "POST", body: JSON.stringify({
              host_ids: selected.map((host) => host.id), login_user: loginUser, password: secret, sudo_password_same: true,
              targets: Object.fromEntries(selected.map((host) => [host.id, host.target])),
            }) });
            setMessages(results.map((result) => `${selected.find((host) => host.id === result.host_id)?.name ?? result.host_id}: ${result.detail}`));
            setSelectedHosts([]);
          } catch (error) {
            setMessages([error instanceof Error ? error.message : "Aktualisierung fehlgeschlagen."]);
          } finally {
            try {
              await onFinished();
            } finally {
              setBusy(false);
            }
          }
        }}>
          <p>Wähle die Server mit demselben Administratorkonto. Das Passwort dient zur Anmeldung an diesen Servern.
            Es wird nicht gespeichert. Die sudo-Regeln für die Hilfsskripte gelten für den angezeigten Standardzugang.</p>
          <fieldset disabled={busy} className="space-y-2">
            <legend>Server</legend>
            <p>Noch möglich: {attemptsRemaining} {attemptsRemaining === 1 ? "Anmeldeversuch" : "Anmeldeversuche"}.</p>
            {attemptsRemaining === 0 && <p>Warte, bis wieder Anmeldeversuche frei sind.</p>}
            {hosts.map((host) => {
              const choice = selected.find((item) => item.id === host.id);
              const target = choice?.target ?? host.target;
              const keys = Object.entries(target?.known_keys ?? {});
              const hasCredential = !!target?.credential_id && !!target.username;
              const address = target?.address.includes(":") ? `[${target.address}]` : target?.address;
              return (
                <label key={host.id} className="flex items-start gap-2">
                  <input type="checkbox" checked={!!choice}
                    disabled={!choice && (!keys.length || !hasCredential || selected.length >= attemptsRemaining)}
                    onChange={(event) => {
                      if (event.target.checked && target) {
                        setSelectedHosts([...selectedHosts, { ...host, target }]);
                      } else {
                        setSelectedHosts(selectedHosts.filter((item) => item.id !== host.id));
                      }
                    }} />
                  <span className="min-w-0">{choice?.name ?? host.name}{" "}
                    {target && <span className="block break-all">{address}:{target.port}{" "}</span>}
                    {target?.username && <span className="block break-all">Standardzugang: {target.username}{" "}</span>}
                    {keys.length ? keys.map(([type, fingerprint]) => (
                      <span key={type} className="block break-all">{type} {fingerprint}{" "}</span>
                    )) : <span className="block">Bitte zuerst den Server-Schlüssel bestätigen.</span>}
                    {keys.length > 0 && !hasCredential && <span className="block">Lade die Übersicht neu, um den Standardzugang zu bestätigen.</span>}
                  </span>
                </label>
              );
            })}
            <label className="block">Administratorkonto
              <input className="input block w-full" value={loginUser} autoComplete="off" required
                onChange={(event) => setLoginUser(event.target.value)} />
            </label>
            <label className="block">Passwort
              <input className="input block w-full" type="password" value={password} autoComplete="new-password" required
                onChange={(event) => setPassword(event.target.value)} />
            </label>
            <p>Bei einem Konto mit sudo wird dasselbe Passwort auch für sudo verwendet.</p>
            <button type="submit" className="btn" disabled={!canSubmit}>
              {busy ? "Wird aktualisiert …" : "Ausgewählte Server aktualisieren"}
            </button>
          </fieldset>
        </form>
      )}
      <div role="status">{messages.map((message, index) => <p key={index}>{message}</p>)}</div>
    </div>
  );
}
