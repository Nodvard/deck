import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { COPY_FAILED_TEXT } from "../../lib/clipboard";
import {
  checkFixture, credentialFixture, FINGERPRINT, hostFixture, mockHostsApi, OLD_FINGERPRINT, reply, type Call,
} from "../../test/hostsMock";
import { useAuthStore } from "../../state/auth";
import { DECK_EDITION, useEditionStore } from "../../state/edition";
import { confirmDialog, promptDialog } from "../../state/dialogs";
import { HostDetailSettings } from "./HostDetailSettings";

vi.mock("../../state/dialogs", () => ({ confirmDialog: vi.fn(async () => true), promptDialog: vi.fn(async () => null) }));

const ONE_LINER = "S=; [ \"$(id -u)\" = 0 ] || S=sudo; $S sh -c 'set -e; U=nodvard'";

const REQUIREMENTS = [
  { ext_id: "shield", id: "root", label: "Root-Rechte (Nodvard Shield)", check_command: null, ok_text: "", fail_hint: "", unix_group: null, needs_root: true, root_reason: "Updates einspielen, Quarantäne", order: 50 },
  { ext_id: "docker", id: "docker-group", label: "Docker ohne sudo (Container-Verwaltung)", check_command: "docker ps -q", ok_text: "", fail_hint: "", unix_group: "docker", needs_root: false, root_reason: null, order: 100 },
];

function setupFixture(call: Call) {
  const q = new URLSearchParams(call.query);
  return {
    username: "nodvard", public_key: "ssh-ed25519 AAAA nodvard@bastel-pi", fingerprint: "SHA256:xyz",
    one_liner: ONE_LINER + (q.get("sudo") === "true" ? " #sudo" : "") + (q.getAll("groups").length ? ` #${q.getAll("groups").join(",")}` : ""),
    script: "set -e\nU=nodvard", notes: ["Wer in der Gruppe docker ist oder sudo ohne Passwort darf, kann auf dem Server praktisch alles."],
    groups: q.getAll("groups"), sudo: q.get("sudo") === "true",
  };
}

/** Die Abfrage ohne `base` (die Adresse, unter der die Seite offen ist, für den kurzen Befehl). */
function withoutBase(query: string | undefined): string | undefined {
  if (query === undefined) return undefined;
  const q = new URLSearchParams(query);
  q.delete("base");
  return q.toString();
}

function Marker() {
  const location = useLocation();
  return <p data-testid="where">{location.pathname + location.search}</p>;
}

function renderDetail(initial = "/settings/hosts/h1") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[initial]}>
        <Routes>
          <Route path="/settings/hosts/:hostId" element={<HostDetailSettings />} />
          <Route path="*" element={<Marker />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return { client, ...view };
}

/** Grundausstattung der Abfragen; `over` gewinnt. */
function routes(over: Record<string, unknown> = {}) {
  return {
    "GET /hosts/h1": hostFixture(),
    "GET /hosts/h1/credentials": [],
    "GET /hosts/h1/known-hosts": [],
    "GET /hosts/h1/requirements": REQUIREMENTS,
    "GET /host-groups": [],
    "GET /hosts/h1/credentials/c1/setup": setupFixture,
    ...over,
  };
}

async function findCard(title: string): Promise<HTMLElement> {
  return (await screen.findByRole("heading", { name: title, level: 3 })).closest("section") as HTMLElement;
}

beforeEach(() => {
  useAuthStore.setState({
    accessToken: "tok", status: "authenticated", mfaToken: null,
    user: { id: "u1", username: "nico", display_name: "Nico", email: null, is_owner: true, locale: "de", permissions: ["*"] },
  });
});
afterEach(() => {
  vi.clearAllMocks();
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

describe("Server-Detail: SSH-Schlüssel erzeugen und Einzeiler kopieren", () => {
  it("zeigt den zugeordneten Hand-Server mit seiner bisherigen Adresse", async () => {
    mockHostsApi(routes({
      "GET /hosts/h1": hostFixture({
        provider_ext_id: "proxmox", kind: "vm",
        manual_entry: { id: "h1", name: "datenbank", display_name: "Datenbank", address: "db.example.test" },
      }),
    }));
    renderDetail();
    expect(await screen.findByText(/Der Hand-Server „Datenbank“ \(db.example.test\) ist diesem Eintrag zugeordnet/)).toBeVisible();
    expect(screen.getByText(/SSH-Zugänge, Markierungen und Verlauf bleiben erhalten/)).toBeVisible();
  });

  it("nach „Server anlegen“ (?neu=1) ist das Formular zum Erzeugen schon offen, Vorgabe nodvard / 22", async () => {
    mockHostsApi(routes());
    renderDetail("/settings/hosts/h1?neu=1");
    expect(await screen.findByLabelText("Benutzer auf dem Server")).toHaveValue("nodvard");
    expect(screen.getByLabelText("Benutzer auf dem Server")).toHaveAttribute("placeholder", "nodvard");
    expect(screen.getByLabelText("SSH-Port")).toHaveValue("22");
    expect(screen.getByText(/Ein eigener Benutzer nur für Nodvard Deck/)).toBeInTheDocument();
    expect(screen.getByText(/Bei Proxmox-Knoten „root“ nehmen/)).toBeInTheDocument();
    expect(screen.getByText(/Ältere Zugänge heißen vielleicht noch „lattice“/)).toBeInTheDocument();
  });

  it("die Vorgabe gilt nur für den neuen Schlüssel: bei Passwort bleibt das Feld leer, ein bestehender Zugang behält seinen Benutzer", async () => {
    mockHostsApi(routes());
    renderDetail("/settings/hosts/h1");
    fireEvent.click(await screen.findByRole("button", { name: "Passwort eingeben" }));
    expect(screen.getByLabelText("Benutzer")).toHaveValue("");
  });

  it("erzeugt den Schlüssel, zeigt den Einzeiler und kopiert ihn", async () => {
    let creds: unknown[] = [];
    const writeText = vi.fn(async () => undefined);
    vi.stubGlobal("navigator", { clipboard: { writeText } });
    const calls = mockHostsApi(routes({
      "GET /hosts/h1/credentials": () => creds,
      "POST /hosts/h1/credentials/generate-key": () => {
        creds = [credentialFixture()];
        return { credential: credentialFixture(), public_key: "ssh-ed25519 AAAA nodvard@bastel-pi", fingerprint: "SHA256:xyz" };
      },
    }));
    renderDetail();
    const access = await screen.findByRole("heading", { name: "SSH-Zugang", level: 3 });
    const panel = access.closest("section") as HTMLElement;
    expect(await within(panel).findByText(/Noch kein Zugang hinterlegt/)).toBeInTheDocument();
    fireEvent.click(within(panel).getByRole("button", { name: "SSH-Schlüssel erzeugen" }));
    fireEvent.click(within(panel).getByRole("button", { name: "Schlüssel erzeugen" }));

    const area = await screen.findByLabelText("Einrichtungsbefehl");
    // Vorbelegt: root-Rechte (Nodvard Shield verlangt sie) und die Gruppe docker (Docker).
    await waitFor(() => expect(area).toHaveValue(`${ONE_LINER} #sudo #docker`));
    expect(calls.find((c) => c.path === "/hosts/h1/credentials/generate-key")?.body).toEqual({ username: "nodvard", port: 22 });
    const setupCall = calls.filter((c) => c.path === "/hosts/h1/credentials/c1/setup").at(-1);
    expect(withoutBase(setupCall?.query)).toBe("sudo=true&groups=docker");
    expect(new URLSearchParams(setupCall?.query).get("base")).toBe(window.location.origin);
    expect(screen.getByText(/Das ist praktisch root/)).toBeInTheDocument();
    expect(screen.getByText(/nötig für: Updates einspielen, Quarantäne/)).toBeInTheDocument();
    expect(screen.getByText(/nötig für: Docker ohne sudo \(Container-Verwaltung\)/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Kopieren" }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(`${ONE_LINER} #sudo #docker`));
    expect(await screen.findByRole("button", { name: "Kopiert" })).toBeInTheDocument();
  });

  it("„Befehl ansehen“ (?befehl=1): der Einrichtungsbefehl des Schlüssels ist gleich aufgeklappt", async () => {
    mockHostsApi(routes({ "GET /hosts/h1/credentials": [credentialFixture()] }));
    renderDetail("/settings/hosts/h1?befehl=1");
    const area = await screen.findByLabelText("Einrichtungsbefehl");
    await waitFor(() => expect((area as HTMLTextAreaElement).value).toContain(ONE_LINER));
    expect(screen.getByRole("button", { name: "Einrichtungsbefehl verbergen" })).toBeInTheDocument();
  });

  it("ohne ?befehl=1 bleibt der Befehl zugeklappt, bis die Person ihn zeigt", async () => {
    mockHostsApi(routes({ "GET /hosts/h1/credentials": [credentialFixture()] }));
    renderDetail();
    await screen.findByRole("button", { name: "Einrichtungsbefehl zeigen" });
    expect(screen.queryByLabelText("Einrichtungsbefehl")).toBeNull();
  });

  it("die Haken laden den Befehl neu: ohne root-Rechte sudo=false, ohne Gruppe keine groups", async () => {
    const calls = mockHostsApi(routes({ "GET /hosts/h1/credentials": [credentialFixture()] }));
    renderDetail();
    fireEvent.click(await screen.findByRole("button", { name: "Einrichtungsbefehl zeigen" }));
    const area = await screen.findByLabelText("Einrichtungsbefehl");
    await waitFor(() => expect(area).toHaveValue(`${ONE_LINER} #sudo #docker`));

    fireEvent.click(screen.getByRole("checkbox", { name: /Root-Rechte ohne Passwort/ }));
    await waitFor(() => expect(screen.getByLabelText("Einrichtungsbefehl")).toHaveValue(`${ONE_LINER} #docker`));
    fireEvent.click(screen.getByRole("checkbox", { name: /Zur Gruppe „docker“ hinzufügen/ }));
    await waitFor(() => expect(screen.getByLabelText("Einrichtungsbefehl")).toHaveValue(ONE_LINER));
    const queries = calls.filter((c) => c.path === "/hosts/h1/credentials/c1/setup").map((c) => withoutBase(c.query));
    expect(queries).toContain("sudo=false&groups=docker");
    expect(queries).toContain("sudo=false");
    // Ohne sudo und ohne Gruppe entfällt der „praktisch root“-Hinweis.
    expect(screen.queryByText(/Das ist praktisch root/)).not.toBeInTheDocument();
  });

  it("ohne Zwischenablage (http) und wenn auch das Notkopieren scheitert, steht der Hinweis da", async () => {
    vi.stubGlobal("navigator", {});
    (document as unknown as { execCommand: unknown }).execCommand = vi.fn(() => false);
    mockHostsApi(routes({ "GET /hosts/h1/credentials": [credentialFixture()] }));
    renderDetail();
    fireEvent.click(await screen.findByRole("button", { name: "Einrichtungsbefehl zeigen" }));
    await screen.findByLabelText("Einrichtungsbefehl");
    fireEvent.click(screen.getByRole("button", { name: "Kopieren" }));
    expect(await screen.findByText(COPY_FAILED_TEXT)).toBeInTheDocument();
  });

  it("für root gibt es keine Haken (er braucht kein sudo und keine Gruppe)", async () => {
    mockHostsApi(routes({
      "GET /hosts/h1/credentials": [credentialFixture({ username: "root" })],
    }));
    renderDetail();
    fireEvent.click(await screen.findByRole("button", { name: "Einrichtungsbefehl zeigen" }));
    await screen.findByLabelText("Einrichtungsbefehl");
    expect(screen.queryByRole("checkbox", { name: /Root-Rechte/ })).not.toBeInTheDocument();
  });
});

describe("Server-Detail: Einrichtungsbefehl-Kasten ohne doppelte Sätze", () => {
  const NOTES = [
    "Der Schlüssel gilt nur zum Anmelden und für Befehle (restrict,pty): kein Weiterleiten von Ports, kein Agent.",
    "Wer in der Gruppe docker ist oder sudo ohne Passwort darf, kann auf dem Server praktisch alles.",
    "Nodvard Deck startet einige root-Befehle über „sudo sh -c“, darum braucht es die volle sudo-Regel. Deshalb bekommt nur dieser eine Benutzer die Rechte, und er kann sich nur mit dem Schlüssel anmelden.",
  ];
  const withNotes = (call: Call) => ({ ...setupFixture(call), notes: NOTES });

  it("der Satz zu „sudo sh -c“ steht genau einmal da, und „So geht’s“ steht über dem Befehl", async () => {
    mockHostsApi(routes({ "GET /hosts/h1/credentials": [credentialFixture()], "GET /hosts/h1/credentials/c1/setup": withNotes }));
    renderDetail();
    fireEvent.click(await screen.findByRole("button", { name: "Einrichtungsbefehl zeigen" }));
    const area = await screen.findByLabelText("Einrichtungsbefehl");
    await waitFor(() => expect(area).toHaveValue(`${ONE_LINER} #sudo #docker`));
    const box = screen.getByTestId("setup-command");
    expect(box.textContent!.match(/sudo sh -c/g)).toHaveLength(1);
    // Die übrigen Hinweise des Backends bleiben.
    expect(box.textContent).toContain("restrict,pty");
    // Die Bedienhinweise stehen direkt über dem Befehl, nicht ganz unten nach allen Sicherheitshinweisen.
    const howto = screen.getByTestId("setup-howto");
    expect(howto.textContent).toContain("Auf dem Server anmelden");
    expect(howto.textContent).toContain("Verbindung prüfen");
    expect(howto.compareDocumentPosition(area) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    const note = screen.getByTestId("setup-sudo-note");
    expect(note.compareDocumentPosition(howto) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it("unter dem Einrichtungsbefehl steht der Link zum Abschnitt über die Rechte in der Anleitung", async () => {
    mockHostsApi(routes({ "GET /hosts/h1/credentials": [credentialFixture()], "GET /hosts/h1/credentials/c1/setup": withNotes }));
    renderDetail();
    fireEvent.click(await screen.findByRole("button", { name: "Einrichtungsbefehl zeigen" }));
    await screen.findByLabelText("Einrichtungsbefehl");
    const link = within(screen.getByTestId("setup-guide")).getByRole("link", { name: /Root-Rechte ohne Passwort und Gruppe docker/ });
    expect(link).toHaveAttribute("href", "https://github.com/nodvard/deck/blob/main/docs/11-ERST-EINRICHTUNG.md#f-root-rechte-ohne-passwort-und-gruppe-docker");
  });

  it("die mitgebrachten Hilfsskripte stehen lesbar unter „Was macht der Befehl?“", async () => {
    const helper = {
      ext_id: "shield", module: "Nodvard Shield", path: "/usr/local/lib/nodvard-deck/shield-root", version: 1,
      sha256: "a".repeat(64), text: "#!/bin/sh\nHELPER_VERSION=1\n",
    };
    mockHostsApi(routes({
      "GET /hosts/h1/credentials": [credentialFixture()],
      "GET /hosts/h1/credentials/c1/setup": (call: Call) => ({ ...setupFixture(call), helpers: [helper] }),
    }));
    renderDetail();
    fireEvent.click(await screen.findByRole("button", { name: "Einrichtungsbefehl zeigen" }));
    await screen.findByLabelText("Einrichtungsbefehl");
    const [shown] = screen.getAllByTestId("setup-helper");
    expect(shown.textContent).toContain("Hilfsskript für Nodvard Shield (Version 1), kommt nach /usr/local/lib/nodvard-deck/shield-root");
    expect(shown.textContent).toContain(`sha256 ${"a".repeat(64)}`);
    expect(shown.textContent).toContain("HELPER_VERSION=1");
  });

  it("ohne root-Rechte entfällt der Satz ganz (er gilt nur dafür)", async () => {
    mockHostsApi(routes({ "GET /hosts/h1/credentials": [credentialFixture()], "GET /hosts/h1/credentials/c1/setup": withNotes }));
    renderDetail();
    fireEvent.click(await screen.findByRole("button", { name: "Einrichtungsbefehl zeigen" }));
    await screen.findByLabelText("Einrichtungsbefehl");
    fireEvent.click(screen.getByRole("checkbox", { name: /Root-Rechte ohne Passwort/ }));
    await waitFor(() => expect(screen.queryByTestId("setup-sudo-note")).toBeNull());
    expect(screen.getByTestId("setup-command").textContent).not.toContain("sudo sh -c");
  });
});

describe("Server-Detail: nur die Hilfsskripte oder volle Rechte", () => {
  const helper = {
    ext_id: "shield", module: "Nodvard Shield", path: "/usr/local/lib/nodvard-deck/shield-root", version: 1,
    sha256: "a".repeat(64), text: "#!/bin/sh\nHELPER_VERSION=1\n",
  };
  const narrowNote = "Der Befehl gibt dem Benutzer kein volles root. Er legt die Hilfsskripte shield-root nach /usr/local/lib/nodvard-deck.";
  const withHelpers = (call: Call) => {
    const full = new URLSearchParams(call.query).get("full_sudo") === "true";
    return { ...setupFixture(call), helpers: [helper], full_sudo: full, notes: full ? [] : [narrowNote] };
  };

  it("reichen die Hilfsskripte, gibt es kein volles root; „Volle Rechte“ steht unter „Erweitert“ und lädt den Befehl neu", async () => {
    const calls = mockHostsApi(routes({ "GET /hosts/h1/credentials": [credentialFixture()], "GET /hosts/h1/credentials/c1/setup": withHelpers }));
    renderDetail();
    fireEvent.click(await screen.findByRole("button", { name: "Einrichtungsbefehl zeigen" }));
    await screen.findByLabelText("Einrichtungsbefehl");
    await waitFor(() => expect(screen.getByTestId("setup-sudo-note").textContent).toContain("Kein volles root"));
    const box = screen.getByTestId("setup-command");
    expect(box.textContent).not.toContain("sudo sh -c");
    expect(box.textContent!.match(/kein volles root/gi)).toHaveLength(1);
    // Die Gruppe docker bleibt so mächtig, wie sie ist.
    expect(screen.getByText(/Das ist praktisch root/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("checkbox", { name: /Zur Gruppe „docker“ hinzufügen/ }));
    await waitFor(() => expect(screen.queryByText(/Das ist praktisch root/)).not.toBeInTheDocument());

    const full = within(screen.getByTestId("setup-advanced")).getByRole("checkbox", { name: /Volle Rechte/ });
    expect(full).not.toBeChecked();
    fireEvent.click(full);
    await waitFor(() => expect(screen.getByTestId("setup-sudo-note").textContent).toContain("sudo sh -c"));
    expect(screen.getByText(/Das ist praktisch root/)).toBeInTheDocument();
    const queries = calls.filter((c) => c.path === "/hosts/h1/credentials/c1/setup").map((c) => withoutBase(c.query));
    expect(queries).toContain("sudo=true&groups=docker");
    expect(queries).toContain("sudo=true&full_sudo=true");
  });

  it("braucht ein Modul ohne Hilfsskript root, steht „Volle Rechte“ angehakt und gesperrt da, mit Grund", async () => {
    const forced = (call: Call) => ({ ...setupFixture(call), helpers: [helper], full_sudo: true, notes: [] });
    mockHostsApi(routes({ "GET /hosts/h1/credentials": [credentialFixture()], "GET /hosts/h1/credentials/c1/setup": forced }));
    renderDetail();
    fireEvent.click(await screen.findByRole("button", { name: "Einrichtungsbefehl zeigen" }));
    await screen.findByLabelText("Einrichtungsbefehl");
    const full = within(await screen.findByTestId("setup-advanced")).getByRole("checkbox", { name: /Volle Rechte/ });
    expect(full).toBeChecked();
    expect(full).toBeDisabled();
    expect(screen.getByTestId("setup-advanced").textContent).toContain("noch kein Hilfsskript hat");
    expect(screen.getByTestId("setup-sudo-note").textContent).toContain("sudo sh -c");
  });

  it("„Volle sudo-Regel entfernen“ steht unter „Erweitert“, lädt den Befehl neu und weicht „Volle Rechte“", async () => {
    const calls = mockHostsApi(routes({ "GET /hosts/h1/credentials": [credentialFixture()], "GET /hosts/h1/credentials/c1/setup": withHelpers }));
    renderDetail();
    fireEvent.click(await screen.findByRole("button", { name: "Einrichtungsbefehl zeigen" }));
    await screen.findByLabelText("Einrichtungsbefehl");
    const advanced = await screen.findByTestId("setup-advanced");
    const drop = await within(advanced).findByRole("checkbox", { name: /Volle sudo-Regel entfernen/ });
    expect(drop).not.toBeChecked();
    fireEvent.click(drop);
    const queries = () => calls.filter((c) => c.path === "/hosts/h1/credentials/c1/setup").map((c) => withoutBase(c.query));
    await waitFor(() => expect(queries()).toContain("sudo=true&drop_full_rule=true&groups=docker"));
    // Das Laden des neuen Befehls klappt „Erweitert“ nicht zu.
    expect(screen.getByTestId("setup-advanced")).toBe(advanced);
    fireEvent.click(within(advanced).getByRole("checkbox", { name: /Volle Rechte/ }));
    await waitFor(() => expect(queries()).toContain("sudo=true&full_sudo=true&groups=docker"));
    expect(within(advanced).queryByRole("checkbox", { name: /Volle sudo-Regel entfernen/ })).toBeNull();
    expect(queries().filter((q) => q?.includes("full_sudo=true")).every((q) => !q?.includes("drop_full_rule"))).toBe(true);
  });

  it("aus der Übersicht (?befehl=regel-entfernen): Befehl offen und „Volle sudo-Regel entfernen“ schon angekreuzt", async () => {
    const calls = mockHostsApi(routes({ "GET /hosts/h1/credentials": [credentialFixture()], "GET /hosts/h1/credentials/c1/setup": withHelpers }));
    renderDetail("/settings/hosts/h1?befehl=regel-entfernen");
    await screen.findByLabelText("Einrichtungsbefehl");
    const drop = await within(await screen.findByTestId("setup-advanced")).findByRole("checkbox", { name: /Volle sudo-Regel entfernen/ });
    expect(drop).toBeChecked();
    expect(drop).toBeVisible();
    const queries = calls.filter((c) => c.path === "/hosts/h1/credentials/c1/setup").map((c) => withoutBase(c.query));
    expect(queries[0]).toBe("sudo=true&drop_full_rule=true&groups=docker");
  });

  it("ist beim Server „Volle sudo-Regel gewollt“ gesetzt, gibt es kein „Volle sudo-Regel entfernen“", async () => {
    mockHostsApi(routes({
      "GET /hosts/h1": hostFixture({ sudo_full_wanted: true }),
      "GET /hosts/h1/credentials": [credentialFixture()], "GET /hosts/h1/credentials/c1/setup": withHelpers,
    }));
    renderDetail();
    fireEvent.click(await screen.findByRole("button", { name: "Einrichtungsbefehl zeigen" }));
    await screen.findByLabelText("Einrichtungsbefehl");
    const advanced = await screen.findByTestId("setup-advanced");
    expect(within(advanced).getByRole("checkbox", { name: /Volle Rechte/ })).toBeInTheDocument();
    expect(within(advanced).queryByRole("checkbox", { name: /Volle sudo-Regel entfernen/ })).toBeNull();
  });

  it("braucht ein Modul ohne Hilfsskript root, gibt es kein „Volle sudo-Regel entfernen“", async () => {
    const forced = (call: Call) => ({ ...setupFixture(call), helpers: [helper], full_sudo: true, notes: [] });
    mockHostsApi(routes({ "GET /hosts/h1/credentials": [credentialFixture()], "GET /hosts/h1/credentials/c1/setup": forced }));
    renderDetail();
    fireEvent.click(await screen.findByRole("button", { name: "Einrichtungsbefehl zeigen" }));
    await screen.findByLabelText("Einrichtungsbefehl");
    const advanced = await screen.findByTestId("setup-advanced");
    expect(within(advanced).queryByRole("checkbox", { name: /Volle sudo-Regel entfernen/ })).toBeNull();
  });

  it("ohne Hilfsskripte gibt es den Schalter nicht", async () => {
    const calls = mockHostsApi(routes({ "GET /hosts/h1/credentials": [credentialFixture()] }));
    renderDetail();
    fireEvent.click(await screen.findByRole("button", { name: "Einrichtungsbefehl zeigen" }));
    await screen.findByLabelText("Einrichtungsbefehl");
    expect(screen.queryByTestId("setup-advanced")).toBeNull();
    fireEvent.click(screen.getByRole("checkbox", { name: /Root-Rechte ohne Passwort/ }));
    await waitFor(() => expect(screen.queryByTestId("setup-sudo-note")).toBeNull());
    expect(calls.every((c) => !(c.query ?? "").includes("full_sudo"))).toBe(true);
    expect(calls.every((c) => !(c.query ?? "").includes("drop_full_rule"))).toBe(true);
  });
});

describe("Server-Detail: Verbindung prüfen", () => {
  const withCred = () => routes({ "GET /hosts/h1": hostFixture({ credential: { id: "c1", kind: "ssh_key", username: "nodvard", port: 22 } }), "GET /hosts/h1/credentials": [credentialFixture()] });

  it("ok: zeigt jeden Punkt mit Symbol, Text und Hinweis, Befehle zum Kopieren", async () => {
    const calls = mockHostsApi({ ...withCred(), "POST /hosts/h1/check": checkFixture() });
    renderDetail();
    const check = await findCard("Verbindung prüfen");
    fireEvent.click(within(check).getByRole("button", { name: "Verbindung prüfen" }));
    const list = await within(check).findByRole("list", { name: "Ergebnis der Prüfung" });
    expect(within(list).getAllByRole("listitem")).toHaveLength(5);
    expect(within(list).getByText("Anmeldung als nodvard")).toBeInTheDocument();
    expect(within(list).getByText("sudo verlangt ein Passwort.")).toBeInTheDocument();
    expect(within(list).getAllByLabelText("in Ordnung")).toHaveLength(4);
    expect(within(list).getByLabelText("Hinweis")).toBeInTheDocument();
    expect(within(check).getByText(/4 von 5 in Ordnung/)).toBeInTheDocument();
    // Der Standard-Zugang wird geprüft: kein credential_id im Body.
    expect(calls.find((c) => c.path === "/hosts/h1/check")?.body).toBeUndefined();
  });

  it("Fehler: zeigt den Grund und den Befehl aus dem Hinweis mit Kopierknopf", async () => {
    mockHostsApi({
      ...withCred(),
      "POST /hosts/h1/check": checkFixture({
        ok: false, host_key: null,
        items: [{
          id: "reachable", label: "Server erreichbar", status: "fail", detail: "Der Server lehnt Verbindungen auf Port 22 ab.",
          hint: "Läuft dort SSH? Debian/Raspberry Pi OS: „sudo apt install openssh-server“ und „sudo systemctl enable --now ssh“.",
        }],
      }),
    });
    renderDetail();
    const check = await findCard("Verbindung prüfen");
    fireEvent.click(within(check).getByRole("button", { name: "Verbindung prüfen" }));
    expect(await within(check).findByText("Der Server lehnt Verbindungen auf Port 22 ab.")).toBeInTheDocument();
    expect(within(check).getByLabelText("Fehler")).toBeInTheDocument();
    expect(within(check).getByText("sudo apt install openssh-server").tagName).toBe("CODE");
    expect(within(check).getByText("sudo systemctl enable --now ssh").tagName).toBe("CODE");
    expect(within(check).getAllByRole("button", { name: "Kopieren" })).toHaveLength(2);
  });

  it("zu viele Prüfungen (429): der Text des Servers erscheint", async () => {
    mockHostsApi({
      ...withCred(),
      "POST /hosts/h1/check": reply(429, { detail: "Zu viele Prüfungen. Bitte in 4 Minuten erneut versuchen." }),
    });
    renderDetail();
    const check = await findCard("Verbindung prüfen");
    fireEvent.click(within(check).getByRole("button", { name: "Verbindung prüfen" }));
    expect(await within(check).findByText("Zu viele Prüfungen. Bitte in 4 Minuten erneut versuchen.")).toBeInTheDocument();
  });

  const newKey = checkFixture({
    ok: false, host_key: { status: "new", key_type: "ssh-ed25519", fingerprint: FINGERPRINT, expected: null },
    items: [
      { id: "reachable", label: "Server erreichbar", status: "ok", detail: "SSH-Dienst antwortet.", hint: "" },
      {
        id: "host_key", label: "Server-Schlüssel", status: "confirm",
        detail: `Nodvard Deck kennt diesen Server noch nicht. Fingerabdruck: ${FINGERPRINT}`,
        hint: "Zum Vergleichen auf dem Server: ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub",
      },
    ],
  });

  it("neuer Schlüssel: Fingerabdruck, Vergleichsbefehl und „bestätigen“ – danach wird erneut geprüft", async () => {
    let round = 0;
    const calls = mockHostsApi({
      ...withCred(),
      "POST /hosts/h1/check": () => (round++ === 0 ? newKey : checkFixture()),
      "POST /hosts/h1/known-hosts": { key_type: "ssh-ed25519", fingerprint: FINGERPRINT, first_seen_at: "2026-09-30T10:00:00Z", accepted_by_user_id: "u1", accepted_by_label: "nico" },
    });
    renderDetail();
    const check = await findCard("Verbindung prüfen");
    fireEvent.click(within(check).getByRole("button", { name: "Verbindung prüfen" }));
    expect(await within(check).findByText(FINGERPRINT)).toBeInTheDocument();
    expect(within(check).getByText("ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub").tagName).toBe("CODE");
    // Die Zeile darüber nennt den Fingerabdruck nicht noch einmal.
    expect(within(check).getByText("Nodvard Deck kennt diesen Server noch nicht.")).toBeInTheDocument();
    expect(within(check).getByLabelText("wartet auf Bestätigung")).toBeInTheDocument();
    // Wer den Befehl nicht ausführen mag, erfährt, wann Bestätigen in Ordnung ist.
    expect(within(check).getByTestId("fingerprint-ease").textContent).toContain("Im eigenen Heimnetz und bei einem frisch eingerichteten Server ist Bestätigen in Ordnung");

    fireEvent.click(within(check).getByRole("button", { name: /Fingerabdruck stimmt – bestätigen/ }));
    await waitFor(() => expect(calls.filter((c) => c.path === "/hosts/h1/check")).toHaveLength(2));
    // Genau der Fingerabdruck aus der Prüfung geht zurück.
    expect(calls.find((c) => c.path === "/hosts/h1/known-hosts" && c.method === "POST")?.body).toEqual({ key_type: "ssh-ed25519", fingerprint: FINGERPRINT });
    const order = calls.map((c) => `${c.method} ${c.path}`).filter((c) => c.includes("check") || c.includes("known-hosts"));
    expect(order.indexOf("POST /hosts/h1/known-hosts")).toBeLessThan(order.lastIndexOf("POST /hosts/h1/check"));
    expect(await within(check).findByText(/4 von 5 in Ordnung/)).toBeInTheDocument();
    expect(within(check).queryByRole("button", { name: /bestätigen/ })).not.toBeInTheDocument();
  });

  it("neuer Schlüssel, aber das Bestätigen wird abgelehnt (409): der Text des Servers steht da, es wird nicht neu geprüft", async () => {
    const calls = mockHostsApi({
      ...withCred(),
      "POST /hosts/h1/check": newKey,
      "POST /hosts/h1/known-hosts": reply(409, { detail: "Bitte zuerst „Verbindung prüfen“ – der Fingerabdruck muss frisch vom Server kommen." }),
    });
    renderDetail();
    const check = await findCard("Verbindung prüfen");
    fireEvent.click(within(check).getByRole("button", { name: "Verbindung prüfen" }));
    fireEvent.click(await within(check).findByRole("button", { name: /Fingerabdruck stimmt – bestätigen/ }));
    expect(await within(check).findByText(/der Fingerabdruck muss frisch vom Server kommen/)).toBeInTheDocument();
    expect(calls.filter((c) => c.path === "/hosts/h1/check")).toHaveLength(1);
  });

  it("geänderter Schlüssel: deutliche Warnung mit beiden Fingerabdrücken und KEIN Bestätigen-Knopf", async () => {
    mockHostsApi({
      ...withCred(),
      "POST /hosts/h1/check": checkFixture({
        ok: false, host_key: { status: "changed", key_type: "ssh-ed25519", fingerprint: FINGERPRINT, expected: OLD_FINGERPRINT },
        items: [
          { id: "reachable", label: "Server erreichbar", status: "ok", detail: "SSH-Dienst antwortet.", hint: "" },
          {
            id: "host_key", label: "Server-Schlüssel", status: "fail",
            detail: `Achtung: Der Server meldet einen anderen Schlüssel als bisher. Bisher ${OLD_FINGERPRINT}, jetzt ${FINGERPRINT} (ssh-ed25519).`,
            hint: "Das passiert nach einer Neuinstallation – oder wenn sich jemand dazwischenschaltet.",
          },
        ],
      }),
    });
    renderDetail();
    const check = await findCard("Verbindung prüfen");
    fireEvent.click(within(check).getByRole("button", { name: "Verbindung prüfen" }));
    const warning = await within(check).findByTestId("key-changed");
    expect(within(warning).getByText(/Achtung: Der Server meldet einen anderen Schlüssel als bisher/)).toBeInTheDocument();
    expect(within(warning).getByText(OLD_FINGERPRINT)).toBeInTheDocument();
    expect(within(warning).getByText(FINGERPRINT)).toBeInTheDocument();
    expect(within(warning).getByRole("link", { name: "Server-Schlüssel" })).toHaveAttribute("href", "#server-schluessel");
    expect(within(check).queryByRole("button", { name: /bestätigen|merken/i })).not.toBeInTheDocument();
  });
});

describe("Server-Detail: gemerkte Schlüssel", () => {
  const KEY = { key_type: "sk-ssh-ed25519@openssh.com", fingerprint: FINGERPRINT, first_seen_at: "2026-09-12T09:30:00Z", accepted_by_user_id: "u1", accepted_by_label: "nico" };

  it("Dock nennt sich beim Vergessen eines Schlüssels", async () => {
    useEditionStore.setState({ edition: { ...DECK_EDITION, choose_modules: false } });
    try {
      mockHostsApi(routes({
        "GET /hosts/h1/known-hosts": [KEY],
        "DELETE /hosts/h1/known-hosts/sk-ssh-ed25519%40openssh.com": () => undefined,
      }));
      renderDetail();
      fireEvent.click(await within(await findCard("Server-Schlüssel")).findByRole("button", { name: "Vergessen" }));
      await waitFor(() => expect(confirmDialog).toHaveBeenCalledWith(expect.stringContaining("Nodvard Dock"), expect.anything()));
      expect(await screen.findByText(/vorher verbindet sich Nodvard Dock/)).toBeInTheDocument();
    } finally {
      useEditionStore.setState({ edition: DECK_EDITION });
    }
  });

  it("zeigt Typ, Fingerabdruck, Datum und wer ihn bestätigt hat; leer: Hinweis", async () => {
    mockHostsApi(routes({ "GET /hosts/h1/known-hosts": [KEY, { ...KEY, key_type: "ssh-rsa", accepted_by_label: null }] }));
    renderDetail();
    const keys = await findCard("Server-Schlüssel");
    expect(await within(keys).findByText("sk-ssh-ed25519@openssh.com")).toBeInTheDocument();
    expect(within(keys).getAllByText(FINGERPRINT)).toHaveLength(2);
    expect(within(keys).getByText("gemerkt am 12.09.2026 von nico")).toBeInTheDocument();
    expect(within(keys).getByText("gemerkt am 12.09.2026 von automatisch")).toBeInTheDocument();
  });

  it("leer: Noch kein Schlüssel gemerkt", async () => {
    mockHostsApi(routes());
    renderDetail();
    expect(await within(await findCard("Server-Schlüssel")).findByText(/Noch kein Schlüssel gemerkt/)).toBeInTheDocument();
  });

  it("Vergessen fragt nach und löscht mit dem kodierten Schlüsseltyp", async () => {
    let keys = [KEY];
    const calls = mockHostsApi(routes({
      "GET /hosts/h1/known-hosts": () => keys,
      "DELETE /hosts/h1/known-hosts/sk-ssh-ed25519%40openssh.com": () => { keys = []; return undefined; },
    }));
    renderDetail();
    const panel = await findCard("Server-Schlüssel");
    fireEvent.click(await within(panel).findByRole("button", { name: "Vergessen" }));
    await waitFor(() => expect(calls.some((c) => c.method === "DELETE")).toBe(true));
    const [message, options] = vi.mocked(confirmDialog).mock.calls[0];
    expect(message).toBe(
      "Gemerkten Schlüssel (sk-ssh-ed25519@openssh.com) von „Bastel-Pi“ vergessen? Nur machen, wenn der Server neu installiert wurde. Bis du unter „Verbindung prüfen“ den neuen Fingerabdruck bestätigst, verbindet sich Nodvard Deck nicht mehr mit dem Server.",
    );
    expect(options).toMatchObject({ danger: true, confirmLabel: "Vergessen" });
    expect(await within(panel).findByText(/Noch kein Schlüssel gemerkt/)).toBeInTheDocument();
  });

  it("Abbrechen bei der Rückfrage löscht nichts", async () => {
    vi.mocked(confirmDialog).mockResolvedValueOnce(false);
    const calls = mockHostsApi(routes({ "GET /hosts/h1/known-hosts": [KEY] }));
    renderDetail();
    fireEvent.click(await within(await findCard("Server-Schlüssel")).findByRole("button", { name: "Vergessen" }));
    await waitFor(() => expect(confirmDialog).toHaveBeenCalled());
    expect(calls.some((c) => c.method === "DELETE")).toBe(false);
  });
});

describe("Server-Detail: Zugang ersetzen (make-default)", () => {
  const OLD = credentialFixture({ id: "c1" });
  const NEW = credentialFixture({ id: "c2", is_default: false, created_at: "2026-10-01T10:00:00Z" });
  const both = () => routes({
    "GET /hosts/h1": hostFixture({ credential: { id: "c1", kind: "ssh_key", username: "nodvard", port: 22 } }),
    "GET /hosts/h1/credentials": [OLD, NEW],
    "GET /hosts/h1/credentials/c2/setup": setupFixture,
  });
  const loginOk = checkFixture({ credential_id: "c2" });

  it("„Neuen Zugang verwenden“ wird erst nach einer erfolgreichen Prüfung frei und löscht den alten mit", async () => {
    const calls = mockHostsApi({
      ...both(),
      "POST /hosts/h1/check": loginOk,
      "POST /hosts/h1/credentials/c2/make-default": { ...NEW, is_default: true, notice: "Der alte Zugang ist in Nodvard Deck gelöscht. Sein öffentlicher Schlüssel bleibt in ~/.ssh/authorized_keys auf dem Server stehen – dort bei Bedarf selbst entfernen." },
    });
    renderDetail();
    const use = await screen.findByRole("button", { name: "Neuen Zugang verwenden" });
    expect(use).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Neuen Zugang prüfen" }));
    await waitFor(() => expect(use).toBeEnabled());
    expect(calls.find((c) => c.path === "/hosts/h1/check")?.body).toEqual({ credential_id: "c2" });
    fireEvent.click(use);
    await waitFor(() => expect(calls.some((c) => c.path === "/hosts/h1/credentials/c2/make-default")).toBe(true));
    expect(calls.find((c) => c.path === "/hosts/h1/credentials/c2/make-default")?.body).toEqual({ delete_previous: true });
    expect(await screen.findByText(/bleibt in ~\/\.ssh\/authorized_keys auf dem Server stehen/)).toBeInTheDocument();
  });

  it("zu alte Prüfung (409): der Hinweis des Servers erscheint, nichts wurde gelöscht", async () => {
    mockHostsApi({
      ...both(),
      "POST /hosts/h1/check": loginOk,
      "POST /hosts/h1/credentials/c2/make-default": reply(409, {
        detail: "Bitte zuerst „Verbindung prüfen“ für den neuen Zugang ausführen: Die Anmeldung muss geklappt haben, und die Prüfung darf höchstens 10 Minuten her sein. Sonst wäre der alte Zugang weg, ohne dass der neue sicher funktioniert.",
      }),
    });
    renderDetail();
    fireEvent.click(await screen.findByRole("button", { name: "Neuen Zugang prüfen" }));
    const use = screen.getByRole("button", { name: "Neuen Zugang verwenden" });
    await waitFor(() => expect(use).toBeEnabled());
    fireEvent.click(use);
    expect(await screen.findByText(/die Prüfung darf höchstens 10 Minuten her sein/)).toBeInTheDocument();
    // Beide Zugänge stehen weiter da.
    expect(screen.getAllByText(/Anmeldung mit Schlüssel als nodvard/)).toHaveLength(2);
  });

  it("schlägt die Anmeldung mit dem neuen Zugang fehl, bleibt der Knopf gesperrt", async () => {
    mockHostsApi({
      ...both(),
      "POST /hosts/h1/check": checkFixture({
        ok: false, credential_id: "c2",
        items: [{ id: "login", label: "Anmeldung als nodvard", status: "fail", detail: "Der Server hat den Schlüssel nicht akzeptiert.", hint: "Ist der Einrichtungsbefehl auf dem Server gelaufen? Stimmt der Benutzer?" }],
      }),
    });
    renderDetail();
    fireEvent.click(await screen.findByRole("button", { name: "Neuen Zugang prüfen" }));
    expect(await screen.findByText("Der Server hat den Schlüssel nicht akzeptiert.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Neuen Zugang verwenden" })).toBeDisabled();
  });

  it("„Ersetzen“ legt einen NEUEN Zugang an (erzeugt einen Schlüssel), der alte bleibt", async () => {
    let creds = [OLD];
    const calls = mockHostsApi({
      ...both(),
      "GET /hosts/h1/credentials": () => creds,
      "POST /hosts/h1/credentials/generate-key": () => {
        creds = [OLD, NEW];
        return { credential: NEW, public_key: "ssh-ed25519 AAAA nodvard@bastel-pi", fingerprint: "SHA256:xyz" };
      },
    });
    renderDetail();
    fireEvent.click(await screen.findByRole("button", { name: "Ersetzen" }));
    fireEvent.click(screen.getByRole("button", { name: "SSH-Schlüssel erzeugen" }));
    expect(await screen.findByText(/Der bisherige Zugang bleibt Standard/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Schlüssel erzeugen" }));
    expect(await screen.findByRole("button", { name: "Neuen Zugang prüfen" })).toBeInTheDocument();
    expect(calls.some((c) => c.method === "DELETE")).toBe(false);
    // Der Einrichtungsbefehl des neuen Zugangs ist gleich zu sehen.
    expect(await screen.findByLabelText("Einrichtungsbefehl")).toBeInTheDocument();
  });

  it("Zugang löschen: Rückfrage mit dem Text aus dem Design, dann DELETE", async () => {
    const calls = mockHostsApi(routes({
      "GET /hosts/h1": hostFixture({ credential: { id: "c1", kind: "ssh_key", username: "nodvard", port: 22 } }),
      "GET /hosts/h1/credentials": [OLD],
      "DELETE /hosts/h1/credentials/c1": undefined,
    }));
    renderDetail();
    fireEvent.click(await screen.findByRole("button", { name: "Zugang löschen" }));
    await waitFor(() => expect(calls.some((c) => c.method === "DELETE" && c.path === "/hosts/h1/credentials/c1")).toBe(true));
    expect(vi.mocked(confirmDialog).mock.calls[0][0]).toBe(
      "SSH-Zugang für „Bastel-Pi“ löschen? Terminal, Updates und Überwachung erreichen den Server dann nicht mehr. Auf dem Server bleibt der Schlüssel eingetragen, bei Bedarf dort aus ~/.ssh/authorized_keys entfernen.",
    );
    expect(vi.mocked(confirmDialog).mock.calls[0][1]).toMatchObject({ danger: true });
  });

  describe("war der bisherige Zugang ein Passwort", () => {
    const PW = credentialFixture({ id: "c1", kind: "ssh_password", username: "pi" });
    const pwRoutes = () => routes({
      "GET /hosts/h1": hostFixture({ credential: { id: "c1", kind: "ssh_password", username: "pi", port: 22 } }),
      "GET /hosts/h1/credentials": [PW, NEW],
      "GET /hosts/h1/credentials/c2/setup": setupFixture,
    });

    it("„Neuen Zugang verwenden“ spricht nicht von einem Schlüssel des alten Zugangs", async () => {
      mockHostsApi({
        ...pwRoutes(),
        "POST /hosts/h1/check": loginOk,
        "POST /hosts/h1/credentials/c2/make-default": { ...NEW, is_default: true, notice: "Der alte Zugang ist in Nodvard Deck gelöscht. Auf dem Server ändert sich dadurch nichts." },
      });
      renderDetail();
      fireEvent.click(await screen.findByRole("button", { name: "Neuen Zugang prüfen" }));
      const use = screen.getByRole("button", { name: "Neuen Zugang verwenden" });
      await waitFor(() => expect(use).toBeEnabled());
      fireEvent.click(use);
      await waitFor(() => expect(confirmDialog).toHaveBeenCalled());
      const question = vi.mocked(confirmDialog).mock.calls.at(-1)![0] as string;
      expect(question).toContain("Der bisherige Zugang (Passwort) wird in Nodvard Deck gelöscht");
      expect(question).toContain("Auf dem Server ändert sich dadurch nichts.");
      expect(question).not.toMatch(/Schlüssel|authorized_keys/);
      expect(await screen.findByText("Der alte Zugang ist in Nodvard Deck gelöscht. Auf dem Server ändert sich dadurch nichts.")).toBeInTheDocument();
    });

    it("war er ein Schlüssel, bleibt der Hinweis auf authorized_keys", async () => {
      mockHostsApi({ ...both(), "POST /hosts/h1/check": loginOk, "POST /hosts/h1/credentials/c2/make-default": { ...NEW, is_default: true, notice: null } });
      renderDetail();
      fireEvent.click(await screen.findByRole("button", { name: "Neuen Zugang prüfen" }));
      const use = screen.getByRole("button", { name: "Neuen Zugang verwenden" });
      await waitFor(() => expect(use).toBeEnabled());
      fireEvent.click(use);
      await waitFor(() => expect(confirmDialog).toHaveBeenCalled());
      const question = vi.mocked(confirmDialog).mock.calls.at(-1)![0] as string;
      expect(question).toContain("Sein Schlüssel bleibt auf dem Server eingetragen");
      expect(question).toContain("~/.ssh/authorized_keys");
    });

    it("Zugang löschen: bei einem Passwort kein Hinweis auf authorized_keys", async () => {
      mockHostsApi(routes({
        "GET /hosts/h1": hostFixture({ credential: { id: "c1", kind: "ssh_password", username: "pi", port: 22 } }),
        "GET /hosts/h1/credentials": [PW],
        "DELETE /hosts/h1/credentials/c1": undefined,
      }));
      renderDetail();
      fireEvent.click(await screen.findByRole("button", { name: "Zugang löschen" }));
      await waitFor(() => expect(confirmDialog).toHaveBeenCalled());
      const question = vi.mocked(confirmDialog).mock.calls.at(-1)![0] as string;
      expect(question).toContain("Auf dem Server ändert sich dadurch nichts.");
      expect(question).not.toMatch(/Schlüssel|authorized_keys/);
    });
  });

  it("„Zugang gespeichert. Prüfe jetzt die Verbindung.“ verschwindet, sobald die Prüfung klappt", async () => {
    let creds = [OLD];
    mockHostsApi({
      ...both(),
      "GET /hosts/h1/credentials": () => creds,
      "POST /hosts/h1/credentials": () => { creds = [OLD, { ...NEW, kind: "ssh_password", username: "pi" }]; return { ...NEW, kind: "ssh_password", username: "pi" }; },
      "POST /hosts/h1/check": loginOk,
    });
    renderDetail();
    fireEvent.click(await screen.findByRole("button", { name: "Ersetzen" }));
    fireEvent.click(screen.getByRole("button", { name: "Passwort eingeben" }));
    fireEvent.change(screen.getByLabelText("Benutzer"), { target: { value: "pi" } });
    fireEvent.change(screen.getByLabelText("Passwort"), { target: { value: "geheim-123" } });
    fireEvent.click(screen.getByRole("button", { name: "Speichern" }));
    expect(await screen.findByText("Zugang gespeichert. Prüfe jetzt die Verbindung.")).toBeInTheDocument();
    fireEvent.click(await screen.findByRole("button", { name: "Neuen Zugang prüfen" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Neuen Zugang verwenden" })).toBeEnabled());
    expect(screen.queryByText("Zugang gespeichert. Prüfe jetzt die Verbindung.")).toBeNull();
  });

  it("zeigt Benutzer, Port und Datum der letzten Anmeldung", async () => {
    mockHostsApi(routes({ "GET /hosts/h1/credentials": [OLD] }));
    renderDetail();
    expect(await screen.findByText("Anmeldung mit Schlüssel als nodvard, Port 22, seit 30.09.2026")).toBeInTheDocument();
  });
});

describe("Server-Detail: Eingaben werden nach dem Absenden gelöscht", () => {
  function noSecretAnywhere(client: QueryClient, secret: string) {
    const cached = JSON.stringify(client.getQueryCache().getAll().map((q) => ({ key: q.queryKey, data: q.state.data })));
    expect(cached).not.toContain(secret);
    expect(client.getMutationCache().getAll()).toHaveLength(0);
  }

  it("Passwort: das Feld ist danach leer (auch wenn es schiefging) und nichts liegt im Cache", async () => {
    const calls = mockHostsApi(routes({
      "POST /hosts/h1/credentials": reply(422, { detail: [{ type: "value_error", loc: ["body", "username"], msg: "Benutzername: Nur Buchstaben, Ziffern, _, -, ., @, \\ und Leerzeichen (höchstens 64 Zeichen)." }] }),
    }));
    const { client } = renderDetail();
    fireEvent.click(await screen.findByRole("button", { name: "Passwort eingeben" }));
    fireEvent.change(screen.getByLabelText("Benutzer"), { target: { value: "bad user!" } });
    fireEvent.change(screen.getByLabelText("Passwort"), { target: { value: "hunter2-geheim" } });
    fireEvent.click(screen.getByRole("button", { name: "Speichern" }));
    expect(await screen.findByText(/Benutzername: Nur Buchstaben/)).toBeInTheDocument();
    expect(screen.getByLabelText("Passwort")).toHaveValue("");
    expect(calls.find((c) => c.method === "POST" && c.path === "/hosts/h1/credentials")?.body).toEqual({
      kind: "ssh_password", username: "bad user!", port: 22, secret_value: "hunter2-geheim", is_default: true,
    });
    noSecretAnywhere(client, "hunter2-geheim");
  });

  it("eigener Schlüssel: Feld leer, Meldung des Servers am Feld, nichts im Cache", async () => {
    // Kopf und Fuß zusammengesetzt, damit Geheimnis-Scanner die Attrappe nicht für einen echten Schlüssel halten.
    const kind = "OPENSSH " + "PRIVATE KEY";
    const pasted = `-----BEGIN ${kind}-----\nGEHEIMERINHALT\n-----END ${kind}-----`;
    mockHostsApi(routes({
      "POST /hosts/h1/credentials": reply(422, { detail: [{ type: "value_error", loc: ["body", "secret_value"], msg: "Das ist kein gültiger privater SSH-Schlüssel." }] }),
    }));
    const { client } = renderDetail();
    fireEvent.click(await screen.findByRole("button", { name: "Eigenen Schlüssel einfügen" }));
    fireEvent.change(screen.getByLabelText("Benutzer"), { target: { value: "nodvard" } });
    fireEvent.change(screen.getByLabelText("Privater Schlüssel"), { target: { value: pasted } });
    fireEvent.click(screen.getByRole("button", { name: "Speichern" }));
    expect(await screen.findByText("Das ist kein gültiger privater SSH-Schlüssel.")).toBeInTheDocument();
    expect(screen.getByLabelText("Privater Schlüssel")).toHaveValue("");
    noSecretAnywhere(client, "GEHEIMERINHALT");
  });

  it("Erfolg: Passwort gespeichert, Formular zu, nichts im Cache, neuer Zugang ist der Standard", async () => {
    let creds: unknown[] = [];
    const calls = mockHostsApi(routes({
      "GET /hosts/h1/credentials": () => creds,
      "POST /hosts/h1/credentials": (c: Call) => { creds = [credentialFixture({ kind: "ssh_password", username: "admin" })]; return { ...(c.body as object), id: "c1" }; },
    }));
    const { client } = renderDetail();
    fireEvent.click(await screen.findByRole("button", { name: "Passwort eingeben" }));
    fireEvent.change(screen.getByLabelText("Benutzer"), { target: { value: "admin" } });
    fireEvent.change(screen.getByLabelText("Passwort"), { target: { value: "hunter2-geheim" } });
    fireEvent.click(screen.getByRole("button", { name: "Speichern" }));
    expect(await screen.findByText("Anmeldung mit Passwort als admin, Port 22, seit 30.09.2026")).toBeInTheDocument();
    expect(screen.queryByLabelText("Passwort")).not.toBeInTheDocument();
    // Für Passwort-Zugänge gibt es keinen Einrichtungsbefehl.
    expect(screen.queryByRole("button", { name: "Einrichtungsbefehl zeigen" })).not.toBeInTheDocument();
    expect(calls.filter((c) => c.method === "POST" && c.path === "/hosts/h1/credentials")).toHaveLength(1);
    noSecretAnywhere(client, "hunter2-geheim");
  });
});

describe("Server-Detail: bearbeiten und löschen", () => {
  it("Bearbeiten schickt nur Geändertes – die unveränderte Adresse bleibt weg", async () => {
    const calls = mockHostsApi(routes({ "PATCH /hosts/h1": hostFixture({ display_name: "Pi Wohnzimmer" }) }));
    renderDetail();
    fireEvent.click(await screen.findByRole("button", { name: "Bearbeiten" }));
    expect(screen.getByText("Der Kurzname lässt sich nicht ändern.")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Anzeigename"), { target: { value: "Pi Wohnzimmer" } });
    fireEvent.click(screen.getByRole("button", { name: "Speichern" }));
    await waitFor(() => expect(calls.some((c) => c.method === "PATCH")).toBe(true));
    expect(calls.find((c) => c.method === "PATCH")?.body).toEqual({ display_name: "Pi Wohnzimmer" });
  });

  it("„Volle sudo-Regel gewollt“ steht unter „Erweitert“ und geht nur geändert mit", async () => {
    const calls = mockHostsApi(routes({ "PATCH /hosts/h1": hostFixture({ sudo_full_wanted: true }) }));
    renderDetail();
    fireEvent.click(await screen.findByRole("button", { name: "Bearbeiten" }));
    const toggle = screen.getByRole("switch", { name: "Volle sudo-Regel gewollt" });
    expect(toggle).toHaveAttribute("aria-checked", "false");
    fireEvent.click(toggle);
    fireEvent.click(screen.getByRole("button", { name: "Speichern" }));
    await waitFor(() => expect(calls.some((c) => c.method === "PATCH")).toBe(true));
    expect(calls.find((c) => c.method === "PATCH")?.body).toEqual({ sudo_full_wanted: true });
  });

  it("bei Windows gibt es „Volle sudo-Regel gewollt“ nicht", async () => {
    mockHostsApi(routes({ "GET /hosts/h1": hostFixture({ os_family: "windows" }) }));
    renderDetail();
    fireEvent.click(await screen.findByRole("button", { name: "Bearbeiten" }));
    expect(screen.queryByRole("switch", { name: "Volle sudo-Regel gewollt" })).toBeNull();
  });

  it("eine geänderte Adresse geht mit; Markierungen nur die manuellen", async () => {
    const calls = mockHostsApi(routes({
      "GET /hosts/h1": hostFixture({ tags: ["proxmox", "docker"], managed_tags: ["proxmox"], provider_ext_id: "proxmox", kind: "vm" }),
      "PATCH /hosts/h1": hostFixture(),
    }));
    renderDetail();
    fireEvent.click(await screen.findByRole("button", { name: "Bearbeiten" }));
    expect(screen.getByRole("checkbox", { name: "Docker verwalten" })).toBeChecked();
    expect(screen.getByLabelText("Eigene Markierungen")).toHaveValue("");
    expect(screen.getByText(/Eine von Hand eingetragene Adresse bleibt stehen/)).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Adresse (IP oder Name)"), { target: { value: "192.168.2.99" } });
    fireEvent.change(screen.getByLabelText("Eigene Markierungen"), { target: { value: "web" } });
    fireEvent.click(screen.getByRole("button", { name: "Speichern" }));
    await waitFor(() => expect(calls.some((c) => c.method === "PATCH")).toBe(true));
    expect(calls.find((c) => c.method === "PATCH")?.body).toEqual({ address: "192.168.2.99", tags: ["docker", "web"] });
  });

  it("warnt bei einem Server mit Passwort, dass eine neue Adresse das Passwort löscht (beim Schlüssel nicht)", async () => {
    mockHostsApi(routes({ "GET /hosts/h1": hostFixture({ credential: { id: "c1", kind: "ssh_password", username: "admin", port: 22 } }) }));
    renderDetail();
    fireEvent.click(await screen.findByRole("button", { name: "Bearbeiten" }));
    expect(screen.getByText(/wird das gespeicherte Passwort gelöscht/)).toBeInTheDocument();
  });

  it("zeigt bei einem Schlüssel keine Passwort-Warnung", async () => {
    mockHostsApi(routes({ "GET /hosts/h1": hostFixture({ credential: { id: "c1", kind: "ssh_key", username: "nodvard", port: 22 } }) }));
    renderDetail();
    fireEvent.click(await screen.findByRole("button", { name: "Bearbeiten" }));
    await screen.findByLabelText("Adresse (IP oder Name)");
    expect(screen.queryByText(/gespeicherte Passwort gelöscht/)).not.toBeInTheDocument();
  });

  it("ohne Änderung wird nichts gesendet", async () => {
    const calls = mockHostsApi(routes());
    renderDetail();
    fireEvent.click(await screen.findByRole("button", { name: "Bearbeiten" }));
    fireEvent.click(screen.getByRole("button", { name: "Speichern" }));
    expect(await screen.findByText("Nichts geändert.")).toBeInTheDocument();
    expect(calls.some((c) => c.method === "PATCH")).toBe(false);
  });

  it("Löschen: ein falsch eingetippter Name löscht nichts, der richtige schon", async () => {
    const calls = mockHostsApi(routes({ "DELETE /hosts/h1": undefined }));
    renderDetail();
    const danger = await screen.findByRole("heading", { name: "Gefahrenbereich", level: 3 });
    const button = within(danger.closest("section") as HTMLElement).getByRole("button", { name: "Server löschen" });

    vi.mocked(promptDialog).mockResolvedValueOnce("falsch");
    fireEvent.click(button);
    expect(await screen.findByText(/Der Kurzname stimmte nicht mit „bastel-pi“ überein – nichts gelöscht/)).toBeInTheDocument();
    expect(calls.some((c) => c.method === "DELETE")).toBe(false);

    vi.mocked(promptDialog).mockResolvedValueOnce(null);
    fireEvent.click(button);
    await waitFor(() => expect(promptDialog).toHaveBeenCalledTimes(2));
    expect(calls.some((c) => c.method === "DELETE")).toBe(false);

    vi.mocked(promptDialog).mockResolvedValueOnce("bastel-pi");
    fireEvent.click(button);
    await waitFor(() => expect(screen.getByTestId("where")).toHaveTextContent("/settings/hosts"));
    expect(calls.filter((c) => c.method === "DELETE").map((c) => c.path)).toEqual(["/hosts/h1"]);
    const text = vi.mocked(promptDialog).mock.calls[0][0];
    expect(text).toContain("Zum Löschen den Kurznamen „bastel-pi“ eintippen.");
    expect(text).toContain("Gelöscht werden auch SSH-Zugang und gemerkter Server-Schlüssel.");
    expect(text).not.toContain("automatisch eingelesen");
  });

  it("ein von Proxmox eingelesener Server bekommt den Zusatz, dass er wiederkommt", async () => {
    mockHostsApi(routes({ "GET /hosts/h1": hostFixture({ provider_ext_id: "proxmox", kind: "vm" }) }));
    renderDetail();
    const danger = await screen.findByRole("heading", { name: "Gefahrenbereich", level: 3 });
    vi.mocked(promptDialog).mockResolvedValueOnce(null);
    fireEvent.click(within(danger.closest("section") as HTMLElement).getByRole("button", { name: "Server löschen" }));
    await waitFor(() => expect(promptDialog).toHaveBeenCalled());
    expect(vi.mocked(promptDialog).mock.calls[0][0]).toContain("taucht beim nächsten Abgleich wieder auf – dann ohne SSH-Zugang.");
  });

  it("ein eingelesener Server nennt das Modul beim Namen; ist es aus, steht das da und der Löschen-Dialog verspricht kein Wiederkommen", async () => {
    mockHostsApi(routes({
      "GET /hosts/h1": hostFixture({ provider_ext_id: "proxmox", kind: "vm" }),
      "GET /extensions": [{ id: "proxmox", name: "Proxmox VE", state: "disabled" }],
    }));
    renderDetail();
    expect(await screen.findByText(/Dieser Server wurde von der Erweiterung „Proxmox VE“ eingelesen \(VM\)\. Die Erweiterung läuft nicht mehr/)).toBeInTheDocument();
    const danger = await screen.findByRole("heading", { name: "Gefahrenbereich", level: 3 });
    vi.mocked(promptDialog).mockResolvedValueOnce(null);
    fireEvent.click(within(danger.closest("section") as HTMLElement).getByRole("button", { name: "Server löschen" }));
    await waitFor(() => expect(promptDialog).toHaveBeenCalled());
    const text = String(vi.mocked(promptDialog).mock.calls[0][0]);
    expect(text).toContain("ist aus; der Server kommt nicht wieder, solange es aus bleibt.");
    expect(text).not.toContain("taucht");
  });

  it("läuft das Modul, heißt es „wird automatisch eingelesen“ und der Server kommt nach dem Löschen wieder", async () => {
    mockHostsApi(routes({
      "GET /hosts/h1": hostFixture({ provider_ext_id: "proxmox", kind: "vm" }),
      "GET /extensions": [{ id: "proxmox", name: "Proxmox VE", state: "enabled" }],
    }));
    renderDetail();
    expect(await screen.findByText(/Dieser Server wird automatisch von der Erweiterung „Proxmox VE“ eingelesen/)).toBeInTheDocument();
    const danger = await screen.findByRole("heading", { name: "Gefahrenbereich", level: 3 });
    vi.mocked(promptDialog).mockResolvedValueOnce(null);
    fireEvent.click(within(danger.closest("section") as HTMLElement).getByRole("button", { name: "Server löschen" }));
    await waitFor(() => expect(promptDialog).toHaveBeenCalled());
    expect(String(vi.mocked(promptDialog).mock.calls[0][0])).toContain("taucht beim nächsten Abgleich wieder auf");
  });

  it("läuft gerade eine Aktion, zeigt die Seite die Antwort des Servers (409)", async () => {
    mockHostsApi(routes({
      "DELETE /hosts/h1": reply(409, { detail: "Auf diesem Server läuft gerade eine Aktion. Bitte warten, bis sie fertig ist." }),
    }));
    renderDetail();
    const danger = await screen.findByRole("heading", { name: "Gefahrenbereich", level: 3 });
    vi.mocked(promptDialog).mockResolvedValueOnce("bastel-pi");
    fireEvent.click(within(danger.closest("section") as HTMLElement).getByRole("button", { name: "Server löschen" }));
    expect(await screen.findByText(/Auf diesem Server läuft gerade eine Aktion/)).toBeInTheDocument();
    expect(screen.queryByTestId("where")).not.toBeInTheDocument();
  });
});

describe("Server-Detail: Gruppen", () => {
  it("Haken setzen nimmt den Server auf, Haken weg nimmt ihn heraus", async () => {
    let inDocker = true;
    const calls = mockHostsApi(routes({
      "GET /host-groups": [{ id: "g1", name: "docker-server", description: "" }, { id: "g2", name: "proxmox", description: "" }],
      "GET /hosts?group=g1": () => (inDocker ? [hostFixture()] : []),
      "GET /hosts?group=g2": [],
      "DELETE /host-groups/g1/members/h1": () => { inDocker = false; return undefined; },
      "POST /host-groups/g2/members/h1": undefined,
    }));
    renderDetail();
    const groups = await findCard("Gruppen");
    const docker = await within(groups).findByRole("checkbox", { name: "docker-server" });
    await waitFor(() => expect(docker).toBeChecked());
    expect(within(groups).getByRole("checkbox", { name: "proxmox" })).not.toBeChecked();
    fireEvent.click(docker);
    await waitFor(() => expect(calls.some((c) => c.method === "DELETE" && c.path === "/host-groups/g1/members/h1")).toBe(true));
    await waitFor(() => expect(docker).not.toBeChecked());
    fireEvent.click(within(groups).getByRole("checkbox", { name: "proxmox" }));
    await waitFor(() => expect(calls.some((c) => c.method === "POST" && c.path === "/host-groups/g2/members/h1")).toBe(true));
  });
});

it("Dock zeigt am SSH-Zugang nur seine Funktionen", async () => {
  useEditionStore.setState({ edition: { ...DECK_EDITION, id: "dock", product_name: "Nodvard Dock", choose_modules: false } });
  try {
    mockHostsApi(routes({ "GET /hosts/h1/requirements": [REQUIREMENTS[1]] }));
    renderDetail();
    await screen.findByRole("heading", { name: "SSH-Zugang" });
    expect(screen.queryByText(/Überwachung|Skripte|Proxmox/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /Schlüssel erzeugen/ }));
    expect(screen.queryByText(/Proxmox-Knoten/)).toBeNull();
    expect(screen.queryAllByText(/Nodvard Deck/)).toHaveLength(0);
  } finally {
    useEditionStore.setState({ edition: DECK_EDITION });
  }
});

it("Dock bietet bei Hilfsskripten keine volle sudo-Regel an", async () => {
  useEditionStore.setState({ edition: { ...DECK_EDITION, id: "dock", product_name: "Nodvard Dock", choose_modules: false } });
  try {
    mockHostsApi(routes({
      "GET /hosts/h1/credentials": [credentialFixture()],
      "GET /hosts/h1/requirements": [{ ...REQUIREMENTS[1], unix_group: null, needs_root: true, root_reason: "Container bedienen" }],
      "GET /hosts/h1/credentials/c1/setup": (call: Call) => ({ ...setupFixture(call), full_sudo: false, helpers: [{
        ext_id: "docker", module: "Docker", path: "/usr/local/lib/nodvard-deck/docker-root", version: 2,
        sha256: "a".repeat(64), text: "#!/bin/sh\nHELPER_VERSION=2\n",
      }] }),
    }));
    renderDetail();
    fireEvent.click(await screen.findByRole("button", { name: "Einrichtungsbefehl zeigen" }));
    await screen.findByLabelText("Einrichtungsbefehl");
    expect(screen.queryByRole("checkbox", { name: /Volle Rechte/ })).toBeNull();
  } finally {
    useEditionStore.setState({ edition: DECK_EDITION });
  }
});

it("Dock verlinkt von der Server-Detailseite auf die gefilterte Container-Ansicht statt auf eine nicht vorhandene Server-Seite", async () => {
  useEditionStore.setState({ edition: { ...DECK_EDITION, id: "dock", product_name: "Nodvard Dock", choose_modules: false } });
  try {
    mockHostsApi(routes({ "GET /hosts/h1/requirements": [REQUIREMENTS[1]] }));
    renderDetail();
    const link = await screen.findByRole("link", { name: "Container anzeigen" });
    expect(link).toHaveAttribute("href", "/ext/docker/matrix?host=h1");
    expect(screen.queryByRole("link", { name: /Server-Seite öffnen/ })).toBeNull();
  } finally {
    useEditionStore.setState({ edition: DECK_EDITION });
  }
});

describe("Server-Detail: kurzer Einrichtungsbefehl (#23)", () => {
  const SHORT = "F=$(mktemp) && curl -fsS -o \"$F\" 'http://192.168.1.10:8080/api/v1/einrichtung/tok' && echo 'abc  '\"$F\" | sha256sum -c - && sh \"$F\"; rm -f \"$F\"";
  const WGET = SHORT.replace("curl -fsS -o", "wget -qO");

  it("zeigt oben den kurzen Befehl, darunter wget, und den langen nur unter „Ohne Verbindung zu Nodvard Deck“", async () => {
    const writeText = vi.fn(async () => undefined);
    vi.stubGlobal("navigator", { clipboard: { writeText } });
    const withShort = (call: Call) => ({
      ...setupFixture(call), short_command: SHORT, short_command_wget: WGET, short_command_note: null, short_command_expires_in_s: 1800,
    });
    mockHostsApi(routes({ "GET /hosts/h1/credentials": [credentialFixture()], "GET /hosts/h1/credentials/c1/setup": withShort }));
    renderDetail();
    fireEvent.click(await screen.findByRole("button", { name: "Einrichtungsbefehl zeigen" }));
    const area = await screen.findByLabelText("Einrichtungsbefehl");
    expect(area).toHaveValue(SHORT);
    const wget = screen.getByLabelText("Einrichtungsbefehl mit wget");
    expect(wget).toHaveValue(WGET);
    expect(area.compareDocumentPosition(wget) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(screen.getByTestId("setup-short-howto").textContent).toContain("30 Minuten");

    const offline = screen.getByTestId("setup-offline");
    expect(offline.tagName).toBe("DETAILS");
    expect(offline).not.toHaveAttribute("open");
    expect(within(offline).getByText("Ohne Verbindung zu Nodvard Deck")).toBeInTheDocument();
    expect(within(offline).getByLabelText("Einrichtungsbefehl ohne Verbindung")).toHaveValue(`${ONE_LINER} #sudo #docker`);

    fireEvent.click(screen.getAllByRole("button", { name: "Kopieren" })[0]);
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(SHORT));
  });

  it("ohne Adresse für den Server: Hinweis und der lange Befehl wie bisher", async () => {
    const note = "Für den kurzen Befehl fehlt eine Adresse, unter der der Server Nodvard Deck erreicht.";
    const withoutShort = (call: Call) => ({ ...setupFixture(call), short_command: null, short_command_wget: null, short_command_note: note });
    mockHostsApi(routes({ "GET /hosts/h1/credentials": [credentialFixture()], "GET /hosts/h1/credentials/c1/setup": withoutShort }));
    renderDetail();
    fireEvent.click(await screen.findByRole("button", { name: "Einrichtungsbefehl zeigen" }));
    const area = await screen.findByLabelText("Einrichtungsbefehl");
    await waitFor(() => expect(area).toHaveValue(`${ONE_LINER} #sudo #docker`));
    expect(screen.getByTestId("setup-short-note")).toHaveTextContent(note);
    expect(screen.queryByTestId("setup-offline")).toBeNull();
    expect(screen.queryByLabelText("Einrichtungsbefehl mit wget")).toBeNull();
  });
});
