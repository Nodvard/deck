import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { EventsSection, describeEvent, type DockerEvent } from "./Events";

const EVENTS: DockerEvent[] = [
  { time: 1_800_000_300, type: "container", action: "oom", name: "db", image: "postgres:16", stack: "shop" },
  { time: 1_800_000_200, type: "container", action: "die", name: "web", image: "nginx:1.27", stack: "shop", exit_code: 0 },
  { time: 1_800_000_100, type: "image", action: "pull", name: "nginx:1.27" },
  { time: 1_800_000_000, type: "network", action: "connect", name: "web", network: "shop_default" },
];
const NOW = Math.floor(Date.now() / 1000);
const requests: string[] = [];

function serve(events: () => Response = () => Response.json({ host_id: "h1", hours: 24, events: EVENTS, oldest: NOW - 25 * 3600 })) {
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    requests.push(url);
    if (url.endsWith("/ext/docker/hosts")) return Response.json({ hosts: [{ id: "h1", name: "pi", mode: "full" }] });
    if (url.includes("/events?")) return events();
    throw new Error(url);
  }));
}

beforeEach(() => {
  requests.length = 0;
  window.__nodvardDeck = {
    React: undefined as never, ReactDOM: undefined as never, ReactJsxRuntime: undefined as never,
    getAccessToken: () => "tok", confirmDialog: vi.fn(), promptDialog: vi.fn(), hasPermission: vi.fn().mockReturnValue(true),
  };
});
afterEach(() => vi.unstubAllGlobals());

describe("Ereignisse", () => {
  it("beschreibt Ereignisse in Klartext und markiert Probleme", () => {
    const c = (action: string, more: Partial<DockerEvent> = {}): DockerEvent => ({ time: 1, type: "container", action, name: "web", ...more });
    expect(describeEvent(c("start"))).toEqual({ text: "gestartet", problem: false });
    expect(describeEvent(c("die", { exit_code: 0 }))).toEqual({ text: "beendet (Exit 0)", problem: false });
    expect(describeEvent(c("die", { exit_code: 143 }))).toEqual({ text: "beendet (Exit 143, normal nach „docker stop“)", problem: false });
    expect(describeEvent(c("die", { exit_code: 1 }))).toEqual({ text: "mit Fehler beendet (Exit 1)", problem: true });
    expect(describeEvent(c("die", { exit_code: 137 })).text).toContain("er ließ sich beim Stoppen nicht beenden");
    expect(describeEvent(c("oom")).problem).toBe(true);
    expect(describeEvent(c("health_status", { health: "unhealthy" }))).toEqual({ text: "ungesund (Healthcheck schlägt fehl)", problem: true });
    expect(describeEvent(c("health_status", { health: "healthy" })).text).toBe("gesund");
    expect(describeEvent(c("kill", { signal: "15" })).text).toBe("Signal geschickt: Beenden-Bitte (SIGTERM)");
    expect(describeEvent(c("kill", { signal: "9" })).text).toBe("Signal geschickt: hartes Abbrechen (SIGKILL)");
    expect(describeEvent(c("kill", { signal: "10" })).text).toBe("Signal geschickt: 10");
    expect(describeEvent({ time: 1, type: "network", action: "disconnect", name: "web", network: "bridge" }).text).toBe("vom Netz „bridge“ getrennt");
    expect(describeEvent({ time: 1, type: "volume", action: "destroy", name: "daten" }).text).toBe("Volume gelöscht");
    expect(describeEvent({ time: 1, type: "image", action: "neu", name: "x" }).text).toBe("neu");
  });

  it("zeigt die Liste, filtert im Browser und lädt den Zeitraum neu", async () => {
    serve();
    render(<EventsSection hostId={null} onHost={() => undefined} empty={<p>leer</p>} />);
    const list = within(await screen.findByTestId("events"));
    expect(await list.findByText(/Speicher voll/)).toHaveClass("text-amber-300");
    expect(list.queryByText(/mit dem Netz/)).toBeNull();
    expect(list.queryByText(/Docker erinnert sich nur bis/)).toBeNull();
    expect(requests.at(-1)).toBe("/api/v1/ext/docker/hosts/h1/events?hours=24");
    fireEvent.change(list.getByRole("combobox", { name: "Art" }), { target: { value: "network" } });
    expect(list.getByText("mit dem Netz „shop_default“ verbunden")).toBeInTheDocument();
    fireEvent.change(list.getByRole("combobox", { name: "Art" }), { target: { value: "" } });

    fireEvent.click(list.getByRole("checkbox", { name: "nur Probleme" }));
    expect(list.queryByText("Image geholt")).toBeNull();
    expect(list.getByText("db")).toBeInTheDocument();
    fireEvent.click(list.getByRole("checkbox", { name: "nur Probleme" }));

    fireEvent.change(list.getByRole("combobox", { name: "Art" }), { target: { value: "image" } });
    expect(list.getAllByText(/Image geholt/)).toHaveLength(1);
    fireEvent.change(list.getByRole("combobox", { name: "Art" }), { target: { value: "" } });
    fireEvent.change(list.getByRole("textbox", { name: "Suche" }), { target: { value: "POSTGRES" } });
    expect(list.getByText("db")).toBeInTheDocument();
    expect(list.queryByText("web")).toBeNull();
    fireEvent.change(list.getByRole("textbox", { name: "Suche" }), { target: { value: "gibt es nicht" } });
    expect(list.getByText("Keines der Ereignisse, die Docker noch kennt, passt zu diesem Filter.")).toBeInTheDocument();

    fireEvent.change(list.getByRole("combobox", { name: "Zeitraum" }), { target: { value: "168" } });
    await waitFor(() => expect(requests.at(-1)).toBe("/api/v1/ext/docker/hosts/h1/events?hours=168"));
  });

  it("sagt ehrlich, wie weit Docker zurückreicht", async () => {
    serve(() => Response.json({ host_id: "h1", hours: 24, events: [], oldest: NOW - 600 }));
    render(<EventsSection hostId={null} onHost={() => undefined} empty={<p>leer</p>} />);
    expect(await screen.findByText(/Docker erinnert sich nur bis/)).toHaveClass("text-amber-300");
    expect(screen.getByText("Keines der Ereignisse, die Docker noch kennt, passt zu diesem Filter.")).toBeInTheDocument();
  });

  it("sagt ehrlich, wenn Docker nichts kennt, und zeigt Ladefehler mit Grund", async () => {
    serve(() => Response.json({ host_id: "h1", hours: 24, events: [], oldest: null }));
    const { unmount } = render(<EventsSection hostId={null} onHost={() => undefined} empty={<p>leer</p>} />);
    expect(await screen.findByText(/Docker kennt für diesen Zeitraum keine Ereignisse/)).toBeInTheDocument();
    unmount();

    serve(() => Response.json({ detail: "Server nicht erreichbar: timeout" }, { status: 502 }));
    render(<EventsSection hostId={null} onHost={() => undefined} empty={<p>leer</p>} />);
    expect(await screen.findByText(/Server nicht erreichbar: timeout/)).toBeInTheDocument();
    expect(screen.queryByText(/Docker kennt für diesen Zeitraum/)).toBeNull();
    expect(screen.getByRole("button", { name: "Erneut versuchen" })).toBeInTheDocument();
  });
});
