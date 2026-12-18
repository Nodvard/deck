import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { mkdtemp, readFile, rm } from "node:fs/promises";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { config, run } from "./bots.mjs";

const BOTS = "/api/v1/ext/gameserver/bots";
const original = 'import time\nprint("Hallo von deinem Bot", flush=True)\nwhile True: time.sleep(60)\n';
const creationId = "1".repeat(32);

async function fixture(t, fault) {
  const dir = await mkdtemp(path.join(os.tmpdir(), "deck-bots-"));
  const output = path.join(dir, "protokoll.json");
  const calls = [];
  const actions = new Map();
  let delayedProposal;
  let journalFailed = false;
  let bot;
  let content = original;
  let lines = [];
  let tick = 0;
  let removed = false;
  function boot() {
    bot.status = { state: "running", started_at: new Date(++tick * 1000).toISOString() };
    lines.push(...[...content.matchAll(/print\("([^"]+)"/g)].map(match => match[1]));
  }
  function execute(row) {
    if (row.operation === "create") {
      bot = { name: row.payload.name, host_id: "h1", state: "ready", pending: false, drifted: false };
      boot();
      if (fault === "start-missing") bot.status.state = "stopped";
    } else if (row.operation === "stop") {
      if (fault !== "stop-status") bot.status.state = "stopped";
    } else if (row.operation === "start") {
      const before = bot.status.started_at;
      boot();
      if (fault === "start-time") bot.status.started_at = before;
    } else if (row.operation === "restart") {
      if (fault !== "restart-noop") boot();
    } else if (row.operation === "delete") {
      assert.equal(row.payload.remove_data, true);
      removed = true;
      bot = undefined;
      content = "";
    }
  }
  const server = http.createServer(async (req, res) => {
    try {
      assert.equal(req.headers.authorization, "Bearer test-token");
      const url = new URL(req.url, "http://test");
      const route = decodeURIComponent(url.pathname);
      const chunks = [];
      for await (const chunk of req) chunks.push(chunk);
      const text = Buffer.concat(chunks).toString();
      calls.push([req.method, route]);
      function json(body, status = 200) {
        res.writeHead(status, { "Content-Type": "application/json" });
        res.end(JSON.stringify(body));
      }
      if (route === "/api/v1/system/info") return json({ version: "test-version" });
      if (route === "/api/v1/me") return json({ id: "owner" });
      if (route === BOTS && req.method === "GET") return json({
        bots: bot ? [bot] : [], hosts: [{ host_id: "h1" }], templates: [{ id: "python" }],
        tag: fault === "tag" ? "spiele" : "bots",
      });
      if (route === `${BOTS}/hosts/h1/check`) return json({ ok: fault !== "docker", docker_version: "test-docker" });
      if (route === `${BOTS}/hosts/h1/search`) {
        if (fault?.startsWith("create-rollback") && url.searchParams.get("missing_base_ok") !== "true") {
          return json({ detail: "Der Bot-Basisordner fehlt oder ist eine Verknüpfung." }, 422);
        }
        if (fault === "search-denied") return json({ detail: "Die Bot-Ordner ließen sich nicht lesen." }, 422);
        return json({ found: fault === "leftovers" && removed ? [{ name: [...actions.values()][0].payload.name }] : [] });
      }
      if (route.endsWith("/logs")) {
        res.writeHead(200, { "Content-Type": "application/x-ndjson" });
        if (fault === "log-timeout") return;
        const events = fault === "log-missing" ? [{ note: "Hallo von deinem Bot" }, { end: "Ende" }]
          : [...lines.map(line => ({ line: fault === "log-wrong" ? `Nicht ${line}` : line })), { end: "Ende" }];
        const data = events.map(event => JSON.stringify(event) + "\n").join("");
        res.write(data.slice(0, 7));
        return res.end(data.slice(7));
      }
      if (route === "/api/v1/files/sources") return json([{ source_id: "gs-bots:h1", caps: { write: true } }]);
      if (route.startsWith("/api/v1/files/gs-bots:h1/")) {
        assert.equal(url.searchParams.get("path"), `/${bot.name}/code${route.endsWith("/list") ? "" : "/main.py"}`);
        if (route.endsWith("/list")) return json({ items: [{ name: "main.py" }] });
        if (route.endsWith("/upload")) {
          if (fault === "file-denied") return json({}, 403);
          assert.equal(req.headers["content-type"], "application/octet-stream");
          content = text;
          return json({ name: "main.py" });
        }
        if (route.endsWith("/download")) {
          res.writeHead(200, { "Content-Type": "application/octet-stream" });
          return res.end(fault === "file-corrupt" && content !== original ? content + "x" : content);
        }
      }
      if (route === "/api/v1/actions") {
        assert.equal(req.method, "GET");
        if (fault === "dropped-stop" && !journalFailed) {
          journalFailed = true;
          return req.socket.destroy();
        }
        const host = url.searchParams.get("host_id");
        const type = url.searchParams.get("action_type");
        const offset = Number(url.searchParams.get("offset") ?? 0);
        const limit = Number(url.searchParams.get("limit") ?? 100);
        assert.equal(host, "h1");
        json([...actions.values()].reverse()
          .filter(row => row.host_id === host && row.action_type === type).slice(offset, offset + limit));
        if (delayedProposal?.action_type === type) {
          actions.set(delayedProposal.id, delayedProposal);
          delayedProposal = undefined;
        }
        return;
      }
      if (route.startsWith("/api/v1/actions/")) {
        const id = route.split("/")[4];
        const row = actions.get(id);
        assert.ok(row, `Unbekannte Aktion ${id}`);
        if (route.endsWith("/approve")) {
          assert.equal(row.status, "proposed");
          if (fault === "approval-denied" && row.operation === "stop") return json({}, 403);
          row.status = "executing";
          row.approved_by_user_id = "owner";
          return json(row, 202);
        }
        if (route.endsWith("/reject")) {
          row.status = "denied";
          return json(row);
        }
        if (row.status === "executing" && row.polled++) {
          if (fault === "create-name-taken" && row.operation === "create") {
            bot = { name: row.payload.name, host_id: "h1" };
            row.status = "failed";
            row.result = { success: false, detail: { rollback_complete: true } };
            return json(row);
          }
          if (fault?.startsWith("create-rollback") && row.operation === "create") {
            row.status = "failed";
            row.result = { success: false };
            if (fault !== "create-rollback-unknown") {
              row.result.detail = { rollback_complete: fault === "create-rollback-complete" };
            }
            return json(row);
          }
          execute(row);
          row.status = fault === "action-failed" && row.operation === "stop" ? "failed" : "succeeded";
          row.result = { success: !(fault === "result-failed" && row.operation === "stop") };
          if (row.operation === "create") row.result.detail = { creation_id: creationId };
          if (fault === "approver-missing" && row.operation === "stop") row.approved_by_user_id = null;
        }
        return json(row);
      }
      if (req.method === "POST" && (route === BOTS || route.startsWith(`${BOTS}/${bot?.name}/`))) {
        const operation = route === BOTS ? "create" : route.split("/").at(-1);
        if (fault === `dropped-${operation}`) return req.socket.destroy();
        if (fault === "cleanup-denied" && operation === "delete") return json({}, 403);
        const id = `a${actions.size + 1}`;
        const payload = text ? JSON.parse(text) : { bot_id: bot.name };
        if (operation === "delete") payload.bot_id = bot.name;
        const row = {
          id, operation, status: "proposed", payload, host_id: "h1", action_type: `gameserver.bot_${operation}`,
          proposed_by_type: "user", proposed_by_id: "owner", correlation_id: req.headers["x-action-correlation-id"], polled: 0,
        };
        if (fault === "wrong-host" && operation === "stop") row.host_id = "anderer-host";
        if (fault === "auto-approved" && operation === "stop") {
          execute(row);
          row.status = "succeeded";
        }
        if (fault === `late-${operation}-proposal`) {
          delayedProposal = row;
          return req.socket.destroy();
        }
        actions.set(id, row);
        if (fault === `lost-${operation}-response`) {
          if (operation === "create") {
            actions.set("fremd", { ...row, id: "fremd", payload: { name: "anderer-bot" } });
          }
          if (operation === "stop") {
            actions.set("anderer-aufruf", { ...row, id: "anderer-aufruf", correlation_id: "anderer-aufruf" });
            actions.set("anderes-konto", { ...row, id: "anderes-konto", proposed_by_id: "anderes-konto" });
          }
          return req.socket.destroy();
        }
        return json({ action_id: id, status: row.status }, 202);
      }
      json({ detail: "Unbekannter Weg" }, 404);
    } catch (error) {
      res.writeHead(500);
      res.end(error.message);
    }
  });
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  t.after(async () => {
    server.closeAllConnections();
    await new Promise(resolve => server.close(resolve));
    await rm(dir, { recursive: true, force: true });
  });
  const options = {
    url: `http://127.0.0.1:${server.address().port}`, token: "test-token", host: "h1",
    stand: "HTTP-Testdouble", output, timeoutMs: 500, intervalMs: 5,
  };
  return { options, calls, actions, report: async () => JSON.parse(await readFile(output, "utf8")), removed: () => removed };
}

test("Vollständiger Bedienweg mit Freigabe, Konsole, Dateirundweg und Aufräumen", async t => {
  const env = await fixture(t);
  const { report } = await run(env.options);
  assert.equal(report.result, "bestanden");
  assert.equal(report.cleanup, "bestanden");
  assert.equal(report.version, "test-version");
  assert.equal(report.stand, "HTTP-Testdouble");
  assert.match(report.commit, /^[a-f0-9]{40}$/);
  assert.deepEqual(report.actions.map(row => row.operation), ["create", "stop", "start", "restart", "delete"]);
  assert.ok(report.actions.every(row => row.proposal === "proposed" && row.status === "succeeded"));
  assert.equal(env.calls.filter(([method, route]) => method === "POST" && route.endsWith("/approve")).length, 5);
  assert.equal([...env.actions.values()].find(row => row.operation === "delete").payload.creation_id, creationId);
  assert.equal(report.checks.filter(row => row.name === "Konsole").length, 3);
  assert.equal(report.checks.filter(row => row.name === "Dateirundweg").length, 2);
  assert.ok(env.removed());
  assert.equal((await env.report()).result, "bestanden");
  assert.doesNotMatch(JSON.stringify(report), /test-token/);
});

for (const [fault, message] of [
  ["start-missing", /Status running fehlt/],
  ["log-missing", /Startausgabe fehlt/],
  ["log-wrong", /Startausgabe fehlt/],
  ["log-timeout", /timeout|aborted/i],
  ["file-corrupt", /Dateirundweg/],
  ["file-denied", /HTTP 403/],
  ["stop-status", /Status stopped fehlt/],
  ["start-time", /Startzeit unverändert/],
  ["restart-noop", /Startzeit unverändert/],
  ["approval-denied", /HTTP 403/],
  ["action-failed", /Aktion failed/],
  ["result-failed", /Ausführung fehlgeschlagen/],
  ["approver-missing", /Nutzerfreigabe fehlt/],
  ["wrong-host", /anderer-host/],
  ["auto-approved", /normale Freigabe erwartet/],
]) test(`Fehler wird rot und räumt auf: ${fault}`, async t => {
  const env = await fixture(t, fault);
  await assert.rejects(run(env.options), message);
  const report = await env.report();
  assert.equal(report.result, "fehlgeschlagen");
  assert.equal(report.cleanup, "bestanden");
  assert.ok(env.removed());
});

for (const fault of ["cleanup-denied", "leftovers", "search-denied"]) test(`Aufräumfehler bleibt rot: ${fault}`, async t => {
  const env = await fixture(t, fault);
  await assert.rejects(run(env.options));
  const report = await env.report();
  assert.equal(report.result, "fehlgeschlagen");
  assert.equal(report.cleanup, "fehlgeschlagen");
  assert.ok(report.cleanup_error);
});

for (const operation of ["create", "stop", "delete"]) test(`Verlorene Antwort hinterlässt keinen offenen Vorschlag: ${operation}`, async t => {
  const env = await fixture(t, `lost-${operation}-response`);
  await assert.rejects(run(env.options), /fetch failed/);
  const report = await env.report();
  const row = [...env.actions.values()].find(row => row.operation === operation && row.id !== "fremd");
  assert.equal(row.status, "denied");
  if (operation === "create") assert.equal(env.actions.get("fremd").status, "proposed");
  if (operation === "stop") {
    assert.equal(env.actions.get("anderer-aufruf").status, "proposed");
    assert.equal(env.actions.get("anderes-konto").status, "proposed");
    assert.ok(env.removed());
  }
  assert.equal(report.cleanup, operation === "delete" ? "fehlgeschlagen" : "bestanden");
});

test("Fehlgeschlagenes Anlegen berechtigt nicht zum Löschen eines gleichnamigen Bots", async t => {
  const env = await fixture(t, "create-name-taken");
  await assert.rejects(run(env.options), /create: Aktion failed/);
  assert.ok(![...env.actions.values()].some(row => row.operation === "delete"));
  assert.equal(env.removed(), false);
  assert.equal((await env.report()).cleanup, "fehlgeschlagen");
});

test("Vollständiger Rückbau des ersten Anlegens zählt als aufgeräumt", async t => {
  const env = await fixture(t, "create-rollback-complete");
  await assert.rejects(run(env.options), /create: Aktion failed/);
  const report = await env.report();
  assert.equal(report.result, "fehlgeschlagen");
  assert.equal(report.cleanup, "bestanden");
});

for (const operation of ["create", "stop"]) test(`Vorschlag wird erst nach der ersten Journalabfrage sichtbar: ${operation}`, async t => {
  const env = await fixture(t, `late-${operation}-proposal`);
  await assert.rejects(run(env.options), /fetch failed/);
  const report = await env.report();
  const row = [...env.actions.values()].find(row => row.operation === operation);
  assert.equal(row.status, "denied");
  assert.equal(report.cleanup, "bestanden");
  if (operation === "stop") assert.ok(env.removed());
});

test("Ausbleibender Anlegevorschlag bleibt als ungeklärt vermerkt", async t => {
  const env = await fixture(t, "dropped-create");
  await assert.rejects(run(env.options), /fetch failed/);
  const report = await env.report();
  assert.equal(env.actions.size, 0);
  assert.equal(report.cleanup, "fehlgeschlagen");
  assert.match(report.cleanup_error, /create.*Journal/);
  assert.ok(env.calls.filter(([, route]) => route === "/api/v1/actions").length > 1);
});

test("Ausbleibender Stoppvorschlag verhindert die Löschfreigabe nicht", async t => {
  const env = await fixture(t, "dropped-stop");
  await assert.rejects(run(env.options), /fetch failed/);
  const report = await env.report();
  assert.deepEqual([...env.actions.values()].map(row => row.operation), ["create", "delete"]);
  assert.equal(report.result, "fehlgeschlagen");
  assert.equal(report.cleanup, "bestanden");
  assert.match(report.cleanup_warnings[0], /stop.*Journal/);
  assert.ok(env.removed());
});

for (const fault of ["create-rollback-network", "create-rollback-unknown"]) test(`Leere Ordnersuche bestätigt den Rückbau nicht: ${fault}`, async t => {
  const env = await fixture(t, fault);
  await assert.rejects(run(env.options), /create: Aktion failed/);
  const report = await env.report();
  assert.equal(report.cleanup, "fehlgeschlagen");
  assert.match(report.cleanup_error, /Rückbau/);
});

for (const fault of ["tag", "docker"]) test(`Voraussetzung fehlt: ${fault}`, async t => {
  const env = await fixture(t, fault);
  await assert.rejects(run(env.options));
  assert.equal(env.actions.size, 0);
});

test("Vorhandenes Protokoll wird vor dem ersten Zugriff abgewiesen", async t => {
  const env = await fixture(t);
  await run(env.options);
  const before = env.calls.length;
  await assert.rejects(run(env.options), /EEXIST/);
  assert.equal(env.calls.length, before);
});

for (const fault of [undefined, "file-corrupt"]) test(`CLI-Exitcode: ${fault ?? "vollständiger Ablauf"}`, async t => {
  const env = await fixture(t, fault);
  const child = spawn(process.execPath, [fileURLToPath(new URL("./bots.mjs", import.meta.url))], {
    env: { ...process.env, DECK_URL: env.options.url, DECK_TOKEN: "test-token", BOT_HOST_ID: "h1",
      DECK_TEST_STAND: "CLI-Testdouble", DECK_DISPOSABLE: "1", BOT_TEST_REPORT: env.options.output },
    stdio: ["ignore", "pipe", "pipe"],
  });
  let stderr = "";
  child.stderr.on("data", chunk => { stderr += chunk; });
  const code = await new Promise((resolve, reject) => { child.once("exit", resolve); child.once("error", reject); });
  assert.equal(code, fault ? 1 : 0);
  if (fault) assert.match(stderr, /Dateirundweg/);
  assert.equal((await env.report()).result, fault ? "fehlgeschlagen" : "bestanden");
  assert.ok(env.removed());
});

test("Konfiguration verlangt Wegwerf-Instanz und Teststand", () => {
  const env = { DECK_URL: "http://localhost:18058", DECK_TOKEN: "test-token", BOT_HOST_ID: "h1", DECK_TEST_STAND: "commit+image", DECK_DISPOSABLE: "1" };
  assert.equal(config(env).stand, "commit+image");
  for (const key of Object.keys(env)) assert.throws(() => config({ ...env, [key]: "" }));
  for (const url of ["file:///tmp/deck", "http://user:{passwort}@localhost", "http://localhost/api/v1", "http://localhost/?token=x"])
    assert.throws(() => config({ ...env, DECK_URL: url }));
});

test("Konfiguration erlaubt HTTP nur für Loopback", () => {
  const env = { DECK_TOKEN: "test-token", BOT_HOST_ID: "h1", DECK_TEST_STAND: "commit+image", DECK_DISPOSABLE: "1" };
  for (const url of ["http://localhost:18058", "http://127.0.0.1", "http://127.12.34.56", "http://[::1]", "https://deck.example"]) {
    assert.equal(config({ ...env, DECK_URL: url }).url, url);
  }
  for (const url of ["http://deck.example", "http://192.0.2.1", "http://[2001:db8::1]", "http://localhost.example", "http://127.example"]) {
    assert.throws(() => config({ ...env, DECK_URL: url }), /HTTPS/);
  }
});
