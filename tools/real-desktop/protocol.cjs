'use strict';

const fs = require('node:fs/promises');
const net = require('node:net');
const path = require('node:path');
const { failure, privateDirectory } = require('./desktop.cjs');

const MAX_INPUT = 16384;
const MAX_MESSAGE = 1024 * 1024;

const commands = new Set(['status','open','inspect','read','click','input','attach','return','release']);

function httpUrl(value) {
  let url;
  try {
    url = new URL(value);
  } catch {
    throw failure('invalid-url');
  }
  if (!['https:', 'http:'].includes(url.protocol) || url.username || url.password) {
    throw failure('invalid-url');
  }
  return url;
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

async function parentDirectory(runtime) {
  if (!runtime || !path.isAbsolute(runtime)) throw failure('runtime-directory-required');
  await privateDirectory(runtime);
  const root = path.join(runtime, 'real-desktop');
  try {
    await fs.mkdir(root, { mode: 0o700 });
  } catch (error) {
    if (error.code !== 'EEXIST') throw error;
  }
  await privateDirectory(root);
  return root;
}

async function leasePath(name, runtime = process.env.XDG_RUNTIME_DIR) {
  if (typeof name !== 'string' || !/^[a-zA-Z0-9][a-zA-Z0-9_-]{0,31}$/u.test(name)) {
    throw failure('invalid-lease-name');
  }
  const root = path.join(await parentDirectory(runtime), name);
  if (Buffer.byteLength(path.join(root, 'control.sock')) > 100) throw failure('socket-path-too-long');
  return root;
}

function line(socket, limit = MAX_MESSAGE) {
  return new Promise((resolve, reject) => {
    let buffered = Buffer.alloc(0);
    function clean() {
      socket.off('data', chunk);
      socket.off('close', ended);
    }
    function ended() {
      clean();
      reject(failure('connection-closed'));
    }
    function chunk(data) {
      if (buffered.length + data.length > limit) {
        clean();
        reject(failure('message-too-large'));
        return;
      }
      buffered = Buffer.concat([buffered, data]);
      const eol = buffered.indexOf(10);
      if (eol < 0) return;
      clean();
      if (eol !== buffered.length - 1) {
        reject(failure('invalid-message'));
        return;
      }
      try {
        resolve(JSON.parse(buffered.subarray(0, eol).toString('utf8')));
      } catch {
        reject(failure('invalid-message'));
      }
    }
    socket.on('close', ended);
    socket.on('data', chunk);
  });
}

async function request(root, payload, timeout = 32000) {
  const file = path.join(root, 'control.sock');
  let info;
  try {
    await privateDirectory(root);
    info = await fs.lstat(file);
  } catch (error) {
    if (error.code === 'ENOENT') throw failure('lease-unavailable');
    throw error;
  }
  if (!info.isSocket() || info.uid !== process.getuid() || (info.mode & 0o777) !== 0o600) {
    throw failure('unsafe-control-socket');
  }
  const socket = net.createConnection(file);
  socket.on('error', () => {});
  socket.setTimeout(timeout, () => socket.destroy());
  try {
    const receive = line(socket);
    socket.write(JSON.stringify(payload) + '\n');
    const response = await receive;
    if (!response || response.ok !== true) {
      const code = response?.error;
      throw failure(typeof code === 'string' && /^[a-z-]{1,50}$/u.test(code) ? code : 'invalid-receipt');
    }
    return response.result;
  } finally {
    socket.destroy();
  }
}

module.exports = { MAX_INPUT, httpUrl, leasePath, line, request, validate };
