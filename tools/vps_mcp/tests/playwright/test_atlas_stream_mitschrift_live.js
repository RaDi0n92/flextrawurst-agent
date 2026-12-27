'use strict';

const fs = require('fs');
const path = require('path');
const crypto = require('crypto');
const { chromium } = require('/root/werkraum/WorldWORDS-ANTIBIBEL-Website/node_modules/playwright');

const BASE_URL = process.env.VPS_MCP_BASE_URL || 'http://127.0.0.1:8091';
const API_KEY = process.env.VPS_MCP_KEY || '';
const PHASE = process.argv[2] || 'core';
const RUN_ID = process.env.PLAYWRIGHT_RUN_ID || `pw-${Date.now()}`;
const OUTPUT_ROOT = process.env.PLAYWRIGHT_OUTPUT_ROOT || '/root/werkraum_gesamtatlas_eingang/AI_UEBERGABEN/STROM_MITSCHRIFTEN/EVIDENZ/PLAYWRIGHT';
const RESULT_DIR = path.join(OUTPUT_ROOT, RUN_ID);
const ISOLATED_TEST = process.env.MCP1_ISOLATED_TEST === '1';
const ISOLATED_ROOT = process.env.MCP1_ISOLATED_ROOT ? path.resolve(process.env.MCP1_ISOLATED_ROOT) : '';
const SCRATCH_ROOT = path.resolve(process.env.MCP1_SCRATCH_ROOT || '/config/.hermes/cache/scratch');
const STREAMS = ['claude', 'claudeweb', 'chatgpt', 'codex', 'gemini', 'kimi', 'glm'];
const START_PATH = process.env.PLAYWRIGHT_START_PATH || '/root/werkraum_gesamtatlas_eingang/AI_UEBERGABEN/STROM_MITSCHRIFTEN/START_HIER.md';
const STREAM_LOG_ROOT = process.env.PLAYWRIGHT_STREAM_LOG_ROOT || '/root/werkraum_gesamtatlas_eingang/AI_UEBERGABEN/STROM_MITSCHRIFTEN';

function sha256(text) {
  return crypto.createHash('sha256').update(text).digest('hex');
}

function assert(condition, message, details = undefined) {
  if (!condition) {
    const error = new Error(message);
    error.details = details;
    throw error;
  }
}

if (!ISOLATED_TEST && process.env.MCP1_ALLOW_LIVE_WRITES !== '1') {
  throw new Error('Fail-closed: set MCP1_ISOLATED_TEST=1 for scratch-only testing, or explicitly authorize live writes.');
}
if (ISOLATED_TEST) {
  assert(ISOLATED_ROOT && ISOLATED_ROOT.startsWith(`${SCRATCH_ROOT}${path.sep}`), 'MCP1_ISOLATED_ROOT must be a child of scratch', ISOLATED_ROOT);
  assert(/^[A-Za-z0-9._-]{1,64}$/.test(RUN_ID), 'PLAYWRIGHT_RUN_ID contains unsafe path characters', RUN_ID);
  const isInside = (value) => {
    const resolved = path.resolve(value);
    return resolved === ISOLATED_ROOT || resolved.startsWith(`${ISOLATED_ROOT}${path.sep}`);
  };
  assert(ISOLATED_ROOT, 'MCP1_ISOLATED_ROOT is required in isolated mode');
  assert(new URL(BASE_URL).hostname === '127.0.0.1', 'Isolated Playwright target must be loopback', BASE_URL);
  assert(isInside(OUTPUT_ROOT), 'Playwright evidence output must stay inside the isolated root', OUTPUT_ROOT);
  assert(isInside(START_PATH), 'Playwright source fixture must stay inside the isolated root', START_PATH);
  assert(isInside(STREAM_LOG_ROOT), 'Playwright stream logs must stay inside the isolated root', STREAM_LOG_ROOT);
}
fs.mkdirSync(RESULT_DIR, { recursive: true });

async function rpc(page, method, params = {}, authenticated = false) {
  const payload = { jsonrpc: '2.0', id: `${RUN_ID}-${Date.now()}-${Math.random()}`, method, params };
  const result = await page.evaluate(async ({ baseUrl, apiKey, payload, authenticated }) => {
    const headers = { 'Content-Type': 'application/json' };
    if (authenticated) headers.Authorization = `Bearer ${apiKey}`;
    const response = await fetch(`${baseUrl}/mcp`, {
      method: 'POST',
      headers,
      body: JSON.stringify(payload),
      signal: AbortSignal.timeout(30000),
    });
    const text = await response.text();
    return { status: response.status, text, headers: Object.fromEntries(response.headers.entries()) };
  }, { baseUrl: BASE_URL, apiKey: API_KEY, payload, authenticated });
  assert(result.status === 200, `JSON-RPC HTTP ${result.status}`, result);
  const parsed = JSON.parse(result.text);
  assert(!parsed.error, `JSON-RPC-Fehler bei ${method}`, parsed.error);
  return parsed.result;
}

async function callTool(page, name, args = {}) {
  const result = await rpc(page, 'tools/call', { name, arguments: args }, true);
  assert(Array.isArray(result.content) && result.content.length > 0, `Leere Toolantwort: ${name}`, result);
  const text = result.content[0].text;
  return JSON.parse(text);
}

async function renderEvidence(page, title, evidence) {
  await page.evaluate(({ title, evidence }) => {
    document.title = title;
    document.body.innerHTML = '';
    document.body.style.cssText = 'margin:0;background:#0d1117;color:#e6edf3;font:16px/1.5 ui-monospace,Consolas,monospace;padding:28px;';
    const h = document.createElement('h1');
    h.textContent = title;
    h.style.marginTop = '0';
    const pre = document.createElement('pre');
    pre.id = 'evidence';
    pre.textContent = JSON.stringify(evidence, null, 2);
    pre.style.cssText = 'white-space:pre-wrap;overflow-wrap:anywhere;background:#161b22;border:1px solid #30363d;border-radius:10px;padding:20px;';
    document.body.append(h, pre);
  }, { title, evidence });
}

async function saveCase(page, name, evidence) {
  const jsonPath = path.join(RESULT_DIR, `${name}.json`);
  const screenshotPath = path.join(RESULT_DIR, `${name}.png`);
  fs.writeFileSync(jsonPath, `${JSON.stringify(evidence, null, 2)}\n`, 'utf8');
  await renderEvidence(page, name, evidence);
  await page.screenshot({ path: screenshotPath, fullPage: true });
  return { jsonPath, screenshotPath, jsonSha256: sha256(fs.readFileSync(jsonPath)) };
}

async function runCase(browser, name, fn) {
  const context = await browser.newContext({ viewport: { width: 1440, height: 1000 } });
  const page = await context.newPage();
  const started = new Date().toISOString();
  try {
    const response = await page.goto(`${BASE_URL}/openapi.json`, { waitUntil: 'domcontentloaded', timeout: 30000 });
    assert(response && response.status() === 200, 'OpenAPI-Ursprungsseite nicht erreichbar', response && response.status());
    const evidence = await fn(page);
    const finalEvidence = { name, ok: true, phase: PHASE, runId: RUN_ID, startedUtc: started, finishedUtc: new Date().toISOString(), ...evidence };
    const files = await saveCase(page, name, finalEvidence);
    await context.close();
    return { ...finalEvidence, files };
  } catch (error) {
    const evidence = {
      name,
      ok: false,
      phase: PHASE,
      runId: RUN_ID,
      startedUtc: started,
      finishedUtc: new Date().toISOString(),
      error: error.message,
      details: error.details || null,
      stack: error.stack,
    };
    const files = await saveCase(page, name, evidence).catch(() => ({}));
    await context.close();
    return { ...evidence, files };
  }
}

async function discoveryCase(page) {
  const initialize = await rpc(page, 'initialize', { protocolVersion: '2024-11-05', clientInfo: { name: 'gesamtatlas-playwright', version: '1.0' }, capabilities: {} }, false);
  const listed = await rpc(page, 'tools/list', {}, false);
  const names = listed.tools.map((tool) => tool.name);
  const required = ['atlas_stream_connect', 'atlas_stream_write', 'atlas_stream_search', 'atlas_stream_status'];
  const positions = Object.fromEntries(required.map((name) => [name, names.indexOf(name)]));
  for (const name of required) assert(positions[name] >= 0, `Werkzeug fehlt: ${name}`);
  assert(required.every((name) => positions[name] < 10), 'Stromwerkzeuge liegen nicht im sichtbaren Werkzeugfenster', positions);
  const scriptTool = listed.tools.find((tool) => tool.name === 'harness_run_skill_script');
  assert(Boolean(scriptTool), 'harness.run_skill_script fehlt');
  const publicScriptIds = scriptTool.inputSchema.properties.script_id.enum;
  assert(JSON.stringify(publicScriptIds) === JSON.stringify(['trace_register_start', 'trace_register_stop']), 'Öffentliche Skill-Script-IDs stimmen nicht', publicScriptIds);
  assert(!String(initialize.instructions || '').includes('trace_register_start'), 'Trace-Register wird automatisch in Initialize-Instruktionen injiziert');
  const connectSchema = listed.tools.find((tool) => tool.name === 'atlas_stream_connect').inputSchema;
  const writeSchema = listed.tools.find((tool) => tool.name === 'atlas_stream_write').inputSchema;
  assert(connectSchema.properties.session_id, 'Stream-Verbindungsschema bietet keine Session-ID an', connectSchema);
  assert(writeSchema.properties.session_id, 'Stream-Schreibschema bietet keine Session-ID an', writeSchema);
  assert(!connectSchema.required.includes('session_id') && !writeSchema.required.includes('session_id'), 'Session-ID wurde als Breaking Change erzwungen', { connectSchema, writeSchema });
  return {
    serverInfo: initialize.serverInfo,
    toolCount: names.length,
    requiredToolPositions: positions,
    publicSkillScriptIds: publicScriptIds,
    noAutomaticTraceInstructions: true,
    schemas: Object.fromEntries(required.map((name) => [name, listed.tools.find((tool) => tool.name === name).inputSchema])),
  };
}

async function streamCase(page, streamId, index) {
  const marker = `PW_${RUN_ID}_${streamId.toUpperCase()}_${index}`;
  const sessionId = `${RUN_ID}-${streamId}-${index}`;
  const pathInventory = await callTool(page, 'harness_path_scan', {
    session_id: sessionId,
    max_directories: 1000,
  });
  assert(pathInventory.ok === true, `${streamId}: isoliertes synthetisches Pfadinventar fehlgeschlagen`, pathInventory);
  const connection = await callTool(page, 'atlas_stream_connect', {
    session_id: sessionId,
    stream_id: streamId,
    client_label: `Playwright synthetic ${streamId}`,
    source_surface: 'isolated Chromium JSON-RPC',
  });
  assert(connection.ok === true && connection.connected === true, `${streamId}: explizite Stream-Verbindung fehlgeschlagen`, connection);
  assert(connection.connection.stream_id === streamId, `${streamId}: falsche Stromherkunft`, connection.connection);

  const written = await callTool(page, 'atlas_stream_write', {
    session_id: sessionId,
    content: `${marker} — vollständiger Playwright-Mitschreibbeweis für ${streamId}`,
    kind: 'playwright_live_acceptance',
    role: 'assistant',
    title: `Playwright ${streamId}`,
    source_refs: [`playwright-run:${RUN_ID}`],
    idempotency_key: `${RUN_ID}-${streamId}-write`,
  });
  assert(written.ok === true && written.write_verified === true && written.written === true, `${streamId}: Schreiben/Rücklesen fehlgeschlagen`, written);

  const duplicate = await callTool(page, 'atlas_stream_write', {
    session_id: sessionId,
    content: `${marker} — vollständiger Playwright-Mitschreibbeweis für ${streamId}`,
    kind: 'playwright_live_acceptance',
    role: 'assistant',
    title: `Playwright ${streamId}`,
    idempotency_key: `${RUN_ID}-${streamId}-write`,
  });
  assert(duplicate.ok === true && duplicate.duplicate === true && duplicate.written === false, `${streamId}: Idempotenzschutz versagte`, duplicate);

  const search = await callTool(page, 'atlas_stream_search', { session_id: sessionId, query: marker, stream_id: streamId, limit: 20 });
  assert(search.ok === true && search.count === 1, `${streamId}: Sofortsuche fand Mitschrift nicht genau einmal`, search);
  assert(search.results[0].session_id === sessionId, `${streamId}: Suchtreffer gehört falscher Session`, search.results[0]);

  const status = await callTool(page, 'atlas_stream_status', { session_id: sessionId, stream_id: streamId });
  assert(status.ok === true, `${streamId}: Status fehlgeschlagen`, status);
  assert(status.current_session_connection && status.current_session_connection.stream_id === streamId, `${streamId}: Statusbindung falsch`, status.current_session_connection);
  assert(status.streams[streamId].event_count >= 1, `${streamId}: Status zählt Mitschrift nicht`, status.streams[streamId]);

  const read = await callTool(page, 'vps_read_file', { session_id: sessionId, path: START_PATH, start_line: 1, end_line: 7 });
  assert(read.ok === true, `${streamId}: normale MCP-Leseaktion fehlgeschlagen`, read);
  assert(String(read.data || '').includes('SYNTHETIC_RUNTIME_MARKER_MCP1_20261123'), `${streamId}: synthetische Quelldatei nicht gelesen`, read);
  const statusAfterRead = await callTool(page, 'atlas_stream_status', { session_id: sessionId, stream_id: streamId });
  assert(statusAfterRead.streams[streamId].event_count === status.streams[streamId].event_count,
    `${streamId}: ein normaler Read hat unerwartet eine Conversation-/Toolspur angehängt`, statusAfterRead.streams[streamId]);

  const otherStream = STREAMS[(STREAMS.indexOf(streamId) + 1) % STREAMS.length];
  const relabel = await callTool(page, 'atlas_stream_connect', { session_id: sessionId, stream_id: otherStream });
  assert(relabel.ok === false, `${streamId}: stilles Umetikettieren wurde nicht blockiert`, relabel);

  return {
    streamId,
    sessionId,
    marker,
    connectionEventId: connection.connection.event_id,
    writeEventId: written.record.event_id,
    contentSha256: written.record.content_sha256,
    eventHash: written.record.event_hash,
    writeLine: written.line,
    duplicateBlocked: true,
    immediateSearchCount: search.count,
    statusEventCountAfterWrite: status.streams[streamId].event_count,
    syntheticReadConfirmed: true,
    noAutomaticToolOrConversationCapture: true,
    relabelBlockedAgainst: otherStream,
  };
}

async function securityCase(page) {
  const denied = await rpc(page, 'tools/call', {
    name: 'atlas_stream_status',
    arguments: { session_id: `unauth-${RUN_ID}` },
  }, false);
  assert(denied.isError === true, 'Unauthed tools/call was not rejected', denied);
  assert(Boolean(denied._meta && denied._meta['mcp/www_authenticate']), 'OAuth challenge metadata missing', denied);
  return {
    unauthenticatedDiscoveryAvailable: true,
    unauthenticatedToolCallRejected: true,
    oauthChallengeAttached: true,
    apiKeyNotIncludedInEvidence: true,
  };
}

async function refreshCase(page) {
  const existingSession = process.env.PLAYWRIGHT_EXISTING_SESSION;
  assert(existingSession, 'PLAYWRIGHT_EXISTING_SESSION fehlt');
  const reason = `synthetic Playwright Atlas refresh ${RUN_ID}`;
  const refreshed = await callTool(page, 'atlas_refresh', {
    mode: 'full',
    reason,
    session_id: existingSession,
    max_paths: 1000,
    max_text_documents: 100,
  });
  assert(refreshed.ok === true, 'Isolated Atlas-Vollrefresh fehlgeschlagen', refreshed);
  return {
    reason,
    refresh: refreshed.data || refreshed,
    sessionId: existingSession,
    dataRoot: STREAM_LOG_ROOT,
  };
}

async function postRefreshCase(page, streamId, index) {
  const existingSession = process.env.PLAYWRIGHT_EXISTING_SESSION;
  const marker = `PW_${RUN_ID}_${streamId.toUpperCase()}_${index}`;
  assert(existingSession, 'PLAYWRIGHT_EXISTING_SESSION fehlt');
  const found = await callTool(page, 'atlas_find', { query: marker, limit: 40 });
  assert(found.ok === true, `${streamId}: globale Atlas-Suche fehlgeschlagen`, found);
  assert(found.content_match_count >= 1, `${streamId}: globale Atlas-Suche fand Marker nicht`, found);
  const canonicalPath = path.join(STREAM_LOG_ROOT, streamId, 'MITSCHRIFTEN.jsonl');
  const direct = found.content_matches.find((row) => row.path === canonicalPath);
  assert(Boolean(direct), `${streamId}: kanonische Mitschrift fehlt im globalen Suchergebnis`, found.content_matches);
  const status = await callTool(page, 'atlas_stream_status', { session_id: existingSession, stream_id: streamId });
  assert(status.ok === true, `${streamId}: Stromstatus nach Vollrefresh fehlgeschlagen`, status);
  assert(status.streams[streamId].event_count >= 1, `${streamId}: explizite Mitschrift fehlt nach Vollrefresh`, status.streams[streamId]);
  return {
    streamId,
    marker,
    contentMatchCount: found.content_match_count,
    canonicalPath,
    canonicalDirectHit: direct,
    streamEventCount: status.streams[streamId].event_count,
    connectedSessionCount: status.active_session_connection_count,
  };
}

async function restartCase(page) {
  const existingSession = process.env.PLAYWRIGHT_EXISTING_SESSION;
  assert(existingSession, 'PLAYWRIGHT_EXISTING_SESSION fehlt');
  const initialize = await rpc(page, 'initialize', { protocolVersion: '2024-11-05', clientInfo: { name: 'gesamtatlas-playwright-restart', version: '1.0' }, capabilities: {} }, false);
  const listed = await rpc(page, 'tools/list', {}, false);
  const names = listed.tools.map((tool) => tool.name);
  for (const name of ['atlas_stream_connect', 'atlas_stream_write', 'atlas_stream_search', 'atlas_stream_status']) {
    assert(names.includes(name), `Nach Neustart fehlt ${name}`);
  }
  const status = await callTool(page, 'atlas_stream_status', { session_id: existingSession });
  assert(status.ok === true, 'Stromstatus nach Dienstneustart fehlgeschlagen', status);
  assert(status.current_session_connection && status.current_session_connection.stream_id === 'chatgpt', 'Gebundene ChatGPT-Session überlebte den Dienstneustart nicht', status.current_session_connection);
  return {
    serverInfo: initialize.serverInfo,
    toolCount: names.length,
    requiredToolsPresent: true,
    persistentEventCount: status.event_count,
    persistentConnections: status.connection_count,
  };
}

(async () => {
  assert(API_KEY, 'VPS_MCP_KEY fehlt');
  const launchOptions = { headless: true };
  if (process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE) {
    const executablePath = path.resolve(process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE);
    assert(fs.existsSync(executablePath), 'PLAYWRIGHT_CHROMIUM_EXECUTABLE does not exist', executablePath);
    launchOptions.executablePath = executablePath;
  }
  const browser = await chromium.launch(launchOptions);
  const results = [];
  try {
    if (PHASE === 'core') {
      results.push(await runCase(browser, '00_discovery', discoveryCase));
      results.push(await runCase(browser, '00_security', securityCase));
      for (let index = 0; index < STREAMS.length; index += 1) {
        const streamId = STREAMS[index];
        results.push(await runCase(browser, `${String(index + 1).padStart(2, '0')}_${streamId}`, (page) => streamCase(page, streamId, index + 1)));
      }
    } else if (PHASE === 'restart') {
      results.push(await runCase(browser, '20_restart_survival', restartCase));
    } else if (PHASE === 'post-refresh') {
      results.push(await runCase(browser, '29_isolated_full_refresh', refreshCase));
      for (let index = 0; index < STREAMS.length; index += 1) {
        const streamId = STREAMS[index];
        results.push(await runCase(browser, `${String(index + 30).padStart(2, '0')}_${streamId}_global_atlas_search`, (page) => postRefreshCase(page, streamId, index + 1)));
      }
    } else {
      throw new Error(`Unbekannte Phase: ${PHASE}`);
    }
  } finally {
    await browser.close();
  }

  const summary = {
    schemaVersion: '1.0',
    runId: RUN_ID,
    phase: PHASE,
    generatedUtc: new Date().toISOString(),
    ok: results.every((result) => result.ok),
    caseCount: results.length,
    passed: results.filter((result) => result.ok).length,
    failed: results.filter((result) => !result.ok).length,
    results,
  };
  const summaryPath = path.join(RESULT_DIR, `SUMMARY_${PHASE}.json`);
  fs.writeFileSync(summaryPath, `${JSON.stringify(summary, null, 2)}\n`, 'utf8');
  console.log(JSON.stringify({ ...summary, results: results.map(({ name, ok, streamId, marker, error, files }) => ({ name, ok, streamId, marker, error, files })) }, null, 2));
  if (!summary.ok) process.exit(1);
})().catch((error) => {
  console.error(error.stack || error);
  process.exit(1);
});
