import assert from "node:assert/strict";
import { createServer } from "node:http";
import { createRequire } from "node:module";
import { mkdirSync, mkdtempSync, readFileSync, rmSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const require = createRequire(path.join(root, "frontend/package.json"));
const tick = (page) => page.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))));
function deferred() {
  let resolve;
  const promise = new Promise((done) => { resolve = done; });
  return { promise, resolve };
}

/** Prüft Ressourcenabrufe und Bedienung im gebauten Frontend. */
export async function testVardBrowser(browser) {
  const { build } = await import("../frontend/node_modules/vite/dist/node/index.js");
  const scratch = path.join(root, "work");
  mkdirSync(scratch, { recursive: true });
  const directory = mkdtempSync(path.join(scratch, "vard-browser-"));
  const previous = process.cwd();
  let server;
  const contexts = [];
  const results = [];
  const imageHits = [];
  const user = { id: "vard-browser", username: "anna", display_name: "Anna", email: null, locale: "de", is_owner: false, permissions: ["notifications.read"] };
  const edition = { id: "deck", product_name: "Nodvard Deck", service: "nodvard-deck", image: "ghcr.io/nodvard/deck", choose_modules: true, repo_tools: true };
  const defaults = { first_steps_dismissed: false, theme: "simple", design_notice_dismissed: true };
  const data = {
    "/api/v1/pages": [],
    "/api/v1/capabilities": { api_version: "0.1.0", view_types: [], extensions: [], feature_flags: {} },
    "/api/v1/app/changelog": { current: "0.15.1", build: null, unreleased: [], versions: [] },
    "/api/v1/notifications/unread-count": { unread: 0 },
    "/api/v1/branding": { product_name: "Nodvard Deck", short_name: "Deck", logo_url: null, favicon_url: null,
      colors: { accent: "#0ea5e9", accent_strong: "#0369a1", background: "#0b1220", surface: "#111a2b", text: "#e6ebf5" } },
  };
  try {
    process.chdir(path.join(root, "frontend"));
    await build({
      root: path.join(root, "frontend"), configFile: path.join(root, "frontend/vite.config.ts"), configLoader: "runner", logLevel: "error",
      build: { outDir: directory },
    });
    process.chdir(previous);
    server = createServer((request, response) => {
      const pathname = new URL(request.url, "http://localhost").pathname;
      if (pathname.startsWith("/vard/")) imageHits.push(pathname);
      let filename = path.resolve(directory, "." + pathname);
      if (!filename.startsWith(directory + path.sep)) { response.writeHead(404).end(); return; }
      if (!path.extname(pathname)) filename = path.join(directory, "index.html");
      try {
        const type = path.extname(filename);
        response.setHeader("Content-Type", ({ ".html": "text/html", ".js": "text/javascript", ".css": "text/css", ".webp": "image/webp" })[type] ?? "application/octet-stream");
        response.setHeader("Cache-Control", "no-store");
        response.end(readFileSync(filename));
      } catch { response.writeHead(404).end(); }
    });
    await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
    const origin = `http://127.0.0.1:${server.address().port}`;
    async function open(state = {}) {
      const context = await browser.newContext({ viewport: { width: 1280, height: 800 } });
      contexts.push(context);
      const page = await context.newPage();
      const requests = [];
      const errors = [];
      page.on("request", (request) => { if (new URL(request.url()).pathname.startsWith("/vard/")) requests.push(request.url()); });
      page.on("pageerror", (error) => errors.push(error.message));
      const initialHits = imageHits.length;
      let preferences = { ...defaults, ...(state.preferences ?? { vard_enabled: true }) };
      const patches = [];
      await page.route("**/api/v1/**", async (route) => {
        const url = new URL(route.request().url());
        const method = route.request().method();
        const body = method === "PATCH" ? route.request().postDataJSON() : undefined;
        let answer;
        let status = 200;
        if (url.pathname === "/api/v1/edition") {
          if (state.editionGate) await state.editionGate.promise;
          answer = { ...edition, ...(state.edition ?? {}) };
        } else if (url.pathname === "/api/v1/auth/refresh") {
          answer = { access_token: "browser-test", user, same_session: true };
        } else if (url.pathname === "/api/v1/me") {
          answer = { ...user, timezone: "Europe/Berlin" };
        } else if (url.pathname === "/api/v1/me/preferences") {
          if (method === "PATCH") {
            patches.push(body);
            if (state.patchGate && "vard_enabled" in body) await state.patchGate.promise;
            if (state.failPatch && "vard_enabled" in body) status = 503;
            else preferences = { ...preferences, ...body };
          } else {
            if (state.preferencesGate) await state.preferencesGate.promise;
            if (state.failLoad) status = 503;
          }
          answer = status === 200 ? preferences : { detail: "Speichern fehlgeschlagen" };
        } else if (url.pathname in data) answer = data[url.pathname];
        else { status = 404; answer = { detail: "Nicht gefunden" }; }
        await route.fulfill({ status, json: answer });
      });
      await page.goto(`${origin}/settings/appearance`, { waitUntil: "domcontentloaded" });
      await page.getByRole("heading", { name: "Darstellung", exact: true }).waitFor();
      return { page, context, requests, errors, patches, initialHits };
    }
    for (const [name, state] of [
      ["aus", { preferences: { vard_enabled: false } }],
      ["Einstellung unbekannt", { preferencesGate: deferred(), preferences: { vard_enabled: false } }],
      ["älteres Backend", { preferences: {} }],
      ["Ladefehler", { failLoad: true }],
      ["Dock", { edition: { id: "dock", product_name: "Nodvard Dock", choose_modules: false } }],
      ["Ausgabe ungeklärt", { editionGate: deferred(), edition: { id: "dock", choose_modules: false } }],
    ]) {
      const test = await open(state);
      if (name === "aus" || name === "älteres Backend" || name === "Ladefehler") {
        await test.page.getByText(name === "älteres Backend" ? "Dieser Server unterstützt die Vard-Einstellung noch nicht." : name === "Ladefehler" ? "Die Einstellung für Vard konnte nicht geladen werden." : "Vard anzeigen", { exact: true }).waitFor();
        if (name === "aus") await test.page.waitForFunction(() => !document.querySelector('[role="switch"]').disabled);
      }
      if (name === "Dock") await test.page.getByText("Docker-Verwaltung", { exact: true }).waitFor();
      if (state.preferencesGate) await test.page.getByRole("switch", { name: "Vard anzeigen" }).waitFor();
      await tick(test.page);
      assert.deepEqual(test.requests, [], name);
      assert.equal(imageHits.length, test.initialHits, name);
      state.preferencesGate?.resolve();
      state.editionGate?.resolve();
      if (state.preferencesGate) await test.page.waitForFunction(() => !document.querySelector('[role="switch"]').disabled);
      if (state.editionGate) await test.page.getByText("Docker-Verwaltung", { exact: true }).waitFor();
      await tick(test.page);
      assert.deepEqual(test.requests, [], name);
      assert.deepEqual(test.errors, [], name);
      results.push(`${name}: kein Bildabruf`);
      await test.context.close();
    }

    const state = { preferences: { vard_enabled: false }, patchGate: deferred() };
    const test = await open(state);
    const toggle = test.page.getByRole("switch", { name: "Vard anzeigen" });
    await toggle.waitFor();
    await test.page.waitForFunction(() => !document.querySelector('[role="switch"]').disabled);
    await toggle.click();
    await test.page.waitForFunction(() => document.querySelector('[role="switch"]').disabled);
    assert.deepEqual(test.requests, [], "Einschalten wartet auf Speichern");
    state.patchGate.resolve();
    const trigger = test.page.getByRole("button", { name: "Vard-Hilfe öffnen" });
    await trigger.waitFor();
    await test.page.waitForFunction(() => document.querySelector('img[src*="/vard/"]')?.naturalWidth > 0);
    assert.equal(test.requests.length, 1);
    assert(test.requests.every((url) => new URL(url).origin === origin));
    assert.equal(await test.page.getByRole("dialog").count(), 0);
    await trigger.focus();
    await test.page.keyboard.press("Enter");
    await test.page.getByRole("dialog", { name: "Willkommen bei Vard" }).waitFor();
    await test.page.keyboard.press("Tab");
    assert(await test.page.getByRole("button", { name: "Schließen" }).evaluate((element) => element === document.activeElement));
    await test.page.keyboard.press("Escape");
    await test.page.getByRole("dialog").waitFor({ state: "hidden" });
    await test.page.waitForFunction(() => document.activeElement?.textContent?.trim() === "Vard-Hilfe öffnen");
    assert(await trigger.evaluate((element) => element === document.activeElement));
    await test.page.keyboard.press("Space");
    await test.page.getByRole("button", { name: "Schließen" }).click();
    await test.page.waitForFunction(() => document.activeElement?.textContent?.trim() === "Vard-Hilfe öffnen");
    assert(await trigger.evaluate((element) => element === document.activeElement));
    results.push("Tastatur, Dialog und Fokusrückgabe");
    for (const [width, height] of [[280, 800], [320, 800], [375, 800], [480, 800], [768, 800], [1280, 800], [740, 360]]) {
      await test.page.setViewportSize({ width, height });
      const layout = await trigger.evaluate((button) => {
        const rect = button.getBoundingClientRect();
        const image = button.querySelector("img").getBoundingClientRect();
        const header = button.closest("header").getBoundingClientRect();
        const main = document.querySelector("main").getBoundingClientRect();
        const controls = [...button.closest("header").querySelectorAll("button")]
          .filter((element) => element.getBoundingClientRect().width > 0).map((element) => {
            const r = element.getBoundingClientRect();
            return { left: r.left, right: r.right, top: r.top, bottom: r.bottom };
          });
        return { visible: rect.left >= 0 && rect.right <= innerWidth && rect.top >= header.top && rect.bottom <= header.bottom,
          imageFits: image.top >= rect.top && image.bottom <= rect.bottom,
          clear: header.bottom <= main.top, overflow: document.documentElement.scrollWidth > innerWidth,
          overlaps: controls.some((a, i) => controls.slice(i + 1).some((b) => a.left < b.right && a.right > b.left && a.top < b.bottom && a.bottom > b.top)) };
      });
      assert.deepEqual(layout, { visible: true, imageFits: true, clear: true, overflow: false, overlaps: false }, `Header bei ${width} × ${height} px`);
    }
    results.push("Schmale Ansicht und niedriges Querformat ohne Überdeckung");
    state.failPatch = true;
    await toggle.click();
    await test.page.getByText(/Vard bleibt für diese Sitzung ausgeblendet/).waitFor();
    assert.equal(await trigger.count(), 0);
    const hitsAfterOff = test.requests.length;
    await test.page.getByRole("radio", { name: /Klassisch hell/ }).click();
    await tick(test.page);
    assert.equal(test.requests.length, hitsAfterOff);
    assert.equal(await test.page.locator("html").getAttribute("data-theme"), "classic");
    state.failPatch = false;
    state.patchGate = deferred();
    const isOffPatch = (request) => new URL(request.url()).pathname === "/api/v1/me/preferences" &&
      request.method() === "PATCH" && request.postDataJSON().vard_enabled === false;
    const sentOff = test.page.waitForRequest(isOffPatch);
    const savedOff = test.page.waitForResponse((response) => isOffPatch(response.request()));
    await test.page.getByRole("button", { name: "Erneut speichern" }).click();
    await sentOff;
    assert.equal(await toggle.isDisabled(), true);
    state.patchGate.resolve();
    const confirmation = await savedOff;
    assert.equal(confirmation.status(), 200);
    assert.equal((await confirmation.json()).vard_enabled, false);
    await test.page.waitForFunction(() => !document.querySelector('[role="switch"]').disabled);
    await test.page.getByRole("alert").waitFor({ state: "hidden" });
    assert.equal(await toggle.isChecked(), false);
    await test.page.reload();
    await toggle.waitFor();
    await test.page.waitForFunction(() => !document.querySelector('[role="switch"]').disabled);
    assert.equal(await toggle.isChecked(), false);
    assert.equal(await trigger.count(), 0);
    assert.equal(test.requests.length, hitsAfterOff);
    assert(test.patches.some((patch) => patch.theme === "classic"));
    assert.deepEqual(test.errors, []);
    results.push("Speicherfehler, Wiederholung und Theme-Auswahl");
    await test.context.close();

    const broken = await open();
    await broken.page.route("**/vard/vard_sitzen_256.webp", (route) => route.fulfill({ status: 404, body: "" }));
    const failedImage = broken.page.waitForResponse((response) => response.url().endsWith("/vard/vard_sitzen_256.webp") && response.status() === 404);
    await broken.page.reload();
    await failedImage;
    await broken.page.waitForFunction(() => !document.querySelector('img[src*="/vard/"]'));
    const textButton = broken.page.getByRole("button", { name: "Vard-Hilfe öffnen" });
    await textButton.waitFor();
    await textButton.click();
    await broken.page.getByRole("dialog", { name: "Willkommen bei Vard" }).waitFor();
    await broken.page.getByRole("button", { name: "Schließen" }).click();
    await broken.page.waitForFunction(() => document.activeElement?.textContent?.trim() === "Vard-Hilfe öffnen");
    assert(await textButton.evaluate((element) => element === document.activeElement));
    assert.deepEqual(broken.errors, []);
    results.push("Bildfehler: Textknopf und Hilfe bleiben bedienbar");
    return results;
  } finally {
    process.chdir(previous);
    for (const context of contexts) await context.close();
    if (server) await new Promise((resolve) => server.close(resolve));
    assert(directory.startsWith(scratch + path.sep + "vard-browser-"));
    rmSync(directory, { recursive: true, force: true });
  }
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const { chromium } = require("playwright");
  const browser = await chromium.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH });
  try { console.log(await testVardBrowser(browser)); }
  finally { await browser.close(); }
}
