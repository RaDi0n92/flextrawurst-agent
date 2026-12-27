'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { EventEmitter } = require('node:events');
const { stopChildProcess } = require('./mcp1_runtime_lifecycle.js');

function fakeChild({ exitOnSignal = null, exitCode = 0 } = {}) {
  const child = new EventEmitter();
  child.exitCode = null;
  child.signalCode = null;
  child.kills = [];
  child.kill = (signal) => {
    child.kills.push(signal);
    if (signal === exitOnSignal) {
      child.exitCode = exitCode;
      child.signalCode = signal;
      child.emit('exit', exitCode, signal);
    }
    return true;
  };
  return child;
}

test('forced child termination does not lose a synchronous exit event', async () => {
  const child = fakeChild({ exitOnSignal: 'SIGKILL', exitCode: 137 });
  const stop = stopChildProcess(child, { graceTimeoutMs: 10, killTimeoutMs: 100 });
  const result = await Promise.race([
    stop,
    new Promise((_, reject) => setTimeout(() => reject(new Error('stopChildProcess hung after SIGKILL')), 500)),
  ]);

  assert.deepEqual(child.kills, ['SIGTERM', 'SIGKILL']);
  assert.equal(result.signalCode, 'SIGKILL');
  assert.equal(result.exitCode, 137);
});

test('already-exited child is returned without sending signals', async () => {
  const child = fakeChild();
  child.exitCode = 0;
  const result = await stopChildProcess(child, { graceTimeoutMs: 10, killTimeoutMs: 10 });

  assert.deepEqual(child.kills, []);
  assert.equal(result.alreadyExited, true);
  assert.equal(result.exitCode, 0);
});
