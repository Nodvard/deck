import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { AutomationSettings } from "./AutomationSettings";
import { useAuthStore } from "../../state/auth";

let fetchMock: ReturnType<typeof vi.fn>;

beforeEach(() => {
  useAuthStore.setState({
    user: { id: "u1", username: "nico", display_name: "Nico", email: null, is_owner: true, locale: "de", permissions: ["*"] },
  });
  fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input).replace(/^\/api\/v1/, "");
    if (path === "/settings") return new Response(JSON.stringify([
      { key: "autonomy.mode", value: "propose" },
      { key: "autonomy.max_risk", value: "low" },
      { key: "security.deny_patterns", value: ["shutdown"] },
    ]));
    if (path === "/hosts") return new Response("[]");
    if (path === "/me") return new Response(JSON.stringify({ totp_enabled: true }));
    if (path === "/settings/security.deny_patterns" && init?.method === "PUT") return new Response("{}");
    throw new Error(`Unerwarteter Fetch: ${path}`);
  });
  vi.stubGlobal("fetch", fetchMock);
});

describe("Gesperrte Befehle", () => {
  it.each(["Hinzufügen", "Entfernen"])("bestätigt %s mit Passwort und Zwei-Faktor-Code", async (action) => {
    render(<AutomationSettings />);
    const input = await screen.findByRole("textbox", { name: "Neues Muster" });
    fireEvent.change(input, { target: { value: "reboot" } });
    fireEvent.click(screen.getByRole("button", { name: action }));
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === "PUT")).toHaveLength(0);
    fireEvent.change(await screen.findByLabelText("Anmeldepasswort zur Bestätigung"), { target: { value: "konto-pw" } });
    const submit = screen.getByRole("button", { name: "Bestätigen und speichern" });
    expect(submit).toBeDisabled();
    fireEvent.change(await screen.findByPlaceholderText("123456"), { target: { value: "123456" } });
    fireEvent.click(submit);
    await screen.findByText(action === "Hinzufügen" ? "Muster hinzugefügt." : "Muster entfernt.");
    const writes = fetchMock.mock.calls.filter(([, init]) => init?.method === "PUT");
    expect(writes).toHaveLength(1);
    expect(JSON.parse(writes[0][1]!.body as string)).toEqual({
      value: action === "Hinzufügen" ? ["shutdown", "reboot"] : [], current_password: "konto-pw", totp_code: "123456",
    });
  });

  it.each([
    ["Klick", ""], ["Enter", ""], ["Klick", "   "], ["Enter", "   "],
  ])("weist leere Muster mit %s zurück: %j", async (action, value) => {
    render(<AutomationSettings />);
    const input = await screen.findByRole("textbox", { name: "Neues Muster" });
    fireEvent.change(input, { target: { value } });
    if (action === "Klick") fireEvent.click(screen.getByRole("button", { name: "Hinzufügen" }));
    else fireEvent.keyDown(input, { key: "Enter" });

    expect(screen.getByRole("alert")).toHaveTextContent("Bitte ein Muster eingeben.");
    expect(input).toHaveAccessibleDescription("Bitte ein Muster eingeben.");
    expect(input).toHaveAttribute("aria-invalid", "true");
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === "PUT")).toHaveLength(0);

    fireEvent.change(input, { target: { value: "reboot" } });
    expect(screen.queryByRole("alert")).toBeNull();
    expect(input).toHaveAttribute("aria-invalid", "false");
    fireEvent.keyDown(input, { key: "Enter" });
    fireEvent.change(await screen.findByLabelText("Anmeldepasswort zur Bestätigung"), { target: { value: "konto-pw" } });
    fireEvent.change(await screen.findByPlaceholderText("123456"), { target: { value: "123456" } });
    fireEvent.click(screen.getByRole("button", { name: "Bestätigen und speichern" }));
    expect(await screen.findByText("Muster hinzugefügt.")).toBeInTheDocument();
    const writes = fetchMock.mock.calls.filter(([, init]) => init?.method === "PUT");
    expect(writes).toHaveLength(1);
    expect(JSON.parse(writes[0][1]!.body as string)).toEqual({
      value: ["shutdown", "reboot"], current_password: "konto-pw", totp_code: "123456",
    });
  });

  it.each([
    ["[", "Das ist kein gültiger regulärer Ausdruck."],
    [" shutdown ", "Dieses Muster steht schon in der Liste."],
  ])("prüft das Muster %j weiterhin", async (value, message) => {
    render(<AutomationSettings />);
    const input = await screen.findByRole("textbox", { name: "Neues Muster" });
    fireEvent.change(input, { target: { value } });
    fireEvent.click(screen.getByRole("button", { name: "Hinzufügen" }));
    expect(screen.getByRole("alert")).toHaveTextContent(message);
    expect(input).toHaveAccessibleDescription(message);
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === "PUT")).toHaveLength(0);
  });
});
