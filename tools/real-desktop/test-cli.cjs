'use strict';

const assert = require('node:assert/strict');
const { spawnSync } = require('node:child_process');
const { mkdtempSync, chmodSync, mkdirSync, rmSync, symlinkSync } = require('node:fs');
const path = require('node:path');
const { PassThrough } = require('node:stream');
const { test } = require('node:test');
const { MAX_INPUT, httpUrl, leasePath, line, request, validate } = require('./protocol.cjs');

function runtime(t) {
  const root = mkdtempSync(path.join('/tmp', 'rd-cli-'));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  return root;
}

test('lease names and runtime paths are scoped', async t => {
  const root = runtime(t);
  const lease = await leasePath('trial_2', root);
  assert.equal(lease, path.join(root, 'real-desktop', 'trial_2'));
  for (const name of ['../trial', '.dot', '', '/trial', 'a'.repeat(33)]) {
    await assert.rejects(leasePath(name, root), { code: 'invalid-lease-name' });
  }
  const linked = path.join(root, 'alias');
  symlinkSync(root, linked);
  await assert.rejects(leasePath('trial', linked), { code: 'unsafe-runtime-directory' });
  chmodSync(root, 0o755);
  await assert.rejects(leasePath('trial', root), { code: 'unsafe-runtime-directory' });
});

test('HTTP origin rejects user information and other schemes', () => {
  assert.equal(httpUrl('https://example.invalid:8443/path?q=v').origin,
               'https://example.invalid:8443');
  for (const url of ['file:///example', 'https://a:b@example.invalid', 'broken']) {
    assert.throws(() => httpUrl(url), { code: 'invalid-url' });
  }
});

test('wire validates actions and byte limits', () => {
  validate({ command: 'inspect', arg: '#item' });
  validate({ command: 'input', arg: '#item', value: 'a'.repeat(MAX_INPUT) });
  assert.throws(() => validate({ command: 'eval' }), { code: 'invalid-command' });
  assert.throws(() => validate({ command: 'click', arg: ' ' }), { code: 'invalid-selector' });
  assert.throws(() => validate({ command: 'input', arg: '#item', value: 'é'.repeat(MAX_INPUT) }),
                { code: 'invalid-input' });
});

test('wire handles fragments and refuses oversize or combined frames', async () => {
  const socket = new PassThrough();
  const waiting = line(socket, 80);
  socket.write('{"command":');
  socket.write('"status"}\n');
  assert.deepEqual(await waiting, { command: 'status' });
  for (const [data, error, limit] of [
    ['{}\n{}\n', 'invalid-message', 80], ['{"abc":2}\n', 'message-too-large', 5],
    ['{broken}\n', 'invalid-message', 80],
  ]) {
    const input = new PassThrough();
    const response = line(input, limit);
    input.end(data);
    await assert.rejects(response, { code: error });
  }
});

test('control client requires an owned socket', async t => {
  const base = runtime(t);
  const lease = await leasePath('trial', base);
  await assert.rejects(request(lease, { command: 'status' }), { code: 'lease-unavailable' });
  mkdirSync(lease, { mode: 0o700 });
  symlinkSync('missing', path.join(lease, 'control.sock'));
  await assert.rejects(request(lease, { command: 'status' }), { code: 'unsafe-control-socket' });
});

test('CLI parses arguments and keeps failed input out of output', t => {
  const root = runtime(t);
  function run(args, input) {
    return spawnSync(process.execPath, [path.join(__dirname, 'real-desktop'), ...args], {
      env: { XDG_RUNTIME_DIR: root }, input, encoding: 'utf8', timeout: 3000,
    });
  }
  const help = run(['--help']);
  assert.equal(help.status, 0);
  assert.match(help.stdout, /inspect NAME \[CSS\]/u);
  for (const [args, error] of [
    [['status','trial','extra'], 'unexpected-arguments'],
    [['inspect','trial','#one','#two'], 'unexpected-arguments'],
    [['status','trial'], 'lease-unavailable'],
    [['start','trial','--origin','https://example.invalid/page'], 'invalid-origin'],
    [['start','trial','--origin','http://127.0.0.1:80','--url','http://127.0.0.1:81/'], 'origin-not-approved'],
  ]) {
    const result = run(args);
    assert.equal(result.status, 1);
    assert.equal(result.stdout, '');
    assert.equal(result.stderr, 'real-desktop: ' + error + '\n');
  }
  const invalid = run(['input','trial','#item'], Buffer.from([65, 0xff]));
  assert.equal(invalid.status, 1);
  assert.equal(invalid.stdout, '');
  assert.equal(invalid.stderr, 'real-desktop: invalid-input\n');
});
