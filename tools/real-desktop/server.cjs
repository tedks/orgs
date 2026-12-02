'use strict';

const fs = require('node:fs/promises');
const net = require('node:net');
const path = require('node:path');
const { openDesktop, privateDirectory, failure } = require('./desktop.cjs');
const { httpUrl, leasePath, line, validate } = require('./protocol.cjs');

function cleanCode(error) {
  const code = error?.code;
  return typeof code === 'string' && /^[a-z-]{1,50}$/u.test(code) ? code : 'operation-failed';
}

function reply(socket, message) {
  if (!socket.destroyed) socket.end(JSON.stringify(message) + '\n');
}

async function main(root) {
  if (!process.send) throw failure('private-startup-required');
  await privateDirectory(root);
  if (await leasePath(path.basename(root)) !== root) throw failure('unsafe-lease-root');
  let origin;
  const endpoint = path.join(root, 'control.sock');
  const clients = new Set();
  let desktop, app, server, releaseSocket, timeoutSocket;
  let mode = 'automation';
  let busy = false;
  let stopping = false;
  let offered = false;
  let startupReady = false;
  let retainRoot = false;
  let finish;
  const done = new Promise(resolve => { finish = resolve; });
  function shutdown() {
    stopping = true;
    finish();
  }
  for (const sig of ['SIGINT','SIGTERM','SIGHUP']) process.on(sig, shutdown);
  process.on('message', message => {
    if (offered && message?.accept === true) startupReady = true;
  });
  process.once('disconnect', () => {
    if (!startupReady) shutdown();
  });
  if (!process.connected) shutdown();
  try {
    if (stopping) return;
    const info = await fs.lstat(path.join(root, 'start.json'));
    if (!info.isFile() || info.uid !== process.getuid() || (info.mode & 0o777) !== 0o600 ||
        info.size > 8192) throw failure('unsafe-start-record');
    const options = JSON.parse(await fs.readFile(path.join(root, 'start.json'), 'utf8'));
    const { browser } = require('./browser.cjs');
    origin = options.origin;
    if (httpUrl(options.url).origin !== origin || httpUrl(origin).origin !== origin) {
      throw failure('invalid-origin');
    }
    desktop = await openDesktop(root);
    if (stopping) return;
    app = await browser(root, desktop, origin, options.chrome);
    app.context.once('close', shutdown);
    if (stopping) return;
    await app.open(options.url);
    if (stopping) return;
    server = net.createServer(socket => {
      clients.add(socket);
      socket.once('close', () => clients.delete(socket));
      socket.on('error', () => {});
      socket.setTimeout(3000, () => socket.destroy());
      void dispatch(socket);
    });
    server.maxConnections = 12;
    server.on('error', shutdown);
    await new Promise((resolve, reject) => {
      server.once('error', reject);
      server.listen(endpoint, resolve);
    });
    await fs.chmod(endpoint, 0o600);
    if (stopping || !process.connected) return;
    offered = true;
    await new Promise((resolve, reject) => {
      process.send({ ready: true }, error => {
        if (error) reject(error);
        else resolve();
      });
    });
    await done;
  } catch (error) {
    retainRoot = error.code === 'desktop-cleanup-unverified';
    throw error;
  } finally {
    if (server) server.close();
    for (const socket of clients) {
      if (socket !== releaseSocket && socket !== timeoutSocket) socket.destroy();
    }
    try {
      try {
        if (app) await app.close();
      } finally {
        if (desktop) await desktop.close();
      }
      await privateDirectory(root);
      if (!retainRoot) await fs.rm(root, { recursive: true });
      if (releaseSocket) reply(releaseSocket, { ok: true, result: { released: true } });
    } catch {
      if (!releaseSocket) throw failure('cleanup-unverified');
      reply(releaseSocket, { ok: false, error: 'cleanup-unverified' });
      process.exitCode = 1;
    }
  }

  async function dispatch(socket) {
    try {
      const message = await line(socket);
      validate(message);
      if (socket.destroyed) return;
      if (stopping || busy) throw failure('lease-busy');
      socket.setTimeout(0);
      busy = true;
      try {
        const { command, arg, value } = message;
        let result;
        if (command === 'status') {
          result = { mode, origin, viewer_socket: desktop.socket, viewers: desktop.viewers() };
        } else if (command === 'attach') {
          if (mode !== 'automation') {
            throw failure(mode === 'held' ? 'viewer-input-held' : 'operator-in-control');
          }
          if (desktop.viewers() !== 0) throw failure('viewer-still-connected');
          mode = 'held';
          app.invalidate();
          try {
            desktop.setInput(true);
          } catch {
            disableViewerInput();
            throw failure('viewer-attach-failed');
          }
          mode = 'operator';
          result = { viewer_socket: desktop.socket, mode };
        } else if (command === 'return') {
          if (mode === 'automation') throw failure('operator-not-in-control');
          if (desktop.viewers() !== 0) throw failure('operator-viewer-still-connected');
          disableViewerInput();
          app.invalidate();
          result = { mode };
        } else if (command === 'release') {
          if (mode !== 'automation' && desktop.viewers() !== 0) {
            throw failure('operator-viewer-still-connected');
          }
          releaseSocket = socket;
          shutdown();
          return;
        } else {
          if (mode !== 'automation') {
            throw failure(mode === 'held' ? 'viewer-input-held' : 'operator-in-control');
          }
          let timer;
          const deadline = new Promise((_, reject) => {
            timer = setTimeout(() => reject(failure('operation-timeout')), 11000);
          });
          try {
            const operation = command === 'open' ? app.open(arg) :
              command === 'inspect' ? app.inspect(arg) : app.action(command, arg, value);
            result = await Promise.race([operation, deadline]);
          } finally {
            clearTimeout(timer);
          }
        }
        reply(socket, { ok: true, result });
      } finally {
        busy = false;
      }
    } catch (error) {
      reply(socket, { ok: false, error: cleanCode(error) });
      if (error.code === 'operation-timeout') {
        timeoutSocket = socket;
        shutdown();
      }
    }
  }

  function disableViewerInput() {
    mode = 'held';
    try {
      desktop.setInput(false);
    } catch {
      throw failure('viewer-input-held');
    }
    mode = 'automation';
  }
}

process.umask(0o077);
for (const name of ['DEBUG','DEBUG_FILE','PWDEBUG','NODE_DEBUG','NODE_DEBUG_NATIVE']) {
  delete process.env[name];
}
void main(process.argv[2]).catch(error => {
  if (process.connected) process.send({ error: cleanCode(error) });
  process.exitCode = 1;
});
