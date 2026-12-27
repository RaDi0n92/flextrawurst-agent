'use strict';

const fs = require('fs');
const http = require('http');
const net = require('net');
const path = require('path');
const crypto = require('crypto');
const { spawn, spawnSync } = require('child_process');
const { stopChildProcess } = require('./mcp1_runtime_lifecycle.js');
const { chromium } = require('/root/werkraum/WorldWORDS-ANTIBIBEL-Website/node_modules/playwright');

const REPO_ROOT = path.resolve(__dirname, '../..');
const SCRATCH_ROOT = path.resolve(process.env.MCP1_SCRATCH_ROOT || '/config/.hermes/cache/scratch');
const PYTHON = '/config/.hermes/cache/scratch/mcp1-pytest-venv/bin/python';
const PGDATA = '/config/.hermes/cache/scratch/mcp1-postgres-data';
const PG_CTL = '/config/.hermes/cache/scratch/mcp1-postgres-extracted/usr/lib/postgresql/18/bin/pg_ctl';
const PG_PORT = 45431;
const PG_ADMIN_DSN = `postgresql://mcp1_test@127.0.0.1:${PG_PORT}/postgres`;
const APP_ROLE = 'mcp1_runtime_app';
const STREAM_SUITE = path.join(__dirname, 'test_atlas_stream_mitschrift_live.js');
const ISOLATED_SERVER = path.join(__dirname, 'mcp1_isolated_server.py');
const CHROMIUM = '/config/.cache/ms-playwright/chromium-1248/chrome-linux64/chrome';
const API_KEY = crypto.randomBytes(32).toString('hex');
const RUN_ID = `mcp1-${Date.now()}-${crypto.randomBytes(4).toString('hex')}`;
const DATABASE = `mcp1_pw_${Date.now()}_${crypto.randomBytes(5).toString('hex')}`;
const DB_URI = `postgresql://${APP_ROLE}@127.0.0.1:${PG_PORT}/${DATABASE}`;
const ISOLATED_ROOT = path.join(SCRATCH_ROOT, `mcp1-playwright-${RUN_ID}`);
const RUNTIME_ROOT = path.join(ISOLATED_ROOT, 'runtime');
const SOURCE_ROOT = path.join(ISOLATED_ROOT, 'sources');
const STREAM_ROOT = path.join(ISOLATED_ROOT, 'streams');
const TRACE_ROOT = path.join(ISOLATED_ROOT, 'trace-register');
const EVIDENCE_ROOT = path.join(ISOLATED_ROOT, 'evidence');
const FIXTURE = path.join(SOURCE_ROOT, 'START_HERE.md');
const DB_ENV = path.join(RUNTIME_ROOT, 'flextrawurst-db.env');
const REPORT_PATH = path.join(EVIDENCE_ROOT, `MCP1_PLAYWRIGHT_${RUN_ID}.json`);
const PYTHON_CACHE = path.join(SCRATCH_ROOT, 'mcp1-pycache');
let nextRpcId = 1;
let serverProc = null;
let browser = null;
const serverLogs = { stdout: '', stderr: '' };

function assert(condition, message, details = undefined) {
  if (!condition) {
    const error = new Error(message);
    error.details = details;
    throw error;
  }
}

function redact(value) {
  let text = String(value == null ? '' : value);
  for (const secret of [API_KEY, DB_URI, PG_ADMIN_DSN]) {
    if (secret) text = text.split(secret).join('[REDACTED]');
  }
  return text;
}

function hashFile(filePath) {
  return crypto.createHash('sha256').update(fs.readFileSync(filePath)).digest('hex');
}

function makeEnv(port) {
  const home = path.join(ISOLATED_ROOT, 'home');
  fs.mkdirSync(path.join(home, '.config'), { recursive: true });
  fs.mkdirSync(path.join(home, '.cache'), { recursive: true });
  return {
    PATH: `${path.dirname(process.execPath)}:/usr/local/bin:/usr/bin:/bin`,
    HOME: home,
    XDG_CONFIG_HOME: path.join(home, '.config'),
    XDG_CACHE_HOME: path.join(home, '.cache'),
    TMPDIR: SCRATCH_ROOT,
    LANG: 'C.UTF-8',
    LC_ALL: 'C.UTF-8',
    TZ: 'UTC',
    PYTHONUNBUFFERED: '1',
    PYTHONDONTWRITEBYTECODE: '1',
    PYTHONPYCACHEPREFIX: PYTHON_CACHE,
    PYTHONPATH: `${REPO_ROOT}:/root/werkraum/tools`,
    FLEXTRAWURST_DB_URI: DB_URI,
    FLEXTRAWURST_ACTION_ACTOR: 'MCP1 Playwright Synthetic',
    VPS_MCP_HOST: '127.0.0.1',
    VPS_MCP_PORT: String(port),
    VPS_MCP_PUBLIC_URL: `http://127.0.0.1:${port}`,
    VPS_MCP_KEY: API_KEY,
    MCP1_ISOLATED_ROOT: ISOLATED_ROOT,
    MCP1_SCRATCH_ROOT: SCRATCH_ROOT,
    MCP1_ISOLATED_TEST: '1',
    PLAYWRIGHT_CHROMIUM_EXECUTABLE: CHROMIUM,
    PLAYWRIGHT_BROWSERS_PATH: '/config/.cache/ms-playwright',
  };
}

function runPython(code, extraEnv = {}, timeout = 30000) {
  const env = {
    PATH: '/usr/local/bin:/usr/bin:/bin',
    HOME: path.join(ISOLATED_ROOT, 'home'),
    TMPDIR: SCRATCH_ROOT,
    PYTHONUNBUFFERED: '1',
    PYTHONDONTWRITEBYTECODE: '1',
    PYTHONPYCACHEPREFIX: PYTHON_CACHE,
    ...extraEnv,
  };
  const result = spawnSync(PYTHON, ['-c', code], {
    cwd: REPO_ROOT,
    env,
    encoding: 'utf8',
    timeout,
    maxBuffer: 16 * 1024 * 1024,
  });
  const stdout = redact(result.stdout || '');
  const stderr = redact(result.stderr || '');
  if (result.error || result.status !== 0) {
    throw new Error(`Python helper failed (status=${result.status}): ${stderr}\n${stdout}`);
  }
  return stdout.trim();
}

function pgCtlStatus() {
  const result = spawnSync('unshare', [
    '--user', '--map-user=1000', '--map-group=1000', PG_CTL,
    '-D', PGDATA, 'status',
  ], { encoding: 'utf8', timeout: 15000 });
  return { ok: result.status === 0, output: redact(`${result.stdout || ''}${result.stderr || ''}`).trim() };
}

function createIsolatedDatabase() {
  const code = String.raw`
import os
import psycopg2
from psycopg2 import sql
name = os.environ['MCP1_TEST_DATABASE']
conn = psycopg2.connect(os.environ['MCP1_ADMIN_DSN'])
conn.autocommit = True
try:
    with conn.cursor() as cur:
        cur.execute('SELECT 1 FROM pg_database WHERE datname = %s', (name,))
        if cur.fetchone():
            raise RuntimeError('refusing to reuse an existing test database')
        cur.execute(sql.SQL('CREATE DATABASE {} OWNER {}').format(
            sql.Identifier(name), sql.Identifier(os.environ['MCP1_APP_ROLE'])
        ))
        cur.execute('SELECT datname FROM pg_database WHERE datname = %s', (name,))
        assert cur.fetchone() == (name,)
    print('isolated_database_created=true')
finally:
    conn.close()
`;
  return runPython(code, {
    MCP1_ADMIN_DSN: PG_ADMIN_DSN,
    MCP1_TEST_DATABASE: DATABASE,
    MCP1_APP_ROLE: APP_ROLE,
  });
}

function makeFixture() {
  fs.mkdirSync(RUNTIME_ROOT, { recursive: true });
  fs.mkdirSync(SOURCE_ROOT, { recursive: true });
  fs.mkdirSync(STREAM_ROOT, { recursive: true });
  fs.mkdirSync(EVIDENCE_ROOT, { recursive: true });
  fs.writeFileSync(FIXTURE,
    '# Isolated MCP1 Playwright Fixture\n' +
    'This file is synthetic test input under the isolated scratch root.\n' +
    'SYNTHETIC_RUNTIME_MARKER_MCP1_20261123\n' +
    `Run: ${RUN_ID}\n`,
    { mode: 0o600 },
  );
  fs.writeFileSync(DB_ENV, `FLEXTRAWURST_DB_URI=${DB_URI}\n`, { mode: 0o600 });
  fs.chmodSync(DB_ENV, 0o600);
  assert((fs.statSync(DB_ENV).mode & 0o777) === 0o600, 'test database env file is not private');
}

async function findLoopbackPort() {
  const socket = net.createServer();
  return new Promise((resolve, reject) => {
    socket.once('error', reject);
    socket.listen(0, '127.0.0.1', () => {
      const port = socket.address().port;
      socket.close((error) => error ? reject(error) : resolve(port));
    });
  });
}

function startServer(port) {
  serverLogs.stdout = '';
  serverLogs.stderr = '';
  const env = makeEnv(port);
  const child = spawn(PYTHON, [ISOLATED_SERVER], {
    cwd: REPO_ROOT,
    env,
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  child.stdout.setEncoding('utf8').on('data', (chunk) => { serverLogs.stdout += chunk; });
  child.stderr.setEncoding('utf8').on('data', (chunk) => { serverLogs.stderr += chunk; });
  serverProc = child;
  return child;
}

async function waitForServer(child, port, timeoutMs = 30000) {
  const base = `http://127.0.0.1:${port}`;
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (child.exitCode !== null) {
      throw new Error(`isolated MCP1 server exited early: ${redact(serverLogs.stderr)} ${redact(serverLogs.stdout)}`);
    }
    try {
      const status = await new Promise((resolve, reject) => {
        const request = http.get(`${base}/openapi.json`, { agent: false }, (response) => {
          response.once('end', () => resolve(response.statusCode));
          response.once('error', reject);
          response.resume();
        });
        request.setTimeout(1500, () => request.destroy(new Error('HTTP readiness probe timed out')));
        request.once('error', reject);
      });
      if (status === 200) return base;
    } catch (_error) {
      // The loopback listener is not ready yet.
    }
    await new Promise((resolve) => setTimeout(resolve, 200));
  }
  throw new Error(`isolated MCP1 server did not become ready: ${redact(serverLogs.stderr)}`);
}

async function stopServer() {
  const child = serverProc;
  if (!child) return;
  try {
    await stopChildProcess(child, { graceTimeoutMs: 8000, killTimeoutMs: 3000 });
  } finally {
    if (serverProc === child) serverProc = null;
  }
}

function saveServerLogs(label) {
  fs.writeFileSync(path.join(ISOLATED_ROOT, `mcp-server-${label}.stdout.log`), redact(serverLogs.stdout), { mode: 0o600 });
  fs.writeFileSync(path.join(ISOLATED_ROOT, `mcp-server-${label}.stderr.log`), redact(serverLogs.stderr), { mode: 0o600 });
}

async function httpJson(page, method, params, authenticated = true) {
  const payload = { jsonrpc: '2.0', id: nextRpcId++, method, params };
  const response = await page.evaluate(async ({ base, key, payload, authenticated }) => {
    const headers = { 'Content-Type': 'application/json' };
    if (authenticated) headers.Authorization = `Bearer ${key}`;
    const res = await fetch(`${base}/mcp`, {
      method: 'POST',
      headers,
      body: JSON.stringify(payload),
      signal: AbortSignal.timeout(30000),
    });
    return { status: res.status, text: await res.text(), headers: Object.fromEntries(res.headers.entries()) };
  }, { base: page.url().split('/').slice(0, 3).join('/'), key: API_KEY, payload, authenticated });
  let body = null;
  try { body = JSON.parse(response.text); } catch (_error) { /* Preserve non-JSON auth responses as evidence. */ }
  return { ...response, body };
}

async function rpc(page, method, params = {}, authenticated = true) {
  const response = await httpJson(page, method, params, authenticated);
  assert(response.status === 200, `${method} returned HTTP ${response.status}`, response);
  assert(response.body && !response.body.error, `${method} returned a JSON-RPC error`, response.body);
  return response.body.result;
}

function decodeToolResult(result, name) {
  assert(result && Array.isArray(result.content) && result.content[0], `${name}: missing MCP content`, result);
  const decoded = JSON.parse(result.content[0].text);
  assert(decoded && decoded.ok !== false, `${name}: tool returned a failure`, decoded);
  return decoded;
}

async function callTool(page, name, args = {}, meta = undefined) {
  const params = { name, arguments: args };
  if (meta) params._meta = meta;
  const result = await rpc(page, 'tools/call', params, true);
  assert(result.isError !== true, `${name}: MCP marked tool result as error`, result);
  return decodeToolResult(result, name);
}

async function openMcpPage(browserInstance, baseUrl) {
  const page = await browserInstance.newPage({ viewport: { width: 1440, height: 1000 } });
  await page.route('**/*', (route) => {
    const url = new URL(route.request().url());
    if (url.hostname === '127.0.0.1' || url.hostname === 'localhost' || url.protocol === 'data:') return route.continue();
    return route.abort();
  });
  const response = await page.goto(`${baseUrl}/openapi.json`, { waitUntil: 'domcontentloaded', timeout: 30000 });
  assert(response && response.status() === 200, 'MCP OpenAPI origin is unavailable', response && response.status());
  return page;
}

async function postgresProbe(workflowSession, ruleId) {
  const code = String.raw`
import json
import os
import psycopg2
from psycopg2 import sql
uri = open(os.environ['MCP1_DB_ENV'], encoding='utf-8').read().strip().split('=', 1)[1]
conn = psycopg2.connect(uri)
try:
    out = {}
    with conn.cursor() as cur:
        cur.execute('SELECT current_database(), current_user, current_setting(\'port\')')
        out['connection'] = dict(zip(('database', 'role', 'port'), cur.fetchone()))
        cur.execute('SHOW server_version')
        out['server_version'] = cur.fetchone()[0]
        cur.execute("SELECT rolsuper, rolcreatedb, rolcreaterole FROM pg_roles WHERE rolname = current_user")
        flags = cur.fetchone()
        out['role_privileges'] = dict(zip(('superuser', 'createdb', 'createrole'), flags))
        cur.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = 'portfolio_memory' ORDER BY table_name")
        tables = [row[0] for row in cur.fetchall()]
        out['tables'] = tables
        counts = {}
        for table in ('workflow_runtime', 'path_scans', 'path_inventory', 'experience_drift_points', 'learning_rules', 'learning_rule_events'):
            if table in tables:
                cur.execute(sql.SQL('SELECT count(*) FROM {}.{}').format(sql.Identifier('portfolio_memory'), sql.Identifier(table)))
                counts[table] = int(cur.fetchone()[0])
            else:
                counts[table] = None
        out['row_counts'] = counts
        if 'workflow_runtime' in tables:
            cur.execute("SELECT state->>'mode', state->>'path_inventory_complete', revision FROM portfolio_memory.workflow_runtime WHERE session_id = %s", (os.environ['MCP1_WORKFLOW_SESSION'],))
            row = cur.fetchone()
            out['workflow_session'] = None if row is None else dict(zip(('mode', 'path_inventory_complete', 'revision'), row))
        if 'learning_rules' in tables and os.environ.get('MCP1_RULE_ID'):
            cur.execute('SELECT count(*) FROM portfolio_memory.learning_rules WHERE rule_id = %s AND session_id = %s', (os.environ['MCP1_RULE_ID'], os.environ['MCP1_WORKFLOW_SESSION']))
            out['candidate_rule_rows'] = int(cur.fetchone()[0])
        else:
            out['candidate_rule_rows'] = 0
    print(json.dumps(out, sort_keys=True))
finally:
    conn.close()
`;
  const output = runPython(code, {
    MCP1_DB_ENV: DB_ENV,
    MCP1_WORKFLOW_SESSION: workflowSession,
    MCP1_RULE_ID: ruleId || '',
  });
  return JSON.parse(output);
}

async function testProtocolAndTrace(baseUrl) {
  const page = await openMcpPage(browser, baseUrl);
  const initialize = await rpc(page, 'initialize', {
    protocolVersion: '2024-11-05',
    clientInfo: { name: 'mcp1-isolated-playwright', version: '1.0' },
    capabilities: {},
  });
  const listed = await rpc(page, 'tools/list', {});
  const names = listed.tools.map((tool) => tool.name);
  for (const tool of ['harness_path_scan', 'harness_path_inventory', 'harness_graph', 'harness_run_skill_script', 'harness_self_observed_drift', 'harness_candidate_rule', 'harness_learning_status', 'atlas_stream_connect', 'atlas_stream_write', 'atlas_stream_status']) {
    assert(names.includes(tool), `required public MCP tool is missing: ${tool}`);
  }
  assert(!String(initialize.instructions || '').includes('trace_register_start'), 'trace call was automatically instructed during initialize');
  const traceIds = listed.tools.find((tool) => tool.name === 'harness_run_skill_script').inputSchema.properties.script_id.enum;
  assert(JSON.stringify(traceIds) === JSON.stringify(['trace_register_start', 'trace_register_stop']), 'public trace IDs differ from the declared contract', traceIds);

  const unauthorized = await httpJson(page, 'tools/call', { name: 'atlas_stream_status', arguments: {} }, false);
  assert(unauthorized.body && unauthorized.body.result && unauthorized.body.result.isError === true,
    'unauthenticated MCP tool call was not rejected', { status: unauthorized.status, body: unauthorized.body });
  assert(Boolean(unauthorized.body.result._meta && unauthorized.body.result._meta['mcp/www_authenticate']),
    'unauthenticated tool call lacks an authentication challenge', unauthorized.body.result);

  const workflowSession = `mcp1-workflow-${RUN_ID}`;
  const inputText = `SYNTHETIC_TRACE_INPUT_${RUN_ID}`;
  const draftText = `SYNTHETIC_TRACE_DRAFT_${RUN_ID}`;
  const inputSha256 = crypto.createHash('sha256').update(inputText).digest('hex');
  const traceStart = await callTool(page, 'harness_run_skill_script', {
    script_id: 'trace_register_start',
    session_id: workflowSession,
    arguments: { current_input_sha256: inputSha256 },
  });
  assert(traceStart.data.result.register_exists === false, 'trace start unexpectedly found an existing register', traceStart.data.result);
  assert(!fs.existsSync(TRACE_ROOT), 'trace start wrote a register before explicit stop');
  const traceStop = await callTool(page, 'harness_run_skill_script', {
    script_id: 'trace_register_stop',
    session_id: workflowSession,
    arguments: {
      gate_token: traceStart.data.result.gate_token,
      current_input_sha256: inputSha256,
      reviewed_turns: ['synthetic-turn-1'],
      trace_items: [{
        turn_id: 'synthetic-turn-1',
        observation: 'A synthetic test state remains unresolved',
        why_notable: 'It changes the expected next step in the fixture',
        questions: ['Which scratch-only fixture controls this behavior?'],
      }],
      window_coverage: 'all_available_below_10',
      draft: draftText,
    },
  });
  const traceResult = traceStop.data.result;
  assert(traceResult.gate_consumed === true && traceResult.conversation_text_stored === false, 'trace stop violated the privacy contract', traceResult);
  const traceFile = traceResult.register_path;
  const traceText = fs.readFileSync(traceFile, 'utf8');
  assert(!traceText.includes(inputText) && !traceText.includes(draftText), 'raw synthetic input or draft leaked into the trace register');
  assert((fs.statSync(traceFile).mode & 0o777) === 0o600, 'trace register file permissions are not owner-only');
  assert(traceText.includes('synthetic test state remains unresolved'), 'trace register did not persist the explicit observation');

  const metadata = { 'openai/session': `mcp1-metadata-${RUN_ID}`, 'openai/organization': 'synthetic-playwright-org' };
  const metaConnection = await callTool(page, 'atlas_stream_connect', {
    stream_id: 'chatgpt',
    client_label: 'synthetic metadata session',
    source_surface: 'isolated MCP1 Playwright',
  }, metadata);
  assert(metaConnection.ok === true && metaConnection.connected === true, 'authenticated MCP request metadata did not bind the stream session', metaConnection);
  const derivedSessionId = metaConnection.connection.session_id;
  assert(derivedSessionId && derivedSessionId !== 'direct-mcp', 'stream did not use the authenticated MCP session metadata', metaConnection.connection);
  const metaWrite = await callTool(page, 'atlas_stream_write', {
    stream_id: 'chatgpt',
    content: `SYNTHETIC_METADATA_SESSION_${RUN_ID}`,
    kind: 'playwright_metadata_contract',
    role: 'assistant',
    idempotency_key: `${RUN_ID}-metadata-binding`,
  }, metadata);
  assert(metaWrite.write_verified === true && metaWrite.record.session_id === derivedSessionId, 'stream write did not preserve metadata-derived session identity', metaWrite);

  await page.close();
  return {
    toolCount: names.length,
    requiredToolsPresent: true,
    protocolVersion: initialize.protocolVersion,
    runtimeServerInfo: initialize.serverInfo,
    unauthenticatedCallRejected: true,
    oauthChallengeAttached: true,
    traceRegisterExplicitOnly: true,
    traceRawInputAndDraftAbsent: true,
    traceFileMode: '0600',
    metadataSessionBindingVerified: true,
    metadataSessionIdReturned: true,
    workflowSession,
  };
}

async function testWorkflowAndLearning(baseUrl, workflowSession) {
  const page = await openMcpPage(browser, baseUrl);
  const scanHistory = [];
  let scan = null;
  for (let attempt = 0; attempt < 100; attempt += 1) {
    scan = await callTool(page, 'harness_path_scan', {
      session_id: workflowSession,
      max_directories: 100,
    });
    assert(scan.ok === true, `synthetic path scan step ${attempt + 1} failed`, scan);
    scanHistory.push({
      status: scan.data.status,
      complete: scan.data.complete,
      processedDirectories: scan.data.processed_directories,
      pendingDirectories: scan.data.pending_directories,
    });
    if (scan.data.complete === true) break;
    assert(Number(scan.data.pending_directories) > 0, 'path scan reports incomplete with no pending directories', scan.data);
  }
  assert(scan && scan.data.complete === true, 'bounded path scan did not reach completion', scanHistory);
  const inventory = await callTool(page, 'harness_path_inventory', {
    session_id: workflowSession,
    prefix: ISOLATED_ROOT,
    limit: 1000,
    cursor: 0,
  });
  assert(inventory.ok === true, 'persisted synthetic path inventory read failed', inventory);
  assert(JSON.stringify(inventory.data).includes('START_HERE.md'), 'synthetic fixture path was not persisted in the inventory', inventory.data);

  const read = await callTool(page, 'vps_read_file', {
    session_id: workflowSession,
    path: FIXTURE,
    start_line: 1,
    end_line: 8,
  });
  const readText = typeof read.data === 'string' ? read.data : JSON.stringify(read.data);
  assert(read.ok === true && readText.includes('SYNTHETIC_RUNTIME_MARKER_MCP1_20261123'), 'explicit synthetic file read failed', read);

  const graph = await callTool(page, 'harness_graph', { session_id: workflowSession });
  assert(graph.ok === true, 'workflow graph read failed', graph);
  assert(graph.data.scope === ISOLATED_ROOT && graph.data.session === workflowSession, 'workflow graph escaped the scratch scope or session', {
    scope: graph.data.scope,
    session: graph.data.session,
  });
  assert(graph.data.runtime_build && graph.data.runtime_build.stale === false, 'loaded MCP source hashes do not match current disk', graph.data.runtime_build);
  assert(graph.data.runtime && graph.data.runtime.path_inventory_complete === true, 'path scan state was not recorded in the PostgreSQL workflow runtime', graph.data.runtime);

  const drift = await callTool(page, 'harness_self_observed_drift', {
    session_id: workflowSession,
    turn_id: `synthetic-turn-${RUN_ID}`,
    description: `Synthetic test observed a failed action; no user correction is asserted (${RUN_ID}).`,
    action_id: `synthetic-action-${RUN_ID}`,
    drift_code: 'FIRST_FAILED_ACTION',
    evidence: { tool_name: 'mcp1.synthetic_failure', result_code: 'SYNTHETIC' },
  });
  assert(drift.ok === true && drift.data.drift_id, 'synthetic drift point was not persisted', drift);
  const candidate = await callTool(page, 'harness_candidate_rule', {
    session_id: workflowSession,
    drift_id: drift.data.drift_id,
  });
  assert(candidate.ok === true && candidate.data.created === true && candidate.data.rule_id, 'LangGraph candidate-rule cycle did not create a scratch-only candidate', candidate);
  assert(candidate.data.learning_cycle && candidate.data.learning_cycle.activation && candidate.data.learning_cycle.activation.activated === false,
    'model learning cycle activated a candidate without human approval', candidate.data.learning_cycle);
  assert(candidate.data.learning_cycle.activation.status === 'CANDIDATE', 'candidate rule left the candidate state', candidate.data.learning_cycle.activation);
  const learning = await callTool(page, 'harness_learning_status', { session_id: workflowSession, limit: 100 });
  const rule = learning.data.rules.find((entry) => entry.rule_id === candidate.data.rule_id);
  assert(rule && ['CANDIDATE', 'TESTING'].includes(rule.status) && rule.status !== 'ACTIVE',
    'candidate rule did not read back in a non-activated state through MCP', learning.data);
  await page.close();

  return {
    pathScanOk: true,
    pathScanCalls: scanHistory.length,
    pathScanProgress: scanHistory,
    inventoryReadbackOk: true,
    explicitSyntheticFileReadOk: true,
    workflowPostgresStatePersisted: true,
    runtimeBuildFresh: true,
    langGraphCycleRan: true,
    candidateRuleId: candidate.data.rule_id,
    candidateStatus: rule.status,
    candidateNotActivated: true,
    candidateReadBackThroughMcp: true,
  };
}

async function testDashboard(baseUrl, workflowSession) {
  const context = await browser.newContext({ viewport: { width: 1440, height: 1000 } });
  const page = await context.newPage();
  const unexpectedErrors = [];
  page.on('pageerror', (error) => unexpectedErrors.push(redact(error.message)));
  await page.route('**/*', (route) => {
    const url = new URL(route.request().url());
    if (url.hostname === '127.0.0.1' || url.hostname === 'localhost' || url.protocol === 'data:') return route.continue();
    return route.abort();
  });
  await page.goto(`${baseUrl}/chatgptharness`, { waitUntil: 'domcontentloaded', timeout: 30000 });
  await page.waitForFunction(() => document.readyState === 'complete', { timeout: 15000 });
  await page.locator('#viewFull').waitFor({ timeout: 15000 });
  await page.waitForTimeout(400);

  const sessionSelect = page.locator('#sessionSelect');
  const sessionSelectorPresent = (await sessionSelect.count()) > 0;
  let workflowSessionOptionPresent = false;
  if (sessionSelectorPresent) {
    const optionCount = await sessionSelect.locator('option').count();
    const valuePresent = await sessionSelect.locator(`option[value="${workflowSession}"]`).count();
    assert(optionCount > 0, 'dashboard session selector has no options');
    workflowSessionOptionPresent = valuePresent > 0;
    if (workflowSessionOptionPresent) await sessionSelect.selectOption(workflowSession);
  }

  await page.locator('#viewFull').click();
  await page.waitForTimeout(100);
  const fullViewClass = await page.evaluate(() => document.body.className);
  assert(fullViewClass.includes('full-view'), 'dashboard did not switch into full view', fullViewClass);
  const sizes = [];
  for (const width of [390, 768, 1440]) {
    await page.setViewportSize({ width, height: 960 });
    await page.waitForTimeout(120);
    const metrics = await page.evaluate(() => ({
      viewport: window.innerWidth,
      documentWidth: document.documentElement.scrollWidth,
      bodyWidth: document.body.scrollWidth,
      title: document.title,
    }));
    sizes.push({ requestedWidth: width, ...metrics });
    assert(metrics.documentWidth <= width + 2 && metrics.bodyWidth <= width + 2,
      `dashboard has horizontal overflow at ${width}px`, metrics);
    if (width === 390) {
      await page.screenshot({ path: path.join(EVIDENCE_ROOT, 'dashboard-390.png'), fullPage: true });
    }
    if (width === 1440) {
      await page.screenshot({ path: path.join(EVIDENCE_ROOT, 'dashboard-1440.png'), fullPage: true });
    }
  }
  await page.locator('#viewEveryday').click();
  await page.waitForTimeout(100);
  const everydayViewClass = await page.evaluate(() => document.body.className);
  assert(!everydayViewClass.includes('full-view'), 'dashboard did not switch back to everyday view', everydayViewClass);
  assert(unexpectedErrors.length === 0, 'dashboard emitted a JavaScript page error', unexpectedErrors);
  await context.close();
  return {
    dashboardLoaded: true,
    fullViewClass,
    everydayViewClass,
    sessionSelectorPresent,
    workflowSessionOptionPresent,
    selectedWorkflowSession: workflowSessionOptionPresent,
    responsiveWidths: sizes,
    noHorizontalOverflow: true,
    pageErrors: unexpectedErrors,
    screenshots: [path.join(EVIDENCE_ROOT, 'dashboard-390.png'), path.join(EVIDENCE_ROOT, 'dashboard-1440.png')],
  };
}

function runStreamPhase(phase, baseUrl, existingSession = '') {
  const resultDir = path.join(EVIDENCE_ROOT, RUN_ID);
  fs.mkdirSync(resultDir, { recursive: true });
  const env = {
    ...makeEnv(Number(new URL(baseUrl).port)),
    VPS_MCP_BASE_URL: baseUrl,
    PLAYWRIGHT_RUN_ID: RUN_ID,
    PLAYWRIGHT_OUTPUT_ROOT: EVIDENCE_ROOT,
    PLAYWRIGHT_START_PATH: FIXTURE,
    PLAYWRIGHT_STREAM_LOG_ROOT: STREAM_ROOT,
  };
  if (existingSession) env.PLAYWRIGHT_EXISTING_SESSION = existingSession;
  const child = spawnSync(process.execPath, [STREAM_SUITE, phase], {
    cwd: REPO_ROOT,
    env,
    encoding: 'utf8',
    timeout: 240000,
    maxBuffer: 24 * 1024 * 1024,
  });
  const stdout = redact(child.stdout || '');
  const stderr = redact(child.stderr || '');
  fs.writeFileSync(path.join(EVIDENCE_ROOT, `playwright-${phase}.stdout.log`), stdout, { mode: 0o600 });
  fs.writeFileSync(path.join(EVIDENCE_ROOT, `playwright-${phase}.stderr.log`), stderr, { mode: 0o600 });
  if (child.error || child.status !== 0) {
    throw new Error(`Playwright phase ${phase} failed (status=${child.status}):\n${stderr}\n${stdout}`);
  }
  const summaryPath = path.join(resultDir, `SUMMARY_${phase}.json`);
  assert(fs.existsSync(summaryPath), `Playwright phase ${phase} did not write a summary`);
  const summary = JSON.parse(fs.readFileSync(summaryPath, 'utf8'));
  assert(summary.ok === true, `Playwright phase ${phase} has failed cases`, summary);
  return summary;
}

function collectArtifacts() {
  const artifacts = [];
  const visit = (directory) => {
    if (!fs.existsSync(directory)) return;
    for (const entry of fs.readdirSync(directory, { withFileTypes: true })) {
      const item = path.join(directory, entry.name);
      if (entry.isDirectory()) visit(item);
      else if (/\.(png|json|log)$/.test(entry.name)) artifacts.push({ path: item, sha256: hashFile(item), bytes: fs.statSync(item).size });
    }
  };
  visit(EVIDENCE_ROOT);
  return artifacts;
}

async function main() {
  assert(fs.existsSync(PYTHON), 'scratch Python test environment is missing', PYTHON);
  assert(fs.existsSync(PG_CTL), 'scratch PostgreSQL binaries are missing', PG_CTL);
  assert(fs.existsSync(CHROMIUM), 'Playwright Chromium executable is missing', CHROMIUM);
  assert(fs.existsSync(STREAM_SUITE) && fs.existsSync(ISOLATED_SERVER), 'MCP1 isolated Playwright test files are missing');
  assert(ISOLATED_ROOT.startsWith(`${SCRATCH_ROOT}${path.sep}`), 'isolated runtime must be a child of scratch');

  const pgStatus = pgCtlStatus();
  assert(pgStatus.ok, 'scratch PostgreSQL is not running; refusing to use another database', pgStatus.output);
  const testDbSetup = createIsolatedDatabase();
  makeFixture();
  const port = await findLoopbackPort();
  assert(port !== 8091 && port !== PG_PORT, 'selected loopback test port collides with a known service');

  const report = {
    schemaVersion: '1.0',
    runId: RUN_ID,
    generatedUtc: new Date().toISOString(),
    scope: 'MCP1 scratch-only Playwright runtime; no production databases, logs, ports or services are targets',
    isolatedRoot: ISOLATED_ROOT,
    scratchPostgresDatabase: DATABASE,
    scratchPostgresRole: APP_ROLE,
    scratchPostgresVersionCheck: 'verified by connection probe',
    httpPort: port,
    checks: {},
    postgres: {},
    phases: {},
    artifacts: [],
  };

  try {
    const initialProbe = await postgresProbe(`mcp1-workflow-${RUN_ID}`, '');
    assert(initialProbe.connection.database === DATABASE && initialProbe.connection.role === APP_ROLE,
      'PostgreSQL connection did not land in the isolated app database', initialProbe.connection);
    assert(initialProbe.role_privileges.superuser === false && initialProbe.role_privileges.createdb === false && initialProbe.role_privileges.createrole === false,
      'MCP application role has broader-than-required database privileges', initialProbe.role_privileges);
    report.postgres.initial = initialProbe;
    report.scratchPostgresVersionCheck = initialProbe.server_version;
    report.checks.databaseIsolationAndLeastPrivilege = true;

    let baseUrl = await waitForServer(startServer(port), port);
    browser = await chromium.launch({ headless: true, executablePath: CHROMIUM });

    const protocol = await testProtocolAndTrace(baseUrl);
    report.checks.protocolAuthenticationTraceAndSessionMetadata = protocol;
    const workflowSession = protocol.workflowSession;

    const workflow = await testWorkflowAndLearning(baseUrl, workflowSession);
    report.checks.postgresWorkflowAndLangGraph = workflow;
    const afterWorkflow = await postgresProbe(workflowSession, workflow.candidateRuleId);
    assert(afterWorkflow.connection.database === DATABASE && afterWorkflow.workflow_session,
      'workflow state was not persisted in the isolated PostgreSQL database', afterWorkflow);
    assert(afterWorkflow.candidate_rule_rows === 1, 'LangGraph candidate rule is missing from the isolated PostgreSQL database', afterWorkflow);
    report.postgres.afterWorkflow = afterWorkflow;

    report.checks.dashboard = await testDashboard(baseUrl, workflowSession);

    report.phases.core = runStreamPhase('core', baseUrl);
    const chatgpt = report.phases.core.results.find((result) => result.streamId === 'chatgpt');
    assert(chatgpt && chatgpt.sessionId, 'core Playwright phase did not prove a ChatGPT stream session');

    await stopServer();
    saveServerLogs('before-restart');
    baseUrl = await waitForServer(startServer(port), port);
    report.phases.restart = runStreamPhase('restart', baseUrl, chatgpt.sessionId);

    const afterRestartGraphPage = await openMcpPage(browser, baseUrl);
    const graphAfterRestart = await callTool(afterRestartGraphPage, 'harness_graph', { session_id: workflowSession });
    const learningAfterRestart = await callTool(afterRestartGraphPage, 'harness_learning_status', { session_id: workflowSession, limit: 100 });
    const persistedRule = learningAfterRestart.data.rules.find((entry) => entry.rule_id === workflow.candidateRuleId);
    assert(graphAfterRestart.data.runtime && graphAfterRestart.data.runtime.path_inventory_complete === true,
      'PostgreSQL workflow state did not survive MCP process restart', graphAfterRestart.data.runtime);
    assert(persistedRule && ['CANDIDATE', 'TESTING'].includes(persistedRule.status) && persistedRule.status !== 'ACTIVE',
      'learning-rule state did not survive MCP process restart without activation', learningAfterRestart.data);
    await afterRestartGraphPage.close();
    report.checks.postgresStateSurvivesMcpRestart = {
      pathInventoryComplete: graphAfterRestart.data.runtime.path_inventory_complete,
      workflowState: graphAfterRestart.data.runtime.state,
      learningRuleStatus: persistedRule.status,
      candidateNotActivated: true,
    };

    report.phases['post-refresh'] = runStreamPhase('post-refresh', baseUrl, chatgpt.sessionId);
    const finalProbe = await postgresProbe(workflowSession, workflow.candidateRuleId);
    assert(finalProbe.connection.database === DATABASE && finalProbe.candidate_rule_rows === 1,
      'final PostgreSQL readback did not match the explicit synthetic writes', finalProbe);
    report.postgres.final = finalProbe;
    report.checks.syntheticWritesReadBackInTestDatabase = true;

    await stopServer();
    saveServerLogs('final');
    if (browser) { await browser.close(); browser = null; }
    report.ok = true;
  } catch (error) {
    await stopServer().catch(() => {});
    if (browser) { await browser.close().catch(() => {}); browser = null; }
    report.ok = false;
    report.error = redact(error.stack || error.message || error);
    report.errorDetails = error.details ? redact(JSON.stringify(error.details)) : undefined;
    saveServerLogs('failure');
    throw error;
  } finally {
    report.databaseProvisioning = redact(testDbSetup);
    report.postgresStatusAtEnd = pgCtlStatus();
    report.artifacts = collectArtifacts();
    report.reportPath = REPORT_PATH;
    fs.writeFileSync(REPORT_PATH, `${JSON.stringify(report, null, 2)}\n`, { mode: 0o600 });
  }

  console.log(JSON.stringify({
    ok: report.ok,
    runId: RUN_ID,
    isolatedRoot: ISOLATED_ROOT,
    database: DATABASE,
    httpPort: port,
    checks: report.checks,
    phaseCounts: Object.fromEntries(Object.entries(report.phases).map(([name, phase]) => [name, { passed: phase.passed, failed: phase.failed }])),
    reportPath: REPORT_PATH,
    dashboardScreenshots: report.checks.dashboard && report.checks.dashboard.screenshots,
    artifactCount: report.artifacts.length,
    postgresStatusAtEnd: report.postgresStatusAtEnd,
  }, null, 2));
}

main().catch((error) => {
  console.error(redact(error.stack || error.message || error));
  process.exitCode = 1;
});
