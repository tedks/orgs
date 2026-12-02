'use strict';

const fs = require('node:fs/promises');
const path = require('node:path');
const { randomBytes, randomInt } = require('node:crypto');
const { spawn, spawnSync } = require('node:child_process');
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));

function failure(code) {
  return Object.assign(new Error(code), { code });
}

function command(binary, args, options = {}) {
  const result = spawnSync(binary, args, {
    timeout: 5000, encoding: 'utf8', stdio: ['pipe', 'pipe', 'ignore'],
    ...options,
  });
  if (result.status !== 0) throw failure('desktop-command-failed');
  return result.stdout;
}

function start(binary, args, env) {
  const child = spawn(binary, args, { env, stdio: 'ignore' });
  child.on('error', () => {});
  return child;
}

async function waitFor(check, duration = 5000) {
  const until = Date.now() + duration;
  for (;;) {
    if (await check()) return true;
    if (Date.now() >= until) return false;
    await sleep(50);
  }
}

async function stop(child) {
  if (!child || !child.pid || child.exitCode !== null || child.signalCode !== null) return;
  child.kill('SIGTERM');
  if (!await waitFor(() => child.exitCode !== null || child.signalCode !== null, 3000)) {
    child.kill('SIGKILL');
    if (!await waitFor(() => child.exitCode !== null || child.signalCode !== null, 3000)) {
      throw failure('desktop-child-still-running');
    }
  }
}

async function privateDirectory(directory) {
  const info = await fs.lstat(directory);
  if (!info.isDirectory() || info.uid !== process.getuid() || (info.mode & 0o777) !== 0o700 ||
      await fs.realpath(directory) !== directory) throw failure('unsafe-runtime-directory');
}

async function openDesktop(root) {
  await privateDirectory(root);
  const number = randomInt(1000, 10000);
  const display = ':' + number;
  const socket = path.join(root, 'view.sock');
  const authority = path.join(root, 'Xauthority');
  const xSocket = '/tmp/.X11-unix/X' + number;
  const xLock = '/tmp/.X' + number + '-lock';
  const io = kind => fs.lstat(kind).catch(error => {
    if (error.code !== 'ENOENT') throw error;
    return null;
  });
  if (await io(xSocket) || await io(xLock)) throw failure('display-already-reserved');
  await fs.writeFile(authority, '', { mode: 0o600, flag: 'wx' });
  command('xauth', ['-q', '-f', authority, 'source', '-'], {
    input: 'add ' + display + ' MIT-MAGIC-COOKIE-1 ' + randomBytes(16).toString('hex') + '\n',
  });
  const home = path.join(root, 'home');
  const runtime = path.join(root, 'runtime');
  await fs.mkdir(home, { mode: 0o700 });
  await fs.mkdir(runtime, { mode: 0o700 });
  const env = {
    DISPLAY: display, XAUTHORITY: authority, HOME: home, XDG_RUNTIME_DIR: runtime,
    PATH: process.env.PATH || '/usr/bin:/bin',
  };
  await fs.writeFile(path.join(root, 'display'), display + '\n', { mode: 0o600, flag: 'wx' });
  const server = start('Xvnc', [
    display, '-geometry', '1024x768', '-depth', '24', '-auth', authority,
    '-nolisten', 'tcp', '-rfbport', '-1', '-rfbunixpath', socket, '-rfbunixmode', '384',
    '-SecurityTypes', 'None', '-AlwaysShared=1',
    '-AllowOverride', 'AcceptKeyEvents,AcceptPointerEvents', '-AcceptKeyEvents=0',
    '-AcceptPointerEvents=0', '-AcceptCutText=0', '-SendCutText=0',
    '-SetPrimary=0', '-SendPrimary=0', '-AcceptSetDesktopSize=0',
  ], env);
  let wm;
  async function close() {
    try {
      await stop(wm);
    } finally {
      await stop(server);
    }
    // Startup starts with these paths absent. Any remaining path makes cleanup
    // uncertain, even if listeners never reached the ownership check.
    if (await io(xSocket) || await io(xLock) || await io(socket)) {
      throw failure('desktop-socket-still-present');
    }
  }
  try {
    if (!await waitFor(async () => {
      const info = await io(socket);
      if (!server.pid || !info?.isSocket() || (info.mode & 0o777) !== 0o600 ||
          info.uid !== process.getuid()) return false;
      const listeners = command('ss', ['-H','-xlnp','src',socket]);
      const owner = 'pid=' + server.pid + ',';
      const xListeners = command('ss', ['-H','-xlnp','src',xSocket]);
      return listeners.includes(owner) && xListeners.includes(owner);
    })) throw failure('private-display-unavailable');
    if (command('ss', ['-H', '-ltnp']).includes('pid=' + server.pid + ',')) {
      throw failure('unexpected-display-listener');
    }
    const config = path.join(root, 'i3.conf');
    await fs.writeFile(config, 'font pango:monospace 10\n', { mode: 0o600, flag: 'wx' });
    wm = start('i3', ['-c', config], env);
    if (!await waitFor(() => command('xprop', ['-root', '_NET_SUPPORTING_WM_CHECK'], { env })
      .includes('window id #'))) throw failure('window-manager-unavailable');
    return {
      env, socket, close,
      viewers() {
        return command('ss', ['-H', '-xapn', 'src', socket])
          .split('\n').filter(line => /^\S+\s+ESTAB\s/u.test(line)).length;
      },
      setInput(enabled) {
        let problem;
        for (const key of ['AcceptKeyEvents', 'AcceptPointerEvents']) {
          try {
            command('vncconfig', ['-set', key + '=' + Number(enabled)], { env });
            const state = command('vncconfig', ['-get', key], { env }).trim().toLowerCase();
            if (!(enabled ? ['1', 'true', 'on'] : ['0', 'false', 'off']).includes(state)) {
              throw failure('viewer-input-state-unverified');
            }
          } catch (error) {
            if (enabled) throw error;
            problem ||= error;
          }
        }
        if (problem) throw problem;
      },
    };
  } catch (error) {
    try {
      await close();
    } catch {
      throw failure('desktop-cleanup-unverified');
    }
    throw error;
  }
}

module.exports = { command, failure, openDesktop, privateDirectory, sleep, start, stop, waitFor };
