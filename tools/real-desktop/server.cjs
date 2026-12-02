'use strict';

const fs = require('node:fs/promises');
const net = require('node:net');
const path = require('node:path');
const { openDesktop, privateDirectory, failure } = require('./desktop.cjs');
const { MAX_INPUT, leasePath, line } = require('./protocol.cjs');

const commands = new Set(['status','open','inspect','read','click','input','attach','return','release']);

function cleanCode(error) {
  const code = error?.code;
  return typeof code === 'string' && /^[a-z-]{1,50}$/u.test(code) ? code : 'operation-failed';
}

function reply(socket, message) {
  if (!socket.destroyed) socket.end(JSON.stringify(message) + '\n');
}

function validate(msg) {
  if (!msg || typeof msg !== 'object' || !commands.has(msg.command)) throw failure('invalid-command');
  const { command, arg, value } = msg;
  if ((['read','click','input'].includes(command) || (command === 'inspect' && arg !== undefined)) &&
      (typeof arg !== 'string' || !arg.trim() || arg.length > 512)) throw failure('invalid-selector');
  if (command === 'open' && (typeof arg !== 'string' || arg.length > 4096)) throw failure('invalid-url');
  if (command === 'input' && (typeof value !== 'string' || value.includes('\0') || Buffer.byteLength(value) > MAX_INPUT)) {
    throw failure('invalid-input');
  }
}

async function main(root) {
  await privateDirectory(root);
  if (await leasePath(path.basename(root)) !== root) throw failure('unsafe-lease-root');
  let origin;
  const endpoint = path.join(root, 'control.sock');
  const clients = new Set();
  let desktop, app, server, releaseSocket;
  let mode = 'automation';
  let busy = false;
  let stopping = false;
  let finish;
  const done = new Promise(resolve => { finish = resolve; });
  function shutdown() {
    stopping = true;
    finish();
  }
  for (const sig of ['SIGINT','SIGTERM','SIGHUP']) process.on(sig, shutdown);
  try {
    const info = await fs.lstat(path.join(root, 'start.json'));
    if (!info.isFile() || info.uid !== process.getuid() || (info.mode & 0o777) !== 0o600 ||
        info.size > 8192) throw failure('unsafe-start-record');
    const options = JSON.parse(await fs.readFile(path.join(root, 'start.json'), 'utf8'));
    const { browser, httpUrl } = require('./browser.cjs');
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
    if (process.connected) process.send({ ready: true });
    await done;
  } finally {
    if (server) server.close();
    for (const socket of clients) {
      if (socket !== releaseSocket) socket.destroy();
    }
    try {
      try {
        if (app) await app.close();
      } finally {
        if (desktop) await desktop.close();
      }
      await privateDirectory(root);
      await fs.rm(root, { recursive: true });
      if (releaseSocket) reply(releaseSocket, { ok: true, result: { released: true } });
    } catch {
      if (releaseSocket) reply(releaseSocket, { ok: false, error: 'cleanup-unverified' });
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
          if (mode !== 'automation') throw failure('operator-in-control');
          if (desktop.viewers() !== 0) throw failure('viewer-still-connected');
          mode = 'operator';
          app.invalidate();
          desktop.setInput(true);
          result = { viewer_socket: desktop.socket, mode };
        } else if (command === 'return') {
          if (mode !== 'operator') throw failure('operator-not-in-control');
          if (desktop.viewers() !== 0) throw failure('operator-viewer-still-connected');
          desktop.setInput(false);
          mode = 'automation';
          app.invalidate();
          result = { mode };
        } else if (command === 'release') {
          if (mode === 'operator' && desktop.viewers() !== 0) {
            throw failure('operator-viewer-still-connected');
          }
          releaseSocket = socket;
          shutdown();
          return;
        } else {
          if (mode !== 'automation') throw failure('operator-in-control');
          let timer;
          const deadline = new Promise((_, reject) => {
            timer = setTimeout(() => {
              shutdown();
              reject(failure('operation-timeout'));
            }, 11000);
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
    }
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
