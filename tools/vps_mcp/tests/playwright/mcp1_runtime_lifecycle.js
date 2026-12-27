'use strict';

function hasExited(child) {
  return child.exitCode !== null || child.signalCode !== null;
}

function waitForExit(child, timeoutMs) {
  if (hasExited(child)) {
    return Promise.resolve({ exitCode: child.exitCode, signalCode: child.signalCode });
  }
  return new Promise((resolve, reject) => {
    let timer = null;
    let settled = false;
    const finish = (error, exitCode = child.exitCode, signalCode = child.signalCode) => {
      if (settled) return;
      settled = true;
      if (timer) clearTimeout(timer);
      child.removeListener('exit', onExit);
      if (error) reject(error);
      else resolve({ exitCode, signalCode });
    };
    const onExit = (exitCode, signalCode) => finish(null, exitCode, signalCode);

    child.once('exit', onExit);
    // Close the race where the process exits between the initial check and listener registration.
    if (hasExited(child)) {
      finish(null);
      return;
    }
    timer = setTimeout(() => finish(new Error(`child did not exit within ${timeoutMs}ms`)), timeoutMs);
  });
}

async function stopChildProcess(child, { graceTimeoutMs = 5000, killTimeoutMs = 3000 } = {}) {
  if (hasExited(child)) {
    return { alreadyExited: true, exitCode: child.exitCode, signalCode: child.signalCode };
  }

  const gracefulExit = waitForExit(child, graceTimeoutMs);
  child.kill('SIGTERM');
  try {
    return { ...(await gracefulExit), alreadyExited: false, terminatedBy: 'SIGTERM' };
  } catch (_gracefulTimeout) {
    if (hasExited(child)) {
      return { exitCode: child.exitCode, signalCode: child.signalCode, alreadyExited: false, terminatedBy: 'SIGTERM' };
    }
  }

  const forcedExit = waitForExit(child, killTimeoutMs);
  child.kill('SIGKILL');
  try {
    return { ...(await forcedExit), alreadyExited: false, terminatedBy: 'SIGKILL' };
  } catch (error) {
    throw new Error(`child survived SIGTERM and SIGKILL: ${error.message}`);
  }
}

module.exports = { stopChildProcess };
