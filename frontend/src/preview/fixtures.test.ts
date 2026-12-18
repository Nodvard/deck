import { describe, expect, it, vi } from "vitest";

import { previewState, respond } from "./fixtures";

type Row = Record<string, unknown>;

it("Vorschau übernimmt die gespeicherte Profilsprache", () => {
  const path = "/api/v1/me";
  expect(respond(path, "GET")).toMatchObject({ locale: "de" });
  try {
    expect(respond(path, "PATCH", { locale: "en" })).toMatchObject({ locale: "en" });
    expect(respond(path, "GET")).toMatchObject({ locale: "en" });
    expect(respond(path, "PATCH", { display_name: "Admin" })).toMatchObject({ locale: "en" });
    expect(respond("/api/v1/auth/refresh", "POST")).toMatchObject({ user: { locale: "en" } });
  } finally {
    respond(path, "PATCH", { locale: "de" });
  }
});

it("Vorschau zeigt Update-Arten und Freigabe zusammen", () => {
  const helper = previewState.helper;
  previewState.helper = "bereit";
  try {
    expect(respond("/api/v1/system/updates", "GET")).toMatchObject({
      available: true,
      kinds: ["behoben"],
      kinds_complete: true,
      approved: true,
      approved_key: "21fe31dfa154a261",
    });
  } finally {
    previewState.helper = helper;
  }
});

function rows(path: string): Row[] {
  const value = respond(path, "GET") as Row[] | { data: Row[] };
  return Array.isArray(value) ? value : value.data;
}

const overview = () => respond("/api/v1/overview", "GET") as Row & { backups: { total: number; ok: number }; services_running: number; attention: Row[] };

describe("Vorschau: Übersicht und Modulseiten erzählen dieselben Daten", () => {
  it("Gäste im Proxmox-Widget wie in der Serverliste", () => {
    const expected = [
      ["bastion", "down"], ["docker", "up"], ["docker-lxc", "up"], ["game-win", "up"],
      ["ki-server", "up"], ["monitoring", "up"], ["pve1", "up"], ["pve2", "up"],
    ];
    const hosts = rows("/api/v1/ext/proxmox/hosts").map((h) => [h.display_name, h.status]);
    const widget = rows("/api/v1/ext/proxmox/widgets/overview").map((g) => [
      g.name, g.status === "running" ? "up" : g.status === "stopped" ? "down" : g.status,
    ]);
    expect(hosts.sort()).toEqual(expected);
    expect(widget.sort()).toEqual(expected);
  });

  it("laufende Container wie auf der Docker-Seite", () => {
    const running = rows("/api/v1/ext/docker/widgets/matrix").filter((c) => c.state === "running").length;
    expect(overview().services_running).toBe(running);
  });

  it("Proxmox-Updates im Widget wie auf der Proxmox-Seite", () => {
    const nodes = (respond("/api/v1/ext/proxmox/updates", "GET") as { nodes: Row[] }).nodes;
    for (const w of rows("/api/v1/ext/proxmox/widgets/updates")) {
      const node = nodes.find((n) => n.node === w.node)!;
      expect(w.badge, String(w.node)).toBe(node.badge);
    }
  });

  it("Backups in der Übersicht wie im Backup-Center", () => {
    const jobs = rows("/api/v1/ext/backups/widgets/summary").filter((j) => j.job_ref);
    expect(overview().backups.total).toBe(jobs.length);
    expect(overview().backups.ok).toBe(jobs.filter((j) => j.tone === "good").length);
  });

  it("was Aufmerksamkeit braucht, steht auch unter Meldungen", () => {
    const titles = rows("/api/v1/notifications?limit=50").map((n) => n.title);
    for (const a of overview().attention) expect(titles).toContain(a.title);
  });
});

describe("Vorschau: Module", () => {
  it("Shield wendet die Fundfilter der jeweiligen Listenadresse an", () => {
    const path = "/api/v1/ext/shield/defender/findings";
    expect(respond(`${path}?host=h-pi&status_filter=deleted`, "GET")).toMatchObject([
      { id: "f-2", host_id: "h-pi", status: "deleted" },
    ]);
    expect(respond(`${path}/page?host=h-pi&active_only=true`, "GET")).toEqual({
      items: [expect.objectContaining({ id: "f-4", status: "quarantined" })], total: 1, next_cursor: null,
    });
    expect(respond(`${path}/page?host=h-pi&status_filter=ignored`, "GET")).toEqual({
      items: [expect.objectContaining({ id: "f-1", status: "ignored" })], total: 1, next_cursor: null,
    });
    expect(respond(`${path}-page?host=h-pi&active=false&status_filter=ignored`, "GET")).toMatchObject({
      items: [
        { id: "f-4", status: "quarantined" }, { id: "f-2", status: "deleted" }, { id: "f-1", status: "ignored" },
      ], total: 3, next_cursor: null,
    });
  });

  it("Shield zählt und blättert Funde im gewählten Server- und Statusfilter", () => {
    const path = "/api/v1/ext/shield/defender/findings-page";
    expect(respond(path, "GET")).toMatchObject({
      items: [{ id: "f-5" }, { id: "f-4" }, { id: "f-3" }], total: 3, offset: 0, limit: 200, next_cursor: null,
    });
    expect(respond(`${path}?host=h-pi`, "GET")).toMatchObject({
      items: [{ id: "f-4", host_id: "h-pi" }], total: 1, next_cursor: null,
    });
    const query = `${path}?host=h-pi&active=false&limit=1`;
    const first = respond(query, "GET") as { next_cursor: string };
    expect(first).toMatchObject({ items: [{ id: "f-4" }], total: 3, offset: 0, limit: 1, next_cursor: expect.any(String) });
    expect(respond(`${query}&offset=2&cursor=${encodeURIComponent(first.next_cursor)}`, "GET")).toMatchObject({
      items: [{ id: "f-2" }], total: 3, offset: 2, limit: 1,
    });
  });

  it("Shield blättert im Szenario ohne Proxmox nur Funde des Heimservers", async () => {
    vi.resetModules();
    const { applyOhneProxmox, respond: scenarioRespond } = await import("./fixtures");
    applyOhneProxmox(false);
    const path = "/api/v1/ext/shield/defender/findings-page";
    const activePage = {
      items: [{ id: "f-4", host_id: "m-pi", host_name: "Heimserver", status: "quarantined" }],
      total: 1, next_cursor: null,
    };
    expect.soft(scenarioRespond(path, "GET")).toMatchObject(activePage);
    expect.soft(scenarioRespond(`${path}?host=m-pi`, "GET")).toMatchObject(activePage);

    const query = `${path}?active=false&limit=1`;
    const first = scenarioRespond(query, "GET") as { next_cursor: string };
    expect(first).toMatchObject({ items: [{ id: "f-4", host_id: "m-pi" }], total: 3, next_cursor: expect.any(String) });
    expect(scenarioRespond(`${query}&cursor=${encodeURIComponent(first.next_cursor)}`, "GET")).toMatchObject({
      items: [{ id: "f-2", host_id: "m-pi" }], total: 3, next_cursor: expect.any(String),
    });
  });

  it("Backup-Widget zeigt den Leertext der Anwendung", () => {
    const widget = rows("/api/v1/widgets").find((w) => w.ext_id === "backups" && w.id === "summary");
    expect(widget?.view).toMatchObject({ kind: "list", empty_text: "Keine Sicherungsjobs gefunden" });
  });

  it("jedes Modul zeigt seine Beschreibung aus der extension.toml, keinen Platzhalter", () => {
    const modules = rows("/api/v1/extensions");
    expect(modules.length).toBeGreaterThan(5);
    for (const m of modules) {
      expect(m.description, String(m.id)).toEqual(expect.stringMatching(/\S/));
      expect(m.description, String(m.id)).not.toMatch(/^Modul /);
    }
    expect(modules.find((m) => m.id === "docker")?.description).toMatch(/^Findet Docker-Container/);
  });
});
