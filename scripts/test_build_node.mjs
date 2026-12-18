import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

const read = (path) => readFileSync(new URL(`../${path}`, import.meta.url), "utf8").replaceAll("\r\n", "\n");
const docker = read("deploy/Dockerfile");
const ci = read(".github/workflows/ci.yml");

function buildNode(text) {
  const stage = text.match(/^FROM --platform=\$BUILDPLATFORM (\S+) AS frontend-build$/m);
  assert.ok(stage, "Frontend-Baustufe fehlt");
  const pin = stage[1].match(/^node:(22\.(\d+)\.(\d+))-slim@sha256:[a-f0-9]{64}$/);
  assert.ok(pin, "Node braucht einen vollständigen Patchstand und Digest");
  assert.ok(Number(pin[2]) > 23 || Number(pin[2]) === 23 && Number(pin[3]) >= 5,
    "Node braucht die Sicherheitskorrekturen vom November 2026");
  return { image: stage[1], version: pin[1] };
}

test("Frontend-Baustufe legt Node 22 mit November-Korrekturen und Digest fest", () => {
  buildNode(docker);
});

test("Bisheriger Hauptversionstag wird abgelehnt", () => {
  const old = docker.replace(/^(FROM --platform=\$BUILDPLATFORM )\S+( AS frontend-build)$/m, "$1node:22-slim$2");
  assert.throws(() => buildNode(old), /vollständigen Patchstand und Digest/);
});

test("Beide CI-Schritte verwenden den Patchstand der Frontend-Baustufe", () => {
  const { version } = buildNode(docker);
  const setups = ci.split(/^      - /m).filter((step) => step.startsWith("uses: actions/setup-node@"));
  assert.equal(setups.length, 2);
  for (const step of setups) {
    assert.equal(step.match(/^          node-version: "([^"]+)"$/m)?.[1], version);
  }
});

test("Docker und beide CI-Jobs protokollieren die verwendete Node-Version", () => {
  const stage = docker.split(/^FROM /m)[1];
  assert.match(stage, /^RUN node --version && npm --version$/m);
  assert.ok(stage.indexOf("RUN node --version") < stage.indexOf("RUN cd frontend && npm ci"));
  for (const name of ["dock-image", "frontend"]) {
    const job = ci.split(`  ${name}:\n`)[1]?.split(/^  \S/m)[0];
    assert.ok(job, name);
    assert.match(job, /^      - run: node --version && npm --version$/m);
    assert.ok(job.indexOf("run: node --version") > job.indexOf("uses: actions/setup-node@"));
    assert.ok(job.indexOf("run: node --version") < job.indexOf("run: npm ci"));
  }
  assert.match(ci, /^      - run: node --test scripts\/test_build_node\.mjs$/m);
});

test("Build-Protokoll nennt das festgelegte Abbild und die Herstellerquelle", () => {
  const protocol = read("docs/abnahme/BUILD-NODE.md");
  assert.ok(protocol.includes(buildNode(docker).image));
  assert.ok(protocol.includes("https://nodejs.org/en/blog/release/v22.23.5"));
  assert.ok(protocol.includes("linux/amd64"));
  assert.ok(protocol.includes("linux/arm64"));
});
