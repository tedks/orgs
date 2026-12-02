'use strict';

const assert = require('node:assert/strict');
const { spawn } = require('node:child_process');
const fs = require('node:fs/promises');
const http = require('node:http');
const path = require('node:path');
const { command, failure, openDesktop, privateDirectory, start, stop, waitFor } = require('./desktop.cjs');
const { leasePath } = require('./protocol.cjs');

const ready = [217, 231, 255];
const complete = [219, 246, 228];
const operatorSeen = [250, 233, 207];
const rgb = values => 'rgb(' + values.join(',') + ')';

function fixture(outside) {
  return new Promise((resolve, reject) => {
    let unwanted = 0;
    let next = false;
    const server = http.createServer((req, res) => {
      res.setHeader('Content-Type', 'text/html; charset=utf-8');
      res.setHeader('Cache-Control', 'no-store');
      const route = req.url.split('?', 1)[0];
      if (route === '/sentinel') unwanted++;
      if (route === '/next') {
        next = true;
        res.end('<!doctype html><title>Next fixture</title><p id="new-state">Next</p>');
        return;
      }
      if (route === '/favicon.ico') {
        res.writeHead(404).end();
        return;
      }
      res.end(`<!doctype html><title>Desktop fixture</title>
        <style>body{background:${rgb(ready)};font:22px sans-serif;margin:30px}</style>
        <p id="state">Ready</p>
        <input id="text" aria-label="Fixture input">
        <input id="number" type="number" value="4" aria-label="Fixture number">
        <p id="number-echo">4</p>
        <input id="masked" type="password" value="invented-hidden-value" aria-label="Masked fixture">
        <button id="replace" type="button">Replace</button>
        <button type="button" class="custom">Custom</button>
        <button id="apply" type="button">Apply</button>
        ${outside ? `
          <a id="outside" href="${outside}/sentinel">Other origin</a>
          <form action="${outside}/sentinel">
            <input name="action">
            <button id="send-outside" type="submit">Send</button>
          </form>
          <label for="send-outside"><span id="outside-label">Other origin via label</span></label>` : ''}
        <input id="check" type="checkbox">
        <label id="local-label" for="check">Toggle a fixture checkbox</label>
        <a id="next" href="/next">Next page</a>
        <a id="moving-link" href="/next"><span id="link-child">Linked child</span></a>
        <form id="moving-form" action="/next">
          <button id="moving-submit" type="submit"><span id="submit-child">Submit child</span></button>
        </form>
        <label id="moving-label" for="moving-submit">Submit label</label>
        <button id="replace-link" type="button">Rerender link</button>
        <button id="replace-submit" type="button">Rerender submit</button>
        <button id="replace-form" type="button">Rerender form</button>
        <script>
          window.addEventListener('keydown', event => {
            if (event.code === 'KeyV') {
              document.getElementById('state').textContent = 'Operator observed';
              document.body.style.backgroundColor = '${rgb(operatorSeen)}';
            }
          });
          document.getElementById('replace').onclick = () => {
            const target = document.getElementById('text');
            target.replaceWith(target.cloneNode());
          };
          for (const kind of ['link', 'submit', 'form']) {
            document.getElementById('replace-' + kind).onclick = () => {
              const original = document.getElementById('moving-' + kind);
              const replacement = original.cloneNode();
              replacement.append(...original.childNodes);
              original.replaceWith(replacement);
            };
          }
          document.getElementById('number').onchange = event => {
            document.getElementById('number-echo').textContent = event.target.value;
          };
          document.getElementById('check').onchange = () => {
            document.getElementById('state').textContent = 'Local label observed';
          };
          document.getElementById('apply').onclick = () => {
            if (document.getElementById('text').value === 'Sample message') {
              document.getElementById('state').textContent = 'Applied';
              document.body.style.backgroundColor = '${rgb(complete)}';
            }
          };
        </script>`);
    });
    server.once('error', reject);
    server.listen(0, '127.0.0.1', () => resolve({
      origin: 'http://127.0.0.1:' + server.address().port,
      close: () => new Promise(resolve => server.close(resolve)),
      unwanted: () => unwanted,
      next: () => next,
    }));
  });
}

function cli(runtime, args, input) {
  return new Promise((resolve, reject) => {
    const child = spawn(process.execPath, [path.join(__dirname, 'real-desktop'), ...args], {
      stdio: ['pipe','pipe','pipe'],
      env: { ...process.env, XDG_RUNTIME_DIR: runtime },
    });
    const out = [];
    const err = [];
    child.stdout.on('data', data => out.push(data));
    child.stderr.on('data', data => err.push(data));
    child.stdin.on('error', () => {});
    child.stdin.end(input);
    child.on('error', reject);
    child.on('close', status => {
      if (status !== 0) {
        const line = Buffer.concat(err).toString('utf8').trim();
        const match = /^real-desktop: ([a-z-]+)$/u.exec(line);
        reject(failure(match ? match[1] : 'proof-subcommand-failed'));
        return;
      }
      try {
        resolve(JSON.parse(Buffer.concat(out).toString('utf8')));
      } catch {
        reject(failure('proof-receipt-invalid'));
      }
    });
  });
}

function viewerPixel(display, color) {
  const script = [
    'from PIL import ImageGrab',
    'import os, sys',
    'image = ImageGrab.grab(bbox=(440,500,480,540), xdisplay=os.environ["DISPLAY"])',
    'print(int(image.convert("RGB").getcolors(1600) == [(1600, tuple(map(int,sys.argv[1:])))]))',
  ].join('\n');
  return command('python3', ['-c', script, ...color.map(String)], { env: display.env }).trim() === '1';
}

function typeOnViewer(display) {
  const script = [
    'from time import sleep',
    'from ctypes import CDLL, c_int, c_uint, c_ulong, c_ubyte, c_void_p',
    'x, xt = CDLL("libX11.so.6"), CDLL("libXtst.so.6")',
    'x.XOpenDisplay.restype = c_void_p',
    'x.XKeysymToKeycode.argtypes = [c_void_p,c_ulong]',
    'x.XKeysymToKeycode.restype = c_ubyte',
    'x.XSync.argtypes = [c_void_p,c_int]',
    'xt.XTestFakeMotionEvent.argtypes = [c_void_p,c_int,c_int,c_int,c_ulong]',
    'xt.XTestFakeButtonEvent.argtypes = [c_void_p,c_uint,c_int,c_ulong]',
    'xt.XTestFakeKeyEvent.argtypes = [c_void_p,c_uint,c_int,c_ulong]',
    'd = x.XOpenDisplay(None)',
    'assert d and xt.XTestFakeMotionEvent(d,0,500,500,0)',
    'x.XSync(d,0)',
    'sleep(.2)',
    'assert xt.XTestFakeButtonEvent(d,1,1,0)',
    'x.XSync(d,0)',
    'sleep(.2)',
    'assert xt.XTestFakeButtonEvent(d,1,0,0)',
    'x.XSync(d,0)',
    'sleep(.2)',
    'code = x.XKeysymToKeycode(d,ord("v"))',
    'assert code',
    'assert xt.XTestFakeKeyEvent(d,code,1,0)',
    'x.XSync(d,0)',
    'sleep(.15)',
    'assert xt.XTestFakeKeyEvent(d,code,0,0)',
    'x.XSync(d,0)',
    'sleep(.2)',
  ].join('\n');
  command('python3', ['-c', script], { env: display.env });
}

async function releaseLease(run, name, root) {
  const retryable = new Set([
    'lease-unavailable', 'lease-busy', 'connection-closed', 'operator-viewer-still-connected',
  ]);
  if (!await waitFor(async () => {
    try {
      await privateDirectory(root);
    } catch (error) {
      if (error.code === 'ENOENT') return true;
      throw error;
    }
    try {
      assert.deepEqual(await run(['release', name]), { released: true });
      return true;
    } catch (error) {
      if (retryable.has(error.code)) return false;
      throw error;
    }
  }, 14000)) throw failure('proof-lease-cleanup-unverified');
  await assert.rejects(fs.lstat(root), { code: 'ENOENT' });
}

async function proof() {
  const runtime = process.env.XDG_RUNTIME_DIR;
  if (!runtime || !path.isAbsolute(runtime)) throw failure('runtime-directory-required');
  await privateDirectory(runtime);
  const root = await fs.mkdtemp(path.join(runtime, 'rd-proof-'));
  const run = (args, input) => cli(root, args, input);
  const names = ['first', 'second'];
  const [a, b] = names;
  const roots = [];
  const viewerRoot = path.join(root, 'viewer');
  let independent, viewer, first, second, problem;
  let retainViewer = false;
  try {
    for (const name of names) roots.push(await leasePath(name, root));
    second = await fixture();
    first = await fixture(second.origin);
    const startups = await Promise.allSettled([
      run(['start', a, '--origin', first.origin]),
      run(['start', b, '--origin', second.origin]),
    ]);
    const failed = startups.find(item => item.status === 'rejected');
    if (failed) throw failed.reason;
    const [browserA, browserB] = startups.map(item => item.value);
    assert.notEqual(browserA.viewer_socket, browserB.viewer_socket);
    await assert.rejects(run(['read', a, '#state']), { code: 'inspect-required' });
    await run(['inspect', b]);
    await fs.mkdir(viewerRoot, { mode: 0o700 });
    try {
      independent = await openDesktop(viewerRoot);
    } catch (error) {
      retainViewer = error.code === 'desktop-cleanup-unverified';
      throw error;
    }
    viewer = start('vncviewer', [
      '-ViewOnly=0', '-FullScreen=1', '-Shared=1', '-AcceptClipboard=0', '-SendClipboard=0',
      browserA.viewer_socket,
    ], independent.env);
    if (!await waitFor(() => viewerPixel(independent, ready), 6000)) {
      throw failure('proof-viewer-before-unverified');
    }
    typeOnViewer(independent);
    if (await waitFor(() => !viewerPixel(independent, ready), 1000)) {
      throw failure('proof-viewer-input-not-blocked');
    }
    const observed = await run(['inspect', a]);
    assert(observed.items.some(item => item.selector === '#apply'));
    assert(!JSON.stringify(observed).includes('invented-hidden-value'));
    assert.deepEqual(await run(['read', a, '#state']), { text: 'Ready' });
    await assert.rejects(run(['input', a, '#masked'], 'synthetic'), { code: 'unsupported-input-target' });
    await assert.rejects(run(['input', a, '#number'], 'letters'), { code: 'input-value-rejected' });
    assert.deepEqual(await run(['read', a, '#number-echo']), { text: '4' });
    await run(['input', a, '#number'], '21');
    assert.deepEqual(await run(['read', a, '#number-echo']), { text: '21' });
    await assert.rejects(run(['open', a, second.origin + '/sentinel']), { code: 'origin-not-approved' });
    await assert.rejects(run(['click', a, '#outside']), { code: 'origin-not-approved' });
    await assert.rejects(run(['click', a, '#send-outside']), { code: 'origin-not-approved' });
    await run(['inspect', a, '#outside-label']);
    await assert.rejects(run(['click', a, '#outside-label']), { code: 'origin-not-approved' });
    assert.equal(second.unwanted(), 0);
    await run(['inspect', a, '#local-label']);
    await run(['click', a, '#local-label']);
    assert.deepEqual(await run(['read', a, '#state']), { text: 'Local label observed' });
    for (const [rerender, target] of [
      ['#replace-link', '#link-child'],
      ['#replace-submit', '#submit-child'],
      ['#replace-form', '#submit-child'],
    ]) {
      await run(['inspect', a, target]);
      await run(['inspect', a, '#moving-label']);
      await run(['click', a, rerender]);
      await assert.rejects(run(['click', a, target]), { code: 'target-changed' });
      if (rerender !== '#replace-link') {
        await assert.rejects(run(['click', a, '#moving-label']), { code: 'target-changed' });
      }
      assert.equal(first.next(), false);
    }
    await assert.rejects(run(['click', a, '.custom']), { code: 'target-inspect-required' });
    assert.deepEqual(await run(['inspect', a, '.custom']), { tag: 'button', selector: '.custom' });
    await run(['click', a, '.custom']);
    await run(['click', a, '#replace']);
    await assert.rejects(run(['input', a, '#text'], 'Sample message'), { code: 'target-changed' });
    await run(['inspect', a, '#text']);
    await run(['input', a, '#text'], 'Sample message');
    await run(['click', a, '#apply']);
    assert.deepEqual(await run(['read', a, '#state']), { text: 'Applied' });
    if (!await waitFor(() => viewerPixel(independent, complete), 6000)) {
      throw failure('proof-viewer-after-unverified');
    }
    assert.deepEqual(await run(['read', b, '#state']), { text: 'Ready' });
    await assert.rejects(run(['attach', a]), { code: 'viewer-still-connected' });
    async function detach() {
      await stop(viewer);
      viewer = null;
      if (!await waitFor(async () => (await run(['status', a])).viewers === 0)) {
        throw failure('proof-viewer-release-unverified');
      }
    }
    await detach();
    assert.equal((await run(['attach', a])).mode, 'operator');
    viewer = start('vncviewer', [
      '-ViewOnly=0', '-FullScreen=1', '-Shared=1', '-AcceptClipboard=0', '-SendClipboard=0',
      browserA.viewer_socket,
    ], independent.env);
    if (!await waitFor(() => viewerPixel(independent, complete), 6000)) {
      throw failure('proof-operator-attach-unverified');
    }
    await assert.rejects(run(['click', a, '#apply']), { code: 'operator-in-control' });
    await assert.rejects(run(['return', a]), { code: 'operator-viewer-still-connected' });
    typeOnViewer(independent);
    if (!await waitFor(() => viewerPixel(independent, operatorSeen), 6000)) {
      throw failure('proof-operator-input-unverified');
    }
    await detach();
    assert.equal((await run(['return', a])).mode, 'automation');
    await assert.rejects(run(['read', a, '#state']), { code: 'inspect-required' });
    await run(['inspect', a]);
    assert.deepEqual(await run(['read', a, '#state']), { text: 'Operator observed' });
    await run(['click', a, '#next']);
    assert(await waitFor(first.next));
    assert(await waitFor(async () => {
      try {
        await run(['read', a, '#state']);
        return false;
      } catch (error) {
        return error.code === 'inspect-required';
      }
    }));
    await run(['inspect', a]);
    assert.deepEqual(await run(['read', a, '#new-state']), { text: 'Next' });
    await releaseLease(run, a, roots[0]);
    await assert.rejects(run(['status', a]), { code: 'lease-unavailable' });
    assert.deepEqual(await run(['read', b, '#state']), { text: 'Ready' });
  } catch (error) {
    problem = error;
  } finally {
    // The whole runtime is exclusively owned, including leases whose launch
    // returned no usable receipt. Never remove it while a lease remains.
    const faults = [];
    try {
      await stop(viewer);
    } catch (error) {
      faults.push(error);
    }
    try {
      if (independent) await independent.close();
    } catch (error) {
      faults.push(error);
    }
    const cleanup = roots.map((lease, index) => releaseLease(run, names[index], lease));
    if (first) cleanup.push(first.close());
    if (second) cleanup.push(second.close());
    for (const result of await Promise.allSettled(cleanup)) {
      if (result.status === 'rejected') faults.push(result.reason);
    }
    if (!retainViewer && !faults.length) {
      try {
        await privateDirectory(root);
        await fs.rm(root, { recursive: true });
      } catch (error) {
        faults.push(error);
      }
    }
    if (faults.length) {
      const errors = problem ? [problem, ...faults] : faults;
      throw errors.length === 1 ? errors[0] : new AggregateError(errors);
    }
  }
  if (problem) throw problem;
  return {
    proof: 'passed', fixture: 'loopback', viewer: 'independent-tigervnc',
    phases: ['ready','applied','operator-observed'], concurrent_lease_isolation: true,
    origin_document_and_element_scope: true, native_activation_scope: true,
    viewer_input_blocked_during_automation: true,
    operator_return: true, released: true,
  };
}

module.exports = { proof };
