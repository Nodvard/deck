import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import { mkdir, writeFile } from "node:fs/promises";
import { isIPv4 } from "node:net";
import path from "node:path";
import { setTimeout as sleep } from "node:timers/promises";
import { fileURLToPath } from "node:url";

const BOTS = "/ext/gameserver/bots";
const HELLO = "Hallo von deinem Bot";
const ROOT = fileURLToPath(new URL("../../", import.meta.url));

function deckOrigin(value) {
  const url = new URL(value);
  assert.ok(["http:", "https:"].includes(url.protocol) && !url.username && !url.password);
  const { hostname } = url;
  const loopback = hostname === "localhost" || hostname === "[::1]" ||
    (isIPv4(hostname) && hostname.startsWith("127."));
  assert.ok(url.protocol === "https:" || loopback, "DECK_URL benötigt HTTPS außerhalb von Loopback.");
  assert.equal(url.pathname, "/", "DECK_URL muss auf die Deck-Wurzel zeigen.");
  assert.ok(!url.search && !url.hash);
  return url.origin;
}

export function config(env = process.env) {
  for (const key of ["DECK_URL", "DECK_TOKEN", "BOT_HOST_ID", "DECK_TEST_STAND"])
    assert.ok(env[key]?.trim(), `${key} fehlt.`);
  assert.equal(env.DECK_DISPOSABLE, "1", "DECK_DISPOSABLE=1 für die Wegwerf-Instanz setzen.");
  return {
    url: deckOrigin(env.DECK_URL), token: env.DECK_TOKEN, host: env.BOT_HOST_ID,
    stand: env.DECK_TEST_STAND, output: env.BOT_TEST_REPORT || undefined,
  };
}

export async function run(options) {
  const { token, host, stand, signal, timeoutMs = 180000, intervalMs = 2000 } = options;
  const url = deckOrigin(options.url);
  const name = `abnahme-${randomUUID().replaceAll("-", "").slice(0, 20)}`;
  const report = {
    started_at: new Date().toISOString(), stand, url, host, bot: name,
    template: "python", node: process.version, actions: [], checks: [], result: "fehlgeschlagen",
  };
  report.commit = execFileSync("git", ["rev-parse", "HEAD"], { cwd: ROOT, encoding: "utf8", stdio: ["ignore", "pipe", "ignore"] }).trim();
  report.dirty = !!execFileSync("git", ["status", "--porcelain"], { cwd: ROOT, encoding: "utf8", stdio: ["ignore", "pipe", "ignore"] }).trim();
  const output = options.output ?? path.join(ROOT, "tests/abnahme/belege", `${name}.json`);
  await mkdir(path.dirname(output), { recursive: true });
  await writeFile(output, JSON.stringify(report, null, 2) + "\n", { flag: "wx" });
  let cleaning = false;
  let createSent = false;
  let userId;
  let creationId;
  let pending;
  let error;
  const pause = () => sleep(intervalMs, undefined, { signal: cleaning ? undefined : signal });
  const step = (name, detail) => report.checks.push({ name, detail, result: "bestanden" });

  async function request(route, init = {}, allowed = [200, 202]) {
    const timeout = init.signal ?? AbortSignal.timeout(timeoutMs);
    const response = await fetch(`${url}/api/v1${route}`, {
      ...init, redirect: "error",
      signal: signal && !cleaning ? AbortSignal.any([signal, timeout]) : timeout,
      headers: { Authorization: `Bearer ${token}`, ...init.headers },
    });
    if (!allowed.includes(response.status)) {
      await response.body?.cancel();
      throw Object.assign(new Error(`${init.method ?? "GET"} ${route}: HTTP ${response.status}`), {
        status: response.status,
      });
    }
    return response;
  }
  const json = async (route, init, allowed) => (await request(route, init, allowed)).json();
  const post = (body) => ({
    method: "POST", ...(body === undefined ? {} : {
      headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    }),
  });

  async function waitAction(id) {
    const deadline = Date.now() + timeoutMs;
    for (;;) {
      const state = await json(`/actions/${encodeURIComponent(id)}`);
      if (!["approved", "executing"].includes(state.status)) return state;
      assert.ok(Date.now() < deadline, `Aktion ${id} wird nicht fertig.`);
      await pause();
    }
  }

  function matchesCall(row, { correlationId }) {
    return row.correlation_id === correlationId && row.proposed_by_type === "user" && row.proposed_by_id === userId;
  }

  async function findProposal(call, lookupSignal) {
    const { operation } = call;
    const actionType = `gameserver.bot_${operation}`;
    const key = operation === "create" ? "name" : "bot_id";
    const limit = 100;
    for (let offset = 0;; offset += limit) {
      const query = new URLSearchParams({ host_id: host, action_type: actionType, limit, offset });
      const rows = await json(`/actions?${query}`, { signal: lookupSignal });
      const found = rows.find(row => row.host_id === host && row.action_type === actionType &&
        row.payload?.[key] === name && matchesCall(row, call));
      if (found || rows.length < limit) return found;
    }
  }

  async function waitForProposal(call) {
    const lookupSignal = AbortSignal.timeout(timeoutMs);
    try {
      for (;;) {
        try {
          const found = await findProposal(call, lookupSignal);
          if (found) return found;
        } catch (caught) {
          if (!(caught instanceof TypeError && caught.cause) && !(caught.status >= 500)) throw caught;
        }
        await sleep(intervalMs, undefined, { signal: lookupSignal });
      }
    } catch (caught) {
      if (!lookupSignal.aborted) throw caught;
    }
  }

  function recordOutcome(row, state) {
    row.status = state.status;
    if (row.operation === "create") {
      const detail = state.result?.detail;
      if (typeof detail?.rollback_complete === "boolean") row.rollback_complete = detail.rollback_complete;
      if (state.status === "succeeded" && state.result?.success === true &&
          typeof detail?.creation_id === "string" && /^[a-f0-9]{32}$/.test(detail.creation_id)) {
        creationId = detail.creation_id;
      }
    }
  }

  async function settlePending() {
    if (!pending) return;
    if (!pending.id) {
      const found = await waitForProposal(pending);
      if (!found?.id) {
        const message = `${pending.operation}: Vorschlag nach unklarer Antwort im Journal nicht bestätigt.`;
        if (["create", "delete"].includes(pending.operation)) throw new Error(message);
        (report.cleanup_warnings ??= []).push(message);
        pending = undefined;
        return;
      }
      pending.id = found.id;
      pending.proposal = found.status;
      report.actions.push(pending);
    }
    const route = `/actions/${encodeURIComponent(pending.id)}`;
    let state = await json(route);
    assert.ok(matchesCall(state, pending), "Vorschlag gehört nicht zu diesem Aufruf.");
    if (state.status === "proposed") state = await json(`${route}/reject`, post({ reason: "Abnahmelauf beendet." }));
    if (["approved", "executing"].includes(state.status)) state = await waitAction(pending.id);
    recordOutcome(pending, state);
    assert.ok(!["proposed", "approved", "executing"].includes(state.status), "Aktion läuft beim Aufräumen noch.");
    pending = undefined;
  }

  async function action(operation, body) {
    const route = operation === "create" ? BOTS : `${BOTS}/${name}/${operation}`;
    if (!cleaning) signal?.throwIfAborted();
    const row = { operation, correlationId: randomUUID() };
    if (operation === "create") createSent = true;
    pending = row;
    let proposal;
    try {
      const init = post(body);
      proposal = await json(route, {
        ...init, headers: { ...init.headers, "X-Action-Correlation-ID": row.correlationId },
      });
    } catch (caught) {
      if ([401, 403, 404, 409, 422].includes(caught.status)) pending = undefined;
      throw caught;
    }
    assert.ok(proposal.action_id, `Aktionskennung für ${operation} fehlt.`);
    row.id = proposal.action_id;
    row.proposal = proposal.status;
    report.actions.push(row);
    assert.equal(proposal.status, "proposed", `${operation}: normale Freigabe erwartet.`);
    const actionRoute = `/actions/${encodeURIComponent(row.id)}`;
    const before = await json(actionRoute);
    assert.equal(before.action_type, `gameserver.bot_${operation}`);
    assert.equal(before.host_id, host);
    assert.equal(before.payload[operation === "create" ? "name" : "bot_id"], name);
    assert.ok(matchesCall(before, row), "Vorschlag gehört nicht zu diesem Aufruf.");
    await json(`${actionRoute}/approve`, post());
    const state = await waitAction(row.id);
    recordOutcome(row, state);
    pending = undefined;
    assert.equal(state.status, "succeeded", `${operation}: Aktion ${state.status}.`);
    assert.equal(state.result?.success, true, `${operation}: Ausführung fehlgeschlagen.`);
    assert.ok(state.approved_by_user_id, `${operation}: Nutzerfreigabe fehlt.`);
    if (operation === "create") assert.ok(creationId, "Anlegekennung für den Testbot fehlt.");
    step(operation, { action: row.id });
  }

  async function status(expected, previous) {
    const deadline = Date.now() + timeoutMs;
    for (;;) {
      const list = await json(BOTS);
      const bot = list.bots.find(bot => bot.name === name);
      if (bot?.status?.state === expected && (!previous || bot.status.started_at !== previous)) {
        assert.equal(bot.host_id, host);
        assert.equal(bot.state, "ready");
        assert.equal(bot.pending, false);
        assert.equal(bot.drifted, false);
        assert.ok(!bot.status.error);
        if (expected === "running") assert.ok(Number.isFinite(Date.parse(bot.status.started_at)));
        step(`Status ${expected}`, bot.status);
        return bot.status;
      }
      assert.ok(Date.now() < deadline, `Status ${expected} fehlt oder Startzeit unverändert (${bot?.status?.state}).`);
      await pause();
    }
  }

  async function log(marker) {
    const response = await request(`${BOTS}/hosts/${encodeURIComponent(host)}/${name}/logs`);
    assert.match(response.headers.get("content-type") ?? "", /^application\/x-ndjson/);
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let text = "";
    try {
      for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        text += decoder.decode(value, { stream: true });
        assert.ok(text.length < 1024 * 1024, "Konsole liefert zu viele Daten.");
        let end;
        while ((end = text.indexOf("\n")) >= 0) {
          const event = JSON.parse(text.slice(0, end));
          text = text.slice(end + 1);
          if (event.line === marker) {
            step("Konsole", { line: event.line });
            return;
          }
          assert.ok(!event.end, `Startausgabe fehlt: ${event.end}`);
        }
      }
      throw new Error(`Startausgabe fehlt: ${marker}`);
    } finally {
      await reader.cancel().catch(() => {});
    }
  }

  const source = `gs-bots:${host}`;
  const files = `/files/${encodeURIComponent(source)}`;
  const main = `/${name}/code/main.py`;
  const fileRoute = (operation) => `${files}/${operation}?${new URLSearchParams({ path: main })}`;
  async function writeMain(content) {
    await json(fileRoute("upload"), {
      method: "POST", headers: { "Content-Type": "application/octet-stream" }, body: content,
    });
    const back = Buffer.from(await (await request(fileRoute("download"))).arrayBuffer());
    assert.deepEqual(back, Buffer.from(content), "Dateirundweg: Inhalt weicht ab.");
    step("Dateirundweg", { source, path: main, bytes: back.length });
  }

  try {
    const info = await json("/system/info");
    report.version = info.version;
    report.build = info.build;
    report.image = info.image;
    assert.ok(report.version, "Deck-Version fehlt.");
    ({ id: userId } = await json("/me"));
    assert.ok(typeof userId === "string" && userId, "Kennung des Testkontos fehlt.");
    const list = await json(BOTS);
    assert.equal(list.tag, "bots", "Bot-Host-Tag muss bots sein.");
    assert.ok(list.hosts.some(row => row.host_id === host), "Testhost fehlt auf der Bots-Seite.");
    assert.ok(list.templates.some(row => row.id === "python"), "Python-Vorlage fehlt.");
    assert.ok(!list.bots.some(bot => bot.name === name), "Botname ist schon vergeben.");
    const checked = await json(`${BOTS}/hosts/${encodeURIComponent(host)}/check`, post());
    assert.equal(checked.ok, true, "Docker-Host-Prüfung fehlgeschlagen.");
    report.docker_version = checked.docker_version;
    step("Voraussetzungen", { version: report.version, docker: checked.docker_version });

    await action("create", { name, host_id: host, template: "python", memory_mb: 512, cpus: 1.0, autostart: false });
    const first = await status("running");
    await log(HELLO);
    const sources = await json("/files/sources");
    assert.ok(sources.some(row => row.source_id === source && row.caps.write), "Bot-Dateiquelle fehlt.");
    const entries = await json(`${files}/list?${new URLSearchParams({ path: `/${name}/code` })}`);
    assert.ok(entries.items.some(entry => entry.name === "main.py"), "main.py fehlt im Dateimanager.");
    const original = await (await request(fileRoute("download"))).text();
    assert.ok(original.includes(HELLO), "Startausgabe fehlt in der Python-Vorlage.");
    const startMarker = `Start ${name}`;
    await writeMain(`print(${JSON.stringify(startMarker)}, flush=True)\n${original}`);
    await action("stop");
    await status("stopped");
    await action("start");
    const started = await status("running", first.started_at);
    await log(startMarker);
    const restartMarker = `Neustart ${name}`;
    await writeMain(`print(${JSON.stringify(restartMarker)}, flush=True)\n${original}`);
    await action("restart");
    await status("running", started.started_at);
    await log(restartMarker);
  } catch (caught) {
    error = caught;
    report.error = caught.message;
  } finally {
    cleaning = true;
    try {
      await settlePending();
      if (createSent) {
        const list = await json(BOTS);
        if (list.bots.some(bot => bot.name === name)) {
          assert.ok(creationId, "Ein gleichnamiger Bot ist eingetragen. Seine Zugehörigkeit zur Abnahme ist ungeklärt.");
          try {
            await action("delete", { remove_data: true, creation_id: creationId });
          } finally {
            await settlePending();
          }
        }
        assert.ok(!(await json(BOTS)).bots.some(bot => bot.name === name), "Bot ist noch eingetragen.");
        const found = await json(`${BOTS}/hosts/${encodeURIComponent(host)}/search?missing_base_ok=true`, post());
        assert.ok(!found.found.some(bot => bot.name === name), "Bot-Metadaten sind noch vorhanden.");
        const creation = report.actions.find(row => row.operation === "create");
        if (creation?.status === "failed") {
          assert.equal(creation.rollback_complete, true, "Vollständiger Rückbau der Anlegeaktion ist nicht bestätigt.");
        }
      }
      report.cleanup = "bestanden";
    } catch (caught) {
      report.cleanup = "fehlgeschlagen";
      report.cleanup_error = caught.message;
      error ??= caught;
    }
    report.result = error ? "fehlgeschlagen" : "bestanden";
    report.finished_at = new Date().toISOString();
    await writeFile(output, JSON.stringify(report, null, 2) + "\n");
  }
  if (error) throw new Error(`${error.message}\nProtokoll: ${output}`, { cause: error });
  return { report, output };
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const controller = new AbortController();
  process.once("SIGINT", () => controller.abort(new Error("Abnahmelauf abgebrochen.")));
  try {
    const { output } = await run({ ...config(), signal: controller.signal });
    console.log(`Bot-Abnahme bestanden. Protokoll: ${output}`);
  } catch (error) {
    console.error(error.message);
    process.exitCode = 1;
  }
}
