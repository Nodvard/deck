import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const root = fileURLToPath(new URL('..', import.meta.url));
const bash = spawnSync('bash', ['--version']).status === 0;
const modes = [[], ['--deck-container', 'stack-deck-1', '--updater-container', 'stack-updater-1']];

const docker = String.raw`
const { appendFileSync } = require('node:fs');
const { spawnSync } = require('node:child_process');
const args = process.argv.slice(2);
appendFileSync(process.env.TEST_CALLS, JSON.stringify(args) + '\n');
if (args.includes('sh')) {
  const command = args[args.indexOf('sh') + 2];
  const id = [
    'id() {',
    '  if [ "$#" = 1 ]; then',
    '    [ "$1" = -u ] && echo "$TEST_UID" || echo "$TEST_GID"',
    '  elif [ "$2" = nodvard-deck ] && [ -n "$TEST_APP_UID" ]; then',
    '    [ "$1" = -u ] && echo "$TEST_APP_UID" || echo "$TEST_APP_GID"',
    '  else',
    '    return 1',
    '  fi',
    '}',
  ].join('\n');
  const done = spawnSync('bash', ['-c', id + '\n' + command], { encoding: 'utf8' });
  process.stdout.write(done.stdout);
  process.stderr.write(done.stderr);
  process.exit(done.status);
}
if (args.includes('nodvard_deck.core.updater_signing')) console.log('ab'.repeat(32));
`;

function withSetup(args, ids, check, applicationIds = []) {
  const temporary = mkdtempSync(path.join(root, '.setup-updater-test-'));
  try {
    const driver = path.join(temporary, 'docker.cjs');
    const log = path.join(temporary, 'calls.jsonl');
    writeFileSync(driver, docker);
    writeFileSync(path.join(temporary, 'docker'), '#!/usr/bin/env bash\nexec "$TEST_NODE" "$TEST_DOCKER" "$@"\n', { mode: 0o755 });
    const env = {
      ...process.env, TEST_NODE: process.execPath, TEST_DOCKER: driver,
      TEST_SCRIPT: path.join(root, 'deploy/setup-updater.sh'), TEST_CALLS: log, TEST_BIN: temporary,
      TEST_UID: String(ids[0]), TEST_GID: String(ids[1]),
      TEST_APP_UID: String(applicationIds[0] ?? ''), TEST_APP_GID: String(applicationIds[1] ?? ''),
    };
    delete env.MSYS_NO_PATHCONV;
    delete env.MSYS2_ARG_CONV_EXCL;
    const bootstrap = 'if command -v cygpath >/dev/null; then TEST_BIN="$(cygpath -u "$TEST_BIN")"; fi; '
      + 'export PATH="$TEST_BIN:$PATH"; hash -r; [ "$(command -v docker)" = "$TEST_BIN/docker" ] || exit 99; ';
    const run = command => spawnSync('bash', ['-c', bootstrap + command, '--', ...args], {
      env, encoding: 'utf8', timeout: 15000,
    });
    const done = run('bash "$TEST_SCRIPT" "$@"');
    assert.equal(done.status, 0, done.stdout + done.stderr);
    const calls = () => readFileSync(log, 'utf8').trim().split('\n').map(line => JSON.parse(line));
    check(calls, run);
  } finally {
    assert.equal(path.dirname(temporary), path.resolve(root));
    rmSync(temporary, { recursive: true, force: true });
  }
}

for (const args of modes) {
  const mode = args.length ? 'Container' : 'Compose';
  test(`${mode}: /state bleibt am nativen Programm unverändert`, { skip: !bash }, () => {
    withSetup(args, [1000, 1000], calls => {
      const helper = calls().find(call => call.includes('-c') && call.includes('python'));
      assert.equal(helper[helper.indexOf('-c') + 2], '/state');
    });
  });
  for (const index of [3, 4]) {
    test(`${mode}: Reparaturbefehl ${index - 2} behält den Containerpfad`, { skip: !bash }, () => {
      withSetup(args, [1000, 1000], (calls, run) => {
        const helper = calls().find(call => call.includes('-c') && call.includes('python'));
        const repair = run(helper[helper.indexOf('-c') + index]);
        assert.equal(repair.status, 0, repair.stderr);
        assert.equal(calls().at(-1).at(-1), '/state/request-key.pub');
      });
    });
  }
  for (const ids of [[0, 0], [1000, 1000], [1234, 2345]]) {
    test(`${mode}: Schlüsselaufruf als Anwendungsbenutzer bei ${ids.join(':')}`, { skip: !bash }, () => {
      withSetup(args, ids, calls => {
        const key = calls().find(call => call.includes('nodvard_deck.core.updater_signing'));
        assert(key.includes('--user'), 'Der Schlüsselaufruf braucht einen ausdrücklichen Benutzer');
        assert.equal(key[key.indexOf('--user') + 1], ids[0] === 0 ? '1000:1000' : ids.join(':'));
      });
    });
  }
  test(`${mode}: Root verwendet UID und GID von nodvard-deck`, { skip: !bash }, () => {
    withSetup(args, [0, 0], calls => {
      const key = calls().find(call => call.includes('nodvard_deck.core.updater_signing'));
      assert.equal(key[key.indexOf('--user') + 1], '1234:2345');
    }, [1234, 2345]);
  });
}
