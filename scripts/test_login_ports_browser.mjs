import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import { createServer } from "node:http";
import { createRequire } from "node:module";
import { existsSync, mkdirSync, mkdtempSync, rmSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const require = createRequire(path.join(root, "frontend/package.json"));
const python = process.env.PYTHON ?? "python3";
const COOKIE = "nodvard_deck_refresh";
const ACCOUNT = { username: "anna", password: "ein-langes-passwort" };
const SETUP_CODE = "TEST-CODE-2345";

const listen = (server) => new Promise((resolve) => server.listen(0, "127.0.0.1", () => resolve(server.address().port)));

async function freePort() {
  const server = createServer();
  const port = await listen(server);
  await new Promise((resolve) => server.close(resolve));
  return port;
}

/** Startet Deck wie im Container: erst `boot` (Migration), dann uvicorn mit dem gebauten Frontend. */
async function startDeck(data) {
  const port = await freePort();
  const env = {
    ...process.env,
    PYTHONPATH: [path.join(root, "backend/src"), path.join(root, "sdk/python")].join(path.delimiter),
    NODVARD_DECK_ENV: "dev", NODVARD_DECK_DATA_DIR: data,
    NODVARD_DECK_DATABASE_URL: `sqlite+aiosqlite:///${path.join(data, "lattice.db")}`,
    NODVARD_DECK_MASTER_KEY_PATH: path.join(data, "master.key"),
    NODVARD_DECK_VAULT_KEYRING_PATH: path.join(data, "vault_keyring.json"),
    NODVARD_DECK_JWT_SECRET_PATH: path.join(data, "jwt_secret.key"),
    NODVARD_DECK_EXT_DATA_DIR: path.join(data, "ext"), NODVARD_DECK_EXTENSIONS_DIR: path.join(data, "erweiterungen"),
    NODVARD_DECK_FRONTEND_DIST: path.join(root, "frontend/dist"),
    NODVARD_DECK_SETUP_CODE: SETUP_CODE, NODVARD_DECK_METRICS_INTERVAL_S: "0",
  };
  const boot = spawnSync(python, ["-m", "nodvard_deck.boot"], { cwd: root, env, encoding: "utf8" });
  assert.equal(boot.status, 0, boot.stdout + boot.stderr);
  const child = spawn(python, ["-m", "uvicorn", "nodvard_deck.main:app", "--host", "127.0.0.1", "--port", String(port)], { cwd: root, env, stdio: "ignore" });
  const origin = `http://127.0.0.1:${port}`;
  for (let attempt = 0; attempt < 300; attempt += 1) {
    const answer = await fetch(`${origin}/api/v1/health`).catch(() => null);
    if (answer?.ok) return { origin, stop: () => child.kill() };
    assert.equal(child.exitCode, null, "Deck ist beim Start beendet worden");
    await new Promise((resolve) => setTimeout(resolve, 200));
  }
  child.kill();
  throw new Error("Deck wurde nicht rechtzeitig bereit");
}

/** Ein zweiter Dienst auf demselben Rechnernamen: Er merkt sich, welche Cookies ankommen, und kann eigene setzen. */
async function startOther() {
  const received = [];
  const server = createServer((request, response) => {
    if (request.url !== "/") received.push(request.headers.cookie ?? "");
    if (request.url === "/api/v1/auth/set") response.setHeader("Set-Cookie", `${COOKIE}=fremd; Path=/api/v1/auth; HttpOnly; SameSite=Strict`);
    response.setHeader("Content-Type", "text/html");
    response.end("<!doctype html><title>Anderer Dienst</title>");
  });
  const origin = `http://127.0.0.1:${await listen(server)}`;
  return { origin, received, stop: () => new Promise((resolve) => server.close(resolve)) };
}

const post = (url, body, headers = {}) =>
  fetch(url, { method: "POST", headers: { "Content-Type": "application/json", ...headers }, body: JSON.stringify(body) });

/** Zwei Ports auf einem Namen: Was der zweite empfängt, ergibt bei Deck keine Anmeldung. */
export async function testLoginPortsBrowser(browser) {
  assert(existsSync(path.join(root, "frontend/dist/index.html")), "Zuerst das Frontend bauen: npm run build");
  const scratch = path.join(root, "work");
  mkdirSync(scratch, { recursive: true });
  const data = mkdtempSync(path.join(scratch, "login-ports-"));
  const results = [];
  let deck, other, context;
  try {
    deck = await startDeck(data);
    other = await startOther();
    assert.equal((await post(`${deck.origin}/api/v1/auth/bootstrap`, { ...ACCOUNT, setup_code: SETUP_CODE })).status, 201);

    context = await browser.newContext();
    const page = await context.newPage();
    const reload = async () => {
      const [answer] = await Promise.all([
        page.waitForResponse((response) => response.url().endsWith("/api/v1/auth/refresh")),
        page.reload(),
      ]);
      return answer.status();
    };
    await page.goto(`${deck.origin}/login`);
    await page.locator("#login-username").fill(ACCOUNT.username);
    await page.locator("#login-password").fill(ACCOUNT.password);
    const [login] = await Promise.all([
      page.waitForResponse((response) => response.url().endsWith("/api/v1/auth/login")),
      page.getByRole("button", { name: "Anmelden", exact: true }).click(),
    ]);
    assert.equal(login.status(), 200);
    await page.waitForURL((url) => url.pathname !== "/login");
    assert.equal(await reload(), 200, "Neuladen hält die Anmeldung");

    const visit = await context.newPage();
    await visit.goto(other.origin);
    await visit.evaluate(() => fetch("/api/v1/auth/x"));
    const token = other.received.at(-1)?.match(new RegExp(`${COOKIE}=([^;]+)`))?.[1];
    assert(token, `Am zweiten Port kam kein ${COOKIE} an: Die Gegenproben mit dem Token allein sind nicht gelaufen`);
    results.push("Cookie am zweiten Port: kommt an");
    assert.equal(await visit.evaluate(() => localStorage.length), 0, "Der Speicher ist je Port getrennt");

    const cookie = { Cookie: `${COOKIE}=${token}` };
    for (const [way, body, headers] of [["Cookie", {}, cookie], ["Body", { refresh_token: token }, {}]]) {
      const renewed = await post(`${deck.origin}/api/v1/auth/refresh`, body, headers);
      assert.equal(renewed.status, 401, `Verlängern nur mit dem Token (${way})`);
      assert(!(await renewed.text()).includes("access_token"));
      assert.equal((await post(`${deck.origin}/api/v1/auth/logout`, body, headers)).status, 204);
    }
    results.push("Token allein: weder Verlängern noch Abmelden");
    assert.equal(await reload(), 200, "Die Anmeldung des Nutzers besteht weiter");

    await visit.evaluate(() => fetch("/api/v1/auth/set"));
    const status = await reload();
    results.push(`Fremdes Cookie vom zweiten Port: ${status === 200 ? "ohne Wirkung" : "Nutzer ist abgemeldet"}`);
    if (status !== 200) {
      await page.locator("#login-password").waitFor();
      assert(await page.evaluate(() => localStorage.getItem("nodvard-deck.refreshKey")), "Der zweite Wert bleibt bis zum Abmelden");
    }
    return results;
  } finally {
    await context?.close();
    await other?.stop();
    deck?.stop();
    assert(data.startsWith(scratch + path.sep + "login-ports-"));
    rmSync(data, { recursive: true, force: true });
  }
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const { chromium, firefox } = require("playwright");
  const type = process.env.PLAYWRIGHT_BROWSER === "firefox" ? firefox : chromium;
  const browser = await type.launch({ executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH });
  try { console.log(browser.version(), await testLoginPortsBrowser(browser)); }
  finally { await browser.close(); }
}
