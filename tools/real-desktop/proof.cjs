'use strict';

const assert = require('node:assert/strict');
const { randomBytes } = require('node:crypto');
const { spawn } = require('node:child_process');
const fs = require('node:fs/promises');
const http = require('node:http');
const path = require('node:path');
const { command, failure, openDesktop, start, stop, waitFor } = require('./desktop.cjs');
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
      if (req.url === '/sentinel') unwanted++;
      if (req.url === '/next') {
        next = true;
        res.end('<!doctype html><title>Next fixture</title><p id="new-state">Next</p>');
        return;
      }
      if (req.url === '/favicon.ico') {
        res.writeHead(404).end();
        return;
      }
      res.end(`<!doctype html><title>Desktop fixture</title>
        <style>body{background:${rgb(ready)};font:22px sans-serif;margin:30px}</style>
        <p id="state">Ready</p>
        <input id="text" aria-label="Fixture input">
        <input id="masked" type="password" value="invented-hidden-value" aria-label="Masked fixture">
        <button id="replace" type="button">Replace</button>
        <button type="button" class="custom">Custom</button>
        <button id="apply" type="button">Apply</button>
        ${outside ? `<a id="outside" href="${outside}/sentinel">Other origin</a>` : ''}
        <a id="next" href="/next">Next page</a>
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

function cli(args, input) {
  return new Promise((resolve, reject) => {
    const child = spawn(process.execPath, [path.join(__dirname, 'real-desktop'), ...args], {
      stdio: ['pipe','pipe','pipe'],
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

async function proof() {
  const suffix = randomBytes(5).toString('hex');
  const a = 'proof-a-' + suffix;
  const b = 'proof-b-' + suffix;
  const roots = await Promise.all([leasePath(a), leasePath(b)]);
  let browserA, browserB, independent, viewer, viewerRoot, first, second;
  try {
    second = await fixture();
    first = await fixture(second.origin);
    const startups = await Promise.allSettled([
      cli(['start', a, '--origin', first.origin]),
      cli(['start', b, '--origin', second.origin]),
    ]);
    if (startups[0].status === 'fulfilled') browserA = startups[0].value;
    if (startups[1].status === 'fulfilled') browserB = startups[1].value;
    const failed = startups.find(item => item.status === 'rejected');
    if (failed) throw failed.reason;
    assert.notEqual(browserA.viewer_socket, browserB.viewer_socket);
    viewerRoot = await fs.mkdtemp(path.join(process.env.XDG_RUNTIME_DIR, 'desktop-viewer-'));
    independent = await openDesktop(viewerRoot);
    viewer = start('vncviewer', [
      '-ViewOnly=1', '-FullScreen=1', '-Shared=1', '-AcceptClipboard=0', '-SendClipboard=0',
      browserA.viewer_socket,
    ], independent.env);
    if (!await waitFor(() => viewerPixel(independent, ready), 6000)) {
      throw failure('proof-viewer-before-unverified');
    }
    const observed = await cli(['inspect', a]);
    assert(observed.items.some(item => item.selector === '#apply'));
    assert(!JSON.stringify(observed).includes('invented-hidden-value'));
    assert.deepEqual(await cli(['read', a, '#state']), { text: 'Ready' });
    await assert.rejects(cli(['input', a, '#masked'], 'synthetic'), { code: 'unsupported-input-target' });
    await assert.rejects(cli(['open', a, second.origin + '/sentinel']), { code: 'origin-not-approved' });
    await assert.rejects(cli(['click', a, '#outside']), { code: 'origin-not-approved' });
    assert.equal(second.unwanted(), 0);
    await assert.rejects(cli(['click', a, '.custom']), { code: 'target-inspect-required' });
    assert.deepEqual(await cli(['inspect', a, '.custom']), { tag: 'button', selector: '.custom' });
    await cli(['click', a, '.custom']);
    await cli(['click', a, '#replace']);
    await assert.rejects(cli(['input', a, '#text'], 'Sample message'), { code: 'target-changed' });
    await cli(['inspect', a, '#text']);
    await cli(['input', a, '#text'], 'Sample message');
    await cli(['click', a, '#apply']);
    assert.deepEqual(await cli(['read', a, '#state']), { text: 'Applied' });
    if (!await waitFor(() => viewerPixel(independent, complete), 6000)) {
      throw failure('proof-viewer-after-unverified');
    }
    assert.deepEqual(await cli(['read', b, '#state']), { text: 'Ready' });
    await assert.rejects(cli(['attach', a]), { code: 'viewer-still-connected' });
    async function detach() {
      await stop(viewer);
      viewer = null;
      if (!await waitFor(async () => (await cli(['status', a])).viewers === 0)) {
        throw failure('proof-viewer-release-unverified');
      }
    }
    await detach();
    assert.equal((await cli(['attach', a])).mode, 'operator');
    viewer = start('vncviewer', [
      '-ViewOnly=0', '-FullScreen=1', '-Shared=1', '-AcceptClipboard=0', '-SendClipboard=0',
      browserA.viewer_socket,
    ], independent.env);
    if (!await waitFor(() => viewerPixel(independent, complete), 6000)) {
      throw failure('proof-operator-attach-unverified');
    }
    await assert.rejects(cli(['click', a, '#apply']), { code: 'operator-in-control' });
    await assert.rejects(cli(['return', a]), { code: 'operator-viewer-still-connected' });
    typeOnViewer(independent);
    if (!await waitFor(() => viewerPixel(independent, operatorSeen), 6000)) {
      throw failure('proof-operator-input-unverified');
    }
    await detach();
    assert.equal((await cli(['return', a])).mode, 'automation');
    await assert.rejects(cli(['read', a, '#state']), { code: 'inspect-required' });
    await cli(['inspect', a]);
    assert.deepEqual(await cli(['read', a, '#state']), { text: 'Operator observed' });
    await cli(['click', a, '#next']);
    assert(await waitFor(first.next));
    assert(await waitFor(async () => {
      try {
        await cli(['read', a, '#state']);
        return false;
      } catch (error) {
        return error.code === 'inspect-required';
      }
    }));
    await cli(['inspect', a]);
    assert.deepEqual(await cli(['read', a, '#new-state']), { text: 'Next' });
    assert.deepEqual(await cli(['release', a]), { released: true });
    browserA = null;
    await assert.rejects(fs.lstat(roots[0]), { code: 'ENOENT' });
    await assert.rejects(cli(['status', a]), { code: 'lease-unavailable' });
    assert.deepEqual(await cli(['read', b, '#state']), { text: 'Ready' });
  } finally {
    let error;
    // Retain the independent runtime if release of its processes cannot be verified.
    try {
      await stop(viewer);
      if (independent) await independent.close();
      if (viewerRoot) await fs.rm(viewerRoot, { recursive: true });
    } catch (fault) {
      error = fault;
    }
    const cleanup = [];
    if (browserA) cleanup.push(() => cli(['release', a]));
    if (browserB) cleanup.push(() => cli(['release', b]));
    if (first) cleanup.push(() => first.close());
    if (second) cleanup.push(() => second.close());
    for (const finish of cleanup) {
      try {
        await finish();
      } catch (fault) {
        error ||= fault;
      }
    }
    if (error) throw error;
  }
  await assert.rejects(fs.lstat(roots[1]), { code: 'ENOENT' });
  return {
    proof: 'passed', fixture: 'loopback', viewer: 'independent-tigervnc',
    phases: ['ready','applied','operator-observed'], concurrent_lease_isolation: true,
    origin_document_and_element_scope: true, operator_return: true, released: true,
  };
}

module.exports = { proof };
