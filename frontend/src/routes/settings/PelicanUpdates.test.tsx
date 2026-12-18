import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { ApiError, api } from "../../lib/api";
import { browserNavigation } from "../../lib/restore";
import { useAuthStore } from "../../state/auth";
import { PelicanUpdates, pelicanTiming } from "./PelicanUpdates";
import { UpdatesCard, type UpdateStatus } from "./UpdatesCard";

const BASE: UpdateStatus = {
  current: "0.15.0", latest: "0.15.2", available: true, channel: "stable", enabled: true,
  checked_at: null, source: "cache", official_image: true, official_image_name: "ghcr.io/nodvard/deck-pelican",
  helper: false, approved: true, latest_digest: `sha256:${"f".repeat(64)}`,
  pelican: { configured: true, panel: "https://panel.example", pending: false, last_result: null },
};

beforeEach(() => {
  vi.spyOn(browserNavigation, "assign").mockImplementation(() => undefined);
  useAuthStore.setState({
    accessToken: "tok", status: "authenticated",
    user: { id: "u1", username: "owner", display_name: "Owner", email: null, is_owner: true, locale: "de", permissions: ["*"] },
  });
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.useRealTimers();
  pelicanTiming.pollMs = 3000;
  pelicanTiming.timeoutMs = 30 * 60 * 1000;
});

it("zeigt unter Pelican den Update-Knopf ohne Helfer-Anleitung", async () => {
  vi.spyOn(api, "get").mockImplementation(async (path) => path === "/system/updates" ? BASE : {});
  render(<UpdatesCard />);
  expect(await screen.findByRole("button", { name: "Jetzt aktualisieren" })).toBeEnabled();
  expect(screen.getByText("Signierte Freigabe für das Pelican-Abbild geprüft.")).toBeInTheDocument();
  expect(screen.getByText(`${BASE.official_image_name}@${BASE.latest_digest}`)).toBeInTheDocument();
  expect(screen.queryByTestId("helper-section")).not.toBeInTheDocument();
  expect(screen.queryByTestId("manual-update-guide")).not.toBeInTheDocument();
  expect(screen.getByRole("combobox", { name: "Welche Versionen" })).toBeDisabled();
});

it.each(["r1", undefined])("verfolgt nach Jetzt suchen einen Neustart aus einem anderen Tab (%s)", async (requestId) => {
  pelicanTiming.pollMs = 10;
  const pending = { ...BASE, pelican: { ...BASE.pelican!, pending: true, pending_id: requestId } };
  const done = { ...BASE, current: "0.15.2", available: false, pelican: { ...BASE.pelican!, last_result: {
    request_id: "r1", from: "0.15.0", to: "0.15.2", current: "0.15.2", success: true,
  } } };
  let open = false;
  const get = vi.spyOn(api, "get").mockImplementation(async (path) => path === "/system/updates" ? (open ? done : BASE) : {});
  const post = vi.spyOn(api, "post").mockImplementation(async () => { open = true; return pending; });
  render(<UpdatesCard />);
  expect(await screen.findByRole("button", { name: "Jetzt aktualisieren" })).toBeEnabled();
  fireEvent.click(screen.getByRole("button", { name: "Jetzt suchen" }));

  await screen.findByText(/Warte auf den Neustart/);
  expect(post).toHaveBeenCalledWith("/system/updates/check");
  await screen.findByText(/Letztes Update auf Version 0.15.2 abgeschlossen/);
  expect(get.mock.calls.filter(([path]) => path === "/system/updates")).toHaveLength(2);
  expect(browserNavigation.assign).toHaveBeenCalledTimes(requestId ? 1 : 0);
});

it.each([
  { ...BASE, approved: false },
  { ...BASE, official_image: false },
  { ...BASE, available: false },
  { ...BASE, latest_digest: null },
  { ...BASE, pelican: { ...BASE.pelican!, configured: false } },
])("sperrt den Knopf ohne Voraussetzungen", (status) => {
  render(<PelicanUpdates status={status} onStatus={vi.fn()} />);
  expect(screen.getByRole("button", { name: "Jetzt aktualisieren" })).toBeDisabled();
});

it("zeigt ohne Schlüssel beide Wege zum Update", () => {
  render(<PelicanUpdates status={{ ...BASE, pelican: { ...BASE.pelican!, configured: false } }} onStatus={vi.fn()} />);
  expect(screen.getByText(/Hinterlege ihn unten unter Pelican-Zugang oder starte den Server/)).toBeInTheDocument();
  expect(screen.getByText("Pelican-Zugang hinterlegen")).toBeInTheDocument();
});

it("verweist andere Konten ohne Schlüssel nicht auf das Formular", () => {
  useAuthStore.setState({ user: { ...useAuthStore.getState().user!, is_owner: false } });
  render(<PelicanUpdates status={{ ...BASE, pelican: { ...BASE.pelican!, configured: false } }} onStatus={vi.fn()} />);
  expect(screen.getByText("Kein Client-API-Schlüssel hinterlegt.")).toBeInTheDocument();
  expect(screen.queryByText(/Hinterlege ihn unten/)).not.toBeInTheDocument();
});

it("verbirgt die Zugangseingabe vor anderen Konten", () => {
  useAuthStore.setState({ user: { ...useAuthStore.getState().user!, is_owner: false } });
  render(<PelicanUpdates status={BASE} onStatus={vi.fn()} />);
  expect(screen.queryByText("Pelican-Zugang ersetzen")).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Jetzt aktualisieren" })).toBeDisabled();
});

it("speichert den Zugang mit Bestätigung und leert die geheimen Felder", async () => {
  const put = vi.spyOn(api, "put").mockResolvedValue({ configured: true, panel: "https://panel.example" });
  vi.spyOn(api, "get").mockResolvedValue(BASE);
  render(<PelicanUpdates status={BASE} onStatus={vi.fn()} />);
  fireEvent.click(screen.getByText("Pelican-Zugang ersetzen"));
  fireEvent.change(screen.getByLabelText("Client-API-Schlüssel"), { target: { value: "plcn_secret" } });
  fireEvent.change(screen.getByLabelText("Anmeldepasswort zur Bestätigung"), { target: { value: "passwort" } });
  fireEvent.change(screen.getByLabelText("Zwei-Faktor-Code (falls eingerichtet)"), { target: { value: "123456" } });
  fireEvent.click(screen.getByRole("button", { name: "Zugang speichern" }));
  await screen.findByText("Pelican-Zugang gespeichert.");
  expect(put).toHaveBeenCalledWith("/system/updates/pelican", {
    panel: "https://panel.example", api_key: "plcn_secret", current_password: "passwort", totp_code: "123456",
  });
  expect(screen.getByLabelText("Client-API-Schlüssel")).toHaveValue("");
  expect(screen.getByLabelText("Anmeldepasswort zur Bestätigung")).toHaveValue("");
});

it("zeigt einen Fehler beim Speichern ohne den Schlüssel erneut anzuzeigen", async () => {
  vi.spyOn(api, "put").mockRejectedValue(new ApiError(403, "Bestätigung fehlgeschlagen."));
  render(<PelicanUpdates status={BASE} onStatus={vi.fn()} />);
  fireEvent.click(screen.getByText("Pelican-Zugang ersetzen"));
  fireEvent.change(screen.getByLabelText("Client-API-Schlüssel"), { target: { value: "plcn_secret" } });
  fireEvent.change(screen.getByLabelText("Anmeldepasswort zur Bestätigung"), { target: { value: "passwort" } });
  fireEvent.click(screen.getByRole("button", { name: "Zugang speichern" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Bestätigung fehlgeschlagen.");
  expect(screen.getByLabelText("Client-API-Schlüssel")).toHaveValue("");
});

it("fordert den Neustart mit Passwort an und übernimmt danach die laufende Version", async () => {
  pelicanTiming.pollMs = 10;
  const post = vi.spyOn(api, "post").mockResolvedValue({ request_id: "r1", action: "update", from: "0.15.0", to: "0.15.2" });
  const next = { ...BASE, current: "0.15.2", available: false, pelican: { ...BASE.pelican!, last_result: {
    request_id: "r1", from: "0.15.0", to: "0.15.2", current: "0.15.2", success: true,
  } } };
  vi.spyOn(api, "get").mockResolvedValue(next);
  const received = vi.fn();
  render(<PelicanUpdates status={BASE} onStatus={received} />);
  fireEvent.click(screen.getByRole("button", { name: "Jetzt aktualisieren" }));
  const form = screen.getByRole("form", { name: "Auf Version 0.15.2 aktualisieren" });
  fireEvent.change(within(form).getByLabelText("Anmeldepasswort zur Bestätigung"), { target: { value: "passwort" } });
  fireEvent.submit(form);
  await screen.findByText(/Warte auf den Neustart/);
  expect(post).toHaveBeenCalledWith("/system/updates/apply", { version: "0.15.2", current_password: "passwort" });
  await waitFor(() => expect(received).toHaveBeenCalledWith(next));
  expect(browserNavigation.assign).toHaveBeenCalledWith("/settings/system");
});

it("verfolgt den gespeicherten Auftrag auch nach einem Timeout des Neustartaufrufs", async () => {
  pelicanTiming.pollMs = 10;
  vi.spyOn(api, "post").mockRejectedValue(new ApiError(502, "Pelican antwortet nicht rechtzeitig.", {
    code: "pelican_timeout", request_id: "r1",
  }));
  const pending = { ...BASE, pelican: { ...BASE.pelican!, pending: true, pending_id: "r1" } };
  const done = { ...BASE, current: "0.15.2", available: false, pelican: { ...BASE.pelican!, last_result: {
    request_id: "r1", from: "0.15.0", to: "0.15.2", current: "0.15.2", success: true,
  } } };
  const get = vi.spyOn(api, "get").mockResolvedValueOnce(pending).mockResolvedValue(done);
  const received = vi.fn();
  render(<PelicanUpdates status={BASE} onStatus={received} />);
  fireEvent.click(screen.getByRole("button", { name: "Jetzt aktualisieren" }));
  const form = screen.getByRole("form", { name: "Auf Version 0.15.2 aktualisieren" });
  fireEvent.change(within(form).getByLabelText("Anmeldepasswort zur Bestätigung"), { target: { value: "passwort" } });
  fireEvent.submit(form);

  await screen.findByText(/Warte auf den Neustart/);
  await waitFor(() => expect(received).toHaveBeenCalledWith(done));
  expect(get).toHaveBeenCalledTimes(2);
  expect(browserNavigation.assign).toHaveBeenCalledOnce();
});

it("zeigt bei einer unklaren Panel-Antwort den Grund und verfolgt den Auftrag weiter", async () => {
  pelicanTiming.pollMs = 10;
  const unclear = "Das Panel antwortet mit HTTP 502. Der Neustart kann trotzdem laufen. Prüfe den Server im Panel.";
  vi.spyOn(api, "post").mockRejectedValue(new ApiError(502, unclear, { code: "pelican_restart_unclear", request_id: "r1" }));
  const pending = { ...BASE, pelican: { ...BASE.pelican!, pending: true, pending_id: "r1" } };
  const failed = { ...BASE, pelican: { ...BASE.pelican!, last_result: {
    request_id: "r1", from: "0.15.0", to: "0.15.2", current: "0.15.0", success: false,
  } } };
  let polls = 0;
  vi.spyOn(api, "get").mockImplementation(async () => (++polls < 3 ? pending : failed));
  const received = vi.fn();
  render(<PelicanUpdates status={BASE} onStatus={received} />);
  fireEvent.click(screen.getByRole("button", { name: "Jetzt aktualisieren" }));
  const form = screen.getByRole("form", { name: "Auf Version 0.15.2 aktualisieren" });
  fireEvent.change(within(form).getByLabelText("Anmeldepasswort zur Bestätigung"), { target: { value: "passwort" } });
  fireEvent.submit(form);

  expect(await screen.findByRole("alert")).toHaveTextContent(unclear);
  expect(screen.getByText(/Warte auf den Neustart/)).toBeInTheDocument();
  await waitFor(() => expect(received).toHaveBeenCalledWith(failed));
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  expect(browserNavigation.assign).not.toHaveBeenCalled();
});

it("nennt den Grund einer abgelehnten Neustart-Anfrage", async () => {
  vi.spyOn(api, "post").mockRejectedValue(new ApiError(502, "Pelican hat die Anfrage abgelehnt: Berechtigung fehlt."));
  render(<PelicanUpdates status={BASE} onStatus={vi.fn()} />);
  fireEvent.click(screen.getByRole("button", { name: "Jetzt aktualisieren" }));
  const form = screen.getByRole("form", { name: "Auf Version 0.15.2 aktualisieren" });
  fireEvent.change(within(form).getByLabelText("Anmeldepasswort zur Bestätigung"), { target: { value: "passwort" } });
  fireEvent.submit(form);
  expect(await screen.findByRole("alert")).toHaveTextContent("Berechtigung fehlt.");
});

it("meldet ein lokales altes Abbild nach dem Neustart als Fehler", () => {
  render(<PelicanUpdates status={{ ...BASE, pelican: { ...BASE.pelican!, last_result: {
    from: "0.15.0", to: "0.15.2", current: "0.15.0", success: false,
  } } }} onStatus={vi.fn()} />);
  expect(screen.getByRole("status")).toHaveTextContent("fehlgeschlagen: Es läuft Version 0.15.0");
});

it("verwendet nach der Ablehnung im anderen Tab kein Ergebnis eines früheren Auftrags", async () => {
  pelicanTiming.pollMs = 10;
  const old = { ...BASE, pelican: { ...BASE.pelican!, last_result: {
    request_id: "r0", from: "0.14.9", to: "0.15.0", current: "0.15.0", success: true,
  } } };
  vi.spyOn(api, "get").mockResolvedValue(old);
  const received = vi.fn();
  render(<PelicanUpdates status={{ ...old, pelican: { ...old.pelican, pending: true, pending_id: "r1" } }} onStatus={received} />);

  await waitFor(() => expect(received).toHaveBeenCalledWith(old));
  expect(browserNavigation.assign).not.toHaveBeenCalled();
});

it("folgt einem offenen Neustart nach dem Laden der Seite auch bei vorübergehendem Ausfall", async () => {
  pelicanTiming.pollMs = 10;
  vi.spyOn(api, "get").mockRejectedValueOnce(new ApiError(503, "nicht erreichbar"))
    .mockResolvedValue({ ...BASE, current: "0.15.0", pelican: { ...BASE.pelican!, last_result: {
      from: "0.15.0", to: "0.15.2", current: "0.15.0", success: false,
    } } });
  const received = vi.fn();
  render(<PelicanUpdates status={{ ...BASE, pelican: { ...BASE.pelican!, pending: true } }} onStatus={received} />);
  expect(screen.getByText(/Warte auf den Neustart/)).toBeInTheDocument();
  await waitFor(() => expect(received).toHaveBeenCalledOnce());
  expect(browserNavigation.assign).not.toHaveBeenCalled();
});

it.each([-3600_000, 3600_000])("meldet einen ausbleibenden Neustart nach einem Uhrsprung von %s ms", async (shift) => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "Date", "performance"] });
  pelicanTiming.pollMs = 10;
  pelicanTiming.timeoutMs = 30;
  vi.spyOn(api, "get").mockRejectedValue(new ApiError(503, "nicht erreichbar"));
  render(<PelicanUpdates status={{ ...BASE, pelican: { ...BASE.pelican!, pending: true } }} onStatus={vi.fn()} />);
  vi.setSystemTime(Date.now() + shift);
  await act(async () => { await vi.advanceTimersByTimeAsync(20); });
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  await act(async () => { await vi.advanceTimersByTimeAsync(10); });
  expect(screen.getByRole("alert")).toHaveTextContent("Der Neustart wurde nicht rechtzeitig bestätigt.");
  expect(browserNavigation.assign).not.toHaveBeenCalled();
});
