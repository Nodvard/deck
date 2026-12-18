import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { HelperUpdates } from "./HelperUpdates";

afterEach(() => vi.unstubAllGlobals());

const confirmedTarget = {
  address: "server.example", port: 22, known_keys: { "ssh-ed25519": "SHA256:beispiel" },
  credential_id: "zugang", username: "deck",
};

it("behält das ausgewählte SSH-Ziel bei einer Aktualisierung der Übersicht bei", async () => {
  const fetchMock = vi.fn().mockResolvedValue(new Response("[]", { status: 200 }));
  vi.stubGlobal("fetch", fetchMock);
  const target = { address: "server.example", port: 2222, known_keys: { "ssh-ed25519": "SHA256:vorher" },
    credential_id: "zugang-vorher", username: "deck-vorher" };
  const hosts = [{ id: "a", name: "Server A", target }];
  const onFinished = vi.fn();
  const { rerender } = render(<HelperUpdates hosts={hosts} attemptsRemaining={10} onFinished={onFinished} />);
  fireEvent.click(screen.getByRole("button", { name: "Hilfsskripte aktualisieren" }));
  fireEvent.click(screen.getByRole("checkbox", { name: /Server A/ }));
  const changed = { address: "neu.example", port: 22, known_keys: { "ssh-ed25519": "SHA256:nachher" },
    credential_id: "zugang-nachher", username: "deck-nachher" };
  rerender(<HelperUpdates hosts={[{ ...hosts[0], target: changed }]} attemptsRemaining={10} onFinished={onFinished} />);
  expect(screen.getByRole("checkbox", { name: /server\.example:2222.*SHA256:vorher/ })).toBeChecked();
  expect(screen.getByText("Standardzugang: deck-vorher")).toBeInTheDocument();
  fireEvent.change(screen.getByLabelText("Passwort"), { target: { value: "Einmal-Passwort" } });
  fireEvent.click(screen.getByRole("button", { name: "Ausgewählte Server aktualisieren" }));
  await waitFor(() => expect(onFinished).toHaveBeenCalledOnce());
  expect(JSON.parse(fetchMock.mock.calls[0][1].body).targets).toEqual({ a: target });
});

it("aktualisiert mehrere Server mit einer Anmeldung und zeigt Teilerfolge", async () => {
  const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify([
    { host_id: "a", updated: true, detail: "Hilfsskripte aktualisiert." },
    { host_id: "b", updated: false, detail: "Anmeldung fehlgeschlagen." },
  ]), { status: 200, headers: { "Content-Type": "application/json" } }));
  vi.stubGlobal("fetch", fetchMock);
  const updated = vi.fn();
  const hosts = [{ id: "a", name: "Server A", target: confirmedTarget }, { id: "b", name: "Server B", target: confirmedTarget }];
  const { rerender } = render(<HelperUpdates hosts={hosts} attemptsRemaining={10} onFinished={updated} />);
  fireEvent.click(screen.getByRole("button", { name: "Hilfsskripte aktualisieren" }));
  expect(screen.getByRole("checkbox", { name: /Server A/ })).not.toBeChecked();
  fireEvent.click(screen.getByRole("checkbox", { name: /Server A/ }));
  fireEvent.click(screen.getByRole("checkbox", { name: /Server B/ }));
  fireEvent.change(screen.getByLabelText("Passwort"), { target: { value: "Einmal-Passwort" } });
  rerender(<HelperUpdates hosts={[...hosts, { id: "c", name: "Server C" }]} attemptsRemaining={10} onFinished={updated} />);
  expect(screen.getByRole("checkbox", { name: /Server C/ })).toBeDisabled();
  fireEvent.click(screen.getByRole("button", { name: "Ausgewählte Server aktualisieren" }));
  await screen.findByText("Server B: Anmeldung fehlgeschlagen.");
  expect(screen.getByText("Server A: Hilfsskripte aktualisiert.")).toBeInTheDocument();
  expect(screen.getByLabelText("Passwort")).toHaveValue("");
  const [url, init] = fetchMock.mock.calls[0];
  expect(String(url)).toContain("/hosts/helpers/update");
  expect(JSON.parse(init.body)).toEqual({
    host_ids: ["a", "b"], login_user: "root", password: "Einmal-Passwort", sudo_password_same: true,
    targets: { a: confirmedTarget, b: confirmedTarget },
  });
  await waitFor(() => expect(updated).toHaveBeenCalledOnce());
});

it("begrenzt die Auswahl auf die verbleibenden Versuche", () => {
  const hosts = Array.from({ length: 11 }, (_, i) => ({ id: String(i), name: `Server ${i + 1}`, target: confirmedTarget }));
  const onFinished = vi.fn();
  const { rerender } = render(<HelperUpdates hosts={hosts} attemptsRemaining={10} onFinished={onFinished} />);
  fireEvent.click(screen.getByRole("button", { name: "Hilfsskripte aktualisieren" }));
  expect(screen.getByText("Noch möglich: 10 Anmeldeversuche.")).toBeInTheDocument();
  screen.getAllByRole("checkbox").slice(0, 10).forEach((checkbox) => fireEvent.click(checkbox));
  expect(screen.getByRole("checkbox", { name: /Server 11\b/ })).toBeDisabled();
  expect(screen.getByRole("checkbox", { name: /Server 1\b/ })).toBeEnabled();
  fireEvent.change(screen.getByLabelText("Passwort"), { target: { value: "Einmal-Passwort" } });
  const submit = screen.getByRole("button", { name: "Ausgewählte Server aktualisieren" });
  expect(submit).toBeEnabled();
  rerender(<HelperUpdates hosts={hosts} attemptsRemaining={9} onFinished={onFinished} />);
  expect(submit).toBeDisabled();
  fireEvent.click(screen.getByRole("checkbox", { name: /Server 1\b/ }));
  expect(submit).toBeEnabled();
});
